"""Unit tests for SequentialCommandGateway.

Covers:
 - Successful batch: single and multiple commands
 - Command publish failure → TaskExecutionError
 - Legacy status: DONE → done, ERROR → failed, TIMEOUT → failed
 - Batch stops on first failure
 - recover_waiting_command: no ae_command → raises
 - recover_waiting_command: non-terminal status → waiting_command
 - recover_waiting_command: terminal DONE → done
 - recover_waiting_command: terminal ERROR → failed
 - recover_waiting_command: legacy ACCEPTED → command_protocol_violation
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest
from prometheus_client import REGISTRY

from ae3_preflight_helpers import patch_fetch_zone_nodes_diagnostics


@pytest.fixture(autouse=True)
def _ae3_online_zone_nodes_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _tank_ready(*_args, **_kwargs):
        return True, None

    # Эти тесты проверяют шлюз команд на фейковой зоне, без датчика бака.
    # Контракт сухого хода живёт в test_dry_run_guard и test_pump_safety.
    monkeypatch.setattr("common.pump_safety.check_dry_run", _tank_ready)
    patch_fetch_zone_nodes_diagnostics(monkeypatch)
    monkeypatch.setattr(
        "ae3lite.infrastructure.gateways.sequential_command_gateway._utcnow",
        lambda: NOW,
    )

from ae3lite.domain.entities.planned_command import PlannedCommand
from ae3lite.domain.errors import CommandPublishError, ErrorCodes, TaskExecutionError, TaskTerminalStateReached
from ae3lite.infrastructure.gateways import sequential_command_gateway as sequential_command_gateway_module
from ae3lite.infrastructure.gateways.command_publish_pipeline import CommandPublishPipeline
from ae3lite.infrastructure.gateways.sequential_command_gateway import SequentialCommandGateway
from ae3lite.infrastructure.metrics import COMMAND_POLL_ITERATIONS


NOW = datetime(2026, 3, 10, 12, 0, 0)

_DONE_ROW = {
    "id": 1001,
    "cmd_id": "ae3-t1-z1-s1",
    "status": "DONE",
    "error_message": None,
    "ack_at": NOW,
    "failed_at": None,
    "updated_at": NOW,
    "sent_at": None,
    "created_at": NOW,
}
_ERROR_ROW = {**_DONE_ROW, "status": "ERROR", "error_message": "hw_error", "ack_at": None, "failed_at": NOW}
_ACCEPTED_ROW = {**_DONE_ROW, "status": "ACCEPTED", "ack_at": NOW}
_PENDING_ROW = {**_DONE_ROW, "status": "PENDING"}
_MISSING = object()


def _planned(*, channel="pump_main", step_no=1):
    return PlannedCommand(
        node_uid="nd-1",
        channel=channel,
        payload={"cmd": "set_relay", "params": {"state": True}},
        step_no=step_no,
    )


def _dose(*, channel="pump_acid", duration_ms=2000, step_no=1):
    return PlannedCommand(
        node_uid="nd-1",
        channel=channel,
        payload={"cmd": "dose", "params": {"ml": 2.0, "duration_ms": duration_ms}},
        step_no=step_no,
    )


class _FakeCommandRepo:
    async def set_dose_reservation(self, **kwargs):
        return None

    async def assert_publish_authority(self, **kwargs):
        return None

    def __init__(
        self,
        *,
        legacy_row=_DONE_ROW,
        ae_command_row=_MISSING,
        create_pending_returns_none: bool = False,
        accept_publish_ok: bool = True,
    ):
        self._legacy_row = legacy_row
        self._ae_command_row = (
            {"id": 9, "external_id": None, "payload": {"cmd_id": "ae3-t1-z1-s1"}}
            if ae_command_row is _MISSING
            else ae_command_row
        )
        self._create_pending_returns_none = create_pending_returns_none
        self._accept_publish_ok = accept_publish_ok
        self.step_no = 0
        self.created_ids: list[int] = []
        self.updated: list[dict] = []
        self.publish_accepted_calls: list[dict] = []
        self.publish_failed_calls: list[dict] = []
        self.publish_retryable_calls: list[dict] = []
        self.allocated_payloads: list[dict] = []

    async def record_publish_retryable_error(
        self,
        *,
        ae_command_id,
        last_error,
        now,
        outcome_unknown,
    ):
        self.publish_retryable_calls.append(
            {
                "ae_command_id": ae_command_id,
                "last_error": last_error,
                "now": now,
                "outcome_unknown": outcome_unknown,
            }
        )
        return True

    async def get_next_step_no(self, *, task_id):
        self.step_no += 1
        return self.step_no

    async def allocate_and_create_pending(
        self,
        *,
        task_id,
        zone_id,
        node_uid,
        channel,
        payload,
        now,
        stage_name=None,
        planner_step=None,
        owner=None,
        claim_generation=None,
    ):
        if self._create_pending_returns_none:
            return None
        self.step_no += 1
        ae_id = 100 + self.step_no
        self.created_ids.append(ae_id)
        self.allocated_payloads.append(dict(payload) if isinstance(payload, dict) else payload)
        return ae_id, self.step_no, False, "pending"

    async def create_pending(
        self,
        *,
        task_id,
        step_no,
        node_uid,
        channel,
        payload,
        now,
        stage_name=None,
        owner=None,
        claim_generation=None,
    ):
        if self._create_pending_returns_none:
            return None
        ae_id = 100 + step_no
        self.created_ids.append(ae_id)
        return ae_id

    async def mark_publish_published_unconfirmed(self, *, ae_command_id, now):
        return True

    async def resolve_greenhouse_uid(self, *, zone_id):
        return "gh-test-001"

    async def resolve_legacy_command_id(self, *, zone_id, cmd_id):
        return 1001

    async def mark_publish_accepted(self, *, ae_command_id, external_id, now):
        self.publish_accepted_calls.append(
            {"ae_command_id": ae_command_id, "external_id": external_id, "now": now}
        )
        return self._accept_publish_ok

    async def mark_publish_failed(self, *, ae_command_id, last_error, now):
        self.publish_failed_calls.append(
            {"ae_command_id": ae_command_id, "last_error": last_error, "now": now}
        )

    async def update_from_legacy(self, **kwargs):
        self.updated.append(dict(kwargs))
        return dict(kwargs)

    async def get_legacy_command_by_id(self, *, external_id):
        return self._legacy_row

    async def get_legacy_command_by_cmd_id(self, *, zone_id, cmd_id):
        return self._legacy_row

    async def get_latest_for_task(self, *, task_id, exclude_fail_safe=True):
        return self._ae_command_row

    async def get_latest_by_planner_step(self, *, task_id, planner_step):
        return None


class _SequencedLegacyCommandRepo(_FakeCommandRepo):
    def __init__(self, *, legacy_rows):
        super().__init__(legacy_row=legacy_rows[-1])
        self._legacy_rows = list(legacy_rows)
        self._legacy_index = 0

    async def get_legacy_command_by_cmd_id(self, *, zone_id, cmd_id):
        row = self._legacy_rows[min(self._legacy_index, len(self._legacy_rows) - 1)]
        self._legacy_index += 1
        return row


def _mock_task(task_id=1, **kwargs):
    """MagicMock task with workflow.stage_deadline_at=None by default."""
    wf = MagicMock()
    wf.stage_deadline_at = None
    wf.stage_entered_at = NOW
    wf.corr_step = None
    m = MagicMock()
    m.id = task_id
    m.zone_id = 1
    m.claimed_by = "w1"
    m.topology = "two_tank"
    m.current_stage = "irrigation_start"
    m.status = "running"
    m.correction = None
    m.workflow = wf
    for k, v in kwargs.items():
        setattr(m, k, v)
    return m


class _FakeTaskRepo:
    def __init__(
        self,
        *,
        resumed_task=_MISSING,
        failed_task=_MISSING,
        current_task=_MISSING,
        waiting_command_result=_MISSING,
    ):
        self._resumed = (
            _mock_task(error_code=None, error_message=None)
            if resumed_task is _MISSING
            else resumed_task
        )
        self._failed = (
            _mock_task(error_code="command_error", error_message="hw_error")
            if failed_task is _MISSING
            else failed_task
        )
        if current_task is _MISSING:
            self._current = _mock_task(status="running")
        else:
            self._current = current_task
        self._waiting_command_result = waiting_command_result

    async def mark_waiting_command(self, *, task_id, owner, now, claim_generation=0):
        if self._waiting_command_result is not _MISSING:
            return self._waiting_command_result
        return _mock_task(task_id=task_id, claimed_by=owner)

    async def resume_after_waiting_command(self, *, task_id, owner, now, claim_generation=0):
        return self._resumed

    async def get_by_id(self, *, task_id):
        return self._current

    async def mark_failed(self, *, task_id, owner, error_code, error_message, now, claim_generation=0):
        m = MagicMock(id=task_id, zone_id=1, error_code=error_code, error_message=error_message)
        return m


class _FakeHistoryLogger:
    def __init__(self, *, fail=False):
        self._fail = fail
        self.calls: list[dict] = []

    async def publish(self, *, greenhouse_uid, zone_id, node_uid, channel, cmd, params, cmd_id=None):
        self.calls.append({"cmd": cmd, "channel": channel})
        if self._fail:
            raise CommandPublishError("MQTT publish failed")
        return f"hl-{cmd_id}"


def _make_task(zone_id=1, task_id=1, **kwargs):
    workflow = MagicMock()
    workflow.stage_deadline_at = None
    workflow.stage_entered_at = NOW
    workflow.corr_step = None
    m = MagicMock()
    m.id = task_id
    m.zone_id = zone_id
    m.claimed_by = "w1"
    m.topology = "two_tank"
    m.current_stage = "irrigation_start"
    m.status = "running"
    m.correction = None
    m.workflow = workflow
    for key, value in kwargs.items():
        setattr(m, key, value)
    return m


def _make_gw(
    *,
    command_repo=None,
    task_repo=None,
    history_logger=None,
    poll_interval=0.01,
    command_poll_default_sec=3600.0,
    command_poll_margin_sec=30.0,
    command_stage_stop_reserve_sec=5.0,
):
    return SequentialCommandGateway(
        task_repository=task_repo or _FakeTaskRepo(),
        command_repository=command_repo or _FakeCommandRepo(),
        history_logger_client=history_logger or _FakeHistoryLogger(),
        poll_interval_sec=poll_interval,
        command_poll_default_sec=command_poll_default_sec,
        command_poll_margin_sec=command_poll_margin_sec,
        command_stage_stop_reserve_sec=command_stage_stop_reserve_sec,
    )


def test_dry_run_refusal_is_not_treated_as_transport_failure() -> None:
    from ae3lite.infrastructure.gateways.command_gateway_command_execution import _is_dry_run_refusal

    assert _is_dry_run_refusal("Source tank level is unavailable")
    assert _is_dry_run_refusal("Source tank level is stale")
    assert _is_dry_run_refusal("Water level too low: 0.01 < 0.15")
    assert _is_dry_run_refusal("dry_run_check_failed")
    assert _is_dry_run_refusal("ReadTimeout") is False


# ── run_batch: happy path ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_run_batch_single_command_done():
    gw = _make_gw()
    task = _make_task()
    result = await gw.run_batch(task=task, commands=[_planned()], now=NOW)
    assert result["success"] is True
    assert result["commands_total"] == 1
    assert result["commands_failed"] == 0


@pytest.mark.asyncio
async def test_run_batch_multiple_commands_all_done():
    gw = _make_gw()
    task = _make_task()
    commands = [_planned(channel="ch1"), _planned(channel="ch2"), _planned(channel="ch3")]
    result = await gw.run_batch(task=task, commands=commands, now=NOW)
    assert result["success"] is True
    assert result["commands_total"] == 3
    assert result["commands_failed"] == 0


@pytest.mark.asyncio
async def test_run_batch_resumes_after_first_done_without_republishing_completed_step():
    stage_token = f"irrigation_start:{NOW.isoformat()}"

    class _BatchResumeCommandRepo(_FakeCommandRepo):
        async def get_latest_for_task(self, *, task_id, exclude_fail_safe=True):
            calls = getattr(self, "_latest_calls", 0)
            self._latest_calls = calls + 1
            if calls > 0:
                return self._ae_command_row
            return {
                "id": 90,
                "planner_step": "irrigation_start:0:valve_solution_supply",
                "payload": {
                    "_ae3_recovery_resume": {
                        "stage": "irrigation_start",
                        "stage_execution_token": stage_token,
                    },
                },
            }

        async def get_latest_by_planner_step(self, *, task_id, planner_step):
            if planner_step != "irrigation_start:0:valve_solution_supply":
                return None
            return {
                "id": 90,
                "task_id": task_id,
                "planner_step": planner_step,
                "node_uid": "nd-1",
                "channel": "valve_solution_supply",
                "external_id": "900",
                "terminal_status": "DONE",
                "payload": {
                    "cmd": "set_relay",
                    "params": {"state": True},
                    "cmd_id": "ae3-t1-z1-s1",
                    "_ae3_stage_execution_token": stage_token,
                },
            }

    command_repo = _BatchResumeCommandRepo()
    history_logger = _FakeHistoryLogger()
    gw = _make_gw(command_repo=command_repo, history_logger=history_logger)
    task = _make_task()
    commands = [
        _planned(channel="valve_solution_supply"),
        _planned(channel="valve_irrigation"),
        _planned(channel="pump_main"),
    ]

    result = await gw.run_batch(task=task, commands=commands, now=NOW)

    assert result["success"] is True
    assert result["commands_total"] == 3
    assert result["command_statuses"][0]["recovered"] is True
    assert [call["channel"] for call in history_logger.calls] == [
        "valve_irrigation",
        "pump_main",
    ]
    # M4: resume-marker копируется на новые ae_commands текущего resume.
    assert command_repo.allocated_payloads
    assert all(
        payload.get("_ae3_recovery_resume", {}).get("stage_execution_token") == stage_token
        for payload in command_repo.allocated_payloads
    )
    assert all(
        payload.get("_ae3_stage_execution_token") == stage_token
        for payload in command_repo.allocated_payloads
    )


@pytest.mark.asyncio
async def test_run_batch_does_not_skip_old_done_from_previous_stage_execution():
    """H2: DONE прошлого входа в тот же stage name не должен skip'ать шаг."""
    current_token = f"irrigation_start:{NOW.isoformat()}"
    old_token = f"irrigation_start:{(NOW - timedelta(hours=1)).isoformat()}"

    class _StaleTokenCommandRepo(_FakeCommandRepo):
        async def get_latest_for_task(self, *, task_id, exclude_fail_safe=True):
            return {
                "id": 90,
                "external_id": "1001",
                "planner_step": "irrigation_start:0:valve_solution_supply",
                "payload": {
                    "cmd_id": "ae3-t1-z1-s1",
                    "_ae3_recovery_resume": {
                        "stage": "irrigation_start",
                        "stage_execution_token": current_token,
                    },
                },
            }

        async def get_latest_by_planner_step(self, *, task_id, planner_step):
            return {
                "id": 90,
                "task_id": task_id,
                "planner_step": planner_step,
                "node_uid": "nd-1",
                "channel": "valve_solution_supply",
                "external_id": "900",
                "terminal_status": "DONE",
                "payload": {
                    "cmd": "set_relay",
                    "params": {"state": True},
                    "cmd_id": "ae3-t1-z1-s1",
                    "_ae3_stage_execution_token": old_token,
                },
            }

    command_repo = _StaleTokenCommandRepo()
    history_logger = _FakeHistoryLogger()
    gw = _make_gw(command_repo=command_repo, history_logger=history_logger)

    result = await gw.run_batch(
        task=_make_task(),
        commands=[_planned(channel="valve_solution_supply")],
        now=NOW,
    )

    assert result["success"] is True
    assert result["command_statuses"][0].get("recovered") is not True
    assert [call["channel"] for call in history_logger.calls] == ["valve_solution_supply"]


