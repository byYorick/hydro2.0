"""Интеграционный тест greenhouse climate tick: intent → run_tick → HL publish → commands=DONE → state.

HTTP-ingress `POST /greenhouses/{id}/start-climate-tick` только ставит BackgroundTask и вызывает тот же
`run_greenhouse_climate_tick`; здесь проверяем полный DB-пайплайн исполнителя и ожидание терминального
статуса в `commands` (как делает runtime через `_wait_command_terminal`).

Реальный history-logger и MQTT в этом тесте не поднимаются: клиент подменяется фейком, который
вставляет строку `commands` со статусом `DONE` и тем же `cmd_id`, что возвращает HL-контракт.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

import pytest

from ae3lite.greenhouse_climate.run_tick import run_greenhouse_climate_tick
from common.db import execute, fetch


class _FakeHistoryLoggerClient:
    """Имитирует HL: фиксирует вызовы и сразу создаёт `commands` со статусом DONE (как после node response)."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def publish(
        self,
        *,
        greenhouse_uid: str,
        zone_id: int,
        node_uid: str,
        channel: str,
        cmd: str,
        params: Mapping[str, Any],
        cmd_id: str | None = None,
    ) -> str:
        cid = (cmd_id or str(uuid.uuid4())).strip()
        self.calls.append(
            {
                "greenhouse_uid": greenhouse_uid,
                "zone_id": zone_id,
                "node_uid": node_uid,
                "channel": channel,
                "cmd": cmd,
                "params": dict(params),
                "cmd_id": cid,
            }
        )
        await execute(
            """
            INSERT INTO commands (
                zone_id,
                channel,
                cmd,
                params,
                status,
                cmd_id,
                source,
                created_at,
                updated_at
            )
            VALUES ($1, $2, $3, $4::jsonb, 'DONE', $5, 'automation-engine', NOW(), NOW())
            """,
            zone_id,
            channel,
            cmd,
            json.dumps(dict(params)),
            cid,
        )
        return cid


class _FakeAlertPublisher:
    def __init__(self) -> None:
        self.active: list[dict[str, Any]] = []
        self.resolved: list[dict[str, Any]] = []

    async def raise_active(self, **kwargs: Any) -> bool:
        self.active.append(dict(kwargs))
        return True

    async def resolve(self, **kwargs: Any) -> bool:
        self.resolved.append(dict(kwargs))
        return True


def _bundle_config() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "greenhouse": {
            "logic_profile": {
                "active_mode": "working",
                "profiles": {
                    "working": {
                        "subsystems": {
                            "climate": {
                                "enabled": True,
                                "control_mode": "auto",
                                "execution": {
                                    "decision_interval_sec": 60,
                                    "min_command_interval_sec": 0,
                                    "max_step_pct": 25,
                                    "position_deadband_pct": 0,
                                    "sensor_freshness_sec": 7200,
                                    "day_schedule": {
                                        "start_local": "00:00",
                                        "end_local": "23:59",
                                    },
                                    "command_terminal_timeout_sec": 5,
                                    "command_poll_sec": 0.15,
                                    "greenhouse_targets": {
                                        "temp_max_c": 28,
                                        "temp_min_c": 18,
                                        "humidity_min_pct": 40,
                                        "humidity_max_pct": 95,
                                    },
                                    "temp_full_open_delta_c": 2,
                                    "day_min_open_pct": 0,
                                    "day_max_open_pct": 100,
                                    "night_min_open_pct": 0,
                                    "night_max_open_pct": 100,
                                },
                            }
                        }
                    }
                },
            }
        },
    }


def _disabled_bundle_config_without_targets() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "greenhouse": {
            "logic_profile": {
                "active_mode": "working",
                "profiles": {
                    "working": {
                        "subsystems": {
                            "climate": {
                                "enabled": False,
                                "control_mode": "auto",
                                "execution": {
                                    "decision_interval_sec": 60,
                                },
                            }
                        }
                    }
                },
            }
        },
    }


async def _cleanup_greenhouse(*, greenhouse_id: int, zone_id: int, sensor_ids: list[int]) -> None:
    await execute("DELETE FROM greenhouse_automation_intents WHERE greenhouse_id = $1", greenhouse_id)
    await execute("DELETE FROM greenhouse_automation_leases WHERE greenhouse_id = $1", greenhouse_id)
    await execute("DELETE FROM greenhouse_automation_state WHERE greenhouse_id = $1", greenhouse_id)
    await execute("DELETE FROM greenhouse_automation_tasks WHERE greenhouse_id = $1", greenhouse_id)
    await execute("DELETE FROM greenhouse_manual_overrides WHERE greenhouse_id = $1", greenhouse_id)
    await execute("DELETE FROM automation_effective_bundles WHERE scope_type = 'greenhouse' AND scope_id = $1", greenhouse_id)
    for sid in sensor_ids:
        await execute("DELETE FROM telemetry_last WHERE sensor_id = $1", sid)
        await execute("DELETE FROM sensors WHERE id = $1", sid)
    await execute("DELETE FROM commands WHERE zone_id = $1", zone_id)
    await execute(
        """
        DELETE FROM channel_bindings
        WHERE infrastructure_instance_id IN (
            SELECT id FROM infrastructure_instances
            WHERE owner_type = 'greenhouse' AND owner_id = $1
        )
        """,
        greenhouse_id,
    )
    await execute("DELETE FROM infrastructure_instances WHERE owner_type = 'greenhouse' AND owner_id = $1", greenhouse_id)
    await execute("DELETE FROM node_channels WHERE node_id IN (SELECT id FROM nodes WHERE zone_id = $1)", zone_id)
    await execute("DELETE FROM nodes WHERE zone_id = $1", zone_id)
    await execute("DELETE FROM zones WHERE id = $1", zone_id)
    await execute("DELETE FROM greenhouses WHERE id = $1", greenhouse_id)


