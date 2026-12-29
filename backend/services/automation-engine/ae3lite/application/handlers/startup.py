"""StartupHandler: probe hardware, чтение уровня чистого бака и маршрут в первый fill-stage."""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Any, Mapping

from ae3lite.application.dto.stage_outcome import StageOutcome
from ae3lite.application.handlers.base import BaseStageHandler, _utc_naive_dt
from ae3lite.domain.errors import TaskExecutionError

logger = logging.getLogger(__name__)

_STARTUP_MANUAL_HOLD_TIMEOUT_DEFAULT_SEC = 3600


def _topology_has_clean_fill(task: Any) -> bool:
    """Пакет без стадии clean_fill наполняет бак раствора сразу после probe."""
    from ae3lite.application.services.workflow_topology import default_topology_registry

    topology = str(getattr(task, "topology", "") or "").strip().lower()
    pack = default_topology_registry().try_pack(topology)
    if pack is None:
        return True
    return "clean_fill_start" in pack.stages


class StartupHandler(BaseStageHandler):
    """Обрабатывает stage ``startup``: probe, проверка уровня и условная маршрутизация."""

    async def run(
        self,
        *,
        task: Any,
        plan: Any,
        stage_def: Any,
        now: datetime,
    ) -> StageOutcome:
        try:
            await self._probe_irr_state(
                task=task, plan=plan, now=now, expected={"pump_main": False},
            )
        except TaskExecutionError as exc:
            if exc.code != "irr_state_mismatch" or "pump_main" not in str(exc):
                raise
            await self._run_startup_safety_stop(task=task, plan=plan, now=now)
            await self._probe_irr_state(
                task=task, plan=plan, now=now, expected={"pump_main": False},
            )
        # Successful probe — clear manual_to_auto reconcile flag (если был выставлен
        # SetControlModeUseCase). См. CONTROL_MODES_SPEC §6.3 / §9.7.
        await self._clear_manual_to_auto_reconcile_flag(task=task)
        runtime = self._require_runtime_plan(plan=plan)
        if str(getattr(runtime, "zone_workflow_phase", "") or "").strip().lower() == "ready":
            # A periodic diagnostics intent is routed through cycle_start for
            # compatibility.  When the persisted zone workflow is already
            # ready, restarting the fill pipeline would open the clean-water
            # path against a prepared/full solution tank.  It would also have
            # no valid water baseline scoped to the new task.  Treat the
            # startup task as an idempotent readiness check; solution renewal
            # belongs to the explicit solution_change workflow.
            logger.info(
                "startup: zone workflow already ready; completing idempotently "
                "zone_id=%s task_id=%s",
                task.zone_id,
                getattr(task, "id", None),
            )
            return StageOutcome(kind="transition", next_stage="complete_ready")
        if not _topology_has_clean_fill(task):
            return StageOutcome(kind="transition", next_stage="solution_fill_start")

        clean_max = await self._read_level(
            task=task,
            zone_id=task.zone_id,
            labels=runtime.clean_max_sensor_labels,
            threshold=runtime.level_switch_on_threshold,
            telemetry_max_age_sec=int(runtime.telemetry_max_age_sec),
            unavailable_error="two_tank_clean_level_unavailable",
            stale_error="two_tank_clean_level_stale",
        )
        pending_manual_step = str(getattr(task.workflow, "pending_manual_step", "") or "")
        control_mode = str(getattr(task.workflow, "control_mode", "") or "auto").strip().lower()

        if control_mode in ("manual", "semi"):
            self._enforce_startup_manual_hold_deadline(task=task, runtime=runtime, now=now)
            if clean_max["is_triggered"] and pending_manual_step == "solution_fill_start":
                await self._check_sensor_consistency(
                    task=task,
                    runtime=runtime,
                    min_labels_key="clean_min_sensor_labels",
                    min_unavailable_error="two_tank_clean_min_level_unavailable",
                    min_stale_error="two_tank_clean_min_level_stale",
                )
                return StageOutcome(kind="transition", next_stage="solution_fill_start")
            # (b) force: agronomist явно пропускает clean_max guard. Без sensor
            # consistency check — кнопка уже эквивалентна "я знаю что делаю".
            # См. CONTROL_MODES_SPEC §5.1.
            if pending_manual_step == "force_solution_fill_start" and control_mode == "manual":
                logger.warning(
                    "startup: force_solution_fill_start от agronomist в manual zone_id=%s clean_max_is_triggered=%s",
                    task.zone_id,
                    bool(clean_max["is_triggered"]),
                )
                return StageOutcome(kind="transition", next_stage="solution_fill_start")
            if not clean_max["is_triggered"] and pending_manual_step == "clean_fill_start":
                return StageOutcome(
                    kind="transition",
                    next_stage="clean_fill_start",
                    clean_fill_cycle=1,
                )
            return StageOutcome(
                kind="poll",
                due_delay_sec=int(runtime.level_poll_interval_sec),
            )

        if clean_max["is_triggered"]:
            # Бак чистой воды полон: проверить согласованность и перейти к solution fill
            await self._check_sensor_consistency(
                task=task,
                runtime=runtime,
                min_labels_key="clean_min_sensor_labels",
                min_unavailable_error="two_tank_clean_min_level_unavailable",
                min_stale_error="two_tank_clean_min_level_stale",
            )
            return StageOutcome(kind="transition", next_stage="solution_fill_start")

        # Бак чистой воды не заполнен: запустить цикл clean fill
        return StageOutcome(
            kind="transition",
            next_stage="clean_fill_start",
            clean_fill_cycle=1,
        )

    def _resolve_startup_manual_hold_timeout_sec(self, *, runtime: Any) -> int:
        raw = getattr(runtime, "startup_manual_hold_timeout_sec", None)
        if raw is None:
            raw = os.getenv(
                "AE_STARTUP_MANUAL_HOLD_TIMEOUT_SEC",
                str(_STARTUP_MANUAL_HOLD_TIMEOUT_DEFAULT_SEC),
            )
        try:
            return max(1, int(raw))
        except (TypeError, ValueError) as exc:
            raise TaskExecutionError(
                "startup_manual_hold_timeout_invalid",
                "Некорректное значение startup manual hold timeout.",
            ) from exc

    def _enforce_startup_manual_hold_deadline(self, *, task: Any, runtime: Any, now: datetime) -> None:
        deadline = getattr(task.workflow, "stage_deadline_at", None)
        if isinstance(deadline, datetime) and self._deadline_reached(now=now, deadline=deadline):
            raise TaskExecutionError(
                "startup_manual_hold_timeout",
                "Превышено время ожидания оператора на этапе startup.",
            )

        entered = getattr(task.workflow, "stage_entered_at", None)
        if not isinstance(entered, datetime):
            raise TaskExecutionError(
                "startup_manual_hold_deadline_missing",
                "Отсутствует stage_entered_at для manual/semi startup hold.",
            )

        timeout_sec = self._resolve_startup_manual_hold_timeout_sec(runtime=runtime)
        elapsed = (_utc_naive_dt(now) - _utc_naive_dt(entered)).total_seconds()
        if elapsed >= timeout_sec:
            raise TaskExecutionError(
                "startup_manual_hold_timeout",
                "Превышено время ожидания оператора на этапе startup.",
            )

    async def _run_startup_safety_stop(self, *, task: Any, plan: Any, now: datetime) -> None:
        safety_plan = tuple(plan.named_plans.get("solution_fill_stop", ()))
        if not safety_plan:
            safety_plan = tuple(plan.named_plans.get("clean_fill_stop", ()))
        if not safety_plan:
            raise TaskExecutionError(
                "irr_state_mismatch",
                "Состояние IRR-ноды по pump_main не совпало, и safety stop plan не настроен",
            )

        await self._run_command_batch_checked(
            task=task,
            commands=safety_plan,
            now=now,
        )

    async def _clear_manual_to_auto_reconcile_flag(self, *, task: Any) -> None:
        """Очищает `zones.settings.manual_to_auto_reconcile_pending` после
        successful probe в startup. См. CONTROL_MODES_SPEC.md §6.3 / §9.7.

        Best-effort: если запись не удалась — не блокируем стартап, только
        warning. Флаг чисто диагностический (UI badge), он не управляет
        runtime поведением.
        """
        try:
            from common.db import execute  # local import to keep handler module light

            await execute(
                """
                UPDATE zones
                SET settings = COALESCE(settings, '{}'::jsonb) - 'manual_to_auto_reconcile_pending'
                                                              - 'manual_to_auto_reconcile_requested_at',
                    updated_at = NOW()
                WHERE id = $1
                  AND settings ? 'manual_to_auto_reconcile_pending'
                """,
                int(getattr(task, "zone_id", 0) or 0),
            )
        except Exception:
            logger.warning(
                "AE3 startup: не смог очистить manual_to_auto_reconcile_pending для zone_id=%s",
                int(getattr(task, "zone_id", 0) or 0),
                exc_info=True,
            )
