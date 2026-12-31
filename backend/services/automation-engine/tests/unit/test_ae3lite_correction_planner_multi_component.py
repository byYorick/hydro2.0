from __future__ import annotations

from datetime import datetime, timezone

import pytest

from ae3lite.domain.services.correction_planner import CorrectionPlanner


def _actuator(node_uid: str, channel: str, *, min_effective_ml: float = 0.1) -> dict:
    return {
        "node_uid": node_uid,
        "channel": channel,
        "calibration": {
            "ml_per_sec": 10.0,
            "min_effective_ml": min_effective_ml,
        },
    }


def _base_correction_cfg() -> dict:
    return {
        "dose_ec_channel": "pump_a",
        "dose_ph_up_channel": "pump_base",
        "dose_ph_down_channel": "pump_acid",
        "solution_volume_l": 100.0,
        "max_ec_dose_ml": 50.0,
        "max_ph_dose_ml": 20.0,
        "pump_calibration": {
            "min_dose_ms": 50,
            "ml_per_sec_min": 1.0,
            "ml_per_sec_max": 50.0,
        },
        "controllers": {
            "ec": {"kp": 1.0, "ki": 0.0, "kd": 0.0, "deadband": 0.01},
            "ph": {"kp": 0.0, "ki": 0.0, "kd": 0.0, "deadband": 999.0},
        },
    }


def test_multi_sequential_splits_ec_gap_by_renormalized_ratios_excluding_npk() -> None:
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 31, 12, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)

    correction_cfg = {
        **_base_correction_cfg(),
        "ec_dosing_mode": "multi_sequential",
        "ec_component_ratios": {"npk": 0.6, "calcium": 0.2, "magnesium": 0.12, "micro": 0.08},
        "ec_excluded_components": ("npk",),
        "actuators": {},
    }
    process_calibrations = {
        "tank_recirc": {
            "ec_gain_per_ml": 0.1,
            "ec_component_gains": {
                "calcium": {"ec_gain_per_ml": 0.1},
                "magnesium": {"ec_gain_per_ml": 0.1},
                "micro": {"ec_gain_per_ml": 0.1},
            },
        }
    }
    ec_actuators = {
        "calcium": _actuator("nd-ca", "pump_b"),
        "magnesium": _actuator("nd-mg", "pump_c"),
        "micro": _actuator("nd-mi", "pump_d"),
    }

    for i, (component, pump) in enumerate(ec_actuators.items(), 1):
        pump["calibration"].update(pump_calibration_id=i, node_channel_id=i+10, component=component)

    plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.0,
        target_ph=6.0,
        target_ec=1.4,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
        correction_config=correction_cfg,
        workflow_phase="tank_recirc",
        process_calibrations=process_calibrations,
        ec_component_policy={},
        pid_state={"ec": {"integral": 0.0, "prev_error": 0.0, "prev_derivative": 0.0}},
        pid_configs={},
        now=now,
        ec_actuators=ec_actuators,
    )

    assert plan.needs_ec is True
    assert plan.ec_component == "multi_sequential"
    assert len(plan.ec_dose_sequence) == 3
    assert [step.calibration["pump_calibration_id"] for step in plan.ec_dose_sequence] == [1, 2, 3]
    components = [s.component for s in plan.ec_dose_sequence]
    assert components == ["calcium", "magnesium", "micro"]


def test_single_mode_backward_compatible_has_empty_sequence() -> None:
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 31, 12, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    correction_cfg = {**_base_correction_cfg(), "ec_dosing_mode": "single"}
    ec_actuator = _actuator("nd-ec", "pump_a")
    plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.0,
        target_ph=6.0,
        target_ec=1.4,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
        correction_config=correction_cfg,
        workflow_phase="tank_recirc",
        process_calibrations={"tank_recirc": {"ec_gain_per_ml": 0.1}},
        ec_component_policy={},
        pid_state={"ec": {"integral": 0.0, "prev_error": 0.0, "prev_derivative": 0.0}},
        pid_configs={},
        now=now,
        ec_actuator=ec_actuator,
    )
    assert plan.needs_ec is True
    assert plan.ec_dose_sequence == ()