@pytest.mark.asyncio
async def test_disabled_greenhouse_climate_tick_does_not_require_targets() -> None:
    prefix = f"gh-disabled-{uuid.uuid4().hex[:12]}"
    gh_uid = f"gh-{uuid.uuid4().hex[:20]}"
    fake_hl = _FakeHistoryLoggerClient()
    fake_alerts = _FakeAlertPublisher()

    gh_rows = await fetch(
        """
        INSERT INTO greenhouses (uid, name, timezone, provisioning_token, created_at, updated_at)
        VALUES ($1, $2, 'UTC', $3, NOW(), NOW())
        RETURNING id
        """,
        gh_uid,
        prefix,
        f"pt-{uuid.uuid4().hex[:24]}",
    )
    greenhouse_id = int(gh_rows[0]["id"])
    rev = uuid.uuid4().hex
    await execute(
        """
        INSERT INTO automation_effective_bundles (
            scope_type, scope_id, bundle_revision, schema_revision, config, violations, status, compiled_at, inputs_checksum, created_at, updated_at
        )
        VALUES ('greenhouse', $1, $2, '1', $3::jsonb, '[]'::jsonb, 'valid', NOW(), $4, NOW(), NOW())
        """,
        greenhouse_id,
        rev,
        _disabled_bundle_config_without_targets(),
        rev,
    )
    await execute(
        """
        INSERT INTO greenhouse_automation_state (
            greenhouse_id, climate_enabled, control_mode, left_position_pct, right_position_pct,
            recommended_left_position_pct, recommended_right_position_pct,
            created_at, updated_at
        )
        VALUES ($1, false, 'auto', 10, 20, 10, 20, NOW(), NOW())
        """,
        greenhouse_id,
    )
    idem = f"idem-{uuid.uuid4().hex}"
    await execute(
        """
        INSERT INTO greenhouse_automation_intents (
            greenhouse_id, intent_type, task_type, intent_source, idempotency_key, status, created_at, updated_at
        )
        VALUES ($1, 'GREENHOUSE_CLIMATE_TICK', 'greenhouse_climate_tick', 'pytest', $2, 'pending', NOW(), NOW())
        """,
        greenhouse_id,
        idem,
    )

    try:
        result = await run_greenhouse_climate_tick(
            greenhouse_id=greenhouse_id,
            idempotency_key=idem,
            history_logger_client=fake_hl,
            alert_publisher=fake_alerts,
        )
        assert result.get("status") == "completed", result
        assert result.get("reason") == "climate_disabled", result
        assert fake_hl.calls == []

        intents = await fetch(
            "SELECT status, error_code FROM greenhouse_automation_intents WHERE greenhouse_id = $1 AND idempotency_key = $2",
            greenhouse_id,
            idem,
        )
        assert intents and str(intents[0]["status"]).lower() == "completed"

        st = await fetch(
            "SELECT climate_enabled, decision_reason, active_alerts_summary FROM greenhouse_automation_state WHERE greenhouse_id = $1",
            greenhouse_id,
        )
        assert st
        assert bool(st[0]["climate_enabled"]) is False
        assert st[0]["decision_reason"] == "climate_disabled"
        assert st[0]["active_alerts_summary"] == []
        assert fake_alerts.active == []
        assert {item["code"] for item in fake_alerts.resolved} >= {
            "GREENHOUSE_WEATHER_STATION_STALE",
            "GREENHOUSE_VENT_COMMAND_FAILED",
        }
    finally:
        await _cleanup_greenhouse(greenhouse_id=greenhouse_id, zone_id=-1, sensor_ids=[])


