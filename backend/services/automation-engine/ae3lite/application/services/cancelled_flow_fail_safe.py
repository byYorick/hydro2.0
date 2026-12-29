"""Fail-safe остановка flow-path после внешней отмены задачи.

Laravel помечает ae_tasks как cancelled и не публикует stop. Если задача уже
вернулась в pending между тиками, worker её больше не исполняет, а клапаны и
насос могут оставаться включёнными. Этот проход закрывает разрыв: publish-only
OFF через history-logger, затем откат workflow_phase. Повтор безопасен:
маркер пишется только после принятой публикации, OFF идемпотентен.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from ae3lite.application.handlers.flow_path_guard import (
    should_fail_safe_shutdown_on_task_fail,
)
from ae3lite.domain.services.workflow_failure_rollback import (
    resolve_workflow_phase_after_task_failure,
)
from ae3lite.domain.services.workflow_state_sync import (
    WorkflowStateSyncError,
    upsert_workflow_phase_strict,
)

logger = logging.getLogger(__name__)

CANCELLED_FLOW_FAIL_SAFE_EVENT = "AE_CANCELLED_FLOW_FAIL_SAFE"
_LOOKBACK_SEC = 86400


async def reconcile_cancelled_flow_tasks(
    *,
    task_repository: Any,
    lease_repository: Any,
    command_gateway: Any,
    workflow_repository: Any | None,
    now: datetime,
    inflight_task_ids: frozenset[int] | None = None,
    limit: int = 16,
) -> int:
    """Останавливает оборудование отменённых flow-path задач. Возвращает число обработанных."""
    list_cancelled = getattr(task_repository, "list_cancelled_flow_tasks_for_fail_safe", None)
    if not callable(list_cancelled):
        return 0

    tasks = await list_cancelled(now=now, lookback_sec=_LOOKBACK_SEC, limit=limit)
    inflight = inflight_task_ids or frozenset()
    handled = 0
    for task in tasks:
        task_id = int(getattr(task, "id", 0) or 0)
        if task_id in inflight:
            continue
        if str(getattr(task, "status", "") or "").strip().lower() != "cancelled":
            continue
        dose_step = _dose_step(task)
        if dose_step:
            stopped = await _publish_dose_stop(task=task, now=now, command_gateway=command_gateway)
            if not stopped:
                continue
        if not should_fail_safe_shutdown_on_task_fail(task):
            if dose_step:
                await _release_lease_if_owned(task=task, lease_repository=lease_repository)
                await _rollback_workflow(
                    task=task,
                    task_repository=task_repository,
                    workflow_repository=workflow_repository,
                    now=now,
                )
                await _mark_handled(task=task, outcome="dose_stopped")
                handled += 1
                continue
            await _mark_handled(task=task, outcome="skipped_not_flow")
            handled += 1
            continue
        published = await _publish_fail_safe(task=task, now=now, command_gateway=command_gateway)
        if not published:
            continue
        await _release_lease_if_owned(task=task, lease_repository=lease_repository)
        await _rollback_workflow(
            task=task,
            task_repository=task_repository,
            workflow_repository=workflow_repository,
            now=now,
        )
        await _mark_handled(task=task, outcome="published")
        handled += 1
    return handled


def _dose_step(task: Any) -> str:
    from ae3lite.application.handlers.flow_path_guard import CORRECTION_DOSE_STEPS

    correction = getattr(task, "correction", None)
    step = str(getattr(correction, "corr_step", "") or "").strip().lower()
    return step if step in CORRECTION_DOSE_STEPS else ""


async def _publish_dose_stop(*, task: Any, now: datetime, command_gateway: Any) -> bool:
    from ae3lite.application.services.dose_pump_stop import attempt_dose_pump_stop

    return await attempt_dose_pump_stop(task=task, now=now, command_gateway=command_gateway)


async def _publish_fail_safe(*, task: Any, now: datetime, command_gateway: Any) -> bool:
    from ae3lite.application.services.correction_interrupt_safety import (
        attempt_task_fail_safe_shutdown,
    )

    try:
        result = await attempt_task_fail_safe_shutdown(
            task=task,
            now=now,
            command_gateway=command_gateway,
            snapshot_actuators=None,
            planner_step_prefix="cancelled_task_fail_safe",
        )
    except Exception:
        logger.warning(
            "AE3 cancelled fail-safe: исключение task_id=%s zone_id=%s",
            getattr(task, "id", None),
            getattr(task, "zone_id", None),
            exc_info=True,
        )
        return False
    if not result.attempted:
        reason = str(result.reason or "")
        # Нет актуаторов или неподдерживаемая topology: повторять stop бессмысленно.
        if reason.startswith("unsupported_topology:") or reason in {
            "no_fail_safe_actuators",
            "no_irrig_actuators",
        }:
            logger.info(
                "AE3 cancelled fail-safe: нечего останавливать task_id=%s reason=%s",
                getattr(task, "id", None),
                reason,
            )
            return True
        logger.warning(
            "AE3 cancelled fail-safe: не выполнено task_id=%s reason=%s",
            getattr(task, "id", None),
            reason,
        )
        return False
    if result.success or str(result.reason or "") == "publish_accepted_unconfirmed":
        return True
    logger.warning(
        "AE3 cancelled fail-safe: публикация не принята task_id=%s reason=%s",
        getattr(task, "id", None),
        result.reason,
    )
    return False


async def _release_lease_if_owned(*, task: Any, lease_repository: Any) -> None:
    release = getattr(lease_repository, "release", None)
    owner = str(getattr(task, "claimed_by", "") or "").strip()
    generation = int(getattr(task, "claim_generation", 0) or 0)
    if not callable(release) or not owner or generation <= 0:
        return
    try:
        await release(
            zone_id=int(task.zone_id),
            owner=owner,
            claim_generation=generation,
        )
    except Exception:
        logger.warning(
            "AE3 cancelled fail-safe: не удалось отпустить lease task_id=%s zone_id=%s",
            getattr(task, "id", None),
            getattr(task, "zone_id", None),
            exc_info=True,
        )


async def _rollback_workflow(
    *,
    task: Any,
    task_repository: Any,
    workflow_repository: Any | None,
    now: datetime,
) -> None:
    if workflow_repository is None:
        return
    get_active = getattr(task_repository, "get_active_for_zone", None)
    if callable(get_active):
        active = await get_active(zone_id=int(task.zone_id))
        if active is not None and int(getattr(active, "id", 0) or 0) != int(getattr(task, "id", 0) or 0):
            logger.info(
                "AE3 cancelled fail-safe: workflow не откатываем, зона уже занята task_id=%s active_task_id=%s",
                getattr(task, "id", None),
                getattr(active, "id", None),
            )
            return
    rollback_phase = resolve_workflow_phase_after_task_failure(task)
    try:
        await upsert_workflow_phase_strict(
            workflow_repository,
            zone_id=int(task.zone_id),
            workflow_phase=rollback_phase,
            payload={
                "ae3_cycle_start_stage": str(getattr(task, "current_stage", "") or ""),
                "ae3_failure_rollback": True,
                "ae3_cancelled_task_id": int(getattr(task, "id", 0) or 0) or None,
            },
            scheduler_task_id=None,
            now=now,
        )
    except WorkflowStateSyncError:
        logger.warning(
            "AE3 cancelled fail-safe: откат workflow не записан task_id=%s zone_id=%s",
            getattr(task, "id", None),
            getattr(task, "zone_id", None),
            exc_info=True,
        )
    except Exception:
        logger.warning(
            "AE3 cancelled fail-safe: откат workflow завершился ошибкой task_id=%s",
            getattr(task, "id", None),
            exc_info=True,
        )


async def _mark_handled(*, task: Any, outcome: str) -> None:
    from common.db import create_zone_event

    try:
        await create_zone_event(
            int(task.zone_id),
            CANCELLED_FLOW_FAIL_SAFE_EVENT,
            {
                "task_id": int(getattr(task, "id", 0) or 0),
                "stage": str(getattr(task, "current_stage", "") or ""),
                "outcome": outcome,
                "error_code": str(getattr(task, "error_code", "") or ""),
            },
        )
    except Exception:
        logger.warning(
            "AE3 cancelled fail-safe: маркер не записан task_id=%s",
            getattr(task, "id", None),
            exc_info=True,
        )
