from unittest.mock import AsyncMock
import pytest
from fastapi import HTTPException
from commands.lease_gate import reject_if_zone_lease_held, reject_if_operator_estop_active

@pytest.mark.asyncio
@pytest.mark.parametrize('source',['laravel','automation-engine'])
@pytest.mark.parametrize('cmd,params',[('dose',{'ml':1}),('run_pump',{'duration_ms':100}),('set_relay',{'state':True}),('exit_safe_mode',{})])
async def test_operator_latch_blocks_every_principal(source,cmd,params):
    fetch=AsyncMock(return_value=[{'type':'EMERGENCY_STOP_ACTIVATED'}])
    with pytest.raises(HTTPException) as exc:
        await reject_if_zone_lease_held(zone_id=7,cmd=cmd,params=params,source=source,fetch_fn=fetch)
    assert exc.value.status_code==409 and exc.value.detail['error']=='estop_active'
    assert 'zone_estop_sources' in fetch.await_args.args[0]

@pytest.mark.asyncio
@pytest.mark.parametrize('cmd,params',[('enter_safe_mode',{}),('set_relay',{'state':False}),('set_pwm',{'duty':0}),('state',{})])
async def test_off_and_read_remain_available_when_db_unavailable(cmd,params):
    fetch=AsyncMock(side_effect=ConnectionError())
    await reject_if_operator_estop_active(zone_id=7,cmd=cmd,params=params,fetch_fn=fetch)
    fetch.assert_not_awaited()

@pytest.mark.asyncio
async def test_operator_latch_lookup_failure_is_fail_closed():
    with pytest.raises(HTTPException) as exc:
        await reject_if_operator_estop_active(zone_id=7,cmd='dose',params={'ml':1},fetch_fn=AsyncMock(side_effect=ConnectionError()))
    assert exc.value.status_code==503

@pytest.mark.asyncio
async def test_stop_activated_between_transport_retries_prevents_second_publish(monkeypatch):
    from commands import publisher
    query = AsyncMock(side_effect=[[], [{'type': 'EMERGENCY_STOP_ACTIVATED'}]])
    publish = AsyncMock(side_effect=ConnectionError('retry'))
    failed = AsyncMock()
    monkeypatch.setattr(publisher, 'fetch', query)
    monkeypatch.setattr(publisher, 'get_mqtt_client', AsyncMock())
    monkeypatch.setattr(publisher, 'publish_command_mqtt', publish)
    monkeypatch.setattr(publisher, 'mark_command_send_failed', failed)
    monkeypatch.setattr(publisher.asyncio, 'sleep', AsyncMock())
    with pytest.raises(HTTPException) as exc:
        await publisher.publish_command_with_retry(
            payload={'params': {'state': True}}, cmd_id='test-stop-retry', cmd_name='set_relay',
            zone_id=7, node_uid='nd-1', channel='fan_A', effective_gh_uid='gh-1', zone_uid='zn-1',
        )
    assert exc.value.status_code == 409
    assert publish.await_count == 1
    failed.assert_awaited_once_with('test-stop-retry', 'operator_estop_admission_refused')


@pytest.mark.asyncio
async def test_stop_during_mqtt_reconnect_is_rechecked_before_wire_enqueue(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from command_service import publish_command_mqtt
    from commands import publisher
    wire_publish = Mock()
    stopped = False

    async def reconnect():
        nonlocal stopped
        stopped = True

    async def read_latch(*args):
        return [{"type": "EMERGENCY_STOP_ACTIVATED"}] if stopped else []

    client = SimpleNamespace(is_connected=lambda: stopped, start=AsyncMock(side_effect=reconnect),
        _client=SimpleNamespace(_client=SimpleNamespace(publish=wire_publish)))
    monkeypatch.setattr(publisher, 'fetch', AsyncMock(side_effect=read_latch))
    monkeypatch.setattr(publisher, 'get_mqtt_client', AsyncMock(return_value=client))
    monkeypatch.setattr(publisher, 'publish_command_mqtt', publish_command_mqtt)
    monkeypatch.setattr(publisher, 'mark_command_send_failed', AsyncMock())
    with pytest.raises(HTTPException) as exc:
        await publisher.publish_command_with_retry(payload={"params": {"state": True}}, cmd_id='reconnect-stop',
            cmd_name='set_relay', zone_id=7, node_uid='nd-1', channel='fan_A', effective_gh_uid='gh-1', zone_uid='zn-1')
    assert exc.value.status_code == 409
    client.start.assert_awaited_once()
    wire_publish.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('cmd,channel,params', [
    ('exit_safe_mode', 'pump', {}), ('exit_safe_mode', 'system', {'state': True}),
    ('run_pump', 'system', {}), ('dose', 'system', {}),
])
async def test_only_plain_system_exit_may_use_a_release_reservation(cmd, channel, params):
    query = AsyncMock(return_value=[{'type': 'EMERGENCY_STOP_RELEASE_REQUESTED'}])
    with pytest.raises(HTTPException) as exc:
        await reject_if_operator_estop_active(
            zone_id=7, cmd=cmd, params=params, channel=channel, node_uid='nd-1',
            cmd_id='reserved', fetch_fn=query,
        )
    assert exc.value.status_code == 409
    assert query.await_args.args[1:] == (7,)


@pytest.mark.asyncio
async def test_new_stop_during_exit_reconnect_prevents_wire_publish(monkeypatch):
    from commands import publisher
    query = AsyncMock(side_effect=[[], [{'type': 'EMERGENCY_STOP_ACTIVATED'}]])
    wire = AsyncMock()

    async def reconnect(*args, before_publish, **kwargs):
        await before_publish()
        await wire()

    monkeypatch.setattr(publisher, 'fetch', query)
    monkeypatch.setattr(publisher, 'get_mqtt_client', AsyncMock())
    monkeypatch.setattr(publisher, 'publish_command_mqtt', reconnect)
    monkeypatch.setattr(publisher, 'mark_command_send_failed', AsyncMock())
    with pytest.raises(HTTPException) as exc:
        await publisher.publish_command_with_retry(
            payload={'params': {}}, cmd_id='reserved', cmd_name='exit_safe_mode', zone_id=7,
            node_uid='nd-1', channel='system', effective_gh_uid='gh-1', zone_uid='zn-1',
        )
    assert exc.value.status_code == 409
    assert [call.args[1:] for call in query.await_args_list] == [(7, 'reserved', 'nd-1')] * 2
    wire.assert_not_awaited()
