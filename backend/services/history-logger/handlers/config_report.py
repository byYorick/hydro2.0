"""``handle_config_report`` + синхронизация ``node_channels`` + binding completion."""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional

import httpx

from common.db import execute, fetch
from common.env import get_settings
from common.trace_context import clear_trace_id, inject_trace_id_header
from common.utils.time import utcnow
from metrics import (
    CONFIG_REPORT_ACK_FAILED,
    CONFIG_REPORT_CHANNEL_SYNC_FAILED,
    CONFIG_REPORT_ERROR,
    CONFIG_REPORT_PROCESSED,
    CONFIG_REPORT_RECEIVED,
    MQTT_HANDLER_ERROR,
)
from utils import _extract_gh_uid, _extract_node_uid, _extract_zone_uid, _parse_json

from ._shared import (
    CONFIG_REPORT_DEFAULT_ALLOW_PRUNE,
    apply_trace_context,
    get_binding_completion_lock,
    log_transient_warning,
    store_pending_config_report,
    to_optional_bool,
)
from .dependencies import snapshot
from .node_channels_sync import sync_node_channels_from_payload
from telemetry_processing import refresh_node_cache_for_uid

logger = logging.getLogger(__name__)


def _dependencies():
    return snapshot({
        'fetch': fetch,
        'execute': execute,
        'get_settings': get_settings,
        '_parse_json': _parse_json,
        '_extract_node_uid': _extract_node_uid,
        '_extract_gh_uid': _extract_gh_uid,
        '_extract_zone_uid': _extract_zone_uid,
        'httpx': httpx,
        'logger': logger,
        'CONFIG_REPORT_RECEIVED': CONFIG_REPORT_RECEIVED,
        'CONFIG_REPORT_PROCESSED': CONFIG_REPORT_PROCESSED,
        'CONFIG_REPORT_ERROR': CONFIG_REPORT_ERROR,
        'store_pending_config_report': store_pending_config_report,
        'sync_node_channels_from_payload': sync_node_channels_from_payload,
        '_complete_binding_after_config_report': _complete_binding_after_config_report,
        '_complete_sensor_calibrations_after_config_report': _complete_sensor_calibrations_after_config_report,
    })


def _preserve_existing_node_secret(
    existing_config: Any,
    incoming: Dict[str, Any],
) -> Dict[str, Any]:
    """Keep DB node_secret when firmware config_report omits credentials.

    History-logger replaces ``nodes.config`` wholesale from config_report.
    Firmware ACK payloads typically do not include ``node_secret``, which would
    otherwise wipe the per-node HMAC secret written by Laravel.
    """
    if not isinstance(incoming, dict):
        return incoming

    existing: Dict[str, Any] = {}
    if isinstance(existing_config, dict):
        existing = existing_config
    elif isinstance(existing_config, (bytes, bytearray, memoryview)):
        try:
            parsed = json.loads(bytes(existing_config).decode("utf-8"))
            if isinstance(parsed, dict):
                existing = parsed
        except Exception:
            existing = {}
    elif isinstance(existing_config, str) and existing_config.strip():
        try:
            parsed = json.loads(existing_config)
            if isinstance(parsed, dict):
                existing = parsed
        except Exception:
            existing = {}

    existing_secret = existing.get("node_secret")
    if isinstance(existing_secret, str) and existing_secret != "":
        merged = dict(incoming)
        merged["node_secret"] = existing_secret
        return merged

    return incoming


def _extract_fw_version(data: Dict[str, Any]) -> Optional[str]:
    for key in ("fw_version", "firmware_version", "fw"):
        raw = data.get(key)
        if raw is None:
            continue
        value = str(raw).strip()
        if value:
            return value
    return None


