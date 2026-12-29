"""T12. Real PostgreSQL reservations and process death with a local MQTT double."""

import asyncio
import json
import os
import sys
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import asyncpg
import pytest
from fastapi import HTTPException

from commands import drain, estop, lifecycle, publisher
from commands.dispatch import _cmd_publish_advisory_lock_key
from common.env import get_database_settings


async def _child(blocked: str) -> None:
    def publish(topic, body, *, qos, retain):
        payload = json.loads(body)
        assert topic.endswith("/system/command") and qos == 1 and not retain
        assert payload["cmd"] == "enter_safe_mode" and payload["params"] == {}
        assert payload["sig"] and payload["ts"]
        cmd_id = payload["cmd_id"]
        print(json.dumps([cmd_id, time.monotonic()]), flush=True)
        return SimpleNamespace(
            rc=0, wait_for_publish=lambda timeout: time.sleep(30 if cmd_id == blocked else 0),
            is_published=lambda: True,
        )

    mqtt = SimpleNamespace(
        is_connected=lambda: True, _client=SimpleNamespace(_client=SimpleNamespace(publish=publish)),
    )
    with patch.object(publisher, "get_mqtt_client", AsyncMock(return_value=mqtt)), \
         patch.object(publisher, "send_status_to_laravel", AsyncMock()), \
         patch.object(publisher.chain_webhook, "emit_execution_step", AsyncMock()), \
         patch.object(publisher, "emit_command_send_failed_alert", AsyncMock()):
        await estop.operator_stop_worker(asyncio.Event())


async def _seed(db, suffix):
    gh = await db.fetchval(
        "INSERT INTO greenhouses (uid,name,provisioning_token) VALUES ($1,'T12',$2) RETURNING id",
        f"gh-{suffix}", suffix,
    )
    zone = await db.fetchval(
        "INSERT INTO zones (uid,name,greenhouse_id) VALUES ($1,'T12',$2) RETURNING id", f"zn-{suffix}", gh,
    )
    entries = []
    for i in range(6):
        uid = f"nd-{suffix}-{i}"
        node = await db.fetchval(
            """INSERT INTO nodes (uid,zone_id,type,config)
               VALUES ($1,$2,'ph',jsonb_build_object('node_secret',$3::text)) RETURNING id""",
            uid, zone, uuid4().hex,
        )
        entries.append(dict(node_uid=uid, node_id=node, cmd_id=str(uuid4())))
    payload = dict(source="operator", dispatch=dict(action="engage", commands=entries))
    await db.execute(
        """INSERT INTO zone_events (zone_id,type,payload_json,created_at)
           VALUES ($1,'EMERGENCY_STOP_ACTIVATED',$2,NOW())""", zone, json.dumps(payload),
    )
    for entry in entries:
        await db.execute(
            """INSERT INTO commands (zone_id,node_id,cmd_id,cmd,channel,source,status,params,created_at,updated_at)
               VALUES ($1,$2,$3,'enter_safe_mode','system','operator_estop','QUEUED','{}',
                       NOW() - INTERVAL '2 minutes', NOW())""",
            zone, entry["node_id"], entry["cmd_id"],
        )
    # No release may ever be recovered via the STOP worker.
    await db.execute("UPDATE commands SET cmd='exit_safe_mode' WHERE cmd_id=$1", entries[-2]["cmd_id"])
    # A reassigned node must never receive the old command.
    await db.execute("UPDATE nodes SET uid = uid || '-new' WHERE id = $1", entries[-1]["node_id"])
    return gh, zone, [entry["cmd_id"] for entry in entries]


