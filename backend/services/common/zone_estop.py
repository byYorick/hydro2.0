"""Shared E-STOP admission at command ingress and immediately before MQTT."""
from collections.abc import Awaitable, Callable
from typing import Any

from common.db import fetch


async def operator_estop_active(
    zone_id: int, *, fetch_fn: Callable[..., Awaitable[Any]] | None = None,
    release_cmd_id: str | None = None, node_uid: str | None = None,
) -> bool:
    """An exit may cross the latch only for the current operator reservation."""
    query = fetch_fn or fetch
    if not release_cmd_id or not node_uid:
        rows = await query(
            "SELECT type FROM zone_estop_sources WHERE zone_id=$1 AND active LIMIT 1",
            int(zone_id),
        )
        return bool(rows)

    rows = await query(
        """WITH held AS (
               SELECT * FROM zone_estop_sources WHERE zone_id=$1 AND active
           )
           SELECT 1 FROM held WHERE NOT EXISTS (
               SELECT 1 FROM held op
               WHERE op.source_key='operator' AND NOT op.invalidated AND op.type='EMERGENCY_STOP_RELEASE_REQUESTED'
                 AND op.payload_json->'dispatch'->>'action'='release'
                 AND EXISTS (
                     SELECT 1 FROM jsonb_array_elements(op.payload_json->'dispatch'->'commands') AS command
                     WHERE command->>'cmd_id'=$2 AND command->>'node_uid'=$3
                       AND NOT (command ? 'error')
                 )
                 AND NOT EXISTS (
                     SELECT 1 FROM held other WHERE other.source_key <> 'operator'
                     AND (other.type <> 'EMERGENCY_STOP_RELEASED' OR other.source_key='node:'
                          OR other.event_id > op.event_id)
                 )
           ) LIMIT 1""",
        int(zone_id), release_cmd_id, node_uid,
    )
    return bool(rows)