async def handle_config_report(topic: str, payload: bytes) -> None:
    """Сохраняет NodeConfig в БД + синхронизирует ``node_channels`` + завершает binding."""
    deps = _dependencies()
    try:
        deps.logger.info("[CONFIG_REPORT] ===== START processing config_report =====")
        deps.logger.info(f"[CONFIG_REPORT] Topic: {topic}, payload length: {len(payload)}")

        data = deps._parse_json(payload)
        if not data or not isinstance(data, dict):
            deps.logger.warning(f"[CONFIG_REPORT] Invalid JSON in config_report from topic {topic}")
            deps.CONFIG_REPORT_ERROR.labels(node_uid="unknown").inc()
            return

        apply_trace_context(data)

        node_uid = deps._extract_node_uid(topic)
        if not node_uid:
            deps.logger.warning(f"[CONFIG_REPORT] Could not extract node_uid from topic {topic}")
            deps.CONFIG_REPORT_ERROR.labels(node_uid="unknown").inc()
            return

        gh_uid = deps._extract_gh_uid(topic)
        zone_uid = deps._extract_zone_uid(topic)
        is_temp_topic = gh_uid == "gh-temp" and zone_uid == "zn-temp"

        node, node_uid, node_id = await _load_node_row_or_buffer(
            topic=topic,
            payload=payload,
            node_uid=node_uid,
            data=data,
            is_temp_topic=is_temp_topic,
        )
        if node is None:
            return

        deps.CONFIG_REPORT_RECEIVED.inc()
        data = _normalize_config_report_channels_for_storage(data)
        data = _preserve_existing_node_secret(node.get("config"), data)
        fw_version = _extract_fw_version(data)

        if fw_version:
            await deps.execute(
                """
                UPDATE nodes
                SET config = $1,
                    fw_version = $2,
                    updated_at = NOW()
                WHERE id = $3
                """,
                data,
                fw_version,
                node_id,
            )
        else:
            await deps.execute(
                """
                UPDATE nodes
                SET config = $1,
                    updated_at = NOW()
                WHERE id = $2
                """,
                data,
                node_id,
            )

        try:
            await deps._complete_sensor_calibrations_after_config_report(int(node_id), data)
        except Exception as sync_sensor_err:
            deps.logger.warning(
                "[CONFIG_REPORT] Failed to finalize sensor calibrations for node %s: %s",
                node_uid,
                sync_sensor_err,
                exc_info=True,
            )

        channels_payload = data.get("channels")
        channel_sync_ok = True
        if channels_payload is not None:
            try:
                allow_prune = CONFIG_REPORT_DEFAULT_ALLOW_PRUNE
                for key in ("channels_replace", "channels_full_snapshot", "full_snapshot"):
                    parsed = to_optional_bool(data.get(key))
                    if parsed is not None:
                        allow_prune = parsed
                        break
                await deps.sync_node_channels_from_payload(
                    node_id, node_uid, channels_payload, allow_prune=allow_prune
                )
            except Exception as sync_err:
                channel_sync_ok = False
                CONFIG_REPORT_CHANNEL_SYNC_FAILED.labels(node_uid=node_uid).inc()
                deps.logger.warning(
                    "[CONFIG_REPORT] Failed to sync channels for node %s: %s",
                    node_uid,
                    sync_err,
                    exc_info=True,
                )

        binding_ok = await deps._complete_binding_after_config_report(
            node,
            node_uid,
            is_temp_topic=is_temp_topic,
            topic_gh_uid=gh_uid,
            topic_zone_uid=zone_uid,
        )

        if not binding_ok:
            CONFIG_REPORT_ACK_FAILED.labels(node_uid=node_uid).inc()

        if channel_sync_ok and binding_ok:
            try:
                await refresh_node_cache_for_uid(node_uid)
            except Exception as cache_err:
                deps.logger.warning(
                    "Failed to refresh telemetry node cache after config_report: node_uid=%s error=%s",
                    node_uid,
                    cache_err,
                    exc_info=True,
                )

            deps.CONFIG_REPORT_PROCESSED.inc()
            deps.logger.info(f"[CONFIG_REPORT] Config stored for node {node_uid}")
        else:
            deps.logger.warning(
                "[CONFIG_REPORT] Config stored for node %s but not marked processed "
                "(channel_sync_ok=%s binding_ok=%s)",
                node_uid,
                channel_sync_ok,
                binding_ok,
            )
    except Exception as e:
        deps.logger.error(
            f"[CONFIG_REPORT] Unexpected error processing config_report: {e}",
            exc_info=True,
        )
        deps.CONFIG_REPORT_ERROR.labels(node_uid="unknown").inc()
        MQTT_HANDLER_ERROR.labels(handler="config_report").inc()
    finally:
        clear_trace_id()


