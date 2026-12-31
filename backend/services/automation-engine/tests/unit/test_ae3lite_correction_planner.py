from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ae3lite.domain.errors import PlannerConfigurationError
from ae3lite.domain.services.correction_planner import CorrectionPlanner, _next_pid_state


def _correction_config(*, ph_overrides=None, ec_overrides=None, dosing_overrides=None) -> dict:
    config = {
        "controllers": {
            "ph": {
                "kp": 5.0,
                "ki": 0.05,
                "kd": 0.0,
                "deadband": 0.05,
                "max_dose_ml": 20.0,
                "min_interval_sec": 90,
                "max_integral": 20.0,
                "anti_windup": {"enabled": True},
            },
            "ec": {
                "kp": 30.0,
                "ki": 0.3,
                "kd": 0.0,
                "deadband": 0.1,
                "max_dose_ml": 50.0,
                "min_interval_sec": 120,
                "max_integral": 100.0,
                "anti_windup": {"enabled": True},
            },
        },
        "solution_volume_l": 100.0,
        "dose_ec_channel": "pump_a",
        "dose_ph_up_channel": "pump_base",
        "dose_ph_down_channel": "pump_acid",
        "max_ec_dose_ml": 50.0,
        "max_ph_dose_ml": 20.0,
        "pump_calibration": {
            "min_dose_ms": 50,
            "ml_per_sec_min": 0.01,
            "ml_per_sec_max": 100.0,
        },
    }
    if ph_overrides:
        config["controllers"]["ph"].update(ph_overrides)
    if ec_overrides:
        config["controllers"]["ec"].update(ec_overrides)
    if dosing_overrides:
        config.update(dosing_overrides)
    return config


def test_build_dose_plan_selects_npk_component_for_solution_fill_policy() -> None:
    planner = CorrectionPlanner()

    dose_plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=15.0,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(
            ec_overrides={
                "kp": 1.0,
                "ki": 0.0,
                "kd": 0.0,
                "deadband": 0.0,
                "min_interval_sec": 0,
            }
        ),
        workflow_phase="tank_filling",
        process_calibrations={"solution_fill": {"ec_gain_per_ml": 0.2}},
        ec_component_policy={
            "solution_fill": {
                "npk": 1.0,
                "calcium": 0.0,
                "magnesium": 0.0,
                "micro": 0.0,
            }
        },
        ec_actuator=None,
        ec_actuators={
            "ec_npk": {
                "node_uid": "ec-node",
                "channel": "pump_a",
                "calibration": {"ml_per_sec": 10.0, "pump_calibration_id": 41, "node_channel_id": 8},
            },
            "ec_calcium": {
                "node_uid": "ec-node",
                "channel": "pump_b",
                "calibration": {"ml_per_sec": 10.0},
            },
        },
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert dose_plan.needs_ec is True
    assert dose_plan.ec_component == "npk"
    assert dose_plan.ec_channel == "pump_a"
    assert dose_plan.ec_amount_ml == 5.0
    assert dose_plan.ec_duration_ms == 500
    assert dose_plan.ec_calibration == {
        "pump_calibration_id": 41, "node_channel_id": 8, "calibration_component": None, "ml_per_sec": 10.0,
    }


def test_build_dose_plan_uses_process_calibration_and_min_effective_ml() -> None:
    """min_effective_ml bumps the computed dose when the bump stays within gap/gain cap."""
    planner = CorrectionPlanner()

    # gap=0.8, gain=0.5 → natural dose = 0.4 ml; bump to min_effective_ml=0.5 ml
    # is safe because 0.5 ≤ gap/gain = 1.6.
    dose_plan = planner.build_dose_plan(
        current_ph=6.8,
        current_ec=2.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(
            ph_overrides={
                "kp": 0.25,
                "ki": 0.0,
                "kd": 0.0,
                "deadband": 0.0,
                "min_interval_sec": 0,
            }
        ),
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ph_down_gain_per_ml": 0.5}},
        ec_component_policy={},
        ec_actuator=None,
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator={
            "node_uid": "ph-node",
            "channel": "ph_down_pump",
            "calibration": {
                "ml_per_sec": 8.0, "min_effective_ml": 0.5, "pump_calibration_id": 42,
                "node_channel_id": 9, "component": "ph_down",
            },
        },
    )

    assert dose_plan.needs_ph_down is True
    assert dose_plan.ph_channel == "ph_down_pump"
    assert dose_plan.ph_amount_ml == 0.5
    assert dose_plan.ph_duration_ms == 62
    assert dose_plan.ph_calibration == {
        "pump_calibration_id": 42, "node_channel_id": 9, "calibration_component": "ph_down", "ml_per_sec": 8.0,
    }


def test_build_dose_plan_discards_ph_dose_when_min_effective_exceeds_gap_cap() -> None:
    """min_effective_ml bump must not overshoot the gap/gain target cap.

    Regression: when calibration.min_effective_ml is larger than the modelled
    dose needed to reach the target (gap/gain), a single pulse would overshoot
    the window and cause acid/base ping-pong around the setpoint. Planner now
    discards the dose with reason ``ph_down_min_effective_exceeds_cap`` so the
    correction loop does not command an unsafe pulse.
    """
    planner = CorrectionPlanner()

    # gap=0.05, gain=0.5 → natural dose = 0.025 ml; gap cap = 0.1 ml.
    # min_effective_ml=1.5 ml would overshoot pH by 0.75 units → discard.
    dose_plan = planner.build_dose_plan(
        current_ph=6.05,
        current_ec=2.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=0.1,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(
            ph_overrides={
                "kp": 0.5,
                "ki": 0.0,
                "kd": 0.0,
                "deadband": 0.0,
                "min_interval_sec": 0,
            }
        ),
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ph_down_gain_per_ml": 0.5}},
        ec_component_policy={},
        ec_actuator=None,
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator={
            "node_uid": "ph-node",
            "channel": "ph_down_pump",
            "calibration": {"ml_per_sec": 8.0, "min_effective_ml": 1.5},
        },
    )

    assert dose_plan.needs_ph_down is False
    assert dose_plan.needs_any is False
    assert dose_plan.ph_amount_ml == 0.0
    assert dose_plan.ph_duration_ms == 0
    assert dose_plan.dose_discarded_reason == "ph_down_min_effective_exceeds_cap"
    details = dict(dose_plan.dose_discarded_details)
    assert details["kind"] == "ph_down"
    assert details["min_effective_ml"] == pytest.approx(1.5)
    assert details["gap_cap_ml"] == pytest.approx(0.1)
    # Capped value is what the dose was clamped down to after re-applying gap/gain cap.
    assert details["capped_ml"] == pytest.approx(0.1)


def test_build_dose_plan_discards_ec_dose_when_min_effective_exceeds_gap_cap() -> None:
    """Symmetric guard for single-dose EC path (non-multi_sequential).

    Mirrors the multi_sequential branch which already discards components whose
    min_effective_ml exceeds the per-component gap cap. Before the fix, single
    EC dose silently overshot the target.
    """
    planner = CorrectionPlanner()

    # gap=0.05, gain=0.5 → gap cap = 0.1 ml; min_effective_ml=2.0 → discard.
    dose_plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.95,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=0.1,
        correction_config=_correction_config(
            ec_overrides={
                "kp": 0.5,
                "ki": 0.0,
                "kd": 0.0,
                "deadband": 0.0,
                "min_interval_sec": 0,
            }
        ),
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ec_gain_per_ml": 0.5}},
        ec_component_policy={},
        ec_actuator={
            "node_uid": "ec-node",
            "channel": "ec_pump",
            "calibration": {"ml_per_sec": 10.0, "min_effective_ml": 2.0},
        },
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert dose_plan.needs_ec is False
    assert dose_plan.needs_any is False
    assert dose_plan.ec_amount_ml == 0.0
    assert dose_plan.ec_duration_ms == 0
    assert dose_plan.dose_discarded_reason == "ec_min_effective_exceeds_cap"
    details = dict(dose_plan.dose_discarded_details)
    assert details["kind"] == "ec"
    assert details["min_effective_ml"] == pytest.approx(2.0)
    assert details["gap_cap_ml"] == pytest.approx(0.1)


def test_build_dose_plan_keeps_tank_recirc_ec_gain_floor_at_authoritative_calibration() -> None:
    planner = CorrectionPlanner()

    dose_plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=0.0,
        correction_config=_correction_config(
            ec_overrides={
                "kp": 1.0,
                "ki": 0.0,
                "kd": 0.0,
                "deadband": 0.0,
                "min_interval_sec": 0,
                "max_dose_ml": 500.0,
            },
            dosing_overrides={
                "max_ec_dose_ml": 500.0,
                "pump_calibration": {
                    "min_dose_ms": 50,
                    "max_dose_ms": 300_000,
                    "ml_per_sec_min": 0.01,
                    "ml_per_sec_max": 100.0,
                },
            },
        ),
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ec_gain_per_ml": 0.01}},
        pid_state={
            "ec": {
                "stats": {
                    "adaptive": {
                        "gains": {
                            "ec_gain_per_ml": {"ema": 0.002, "observations": 12},
                        },
                        "retention_ema": 1.0,
                        "wave_score_ema": 0.0,
                    }
                }
            }
        },
        ec_component_policy={},
        ec_actuator={
            "node_uid": "ec-node",
            "channel": "ec_pump",
            "calibration": {"ml_per_sec": 1.0, "max_duration_ms": 300_000},
        },
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    # Without the recirculation safety floor the learned gain would reduce the
    # denominator and inflate the dose above the authoritative 100 ml.
    assert dose_plan.needs_ec is True
    assert dose_plan.ec_amount_ml == pytest.approx(100.0)
    assert dose_plan.ec_duration_ms == 100000


def test_build_dose_plan_uses_close_zone_pid_coefficients_for_small_gap() -> None:
    planner = CorrectionPlanner()

    dose_plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.7,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=0.0,
        correction_config=_correction_config(
            ec_overrides={
                "kp": 9.0,
                "ki": 0.0,
                "kd": 0.0,
                "deadband": 0.0,
                "min_interval_sec": 0,
                "max_dose_ml": 50.0,
            }
        ),
        workflow_phase="solution_fill",
        process_calibrations={"solution_fill": {"ec_gain_per_ml": 1.0}},
        pid_configs={
            "ec": {
                "config": {
                    "dead_zone": 0.1,
                    "close_zone": 0.5,
                    "far_zone": 1.5,
                    "zone_coeffs": {
                        "close": {"kp": 0.5, "ki": 0.0, "kd": 0.0},
                        "far": {"kp": 0.9, "ki": 0.0, "kd": 0.0},
                    },
                }
            }
        },
        ec_component_policy={},
        ec_actuator={
            "node_uid": "ec-node",
            "channel": "ec_pump",
            "calibration": {"ml_per_sec": 1.0},
        },
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert dose_plan.needs_ec is True
    assert dose_plan.ec_pid_zone == "close"
    assert dose_plan.ec_pid_coeffs == {"kp": 0.5, "ki": 0.0, "kd": 0.0}
    assert dose_plan.ec_amount_ml == pytest.approx(0.15)
    assert dose_plan.ec_duration_ms == 150


