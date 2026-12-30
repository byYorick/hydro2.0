"""MQTT → Redis queue ingress для телеметрии.

``handle_telemetry`` — entry point для MQTT сообщения: валидирует payload,
нормализует timestamp, пушит в Redis очередь (``state.telemetry_queue``).
"""

from __future__ import annotations
from .dependencies import snapshot

import asyncio
import logging
import time

import state
from common.redis_queue import TelemetryQueueItem
from common.trace_context import clear_trace_id, set_trace_id_from_payload
from common.utils.time import utcnow
from metrics import (
    REDIS_OPERATION_DURATION,
    TELEM_RECEIVED,
    TELEMETRY_DROPPED,
)
from models import TelemetryPayloadModel
from utils import (
    _extract_channel_from_topic,
    _extract_gh_uid,
    _extract_node_uid,
    _extract_zone_uid,
    _filter_raw_data,
    _parse_json,
)

from .anomaly_alerts import emit_telemetry_anomaly_alert
from .measurement_time import measurement_time

logger = logging.getLogger(__name__)

REDIS_PUSH_MAX_RETRIES = 3
REDIS_PUSH_RETRY_BACKOFF_BASE = 2


def _dependencies():
    return snapshot(
        {
            'REDIS_OPERATION_DURATION': REDIS_OPERATION_DURATION,
            'TELEMETRY_DROPPED': TELEMETRY_DROPPED,
            'TELEM_RECEIVED': TELEM_RECEIVED,
            'logger': logger,
            'push_with_retry': push_with_retry,
        }
    )


def _telemetry_queue():
    return state.telemetry_queue


async def push_with_retry(queue_item: TelemetryQueueItem, max_retries: int = REDIS_PUSH_MAX_RETRIES) -> bool:
    """Push в Redis queue с retry + exponential backoff."""
    deps = _dependencies()
    if not _telemetry_queue():
        return False

    for attempt in range(max_retries):
        try:
            success = await _telemetry_queue().push(queue_item)
            if success:
                if attempt > 0:
                    deps.logger.info(f"Successfully pushed to Redis queue after {attempt + 1} attempts")
                return True

            if attempt == 0:
                deps.logger.warning(
                    "Redis queue full, cannot push telemetry: "
                    f"node_uid={queue_item.node_uid}, metric_type={queue_item.metric_type}"
                )
            return False

        except Exception as e:
            if attempt < max_retries - 1:
                backoff_seconds = REDIS_PUSH_RETRY_BACKOFF_BASE**attempt
                deps.logger.warning(
                    "Failed to push to Redis queue "
                    f"(attempt {attempt + 1}/{max_retries}), retrying in {backoff_seconds}s: {e}"
                )
                await asyncio.sleep(backoff_seconds)
            else:
                deps.logger.error(
                    f"Failed to push to Redis queue after {max_retries} attempts: {e}",
                    exc_info=True,
                )
                return False

    return False


