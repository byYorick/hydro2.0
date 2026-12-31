"""``handle_command_response``: ACK/DONE/ERROR от узла → commands table + Laravel correlation."""

from __future__ import annotations
from .dependencies import snapshot

import logging
from dataclasses import dataclass

import chain_webhook
from commands.constants import FINAL_COMMAND_STATUSES
from common.command_status_queue import (
    CommandStatus,
    deliver_status_to_laravel,
    emit_status_delivery_dropped_alert,
    normalize_status,
)
from common.utils.time import normalize_device_timestamp, utcnow
from common.db import create_zone_event, execute, fetch
from common.simulation_events import record_simulation_event
from common.trace_context import clear_trace_id
from metrics import (
    COMMAND_RESPONSE_ERROR,
    COMMAND_RESPONSE_RECEIVED,
    COMMAND_STATUS_DELIVERY_DROPPED,
)
from utils import _extract_channel_from_topic, _extract_gh_uid, _extract_node_uid, _parse_json

from ._shared import (
    IRR_STATE_SNAPSHOT_EVENT_TYPE,
    apply_trace_context,
    normalize_command_response_details,
    normalize_irr_state_snapshot,
    resolve_stub_insert_status,
)

logger = logging.getLogger(__name__)


def _dependencies():
    return snapshot(
        {
            'COMMAND_RESPONSE_ERROR': COMMAND_RESPONSE_ERROR,
            'COMMAND_RESPONSE_RECEIVED': COMMAND_RESPONSE_RECEIVED,
            '_extract_channel_from_topic': _extract_channel_from_topic,
            '_extract_gh_uid': _extract_gh_uid,
            '_extract_node_uid': _extract_node_uid,
            '_parse_json': _parse_json,
            'create_zone_event': create_zone_event,
            'deliver_status_to_laravel': deliver_status_to_laravel,
            'execute': execute,
            'fetch': fetch,
            'normalize_status': normalize_status,
            'record_simulation_event': record_simulation_event,
        }
    )


@dataclass(frozen=True)
class PreparedResponse:
    cmd_id: str
    status: CommandStatus
    details: dict
    cmd_name: str | None
    existing_status: str | None


async def handle_command_response(topic: str, payload: bytes) -> None:
    """Compatibility entry point. Production MQTT subscriptions use the inbox."""
    try:
        response = await prepare_response(topic, payload)
        if isinstance(response, PreparedResponse):
            await deliver_response(response)
    except Exception:
        logger.exception("[COMMAND_RESPONSE] Processing failed")
        _dependencies().COMMAND_RESPONSE_ERROR.inc()
    finally:
        clear_trace_id()