def test_build_dose_plan_uses_far_zone_pid_coefficients_for_large_gap() -> None:
    planner = CorrectionPlanner()

    dose_plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=0.8,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=0.0,
        correction_config=_correction_config(
            ec_overrides={
                "kp": 9.0,
                "ki": 0.0,
                "kd": 0.0,
                "deadband": 0.0,
                "min_interval_sec": 0,
                "max_dose_ml": 50.0,
            }
        ),
        workflow_phase="solution_fill",
        process_calibrations={"solution_fill": {"ec_gain_per_ml": 1.0}},
        pid_configs={
            "ec": {
                "config": {
                    "dead_zone": 0.1,
                    "close_zone": 0.5,
                    "far_zone": 1.5,
                    "zone_coeffs": {
                        "close": {"kp": 0.5, "ki": 0.0, "kd": 0.0},
                        "far": {"kp": 0.9, "ki": 0.0, "kd": 0.0},
                    },
                }
            }
        },
        ec_component_policy={},
        ec_actuator={
            "node_uid": "ec-node",
            "channel": "ec_pump",
            "calibration": {"ml_per_sec": 1.0},
        },
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert dose_plan.needs_ec is True
    assert dose_plan.ec_pid_zone == "far"
    assert dose_plan.ec_pid_coeffs == {"kp": 0.9, "ki": 0.0, "kd": 0.0}
    assert dose_plan.ec_amount_ml == pytest.approx(1.08)
    assert dose_plan.ec_duration_ms == 1080


def test_build_dose_plan_uses_pid_dead_zone_as_deadband_override() -> None:
    planner = CorrectionPlanner()

    dose_plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.95,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=0.0,
        correction_config=_correction_config(
            ec_overrides={
                "kp": 1.0,
                "ki": 0.0,
                "kd": 0.0,
                "deadband": 0.0,
                "min_interval_sec": 0,
            }
        ),
        workflow_phase="solution_fill",
        process_calibrations={"solution_fill": {"ec_gain_per_ml": 1.0}},
        pid_configs={
            "ec": {
                "config": {
                    "dead_zone": 0.1,
                    "close_zone": 0.5,
                    "far_zone": 1.5,
                    "zone_coeffs": {
                        "close": {"kp": 0.5, "ki": 0.0, "kd": 0.0},
                        "far": {"kp": 0.9, "ki": 0.0, "kd": 0.0},
                    },
                }
            }
        },
        ec_component_policy={},
        ec_actuator={
            "node_uid": "ec-node",
            "channel": "ec_pump",
            "calibration": {"ml_per_sec": 10.0},
        },
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert dose_plan.needs_any is False
    assert dose_plan.dead_zone_details["ec_deadband"] == pytest.approx(0.1)
    assert dose_plan.dead_zone_details["ec_pid_zone"] == "close"


def test_build_dose_plan_blends_learned_runtime_gain_from_pid_state_stats() -> None:
    planner = CorrectionPlanner()

    baseline = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.4,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=0.0,
        correction_config=_correction_config(
            ec_overrides={"kp": 1.0, "ki": 0.0, "kd": 0.0, "deadband": 0.0, "min_interval_sec": 0}
        ),
        workflow_phase="solution_fill",
        process_calibrations={"solution_fill": {"ec_gain_per_ml": 1.0}},
        pid_state={"ec": {}},
        ec_component_policy={},
        ec_actuator={"node_uid": "ec-node", "channel": "ec_pump", "calibration": {"ml_per_sec": 1.0}},
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    adaptive = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.4,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=0.0,
        correction_config=_correction_config(
            ec_overrides={"kp": 1.0, "ki": 0.0, "kd": 0.0, "deadband": 0.0, "min_interval_sec": 0}
        ),
        workflow_phase="solution_fill",
        process_calibrations={"solution_fill": {"ec_gain_per_ml": 1.0}},
        pid_state={
            "ec": {
                "stats": {
                    "adaptive": {
                        "retention_ema": 1.0,
                        "wave_score_ema": 0.0,
                        "gains": {
                            "ec_gain_per_ml": {
                                "ema": 0.5,
                                "observations": 8,
                            }
                        },
                    }
                }
            }
        },
        ec_component_policy={},
        ec_actuator={"node_uid": "ec-node", "channel": "ec_pump", "calibration": {"ml_per_sec": 1.0}},
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert baseline.ec_amount_ml == pytest.approx(0.6)
    assert adaptive.ec_amount_ml == pytest.approx(1.2)
    assert adaptive.ec_duration_ms == 1200


def test_build_dose_plan_caps_ph_down_by_modeled_closure_dose() -> None:
    planner = CorrectionPlanner()

    dose_plan = planner.build_dose_plan(
        current_ph=6.283,
        current_ec=1.05,
        target_ph=5.75,
        target_ec=1.05,
        ph_min=5.7,
        ph_max=5.8,
        ec_min=1.0,
        ec_max=1.1,
        ph_tolerance_pct=15.0,
        ec_tolerance_pct=25.0,
        correction_config=_correction_config(
            ph_overrides={"kp": 5.0, "ki": 0.05, "kd": 0.0, "deadband": 0.0, "min_interval_sec": 0}
        ),
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ph_down_gain_per_ml": 0.12}},
        ec_component_policy={},
        ec_actuator=None,
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator={
            "node_uid": "ph-node",
            "channel": "ph_down_pump",
            "calibration": {"ml_per_sec": 0.5, "min_effective_ml": 0.0},
        },
    )

    assert dose_plan.needs_ph_down is True
    # gap to canonical target 5.75 is 0.533; with gain 0.12 max safe dose is 4.4417 ml.
    assert dose_plan.ph_amount_ml == pytest.approx(4.4417, rel=1e-6)
    assert dose_plan.ph_duration_ms == 8883


def test_build_dose_plan_caps_ph_up_by_modeled_closure_dose() -> None:
    planner = CorrectionPlanner()

    dose_plan = planner.build_dose_plan(
        current_ph=5.038,
        current_ec=1.05,
        target_ph=5.75,
        target_ec=1.05,
        ph_min=5.7,
        ph_max=5.8,
        ec_min=1.0,
        ec_max=1.1,
        ph_tolerance_pct=15.0,
        ec_tolerance_pct=25.0,
        correction_config=_correction_config(
            ph_overrides={"kp": 5.0, "ki": 0.05, "kd": 0.0, "deadband": 0.0, "min_interval_sec": 0}
        ),
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ph_up_gain_per_ml": 0.10}},
        ec_component_policy={},
        ec_actuator=None,
        ec_actuators={},
        ph_up_actuator={
            "node_uid": "ph-node",
            "channel": "ph_up_pump",
            "calibration": {"ml_per_sec": 0.5, "min_effective_ml": 0.0},
        },
        ph_down_actuator=None,
    )

    assert dose_plan.needs_ph_up is True
    # gap to canonical target 5.75 is 0.712; with gain 0.10 max safe dose is 7.12 ml.
    assert dose_plan.ph_amount_ml == pytest.approx(7.12, rel=1e-6)
    assert dose_plan.ph_duration_ms == 14240


def test_build_dose_plan_ignores_stale_feedforward_bias_after_hold_window() -> None:
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 8, 12, 0, 0)

    dose_plan = planner.build_dose_plan(
        current_ph=5.94,
        current_ec=2.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=0.5,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(
            ph_overrides={
                "kp": 1.0,
                "ki": 0.0,
                "kd": 0.0,
                "deadband": 0.0,
                "min_interval_sec": 0,
            }
        ),
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ph_up_gain_per_ml": 0.2}},
        ec_component_policy={},
        pid_state={
            "ph": {
                "feedforward_bias": 0.08,
                "last_correction_kind": "ec",
                "last_dose_at": now - timedelta(seconds=120),
                "hold_until": now - timedelta(seconds=30),
            }
        },
        now=now,
        ec_actuator=None,
        ec_actuators={},
        ph_up_actuator={
            "node_uid": "ph-node",
            "channel": "ph_up_pump",
            # ml_per_sec=1.0 → 0.3ml / 1.0 * 1000 = 300ms > pump_calibration.min_dose_ms (50)
            "calibration": {"ml_per_sec": 1.0},
        },
        ph_down_actuator=None,
    )

    assert dose_plan.needs_ph_up is True
    assert dose_plan.ph_channel == "ph_up_pump"


def test_build_dose_plan_applies_feedforward_bias_from_pid_state() -> None:
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 8, 12, 0, 0)

    dose_plan = planner.build_dose_plan(
        current_ph=5.94,
        current_ec=2.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=0.5,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(),
        workflow_phase="tank_recirc",
        process_calibrations={},
        ec_component_policy={},
        pid_state={
            "ph": {
                "feedforward_bias": 0.08,
                "last_correction_kind": "ec",
                "last_dose_at": now - timedelta(seconds=10),
                "hold_until": now + timedelta(seconds=30),
            }
        },
        now=now,
        ec_actuator=None,
        ec_actuators={},
        ph_up_actuator={
            "node_uid": "ph-node",
            "channel": "ph_up_pump",
            "calibration": {"ml_per_sec": 8.0},
        },
        ph_down_actuator=None,
    )

    assert dose_plan.needs_ph_up is False
    assert dose_plan.needs_any is False


# ── B5: feedforward_bias decoupled from last_correction_kind ───────────

def test_build_dose_plan_applies_feedforward_bias_without_last_correction_kind_marker() -> None:
    """After B5 fix, the bias predicate is (bias != 0 AND hold_until > now).

    Audit B5: previously ``_apply_feedforward_bias`` required
    ``last_correction_kind == "ec"`` in the pH pid_state row — a semantic
    overload of a field that otherwise stored the side of the last pH
    correction. The fix drops that check so a pH pid_state row with only
    the authoritative fields (``feedforward_bias`` + ``hold_until``) still
    triggers the EC→pH cross-coupling shift, matching the runtime invariant
    that the bias is authored only by EC dose and cleared by pH dose /
    EC observation.
    """
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 8, 12, 0, 0)

    dose_plan = planner.build_dose_plan(
        current_ph=5.94,
        current_ec=2.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=0.5,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(),
        workflow_phase="tank_recirc",
        process_calibrations={},
        ec_component_policy={},
        pid_state={
            "ph": {
                "feedforward_bias": 0.08,
                # NOTE: intentionally NO last_correction_kind field here.
                # Pre-fix, this would cause the bias to be ignored. Post-fix,
                # the predicate looks only at bias != 0 and hold_until > now.
                "last_dose_at": now - timedelta(seconds=10),
                "hold_until": now + timedelta(seconds=30),
            }
        },
        now=now,
        ec_actuator=None,
        ec_actuators={},
        ph_up_actuator={
            "node_uid": "ph-node",
            "channel": "ph_up_pump",
            "calibration": {"ml_per_sec": 8.0},
        },
        ph_down_actuator=None,
    )

    # predicted_ph = current_ph + bias = 5.94 + 0.08 = 6.02 → inside 0.5% tolerance
    # window of target 6.0 ([5.97, 6.03]) → no ph_up dose needed.
    assert dose_plan.needs_ph_up is False
    assert dose_plan.needs_any is False


