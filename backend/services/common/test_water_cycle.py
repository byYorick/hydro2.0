"""Tests for water_cycle module."""
import ast
import inspect
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from common import water_cycle
from common.water_cycle import (
    get_zone_water_cycle_config,
    get_zone_water_state,
    set_zone_water_state,
    get_solution_started_at,
    set_solution_started_at,
    in_schedule_window,
    tick_recirculation,
    check_water_change_required,
    WATER_STATE_NORMAL_RECIRC,
    WATER_STATE_WATER_CHANGE_DRAIN,
)


@pytest.mark.asyncio
async def test_get_zone_water_cycle_config():
    """Test getting zone water cycle config."""
    mock_settings = {
        "water_cycle": {
            "mode": "RECIRCULATING",
            "recirc": {
                "enabled": True,
                "schedule": [{"from": "00:00", "to": "23:59", "duty_cycle": 0.5}],
            },
        }
    }
    
    with patch("common.water_cycle.fetch") as mock_fetch:
        mock_fetch.return_value = [{"settings": mock_settings}]
        
        config = await get_zone_water_cycle_config(1)
        
        assert config["mode"] == "RECIRCULATING"
        assert config["recirc"]["enabled"] is True


@pytest.mark.asyncio
async def test_get_zone_water_cycle_config_defaults():
    """Test getting zone water cycle config with defaults."""
    with patch("common.water_cycle.fetch") as mock_fetch:
        mock_fetch.return_value = [{"settings": None}]
        
        config = await get_zone_water_cycle_config(1)
        
        assert config["mode"] == "RECIRCULATING"
        assert config["recirc"]["enabled"] is False


@pytest.mark.asyncio
async def test_get_zone_water_state():
    """Test getting zone water state."""
    with patch("common.water_cycle.fetch") as mock_fetch:
        mock_fetch.return_value = [{"water_state": WATER_STATE_WATER_CHANGE_DRAIN}]
        
        state = await get_zone_water_state(1)
        
        assert state == WATER_STATE_WATER_CHANGE_DRAIN


@pytest.mark.asyncio
async def test_get_zone_water_state_default():
    """Test getting zone water state with default."""
    with patch("common.water_cycle.fetch") as mock_fetch:
        mock_fetch.return_value = [{"water_state": None}]
        
        state = await get_zone_water_state(1)
        
        assert state == WATER_STATE_NORMAL_RECIRC


@pytest.mark.asyncio
async def test_set_zone_water_state():
    """Test setting zone water state."""
    with patch("common.water_cycle.execute") as mock_execute:
        await set_zone_water_state(1, WATER_STATE_WATER_CHANGE_DRAIN)
        
        mock_execute.assert_called_once()
        call_args = mock_execute.call_args
        # Первый аргумент - SQL запрос, второй - state ($1), третий - zone_id ($2)
        assert call_args[0][1] == WATER_STATE_WATER_CHANGE_DRAIN
        assert call_args[0][2] == 1


@pytest.mark.asyncio
async def test_get_solution_started_at():
    """Test getting solution started at."""
    started_at = datetime.utcnow() - timedelta(days=5)
    
    with patch("common.water_cycle.fetch") as mock_fetch:
        mock_fetch.return_value = [{"solution_started_at": started_at}]
        
        result = await get_solution_started_at(1)
        
        assert result == started_at


@pytest.mark.asyncio
async def test_set_solution_started_at():
    """Test setting solution started at."""
    started_at = datetime.utcnow()
    
    with patch("common.water_cycle.execute") as mock_execute:
        await set_solution_started_at(1, started_at)
        
        mock_execute.assert_called_once()
        call_args = mock_execute.call_args
        # Первый аргумент - SQL запрос, второй - started_at ($1), третий - zone_id ($2)
        assert call_args[0][1] == started_at
        assert call_args[0][2] == 1


def test_in_schedule_window():
    """Test checking if time is in schedule window."""
    now = datetime(2025, 1, 27, 14, 30)  # 14:30
    
    schedule = [
        {"from": "08:00", "to": "18:00", "duty_cycle": 0.5}
    ]
    
    assert in_schedule_window(now, schedule) is True
    
    # Вне окна
    now_outside = datetime(2025, 1, 27, 20, 0)  # 20:00
    assert in_schedule_window(now_outside, schedule) is False


def test_in_schedule_window_empty():
    """Test schedule window check with empty schedule."""
    now = datetime.utcnow()
    
    assert in_schedule_window(now, []) is True  # Если расписание пустое, всегда активно


def test_in_schedule_window_overnight():
    """Test schedule window that spans midnight."""
    now = datetime(2025, 1, 27, 23, 30)  # 23:30
    
    schedule = [
        {"from": "22:00", "to": "06:00", "duty_cycle": 0.5}
    ]
    
    assert in_schedule_window(now, schedule) is True