async def _load_node_row_or_buffer(
    *,
    topic: str,
    payload: bytes,
    node_uid: str,
    data: Dict[str, Any],
    is_temp_topic: bool,
) -> tuple[Optional[Dict[str, Any]], Optional[str], Optional[int]]:
    """Возвращает (node, resolved_node_uid, node_id). ``None`` если config буферизован."""
    deps = _dependencies()
    if is_temp_topic:
        hardware_id = node_uid
        node_rows = await deps.fetch(
            """
            SELECT id,
                   uid,
                   lifecycle_state,
                   zone_id,
                   pending_zone_id,
                   config
            FROM nodes
            WHERE hardware_id = $1
            """,
            hardware_id,
        )
        if not node_rows:
            deps.logger.debug(
                "[CONFIG_REPORT] Temp config_report buffered by registration flow: hardware_id=%s",
                hardware_id,
            )
            deps.CONFIG_REPORT_ERROR.labels(node_uid="unknown").inc()
            await deps.store_pending_config_report(hardware_id, topic, payload)
            deps.logger.debug(
                "[CONFIG_REPORT] Buffered config_report until node registration: hardware_id=%s",
                hardware_id,
            )
            return None, None, None
        node = node_rows[0]
        resolved_uid = node.get("uid")
        node_id = node.get("id")
        if resolved_uid and isinstance(data, dict):
            data["node_id"] = resolved_uid
        deps.logger.info(
            "[CONFIG_REPORT] Mapped temp config_report: hardware_id=%s -> node_uid=%s",
            hardware_id,
            resolved_uid,
        )
        return node, resolved_uid, node_id

    node_rows = await deps.fetch(
        """
        SELECT id,
               uid,
               lifecycle_state,
               zone_id,
               pending_zone_id,
               config
        FROM nodes
        WHERE uid = $1
        """,
        node_uid,
    )
    if not node_rows:
        log_transient_warning(
            "config_report_node_missing",
            node_uid,
            f"[CONFIG_REPORT] Node {node_uid} not found in database, skipping config_report",
        )
        deps.CONFIG_REPORT_ERROR.labels(node_uid=node_uid).inc()
        return None, None, None
    node = node_rows[0]
    return node, node_uid, node.get("id")


def _extract_persisted_sensor_calibration_types(config: Dict[str, Any]) -> set[str]:
    calibration = config.get("calibration")
    if not isinstance(calibration, dict):
        return set()

    persisted: set[str] = set()
    # Канон — lowercase; на всякий случай принимаем и верхний регистр из прошивок/редакторов.
    aliases = (
        ("ph", "ph"),
        ("PH", "ph"),
        ("ec", "ec"),
        ("EC", "ec"),
    )
    for key, sensor_type in aliases:
        block = calibration.get(key)
        if isinstance(block, dict) and len(block) > 0:
            persisted.add(sensor_type)
    return persisted


async def _complete_sensor_calibrations_after_config_report(
    node_id: int, config: Dict[str, Any]
) -> None:
    deps = _dependencies()
    persisted_sensor_types = _extract_persisted_sensor_calibration_types(config)

    rows = await deps.fetch(
        """
        SELECT sc.id, sc.sensor_type, sc.point_2_command_id
        FROM sensor_calibrations sc
        JOIN node_channels nc ON nc.id = sc.node_channel_id
        WHERE nc.node_id = $1
          AND sc.status = 'point_2_pending'
          AND sc.point_2_command_id IS NOT NULL
        """,
        node_id,
    )
    if not rows:
        return

    if not persisted_sensor_types:
        calibration_block = config.get("calibration")
        cal_keys = (
            list(calibration_block.keys()) if isinstance(calibration_block, dict) else []
        )
        deps.logger.warning(
            "[CONFIG_REPORT] sensor_calibration finalize skipped: no non-empty calibration.ph/ec in payload "
            "(node_id=%s calibration_keys=%s). Sessions waiting for config_report will stay pending.",
            node_id,
            cal_keys,
        )
        return

    persisted_at = utcnow().isoformat()
    for row in rows:
        sensor_type = str(row.get("sensor_type") or "").strip().lower()
        if sensor_type not in persisted_sensor_types:
            continue

        # The ACK may arrive between SELECT and UPDATE. Merge with the locked
        # row's current metadata, and never attach an old report to another command.
        confirmation = {
            "awaiting_config_report": False,
            "persisted_via_config_report": True,
            "persisted_at": persisted_at,
        }
        await deps.execute(
            """
            UPDATE sensor_calibrations sc
            SET status = CASE WHEN sc.point_2_result = 'DONE' THEN 'completed' ELSE sc.status END,
                completed_at = CASE WHEN sc.point_2_result = 'DONE' THEN NOW() ELSE NULL END,
                meta = (CASE WHEN jsonb_typeof(sc.meta) = 'object' THEN sc.meta ELSE '{}'::jsonb END)
                       || CASE WHEN sc.point_2_result = 'DONE' THEN $2::jsonb
                               ELSE jsonb_build_object('_report_for', sc.point_2_command_id) END,
                updated_at = NOW()
            FROM node_channels nc
            JOIN nodes n ON n.id = nc.node_id
            JOIN commands c ON c.node_id = n.id AND c.zone_id = n.zone_id AND c.channel = nc.channel
            WHERE sc.id = $1 AND sc.status = 'point_2_pending'
              AND sc.point_2_command_id = $3 AND sc.sensor_type = $4
              AND c.cmd_id = sc.point_2_command_id AND c.cmd = 'calibrate'
              AND sc.node_channel_id = nc.id AND sc.zone_id = n.zone_id AND n.id = $5
              AND (sc.meta->>'_sensor_node_id' IS NULL OR sc.meta->>'_sensor_node_id' = n.id::text)
              AND nc.is_active AND lower(btrim(nc.type)) = 'sensor'
              AND lower(btrim(nc.channel)) = sc.sensor_type || '_sensor'
              AND COALESCE(NULLIF(lower(btrim(nc.metric)), ''), sc.sensor_type) = sc.sensor_type
            """,
            row["id"], confirmation, row.get("point_2_command_id"), sensor_type, node_id,
        )