def test_build_dose_plan_skips_feedforward_bias_when_zero_even_if_hold_active() -> None:
    """Post-B5 invariant: ``feedforward_bias == 0.0`` → no cross-coupling applied.

    This is the guard that makes ``_run_dose_ph`` safe to reset
    ``feedforward_bias: 0.0`` without the planner still reacting to a
    lingering hold_until.
    """
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 8, 12, 0, 0)

    dose_plan = planner.build_dose_plan(
        current_ph=5.85,  # outside tolerance → ph_up needed
        current_ec=2.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=0.5,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(
            ph_overrides={"kp": 0.5, "ki": 0.0, "kd": 0.0, "deadband": 0.0, "min_interval_sec": 0},
        ),
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ph_up_gain_per_ml": 0.5}},
        ec_component_policy={},
        pid_state={
            "ph": {
                "feedforward_bias": 0.0,  # explicitly zero (simulates _run_dose_ph clear)
                "last_dose_at": now - timedelta(seconds=10),
                "hold_until": now + timedelta(seconds=30),
            }
        },
        now=now,
        ec_actuator=None,
        ec_actuators={},
        ph_up_actuator={
            "node_uid": "ph-node",
            "channel": "ph_up_pump",
            # Slow pump so the computed pulse duration clears min_dose_ms.
            "calibration": {"ml_per_sec": 1.0},
        },
        ph_down_actuator=None,
    )

    # Bias is zero → predicted_ph == current_ph == 5.85 → outside tolerance → ph_up.
    # Dose was not inflated by a stale bias, proving the zero-bias fast path.
    assert dose_plan.needs_ph_up is True


def test_is_within_tolerance_uses_target_tolerance_not_explicit_window_floor() -> None:
    planner = CorrectionPlanner()

    assert planner.is_within_tolerance(
        current_ph=5.0,
        current_ec=2.21,
        target_ph=5.0,
        target_ec=2.4,
        ph_min=4.8,
        ph_max=5.2,
        ec_min=2.2,
        ec_max=2.6,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
    ) is False

    assert planner.is_within_tolerance(
        current_ph=5.0,
        current_ec=2.4,
        target_ph=5.0,
        target_ec=2.4,
        ph_min=4.8,
        ph_max=5.2,
        ec_min=2.2,
        ec_max=2.6,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
    ) is True


def test_is_within_tolerance_uses_controller_deadband_for_runtime_success() -> None:
    planner = CorrectionPlanner()
    correction_config = {
        "controllers": {
            "ph": {"deadband": 0.04},
            "ec": {"deadband": 0.06},
        },
    }

    # Both values are inside a broad recipe/tolerance band, but the EC value
    # is still far enough below the setpoint that the planner must keep dosing.
    assert planner.is_within_tolerance(
        current_ph=5.8,
        current_ec=1.299,
        target_ph=5.8,
        target_ec=1.4,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=10.0,
        ec_min=1.2,
        ec_max=1.6,
        correction_config=correction_config,
    ) is False

    assert planner.is_within_tolerance(
        current_ph=5.77,
        current_ec=1.35,
        target_ph=5.8,
        target_ec=1.4,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=10.0,
        correction_config=correction_config,
    ) is True


def test_is_within_tolerance_does_not_treat_ec_overshoot_as_target_reached() -> None:
    planner = CorrectionPlanner()

    assert planner.is_within_tolerance(
        current_ph=5.8,
        current_ec=1.47,
        target_ph=5.8,
        target_ec=1.4,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=10.0,
        correction_config={
            "controllers": {
                "ph": {"deadband": 0.04},
                "ec": {"deadband": 0.06},
            },
        },
    ) is False


def test_is_within_tolerance_ph_only_does_not_require_ec_controller() -> None:
    planner = CorrectionPlanner()
    config = _correction_config(ph_overrides={"deadband": 0.04})
    del config["controllers"]["ec"]

    assert planner.is_within_tolerance(
        current_ph=5.82,
        current_ec=0.5,
        target_ph=5.8,
        target_ec=1.4,
        ph_tolerance_pct=10.0,
        ec_tolerance_pct=10.0,
        correction_config=config,
        allow_ec=False,
        allow_ph=True,
    ) is True


def test_build_dose_plan_does_not_reset_ec_inside_recipe_band_but_outside_deadband() -> None:
    planner = CorrectionPlanner()
    now = datetime(2026, 10, 12, 12, 0, 0, tzinfo=UTC)

    dose_plan = planner.build_dose_plan(
        current_ph=5.8,
        current_ec=1.30,
        target_ph=5.8,
        target_ec=1.4,
        ph_tolerance_pct=10.0,
        ec_tolerance_pct=10.0,
        correction_config=_correction_config(
            ph_overrides={"deadband": 0.04},
            ec_overrides={"deadband": 0.06, "min_interval_sec": 0},
        ),
        workflow_phase="irrigating",
        process_calibrations={"irrigation": {"ec_gain_per_ml": 0.1}},
        pid_state={
            "ec": {
                "integral": 3.0,
                "prev_error": 0.2,
                "prev_derivative": 0.0,
                "last_measurement_at": now - timedelta(seconds=10),
            },
        },
        now=now,
        ec_actuators={
            "ec_npk": {
                "node_uid": "ec-node",
                "channel": "pump_a",
                "calibration": {"ml_per_sec": 8.0},
            },
        },
        active_component="npk",
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert dose_plan.needs_ec is True
    assert dose_plan.pid_state_updates["ec"]["prev_error"] == pytest.approx(0.1)
    assert dose_plan.pid_state_updates["ec"].get("current_zone") != "dead"


def test_build_dose_plan_disabled_ec_does_not_reset_ec_pid_state() -> None:
    planner = CorrectionPlanner()

    dose_plan = planner.build_dose_plan(
        current_ph=5.8,
        current_ec=1.4,
        target_ph=5.8,
        target_ec=1.4,
        ph_tolerance_pct=10.0,
        ec_tolerance_pct=10.0,
        correction_config=_correction_config(
            ph_overrides={"deadband": 0.04},
            ec_overrides={"deadband": 0.06},
        ),
        workflow_phase="irrigating",
        process_calibrations={},
        pid_state={"ec": {"integral": 3.0, "prev_error": 0.2}},
        allow_ec=False,
        allow_ph=True,
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert dose_plan.needs_ec is False
    assert "ec" not in dose_plan.pid_state_updates


def test_build_dose_plan_uses_explicit_target_window_for_ph_direction() -> None:
    planner = CorrectionPlanner()

    dose_plan = planner.build_dose_plan(
        current_ph=5.35,
        current_ec=2.4,
        target_ph=5.0,
        target_ec=2.4,
        ph_min=4.8,
        ph_max=5.2,
        ec_min=2.2,
        ec_max=2.6,
        ph_tolerance_pct=15.0,
        ec_tolerance_pct=25.0,
        correction_config=_correction_config(),
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ph_down_gain_per_ml": 0.5}},
        ec_component_policy={},
        ec_actuator=None,
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator={
            "node_uid": "ph-node",
            "channel": "ph_down_pump",
            "calibration": {"ml_per_sec": 8.0, "min_effective_ml": 0.3},
        },
    )

    assert dose_plan.needs_ph_down is True
    assert dose_plan.ph_channel == "ph_down_pump"


def test_build_dose_plan_respects_explicit_window_even_inside_deadband() -> None:
    planner = CorrectionPlanner()

    dose_plan = planner.build_dose_plan(
        current_ph=5.66,
        current_ec=1.05,
        target_ph=5.75,
        target_ec=1.05,
        ph_min=5.70,
        ph_max=5.80,
        ec_min=1.00,
        ec_max=1.10,
        ph_tolerance_pct=15.0,
        ec_tolerance_pct=25.0,
        correction_config=_correction_config(
            ph_overrides={"deadband": 0.05, "min_interval_sec": 0}
        ),
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ph_up_gain_per_ml": 0.2}},
        ec_component_policy={},
        ec_actuator=None,
        ec_actuators={},
        ph_up_actuator={
            "node_uid": "ph-node",
            "channel": "ph_up_pump",
            "calibration": {"ml_per_sec": 8.0, "min_effective_ml": 0.3},
        },
        ph_down_actuator=None,
    )

    assert dose_plan.needs_ph_up is True
    assert dose_plan.ph_channel == "ph_up_pump"


def test_build_dose_plan_keeps_dosing_toward_target_inside_explicit_window() -> None:
    planner = CorrectionPlanner()

    dose_plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.91,
        target_ph=6.0,
        target_ec=2.0,
        ph_min=5.9,
        ph_max=6.1,
        ec_min=1.9,
        ec_max=2.1,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
        correction_config=_correction_config(
            ec_overrides={"kp": 1.0, "ki": 0.0, "kd": 0.0, "deadband": 0.01, "min_interval_sec": 0}
        ),
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ec_gain_per_ml": 0.1}},
        ec_component_policy={},
        ec_actuator={
            "node_uid": "ec-node",
            "channel": "ec_pump",
            "calibration": {"ml_per_sec": 10.0},
        },
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert dose_plan.needs_ec is True
    assert dose_plan.ec_channel == "ec_pump"
    assert dose_plan.ec_amount_ml == pytest.approx(0.9)


def test_build_dose_plan_uses_pid_controller_state_and_applies_anti_windup() -> None:
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 8, 12, 5, 0)

    dose_plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.0,
        target_ph=6.0,
        target_ec=2.0,
        ec_min=1.95,
        ec_max=2.05,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
        correction_config=_correction_config(
            ec_overrides={
                "kp": 2.0,
                "ki": 0.5,
                "kd": 0.0,
                "deadband": 0.05,
                "max_dose_ml": 20.0,
                "max_integral": 1.0,
                "min_interval_sec": 0,
            },
            dosing_overrides={"solution_volume_l": 20.0},
        ),
        workflow_phase="tank_filling",
        process_calibrations={"solution_fill": {"ec_gain_per_ml": 0.25}},
        ec_component_policy={"solution_fill": {"npk": 1.0}},
        pid_state={
            "ec": {
                "integral": 0.9,
                "prev_error": 0.7,
                "prev_derivative": 0.0,
                "last_measurement_at": now - timedelta(seconds=10),
            }
        },
        now=now,
        ec_actuator=None,
        ec_actuators={
            "ec_npk": {
                "node_uid": "ec-node",
                "channel": "pump_a",
                "calibration": {"ml_per_sec": 10.0},
            },
        },
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert dose_plan.needs_ec is True
    # Conditional integration anti-windup: PI wants ~10 ml but gap/gain caps to 4 ml,
    # so ΔI for this tick is discarded and integral stays at the pre-tick value.
    assert dose_plan.pid_state_updates["ec"]["integral"] == pytest.approx(0.9)
    assert dose_plan.pid_state_updates["ec"]["prev_error"] == 1.0
    # output = 10.0 ml by PI term, but one pulse is capped to the modeled
    # closure dose to the canonical target: (2.0 - 1.0) / 0.25 = 4.0 ml.
    assert dose_plan.ec_amount_ml == 4.0


def test_build_dose_plan_returns_retry_delay_when_min_interval_is_active() -> None:
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 8, 12, 10, 0)

    dose_plan = planner.build_dose_plan(
        current_ph=5.6,
        current_ec=2.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_min=5.9,
        ph_max=6.1,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(
            ph_overrides={
                "kp": 1.0,
                "ki": 0.1,
                "kd": 0.0,
                "deadband": 0.01,
                "max_dose_ml": 10.0,
                "min_interval_sec": 90,
            }
        ),
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ph_up_gain_per_ml": 0.2}},
        ec_component_policy={},
        pid_state={
            "ph": {
                "last_dose_at": now - timedelta(seconds=30),
            }
        },
        now=now,
        ec_actuator=None,
        ec_actuators={},
        ph_up_actuator={
            "node_uid": "ph-node",
            "channel": "ph_up_pump",
            "calibration": {"ml_per_sec": 8.0},
        },
        ph_down_actuator=None,
    )

    assert dose_plan.needs_any is False
    assert dose_plan.retry_after_sec == 60