@pytest.mark.asyncio
async def test_run_batch_does_not_skip_fail_safe_done_as_planner_step():
    """H3: fail-safe ae_command DONE не участвует в штатном batch resume."""
    stage_token = f"irrigation_start:{NOW.isoformat()}"

    class _FailSafeDoneCommandRepo(_FakeCommandRepo):
        async def get_latest_for_task(self, *, task_id, exclude_fail_safe=True):
            return {
                "id": 91,
                "external_id": "1001",
                "planner_step": "irrigation_start:0:pump_main",
                "payload": {
                    "cmd_id": "ae3-t1-z1-s1",
                    "_ae3_recovery_resume": {
                        "stage": "irrigation_start",
                        "stage_execution_token": stage_token,
                    },
                },
            }

        async def get_latest_by_planner_step(self, *, task_id, planner_step):
            return {
                "id": 99,
                "task_id": task_id,
                "planner_step": planner_step,
                "node_uid": "nd-1",
                "channel": "pump_main",
                "external_id": "999",
                "terminal_status": "DONE",
                "payload": {
                    "cmd": "set_relay",
                    "params": {"state": False},
                    "cmd_id": "ae3-t1-z1-s99",
                    "_ae3_fail_safe": True,
                    "_ae3_stage_execution_token": stage_token,
                },
            }

    command_repo = _FailSafeDoneCommandRepo()
    history_logger = _FakeHistoryLogger()
    gw = _make_gw(command_repo=command_repo, history_logger=history_logger)

    result = await gw.run_batch(
        task=_make_task(),
        commands=[
            PlannedCommand(
                node_uid="nd-1",
                channel="pump_main",
                payload={"cmd": "set_relay", "params": {"state": False}},
                step_no=1,
            )
        ],
        now=NOW,
    )

    assert result["success"] is True
    assert result["command_statuses"][0].get("recovered") is not True
    assert [call["channel"] for call in history_logger.calls] == ["pump_main"]


