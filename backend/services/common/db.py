import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
import inspect
import json
import logging
import os
import threading
import weakref
from datetime import datetime, timezone
from typing import Any, Optional, Dict, Mapping

import asyncpg

from .env import get_database_settings
from .utils.time import utcnow

logger = logging.getLogger(__name__)

_state_lock = threading.Lock()
_pools: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncpg.pool.Pool]" = weakref.WeakKeyDictionary()
_pool_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()
_ZONE_EVENT_NOTIFY_CHANNEL = "ae_zone_event"
_LEVEL_SWITCH_CHANGED_DEDUP_WINDOW_SEC = max(
    1,
    int(os.getenv("ZONE_EVENT_LEVEL_SWITCH_DEDUP_WINDOW_SEC", "2")),
)
_IRRIGATION_DECISION_SNAPSHOT_LOCKED_DEDUP_WINDOW_SEC = max(
    1,
    int(os.getenv("ZONE_EVENT_IRRIGATION_SNAPSHOT_LOCKED_DEDUP_WINDOW_SEC", "30")),
)
_STALE_SCHEMA_ERROR_FRAGMENTS = (
    "could not open relation with oid",
    "cache lookup failed for relation",
    "cached plan must not change result type",
)


def _get_pool_lock(loop: asyncio.AbstractEventLoop) -> asyncio.Lock:
    """
    Возвращает lock инициализации пула для конкретного event loop.
    Доступ к структурам состояния защищен thread lock, т.к. сервис может
    работать с несколькими loop в разных потоках (например, main loop + API thread).
    """
    with _state_lock:
        lock = _pool_locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            _pool_locks[loop] = lock
        return lock


def _get_pool_for_loop(loop: asyncio.AbstractEventLoop) -> Optional[asyncpg.pool.Pool]:
    with _state_lock:
        return _pools.get(loop)


def _set_pool_for_loop(loop: asyncio.AbstractEventLoop, pool: asyncpg.pool.Pool) -> None:
    with _state_lock:
        _pools[loop] = pool


def _drop_pool_for_loop(loop: asyncio.AbstractEventLoop, pool: asyncpg.pool.Pool) -> bool:
    with _state_lock:
        current_pool = _pools.get(loop)
        if current_pool is not pool:
            return False
        _pools.pop(loop, None)
        return True


async def _init_connection(conn: asyncpg.Connection) -> None:
    """
    Настраиваем кодеки JSON/JSONB один раз для каждого подключения.
    Это позволяет безопасно передавать dict/list прямо в запросы без предварительного json.dumps.
    """
    await conn.set_type_codec(
        "json",
        encoder=json.dumps,
        decoder=json.loads,
        schema="pg_catalog",
        format="text",
    )
    await conn.set_type_codec(
        "jsonb",
        encoder=json.dumps,
        decoder=json.loads,
        schema="pg_catalog",
        format="text",
    )


async def get_pool() -> asyncpg.pool.Pool:
    loop = asyncio.get_running_loop()

    pool = _get_pool_for_loop(loop)
    if pool is not None:
        return pool

    async with _get_pool_lock(loop):
        # Double-check после lock, чтобы не создать pool повторно в гонке.
        pool = _get_pool_for_loop(loop)
        if pool is not None:
            return pool

        s = get_database_settings()
        pool_min_size = max(1, int(getattr(s, "pg_pool_min_size", 1)))
        pool_max_size = max(pool_min_size, int(getattr(s, "pg_pool_max_size", 5)))
        # В тестах Pytest может создавать несколько event loop в рамках одного прогона,
        # а pool кешируется по loop. Чтобы не упираться в лимит соединений PostgreSQL,
        # ограничиваем размер пула на loop.
        if os.getenv("PYTEST_CURRENT_TEST"):
            pool_min_size = 1
            pool_max_size = 1
        pg_app_name = str(getattr(s, "pg_app_name", "hydro:python-service"))

        pool = await asyncpg.create_pool(
            host=s.pg_host,
            port=s.pg_port,
            database=s.pg_db,
            user=s.pg_user,
            password=s.pg_pass,
            min_size=pool_min_size,
            max_size=pool_max_size,
            server_settings={"application_name": pg_app_name},
            init=_init_connection,
        )
        logger.info(
            "Initialized PostgreSQL pool: min_size=%s max_size=%s app_name=%s",
            pool_min_size,
            pool_max_size,
            pg_app_name,
        )
        _set_pool_for_loop(loop, pool)
        return pool


def _is_stale_schema_error(exc: Exception) -> bool:
    if isinstance(exc, (asyncpg.InvalidCachedStatementError, asyncpg.OutdatedSchemaCacheError)):
        return True
    if isinstance(exc, asyncpg.InternalServerError):
        message = str(exc).lower()
        return any(fragment in message for fragment in _STALE_SCHEMA_ERROR_FRAGMENTS)

    message = str(exc).lower()
    return any(fragment in message for fragment in _STALE_SCHEMA_ERROR_FRAGMENTS)