def test_multi_sequential_reapplies_caps_after_min_effective_bump() -> None:
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 31, 12, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)

    correction_cfg = {
        **_base_correction_cfg(),
        "max_ec_dose_ml": 1.0,
        "ec_dosing_mode": "multi_sequential",
        "ec_component_ratios": {"calcium": 0.2, "magnesium": 0.4, "micro": 0.4},
        "pump_calibration": {
            "min_dose_ms": 10,
            "ml_per_sec_min": 1.0,
            "ml_per_sec_max": 50.0,
        },
    }
    process_calibrations = {
        "tank_recirc": {
            "ec_gain_per_ml": 0.1,
            "ec_component_gains": {
                "calcium": {"ec_gain_per_ml": 0.1},
                "magnesium": {"ec_gain_per_ml": 0.1},
                "micro": {"ec_gain_per_ml": 0.1},
            },
        }
    }
    ec_actuators = {
        "calcium": _actuator("nd-ca", "pump_b", min_effective_ml=0.3),
        "magnesium": _actuator("nd-mg", "pump_c", min_effective_ml=0.1),
        "micro": _actuator("nd-mi", "pump_d", min_effective_ml=0.1),
    }

    plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.0,
        target_ph=6.0,
        target_ec=1.4,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
        correction_config=correction_cfg,
        workflow_phase="tank_recirc",
        process_calibrations=process_calibrations,
        ec_component_policy={},
        pid_state={"ec": {"integral": 0.0, "prev_error": 0.0, "prev_derivative": 0.0}},
        pid_configs={},
        now=now,
        ec_actuators=ec_actuators,
    )

    assert [step.component for step in plan.ec_dose_sequence] == ["magnesium", "micro"]
    assert plan.ec_amount_ml <= 1.0


def test_multi_sequential_irrigating_skips_ec_when_npk_excluded_and_no_safe_components() -> None:
    """Irrigation is pH-only: missing non-NPK actuators must not produce an EC dose."""
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 31, 12, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)

    correction_cfg = {
        **_base_correction_cfg(),
        "max_ec_dose_ml": 1.0,
        "ec_dosing_mode": "multi_sequential",
        "ec_component_ratios": {"npk": 1.0},
        "ec_excluded_components": ("npk",),
    }

    plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.0,
        target_ph=6.0,
        target_ec=1.4,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
        correction_config=correction_cfg,
        workflow_phase="irrigating",
        process_calibrations={"irrigation": {"ec_gain_per_ml": 0.1}},
        ec_component_policy={},
        pid_state={"ec": {"integral": 0.0, "prev_error": 0.0, "prev_derivative": 0.0}},
        pid_configs={},
        now=now,
        ec_actuators={},
        allow_ec=False,
    )

    assert plan.needs_ec is False
    assert plan.ec_dose_sequence == ()


def test_multi_sequential_irrigating_excluded_npk_skips_ec() -> None:
    """Irrigation skips EC entirely; excluded-NPK config must not fail-open to a nutrient pulse."""
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 31, 12, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    correction_cfg = {
        **_base_correction_cfg(),
        "ec_dosing_mode": "multi_sequential",
        "ec_component_ratios": {"npk": 1.0},
        "ec_excluded_components": ("npk",),
        "actuators": {},
    }
    process_calibrations = {"irrigation": {"ec_gain_per_ml": 0.1, "ec_component_gains": {}}}

    plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.0,
        target_ph=6.0,
        target_ec=1.4,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
        correction_config=correction_cfg,
        workflow_phase="irrigating",
        process_calibrations=process_calibrations,
        ec_component_policy={},
        pid_state={"ec": {"integral": 0.0, "prev_error": 0.0, "prev_derivative": 0.0}},
        pid_configs={},
        now=now,
        ec_actuators={},
        allow_ec=False,
    )

    assert plan.needs_ec is False
    assert plan.ec_dose_sequence == ()


