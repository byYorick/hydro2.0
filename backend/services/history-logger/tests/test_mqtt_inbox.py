"""Transactional MQTT ingress on a migrated, disposable PostgreSQL database."""

import asyncio
import json
import os
import shutil
import socket
import sys
import time
from pathlib import Path
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio

import state
from common import db
from common.env import get_database_settings
from common.mqtt import MqttClient
from handlers import command_response, inbox


@pytest_asyncio.fixture
async def site(monkeypatch):
    cfg = get_database_settings()
    if cfg.pg_db != "hydro_test" or os.getenv("APP_ENV") != "testing":
        pytest.skip("requires migrated disposable hydro_test and APP_ENV=testing")
    pool = await asyncpg.create_pool(
        database=cfg.pg_db, host=cfg.pg_host, port=cfg.pg_port, user=cfg.pg_user, password=cfg.pg_pass,
        min_size=1, max_size=5, init=db._init_connection,
    )
    monkeypatch.setattr(db, "get_pool", AsyncMock(return_value=pool))
    monkeypatch.setattr(state, "shutdown_event", asyncio.Event())
    suffix = uuid4().hex[:12]
    uid = f"nd-{suffix}"
    zone = await pool.fetchval(
        "INSERT INTO zones(name,uid) VALUES ('T13',$1) RETURNING id", f"zn-{suffix}",
    )
    node = await pool.fetchval(
        "INSERT INTO nodes(uid,zone_id,type) VALUES ($1,$2,'ph') RETURNING id", uid, zone,
    )
    prefix = f"hydro/gh-test/zn-{suffix}/{uid}/"
    try:
        yield SimpleNamespace(pool=pool, zone=zone, node=node, uid=uid, prefix=prefix, cmd=f"cmd-{suffix}")
    finally:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM pending_status_updates WHERE cmd_id=$1", f"cmd-{suffix}")
                await conn.execute("DELETE FROM mqtt_inbox WHERE topic LIKE $1", prefix+"%")
                for table in ("commands", "zone_events", "nodes"):
                    await conn.execute(f"DELETE FROM {table} WHERE zone_id=$1", zone)
                await conn.execute("DELETE FROM zones WHERE id=$1", zone)
        await pool.close()


async def _seed_command(site):
    await site.pool.execute(
        """INSERT INTO commands(zone_id,node_id,cmd_id,cmd,channel,params,status,created_at,updated_at)
           VALUES ($1,$2,$3,'state','storage_state','{}','SENT',NOW(),NOW())""",
        site.zone, site.node, site.cmd,
    )


def _response(site, status, ts=1737979200):
    return json.dumps(dict(cmd_id=site.cmd, status=status, ts=ts, details={"snapshot": {"pump_main": False}})).encode()


@pytest.mark.asyncio
async def test_concurrent_retries_and_late_ack_do_not_replay_effects(site, monkeypatch):
    await _seed_command(site)
    topic = site.prefix + "storage_state/command_response"
    send = AsyncMock(side_effect=ConnectionError("Laravel unavailable"))
    monkeypatch.setattr(command_response, "deliver_status_to_laravel", send)
    await asyncio.gather(*(inbox.receive(topic, _response(site, "DONE")) for _ in range(6)))
    await inbox.receive(topic, _response(site, "ACK"))
    await inbox.receive(topic, _response(site, "DONE", 1737979201))
    await inbox.receive(topic, _response(site, "ERROR"))
    rows = await site.pool.fetch(
        "SELECT status, outcome, duplicates FROM mqtt_inbox WHERE cmd_id=$1 ORDER BY id", site.cmd,
    )
    assert [tuple(row) for row in rows] == [
        ("DONE", "queued", 5), ("ACK", "ignored", 0), ("DONE", "ignored", 0), ("ERROR", "uncertain", 0),
    ]
    send.assert_awaited_once()
    assert await site.pool.fetchval("SELECT count(*) FROM zone_events WHERE zone_id=$1", site.zone) == 1
    assert await site.pool.fetchval("SELECT status FROM pending_status_updates WHERE cmd_id=$1", site.cmd) == "DONE"


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["DONE", "TIMEOUT", "SEND_FAILED"])
async def test_ack_and_terminal_are_distinct_and_committed_before_http(site, monkeypatch, terminal):
    await _seed_command(site)
    topic = site.prefix + "storage_state/command_response"
    observed = []

    async def deliver(cmd, status, details):
        # A different session must already see both writes, before the HTTP request.
        row = await site.pool.fetchrow(
            """SELECT i.outcome, p.status FROM mqtt_inbox i JOIN pending_status_updates p USING (cmd_id, status)
               WHERE i.cmd_id=$1 AND i.status=$2""", cmd, status.value,
        )
        observed.append(tuple(row))
        return SimpleNamespace(delivered=True, queued=False, dropped=False)

    monkeypatch.setattr(command_response, "deliver_status_to_laravel", deliver)
    monkeypatch.setattr(command_response, "record_simulation_event", AsyncMock())
    monkeypatch.setattr(command_response.chain_webhook, "emit_execution_step", AsyncMock())
    for status in ("ACK", "ACK", terminal, terminal, "ACK"):
        await inbox.receive(topic, _response(site, status))
    assert observed == [("queued", "ACK"), ("queued", terminal)]
    assert not await site.pool.fetchval("SELECT 1 FROM pending_status_updates WHERE cmd_id=$1", site.cmd)


