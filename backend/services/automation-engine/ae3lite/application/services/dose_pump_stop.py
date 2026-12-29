"""Остановка дозирующих насосов ph/ec после отмены или прерывания дозы.

У прошивки нет отдельной команды stop. Контракт остановки: ``run_pump`` с
``duration_ms=0`` гасит канал и возвращает DONE. Повтор безопасен.
Узел со старой прошивкой отвечает INVALID: publish-only не ждёт terminal,
поэтому отмена не зацикливается, а импульс на старом узле кончается таймером
``max_duration_ms`` (обычно 60 с).
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Mapping

from ae3lite.domain.entities.planned_command import PlannedCommand

logger = logging.getLogger(__name__)

DOSE_NODE_TYPES = frozenset({"ph", "ec"})


async def load_dose_pump_actuators(*, zone_id: int) -> tuple[Mapping[str, Any], ...]:
    from common.db import fetch

    rows = await fetch(
        """
        SELECT
            n.uid AS node_uid,
            LOWER(COALESCE(n.type, '')) AS node_type,
            LOWER(TRIM(COALESCE(nc.channel, ''))) AS channel
        FROM nodes n
        JOIN node_channels nc ON nc.node_id = n.id
        WHERE n.zone_id = $1
          AND LOWER(COALESCE(n.type, '')) IN ('ph', 'ec')
          AND UPPER(TRIM(COALESCE(nc.type, ''))) IN ('ACTUATOR', 'SERVICE')
          AND COALESCE(nc.is_active, TRUE) = TRUE
        ORDER BY n.id ASC, nc.id ASC
        """,
        zone_id,
    )
    out: list[dict[str, Any]] = []
    for row in rows or ():
        node_uid = str(row.get("node_uid") or "").strip()
        channel = str(row.get("channel") or "").strip().lower()
        node_type = str(row.get("node_type") or "").strip().lower()
        if not node_uid or not channel or node_type not in DOSE_NODE_TYPES:
            continue
        out.append({"node_uid": node_uid, "node_type": node_type, "channel": channel})
    return tuple(out)


def build_dose_pump_stop_commands(
    actuators: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]],
    *,
    planner_step_prefix: str = "dose_pump_stop",
) -> tuple[PlannedCommand, ...]:
    commands: list[PlannedCommand] = []
    seen: set[tuple[str, str]] = set()
    for actuator in actuators:
        node_uid = str(actuator.get("node_uid") or "").strip()
        channel = str(actuator.get("channel") or "").strip().lower()
        node_type = str(actuator.get("node_type") or "").strip().lower()
        if not node_uid or not channel or node_type not in DOSE_NODE_TYPES:
            continue
        pair = (node_uid, channel)
        if pair in seen:
            continue
        seen.add(pair)
        commands.append(
            PlannedCommand(
                step_no=len(commands) + 1,
                node_uid=node_uid,
                channel=channel,
                planner_step=f"{planner_step_prefix}:{len(commands) + 1}:{channel}"[:160],
                payload={
                    "cmd": "run_pump",
                    "params": {"duration_ms": 0},
                    "allow_no_effect": True,
                    "dedupe_bypass": True,
                    "_ae3_fail_safe": True,
                },
            )
        )
    return tuple(commands)


async def attempt_dose_pump_stop(
    *,
    task: Any,
    now: datetime,
    command_gateway: Any,
    actuators: tuple[Mapping[str, Any], ...] | None = None,
) -> bool:
    """Публикует stop дозирующих насосов. True, если публикация принята или насосов нет."""
    if command_gateway is None or not callable(getattr(command_gateway, "run_publish_only_batch", None)):
        return False
    if actuators is None:
        try:
            actuators = await load_dose_pump_actuators(zone_id=int(task.zone_id))
        except Exception:
            logger.warning(
                "AE3 dose stop: не удалось загрузить насосы zone_id=%s task_id=%s",
                getattr(task, "zone_id", None),
                getattr(task, "id", None),
                exc_info=True,
            )
            return False
    commands = build_dose_pump_stop_commands(actuators)
    if not commands:
        return True
    try:
        result = await command_gateway.run_publish_only_batch(task=task, commands=commands, now=now)
    except Exception:
        logger.warning(
            "AE3 dose stop: публикация не удалась task_id=%s",
            getattr(task, "id", None),
            exc_info=True,
        )
        return False
    return bool(result.get("success"))