def _normalize_config_report_channels_for_storage(config: Dict[str, Any]) -> Dict[str, Any]:
    channels = config.get("channels")
    if not isinstance(channels, list):
        return config

    normalized_channels: list[Any] = []
    mutated = False
    relay_required_types = {"RELAY", "VALVE", "FAN", "HEATER"}

    for channel in channels:
        if not isinstance(channel, dict):
            normalized_channels.append(channel)
            continue

        normalized_channel = dict(channel)
        channel_type = str(normalized_channel.get("type") or "").strip().upper()
        actuator_type = str(normalized_channel.get("actuator_type") or "").strip().upper()

        if channel_type == "ACTUATOR" and actuator_type in relay_required_types:
            relay_type = str(normalized_channel.get("relay_type") or "").strip().upper()
            if relay_type not in {"NC", "NO"}:
                normalized_channel["relay_type"] = "NO"
                mutated = True

        normalized_channels.append(normalized_channel)

    if not mutated:
        return config

    normalized_config = dict(config)
    normalized_config["channels"] = normalized_channels
    return normalized_config


async def _complete_binding_after_config_report(
    node: Dict[str, Any],
    node_uid: str,
    *,
    is_temp_topic: bool = False,
    topic_gh_uid: Optional[str] = None,
    topic_zone_uid: Optional[str] = None,
) -> bool:
    """Notify Laravel about observed config_report. Returns True on success/skip."""
    deps = _dependencies()
    node_id = node.get("id")
    if not node_id:
        return True

    lock = await get_binding_completion_lock(int(node_id))
    async with lock:
        if is_temp_topic:
            return True

        s = deps.get_settings()
        laravel_url = s.laravel_api_url if hasattr(s, "laravel_api_url") else None
        ingest_token = (
            s.history_logger_api_token
            if hasattr(s, "history_logger_api_token") and s.history_logger_api_token
            else (
                s.ingest_token
                if hasattr(s, "ingest_token") and s.ingest_token
                else None
            )
        )

        if not laravel_url:
            deps.logger.error(
                "[CONFIG_REPORT] Laravel API URL not configured, cannot update node lifecycle"
            )
            return False

        headers = inject_trace_id_header(
            {
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
        )
        if ingest_token:
            headers["Authorization"] = f"Bearer {ingest_token}"

        try:
            # S2.4 (AUDIT_2026_05_28_BUGFIX_PLAN): перевод на shared
            # http_client_pool отложен в backlog (см. B11) — требуется
            # параллельное обновление тестов в test_format_sync_integration.py.
            async with deps.httpx.AsyncClient(timeout=10.0) as client:
                observe_response = await client.post(
                    f"{laravel_url}/api/python/nodes/config-report-observed",
                    headers=headers,
                    json={
                        "node_id": int(node_id),
                        "node_uid": node_uid,
                        "gh_uid": topic_gh_uid,
                        "zone_uid": topic_zone_uid,
                        "is_temp_topic": bool(is_temp_topic),
                    },
                )

                if observe_response.status_code != 200:
                    deps.logger.warning(
                        "[CONFIG_REPORT] Failed to notify Laravel about observed config_report for node %s (id=%s): %s %s",
                        node_uid,
                        node_id,
                        observe_response.status_code,
                        observe_response.text,
                    )
                    return False
                return True
        except Exception as e:
            deps.logger.error(
                "[CONFIG_REPORT] Error while notifying Laravel about config_report for node %s: %s",
                node_uid,
                e,
                exc_info=True,
            )
            return False


__all__ = [
    "handle_config_report",
    "sync_node_channels_from_payload",
    "_preserve_existing_node_secret",
]
