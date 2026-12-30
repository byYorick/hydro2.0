"""T14: MQTT ingress, Redis serialization, PostgreSQL and the AE3 pH decision window."""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio

import state
import telemetry_processing as tp
from common import db
from common.env import get_database_settings
from common.redis_queue import QueueEntry, TelemetryQueueItem
from telemetry import ingress
from telemetry.runtime_records import TelemetryBatchResult


@pytest_asyncio.fixture
async def meter(monkeypatch):
    cfg = get_database_settings()
    if cfg.pg_db != "hydro_test" or os.getenv("APP_ENV") != "testing":
        pytest.skip("requires a migrated disposable hydro_test with APP_ENV=testing")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "automation-engine"))
    from ae3lite.infrastructure.read_models import zone_runtime_monitor

    pool = await asyncpg.create_pool(
        database=cfg.pg_db, host=cfg.pg_host, port=cfg.pg_port, user=cfg.pg_user, password=cfg.pg_pass,
        min_size=1, max_size=3, init=db._init_connection,
    )
    get_pool = AsyncMock(return_value=pool)
    monkeypatch.setattr(db, "get_pool", get_pool)
    monkeypatch.setattr(zone_runtime_monitor, "get_pool", get_pool)
    key = uuid4().hex[:12]
    gh = await pool.fetchval(
        "INSERT INTO greenhouses(uid,name,timezone,provisioning_token) VALUES ($1,'T14','UTC',$2) RETURNING id",
        f"gh-{key}", f"pt-{key}",
    )
    try:
        zone = await pool.fetchval(
            "INSERT INTO zones(name,uid,greenhouse_id) VALUES ('T14',$1,$2) RETURNING id", f"zn-{key}", gh,
        )
        sensor = await pool.fetchval(
            """INSERT INTO sensors(greenhouse_id,zone_id,scope,type,label,unit,is_active)
               VALUES ($1,$2,'inside','PH','ph','pH',true) RETURNING id""", gh, zone,
        )
        yield pool, zone, sensor, zone_runtime_monitor.PgZoneRuntimeMonitor()
    finally:
        await pool.execute("DELETE FROM sensors WHERE greenhouse_id=$1", gh)
        await pool.execute("DELETE FROM zones WHERE greenhouse_id=$1", gh)
        await pool.execute("DELETE FROM greenhouses WHERE id=$1", gh)
        await pool.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("single", [False, True])
async def test_only_a_complete_fresh_ph_window_can_pass(meter, monkeypatch, single):
    from ae3lite.application.services.decision_window_reader import DecisionWindowReader

    pool, zone, sensor, monitor = meter
    queue = AsyncMock()
    queue.push.return_value = True
    monkeypatch.setattr(state, "telemetry_queue", queue)
    monkeypatch.setattr(ingress, "emit_telemetry_anomaly_alert", AsyncMock())
    now = datetime.now(timezone.utc).replace(microsecond=0)
    epoch = int(now.timestamp())

    async def write(points):
        items = []
        for raw_ts, value in points:
            data = {"value": value, "metric_type": "PH", "_time": {"quality": "GOOD"}}
            if raw_ts is not None:
                data["ts"] = raw_ts
            await ingress.handle_telemetry("hydro/gh-test/zn-test/nd-test/ph/telemetry", json.dumps(data).encode())
            raw = queue.push.await_args.args[0].to_json()
            entry = QueueEntry(raw=raw, item=TelemetryQueueItem.from_json(raw))
            sample, = tp._queue_entries_to_samples([entry])
            items.append(dict(sample=sample, sensor_id=sensor, zone_id=zone, entry=entry))
        result = TelemetryBatchResult()
        if single:
            for item in items:
                assert await tp._insert_telemetry_sample_item(item, result)
        else:
            _, count = await tp._persist_batch_samples(resolved_with_sensor=items, result=result)
            assert count == len(items)
        assert not result.entries_to_requeue and not result.entries_to_dead

    reader = DecisionWindowReader(runtime_monitor=monitor)

    async def decision(n):
        result = await reader.read(
            zone_id=zone, sensor_type="PH", telemetry_max_age_sec=30, now=now,
            config=dict(window_min_samples=3, stability_max_slope=0.1, decision_window_sec=8, telemetry_period_sec=2),
        )
        print(f"T14 AE3 samples={result.sample_count} ready={result.ready} reason={result.reason} value={result.value}")
        assert result.sample_count == n
        if n == 3:
            assert result.reason == "insufficient_window_span"
        if n == 4:
            assert result.value == 6
        return result.ready

    await write([(None, 1), (123, 2), (epoch+900, 3), (epoch-7200, 4)])
    rows = await pool.fetch(
        "SELECT ts,quality,metadata FROM telemetry_samples WHERE sensor_id=$1 ORDER BY value", sensor,
    )
    assert [r["quality"] for r in rows] == ["UNCERTAIN"] * 4
    info = [r["metadata"]["time"] for r in rows]
    for row, t in zip(rows, info):
        print(f"T14 DB single={single} ts={row['ts']} quality={row['quality']} {json.dumps(t)}")
    assert [t["reason"] for t in info] == ["missing", "below_minimum", "future", "delayed"]
    assert [t["replaced"] for t in info] == [True, True, True, False]
    assert [t["raw_ts"] for t in info] == [None, 123, epoch+900, epoch-7200]
    assert all(t["received_at"] for t in info)
    assert rows[-1]["ts"] == (now - timedelta(hours=2)).replace(tzinfo=None)
    assert not await pool.fetchval("SELECT 1 FROM telemetry_last WHERE sensor_id=$1", sensor)
    assert not await decision(0)
    await write([(epoch-6, 6), ((epoch-4)*1000, 6), ((now-timedelta(seconds=2)).isoformat(), 6)])
    assert not await decision(3)
    await write([(epoch, 6), (epoch+900, 9)])
    assert await decision(4)
    last = await pool.fetchrow("SELECT last_value,last_quality FROM telemetry_last WHERE sensor_id=$1", sensor)
    print(f"T14 telemetry_last value={last['last_value']} quality={last['last_quality']}")
    assert tuple(last) == (6, "GOOD")


def test_legacy_queue_does_not_promote_a_possible_substitution():
    item = TelemetryQueueItem(node_uid="nd-test", metric_type="PH", value=6, ts=datetime.now(timezone.utc))
    sample, = tp._queue_entries_to_samples([QueueEntry(raw=item.to_json(), item=item)])
    assert tp._persist_quality_for_sample(sample) == "UNCERTAIN"
    assert sample.raw["_time"]["reason"] == "legacy_queue"


@pytest.mark.parametrize("delta,reason", [(-301, "delayed"), (-300, None), (2, None), (3, "future")])
def test_clock_skew_boundaries_are_utc(delta, reason):
    from telemetry.measurement_time import measurement_time

    received = datetime(2026, 12, 1, tzinfo=timezone.utc)
    measured = received + timedelta(seconds=delta)
    wire = measured.astimezone(timezone(timedelta(hours=3))).isoformat()
    stored, info = measurement_time(wire, received)
    assert info["reason"] == reason
    assert info["measured_at"] == measured.isoformat()
    assert stored == (received if reason == "future" else measured)
