"""One volume estimate per AE3 dose. Never infer execution from an ACK."""
from __future__ import annotations

from math import isfinite
from typing import Any, Mapping

from ae3lite.domain.errors import TaskExecutionError


def positive_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if isfinite(number) and number > 0 else None


def with_dose_rate(
    context: Mapping[str, Any], rate: float, frozen: Any = None,
) -> dict[str, Any]:
    """Only a plan-time reference authorizes a new send. Never adopt a later calibration."""
    if isinstance(frozen, Mapping) and frozen:
        return {
            **context,
            "pump_calibration_id": frozen.get("pump_calibration_id"),
            "node_channel_id": frozen.get("node_channel_id"),
            "calibration_component": frozen.get("calibration_component"),
            "ml_per_sec": frozen.get("ml_per_sec"),
            **({"node_ml_per_second": frozen["node_ml_per_second"]} if "node_ml_per_second" in frozen else {}),
        }
    value = positive_number(rate)
    return {**context, "ml_per_sec": value} if value is not None else dict(context)


def dose_receipt(
    command: Mapping[str, Any], legacy: Mapping[str, Any], terminal: str | None,
) -> dict[str, Any] | None:
    payload = command.get("payload")
    if not terminal or not isinstance(payload, Mapping) or payload.get("_ae3_fail_safe") is True:
        return None
    if str(payload.get("cmd", "")).strip().lower() != "dose":
        return None
    cmd_id = payload.get("cmd_id") or legacy.get("cmd_id")
    for expected, received in (
        (cmd_id, legacy.get("cmd_id")),
        (command.get("channel"), legacy.get("channel")),
        (command.get("node_uid"), legacy.get("node_uid")),
        ("dose", legacy.get("cmd")),
    ):
        if expected and received and expected != received:
            raise TaskExecutionError("dose_identity_conflict", f"dose_identity_conflict: {cmd_id}")

    unknown = legacy.get("error_code") == "pulse_outcome_unknown"
    if terminal not in {"DONE", "TIMEOUT", "SEND_FAILED"} and not unknown:
        return None
    receipt = {
        "cmd_id": cmd_id,
        "basis": "unknown",
        "duration_ms": None,
        "volume_ml": None,
        "outcome": "pulse_outcome_unknown" if unknown else terminal,
    }
    if unknown or terminal != "DONE":
        return receipt

    # duration_ms can originate in the node's ACK, so this is not a flow measurement.
    duration = positive_number(legacy.get("duration_ms"))
    if duration is None or not duration.is_integer():
        return receipt
    receipt["duration_ms"] = int(duration)
    context = payload.get("_ae3_dose_context")
    rate = positive_number(context.get("ml_per_sec")) if isinstance(context, Mapping) else None
    if rate is not None:
        volume = rate * duration / 1000
        basis = "calibration"
    else:
        params = payload.get("params")
        if not isinstance(params, Mapping):
            return receipt
        ml = positive_number(params.get("ml"))
        planned_ms = positive_number(params.get("duration_ms"))
        if ml is None or planned_ms is None:
            return receipt
        volume = ml * duration / planned_ms
        basis = "planned_ratio"
    if isfinite(volume) and round(volume, 6) > 0:
        receipt.update(volume_ml=round(volume, 6), basis=basis)
    return receipt
