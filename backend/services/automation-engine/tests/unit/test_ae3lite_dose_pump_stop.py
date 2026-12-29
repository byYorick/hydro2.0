"""Отмена mid-dose обязана гасить дозирующие насосы."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from ae3lite.application.services.dose_pump_stop import (
    attempt_dose_pump_stop,
    build_dose_pump_stop_commands,
)


def test_stop_commands_use_zero_duration_and_skip_irrig() -> None:
    commands = build_dose_pump_stop_commands(
        (
            {"node_uid": "nd-ph", "node_type": "ph", "channel": "pump_acid"},
            {"node_uid": "nd-irr", "node_type": "irrig", "channel": "pump_main"},
            {"node_uid": "nd-ph", "node_type": "ph", "channel": "pump_acid"},
        )
    )
    assert len(commands) == 1
    assert commands[0].payload["cmd"] == "run_pump"
    assert commands[0].payload["params"]["duration_ms"] == 0


@pytest.mark.asyncio
async def test_attempt_publishes_stop_batch() -> None:
    published: list[Any] = []

    class _Gateway:
        async def run_publish_only_batch(self, **kwargs: Any) -> dict[str, object]:
            published.extend(kwargs["commands"])
            return {"success": True}

    ok = await attempt_dose_pump_stop(
        task=SimpleNamespace(id=9, zone_id=3),
        now=datetime.now(timezone.utc),
        command_gateway=_Gateway(),
        actuators=({"node_uid": "nd-ec", "node_type": "ec", "channel": "pump_a"},),
    )
    assert ok is True
    assert published[0].channel == "pump_a"
