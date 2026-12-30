"""T20. Run only on a migrated, disposable hydro_test on loopback.

AE3 exits immediately after a simulated pulse. Restart in another process,
feed a duplicated device response to the real HL inbox and Laravel HTTP route,
then run the terminal repair twice. No device, broker or production credentials.
"""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[2]
SERVICES = ROOT / "backend/services"
AE = SERVICES / "automation-engine"
LARAVEL = ROOT / "backend/laravel"
CRASH = 73


def record(work, stage, **details):
    with (work / "events").open("a") as out:
        print(json.dumps({"stage": stage, **details}), file=out, flush=True)


async def phase(name, work):
    from common.db import execute, fetch

    prefix = work.name.replace("_", "x")
    if name == "publish":
        from test_ae3lite_command_idempotency import _insert_fresh_solution_level, _mock_task
        from test_ae3lite_startup_recovery_integration import _insert_greenhouse, _insert_task, _insert_zone
        from ae3lite.domain.entities import PlannedCommand
        from ae3lite.infrastructure.gateways.command_publish_pipeline import CommandPublishPipeline
        from ae3lite.infrastructure.repositories import PgAeCommandRepository

        gh = await _insert_greenhouse(prefix)
        zone = await _insert_zone(prefix, greenhouse_id=gh)
        await _insert_fresh_solution_level(gh, zone)
        task = await _insert_task(zone, prefix=prefix, task_status="running", now=datetime.now(timezone.utc))
        uid = "nd-" + secrets.token_hex(6)
        node = (await fetch("INSERT INTO nodes(uid,zone_id,type) VALUES ($1,$2,'ph') RETURNING id", uid, zone))[0]["id"]
        channel = "pump_acid"
        params = {"ml": 5, "duration_ms": 2000}

        async def simulate_pulse(**request):
            cmd = request["cmd_id"]
            await execute(
                """INSERT INTO commands(zone_id,node_id,cmd_id,cmd,channel,params,status,source,created_at,updated_at)
                   VALUES ($1,$2,$3,'dose',$4,$5,'SENT','automation-engine',NOW(),NOW())""",
                zone, node, cmd, channel, params,
            )
            target = (await fetch(
                "SELECT g.uid AS gh,z.uid AS zone FROM greenhouses g JOIN zones z ON z.greenhouse_id=g.id WHERE z.id=$1",
                zone,
            ))[0]
            topic = f"hydro/{target['gh']}/{target['zone']}/{uid}/{channel}/command_response"
            (work / "state").write_text(json.dumps(dict(zone=zone, task=task, cmd=cmd, topic=topic)))
            record(work, "simulated_pulse", task=task, cmd_id=cmd, generation=0, duration_ms=1200)
            os._exit(CRASH)

        pipeline = CommandPublishPipeline(
            command_repository=PgAeCommandRepository(), history_logger_client=SimpleNamespace(publish=simulate_pulse),
        )
        dose = PlannedCommand(
            step_no=1, node_uid=uid, channel=channel,
            payload={"cmd": "dose", "params": params, "_ae3_dose_context": {
                "ml_per_sec": 2.5, "hold_sec": 60, "pid_type": "ph", "last_correction_kind": "ph_down",
            }},
        )
        await pipeline.publish(task=_mock_task(task, zone), command=dose, now=datetime.now(timezone.utc),
                               planner_step="correction:corr_dose_ph:pump_acid")
        raise AssertionError("The crash point was not reached")

    if name == "cleanup":
        from test_ae3lite_startup_recovery_integration import _cleanup
        if (work / "state").exists():
            state = json.loads((work / "state").read_text())
            await execute("DELETE FROM mqtt_inbox WHERE cmd_id=$1", state["cmd"])
            await execute("DELETE FROM pending_status_updates WHERE cmd_id=$1", state["cmd"])
            await execute("DELETE FROM pid_state WHERE zone_id=$1", state["zone"])
            await execute("DELETE FROM nodes WHERE zone_id=$1", state["zone"])
        await _cleanup(prefix)
        return

    state = json.loads((work / "state").read_text())
    task, cmd, zone = state["task"], state["cmd"], state["zone"]
    if name == "deliver":
        from handlers import command_response, inbox
        # The production inbox and HTTP client run unchanged. Suppress optional external observers.
        command_response.record_simulation_event = AsyncMock()
        command_response.chain_webhook.emit_execution_step = AsyncMock()
        message = json.dumps(dict(cmd_id=cmd, status="DONE", ts=int(time.time()), details={"duration_ms": 1200})).encode()
        for _ in range(2):
            await asyncio.wait_for(inbox.receive(state["topic"], message), timeout=15)
        receipt = await fetch("SELECT duplicates,outcome FROM mqtt_inbox WHERE cmd_id=$1", cmd)
        assert len(receipt) == 1 and tuple(receipt[0]) == (1, "queued"), receipt
        result = await fetch("SELECT status,duration_ms FROM commands WHERE cmd_id=$1", cmd)
        assert len(result) == 1 and tuple(result[0]) == ("DONE", 1200), result
        assert not await fetch("SELECT 1 FROM pending_status_updates WHERE cmd_id=$1", cmd)
        record(work, "laravel_done", deliveries=2, duplicates=1, cmd_id=cmd)
        return

    from ae3lite.application.use_cases.startup_recovery import StartupRecoveryUseCase
    from ae3lite.domain.errors import CommandPublishError
    from ae3lite.infrastructure.gateways import SequentialCommandGateway
    from ae3lite.infrastructure.repositories import PgAutomationTaskRepository, PgPidStateRepository
    from test_ae3lite_terminal_command_reconciliation import _TaskScopedCommands

    commands = _TaskScopedCommands(task)
    tasks = PgAutomationTaskRepository()
    hl = AsyncMock()
    hl.publish.side_effect = AssertionError("Dose replay")
    gateway = SequentialCommandGateway(task_repository=tasks, command_repository=commands,
                                       history_logger_client=hl, poll_interval_sec=0.05)
    if name == "restart":
        await execute("UPDATE ae_tasks SET claimed_by='worker-b', claim_generation=1 WHERE id=$1", task)
        row = await commands.get_by_task_step(task_id=task, step_no=1)
        assert row["publish_status"] == "published_unconfirmed"
        try:
            await commands.assert_publish_authority(task_id=task, owner="worker-a", claim_generation=0,
                                                    payload=row["payload"])
        except CommandPublishError as exc:
            assert "claim_ownership_lost" in str(exc)
        else:
            raise AssertionError("Stale owner still authorized")
        recovered = await tasks.get_by_id(task_id=task)
        result = await gateway.recover_waiting_command(task=recovered, now=datetime.now(timezone.utc))
        assert result["state"] == "waiting_command"
        await execute("UPDATE ae_tasks SET status='failed' WHERE id=$1", task)
        record(work, "restarted", generation=1, stale_owner_rejected=True, cmd_id=cmd, publishes=hl.publish.await_count)
    else:
        recovery = StartupRecoveryUseCase(
            task_repository=tasks, lease_repository=SimpleNamespace(), command_gateway=gateway,
            command_repository=commands, pid_state_repository=PgPidStateRepository(), use_startup_recovery_lock=False,
        )
        repaired, unresolved = await recovery._reconcile_terminal_task_commands(now=datetime.now(timezone.utc))
        assert (repaired, unresolved) == ((1, 0) if name == "repair" else (0, 0))
        rows = await fetch(
            """SELECT terminal_status,payload->'_ae3_dose_receipt' AS receipt,
                      payload->'_ae3_dose_accounted' AS accounted FROM ae_commands WHERE task_id=$1""", task,
        )
        assert len(rows) == 1 and rows[0]["terminal_status"] == "DONE" and rows[0]["accounted"] is True, rows
        receipt = rows[0]["receipt"]
        assert receipt["cmd_id"] == cmd and receipt["volume_ml"] == 3 and receipt["basis"] == "calibration"
        assert await fetch("SELECT 1 FROM pid_state WHERE zone_id=$1 AND pid_type='ph' AND last_output_ms=1200", zone)
        record(work, name, reconciled=repaired, publishes=hl.publish.await_count, receipt=receipt)
    hl.publish.assert_not_awaited()