@pytest.mark.asyncio
async def test_run_batch_does_not_skip_old_done_step_without_recovery_marker():
    class _OldDoneCommandRepo(_FakeCommandRepo):
        async def get_latest_by_planner_step(self, *, task_id, planner_step):
            return {
                "id": 90,
                "task_id": task_id,
                "planner_step": planner_step,
                "node_uid": "nd-1",
                "channel": "valve_solution_supply",
                "external_id": "900",
                "terminal_status": "DONE",
                "payload": {
                    "cmd": "set_relay",
                    "params": {"state": True},
                    "cmd_id": "ae3-t1-z1-s1",
                    "_ae3_stage_execution_token": f"irrigation_start:{NOW.isoformat()}",
                },
            }

    command_repo = _OldDoneCommandRepo()
    history_logger = _FakeHistoryLogger()
    gw = _make_gw(command_repo=command_repo, history_logger=history_logger)

    result = await gw.run_batch(
        task=_make_task(),
        commands=[_planned(channel="valve_solution_supply")],
        now=NOW,
    )

    assert result["success"] is True
    assert len(history_logger.calls) == 1
    assert result["command_statuses"][0].get("recovered") is None


@pytest.mark.asyncio
async def test_run_batch_complete_on_ack_waits_for_done_not_terminal_on_ack() -> None:
    cmd_repo = _SequencedLegacyCommandRepo(
        legacy_rows=[
            {**_DONE_ROW, "status": "ACK"},
            _DONE_ROW,
        ]
    )
    task_repo = _FakeTaskRepo()
    gw = _make_gw(command_repo=cmd_repo, task_repo=task_repo, poll_interval=0.01)
    task = _make_task()
    command = PlannedCommand(
        node_uid="nd-1",
        channel="pump_main",
        payload={
            "cmd": "set_relay",
            "params": {"state": True, "timeout_ms": 45000, "stage": "solution_fill"},
            "complete_on_ack": True,
        },
        step_no=1,
    )

    result = await gw.run_batch(task=task, commands=[command], now=NOW)

    assert result["success"] is True
    assert result["commands_total"] == 1
    assert result["command_statuses"][0]["terminal_status"] == "DONE"


@pytest.mark.asyncio
async def test_run_batch_empty_commands():
    gw = _make_gw()
    result = await gw.run_batch(task=_make_task(), commands=[], now=NOW)
    assert result["success"] is True
    assert result["commands_total"] == 0


