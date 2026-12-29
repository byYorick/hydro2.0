"""FastAPI routes для command publish. Вся логика — в ``commands/`` subpackage."""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, Body, HTTPException, Path, Query, Request

from auth import _auth_ingest, resolve_command_principal
from command_service import (
    NodeSecretResolutionError,
    _create_command_payload,
    _get_gh_uid_from_zone_id,
    _get_zone_uid_from_id,
    _resolve_node_secret,
    publish_command_mqtt,
    publish_config_mqtt,
    publish_config_temp_mqtt,
)
from common.commands import mark_command_send_failed, mark_command_sent
from common.db import execute, fetch
from common.db import create_zone_event
from common.env import get_settings
from common.infra_alerts import send_infra_alert
from common.mqtt import get_mqtt_client
from common.trace_context import set_trace_id
from commands.dispatch import _try_claim_cmd_for_publish, reserve_dispatch
from commands.lifecycle import ensure_command_for_publish
from commands.publisher import publish_command_with_retry
from commands.lease_gate import (
    is_automation_engine_principal,
    is_fail_safe_off_command,
    reject_if_zone_lease_held,
)
from commands.resolution import (
    require_node_assigned_to_zone,
    resolve_effective_gh_uid,
    resolve_zone_uid_for_command_publish,
)
from commands.node_secret_wire import prepare_node_config_for_mqtt
from commands.validation import (
    apply_trace_id,
    validate_command_request_contract,
)
from live_status_probe import probe_node_status
from models import CommandRequest, NodeConfigPublishRequest

logger = logging.getLogger(__name__)

router = APIRouter()


# Backward-compat exports for legacy tests/imports that patch symbols from
# this module directly.
async def _ensure_command_for_publish(**kwargs):
    with _legacy_dependency_scope():
        return await ensure_command_for_publish(**kwargs)


def _legacy_dependency_scope():
    """Bind an immutable request-local snapshot for legacy ingress exports."""
    from commands.dependencies import bind_dependencies

    return bind_dependencies(
        fetch=fetch,
        execute=execute,
        get_settings=get_settings,
        _get_gh_uid_from_zone_id=_get_gh_uid_from_zone_id,
        _get_zone_uid_from_id=_get_zone_uid_from_id,
        send_infra_alert=send_infra_alert,
        create_zone_event=create_zone_event,
        get_mqtt_client=get_mqtt_client,
        publish_command_mqtt=publish_command_mqtt,
        mark_command_sent=mark_command_sent,
        mark_command_send_failed=mark_command_send_failed,
    )


def _log_config_publish_context(
    *,
    node_uid: str,
    topic: str,
    config_payload: dict,
    is_temp: bool,
) -> None:
    import json as json_lib

    has_secret = isinstance(config_payload.get("node_secret"), str) and bool(config_payload.get("node_secret"))
    has_wrapped = isinstance(config_payload.get("node_secret_enc"), str) and bool(config_payload.get("node_secret_enc"))
    payload_size = len(json_lib.dumps(config_payload, separators=(",", ":")))
    logger.info(
        "[CONFIG_PUBLISH] node_uid=%s topic=%s temp=%s node_secret_present=%s node_secret_enc_present=%s payload_size=%s",
        node_uid,
        topic,
        is_temp,
        has_secret,
        has_wrapped,
        payload_size,
    )