async def _expire_pool_connections(pool: asyncpg.pool.Pool) -> None:
    expire_connections = getattr(pool, "expire_connections", None)
    if callable(expire_connections):
        maybe_awaitable = expire_connections()
        if inspect.isawaitable(maybe_awaitable):
            await maybe_awaitable
        return

    loop = asyncio.get_running_loop()
    should_close = _drop_pool_for_loop(loop, pool)
    if should_close:
        await pool.close()


def _pool_acquire_kwargs() -> dict[str, float]:
    if os.getenv("PYTEST_CURRENT_TEST"):
        return {}
    s = get_database_settings()
    timeout = float(getattr(s, "pg_pool_acquire_timeout_sec", 5.0))
    return {"timeout": timeout}


_transaction = ContextVar("hydro_db_transaction", default=None)


@asynccontextmanager
async def transaction():
    """Bind execute/fetch helpers to one connection for this task only."""
    if _transaction.get() is not None:
        raise RuntimeError("Nested common.db transaction")
    pool = await get_pool()
    async with pool.acquire(**_pool_acquire_kwargs()) as conn:
        async with conn.transaction():
            token = _transaction.set((asyncio.current_task(), conn))
            try:
                yield conn
            finally:
                _transaction.reset(token)


async def _run_query(operation: str, query: str, *args: Any):
    bound = _transaction.get()
    if bound is not None:
        task, conn = bound
        if task is not asyncio.current_task():
            raise RuntimeError("Database transaction cannot cross task boundaries")
        # Never reconnect or partially replay a failed transaction.
        return await getattr(conn, operation)(query, *args)

    pool = await get_pool()
    acquire_kwargs = _pool_acquire_kwargs()

    try:
        async with pool.acquire(**acquire_kwargs) as conn:
            try:
                return await getattr(conn, operation)(query, *args)
            except Exception as exc:
                if not _is_stale_schema_error(exc):
                    raise

                logger.warning(
                    "Detected stale PostgreSQL schema cache during %s; refreshing pool connections and retrying once: %s",
                    operation,
                    exc,
                )
                reload_schema_state = getattr(conn, "reload_schema_state", None)
                if callable(reload_schema_state):
                    try:
                        maybe_awaitable = reload_schema_state()
                        if inspect.isawaitable(maybe_awaitable):
                            await maybe_awaitable
                    except Exception:
                        logger.warning(
                            "Failed to reload PostgreSQL schema state after stale cache error",
                            exc_info=True,
                        )
    except TimeoutError:
        logger.error(
            "PostgreSQL pool acquire timed out during %s (timeout=%ss)",
            operation,
            acquire_kwargs.get("timeout"),
        )
        raise

    await _expire_pool_connections(pool)

    retry_pool = await get_pool()
    try:
        async with retry_pool.acquire(**acquire_kwargs) as conn:
            return await getattr(conn, operation)(query, *args)
    except TimeoutError:
        logger.error(
            "PostgreSQL pool acquire timed out during %s retry (timeout=%ss)",
            operation,
            acquire_kwargs.get("timeout"),
        )
        raise


async def execute(query: str, *args: Any) -> str:
    return await _run_query("execute", query, *args)


async def fetch(query: str, *args: Any):
    return await _run_query("fetch", query, *args)


async def upsert_telemetry_last(
    sensor_id: int,
    value: Optional[float],
    ts: Optional[datetime] = None,
    quality: str = "GOOD",
):
    """
    Обновить или вставить последнее значение телеметрии.
    """
    sample_ts = ts
    if sample_ts and getattr(sample_ts, "tzinfo", None):
        sample_ts = sample_ts.astimezone(timezone.utc).replace(tzinfo=None)
    if not sample_ts:
        sample_ts = utcnow().replace(tzinfo=None)
    
    await execute(
        """
        INSERT INTO telemetry_last (sensor_id, last_value, last_ts, last_quality, updated_at)
        VALUES ($1, $2, $3, $4, $5)
        ON CONFLICT (sensor_id)
        DO UPDATE SET 
            last_value = EXCLUDED.last_value, 
            last_ts = EXCLUDED.last_ts, 
            last_quality = EXCLUDED.last_quality,
            updated_at = EXCLUDED.updated_at
        WHERE EXCLUDED.last_ts > telemetry_last.last_ts
        """,
        sensor_id,
        value,
        sample_ts,
        quality,
        sample_ts,
    )