async def prepare_response(topic: str, payload: bytes) -> PreparedResponse | str:
    """Validate and persist database effects only. Errors abort the inbox transaction."""
    deps = _dependencies()
    logger.info(f"[COMMAND_RESPONSE] STEP 0: Received message on topic {topic}, payload length: {len(payload)}")
    data = deps._parse_json(payload)
    if not data or not isinstance(data, dict):
        logger.warning(f"[COMMAND_RESPONSE] STEP 0.1: Invalid JSON in command_response from topic {topic}")
        deps.COMMAND_RESPONSE_ERROR.inc()
        return "rejected"

    apply_trace_context(data, fallback_keys=("trace_id", "cmd_id", "cmdId"))

    cmd_id = data.get("cmd_id")
    raw_status = data.get("status", "")
    raw_ts = data.get("ts")
    response_ts_ms, response_ts_sec = normalize_device_timestamp(raw_ts)

    logger.info(
        "[COMMAND_RESPONSE] STEP 0.2: Parsed command_response: cmd_id=%s, status=%s, ts=%s, topic=%s",
        cmd_id,
        raw_status,
        raw_ts,
        topic,
    )
    node_uid = deps._extract_node_uid(topic)
    channel = deps._extract_channel_from_topic(topic)
    gh_uid = deps._extract_gh_uid(topic)

    if not isinstance(cmd_id, str) or not cmd_id.strip() or len(cmd_id) > 128 or not raw_status or response_ts_ms is None:
        logger.warning(
            "[COMMAND_RESPONSE] Missing or invalid required fields in payload: cmd_id=%s status=%s ts=%s",
            cmd_id,
            raw_status,
            raw_ts,
        )
        deps.COMMAND_RESPONSE_ERROR.inc()
        return "rejected"

    normalized_status = deps.normalize_status(raw_status)
    if not normalized_status:
        logger.warning(
            "[COMMAND_RESPONSE] Unknown status '%s' for cmd_id=%s, node_uid=%s, channel=%s",
            raw_status,
            cmd_id,
            node_uid,
            channel,
        )
        deps.COMMAND_RESPONSE_ERROR.inc()
        return "rejected"

    deps.COMMAND_RESPONSE_RECEIVED.inc()

    try:
        details = normalize_command_response_details(data.get("details"))
    except ValueError:
        logger.warning(
            "[COMMAND_RESPONSE] Invalid details type for cmd_id=%s: %s",
            cmd_id,
            type(data.get("details")).__name__,
        )
        deps.COMMAND_RESPONSE_ERROR.inc()
        return "rejected"

    command = await _ensure_command_row_for_response(
        cmd_id=cmd_id,
        node_uid=node_uid,
        channel=channel,
        normalized_status=normalized_status,
    )
    if isinstance(command, str):
        return command
    zone_id, cmd_name, existing_status = command

    if "error_code" in data and data.get("error_code") is not None:
        details["error_code"] = data.get("error_code")
    if "error_message" in data and data.get("error_message") is not None:
        details["error_message"] = data.get("error_message")
    elif "message" in data and data.get("message") is not None:
        details["error_message"] = data.get("message")
    elif "error" in data and data.get("error") is not None:
        details["error_message"] = data.get("error")
    details.update(
        {
            "raw_status": str(raw_status),
            "response_ts": response_ts_ms,
            "response_ts_ms": response_ts_ms,
            "response_ts_sec": response_ts_sec,
            "node_uid": node_uid,
            "channel": channel,
            "gh_uid": gh_uid,
            "zone_id": zone_id,
        }
    )
    details = {k: v for k, v in details.items() if v is not None}

    await _maybe_persist_irr_state_snapshot(
        zone_id=zone_id,
        cmd_name=cmd_name,
        channel=channel,
        cmd_id=cmd_id,
        node_uid=node_uid,
        response_ts=response_ts_ms,
        details=details,
    )

    return PreparedResponse(cmd_id, normalized_status, details, cmd_name, existing_status)


async def deliver_response(response: PreparedResponse, pending_id: int | None = None) -> None:
    """Attempt HTTP delivery after commit. The retry worker owns any remaining row."""
    deps = _dependencies()
    cmd_id, normalized_status, details = response.cmd_id, response.status, response.details
    cmd_name, existing_status = response.cmd_name, response.existing_status
    zone_id, node_uid = details.get("zone_id"), details.get("node_uid")
    channel, raw_status = details.get("channel"), details["raw_status"]
    delivery_result = await deps.deliver_status_to_laravel(cmd_id, normalized_status, details)
    if pending_id is not None and delivery_result.delivered:
        await deps.execute("DELETE FROM pending_status_updates WHERE id = $1", pending_id)
    _log_delivery_result(
        delivery_result=delivery_result,
        cmd_id=cmd_id,
        normalized_status=normalized_status,
        node_uid=node_uid,
        channel=channel,
        existing_status=existing_status,
    )
    if delivery_result.dropped:
        try:
            await emit_status_delivery_dropped_alert(
                cmd_id=cmd_id,
                status_value=normalized_status.value,
                details=details,
                reason=delivery_result.reason,
                http_status=delivery_result.http_status,
                queue_error=delivery_result.queue_error,
                queue_metrics=delivery_result.queue_metrics,
            )
        except Exception as alert_error:
            logger.warning(
                "[COMMAND_RESPONSE] Failed to emit delivery-dropped alert for cmd_id=%s: %s",
                cmd_id,
                alert_error,
                exc_info=True,
            )

    if zone_id:
        await _record_simulation_event_for_response(
            zone_id=zone_id,
            cmd_id=cmd_id,
            cmd_name=cmd_name,
            channel=channel,
            node_uid=node_uid,
            raw_status=raw_status,
            normalized_status=normalized_status,
            delivery_result=delivery_result,
        )

        await _emit_chain_webhook_for_response(
            zone_id=zone_id,
            cmd_id=cmd_id,
            normalized_status=normalized_status,
            node_uid=node_uid,
            channel=channel,
            details=details,
        )