@pytest.mark.asyncio
async def test_greenhouse_climate_tick_intent_to_done_updates_state() -> None:
    prefix = f"gh-tick-{uuid.uuid4().hex[:12]}"
    gh_uid = f"gh-{uuid.uuid4().hex[:20]}"
    z_uid = f"zn-{uuid.uuid4().hex[:20]}"
    fake_hl = _FakeHistoryLoggerClient()
    fake_alerts = _FakeAlertPublisher()
    sensor_ids: list[int] = []

    gh_rows = await fetch(
        """
        INSERT INTO greenhouses (uid, name, timezone, provisioning_token, created_at, updated_at)
        VALUES ($1, $2, 'UTC', $3, NOW(), NOW())
        RETURNING id
        """,
        gh_uid,
        prefix,
        f"pt-{uuid.uuid4().hex[:24]}",
    )
    greenhouse_id = int(gh_rows[0]["id"])

    z_rows = await fetch(
        """
        INSERT INTO zones (greenhouse_id, name, uid, status, automation_runtime, created_at, updated_at)
        VALUES ($1, $2, $3, 'online', 'ae3', NOW(), NOW())
        RETURNING id
        """,
        greenhouse_id,
        f"{prefix}-zone",
        z_uid,
    )
    zone_id = int(z_rows[0]["id"])

    node_left_uid = f"nd-{uuid.uuid4().hex[:16]}"
    node_right_uid = f"nd-{uuid.uuid4().hex[:16]}"
    n_left = await fetch(
        """
        INSERT INTO nodes (zone_id, uid, name, type, status, lifecycle_state, created_at, updated_at)
        VALUES ($1, $2, $3, 'relay', 'online', 'ACTIVE', NOW(), NOW())
        RETURNING id
        """,
        zone_id,
        node_left_uid,
        f"{prefix}-vent-l",
    )
    n_right = await fetch(
        """
        INSERT INTO nodes (zone_id, uid, name, type, status, lifecycle_state, created_at, updated_at)
        VALUES ($1, $2, $3, 'relay', 'online', 'ACTIVE', NOW(), NOW())
        RETURNING id
        """,
        zone_id,
        node_right_uid,
        f"{prefix}-vent-r",
    )
    left_node_id = int(n_left[0]["id"])
    right_node_id = int(n_right[0]["id"])

    nc_left = await fetch(
        """
        INSERT INTO node_channels (node_id, channel, type, is_active, created_at, updated_at)
        VALUES ($1, 'roof_vent_left', 'ACTUATOR', true, NOW(), NOW())
        RETURNING id
        """,
        left_node_id,
    )
    nc_right = await fetch(
        """
        INSERT INTO node_channels (node_id, channel, type, is_active, created_at, updated_at)
        VALUES ($1, 'roof_vent_right', 'ACTUATOR', true, NOW(), NOW())
        RETURNING id
        """,
        right_node_id,
    )

    inst = await fetch(
        """
        INSERT INTO infrastructure_instances (owner_type, owner_id, asset_type, label, required, created_at, updated_at)
        VALUES ('greenhouse', $1, 'VENT', $2, false, NOW(), NOW())
        RETURNING id
        """,
        greenhouse_id,
        f"{prefix}-vent-inst",
    )
    infra_id = int(inst[0]["id"])

    await execute(
        """
        INSERT INTO channel_bindings (infrastructure_instance_id, node_channel_id, direction, role, created_at, updated_at)
        VALUES ($1, $2, 'actuator', 'vent_actuator', NOW(), NOW()),
               ($1, $3, 'actuator', 'vent_actuator', NOW(), NOW())
        """,
        infra_id,
        int(nc_left[0]["id"]),
        int(nc_right[0]["id"]),
    )

    cfg = _bundle_config()
    rev = uuid.uuid4().hex
    await execute(
        """
        INSERT INTO automation_effective_bundles (
            scope_type, scope_id, bundle_revision, schema_revision, config, violations, status, compiled_at, inputs_checksum, created_at, updated_at
        )
        VALUES ('greenhouse', $1, $2, '1', $3::jsonb, '[]'::jsonb, 'valid', NOW(), $4, NOW(), NOW())
        """,
        greenhouse_id,
        rev,
        cfg,
        rev,
    )

    s_rows = await fetch(
        """
        INSERT INTO sensors (greenhouse_id, zone_id, node_id, scope, type, label, is_active, created_at, updated_at)
        VALUES ($1, $2, NULL, 'inside', 'TEMPERATURE', 'temp_air', true, NOW(), NOW())
        RETURNING id
        """,
        greenhouse_id,
        zone_id,
    )
    sensor_id = int(s_rows[0]["id"])
    sensor_ids.append(sensor_id)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    await execute(
        """
        INSERT INTO telemetry_last (sensor_id, last_value, last_ts, last_quality, updated_at)
        VALUES ($1, 32.0, $2, 'GOOD', NOW())
        """,
        sensor_id,
        now,
    )

    await execute(
        """
        INSERT INTO greenhouse_automation_state (
            greenhouse_id, climate_enabled, control_mode, left_position_pct, right_position_pct,
            recommended_left_position_pct, recommended_right_position_pct,
            created_at, updated_at
        )
        VALUES ($1, false, 'auto', 0, 0, 0, 0, NOW(), NOW())
        """,
        greenhouse_id,
    )

    idem = f"idem-{uuid.uuid4().hex}"
    await execute(
        """
        INSERT INTO greenhouse_automation_intents (
            greenhouse_id, intent_type, task_type, intent_source, idempotency_key, status, created_at, updated_at
        )
        VALUES ($1, 'GREENHOUSE_CLIMATE_TICK', 'greenhouse_climate_tick', 'pytest', $2, 'pending', NOW(), NOW())
        """,
        greenhouse_id,
        idem,
    )

    try:
        result = await run_greenhouse_climate_tick(
            greenhouse_id=greenhouse_id,
            idempotency_key=idem,
            history_logger_client=fake_hl,
            alert_publisher=fake_alerts,
        )
        assert result.get("status") == "ok", result

        assert len(fake_hl.calls) >= 1
        for c in fake_hl.calls:
            assert c["cmd"] == "set_position"
            assert c["greenhouse_uid"] == gh_uid
            assert int(c["zone_id"]) == zone_id

        intents = await fetch(
            "SELECT status, error_code FROM greenhouse_automation_intents WHERE greenhouse_id = $1 AND idempotency_key = $2",
            greenhouse_id,
            idem,
        )
        assert intents and str(intents[0]["status"]).lower() == "completed"
        assert {item["code"] for item in fake_alerts.active} >= {
            "GREENHOUSE_WEATHER_STATION_STALE",
        }

        st = await fetch("SELECT left_position_pct, right_position_pct, climate_enabled FROM greenhouse_automation_state WHERE greenhouse_id = $1", greenhouse_id)
        assert st
        assert bool(st[0]["climate_enabled"]) is True
        assert int(st[0]["left_position_pct"]) > 0 or int(st[0]["right_position_pct"]) > 0

        for c in fake_hl.calls:
            rows = await fetch("SELECT status FROM commands WHERE cmd_id = $1 LIMIT 1", c["cmd_id"])
            assert rows and str(rows[0]["status"]).upper() == "DONE"
    finally:
        await _cleanup_greenhouse(greenhouse_id=greenhouse_id, zone_id=zone_id, sensor_ids=sensor_ids)


@pytest.mark.asyncio
async def test_greenhouse_climate_busy_lease_from_same_worker_returns_intent_to_pending() -> None:
    from ae3lite.greenhouse_climate.run_tick import resolve_greenhouse_lease_owner, run_greenhouse_climate_tick

    prefix = f"gh-busy-{uuid.uuid4().hex[:12]}"
    gh_uid = f"gh-{uuid.uuid4().hex[:20]}"
    fake_hl = _FakeHistoryLoggerClient()
    idem = f"busy-{uuid.uuid4().hex}"
    owner_a = resolve_greenhouse_lease_owner(worker_owner="worker-a")
    gh_rows = await fetch(
        """
        INSERT INTO greenhouses (uid, name, timezone, provisioning_token, created_at, updated_at)
        VALUES ($1, $2, 'UTC', $3, NOW(), NOW())
        RETURNING id
        """,
        gh_uid,
        prefix,
        f"pt-{uuid.uuid4().hex[:24]}",
    )
    greenhouse_id = int(gh_rows[0]["id"])
    zone_id = 0
    sensor_ids: list[int] = []
    try:
        await execute(
            """
            INSERT INTO greenhouse_automation_intents (
                greenhouse_id, intent_type, task_type, intent_source, idempotency_key, status, created_at, updated_at
            )
            VALUES ($1, 'GREENHOUSE_CLIMATE_TICK', 'greenhouse_climate_tick', 'pytest', $2, 'pending', NOW(), NOW())
            """,
            greenhouse_id,
            idem,
        )
        await execute(
            """
            INSERT INTO greenhouse_automation_leases (greenhouse_id, owner, leased_until, updated_at)
            VALUES ($1, $2, NOW() + INTERVAL '5 minutes', NOW())
            """,
            greenhouse_id,
            owner_a,
        )

        result = await run_greenhouse_climate_tick(
            greenhouse_id=greenhouse_id,
            idempotency_key=idem,
            history_logger_client=fake_hl,
            worker_owner="worker-a",
        )
        assert result["reason"] == "greenhouse_climate_busy"
        rows = await fetch(
            "SELECT status FROM greenhouse_automation_intents WHERE greenhouse_id = $1 AND idempotency_key = $2",
            greenhouse_id,
            idem,
        )
        assert rows and rows[0]["status"] == "pending"
    finally:
        await _cleanup_greenhouse(greenhouse_id=greenhouse_id, zone_id=zone_id, sensor_ids=sensor_ids)