async def handle_telemetry(topic: str, payload: bytes, *, durable: bool = False) -> None:
    """MQTT telemetry entry point: parse → validate → normalize ts → push в Redis."""
    deps = _dependencies()
    try:
        data = _parse_json(payload)
        if not data:
            deps.logger.warning(f"[TELEMETRY] Failed to parse JSON from topic: {topic}")
            deps.TELEMETRY_DROPPED.labels(reason="invalid_json").inc()
            return

        if isinstance(data, dict):
            set_trace_id_from_payload(data, fallback_generate=False)

        if isinstance(data, dict) and "timestamp" in data and "ts" not in data:
            deps.logger.warning(
                "Legacy telemetry format without ts field, dropping message",
                extra={"topic": topic, "payload_keys": list(data.keys())},
            )
            deps.TELEMETRY_DROPPED.labels(reason="legacy_timestamp").inc()
            return

        try:
            validated_data = TelemetryPayloadModel(**data)
        except Exception as e:
            deps.logger.warning(
                "Invalid telemetry payload",
                extra={
                    "error": str(e),
                    "topic": topic,
                    "payload_keys": list(data.keys()) if isinstance(data, dict) else None,
                    "payload_size": len(payload),
                },
            )
            deps.TELEMETRY_DROPPED.labels(reason="validation_failed").inc()
            return

        deps.TELEM_RECEIVED.inc()

        gh_uid = _extract_gh_uid(topic)
        zone_uid = _extract_zone_uid(topic)
        node_uid = _extract_node_uid(topic)
        channel = _extract_channel_from_topic(topic)

        if not zone_uid and validated_data.zone_uid:
            zone_uid = validated_data.zone_uid
        if not node_uid and validated_data.node_uid:
            node_uid = validated_data.node_uid

        ts, info = measurement_time(validated_data.ts, utcnow())
        reason = info["reason"]
        if reason:
            deps.logger.warning("Telemetry time is uncertain: reason=%s topic=%s", reason, topic)
        alert_code = {
            "future": "infra_telemetry_timestamp_skew",
            "below_minimum": "infra_telemetry_invalid_timestamp",
            "invalid": "infra_telemetry_timestamp_parse_failed",
        }.get(reason)
        if alert_code:
            await emit_telemetry_anomaly_alert(
                code=alert_code,
                message="Telemetry timestamp cannot be used for control",
                gh_uid=gh_uid, zone_uid=zone_uid, node_uid=node_uid, channel=None,
                metric_type=validated_data.metric_type, details={"topic": topic, **info},
            )

        metric_type = validated_data.metric_type
        if not metric_type:
            deps.logger.warning(
                "Missing metric_type in telemetry payload",
                extra={
                    "topic": topic,
                    "node_uid": node_uid,
                    "zone_uid": zone_uid,
                    "payload_keys": list(data.keys()) if isinstance(data, dict) else None,
                },
            )
            deps.TELEMETRY_DROPPED.labels(reason="missing_metric_type").inc()
            return

        channel_name = validated_data.channel or channel
        filtered_raw = {**(_filter_raw_data(data) or {}), "_time": info}
        if "ts" in filtered_raw:
            filtered_raw["ts"] = info["raw_ts"]

        queue_item = TelemetryQueueItem(
            node_uid=node_uid or "",
            zone_uid=zone_uid,
            gh_uid=gh_uid,
            metric_type=metric_type,
            value=validated_data.value,
            ts=ts,
            raw=filtered_raw,
            channel=channel_name,
            stub=bool(getattr(validated_data, "stub", False)),
            enqueued_at=utcnow(),
        )

        deps.logger.info(f"[TELEMETRY] Received: node={node_uid}, metric={metric_type}, value={validated_data.value}")

        if _telemetry_queue():
            start_time = time.time()
            success = await deps.push_with_retry(queue_item)
            # The durable MQTT subscription withholds PUBACK while this handler
            # is pending. Broker inflight limits provide bounded backpressure;
            # a process crash leaves the delivery in its persistent session.
            while not success and durable:
                if state.shutdown_event.is_set():
                    raise asyncio.CancelledError
                await asyncio.sleep(1)
                success = await deps.push_with_retry(queue_item)
            redis_duration = time.time() - start_time
            deps.REDIS_OPERATION_DURATION.observe(redis_duration)

            if not success:
                deps.logger.warning(f"[TELEMETRY] Failed to push to queue: node={node_uid}, metric={metric_type}")
                deps.TELEMETRY_DROPPED.labels(reason="queue_push_failed").inc()
                deps.logger.error(
                    "Failed to push telemetry to queue after retries, dropping message",
                    extra={
                        "node_uid": node_uid,
                        "zone_uid": zone_uid,
                        "metric_type": queue_item.metric_type,
                        "topic": topic,
                    },
                )
        else:
            if durable:
                raise RuntimeError("Durable telemetry ingress queue is not initialized")
            deps.logger.error(f"[TELEMETRY] Queue not initialized: node={node_uid}, metric={metric_type}")
            deps.TELEMETRY_DROPPED.labels(reason="queue_not_initialized").inc()
            deps.logger.error(
                "Telemetry queue not initialized, dropping message",
                extra={
                    "node_uid": node_uid,
                    "zone_uid": zone_uid,
                    "metric_type": metric_type,
                    "topic": topic,
                },
            )
    finally:
        clear_trace_id()
