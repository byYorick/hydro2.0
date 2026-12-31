"""T20: an uncertain dose survives restart and cannot be charged twice."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ae3lite.application.services.correction_dose_accounting import resolve_dose_outcome
from ae3lite.domain.services.dose_receipt import dose_receipt
from ae3lite.domain.entities import PlannedCommand
from ae3lite.domain.errors import CommandPublishError, TaskExecutionError
from ae3lite.infrastructure.gateways import SequentialCommandGateway
from ae3lite.infrastructure.repositories import PgAeCommandRepository, PgAutomationTaskRepository
from common.db import execute, fetch
from test_ae3lite_command_idempotency import _insert_fresh_solution_level, _insert_pump, _mock_task
from test_ae3lite_startup_recovery_integration import _cleanup, _insert_greenhouse, _insert_task, _insert_zone


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["DONE", "pulse_outcome_unknown", "TIMEOUT"])
async def test_dose_repair_is_unique_and_unknown_blocks_next_task(outcome):
    prefix = f"t20-{uuid4().hex}"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    repo = PgAeCommandRepository()
    hl = AsyncMock()
    hl.publish.side_effect = asyncio.CancelledError()

    def gateway():
        return SequentialCommandGateway(
            task_repository=PgAutomationTaskRepository(), command_repository=PgAeCommandRepository(),
            history_logger_client=hl, poll_interval_sec=0.05,
        )

    try:
        gh = await _insert_greenhouse(prefix)
        zone = await _insert_zone(prefix, greenhouse_id=gh)
        await _insert_fresh_solution_level(gh, zone)
        task_id = await _insert_task(zone, prefix=prefix, task_status="running", now=now)
        task = _mock_task(task_id, zone)
        uid = "nd-" + uuid4().hex[:12]
        _, calibration = await _insert_pump(zone, uid, "pump_acid", rate=2.5)
        dose = PlannedCommand(
            step_no=1, node_uid=uid, channel="pump_acid",
            payload={"cmd": "dose", "params": {"ml": 5, "duration_ms": 2000},
                     "_ae3_dose_context": {**calibration, "pid_type": "ph",
                                           "last_correction_kind": "ph_down", "hold_sec": 60}},
        )
        with pytest.raises(asyncio.CancelledError):
            await gateway()._publish_pipeline.publish(task=task, command=dose, now=now, planner_step="dose:1")
        cmd_id = hl.publish.await_args.kwargs["cmd_id"]
        row = await repo.get_by_task_step(task_id=task_id, step_no=1)
        await execute("UPDATE ae_tasks SET status='failed', claim_generation=1 WHERE id=$1", task_id)
        next_id = await _insert_task(zone, prefix=prefix + "-next", task_status="running", now=now)
        next_task = _mock_task(next_id, zone)

        async def assert_blocked():
            with pytest.raises(CommandPublishError, match="dose_outcome_unknown"):
                await gateway()._publish_pipeline.publish(
                    task=next_task, command=dose, now=now, planner_step="dose:2",
                )
            assert hl.publish.await_count == 1

        await assert_blocked()
        # Revoke the calibration after the pulse, before the late response.
        await execute(
            "UPDATE pump_calibrations SET is_active=FALSE, ml_per_sec=9 WHERE id=$1",
            calibration["pump_calibration_id"],
        )
        status = "ERROR" if outcome == "pulse_outcome_unknown" else outcome
        await execute(
            """
            INSERT INTO commands (zone_id, channel, cmd, params, status, cmd_id, source,
                                  duration_ms, error_code, created_at, updated_at)
            VALUES ($1, 'pump_acid', 'dose', $2::jsonb, $3, $4, 'automation-engine', 1200, $5, NOW(), NOW())
            """,
            zone, dose.payload["params"], status, cmd_id, outcome if status == "ERROR" else None,
        )

        async def repair():
            return await gateway().reconcile_terminal_task_command(task=task, ae_command=row, now=now)

        results = await asyncio.gather(repair(), repair())
        stored = await repo.get_by_task_step(task_id=task_id, step_no=1)
        receipt = stored["payload"]["_ae3_dose_receipt"]
        assert stored["terminal_status"] == status
        assert receipt["cmd_id"] == cmd_id
        if outcome != "DONE":
            assert receipt["volume_ml"] is None and receipt["basis"] == "unknown"
            await assert_blocked()
        else:
            assert receipt["basis"] == "calibration"
            assert receipt["volume_ml"] == 3.0
            assert receipt["duration_ms"] == 1200
            for result in results:
                # A changed calibration between execution and repair must not change the estimate.
                assert resolve_dose_outcome(
                    planned_ml=5, planned_duration_ms=2000, ml_per_sec=9.0,
                    batch_result={"command_statuses": [result]},
                ) == (3, 1200, True)
            await execute("UPDATE commands SET duration_ms=1900 WHERE cmd_id=$1", cmd_id)
            with pytest.raises(TaskExecutionError, match="dose_receipt_conflict"):
                await repair()
            totals = await fetch(
                """SELECT count(*) AS n, sum((payload->'_ae3_dose_receipt'->>'volume_ml')::numeric) AS ml
                   FROM ae_commands WHERE task_id=$1 AND payload ? '_ae3_dose_receipt'""", task_id,
            )
            assert totals[0]["n"] == 1 and totals[0]["ml"] == 3
        assert hl.publish.await_count == 1
    finally:
        await _cleanup(prefix)

@pytest.mark.parametrize("duration", [None, 0, -1, True, float("nan"), float("inf")])
def test_done_without_valid_duration_never_books_the_planned_amount(duration):
    command = {"payload": {"cmd_id": "c1", "cmd": "dose", "params": {"ml": 5, "duration_ms": 2000}}}
    receipt = dose_receipt(command, {"cmd_id": "c1", "duration_ms": duration}, "DONE")
    assert receipt["volume_ml"] is None
    with pytest.raises(TaskExecutionError, match="объём"):
        resolve_dose_outcome(
            planned_ml=5, planned_duration_ms=2000, ml_per_sec=2.5,
            batch_result={"command_statuses": [{"response_details": {"_ae3_dose_receipt": receipt}}]},
        )


def test_dose_rejects_another_commands_done():
    with pytest.raises(TaskExecutionError, match="dose_identity_conflict"):
        dose_receipt({"payload": {"cmd_id": "c1", "cmd": "dose"}}, {"cmd_id": "c2"}, "DONE")