@router.post("/nodes/{node_uid}/config")
async def publish_node_config(
    request: Request,
    node_uid: str,
    req: NodeConfigPublishRequest = Body(...),
):
    """Publish NodeConfig в MQTT. Требует greenhouse_uid + zone_id/zone_uid."""
    with _legacy_dependency_scope():
        _auth_ingest(request)

        if not req.zone_id and not req.zone_uid:
            raise HTTPException(status_code=400, detail="zone_id or zone_uid is required")

        zone_uid = req.zone_uid
        if not zone_uid and req.zone_id:
            zone_uid = await _get_zone_uid_from_id(req.zone_id)

        if not zone_uid:
            raise HTTPException(status_code=400, detail="zone_uid could not be resolved")

        if not req.zone_id:
            raise HTTPException(status_code=400, detail="zone_id is required to resolve greenhouse_uid")

        node_rows = await fetch(
            """
            SELECT id, zone_id, pending_zone_id, hardware_id,
                   config->>'node_secret' AS node_secret
            FROM nodes
            WHERE uid = $1
            """,
            node_uid,
        )
        if not node_rows:
            raise HTTPException(status_code=404, detail="node_uid not found")

        node = node_rows[0]
        node_zone_id = node.get("zone_id")
        pending_zone_id = node.get("pending_zone_id")
        hardware_id = node.get("hardware_id")

        logger.info(
            "[CONFIG_PUBLISH] Decision inputs: node_uid=%s, node_zone_id=%s, pending_zone_id=%s, req_zone_id=%s",
            node_uid,
            node_zone_id,
            pending_zone_id,
            req.zone_id,
        )

        if node_zone_id and node_zone_id != req.zone_id:
            raise HTTPException(status_code=409, detail="node is already bound to another zone")

        if pending_zone_id and pending_zone_id != req.zone_id and not node_zone_id:
            raise HTTPException(status_code=409, detail="pending_zone_id does not match requested zone_id")

        gh_uid = await resolve_effective_gh_uid(req.zone_id, req.greenhouse_uid)

        mqtt = await get_mqtt_client()
        stored_secret = node.get("node_secret")
        config_payload = prepare_node_config_for_mqtt(
            dict(req.config),
            node_uid=node_uid,
            node_secret=stored_secret if isinstance(stored_secret, str) else None,
        )
        use_temp_topic = pending_zone_id == req.zone_id and not node_zone_id
        if pending_zone_id == req.zone_id and node_zone_id:
            raise HTTPException(
                status_code=409,
                detail="inconsistent node binding state: zone_id and pending_zone_id are both set",
            )

        if use_temp_topic:
            if not hardware_id:
                raise HTTPException(status_code=409, detail="hardware_id is required for temp config publish")
            logger.info(
                "[CONFIG_PUBLISH] Using temp topic publish: node_uid=%s, hardware_id=%s, zone_id=%s, zone_uid=%s",
                node_uid,
                hardware_id,
                req.zone_id,
                zone_uid,
            )
            temp_topic = f"hydro/gh-temp/zn-temp/{hardware_id}/config"
            _log_config_publish_context(
                node_uid=node_uid,
                topic=temp_topic,
                config_payload=config_payload,
                is_temp=True,
            )
            await publish_config_temp_mqtt(
                mqtt_client=mqtt,
                hardware_id=hardware_id,
                config_payload=config_payload,
            )
        else:
            zone_segment = zone_uid or f"zn-{req.zone_id}"
            topic = f"hydro/{gh_uid}/{zone_segment}/{node_uid}/config"
            _log_config_publish_context(
                node_uid=node_uid,
                topic=topic,
                config_payload=config_payload,
                is_temp=False,
            )
            logger.info(
                "[CONFIG_PUBLISH] Using normal topic publish: node_uid=%s, zone_id=%s, zone_uid=%s, gh_uid=%s",
                node_uid,
                req.zone_id,
                zone_uid,
                gh_uid,
            )
            await publish_config_mqtt(
                mqtt_client=mqtt,
                gh_uid=gh_uid,
                zone_id=req.zone_id,
                node_uid=node_uid,
                config_payload=config_payload,
                zone_uid=zone_uid,
            )

        return {
            "status": "ok",
            "data": {
                "node_uid": node_uid,
                "greenhouse_uid": gh_uid,
                "zone_id": req.zone_id,
                "zone_uid": zone_uid,
            },
        }