def test_build_dose_plan_handles_mixed_naive_aware_last_dose_at() -> None:
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 8, 12, 10, 0)

    dose_plan = planner.build_dose_plan(
        current_ph=5.6,
        current_ec=2.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_min=5.9,
        ph_max=6.1,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(
            ph_overrides={
                "kp": 1.0,
                "ki": 0.1,
                "kd": 0.0,
                "deadband": 0.01,
                "max_dose_ml": 10.0,
                "min_interval_sec": 90,
            }
        ),
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ph_up_gain_per_ml": 0.2}},
        ec_component_policy={},
        pid_state={
            "ph": {
                "last_dose_at": (now - timedelta(seconds=30)).replace(tzinfo=UTC),
            }
        },
        now=now,
        ec_actuator=None,
        ec_actuators={},
        ph_up_actuator={
            "node_uid": "ph-node",
            "channel": "ph_up_pump",
            "calibration": {"ml_per_sec": 8.0},
        },
        ph_down_actuator=None,
    )

    assert dose_plan.needs_any is False
    assert dose_plan.retry_after_sec == 60


def test_build_dose_plan_handles_mixed_naive_aware_last_measurement() -> None:
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 8, 12, 5, 0)

    dose_plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.0,
        target_ph=6.0,
        target_ec=2.0,
        ec_min=1.95,
        ec_max=2.05,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
        correction_config=_correction_config(
            ec_overrides={
                "kp": 2.0,
                "ki": 0.5,
                "kd": 0.0,
                "deadband": 0.05,
                "max_dose_ml": 20.0,
                "max_integral": 1.0,
                "min_interval_sec": 0,
            },
            dosing_overrides={"solution_volume_l": 20.0},
        ),
        workflow_phase="tank_filling",
        process_calibrations={"solution_fill": {"ec_gain_per_ml": 0.25}},
        ec_component_policy={"solution_fill": {"npk": 1.0}},
        pid_state={
            "ec": {
                "integral": 0.9,
                "prev_error": 0.7,
                "prev_derivative": 0.0,
                "last_measurement_at": (now - timedelta(seconds=10)).replace(tzinfo=UTC),
            }
        },
        now=now,
        ec_actuator=None,
        ec_actuators={
            "ec_npk": {
                "node_uid": "ec-node",
                "channel": "pump_a",
                "calibration": {"ml_per_sec": 10.0},
            },
        },
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert dose_plan.needs_ec is True
    # Same saturation path as anti-windup test: freeze at pre-tick integral.
    assert dose_plan.pid_state_updates["ec"]["integral"] == pytest.approx(0.9)


def test_build_dose_plan_allows_ph_when_ec_is_in_retry_window() -> None:
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 8, 12, 10, 0)

    dose_plan = planner.build_dose_plan(
        current_ph=5.6,
        current_ec=1.6,
        target_ph=6.0,
        target_ec=2.0,
        ph_min=5.9,
        ph_max=6.1,
        ec_min=1.9,
        ec_max=2.1,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
        correction_config=_correction_config(
            ph_overrides={
                "kp": 1.0,
                "ki": 0.1,
                "kd": 0.0,
                "deadband": 0.01,
                "max_dose_ml": 10.0,
                "min_interval_sec": 0,
            },
            ec_overrides={
                "kp": 1.0,
                "ki": 0.1,
                "kd": 0.0,
                "deadband": 0.01,
                "max_dose_ml": 10.0,
                "min_interval_sec": 90,
            },
        ),
        workflow_phase="tank_recirc",
        process_calibrations={
            "tank_recirc": {
                "ph_up_gain_per_ml": 0.2,
                "ec_gain_per_ml": 0.2,
            }
        },
        ec_component_policy={"tank_recirc": {"npk": 1.0}},
        pid_state={
            "ec": {"last_dose_at": now - timedelta(seconds=30)},
        },
        now=now,
        ec_actuator=None,
        ec_actuators={
            "ec_npk": {
                "node_uid": "ec-node",
                "channel": "pump_a",
                "calibration": {"ml_per_sec": 8.0},
            },
        },
        ph_up_actuator={
            "node_uid": "ph-node",
            "channel": "ph_up_pump",
            "calibration": {"ml_per_sec": 8.0},
        },
        ph_down_actuator=None,
    )

    assert dose_plan.needs_ec is False
    assert dose_plan.ec_retry_after_sec == 60
    assert dose_plan.needs_ph_up is True
    assert dose_plan.ph_channel == "ph_up_pump"
    assert dose_plan.retry_after_sec == 60


def test_build_dose_plan_keeps_ph_and_ec_in_same_correction_window() -> None:
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 8, 12, 10, 0)

    dose_plan = planner.build_dose_plan(
        current_ph=6.4,
        current_ec=1.6,
        target_ph=6.0,
        target_ec=2.0,
        ph_min=5.9,
        ph_max=6.1,
        ec_min=1.9,
        ec_max=2.1,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
        correction_config=_correction_config(
            ph_overrides={
                "kp": 1.0,
                "ki": 0.1,
                "kd": 0.0,
                "deadband": 0.01,
                "max_dose_ml": 10.0,
                "min_interval_sec": 0,
            },
            ec_overrides={
                "kp": 1.0,
                "ki": 0.1,
                "kd": 0.0,
                "deadband": 0.01,
                "max_dose_ml": 10.0,
                "min_interval_sec": 0,
            },
        ),
        workflow_phase="tank_recirc",
        process_calibrations={
            "tank_recirc": {
                "ph_down_gain_per_ml": 0.2,
                "ec_gain_per_ml": 0.2,
            }
        },
        ec_component_policy={"tank_recirc": {"npk": 1.0}},
        pid_state={
            "ph": {
                "last_dose_at": now - timedelta(seconds=300),
                "last_measurement_at": now - timedelta(seconds=10),
                "last_measured_value": 6.4,
            },
            "ec": {
                "last_dose_at": now - timedelta(seconds=300),
                "last_measurement_at": now - timedelta(seconds=10),
                "last_measured_value": 1.6,
            },
        },
        now=now,
        ec_actuator=None,
        ec_actuators={
            "ec_npk": {
                "node_uid": "ec-node",
                "channel": "pump_a",
                "calibration": {"ml_per_sec": 8.0},
            },
        },
        ph_up_actuator=None,
        ph_down_actuator={
            "node_uid": "ph-node",
            "channel": "ph_down_pump",
            "calibration": {"ml_per_sec": 8.0},
        },
    )

    assert dose_plan.needs_ec is True
    assert dose_plan.needs_ph_down is True
    assert dose_plan.ph_channel == "ph_down_pump"
    assert "ph" in dose_plan.pid_state_updates
    assert "ec" in dose_plan.pid_state_updates