def test_multi_sequential_irrigating_skips_ec_even_when_non_npk_pulses_would_be_unsafe() -> None:
    """Irrigation is pH-only: unsafe non-NPK pulses are not planned as EC doses."""
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 31, 12, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)

    correction_cfg = {
        **_base_correction_cfg(),
        "ec_dosing_mode": "multi_sequential",
        "ec_component_ratios": {"npk": 0.6, "calcium": 0.2, "magnesium": 0.12, "micro": 0.08},
        "ec_excluded_components": ("npk",),
        "actuators": {},
        "max_ec_dose_ml": 0.01,
    }
    process_calibrations = {
        "irrigation": {
            "ec_gain_per_ml": 0.1,
            "ec_component_gains": {
                "calcium": {"ec_gain_per_ml": 0.1},
                "magnesium": {"ec_gain_per_ml": 0.1},
                "micro": {"ec_gain_per_ml": 0.1},
            },
        }
    }
    ec_actuators = {
        "calcium": _actuator("nd-ca", "pump_b", min_effective_ml=0.1),
        "magnesium": _actuator("nd-mg", "pump_c", min_effective_ml=0.1),
        "micro": _actuator("nd-mi", "pump_d", min_effective_ml=0.1),
    }

    plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.0,
        target_ph=6.0,
        target_ec=1.4,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
        correction_config=correction_cfg,
        workflow_phase="irrigating",
        process_calibrations=process_calibrations,
        ec_component_policy={},
        pid_state={"ec": {"integral": 0.0, "prev_error": 0.0, "prev_derivative": 0.0}},
        pid_configs={},
        now=now,
        ec_actuators=ec_actuators,
        allow_ec=False,
    )

    assert plan.needs_ec is False
    assert plan.ec_dose_sequence == ()


def test_multi_parallel_allows_aliases_for_same_npk_pump() -> None:
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 31, 12, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)

    correction_cfg = {
        **_base_correction_cfg(),
        "ec_dosing_mode": "multi_parallel",
        "ec_component_ratios": {"npk": 0.6, "calcium": 0.25, "magnesium": 0.15},
        "actuators": {},
    }
    process_calibrations = {
        "tank_recirc": {
            "ec_gain_per_ml": 0.1,
            "ec_component_gains": {
                "npk": {"ec_gain_per_ml": 0.1},
                "calcium": {"ec_gain_per_ml": 0.1},
                "magnesium": {"ec_gain_per_ml": 0.1},
            },
        }
    }
    npk = _actuator("nd-ec-1", "pump_a")
    ec_actuators = {
        "pump_a": npk,
        "pump_a": npk,
        "ec_npk": npk,
        "pump_a": npk,
        "calcium": _actuator("nd-ca", "pump_b"),
        "magnesium": _actuator("nd-mg", "pump_c"),
    }

    plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.0,
        target_ph=6.0,
        target_ec=1.4,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
        correction_config=correction_cfg,
        workflow_phase="tank_recirc",
        process_calibrations=process_calibrations,
        ec_component_policy={},
        pid_state={"ec": {"integral": 0.0, "prev_error": 0.0, "prev_derivative": 0.0}},
        pid_configs={},
        now=now,
        ec_actuators=ec_actuators,
    )

    assert plan.needs_ec is True
    assert plan.ec_component == "multi_parallel"
    assert {step.component for step in plan.ec_dose_sequence} == {"npk", "calcium", "magnesium"}


def test_multi_parallel_dose_steps_sync_ml_and_duration_after_clamp() -> None:
    """D5: each parallel component carries ml+duration from the same _dose_ml_to_ms pass."""
    planner = CorrectionPlanner()
    now = datetime(2026, 3, 31, 12, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)

    max_dose_ms = 2_000
    ml_per_sec = 1.0
    correction_cfg = {
        **_base_correction_cfg(),
        "ec_dosing_mode": "multi_parallel",
        "ec_component_ratios": {"calcium": 0.5, "magnesium": 0.5},
        "pump_calibration": {
            "min_dose_ms": 50,
            "max_dose_ms": max_dose_ms,
            "ml_per_sec_min": 0.1,
            "ml_per_sec_max": 10.0,
        },
        "controllers": {
            "ec": {"kp": 500.0, "ki": 0.0, "kd": 0.0, "deadband": 0.0, "min_interval_sec": 0},
            "ph": {"kp": 0.0, "ki": 0.0, "kd": 0.0, "deadband": 999.0},
        },
        "actuators": {},
    }
    process_calibrations = {
        "tank_recirc": {
            "ec_gain_per_ml": 0.01,
            "ec_component_gains": {
                "calcium": {"ec_gain_per_ml": 0.01},
                "magnesium": {"ec_gain_per_ml": 0.01},
            },
        }
    }
    ec_actuators = {
        "calcium": {
            "node_uid": "nd-ca",
            "channel": "pump_b",
            "calibration": {"ml_per_sec": ml_per_sec, "min_effective_ml": 0.1},
        },
        "magnesium": {
            "node_uid": "nd-mg",
            "channel": "pump_c",
            "calibration": {"ml_per_sec": ml_per_sec, "min_effective_ml": 0.1},
        },
    }

    plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.0,
        target_ph=6.0,
        target_ec=2.0,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
        correction_config=correction_cfg,
        workflow_phase="tank_recirc",
        process_calibrations=process_calibrations,
        ec_component_policy={},
        pid_state={"ec": {"integral": 0.0, "prev_error": 0.0, "prev_derivative": 0.0}},
        pid_configs={},
        now=now,
        ec_actuators=ec_actuators,
    )

    assert plan.needs_ec is True
    assert plan.ec_component == "multi_parallel"
    assert len(plan.ec_dose_sequence) == 2
    for step in plan.ec_dose_sequence:
        assert step.duration_ms == max_dose_ms
        assert step.amount_ml == pytest.approx(ml_per_sec * max_dose_ms / 1000.0)
        assert step.requested_ml is not None
        assert step.requested_ml > step.amount_ml


