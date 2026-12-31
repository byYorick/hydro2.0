"""PgAeCommandRepository authority: explicit collaborators and invocation context."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional

from ae3lite.domain.errors import CommandNotPublished, CommandPublishError


@dataclass(frozen=True)
class CommandPersistenceAuthorityPorts:
    global_get_pool: Callable[..., Any]


class CommandPersistenceAuthority:
    def __init__(self, ports: CommandPersistenceAuthorityPorts) -> None:
        self._ports = ports

    async def claim_token_holds_task(
        self,
        conn: Any,
        *,
        task_id: int,
        owner: Optional[str],
        claim_generation: Optional[int],
        payload: Mapping[str, Any] | None = None,
    ) -> bool:
        """True, если token ещё держит задачу. owner=None — repository-only allocation.

        Совпадение строки до HTTP к history-logger не является MQTT fencing.
        """
        normalized_owner = str(owner or "").strip()
        if owner is None:
            return True
        if claim_generation is None:
            return False
        data = payload or {}
        safe_off = (
            data.get("_ae3_fail_safe") is True
            and data.get("cmd") == "set_relay"
            and isinstance(data.get("params"), Mapping)
            and data["params"].get("state") is False
        )
        row = await conn.fetchrow(
            """
            SELECT 1 FROM ae_tasks t
            WHERE t.id = $1 AND (
                (t.claimed_by = $2 AND t.claim_generation = $3
                 AND t.status IN ('claimed', 'running', 'waiting_command'))
                OR ($4 AND t.status IN ('failed', 'cancelled', 'completed')
                    AND NOT EXISTS (
                        SELECT 1 FROM ae_tasks active
                        WHERE active.zone_id = t.zone_id AND active.id <> t.id
                          AND active.status IN ('pending', 'claimed', 'running', 'waiting_command')
                    ))
            )
            """,
            int(task_id),
            normalized_owner,
            int(claim_generation),
            safe_off,
        )
        return row is not None

    async def assert_publish_authority(self, *, task_id, owner, claim_generation, payload):
        """Последняя локальная проверка перед HTTP; транзакция не держится во время сети."""
        pool = await self._ports.global_get_pool()
        async with pool.acquire() as conn:
            if not await self.claim_token_holds_task(
                conn,
                task_id=task_id,
                owner=owner,
                claim_generation=claim_generation,
                payload=payload,
            ):
                raise CommandPublishError(f"claim_ownership_lost: task={task_id}")

    async def set_dose_reservation(
        self, *, task_id: int, owner: str, claim_generation: int, ae_command_id: int,
        cmd_id: str, reserved: bool,
    ) -> None:
        """Commit before HTTP. Only an explicit pre-send refusal can release the reservation."""
        pool = await self._ports.global_get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                current = await conn.fetchval(
                    """
                    SELECT zone_id FROM ae_tasks
                    WHERE id = $1 AND claimed_by = $2 AND claim_generation = $3
                      AND status IN ('claimed', 'running', 'waiting_command')
                    FOR UPDATE
                    """,
                    task_id, owner, claim_generation,
                )
                if not owner or current is None:
                    raise CommandPublishError(f"claim_ownership_lost: task={task_id}")
                # The locked active task serializes all sends for this zone. A new task
                # or a different planner_step must not bypass an unresolved physical effect.
                if reserved and await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM ae_commands c JOIN ae_tasks t ON t.id = c.task_id
                        WHERE t.zone_id = $1 AND c.id <> $2
                          AND lower(btrim(c.payload->>'cmd')) = 'dose'
                          AND ((c.publish_status IN ('published_unconfirmed', 'accepted')
                                AND c.terminal_status IS NULL)
                               OR c.payload->'_ae3_dose_receipt'->>'basis' = 'unknown')
                    )
                    """,
                    current, ae_command_id,
                ):
                    raise CommandNotPublished(f"dose_outcome_unknown: zone={current}")
                changed = await conn.fetchval(
                    """
                    UPDATE ae_commands SET publish_status = $5, updated_at = NOW()
                    WHERE id = $1 AND task_id = $2 AND payload->>'cmd_id' = $3
                      AND lower(btrim(payload->>'cmd')) = 'dose'
                      AND publish_status = $4 AND external_id IS NULL AND terminal_status IS NULL
                    RETURNING id
                    """,
                    ae_command_id, task_id, cmd_id,
                    "pending" if reserved else "published_unconfirmed",
                    "published_unconfirmed" if reserved else "pending",
                )
                if changed is None:
                    raise CommandPublishError(f"dose_reservation_conflict: ae_command={ae_command_id}")
                if reserved and not await self._dose_calibration_valid(conn, current, ae_command_id):
                    # Roll back the reservation. There was no HTTP attempt or physical effect.
                    raise CommandNotPublished(f"dose_calibration_invalid: ae_command={ae_command_id}")

    @staticmethod
    async def _dose_calibration_valid(conn: Any, zone_id: int, ae_command_id: int) -> bool:
        # Select the current version *before* comparing its ID, so a newer calibration
        # supersedes an older one even when both remain active with identical rates.
        # Only the task and command are locked. The AE runtime role can read but
        # cannot lock configuration rows. Use a fresh snapshot after reservation.
        return await conn.fetchval(
            """
            WITH current_pump AS (
                SELECT c.payload->'_ae3_dose_context' AS context,
                       c.payload->'params'->'duration_ms' AS duration,
                       nc.config->>'ml_per_second' AS node_rate,
                       nc.id AS channel_id, p.id, p.ml_per_sec, p.component, p.valid_to
                FROM ae_commands c
                JOIN nodes n ON n.zone_id = $1 AND n.uid = c.node_uid
                JOIN node_channels nc ON nc.node_id = n.id AND lower(nc.channel) = c.channel
                JOIN pump_calibrations p ON p.node_channel_id = nc.id
                WHERE c.id = $2 AND COALESCE(nc.is_active, TRUE)
                  AND upper(btrim(nc.type)) IN ('ACTUATOR', 'SERVICE')
                  AND p.is_active AND p.valid_from <= statement_timestamp()
                  AND (p.valid_to IS NULL OR p.valid_to > statement_timestamp())
                ORDER BY p.valid_from DESC, p.id DESC
                LIMIT 1
            )
            SELECT EXISTS (
                SELECT 1 FROM current_pump
                WHERE context @> jsonb_build_object(
                    'pump_calibration_id', id, 'node_channel_id', channel_id,
                    'ml_per_sec', ml_per_sec, 'calibration_component', component
                )
                  AND ml_per_sec > 0
                  AND CASE WHEN node_rate IS NULL THEN context->>'node_ml_per_second' IS NULL
                           WHEN pg_input_is_valid(node_rate, 'double precision')
                           THEN to_jsonb(node_rate::double precision) = context->'node_ml_per_second'
                           ELSE FALSE END
                  AND CASE WHEN jsonb_typeof(duration) = 'number' AND duration::text ~ '^[1-9][0-9]*$'
                           THEN valid_to IS NULL OR
                                valid_to > clock_timestamp() + duration::text::double precision * INTERVAL '1 ms'
                           ELSE FALSE END
            )
            """,
            zone_id, ae_command_id,
        )