@pytest.mark.asyncio
async def test_legacy_activation_reasserts_after_release_in_same_second(site):
    topic = site.prefix + "system/event"
    stop = b'{"event_code":"emergency_stop_activated","ts":1737979200}'
    release = b'{"event_code":"emergency_stop_released","ts":1737979200}'
    for payload in (stop, stop, release, stop, release):
        await inbox.receive(topic, payload)
    row = await site.pool.fetchrow(
        "SELECT type,active FROM zone_estop_sources WHERE zone_id=$1", site.zone,
    )
    assert tuple(row) == ("EMERGENCY_STOP_ACTIVATED", True)
    assert await site.pool.fetchval("SELECT count(*) FROM zone_events WHERE zone_id=$1", site.zone) == 3
    assert await site.pool.fetchval("SELECT count(*) FROM mqtt_inbox WHERE topic=$1 AND ambiguous", topic) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("event_id", [0, "button-1"])
async def test_stop_retried_after_zone_becomes_resolvable(site, monkeypatch, event_id):
    from handlers import node_event

    topic = site.prefix + "system/event"
    payload = json.dumps(dict(event_code="emergency_stop_activated", boot_id="b", event_id=event_id)).encode()
    with monkeypatch.context() as patch:
        patch.setattr(node_event, "resolve_zone_id_for_node_event", AsyncMock(return_value=None))
        await inbox.receive(topic, payload)
    assert await site.pool.fetchval("SELECT outcome FROM mqtt_inbox WHERE topic=$1", topic) == "uncertain"
    await inbox.receive(topic, payload)
    await inbox.receive(topic, payload)
    assert await site.pool.fetchval("SELECT active FROM zone_estop_sources WHERE zone_id=$1", site.zone)
    assert await site.pool.fetchval("SELECT count(*) FROM zone_events WHERE zone_id=$1", site.zone) == 1
    row = await site.pool.fetchrow("SELECT outcome,duplicates,ambiguous FROM mqtt_inbox WHERE topic=$1", topic)
    assert tuple(row) == ("applied", 2, False)


@pytest.mark.asyncio
async def test_rollback_prevents_puback_until_retry_commits(site, monkeypatch):
    topic = site.prefix + "system/event"
    payload = b'{"event_code":"emergency_stop_activated","event_id":"press-1","ts":1737979200}'
    original = db.transaction
    failed, resume, ack = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def interrupt():
        async with original() as conn:
            yield conn
            if not failed.is_set():
                raise ConnectionError("lost connection before commit")

    async def pause(_):
        failed.set()
        await resume.wait()

    monkeypatch.setattr(db, "transaction", interrupt)
    monkeypatch.setattr(inbox, "asyncio", SimpleNamespace(sleep=pause))
    client = MqttClient.__new__(MqttClient)
    client._manual_ack = True
    client._event_loop = asyncio.get_running_loop()
    client._connection_generation = 1
    client._client = MagicMock()
    client._client.ack.side_effect = lambda *_: ack.set() or 0
    message = SimpleNamespace(topic=topic, payload=payload, qos=1, mid=17)
    client._wrap(inbox.receive, ack_after_handler=True)(None, None, message)
    await asyncio.wait_for(failed.wait(), 3)
    client._client.ack.assert_not_called()
    assert not await site.pool.fetchval("SELECT 1 FROM zone_estop_sources WHERE zone_id=$1", site.zone)
    assert not await site.pool.fetchval("SELECT 1 FROM mqtt_inbox WHERE topic=$1", topic)
    resume.set()
    await asyncio.wait_for(ack.wait(), 3)
    client._client.ack.assert_called_once_with(17, 1)
    assert await site.pool.fetchval("SELECT active FROM zone_estop_sources WHERE zone_id=$1", site.zone)
    assert await site.pool.fetchval("SELECT outcome FROM mqtt_inbox WHERE topic=$1", topic) == "applied"