_DISTINCT_COMPONENT_GAINS = {
    "calcium": {"ec_gain_per_ml": 0.2},
    "magnesium": {"ec_gain_per_ml": 0.5},
    "npk": {"ec_gain_per_ml": 0.25},
    "micro": {"ec_gain_per_ml": 0.4},
}


def _single_component_plan(*, component: str, gains: dict, ec_dosing_mode: str = "multi_sequential"):
    planner = CorrectionPlanner()
    now = datetime(2026, 10, 18, 12, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    correction_cfg = {
        **_base_correction_cfg(),
        "ec_dosing_mode": ec_dosing_mode,
    }
    return planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.0,
        target_ph=6.0,
        target_ec=1.4,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
        correction_config=correction_cfg,
        workflow_phase="tank_recirc",
        process_calibrations={
            "tank_recirc": {
                "ec_gain_per_ml": 0.1,
                "ec_component_gains": gains,
            }
        },
        ec_component_policy={},
        pid_state={"ec": {"integral": 0.0, "prev_error": 0.0, "prev_derivative": 0.0}},
        pid_configs={},
        now=now,
        ec_actuators={component: _actuator(f"nd-{component}", "pump_main")},
        active_component=component,
    )


@pytest.mark.parametrize(
    ("component", "expected_ml"),
    [
        ("calcium", 2.0),
        ("magnesium", 0.8),
        ("npk", 1.6),
        ("micro", 1.0),
    ],
)
def test_single_mode_active_component_uses_component_gain_not_generic(component: str, expected_ml: float) -> None:
    """EC 1.0→1.4, kp=1, без интеграла: доза = gap / component gain, не / 0.1."""
    plan = _single_component_plan(component=component, gains=_DISTINCT_COMPONENT_GAINS)

    assert plan.needs_ec is True
    assert plan.ec_component == component
    assert plan.ec_dosing_mode == "single"
    assert plan.ec_amount_ml == pytest.approx(expected_ml)
    assert plan.ec_amount_ml != pytest.approx(4.0)


def test_single_mode_magnesium_flat_component_gain_is_0_8_ml() -> None:
    plan = _single_component_plan(
        component="magnesium",
        gains={"calcium": 0.2, "magnesium": 0.5, "npk": 0.25, "micro": 0.4},
    )

    assert plan.ec_amount_ml == pytest.approx(0.8)


def test_single_mode_without_component_gain_falls_back_to_generic() -> None:
    plan = _single_component_plan(
        component="magnesium",
        gains={"calcium": {"ec_gain_per_ml": 0.2}},
    )

    assert plan.ec_component == "magnesium"
    assert plan.ec_amount_ml == pytest.approx(4.0)


def test_single_mode_without_active_component_keeps_generic_gain() -> None:
    planner = CorrectionPlanner()
    now = datetime(2026, 10, 18, 12, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    plan = planner.build_dose_plan(
        current_ph=6.0,
        current_ec=1.0,
        target_ph=6.0,
        target_ec=1.4,
        ph_tolerance_pct=1.0,
        ec_tolerance_pct=1.0,
        correction_config={**_base_correction_cfg(), "ec_dosing_mode": "single"},
        workflow_phase="tank_recirc",
        process_calibrations={
            "tank_recirc": {
                "ec_gain_per_ml": 0.1,
                "ec_component_gains": _DISTINCT_COMPONENT_GAINS,
            }
        },
        pid_state={"ec": {"integral": 0.0}},
        now=now,
        ec_actuator=_actuator("nd-ec", "pump_a"),
    )

    assert plan.ec_amount_ml == pytest.approx(4.0)