@pytest.mark.asyncio
async def test_run_publish_only_batch_publishes_pump_before_valves_without_terminal_wait():
    """H1: pump_main publish строго до fan-out клапанов; terminal не ждём."""
    pump_started = asyncio.Event()
    pump_release = asyncio.Event()
    valve_published_during_pump: list[str] = []

    class _OrderedHistoryLogger(_FakeHistoryLogger):
        async def publish(self, *, greenhouse_uid, zone_id, node_uid, channel, cmd, params, cmd_id=None):
            self.calls.append({"cmd": cmd, "channel": channel})
            if channel == "pump_main":
                pump_started.set()
                await pump_release.wait()
            elif not pump_release.is_set():
                valve_published_during_pump.append(channel)
            return f"hl-{cmd_id}"

    history_logger = _OrderedHistoryLogger()
    command_repo = _FakeCommandRepo()
    gw = _make_gw(command_repo=command_repo, history_logger=history_logger)
    # Valves first in input list — gateway всё равно обязан publish pump_main первым.
    commands = [
        _planned(channel="valve_clean_fill"),
        _planned(channel="valve_irrigation"),
        _planned(channel="pump_main"),
    ]

    async def _release_after_pump_started() -> None:
        await pump_started.wait()
        await asyncio.sleep(0.02)
        assert valve_published_during_pump == []
        assert [call["channel"] for call in history_logger.calls] == ["pump_main"]
        pump_release.set()

    release_task = asyncio.create_task(_release_after_pump_started())
    result = await gw.run_publish_only_batch(
        task=_make_task(),
        commands=commands,
        now=NOW,
    )
    await release_task

    assert result["success"] is True
    assert result["commands_total"] == 3
    assert all(status.get("terminal_status") is None for status in result["command_statuses"])
    assert [call["channel"] for call in history_logger.calls] == [
        "pump_main",
        "valve_clean_fill",
        "valve_irrigation",
    ]
    assert valve_published_during_pump == []


@pytest.mark.asyncio
async def test_mark_recovery_batch_resume_ignores_fail_safe_latest():
    """H3: get_latest exclude_fail_safe — fail-safe не становится resume anchor."""

    class _FailSafeLatestRepo(_FakeCommandRepo):
        def __init__(self):
            super().__init__()
            self.mark_calls: list[dict] = []

        async def get_latest_for_task(self, *, task_id, exclude_fail_safe=True):
            if exclude_fail_safe:
                return {
                    "id": 50,
                    "planner_step": "irrigation_start:0:valve_irrigation",
                    "payload": {"cmd": "set_relay"},
                }
            return {
                "id": 99,
                "planner_step": "irrigation_start:2:pump_main",
                "payload": {"_ae3_fail_safe": True, "cmd": "set_relay"},
            }

        async def mark_recovery_batch_resume(self, *, ae_command_id, stage_name, stage_execution_token, now):
            self.mark_calls.append(
                {
                    "ae_command_id": ae_command_id,
                    "stage_name": stage_name,
                    "stage_execution_token": stage_execution_token,
                }
            )
            return True

    repo = _FailSafeLatestRepo()
    gw = _make_gw(command_repo=repo)
    marked = await gw.mark_recovery_batch_resume(task=_make_task(), now=NOW)
    assert marked is True
    assert repo.mark_calls[0]["ae_command_id"] == 50


# ── run_batch: failures ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_run_batch_publish_failure_raises():
    gw = _make_gw(history_logger=_FakeHistoryLogger(fail=True))
    with pytest.raises(TaskExecutionError) as exc_info:
        await gw.run_batch(task=_make_task(), commands=[_planned()], now=NOW)
    assert exc_info.value.code == ErrorCodes.AE3_REQUIRED_NODE_OFFLINE


@pytest.mark.asyncio
async def test_run_batch_publish_failure_emits_dispatch_failed_metric_and_service_log(monkeypatch: pytest.MonkeyPatch):
    labels = {"stage": "pump_main", "error_type": "CommandPublishError"}
    before_metric = REGISTRY.get_sample_value("ae3_command_dispatch_failed_total", labels) or 0.0
    captured_logs: list[dict] = []

    def fake_send_service_log(*, service, level, message, context):
        captured_logs.append(
            {
                "service": service,
                "level": level,
                "message": message,
                "context": context,
            }
        )

    monkeypatch.setattr(sequential_command_gateway_module, "send_service_log", fake_send_service_log)
    gw = _make_gw(history_logger=_FakeHistoryLogger(fail=True))

    with pytest.raises(TaskExecutionError):
        await gw.run_batch(task=_make_task(), commands=[_planned()], now=NOW)

    after_metric = REGISTRY.get_sample_value("ae3_command_dispatch_failed_total", labels) or 0.0
    assert after_metric == before_metric + 1.0
    assert len(captured_logs) == 1
    assert captured_logs[0]["service"] == "automation-engine"
    assert captured_logs[0]["level"] == "error"
    logged_cmd_id = captured_logs[0]["context"]["cmd_id"]
    assert logged_cmd_id is None or str(logged_cmd_id).startswith("ae3-t1-z1-s")
    assert captured_logs[0]["context"]["channel"] == "pump_main"


@pytest.mark.asyncio
async def test_run_batch_create_pending_task_missing_returns_fail_closed():
    cmd_repo = _FakeCommandRepo(create_pending_returns_none=True)
    gw = _make_gw(command_repo=cmd_repo)
    result = await gw.run_batch(task=_make_task(), commands=[_planned()], now=NOW)
    assert result["success"] is False
    assert result["error_code"] == ErrorCodes.AE3_TASK_MISSING_DURING_PUBLISH
    assert result["commands_total"] == 0


@pytest.mark.asyncio
async def test_run_batch_mark_accept_miss_task_missing_enters_poll_until_deadline(
    monkeypatch: pytest.MonkeyPatch,
):
    cmd_repo = _FakeCommandRepo(accept_publish_ok=False, legacy_row=_PENDING_ROW)
    task_repo = _FakeTaskRepo(current_task=None)

    async def fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(sequential_command_gateway_module.asyncio, "sleep", fake_sleep)
    poll_times = iter(
        [
            NOW,
            NOW + timedelta(seconds=2),
        ]
    )
    monkeypatch.setattr(
        sequential_command_gateway_module,
        "_utcnow",
        lambda: next(poll_times, NOW + timedelta(seconds=5)),
    )
    gw = _make_gw(
        command_repo=cmd_repo,
        task_repo=task_repo,
        poll_interval=0.01,
        command_poll_default_sec=1.0,
    )
    result = await gw.run_batch(task=_make_task(), commands=[_planned()], now=NOW)
    assert result["success"] is False
    assert result["error_code"] == "ae3_command_poll_deadline_exceeded"