def main():
    if (os.getenv("APP_ENV"), os.getenv("PG_DB"), os.getenv("PG_HOST")) != ("testing", "hydro_test", "127.0.0.1"):
        sys.exit("Requires APP_ENV=testing PG_DB=hydro_test PG_HOST=127.0.0.1")
    if len(sys.argv) > 1:
        asyncio.run(phase(sys.argv[1], Path(sys.argv[2])))
        return
    with tempfile.TemporaryDirectory(prefix="t20-") as tmp:
        work = Path(tmp)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            addr = f"127.0.0.1:{sock.getsockname()[1]}"
        token = secrets.token_hex(32)
        env = dict(os.environ, DB_CONNECTION="pgsql", DB_HOST="127.0.0.1", DB_DATABASE="hydro_test",
                   DB_PORT=os.getenv("PG_PORT", "5432"), DB_USERNAME=os.getenv("PG_USER", "hydro"),
                   DB_PASSWORD=os.getenv("PG_PASS", ""), APP_KEY="base64:" + base64.b64encode(os.urandom(32)).decode(),
                   APP_CONFIG_CACHE=tmp + "/config.php", APP_ROUTES_CACHE=tmp + "/routes.php",
                   CACHE_STORE="array", SESSION_DRIVER="array", QUEUE_CONNECTION="sync", LOG_CHANNEL="stderr", LOG_LEVEL="warning",
                   HISTORY_LOGGER_URL="http://127.0.0.1:1",
                   BROADCAST_CONNECTION="log", LARAVEL_API_URL="http://" + addr, HISTORY_LOGGER_API_TOKEN=token,
                   PY_INGEST_TOKEN=token, NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")

        def run(step):
            module = SERVICES / "history-logger" if step == "deliver" else AE
            paths = [module, SERVICES, AE / "tests/unit", os.getenv("PYTHONPATH", "")]
            result = subprocess.run([sys.executable, __file__, step, tmp], cwd=module, timeout=40,
                                    env=dict(env, PYTHONPATH=os.pathsep.join(map(str, paths))))
            if result.returncode != (CRASH if step == "publish" else 0):
                raise RuntimeError(f"T20 failed in {step}: {result.returncode}")

        server = subprocess.Popen(["php", "-S", addr, "public/index.php"], cwd=LARAVEL, env=env)
        try:
            run("publish")
            run("restart")
            if server.poll() is not None:
                raise RuntimeError("Test Laravel server failed to start")
            run("deliver")
            run("repair")
            run("replay")
            events = [json.loads(line) for line in (work / "events").read_text().splitlines()]
            assert events[-2]["receipt"] == events[-1]["receipt"]
            evidence = json.dumps({
                "test_only": True, "revision": os.getenv("GITHUB_SHA"), "events": events,
                "device": "simulated", "input": "history-logger inbox", "volume_measured": False,
            }, indent=2)
            print(evidence, flush=True)
            if path := os.getenv("T20_EVIDENCE_FILE"):
                Path(path).write_text(evidence + "\n")
        finally:
            server.terminate()
            server.wait(timeout=10)
            run("cleanup")


if __name__ == "__main__":
    main()