async def upsert_unassigned_node_error(
    hardware_id: str,
    error_message: str,
    error_code: Optional[str] = None,
    severity: str = "ERROR",
    topic: str = "",
    last_payload: Optional[Dict[str, Any]] = None
):
    """
    Записать или обновить ошибку неназначенного узла.
    
    Args:
        hardware_id: Hardware ID узла из temp-топика
        error_message: Текст ошибки
        error_code: Код ошибки (опционально, используется как часть уникального ключа)
        severity: Уровень ошибки (ERROR, WARNING, CRITICAL, etc)
        topic: MQTT топик, откуда пришла ошибка
        last_payload: Последний payload ошибки (опционально)
    """
    last_payload_json = json.dumps(last_payload) if last_payload else None

    update_query = """
        UPDATE unassigned_node_errors
        SET
            count = count + 1,
            last_seen_at = NOW(),
            updated_at = NOW(),
            last_payload = $1::jsonb,
            error_message = $2,
            severity = $3,
            topic = $4
        WHERE hardware_id = $5 AND COALESCE(error_code, '') = COALESCE($6, '')
    """

    insert_query = """
        INSERT INTO unassigned_node_errors (
            hardware_id, error_message, error_code, severity, topic, last_payload,
            count, first_seen_at, last_seen_at, updated_at
        )
        VALUES ($1, $2, $3, $4, $5, $6::jsonb, 1, NOW(), NOW(), NOW())
    """

    def _affected_rows(command_tag: str) -> int:
        try:
            return int(str(command_tag).split()[-1])
        except (TypeError, ValueError, IndexError):
            return 0

    updated_tag = await execute(
        update_query,
        last_payload_json,
        error_message,
        severity,
        topic,
        hardware_id,
        error_code,
    )
    if _affected_rows(updated_tag) > 0:
        return

    try:
        await execute(
            insert_query,
            hardware_id,
            error_message,
            error_code,
            severity,
            topic,
            last_payload_json,
        )
    except Exception as exc:
        # Возможна гонка конкурентных вставок: второй воркер ловит unique violation.
        is_unique_violation = isinstance(exc, asyncpg.UniqueViolationError) or getattr(exc, "sqlstate", None) == "23505"
        if not is_unique_violation:
            raise

        await execute(
            update_query,
            last_payload_json,
            error_message,
            severity,
            topic,
            hardware_id,
            error_code,
        )


def _coerce_optional_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if float(value) == 1.0:
            return True
        if float(value) == 0.0:
            return False
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return None


def _payload_field(payload: Mapping[str, Any], key: str) -> Any:
    value = payload.get(key)
    if value is not None:
        return value
    nested = payload.get("payload")
    if isinstance(nested, Mapping):
        return nested.get(key)
    return None


async def create_zone_event(zone_id: int, event_type: str, details: Optional[Dict[str, Any]] = None) -> bool:
    """Create a zone event according to DATA_MODEL_REFERENCE.md section 8.1."""
    if await _should_skip_duplicate_zone_event(zone_id=zone_id, event_type=event_type, details=details):
        return False
    # Только payload_json: колонка details (если есть) — GENERATED ALWAYS AS (payload_json) STORED
    await execute(
        """
        INSERT INTO zone_events (zone_id, type, payload_json, created_at)
        VALUES ($1, $2, $3, NOW())
        """,
        zone_id,
        event_type,
        details,
    )
    return True