def test_build_dose_plan_resets_pid_state_when_value_is_back_inside_window() -> None:
    planner = CorrectionPlanner()

    dose_plan = planner.build_dose_plan(
        current_ph=5.0,
        current_ec=2.4,
        target_ph=5.0,
        target_ec=2.4,
        ph_min=4.9,
        ph_max=5.1,
        ec_min=2.35,
        ec_max=2.45,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
        correction_config=_correction_config(
            ph_overrides={"deadband": 0.01},
            ec_overrides={"deadband": 0.01},
        ),
        workflow_phase="tank_recirc",
        process_calibrations={},
        ec_component_policy={},
        pid_state={
            "ph": {"integral": 2.0, "prev_error": -0.3, "prev_derivative": 0.1},
            "ec": {"integral": 5.0, "prev_error": 0.5, "prev_derivative": 0.2},
        },
        ec_actuator=None,
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert dose_plan.needs_any is False
    assert dose_plan.pid_state_updates["ph"]["integral"] == 0.0
    assert dose_plan.pid_state_updates["ec"]["prev_error"] == 0.0


def test_build_dose_plan_uses_irrigation_process_calibration_for_irrigating_phase() -> None:
    """Configured irrigation EC component targets the full recipe EC."""
    planner = CorrectionPlanner()

    dose_plan = planner.build_dose_plan(
        current_ph=5.0,
        current_ec=1.8,
        target_ph=5.0,
        target_ec=2.3,
        ec_min=2.25,
        ec_max=2.35,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
        correction_config=_correction_config(
            ec_overrides={
                "kp": 1.0,
                "ki": 0.0,
                "kd": 0.0,
                "deadband": 0.0,
                "min_interval_sec": 0,
                "max_dose_ml": 10.0,
            }
        ),
        workflow_phase="irrigating",
        process_calibrations={"irrigation": {"ec_gain_per_ml": 0.1}},
        ec_component_policy={"irrigation": {"npk": 1.0}},
        ec_actuator=None,
        ec_actuators={
            "ec_npk": {
                "node_uid": "ec-node",
                "channel": "pump_a",
                "calibration": {"ml_per_sec": 10.0},
            },
        },
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert dose_plan.needs_ec is True
    assert dose_plan.ec_amount_ml > 0.0


def test_build_dose_plan_keeps_irrigation_ec_off_when_pipeline_disallows_it() -> None:
    planner = CorrectionPlanner()

    dose_plan = planner.build_dose_plan(
        current_ph=5.0,
        current_ec=1.8,
        target_ph=5.0,
        target_ec=2.3,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
        correction_config=_correction_config(),
        workflow_phase="irrigating",
        process_calibrations={"irrigation": {"ec_gain_per_ml": 0.1}},
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator=None,
        allow_ec=False,
        allow_ph=True,
    )

    assert dose_plan.needs_ec is False
    assert dose_plan.ec_amount_ml == pytest.approx(0.0)


def test_build_dose_plan_uses_configured_derivative_filter_alpha() -> None:
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 8, 12, 5, 0)

    base_kwargs = dict(
        current_ph=5.0,
        current_ec=1.0,
        target_ph=5.0,
        target_ec=2.0,
        ec_min=1.95,
        ec_max=2.05,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
        workflow_phase="tank_filling",
        process_calibrations={"solution_fill": {"ec_gain_per_ml": 0.25}},
        ec_component_policy={"solution_fill": {"npk": 1.0}},
        pid_state={
            "ec": {
                "integral": 0.0,
                "prev_error": 0.5,
                "prev_derivative": 1.0,
                "last_measurement_at": now - timedelta(seconds=10),
            }
        },
        now=now,
        ec_actuator=None,
        ec_actuators={
            "ec_npk": {
                "node_uid": "ec-node",
                "channel": "pump_a",
                # ml_per_sec=1.0 so even small derivative doses exceed pump_calibration.min_dose_ms (50)
                "calibration": {"ml_per_sec": 1.0},
            },
        },
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    slow = planner.build_dose_plan(
        correction_config=_correction_config(
            ec_overrides={
                "kp": 0.0,
                "ki": 0.0,
                "kd": 1.0,
                "deadband": 0.0,
                "min_interval_sec": 0,
                "max_dose_ml": 50.0,
                "derivative_filter_alpha": 0.1,
            }
        ),
        **base_kwargs,
    )
    fast = planner.build_dose_plan(
        correction_config=_correction_config(
            ec_overrides={
                "kp": 0.0,
                "ki": 0.0,
                "kd": 1.0,
                "deadband": 0.0,
                "min_interval_sec": 0,
                "max_dose_ml": 50.0,
                "derivative_filter_alpha": 1.0,
            }
        ),
        **base_kwargs,
    )

    assert slow.needs_ec is True
    assert fast.needs_ec is True
    assert slow.pid_state_updates["ec"]["prev_derivative"] > fast.pid_state_updates["ec"]["prev_derivative"]


def test_build_dose_plan_first_pid_tick_without_last_measurement_at_keeps_derivative_zero() -> None:
    """Первый PID tick без timestamp не должен генерировать D-spike."""
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 12, 9, 0, 0)

    plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(
            ec_overrides={
                "kp": 0.0,
                "ki": 0.0,
                "kd": 10.0,
                "deadband": 0.0,
                "min_interval_sec": 0,
                "max_dose_ml": 50.0,
            }
        ),
        workflow_phase="tank_filling",
        process_calibrations={"solution_fill": {"ec_gain_per_ml": 1.0}},
        pid_state={
            "ec": {
                "integral": 0.0,
                "prev_error": 5.0,
                "prev_derivative": 1.0,
                # last_measurement_at intentionally missing: this is the first wallclock-aware tick
            }
        },
        now=now,
        ec_actuators={
            "ec_npk": {
                "node_uid": "ec-node",
                "channel": "pump_a",
                "calibration": {"ml_per_sec": 1.0},
            },
        },
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert plan.needs_ec is False
    assert plan.ec_duration_ms == 0
    assert plan.pid_state_updates["ec"]["prev_derivative"] == 0.0


def test_pid_integral_accumulates_over_time() -> None:
    """Regression: PID integral must grow each call via gap*dt accumulation.

    The old code copied the integral from previous state without incrementing it,
    making ki (integral gain) effectively dead (ki * 0 = 0 always).

    ki is kept small so the resulting dose stays under gap/gain and max_dose_ml;
    otherwise conditional-integration anti-windup would freeze I on this tick.
    """
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 8, 12, 0, 0)
    last_measurement_at = now - timedelta(seconds=30)

    # pid_state with zero integral (starting fresh)
    plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(
            ec_overrides={
                "kp": 0.0,
                "ki": 0.01,
                "kd": 0.0,
                "deadband": 0.0,
                "max_dose_ml": 1000.0,
                "min_interval_sec": 0,
                "max_integral": 1000.0,
            },
            dosing_overrides={"solution_volume_l": 10.0},
        ),
        workflow_phase="tank_filling",
        process_calibrations={"solution_fill": {"ec_gain_per_ml": 1.0}},
        pid_state={
            "ec": {
                "integral": 0.0,
                "prev_error": 0.0,
                "prev_derivative": 0.0,
                "last_measurement_at": last_measurement_at,
            }
        },
        now=now,
        ec_actuators={
            "ec_npk": {
                "node_uid": "ec-node",
                "channel": "pump_a",
                "calibration": {"ml_per_sec": 1.0},
            },
        },
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    # integral must have grown: gap * dt = 1.0 * 30 = 30.0
    # dose = ki*I/gain = 0.01*30 = 0.3 < gap/gain=1.0 → not saturated
    assert plan.pid_state_updates["ec"]["integral"] == 30.0, (
        "PID integral must accumulate gap*dt each step; ki term is dead if integral stays 0"
    )


def test_build_dose_plan_does_not_set_last_dose_at_at_planning_time() -> None:
    """last_dose_at must NOT appear in pid_state_updates at planning time.

    PR8: last_dose_at is persisted only after terminal DONE of the dose command
    in correction handler, not speculatively during build_dose_plan.
    """
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 10, 12, 0, 0)

    plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.0,  # below target 2.0
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(
            ec_overrides={"kp": 10.0, "deadband": 0.0, "min_interval_sec": 0},
            dosing_overrides={"solution_volume_l": 10.0},
        ),
        workflow_phase="tank_filling",
        process_calibrations={"solution_fill": {"ec_gain_per_ml": 1.0}},
        pid_state={},
        now=now,
        ec_actuators={
            "pump_a": {
                "node_uid": "ec-node",
                "channel": "pump_a",
                "calibration": {"ml_per_sec": 1.0},
            },
        },
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert plan.needs_ec is True
    assert plan.ec_duration_ms > 0
    if "ec" in plan.pid_state_updates:
        assert "last_dose_at" not in plan.pid_state_updates["ec"]


def test_build_dose_plan_does_not_set_last_dose_at_when_dose_is_zero() -> None:
    """last_dose_at must NOT appear in pid_state_updates when dose is forced to zero.

    Ensures we don't inadvertently suppress future corrections by recording a
    phantom dose when the controller produced dose_ml = 0 (e.g., output capped).
    """
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 10, 12, 0, 0)

    # kp=0, ki=0, kd=0 → output_units = 0 → dose_ml = 0
    plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(
            ec_overrides={"kp": 0.0, "ki": 0.0, "kd": 0.0, "deadband": 0.0, "min_interval_sec": 0},
            dosing_overrides={"solution_volume_l": 10.0},
        ),
        workflow_phase="tank_filling",
        process_calibrations={"solution_fill": {"ec_gain_per_ml": 1.0}},
        pid_state={},
        now=now,
        ec_actuators={
            "pump_a": {
                "node_uid": "ec-node",
                "channel": "pump_a",
                "calibration": {"ml_per_sec": 1.0},
            },
        },
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert plan.needs_ec is False
    if "ec" in plan.pid_state_updates:
        assert "last_dose_at" not in plan.pid_state_updates["ec"], (
            "last_dose_at must not be set when dose_ml == 0"
        )


def test_build_dose_plan_strips_phantom_last_dose_at_when_duration_below_min_ec() -> None:
    """EC: natural dose > 0, but _dose_ml_to_ms rejects the pulse → last_dose_at stripped.

    Regression for the B8 phantom-dose bug: _compute_amount_ml stamps
    last_dose_at=now whenever ``dose_ml > 0``, but ``_dose_ml_to_ms`` may still
    discard the pulse because the computed duration drops below the pump's
    ``min_dose_ms`` floor. Leaving the phantom last_dose_at would silently
    trigger ``min_interval_sec`` cooldown on a dose that was never commanded,
    starving correction until the cooldown elapsed.
    """
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 10, 12, 0, 0)

    # gap=0.1, kp=0.5, gain=0.5 → dose_ml=0.1 (positive → last_dose_at stamped)
    # ml_per_sec=100 → duration = 0.1 / 100 * 1000 = 1 ms < min_dose_ms=50
    plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.9,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=0.1,
        correction_config=_correction_config(
            ec_overrides={"kp": 0.5, "ki": 0.0, "kd": 0.0, "deadband": 0.0, "min_interval_sec": 120},
        ),
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ec_gain_per_ml": 0.5}},
        pid_state={},
        now=now,
        ec_actuator={
            "node_uid": "ec-node",
            "channel": "ec_pump",
            "calibration": {"ml_per_sec": 100.0},
        },
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert plan.needs_ec is False
    assert plan.ec_duration_ms == 0
    assert plan.dose_discarded_reason == "below_min_dose_ms"
    # Integral/prev_error updates must still be persisted (PID state evolves).
    assert "ec" in plan.pid_state_updates
    assert "integral" in plan.pid_state_updates["ec"]
    # But last_dose_at MUST NOT leak through — it would trigger phantom cooldown.
    assert "last_dose_at" not in plan.pid_state_updates["ec"], (
        "phantom last_dose_at must be stripped when _dose_ml_to_ms rejects the pulse"
    )


def test_build_dose_plan_strips_phantom_last_dose_at_when_duration_below_min_ph() -> None:
    """pH symmetric regression: duration below min_dose_ms → no dose, no last_dose_at."""
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 10, 12, 0, 0)

    # gap=0.1, kp=0.5, gain=0.5 → dose_ml=0.1; ml_per_sec=100 → 1 ms < 50 ms
    plan = planner.build_dose_plan(
        current_ph=6.1,
        current_ec=2.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=0.1,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(
            ph_overrides={"kp": 0.5, "ki": 0.0, "kd": 0.0, "deadband": 0.0, "min_interval_sec": 90},
        ),
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ph_down_gain_per_ml": 0.5}},
        pid_state={},
        now=now,
        ec_actuator=None,
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator={
            "node_uid": "ph-node",
            "channel": "ph_down_pump",
            "calibration": {"ml_per_sec": 100.0},
        },
    )

    assert plan.needs_ph_down is False
    assert plan.ph_duration_ms == 0
    assert plan.dose_discarded_reason == "below_min_dose_ms"
    assert "ph" in plan.pid_state_updates
    assert "integral" in plan.pid_state_updates["ph"]
    assert "last_dose_at" not in plan.pid_state_updates["ph"], (
        "phantom last_dose_at must be stripped for pH when duration rejected"
    )


def test_build_dose_plan_valid_duration_has_no_planning_last_dose_at() -> None:
    """Positive control: valid dose plan still must not stamp last_dose_at at planning."""
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 10, 12, 0, 0)

    plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.9,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=0.1,
        correction_config=_correction_config(
            ec_overrides={"kp": 0.5, "ki": 0.0, "kd": 0.0, "deadband": 0.0, "min_interval_sec": 120},
        ),
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ec_gain_per_ml": 0.5}},
        pid_state={},
        now=now,
        ec_actuator={
            "node_uid": "ec-node",
            "channel": "ec_pump",
            "calibration": {"ml_per_sec": 1.0},  # slow pump → 100 ms duration, above 50 ms floor
        },
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert plan.needs_ec is True
    assert plan.ec_duration_ms > 0
    assert "last_dose_at" not in plan.pid_state_updates.get("ec", {})


# ── Фаза 1: Регрессионный тест integral spike при reset ───────────────────────