@pytest.mark.asyncio
async def test_tick_recirculation_disabled():
    """Test tick recirculation when recirculation is disabled."""
    config = {
        "mode": "RECIRCULATING",
        "recirc": {
            "enabled": False,
        },
    }
    
    with patch("common.water_cycle.get_zone_water_cycle_config") as mock_config:
        mock_config.return_value = config
        
        result = await tick_recirculation(1)
        
        assert result is None  # Рециркуляция отключена - не трогаем насос


@pytest.mark.asyncio
async def test_tick_recirculation_out_of_schedule():
    """Test tick recirculation when out of schedule."""
    now = datetime(2025, 1, 27, 23, 0)  # 23:00
    config = {
        "mode": "RECIRCULATING",
        "recirc": {
            "enabled": True,
            "schedule": [{"from": "08:00", "to": "18:00", "duty_cycle": 0.5}],
            "max_recirc_off_minutes": 10,
        },
    }
    
    with patch("common.water_cycle.get_zone_water_cycle_config") as mock_config, \
         patch("common.water_cycle.fetch") as mock_fetch, \
         patch("common.water_cycle.check_pump_stuck_on") as mock_stuck, \
         patch("common.water_cycle.can_run_pump") as mock_can_run:
        mock_config.return_value = config
        # Нет узлов для рециркуляции
        mock_fetch.return_value = []
        
        result = await tick_recirculation(1, now=now)
        
        assert result is None


@pytest.mark.asyncio
async def test_tick_recirculation_with_nodes():
    """Test tick recirculation with recirculation nodes."""
    now = datetime(2025, 1, 27, 14, 0)  # 14:00
    config = {
        "mode": "RECIRCULATING",
        "recirc": {
            "enabled": True,
            "schedule": [{"from": "08:00", "to": "18:00", "duty_cycle": 0.5}],
            "max_recirc_off_minutes": 10,
        },
    }
    
    node_info = {
        "id": 1,
        "uid": "nd-recirc-1",
        "type": "recirculation",
        "channel": "pump_recirc",
        "config": {"fail_safe_mode": "NC"},
    }
    
    with patch("common.water_cycle.get_zone_water_cycle_config") as mock_config, \
         patch("common.water_cycle.fetch") as mock_fetch, \
         patch("common.water_cycle.check_pump_stuck_on") as mock_stuck, \
         patch("common.water_cycle.can_run_pump") as mock_can_run:
        mock_config.return_value = config
        # Получаем узлы и телеметрию
        mock_fetch.side_effect = [
            [node_info],  # Узлы для рециркуляции
            [],  # Ток (нет данных)
            [],  # Flow (нет данных)
        ]
        mock_stuck.return_value = (True, None)
        mock_can_run.return_value = (True, None)
        
        result = await tick_recirculation(1, now=now)
        
        # Должна быть команда для управления насосом
        assert result is not None
        assert result["node_uid"] == "nd-recirc-1"
        assert result["channel"] == "pump_recirc"


@pytest.mark.asyncio
async def test_check_water_change_required_by_interval():
    """Test water change required by interval."""
    solution_started_at = datetime.utcnow() - timedelta(days=8)
    config = {
        "water_change": {
            "enabled": True,
            "interval_days": 7,
            "max_solution_age_days": 10,
        },
    }
    
    with patch("common.water_cycle.get_zone_water_cycle_config") as mock_config, \
         patch("common.water_cycle.get_solution_started_at") as mock_started:
        mock_config.return_value = config
        mock_started.return_value = solution_started_at
        
        required, reason = await check_water_change_required(1)
        
        assert required is True
        assert "Interval" in reason


@pytest.mark.asyncio
async def test_check_water_change_required_by_max_age():
    """Test water change required by max age."""
    # Проверяем случай, когда interval ещё не превышен, но max_age превышен
    solution_started_at = datetime.utcnow() - timedelta(days=12)
    config = {
        "water_change": {
            "enabled": True,
            "interval_days": 14,  # Больше чем прошло дней
            "max_solution_age_days": 10,  # Меньше чем прошло дней
        },
    }
    
    with patch("common.water_cycle.get_zone_water_cycle_config") as mock_config, \
         patch("common.water_cycle.get_solution_started_at") as mock_started:
        mock_config.return_value = config
        mock_started.return_value = solution_started_at
        
        required, reason = await check_water_change_required(1)
        
        assert required is True
        assert "Max solution age" in reason or "max_age" in reason.lower()


@pytest.mark.asyncio
async def test_check_water_change_required_not_required():
    """Test water change not required."""
    solution_started_at = datetime.utcnow() - timedelta(days=3)
    config = {
        "water_change": {
            "enabled": True,
            "interval_days": 7,
            "max_solution_age_days": 10,
        },
    }
    
    with patch("common.water_cycle.get_zone_water_cycle_config") as mock_config, \
         patch("common.water_cycle.get_solution_started_at") as mock_started:
        mock_config.return_value = config
        mock_started.return_value = solution_started_at
        
        required, reason = await check_water_change_required(1)
        
        assert required is False
        assert reason is None


