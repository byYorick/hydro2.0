"""Характеризация текущих safety-инвариантов AE3 до изменения логики.

Эти проверки фиксируют поведение, которое переписывание не должно ослабить:
DONE-only, fail-safe flow-path, пропуск mid-dose, целостность графа two_tank.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ae3lite.application.handlers.flow_path_guard import (
    should_fail_safe_shutdown_on_task_fail,
)
from ae3lite.application.services.workflow_topology import TopologyRegistry
from ae3lite.domain.errors import TaskExecutionError
from ae3lite.domain.services.command_outcome import decode_command_outcome


def _task(*, stage: str, topology: str = "two_tank", corr_step: str | None = None) -> SimpleNamespace:
    correction = None if corr_step is None else SimpleNamespace(corr_step=corr_step)
    return SimpleNamespace(
        topology=topology,
        current_stage=stage,
        correction=correction,
    )


def test_mutating_success_is_done_only() -> None:
    outcome = decode_command_outcome({"status": "DONE"})
    assert outcome.terminal_status == "DONE"
    for status in ("ERROR", "INVALID", "BUSY", "NO_EFFECT", "TIMEOUT", "SEND_FAILED"):
        failed = decode_command_outcome({"status": status})
        assert failed.terminal_status == status
        assert failed.terminal_status != "DONE"


def test_ack_is_not_terminal_success() -> None:
    outcome = decode_command_outcome({"status": "ACK"})
    assert outcome.terminal_status is None


def test_accepted_is_protocol_violation() -> None:
    with pytest.raises(TaskExecutionError) as exc_info:
        decode_command_outcome({"status": "ACCEPTED"})
    assert exc_info.value.code == "command_protocol_violation"


@pytest.mark.parametrize(
    "stage",
    [
        "irrigation_check",
        "irrigation_start",
        "clean_fill_check",
        "solution_fill_check",
        "prepare_recirculation_check",
        "solution_topup_check",
        "solution_drain_check",
    ],
)
def test_flow_path_fail_requires_fail_safe(stage: str) -> None:
    assert should_fail_safe_shutdown_on_task_fail(_task(stage=stage)) is True


def test_mid_dose_correction_still_stops_flow_path() -> None:
    assert (
        should_fail_safe_shutdown_on_task_fail(
            _task(stage="solution_fill_check", corr_step="corr_dose_ec")
        )
        is True
    )


def test_lighting_tick_does_not_use_flow_fail_safe() -> None:
    assert should_fail_safe_shutdown_on_task_fail(_task(stage="apply", topology="lighting_tick")) is False


def test_canonical_topologies_validate() -> None:
    registry = TopologyRegistry()
    for topology in (
        "two_tank",
        "two_tank_drip_substrate_trays",
        "single_tank",
        "generic_cycle_start",
        "lighting_tick",
    ):
        assert registry.validate(topology) == []


def test_single_tank_drops_clean_fill_and_keeps_solution_entry() -> None:
    registry = TopologyRegistry()
    stages = registry.stages("single_tank")
    assert "clean_fill_start" not in stages
    assert "solution_fill_start" in stages
    assert "startup" in stages
