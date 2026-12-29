"""Симуляция planner: повтор того же входа даёт ту же дозу, потолок узла не превышается."""

from __future__ import annotations

from datetime import datetime

from ae3lite.domain.services.correction_math_defaults import _DEFAULT_MAX_DOSE_MS
from ae3lite.domain.services.correction_planner import CorrectionPlanner


def _config() -> dict:
    return {
        "controllers": {
            "ph": {"kp": 5.0, "ki": 0.0, "kd": 0.0, "deadband": 0.05, "max_dose_ml": 20.0, "min_interval_sec": 0},
            "ec": {"kp": 500.0, "ki": 0.0, "kd": 0.0, "deadband": 0.0, "max_dose_ml": 50.0, "min_interval_sec": 0},
        },
        "solution_volume_l": 10.0,
        "dose_ec_channel": "pump_a",
        "max_ec_dose_ml": 50.0,
        "max_ph_dose_ml": 20.0,
        "pump_calibration": {
            "min_dose_ms": 50,
            "max_dose_ms": 300_000,
            "ml_per_sec_min": 0.01,
            "ml_per_sec_max": 100.0,
        },
    }


def _plan():
    planner = CorrectionPlanner()
    return planner.build_dose_plan(
        current_ph=6.0,
        current_ec=0.5,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=5.0,
        correction_config=_config(),
        workflow_phase="tank_filling",
        process_calibrations={"solution_fill": {"ec_gain_per_ml": 0.01}},
        pid_state={},
        now=datetime(2026, 3, 10, 12, 0, 0),
        ec_actuators={
            "pump_a": {
                "node_uid": "ec-node",
                "channel": "pump_a",
                "calibration": {"ml_per_sec": 0.1, "max_duration_ms": 60_000, "node_max_dose_ms": 60_000},
            },
        },
        ph_up_actuator=None,
        ph_down_actuator=None,
    )


def test_default_max_dose_stays_at_firmware_cap() -> None:
    assert _DEFAULT_MAX_DOSE_MS == 60_000


def test_planner_repeat_is_stable_and_respects_node_cap() -> None:
    first = _plan()
    second = _plan()
    assert first.needs_ec is True
    assert first.ec_amount_ml == second.ec_amount_ml
    assert first.ec_duration_ms == second.ec_duration_ms
    assert first.ec_duration_ms <= 60_000
    assert first.ec_amount_ml <= 50.0


def test_missing_node_cap_cannot_plan_past_firmware_default() -> None:
    planner = CorrectionPlanner()
    config = _config()
    plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=0.5,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=5.0,
        correction_config=config,
        workflow_phase="tank_filling",
        process_calibrations={"solution_fill": {"ec_gain_per_ml": 0.01}},
        pid_state={},
        now=datetime(2026, 3, 10, 12, 0, 0),
        ec_actuators={
            "pump_a": {
                "node_uid": "ec-node",
                "channel": "pump_a",
                "calibration": {"ml_per_sec": 0.1},
            },
        },
        ph_up_actuator=None,
        ph_down_actuator=None,
    )
    assert plan.ec_duration_ms <= 60_000