async def _run_until(db, zone, blocked, expected):
    env = dict(os.environ, PG_POOL_MAX_SIZE="5")
    env.pop("PYTEST_CURRENT_TEST", None)  # Normal pool across the child process, not pytest's single connection.
    process = await asyncio.create_subprocess_exec(
        sys.executable, __file__, blocked, env=env, stdout=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(12):
            while True:
                assert process.returncode is None
                rows = await db.fetch("SELECT cmd_id,status FROM commands WHERE zone_id=$1", zone)
                if dict(rows) == expected:
                    break
                await asyncio.sleep(0.02)
    finally:
        if process.returncode is None:
            process.kill()
        output, _ = await process.communicate()
    return [json.loads(line) for line in output.splitlines()]


@pytest.mark.asyncio
async def test_slow_first_node_and_hard_restart(capsys):
    settings = get_database_settings()
    if settings.pg_db != "hydro_test" or os.getenv("APP_ENV") != "testing":
        pytest.skip("requires migrated disposable hydro_test and APP_ENV=testing")
    db = await asyncpg.connect(
        host=settings.pg_host, port=settings.pg_port, user=settings.pg_user,
        password=settings.pg_pass, database=settings.pg_db,
    )
    zone = None
    try:
        assert not await db.fetchval("SELECT 1 FROM commands WHERE source='operator_estop' AND status='QUEUED'")
        async with db.transaction():
            gh, zone, ids = await _seed(db, uuid4().hex[:10])
        # Deliberately older than the ordinary recovery cutoff. Only the STOP worker owns these jobs.
        candidates = await drain._claim_stale_queued_command_rows(stale_after_seconds=0, limit=100)
        assert not set(ids).intersection(row["cmd_id"] for row in candidates)
        expected = dict.fromkeys(ids, "SENT")
        expected[ids[0]] = "QUEUED"
        expected[ids[-1]] = expected[ids[-2]] = "INVALID"
        started = time.monotonic()
        first = await _run_until(db, zone, ids[0], expected)
        assert sorted(cmd for cmd, _ in first) == sorted(ids[:-2])
        killed = time.monotonic()
        expected[ids[0]] = "SENT"
        second = await _run_until(db, zone, "", expected)
        assert [cmd for cmd, _ in second] == [ids[0]]
        for cmd_id in ids:
            assert await db.fetchval("SELECT pg_try_advisory_xact_lock($1::bigint)", _cmd_publish_advisory_lock_key(cmd_id))
        with capsys.disabled():
            for cmd, at in first:
                print(f"T12 +{at-started:.3f}s node {ids.index(cmd)+1} STOP {cmd}")
            print(f"T12 +{killed-started:.3f}s SIGKILL, nodes 2-4 SENT, nodes 5-6 INVALID")
            print(f"T12 +{second[0][1]-started:.3f}s node 1 STOP {second[0][0]} after restart")
    finally:
        if zone is not None:
            async with db.transaction():
                for table in ("commands", "zone_events", "nodes"):
                    await db.execute(f"DELETE FROM {table} WHERE zone_id=$1", zone)
                await db.execute("DELETE FROM zones WHERE id=$1", zone)
                await db.execute("DELETE FROM greenhouses WHERE id=$1", gh)
        await db.close()


@pytest.mark.asyncio
async def test_http_cannot_replay_reserved_stop():
    with patch.object(lifecycle, "fetch", AsyncMock(return_value=[dict(source="operator_estop")])):
        with pytest.raises(HTTPException) as exc:
            await lifecycle.ensure_command_for_publish(
                cmd_id="reserved", zone_id=1, node_id=2, node_uid="nd-2", channel="system",
                cmd_name="enter_safe_mode", params={}, command_source="api",
            )
        assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_superseded_during_reconnect_cannot_reach_wire(monkeypatch):
    @asynccontextmanager
    async def claim(_):
        yield True

    target = (41, 12, "nd-reconnect")
    current = AsyncMock(side_effect=[target, target, None])
    abandon = AsyncMock()
    wire = AsyncMock()
    client = SimpleNamespace(
        is_connected=iter([False, True]).__next__, start=AsyncMock(),
        _client=SimpleNamespace(_client=SimpleNamespace(publish=wire)),
    )
    monkeypatch.setattr(estop, "_try_claim_cmd_for_publish", claim)
    monkeypatch.setattr(estop, "_current_target", current)
    monkeypatch.setattr(estop, "_abandon_non_republishable_command", abandon)
    monkeypatch.setattr(estop, "_resolve_node_secret", AsyncMock(return_value="test-key"))
    monkeypatch.setattr(estop, "resolve_effective_gh_uid", AsyncMock(return_value="gh-1"))
    monkeypatch.setattr(estop, "resolve_zone_uid_for_command_publish", AsyncMock(return_value="zn-1"))
    monkeypatch.setattr(publisher, "get_mqtt_client", AsyncMock(return_value=client))
    monkeypatch.setattr(publisher, "mark_command_send_failed", AsyncMock())
    monkeypatch.setattr(estop, "mark_command_send_failed", AsyncMock())
    await estop._dispatch_stop("obsolete")
    client.start.assert_awaited_once()
    wire.assert_not_called()
    abandon.assert_awaited_once_with(cmd_id="obsolete", reason="stale_operator_stop")


if __name__ == "__main__":
    asyncio.run(_child(sys.argv[1]))