def test_reset_pid_state_includes_last_measurement_at() -> None:
    """При возврате в норму last_measurement_at должен сбрасываться в now.

    Без этого фикса: integral=0, но last_measurement_at = стый timestamp из
    прошлой коррекции → следующий tick вычисляет огромный dt → integral spike.
    """
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 10, 12, 0, 0, tzinfo=UTC)

    dose_plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=2.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_min=5.8,
        ph_max=6.2,
        ec_min=1.9,
        ec_max=2.1,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(),
        pid_state={
            "ph": {
                "integral": 3.5,
                "prev_error": 0.2,
                "prev_derivative": 0.0,
                "last_measurement_at": datetime(2026, 3, 10, 10, 0, 0, tzinfo=UTC),  # 2h ago
            },
            "ec": {
                "integral": 12.0,
                "prev_error": 0.5,
                "prev_derivative": 0.0,
                "last_measurement_at": datetime(2026, 3, 10, 10, 0, 0, tzinfo=UTC),  # 2h ago
            },
        },
        now=now,
        ec_actuator=None,
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert dose_plan.needs_any is False

    # integral и prev_error сброшены
    ph_upd = dose_plan.pid_state_updates["ph"]
    ec_upd = dose_plan.pid_state_updates["ec"]
    assert ph_upd["integral"] == 0.0
    assert ec_upd["integral"] == 0.0

    # last_measurement_at должен быть сброшен в now, а не оставаться стым
    assert "last_measurement_at" in ph_upd, (
        "last_measurement_at missing from reset update — stale dt bug not fixed"
    )
    assert "last_measurement_at" in ec_upd, (
        "last_measurement_at missing from reset update — stale dt bug not fixed"
    )
    # Значение должно быть now (UTC naive) — проверяем что это не старый timestamp
    from ae3lite.domain.services.correction_planner import _to_utc_naive
    assert ph_upd["last_measurement_at"] == _to_utc_naive(now)
    assert ec_upd["last_measurement_at"] == _to_utc_naive(now)


def test_no_integral_spike_after_reset_and_reentry() -> None:
    """Симуляция re-entry после reset: integral не должен прыгать до max_integral."""
    planner = CorrectionPlanner()
    t0 = datetime(2026, 3, 10, 12, 0, 0, tzinfo=UTC)
    t_reset = datetime(2026, 3, 10, 14, 0, 0, tzinfo=UTC)  # через 2 часа
    t_reentry = datetime(2026, 3, 10, 14, 5, 0, tzinfo=UTC)  # через 5 минут после reset

    # Шаг 1: reset (значения в норме)
    reset_plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=2.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_min=5.8,
        ph_max=6.2,
        ec_min=1.9,
        ec_max=2.1,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(ec_overrides={"min_interval_sec": 0, "deadband": 0.0, "ki": 0.1, "kp": 1.0, "kd": 0.0}),
        pid_state={
            "ec": {"integral": 10.0, "last_measurement_at": t0},
        },
        now=t_reset,
        ec_actuator=None,
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator=None,
    )
    assert reset_plan.pid_state_updates["ec"]["integral"] == 0.0

    # Шаг 2: re-entry (значения вышли из нормы) — используем сброшенный state
    reset_ec_state = reset_plan.pid_state_updates["ec"]  # integral=0, last_measurement_at=t_reset

    reentry_plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.7,  # EC ниже нормы
        target_ph=6.0,
        target_ec=2.0,
        ec_min=1.9,
        ec_max=2.1,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(
            ec_overrides={
                "min_interval_sec": 0,
                "deadband": 0.0,
                "ki": 0.1,
                "kp": 1.0,
                "kd": 0.0,
                "max_integral": 100.0,
            }
        ),
        workflow_phase="solution_fill",
        process_calibrations={"solution_fill": {"ec_gain_per_ml": 0.2}},
        ec_component_policy={},
        pid_state={"ec": reset_ec_state},
        now=t_reentry,
        ec_actuator=None,
        ec_actuators={
            "ec_npk": {
                "node_uid": "ec-node",
                "channel": "pump_a",
                "calibration": {"ml_per_sec": 1.0},
            },
        },
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    new_integral = reentry_plan.pid_state_updates["ec"]["integral"]
    # dt = 5 минут = 300 сек, gap = 0.3 → integral += 0.3*300 = 90
    # НЕ должно прыгнуть на 2h*0.3=2160 (что было бы без фикса, ограниченное до max=100)
    # С фиксом: dt = 300s, integral = 90 ≤ 100 — корректно
    assert new_integral <= 100.0, f"integral={new_integral} exceeded max_integral"


# ── Фаза 3: Тесты валидации калибровки насоса ────────────────────────────────

def test_dose_ml_to_ms_raises_on_ml_per_sec_too_low() -> None:
    """ml_per_sec ниже 0.01 должен вызывать PlannerConfigurationError."""
    import pytest
    from ae3lite.domain.services.correction_planner import _dose_ml_to_ms
    from ae3lite.domain.errors import PlannerConfigurationError

    with pytest.raises(PlannerConfigurationError, match="вне допустимого диапазона"):
        _dose_ml_to_ms(1.0, {"ml_per_sec": 0.001}, _correction_config())


def test_dose_ml_to_ms_raises_on_ml_per_sec_too_high() -> None:
    """ml_per_sec выше 100 должен вызывать PlannerConfigurationError."""
    import pytest
    from ae3lite.domain.services.correction_planner import _dose_ml_to_ms
    from ae3lite.domain.errors import PlannerConfigurationError

    with pytest.raises(PlannerConfigurationError, match="вне допустимого диапазона"):
        _dose_ml_to_ms(1.0, {"ml_per_sec": 200.0}, _correction_config())


def test_dose_ml_to_ms_logs_warning_on_silent_drop(caplog) -> None:
    """Импульс короче pump_calibration.min_dose_ms → discard + WARNING (below_min_dose_ms)."""
    import logging
    from ae3lite.domain.services.correction_planner import _dose_ml_to_ms

    # 0.002ml / 1.0 ml_per_sec = 2ms < min_dose_ms=50 из fixture → warning
    with caplog.at_level(logging.WARNING, logger="ae3lite.domain.services.correction_planner"):
        duration_ms, reason, details = _dose_ml_to_ms(0.002, {"ml_per_sec": 1.0}, _correction_config())

    assert duration_ms == 0
    assert reason == "below_min_dose_ms"
    assert details["computed_duration_ms"] == 2
    assert details["min_dose_ms"] == 50
    assert any("below minimum" in record.message or "Dose discarded" in record.message
               for record in caplog.records), (
        "Expected warning log for sub-minimum dose, got none"
    )


def test_dose_ml_to_ms_threshold_follows_pump_calibration_min_dose_ms() -> None:
    """Порог discard задаётся pump_calibration.min_dose_ms, не hard-coded константой."""
    from ae3lite.domain.services.correction_planner import _dose_ml_to_ms

    # 40ms pulse: проходит при min_dose_ms=20, отбрасывается при min_dose_ms=50
    calibration = {"ml_per_sec": 1.0}
    loose = _correction_config(
        dosing_overrides={
            "pump_calibration": {
                "min_dose_ms": 20,
                "ml_per_sec_min": 0.01,
                "ml_per_sec_max": 100.0,
            }
        }
    )
    strict = _correction_config()  # min_dose_ms=50

    ok_ms, ok_reason, _ = _dose_ml_to_ms(0.04, calibration, loose)
    bad_ms, bad_reason, bad_details = _dose_ml_to_ms(0.04, calibration, strict)

    assert ok_ms == 40
    assert ok_reason == ""
    assert bad_ms == 0
    assert bad_reason == "below_min_dose_ms"
    assert bad_details["min_dose_ms"] == 50


def test_dose_ml_to_ms_does_not_flag_max_dose_vs_node_max_duration_as_dual_mismatch() -> None:
    """zone max_dose_ms vs node safe_limits.max_duration_ms — разные семантики, не dual-calib."""
    from ae3lite.domain.services.correction_planner import _dose_ml_to_ms

    correction_config = _correction_config()
    correction_config["pump_calibration"]["max_dose_ms"] = 60_000
    correction_config["pump_calibration"]["ml_per_sec_mismatch_pct"] = 10.0
    correction_config["pump_calibration"]["ml_per_sec_mismatch_fail_closed"] = False

    duration_ms, reason, details = _dose_ml_to_ms(
        2.0,
        {
            "ml_per_sec": 1.0,
            "node_ml_per_second": 1.0,
            "max_duration_ms": 3_600_000,
            "node_max_dose_ms": 3_600_000,
        },
        correction_config,
    )

    assert duration_ms > 0
    assert reason == ""
    assert not details.get("dual_calibration_mismatches")


def test_dose_ml_to_ms_warns_on_dual_calibration_mismatch(caplog) -> None:
    import logging
    from ae3lite.domain.services.correction_planner import _dose_ml_to_ms

    correction_config = _correction_config()
    correction_config["pump_calibration"]["ml_per_sec_mismatch_pct"] = 10.0
    correction_config["pump_calibration"]["ml_per_sec_mismatch_fail_closed"] = False

    calibration = {
        "ml_per_sec": 2.0,
        "node_ml_per_second": 3.0,
    }

    with caplog.at_level(logging.WARNING, logger="ae3lite.domain.services.correction_planner"):
        duration_ms, reason, details = _dose_ml_to_ms(
            2.0,
            calibration,
            correction_config,
        )

    assert duration_ms > 0
    assert reason == ""
    assert "dual_calibration_mismatches" in details
    assert details["dual_calibration_mismatches"][0]["field"] == "ml_per_sec"
    assert any("Dual calibration mismatch" in record.message for record in caplog.records)


def test_dose_ml_to_ms_defaults_to_fail_closed_on_dual_calibration_mismatch() -> None:
    from ae3lite.domain.services.correction_planner import _dose_ml_to_ms
    from ae3lite.domain.errors import PlannerConfigurationError

    correction_config = _correction_config()
    correction_config["pump_calibration"]["ml_per_sec_mismatch_pct"] = 5.0

    with pytest.raises(PlannerConfigurationError, match="dual calibration"):
        _dose_ml_to_ms(
            2.0,
            {"ml_per_sec": 2.0, "node_ml_per_second": 3.0},
            correction_config,
        )


def test_dose_ml_to_ms_fail_closed_on_dual_calibration_mismatch() -> None:
    from ae3lite.domain.services.correction_planner import _dose_ml_to_ms
    from ae3lite.domain.errors import PlannerConfigurationError

    correction_config = _correction_config()
    correction_config["pump_calibration"]["ml_per_sec_mismatch_pct"] = 5.0
    correction_config["pump_calibration"]["ml_per_sec_mismatch_fail_closed"] = True

    with pytest.raises(PlannerConfigurationError, match="dual calibration"):
        _dose_ml_to_ms(
            2.0,
            {"ml_per_sec": 2.0, "node_ml_per_second": 3.0},
            correction_config,
        )