async def notify_zone_event_ingested(
    *,
    zone_id: int,
    event_type: str,
    payload: Optional[Mapping[str, Any]] = None,
) -> None:
    notify_payload: Dict[str, Any] = {
        "zone_id": int(zone_id),
        "event_type": str(event_type or "").strip(),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    if isinstance(payload, Mapping):
        notify_payload.update(payload)
    await execute(
        "SELECT pg_notify($1, $2)",
        _ZONE_EVENT_NOTIFY_CHANNEL,
        json.dumps(notify_payload, default=str),
    )


async def _should_skip_duplicate_zone_event(
    *,
    zone_id: int,
    event_type: str,
    details: Optional[Mapping[str, Any]],
) -> bool:
    if await _should_skip_duplicate_ae_task_started(zone_id=zone_id, event_type=event_type, details=details):
        return True
    if await _should_skip_duplicate_irrigation_decision_snapshot_locked(
        zone_id=zone_id,
        event_type=event_type,
        details=details,
    ):
        return True
    return await _should_skip_duplicate_level_switch_changed(
        zone_id=zone_id,
        event_type=event_type,
        details=details,
    )


async def _should_skip_duplicate_ae_task_started(
    *,
    zone_id: int,
    event_type: str,
    details: Optional[Mapping[str, Any]],
) -> bool:
    if str(event_type or "").strip().upper() != "AE_TASK_STARTED":
        return False
    if not isinstance(details, Mapping):
        return False

    task_id = details.get("task_id")
    stage = str(details.get("stage") or "").strip()
    if task_id is None or not stage:
        return False

    try:
        task_id_value = int(task_id)
    except (TypeError, ValueError):
        return False

    rows = await fetch(
        """
        SELECT COALESCE(details, payload_json) AS payload
        FROM zone_events
        WHERE zone_id = $1
          AND type = 'AE_TASK_STARTED'
          AND COALESCE(details->>'task_id', payload_json->>'task_id') = $2
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        zone_id,
        str(task_id_value),
    )
    if not rows:
        return False

    payload = rows[0].get("payload")
    if not isinstance(payload, Mapping):
        return False

    previous_stage = str(payload.get("stage") or "").strip()
    return previous_stage == stage


async def _should_skip_duplicate_level_switch_changed(
    *,
    zone_id: int,
    event_type: str,
    details: Optional[Mapping[str, Any]],
) -> bool:
    if str(event_type or "").strip().upper() != "LEVEL_SWITCH_CHANGED":
        return False
    if not isinstance(details, Mapping):
        return False

    channel = str(_payload_field(details, "channel") or "").strip().lower()
    state = _coerce_optional_bool(_payload_field(details, "state"))
    initial = _coerce_optional_bool(_payload_field(details, "initial"))
    if not channel or state is None:
        return False

    rows = await fetch(
        """
        SELECT COALESCE(details, payload_json) AS payload
        FROM zone_events
        WHERE zone_id = $1
          AND type = 'LEVEL_SWITCH_CHANGED'
          AND LOWER(TRIM(COALESCE(details->>'channel', payload_json->>'channel', ''))) = $3
          AND created_at >= NOW() - ($2::int * INTERVAL '1 second')
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        zone_id,
        _LEVEL_SWITCH_CHANGED_DEDUP_WINDOW_SEC,
        channel,
    )
    if not rows:
        return False

    payload = rows[0].get("payload")
    if not isinstance(payload, Mapping):
        return False

    previous_channel = str(_payload_field(payload, "channel") or "").strip().lower()
    previous_state = _coerce_optional_bool(_payload_field(payload, "state"))
    previous_initial = _coerce_optional_bool(_payload_field(payload, "initial"))
    if previous_channel != channel or previous_state is None:
        return False
    return previous_state == state and previous_initial == initial


async def _should_skip_duplicate_irrigation_decision_snapshot_locked(
    *,
    zone_id: int,
    event_type: str,
    details: Optional[Mapping[str, Any]],
) -> bool:
    if str(event_type or "").strip().upper() != "IRRIGATION_DECISION_SNAPSHOT_LOCKED":
        return False
    if not isinstance(details, Mapping):
        return False

    task_id = details.get("task_id")
    if task_id is None:
        return False
    try:
        task_id_value = int(task_id)
    except (TypeError, ValueError):
        return False

    current_stage = str(details.get("current_stage") or details.get("stage") or "").strip()
    workflow_phase = str(details.get("workflow_phase") or "").strip()
    strategy = str(details.get("strategy") or "").strip().lower()
    bundle_revision = str(details.get("bundle_revision") or "").strip()
    config = details.get("config") if isinstance(details.get("config"), Mapping) else None

    rows = await fetch(
        """
        SELECT COALESCE(details, payload_json) AS payload
        FROM zone_events
        WHERE zone_id = $1
          AND type = 'IRRIGATION_DECISION_SNAPSHOT_LOCKED'
          AND COALESCE(details->>'task_id', payload_json->>'task_id') = $2
          AND created_at >= NOW() - ($3::int * INTERVAL '1 second')
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        zone_id,
        str(task_id_value),
        _IRRIGATION_DECISION_SNAPSHOT_LOCKED_DEDUP_WINDOW_SEC,
    )
    if not rows:
        return False

    payload = rows[0].get("payload")
    if not isinstance(payload, Mapping):
        return False

    previous_stage = str(payload.get("current_stage") or payload.get("stage") or "").strip()
    previous_workflow_phase = str(payload.get("workflow_phase") or "").strip()
    previous_strategy = str(payload.get("strategy") or "").strip().lower()
    previous_bundle_revision = str(payload.get("bundle_revision") or "").strip()
    previous_config = payload.get("config") if isinstance(payload.get("config"), Mapping) else None

    return (
        previous_stage == current_stage
        and previous_workflow_phase == workflow_phase
        and previous_strategy == strategy
        and previous_bundle_revision == bundle_revision
        and previous_config == config
    )


async def create_ai_log(zone_id: Optional[int], action: str, details: Optional[Dict[str, Any]] = None):
    """Create an AI log entry."""
    await execute(
        """
        INSERT INTO ai_logs (zone_id, action, details, created_at)
        VALUES ($1, $2, $3, NOW())
        """,
        zone_id, action, details
    )