@pytest.mark.asyncio
async def test_run_batch_mark_accept_miss_task_still_present_redrives_to_poll():
    cmd_repo = _FakeCommandRepo(accept_publish_ok=False)
    task_repo = _FakeTaskRepo(current_task=_mock_task(status="running"))
    gw = _make_gw(command_repo=cmd_repo, task_repo=task_repo, poll_interval=0.01)

    async def fake_sleep(_delay: float) -> None:
        return None

    import ae3lite.infrastructure.gateways.sequential_command_gateway as gw_module

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(gw_module.asyncio, "sleep", fake_sleep)
        result = await gw.run_batch(task=_make_task(), commands=[_planned()], now=NOW)

    assert result["success"] is True
    assert len(cmd_repo.publish_accepted_calls) == 1


@pytest.mark.asyncio
async def test_run_batch_waiting_command_miss_task_missing_returns_fail_closed():
    task_repo = _FakeTaskRepo(waiting_command_result=None, current_task=None)
    gw = _make_gw(task_repo=task_repo)
    result = await gw.run_batch(task=_make_task(), commands=[_planned()], now=NOW)
    assert result["success"] is False
    assert result["error_code"] == ErrorCodes.AE3_TASK_MISSING_DURING_PUBLISH


@pytest.mark.asyncio
async def test_run_batch_publish_exception_task_missing_returns_fail_closed():
    cmd_repo = _FakeCommandRepo()
    task_repo = _FakeTaskRepo(current_task=None)
    gw = _make_gw(
        command_repo=cmd_repo,
        history_logger=_FakeHistoryLogger(fail=True),
        task_repo=task_repo,
    )
    result = await gw.run_batch(task=_make_task(), commands=[_planned()], now=NOW)
    assert result["success"] is False
    assert result["error_code"] == ErrorCodes.AE3_TASK_MISSING_DURING_PUBLISH
    assert len(cmd_repo.publish_retryable_calls) == 1


@pytest.mark.asyncio
async def test_run_batch_error_status_returns_failure():
    cmd_repo = _FakeCommandRepo(legacy_row=_ERROR_ROW)
    gw = _make_gw(command_repo=cmd_repo)
    result = await gw.run_batch(task=_make_task(), commands=[_planned()], now=NOW)
    assert result["success"] is False
    assert result["commands_failed"] == 1
    assert result["error_code"] == "command_error"


@pytest.mark.asyncio
async def test_run_batch_stops_after_first_failure():
    cmd_repo = _FakeCommandRepo(legacy_row=_ERROR_ROW)
    gw = _make_gw(command_repo=cmd_repo)
    result = await gw.run_batch(
        task=_make_task(),
        commands=[_planned(channel="ch1"), _planned(channel="ch2")],
        now=NOW,
    )
    assert result["success"] is False
    # Only first command attempted
    assert result["commands_total"] == 1


# ── Legacy terminal statuses ───────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_timeout_status_returns_failure():
    timeout_row = {**_DONE_ROW, "status": "TIMEOUT", "ack_at": None, "failed_at": NOW}
    cmd_repo = _FakeCommandRepo(legacy_row=timeout_row)
    gw = _make_gw(command_repo=cmd_repo)
    result = await gw.run_batch(task=_make_task(), commands=[_planned()], now=NOW)
    assert result["success"] is False
    assert "timeout" in result["error_code"]


@pytest.mark.asyncio
async def test_done_status_success():
    cmd_repo = _FakeCommandRepo(legacy_row=_DONE_ROW)
    gw = _make_gw(command_repo=cmd_repo)
    result = await gw.run_batch(task=_make_task(), commands=[_planned()], now=NOW)
    assert result["success"] is True


# ── recover_waiting_command ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_waiting_command_poll_deadline_exceeded_uses_task_updated_at():
    stale_at = NOW - timedelta(seconds=200)
    task = _mock_task(updated_at=stale_at)
    cmd_repo = _FakeCommandRepo(
        ae_command_row={
            "id": 9,
            "external_id": None,
            "payload": {"cmd_id": "ae3-t1-z1-s1", "params": {"state": True}},
        },
    )
    gw = _make_gw(command_repo=cmd_repo, command_poll_default_sec=120.0)

    assert await gw.waiting_command_poll_deadline_exceeded(task=task, now=NOW) is True

    fresh_task = _mock_task(updated_at=NOW - timedelta(seconds=30))
    assert await gw.waiting_command_poll_deadline_exceeded(task=fresh_task, now=NOW) is False


@pytest.mark.asyncio
async def test_recover_waiting_command_no_ae_command_raises():
    cmd_repo = _FakeCommandRepo(ae_command_row=None)

    async def _none(*a, **kw):
        return None

    cmd_repo.get_latest_for_task = _none
    gw = _make_gw(
        command_repo=cmd_repo,
        task_repo=_FakeTaskRepo(current_task=_mock_task(status="running")),
    )
    with pytest.raises(TaskExecutionError) as exc_info:
        await gw.recover_waiting_command(task=_make_task(), now=NOW)
    assert exc_info.value.code == "ae3_missing_ae_command"


@pytest.mark.asyncio
async def test_recover_waiting_command_no_ae_command_after_cancel_returns_done():
    cmd_repo = _FakeCommandRepo(ae_command_row=None)

    async def _none(*a, **kw):
        return None

    cmd_repo.get_latest_for_task = _none
    cancelled_task = _mock_task(status="cancelled")
    gw = _make_gw(
        command_repo=cmd_repo,
        task_repo=_FakeTaskRepo(current_task=cancelled_task),
    )
    result = await gw.recover_waiting_command(task=_make_task(), now=NOW)
    assert result["state"] == "done"
    assert result["task"] is cancelled_task


@pytest.mark.asyncio
async def test_recover_waiting_command_done_returns_done_state():
    cmd_repo = _FakeCommandRepo(legacy_row=_DONE_ROW)
    gw = _make_gw(command_repo=cmd_repo)
    result = await gw.recover_waiting_command(task=_make_task(), now=NOW)
    assert result["state"] == "done"
    assert result["legacy_status"] == "DONE"


@pytest.mark.asyncio
async def test_recover_waiting_command_done_after_task_cancel_returns_done_state():
    cmd_repo = _FakeCommandRepo(legacy_row=_DONE_ROW)
    cancelled_task = _mock_task(status="cancelled")
    gw = _make_gw(
        command_repo=cmd_repo,
        task_repo=_FakeTaskRepo(resumed_task=None, current_task=cancelled_task),
    )
    result = await gw.recover_waiting_command(task=_make_task(), now=NOW)
    assert result["state"] == "done"
    assert result["task"] is cancelled_task
    assert result["legacy_status"] == "DONE"


@pytest.mark.asyncio
async def test_run_batch_done_after_task_cancel_raises_terminal_state():
    cmd_repo = _FakeCommandRepo(legacy_row=_DONE_ROW)
    cancelled_task = _mock_task(status="cancelled")
    gw = _make_gw(
        command_repo=cmd_repo,
        task_repo=_FakeTaskRepo(resumed_task=None, current_task=cancelled_task),
    )

    with pytest.raises(TaskTerminalStateReached) as exc_info:
        await gw.run_batch(task=_make_task(), commands=[_planned()], now=NOW)

    assert exc_info.value.task is cancelled_task


