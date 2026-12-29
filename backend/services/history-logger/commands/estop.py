"""Transactional operator STOP delivery. Never replay a release or activation of outputs."""

from __future__ import annotations

import asyncio
import logging

from fastapi import HTTPException

from command_service import NodeSecretResolutionError, _create_command_payload, _resolve_node_secret
from common.commands import mark_command_send_failed
from common.db import fetch

from .dispatch import _try_claim_cmd_for_publish
from .drain import _abandon_non_republishable_command
from .publisher import publish_command_with_retry
from .resolution import resolve_effective_gh_uid, resolve_zone_uid_for_command_publish

logger = logging.getLogger(__name__)
_POLL_SECONDS = 0.25
_CONCURRENCY = 2


async def _current_target(cmd_id: str) -> tuple[int, int, str] | None:
    # A new activation always reserves fresh UUIDs. Check the original UID as
    # well as the database id, even if a node has moved since the HTTP request.
    rows = await fetch(
        """
        SELECT c.zone_id, c.node_id, n.uid
        FROM commands c
        JOIN nodes n ON n.id = c.node_id AND n.zone_id = c.zone_id
        JOIN zone_estop_sources s ON s.zone_id = c.zone_id AND s.source_key = 'operator'
        WHERE c.cmd_id = $1 AND c.source = 'operator_estop' AND c.status = 'QUEUED'
          AND c.cmd = 'enter_safe_mode' AND c.channel = 'system' AND c.params = '{}'::jsonb
          AND s.active AND s.type = 'EMERGENCY_STOP_ACTIVATED'
          AND s.payload_json->'dispatch'->>'action' = 'engage'
          AND s.payload_json->'dispatch'->'commands' @> jsonb_build_array(
              jsonb_build_object('cmd_id', c.cmd_id, 'node_id', c.node_id, 'node_uid', n.uid))
        """,
        cmd_id,
    )
    if len(rows) != 1 or not rows[0]["uid"]:
        return None
    row = rows[0]
    return row["zone_id"], row["node_id"], row["uid"]


async def _dispatch_stop(cmd_id: str) -> bool:
    async with _try_claim_cmd_for_publish(cmd_id) as claimed:
        if not claimed:
            # Busy in another worker or the shared pool is at capacity.
            return False
        try:
            target = await _current_target(cmd_id)
            if target is None:
                await _abandon_non_republishable_command(cmd_id=cmd_id, reason="stale_operator_stop")
                return True
            zone_id, node_id, node_uid = target

            async def check_reservation() -> None:
                if await _current_target(cmd_id) != target:
                    await _abandon_non_republishable_command(cmd_id=cmd_id, reason="stale_operator_stop")
                    raise HTTPException(status_code=409, detail="STOP reservation superseded")

            gh_uid = await resolve_effective_gh_uid(zone_id, None)
            zone_uid = await resolve_zone_uid_for_command_publish(zone_id)
            secret = await _resolve_node_secret(node_uid=node_uid, node_id=node_id, zone_id=zone_id)
            payload = _create_command_payload(
                node_uid=node_uid, secret=secret, cmd_id=cmd_id, cmd="enter_safe_mode", params={},
            )
            await publish_command_with_retry(
                payload=payload, cmd_id=cmd_id, cmd_name="enter_safe_mode", channel="system",
                zone_id=zone_id, node_uid=node_uid, effective_gh_uid=gh_uid, zone_uid=zone_uid,
                check_reservation=check_reservation,
            )
        except NodeSecretResolutionError as exc:
            if exc.__cause__ is not None:
                raise  # Database error. Leave the job available after recovery.
            await mark_command_send_failed(cmd_id, "operator_stop_signing_unavailable")
            logger.exception("Cannot sign operator STOP cmd_id=%s", cmd_id)
        except HTTPException as exc:
            # The normal publisher already records transport failure. Also
            # surface target/route failures without overwriting a late DONE.
            await mark_command_send_failed(cmd_id, f"operator_stop_http_{exc.status_code}")
            logger.exception("Operator STOP failed cmd_id=%s", cmd_id)
        return True


async def _deliver(cmd_id: str) -> None:
    try:
        if not await _dispatch_stop(cmd_id):
            await asyncio.sleep(_POLL_SECONDS)
    except Exception:
        # Infrastructure failure before dispatch. QUEUED survives a restart.
        logger.exception("Operator STOP delivery interrupted cmd_id=%s", cmd_id)
        await asyncio.sleep(_POLL_SECONDS)


async def operator_stop_worker(shutdown_event: asyncio.Event) -> None:
    """Refill a slot as soon as it is free, even while another PUBACK is delayed."""
    pending: dict[str, asyncio.Task] = {}
    cursor = 0
    try:
        while not shutdown_event.is_set():
            pending = {key: task for key, task in pending.items() if not task.done()}
            if len(pending) < _CONCURRENCY:
                try:
                    rows = await fetch(
                        """
                        SELECT id, cmd_id FROM commands
                        WHERE source = 'operator_estop' AND status = 'QUEUED'
                          AND id > $1 AND NOT (cmd_id = ANY($2::varchar[]))
                        ORDER BY id LIMIT $3
                        """,
                        cursor, list(pending), _CONCURRENCY - len(pending),
                    )
                except Exception:
                    logger.exception("Operator STOP queue unavailable")
                    rows = []
                if not rows:
                    cursor = 0
                for row in rows:
                    cursor = row["id"]
                    cmd_id = row["cmd_id"]
                    if cmd_id not in pending:
                        pending[cmd_id] = asyncio.create_task(_deliver(cmd_id))
            if pending:
                await asyncio.wait(
                    pending.values(), timeout=_POLL_SECONDS, return_when=asyncio.FIRST_COMPLETED,
                )
            else:
                try:
                    await asyncio.wait_for(shutdown_event.wait(), timeout=_POLL_SECONDS)
                except asyncio.TimeoutError:
                    pass
    finally:
        for task in pending.values():
            task.cancel()
        await asyncio.gather(*pending.values(), return_exceptions=True)