@pytest.mark.asyncio
async def test_invalid_payload_is_audited_without_effects(site):
    topic = site.prefix + "system/event"
    for payload in (b'{', b'{"ts":NaN}', b'{"event_code":"bad\\u0000event"}'):
        await inbox.receive(topic, payload)
    assert await site.pool.fetchval("SELECT count(*) FROM mqtt_inbox WHERE topic=$1 AND outcome='rejected'", topic) == 3
    assert not await site.pool.fetchval("SELECT 1 FROM zone_events WHERE zone_id=$1", site.zone)


@asynccontextmanager
async def _subscriber(port, client_id, point, topic):
    env = dict(os.environ, MQTT_CLIENT_ID=client_id, MQTT_HOST="127.0.0.1", MQTT_PORT=str(port),
               MQTT_TLS="0", MQTT_CLEAN_SESSION="0", MQTT_USER="", MQTT_PASS="")
    env["PYTHONPATH"] = os.pathsep.join([str(Path(__file__).resolve().parents[1]),
                                         str(Path(__file__).resolve().parents[2]), env.get("PYTHONPATH", "")])
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(Path(__file__).with_name("mqtt_inbox_subscriber.py")), point, topic,
        env=env, stdout=asyncio.subprocess.PIPE,
    )
    try:
        await _read_until(process, "READY")
        yield process
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


async def _read_until(process, marker):
    recent = []
    async with asyncio.timeout(10):
        while line := await process.stdout.readline():
            recent = [*recent[-4:], line.decode(errors="replace").strip()]
            if marker in recent[-1]:
                return
        raise AssertionError(f"Child exited before {marker}: {recent}")


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("mosquitto") or not shutil.which("mosquitto_pub"),
                    reason="T13 requires a local Mosquitto 2 broker and clients")