@pytest.mark.asyncio
async def test_recover_waiting_command_error_returns_failed_state():
    cmd_repo = _FakeCommandRepo(legacy_row=_ERROR_ROW)
    gw = _make_gw(command_repo=cmd_repo)
    result = await gw.recover_waiting_command(task=_make_task(), now=NOW)
    assert result["state"] == "failed"
    assert result["legacy_status"] == "ERROR"


@pytest.mark.asyncio
async def test_recover_waiting_command_pending_returns_waiting():
    cmd_repo = _FakeCommandRepo(legacy_row=_PENDING_ROW)
    gw = _make_gw(command_repo=cmd_repo)
    result = await gw.recover_waiting_command(task=_make_task(), now=NOW)
    assert result["state"] == "waiting_command"
    assert result["legacy_status"] == "PENDING"


@pytest.mark.asyncio
async def test_recover_waiting_command_redrives_pending_ae_command_without_legacy(monkeypatch):
    ae_row = {
        "id": 9,
        "external_id": None,
        "publish_status": "pending",
        "node_uid": "nd-1",
        "channel": "pump_main",
        "step_no": 1,
        "planner_step": "clean_fill_start:start",
        "payload": {"cmd_id": "ae3-t1-z1-s1", "cmd": "set_relay", "params": {"state": True}},
    }
    cmd_repo = _FakeCommandRepo(legacy_row=None, ae_command_row=ae_row)
    publish_calls = {"n": 0}
    real_redrive = CommandPublishPipeline.redrive_existing

    async def _track_redrive(self, **kwargs):
        publish_calls["n"] += 1
        return await real_redrive(self, **kwargs)

    monkeypatch.setattr(CommandPublishPipeline, "redrive_existing", _track_redrive)
    gw = _make_gw(command_repo=cmd_repo)
    result = await gw.recover_waiting_command(task=_make_task(), now=NOW)
    assert publish_calls["n"] == 1
    assert result["state"] == "waiting_command"
    assert result["legacy_status"] is None


@pytest.mark.asyncio
async def test_recover_waiting_command_expired_deadline_does_not_redrive_ordinary_command():
    ae_row = {
        "id": 9,
        "external_id": None,
        "publish_status": "pending",
        "node_uid": "nd-1",
        "channel": "pump_main",
        "step_no": 1,
        "planner_step": "clean_fill_start:start",
        "payload": {"cmd_id": "ae3-t1-z1-s1", "cmd": "set_relay", "params": {"state": True}},
    }
    cmd_repo = _FakeCommandRepo(legacy_row=None, ae_command_row=ae_row)
    history_logger = _FakeHistoryLogger()
    gw = _make_gw(command_repo=cmd_repo, history_logger=history_logger)

    with pytest.raises(TaskExecutionError) as exc_info:
        await gw.recover_waiting_command(
            task=_make_task(overall_deadline_at=NOW - timedelta(seconds=1)),
            now=NOW,
        )

    assert exc_info.value.code == ErrorCodes.AE3_TASK_OVERALL_DEADLINE_EXCEEDED
    assert history_logger.calls == []


@pytest.mark.asyncio
async def test_recover_waiting_command_done_is_reconciled_after_overall_deadline():
    cmd_repo = _FakeCommandRepo(legacy_row=_DONE_ROW)
    history_logger = _FakeHistoryLogger()
    gw = _make_gw(command_repo=cmd_repo, history_logger=history_logger)

    result = await gw.recover_waiting_command(
        task=_make_task(overall_deadline_at=NOW - timedelta(seconds=1)),
        now=NOW,
    )

    assert result["state"] == "done"
    assert result["legacy_status"] == "DONE"
    assert history_logger.calls == []


@pytest.mark.asyncio
async def test_run_batch_expired_deadline_blocks_ordinary_publish_before_http():
    cmd_repo = _FakeCommandRepo()
    history_logger = _FakeHistoryLogger()
    gw = _make_gw(command_repo=cmd_repo, history_logger=history_logger)

    with pytest.raises(TaskExecutionError) as exc_info:
        await gw.run_batch(
            task=_make_task(overall_deadline_at=NOW - timedelta(seconds=1)),
            commands=[_planned()],
            now=NOW,
        )

    assert exc_info.value.code == ErrorCodes.AE3_TASK_OVERALL_DEADLINE_EXCEEDED
    assert history_logger.calls == []


@pytest.mark.asyncio
async def test_publish_only_fail_safe_bypasses_expired_overall_deadline():
    cmd_repo = _FakeCommandRepo()
    history_logger = _FakeHistoryLogger()
    gw = _make_gw(command_repo=cmd_repo, history_logger=history_logger)
    fail_safe_command = PlannedCommand(
        step_no=1,
        node_uid="nd-1",
        channel="pump_main",
        payload={
            "cmd": "set_relay",
            "params": {"state": False},
            "_ae3_fail_safe": True,
        },
    )

    result = await gw.run_publish_only_batch(
        task=_make_task(overall_deadline_at=NOW - timedelta(seconds=1)),
        commands=[fail_safe_command],
        now=NOW,
    )

    assert result["success"] is True
    assert [call["channel"] for call in history_logger.calls] == ["pump_main"]


@pytest.mark.asyncio
async def test_recover_waiting_command_accepted_raises_protocol_violation():
    cmd_repo = _FakeCommandRepo(legacy_row=_ACCEPTED_ROW)
    gw = _make_gw(command_repo=cmd_repo)
    with pytest.raises(TaskExecutionError) as exc_info:
        await gw.recover_waiting_command(task=_make_task(), now=NOW)
    assert exc_info.value.code == "command_protocol_violation"


# ── greenhouse_uid not found ───────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_publish_fails_if_no_greenhouse_uid():
    cmd_repo = _FakeCommandRepo()

    async def _no_gh(**_kw):
        return None

    cmd_repo.resolve_greenhouse_uid = _no_gh
    gw = _make_gw(command_repo=cmd_repo)
    with pytest.raises(TaskExecutionError) as exc_info:
        await gw.run_batch(task=_make_task(), commands=[_planned()], now=NOW)
    assert exc_info.value.code == ErrorCodes.AE3_REQUIRED_NODE_OFFLINE


# ── legacy_command_id not found ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_publish_redrives_when_legacy_cmd_id_not_found_initially(monkeypatch: pytest.MonkeyPatch):
    cmd_repo = _FakeCommandRepo()
    resolve_calls = {"n": 0}
    real_resolve = cmd_repo.resolve_legacy_command_id

    async def _delayed_resolve(**kwargs):
        resolve_calls["n"] += 1
        if resolve_calls["n"] < 3:
            return None
        return await real_resolve(**kwargs)

    cmd_repo.resolve_legacy_command_id = _delayed_resolve

    async def fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(sequential_command_gateway_module.asyncio, "sleep", fake_sleep)
    gw = _make_gw(command_repo=cmd_repo, poll_interval=0.01)
    result = await gw.run_batch(task=_make_task(), commands=[_planned()], now=NOW)
    assert result["success"] is True