async def _ensure_command_row_for_response(
    *,
    cmd_id: str,
    node_uid: str | None,
    channel: str | None,
    normalized_status,
):
    """Return command context or the reason to skip a transition."""
    deps = _dependencies()
    zone_id = None
    cmd_name = None
    existing_status = None
    existing_cmd = await deps.fetch(
        """
        SELECT c.status, c.zone_id, c.cmd, c.channel, n.uid AS node_uid
        FROM commands c
        LEFT JOIN nodes n ON n.id = c.node_id AND n.zone_id = c.zone_id
        WHERE c.cmd_id = $1
        LIMIT 2
        """,
        cmd_id,
    )
    if len(existing_cmd) > 1:
        logger.error("[COMMAND_RESPONSE] Ambiguous cmd_id=%s", cmd_id)
        deps.COMMAND_RESPONSE_ERROR.inc()
        return "uncertain"
    if not existing_cmd:
        node_id = None
        if node_uid:
            node_rows = await deps.fetch("SELECT id, zone_id FROM nodes WHERE uid = $1", node_uid)
            if node_rows:
                node_id = node_rows[0]["id"]
                zone_id = node_rows[0]["zone_id"]

        status_value = resolve_stub_insert_status(normalized_status)
        cmd_name = "unknown"

        if cmd_id and cmd_id.startswith("hl-"):
            logger.warning(
                "[CMD_ID_FORENSICS] command_response stub INSERT with hl- prefix "
                "cmd_id=%s node_uid=%s channel=%s status=%s",
                cmd_id,
                node_uid,
                channel,
                status_value,
                stack_info=True,
            )

        await deps.execute(
            """
            INSERT INTO commands (zone_id, node_id, channel, cmd, params, status, source, cmd_id, created_at, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, NOW(), NOW())
            """,
            zone_id,
            node_id,
            channel,
            cmd_name,
            {},
            status_value,
            "device",
            cmd_id,
        )
        logger.info(
            "[COMMAND_RESPONSE] Created stub record for cmd_id=%s, status=%s, node_uid=%s, channel=%s, origin=device",
            cmd_id,
            status_value,
            node_uid,
            channel,
        )
    else:
        zone_id = existing_cmd[0].get("zone_id")
        cmd_name = existing_cmd[0].get("cmd")
        existing_status = str(existing_cmd[0].get("status") or "").strip().upper()
        safe_mode = cmd_name in {"enter_safe_mode", "exit_safe_mode"}
        if (safe_mode or cmd_name in {"dose", "calibrate"}) and (
            not node_uid or node_uid != existing_cmd[0].get("node_uid")
            or not channel or existing_cmd[0].get("channel") != channel
            or (safe_mode and channel != "system")
        ):
            logger.warning(
                "[COMMAND_RESPONSE] Target mismatch cmd_id=%s node_uid=%s channel=%s",
                cmd_id, node_uid, channel,
            )
            deps.COMMAND_RESPONSE_ERROR.inc()
            return "uncertain"
        if existing_status in FINAL_COMMAND_STATUSES or existing_status == "SEND_FAILED":
            incoming = normalized_status.value
            if incoming not in {existing_status, "ACK"}:
                logger.error(
                    "[COMMAND_RESPONSE] Conflicting terminal result cmd_id=%s stored=%s received=%s",
                    cmd_id, existing_status, incoming,
                )
                deps.COMMAND_RESPONSE_ERROR.inc()
                return "uncertain"
            return "ignored"

    return zone_id, cmd_name, existing_status


def _log_delivery_result(
    *,
    delivery_result,
    cmd_id: str,
    normalized_status,
    node_uid,
    channel,
    existing_status,
) -> None:
    deps = _dependencies()
    if delivery_result.delivered:
        logger.info(
            "[COMMAND_RESPONSE] Status '%s' delivered to Laravel for cmd_id=%s, node_uid=%s, channel=%s, local_status_before=%s",
            normalized_status.value,
            cmd_id,
            node_uid,
            channel,
            existing_status,
        )
    elif delivery_result.queued:
        logger.warning(
            "[COMMAND_RESPONSE] Status '%s' retry-enqueued for cmd_id=%s, node_uid=%s, channel=%s, local_status_before=%s, reason=%s, queue_size=%s, dlq_size=%s",
            normalized_status.value,
            cmd_id,
            node_uid,
            channel,
            existing_status,
            delivery_result.reason,
            (delivery_result.queue_metrics or {}).get("size"),
            (delivery_result.queue_metrics or {}).get("dlq_size"),
        )
    else:
        logger.error(
            "[COMMAND_RESPONSE] Status '%s' DROPPED for cmd_id=%s, node_uid=%s, channel=%s, local_status_before=%s, reason=%s, http_status=%s, queue_error=%s",
            normalized_status.value,
            cmd_id,
            node_uid,
            channel,
            existing_status,
            delivery_result.reason,
            delivery_result.http_status,
            delivery_result.queue_error,
        )
        if delivery_result.dropped:
            COMMAND_STATUS_DELIVERY_DROPPED.inc()
        deps.COMMAND_RESPONSE_ERROR.inc()


