"""Отмена flow-path задачи обязана публиковать fail-safe stop."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from ae3lite.application.services.cancelled_flow_fail_safe import (
    reconcile_cancelled_flow_tasks,
)


class _Repo:
    def __init__(self, tasks: list[Any], active: Any | None = None) -> None:
        self.tasks = tasks
        self.active = active

    async def list_cancelled_flow_tasks_for_fail_safe(self, **_kwargs: Any) -> list[Any]:
        return list(self.tasks)

    async def get_active_for_zone(self, *, zone_id: int) -> Any | None:
        return self.active


class _Lease:
    def __init__(self) -> None:
        self.released: list[tuple[int, str, int]] = []

    async def release(self, *, zone_id: int, owner: str, claim_generation: int) -> bool:
        self.released.append((zone_id, owner, claim_generation))
        return True


class _Gateway:
    def __init__(self, *, success: bool = True) -> None:
        self.success = success
        self.calls = 0

    async def run_publish_only_batch(self, **_kwargs: Any) -> dict[str, object]:
        self.calls += 1
        return {"success": self.success}


def _cancelled_task(**overrides: Any) -> SimpleNamespace:
    base = dict(
        id=41,
        zone_id=7,
        status="cancelled",
        topology="two_tank",
        current_stage="irrigation_check",
        task_type="irrigation_start",
        workflow_phase="irrigating",
        claimed_by="worker-a",
        claim_generation=3,
        error_code="grow_cycle_aborted",
        correction=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_cancelled_irrigation_publishes_fail_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    published: list[str] = []

    async def _fake_shutdown(**kwargs: Any) -> SimpleNamespace:
        published.append(str(kwargs["planner_step_prefix"]))
        return SimpleNamespace(attempted=True, success=True, reason="publish_accepted_unconfirmed")

    markers: list[str] = []

    async def _fake_event(zone_id: int, event_type: str, details: dict) -> bool:
        markers.append(event_type)
        return True

    monkeypatch.setattr(
        "ae3lite.application.services.correction_interrupt_safety.attempt_task_fail_safe_shutdown",
        _fake_shutdown,
    )
    monkeypatch.setattr("common.db.create_zone_event", _fake_event)

    workflow_calls: list[str] = []

    class _Workflow:
        async def get_by_zone_id(self, zone_id: int) -> None:
            return None

        async def upsert_phase(self, **kwargs: Any) -> SimpleNamespace:
            workflow_calls.append(str(kwargs["workflow_phase"]))
            return SimpleNamespace(workflow_phase=kwargs["workflow_phase"], version=1)

    handled = await reconcile_cancelled_flow_tasks(
        task_repository=_Repo([_cancelled_task()]),
        lease_repository=_Lease(),
        command_gateway=_Gateway(),
        workflow_repository=_Workflow(),
        now=datetime.now(timezone.utc),
    )
    assert handled == 1
    assert published == ["cancelled_task_fail_safe"]
    assert markers == ["AE_CANCELLED_FLOW_FAIL_SAFE"]
    assert workflow_calls == ["ready"]


@pytest.mark.asyncio
async def test_cancelled_mid_dose_stops_dose_pumps_and_flow_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flow_stops: list[str] = []

    async def _fake_flow(**kwargs: Any) -> SimpleNamespace:
        flow_stops.append(str(kwargs["planner_step_prefix"]))
        return SimpleNamespace(attempted=True, success=True, reason="publish_accepted_unconfirmed")

    stopped: list[int] = []

    async def _fake_dose_stop(**kwargs: Any) -> bool:
        stopped.append(int(kwargs["task"].id))
        return True

    async def _fake_event(*_args: Any, **_kwargs: Any) -> bool:
        return True

    monkeypatch.setattr(
        "ae3lite.application.services.correction_interrupt_safety.attempt_task_fail_safe_shutdown",
        _fake_flow,
    )
    monkeypatch.setattr(
        "ae3lite.application.services.dose_pump_stop.attempt_dose_pump_stop",
        _fake_dose_stop,
    )
    monkeypatch.setattr("common.db.create_zone_event", _fake_event)

    task = _cancelled_task(
        current_stage="solution_fill_check",
        correction=SimpleNamespace(corr_step="corr_dose_ph"),
    )
    handled = await reconcile_cancelled_flow_tasks(
        task_repository=_Repo([task]),
        lease_repository=_Lease(),
        command_gateway=_Gateway(),
        workflow_repository=None,
        now=datetime.now(timezone.utc),
    )
    assert handled == 1
    assert stopped == [41]
    assert flow_stops == ["cancelled_task_fail_safe"]


@pytest.mark.asyncio
async def test_failed_publish_is_retried_without_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fail(**_kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(attempted=True, success=False, reason="publish_exception:Timeout")

    markers: list[str] = []

    async def _fake_event(*_args: Any, **_kwargs: Any) -> bool:
        markers.append("called")
        return True

    monkeypatch.setattr(
        "ae3lite.application.services.correction_interrupt_safety.attempt_task_fail_safe_shutdown",
        _fail,
    )
    monkeypatch.setattr("common.db.create_zone_event", _fake_event)

    handled = await reconcile_cancelled_flow_tasks(
        task_repository=_Repo([_cancelled_task()]),
        lease_repository=_Lease(),
        command_gateway=_Gateway(success=False),
        workflow_repository=None,
        now=datetime.now(timezone.utc),
    )
    assert handled == 0
    assert markers == []