@pytest.mark.parametrize("point", ["before_commit", "after_commit", "after_puback"])
@pytest.mark.parametrize("kind", ["event", "command_response"])
async def test_kill_and_resume_persistent_session(site, point, kind, capsys):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    # Mosquitto 2 runs in loopback-only mode without a config. Avoid reading
    # pytest temp files from a packaged broker confined by AppArmor.
    broker = await asyncio.create_subprocess_exec(
        "mosquitto", "-p", str(port), "-v", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    client_id = f"t13-{site.uid}"
    topic = site.prefix + "storage_state/" + kind
    started = time.monotonic()

    async def publish(data):
        proc = await asyncio.create_subprocess_exec(
            "mosquitto_pub", "-h", "127.0.0.1", "-p", str(port), "-q", "1", "-t", topic, "-m", data.decode(),
        )
        assert await asyncio.wait_for(proc.wait(), 5) == 0

    try:
        await _read_until(broker, "running")
        if kind == "command_response":
            await _seed_command(site)
            payload = _response(site, "DONE")
        else:
            payload = b'{"event_code":"emergency_stop_activated","event_id":"button","ts":1737979200}'
        async with _subscriber(port, client_id, point, topic) as first:
            await publish(payload)
            if point == "after_puback":
                await _read_until(broker, "Received PUBACK from " + client_id)
            else:
                await _read_until(first, "BARRIER " + point)
        killed = time.monotonic()
        count = await site.pool.fetchval("SELECT count(*) FROM mqtt_inbox WHERE topic=$1", topic)
        assert count == int(point != "before_commit")
        async with _subscriber(port, client_id, "restart", topic):
            # A second, distinct delivery fences the replay on the same connection.
            await publish(b'{}')
            async with asyncio.timeout(8):
                while True:
                    rows = await site.pool.fetch(
                        "SELECT outcome, duplicates FROM mqtt_inbox WHERE topic=$1 ORDER BY id", topic,
                    )
                    if len(rows) == 2 and sum(r["duplicates"] for r in rows) >= int(point == "after_commit"):
                        break
                    await asyncio.sleep(0.02)
            results = {r["outcome"]: r["duplicates"] for r in rows}
            expected = "applied" if kind == "event" else "queued"
            assert results == {expected: int(point == "after_commit"), "rejected": 0}
            assert await site.pool.fetchval("SELECT count(*) FROM zone_events WHERE zone_id=$1", site.zone) == 1
            if kind == "event":
                assert await site.pool.fetchval("SELECT active FROM zone_estop_sources WHERE zone_id=$1", site.zone)
            else:
                assert await site.pool.fetchval(
                    "SELECT count(*) FROM pending_status_updates WHERE cmd_id=$1 AND status='DONE'", site.cmd,
                ) == 1
            with capsys.disabled():
                print(f"T13 {kind} {point}: kill +{killed-started:.3f}s records={count}, "
                      f"restart +{time.monotonic()-started:.3f}s effects=1 duplicates={results[expected]}")
    finally:
        if broker.returncode is None:
            broker.terminate()
        await broker.wait()


@pytest.mark.asyncio
@pytest.mark.parametrize(("cmd", "channel"), [("dose", "pump_acid"), ("calibrate", "ph_sensor")])
async def test_late_done_is_delivered_once_only_for_its_target(site, monkeypatch, cmd, channel):
    await site.pool.execute(
        """INSERT INTO commands(zone_id,node_id,cmd_id,cmd,channel,params,status,created_at,updated_at)
           VALUES ($1,$2,$3,$4,$5,'{}','SENT',NOW(),NOW())""",
        site.zone, site.node, site.cmd, cmd, channel,
    )
    send = AsyncMock(return_value=SimpleNamespace(delivered=True, queued=False, dropped=False))
    monkeypatch.setattr(command_response, "deliver_status_to_laravel", send)
    monkeypatch.setattr(command_response, "record_simulation_event", AsyncMock())
    monkeypatch.setattr(command_response.chain_webhook, "emit_execution_step", AsyncMock())
    topic = site.prefix + channel + "/command_response"
    message = _response(site, "DONE")
    await inbox.receive(topic.replace(site.uid, "nd-other"), message)
    await inbox.receive(topic.replace(channel, "pump_base"), message)
    send.assert_not_awaited()
    await asyncio.gather(inbox.receive(topic, message), inbox.receive(topic, message))
    send.assert_awaited_once()
    assert await site.pool.fetchval(
        "SELECT duplicates FROM mqtt_inbox WHERE cmd_id=$1 AND outcome='queued'", site.cmd,
    ) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['early', 'late', 'foreign', 'changed_node', 'disabled', 'wrong_sensor'])
async def test_calibration_report_is_bound_to_pending_command(site, case):
    from handlers.config_report import _complete_sensor_calibrations_after_config_report

    channel = await site.pool.fetchval(
        """INSERT INTO node_channels(node_id, channel, type, metric, is_active)
           VALUES ($1,'ph_sensor','SENSOR','PH',$2) RETURNING id""", site.node, case != 'disabled',
    )
    await site.pool.execute(
        """INSERT INTO commands(zone_id,node_id,cmd_id,cmd,channel,params,status,created_at,updated_at)
           VALUES ($1,$2,$3,'calibrate','ph_sensor','{}','SENT',NOW(),NOW())""",
        site.zone, site.node, site.cmd,
    )
    meta = {'_sensor_node_id': site.node + int(case == 'changed_node'), 'sentinel': 123}
    cal = await site.pool.fetchval(
        """INSERT INTO sensor_calibrations(zone_id,node_channel_id,sensor_type,status,point_2_command_id,point_2_result,meta)
           VALUES ($1,$2,'ph','point_2_pending',$3,$4,$5) RETURNING id""",
        site.zone, channel, site.cmd, None if case == 'early' else 'DONE', meta,
    )
    if case == 'foreign':
        await site.pool.execute("UPDATE nodes SET zone_id=NULL WHERE id=$1", site.node)
    try:
        key = 'EC' if case == 'wrong_sensor' else 'PH'
        await _complete_sensor_calibrations_after_config_report(site.node, {'calibration': {key: {'slope': 1}}})
        row = await site.pool.fetchrow('SELECT status, meta FROM sensor_calibrations WHERE id=$1', cal)
        assert row['meta']['sentinel'] == 123
        assert row['status'] == ('completed' if case == 'late' else 'point_2_pending')
        if case == 'early':
            assert row['meta']['_report_for'] == site.cmd
        elif case == 'late':
            assert row['meta']['persisted_via_config_report'] is True
        else:
            assert row['meta'] == meta
    finally:
        if case == 'foreign':
            await site.pool.execute("UPDATE nodes SET zone_id=$1 WHERE id=$2", site.zone, site.node)
