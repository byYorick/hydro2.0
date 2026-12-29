"""QoS 1 receive boundary for events and device responses.

The inbox and local effects commit together. Never call HTTP or MQTT while
holding the transaction. Only the existing status queue can redeliver to Laravel.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging

import asyncpg

import state
from common import db
from common.command_status_queue import normalize_status
from common.trace_context import clear_trace_id
from metrics import MQTT_HANDLER_ERROR
from utils import MAX_PAYLOAD_SIZE, _extract_node_uid, _extract_zone_uid, _parse_json

from ._shared import normalize_node_event_type, resolve_zone_id_for_node_event
from .command_response import PreparedResponse, deliver_response, prepare_response
from .node_event import handle_node_event

logger = logging.getLogger(__name__)


def _decode(payload: bytes) -> dict:
    data = _parse_json(payload)
    if not isinstance(data, dict):
        return {}
    try:
        # JSONB cannot represent null bytes, lone surrogates or non-finite numbers.
        encoded = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        if b"\\u0000" in encoded:
            return {}
    except (ValueError, RecursionError):
        return {}
    return data


def _event_type(data: dict) -> str:
    return normalize_node_event_type(data.get("event_code") or data.get("event") or data.get("type"))


async def _needs_latch(topic: str) -> bool:
    """An identical legacy activation after contact release must latch again."""
    uid = _extract_node_uid(topic)
    zone_id = await resolve_zone_id_for_node_event(_extract_zone_uid(topic), uid)
    if not zone_id:
        return False
    rows = await db.fetch(
        """SELECT 1 FROM zone_estop_sources WHERE zone_id = $1 AND source_key = $2
           AND active AND type = 'EMERGENCY_STOP_ACTIVATED'""",
        zone_id, f"node:{uid}",
    )
    return not rows


async def _response_transition(conn, cmd_id: str, status: str) -> str | None:
    # Laravel may not have received the terminal outcome yet. The receipt is
    # authoritative for deduplication even while commands.status is still SENT.
    rows = await conn.fetch(
        "SELECT status FROM mqtt_inbox WHERE cmd_id = $1 AND outcome = 'queued'", cmd_id,
    )
    previous = {row["status"] for row in rows}
    if status in previous or (status == "ACK" and previous):
        return "ignored"
    if previous - {"ACK"}:
        return "uncertain"
    return None


async def _commit(topic: str, payload: bytes) -> tuple[PreparedResponse, int] | None:
    event = topic.endswith("/event")
    data = _decode(payload)
    cmd_id = data.get("cmd_id") if not event else None
    if not isinstance(cmd_id, str) or not cmd_id.strip() or len(cmd_id) > 128:
        cmd_id = None
    status = normalize_status(data.get("status")) if cmd_id else None
    event_id = data.get("event_id")
    stable_id = event and (type(event_id) is int or (isinstance(event_id, str) and bool(event_id.strip())))
    if stable_id:
        identity = json.dumps([data.get("boot_id"), data["event_id"], _event_type(data)]).encode()
    elif data:
        identity = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    else:
        identity = payload
    key = hashlib.sha256(topic.encode() + b"\0" + identity).hexdigest()
    delivery = None

    async with db.transaction() as conn:
        # A transaction lock cannot survive rollback or a killed process.
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 13))",
            "mqtt:response:" + cmd_id if cmd_id else "mqtt:topic:" + topic,
        )
        prior = await conn.fetchrow(
            "SELECT payload, outcome FROM mqtt_inbox WHERE message_key = $1", key,
        )
        if prior:
            ambiguous = event and (not stable_id or _decode(prior["payload"]) != data)
            outcome = prior["outcome"]
            # Only re-evaluate an activation. Replaying a release after a zone
            # mapping change could clear a newer stop.
            if event and _event_type(data) == "EMERGENCY_STOP_ACTIVATED":
                if outcome == "uncertain" or (ambiguous and await _needs_latch(topic)):
                    outcome = await handle_node_event(topic, payload, durable=True)
            await conn.execute(
                """UPDATE mqtt_inbox SET duplicates = duplicates + 1, outcome = $3,
                   last_seen_at = clock_timestamp(), ambiguous = ambiguous OR $2 WHERE message_key = $1""",
                key, ambiguous, outcome,
            )
            return None

        if not data:
            outcome = "rejected"
        elif event:
            outcome = await handle_node_event(topic, payload, durable=True)
        elif not cmd_id or not status:
            outcome = "rejected"
        else:
            outcome = await _response_transition(conn, cmd_id, status.value)
            if outcome is None:
                prepared = await prepare_response(topic, payload)
                if isinstance(prepared, PreparedResponse):
                    # Reserve time for immediate delivery. If this process dies,
                    # the ordinary retry worker will pick up the committed row.
                    pending_id = await conn.fetchval(
                        """INSERT INTO pending_status_updates(cmd_id, status, details, next_retry_at)
                           VALUES ($1, $2, $3, NOW() + INTERVAL '5 seconds')
                           ON CONFLICT (cmd_id, status) DO NOTHING RETURNING id""",
                        cmd_id, status.value, prepared.details,
                    )
                    if pending_id is not None:
                        delivery = prepared, pending_id
                    outcome = "queued"
                else:
                    outcome = prepared

        await conn.execute(
            """INSERT INTO mqtt_inbox(message_key, topic, payload, cmd_id, status, outcome)
               VALUES ($1, $2, $3, $4, $5, $6)""",
            key, topic, payload[:MAX_PAYLOAD_SIZE], cmd_id, status.value if status else None, outcome,
        )
    if outcome in {"rejected", "uncertain"}:
        logger.warning("MQTT inbox outcome=%s topic=%s key=%s", outcome, topic, key)
        MQTT_HANDLER_ERROR.labels(handler="inbox_" + outcome).inc()
    return delivery


async def receive(topic: str, payload: bytes) -> None:
    """Return only after commit. A DB outage leaves the broker's inflight slot occupied."""
    delay = 0.25
    try:
        while not state.shutdown_event.is_set():
            try:
                delivery = await _commit(topic, payload)
                break
            except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError):
                MQTT_HANDLER_ERROR.labels(handler="inbox_write").inc()
                logger.exception("MQTT inbox transaction failed, withholding PUBACK topic=%s", topic)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 5.0)
        else:
            raise asyncio.CancelledError
        if delivery is not None:
            try:
                await deliver_response(*delivery)
            except Exception:
                logger.exception("Post-commit status delivery interrupted cmd_id=%s", delivery[0].cmd_id)
    finally:
        clear_trace_id()