@pytest.mark.asyncio
async def test_recover_stale_greenhouse_running_intent_requeues_pending() -> None:
    from ae3lite.greenhouse_climate.recovery import recover_stale_greenhouse_automation

    prefix = f"gh-stale-{uuid.uuid4().hex[:12]}"
    gh_uid = f"gh-{uuid.uuid4().hex[:20]}"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    stale_at = now - timedelta(minutes=30)
    idem = f"stale-{uuid.uuid4().hex}"
    gh_rows = await fetch(
        """
        INSERT INTO greenhouses (uid, name, timezone, provisioning_token, created_at, updated_at)
        VALUES ($1, $2, 'UTC', $3, NOW(), NOW())
        RETURNING id
        """,
        gh_uid,
        prefix,
        f"pt-{uuid.uuid4().hex[:24]}",
    )
    greenhouse_id = int(gh_rows[0]["id"])
    zone_id = 0
    sensor_ids: list[int] = []
    try:
        intent_rows = await fetch(
            """
            INSERT INTO greenhouse_automation_intents (
                greenhouse_id, intent_type, task_type, intent_source, idempotency_key,
                status, claimed_at, created_at, updated_at
            )
            VALUES ($1, 'GREENHOUSE_CLIMATE_TICK', 'greenhouse_climate_tick', 'pytest', $2,
                    'running', $3, $3, $3)
            RETURNING id
            """,
            greenhouse_id,
            idem,
            stale_at,
        )
        intent_id = int(intent_rows[0]["id"])
        await execute(
            """
            INSERT INTO greenhouse_automation_tasks (
                greenhouse_id, intent_id, task_type, status, idempotency_key, workflow_stage, created_at, updated_at
            )
            VALUES ($1, $2, 'greenhouse_climate_tick', 'running', $3, 'decision', $4, $4)
            """,
            greenhouse_id,
            intent_id,
            idem,
            stale_at,
        )

        await execute(
            """
            INSERT INTO greenhouse_automation_leases (greenhouse_id, owner, leased_until, updated_at)
            VALUES ($1, 'pytest-active-tick', $2, $3)
            """,
            greenhouse_id,
            now + timedelta(minutes=2),
            now,
        )
        guarded = await recover_stale_greenhouse_automation(now=now, stale_running_ttl_sec=600)
        assert guarded == {"requeued_intents": 0, "failed_intents": 0, "failed_tasks": 0}
        rows = await fetch("SELECT status FROM greenhouse_automation_intents WHERE id = $1", intent_id)
        assert rows and rows[0]["status"] == "running"
        await execute("DELETE FROM greenhouse_automation_leases WHERE greenhouse_id = $1", greenhouse_id)

        result = await recover_stale_greenhouse_automation(now=now, stale_running_ttl_sec=600)
        assert result["requeued_intents"] == 1

        rows = await fetch(
            "SELECT status FROM greenhouse_automation_intents WHERE id = $1",
            intent_id,
        )
        assert rows and rows[0]["status"] == "pending"
    finally:
        await _cleanup_greenhouse(greenhouse_id=greenhouse_id, zone_id=zone_id, sensor_ids=sensor_ids)


@pytest.mark.asyncio
async def test_sensor_snapshot_reads_shared_weather_station_node() -> None:
    """Outdoor metrics come from greenhouses.shared_weather_station_node_id (site station)."""
    from ae3lite.greenhouse_climate.run_tick import _sensor_snapshot

    prefix = f"gh-shared-wx-{uuid.uuid4().hex[:10]}"
    gh_uid = f"gh-{uuid.uuid4().hex[:18]}"
    site_uid = "site"
    wx_uid = "wx"
    sensor_ids: list[int] = []
    weather_node_id: int | None = None
    greenhouse_id: int | None = None
    zone_id: int | None = None

    site_rows = await fetch("SELECT id FROM greenhouses WHERE uid = $1", site_uid)
    if site_rows:
        site_gh_id = int(site_rows[0]["id"])
    else:
        site_ins = await fetch(
            """
            INSERT INTO greenhouses (uid, name, timezone, provisioning_token, is_system, created_at, updated_at)
            VALUES ($1, 'Site Infrastructure', 'UTC', $2, true, NOW(), NOW())
            RETURNING id
            """,
            site_uid,
            f"pt-{uuid.uuid4().hex[:24]}",
        )
        site_gh_id = int(site_ins[0]["id"])

    wx_rows = await fetch("SELECT id FROM zones WHERE uid = $1", wx_uid)
    if wx_rows:
        wx_zone_id = int(wx_rows[0]["id"])
    else:
        wx_ins = await fetch(
            """
            INSERT INTO zones (greenhouse_id, name, uid, status, automation_runtime, created_at, updated_at)
            VALUES ($1, 'Site Weather', $2, 'online', 'ae3', NOW(), NOW())
            RETURNING id
            """,
            site_gh_id,
            wx_uid,
        )
        wx_zone_id = int(wx_ins[0]["id"])

    gh_rows = await fetch(
        """
        INSERT INTO greenhouses (uid, name, timezone, provisioning_token, created_at, updated_at)
        VALUES ($1, $2, 'UTC', $3, NOW(), NOW())
        RETURNING id
        """,
        gh_uid,
        prefix,
        f"pt-{uuid.uuid4().hex[:24]}",
    )
    greenhouse_id = int(gh_rows[0]["id"])

    z_rows = await fetch(
        """
        INSERT INTO zones (greenhouse_id, name, uid, status, automation_runtime, created_at, updated_at)
        VALUES ($1, $2, $3, 'online', 'ae3', NOW(), NOW())
        RETURNING id
        """,
        greenhouse_id,
        f"{prefix}-zone",
        f"zn-{uuid.uuid4().hex[:18]}",
    )
    zone_id = int(z_rows[0]["id"])

    wx_node_uid = f"nd-wx-{uuid.uuid4().hex[:12]}"
    n_rows = await fetch(
        """
        INSERT INTO nodes (zone_id, uid, name, type, status, lifecycle_state, created_at, updated_at)
        VALUES ($1, $2, $3, 'climate', 'online', 'ASSIGNED_TO_ZONE', NOW(), NOW())
        RETURNING id
        """,
        wx_zone_id,
        wx_node_uid,
        f"{prefix}-weather",
    )
    weather_node_id = int(n_rows[0]["id"])
    await execute(
        "UPDATE greenhouses SET shared_weather_station_node_id = $1 WHERE id = $2",
        weather_node_id,
        greenhouse_id,
    )

    inside = await fetch(
        """
        INSERT INTO sensors (greenhouse_id, zone_id, node_id, scope, type, label, is_active, created_at, updated_at)
        VALUES ($1, $2, NULL, 'inside', 'TEMPERATURE', 'temp_air', true, NOW(), NOW())
        RETURNING id
        """,
        greenhouse_id,
        zone_id,
    )
    inside_id = int(inside[0]["id"])
    sensor_ids.append(inside_id)

    outside = await fetch(
        """
        INSERT INTO sensors (greenhouse_id, zone_id, node_id, scope, type, label, is_active, created_at, updated_at)
        VALUES ($1, $2, $3, 'outside', 'OUTSIDE_TEMP', 'outside_temp', true, NOW(), NOW())
        RETURNING id
        """,
        site_gh_id,
        wx_zone_id,
        weather_node_id,
    )
    outside_id = int(outside[0]["id"])
    sensor_ids.append(outside_id)

    wind = await fetch(
        """
        INSERT INTO sensors (greenhouse_id, zone_id, node_id, scope, type, label, is_active, created_at, updated_at)
        VALUES ($1, $2, $3, 'outside', 'WIND_SPEED', 'wind_speed', true, NOW(), NOW())
        RETURNING id
        """,
        site_gh_id,
        wx_zone_id,
        weather_node_id,
    )
    wind_id = int(wind[0]["id"])
    sensor_ids.append(wind_id)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    await execute(
        "INSERT INTO telemetry_last (sensor_id, last_value, last_ts, last_quality, updated_at) VALUES ($1, 24.0, $2, 'GOOD', NOW())",
        inside_id,
        now,
    )
    await execute(
        "INSERT INTO telemetry_last (sensor_id, last_value, last_ts, last_quality, updated_at) VALUES ($1, 11.5, $2, 'GOOD', NOW())",
        outside_id,
        now,
    )
    await execute(
        "INSERT INTO telemetry_last (sensor_id, last_value, last_ts, last_quality, updated_at) VALUES ($1, 3.2, $2, 'GOOD', NOW())",
        wind_id,
        now,
    )

    try:
        snap = await _sensor_snapshot(greenhouse_id, freshness_sec=7200)
        assert snap["inside_temp_median"] == 24.0
        assert snap["outside_temp"] == 11.5
        assert snap["wind_speed"] == 3.2
        assert snap["weather_fresh"] is True
        assert snap["shared_weather_station_node_id"] == weather_node_id
    finally:
        await execute("UPDATE greenhouses SET shared_weather_station_node_id = NULL WHERE id = $1", greenhouse_id)
        for sid in sensor_ids:
            await execute("DELETE FROM telemetry_last WHERE sensor_id = $1", sid)
            await execute("DELETE FROM sensors WHERE id = $1", sid)
        if weather_node_id is not None:
            await execute("DELETE FROM nodes WHERE id = $1", weather_node_id)
        if zone_id is not None:
            await execute("DELETE FROM zones WHERE id = $1", zone_id)
        if greenhouse_id is not None:
            await execute("DELETE FROM greenhouses WHERE id = $1", greenhouse_id)