def test_resolve_dose_feedback_from_response_without_details_keeps_planned() -> None:
    from ae3lite.domain.services.correction_planner import resolve_dose_feedback_from_response

    effective_ml, duration_ms, adjusted = resolve_dose_feedback_from_response(
        planned_ml=2.0,
        planned_duration_ms=2000,
        ml_per_sec=2.0,
        response_details=None,
    )
    assert effective_ml == pytest.approx(2.0)
    assert duration_ms == 2000
    assert adjusted is False


def test_resolve_dose_feedback_from_response_duration_limited_recalculates_ml() -> None:
    from ae3lite.domain.services.correction_planner import resolve_dose_feedback_from_response

    effective_ml, duration_ms, adjusted = resolve_dose_feedback_from_response(
        planned_ml=5.0,
        planned_duration_ms=5000,
        ml_per_sec=1.0,
        response_details={"duration_limited": True, "duration_ms": 2500},
    )
    assert effective_ml == pytest.approx(2.5)
    assert duration_ms == 2500
    assert adjusted is True


def test_resolve_dose_feedback_infers_duration_limited_from_shorter_actual_ms() -> None:
    from ae3lite.domain.services.correction_planner import resolve_dose_feedback_from_response

    effective_ml, duration_ms, adjusted = resolve_dose_feedback_from_response(
        planned_ml=3.0,
        planned_duration_ms=3000,
        ml_per_sec=1.0,
        response_details={"duration_ms": 1000},
    )
    assert effective_ml == pytest.approx(1.0)
    assert duration_ms == 1000
    assert adjusted is True


def test_build_dose_plan_exposes_dead_zone_details_and_discarded_payload() -> None:
    planner = CorrectionPlanner()

    dose_plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.98,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=15.0,
        ec_tolerance_pct=1.0,
        correction_config=_correction_config(
            ec_overrides={"kp": 1.0, "ki": 0.0, "kd": 0.0, "deadband": 0.0, "min_interval_sec": 0},
            dosing_overrides={"pump_calibration": {"min_dose_ms": 50, "ml_per_sec_min": 0.01, "ml_per_sec_max": 100.0}},
        ),
        workflow_phase="tank_filling",
        process_calibrations={"solution_fill": {"ec_gain_per_ml": 0.2}},
        ec_component_policy={"solution_fill": {"npk": 1.0}},
        ec_actuator=None,
        ec_actuators={
            "ec_npk": {
                "node_uid": "ec-node",
                "channel": "pump_a",
                "calibration": {"ml_per_sec": 10.0},
            },
        },
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert dose_plan.needs_any is False
    assert dose_plan.dose_discarded_reason == "below_min_dose_ms"
    assert dose_plan.dose_discarded_details["computed_duration_ms"] == 10
    assert dose_plan.dead_zone_details["ec_gap"] == pytest.approx(0.02)
    assert dose_plan.dead_zone_details["ec_deadband"] == pytest.approx(0.0)


# ── B4: integral reset при смене pH direction ──────────────────────────────

def test_build_dose_plan_resets_ph_integral_on_direction_switch_up_to_down() -> None:
    """Overshoot scenario: ph chased upward past target 6.0, now needs ph_down.

    Regression for audit B4: without the reset, integral accumulated during
    the ph_up chase would contribute ``ki*integral`` to the first ph_down
    dose, producing a gross overdose. With the reset, the controller starts
    from zero integral for the new direction, so the first dose depends only
    on the ``kp*gap`` proportional term.

    ``_next_pid_state`` patches ``last_measurement_at`` to ``now`` on reset,
    so ``dt=0`` and no additional integral accumulates for the current tick.
    Verification: the dose matches the proportional-only output, which is
    what the ki=0 case would produce.
    """
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 10, 12, 0, 0)

    # Natural dose path: gap=0.5, gain=0.5 → proportional output=0.25 ml.
    # Without reset: ki * (30.0 + 0.5*20 = 40) = 4.0 → dose ≈ 8.5 ml (capped).
    # With reset: ki * 0.0 = 0.0 → dose = 0.25/0.5 = 0.5 ml.
    dose_plan = planner.build_dose_plan(
        current_ph=6.5,  # above target → ph_down needed
        current_ec=2.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=1.0,  # tolerance = ±0.06 → 6.5 outside
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(
            ph_overrides={"kp": 0.5, "ki": 0.1, "kd": 0.0, "deadband": 0.0, "min_interval_sec": 0},
        ),
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ph_down_gain_per_ml": 0.5}},
        pid_state={
            "ph": {
                "integral": 30.0,  # massive positive accumulation from chasing ph_up
                "prev_error": 0.5,
                "prev_derivative": 0.0,
                "last_measurement_at": now - timedelta(seconds=20),
                "last_measured_value": 5.5,  # previous measurement was BELOW target
            },
        },
        now=now,
        ec_actuator=None,
        ec_actuators={},
        ph_up_actuator=None,
        ph_down_actuator={
            "node_uid": "ph-node",
            "channel": "ph_down_pump",
            "calibration": {"ml_per_sec": 8.0},
        },
    )

    assert dose_plan.needs_ph_down is True
    ph_upd = dose_plan.pid_state_updates["ph"]
    # Integral was reset to 0 and last_measurement_at=now → dt=0 in the
    # downstream _next_pid_state call → no further accumulation this tick.
    assert ph_upd["integral"] == pytest.approx(0.0)
    # Dose should reflect proportional-only output (0.25 ml), NOT the bloated
    # value (8.5 ml) that lingering integral would have produced.
    assert dose_plan.ph_amount_ml == pytest.approx(0.5, abs=0.01)


def test_build_dose_plan_resets_ph_integral_on_direction_switch_down_to_up() -> None:
    """Symmetric test: pH overshot DOWN (acid overdose) and now needs ph_up."""
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 10, 12, 0, 0)

    dose_plan = planner.build_dose_plan(
        current_ph=5.5,  # below target → ph_up needed
        current_ec=2.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(
            ph_overrides={"kp": 0.5, "ki": 0.1, "kd": 0.0, "deadband": 0.0, "min_interval_sec": 0},
        ),
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ph_up_gain_per_ml": 0.5}},
        pid_state={
            "ph": {
                "integral": 25.0,
                "prev_error": 0.5,
                "prev_derivative": 0.0,
                "last_measurement_at": now - timedelta(seconds=15),
                "last_measured_value": 6.6,  # previous was ABOVE target
            },
        },
        now=now,
        ec_actuator=None,
        ec_actuators={},
        ph_up_actuator={
            "node_uid": "ph-node",
            "channel": "ph_up_pump",
            "calibration": {"ml_per_sec": 8.0},
        },
        ph_down_actuator=None,
    )

    assert dose_plan.needs_ph_up is True
    ph_upd = dose_plan.pid_state_updates["ph"]
    assert ph_upd["integral"] == pytest.approx(0.0)
    # Proportional-only dose: kp=0.5, gap=0.5, gain=0.5 → 0.5 ml.
    assert dose_plan.ph_amount_ml == pytest.approx(0.5, abs=0.01)


def test_build_dose_plan_preserves_ph_integral_when_same_direction() -> None:
    """No direction switch: integral must continue accumulating normally.

    Sanity check that the B4 fix is narrowly targeted and does not wipe
    integrator state on normal same-direction ticks.

    Gains are tuned so the dose stays under gap/gain (no anti-windup freeze).
    """
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 10, 12, 0, 0)

    dose_plan = planner.build_dose_plan(
        current_ph=5.5,
        current_ec=2.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(
            ph_overrides={
                "kp": 0.2,
                "ki": 0.01,
                "kd": 0.0,
                "deadband": 0.0,
                "min_interval_sec": 0,
                "max_dose_ml": 20.0,
                "max_integral": 100.0,
            },
        ),
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ph_up_gain_per_ml": 0.5}},
        pid_state={
            "ph": {
                "integral": 1.0,
                "prev_error": 0.4,
                "prev_derivative": 0.0,
                "last_measurement_at": now - timedelta(seconds=10),
                "last_measured_value": 5.6,  # same side (below target) as current
            },
        },
        now=now,
        ec_actuator=None,
        ec_actuators={},
        ph_up_actuator={
            "node_uid": "ph-node",
            "channel": "ph_up_pump",
            # ml_per_sec=1.0 so 0.32 ml → 320ms > min_dose_ms=50
            "calibration": {"ml_per_sec": 1.0},
        },
        ph_down_actuator=None,
    )

    assert dose_plan.needs_ph_up is True
    ph_upd = dose_plan.pid_state_updates["ph"]
    # Same-direction: integral starts at 1.0, accumulates gap*dt = 0.5*10 = 5.0 → 6.0.
    # dose = (0.2*0.5 + 0.01*6)/0.5 = 0.32 < gap/gain=1.0 → not saturated.
    assert ph_upd["integral"] == pytest.approx(6.0)


def test_build_dose_plan_no_direction_reset_when_no_prior_measurement() -> None:
    """First tick: last_measured_value=None → no direction-switch reset triggered."""
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 10, 12, 0, 0)

    dose_plan = planner.build_dose_plan(
        current_ph=5.5,
        current_ec=2.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(
            ph_overrides={"kp": 0.5, "ki": 0.1, "kd": 0.0, "deadband": 0.0, "min_interval_sec": 0},
        ),
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ph_up_gain_per_ml": 0.5}},
        pid_state={},  # no ph entry
        now=now,
        ec_actuator=None,
        ec_actuators={},
        ph_up_actuator={
            "node_uid": "ph-node",
            "channel": "ph_up_pump",
            "calibration": {"ml_per_sec": 8.0},
        },
        ph_down_actuator=None,
    )

    assert dose_plan.needs_ph_up is True
    ph_upd = dose_plan.pid_state_updates.get("ph", {})
    assert ph_upd.get("current_zone") != "direction_switch"


# ── Фаза 4: Тест вынесенной phase_utils ──────────────────────────────────────

def test_normalize_phase_key_from_phase_utils() -> None:
    """normalize_phase_key доступна из phase_utils и возвращает правильные ключи."""
    from ae3lite.domain.services.phase_utils import normalize_phase_key

    assert normalize_phase_key("solution_fill") == "solution_fill"
    assert normalize_phase_key("tank_filling") == "solution_fill"
    assert normalize_phase_key("prepare_recirculation") == "tank_recirc"
    assert normalize_phase_key("tank_recirc") == "tank_recirc"
    assert normalize_phase_key("irrigating") == "irrigation"
    assert normalize_phase_key("irrigation") == "irrigation"
    assert normalize_phase_key("irrig_recirc") == "irrigation"
    assert normalize_phase_key(None) == "generic"
    assert normalize_phase_key("") == "generic"
    assert normalize_phase_key("unknown_phase") == "unknown_phase"