@pytest.mark.asyncio
async def test_run_batch_uses_exponential_backoff_while_command_is_non_terminal(
    monkeypatch: pytest.MonkeyPatch,
):
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    monkeypatch.setattr(sequential_command_gateway_module.asyncio, "sleep", fake_sleep)
    command_repo = _SequencedLegacyCommandRepo(
        legacy_rows=[
            _PENDING_ROW,
            _PENDING_ROW,
            _PENDING_ROW,
            _DONE_ROW,
        ]
    )
    gw = _make_gw(command_repo=command_repo, poll_interval=0.1)

    result = await gw.run_batch(task=_make_task(), commands=[_planned()], now=NOW)

    assert result["success"] is True
    assert sleep_calls == pytest.approx([0.1, 0.15, 0.225, 0.3375])


@pytest.mark.asyncio
async def test_run_batch_records_roundtrip_latency_and_poll_iterations():
    labels = {"channel": "pump_main", "terminal_status": "DONE"}
    before_roundtrip_count = REGISTRY.get_sample_value("ae3_command_roundtrip_duration_seconds_count", labels) or 0.0
    before_roundtrip_sum = REGISTRY.get_sample_value("ae3_command_roundtrip_duration_seconds_sum", labels) or 0.0
    before_poll_iterations = COMMAND_POLL_ITERATIONS.labels(**labels)._value.get()

    gw = _make_gw(command_repo=_SequencedLegacyCommandRepo(legacy_rows=[_PENDING_ROW, _DONE_ROW]), poll_interval=0.001)

    result = await gw.run_batch(task=_make_task(), commands=[_planned()], now=NOW)

    assert result["success"] is True
    assert (REGISTRY.get_sample_value("ae3_command_roundtrip_duration_seconds_count", labels) or 0.0) == (
        before_roundtrip_count + 1.0
    )
    assert (REGISTRY.get_sample_value("ae3_command_roundtrip_duration_seconds_sum", labels) or 0.0) > before_roundtrip_sum
    assert COMMAND_POLL_ITERATIONS.labels(**labels)._value.get() == before_poll_iterations + 2.0