@pytest.mark.asyncio
async def test_check_water_change_required_by_ec_drift():
    """Test water change required by EC drift."""
    solution_started_at = datetime.utcnow() - timedelta(days=3)
    config = {
        "water_change": {
            "enabled": True,
            "interval_days": 7,
            "max_solution_age_days": 10,
            "trigger_by_ec_drift": True,
            "ec_drift_threshold": 30,
        },
    }
    
    # Начальное EC = 1.5, текущее EC = 2.0, дрифт = (2.0 - 1.5) / 1.5 * 100 = 33.3% > 30%
    with patch("common.water_cycle.get_zone_water_cycle_config") as mock_config, \
         patch("common.water_cycle.get_solution_started_at") as mock_started, \
         patch("common.water_cycle.fetch") as mock_fetch:
        mock_config.return_value = config
        mock_started.return_value = solution_started_at
        # Первый вызов - начальное EC (первые 2 часа), второй - текущее EC (последние 2 часа)
        mock_fetch.side_effect = [
            [{"avg_value": 1.5}],  # Начальное EC
            [{"avg_value": 2.0}],  # Текущее EC
        ]
        
        required, reason = await check_water_change_required(1)
        
        assert required is True
        assert "EC drift" in reason
        assert "33" in reason or "30" in reason  # Дрифт 33.3% >= 30%


@pytest.mark.asyncio
async def test_check_water_change_required_ec_drift_below_threshold():
    """Test water change not required when EC drift is below threshold."""
    solution_started_at = datetime.utcnow() - timedelta(days=3)
    config = {
        "water_change": {
            "enabled": True,
            "interval_days": 7,
            "max_solution_age_days": 10,
            "trigger_by_ec_drift": True,
            "ec_drift_threshold": 30,
        },
    }
    
    # Начальное EC = 1.5, текущее EC = 1.6, дрифт = (1.6 - 1.5) / 1.5 * 100 = 6.7% < 30%
    with patch("common.water_cycle.get_zone_water_cycle_config") as mock_config, \
         patch("common.water_cycle.get_solution_started_at") as mock_started, \
         patch("common.water_cycle.fetch") as mock_fetch:
        mock_config.return_value = config
        mock_started.return_value = solution_started_at
        mock_fetch.side_effect = [
            [{"avg_value": 1.5}],  # Начальное EC
            [{"avg_value": 1.6}],  # Текущее EC
        ]
        
        required, reason = await check_water_change_required(1)
        
        assert required is False
        assert reason is None


@pytest.mark.asyncio
async def test_tick_recirculation_duty_cycle():
    """Test tick recirculation with duty cycle logic."""
    # Время, когда насос должен быть ON (в первой половине 10-минутного цикла)
    now = datetime(2025, 1, 27, 14, 0, 30)  # 14:00:30 - позиция в цикле: 30 сек из 600
    config = {
        "mode": "RECIRCULATING",
        "recirc": {
            "enabled": True,
            "schedule": [{"from": "08:00", "to": "18:00", "duty_cycle": 0.5}],
            "max_recirc_off_minutes": 10,
        },
    }
    
    node_info = {
        "id": 1,
        "uid": "nd-recirc-1",
        "type": "recirculation",
        "channel": "pump_recirc",
        "config": {"fail_safe_mode": "NC"},
    }
    
    with patch("common.water_cycle.get_zone_water_cycle_config") as mock_config, \
         patch("common.water_cycle.fetch") as mock_fetch, \
         patch("common.water_cycle.check_pump_stuck_on") as mock_stuck, \
         patch("common.water_cycle.can_run_pump") as mock_can_run:
        mock_config.return_value = config
        mock_fetch.side_effect = [
            [node_info],  # Узлы
            [],  # Ток
            [],  # Flow
            [],  # Последнее состояние (нет)
        ]
        mock_stuck.return_value = (True, None)
        mock_can_run.return_value = (True, None)
        
        result = await tick_recirculation(1, now=now)
        
        # Должна быть команда для управления насосом
        assert result is not None
        # С duty_cycle=0.5 и позицией 30 сек из 600, насос должен быть ON
        assert result["event_details"]["desired_state"] == "ON"


@pytest.mark.asyncio
async def test_check_water_change_required_disabled():
    """Test water change check when disabled."""
    config = {
        "water_change": {
            "enabled": False,
        },
    }
    
    with patch("common.water_cycle.get_zone_water_cycle_config") as mock_config:
        mock_config.return_value = config
        
        required, reason = await check_water_change_required(1)
        
        assert required is False
        assert reason is None


def test_water_cycle_has_no_direct_mqtt_publish():
    """Only history-logger may publish commands to devices."""
    tree = ast.parse(inspect.getsource(water_cycle))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in {"publish", "publish_json"}, f"Direct publish at line {node.lineno}"