async def _maybe_persist_irr_state_snapshot(
    *,
    zone_id,
    cmd_name,
    channel,
    cmd_id,
    node_uid,
    response_ts,
    details,
) -> None:
    deps = _dependencies()
    cmd_name_normalized = str(cmd_name or "").strip().lower()
    channel_normalized = str(channel or "").strip().lower()
    should_persist_irr_snapshot = cmd_name_normalized == "state" or channel_normalized == "storage_state"
    if not (zone_id and should_persist_irr_snapshot):
        return

    snapshot_source = details.get("snapshot")
    if not isinstance(snapshot_source, dict):
        snapshot_source = details.get("state")
    snapshot = normalize_irr_state_snapshot(snapshot_source)
    if snapshot is None:
        return

    await deps.create_zone_event(
        int(zone_id),
        IRR_STATE_SNAPSHOT_EVENT_TYPE,
        {
            "source": "command_response_state",
            "cmd_id": cmd_id,
            "node_uid": node_uid,
            "channel": channel,
            "response_ts": response_ts,
            "snapshot": snapshot,
        },
    )


async def _record_simulation_event_for_response(
    *,
    zone_id,
    cmd_id,
    cmd_name,
    channel,
    node_uid,
    raw_status,
    normalized_status,
    delivery_result,
) -> None:
    deps = _dependencies()
    status_value = normalized_status.value if hasattr(normalized_status, "value") else str(normalized_status)
    event_status = status_value.lower()
    level = "info"
    if event_status in ("error", "failed", "timeout", "send_failed"):
        level = "error"
    elif event_status in ("invalid", "busy", "no_effect"):
        level = "warning"

    await deps.record_simulation_event(
        zone_id,
        service="history-logger",
        stage="command_response",
        status=event_status,
        level=level,
        message="Получен ответ на команду",
        payload={
            "cmd_id": cmd_id,
            "cmd": cmd_name,
            "channel": channel,
            "node_uid": node_uid,
            "raw_status": raw_status,
            "delivery": (
                "delivered" if delivery_result.delivered else ("queued" if delivery_result.queued else "dropped")
            ),
            "delivery_reason": delivery_result.reason,
        },
    )


# Mapping command-response normalized_status → causal chain step/status для
# Scheduler Cockpit UI. ACK → RUNNING (live), DONE/NO_EFFECT → COMPLETE,
# всё остальное терминальное (ERROR/TIMEOUT/INVALID/BUSY/SEND_FAILED) → FAIL.
_CHAIN_STEP_BY_STATUS = {
    "ACK": ("RUNNING", "run", True),
    "DONE": ("COMPLETE", "ok", False),
    "NO_EFFECT": ("COMPLETE", "warn", False),
    "ERROR": ("FAIL", "err", False),
    "TIMEOUT": ("FAIL", "err", False),
    "INVALID": ("FAIL", "err", False),
    "BUSY": ("FAIL", "err", False),
    "SEND_FAILED": ("FAIL", "err", False),
}


async def _emit_chain_webhook_for_response(
    *,
    zone_id: int,
    cmd_id: str,
    normalized_status: str,
    node_uid: str,
    channel: str,
    details: dict,
) -> None:
    """Fire-and-forget webhook в Laravel для обновления causal chain cockpit-UI."""
    mapping = _CHAIN_STEP_BY_STATUS.get(str(normalized_status).upper())
    if mapping is None:
        return

    step, chain_status, live = mapping
    detail_parts = [f"{node_uid}/{channel}", f"status={normalized_status}"]
    error_code = details.get("error_code") if isinstance(details, dict) else None
    if error_code:
        detail_parts.append(str(error_code))

    try:
        await chain_webhook.emit_execution_step(
            zone_id=int(zone_id),
            cmd_id=str(cmd_id),
            step=step,
            ref=f"cmd-{cmd_id}",
            status=chain_status,
            detail=" · ".join(detail_parts),
            at_iso=utcnow().isoformat(),
            live=live,
        )
    except Exception as exc:  # pragma: no cover — defensive
        logger.debug("chain_webhook emit failed for cmd_id=%s: %s", cmd_id, exc)
