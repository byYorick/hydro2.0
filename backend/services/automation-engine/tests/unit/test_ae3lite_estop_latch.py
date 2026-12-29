"""Активная защёлка E-STOP останавливает stage даже без события storage_state."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from ae3lite.application.services.stage_flow_safety import StageFlowSafety, StageFlowSafetyPorts
from ae3lite.domain.errors import TaskExecutionError


class _Monitor:
    def __init__(self, *, latch: bool = False, fail: bool = False) -> None:
        self.latch = latch
        self.fail = fail

    async def read_latest_zone_event(self, **_kwargs):
        return None

    async def read_active_estop_latch(self, *, zone_id: int) -> bool:
        if self.fail:
            raise RuntimeError("db down")
        return self.latch


def _safety(monitor: _Monitor) -> StageFlowSafety:
    async def _probe(**_kwargs):
        return None

    return StageFlowSafety(
        StageFlowSafetyPorts(
            require_runtime_plan=lambda **_k: None,
            run_command_batch_checked=lambda **_k: None,
            probe_irr_state=_probe,
            read_level=lambda **_k: None,
            runtime_config=lambda: None,
            runtime_monitor=lambda: monitor,
            stage_entered_at=lambda **_k: None,
            create_zone_event=lambda *_a, **_k: None,
        )
    )


@pytest.mark.asyncio
async def test_active_estop_latch_fails_stage_closed() -> None:
    safety = _safety(_Monitor(latch=True))
    task = SimpleNamespace(zone_id=3, id=9, topology="two_tank", current_stage="irrigation_check", workflow=None)
    with pytest.raises(TaskExecutionError) as exc_info:
        await safety.reconcile_recent_emergency_stop(
            task=task,
            plan=SimpleNamespace(),
            now=datetime(2026, 12, 29, 12, 0, 0),
            expected={"pump_main": False},
        )
    assert exc_info.value.code == "emergency_stop_activated"


@pytest.mark.asyncio
async def test_estop_latch_read_error_fails_closed() -> None:
    safety = _safety(_Monitor(fail=True))
    task = SimpleNamespace(zone_id=3, id=9, topology="two_tank", current_stage="clean_fill_check", workflow=None)
    with pytest.raises(TaskExecutionError) as exc_info:
        await safety.reconcile_recent_emergency_stop(
            task=task,
            plan=SimpleNamespace(),
            now=datetime(2026, 12, 29, 12, 0, 0),
            expected={"pump_main": False},
        )
    assert exc_info.value.code == "emergency_stop_activated"


@pytest.mark.asyncio
async def test_inactive_latch_without_event_continues() -> None:
    safety = _safety(_Monitor(latch=False))
    task = SimpleNamespace(zone_id=3, id=9, topology="two_tank", current_stage="irrigation_check", workflow=None)
    await safety.reconcile_recent_emergency_stop(
        task=task,
        plan=SimpleNamespace(),
        now=datetime(2026, 12, 29, 12, 0, 0),
        expected={"pump_main": False},
    )