@pytest.mark.asyncio
async def test_run_batch_reconciles_terminal_status_before_stage_deadline_failure(
    monkeypatch: pytest.MonkeyPatch,
):
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    current_times = iter(
        [
            NOW,
            NOW + timedelta(milliseconds=500),
            NOW + timedelta(milliseconds=500),
        ]
    )

    monkeypatch.setattr(sequential_command_gateway_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(
        sequential_command_gateway_module,
        "_utcnow",
        lambda: next(current_times, NOW + timedelta(seconds=2)),
    )

    command_repo = _SequencedLegacyCommandRepo(
        legacy_rows=[
            _PENDING_ROW,
            _DONE_ROW,
        ]
    )
    task = _make_task()
    task.workflow.stage_deadline_at = NOW + timedelta(seconds=1)
    gw = _make_gw(command_repo=command_repo, poll_interval=0.1)

    result = await gw.run_batch(task=task, commands=[_planned(channel="pump_acid")], now=NOW)

    assert result["success"] is True
    assert sleep_calls == pytest.approx([0.1, 0.15])


@pytest.mark.asyncio
async def test_run_batch_rejects_dose_before_publish_when_stage_budget_is_insufficient():
    command_repo = _FakeCommandRepo()
    history_logger = _FakeHistoryLogger()
    task = _make_task()
    task.workflow.stage_deadline_at = NOW + timedelta(seconds=7)
    gw = _make_gw(
        command_repo=command_repo,
        history_logger=history_logger,
        command_poll_margin_sec=3.0,
        command_stage_stop_reserve_sec=3.0,
    )

    result = await gw.run_batch(task=task, commands=[_dose(duration_ms=2000)], now=NOW)

    assert result["success"] is False
    assert result["error_code"] == ErrorCodes.AE3_COMMAND_STAGE_BUDGET_INSUFFICIENT
    assert result["deadline_kind"] == "stage_admission"
    assert result["remaining_stage_sec"] == pytest.approx(7.0)
    assert result["required_stage_budget_sec"] == pytest.approx(8.0)
    assert command_repo.created_ids == []
    assert history_logger.calls == []


@pytest.mark.asyncio
async def test_run_batch_rechecks_stage_budget_after_first_dose(monkeypatch: pytest.MonkeyPatch):
    from unittest.mock import AsyncMock

    task = _make_task()
    task.workflow.stage_deadline_at = NOW + timedelta(seconds=20)
    gw = _make_gw(command_poll_margin_sec=3.0, command_stage_stop_reserve_sec=3.0)
    run_one = AsyncMock(return_value={"success": True, "task": task, "command_statuses": []})
    monkeypatch.setattr(gw, "_run_command", run_one)
    times = iter([NOW, NOW + timedelta(seconds=15)])
    monkeypatch.setattr(sequential_command_gateway_module, "_utcnow", lambda: next(times))

    result = await gw.run_batch(task=task, commands=[_dose(duration_ms=5000), _dose(duration_ms=5000)], now=NOW)

    assert result["error_code"] == ErrorCodes.AE3_COMMAND_STAGE_BUDGET_INSUFFICIENT
    assert result["remaining_stage_sec"] == pytest.approx(5.0)
    assert run_one.await_count == 1


@pytest.mark.asyncio
async def test_recovered_done_dose_does_not_require_new_stage_budget(monkeypatch: pytest.MonkeyPatch):
    from unittest.mock import AsyncMock

    task = _make_task()
    task.workflow.stage_deadline_at = NOW - timedelta(seconds=1)
    gw = _make_gw()
    monkeypatch.setattr(gw, "_recovery_batch_resume_active", AsyncMock(return_value=True))
    monkeypatch.setattr(gw, "_load_recovery_resume_marker", AsyncMock(return_value={"stage": "corr_dose_ec"}))
    monkeypatch.setattr(
        gw, "_completed_planner_step_status",
        AsyncMock(return_value={"status": "DONE", "recovered": True}),
    )
    run_one = AsyncMock()
    monkeypatch.setattr(gw, "_run_command", run_one)

    result = await gw.run_batch(task=task, commands=[_dose(duration_ms=2000)], now=NOW)

    assert result["success"] is True
    assert result["command_statuses"] == [{"status": "DONE", "recovered": True}]
    run_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_batch_fails_closed_when_poll_timeout_without_stage_deadline(
    monkeypatch: pytest.MonkeyPatch,
):
    async def fake_sleep(_delay: float) -> None:
        return None

    gw_module = sequential_command_gateway_module
    monkeypatch.setattr(gw_module.asyncio, "sleep", fake_sleep)
    poll_times = iter(
        [
            NOW,
            NOW + timedelta(seconds=2),
        ]
    )
    monkeypatch.setattr(
        gw_module,
        "_utcnow",
        lambda: next(poll_times, NOW + timedelta(seconds=5)),
    )

    command_repo = _SequencedLegacyCommandRepo(legacy_rows=[_PENDING_ROW, _PENDING_ROW])
    gw = SequentialCommandGateway(
        task_repository=_FakeTaskRepo(),
        command_repository=command_repo,
        history_logger_client=_FakeHistoryLogger(),
        poll_interval_sec=0.01,
        command_poll_default_sec=1.0,
        command_poll_margin_sec=0.0,
    )
    result = await gw.run_batch(task=_make_task(), commands=[_planned()], now=NOW)
    assert result["success"] is False
    assert result["error_code"] == "ae3_command_poll_deadline_exceeded"


@pytest.mark.asyncio
async def test_run_batch_keeps_polling_inflight_command_after_stage_deadline(
    monkeypatch: pytest.MonkeyPatch,
):
    async def fake_sleep(_delay: float) -> None:
        return None

    captured_events: list[dict[str, object]] = []

    async def fake_create_zone_event(zone_id: int, event_type: str, details: dict[str, object]) -> None:
        captured_events.append({"zone_id": zone_id, "event_type": event_type, "details": details})

    current_times = iter(
        [
            NOW,
            NOW + timedelta(seconds=2),
            NOW + timedelta(seconds=4),
            NOW + timedelta(seconds=6),
        ]
    )

    monkeypatch.setattr(sequential_command_gateway_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(
        sequential_command_gateway_module,
        "_utcnow",
        lambda: next(current_times, NOW + timedelta(seconds=8)),
    )
    monkeypatch.setattr(sequential_command_gateway_module, "create_zone_event", fake_create_zone_event)

    command_repo = _SequencedLegacyCommandRepo(
        legacy_rows=[
            _PENDING_ROW,
            _PENDING_ROW,
            _DONE_ROW,
        ]
    )
    task = _make_task()
    task.current_stage = "prepare_recirculation_check"
    task.workflow.workflow_phase = "tank_recirc"
    task.workflow.corr_step = "corr_dose_ph"
    task.workflow.stage_deadline_at = NOW + timedelta(seconds=1)
    gw = _make_gw(command_repo=command_repo, poll_interval=0.1)

    result = await gw.run_batch(task=task, commands=[_planned(channel="pump_acid")], now=NOW)

    assert result["success"] is True
    assert result["command_statuses"][0]["terminal_status"] == "DONE"
    assert captured_events == []


@pytest.mark.asyncio
async def test_recover_waiting_command_done_resume_cas_miss_raises() -> None:
    cmd_repo = _FakeCommandRepo(legacy_row=_DONE_ROW)
    waiting_task = _mock_task(status="waiting_command")
    gw = _make_gw(
        command_repo=cmd_repo,
        task_repo=_FakeTaskRepo(resumed_task=None, current_task=waiting_task),
    )
    with pytest.raises(TaskExecutionError) as exc_info:
        await gw.recover_waiting_command(task=_make_task(), now=NOW)
    assert exc_info.value.code == "ae3_waiting_command_transition_failed"


@pytest.mark.asyncio
async def test_reconcile_terminal_task_command_persists_done_without_resuming_task() -> None:
    command_repo = _FakeCommandRepo(legacy_row={**_DONE_ROW, "cmd_id": "ae3-t1-z1-s77", "duration_ms": 1750})
    terminal_task = _make_task(status="completed")
    task_repo = _FakeTaskRepo(current_task=terminal_task)
    gateway = _make_gw(command_repo=command_repo, task_repo=task_repo)
    ae_command = {
        "id": 77,
        "task_id": terminal_task.id,
        "external_id": "1001",
        "payload": {
            "cmd_id": "ae3-t1-z1-s77",
            "cmd": "dose",
            "params": {"ml": 2.0, "duration_ms": 2000},
        },
    }

    result = await gateway.reconcile_terminal_task_command(
        task=terminal_task,
        ae_command=ae_command,
        now=NOW,
    )

    assert result["state"] == "done"
    assert result["legacy_status"] == "DONE"
    assert result["response_details"]["duration_ms"] == 1750
    assert len(command_repo.updated) == 1
    receipt = command_repo.updated[0]["dose_receipt"]
    assert receipt["basis"] == "planned_ratio"
    assert receipt["volume_ml"] == 1.75


@pytest.mark.asyncio
async def test_run_batch_publish_only_waits_for_done_without_task_fsm(monkeypatch: pytest.MonkeyPatch):
    command_repo = _SequencedLegacyCommandRepo(legacy_rows=[_PENDING_ROW, _DONE_ROW])
    task_repo = _FakeTaskRepo()

    async def _boom(**_kwargs):
        raise AssertionError("mark_waiting_command must not be called for publish-only batch")

    task_repo.mark_waiting_command = _boom

    async def fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(sequential_command_gateway_module.asyncio, "sleep", fake_sleep)
    gw = _make_gw(command_repo=command_repo, task_repo=task_repo, poll_interval=0.01)

    result = await gw.run_batch(
        task=_make_task(),
        commands=[_planned(channel="valve_clean_fill")],
        now=NOW,
        track_task_state=False,
    )

    assert result["success"] is True
    assert result["commands_total"] == 1
    assert result["command_statuses"][0]["terminal_status"] == "DONE"
    assert len(command_repo.publish_accepted_calls) == 1
    assert command_repo.publish_failed_calls == []


@pytest.mark.asyncio
async def test_run_batch_publish_only_fails_without_terminal_done(monkeypatch: pytest.MonkeyPatch):
    command_repo = _SequencedLegacyCommandRepo(legacy_rows=[_PENDING_ROW, _PENDING_ROW])
    task_repo = _FakeTaskRepo()

    async def fake_sleep(_delay: float) -> None:
        return None

    poll_times = iter([NOW, NOW + timedelta(seconds=2)])
    monkeypatch.setattr(sequential_command_gateway_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(
        sequential_command_gateway_module,
        "_utcnow",
        lambda: next(poll_times, NOW + timedelta(seconds=5)),
    )
    gw = _make_gw(
        command_repo=command_repo,
        task_repo=task_repo,
        poll_interval=0.01,
        command_poll_default_sec=1.0,
        command_poll_margin_sec=0.0,
    )

    result = await gw.run_batch(
        task=_make_task(),
        commands=[_planned(channel="valve_clean_fill")],
        now=NOW,
        track_task_state=False,
    )

    assert result["success"] is False
    assert result["error_code"] == "ae3_command_poll_deadline_exceeded"
