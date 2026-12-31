"""Unit tests for CorrectionHandler (8-step state machine).

Steps:
 1. corr_activate   → sends activate command → corr_wait_stable
 2. corr_wait_stable → corr_check (immediate)
 3. corr_check within tolerance → exit_correction (success)
 4. corr_check max attempts exceeded → exit_correction (fail)
 5. corr_dose_ec → issues EC pulse → corr_wait_ec
 6. corr_wait_ec observes response → corr_check
 7. corr_wait_ph observes response → corr_check (attempt+1, dose plan cleared)
 8. corr_deactivate (activated_here=True) → corr_done → exit_correction
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import math
import pytest
from prometheus_client import REGISTRY

from _test_support_runtime_plan import make_runtime_plan
from ae3_preflight_helpers import patch_fetch_zone_nodes_diagnostics
from ae3lite.application.handlers.correction import CorrectionHandler
from ae3lite.application.dto.stage_outcome import StageOutcome
from ae3lite.application.services.correction_observation_reader import ObservationWindow
from ae3lite.domain.entities.automation_task import AutomationTask
from ae3lite.domain.entities.planned_command import PlannedCommand
from ae3lite.domain.entities.workflow_state import CorrectionState
from ae3lite.domain.errors import TaskExecutionError
from ae3lite.domain.services.correction_planner import DosePlan


NOW = datetime(2026, 3, 7, 12, 0, 0, tzinfo=timezone.utc)

RUNTIME = {
    "telemetry_max_age_sec": 10,
    "solution_max_sensor_labels": ["level_solution_max"],
    "solution_min_sensor_labels": ["level_solution_min"],
    "level_switch_on_threshold": 0.5,
    "target_ph": 6.0,
    "target_ec": 2.0,
    "target_ec_prepare": 2.0,
    "npk_ec_share": 1.0,
    "prepare_tolerance": {"ph_pct": 15.0, "ec_pct": 25.0},
    "process_calibrations": {
        "solution_fill": {
            "ec_gain_per_ml": 0.2,
            "ph_up_gain_per_ml": 0.2,
            "ph_down_gain_per_ml": 0.2,
            "ph_per_ec_ml": 0.0,
            "transport_delay_sec": 6,
            "settle_sec": 4,
            "meta": {
                "observe": {
                    "telemetry_period_sec": 2,
                    "window_min_samples": 3,
                    "decision_window_sec": 6,
                    "observe_poll_sec": 2,
                    "min_effect_fraction": 0.25,
                    "stability_max_slope": 0.2,
                    "no_effect_consecutive_limit": 3,
                }
            },
        },
        "tank_recirc": {
            "ec_gain_per_ml": 0.2,
            "ph_up_gain_per_ml": 0.2,
            "ph_down_gain_per_ml": 0.2,
            "ph_per_ec_ml": 0.0,
            "transport_delay_sec": 6,
            "settle_sec": 4,
            "meta": {
                "observe": {
                    "telemetry_period_sec": 2,
                    "window_min_samples": 3,
                    "decision_window_sec": 6,
                    "observe_poll_sec": 2,
                    "min_effect_fraction": 0.25,
                    "stability_max_slope": 0.2,
                    "no_effect_consecutive_limit": 3,
                }
            },
        },
    },
    "pid_state": {},
    "correction": {
        "max_ec_correction_attempts": 5,
        "max_ph_correction_attempts": 5,
        "prepare_recirculation_max_correction_attempts": 20,
        # Phase 3.1 / B-5e: retry delays now required (no Python defaults).
        # Tests overriding individual delays still work — these are the baseline.
        "telemetry_stale_retry_sec": 30,
        "decision_window_retry_sec": 30,
        "low_water_retry_sec": 60,
        "stabilization_sec": 60,
        "controllers": {
            "ec": {
                "telemetry_period_sec": 2,
                "window_min_samples": 3,
                "min_effect_fraction": 0.25,
                "stability_max_slope": 0.2,
            },
            "ph": {
                "telemetry_period_sec": 2,
                "window_min_samples": 3,
                "min_effect_fraction": 0.25,
                "stability_max_slope": 0.2,
            },
        },
        "actuators": {
            "ec": {"node_uid": "ec-node", "channel": "ec_pump"},
            "ph_up": {"node_uid": "ph-node", "channel": "ph_up_pump"},
            "ph_down": None,
        },
    },
}

_SENSOR_CMD = PlannedCommand(step_no=1, node_uid="sensor-1", channel="sensor_mode",
                              payload={"cmd": "activate_sensor_mode", "params": {}})


def _make_task(
    *,
    corr: CorrectionState,
    current_stage: str = "solution_fill_check",
    workflow_phase: str = "tank_filling",
    stage_deadline_at: datetime | None = None,
    stage_retry_count: int = 0,
    task_type: str = "cycle_start",
    control_mode: str = "auto",
) -> AutomationTask:
    return AutomationTask.from_row({
        "id": 6, "zone_id": 60, "task_type": task_type, "status": "running",
        "idempotency_key": "k6", "scheduled_for": NOW, "due_at": NOW,
        "claimed_by": "w1", "claimed_at": NOW, "error_code": None, "error_message": None,
        "created_at": NOW, "updated_at": NOW, "completed_at": None,
        "topology": "two_tank", "intent_source": None, "intent_trigger": None,
        "intent_id": None, "intent_meta": {},
        "current_stage": current_stage, "workflow_phase": workflow_phase,
        "stage_deadline_at": stage_deadline_at, "stage_retry_count": stage_retry_count,
        "stage_entered_at": None, "clean_fill_cycle": 1,
        "control_mode_snapshot": control_mode,
        # Correction state fields
        "corr_step": corr.corr_step,
        "corr_attempt": corr.attempt,
        "corr_max_attempts": corr.max_attempts,
        "corr_ec_attempt": corr.ec_attempt,
        "corr_ec_max_attempts": corr.ec_max_attempts,
        "corr_ph_attempt": corr.ph_attempt,
        "corr_ph_max_attempts": corr.ph_max_attempts,
        "corr_activated_here": corr.activated_here,
        "corr_stabilization_sec": corr.stabilization_sec,
        "corr_return_stage_success": corr.return_stage_success,
        "corr_return_stage_fail": corr.return_stage_fail,
        "corr_outcome_success": corr.outcome_success,
        "corr_needs_ec": corr.needs_ec,
        "corr_ec_node_uid": corr.ec_node_uid,
        "corr_ec_channel": corr.ec_channel,
        "corr_ec_duration_ms": corr.ec_duration_ms,
        "corr_needs_ph_up": corr.needs_ph_up,
        "corr_needs_ph_down": corr.needs_ph_down,
        "corr_ph_node_uid": corr.ph_node_uid,
        "corr_ph_channel": corr.ph_channel,
        "corr_ph_duration_ms": corr.ph_duration_ms,
        "corr_wait_until": corr.wait_until,
        "corr_ec_component": corr.ec_component,
        "corr_ec_amount_ml": corr.ec_amount_ml,
        "corr_ec_dose_sequence_json": corr.ec_dose_sequence_json,
        "corr_ec_current_seq_index": corr.ec_current_seq_index,
        "corr_ph_amount_ml": corr.ph_amount_ml,
        "corr_pipeline_phase": corr.pipeline_phase,
        "corr_active_component": corr.active_component,
        "corr_ec_pid_frozen": corr.ec_pid_frozen,
        "corr_component_targets_json": corr.component_targets_json,
        "corr_snapshot_event_id": corr.snapshot_event_id,
        "corr_snapshot_created_at": corr.snapshot_created_at,
        "corr_snapshot_cmd_id": corr.snapshot_cmd_id,
        "corr_snapshot_source_event_type": corr.snapshot_source_event_type,
        "corr_limit_policy_logged": corr.limit_policy_logged,
    })


def _base_corr(**kwargs) -> CorrectionState:
    defaults = dict(
        corr_step="corr_check",
        attempt=1,
        max_attempts=5,
        ec_attempt=0,
        ec_max_attempts=5,
        ph_attempt=0,
        ph_max_attempts=5,
        activated_here=False,
        stabilization_sec=60,
        return_stage_success="solution_fill_stop_to_ready",
        return_stage_fail="solution_fill_stop_to_prepare",
        outcome_success=None,
        needs_ec=False,
        ec_node_uid=None,
        ec_channel=None,
        ec_duration_ms=None,
        needs_ph_up=False,
        needs_ph_down=False,
        ph_node_uid=None,
        ph_channel=None,
        ph_duration_ms=None,
        wait_until=None,
        snapshot_event_id=None,
        snapshot_created_at=None,
        snapshot_cmd_id=None,
        snapshot_source_event_type=None,
        limit_policy_logged=False,
    )
    defaults.update(kwargs)
    return CorrectionState(**defaults)


class _MockPlan:
    def __init__(
        self,
        *,
        ph: float = 6.0,
        ec: float = 2.0,
        runtime: dict | None = None,
        include_irr_state_probe: bool = True,
    ):
        payload = deepcopy(runtime or RUNTIME)
        correction = payload.get("correction")
        controllers = correction.get("controllers") if isinstance(correction, dict) else None
        if isinstance(controllers, dict):
            for pid_type in ("ph", "ec"):
                controller = controllers.get(pid_type)
                if not isinstance(controller, dict):
                    continue
                observe = dict(controller.get("observe") or {})
                for key in (
                    "telemetry_period_sec",
                    "window_min_samples",
                    "min_effect_fraction",
                    "stability_max_slope",
                    "no_effect_consecutive_limit",
                ):
                    if key in controller:
                        observe[key] = controller.pop(key)
                if "min_interval_sec" in controller:
                    controller["min_interval_sec"] = max(1, int(controller["min_interval_sec"]))
                if observe:
                    controller["observe"] = observe
        if "prepare_tolerance" in payload and "prepare_tolerance_by_phase" not in payload:
            payload["prepare_tolerance_by_phase"] = {
                key: deepcopy(payload["prepare_tolerance"])
                for key in ("solution_fill", "tank_recirc", "irrigation", "generic")
            }
        if isinstance(correction, dict) and "correction_by_phase" not in payload:
            payload["correction_by_phase"] = {
                key: deepcopy(correction)
                for key in ("solution_fill", "tank_recirc", "irrigation", "generic")
            }
        elif isinstance(payload.get("correction_by_phase"), dict):
            for phase_key, phase_cfg in list(payload["correction_by_phase"].items()):
                if not isinstance(phase_cfg, dict):
                    continue
                phase_controllers = phase_cfg.get("controllers")
                if not isinstance(phase_controllers, dict):
                    continue
                for pid_type in ("ph", "ec"):
                    controller = phase_controllers.get(pid_type)
                    if not isinstance(controller, dict):
                        continue
                    observe = dict(controller.get("observe") or {})
                    for key in (
                        "telemetry_period_sec",
                        "window_min_samples",
                        "min_effect_fraction",
                        "stability_max_slope",
                        "no_effect_consecutive_limit",
                    ):
                        if key in controller:
                            observe[key] = controller.pop(key)
                    if "min_interval_sec" in controller:
                        controller["min_interval_sec"] = max(1, int(controller["min_interval_sec"]))
                    if observe:
                        controller["observe"] = observe
        self.runtime = make_runtime_plan(**payload)
        self.named_plans = {
            "sensor_mode_activate": (_SENSOR_CMD,),
            "sensor_mode_deactivate": (_SENSOR_CMD,),
        }
        if include_irr_state_probe:
            self.named_plans["irr_state_probe"] = (
                PlannedCommand(
                    step_no=1,
                    node_uid="irr-node",
                    channel="storage_state",
                    payload={"cmd": "state", "name": "irr_state_probe", "params": {}},
                ),
            )
            self.named_plans["solution_fill_stop"] = (_SENSOR_CMD,)
            self.named_plans["sensor_mode_deactivate"] = (_SENSOR_CMD,)
        self.targets = {}
        self._ph = ph
        self._ec = ec


class _MockRuntimeMonitor:
    def __init__(
        self,
        *,
        ph: float = 6.0,
        ec: float = 2.0,
        ph_samples=None,
        ec_samples=None,
        ph_stale: bool = False,
        ec_stale: bool = False,
        solution_max_triggered: bool = False,
        solution_min_triggered: bool = True,
        has_level: bool = True,
        level_stale: bool = False,
        irr_snapshot: dict | None = None,
        irr_has_snapshot: bool = True,
        irr_is_stale: bool = False,
    ):
        self._ph = ph
        self._ec = ec
        self._ph_stale = ph_stale
        self._ec_stale = ec_stale
        self._solution_max_triggered = solution_max_triggered
        self._solution_min_triggered = solution_min_triggered
        self._has_level = has_level
        self._level_stale = level_stale
        self._irr_snapshot = dict(
            irr_snapshot
            or {
                "valve_clean_supply": True,
                "valve_solution_fill": True,
                "valve_solution_supply": True,
                "pump_main": True,
            }
        )
        self._irr_has_snapshot = irr_has_snapshot
        self._irr_is_stale = irr_is_stale
        self.irr_reads = 0
        self._ph_samples = list(ph_samples) if ph_samples is not None else [
            {"ts": NOW - timedelta(seconds=6), "value": ph},
            {"ts": NOW - timedelta(seconds=3), "value": ph},
            {"ts": NOW, "value": ph},
        ]
        self._ec_samples = list(ec_samples) if ec_samples is not None else [
            {"ts": NOW - timedelta(seconds=6), "value": ec},
            {"ts": NOW - timedelta(seconds=3), "value": ec},
            {"ts": NOW, "value": ec},
        ]

    async def read_metric(self, *, zone_id, sensor_type, telemetry_max_age_sec):
        value = self._ph if sensor_type == "PH" else self._ec
        is_stale = self._ph_stale if sensor_type == "PH" else self._ec_stale
        return {"has_value": True, "is_stale": is_stale, "value": value}

    async def read_metric_window(self, *, zone_id, sensor_type, since_ts, telemetry_max_age_sec, limit=64):
        samples = self._ph_samples if sensor_type == "PH" else self._ec_samples
        is_stale = self._ph_stale if sensor_type == "PH" else self._ec_stale
        normalized_since = since_ts
        if isinstance(since_ts, datetime) and since_ts.tzinfo is not None:
            normalized_since = since_ts.astimezone(timezone.utc).replace(tzinfo=None)

        def _sample_ts(sample: dict) -> datetime:
            ts = sample["ts"]
            if isinstance(ts, datetime) and ts.tzinfo is not None:
                return ts.astimezone(timezone.utc).replace(tzinfo=None)
            return ts

        filtered = tuple(sample for sample in samples if _sample_ts(sample) >= normalized_since)
        return {
            "has_sensor": True,
            "has_samples": bool(filtered),
            "is_stale": is_stale,
            "sensor_id": 1,
            "sensor_label": sensor_type.lower(),
            "samples": filtered,
            "latest_sample_ts": filtered[-1]["ts"] if filtered else NOW,
            "sample_age_sec": 0.0,
        }

    async def read_level_switch(
        self,
        *,
        zone_id,
        sensor_labels,
        threshold,
        telemetry_max_age_sec,
        allow_initial_event_fallback=False,
    ):
        labels = [str(label) for label in sensor_labels]
        is_max = "level_solution_max" in labels
        return {
            "has_level": self._has_level,
            "is_stale": self._level_stale,
            "is_triggered": self._solution_max_triggered if is_max else self._solution_min_triggered,
        }

    async def read_latest_irr_state(self, *, zone_id, max_age_sec, expected_cmd_id=None):
        self.irr_reads += 1
        return {
            "event_id": 501,
            "has_snapshot": self._irr_has_snapshot,
            "is_stale": self._irr_is_stale,
            "snapshot": dict(self._irr_snapshot) if self._irr_has_snapshot else None,
            "cmd_id": expected_cmd_id,
        }


class _MockGateway:
    def __init__(
        self,
        *,
        success: bool = True,
        command_statuses: list[dict] | None = None,
        error_code: str = "hw_error",
        error_message: str = "err",
        deadline_kind: str | None = None,
    ):
        self._success = success
        self._command_statuses = list(command_statuses or [])
        self._error_code = error_code
        self._error_message = error_message
        self._deadline_kind = deadline_kind
        self.calls: list[dict] = []

    async def run_batch(self, *, task, commands, now, track_task_state: bool = True):
        self.calls.append({
            "task": task,
            "commands": tuple(commands),
            "now": now,
            "track_task_state": track_task_state,
        })
        result = {
            "success": self._success,
            "error_code": self._error_code if not self._success else None,
            "error_message": self._error_message if not self._success else None,
            "command_statuses": self._command_statuses,
        }
        if not self._success and self._deadline_kind is not None:
            result["deadline_kind"] = self._deadline_kind
        return result


class _MockPidStateRepository:
    def __init__(self) -> None:
        self.upsert_calls: list[dict] = []
        self.feedforward_cleared: list[int] = []
        self.no_effect_resets: list[int] = []

    async def upsert_states(self, *, zone_id, now, updates):
        self.upsert_calls.append({"zone_id": zone_id, "updates": updates})

    async def clear_feedforward_bias(self, *, zone_id):
        self.feedforward_cleared.append(zone_id)

    async def reset_no_effect_counts(self, *, zone_id):
        self.no_effect_resets.append(zone_id)


def _make_handler(*, monitor=None, gateway=None, pid_repo=None, planner=None, completion_clock=None) -> CorrectionHandler:
    return CorrectionHandler(
        runtime_monitor=monitor or _MockRuntimeMonitor(),
        command_gateway=gateway or _MockGateway(),
        planner=planner,
        pid_state_repository=pid_repo,
        completion_clock=completion_clock or (lambda: NOW),
    )


# ── Tests ─────────────────────────────────────────────────────────────────────

async def test_corr_activate_issues_command_and_goes_wait_stable():
    """corr_activate: sends sensor activate command, advances to corr_wait_stable."""
    corr = _base_corr(corr_step="corr_activate", activated_here=True, stabilization_sec=30)
    task = _make_task(corr=corr)
    handler = _make_handler()
    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_wait_stable"
    assert outcome.due_delay_sec == 30  # stabilization_sec


async def test_corr_activate_anchors_stabilization_after_terminal_done():
    corr = _base_corr(corr_step="corr_activate", activated_here=True, stabilization_sec=30)
    task = _make_task(corr=corr)
    handler = _make_handler(completion_clock=lambda: NOW + timedelta(seconds=7))

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    # WorkflowRouter adds this delay to the original tick time.  It must
    # include the seven seconds spent awaiting terminal DONE.
    assert outcome.due_delay_sec == 37


async def test_corr_wait_stable_transitions_to_check():
    """corr_wait_stable: immediately advances to corr_check."""
    corr = _base_corr(corr_step="corr_wait_stable")
    task = _make_task(corr=corr)
    handler = _make_handler()
    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_check"


async def test_corr_check_within_tolerance_exits_success():
    """corr_check: PH/EC within tolerance → exit_correction (success)."""
    corr = _base_corr(corr_step="corr_check", attempt=1, max_attempts=5)
    task = _make_task(corr=corr)
    monitor = _MockRuntimeMonitor(ph=6.0, ec=2.0)  # exact targets → within tolerance
    handler = _make_handler(monitor=monitor)
    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "exit_correction"
    assert outcome.next_stage == "solution_fill_stop_to_ready"
    assert outcome.correction is not None
    assert outcome.correction.outcome_success is True


async def test_corr_check_prepare_recirc_soft_tolerance_without_ready_band_keeps_dosing(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", AsyncMock(return_value=None))
    corr = _base_corr(
        corr_step="corr_check",
        attempt=1,
        max_attempts=5,
        return_stage_success="prepare_recirculation_stop_to_ready",
        return_stage_fail="prepare_recirculation_window_exhausted",
    )
    task = _make_task(
        corr=corr,
        current_stage="prepare_recirculation_check",
        workflow_phase="tank_recirc",
    )
    runtime = deepcopy(RUNTIME)
    runtime["target_ph_min"] = 5.6
    runtime["target_ph_max"] = 6.0
    runtime["target_ec_min"] = 1.6
    runtime["target_ec_max"] = 1.8
    runtime["correction"]["controllers"]["ec"].update(
        {
            "kp": 1.0,
            "ki": 0.0,
            "kd": 0.0,
            "deadband": 0.01,
            "max_dose_ml": 10.0,
            "min_interval_sec": 0,
            "max_integral": 20.0,
        }
    )
    runtime["correction"]["actuators"] = {
        "ec": {
            "node_uid": "ec-node",
            "channel": "ec_pump",
            "calibration": {"ml_per_sec": 2.0, "min_effective_ml": 0.0},
        },
        "ph_up": {
            "node_uid": "ph-node",
            "channel": "ph_up_pump",
            "calibration": {"ml_per_sec": 2.0, "min_effective_ml": 0.0},
        },
        "ph_down": None,
    }
    runtime["correction"]["pump_calibration"] = {
        "min_dose_ms": 50,
        "ml_per_sec_min": 0.01,
        "ml_per_sec_max": 100.0,
    }
    monitor = _MockRuntimeMonitor(ph=5.8, ec=1.85)
    handler = _make_handler(monitor=monitor)

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction is not None
    assert outcome.correction.corr_step == "corr_dose_ec"


async def test_corr_check_prepare_recirc_irrigation_band_short_circuits_success(
    monkeypatch: pytest.MonkeyPatch,
):
    """EC выше prepare-target, но в irrigation-band → CORRECTION_COMPLETE без EC dose-down."""
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    corr = _base_corr(
        corr_step="corr_check",
        attempt=1,
        max_attempts=5,
        return_stage_success="prepare_recirculation_stop_to_ready",
        return_stage_fail="prepare_recirculation_window_exhausted",
    )
    task = _make_task(
        corr=corr,
        current_stage="prepare_recirculation_check",
        workflow_phase="tank_recirc",
    )
    runtime = deepcopy(RUNTIME)
    runtime["target_ec"] = 1.6
    runtime["target_ec_prepare"] = 0.7
    runtime["npk_ec_share"] = 0.4375
    runtime["target_ph_min"] = 5.6
    runtime["target_ph_max"] = 6.0
    runtime["target_ec_prepare_min"] = 0.6
    runtime["target_ec_prepare_max"] = 0.8
    runtime["target_ec_min"] = 1.4
    runtime["target_ec_max"] = 1.8
    monitor = _MockRuntimeMonitor(ph=5.8, ec=1.5)
    handler = _make_handler(monitor=monitor)

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "exit_correction"
    assert outcome.next_stage == "prepare_recirculation_stop_to_ready"
    assert outcome.correction is not None
    assert outcome.correction.outcome_success is True
    complete_events = [call.args[1] for call in create_event.await_args_list if call.args]
    assert "CORRECTION_COMPLETE" in complete_events


async def test_corr_check_prepare_recirc_solution_low_goes_to_setup(monkeypatch: pytest.MonkeyPatch):
    """Опустошение бака в prepare correction → setup path, сброс no-effect block."""
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    corr = _base_corr(
        corr_step="corr_check",
        attempt=1,
        max_attempts=5,
        return_stage_success="prepare_recirculation_stop_to_ready",
        return_stage_fail="prepare_recirculation_window_exhausted",
    )
    task = _make_task(
        corr=corr,
        current_stage="prepare_recirculation_check",
        workflow_phase="tank_recirc",
    )
    pid_repo = _MockPidStateRepository()
    monitor = _MockRuntimeMonitor(
        ph=5.8,
        ec=1.0,
        solution_min_triggered=False,
        solution_max_triggered=False,
    )
    handler = _make_handler(monitor=monitor, pid_repo=pid_repo)

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=dict(RUNTIME)), stage_def=None, now=NOW)

    assert outcome.kind == "transition"
    assert outcome.next_stage == "prepare_recirculation_solution_low_stop"
    assert pid_repo.no_effect_resets == [task.zone_id]
    assert any(
        call.args[1] == "CORRECTION_INTERRUPTED_SOLUTION_LOW"
        for call in create_event.await_args_list
        if call.args
    )


async def test_corr_check_solution_fill_low_stops_fill(monkeypatch: pytest.MonkeyPatch):
    """Утечка во время коррекции набора останавливает fill, а не крутит retry."""
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    corr = _base_corr(corr_step="corr_check", attempt=1, max_attempts=5)
    task = _make_task(
        corr=corr,
        current_stage="solution_fill_check",
        workflow_phase="tank_filling",
    )
    task = replace(
        task,
        workflow=replace(task.workflow, stage_entered_at=NOW - timedelta(seconds=120)),
    )
    monitor = _MockRuntimeMonitor(
        ph=5.8,
        ec=1.0,
        solution_min_triggered=False,
        solution_max_triggered=False,
    )
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=dict(RUNTIME)), stage_def=None, now=NOW)

    assert outcome.kind == "transition"
    assert outcome.next_stage == "solution_fill_leak_stop"


async def test_corr_check_inside_explicit_window_below_target_keeps_dosing(monkeypatch: pytest.MonkeyPatch):
    corr = _base_corr(corr_step="corr_check", attempt=1, max_attempts=5)
    task = _make_task(corr=corr)
    runtime = deepcopy(RUNTIME)
    runtime["prepare_tolerance"] = {"ph_pct": 1.0, "ec_pct": 1.0}
    runtime["target_ec_min"] = 1.9
    runtime["target_ec_max"] = 2.1
    runtime["correction"] = dict(runtime["correction"])
    runtime["correction"]["controllers"] = {
        "ec": {
            "kp": 1.0,
            "ki": 0.0,
            "kd": 0.0,
            "deadband": 0.01,
            "max_dose_ml": 10.0,
            "min_interval_sec": 0,
            "max_integral": 20.0,
            "telemetry_period_sec": 2,
            "window_min_samples": 3,
        },
        "ph": {
            "kp": 0.0,
            "ki": 0.0,
            "kd": 0.0,
            "deadband": 0.01,
            "max_dose_ml": 10.0,
            "min_interval_sec": 0,
            "max_integral": 20.0,
            "telemetry_period_sec": 2,
            "window_min_samples": 3,
        },
    }
    runtime["correction"]["actuators"] = {
        "ec": {
            "node_uid": "ec-node",
            "channel": "ec_pump",
            "calibration": {"ml_per_sec": 2.0, "min_effective_ml": 0.0},
        },
        "ph_up": {"node_uid": "ph-node", "channel": "ph_up_pump"},
        "ph_down": None,
    }
    runtime["correction"]["pump_calibration"] = {
        "min_dose_ms": 50,
        "ml_per_sec_min": 0.01,
        "ml_per_sec_max": 100.0,
    }
    runtime["correction_by_phase"] = {"solution_fill": dict(runtime["correction"])}
    monitor = _MockRuntimeMonitor(
        ph=6.0,
        ec=1.91,
        ph_samples=[
            {"ts": NOW - timedelta(seconds=7), "value": 6.0},
            {"ts": NOW - timedelta(seconds=5), "value": 6.0},
            {"ts": NOW - timedelta(seconds=3), "value": 6.0},
        ],
        ec_samples=[
            {"ts": NOW - timedelta(seconds=7), "value": 1.91},
            {"ts": NOW - timedelta(seconds=5), "value": 1.91},
            {"ts": NOW - timedelta(seconds=3), "value": 1.91},
        ],
    )
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())
    monkeypatch.setattr(
        "ae3lite.application.handlers.correction.create_zone_event",
        AsyncMock(return_value=None),
    )

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction is not None
    assert outcome.correction.corr_step == "corr_dose_ec"
    assert outcome.correction.needs_ec is True


async def test_corr_check_fails_closed_when_prepare_recirc_flow_path_is_inactive():
    corr = _base_corr(corr_step="corr_check", attempt=1, max_attempts=5)
    task = _make_task(
        corr=corr,
        current_stage="prepare_recirculation_check",
        workflow_phase="tank_recirc",
    )
    monitor = _MockRuntimeMonitor(
        ph=6.3,
        ec=1.1,
        irr_snapshot={
            "pump_main": False,
            "valve_solution_fill": True,
            "valve_solution_supply": True,
        },
    )
    gateway = _MockGateway()
    handler = _make_handler(monitor=monitor, gateway=gateway)

    with pytest.raises(TaskExecutionError) as exc_info:
        await handler.run(
            task=task,
            plan=_MockPlan(include_irr_state_probe=True),
            stage_def=None,
            now=NOW,
        )
    assert exc_info.value.code == "irr_state_mismatch"
    assert "pump_main" in str(exc_info.value)

    assert len(gateway.calls) == 1 + handler._IRR_STATE_PROBE_RETRY_COUNT
    assert gateway.calls[0]["commands"][0].channel == "storage_state"


async def test_corr_check_solution_fill_probe_mismatch_yields_to_raced_completed_event(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", AsyncMock(return_value=None))
    corr = _base_corr(corr_step="corr_check", attempt=1, max_attempts=5)
    task = _make_task(corr=corr)
    handler = _make_handler(monitor=_MockRuntimeMonitor(ph=6.0, ec=2.0))
    handler._probe_irr_state = AsyncMock(side_effect=TaskExecutionError("irr_state_mismatch", "pump off"))

    reads = {"completion": 0}

    async def _fake_read(*, task, event_types, max_age_sec):
        if "SOLUTION_FILL_COMPLETED" not in event_types:
            return None
        reads["completion"] += 1
        if reads["completion"] == 1:
            return None
        return {"event_id": 27, "event_type": "SOLUTION_FILL_COMPLETED", "payload": {"channel": "storage_state"}}

    monkeypatch.setattr(handler, "_read_recent_storage_event", _fake_read)

    runtime = dict(RUNTIME)
    runtime["target_ec_prepare_min"] = 1.9
    runtime["target_ec_prepare_max"] = 2.1

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "transition"
    assert outcome.next_stage == "solution_fill_stop_to_ready"
    assert reads["completion"] >= 2


async def test_corr_check_ignores_attempt_caps_during_solution_fill():
    """solution_fill must remain in one correction window until no-effect or stage timeout."""
    corr = _base_corr(corr_step="corr_check", attempt=6, max_attempts=5)
    task = _make_task(corr=corr)
    monitor = _MockRuntimeMonitor(ph=4.0, ec=0.5)  # off target
    handler = _make_handler(monitor=monitor)
    create_event = AsyncMock(return_value=None)
    monkeypatch_target = "ae3lite.application.handlers.correction.create_zone_event"
    metric_labels = {"topology": "two_tank", "stage": "solution_fill_check", "cap_type": "overall"}
    before_metric = REGISTRY.get_sample_value("ae3_correction_cap_ignored_total", metric_labels) or 0.0
    runtime = deepcopy(RUNTIME)
    runtime["correction"]["controllers"]["ec"].update(
        {
            "kp": 1.0,
            "ki": 0.0,
            "kd": 0.0,
            "deadband": 0.05,
            "max_dose_ml": 10.0,
            "min_interval_sec": 0,
            "max_integral": 20.0,
        }
    )
    runtime["correction"]["controllers"]["ph"].update(
        {
            "kp": 1.0,
            "ki": 0.0,
            "kd": 0.0,
            "deadband": 0.05,
            "max_dose_ml": 10.0,
            "min_interval_sec": 0,
            "max_integral": 20.0,
        }
    )
    runtime["correction"]["actuators"] = {
        "ec": {
            "node_uid": "ec-node",
            "channel": "ec_pump",
            "calibration": {"ml_per_sec": 2.0, "min_effective_ml": 0.0},
        },
        "ph_up": {
            "node_uid": "ph-node",
            "channel": "ph_up_pump",
            "calibration": {"ml_per_sec": 2.0, "min_effective_ml": 0.0},
        },
        "ph_down": None,
    }
    runtime["correction"]["pump_calibration"] = {
        "min_dose_ms": 50,
        "ml_per_sec_min": 0.01,
        "ml_per_sec_max": 100.0,
    }
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(monkeypatch_target, create_event)
        outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction is not None
    assert outcome.correction.corr_step == "corr_dose_ec"
    assert any(call.args[1] == "CORRECTION_ATTEMPT_CAP_IGNORED" for call in create_event.await_args_list)
    assert (REGISTRY.get_sample_value("ae3_correction_cap_ignored_total", metric_labels) or 0.0) == (
        before_metric + 1.0
    )


async def test_corr_check_logs_fill_limit_policy_on_first_tick():
    corr = _base_corr(corr_step="corr_check", attempt=0, max_attempts=5, ec_attempt=0, ph_attempt=0)
    task = _make_task(corr=corr)
    monitor = _MockRuntimeMonitor(ph=4.0, ec=0.5)
    handler = _make_handler(monitor=monitor)
    create_event = AsyncMock(return_value=None)
    runtime = deepcopy(RUNTIME)
    runtime["correction"]["controllers"]["ec"].update(
        {"kp": 1.0, "ki": 0.0, "kd": 0.0, "deadband": 0.05, "max_dose_ml": 10.0, "min_interval_sec": 0, "max_integral": 20.0}
    )
    runtime["correction"]["controllers"]["ph"].update(
        {"kp": 1.0, "ki": 0.0, "kd": 0.0, "deadband": 0.05, "max_dose_ml": 10.0, "min_interval_sec": 0, "max_integral": 20.0}
    )
    runtime["correction"]["actuators"] = {
        "ec": {
            "node_uid": "ec-node",
            "channel": "ec_pump",
            "calibration": {"ml_per_sec": 2.0, "min_effective_ml": 0.0},
        },
        "ph_up": {
            "node_uid": "ph-node",
            "channel": "ph_up_pump",
            "calibration": {"ml_per_sec": 2.0, "min_effective_ml": 0.0},
        },
        "ph_down": None,
    }
    runtime["correction"]["pump_calibration"] = {
        "min_dose_ms": 50,
        "ml_per_sec_min": 0.01,
        "ml_per_sec_max": 100.0,
    }

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
        outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert any(call.args[1] == "CORRECTION_LIMIT_POLICY_APPLIED" for call in create_event.await_args_list)
    assert outcome.correction.limit_policy_logged is True


async def test_corr_check_does_not_repeat_limit_policy_event_when_already_logged(monkeypatch: pytest.MonkeyPatch):
    corr = _base_corr(
        corr_step="corr_check",
        attempt=0,
        ec_attempt=0,
        ph_attempt=0,
        limit_policy_logged=True,
    )
    task = _make_task(
        corr=corr,
        current_stage="solution_fill_check",
        workflow_phase="tank_filling",
    )
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    handler = _make_handler(monitor=_MockRuntimeMonitor(ph=6.0, ec=2.0))

    await handler.run(task=task, plan=_MockPlan(runtime=deepcopy(RUNTIME)), stage_def=None, now=NOW)

    assert not any(call.args[1] == "CORRECTION_LIMIT_POLICY_APPLIED" for call in create_event.await_args_list)


async def test_corr_check_max_attempts_exceeded_still_sends_alert_in_prepare_recirc(monkeypatch: pytest.MonkeyPatch):
    corr = _base_corr(corr_step="corr_check", attempt=6, max_attempts=5)
    task = _make_task(
        corr=corr,
        current_stage="prepare_recirculation_check",
        workflow_phase="tank_recirc",
    )
    monitor = _MockRuntimeMonitor(ph=4.0, ec=0.5)
    handler = _make_handler(monitor=monitor)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", AsyncMock(return_value=None))

    await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    from ae3lite.hydraulics.failure_report import drain_upward_reports

    reports = drain_upward_reports()
    assert len(reports) == 1
    assert reports[0].message == "Цикл коррекции исчерпал все настроенные попытки."


async def test_corr_check_keeps_ec_and_ph_in_same_correction_window(monkeypatch: pytest.MonkeyPatch):
    class _PlannerStub:
        def is_within_tolerance(self, **kwargs):
            return False

        def build_dose_plan(self, **kwargs):
            return DosePlan(
                needs_ec=True,
                ec_node_uid="ec-node",
                ec_channel="ec_pump",
                ec_amount_ml=2.0,
                ec_duration_ms=2000,
                needs_ph_down=True,
                ph_node_uid="ph-node",
                ph_channel="ph_down_pump",
                ph_amount_ml=1.5,
                ph_duration_ms=1500,
                pid_state_updates={
                    "ph": {
                        "last_measurement_at": NOW,
                        "last_measured_value": 6.2,
                    },
                    "ec": {
                        "last_measurement_at": NOW,
                        "last_measured_value": 1.7,
                    }
                },
            )

    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    corr = _base_corr(corr_step="corr_check", attempt=1)
    task = _make_task(corr=corr, current_stage="prepare_recirculation_check", workflow_phase="tank_recirc")
    pid_repo = _MockPidStateRepository()
    handler = _make_handler(
        monitor=_MockRuntimeMonitor(ph=6.2, ec=1.7),
        pid_repo=pid_repo,
        planner=_PlannerStub(),
    )

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=dict(RUNTIME)), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_dose_ec"
    assert outcome.correction.needs_ec is True
    assert outcome.correction.needs_ph_down is True
    assert outcome.correction.ph_channel == "ph_down_pump"
    decision_calls = [call for call in create_event.await_args_list if call.args[1] == "CORRECTION_DECISION_MADE"]
    assert len(decision_calls) == 1
    decision_payload = decision_calls[0].args[2]
    assert decision_payload["selected_action"] == "ec"
    assert decision_payload["decision_reason"] == "ec_first_in_window"
    assert decision_payload["correction_window_id"] == "task:6:tank_recirc:prepare_recirculation_check"
    assert decision_payload["needs_ec"] is True
    assert decision_payload["needs_ph_down"] is True
    # F2/F3: persist after dose routing; EC (dosing) first, PH peer = clock touch only.
    assert len(pid_repo.upsert_calls) == 1
    assert pid_repo.upsert_calls[0]["zone_id"] == 60
    updates = {u["pid_type"]: u for u in pid_repo.upsert_calls[0]["updates"]}
    assert updates["ec"]["last_measurement_at"] == NOW
    assert updates["ec"]["last_measured_value"] == 1.7
    assert updates["ph"]["last_measurement_at"] == NOW
    assert updates["ph"]["last_measured_value"] == 6.2
    assert "integral" not in updates["ph"]
    assert not any(call.args[1] == "CORRECTION_ACTION_DEFERRED" for call in create_event.await_args_list)




async def test_corr_dose_ec_issues_command_and_goes_wait_ec():
    """corr_dose_ec: sends EC dose pulse, advances to corr_wait_ec."""
    corr = _base_corr(
        corr_step="corr_dose_ec",
        needs_ec=True,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_amount_ml=2.0,
        ec_duration_ms=2000,
    )
    task = _make_task(corr=corr)
    gateway = _MockGateway()
    create_event = AsyncMock(return_value=None)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    handler = _make_handler(gateway=gateway)
    handler._last_probe_state = {
        "zone_id": 60,
        "task_id": 6,
        "stage": "solution_fill_check",
        "state": {
            "has_snapshot": True,
            "is_stale": False,
            "snapshot": {"pump_main": True},
            "sample_age_sec": 0.2,
            "created_at": NOW,
            "cmd_id": "probe-cmd-1",
            "event_id": 777,
        },
    }
    try:
        outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)
    finally:
        monkeypatch.undo()

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_wait_ec"
    assert outcome.correction.ec_attempt == 1
    assert outcome.due_delay_sec == 10
    assert outcome.correction.wait_until == NOW + timedelta(seconds=10)
    assert len(gateway.calls) == 2
    dose_commands = gateway.calls[1]["commands"]
    assert len(dose_commands) == 1
    assert dose_commands[0].payload == {
        "cmd": "dose",
        "params": {"ml": 2.0, "duration_ms": 2000},
        "_ae3_dose_context": {"pid_type": "ec", "last_correction_kind": "ec", "hold_sec": 10},
    }
    assert create_event.await_count == 1
    dose_call = create_event.await_args_list[0]
    assert dose_call.args[1] == "EC_DOSING"
    payload = dose_call.args[2]
    assert payload["task_id"] == 6
    assert payload["stage"] == "solution_fill_check"
    assert payload["workflow_phase"] == "tank_filling"
    assert payload["correction_window_id"] == "task:6:tank_filling:solution_fill_check"
    assert payload["corr_step"] == "corr_dose_ec"
    assert payload["observe_seq"] == 1
    assert payload["attempt"] == 1
    assert payload["ec_attempt"] == 1
    assert payload["current_stage"] == "solution_fill_check"
    assert payload["event_schema_version"] == 2
    assert payload["snapshot_event_id"] == 501
    assert "snapshot_cmd_id" not in payload
    assert payload["caused_by_event_id"] == 501


async def test_corr_dose_ec_uses_persisted_snapshot_context_when_probe_belongs_to_other_handler():
    corr = _base_corr(
        corr_step="corr_dose_ec",
        needs_ec=True,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_amount_ml=2.0,
        ec_duration_ms=2000,
        snapshot_event_id=888,
        snapshot_created_at=NOW,
        snapshot_cmd_id="probe-cmd-persisted",
        snapshot_source_event_type="IRR_STATE_SNAPSHOT",
    )
    task = _make_task(corr=corr, current_stage="irrigation_check", workflow_phase="irrigating")
    gateway = _MockGateway()
    create_event = AsyncMock(return_value=None)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    handler = _make_handler(gateway=gateway, pid_repo=_MockPidStateRepository())

    try:
        outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)
    finally:
        monkeypatch.undo()

    assert outcome.kind == "enter_correction"
    dose_call = create_event.await_args_list[-1]
    assert dose_call.args[1] == "EC_DOSING"
    payload = dose_call.args[2]
    assert payload["event_schema_version"] == 2
    assert payload["snapshot_event_id"] == 888
    assert payload["snapshot_cmd_id"] == "probe-cmd-persisted"
    assert payload["snapshot_source_event_type"] == "IRR_STATE_SNAPSHOT"
    assert payload["caused_by_event_id"] == 888


async def test_corr_dose_ec_anchors_hold_after_terminal_done(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        "ae3lite.application.handlers.correction.create_zone_event",
        AsyncMock(return_value=None),
    )
    pid_repo = _MockPidStateRepository()
    corr = _base_corr(
        corr_step="corr_dose_ec",
        needs_ec=True,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_amount_ml=2.0,
        ec_duration_ms=2000,
    )
    handler = _make_handler(
        gateway=_MockGateway(),
        pid_repo=pid_repo,
        completion_clock=lambda: NOW + timedelta(seconds=7.4),
    )

    outcome = await handler.run(
        task=_make_task(corr=corr),
        plan=_MockPlan(),
        stage_def=None,
        now=NOW,
    )

    assert outcome.due_delay_sec == 17.4
    assert outcome.correction.wait_until == NOW + timedelta(seconds=17.4)
    updates = {item["pid_type"]: item for item in pid_repo.upsert_calls[-1]["updates"]}
    assert updates["ec"]["last_dose_at"] == (NOW + timedelta(seconds=7.4)).replace(tzinfo=None)
    assert updates["ec"]["hold_until"] == NOW + timedelta(seconds=17.4)
    assert updates["ph"]["hold_until"] == NOW + timedelta(seconds=17.4)


async def test_corr_dose_ph_issues_volume_command_and_goes_wait_ph():
    corr = _base_corr(
        corr_step="corr_dose_ph",
        needs_ph_up=True,
        ph_node_uid="ph-node",
        ph_channel="ph_up_pump",
        ph_amount_ml=1.5,
        ph_duration_ms=1500,
    )
    task = _make_task(corr=corr)
    gateway = _MockGateway()
    create_event = AsyncMock(return_value=None)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    handler = _make_handler(gateway=gateway)

    try:
        outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)
    finally:
        monkeypatch.undo()

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_wait_ph"
    assert outcome.correction.ph_attempt == 1
    assert outcome.due_delay_sec == 10
    assert outcome.correction.wait_until == NOW + timedelta(seconds=10)
    assert len(gateway.calls) == 2
    dose_commands = gateway.calls[1]["commands"]
    assert len(dose_commands) == 1
    assert dose_commands[0].payload == {
        "cmd": "dose",
        "params": {"ml": 1.5, "duration_ms": 1500},
        "_ae3_dose_context": {"pid_type": "ph", "last_correction_kind": "ph_up", "hold_sec": 10},
    }
    assert create_event.await_count == 1
    dose_call = create_event.await_args_list[0]
    assert dose_call.args[1] == "PH_CORRECTED"
    payload = dose_call.args[2]
    assert payload["task_id"] == 6
    assert payload["stage"] == "solution_fill_check"
    assert payload["workflow_phase"] == "tank_filling"
    assert payload["correction_window_id"] == "task:6:tank_filling:solution_fill_check"
    assert payload["corr_step"] == "corr_dose_ph"
    assert payload["observe_seq"] == 1
    assert payload["attempt"] == 1
    assert payload["ph_attempt"] == 1
    assert payload["event_schema_version"] == 2


async def test_corr_dose_ec_reduces_effective_ml_on_duration_limited_feedback():
    corr = _base_corr(
        corr_step="corr_dose_ec",
        needs_ec=True,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_amount_ml=5.0,
        ec_duration_ms=5000,
    )
    task = _make_task(corr=corr)
    runtime = deepcopy(RUNTIME)
    runtime["correction"] = dict(runtime["correction"])
    runtime["correction"]["actuators"] = {
        "ec": {
            "node_uid": "ec-node",
            "channel": "ec_pump",
            "calibration": {"ml_per_sec": 1.0, "min_effective_ml": 0.0},
        },
        "ph_up": {"node_uid": "ph-node", "channel": "ph_up_pump"},
        "ph_down": None,
    }
    runtime["process_calibrations"] = deepcopy(runtime["process_calibrations"])
    runtime["process_calibrations"]["solution_fill"] = dict(runtime["process_calibrations"]["solution_fill"])
    runtime["process_calibrations"]["solution_fill"]["ec_gain_per_ml"] = 0.2
    runtime["process_calibrations"]["solution_fill"]["ph_per_ec_ml"] = 0.1
    gateway = _MockGateway(command_statuses=[{
        "terminal_status": "DONE",
        "response_details": {
            "duration_limited": True,
            "duration_ms": 2500,
        },
    }])
    create_event = AsyncMock(return_value=None)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    pid_repo = _MockPidStateRepository()
    handler = _make_handler(gateway=gateway, pid_repo=pid_repo)

    try:
        outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)
        assert outcome.kind == "enter_correction"
        dose_call = create_event.await_args_list[-1]
        assert dose_call.args[1] == "EC_DOSING"
        payload = dose_call.args[2]
        assert payload["effective_ml"] == pytest.approx(2.5)
        assert payload["amount_ml"] == pytest.approx(2.5)
        assert payload["duration_ms"] == 2500
        assert payload["planned_duration_ms"] == 5000
        assert outcome.correction.ec_amount_ml == pytest.approx(2.5)
        ec_update = next(u for u in pid_repo.upsert_calls[-1]["updates"] if u["pid_type"] == "ec")
        assert ec_update["last_output_ms"] == 2500
        ph_update = next(u for u in pid_repo.upsert_calls[-1]["updates"] if u["pid_type"] == "ph")
        assert ph_update["feedforward_bias"] == pytest.approx(0.25)

        observe_corr = replace(outcome.correction, wait_until=NOW - timedelta(seconds=1))
        observe_runtime = deepcopy(runtime)
        observe_runtime["pid_state"] = {
            "ec": {
                "last_dose_at": NOW - timedelta(seconds=12),
                "last_measured_value": 1.0,
                "no_effect_count": 0,
            }
        }
        observe_monitor = _MockRuntimeMonitor(ec_samples=[
            {"ts": NOW - timedelta(seconds=4), "value": 1.35},
            {"ts": NOW - timedelta(seconds=2), "value": 1.4},
            {"ts": NOW, "value": 1.45},
        ])
        observe_handler = _make_handler(monitor=observe_monitor, gateway=gateway, pid_repo=pid_repo)
        observe = await observe_handler.run(
            task=_make_task(corr=observe_corr),
            plan=_MockPlan(runtime=observe_runtime),
            stage_def=None,
            now=NOW,
        )
        assert observe.kind == "enter_correction"
        observation = next(
            call for call in create_event.await_args_list
            if call.args[1] == "CORRECTION_OBSERVATION_EVALUATED"
        )
        observation_payload = observation.args[2]
        assert observation_payload["dose_amount_ml"] == pytest.approx(2.5)
        assert observation_payload["expected_effect"] == pytest.approx(0.5)
        learned = pid_repo.upsert_calls[-1]["updates"][0]["stats"]["adaptive"]["gains"]["ec_gain_per_ml"]["ema"]
        assert learned == pytest.approx(observation_payload["learning_effect"] / 2.5)
    finally:
        monkeypatch.undo()


async def test_corr_dose_ec_without_response_details_keeps_planned_effective_ml():
    corr = _base_corr(
        corr_step="corr_dose_ec",
        needs_ec=True,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_amount_ml=2.0,
        ec_duration_ms=2000,
    )
    task = _make_task(corr=corr)
    gateway = _MockGateway()
    create_event = AsyncMock(return_value=None)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    handler = _make_handler(gateway=gateway, pid_repo=_MockPidStateRepository())

    try:
        await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)
    finally:
        monkeypatch.undo()

    payload = create_event.await_args_list[-1].args[2]
    assert payload["effective_ml"] == pytest.approx(2.0)
    assert payload["duration_ms"] == 2000


async def test_corr_dose_ph_reduces_effective_ml_on_duration_limited_feedback():
    corr = _base_corr(
        corr_step="corr_dose_ph",
        needs_ph_up=True,
        ph_node_uid="ph-node",
        ph_channel="ph_up_pump",
        ph_amount_ml=4.0,
        ph_duration_ms=4000,
    )
    task = _make_task(corr=corr)
    runtime = deepcopy(RUNTIME)
    runtime["correction"] = dict(runtime["correction"])
    runtime["correction"]["actuators"] = {
        "ec": {"node_uid": "ec-node", "channel": "ec_pump"},
        "ph_up": {
            "node_uid": "ph-node",
            "channel": "ph_up_pump",
            "calibration": {"ml_per_sec": 2.0, "min_effective_ml": 0.0},
        },
        "ph_down": None,
    }
    runtime["process_calibrations"] = deepcopy(runtime["process_calibrations"])
    runtime["process_calibrations"]["solution_fill"] = dict(runtime["process_calibrations"]["solution_fill"])
    runtime["process_calibrations"]["solution_fill"]["ph_up_gain_per_ml"] = 0.2
    gateway = _MockGateway(command_statuses=[{
        "terminal_status": "DONE",
        "response_details": {
            "duration_limited": True,
            "duration_ms": 1500,
        },
    }])
    create_event = AsyncMock(return_value=None)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    pid_repo = _MockPidStateRepository()
    handler = _make_handler(gateway=gateway, pid_repo=pid_repo)

    try:
        outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)
        assert outcome.correction.ph_amount_ml == pytest.approx(3.0)
        observe_corr = replace(outcome.correction, wait_until=NOW - timedelta(seconds=1))
        observe_runtime = deepcopy(runtime)
        observe_runtime["pid_state"] = {
            "ph": {
                "last_dose_at": NOW - timedelta(seconds=12),
                "last_measured_value": 5.4,
                "no_effect_count": 0,
            }
        }
        observe_monitor = _MockRuntimeMonitor(ph_samples=[
            {"ts": NOW - timedelta(seconds=4), "value": 5.7},
            {"ts": NOW - timedelta(seconds=2), "value": 5.85},
            {"ts": NOW, "value": 6.0},
        ])
        observe_handler = _make_handler(monitor=observe_monitor, gateway=gateway, pid_repo=pid_repo)
        await observe_handler.run(
            task=_make_task(corr=observe_corr),
            plan=_MockPlan(runtime=observe_runtime),
            stage_def=None,
            now=NOW,
        )
    finally:
        monkeypatch.undo()

    payload = next(
        call.args[2] for call in create_event.await_args_list if call.args[1] == "PH_CORRECTED"
    )
    assert payload["effective_ml"] == pytest.approx(3.0)
    assert payload["duration_ms"] == 1500
    ph_update = next(u for u in pid_repo.upsert_calls[0]["updates"] if u["pid_type"] == "ph")
    assert ph_update["last_output_ms"] == 1500
    observation = next(
        call.args[2]
        for call in create_event.await_args_list
        if call.args[1] == "CORRECTION_OBSERVATION_EVALUATED"
    )
    assert observation["dose_amount_ml"] == pytest.approx(3.0)
    assert observation["expected_effect"] == pytest.approx(0.6)
    learned = pid_repo.upsert_calls[-1]["updates"][0]["stats"]["adaptive"]["gains"]["ph_up_gain_per_ml"]["ema"]
    assert learned == pytest.approx(observation["learning_effect"] / 3.0)


class _DoseAccountRepository:
    def __init__(self) -> None:
        self.marked: list[int] = []

    async def mark_dose_accounted(self, *, ae_command_id: int, now: datetime) -> bool:
        self.marked.append(int(ae_command_id))
        return True


async def test_corr_dose_ec_marks_accounted_after_pid_persist():
    corr = _base_corr(
        corr_step="corr_dose_ec",
        needs_ec=True,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_amount_ml=2.0,
        ec_duration_ms=2000,
    )
    account_repo = _DoseAccountRepository()
    gateway = _MockGateway(command_statuses=[{
        "ae_command_id": 77,
        "cmd": "dose",
        "terminal_status": "DONE",
    }])
    gateway._command_repository = account_repo
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        "ae3lite.application.handlers.correction.create_zone_event",
        AsyncMock(return_value=None),
    )
    try:
        outcome = await _make_handler(
            gateway=gateway,
            pid_repo=_MockPidStateRepository(),
        ).run(task=_make_task(corr=corr), plan=_MockPlan(), stage_def=None, now=NOW)
    finally:
        monkeypatch.undo()
    assert outcome.correction.corr_step == "corr_wait_ec"
    assert account_repo.marked == [77]


async def test_corr_dose_ec_pid_failure_does_not_mark_accounted():
    class _BoomPid(_MockPidStateRepository):
        async def upsert_states(self, **kwargs):
            raise RuntimeError("pid down")

    corr = _base_corr(
        corr_step="corr_dose_ec",
        needs_ec=True,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_amount_ml=2.0,
        ec_duration_ms=2000,
    )
    account_repo = _DoseAccountRepository()
    gateway = _MockGateway(command_statuses=[{
        "ae_command_id": 78,
        "cmd": "dose",
        "terminal_status": "DONE",
    }])
    gateway._command_repository = account_repo
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        "ae3lite.application.handlers.correction.create_zone_event",
        AsyncMock(return_value=None),
    )
    try:
        with pytest.raises(TaskExecutionError) as raised:
            await _make_handler(gateway=gateway, pid_repo=_BoomPid()).run(
                task=_make_task(corr=corr),
                plan=_MockPlan(),
                stage_def=None,
                now=NOW,
            )
        assert raised.value.code == "corr_pid_state_persist_failed"
    finally:
        monkeypatch.undo()
    assert account_repo.marked == []


async def test_corr_wait_ec_observes_response_and_returns_to_check():
    """corr_wait_ec: after hold/observe returns to corr_check, without piggyback PH dose."""
    corr = _base_corr(
        corr_step="corr_wait_ec",
        attempt=2,
        ec_attempt=1,
        needs_ec=True,
        ec_amount_ml=2.0,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_duration_ms=1000,
        wait_until=NOW - timedelta(seconds=1),
    )
    runtime = dict(RUNTIME)
    runtime["pid_state"] = {
        "ec": {
            "last_dose_at": NOW - timedelta(seconds=12),
            "last_measured_value": 1.0,
            "no_effect_count": 0,
        }
    }
    task = _make_task(corr=corr)
    pid_repo = _MockPidStateRepository()
    monitor = _MockRuntimeMonitor(ec_samples=[
        {"ts": NOW - timedelta(seconds=4), "value": 1.35},
        {"ts": NOW - timedelta(seconds=2), "value": 1.4},
        {"ts": NOW, "value": 1.45},
    ])
    handler = _make_handler(monitor=monitor, pid_repo=pid_repo)
    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_check"
    assert outcome.correction.attempt == 0   # reaction detected → counters reset
    assert outcome.correction.ec_attempt == 0
    assert outcome.correction.needs_ec is False
    assert pid_repo.feedforward_cleared == []


async def test_corr_wait_ec_preserves_pending_ph_for_next_corr_check():
    corr = _base_corr(
        corr_step="corr_wait_ec",
        attempt=2,
        ec_attempt=1,
        needs_ec=True,
        ec_amount_ml=2.0,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_duration_ms=1000,
        needs_ph_down=True,
        ph_amount_ml=1.5,
        ph_node_uid="ph-node",
        ph_channel="ph_down_pump",
        ph_duration_ms=1500,
        wait_until=NOW - timedelta(seconds=1),
    )
    runtime = dict(RUNTIME)
    runtime["pid_state"] = {
        "ec": {
            "last_dose_at": NOW - timedelta(seconds=12),
            "last_measured_value": 1.0,
            "no_effect_count": 0,
        }
    }
    task = _make_task(corr=corr)
    monitor = _MockRuntimeMonitor(ec_samples=[
        {"ts": NOW - timedelta(seconds=4), "value": 1.35},
        {"ts": NOW - timedelta(seconds=2), "value": 1.4},
        {"ts": NOW, "value": 1.45},
    ])
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_check"
    assert outcome.correction.needs_ec is False
    assert outcome.correction.needs_ph_down is True
    assert outcome.correction.ph_node_uid == "ph-node"
    assert outcome.correction.ph_channel == "ph_down_pump"
    assert outcome.correction.ph_amount_ml == 1.5


async def test_corr_wait_ec_interrupts_to_prepare_when_solution_fill_completed(monkeypatch: pytest.MonkeyPatch):
    corr = _base_corr(
        corr_step="corr_wait_ec",
        attempt=2,
        ec_attempt=1,
        needs_ec=True,
        ec_amount_ml=2.0,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_duration_ms=1000,
        wait_until=NOW - timedelta(seconds=1),
    )
    task = _make_task(corr=corr, current_stage="solution_fill_check", workflow_phase="tank_filling")
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    monitor = _MockRuntimeMonitor(
        ph=6.8,
        ec=0.7,
        solution_max_triggered=True,
        solution_min_triggered=True,
    )
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=RUNTIME), stage_def=None, now=NOW)

    assert outcome.kind == "transition"
    assert outcome.next_stage == "solution_fill_stop_to_prepare"
    assert create_event.await_args.args[1] == "CORRECTION_INTERRUPTED_STAGE_COMPLETE"
    payload = create_event.await_args.args[2]
    assert payload["next_stage"] == "solution_fill_stop_to_prepare"
    assert payload["reason"] == "solution_tank_full"
    assert payload["targets_reached"] is False
    assert payload["targets_in_tolerance"] is False
    assert payload["workflow_ready"] is False


async def test_corr_wait_ec_interrupts_to_ready_when_solution_fill_completed_and_targets_reached(
    monkeypatch: pytest.MonkeyPatch,
):
    corr = _base_corr(
        corr_step="corr_wait_ec",
        attempt=2,
        ec_attempt=1,
        needs_ec=True,
        ec_amount_ml=2.0,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_duration_ms=1000,
        wait_until=NOW - timedelta(seconds=1),
    )
    task = _make_task(corr=corr, current_stage="solution_fill_check", workflow_phase="tank_filling")
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    monitor = _MockRuntimeMonitor(
        ph=6.0,
        ec=2.0,
        solution_max_triggered=True,
        solution_min_triggered=True,
    )
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())
    runtime = dict(RUNTIME)
    runtime["target_ec_prepare_min"] = 1.9
    runtime["target_ec_prepare_max"] = 2.1

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "transition"
    assert outcome.next_stage == "solution_fill_stop_to_ready"
    payload = create_event.await_args.args[2]
    assert payload["next_stage"] == "solution_fill_stop_to_ready"
    assert payload["targets_reached"] is True
    assert payload["targets_in_tolerance"] is True
    assert payload["workflow_ready"] is True


async def test_corr_wait_ec_solution_change_interrupts_to_refill_confirm(monkeypatch: pytest.MonkeyPatch):
    corr = _base_corr(
        corr_step="corr_wait_ec",
        attempt=2,
        ec_attempt=1,
        needs_ec=True,
        ec_amount_ml=2.0,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_duration_ms=1000,
        wait_until=NOW - timedelta(seconds=1),
    )
    task = _make_task(
        corr=corr,
        current_stage="solution_fill_check",
        workflow_phase="tank_filling",
        task_type="solution_change",
    )
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    monitor = _MockRuntimeMonitor(
        ph=6.0,
        ec=2.0,
        solution_max_triggered=True,
        solution_min_triggered=True,
    )
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=RUNTIME), stage_def=None, now=NOW)

    assert outcome.kind == "transition"
    assert outcome.next_stage == "solution_fill_stop_to_refill_confirm"
    payload = create_event.await_args.args[2]
    assert payload["next_stage"] == "solution_fill_stop_to_refill_confirm"
    assert payload["reason"] == "solution_tank_full"


async def test_interrupt_for_solution_fill_completion_raises_when_level_unavailable(monkeypatch: pytest.MonkeyPatch):
    patch_fetch_zone_nodes_diagnostics(monkeypatch)
    corr = _base_corr(corr_step="corr_wait_ec", attempt=2)
    task = _make_task(corr=corr, current_stage="solution_fill_check", workflow_phase="tank_filling")
    monitor = _MockRuntimeMonitor(has_level=False)
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    with pytest.raises(TaskExecutionError) as exc_info:
        await handler._interrupt_for_solution_fill_completion(
            task=task,
            plan=_MockPlan(runtime=RUNTIME),
            corr=corr,
            now=NOW,
        )

    assert exc_info.value.code == "two_tank_solution_level_unavailable"


async def test_interrupt_for_solution_fill_completion_raises_when_level_stale(monkeypatch: pytest.MonkeyPatch):
    patch_fetch_zone_nodes_diagnostics(monkeypatch)
    corr = _base_corr(corr_step="corr_wait_ec", attempt=2)
    task = _make_task(corr=corr, current_stage="solution_fill_check", workflow_phase="tank_filling")
    monitor = _MockRuntimeMonitor(solution_max_triggered=True, level_stale=True)
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    with pytest.raises(TaskExecutionError) as exc_info:
        await handler._interrupt_for_solution_fill_completion(
            task=task,
            plan=_MockPlan(runtime=RUNTIME),
            corr=corr,
            now=NOW,
        )

    assert exc_info.value.code == "two_tank_solution_level_stale"


async def test_interrupt_for_solution_fill_completion_raises_when_stale_untriggered(
    monkeypatch: pytest.MonkeyPatch,
):
    patch_fetch_zone_nodes_diagnostics(monkeypatch)
    corr = _base_corr(corr_step="corr_wait_ec", attempt=2)
    task = _make_task(corr=corr, current_stage="solution_fill_check", workflow_phase="tank_filling")
    monitor = _MockRuntimeMonitor(solution_max_triggered=False, level_stale=True)
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    with pytest.raises(TaskExecutionError) as exc_info:
        await handler._interrupt_for_solution_fill_completion(
            task=task,
            plan=_MockPlan(runtime=RUNTIME),
            corr=corr,
            now=NOW,
        )

    assert exc_info.value.code == "two_tank_solution_level_stale"


async def test_interrupt_for_solution_fill_completion_raises_when_min_level_unavailable(monkeypatch: pytest.MonkeyPatch):
    patch_fetch_zone_nodes_diagnostics(monkeypatch)
    corr = _base_corr(corr_step="corr_wait_ec", attempt=2)
    task = _make_task(corr=corr, current_stage="solution_fill_check", workflow_phase="tank_filling")

    class _MaxOnlyMonitor(_MockRuntimeMonitor):
        async def read_level_switch(self, *, zone_id, sensor_labels, threshold, telemetry_max_age_sec, allow_initial_event_fallback=False):
            labels = [str(label) for label in sensor_labels]
            if "level_solution_max" in labels:
                return {
                    "has_level": True,
                    "is_stale": False,
                    "is_triggered": True,
                }
            return {
                "has_level": False,
                "is_stale": False,
                "is_triggered": False,
            }

    handler = _make_handler(monitor=_MaxOnlyMonitor(), pid_repo=_MockPidStateRepository())

    with pytest.raises(TaskExecutionError) as exc_info:
        await handler._interrupt_for_solution_fill_completion(
            task=task,
            plan=_MockPlan(runtime=RUNTIME),
            corr=corr,
            now=NOW,
        )

    assert exc_info.value.code == "two_tank_solution_min_level_unavailable"


async def test_corr_wait_ec_continues_when_solution_max_not_triggered():
    corr = _base_corr(corr_step="corr_wait_ec", attempt=2)
    task = _make_task(corr=corr, current_stage="solution_fill_check", workflow_phase="tank_filling")
    monitor = _MockRuntimeMonitor(
        solution_max_triggered=False,
        solution_min_triggered=True,
    )
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    outcome = await handler._interrupt_for_solution_fill_completion(
        task=task,
        plan=_MockPlan(runtime=RUNTIME),
        corr=corr,
        now=NOW,
    )

    assert outcome is None


async def test_corr_wait_ec_stale_telemetry_retries_in_30s():
    """corr_wait_ec: stale telemetry в observe window должен ретраиться, а не фейлить таск."""
    corr = _base_corr(
        corr_step="corr_wait_ec",
        attempt=2,
        ec_attempt=1,
        needs_ec=True,
        ec_amount_ml=2.0,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_duration_ms=1000,
        wait_until=NOW - timedelta(seconds=1),
    )
    runtime = dict(RUNTIME)
    runtime["pid_state"] = {
        "ec": {
            "last_dose_at": NOW - timedelta(seconds=12),
            "last_measured_value": 1.0,
            "no_effect_count": 0,
        }
    }
    task = _make_task(corr=corr)
    monitor = _MockRuntimeMonitor(ec_stale=True)
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_wait_ec"
    assert outcome.due_delay_sec == 30.0


async def test_corr_check_stale_telemetry_logs_freshness_event(monkeypatch: pytest.MonkeyPatch):
    corr = _base_corr(corr_step="corr_check", attempt=2)
    task = _make_task(corr=corr)
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    monitor = _MockRuntimeMonitor(ph_stale=True)
    handler = _make_handler(monitor=monitor)

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.due_delay_sec == 30.0
    create_event.assert_awaited_once()
    assert create_event.await_args.args[1] == "CORRECTION_SKIPPED_FRESHNESS"
    payload = create_event.await_args.args[2]
    assert payload["sensor_scope"] == "decision_window"
    assert payload["retry_after_sec"] == 30.0
    assert payload["stage"] == "solution_fill_check"
    assert payload["workflow_phase"] == "tank_filling"


async def test_corr_check_window_not_ready_logs_event(monkeypatch: pytest.MonkeyPatch):
    corr = _base_corr(corr_step="corr_check", attempt=1)
    task = _make_task(corr=corr)
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    monitor = _MockRuntimeMonitor(
        ph_samples=[
          {"ts": NOW - timedelta(seconds=2), "value": 6.0},
          {"ts": NOW, "value": 6.0},
        ],
        ec_samples=[
          {"ts": NOW - timedelta(seconds=4), "value": 1.8},
          {"ts": NOW - timedelta(seconds=2), "value": 1.85},
          {"ts": NOW, "value": 1.9},
        ],
    )
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_check"
    assert outcome.due_delay_sec == 2.0
    create_event.assert_awaited_once()
    assert create_event.await_args.args[1] == "CORRECTION_SKIPPED_WINDOW_NOT_READY"
    payload = create_event.await_args.args[2]
    assert payload["sensor_scope"] == "decision_window"
    assert payload["ph_reason"] == "insufficient_samples"
    assert payload["ph_sample_count"] == 2
    assert payload["ph_window_min_samples"] == 3
    assert payload["ph_telemetry_period_sec"] == 2
    assert payload["ph_since_ts"] is not None
    assert payload["ph_latest_sample_ts"] is not None
    assert payload["ec_reason"] is None
    assert payload["ec_window_min_samples"] is None
    assert payload["ec_telemetry_period_sec"] is None
    assert payload["ec_since_ts"] is None
    assert payload["ec_latest_sample_ts"] is None
    assert payload["retry_after_sec"] == 2.0


async def test_corr_check_window_not_ready_does_not_accumulate_integral(
    monkeypatch: pytest.MonkeyPatch,
):
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    corr = _base_corr(corr_step="corr_check", attempt=1)
    task = _make_task(corr=corr)
    runtime = deepcopy(RUNTIME)
    stale_at = NOW - timedelta(minutes=10)
    runtime["pid_state"] = {
        "ec": {
            "integral": 1.25,
            "prev_error": 0.4,
            "prev_derivative": 0.0,
            "last_measurement_at": stale_at,
            "last_measured_value": 1.0,
        },
        "ph": {
            "integral": 0.5,
            "prev_error": 0.2,
            "prev_derivative": 0.0,
            "last_measurement_at": stale_at,
            "last_measured_value": 6.2,
        },
    }
    pid_repo = _MockPidStateRepository()
    monitor = _MockRuntimeMonitor(
        ph_samples=[
            {"ts": NOW - timedelta(seconds=2), "value": 6.0},
            {"ts": NOW, "value": 6.0},
        ],
        ec_samples=[
            {"ts": NOW - timedelta(seconds=4), "value": 1.8},
            {"ts": NOW - timedelta(seconds=2), "value": 1.85},
            {"ts": NOW, "value": 1.9},
        ],
    )
    handler = _make_handler(monitor=monitor, pid_repo=pid_repo)

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert pid_repo.upsert_calls
    by_type = {item["pid_type"]: item for item in pid_repo.upsert_calls[-1]["updates"]}
    assert by_type["ec"]["integral"] == 1.25
    assert by_type["ph"]["integral"] == 0.5
    assert by_type["ec"]["last_measurement_at"] == NOW.replace(tzinfo=None)


async def test_corr_check_zero_sample_window_does_not_reactivate_solution_fill_stage() -> None:
    """solution_fill_check keeps sensors hot — empty window must not loop reactivation."""
    corr = _base_corr(corr_step="corr_check", attempt=1, activated_here=False, stabilization_sec=45)
    task = _make_task(corr=corr)
    monitor = _MockRuntimeMonitor(ph_samples=[], ec_samples=[])
    gateway = _MockGateway()
    handler = _make_handler(monitor=monitor, gateway=gateway, pid_repo=_MockPidStateRepository())

    create_event = AsyncMock(return_value=None)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    try:
        outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)
    finally:
        monkeypatch.undo()

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_check"
    assert outcome.correction.activated_here is False
    # May probe irr_state, but must not dispatch activate_sensor_mode.
    activate_cmds = [
        cmd
        for call in gateway.calls
        for cmd in call.get("commands", ())
        if (cmd.payload or {}).get("cmd") == "activate_sensor_mode"
    ]
    assert activate_cmds == []
    create_event.assert_awaited_once()
    assert create_event.await_args.args[1] == "CORRECTION_SKIPPED_WINDOW_NOT_READY"


async def test_corr_check_zero_sample_window_reactivates_non_persistent_stage() -> None:
    """Stages outside persistent sensor-mode set still re-activate on empty window."""
    corr = _base_corr(corr_step="corr_check", attempt=1, activated_here=False, stabilization_sec=45)
    task = _make_task(corr=corr, current_stage="manual_correction_check", workflow_phase="tank_filling")
    monitor = _MockRuntimeMonitor(ph_samples=[], ec_samples=[])
    gateway = _MockGateway()
    handler = _make_handler(monitor=monitor, gateway=gateway, pid_repo=_MockPidStateRepository())

    create_event = AsyncMock(return_value=None)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    try:
        outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)
    finally:
        monkeypatch.undo()

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_wait_stable"
    assert outcome.correction.activated_here is False
    assert outcome.due_delay_sec == 45
    activate_cmds = [
        cmd
        for call in gateway.calls
        for cmd in call.get("commands", ())
        if (cmd.payload or {}).get("cmd") == "activate_sensor_mode"
    ]
    assert len(activate_cmds) == 1
    assert create_event.await_args.args[1] == "CORRECTION_SENSOR_MODE_REACTIVATED"


async def test_corr_check_irrigation_stage_does_not_reactivate_already_active_sensor_mode() -> None:
    corr = _base_corr(corr_step="corr_check", attempt=1, activated_here=False, stabilization_sec=45)
    task = _make_task(corr=corr, current_stage="irrigation_check", workflow_phase="irrigating")
    monitor = _MockRuntimeMonitor(ph_samples=[], ec_samples=[])
    gateway = _MockGateway()
    handler = _make_handler(monitor=monitor, gateway=gateway, pid_repo=_MockPidStateRepository())

    create_event = AsyncMock(return_value=None)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    try:
        outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)
    finally:
        monkeypatch.undo()

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_check"
    assert outcome.due_delay_sec == 6.0
    assert len(gateway.calls) == 0
    create_event.assert_awaited_once()
    assert create_event.await_args.args[1] == "CORRECTION_SKIPPED_WINDOW_NOT_READY"


async def test_corr_check_low_water_logs_skip_event(monkeypatch: pytest.MonkeyPatch):
    corr = _base_corr(corr_step="corr_check", attempt=2)
    task = _make_task(corr=corr)
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    monitor = _MockRuntimeMonitor(ph=6.3, ec=1.1, solution_min_triggered=False)
    handler = _make_handler(monitor=monitor)

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.due_delay_sec == 60.0
    create_event.assert_awaited_once()
    assert create_event.await_args.args[1] == "CORRECTION_SKIPPED_WATER_LEVEL"
    payload = create_event.await_args.args[2]
    assert payload["water_level_pct"] == pytest.approx(0.0)
    assert payload["current_ph"] == pytest.approx(6.3)
    assert payload["current_ec"] == pytest.approx(1.1)
    assert payload["retry_after_sec"] == 60.0


async def test_corr_wait_ph_observes_response_and_clears_dose_plan():
    """corr_wait_ph: observe pH response, bump attempt, clear dose plan, go to corr_check."""
    corr = _base_corr(
        corr_step="corr_wait_ph",
        attempt=2,
        ph_attempt=1,
        needs_ph_up=True, ph_node_uid="ph-node", ph_channel="ph_up_pump", ph_duration_ms=1000,
        ph_amount_ml=2.0,
        wait_until=NOW - timedelta(seconds=1),
    )
    runtime = dict(RUNTIME)
    runtime["pid_state"] = {
        "ph": {
            "last_dose_at": NOW - timedelta(seconds=12),
            "last_measured_value": 5.6,
            "no_effect_count": 0,
        }
    }
    task = _make_task(corr=corr)
    monitor = _MockRuntimeMonitor(ph_samples=[
        {"ts": NOW - timedelta(seconds=4), "value": 5.8},
        {"ts": NOW - timedelta(seconds=2), "value": 5.95},
        {"ts": NOW, "value": 6.0},
    ])
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())
    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    c = outcome.correction
    assert c.corr_step == "corr_check"
    assert c.attempt == 0    # reaction detected → counters reset
    assert c.ph_attempt == 0
    assert c.needs_ec is False
    assert c.ec_node_uid is None
    assert c.needs_ph_up is False
    assert c.ph_node_uid is None


async def test_corr_wait_ec_three_no_effect_attempts_fail_closed_solution_fill(monkeypatch: pytest.MonkeyPatch):
    corr = _base_corr(
        corr_step="corr_wait_ec",
        attempt=2,
        ec_attempt=1,
        needs_ec=True,
        ec_amount_ml=2.0,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_duration_ms=1000,
        wait_until=NOW - timedelta(seconds=1),
    )
    runtime = dict(RUNTIME)
    runtime["pid_state"] = {
        "ec": {
            "last_dose_at": NOW - timedelta(seconds=12),
            "last_measured_value": 1.0,
            "no_effect_count": 2,
        }
    }
    task = _make_task(corr=corr)
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    monitor = _MockRuntimeMonitor(ec_samples=[
        {"ts": NOW - timedelta(seconds=4), "value": 1.01},
        {"ts": NOW - timedelta(seconds=2), "value": 1.02},
        {"ts": NOW, "value": 1.01},
    ])
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "transition"
    assert outcome.next_stage == "solution_fill_timeout_stop"
    from ae3lite.hydraulics.failure_report import drain_upward_reports

    reports = drain_upward_reports()
    assert len(reports) == 1
    assert reports[0].message == (
        "Коррекция EC не дала наблюдаемого эффекта 3 раз подряд."
    )
    assert create_event.await_count == 2
    observation_call = create_event.await_args_list[0]
    assert observation_call.args[1] == "CORRECTION_OBSERVATION_EVALUATED"
    observation_payload = observation_call.args[2]
    assert observation_payload["pid_type"] == "ec"
    assert observation_payload["actual_effect"] == pytest.approx(0.01)
    assert observation_payload["expected_effect"] == pytest.approx(0.4)
    assert observation_payload["threshold_effect"] == pytest.approx(0.1)
    assert observation_payload["is_no_effect"] is True
    assert observation_payload["no_effect_count_next"] == 3
    assert observation_payload["dose_amount_ml"] == pytest.approx(2.0)
    assert observation_payload["observe_seq"] == 1
    assert observation_payload["correction_window_id"] == "task:6:tank_filling:solution_fill_check"
    no_effect_call = create_event.await_args_list[1]
    assert no_effect_call.args[1] == "CORRECTION_NO_EFFECT"
    payload = no_effect_call.args[2]
    assert payload["pid_type"] == "ec"
    assert payload["actual_effect"] == pytest.approx(0.02)
    assert payload["threshold_effect"] == pytest.approx(0.1)
    assert payload["no_effect_limit"] == 3


async def test_corr_wait_ec_logs_observation_evaluation_for_reaction(monkeypatch: pytest.MonkeyPatch):
    corr = _base_corr(
        corr_step="corr_wait_ec",
        attempt=4,
        ec_attempt=3,
        ph_attempt=2,
        needs_ec=True,
        ec_amount_ml=2.0,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_duration_ms=1000,
        wait_until=NOW - timedelta(seconds=1),
    )
    runtime = dict(RUNTIME)
    runtime["pid_state"] = {
        "ec": {
            "last_dose_at": NOW - timedelta(seconds=12),
            "last_measured_value": 1.0,
            "no_effect_count": 1,
        }
    }
    task = _make_task(corr=corr)
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    monitor = _MockRuntimeMonitor(ec_samples=[
        {"ts": NOW - timedelta(seconds=4), "value": 1.35},
        {"ts": NOW - timedelta(seconds=2), "value": 1.40},
        {"ts": NOW, "value": 1.45},
    ])
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.attempt == 0
    assert outcome.correction.ec_attempt == 0
    assert outcome.correction.ph_attempt == 0
    assert create_event.await_count == 1
    assert create_event.await_args.args[1] == "CORRECTION_OBSERVATION_EVALUATED"
    payload = create_event.await_args.args[2]
    assert payload["pid_type"] == "ec"
    assert payload["actual_effect"] == pytest.approx(0.4)
    assert payload["peak_effect"] == pytest.approx(0.45)
    assert payload["expected_effect"] == pytest.approx(0.4)
    assert payload["threshold_effect"] == pytest.approx(0.1)
    assert payload["is_no_effect"] is False
    assert payload["no_effect_count_next"] == 0
    assert payload["dose_amount_ml"] == pytest.approx(2.0)
    assert payload["observe_seq"] == 3
    assert payload["correction_window_id"] == "task:6:tank_filling:solution_fill_check"


async def test_corr_wait_ec_wave_response_does_not_increment_attempts(monkeypatch: pytest.MonkeyPatch):
    corr = _base_corr(
        corr_step="corr_wait_ec",
        attempt=3,
        ec_attempt=2,
        ph_attempt=1,
        needs_ec=True,
        ec_amount_ml=2.0,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_duration_ms=1000,
        wait_until=NOW - timedelta(seconds=1),
    )
    runtime = dict(RUNTIME)
    runtime["pid_state"] = {
        "ec": {
            "last_dose_at": NOW - timedelta(seconds=12),
            "last_measured_value": 1.0,
            "no_effect_count": 1,
        }
    }
    task = _make_task(corr=corr)
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    pid_repo = _MockPidStateRepository()
    monitor = _MockRuntimeMonitor(ec_samples=[
        {"ts": NOW - timedelta(seconds=4), "value": 1.14},
        {"ts": NOW - timedelta(seconds=2), "value": 1.07},
        {"ts": NOW, "value": 1.05},
    ])
    handler = _make_handler(monitor=monitor, pid_repo=pid_repo)

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.attempt == 0
    assert outcome.correction.ec_attempt == 0
    assert create_event.await_count == 1
    payload = create_event.await_args.args[2]
    assert payload["is_no_effect"] is False
    assert payload["wave_detected"] is True
    assert payload["peak_effect"] == pytest.approx(0.14)
    assert payload["actual_effect"] == pytest.approx(0.07)
    assert payload["retention_ratio"] == pytest.approx(0.5)
    assert pid_repo.upsert_calls
    adaptive_stats = pid_repo.upsert_calls[-1]["updates"][0]["stats"]["adaptive"]
    assert adaptive_stats["gains"]["ec_gain_per_ml"]["observations"] == 1
    assert adaptive_stats["wave_score_ema"] == pytest.approx(0.5)


async def test_corr_dose_ec_uses_learned_observation_timing_from_pid_state_stats():
    corr = _base_corr(
        corr_step="corr_dose_ec",
        needs_ec=True,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_duration_ms=900,
        ec_amount_ml=2.0,
    )
    runtime = dict(RUNTIME)
    runtime["pid_state"] = {
        "ec": {
            "stats": {
                "adaptive": {
                    "timing": {
                        "transport_delay_sec_ema": 9,
                        "settle_sec_ema": 7,
                        "observations": 4,
                    }
                }
            }
        }
    }
    task = _make_task(corr=corr)
    pid_repo = _MockPidStateRepository()
    handler = _make_handler(pid_repo=pid_repo)

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.due_delay_sec == 16
    assert pid_repo.upsert_calls[-1]["updates"][0]["hold_until"] == NOW + timedelta(seconds=16)


async def test_corr_wait_ec_stale_telemetry_logs_freshness_event(monkeypatch: pytest.MonkeyPatch):
    corr = _base_corr(
        corr_step="corr_wait_ec",
        attempt=2,
        ec_attempt=1,
        needs_ec=True,
        ec_amount_ml=2.0,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_duration_ms=1000,
        wait_until=NOW - timedelta(seconds=1),
    )
    runtime = dict(RUNTIME)
    runtime["pid_state"] = {
        "ec": {
            "last_dose_at": NOW - timedelta(seconds=12),
            "last_measured_value": 1.0,
            "no_effect_count": 0,
        }
    }
    task = _make_task(corr=corr)
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    monitor = _MockRuntimeMonitor(ec_stale=True)
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.due_delay_sec == 30.0
    create_event.assert_awaited_once()
    assert create_event.await_args.args[1] == "CORRECTION_SKIPPED_FRESHNESS"
    payload = create_event.await_args.args[2]
    assert payload["sensor_scope"] == "observe_window"
    assert payload["sensor_type"] == "EC"
    assert payload["pid_type"] == "ec"
    assert payload["retry_after_sec"] == 30.0


async def test_corr_wait_ec_insufficient_samples_retries_without_zone_event(
    monkeypatch: pytest.MonkeyPatch,
):
    """Observe poll с sample_count < min — retry без CORRECTION_SKIPPED_WINDOW_NOT_READY spam."""
    corr = _base_corr(
        corr_step="corr_wait_ec",
        attempt=2,
        ec_attempt=1,
        needs_ec=True,
        ec_amount_ml=2.0,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_duration_ms=1000,
        wait_until=NOW - timedelta(seconds=1),
    )
    runtime = dict(RUNTIME)
    runtime["pid_state"] = {
        "ec": {
            "last_dose_at": NOW - timedelta(seconds=12),
            "last_measured_value": 1.0,
            "no_effect_count": 0,
        }
    }
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    monitor = _MockRuntimeMonitor(ec_samples=[
        {"ts": NOW - timedelta(seconds=2), "value": 1.4},
        {"ts": NOW, "value": 1.4},
    ])
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    outcome = await handler.run(task=_make_task(corr=corr), plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_wait_ec"
    assert outcome.due_delay_sec == 2
    create_event.assert_not_awaited()


async def test_corr_wait_ec_short_time_coverage_retries_without_pid_update(
    monkeypatch: pytest.MonkeyPatch,
):
    corr = _base_corr(
        corr_step="corr_wait_ec",
        ec_attempt=1,
        needs_ec=True,
        ec_amount_ml=2.0,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_duration_ms=1000,
        wait_until=NOW - timedelta(seconds=1),
    )
    runtime = dict(RUNTIME)
    runtime["pid_state"] = {
        "ec": {
            "last_dose_at": NOW - timedelta(seconds=12),
            "last_measured_value": 1.0,
            "no_effect_count": 0,
        }
    }
    pid_repo = _MockPidStateRepository()
    monitor = _MockRuntimeMonitor(ec_samples=[
        {"ts": NOW - timedelta(seconds=2), "value": 1.35},
        {"ts": NOW - timedelta(seconds=1), "value": 1.40},
        {"ts": NOW, "value": 1.45},
    ])
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    handler = _make_handler(monitor=monitor, pid_repo=pid_repo)

    outcome = await handler.run(
        task=_make_task(corr=corr),
        plan=_MockPlan(runtime=runtime),
        stage_def=None,
        now=NOW,
    )

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_wait_ec"
    assert outcome.due_delay_sec == 2
    assert pid_repo.upsert_calls == []
    create_event.assert_not_awaited()


async def test_corr_check_prepare_recirc_retry_limit_transitions_window_exhausted():
    corr = _base_corr(corr_step="corr_check", attempt=2, max_attempts=1)
    task = _make_task(
        corr=corr,
        current_stage="prepare_recirculation_check",
        workflow_phase="tank_recirc",
        stage_retry_count=2,
    )
    monitor = _MockRuntimeMonitor(ph=4.0, ec=0.5)
    handler = _make_handler(monitor=monitor)

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "transition"
    assert outcome.next_stage == "prepare_recirculation_window_exhausted"
    assert outcome.stage_retry_count == 2


async def test_corr_prepare_recirc_deadline_preempts_active_correction_window():
    corr = _base_corr(corr_step="corr_wait_ec", attempt=4, ec_attempt=4, ph_attempt=3)
    task = _make_task(
        corr=corr,
        current_stage="prepare_recirculation_check",
        workflow_phase="tank_recirc",
        stage_deadline_at=NOW - timedelta(seconds=1),
        stage_retry_count=1,
    )
    handler = _make_handler()

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "transition"
    assert outcome.next_stage == "prepare_recirculation_window_exhausted"
    assert outcome.stage_retry_count == 1


async def test_corr_prepare_recirc_imminent_deadline_skips_probe_and_exhausts_window():
    corr = _base_corr(corr_step="corr_check", attempt=4, ec_attempt=2, ph_attempt=1)
    task = _make_task(
        corr=corr,
        current_stage="prepare_recirculation_check",
        workflow_phase="tank_recirc",
        stage_deadline_at=NOW + timedelta(seconds=4),
        stage_retry_count=1,
    )
    monitor = _MockRuntimeMonitor(ph=6.4, ec=1.2)
    gateway = _MockGateway()
    handler = _make_handler(monitor=monitor, gateway=gateway)

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "transition"
    assert outcome.next_stage == "prepare_recirculation_window_exhausted"
    assert outcome.stage_retry_count == 1
    assert gateway.calls == []
    assert monitor.irr_reads == 0


async def test_corr_prepare_recirc_six_seconds_to_deadline_still_skips_probe():
    corr = _base_corr(corr_step="corr_check", attempt=4, ec_attempt=2, ph_attempt=1)
    task = _make_task(
        corr=corr,
        current_stage="prepare_recirculation_check",
        workflow_phase="tank_recirc",
        stage_deadline_at=NOW + timedelta(seconds=6),
        stage_retry_count=1,
    )
    monitor = _MockRuntimeMonitor(ph=6.4, ec=1.2)
    gateway = _MockGateway()
    handler = _make_handler(monitor=monitor, gateway=gateway)

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "transition"
    assert outcome.next_stage == "prepare_recirculation_window_exhausted"
    assert outcome.stage_retry_count == 1
    assert gateway.calls == []
    assert monitor.irr_reads == 0


async def test_corr_prepare_recirc_late_cooldown_retry_exhausts_window_before_next_probe():
    class _PlannerCooldownStub:
        def is_within_tolerance(self, **kwargs):
            return False

        def build_dose_plan(self, **kwargs):
            return DosePlan(retry_after_sec=2.0)

    corr = _base_corr(corr_step="corr_check", attempt=1, ec_attempt=2, ph_attempt=1)
    task = _make_task(
        corr=corr,
        current_stage="prepare_recirculation_check",
        workflow_phase="tank_recirc",
        stage_deadline_at=NOW + timedelta(seconds=9),
        stage_retry_count=2,
    )
    monitor = _MockRuntimeMonitor(ph=6.8, ec=0.7)
    gateway = _MockGateway()
    handler = _make_handler(
        monitor=monitor,
        gateway=gateway,
        pid_repo=_MockPidStateRepository(),
        planner=_PlannerCooldownStub(),
    )

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=dict(RUNTIME)), stage_def=None, now=NOW)

    assert outcome.kind == "transition"
    assert outcome.next_stage == "prepare_recirculation_window_exhausted"
    assert outcome.stage_retry_count == 2
    assert gateway.calls == []
    assert monitor.irr_reads == 0


async def test_corr_solution_fill_deadline_preempts_active_correction_window():
    corr = _base_corr(corr_step="corr_wait_ph", attempt=4, ec_attempt=3, ph_attempt=3)
    task = _make_task(
        corr=corr,
        current_stage="solution_fill_check",
        workflow_phase="tank_filling",
        stage_deadline_at=NOW - timedelta(seconds=1),
    )
    handler = _make_handler()

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "transition"
    assert outcome.next_stage == "solution_fill_timeout_stop"


async def test_corr_irrigation_deadline_preempts_to_ready_when_targets_reached(monkeypatch):
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.base.create_zone_event", create_event)
    corr = _base_corr(corr_step="corr_wait_ph", attempt=4, ec_attempt=3, ph_attempt=3)
    task = _make_task(
        corr=corr,
        current_stage="irrigation_check",
        workflow_phase="irrigating",
        stage_deadline_at=NOW - timedelta(seconds=1),
    )
    handler = _make_handler(monitor=_MockRuntimeMonitor(ph=6.0, ec=2.0))

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "transition"
    assert outcome.next_stage == "irrigation_stop_to_ready"
    assert create_event.await_args.args[1] == "CORRECTION_COMPLETE"
    assert create_event.await_args.args[2]["chemistry_outcome"] == "targets_achieved"
    assert create_event.await_args.args[2]["ph_deadband"] == pytest.approx(0.04)


async def test_corr_irrigation_deadline_preempts_to_ready_when_targets_not_reached(monkeypatch):
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.base.create_zone_event", create_event)
    corr = _base_corr(corr_step="corr_wait_ec", attempt=4, ec_attempt=3, ph_attempt=3)
    task = _make_task(
        corr=corr,
        current_stage="irrigation_check",
        workflow_phase="irrigating",
        stage_deadline_at=NOW - timedelta(seconds=1),
    )
    handler = _make_handler(monitor=_MockRuntimeMonitor(ph=6.4, ec=1.2))

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "transition"
    assert outcome.next_stage == "irrigation_stop_to_ready"
    assert create_event.await_args.args[1] == "CORRECTION_TARGETS_NOT_ACHIEVED"
    assert create_event.await_args.args[2]["chemistry_outcome"] == "targets_not_achieved"
    assert create_event.await_args.args[2]["current_ph"] == pytest.approx(6.4)


async def test_corr_irrigation_deadline_with_stale_telemetry_records_unknown(monkeypatch):
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.base.create_zone_event", create_event)
    corr = _base_corr(corr_step="corr_wait_ph", attempt=1, ec_attempt=0, ph_attempt=1)
    task = _make_task(
        corr=corr,
        current_stage="irrigation_check",
        workflow_phase="irrigating",
        stage_deadline_at=NOW - timedelta(seconds=1),
    )
    handler = _make_handler(monitor=_MockRuntimeMonitor(ph=6.0, ec=2.0, ph_stale=True))

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "transition"
    assert outcome.next_stage == "irrigation_stop_to_ready"
    assert create_event.await_args.args[1] == "CORRECTION_TARGET_OUTCOME_UNKNOWN"
    assert create_event.await_args.args[2]["chemistry_outcome"] == "unknown"
    assert create_event.await_args.args[2]["reason"] == "two_tank_prepare_targets_stale"


def _component_targets_json(*, t_ca: float, t_full: float) -> str:
    return (
        '{"water_ec":0.2,"water_ph":7.0,"target_ec":1.8,"nutrient_budget":1.6,'
        '"ratios":{},"T_ca":%s,"T_ca_mg":0.8,"T_ca_mg_npk":1.2,"T_full":%s}'
        % (t_ca, t_full)
    )


async def _irrigation_deadline_details(
    monkeypatch: pytest.MonkeyPatch,
    *,
    corr: CorrectionState,
    component: str,
    ec: float,
) -> dict:
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.base.create_zone_event", create_event)
    runtime = deepcopy(RUNTIME)
    runtime["target_ph"] = 6.0
    runtime["target_ec"] = 1.8
    runtime["irrigation_execution"] = {
        "duration_sec": None,
        "interval_sec": None,
        "correction_during_irrigation": True,
        "irrigation_ec_component": component,
        "correction_slack_sec": 900,
        "stage_timeout_sec": None,
    }
    task = _make_task(
        corr=corr,
        current_stage="irrigation_check",
        workflow_phase="irrigating",
        stage_deadline_at=NOW - timedelta(seconds=1),
    )
    handler = _make_handler(monitor=_MockRuntimeMonitor(ph=6.0, ec=ec))
    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)
    assert outcome.kind == "transition"
    assert outcome.next_stage == "irrigation_stop_to_ready"
    assert create_event.await_args.args[1] in {
        "CORRECTION_COMPLETE",
        "CORRECTION_TARGETS_NOT_ACHIEVED",
        "CORRECTION_TARGET_OUTCOME_UNKNOWN",
    }
    return create_event.await_args.args[2]


async def test_corr_irrigation_deadline_after_ec_budget_exhaustion_is_not_achieved(
    monkeypatch: pytest.MonkeyPatch,
):
    corr = _base_corr(
        corr_step="corr_wait_ph",
        pipeline_phase="irrigation_ph",
        active_component="ph",
        ec_pid_frozen=True,
        component_targets_json=_component_targets_json(t_ca=0.4, t_full=1.8),
    )
    details = await _irrigation_deadline_details(
        monkeypatch, corr=corr, component="calcium", ec=0.5,
    )
    assert details["chemistry_outcome"] == "targets_not_achieved"
    assert details["current_ec"] == pytest.approx(0.5)
    assert details["targets_reached"] is False
    assert "component_budget_exhausted" in details["reason"]
    assert details["ec_dosing_block_reason"] == "component_budget_exhausted"


async def test_corr_irrigation_deadline_after_missing_baseline_keeps_ec(
    monkeypatch: pytest.MonkeyPatch,
):
    corr = _base_corr(
        corr_step="corr_wait_ph",
        pipeline_phase="irrigation_ph",
        active_component="ph",
        ec_pid_frozen=True,
    )
    details = await _irrigation_deadline_details(
        monkeypatch, corr=corr, component="calcium", ec=0.5,
    )
    assert details["chemistry_outcome"] == "targets_not_achieved"
    assert details["current_ec"] == pytest.approx(0.5)
    assert "component_budget_unavailable" in details["reason"]


async def test_corr_irrigation_deadline_after_stale_baseline_keeps_ec(
    monkeypatch: pytest.MonkeyPatch,
):
    corr = _base_corr(
        corr_step="corr_wait_ph",
        pipeline_phase="irrigation_ph",
        active_component="ph",
        ec_pid_frozen=True,
        component_targets_json=_component_targets_json(t_ca=0.4, t_full=1.0),
    )
    details = await _irrigation_deadline_details(
        monkeypatch, corr=corr, component="npk", ec=0.5,
    )
    assert details["chemistry_outcome"] == "targets_not_achieved"
    assert details["current_ec"] == pytest.approx(0.5)
    assert "component_budget_stale_target" in details["reason"]


async def test_corr_irrigation_deadline_ec_component_none_stays_ph_only_success(
    monkeypatch: pytest.MonkeyPatch,
):
    corr = _base_corr(
        corr_step="corr_wait_ph",
        pipeline_phase="irrigation_ph",
        active_component="ph",
        ec_pid_frozen=True,
    )
    details = await _irrigation_deadline_details(
        monkeypatch, corr=corr, component="none", ec=0.5,
    )
    assert details["chemistry_outcome"] == "targets_achieved"
    assert details["current_ec"] is None
    assert details["allow_ec"] is False
    assert "ec_dosing_block_reason" not in details


async def test_frozen_ec_with_measured_full_target_is_achieved(monkeypatch: pytest.MonkeyPatch):
    corr = _base_corr(
        corr_step="corr_wait_ph", pipeline_phase="irrigation_ph", active_component="ph",
        ec_pid_frozen=True, component_targets_json=_component_targets_json(t_ca=0.4, t_full=1.8),
    )
    details = await _irrigation_deadline_details(monkeypatch, corr=corr, component="calcium", ec=1.8)
    assert details["chemistry_outcome"] == "targets_achieved"
    assert details["current_ec"] == pytest.approx(1.8)
    assert details["allow_ec"] is True
    assert details["ec_dosing_blocked"] is True


async def test_corr_irrigation_insufficient_dose_budget_goes_to_ready_before_publish(
    monkeypatch: pytest.MonkeyPatch,
):
    """Admission отказал до publish → обычное завершение correction window."""
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", AsyncMock(return_value=None))
    corr = _base_corr(
        corr_step="corr_dose_ec",
        needs_ec=True,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_amount_ml=2.0,
        ec_duration_ms=2000,
        # Avoid pre-dose sensor reactivation path (named_plans empty → no sensor cmds).
        activated_here=True,
    )
    # Deadline still in the future at tick start, but dose + margins do not fit.
    task = _make_task(
        corr=corr,
        current_stage="irrigation_check",
        workflow_phase="irrigating",
        stage_deadline_at=NOW + timedelta(seconds=30),
    )
    gateway = _MockGateway(
        success=False,
        error_code="ae3_command_stage_budget_insufficient",
        error_message="Недостаточно stage budget для dose",
        deadline_kind="stage_admission",
    )
    handler = _make_handler(monitor=_MockRuntimeMonitor(ph=6.4, ec=1.2), gateway=gateway)

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "transition"
    assert outcome.next_stage == "irrigation_stop_to_ready"
    assert gateway.calls  # dose was attempted


async def test_corr_irrigation_poll_deadline_after_publish_is_fail_closed_even_after_stage_deadline(
    monkeypatch: pytest.MonkeyPatch,
):
    """После publish command poll timeout нельзя маскировать как graceful success."""
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", AsyncMock(return_value=None))
    # Frozen tick ``now`` is still before deadline; wall clock (close to tick) is past it.
    tick_now = NOW
    deadline = NOW + timedelta(seconds=30)
    wall_past = deadline + timedelta(seconds=1)

    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: A003
            if tz is not None:
                return wall_past.replace(tzinfo=tz)
            return wall_past

    monkeypatch.setattr("ae3lite.application.handlers.correction.datetime", _FrozenDateTime)

    corr = _base_corr(
        corr_step="corr_dose_ec",
        needs_ec=True,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_amount_ml=2.0,
        ec_duration_ms=2000,
        activated_here=True,
    )
    task = _make_task(
        corr=corr,
        current_stage="irrigation_check",
        workflow_phase="irrigating",
        stage_deadline_at=deadline,
    )
    gateway = _MockGateway(
        success=False,
        error_code="ae3_command_poll_deadline_exceeded",
        error_message="Опрос команды превысил дедлайн",
        # Intentionally omit deadline_kind (aggregated run_batch bug).
    )
    handler = _make_handler(monitor=_MockRuntimeMonitor(ph=6.4, ec=1.2), gateway=gateway)

    with pytest.raises(TaskExecutionError) as exc_info:
        await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=tick_now)

    assert exc_info.value.code == "ae3_command_poll_deadline_exceeded"


async def test_corr_dose_ec_poll_deadline_without_stage_binding_still_fails(
    monkeypatch: pytest.MonkeyPatch,
):
    """Чистый poll-timeout команды (узел завис) остаётся fail-closed."""
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", AsyncMock(return_value=None))
    # Keep wall clock near tick now so defense-in-depth does not treat a
    # historical NOW fixture as an already-expired stage deadline.
    tick_now = NOW

    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: A003
            if tz is not None:
                return tick_now.replace(tzinfo=tz)
            return tick_now

    monkeypatch.setattr("ae3lite.application.handlers.correction.datetime", _FrozenDateTime)

    corr = _base_corr(
        corr_step="corr_dose_ec",
        needs_ec=True,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_amount_ml=2.0,
        ec_duration_ms=2000,
        activated_here=True,
    )
    task = _make_task(
        corr=corr,
        current_stage="irrigation_check",
        workflow_phase="irrigating",
        stage_deadline_at=NOW + timedelta(seconds=600),
    )
    gateway = _MockGateway(
        success=False,
        error_code="ae3_command_poll_deadline_exceeded",
        error_message="Опрос команды превысил дедлайн",
        deadline_kind="poll",
    )
    handler = _make_handler(monitor=_MockRuntimeMonitor(ph=6.4, ec=1.2), gateway=gateway)

    with pytest.raises(TaskExecutionError) as exc_info:
        await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert exc_info.value.code == "ae3_command_poll_deadline_exceeded"


async def test_corr_deactivate_sets_done_and_exits():
    """corr_deactivate (activated_here=True): deactivates sensors, sets corr_done, then exit_correction."""
    corr = _base_corr(
        corr_step="corr_deactivate",
        activated_here=True,
        outcome_success=True,
    )
    task = _make_task(corr=corr)
    handler = _make_handler()
    # First call: deactivate → corr_done
    outcome1 = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)
    assert outcome1.kind == "enter_correction"
    assert outcome1.correction.corr_step == "corr_done"

    # Second call (corr_done): exit_correction
    task2 = _make_task(corr=outcome1.correction)
    outcome2 = await handler.run(task=task2, plan=_MockPlan(), stage_def=None, now=NOW)
    assert outcome2.kind == "exit_correction"
    assert outcome2.next_stage == "solution_fill_stop_to_ready"
    assert outcome2.correction is not None
    assert outcome2.correction.outcome_success is True


async def test_corr_check_persists_pid_state_updates_when_dose_needed():
    """Regression BUG-19: corr_check must persist dose_plan.pid_state_updates to DB."""
    pid_repo = _MockPidStateRepository()
    # ec=0.5 is below target_ec=2.0 → dose needed
    corr = _base_corr(corr_step="corr_check")
    task = _make_task(corr=corr)
    runtime = dict(RUNTIME)
    runtime["correction"] = dict(runtime["correction"])
    runtime["correction"]["controllers"] = {
        "ec": {
            "kp": 1.0,
            "ki": 0.1,
            "kd": 0.0,
            "deadband": 0.0,
            "max_dose_ml": 10.0,
            "min_interval_sec": 0,
            "max_integral": 20.0,
            "telemetry_period_sec": 2,
            "window_min_samples": 3,
            "observe": {
                "observe_poll_sec": 2,
                "window_min_samples": 3,
                "decision_window_sec": 6,
                "min_effect_fraction": 0.25,
                "stability_max_slope": 0.05,
                "telemetry_period_sec": 2,
                "no_effect_consecutive_limit": 3,
            },
        },
        "ph": {
            "kp": 1.0,
            "ki": 0.0,
            "kd": 0.0,
            "deadband": 0.05,
            "max_dose_ml": 10.0,
            "min_interval_sec": 0,
            "max_integral": 20.0,
            "telemetry_period_sec": 2,
            "window_min_samples": 3,
            "observe": {
                "observe_poll_sec": 2,
                "window_min_samples": 3,
                "decision_window_sec": 6,
                "min_effect_fraction": 0.25,
                "stability_max_slope": 0.05,
                "telemetry_period_sec": 2,
                "no_effect_consecutive_limit": 3,
            },
        },
    }
    runtime["correction"]["actuators"] = {
        "ec": {
            "node_uid": "ec-node",
            "channel": "ec_pump",
            "calibration": {"ml_per_sec": 2.0, "min_effective_ml": 0.0},
        },
        "ph_up": {"node_uid": "ph-node", "channel": "ph_up_pump"},
        "ph_down": None,
    }
    runtime["correction"]["pump_calibration"] = {
        "min_dose_ms": 200,
        "ml_per_sec_min": 0.01,
        "ml_per_sec_max": 100.0,
    }

    monitor = _MockRuntimeMonitor(ph=6.0, ec=0.5)
    handler = _make_handler(monitor=monitor, pid_repo=pid_repo)

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    # pid_state_repository.upsert_states must have been called
    assert len(pid_repo.upsert_calls) == 1, "pid_state_updates must be persisted after corr_check"
    call = pid_repo.upsert_calls[0]
    assert call["zone_id"] == 60
    pid_types_saved = {u["pid_type"] for u in call["updates"]}
    # EC dose was needed → "ec" pid state should be in the update
    assert "ec" in pid_types_saved


async def test_corr_check_logs_discarded_dose_with_runtime_details(monkeypatch: pytest.MonkeyPatch):
    corr = _base_corr(corr_step="corr_check")
    task = _make_task(corr=corr)
    runtime = dict(RUNTIME)
    runtime["correction"] = dict(runtime["correction"])
    runtime["correction"]["controllers"] = {
        "ec": {
            "kp": 1.0,
            "ki": 0.0,
            "kd": 0.0,
            "deadband": 0.0,
            "max_dose_ml": 10.0,
            "min_interval_sec": 0,
            "max_integral": 20.0,
            "telemetry_period_sec": 2,
            "window_min_samples": 3,
            "observe": {
                "observe_poll_sec": 2,
                "window_min_samples": 3,
                "decision_window_sec": 6,
                "min_effect_fraction": 0.25,
                "stability_max_slope": 0.05,
                "telemetry_period_sec": 2,
                "no_effect_consecutive_limit": 3,
            },
        },
        "ph": {
            "kp": 0.0,
            "ki": 0.0,
            "kd": 0.0,
            "deadband": 0.05,
            "max_dose_ml": 10.0,
            "min_interval_sec": 0,
            "max_integral": 20.0,
            "telemetry_period_sec": 2,
            "window_min_samples": 3,
            "observe": {
                "observe_poll_sec": 2,
                "window_min_samples": 3,
                "decision_window_sec": 6,
                "min_effect_fraction": 0.25,
                "stability_max_slope": 0.05,
                "telemetry_period_sec": 2,
                "no_effect_consecutive_limit": 3,
            },
        },
    }
    runtime["correction"]["actuators"] = {
        "ec": {
            "node_uid": "ec-node",
            "channel": "ec_pump",
            "calibration": {"ml_per_sec": 10.0, "min_effective_ml": 0.0},
        },
        "ph_up": {"node_uid": "ph-node", "channel": "ph_up_pump"},
        "ph_down": None,
    }
    runtime["correction"]["pump_calibration"] = {
        "min_dose_ms": 50,
        "ml_per_sec_min": 0.01,
        "ml_per_sec_max": 100.0,
    }
    runtime["prepare_tolerance"] = {"ph_pct": 1.0, "ec_pct": 0.1}
    runtime["target_ec_min"] = 2.0
    runtime["target_ec_max"] = 2.05
    runtime["correction_by_phase"] = {"solution_fill": dict(runtime["correction"])}
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)

    monitor = _MockRuntimeMonitor(ph=6.0, ec=1.98)
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    # F1: discard ≠ success / ≠ DEAD_ZONE
    assert outcome.kind == "enter_correction"
    assert outcome.correction is not None
    assert outcome.correction.corr_step == "corr_check"
    assert outcome.correction.attempt == 2  # base attempt=1 + discard bump
    assert outcome.correction.outcome_success is None
    event_types = [call.args[1] for call in create_event.await_args_list]
    assert "CORRECTION_SKIPPED_DOSE_DISCARDED" in event_types
    assert "CORRECTION_SKIPPED_DEAD_ZONE" not in event_types
    discarded_call = next(
        call for call in create_event.await_args_list
        if call.args[1] == "CORRECTION_SKIPPED_DOSE_DISCARDED"
    )
    discarded_payload = discarded_call.args[2]
    assert discarded_payload["reason"] == "below_min_dose_ms"
    assert discarded_payload["computed_duration_ms"] == 10
    assert discarded_payload["min_dose_ms"] == 50


async def test_corr_check_uses_decision_window_grace_for_late_sample_and_reaches_dose_step(
    monkeypatch: pytest.MonkeyPatch,
):
    """A fresh but slightly late telemetry cadence must not block dosing with only 2 samples in a strict 6s window."""
    corr = _base_corr(corr_step="corr_check")
    task = _make_task(corr=corr)
    runtime = dict(RUNTIME)
    runtime["correction"] = dict(runtime["correction"])
    runtime["correction"]["controllers"] = {
        "ec": {
            "kp": 1.0,
            "ki": 0.1,
            "kd": 0.0,
            "deadband": 0.0,
            "max_dose_ml": 10.0,
            "min_interval_sec": 0,
            "max_integral": 20.0,
            "telemetry_period_sec": 2,
            "window_min_samples": 3,
            "observe": {
                "observe_poll_sec": 2,
                "window_min_samples": 3,
                "decision_window_sec": 6,
                "min_effect_fraction": 0.25,
                "stability_max_slope": 0.05,
                "telemetry_period_sec": 2,
                "no_effect_consecutive_limit": 3,
            },
        },
        "ph": {
            "kp": 1.0,
            "ki": 0.0,
            "kd": 0.0,
            "deadband": 0.05,
            "max_dose_ml": 10.0,
            "min_interval_sec": 0,
            "max_integral": 20.0,
            "telemetry_period_sec": 2,
            "window_min_samples": 3,
            "observe": {
                "observe_poll_sec": 2,
                "window_min_samples": 3,
                "decision_window_sec": 6,
                "min_effect_fraction": 0.25,
                "stability_max_slope": 0.05,
                "telemetry_period_sec": 2,
                "no_effect_consecutive_limit": 3,
            },
        },
    }
    runtime["correction"]["actuators"] = {
        "ec": {
            "node_uid": "ec-node",
            "channel": "ec_pump",
            "calibration": {"ml_per_sec": 2.0, "min_effective_ml": 0.0},
        },
        "ph_up": {"node_uid": "ph-node", "channel": "ph_up_pump"},
        "ph_down": None,
    }
    runtime["correction"]["pump_calibration"] = {
        "min_dose_ms": 200,
        "ml_per_sec_min": 0.01,
        "ml_per_sec_max": 100.0,
    }
    runtime["correction_by_phase"] = dict(runtime.get("correction_by_phase") or {})
    runtime["correction_by_phase"]["solution_fill"] = dict(runtime["correction"])
    monitor = _MockRuntimeMonitor(
        ph=6.0,
        ec=0.5,
        ph_samples=[
            {"ts": NOW - timedelta(seconds=7), "value": 6.0},
            {"ts": NOW - timedelta(seconds=5), "value": 6.0},
            {"ts": NOW - timedelta(seconds=3), "value": 6.0},
        ],
        ec_samples=[
            {"ts": NOW - timedelta(seconds=7), "value": 0.5},
            {"ts": NOW - timedelta(seconds=5), "value": 0.5},
            {"ts": NOW - timedelta(seconds=3), "value": 0.5},
        ],
    )
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())
    monkeypatch.setattr(
        "ae3lite.application.handlers.correction.create_zone_event",
        AsyncMock(return_value=None),
    )

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction is not None
    assert outcome.correction.corr_step == "corr_dose_ec"
    assert outcome.correction.needs_ec is True
    assert outcome.correction.ec_duration_ms is not None
    assert outcome.correction.ec_duration_ms > 0


async def test_corr_check_prepare_recirc_keeps_ec_and_ph_in_same_correction_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corr = _base_corr(corr_step="corr_check")
    task = _make_task(
        corr=corr,
        current_stage="prepare_recirculation_check",
        workflow_phase="tank_recirc",
    )
    runtime = deepcopy(RUNTIME)
    runtime["prepare_tolerance"] = {"ph_pct": 1.0, "ec_pct": 1.0}
    runtime["target_ph_min"] = 5.9
    runtime["target_ph_max"] = 6.1
    runtime["target_ec_min"] = 1.9
    runtime["target_ec_max"] = 2.1
    runtime["correction"]["controllers"] = {
        "ec": {
            "kp": 1.0,
            "ki": 0.0,
            "kd": 0.0,
            "deadband": 0.01,
            "max_dose_ml": 10.0,
            "min_interval_sec": 0,
            "max_integral": 20.0,
            "telemetry_period_sec": 2,
            "window_min_samples": 3,
        },
        "ph": {
            "kp": 1.0,
            "ki": 0.0,
            "kd": 0.0,
            "deadband": 0.01,
            "max_dose_ml": 10.0,
            "min_interval_sec": 0,
            "max_integral": 20.0,
            "telemetry_period_sec": 2,
            "window_min_samples": 3,
        },
    }
    runtime["correction"]["actuators"] = {
        "ec": {
            "node_uid": "ec-node",
            "channel": "ec_pump",
            "calibration": {"ml_per_sec": 2.0, "min_effective_ml": 0.0},
        },
        "ph_up": None,
        "ph_down": {
            "node_uid": "ph-node",
            "channel": "ph_down_pump",
            "calibration": {"ml_per_sec": 2.0, "min_effective_ml": 0.0},
        },
    }
    runtime["correction"]["pump_calibration"] = {
        "min_dose_ms": 50,
        "ml_per_sec_min": 0.01,
        "ml_per_sec_max": 100.0,
    }
    runtime["correction_by_phase"] = dict(runtime.get("correction_by_phase") or {})
    runtime["correction_by_phase"]["tank_recirc"] = dict(runtime["correction"])
    monitor = _MockRuntimeMonitor(
        ph=6.4,
        ec=1.6,
        ph_samples=[
            {"ts": NOW - timedelta(seconds=7), "value": 6.4},
            {"ts": NOW - timedelta(seconds=5), "value": 6.4},
            {"ts": NOW - timedelta(seconds=3), "value": 6.4},
        ],
        ec_samples=[
            {"ts": NOW - timedelta(seconds=7), "value": 1.6},
            {"ts": NOW - timedelta(seconds=5), "value": 1.6},
            {"ts": NOW - timedelta(seconds=3), "value": 1.6},
        ],
    )
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())
    monkeypatch.setattr(
        "ae3lite.application.handlers.correction.create_zone_event",
        AsyncMock(return_value=None),
    )

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction is not None
    assert outcome.correction.corr_step == "corr_dose_ec"
    assert outcome.correction.needs_ec is True
    assert outcome.correction.needs_ph_down is True
    assert outcome.correction.ph_channel == "ph_down_pump"
    assert outcome.correction.ph_duration_ms is not None
    assert outcome.correction.ph_duration_ms > 0


async def test_corr_check_prioritizes_pending_ph_after_ec_observe_when_both_still_needed():
    class _PlannerStub:
        def is_within_tolerance(self, **kwargs):
            return False

        def build_dose_plan(self, **kwargs):
            return DosePlan(
                needs_ec=True,
                ec_node_uid="ec-node",
                ec_channel="ec_pump",
                ec_amount_ml=2.0,
                ec_duration_ms=2000,
                needs_ph_down=True,
                ph_node_uid="ph-node",
                ph_channel="ph_down_pump",
                ph_amount_ml=1.5,
                ph_duration_ms=1500,
            )

    corr = _base_corr(
        corr_step="corr_check",
        needs_ph_down=True,
        ph_node_uid="ph-node",
        ph_channel="ph_down_pump",
        ph_duration_ms=1500,
        ph_amount_ml=1.5,
    )
    task = _make_task(corr=corr, current_stage="prepare_recirculation_check", workflow_phase="tank_recirc")
    handler = _make_handler(
        monitor=_MockRuntimeMonitor(ph=6.4, ec=1.6),
        pid_repo=_MockPidStateRepository(),
        planner=_PlannerStub(),
    )

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=dict(RUNTIME)), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_dose_ph"
    assert outcome.correction.needs_ec is True
    assert outcome.correction.needs_ph_down is True
    assert outcome.correction.ec_channel == "ec_pump"
    assert outcome.correction.ph_channel == "ph_down_pump"


async def test_corr_check_unready_decision_window_retries_on_telemetry_period_when_missing_one_sample() -> None:
    corr = _base_corr(corr_step="corr_check")
    task = _make_task(corr=corr)
    runtime = dict(RUNTIME)
    runtime["correction"] = dict(runtime["correction"])
    runtime["correction"]["controllers"] = {
        "ec": {
            "telemetry_period_sec": 2,
            "window_min_samples": 3,
            "observe": {
                "observe_poll_sec": 2,
                "window_min_samples": 3,
                "decision_window_sec": 6,
                "telemetry_period_sec": 2,
                "stability_max_slope": 0.05,
            },
        },
        "ph": {
            "telemetry_period_sec": 2,
            "window_min_samples": 3,
            "observe": {
                "observe_poll_sec": 2,
                "window_min_samples": 3,
                "decision_window_sec": 6,
                "telemetry_period_sec": 2,
                "stability_max_slope": 0.05,
            },
        },
    }
    runtime["correction_by_phase"] = {"solution_fill": dict(runtime["correction"])}
    monitor = _MockRuntimeMonitor(
        ph=6.0,
        ec=0.5,
        ph_samples=[
            {"ts": NOW - timedelta(seconds=5), "value": 6.0},
            {"ts": NOW - timedelta(seconds=3), "value": 6.0},
        ],
        ec_samples=[
            {"ts": NOW - timedelta(seconds=5), "value": 0.5},
            {"ts": NOW - timedelta(seconds=3), "value": 0.5},
        ],
    )
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    # При нехватке ровно одного sample correction не должна зависать на coarse 30s retry.
    assert outcome.kind == "enter_correction"
    assert outcome.due_delay_sec == 2.0
    assert outcome.correction is not None
    assert outcome.correction.corr_step == "corr_check"


async def test_corr_check_no_pid_repo_does_not_crash():
    """corr_check must not fail when pid_state_repository is None (backward compat)."""
    corr = _base_corr(corr_step="corr_check")
    task = _make_task(corr=corr)
    monitor = _MockRuntimeMonitor(ph=6.0, ec=2.0)  # within tolerance → no dose
    handler = _make_handler(monitor=monitor, pid_repo=None)

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)
    # Should succeed regardless (no crash when repo is None)
    assert outcome.kind in {"enter_correction", "exit_correction"}


async def test_corr_check_stale_telemetry_retries_in_30s():
    """corr_check: stale decision window telemetry должен ретраиться, а не падать."""
    corr = _base_corr(corr_step="corr_check")
    task = _make_task(corr=corr)
    monitor = _MockRuntimeMonitor(ph_stale=True)
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_check"
    assert outcome.due_delay_sec == 30.0


async def test_corr_check_stale_telemetry_uses_configured_retry_delay():
    corr = _base_corr(corr_step="corr_check")
    task = _make_task(corr=corr)
    runtime = dict(RUNTIME)
    runtime["correction"] = dict(runtime["correction"])
    runtime["correction"]["telemetry_stale_retry_sec"] = 17
    runtime["correction_by_phase"] = {"solution_fill": dict(runtime["correction"])}
    monitor = _MockRuntimeMonitor(ph_stale=True)
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_check"
    assert outcome.due_delay_sec == 17


# ── Баг #4: проверка NaN/Inf телеметрии ──────────────────────────────────────


async def test_corr_check_non_finite_ph_retries_in_30s(monkeypatch):
    """NaN в pH-телеметрии должен вызывать retry через 30s, не исключение."""
    corr = _base_corr(corr_step="corr_check")
    task = _make_task(corr=corr)
    monitor = _MockRuntimeMonitor(ph=math.nan, ec=2.0)
    handler = _make_handler(monitor=monitor)
    monkeypatch.setattr(
        "ae3lite.application.handlers.correction.create_zone_event",
        AsyncMock(return_value=None),
    )

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_check"
    assert outcome.due_delay_sec == 30.0


async def test_corr_check_non_finite_ec_retries_in_30s(monkeypatch):
    """Inf в EC-телеметрии должен вызывать retry через 30s, не исключение."""
    corr = _base_corr(corr_step="corr_check")
    task = _make_task(corr=corr)
    monitor = _MockRuntimeMonitor(ph=6.0, ec=math.inf)
    handler = _make_handler(monitor=monitor)
    monkeypatch.setattr(
        "ae3lite.application.handlers.correction.create_zone_event",
        AsyncMock(return_value=None),
    )

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_check"
    assert outcome.due_delay_sec == 30.0


async def test_corr_check_non_finite_telemetry_uses_configured_decision_window_retry(monkeypatch):
    corr = _base_corr(corr_step="corr_check")
    task = _make_task(corr=corr)
    runtime = dict(RUNTIME)
    runtime["correction"] = dict(runtime["correction"])
    runtime["correction"]["decision_window_retry_sec"] = 19
    runtime["correction_by_phase"] = {"solution_fill": dict(runtime["correction"])}
    monitor = _MockRuntimeMonitor(ph=math.nan, ec=2.0)
    handler = _make_handler(monitor=monitor)
    monkeypatch.setattr(
        "ae3lite.application.handlers.correction.create_zone_event",
        AsyncMock(return_value=None),
    )

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_check"
    assert outcome.due_delay_sec == 19


# ── Баг #5: проверка уровня воды перед коррекцией ────────────────────────────


async def test_corr_check_low_water_level_skips_correction_60s(monkeypatch):
    """Низкий уровень воды должен пропускать коррекцию с задержкой 60s."""
    corr = _base_corr(corr_step="corr_check")
    task = _make_task(corr=corr)
    monitor = _MockRuntimeMonitor(ph=4.0, ec=0.5, solution_min_triggered=False)  # явно вне допуска
    handler = _make_handler(monitor=monitor)
    monkeypatch.setattr(
        "ae3lite.application.handlers.correction.create_zone_event",
        AsyncMock(return_value=None),
    )

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_check"
    assert outcome.due_delay_sec == 60.0


async def test_corr_check_low_water_level_uses_configured_retry_delay(monkeypatch):
    corr = _base_corr(corr_step="corr_check")
    task = _make_task(corr=corr)
    runtime = dict(RUNTIME)
    runtime["correction"] = dict(runtime["correction"])
    runtime["correction"]["low_water_retry_sec"] = 91
    runtime["correction_by_phase"] = {"solution_fill": dict(runtime["correction"])}
    monitor = _MockRuntimeMonitor(ph=4.0, ec=0.5, solution_min_triggered=False)
    handler = _make_handler(monitor=monitor)
    monkeypatch.setattr(
        "ae3lite.application.handlers.correction.create_zone_event",
        AsyncMock(return_value=None),
    )

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_check"
    assert outcome.due_delay_sec == 91


async def test_corr_check_ok_water_level_allows_correction(monkeypatch):
    """Нормальный уровень воды не блокирует коррекцию — тест продолжается до tolerance-check."""
    corr = _base_corr(corr_step="corr_check")
    task = _make_task(corr=corr)
    monitor = _MockRuntimeMonitor(ph=6.0, ec=2.0)  # within tolerance
    handler = _make_handler(monitor=monitor)
    monkeypatch.setattr(
        "ae3lite.application.handlers.correction.create_zone_event",
        AsyncMock(return_value=None),
    )

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    # Нормальный уровень воды → не задержка 60s, а нормальный выход (success)
    assert not (outcome.kind == "enter_correction" and outcome.due_delay_sec == 60.0)


async def test_corr_check_uses_probe_snapshot_for_solution_min(monkeypatch):
    corr = _base_corr(corr_step="corr_check")
    task = _make_task(corr=corr, current_stage="solution_fill_check", workflow_phase="tank_filling")
    # max must be fresh+not-triggered so interrupt path returns None (fail-closed on stale);
    # min comes from IRR probe snapshot while telemetry_last for min is stale/false.
    monitor = _MockRuntimeMonitor(
        ph=6.0,
        ec=2.0,
        solution_min_triggered=False,
        solution_max_triggered=False,
        has_level=True,
        level_stale=False,
        irr_snapshot={
            "valve_clean_supply": True,
            "valve_solution_fill": True,
            "valve_solution_supply": True,
            "pump_main": True,
            "level_solution_min": True,
        },
    )
    handler = _make_handler(monitor=monitor)
    monkeypatch.setattr(
        "ae3lite.application.handlers.correction.create_zone_event",
        AsyncMock(return_value=None),
    )

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind in {"enter_correction", "exit_correction"}


async def test_corr_check_irrigation_phase_falls_back_to_solution_fill_process_calibration(monkeypatch):
    corr = _base_corr(corr_step="corr_check")
    task = _make_task(corr=corr, current_stage="irrigation_check", workflow_phase="irrigating")
    runtime = deepcopy(RUNTIME)
    runtime["process_calibrations"] = {
        "solution_fill": deepcopy(RUNTIME["process_calibrations"]["solution_fill"]),
    }
    monitor = _MockRuntimeMonitor(ph=6.0, ec=2.0)
    handler = _make_handler(monitor=monitor)
    monkeypatch.setattr(
        "ae3lite.application.handlers.correction.create_zone_event",
        AsyncMock(return_value=None),
    )

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind in {"enter_correction", "exit_correction"}


async def test_corr_dose_ec_invalid_sequence_json_fails_closed() -> None:
    corr = _base_corr(corr_step="corr_dose_ec", ec_dose_sequence_json="{bad-json")
    task = _make_task(corr=corr)
    handler = _make_handler()

    with pytest.raises(TaskExecutionError) as exc_info:
        await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)
    assert exc_info.value.code == "corr_dose_ec_bad_sequence"


async def test_corr_check_fails_when_pid_state_persist_fails() -> None:
    class _FailingPidRepo(_MockPidStateRepository):
        async def upsert_states(self, *, zone_id, now, updates):
            raise RuntimeError("db down")

    pid_repo = _FailingPidRepo()
    corr = _base_corr(corr_step="corr_check")
    task = _make_task(corr=corr)
    runtime = dict(RUNTIME)
    runtime["correction"] = dict(runtime["correction"])
    runtime["correction"]["controllers"] = {
        "ec": {
            "kp": 1.0,
            "ki": 0.1,
            "kd": 0.0,
            "deadband": 0.0,
            "max_dose_ml": 10.0,
            "min_interval_sec": 0,
            "max_integral": 20.0,
            "telemetry_period_sec": 2,
            "window_min_samples": 3,
            "observe": {"decision_window_sec": 6, "window_min_samples": 3, "telemetry_period_sec": 2},
        },
        "ph": {
            "kp": 1.0,
            "ki": 0.0,
            "kd": 0.0,
            "deadband": 0.05,
            "max_dose_ml": 10.0,
            "min_interval_sec": 0,
            "max_integral": 20.0,
            "telemetry_period_sec": 2,
            "window_min_samples": 3,
            "observe": {"decision_window_sec": 6, "window_min_samples": 3, "telemetry_period_sec": 2},
        },
    }
    runtime["correction"]["actuators"] = {
        "ec": {"node_uid": "ec-node", "channel": "ec_pump", "calibration": {"ml_per_sec": 2.0, "min_effective_ml": 0.0}},
        "ph_up": {"node_uid": "ph-node", "channel": "ph_up_pump"},
        "ph_down": None,
    }
    runtime["correction"]["pump_calibration"] = {
        "min_dose_ms": 200,
        "ml_per_sec_min": 0.01,
        "ml_per_sec_max": 100.0,
    }

    monitor = _MockRuntimeMonitor(ph=6.0, ec=0.5)
    handler = _make_handler(monitor=monitor, pid_repo=pid_repo)

    with pytest.raises(TaskExecutionError) as exc_info:
        await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)
    assert exc_info.value.code == "corr_pid_state_persist_failed"


async def test_corr_check_fails_closed_when_planner_config_is_invalid() -> None:
    corr = _base_corr(corr_step="corr_check")
    task = _make_task(corr=corr)
    runtime = deepcopy(RUNTIME)
    runtime["correction"] = dict(runtime["correction"])
    runtime["correction"]["actuators"] = {
        "ec": {"node_uid": "ec-node", "channel": "ec_pump"},
        "ph_up": {"node_uid": "ph-node", "channel": "ph_up_pump"},
        "ph_down": None,
    }
    monitor = _MockRuntimeMonitor(ph=6.0, ec=0.5)
    handler = _make_handler(monitor=monitor)

    with pytest.raises(TaskExecutionError) as exc_info:
        await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert exc_info.value.code == "corr_planner_config_invalid"


# ---------------------------------------------------------------------------
# Attempt reset on reaction / accumulation on no-reaction
# ---------------------------------------------------------------------------

async def test_corr_wait_ec_solution_fill_reaction_detected_resets_all_attempt_counters():
    """В solution_fill после дозы EC с измеримой реакцией счётчики сбрасываются в 0.

    Это позволяет циклу коррекции работать неограниченно долго, пока дозирующее
    оборудование даёт отклик. Счётчик no_effect_count (отдельный) накапливается
    только при отсутствии реакции и вызывает алерт после no_effect_limit раз.
    """
    corr = _base_corr(
        corr_step="corr_wait_ec",
        attempt=4,
        ec_attempt=3,
        ph_attempt=2,
        needs_ec=True,
        ec_amount_ml=2.0,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_duration_ms=1000,
        wait_until=NOW - timedelta(seconds=1),
    )
    runtime = dict(RUNTIME)
    runtime["pid_state"] = {
        "ec": {
            "last_dose_at": NOW - timedelta(seconds=12),
            "last_measured_value": 1.0,
            "no_effect_count": 1,
        }
    }
    task = _make_task(corr=corr)
    # EC jump 1.0 → 1.45: effect = 0.45, expected = 0.2 * 2.0 = 0.4, fraction = 0.25 → has effect
    monitor = _MockRuntimeMonitor(ec_samples=[
        {"ts": NOW - timedelta(seconds=4), "value": 1.35},
        {"ts": NOW - timedelta(seconds=2), "value": 1.40},
        {"ts": NOW, "value": 1.45},
    ])
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    c = outcome.correction
    assert c.corr_step == "corr_check"
    assert c.attempt == 0     # сброшен
    assert c.ec_attempt == 0  # сброшен
    assert c.ph_attempt == 0  # сброшен


async def test_corr_wait_ec_prepare_recirc_reaction_resets_attempt_counters_and_next_check_continues():
    class _PlannerNeedsEcOnly:
        def is_within_tolerance(self, **kwargs):
            return False

        def build_dose_plan(self, **kwargs):
            return DosePlan(
                needs_ec=True,
                ec_node_uid="ec-node",
                ec_channel="ec_pump",
                ec_amount_ml=2.0,
                ec_duration_ms=1000,
            )

    corr = _base_corr(
        corr_step="corr_wait_ec",
        attempt=1,
        max_attempts=5,
        ec_attempt=1,
        ec_max_attempts=1,
        ph_attempt=0,
        ph_max_attempts=1,
        needs_ec=True,
        ec_amount_ml=2.0,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_duration_ms=1000,
        wait_until=NOW - timedelta(seconds=1),
    )
    runtime = dict(RUNTIME)
    runtime["pid_state"] = {
        "ec": {
            "last_dose_at": NOW - timedelta(seconds=12),
            "last_measured_value": 1.0,
            "no_effect_count": 0,
        }
    }
    task = _make_task(
        corr=corr,
        current_stage="prepare_recirculation_check",
        workflow_phase="tank_recirc",
        stage_retry_count=2,
    )
    monitor = _MockRuntimeMonitor(
        ph=6.0,
        ec=1.4,
        ec_samples=[
            {"ts": NOW - timedelta(seconds=4), "value": 1.35},
            {"ts": NOW - timedelta(seconds=2), "value": 1.4},
            {"ts": NOW, "value": 1.45},
        ],
    )
    handler = _make_handler(
        monitor=monitor,
        pid_repo=_MockPidStateRepository(),
        planner=_PlannerNeedsEcOnly(),
    )

    observe_outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert observe_outcome.kind == "enter_correction"
    assert observe_outcome.correction is not None
    assert observe_outcome.correction.corr_step == "corr_check"
    assert observe_outcome.correction.attempt == 0
    assert observe_outcome.correction.ec_attempt == 0
    assert observe_outcome.correction.ph_attempt == 0

    check_outcome = await handler.run(
        task=_make_task(
            corr=observe_outcome.correction,
            current_stage="prepare_recirculation_check",
            workflow_phase="tank_recirc",
            stage_retry_count=2,
        ),
        plan=_MockPlan(runtime=runtime),
        stage_def=None,
        now=NOW,
    )

    assert check_outcome.kind == "enter_correction"
    assert check_outcome.correction is not None
    assert check_outcome.correction.corr_step == "corr_dose_ec"


async def test_corr_wait_ec_prepare_recirc_late_reaction_exhausts_window_before_next_check():
    corr = _base_corr(
        corr_step="corr_wait_ec",
        attempt=1,
        max_attempts=5,
        ec_attempt=1,
        ec_max_attempts=3,
        ph_attempt=0,
        ph_max_attempts=3,
        needs_ec=True,
        ec_amount_ml=2.0,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_duration_ms=1000,
        wait_until=NOW - timedelta(seconds=1),
    )
    runtime = dict(RUNTIME)
    runtime["pid_state"] = {
        "ec": {
            "last_dose_at": NOW - timedelta(seconds=12),
            "last_measured_value": 1.0,
            "no_effect_count": 0,
        }
    }
    task = _make_task(
        corr=corr,
        current_stage="prepare_recirculation_check",
        workflow_phase="tank_recirc",
        stage_deadline_at=NOW + timedelta(seconds=8),
        stage_retry_count=2,
    )
    monitor = _MockRuntimeMonitor(
        ph=6.0,
        ec=1.4,
        ec_samples=[
            {"ts": NOW - timedelta(seconds=4), "value": 1.35},
            {"ts": NOW - timedelta(seconds=2), "value": 1.4},
            {"ts": NOW, "value": 1.45},
        ],
    )
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    outcome = await handler._run_wait_observe(
        task=task,
        plan=_MockPlan(runtime=runtime),
        corr=corr,
        now=NOW,
        pid_type="ec",
        sensor_type="EC",
    )

    assert outcome.kind == "enter_correction"
    assert outcome.correction is not None
    assert outcome.correction.corr_step == "corr_check"


async def test_corr_wait_ec_no_reaction_increments_attempt_counter():
    """При отсутствии реакции счётчик attempt должен накапливаться (не сбрасываться).

    Когда attempt достигнет max_attempts, сработает exhausted-алерт.
    """
    corr = _base_corr(
        corr_step="corr_wait_ec",
        attempt=1,
        ec_attempt=1,
        needs_ec=True,
        ec_amount_ml=2.0,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_duration_ms=1000,
        wait_until=NOW - timedelta(seconds=1),
    )
    runtime = dict(RUNTIME)
    runtime["pid_state"] = {
        "ec": {
            "last_dose_at": NOW - timedelta(seconds=12),
            "last_measured_value": 1.0,
            "no_effect_count": 0,
        }
    }
    task = _make_task(corr=corr)
    # EC barely moves 1.0 → 1.01: effect = 0.01, expected = 0.4, fraction = 0.25 → no effect
    monitor = _MockRuntimeMonitor(ec_samples=[
        {"ts": NOW - timedelta(seconds=4), "value": 1.00},
        {"ts": NOW - timedelta(seconds=2), "value": 1.01},
        {"ts": NOW, "value": 1.01},
    ])
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    c = outcome.correction
    assert c.corr_step == "corr_check"
    assert c.attempt == 2     # накоплен (1 + 1)
    assert c.ec_attempt == 1  # не изменился (не сброшен)


# ── B7: PlannerConfigurationError translation ───────────────────────

async def test_corr_check_translates_planner_config_error(monkeypatch) -> None:
    """build_dose_plan raising PlannerConfigurationError → typed TaskExecutionError.

    Regression for audit B7: previously the error bubbled up unmapped and
    execute_task translated it into an anonymous Ae3LiteError with whatever
    code the planner happened to carry. The handler now catches it, logs a
    CORRECTION_PLANNER_CONFIG_INVALID zone event, and raises
    TaskExecutionError("corr_planner_config_invalid", ...).
    """
    from ae3lite.domain.errors import PlannerConfigurationError
    from ae3lite.domain.services.correction_planner import CorrectionPlanner

    class _FailingPlanner(CorrectionPlanner):
        def build_dose_plan(self, **kwargs):  # type: ignore[override]
            raise PlannerConfigurationError(
                "Для ec component calcium в режиме multi_sequential требуется process gain"
            )

    events: list[tuple[int, str, dict]] = []

    async def _capture_event(zone_id, event_type, payload):
        events.append((zone_id, event_type, dict(payload)))

    monkeypatch.setattr(
        "ae3lite.application.handlers.correction.create_zone_event",
        _capture_event,
    )

    corr = _base_corr(corr_step="corr_check", attempt=0, max_attempts=5)
    task = _make_task(corr=corr)
    # PH=8.0, EC=0.5 — far from targets (6.0 / 2.0, tolerance 15/25%).
    # Ensures the handler reaches build_dose_plan instead of early success.
    monitor = _MockRuntimeMonitor(ph=8.0, ec=0.5)
    handler = _make_handler(monitor=monitor, planner=_FailingPlanner())

    with pytest.raises(TaskExecutionError) as excinfo:
        await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert excinfo.value.code == "corr_planner_config_invalid"
    assert "process gain" in str(excinfo.value)

    # And a CORRECTION_PLANNER_CONFIG_INVALID zone event must be logged for ops.
    planner_invalid_events = [
        event for event in events if event[1] == "CORRECTION_PLANNER_CONFIG_INVALID"
    ]
    assert len(planner_invalid_events) == 1
    payload = planner_invalid_events[0][2]
    assert "process gain" in payload["reason"]
    assert payload["current_ph"] == 8.0


# ══════════════════════════════════════════════════════════════════════════════
# Safety gates: E-STOP, no-effect block, auto-resolve no_effect_count
# ══════════════════════════════════════════════════════════════════════════════


async def test_corr_check_exits_on_recent_emergency_stop(monkeypatch: pytest.MonkeyPatch):
    """L1: свежий EMERGENCY_STOP_ACTIVATED → controlled exit через corr_deactivate."""
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", AsyncMock(return_value=None))
    corr = _base_corr(corr_step="corr_check", attempt=1, max_attempts=5, activated_here=True)
    task = _make_task(corr=corr)
    monitor = _MockRuntimeMonitor(ph=5.8, ec=1.85)
    handler = _make_handler(monitor=monitor)

    async def _fake_read(*, task, event_types, max_age_sec):
        if "EMERGENCY_STOP_ACTIVATED" in event_types:
            return {"event_id": 12345, "type": "EMERGENCY_STOP_ACTIVATED"}
        return None
    monkeypatch.setattr(handler, "_read_recent_storage_event", _fake_read)

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_deactivate"
    assert outcome.correction.outcome_success is False


async def test_corr_check_success_resets_no_effect_counts(monkeypatch: pytest.MonkeyPatch):
    """M5: успешный CORRECTION_COMPLETE вызывает reset_no_effect_counts в pid_state_repository.
    Автоматически снимает block_on_active_no_effect_alert для следующего tick."""
    events: list[tuple[int, str, dict]] = []

    async def _capture_event(zone_id, event_type, payload):
        events.append((zone_id, event_type, dict(payload) if payload else {}))

    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", _capture_event)
    corr = _base_corr(corr_step="corr_check", attempt=1, max_attempts=5)
    task = _make_task(corr=corr)
    monitor = _MockRuntimeMonitor(ph=6.0, ec=2.0)  # в пределах tolerance
    pid_repo = _MockPidStateRepository()
    handler = _make_handler(monitor=monitor, pid_repo=pid_repo)

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "exit_correction"
    assert outcome.correction.outcome_success is True
    # Critical: после успеха no_effect_count сброшен для этой зоны.
    assert pid_repo.no_effect_resets == [task.zone_id]
    complete_events = [e for e in events if e[1] == "CORRECTION_COMPLETE"]
    assert len(complete_events) == 1
    payload = complete_events[0][2]
    assert payload["targets_in_tolerance"] is True
    # ec=2.0 в допуске canonical target, но вне prepare band 1.3–1.7 из runtime plan.
    assert payload["workflow_ready"] is False


async def test_corr_check_blocked_by_active_no_effect_alert(monkeypatch: pytest.MonkeyPatch):
    """M6: если safety.block_on_active_no_effect_alert=True и pid_state.no_effect_count
    достиг no_effect_consecutive_limit, correction skip'ается с retry=60s
    и пишется CORRECTION_SKIPPED_BY_ALERT_BLOCK event."""
    events: list[tuple[int, str, dict]] = []

    async def _capture_event(zone_id, event_type, payload):
        events.append((zone_id, event_type, dict(payload) if payload else {}))

    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", _capture_event)
    corr = _base_corr(corr_step="corr_check", attempt=1, max_attempts=5)
    task = _make_task(corr=corr)
    monitor = _MockRuntimeMonitor(ph=5.8, ec=1.85)
    handler = _make_handler(monitor=monitor)

    runtime = deepcopy(RUNTIME)
    # Включаем safety gate и задаём limit для EC observe.
    runtime["correction"]["safety"] = {"block_on_active_no_effect_alert": True}
    runtime["correction"]["controllers"]["ec"]["observe"] = {"no_effect_consecutive_limit": 3}
    # pid_state показывает что лимит достигнут.
    runtime["pid_state"] = {"ec": {"no_effect_count": 3}}

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "retry"
    assert outcome.due_delay_sec == 60
    block_events = [e for e in events if e[1] == "CORRECTION_SKIPPED_BY_ALERT_BLOCK"]
    assert len(block_events) == 1
    payload = block_events[0][2]
    assert payload["pid_type"] == "ec"
    assert payload["no_effect_count"] == 3
    assert payload["no_effect_limit"] == 3
    assert payload["reason"] == "active_no_effect_alert_blocks_correction"


async def test_corr_check_not_blocked_when_block_flag_false(monkeypatch: pytest.MonkeyPatch):
    """M6 negative: если block_on_active_no_effect_alert=False, коррекция идёт
    нормально даже при no_effect_count >= limit (только alert, не block)."""
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", AsyncMock(return_value=None))
    corr = _base_corr(corr_step="corr_check", attempt=1, max_attempts=5)
    task = _make_task(corr=corr)
    monitor = _MockRuntimeMonitor(ph=6.0, ec=2.0)  # в tolerance → exit success
    pid_repo = _MockPidStateRepository()
    handler = _make_handler(monitor=monitor, pid_repo=pid_repo)

    runtime = deepcopy(RUNTIME)
    runtime["correction"]["safety"] = {"block_on_active_no_effect_alert": False}
    runtime["correction"]["controllers"]["ec"]["observe"] = {"no_effect_consecutive_limit": 3}
    runtime["pid_state"] = {"ec": {"no_effect_count": 5}}

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)
    # НЕ retry — флаг выключен, коррекция прошла до success.
    assert outcome.kind == "exit_correction"


async def test_corr_check_sensor_out_of_bounds_retries_window_not_ready(monkeypatch: pytest.MonkeyPatch):
    """PR8: pH=-1 / EC=999 in decision window → sensor_out_of_bounds, bounded retry."""
    events: list[tuple[int, str, dict]] = []

    async def _capture_event(zone_id, event_type, payload):
        events.append((zone_id, event_type, dict(payload) if payload else {}))

    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", _capture_event)
    corr = _base_corr(corr_step="corr_check", attempt=0, max_attempts=5)
    task = _make_task(corr=corr)
    monitor = _MockRuntimeMonitor(
        ph_samples=[{"ts": NOW - timedelta(seconds=2), "value": -1.0}] * 3,
        ec_samples=[{"ts": NOW - timedelta(seconds=2), "value": 999.0}] * 3,
    )
    handler = _make_handler(monitor=monitor)

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_check"
    skipped = [e for e in events if e[1] == "CORRECTION_SKIPPED_WINDOW_NOT_READY"]
    assert len(skipped) == 1
    assert skipped[0][2]["ph_reason"] == "sensor_out_of_bounds"
    assert skipped[0][2]["ec_reason"] == "sensor_out_of_bounds"


async def test_corr_check_alert_block_exhausted_raises_terminal_fail(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AE_CORRECTION_ALERT_BLOCK_MAX_RETRIES", "2")
    from ae3lite.application.handlers import correction as correction_module

    monkeypatch.setattr(correction_module, "_AE_CORRECTION_ALERT_BLOCK_MAX_RETRIES", 2)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", AsyncMock(return_value=None))

    corr = _base_corr(corr_step="corr_check", attempt=0, max_attempts=5)
    task = _make_task(corr=corr)
    monitor = _MockRuntimeMonitor(ph=5.8, ec=1.85)
    handler = _make_handler(monitor=monitor)

    runtime = deepcopy(RUNTIME)
    runtime["correction"]["safety"] = {"block_on_active_no_effect_alert": True}
    runtime["correction"]["controllers"]["ec"]["observe"] = {"no_effect_consecutive_limit": 3}
    runtime["pid_state"] = {"ec": {"no_effect_count": 3}}
    plan = _MockPlan(runtime=runtime)

    outcome1 = await handler.run(task=task, plan=plan, stage_def=None, now=NOW)
    assert outcome1.kind == "retry"
    assert outcome1.correction.snapshot_cmd_id == "alert_block:1"

    task2 = _make_task(corr=outcome1.correction)
    with pytest.raises(TaskExecutionError) as exc_info:
        await handler.run(task=task2, plan=plan, stage_def=None, now=NOW + timedelta(seconds=60))
    assert exc_info.value.code == "correction_blocked_by_no_effect_alert"


async def test_corr_dose_ec_persists_last_dose_at_only_after_done(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "ae3lite.application.handlers.correction._utcnow",
        lambda: NOW.replace(tzinfo=None),
    )
    pid_repo = _MockPidStateRepository()
    corr = _base_corr(
        corr_step="corr_dose_ec",
        needs_ec=True,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_amount_ml=2.0,
        ec_duration_ms=2000,
    )
    task = _make_task(corr=corr)
    handler = _make_handler(gateway=_MockGateway(), pid_repo=pid_repo)

    await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert len(pid_repo.upsert_calls) == 1
    ec_update = next(
        item for item in pid_repo.upsert_calls[0]["updates"] if item.get("pid_type") == "ec"
    )
    assert ec_update.get("last_dose_at") == NOW.replace(tzinfo=None)


async def test_corr_dose_ec_failure_does_not_persist_last_dose_at(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", AsyncMock(return_value=None))
    pid_repo = _MockPidStateRepository()
    corr = _base_corr(
        corr_step="corr_dose_ec",
        needs_ec=True,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_amount_ml=2.0,
        ec_duration_ms=2000,
    )
    task = _make_task(corr=corr)
    handler = _make_handler(gateway=_MockGateway(success=False), pid_repo=pid_repo)

    with pytest.raises(TaskExecutionError):
        await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert pid_repo.upsert_calls == []


async def test_corr_wait_ec_observe_out_of_bounds_retries_without_pid_update(monkeypatch: pytest.MonkeyPatch):
    """Observe finalize: EC=999 → sensor_out_of_bounds, no PID/no-effect update."""
    corr = _base_corr(
        corr_step="corr_wait_ec",
        attempt=1,
        ec_attempt=1,
        needs_ec=True,
        ec_amount_ml=2.0,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_duration_ms=1000,
        wait_until=NOW - timedelta(seconds=1),
    )
    runtime = dict(RUNTIME)
    runtime["pid_state"] = {
        "ec": {
            "last_dose_at": NOW - timedelta(seconds=12),
            "last_measured_value": 1.0,
            "no_effect_count": 1,
        }
    }
    task = _make_task(corr=corr)
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    monitor = _MockRuntimeMonitor(ec_samples=[
        {"ts": NOW - timedelta(seconds=4), "value": 999.0},
        {"ts": NOW - timedelta(seconds=2), "value": 999.0},
        {"ts": NOW, "value": 999.0},
    ])
    pid_repo = _MockPidStateRepository()
    handler = _make_handler(monitor=monitor, pid_repo=pid_repo)

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_wait_ec"
    assert pid_repo.upsert_calls == []
    assert create_event.await_count == 1
    assert create_event.await_args.args[1] == "CORRECTION_SKIPPED_WINDOW_NOT_READY"
    assert create_event.await_args.args[2]["reason"] == "sensor_out_of_bounds"
    assert create_event.await_args.args[2]["sensor_scope"] == "observe_window"


async def test_corr_check_manual_control_mode_blocks_dose_routing(monkeypatch: pytest.MonkeyPatch):
    """manual control_mode: corr_check не маршрутизирует в dose, уходит в manual_hold."""
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", AsyncMock(return_value=None))
    corr = _base_corr(corr_step="corr_check", attempt=0, max_attempts=5)
    task = _make_task(corr=corr, control_mode="manual")
    gateway = _MockGateway()
    monitor = _MockRuntimeMonitor(ph=5.0, ec=1.0)
    pid_repo = _MockPidStateRepository()
    handler = _make_handler(monitor=monitor, gateway=gateway, pid_repo=pid_repo)

    off_snapshot = {
        "valve_clean_supply": False,
        "valve_solution_fill": False,
        "pump_main": False,
    }
    original_probe = handler._probe_irr_state

    async def _probe_irr_state(*, task, plan, now, expected):
        if expected.get("pump_main") is False:
            monitor._irr_snapshot = off_snapshot
        return await original_probe(task=task, plan=plan, now=now, expected=expected)

    monkeypatch.setattr(handler, "_probe_irr_state", _probe_irr_state)

    outcome = await handler.run(task=task, plan=_MockPlan(), stage_def=None, now=NOW)

    assert outcome.kind == "transition"
    assert outcome.next_stage == "manual_hold"
    assert outcome.flow_hold_return_stage == "solution_fill_check"
    assert all(
        str(cmd.payload.get("cmd") or "") != "dose"
        for call in gateway.calls
        for cmd in call["commands"]
    )
    assert pid_repo.upsert_calls == [], "F2: flow_hold/control_mode must not persist plan integral"
    assert (REGISTRY.get_sample_value("ae3_correction_control_mode_blocked_total") or 0.0) >= 1.0


async def test_corr_wait_ec_no_effect_increments_metric(monkeypatch: pytest.MonkeyPatch) -> None:
    before = REGISTRY.get_sample_value("ae3_correction_no_effect_total", {"pid_type": "ec"}) or 0.0
    corr = _base_corr(
        corr_step="corr_wait_ec",
        attempt=1,
        ec_attempt=1,
        needs_ec=True,
        ec_amount_ml=2.0,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_duration_ms=1000,
        wait_until=NOW - timedelta(seconds=1),
    )
    runtime = dict(RUNTIME)
    runtime["pid_state"] = {
        "ec": {
            "last_dose_at": NOW - timedelta(seconds=12),
            "last_measured_value": 1.0,
            "no_effect_count": 2,
        }
    }
    task = _make_task(corr=corr, current_stage="solution_fill_check", workflow_phase="tank_filling")
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", AsyncMock(return_value=None))
    monitor = _MockRuntimeMonitor(ec_samples=[
        {"ts": NOW - timedelta(seconds=4), "value": 1.01},
        {"ts": NOW - timedelta(seconds=2), "value": 1.01},
        {"ts": NOW, "value": 1.01},
    ])
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    after = REGISTRY.get_sample_value("ae3_correction_no_effect_total", {"pid_type": "ec"}) or 0.0
    assert after == before + 1.0


async def test_corr_wait_ec_observe_out_of_bounds_increments_metric(monkeypatch: pytest.MonkeyPatch) -> None:
    before = REGISTRY.get_sample_value("ae3_correction_observe_out_of_bounds_total") or 0.0
    corr = _base_corr(
        corr_step="corr_wait_ec",
        attempt=1,
        ec_attempt=1,
        needs_ec=True,
        ec_amount_ml=2.0,
        ec_node_uid="ec-node",
        ec_channel="ec_pump",
        ec_duration_ms=1000,
        wait_until=NOW - timedelta(seconds=1),
    )
    runtime = dict(RUNTIME)
    runtime["pid_state"] = {
        "ec": {
            "last_dose_at": NOW - timedelta(seconds=12),
            "last_measured_value": 1.0,
            "no_effect_count": 0,
        }
    }
    task = _make_task(corr=corr)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", AsyncMock(return_value=None))
    monitor = _MockRuntimeMonitor(ec_samples=[
        {"ts": NOW - timedelta(seconds=4), "value": 999.0},
        {"ts": NOW - timedelta(seconds=2), "value": 999.0},
        {"ts": NOW, "value": 999.0},
    ])
    handler = _make_handler(monitor=monitor, pid_repo=_MockPidStateRepository())

    await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    after = REGISTRY.get_sample_value("ae3_correction_observe_out_of_bounds_total") or 0.0
    assert after == before + 1.0


async def test_corr_check_discard_does_not_emit_dead_zone_success(monkeypatch: pytest.MonkeyPatch):
    """F1: dose_discarded_reason must not report DEAD_ZONE success."""
    corr = _base_corr(corr_step="corr_check", attempt=0, max_attempts=5)
    task = _make_task(corr=corr)
    runtime = dict(RUNTIME)
    runtime["correction"] = dict(runtime["correction"])
    runtime["correction"]["controllers"] = {
        "ec": {
            "kp": 1.0, "ki": 0.0, "kd": 0.0, "deadband": 0.0, "max_dose_ml": 10.0,
            "min_interval_sec": 0, "max_integral": 20.0,
            "observe": {
                "observe_poll_sec": 2, "window_min_samples": 3, "decision_window_sec": 6,
                "min_effect_fraction": 0.25, "stability_max_slope": 0.05,
                "telemetry_period_sec": 2, "no_effect_consecutive_limit": 3,
            },
        },
        "ph": {
            "kp": 0.0, "ki": 0.0, "kd": 0.0, "deadband": 0.05, "max_dose_ml": 10.0,
            "min_interval_sec": 0, "max_integral": 20.0,
            "observe": {
                "observe_poll_sec": 2, "window_min_samples": 3, "decision_window_sec": 6,
                "min_effect_fraction": 0.25, "stability_max_slope": 0.05,
                "telemetry_period_sec": 2, "no_effect_consecutive_limit": 3,
            },
        },
    }
    runtime["correction"]["actuators"] = {
        "ec": {
            "node_uid": "ec-node", "channel": "ec_pump",
            "calibration": {"ml_per_sec": 10.0, "min_effective_ml": 0.0},
        },
        "ph_up": {"node_uid": "ph-node", "channel": "ph_up_pump"},
        "ph_down": None,
    }
    runtime["correction"]["pump_calibration"] = {
        "min_dose_ms": 50, "ml_per_sec_min": 0.01, "ml_per_sec_max": 100.0,
    }
    runtime["prepare_tolerance"] = {"ph_pct": 1.0, "ec_pct": 0.1}
    runtime["target_ec_min"] = 2.0
    runtime["target_ec_max"] = 2.05
    runtime["correction"]["decision_window_retry_sec"] = 11
    runtime["correction_by_phase"] = {"solution_fill": dict(runtime["correction"])}
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    pid_repo = _MockPidStateRepository()
    handler = _make_handler(monitor=_MockRuntimeMonitor(ph=6.0, ec=1.98), pid_repo=pid_repo)

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_check"
    assert outcome.due_delay_sec == 11
    # Discard may clock-touch last_measurement_at, but must not commit plan integral.
    for call in pid_repo.upsert_calls:
        for row in call.get("updates") or []:
            assert "integral" not in row, "discard must not persist plan integral"
    assert "CORRECTION_SKIPPED_DEAD_ZONE" not in [c.args[1] for c in create_event.await_args_list]


async def test_corr_check_dual_ec_ph_persists_only_ec_integral_on_ec_first(monkeypatch: pytest.MonkeyPatch):
    """F3: pending PH must not commit integral while EC dose is selected first."""
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", AsyncMock(return_value=None))
    corr = _base_corr(corr_step="corr_check")
    task = _make_task(
        corr=corr,
        current_stage="prepare_recirculation_check",
        workflow_phase="tank_recirc",
    )
    runtime = deepcopy(RUNTIME)
    runtime["prepare_tolerance"] = {"ph_pct": 1.0, "ec_pct": 1.0}
    runtime["target_ph_min"] = 5.9
    runtime["target_ph_max"] = 6.1
    runtime["target_ec_min"] = 1.9
    runtime["target_ec_max"] = 2.1
    runtime["pid_state"] = {
        "ec": {"integral": 1.0, "prev_error": 0.0, "last_measurement_at": NOW - timedelta(seconds=10)},
        "ph": {"integral": 2.0, "prev_error": 0.0, "last_measurement_at": NOW - timedelta(seconds=10)},
    }
    runtime["correction"]["controllers"] = {
        "ec": {
            "kp": 1.0, "ki": 0.5, "kd": 0.0, "deadband": 0.01, "max_dose_ml": 10.0,
            "min_interval_sec": 0, "max_integral": 20.0,
            "observe": {
                "observe_poll_sec": 2, "window_min_samples": 3, "decision_window_sec": 6,
                "min_effect_fraction": 0.25, "stability_max_slope": 0.05,
                "telemetry_period_sec": 2, "no_effect_consecutive_limit": 3,
            },
        },
        "ph": {
            "kp": 1.0, "ki": 0.5, "kd": 0.0, "deadband": 0.01, "max_dose_ml": 10.0,
            "min_interval_sec": 0, "max_integral": 20.0,
            "observe": {
                "observe_poll_sec": 2, "window_min_samples": 3, "decision_window_sec": 6,
                "min_effect_fraction": 0.25, "stability_max_slope": 0.05,
                "telemetry_period_sec": 2, "no_effect_consecutive_limit": 3,
            },
        },
    }
    runtime["correction"]["actuators"] = {
        "ec": {
            "node_uid": "ec-node", "channel": "ec_pump",
            "calibration": {"ml_per_sec": 2.0, "min_effective_ml": 0.0},
        },
        "ph_up": None,
        "ph_down": {
            "node_uid": "ph-node", "channel": "ph_down_pump",
            "calibration": {"ml_per_sec": 2.0, "min_effective_ml": 0.0},
        },
    }
    runtime["correction"]["pump_calibration"] = {
        "min_dose_ms": 50, "ml_per_sec_min": 0.01, "ml_per_sec_max": 100.0,
    }
    runtime["correction_by_phase"] = {"tank_recirc": dict(runtime["correction"])}
    monitor = _MockRuntimeMonitor(
        ph=6.4, ec=1.6,
        ph_samples=[
            {"ts": NOW - timedelta(seconds=7), "value": 6.4},
            {"ts": NOW - timedelta(seconds=5), "value": 6.4},
            {"ts": NOW - timedelta(seconds=3), "value": 6.4},
        ],
        ec_samples=[
            {"ts": NOW - timedelta(seconds=7), "value": 1.6},
            {"ts": NOW - timedelta(seconds=5), "value": 1.6},
            {"ts": NOW - timedelta(seconds=3), "value": 1.6},
        ],
    )
    pid_repo = _MockPidStateRepository()
    handler = _make_handler(monitor=monitor, pid_repo=pid_repo)

    outcome = await handler.run(task=task, plan=_MockPlan(runtime=runtime), stage_def=None, now=NOW)

    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_dose_ec"
    assert outcome.correction.needs_ph_down is True
    assert len(pid_repo.upsert_calls) == 1
    updates = {u["pid_type"]: u for u in pid_repo.upsert_calls[0]["updates"]}
    assert "ec" in updates
    assert "integral" in updates["ec"]
    assert "ph" in updates
    assert "integral" not in updates["ph"], "pending PH must not commit ΔI before PH dose"
    assert "last_measurement_at" in updates["ph"]


async def test_corr_check_partial_multi_component_discard_emits_event(monkeypatch: pytest.MonkeyPatch):
    """F5: multi_component_partial must be observable even when needs_ec remains True."""
    create_event = AsyncMock(return_value=None)
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", create_event)
    corr = _base_corr(corr_step="corr_check")
    task = _make_task(corr=corr)
    dose_plan = DosePlan(
        needs_ec=True,
        ec_component="multi_parallel",
        ec_node_uid="ec-node",
        ec_channel="ec_ca",
        ec_amount_ml=1.0,
        ec_duration_ms=500,
        needs_ph_up=False,
        needs_ph_down=False,
        dose_discarded_reason="multi_component_partial",
        dose_discarded_details={"discarded": [{"component": "micro", "reason": "below_min_dose_ms"}]},
        pid_state_updates={"ec": {"integral": 1.5, "prev_error": 0.4, "last_measurement_at": NOW}},
    )
    handler = _make_handler(pid_repo=_MockPidStateRepository())
    monkeypatch.setattr(handler, "_interrupt_for_control_mode_dosing", AsyncMock(return_value=None))
    plan = _MockPlan()
    runtime = plan.runtime
    outcome = await handler._finalize_dose_plan_routing(
        task=task,
        plan=plan,
        corr=corr,
        now=NOW,
        dose_plan=dose_plan,
        runtime=runtime,
        pid_state={},
        current_ph=6.0,
        current_ec=1.5,
        target_ph=6.0,
        target_ec=2.0,
        current_stage="solution_fill_check",
        workflow_ready=False,
        enforce_attempt_caps=False,
    )
    assert outcome.kind == "enter_correction"
    assert outcome.correction.corr_step == "corr_dose_ec"
    discarded = [
        c for c in create_event.await_args_list
        if c.args[1] == "CORRECTION_SKIPPED_DOSE_DISCARDED"
    ]
    assert discarded, "partial discard must emit observability event"
    assert discarded[0].args[2]["reason"] == "multi_component_partial"
    assert discarded[0].args[2]["partial"] is True


@pytest.mark.parametrize('failure', [None, 'event', 'sink', 'persist', 'cancel_persist'])
async def test_observation_finalization_keeps_event_persist_limit_order(monkeypatch, failure):
    corr = _base_corr(corr_step='corr_wait_ec', needs_ec=True, ec_amount_ml=2.0)
    task = _make_task(corr=corr)
    window = ObservationWindow(
        samples=[{'ts': NOW - timedelta(seconds=n), 'value': 1.0} for n in (8, 4, 0)],
        summary_value=1.0, baseline_value=1.0, last_dose_at=NOW - timedelta(seconds=20),
        observe_cfg=dict(min_effect_fraction=0.25, transport_delay_sec=6,
                         settle_sec=4, window_min_samples=3, no_effect_limit=3),
        pid_entry={'no_effect_count': 2},
        process_cfg=RUNTIME['process_calibrations']['solution_fill'],
    )
    handler = _make_handler(pid_repo=_MockPidStateRepository())
    calls = []
    limit_outcome = StageOutcome(kind='exit_correction', correction=replace(corr, outcome_success=False))

    async def log_event(**kwargs):
        calls.append('event')
        assert kwargs['payload']['no_effect_count_next'] == 3
        if failure == 'event':
            raise OSError('event unavailable')

    async def persist(**kwargs):
        calls.append('persist')
        assert kwargs['updates']['ec']['no_effect_count'] == 3
        if failure == 'persist':
            raise OSError('PID unavailable')
        if failure == 'cancel_persist':
            raise asyncio.CancelledError

    async def no_effect_limit(**kwargs):
        calls.append('limit')
        assert kwargs['actual_effect'] == 0.0
        return limit_outcome

    if failure == 'sink':
        async def failed_sink(*args):
            calls.append('event')
            raise OSError('observability sink unavailable')
        monkeypatch.setattr(handler._event_logger, '_create_event', failed_sink)
    else:
        monkeypatch.setattr(handler, '_log_correction_event', log_event)
    monkeypatch.setattr(handler._pid_state, 'persist', persist)
    monkeypatch.setattr(handler, '_no_effect_limit_reached', no_effect_limit)
    args = dict(task=task, plan=_MockPlan(), corr=corr, now=NOW,
                pid_type='ec', sensor_type='EC', window=window)
    if failure and failure != 'sink':
        error_type = asyncio.CancelledError if failure == 'cancel_persist' else OSError
        with pytest.raises(error_type):
            await handler._finalize_observation_result(**args)
        assert calls == (['event'] if failure == 'event' else ['event', 'persist'])
    else:
        assert await handler._finalize_observation_result(**args) is limit_outcome
        assert calls == ['event', 'persist', 'limit']


async def test_corr_dose_ph_uses_persisted_calibration_after_restart(monkeypatch):
    from ae3lite.domain.services.correction_dose_routing import route_dose_plan

    calibration = {
        "pump_calibration_id": 41, "node_channel_id": 12,
        "ml_per_sec": 1.0, "node_ml_per_second": 1.0, "calibration_component": "ph_up",
    }
    routed = route_dose_plan(
        corr=_base_corr(corr_step="corr_check"),
        dose_plan=DosePlan(
            needs_ph_up=True, ph_node_uid="ph-node", ph_channel="ph_up_pump",
            ph_amount_ml=1.5, ph_requested_ml=1.5, ph_duration_ms=1500, ph_calibration=calibration,
        ),
    )
    gateway = _MockGateway()
    monkeypatch.setattr("ae3lite.application.handlers.correction.create_zone_event", AsyncMock())
    await _make_handler(gateway=gateway).run(
        task=_make_task(corr=routed.correction), plan=_MockPlan(), stage_def=None, now=NOW,
    )
    payload = gateway.calls[-1]["commands"][0].payload
    assert payload["params"] == {"ml": 1.5, "duration_ms": 1500}
    assert payload["_ae3_dose_context"] == {
        "pid_type": "ph", "last_correction_kind": "ph_up", "hold_sec": 10, **calibration,
    }