async def _seed_hot_two_vent_tick() -> dict[str, Any]:
    """Теплица с жарой и двумя форточками: обе должны получить set_position."""
    prefix = f"gh-s1-{uuid.uuid4().hex[:12]}"
    gh_uid = f"gh-{uuid.uuid4().hex[:20]}"
    gh_rows = await fetch(
        """
        INSERT INTO greenhouses (uid, name, timezone, provisioning_token, created_at, updated_at)
        VALUES ($1, $2, 'UTC', $3, NOW(), NOW())
        RETURNING id
        """,
        gh_uid,
        prefix,
        f"pt-{uuid.uuid4().hex[:24]}",
    )
    greenhouse_id = int(gh_rows[0]["id"])
    z_rows = await fetch(
        """
        INSERT INTO zones (greenhouse_id, name, uid, status, automation_runtime, created_at, updated_at)
        VALUES ($1, $2, $3, 'online', 'ae3', NOW(), NOW())
        RETURNING id
        """,
        greenhouse_id,
        f"{prefix}-zone",
        f"zn-{uuid.uuid4().hex[:20]}",
    )
    zone_id = int(z_rows[0]["id"])
    node_ids: list[int] = []
    channel_ids: list[int] = []
    for channel, label in (("roof_vent_left", "l"), ("roof_vent_right", "r")):
        node = await fetch(
            """
            INSERT INTO nodes (zone_id, uid, name, type, status, lifecycle_state, created_at, updated_at)
            VALUES ($1, $2, $3, 'relay', 'online', 'ACTIVE', NOW(), NOW())
            RETURNING id
            """,
            zone_id,
            f"nd-{uuid.uuid4().hex[:16]}",
            f"{prefix}-{label}",
        )
        node_id = int(node[0]["id"])
        node_ids.append(node_id)
        channel_row = await fetch(
            """
            INSERT INTO node_channels (node_id, channel, type, is_active, created_at, updated_at)
            VALUES ($1, $2, 'ACTUATOR', true, NOW(), NOW())
            RETURNING id
            """,
            node_id,
            channel,
        )
        channel_ids.append(int(channel_row[0]["id"]))
    inst = await fetch(
        """
        INSERT INTO infrastructure_instances (owner_type, owner_id, asset_type, label, required, created_at, updated_at)
        VALUES ('greenhouse', $1, 'VENT', $2, false, NOW(), NOW())
        RETURNING id
        """,
        greenhouse_id,
        f"{prefix}-vent",
    )
    await execute(
        """
        INSERT INTO channel_bindings (infrastructure_instance_id, node_channel_id, direction, role, created_at, updated_at)
        VALUES ($1, $2, 'actuator', 'vent_actuator', NOW(), NOW()),
               ($1, $3, 'actuator', 'vent_actuator', NOW(), NOW())
        """,
        int(inst[0]["id"]),
        channel_ids[0],
        channel_ids[1],
    )
    rev = uuid.uuid4().hex
    await execute(
        """
        INSERT INTO automation_effective_bundles (
            scope_type, scope_id, bundle_revision, schema_revision, config, violations, status, compiled_at, inputs_checksum, created_at, updated_at
        )
        VALUES ('greenhouse', $1, $2, '1', $3::jsonb, '[]'::jsonb, 'valid', NOW(), $4, NOW(), NOW())
        """,
        greenhouse_id,
        rev,
        _bundle_config(),
        rev,
    )
    sensor = await fetch(
        """
        INSERT INTO sensors (greenhouse_id, zone_id, node_id, scope, type, label, is_active, created_at, updated_at)
        VALUES ($1, $2, NULL, 'inside', 'TEMPERATURE', 'temp_air', true, NOW(), NOW())
        RETURNING id
        """,
        greenhouse_id,
        zone_id,
    )
    sensor_id = int(sensor[0]["id"])
    await execute(
        """
        INSERT INTO telemetry_last (sensor_id, last_value, last_ts, last_quality, updated_at)
        VALUES ($1, 32.0, $2, 'GOOD', NOW())
        """,
        sensor_id,
        datetime.now(timezone.utc).replace(tzinfo=None),
    )
    await execute(
        """
        INSERT INTO greenhouse_automation_state (
            greenhouse_id, climate_enabled, control_mode, left_position_pct, right_position_pct,
            recommended_left_position_pct, recommended_right_position_pct,
            created_at, updated_at
        )
        VALUES ($1, true, 'auto', 0, 0, 0, 0, NOW(), NOW())
        """,
        greenhouse_id,
    )
    idem = f"idem-{uuid.uuid4().hex}"
    await execute(
        """
        INSERT INTO greenhouse_automation_intents (
            greenhouse_id, intent_type, task_type, intent_source, idempotency_key, status, created_at, updated_at
        )
        VALUES ($1, 'GREENHOUSE_CLIMATE_TICK', 'greenhouse_climate_tick', 'pytest', $2, 'pending', NOW(), NOW())
        """,
        greenhouse_id,
        idem,
    )
    return {
        "greenhouse_id": greenhouse_id,
        "zone_id": zone_id,
        "sensor_ids": [sensor_id],
        "idem": idem,
    }