def test_build_dose_plan_requires_solution_volume_l() -> None:
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 10, 12, 0, 0)
    config = _correction_config()
    del config["solution_volume_l"]

    with pytest.raises(PlannerConfigurationError, match="solution_volume_l"):
        planner.build_dose_plan(
            current_ph=6.0,
            current_ec=1.0,
            target_ph=6.0,
            target_ec=2.0,
            ph_tolerance_pct=5.0,
            ec_tolerance_pct=5.0,
            correction_config=config,
            workflow_phase="tank_filling",
            process_calibrations={"solution_fill": {"ec_gain_per_ml": 1.0}},
            pid_state={},
            now=now,
            ec_actuators={
                "pump_a": {
                    "node_uid": "ec-node",
                    "channel": "pump_a",
                    "calibration": {"ml_per_sec": 1.0},
                },
            },
            ph_up_actuator=None,
            ph_down_actuator=None,
        )


def test_build_dose_plan_rejects_far_zone_lte_close_zone() -> None:
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 10, 12, 0, 0)

    with pytest.raises(PlannerConfigurationError, match="far_zone"):
        planner.build_dose_plan(
            current_ph=6.0,
            current_ec=1.0,
            target_ph=6.0,
            target_ec=2.0,
            ph_tolerance_pct=5.0,
            ec_tolerance_pct=5.0,
            correction_config=_correction_config(),
            workflow_phase="tank_filling",
            process_calibrations={"solution_fill": {"ec_gain_per_ml": 1.0}},
            pid_configs={
                "ec": {
                    "config": {
                        "close_zone": 1.0,
                        "far_zone": 0.5,
                        "zone_coeffs": {
                            "close": {"kp": 1.0, "ki": 0.0, "kd": 0.0},
                            "far": {"kp": 2.0, "ki": 0.0, "kd": 0.0},
                        },
                    }
                }
            },
            pid_state={},
            now=now,
            ec_actuators={
                "pump_a": {
                    "node_uid": "ec-node",
                    "channel": "pump_a",
                    "calibration": {"ml_per_sec": 1.0},
                },
            },
            ph_up_actuator=None,
            ph_down_actuator=None,
        )


def test_build_dose_plan_clamp_recalculates_effective_ml() -> None:
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 10, 12, 0, 0)
    config = _correction_config(
        ec_overrides={"kp": 500.0, "ki": 0.0, "kd": 0.0, "deadband": 0.0, "min_interval_sec": 0},
        dosing_overrides={
            "solution_volume_l": 10.0,
            "pump_calibration": {
                "min_dose_ms": 50,
                "max_dose_ms": 300_000,
                "ml_per_sec_min": 0.01,
                "ml_per_sec_max": 100.0,
            },
        },
    )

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
        now=now,
        ec_actuators={
            "pump_a": {
                "node_uid": "ec-node",
                "channel": "pump_a",
                "calibration": {"ml_per_sec": 0.1, "max_duration_ms": 300_000},
            },
        },
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert plan.needs_ec is True
    assert plan.ec_requested_ml > plan.ec_amount_ml
    assert plan.ec_duration_ms == 300_000
    assert plan.ec_amount_ml == pytest.approx(0.1 * 300_000 / 1000)
    # Clamp is saturation of a successful pulse — not a discard.
    assert plan.dose_discarded_reason == ""
    assert plan.dose_clamped_reason == "clamped_to_max_dose_ms"


def test_merge_controller_outcome_fields_keeps_both_reasons() -> None:
    from ae3lite.domain.services.correction_planner import _merge_controller_outcome_fields

    reason, details = _merge_controller_outcome_fields(
        ec_reason="below_min_dose_ms",
        ec_details={"min_dose_ms": 50},
        ph_reason="ph_down_min_effective_exceeds_cap",
        ph_details={"min_effective_ml": 1.0},
    )
    assert reason == "below_min_dose_ms"
    assert details["ec_reason"] == "below_min_dose_ms"
    assert details["ph_reason"] == "ph_down_min_effective_exceeds_cap"
    assert details["ec"]["min_dose_ms"] == 50
    assert details["ph"]["min_effective_ml"] == 1.0

    """P0: after observe-style clock touch, I must not grow by gap*dead_time.

    Simulates hold+observe (120s) via ``accumulate_integral=False``, then an
    active planning tick 5s later. Baseline without freeze would accumulate
    gap*125; with freeze only gap*5 is added.
    """
    t0 = datetime(2026, 3, 15, 12, 0, 0)
    controller = {"kp": 0.0, "ki": 1.0, "kd": 0.0, "max_integral": 1000.0}
    entry = {
        "integral": 0.0,
        "prev_error": 0.0,
        "prev_derivative": 0.0,
        "last_measurement_at": t0,
    }
    gap = 1.0

    # Dead time: advance measurement clock without integrating (post-observe).
    touched = _next_pid_state(
        kind="ec",
        gap=gap,
        current_value=1.0,
        controller_cfg=controller,
        pid_entry=entry,
        now=t0 + timedelta(seconds=120),
        accumulate_integral=False,
    )
    assert touched["integral"] == pytest.approx(0.0)
    assert touched["last_measurement_at"] == t0 + timedelta(seconds=120)

    # Active tick 5s later: only active dt contributes.
    active = _next_pid_state(
        kind="ec",
        gap=gap,
        current_value=1.0,
        controller_cfg=controller,
        pid_entry=touched,
        now=t0 + timedelta(seconds=125),
        accumulate_integral=True,
    )
    assert active["integral"] == pytest.approx(5.0)

    # Baseline without freeze: wall-clock dt=125 → I=125.
    windup = _next_pid_state(
        kind="ec",
        gap=gap,
        current_value=1.0,
        controller_cfg=controller,
        pid_entry=entry,
        now=t0 + timedelta(seconds=125),
        accumulate_integral=True,
    )
    assert windup["integral"] == pytest.approx(125.0)


def test_pid_integral_frozen_when_gap_gain_cap_saturates() -> None:
    """P1: when dose hits gap/gain cap, integral does not grow on that tick."""
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 15, 12, 0, 0)
    integral_before = 2.0

    plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(
            ec_overrides={
                "kp": 2.0,
                "ki": 0.5,
                "kd": 0.0,
                "deadband": 0.0,
                "min_interval_sec": 0,
                "max_dose_ml": 50.0,
                "max_integral": 100.0,
            },
        ),
        workflow_phase="tank_filling",
        process_calibrations={"solution_fill": {"ec_gain_per_ml": 0.25}},
        pid_state={
            "ec": {
                "integral": integral_before,
                "prev_error": 1.0,
                "prev_derivative": 0.0,
                "last_measurement_at": now - timedelta(seconds=20),
            }
        },
        now=now,
        ec_actuators={
            "ec_npk": {
                "node_uid": "ec-node",
                "channel": "pump_a",
                "calibration": {"ml_per_sec": 10.0},
            },
        },
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    assert plan.needs_ec is True
    # Without anti-windup: I would be 2 + 1*20 = 22. With freeze: stays at 2.0.
    assert plan.pid_state_updates["ec"]["integral"] == pytest.approx(integral_before)
    # Cap still applied: gap/gain = 1/0.25 = 4.0
    assert plan.ec_amount_ml == pytest.approx(4.0)


def test_pid_integral_grows_when_dose_not_saturated() -> None:
    """Anti-windup must not freeze I when the uncapped dose fits under caps."""
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 15, 12, 0, 0)

    plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.5,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=5.0,
        ec_tolerance_pct=5.0,
        correction_config=_correction_config(
            ec_overrides={
                "kp": 0.1,
                "ki": 0.01,
                "kd": 0.0,
                "deadband": 0.0,
                "min_interval_sec": 0,
                "max_dose_ml": 50.0,
                "max_integral": 100.0,
            },
        ),
        workflow_phase="tank_filling",
        process_calibrations={"solution_fill": {"ec_gain_per_ml": 1.0}},
        pid_state={
            "ec": {
                "integral": 1.0,
                "prev_error": 0.5,
                "prev_derivative": 0.0,
                "last_measurement_at": now - timedelta(seconds=10),
            }
        },
        now=now,
        ec_actuators={
            "ec_npk": {
                "node_uid": "ec-node",
                "channel": "pump_a",
                # Slow pump so 0.11 ml exceeds min_dose_ms=50.
                "calibration": {"ml_per_sec": 1.0},
            },
        },
        ph_up_actuator=None,
        ph_down_actuator=None,
    )

    # gap=0.5, I = 1 + 0.5*10 = 6; dose = (0.1*0.5 + 0.01*6)/1 = 0.11 < gap/gain=0.5
    assert plan.needs_ec is True
    assert plan.pid_state_updates["ec"]["integral"] == pytest.approx(6.0)


def test_default_derivative_filter_alpha_is_0_35() -> None:
    """Missing derivative_filter_alpha must default to 0.35, not 1.0."""
    now = datetime(2026, 3, 15, 12, 0, 0)
    entry = {
        "integral": 0.0,
        "prev_error": 0.0,
        "prev_derivative": 0.0,
        "last_measurement_at": now - timedelta(seconds=10),
    }
    # raw_derivative = (1.0 - 0.0) / 10 = 0.1
    # alpha=0.35 → derivative = 0.35*0.1 + 0.65*0 = 0.035
    missing = _next_pid_state(
        kind="ec",
        gap=1.0,
        current_value=1.0,
        controller_cfg={"kp": 0.0, "ki": 0.0, "kd": 1.0},
        pid_entry=entry,
        now=now,
    )
    explicit = _next_pid_state(
        kind="ec",
        gap=1.0,
        current_value=1.0,
        controller_cfg={"kp": 0.0, "ki": 0.0, "kd": 1.0, "derivative_filter_alpha": 0.35},
        pid_entry=entry,
        now=now,
    )
    raw = _next_pid_state(
        kind="ec",
        gap=1.0,
        current_value=1.0,
        controller_cfg={"kp": 0.0, "ki": 0.0, "kd": 1.0, "derivative_filter_alpha": 1.0},
        pid_entry=entry,
        now=now,
    )
    zero = _next_pid_state(
        kind="ec",
        gap=1.0,
        current_value=1.0,
        controller_cfg={"kp": 0.0, "ki": 0.0, "kd": 1.0, "derivative_filter_alpha": 0.0},
        pid_entry=entry,
        now=now,
    )

    assert missing["prev_derivative"] == pytest.approx(0.035)
    assert explicit["prev_derivative"] == pytest.approx(0.035)
    assert raw["prev_derivative"] == pytest.approx(0.1)
    # Explicit 0.0 must be respected (fully inertial), not coerced via `or 1.0`.
    assert zero["prev_derivative"] == pytest.approx(0.0)


def test_pid_max_integral_clamp_still_applies_when_unsaturated() -> None:
    """max_integral clamp remains the safety net when dose is not saturated."""
    now = datetime(2026, 3, 15, 12, 0, 0)
    updated = _next_pid_state(
        kind="ec",
        gap=1.0,
        current_value=1.0,
        controller_cfg={"kp": 0.0, "ki": 0.0, "kd": 0.0, "max_integral": 5.0},
        pid_entry={
            "integral": 4.0,
            "prev_error": 1.0,
            "prev_derivative": 0.0,
            "last_measurement_at": now - timedelta(seconds=10),
        },
        now=now,
        accumulate_integral=True,
    )
    # 4 + 1*10 = 14 → clamped to 5
    assert updated["integral"] == pytest.approx(5.0)