async def _publish_command_core(
    *,
    req: CommandRequest,
    zone_id: int,
    node_uid: str,
    channel: str,
    principal: str,
    log_context: Optional[dict] = None,
) -> dict:
    """Общая часть всех трёх command-routes: validate → resolve → ensure DB → publish retry.

    Route-handler'ы отличаются только тем, ОТКУДА берутся ``zone_id/node_uid/channel``
    (path vs body), и что они валидируют на входе. Этот helper централизует всё остальное.
    """
    with _legacy_dependency_scope():
        validate_command_request_contract(req)

        node_id = await require_node_assigned_to_zone(node_uid, zone_id)
        zone_uid = await resolve_zone_uid_for_command_publish(zone_id)
        claimed_source = str(req.source or "").strip()
        if is_automation_engine_principal(claimed_source) and not is_automation_engine_principal(principal):
            raise HTTPException(
                status_code=403,
                detail={"error": "command_source_untrusted"},
            )
        command_source = principal
        await reject_if_zone_lease_held(
            zone_id=zone_id,
            cmd=req.cmd or "",
            params=req.params,
            source=command_source,
            cmd_id=req.cmd_id,
            channel=channel,
            node_uid=node_uid,
            node_id=node_id,
            fetch_fn=fetch,
        )
        effective_gh_uid = await resolve_effective_gh_uid(zone_id, req.greenhouse_uid)

        try:
            secret = await _resolve_node_secret(
                node_uid=node_uid,
                node_id=node_id,
                zone_id=zone_id,
            )
            payload = _create_command_payload(
                node_uid=node_uid,
                secret=secret,
                cmd=req.cmd,
                cmd_id=req.cmd_id,
                params=req.params,
                ts=req.ts,
                sig=req.sig,
            )
        except NodeSecretResolutionError as e:
            raise HTTPException(status_code=503, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        cmd_id = payload["cmd_id"]
        set_trace_id(cmd_id, allow_generate=False)

        async with _try_claim_cmd_for_publish(cmd_id, allow_missing=True) as claimed:
            if not claimed:
                raise HTTPException(status_code=409, detail="Command dispatch already in progress")
            skip_response = await ensure_command_for_publish(
                cmd_id=cmd_id,
                zone_id=zone_id,
                node_id=node_id,
                node_uid=node_uid,
                channel=channel,
                cmd_name=req.get_command_name(),
                params=req.params,
                command_source=command_source,
            )
            if skip_response:
                return skip_response

            if req.get_command_name() not in {"state", "test_sensor"} and not is_fail_safe_off_command(
                req.get_command_name(), req.params
            ):
                await reserve_dispatch(cmd_id)
            return await publish_command_with_retry(
                payload=payload,
                cmd_id=cmd_id,
                cmd_name=req.get_command_name(),
                zone_id=zone_id,
                node_uid=node_uid,
                channel=channel,
                effective_gh_uid=effective_gh_uid,
                zone_uid=zone_uid,
                log_context=log_context,
            )


@router.post("/zones/{zone_id}/commands")
async def publish_zone_command(request: Request, zone_id: int, req: CommandRequest = Body(...)):
    """Publish команду для зоны через history-logger (единственный путь команд → MQTT)."""
    principal = resolve_command_principal(request)
    apply_trace_id(req.trace_id)

    if not (req.greenhouse_uid and req.node_uid and req.channel):
        raise HTTPException(status_code=400, detail="greenhouse_uid, node_uid and channel are required")

    return await _publish_command_core(
        req=req,
        zone_id=zone_id,
        node_uid=req.node_uid,
        channel=req.channel,
        principal=principal,
    )


@router.get("/nodes/{node_uid}/live-status")
async def live_node_status(
    request: Request,
    node_uid: str = Path(..., min_length=1),
    greenhouse_uid: str = Query(..., min_length=1),
    zone_segment: str = Query(..., min_length=1),
    timeout_sec: float = Query(5.0, ge=1.0, le=15.0),
):
    """MQTT live probe узла: подписка на retained/status/lwt/heartbeat/telemetry, без publish."""
    _auth_ingest(request)

    loop = asyncio.get_event_loop()
    try:
        result = await loop.run_in_executor(
            None,
            lambda: probe_node_status(
                greenhouse_uid.strip(),
                zone_segment.strip(),
                node_uid,
                float(timeout_sec),
            ),
        )
    except Exception as e:
        logger.error("live_node_status probe failed: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail=f"live_status_probe_failed: {e!s}") from e

    return {"status": "ok", "data": result}


@router.post("/nodes/{node_uid}/commands")
async def publish_node_command(request: Request, node_uid: str, req: CommandRequest = Body(...)):
    """Publish команду для ноды через history-logger."""
    principal = resolve_command_principal(request)
    apply_trace_id(req.trace_id)

    if not (req.greenhouse_uid and req.zone_id and req.channel):
        raise HTTPException(status_code=400, detail="greenhouse_uid, zone_id and channel are required")

    return await _publish_command_core(
        req=req,
        zone_id=req.zone_id,
        node_uid=node_uid,
        channel=req.channel,
        principal=principal,
    )


@router.post("/commands")
async def publish_command(request: Request, req: CommandRequest = Body(...)):
    """Универсальный endpoint: все параметры берутся из body."""
    principal = resolve_command_principal(request)
    apply_trace_id(req.trace_id)

    validate_command_request_contract(req)

    if not (req.greenhouse_uid and req.zone_id and req.node_uid and req.channel):
        raise HTTPException(
            status_code=400,
            detail="greenhouse_uid, zone_id, node_uid and channel are required",
        )

    log_context = {
        "zone_id": req.zone_id,
        "node_uid": req.node_uid,
        "channel": req.channel,
        "cmd_id": req.cmd_id,
        "command": req.get_command_name(),
        "source": principal,
    }
    if req.trace_id:
        log_context["trace_id"] = req.trace_id
    logger.info(
        f"Publishing command via /commands endpoint: {log_context}",
        extra=log_context,
    )

    return await _publish_command_core(
        req=req,
        zone_id=req.zone_id,
        node_uid=req.node_uid,
        channel=req.channel,
        principal=principal,
        log_context=log_context,
    )