@pytest.mark.asyncio
async def test_climate_lease_lost_before_first_vent_does_not_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded = await _seed_hot_two_vent_tick()
    fake_hl = _FakeHistoryLoggerClient()

    async def _renew_false(*_args: Any, **_kwargs: Any) -> bool:
        await execute(
            "UPDATE greenhouse_automation_leases SET owner = 'successor' WHERE greenhouse_id = $1",
            seeded["greenhouse_id"],
        )
        return False

    monkeypatch.setattr("ae3lite.greenhouse_climate.run_tick._renew_greenhouse_lease", _renew_false)
    try:
        result = await run_greenhouse_climate_tick(
            greenhouse_id=seeded["greenhouse_id"],
            idempotency_key=seeded["idem"],
            history_logger_client=fake_hl,
            alert_publisher=_FakeAlertPublisher(),
        )
        assert result["error_code"] == "greenhouse_climate_lease_lost"
        assert fake_hl.calls == []
        intents = await fetch(
            "SELECT status FROM greenhouse_automation_intents WHERE greenhouse_id = $1 AND idempotency_key = $2",
            seeded["greenhouse_id"], seeded["idem"],
        )
        assert intents and intents[0]["status"] == "running"
    finally:
        await _cleanup_greenhouse(
            greenhouse_id=seeded["greenhouse_id"],
            zone_id=seeded["zone_id"],
            sensor_ids=seeded["sensor_ids"],
        )


@pytest.mark.asyncio
async def test_climate_lease_lost_between_vents_does_not_publish_right_or_succeed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded = await _seed_hot_two_vent_tick()
    fake_hl = _FakeHistoryLoggerClient()
    fake_alerts = _FakeAlertPublisher()
    renew_calls = 0

    async def _renew_false(*_args: Any, **_kwargs: Any) -> bool:
        nonlocal renew_calls
        renew_calls += 1
        if renew_calls == 1:
            return True
        await execute(
            "UPDATE greenhouse_automation_leases SET owner = 'successor' WHERE greenhouse_id = $1",
            seeded["greenhouse_id"],
        )
        return False

    monkeypatch.setattr(
        "ae3lite.greenhouse_climate.run_tick._renew_greenhouse_lease",
        _renew_false,
    )
    try:
        result = await run_greenhouse_climate_tick(
            greenhouse_id=seeded["greenhouse_id"],
            idempotency_key=seeded["idem"],
            history_logger_client=fake_hl,
            alert_publisher=fake_alerts,
        )
        assert result.get("status") not in {"ok", "completed"}
        channels = [call["channel"] for call in fake_hl.calls]
        assert channels == ["roof_vent_left"]
        assert all(call["cmd"] == "set_position" for call in fake_hl.calls)
        assert all(call["cmd"] != "set_relay" for call in fake_hl.calls)
        intents = await fetch(
            "SELECT status, error_code FROM greenhouse_automation_intents WHERE greenhouse_id = $1 AND idempotency_key = $2",
            seeded["greenhouse_id"],
            seeded["idem"],
        )
        assert intents
        assert str(intents[0]["status"]).lower() == "running"
        assert intents[0]["error_code"] is None
        state = await fetch(
            "SELECT left_position_pct, right_position_pct FROM greenhouse_automation_state WHERE greenhouse_id = $1",
            seeded["greenhouse_id"],
        )
        assert state and int(state[0]["left_position_pct"]) == 0
        tasks = await fetch(
            "SELECT status FROM greenhouse_automation_tasks WHERE greenhouse_id = $1",
            seeded["greenhouse_id"],
        )
        assert tasks and tasks[0]["status"] == "running"
        left_rows = await fetch("SELECT status FROM commands WHERE cmd_id = $1", fake_hl.calls[0]["cmd_id"])
        assert left_rows and str(left_rows[0]["status"]).upper() == "DONE"
    finally:
        await _cleanup_greenhouse(
            greenhouse_id=seeded["greenhouse_id"],
            zone_id=seeded["zone_id"],
            sensor_ids=seeded["sensor_ids"],
        )


