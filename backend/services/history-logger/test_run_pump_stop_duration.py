"""duration_ms=0 разрешён только как stop команды run_pump."""

from command_service import _validate_command_params


def test_run_pump_zero_duration_is_stop() -> None:
    _validate_command_params(cmd="run_pump", params={"duration_ms": 0})


def test_dose_zero_duration_still_rejected() -> None:
    try:
        _validate_command_params(cmd="dose", params={"duration_ms": 0, "ml": 1})
    except ValueError as exc:
        assert "must be positive" in str(exc)
        return
    raise AssertionError("dose duration 0 must stay rejected")
