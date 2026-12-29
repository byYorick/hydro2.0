import asyncio
import logging
import signal
import time
from contextlib import asynccontextmanager
from functools import partial

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from common.fastapi_http_errors import enrich_http_exception_content

import state
from command_routes import router as command_router
from common.alert_queue import retry_worker as alert_retry_worker
from common.command_status_queue import (
    repair_worker as command_status_repair_worker,
    retry_worker as command_retry_worker,
)
from commands.drain import drain_stale_queued_commands_once, drain_worker as queued_command_drain_worker
from commands.estop import operator_stop_worker
from common.env import get_settings
from common.http_client_pool import close_http_client as close_unified_http_client
from common.mqtt import get_mqtt_client
from common.redis_queue import TelemetryQueue, close_redis_client
from common.service_logs import send_service_log
from common.trace_context import clear_trace_id, set_trace_id_from_headers
from handlers.inbox import receive as receive_critical_message
from ingest_routes import router as ingest_router
from metrics import initialize_counter_series
from mqtt_handlers import (
    handle_config_report,
    handle_diagnostics,
    handle_error,
    handle_heartbeat,
    handle_lwt,
    handle_node_hello,
    handle_status,
    handle_time_request,
    monitor_offline_nodes,
)
from system_routes import router as system_router
from telemetry_processing import handle_telemetry, process_realtime_queue, process_telemetry_queue

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan context manager для управления startup и shutdown событиями."""
    logger.info("Starting History Logger service")
    send_service_log(
        service="history-logger",
        level="info",
        message="History Logger service starting",
        context={"stage": "startup"},
    )

    initialize_counter_series()

    # Reset runtime state on each startup (important for tests/restarts).
    state.shutdown_event.clear()
    state.background_tasks.clear()
    s = get_settings()

    if state.telemetry_queue is None:
        state.telemetry_queue = TelemetryQueue()

    try:
        reclaimed = await state.telemetry_queue.reclaim_processing()
        if reclaimed:
            logger.info("Reclaimed %s telemetry item(s) from processing list", reclaimed)
    except Exception:
        logger.warning("Failed to reclaim telemetry processing list on startup", exc_info=True)

    # Install every callback before CONNECT: a persistent broker can replay
    # inflight deliveries immediately after CONNACK, before startup resumes.
    mqtt = await get_mqtt_client(manual_ack=True, start=False)
    subscribe = partial(mqtt.subscribe, start=False)
    await subscribe(
        "hydro/+/+/+/+/telemetry", partial(handle_telemetry, durable=True), ack_after_handler=True
    )
    await subscribe("hydro/+/+/+/heartbeat", handle_heartbeat)
    await subscribe("hydro/+/+/+/status", handle_status)
    await subscribe("hydro/+/+/+/lwt", handle_lwt)
    await subscribe("hydro/+/+/+/diagnostics", handle_diagnostics)
    await subscribe("hydro/+/+/+/error", handle_error)
    await subscribe("hydro/node_hello", handle_node_hello)
    await subscribe("hydro/+/+/+/node_hello", handle_node_hello)
    await subscribe("hydro/+/+/+/config_report", handle_config_report)
    await subscribe("hydro/+/+/+/+/command_response", receive_critical_message, ack_after_handler=True)
    await subscribe("hydro/+/+/+/+/event", receive_critical_message, ack_after_handler=True)
    await subscribe("hydro/time/request", handle_time_request)

    await mqtt.start()

    state.background_tasks.append(asyncio.create_task(
        operator_stop_worker(state.shutdown_event), name="operator_stop_dispatch"
    ))

    task = asyncio.create_task(process_telemetry_queue(), name="telemetry_queue_processor")
    state.background_tasks.append(task)

    realtime_task = asyncio.create_task(process_realtime_queue())
    state.background_tasks.append(realtime_task)

    command_retry_task = asyncio.create_task(
        command_retry_worker(interval=30.0, shutdown_event=state.shutdown_event)
    )
    state.background_tasks.append(command_retry_task)

    command_repair_task = asyncio.create_task(
        command_status_repair_worker(
            interval=s.command_status_repair_interval_sec,
            stale_after_seconds=s.command_status_repair_stale_after_sec,
            batch_size=s.command_status_repair_batch_size,
            shutdown_event=state.shutdown_event,
        )
    )
    state.background_tasks.append(command_repair_task)

    try:
        drain_summary = await drain_stale_queued_commands_once(
            stale_after_seconds=s.command_status_repair_stale_after_sec,
            limit=s.command_status_repair_batch_size,
        )
        if drain_summary.get("drained", 0) > 0:
            logger.info("Startup queued command drain: %s", drain_summary)
    except Exception:
        logger.warning("Startup queued command drain failed", exc_info=True)

    queued_drain_task = asyncio.create_task(
        queued_command_drain_worker(
            interval=s.command_status_repair_interval_sec,
            stale_after_seconds=s.command_status_repair_stale_after_sec,
            batch_size=s.command_status_repair_batch_size,
            shutdown_event=state.shutdown_event,
        )
    )
    state.background_tasks.append(queued_drain_task)

    alert_retry_task = asyncio.create_task(
        alert_retry_worker(interval=30.0, shutdown_event=state.shutdown_event)
    )
    state.background_tasks.append(alert_retry_task)

    offline_task = asyncio.create_task(monitor_offline_nodes())
    state.background_tasks.append(offline_task)


    logger.info("History Logger service started")
    logger.info(
        "Subscribed to MQTT topics: hydro/+/+/+/+/telemetry, hydro/+/+/+/heartbeat, "
        "hydro/+/+/+/status, hydro/+/+/+/lwt, hydro/+/+/+/diagnostics, "
        "hydro/+/+/+/error, hydro/node_hello, hydro/+/+/+/node_hello, "
        "hydro/+/+/+/config_report, "
        "hydro/+/+/+/+/command_response, hydro/+/+/+/+/event"
    )

    yield

    logger.info("Shutting down History Logger service")

    try:
        final_drain = await drain_stale_queued_commands_once(
            stale_after_seconds=0.0,
            limit=s.command_status_repair_batch_size,
        )
        if final_drain.get("scanned", 0) > 0:
            logger.info("Shutdown queued command drain: %s", final_drain)
    except Exception:
        logger.warning("Shutdown queued command drain failed", exc_info=True)

    state.shutdown_event.set()

    telemetry_task = next(
        (
            task
            for task in state.background_tasks
            if task.get_name() == "telemetry_queue_processor"
        ),
        None,
    )
    other_tasks = [
        task for task in state.background_tasks if task is not telemetry_task
    ]

    if telemetry_task and not telemetry_task.done():
        drain_timeout = getattr(s, "telemetry_shutdown_drain_timeout_sec", 30.0)
        logger.info(
            "Waiting for telemetry queue processor to drain (timeout=%ss)...",
            drain_timeout,
        )
        try:
            await asyncio.wait_for(
                telemetry_task,
                timeout=drain_timeout + 5.0,
            )
            logger.info("Telemetry queue processor drained")
        except asyncio.TimeoutError:
            logger.warning(
                "Telemetry queue drain timed out after %ss, cancelling processor",
                drain_timeout,
            )
            telemetry_task.cancel()
            try:
                await telemetry_task
            except asyncio.CancelledError:
                pass

    if other_tasks:
        logger.info(
            f"Waiting for {len(other_tasks)} background tasks to complete..."
        )
        try:
            await asyncio.wait_for(
                asyncio.gather(*other_tasks, return_exceptions=True),
                timeout=s.shutdown_timeout_sec,
            )
            logger.info("All background tasks completed")
        except asyncio.TimeoutError:
            logger.warning("Timeout waiting for background tasks, forcing shutdown")
            for task in other_tasks:
                if not task.done():
                    task.cancel()
        finally:
            state.background_tasks.clear()
    else:
        state.background_tasks.clear()

    await asyncio.sleep(s.shutdown_wait_sec)

    await close_redis_client()
    await close_unified_http_client()

    logger.info("History Logger service stopped")
    send_service_log(
        service="history-logger",
        level="info",
        message="History Logger service stopped",
        context={"stage": "shutdown"},
    )


async def log_requests(request: Request, call_next):
    """Логирование всех входящих HTTP запросов для диагностики."""
    trace_id = set_trace_id_from_headers(request.headers, fallback_generate=True)
    start_time = time.time()

    client_ip = request.client.host if request.client else "unknown"
    full_url = str(request.url)
    logger.info(
        "[HTTP_REQUEST] %s %s from %s, full_url=%s, headers_count=%s, has_body=%s",
        request.method,
        request.url.path,
        client_ip,
        full_url,
        len(request.headers),
        request.headers.get("content-length", "0") != "0",
    )

    auth_header = request.headers.get("Authorization", "")
    if auth_header:
        logger.debug("[HTTP_REQUEST] Authorization header present")
    else:
        logger.debug("[HTTP_REQUEST] No Authorization header")

    try:
        response = await call_next(request)
        process_time = time.time() - start_time
        logger.info(
            "[HTTP_REQUEST] %s %s -> %s (%.3fs)",
            request.method,
            request.url.path,
            response.status_code,
            process_time,
        )
        if trace_id:
            response.headers["X-Trace-Id"] = trace_id
        return response
    except Exception as e:
        process_time = time.time() - start_time
        logger.error(
            "[HTTP_REQUEST] %s %s -> ERROR: %s (%.3fs)",
            request.method,
            request.url.path,
            e,
            process_time,
            exc_info=True,
        )
        raise
    finally:
        clear_trace_id()


def create_app() -> FastAPI:
    app = FastAPI(title="History Logger", lifespan=lifespan)

    @app.exception_handler(HTTPException)
    async def localized_http_exception_handler(
        request: Request,
        exc: HTTPException,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=enrich_http_exception_content(exc),
        )

    app.middleware("http")(log_requests)
    app.include_router(system_router)
    app.include_router(command_router)
    app.include_router(ingest_router)
    return app


app = create_app()


def setup_signal_handlers() -> None:
    """Настройка обработчиков сигналов для graceful shutdown."""

    def signal_handler(signum, frame):
        logger.info(f"Received signal {signum}, initiating shutdown...")
        state.shutdown_event.set()

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