@pytest.mark.asyncio
async def test_climate_outcome_does_not_overwrite_successor_after_lease_handoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from common.db import get_pool as real_get_pool

    seeded = await _seed_hot_two_vent_tick()

    async def _handoff_before_outcome():
        await execute(
            "UPDATE greenhouse_automation_leases SET owner = 'successor' WHERE greenhouse_id = $1",
            seeded["greenhouse_id"],
        )
        return await real_get_pool()

    monkeypatch.setattr("ae3lite.greenhouse_climate.run_tick.get_pool", _handoff_before_outcome)
    try:
        result = await run_greenhouse_climate_tick(
            greenhouse_id=seeded["greenhouse_id"],
            idempotency_key=seeded["idem"],
            history_logger_client=_FakeHistoryLoggerClient(),
            alert_publisher=_FakeAlertPublisher(),
        )
        assert result["error_code"] == "greenhouse_climate_lease_lost"
        state = await fetch(
            "SELECT left_position_pct, right_position_pct FROM greenhouse_automation_state WHERE greenhouse_id = $1",
            seeded["greenhouse_id"],
        )
        assert state and int(state[0]["left_position_pct"]) == 0
        assert int(state[0]["right_position_pct"]) == 0
        intents = await fetch(
            "SELECT status FROM greenhouse_automation_intents WHERE greenhouse_id = $1 AND idempotency_key = $2",
            seeded["greenhouse_id"], seeded["idem"],
        )
        assert intents and intents[0]["status"] == "running"
    finally:
        await _cleanup_greenhouse(
            greenhouse_id=seeded["greenhouse_id"],
            zone_id=seeded["zone_id"],
            sensor_ids=seeded["sensor_ids"],
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("early_outcome", ["disabled", "missing_bundle"])
async def test_climate_early_outcome_does_not_overwrite_successor_after_lease_handoff(
    monkeypatch: pytest.MonkeyPatch,
    early_outcome: str,
) -> None:
    from common.db import get_pool as real_get_pool

    seeded = await _seed_hot_two_vent_tick()
    if early_outcome == "disabled":
        await execute(
            "UPDATE automation_effective_bundles SET config = $2::jsonb WHERE scope_type = 'greenhouse' AND scope_id = $1",
            seeded["greenhouse_id"], _disabled_bundle_config_without_targets(),
        )
    else:
        await execute(
            "UPDATE automation_effective_bundles SET status = 'invalid' WHERE scope_type = 'greenhouse' AND scope_id = $1",
            seeded["greenhouse_id"],
        )

    async def _handoff_before_outcome():
        await execute(
            "UPDATE greenhouse_automation_leases SET owner = 'successor' WHERE greenhouse_id = $1",
            seeded["greenhouse_id"],
        )
        return await real_get_pool()

    monkeypatch.setattr("ae3lite.greenhouse_climate.run_tick.get_pool", _handoff_before_outcome)
    try:
        result = await run_greenhouse_climate_tick(
            greenhouse_id=seeded["greenhouse_id"],
            idempotency_key=seeded["idem"],
            history_logger_client=_FakeHistoryLoggerClient(),
            alert_publisher=_FakeAlertPublisher(),
        )
        assert result["error_code"] == "greenhouse_climate_lease_lost"
        state = await fetch(
            "SELECT decision_reason FROM greenhouse_automation_state WHERE greenhouse_id = $1",
            seeded["greenhouse_id"],
        )
        assert state and state[0]["decision_reason"] is None
        intents = await fetch(
            "SELECT status FROM greenhouse_automation_intents WHERE greenhouse_id = $1 AND idempotency_key = $2",
            seeded["greenhouse_id"], seeded["idem"],
        )
        assert intents and intents[0]["status"] == "running"
        tasks = await fetch(
            "SELECT status FROM greenhouse_automation_tasks WHERE greenhouse_id = $1",
            seeded["greenhouse_id"],
        )
        assert tasks and tasks[0]["status"] == "running"
    finally:
        await _cleanup_greenhouse(
            greenhouse_id=seeded["greenhouse_id"],
            zone_id=seeded["zone_id"],
            sensor_ids=seeded["sensor_ids"],
        )


@pytest.mark.asyncio
async def test_climate_renew_transport_budget_keeps_current_command_and_skips_second_vent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded = await _seed_hot_two_vent_tick()
    fake_hl = _FakeHistoryLoggerClient()
    fake_alerts = _FakeAlertPublisher()
    calls = {"n": 0}

    async def _renew_flaky(*_args: Any, **_kwargs: Any) -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            return True
        if calls["n"] == 2:
            raise RuntimeError("transient db")
        raise RuntimeError("budget exceeded")

    monkeypatch.setattr(
        "ae3lite.greenhouse_climate.run_tick._renew_greenhouse_lease",
        _renew_flaky,
    )
    try:
        result = await run_greenhouse_climate_tick(
            greenhouse_id=seeded["greenhouse_id"],
            idempotency_key=seeded["idem"],
            history_logger_client=fake_hl,
            alert_publisher=fake_alerts,
        )
        assert result.get("status") not in {"ok", "completed"}
        channels = [call["channel"] for call in fake_hl.calls]
        assert channels == ["roof_vent_left"]
        assert calls["n"] >= 3
        intents = await fetch(
            "SELECT status FROM greenhouse_automation_intents WHERE greenhouse_id = $1 AND idempotency_key = $2",
            seeded["greenhouse_id"],
            seeded["idem"],
        )
        assert intents and str(intents[0]["status"]).lower() != "completed"
    finally:
        await _cleanup_greenhouse(
            greenhouse_id=seeded["greenhouse_id"],
            zone_id=seeded["zone_id"],
            sensor_ids=seeded["sensor_ids"],
        )


@pytest.mark.asyncio
async def test_exhaust_failure_persists_unknown_and_next_tick_reconciles() -> None:
    seeded = await _seed_hot_two_vent_tick()
    gh_id, zone_id = seeded['greenhouse_id'], seeded['zone_id']
    try:
        node = (await fetch('SELECT id FROM nodes WHERE zone_id=$1 ORDER BY id LIMIT 1', zone_id))[0]
        channel = (await fetch("""INSERT INTO node_channels (node_id, channel, type, is_active, created_at, updated_at)
            VALUES ($1, 'fan_A', 'ACTUATOR', true, NOW(), NOW()) RETURNING id""", node['id']))[0]
        instance = (await fetch("""INSERT INTO infrastructure_instances
            (owner_type, owner_id, asset_type, label, required, created_at, updated_at)
            VALUES ('greenhouse', $1, 'FAN', 'exhaust test', false, NOW(), NOW()) RETURNING id""", gh_id))[0]
        await execute("""INSERT INTO channel_bindings
            (infrastructure_instance_id, node_channel_id, direction, role, created_at, updated_at)
            VALUES ($1, $2, 'actuator', 'fan_actuator', NOW(), NOW())""", instance['id'], channel['id'])

        class FailingFanClient(_FakeHistoryLoggerClient):
            fail_fan = True
            fan_attempts = 0

            async def publish(self, **kwargs):
                if kwargs['cmd'] == 'set_relay':
                    self.fan_attempts += 1
                    if self.fail_fan:
                        raise ConnectionError('simulated lost publication response')
                return await super().publish(**kwargs)

        client = FailingFanClient()
        first = await run_greenhouse_climate_tick(greenhouse_id=gh_id, idempotency_key=seeded['idem'],
            history_logger_client=client, alert_publisher=_FakeAlertPublisher())
        assert first['status'] == 'failed'
        state = (await fetch('SELECT decision_factors FROM greenhouse_automation_state WHERE greenhouse_id=$1', gh_id))[0]
        factors = state['decision_factors']
        if isinstance(factors, str):
            factors = json.loads(factors)
        assert factors['exhaust_on'] is None
        assert list(factors['exhaust_confirmed'].values()) == [None]
        assert factors['exhaust_desired_on'] is True
        retry_key = f'fan-retry-{uuid.uuid4().hex}'
        await execute("""INSERT INTO greenhouse_automation_intents
            (greenhouse_id, intent_type, task_type, intent_source, idempotency_key, status, created_at, updated_at)
            VALUES ($1, 'GREENHOUSE_CLIMATE_TICK', 'greenhouse_climate_tick', 'pytest', $2, 'pending', NOW(), NOW())""",
            gh_id, retry_key)
        # A later scheduled tick is outside command throttling. Avoid racing
        # timestamp(0), which can round the first command time into the future.
        await execute("UPDATE greenhouse_automation_state SET last_command_at=NOW() - interval '1 minute' WHERE greenhouse_id=$1", gh_id)
        client.fail_fan = False
        second = await run_greenhouse_climate_tick(greenhouse_id=gh_id, idempotency_key=retry_key,
            history_logger_client=client, alert_publisher=_FakeAlertPublisher())
        assert second['status'] == 'ok'
        assert second['suppress'] is False
        assert client.fan_attempts == 2
        factors = (await fetch('SELECT decision_factors FROM greenhouse_automation_state WHERE greenhouse_id=$1', gh_id))[0]['decision_factors']
        if isinstance(factors, str):
            factors = json.loads(factors)
        assert factors['exhaust_on'] is True
        assert list(factors['exhaust_confirmed'].values()) == [True]
    finally:
        await _cleanup_greenhouse(greenhouse_id=gh_id, zone_id=zone_id, sensor_ids=seeded['sensor_ids'])


@pytest.mark.asyncio
async def test_expired_climate_lease_cannot_be_resurrected_by_previous_owner():
    from ae3lite.greenhouse_climate.run_tick import _renew_greenhouse_lease
    seeded = await _seed_hot_two_vent_tick()
    try:
        await execute("""INSERT INTO greenhouse_automation_leases (greenhouse_id, owner, leased_until, updated_at)
            VALUES ($1, 'expired-worker', NOW() - interval '1 minute', NOW())""", seeded['greenhouse_id'])
        assert await _renew_greenhouse_lease(seeded['greenhouse_id'], owner='expired-worker', ttl_sec=300) is False
        row = (await fetch('SELECT leased_until < NOW() AS expired FROM greenhouse_automation_leases WHERE greenhouse_id=$1',
                           seeded['greenhouse_id']))[0]
        assert row['expired'] is True
    finally:
        await _cleanup_greenhouse(greenhouse_id=seeded['greenhouse_id'], zone_id=seeded['zone_id'], sensor_ids=seeded['sensor_ids'])


@pytest.mark.asyncio
async def test_operator_latch_ignores_peer_and_unverified_legacy_release():
    from common.db import create_zone_event
    from common.zone_estop import operator_estop_active
    seeded = await _seed_hot_two_vent_tick()
    zone_id = seeded['zone_id']
    try:
        assert await operator_estop_active(zone_id) is False
        await create_zone_event(zone_id, 'EMERGENCY_STOP_ACTIVATED', {'source': 'operator', 'channel': 'storage_state'})
        assert await operator_estop_active(zone_id) is True
        await create_zone_event(zone_id, 'EMERGENCY_STOP_RELEASED', {'source': 'node_event', 'node_uid': 'nd-peer'})
        assert await operator_estop_active(zone_id) is True
        await create_zone_event(zone_id, 'EMERGENCY_STOP_RELEASED', {'source': 'operator'})
        assert await operator_estop_active(zone_id) is True
    finally:
        await _cleanup_greenhouse(greenhouse_id=seeded['greenhouse_id'], zone_id=zone_id, sensor_ids=seeded['sensor_ids'])


@pytest.mark.asyncio
async def test_zone_estop_reservation_and_history_cleanup():
    from common.db import create_zone_event
    from common.zone_estop import operator_estop_active

    seeded = await _seed_hot_two_vent_tick()
    zone_id = seeded['zone_id']
    try:
        uid = 'nd-test-contact'
        command_id = str(uuid.uuid4())
        release = dict(node_uid=uid, release_cmd_id=command_id)
        await create_zone_event(zone_id, 'EMERGENCY_STOP_ACTIVATED', {'source': 'node_event', 'node_uid': uid})
        assert await operator_estop_active(zone_id)
        await create_zone_event(zone_id, 'EMERGENCY_STOP_RELEASED', {'source': 'node_event', 'node_uid': uid})
        assert await operator_estop_active(zone_id)
        await create_zone_event(zone_id, 'EMERGENCY_STOP_ACTIVATED', {'source': 'operator'})
        await create_zone_event(zone_id, 'EMERGENCY_STOP_RELEASE_REQUESTED', {
            'source': 'operator',
            'dispatch': {'action': 'release', 'commands': [{'node_uid': uid, 'cmd_id': command_id}]},
        })
        await execute("DELETE FROM zone_events WHERE zone_id=$1", zone_id)
        assert await operator_estop_active(zone_id)
        assert not await operator_estop_active(zone_id, **release)
        assert await operator_estop_active(zone_id, node_uid='nd-other', release_cmd_id=command_id)
        assert await operator_estop_active(zone_id, node_uid=uid, release_cmd_id='wrong')
        await create_zone_event(zone_id, 'EMERGENCY_STOP_ACTIVATED', {'source': 'node_event', 'node_uid': uid})
        assert await operator_estop_active(zone_id, **release)
        await create_zone_event(zone_id, 'EMERGENCY_STOP_RELEASED', {'source': 'node_event', 'node_uid': uid})
        assert await operator_estop_active(zone_id, **release)
        await create_zone_event(zone_id, 'EMERGENCY_STOP_ACTIVATED', {'source': 'operator'})
        assert await operator_estop_active(zone_id, **release)
    finally:
        await _cleanup_greenhouse(greenhouse_id=seeded['greenhouse_id'], zone_id=zone_id, sensor_ids=seeded['sensor_ids'])
