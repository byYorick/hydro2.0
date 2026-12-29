# API_SPEC_FRONTEND_BACKEND_FULL.md
# Полная детальная спецификация API между Frontend и Backend (2.0)
# **ОБНОВЛЕНО ПОСЛЕ AUTHORITY CUTOVER 2026-03-24**

Документ описывает REST и WebSocket-API, которые использует frontend (Web/Android)
для работы с системой 2.0.

**КЛЮЧЕВЫЕ ИЗМЕНЕНИЯ ПОСЛЕ РЕФАКТОРИНГА:**
- ✅ Новые эндпоинты для GrowCycle: `/api/grow-cycles/*`
- ✅ Удалены устаревшие эндпоинты: `/api/zones/*/attach-recipe`
- ✅ Для AE3/automation-engine закреплен единый wake-up endpoint: `POST /zones/{id}/start-cycle`
- ✅ Версионирование рецептов: `/api/recipe-revisions/*`
- ✅ Unified authority API: `/api/automation-configs/*`, `/api/automation-bundles/*`, `/api/automation-presets/*`
- ✅ Scheduler workspace operator API: `/api/zones/{id}/schedule-workspace`, `/api/zones/{id}/executions/{executionId}`

Задача документа:
- зафиксировать **контракты**;
- помочь ИИ-агентам не плодить несогласованные эндпоинты;
- обеспечить консистентную эволюцию API в рамках целевого Protocol 2.0.


Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.
Breaking-change: обратная совместимость со старыми форматами и алиасами не поддерживается.

---

## 0.1 Authority / AE3 Canonical Overrides (2026-03-24)

Эти правила имеют приоритет над более старыми фрагментами документа:
- внешний запуск автоматики: `POST /zones/{id}/start-cycle` и `POST /zones/{id}/start-irrigation`;
- HTTP transport `POST /scheduler/task` и `GET /scheduler/task/{task_id}` удалён из runtime;
- runtime automation-engine использует direct SQL read-model (без runtime HTTP вызовов в `/api/internal/effective-targets/*`);
- scheduler передает intent через БД (`zone_automation_intents`) и будит зону через `start-cycle` или `start-irrigation`;
- endpoint `POST /api/zones/{id}/automation/manual-resume` удален.
- web-admin/system settings/correction editors не получают authority-конфиги через Inertia props и используют только unified automation API.

---

## 1. Общие принципы API

- Базовый префикс REST-API: `/api`.
- REST-ответы обычно JSON; metrics возвращает Prometheus text, stream endpoints — SSE.
- Пользовательский API принимает Sanctum Bearer token или web-сессию; служебные endpoints имеют отдельные проверки токена/HMAC.
- Валидация на backend → фронт получает структурированные ошибки.
- Локализация сообщений об ошибках — через стандартные механизмы Laravel.

### 1.1. Требования аутентификации

**Публичные эндпоинты** (не требуют аутентификации):
- `POST /api/auth/login` — вход (throttle `10,1`)
- `GET /api/system/health` - проверка здоровья сервиса

**Service-token / служебные эндпоинты**:
- `GET /api/system/scheduler/metrics` — `verify.scheduler.metrics`: Bearer `AUTOMATION_LARAVEL_SCHEDULER_METRICS_TOKEN`, если он настроен; без настройки middleware пропускает запрос.
- `POST /api/python/ingest/telemetry`, `/api/python/commands/ack`, `/api/python/nodes/config-report-observed`, `/api/python/broadcast/telemetry`, `/api/python/alerts` — `PythonIngestController::ensureToken`: `PY_INGEST_TOKEN`, fallback `PY_API_TOKEN`; без настроенного или корректного токена — `401`.
- `POST /api/alerts/webhook` — `verify.alertmanager.webhook` плюс registration IP whitelist/throttle: Bearer, `X-Webhook-Secret`, Basic password или отдельный allowed-IP путь по конфигурации. Это не анонимный production endpoint.
- `GET /api/system/config/full` - полная конфигурация (middleware `verify.python.service`: Sanctum или service token)

**Защищенные эндпоинты** (требуют `auth:sanctum`):
- Все эндпоинты в разделах 3-7, 9-12 требуют аутентификации через Laravel Sanctum
- Раздел 2 (Auth): `POST /api/auth/logout` и `GET /api/auth/me` требуют аутентификации
- Раздел 8 (System): `GET /api/system/health` публичный; metrics использует `verify.scheduler.metrics`, config — `verify.python.service`.
- Токен передается в заголовке: `Authorization: Bearer <token>`
- Токен получается через `POST /api/auth/login`

**Роли и права доступа**:
- `viewer` - только чтение данных
- `operator` - чтение + управление зонами, подтверждение алертов
- `agronomist` - управление grow-cycle и ревизиями рецептов
- `engineer` - инженерные операции и сервисные логи
- `admin` - полный доступ, включая управление пользователями

Стандартный формат ответа:

```json
{
 "status": "ok",
 "data": { }
}
```

Формат ошибок:

```json
{
 "status": "error",
 "message": "Invalid request",
 "code": 400,
 "errors": {
 "field": ["Error description"]
 }
}
```

---

## 2. Auth API

**Аутентификация:** Смешанная - `login` публичный, остальные требуют `auth:sanctum`.

### 2.1. POST /api/auth/login

- **Аутентификация:** Не требуется (публичный эндпоинт)
- Вход: `{ "email": " ", "password": " " }`
- Выход (успех):

```json
{
 "status": "ok",
 "data": {
 "token": " ",
 "user": {
 "id": 1,
 "name": "Operator",
 "roles": ["admin"]
 }
 }
}
```

### 2.2. POST /api/auth/logout

- **Аутентификация:** Требуется `auth:sanctum`
- Выход: `{"status": "ok"}`

### 2.3. GET /api/auth/me

- **Аутентификация:** Требуется `auth:sanctum`
- Возвращает текущего пользователя и его права.

---

## 3. Grow Cycles API (НОВОЕ после рефакторинга)

**Аутентификация:** `GET /api/zones/{zone}/grow-cycle` требует `auth:sanctum`; mutating-endpoint-ы grow-cycle требуют роль `agronomist` (дополнительно к route-level middleware).

**Центр API для управления циклами выращивания.**

### 3.1. GET /api/zones/{zone}/grow-cycle

- **Описание:** Получить активный цикл зоны с effective targets
- **Аутентификация:** Требуется `auth:sanctum`
- **Ответ:**
```json
{
  "status": "ok",
  "data": {
    "id": 123,
    "zone_id": 5,
    "plant": {"id": 1, "name": "Tomato"},
    "recipe_revision": {
      "id": 456,
      "recipe": {"name": "Standard Tomato"},
      "version": 2
    },
    "current_phase": {
      "id": 789,
      "name": "VEG",
      "started_at": "2025-01-01T10:00:00Z",
      "progress": 0.3
    },
    "status": "RUNNING",
    "effective_targets": {
      "ph": {"target": 6.0, "min": 5.8, "max": 6.2},
      "ec": {"target": 1.5, "min": 1.3, "max": 1.7}
      // ... остальные цели
    }
  }
}
```

### 3.2. POST /api/zones/{zone}/grow-cycles

- **Описание:** Создать новый цикл выращивания
- **Тело запроса:**
```json
{
  "recipe_revision_id": 456,
  "plant_id": 1,
  "planting_at": "2025-01-01T08:00:00Z",
  "batch_label": "Batch 2025-001",
  "notes": "Test cycle"
}
```

Примечания по запуску:
- `start_immediately=true` создаёт цикл через canonical path `PLANNED -> start`, без отдельного wizard-launch endpoint;
- перед immediate-start backend выполняет fail-closed readiness;
- readiness должен совпадать с runtime gate и учитывает bind-ы, калибровки, PID, runtime-флаг dispatch и hard-blocking alerts automation-engine.

### 3.3. POST /api/grow-cycles/{id}/pause

- **Описание:** Приостановить цикл

### 3.4. POST /api/grow-cycles/{id}/resume

- **Описание:** Возобновить цикл

### 3.5. POST /api/grow-cycles/{id}/set-phase

- **Описание:** Ручной переход на фазу
- **Тело:** `{"phase_index": 1, "comment": "Early transition due to plant health"}`

### 3.6. POST /api/grow-cycles/{id}/advance-phase

- **Описание:** Перейти на следующую фазу

### 3.7. POST /api/grow-cycles/{id}/change-recipe-revision

- **Описание:** Сменить ревизию рецепта
- **Тело:** `{"recipe_revision_id": 789, "apply_at_next_phase": true}`

### 3.8. POST /api/grow-cycles/{id}/harvest

- **Описание:** Завершить цикл сбором урожая
- **Тело:** `{"actual_harvest_at": "2025-02-01T12:00:00Z", "yield_kg": 15.5}`

---

## 4. Recipe Revisions API (НОВОЕ)

**Аутентификация:** Требуется `auth:sanctum`, роль `agronomist`.

### 4.1. POST /api/recipes/{recipe}/revisions

- **Описание:** Создать новую ревизию из существующей
- **Тело:** `{"from_revision_id": 456, "description": "Optimized for summer conditions"}`

### 4.2. PATCH /api/recipe-revisions/{id}

- **Описание:** Редактировать DRAFT ревизию

### 4.3. POST /api/recipe-revisions/{id}/publish

- **Описание:** Опубликовать DRAFT ревизию

### 4.4. GET /api/recipe-revisions/{id}

- **Описание:** Получить ревизию с фазами

### 4.5. POST /api/recipe-revisions/{id}/phases

- **Описание:** Добавить фазу в ревизию рецепта

### 4.6. PATCH /api/recipe-revision-phases/{id}

- **Описание:** Обновить фазу ревизии рецепта

### 4.7. DELETE /api/recipe-revision-phases/{id}

- **Описание:** Удалить фазу ревизии рецепта

---

## 5. Internal API (для Python сервисов)

**Аутентификация:** Token-based (LARAVEL_API_TOKEN)

### 5.1. POST /api/internal/effective-targets/batch (DIAGNOSTICS / NON-RUNTIME)

- **Описание:** Batch получение effective targets для зон
- **Тело:** `{"zone_ids": [1, 2, 3]}`
- **Ответ:** Массив effective targets по зонам

#### Контракт workflow execution (обязательная структура `targets.*.execution`)

Этот endpoint может использоваться для диагностики, аналитики и integration tooling.
В runtime automation-engine не использует его как источник выполнения workflow.

Для каждого task типа допускаются ключи:

- `targets.irrigation`
- `targets.lighting`
- `targets.ventilation`
- `targets.solution_change`
- `targets.mist`
- `targets.diagnostics`

Каждый из этих объектов может содержать блок `execution`:

```json
{
  "execution": {
    "node_types": ["irrig"],
    "cmd": "run_pump",
    "cmd_true": "light_on",
    "cmd_false": "light_off",
    "state_key": "desired_state",
    "default_state": true,
    "params": {
      "state": true
    },
    "duration_sec": 120
  }
}
```

Правила:
- `node_types` (array<string>): типы нод для выполнения.
- `node_types` должны содержать только канонические значения `nodes.type`:
  `ph|ec|climate|irrig|light|relay|water_sensor|recirculation|unknown`.
- Алиасы вне канона (`irrigation`, `pump_node`, `climate_node`, `lighting_node` и т.п.) не допускаются.
- `cmd` (string): основная команда для task.
- `cmd_true`/`cmd_false` (string): команды для state-based task (например свет).
- `state_key` (string): имя поля в payload для выбора ветки `cmd_true/cmd_false`.
- `default_state` (bool): значение по умолчанию, если `state_key` не задан.
- `params` (object): дефолтные параметры команды.
- `duration_sec` (number): дефолтная длительность; нормализуется в `duration_ms` на стороне automation-engine.
- для `targets.diagnostics.execution` дополнительно допускаются startup-поля `2 бака`:
  - `workflow`: `startup|clean_fill_check|solution_fill_check|prepare_recirculation|prepare_recirculation_check|irrigation_recovery|irrigation_recovery_check`
  - `level_poll_interval_sec`
  - `clean_fill_timeout_sec`
  - `solution_fill_timeout_sec`
  - `prepare_recirculation_timeout_sec`
  - `irrigation_recovery.max_continue_attempts`
  - `irrigation_recovery.timeout_sec`
  - `target_ec_prepare_npk` (optional override для этапа prepare)
  - `nutrient_npk_ratio_pct` (optional override доли NPK, если не брать из `targets.nutrition.components.npk.ratio_pct`)

Правило расчёта prepare EC:
- `EC_prepare_npk = EC_target_total * nutrient_npk_ratio_pct / 100`
- если `target_ec_prepare_npk` передан явно, используется он;
- если доля NPK отсутствует, применяется безопасный fallback `nutrient_npk_ratio_pct=100` (поведение как у общего `EC target`).

Если `execution` отсутствует, используется встроенный mapping automation-engine.

#### Контракт scheduler-schedule (рекомендуемые поля в `targets`)

- `<task>.interval_sec` — интервальное расписание.
- `<task>.times` — массив времён `HH:MM`.
- `<task>_schedule` — альтернативный ключ расписания (строка, массив или объект с `times`).

Runtime-обновления из фронтового конфигуратора сохраняются в
authority-документ `zone.logic_profile` через API `/api/automation-configs/zone/{zone}/zone.logic_profile`
и затем нормализуются в `effective_targets.targets` по тем же правилам
(`interval_minutes -> interval_sec`, `duration_seconds -> duration_sec`, `subsystems.diagnostics -> targets.diagnostics.execution`).

Команда применения runtime-профиля:
- `POST /api/zones/{zone}/commands` с `cmd=GROWTH_CYCLE_CONFIG`
- `params.mode` = `adjust|start`
- `params.profile_mode` = `setup|working`
- `params.subsystems` в команде не передаётся (инжектится сервером из `zone.logic_profile`)
- `GROWTH_CYCLE_CONFIG` — control-plane команда уровня зоны: backend завершает её локально в `commands.status=DONE` и не публикует в `history-logger` / MQTT.

Команда ручного override (операторский режим, `2 бака`):
- endpoint: `POST /api/zones/{zone}/commands`
- `cmd`: `GROWTH_CYCLE_CONFIG`
- `params.mode`: `adjust`
- `params.manual_action`:
  - `fill_clean_tank`
  - `prepare_solution`
  - `recirculate_solution`
  - `resume_irrigation`
- backend обязан логировать `manual_action` в `zone_events`/`scheduler_logs`.

### 5.2. POST /api/internal/realtime/telemetry-batch

- **Описание:** Batched realtime ingest телеметрии для WebSocket
- **Тело:**
```json
{
  "updates": [
    {
      "zone_id": 1,
      "node_id": 10,
      "channel": "ph_sensor",
      "metric_type": "PH",
      "value": 6.2,
      "timestamp": 1700000000000
    }
  ]
}
```
- **Ограничения:** `REALTIME_BATCH_MAX_UPDATES`, `REALTIME_BATCH_MAX_BYTES`
- **Ответ:** `{"status":"ok","broadcasted":1,"updates":1}`

---

## 6. Greenhouses / Zones / Nodes (ОБНОВЛЕНО)

**Аутентификация:** Все эндпоинты требуют `auth:sanctum`.

### 3.1. GET /api/greenhouses

- **Аутентификация:** Требуется `auth:sanctum`
- Список теплиц с краткой информацией.

### 3.2. POST /api/greenhouses

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator` или `admin` или `agronomist` или `engineer`
- Создание теплицы.
- Если запрошенный `uid` уже занят, backend создаёт теплицу с автоматически суффиксированным `uid` (`gh-main` -> `gh-main-2`, `gh-main-3`, ...), чтобы setup wizard и формы создания не падали на повторном имени.
- Пустое значение `greenhouse_type_id` (`null`, `""`, `"null"`) нормализуется в `null` и не считается ошибкой валидации.
- После создания backend автоматически добавляет новую теплицу в `user_greenhouses` для текущих non-admin пользователей, чтобы strict ACL не ломал immediate follow-up API.

### 3.3. GET /api/greenhouses/{id}

- **Аутентификация:** Требуется `auth:sanctum`
- Детальная информация + связанные зоны.

### 3.3.1. PATCH /api/greenhouses/{id}

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator` или `admin` или `agronomist` или `engineer`
- Обновление теплицы.

### 3.3.2. DELETE /api/greenhouses/{id}

- **Аутентификация:** Требуется `auth:sanctum`, роль `admin`
- Удаление теплицы (если безопасно, нет связанных зон).

### 3.4. GET /api/zones

- **Аутентификация:** Требуется `auth:sanctum`
- Список зон (с фильтрами по теплице, статусу и т.п.).

### 3.5. GET /api/zones/{id}

- **Аутентификация:** Требуется `auth:sanctum`
- Полная карточка зоны:
 - конфигурация;
 - активный рецепт и фаза;
 - привязанные узлы и каналы;
 - последние значения ключевых метрик.

### 3.5.1. GET /api/zones/{id}/schedule-workspace

- **Аутентификация:** Требуется `auth:sanctum`
- **Описание:** Канонический operator endpoint для вкладки scheduler workspace. Объединяет `Plan + Execution` для выбранной зоны.
- **Параметры запроса:**
  - `horizon`: `24h | 7d` (default `24h`; любые другие значения нормализуются в `24h`)
- **Источник данных:**
  - `plan.*` строится из authority/runtime planner path (`automation_effective_bundles` -> `ScheduleItem`);
  - `execution.*` строится из canonical AE3 read-model (`ae_tasks`, `zone_automation_intents`, `zone_events`);
  - operator current-state summary на фронте дополняется `GET /api/zones/{id}/state`;
  - `scheduler_logs` в operator-contract не участвуют.
- **Ответ (`data`):**
  - `control`:
    - `automation_runtime`
    - `control_mode`
    - `allowed_manual_steps[]`
    - `bundle_revision`
    - `generated_at`
    - `timezone`
  - `capabilities`:
    - `executable_task_types[]`
    - `planned_task_types[]`
    - `ae3_irrigation_only_dispatch` (boolean): для `automation_runtime=ae3` — `true` (историческое имя флага; фактически список поддержанных типов смотреть в `executable_task_types[]`)
    - `non_executable_planned_task_types[]`: типы окон из плана, для которых при текущем runtime нет автоматического dispatch (например `climate`, если в плане есть климат, а AE3 compat-path поддерживает только `irrigation`, `lighting`, `diagnostics`)
    - `diagnostics_available`
  - `plan`:
    - `horizon`
    - `lanes[]`: `task_type`, `label`, `mode`, `enabled`, `available`, `executable`
    - `windows[]`: `plan_window_id`, `zone_id`, `task_type`, `schedule_task_type`, `label`, `schedule_key`, `trigger_at`, `origin`, `state`, `mode`
    - `summary`: `planned_total`, `suppressed_total`, `missed_total`
  - `execution`:
    - `active_run | null`
    - `recent_runs[]`
    - `counters.active`
    - `counters.completed_24h`
    - `counters.failed_24h`
    - `latest_failure | null`: `source`, `task_id`, `intent_id`, `task_type`, `status`, `error_code`, `error_message`, `at`
- **Инварианты:**
  - `plan_window_id = "{zone_id}:{schedule_key}:{trigger_at_iso}"`;
  - `windows[]` сортируются по `trigger_at ASC`;
  - `execution.active_run` и `recent_runs[]` читаются из `ae_tasks`, а не из task snapshots;
  - `execution.counters.failed_24h` и `latest_failure` учитывают terminal failures из `zone_automation_intents`, у которых не было `ae_task`;
  - в `ae3` текущий canonical executable lane v1 — `irrigation`; остальные lane могут присутствовать как `config-only`.

### 3.5.2. GET /api/zones/{id}/executions/{executionId}

- **Аутентификация:** Требуется `auth:sanctum`
- **Описание:** Канонический detail endpoint для одного execution run внутри scheduler workspace.
- **Параметры пути:**
  - `executionId`: только numeric `ae_tasks.id`
- **Ошибки:**
  - `422 VALIDATION_ERROR`, если `executionId` не numeric;
  - `404 NOT_FOUND`, если execution не найден в рамках зоны.
- **Ответ (`data`):**
  - summary-поля run:
    - `execution_id`, `task_id`, `zone_id`
    - `task_type`, `schedule_task_type`
    - `status`, `runtime_status`, `intent_status`, `intent_type`
    - `correlation_id`, `schedule_key`
    - `control_mode_snapshot`, `current_stage`, `workflow_phase`
    - `created_at`, `updated_at`, `scheduled_for`, `accepted_at`, `due_at`, `expires_at`, `completed_at`
    - `error_code`, `error_message`, `is_active`
  - `lifecycle[]`:
    - нормализованные transitions `accepted/running/completed/failed/cancelled`
    - источник `ae_tasks`
  - `timeline[]`:
    - события из `zone_events`, привязанные по `task_id` и/или `correlation_id`
    - поля `event_id`, `event_seq`, `event_type`, `type`, `at`, `task_id`, `correlation_id`, `task_type`, `stage`, `status`, `terminal_status`, `decision`, `reason_code`, `reason`, `error_code`, `node_uid`, `channel`, `cmd`, `command_submitted`, `command_effect_confirmed`, `details`, `source`
  - `timeline_preview[]`: первые 5 элементов `timeline[]`
  - `latest_event | null`: последний элемент `timeline[]`
- **Инварианты:**
  - `timeline[]` сортируется строго по `created_at ASC`, затем `id ASC`;
  - операторский detail view не читает `scheduler_logs`;
  - historical `st-*` и префикс `intent-*` у идентификаторов больше не поддерживаются.

### 3.5.2.1. GET /api/zones/{id}/scheduler-diagnostics

- **Аутентификация:** Требуется `auth:sanctum`, роль `admin` или `engineer`
- **Описание:** Отдельный инженерный diagnostics endpoint. Не является частью operator-contract и не используется для построения `plan`/`execution`.
- **Источник данных:**
  - dispatcher state: `laravel_scheduler_active_tasks`
  - historical diagnostics: `scheduler_logs`
- **Ответ (`data`):**
  - `zone_id`
  - `generated_at`
  - `sources.dispatcher_tasks`
  - `sources.scheduler_logs`
  - `summary`:
    - `tracked_tasks_total`
    - `active_tasks_total`
    - `overdue_tasks_total`
    - `stale_tasks_total`
    - `recent_logs_total`
    - `last_log_at`
  - `dispatcher_tasks[]`:
    - `task_id`, `task_type`, `schedule_key`, `correlation_id`, `status`
    - `accepted_at`, `due_at`, `expires_at`, `last_polled_at`, `terminal_at`, `updated_at`
    - `details`
  - `recent_logs[]`:
    - `log_id`, `task_name`, `status`, `created_at`, `details`
- **Инварианты:**
  - endpoint допускает чтение `scheduler_logs`, но этот источник не протекает в `schedule-workspace` и `executions/{executionId}`;
  - diagnostics UI должен быть изолирован от operator UX и доступен только `admin|engineer`.

### 3.5.3. GET /api/automation-configs/zone/{id}/zone.logic_profile

- **Аутентификация:** Требуется `auth:sanctum`
- **Описание:** Возвращает authority-документ `zone.logic_profile` для зоны.
- **Ответ (`data`):**
  - `namespace = "zone.logic_profile"`
  - `scope_type = "zone"`
  - `scope_id = {zone_id}`
  - `payload.active_mode: "setup"|"working"|null`
  - `payload.profiles.setup|payload.profiles.working`:
    - `mode`
    - `is_active`
    - `subsystems`
    - `updated_at`
  - `bindings` и UI-метаданные могут возвращаться отдельно в response envelope

### 3.5.4. PUT /api/automation-configs/zone/{id}/zone.logic_profile

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator` или `admin` или `agronomist` или `engineer`
- **Описание:** Полностью сохраняет authority-документ `zone.logic_profile`.
- **Тело:**
  - `payload.active_mode: "setup"|"working"|null`
  - `payload.profiles: object`
- **Валидация:** runtime-конфиг подсистем сохраняется только внутри `payload.profiles.*.subsystems`.

Актуальный frontend-contract для zone profile:

- общий greenhouse climate больше не хранится в zonal profile;
- в payload остаются `ph`, `ec`, `irrigation`, `lighting`, `diagnostics`, `solution_change`;
- допускается optional `zone_climate`:
  - `subsystems.zone_climate.enabled: bool`
  - `subsystems.zone_climate.execution: {}`

Распределение настроек для `2 бака` (сверено с `runtime_plan_builder.py`):

- `subsystems.diagnostics.execution.topology = "two_tank_drip_substrate_trays"` выбирает workflow.
- `subsystems.irrigation.decision.strategy = "task"|"smart_soil_v1"` задаёт стратегию полива.
- `subsystems.irrigation.execution.irrigation_ec_component = "none"|"calcium"|"npk"` выбирает один EC-компонент на поливе; Mg/Micro на этом этапе запрещены.
- Таймауты fill и retry, freshness, интервалы опроса и контроллеры читаются из resolved authority `zone.correction` (`base` с `phases.solution_fill|tank_recirc|irrigation` overrides). Сохранять их только в старом `diagnostics.execution.startup.*` недостаточно: это не текущий источник этих полей в builder.
- В fill разрешён только calcium (`pump_b`), без pH; рециркуляция выполняет `Ca → pH → Mg → pH → NPK → pH → Micro → pH`. Старые `prepare_allowed_components=["npk"]` и `irrigation_allowed_components=["calcium","magnesium","micro"]` не описывают действующий алгоритм.
- `subsystems.irrigation.recovery` остаётся deprecated compatibility block; post-irrigation chemistry recovery не включается его наличием.

Поля и границы correction authority — [CORRECTION_CYCLE_SPEC.md](../06_DOMAIN_ZONES_RECIPES/CORRECTION_CYCLE_SPEC.md) и [PID_CONFIG_REFERENCE.md](../06_DOMAIN_ZONES_RECIPES/PID_CONFIG_REFERENCE.md). Их production defaults задаёт `ZoneCorrectionConfigCatalog`, а исполняемые значения фиксируются в bundle revision активного grow cycle.

Ограничение:
- recipe-targets (`ph/ec/...`) не сохраняются в logic-profile.

Условная обязательность:
- при `subsystems.diagnostics.execution.topology = \"two_tank_drip_substrate_trays\"`
  обязательны оба блока: `subsystems.diagnostics` и `subsystems.irrigation`.

### 3.5.5. GET /api/automation-configs/greenhouse/{id}/greenhouse.logic_profile

- **Аутентификация:** Требуется `auth:sanctum`
- **Описание:** Возвращает authority-документ `greenhouse.logic_profile` и greenhouse climate bindings.
- **Доступ:** `admin` и `agronomist` могут читать документ в setup/provisioning flow без explicit `user_greenhouses`; `viewer|operator|engineer` читают только при direct greenhouse ACL или доступе хотя бы к одной зоне внутри этой теплицы.
- **Поддерживаемые subsystems:** только `climate`.

### 3.5.6. PUT /api/automation-configs/greenhouse/{id}/greenhouse.logic_profile

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator` или `admin` или `agronomist` или `engineer`
- **Описание:** Полностью сохраняет authority-документ `greenhouse.logic_profile`.
- **Доступ:** `admin` и `agronomist` могут сохранять документ в setup/provisioning flow без explicit `user_greenhouses`; `operator|engineer` требуют direct greenhouse ACL или доступ хотя бы к одной зоне внутри теплицы.
- **Runtime v1:** после compile `automation-engine` читает только
  `automation_effective_bundles(scope_type='greenhouse', scope_id={id})`; raw document не является hot-path source.
- **Минимальный `execution`:** `decision_interval_sec`, `emergency_decision_interval_sec`,
  `min_command_interval_sec`, `max_step_pct`, `position_deadband_pct`,
  `fallback_open_pct`, `weather_stale_max_open_pct`, `day_schedule`,
  `daylight_lux_threshold`, day/night base/min/max, wind/rain clamps,
  `sensor_freshness_sec`, `target_policy`, `greenhouse_targets`,
  `manual_override_max_sec`.

### 3.5.6.1. Greenhouse climate state/control API

- `GET /api/greenhouses/{id}/climate/state` возвращает snapshot из
  `greenhouse_automation_state`.
- `POST /api/greenhouses/{id}/climate/control-mode` принимает
  `{ "control_mode": "auto|semi|manual" }`.
- `POST /api/greenhouses/{id}/climate/manual-override` принимает
  `{ "left_position_pct": 0..100, "right_position_pct": 0..100, "ttl_sec": 60..86400,
  "return_mode": "auto|semi|manual", "reason"?: string }`.
- `DELETE /api/greenhouses/{id}/climate/manual-override` удаляет active overrides.
- Laravel не публикует MQTT-команды; physical command path остаётся
  `automation-engine -> history-logger -> MQTT`.

### 3.5.7. GET /api/zones/{id}/state

- **Аутентификация:** Требуется `auth:sanctum`
- **Описание:** Возвращает текущее состояние workflow автоматизации для UI-панели.
- **Поведение:** Laravel выступает proxy к `automation-engine /zones/{zone_id}/state`.
  При успешном live-ответе кэшируется **сырой** AE payload (TTL **300 с**, ключ `zone_automation_state:{zone_id}`).
  При временной недоступности upstream Laravel возвращает последний успешный snapshot из cache
  (если он есть) с `state_meta.is_stale=true`, чтобы UI не терял runtime-контекст.
- **Обогащение Laravel (`ZoneAutomationObservabilityService`):**
  - всегда добавляет `observability.scheduler` и при необходимости `observability.nodes`;
  - **live + AE `observability`:** сохраняет AE `runtime` и `hang_hints`, добавляет только scheduler/nodes hints,
    **не дублируя** Laravel runtime-пороги AE3;
  - **`state_meta.is_stale=true`:** пересобирает `observability.runtime` и `observability.nodes` из PostgreSQL
    (`ae_tasks`, `zone_workflow_state`, `nodes`, `zone_automation_intents`), сбрасывает AE-hints и пересчитывает
    Laravel runtime-hints; `stage_elapsed_sec` берётся из БД, а не из устаревшего `state_details.elapsed_sec`;
    суточные проекции (`dli_*`, `solution_refresh_due`, `moisture_vent_suppressed`) после этого дописываются из уже
    записанных строк и не заменяются пересчётом VPD;
  - `observability.runtime.source=laravel_db_fallback` выставляется только на DB-path.
- **Terminal failure UX:** если `state_details.failed=true`, но в зоне **нет** ACTIVE policy-managed alert
  (`AlertPolicyService::policyManagedCodes()`, напр. `biz_ae3_task_failed`), Laravel очищает
  `failed/error_code/human_error_message` — оператор уже ack-нул алерт. Для отображения terminal error в UI
  должен существовать соответствующий ACTIVE alert.
- **Ключевые поля ответа:**
  - `state`: `IDLE | TANK_FILLING | TANK_RECIRC | READY | IRRIGATING | IRRIG_RECIRC`
  - `state_label`: локализованная подпись текущего состояния
  - `state_details.started_at|elapsed_sec|progress_percent|failed|error_code|error_message|human_error_message`
  - `system_config.tanks_count|system_type|clean_tank_capacity_l|nutrient_tank_capacity_l`
  - `current_levels.clean_tank_level_percent|nutrient_tank_level_percent|buffer_tank_level_percent|ph|ec`
    Для AE3 `nutrient_tank_level_percent` является coarse-level индикатором
    `0 | 50 | 100`, собранным из канонической пары `solution_min/solution_max`.
  - `active_processes.pump_in|circulation_pump|ph_correction|ec_correction`
  - `active_processes.active_doses[]` — live dosing pumps during `corr_dose_ec|corr_dose_ph`
    (empty on wait/idle). Каждый элемент: `kind` (`ec|ph_up|ph_down`), `channel`
    (`pump_acid|pump_base|pump_a..d`), `component` (EC nutrient или `null`), `node_uid`,
    `amount_ml`, `duration_ms`. Для `multi_parallel` — несколько элементов одновременно.
  - `observability.correction.active_doses` — зеркало тех же доз для observability panel
    (Laravel enrich из AE `active_processes`, без отдельного SQL).
  - `irr_node_state.clean_level_max|clean_level_min|solution_level_max|solution_level_min`
  - `irr_node_state.valve_clean_fill|valve_clean_supply|valve_solution_fill|valve_solution_supply|valve_irrigation|pump_main`
  - `irr_node_state.updated_at`
  - `timeline[]` (недавние события task-execution)
  - `next_state`, `estimated_completion_sec`
  - `control_mode`, `control_mode_available[]`, `workflow_phase`, `current_stage`, `allowed_manual_steps[]`
  - `state_meta.source`: `live | cache`
  - `state_meta.is_stale`: `true` для cache fallback
  - `state_meta.served_at`: timestamp выдачи ответа Laravel
  - `irrigation_decision`: optional read-only снимок последней задачи `irrigation_start`,
    включая завершённый skip; `null`, если задач полива ещё не было:
    - `task_id` (numeric), `task_status`, `current_stage`, `created_at`, `evaluated_at` (UTC ISO8601);
    - `strategy`, `config`, `bundle_revision` — параметры, зафиксированные в задаче;
    - `outcome`, `reason_code`, `degraded`, `details` — результат и измерения;
    - `evaluated_at/details` берутся только из события той же зоны/задачи с
      совпадающими outcome и reason, не ранее создания задачи. Без совпадения
      остаются `null`; данные предыдущей задачи и live config не подставляются;
    - `run` означает разрешение, а не подтверждение подачи воды. Историческое
      решение не подтверждает текущее состояние оборудования; `state_meta` сохраняет смысл cache/live;
  - `observability.overall_health`: `idle | active | warning | critical`
  - `observability.runtime` (AE3 и/или Laravel DB):
    - `zone_id`, `task_id`, `task_status`, `task_is_active`
    - `current_stage`, `workflow_phase`, `topology`
    - `stage_entered_at`, `stage_elapsed_sec`, `stage_deadline_at`, `stage_deadline_remaining_sec`
    - `waiting_command`, `waiting_elapsed_sec` (для `waiting_command` — от `task.updated_at`, иначе от stage)
    - `task_updated_age_sec`, `correction_step`, `pending_manual_step`
    - `workflow_snapshot_updated_at`, `workflow_snapshot_age_sec`
    - `source`: `laravel_db_fallback` | отсутствует на live AE path
  - `observability.scheduler`:
    - `pending_count`, `active_count`
    - `latest_intent{id,status,intent_type,not_before,created_at,updated_at,age_sec}`
  - `observability.nodes`:
    - `nodes[]{uid,type,status,last_seen_age_sec,required,healthy}`
    - `offline_required[]`, `persistent_offline`
  - `observability.hang_hints[]`: `{code, severity, message, recommendation?, details?}`
  - `last_terminal_failure` (read-only, Laravel DB): последний terminal `ae_tasks.status=failed` для зоны; **не** очищается при ack policy-managed алерта (`clearAcknowledgedTerminalFailure`), в отличие от `state_details.failed`
- **Каталог `hang_hints` (источник генерации):**

| code | severity | Кто генерирует | Условие (кратко) |
|------|----------|----------------|------------------|
| `waiting_command_stuck` | warning/critical | AE3; Laravel (stale/DB) | `waiting_command` ≥ 120 с / ≥ 300 с |
| `stage_elapsed_long` | warning/critical | AE3 (per-stage); Laravel (stale/DB, flat) | AE3: пороги по stage; Laravel: check-stage ≥ 300 с / ≥ 1800 с |
| `stage_deadline_exceeded` | critical | AE3; Laravel (stale/DB) | `stage_deadline_remaining_sec < 0` |
| `task_dispatch_stuck` | warning/critical | AE3 only | `pending/claimed` ≥ 180 с / ≥ 600 с |
| `workflow_snapshot_stale` | warning/critical | AE3 only | active phase + `workflow_snapshot_age_sec` ≥ 120 с / ≥ 600 с |
| `correction_substep_stalled` | warning/critical | AE3 only | `corr_wait_*` + stage ≥ 180 с / ≥ 600 с |
| `level_clean_max_unlatched` | warning | AE3 only | `clean_fill_check` без clean_max ≥ 120 с |
| `level_solution_max_unlatched` | warning | AE3 only | `solution_fill_check` без solution_max ≥ 180 с |
| `level_solution_min_unlatched` | warning | AE3 only | `irrigation_recovery_check` без solution_min ≥ 120 с |
| `telemetry_unavailable` | warning | AE3 only | сбой чтения telemetry read-model |
| `nodes_offline` | warning/critical | AE3; Laravel | required `irrig/ph/ec` offline или stale-online ≥ 120 с |
| `no_active_task_during_workflow` | warning | AE3; Laravel DB fallback | active workflow phase без active `ae_task` |
| `scheduler_intent_pending` | warning/critical | Laravel only | pending intent age ≥ 300 с / ≥ 900 с |
| `scheduler_intent_claimed_stuck` | warning/critical | Laravel only | claimed age ≥ 180 с / ≥ 600 с |
| `scheduler_intent_running_stuck` | warning | Laravel only | running intent age ≥ 600 с |
| `scheduler_intent_task_drift` | warning | Laravel only | intent `claimed|running` + ae_task `pending` с тем же `idempotency_key` |
| `state_snapshot_stale` | warning | Frontend client | `state_meta.is_stale=true` (добавляется UI, если hint ещё нет) |
| `irrigation_sensor_blocked` | critical | AE3 | последняя `irrigation_start`: outcome `skip` и reason `smart_soil_target_missing` или `smart_soil_telemetry_missing_or_stale` |
| `solution_temp_blocked` | critical | AE3 | тот же skip с reason `solution_temp_out_of_band` или `solution_temp_unavailable` |
| `dli_sensor_unavailable` | warning | Laravel | проекция `day_balance.dli_status=sensor_unavailable`, без нового расчёта |
| `dli_gap` | warning | Laravel | проекция `day_balance.dli_status=gap` |
| `solution_refresh_due` | warning | Laravel | `SOLUTION_REFRESH_RECOMMENDED` моложе 24 часов и подмена после него не завершена |
| `moisture_vent_suppressed` | info | Laravel | флаг `greenhouse_automation_state.decision_factors`; VPD в PHP не считается |

Нет исходной строки — подсказку не выдумывать. Старые коды таблицы выше не меняются.

- **AE3 per-stage пороги `stage_elapsed_long` (warn / critical, сек):**
  `startup` 120/600; `clean_fill_check` 300/1800; `solution_fill_check` 600/3600;
  `prepare_recirculation_check` 600/3600; `irrigation_check` 300/1800;
  `irrigation_recovery_check` 600/3600; `await_ready` 300/1800; `decision_gate` 60/300.
- **Protocol-check:** JSON Schema `backend/services/common/schemas/zone_automation_observability.schema.json`,
  fixtures `fixtures/zone_automation_observability_*.json`, тесты `test_contracts.py::TestZoneAutomationObservabilityContracts`.

### 3.5.8. POST /api/zones/{id}/automation/manual-resume (REMOVED)

- Endpoint удален в canonical AE3 path.
- Для восстановления использовать:
  - `POST /api/zones/{id}/control-mode`
  - `POST /api/zones/{id}/manual-step`
  - `POST /api/zones/{id}/start-cycle` (Laravel public proxy) или `POST /zones/{id}/start-cycle` (internal AE wake-up).

### 3.5.9. POST /api/zones/{id}/start-irrigation

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator`, `admin`, `agronomist` или `engineer`
- **Описание:** Канонический запуск AE3 irrigation workflow.
- **Поведение:** Laravel вызывает `automation-engine /zones/{zone_id}/start-irrigation`.
- **Тело запроса:**
```json
{
  "mode": "normal",
  "requested_duration_sec": 120
}
```
- **Семантика:**
  - `mode=normal` проходит через decision-controller (`task|smart_soil_v1`);
  - active irrigation task фиксирует decision snapshot (`strategy/config/bundle_revision`) при создании canonical task под zone advisory lock; первый runtime pass только эмитит observability event, а последующие изменения `zone.logic_profile` применяются только к следующему irrigation task;
  - неизвестная irrigation strategy считается ошибкой конфигурации, завершает task fail-closed с `irrigation_decision_strategy_unknown` и поднимает `biz_irrigation_decision_fail`;
  - `mode=force` bypass-ит decision-controller, но не bypass-ит AE3 task/runtime path;
  - response возвращает canonical numeric `task_id` AE3.

### 3.5.10. GET /api/zones/{id}/control-mode

- **Аутентификация:** Требуется `auth:sanctum`
- **Описание:** Текущий режим управления автоматикой зоны и доступные ручные шаги.
- **Поведение:** Laravel выступает proxy к `automation-engine /zones/{zone_id}/control-mode`.
- **Ключевые поля ответа:**
  - `status: ok`
  - `data.control_mode`: `auto | semi | manual`
  - `data.available_modes[]`
  - `data.current_stage`
  - `data.workflow_phase`
  - `data.pending_manual_step`
  - `data.allowed_manual_steps[]`
- **Public manual-step names:** runtime возвращает только public/generic коды:
  `clean_fill_start`, `solution_fill_start`, `clean_fill_stop`, `solution_fill_stop`,
  `prepare_recirculation_stop`, `irrigation_stop`, `irrigation_recovery_stop`.

### 3.5.11. POST /api/zones/{id}/control-mode

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator`, `admin`, `agronomist` или `engineer`
- **Описание:** Переключение режима управления автоматикой зоны.
- **Поведение:** Laravel выступает proxy к `automation-engine /zones/{zone_id}/control-mode`.
- **Семантика AE3:** 
  - `semi` паузит `startup` перед входом в следующую fill-фазу, пока не придёт `manual-step` (`clean_fill_start` или `solution_fill_start`);
  - `manual` паузит `startup` и check-стадии two-tank workflow, пока не придёт соответствующий `manual-step`;
  - при переключении в `auto` active `pending_manual_step` сбрасывается fail-closed.
- **Тело запроса:**
```json
{
  "control_mode": "auto",
  "source": "frontend"
}
```

### 3.5.12. POST /api/zones/{id}/manual-step

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator`, `admin`, `agronomist` или `engineer`
- **Описание:** Запрос public manual-step для активной canonical AE3 task.
- **Поведение:** Laravel выступает proxy к `automation-engine /zones/{zone_id}/manual-step`.
- **Ограничение:** в `control_mode=auto` endpoint возвращает конфликт (`manual_step_forbidden_in_auto_mode`).
- **Ограничение:** при отсутствии active canonical task endpoint возвращает `409 manual_step_no_active_task`.
- **Ограничение:** список `allowed_manual_steps` stage-aware; шаг вне списка для текущей стадии
  возвращает `422 manual_step_not_allowed_for_stage`.
- **Public manual-step names:** runtime принимает только generic коды:
  `clean_fill_start`, `solution_fill_start`, `clean_fill_stop`, `solution_fill_stop`,
  `prepare_recirculation_stop`, `irrigation_stop`, `irrigation_recovery_stop`.
- **Контракт ответа:** успешный ответ обязан содержать canonical numeric `data.task_id`
  (в JSON остаётся строкой для совместимости), `data.pending_manual_step`,
  `data.current_stage` и `data.workflow_phase`.
- **Тело запроса:**
```json
{
  "manual_step": "clean_fill_start",
  "source": "frontend_manual_step"
}
```

### 3.5.13. POST /api/zones/{id}/start-cycle (Laravel public proxy)

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator`, `admin`, `agronomist` или `engineer`
- **Описание:** Публичный Laravel proxy wake-up зоны → AE `POST /zones/{id}/start-cycle`.
- **Поведение:** Laravel вызывает automation-engine start-cycle; ответ проксирует canonical `task_id` / status.
- См. также internal AE endpoint ниже (используется scheduler/service path).

### 3.5.14. POST /api/zones/{id}/start-solution-topup

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator`, `admin`, `agronomist` или `engineer`
- **Описание:** Запуск solution top-up workflow через Laravel → AE.
- **Поведение:** Laravel proxy к automation-engine start-solution-topup.

### 3.5.15. POST /api/zones/{id}/start-solution-change

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator`, `admin`, `agronomist` или `engineer`
- **Описание:** Запуск solution change workflow через Laravel → AE.
- **Поведение:** Laravel proxy к automation-engine start-solution-change.

### 3.5.16. POST /zones/{id}/start-cycle (internal AE wake-up)

- **Аутентификация:** internal service token (`SCHEDULER_API_TOKEN` / `PY_INGEST_TOKEN`)
- **Описание:** Каноничный wake-up endpoint automation-engine / AE3 для запуска цикла зоны.
- **Ограничение:** endpoint принимает только минимальный payload и не принимает device-level steps.
- **Ограничение (DB intent):** `zone_automation_intents.payload` работает в режиме wake-up only; `task_payload` и `schedule_payload` не допускаются.
- **Важно для scheduler:** при наличии в ответе `data.task_status` этот статус приоритетнее бинарного `accepted`.
- **Важно для scheduler (AE3):** для зон с `automation_runtime='ae3'` ответ обязан содержать canonical numeric
  `data.task_id`; отсутствие или нечисловой `task_id` трактуется Laravel dispatcher как failed/retryable submit.
- **Ограничение:** при активном intent зоны (другой `idempotency_key`) endpoint возвращает
  `409 start_cycle_zone_busy` с `active_intent_id`.
- **Ограничение:** при активном execution run зоны (`accepted|running` в canonical `ae_tasks`) endpoint возвращает
  `409 start_cycle_zone_busy` с `active_task_id` и `active_task_status`.
- **Recovery policy:** при блокирующей `workflow_phase` без активного execution run runtime делает auto-heal/reset
  в `idle`, если возраст фазы превышает `AE_START_CYCLE_ORPHAN_PHASE_AUTO_HEAL_SEC` (default 600 сек).
- **Тело запроса:**
```json
{
  "source": "laravel_scheduler",
  "idempotency_key": "sch:z12:irrigation:2026-02-21T10:00:00Z"
}
```
- **Ответ (accepted wake-up):**
```json
{
  "status": "ok",
  "data": {
    "zone_id": 12,
    "accepted": true,
    "runner_state": "active",
    "deduplicated": false,
    "task_id": "321",
    "idempotency_key": "sch:z12:irrigation:2026-02-21T10:00:00Z"
  }
}
```

- **Ответ (terminal intent):**
```json
{
  "status": "ok",
  "data": {
    "zone_id": 12,
    "accepted": false,
    "runner_state": "terminal",
    "deduplicated": true,
    "task_id": "321",
    "idempotency_key": "sch:z12:irrigation:2026-02-21T10:00:00Z",
    "task_status": "failed",
    "reason": "start_cycle_intent_terminal"
  }
}
```

- **Ответ (zone busy):**
```json
{
  "detail": {
    "error": "start_cycle_zone_busy",
    "zone_id": 12,
    "active_task_id": "st-running",
    "active_task_status": "running"
  }
}
```

### 3.6. POST /api/zones

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator` или `admin` или `agronomist` или `engineer`
- Создание зоны.
- После создания backend автоматически добавляет новую зону в `user_zones`, а её теплицу в `user_greenhouses` для текущих non-admin пользователей, чтобы zone-scoped API были доступны сразу после `201 Created`.

### 3.7. PATCH /api/zones/{id}

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator` или `admin` или `agronomist` или `engineer`
- Обновление параметров зоны (название, тип, лимиты и т.п.).
- Для текущего runtime допускается поле `automation_runtime: "ae3"`.
- Если зона busy, backend возвращает `409`:

```json
{
  "status": "error",
  "code": "runtime_switch_denied_zone_busy",
  "message": "Cannot switch automation runtime while zone is busy.",
  "details": {
    "zone_id": 12,
    "blocker": "active_task|active_lease|indeterminate_command_state"
  }
}
```

### 3.7.1. DELETE /api/zones/{id}

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator` или `admin` или `agronomist` или `engineer`
- Удаление зоны (если нет активных зависимостей).

### 3.8. GET /api/nodes

- **Аутентификация:** Требуется `auth:sanctum`
- Список узлов ESP32, их статус (online/offline), привязка к зонам.
- `channels[*]` возвращает только safe fields; полный `config` не отдается.
- Для actuator/dosing UX backend добавляет `channels[*].binding_role`, `channels[*].pump_component` и active `channels[*].pump_calibration` из canonical `pump_calibrations`, чтобы setup/grow-cycle wizard не теряли сохранённую калибровку после reload.
- `channels[*].pump_calibration` — это read-only projection; source of truth остаётся `pump_calibrations`, а не `node_channels.config`.

### 3.9. GET /api/nodes/{id}

- **Аутентификация:** Требуется `auth:sanctum`
- Детальная информация об узле:
 - NodeConfig;
 - список каналов;
 - последняя телеметрия.

### 3.9.1. POST /api/nodes

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator` или `admin` или `agronomist` или `engineer`
- Создание/регистрация узла оператором через UI/API.
- **Не путать** с device self-registration `POST /api/nodes/register` (см. §13).

### 3.9.2. PATCH /api/nodes/{id}

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator` или `admin` или `agronomist` или `engineer`
- Обновление метаданных узла (name, zone_id).

### 3.9.3. DELETE /api/nodes/{id}

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator` или `admin` или `agronomist` или `engineer`
- Удаление узла.

### 3.9.4. GET /api/nodes/{id}/config

- **Аутентификация:** Требуется `auth:sanctum`
- Получение сохраненного NodeConfig (read-only), полученного от ноды через `config_report`.

Ответ:
```json
{
 "status": "ok",
 "data": {
   "node_uid": "nd-001",
   "zone_id": 1,
   "channels": [...],
   "settings": {...}
 }
}
```

### 3.9.5. POST /api/nodes/{id}/config/publish

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator` или `admin` или `agronomist` или `engineer`
- Публикация конфигурации узла через MQTT **отключена**.
- Узлы отправляют конфиг самостоятельно (config_report), сервер хранит и использует его.

Ответ:
```json
{
 "status": "error",
 "message": "Config publishing from server is disabled. Nodes send config_report on connect."
}
```

### 3.9.6. POST /api/nodes/{id}/swap

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator` или `admin` или `agronomist` или `engineer`
- Замена узла новым узлом с миграцией данных.

Тело запроса:
```json
{
 "new_hardware_id": "ESP32-ABC123",
 "migrate_telemetry": true,
 "migrate_channels": true
}
```

Ответ:
```json
{
 "status": "ok",
 "data": {
   "old_node_id": 1,
   "new_node_id": 2,
   "migrated_telemetry_count": 1000,
   "migrated_channels_count": 4
 }
}
```

### 3.9.7. POST /api/setup-wizard/validate-devices

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator`, `admin`, `agronomist`, `engineer`
- Серверная валидация zonal bindings внутри шага `4. Автоматика зоны` в мастере настройки.
- Проверяет:
 - обязательные роли (`irrigation`, `ph_correction`, `ec_correction`, `accumulation`) заполнены;
 - обязательные роли назначены на разные ноды;
 - ноды доступны пользователю и не привязаны к другой зоне;
 - выбранные ноды соответствуют ожидаемой роли по `type`/`channels`.
 - optional zonal climate роли:
   - `co2_sensor`
   - `co2_actuator`
   - `root_vent_actuator`
 - optional light role:
   - `light`

Тело запроса:
```json
{
  "zone_id": 12,
  "assignments": {
    "irrigation": 101,
    "ph_correction": 102,
    "ec_correction": 104,
    "accumulation": 103,
    "climate": null,
    "light": null
  },
  "selected_node_ids": [101, 102, 104, 103]
}
```

Ответ:
```json
{
  "status": "ok",
  "data": {
    "validated": true,
    "zone_id": 12,
    "required_roles": {
      "irrigation": 101,
      "ph_correction": 102,
      "ec_correction": 104,
      "accumulation": 103
    }
  }
}
```

### 3.9.8. POST /api/setup-wizard/apply-device-bindings

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator`, `admin`, `agronomist`, `engineer`
- Применение zonal bindings внутри шага `4. Автоматика зоны`:
 - повторная серверная валидация назначения ролей;
 - привязка ролей инфраструктуры зоны к каналам выбранных нод;
 - для обязательных ролей создаются/обновляются bind-ы:
   `pump_main`, `drain`, `pump_acid`, `pump_base`,
   `pump_a`, `pump_b`, `pump_c`, `pump_d`;
- для опциональных ролей, при наличии, создаются bind-ы `vent`, `heater`, `light`.
- для zonal climate v1 используются zone-owned bindings:
  - `co2_sensor`
  - `co2_actuator`
  - `root_vent_actuator`

Тело запроса:
```json
{
  "zone_id": 12,
  "assignments": {
    "irrigation": 101,
    "ph_correction": 102,
    "ec_correction": 104,
    "accumulation": 103,
    "climate": 105,
    "light": 106
  },
  "selected_node_ids": [101, 102, 104, 103, 105, 106]
}
```

Ответ:
```json
{
  "status": "ok",
  "data": {
    "validated": true,
    "zone_id": 12,
    "required_roles": {
      "irrigation": 101,
      "ph_correction": 102,
      "ec_correction": 104,
      "accumulation": 103
    },
    "applied_bindings": [
      {
        "assignment_role": "irrigation",
        "binding_role": "pump_main",
        "node_id": 101,
        "node_uid": "nd-test-irrig-1",
        "channel_id": 2001
      }
    ]
  }
}
```

### 3.9.9. POST /api/setup-wizard/validate-greenhouse-climate-devices

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator`, `admin`, `agronomist`, `engineer`
- Серверная валидация inline-блока greenhouse climate из шага `1. Теплица`.
- **Доступ:** `admin|agronomist` могут вызывать endpoint без explicit greenhouse ACL; `operator|engineer` требуют direct greenhouse ACL или доступ хотя бы к одной зоне внутри теплицы.
- Тело:
  - `greenhouse_id: number`
  - `enabled: bool`
  - `climate_sensors: number[]`
  - `weather_station_sensors?: number[]`
  - `vent_actuators: number[]`
  - `fan_actuators: number[]`
- Правила:
  - при `enabled=true` нужен минимум один `climate_sensor`;
  - при `enabled=true` нужен минимум один actuator из `vent_actuator|fan_actuator`;
  - `weather_station_sensor` опционален.

### 3.9.10. POST /api/setup-wizard/apply-greenhouse-climate-bindings

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator`, `admin`, `agronomist`, `engineer`
- Применяет greenhouse-owned bindings через `infrastructure_instances.owner_type='greenhouse'`.
- **Доступ:** `admin|agronomist` могут вызывать endpoint без explicit greenhouse ACL; `operator|engineer` требуют direct greenhouse ACL или доступ хотя бы к одной зоне внутри теплицы.
- Канонические роли binding-level:
  - `climate_sensor`
  - `weather_station_sensor`
  - `vent_actuator`
  - `fan_actuator`

---

## 4. Recipes API

**Аутентификация:** Все эндпоинты требуют `auth:sanctum`.

### 4.1. GET /api/recipes

- **Аутентификация:** Требуется `auth:sanctum`
- Список рецептов (фильтры по типу культур, активности).

### 4.2. POST /api/recipes

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator` или `admin` или `agronomist` или `engineer`
- Создание рецепта и базового набора фаз.

### 4.3. GET /api/recipes/{id}

- **Аутентификация:** Требуется `auth:sanctum`
- Детальное описание рецепта + фазы.

### 4.4. PATCH /api/recipes/{id}

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator` или `admin` или `agronomist` или `engineer`
- Обновление рецепта (описание, культура и т.п.).

### 4.4.1. DELETE /api/recipes/{id}

- **Аутентификация:** Требуется `auth:sanctum`, роль `admin`
- Удаление рецепта.

### 4.5. POST /api/recipes/{recipe}/revisions

- **Аутентификация:** Требуется `auth:sanctum`, роль `agronomist`
- Создание новой DRAFT-ревизии рецепта.

### 4.6. PATCH /api/recipe-revisions/{id}

- **Аутентификация:** Требуется `auth:sanctum`, роль `agronomist`
- Обновление DRAFT-ревизии.

### 4.6.1. POST /api/recipe-revisions/{id}/publish

- **Аутентификация:** Требуется `auth:sanctum`, роль `agronomist`
- Публикация DRAFT-ревизии.

### 4.6.2. GET /api/recipe-revisions/{id}

- **Аутентификация:** Требуется `auth:sanctum`
- Получение ревизии рецепта с фазами.

### 4.6.3. POST /api/recipe-revisions/{id}/phases

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator` или `admin` или `agronomist` или `engineer`
- Добавление фазы ревизии рецепта.

### 4.6.4. PATCH /api/recipe-revision-phases/{id}

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator` или `admin` или `agronomist` или `engineer`
- Обновление фазы ревизии.

### 4.6.5. DELETE /api/recipe-revision-phases/{id}

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator` или `admin` или `agronomist` или `engineer`
- Удаление фазы ревизии.

Канонический phase contract для create/update:

- запись идёт в flat поля `recipe_revision_phases`;
- для `pH` и `EC` клиент обязан передавать явные `ph_target/ph_min/ph_max` и `ec_target/ec_min/ec_max`;
- `target` должен лежать внутри своего окна `min..max`, implicit midpoint больше не вычисляется на backend;
- `extensions.day_night` хранит advanced day/night настройки;
- `extensions.subsystems.irrigation.targets.system_type` хранит канонический irrigation system type;
- `targets` в read-shape используется только как compatibility/view helper.

`extensions.day_target/night_target` не записывается.

### 4.6.6. POST /api/plants/with-recipe

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator` или `admin` или `agronomist` или `engineer`
- Атомарное создание plant + recipe + draft revision + phases + publish в одной транзакции.

### 4.7. POST /api/zones/{zone}/grow-cycles

- **Аутентификация:** Требуется `auth:sanctum`, роль `agronomist`
- Создание нового grow cycle для зоны.

### 4.8. POST /api/grow-cycles/{growCycle}/set-phase

- **Аутентификация:** Требуется `auth:sanctum`, роль `agronomist`
- Ручной переход фазы grow cycle.

### 4.9. POST /api/grow-cycles/{growCycle}/pause

- **Аутентификация:** Требуется `auth:sanctum`, роль `agronomist`
- Приостановка grow cycle.

### 4.10. POST /api/grow-cycles/{growCycle}/resume

- **Аутентификация:** Требуется `auth:sanctum`, роль `agronomist`
- Возобновление grow cycle.

### 4.11. GET /api/zones/{id}/cycles

- **Аутентификация:** Требуется `auth:sanctum`
- Получение информации о циклах зоны (PH_CONTROL, EC_CONTROL, IRRIGATION, LIGHTING, CLIMATE).

Ответ:
```json
{
 "status": "ok",
 "data": {
   "PH_CONTROL": {
     "type": "PH_CONTROL",
     "strategy": "periodic",
     "interval": 300,
     "last_run": "2025-11-17T10:00:00Z",
     "next_run": "2025-11-17T10:05:00Z"
   },
   "EC_CONTROL": {
     "type": "EC_CONTROL",
     "strategy": "periodic",
     "interval": 300,
     "last_run": null,
     "next_run": null
   },
   "IRRIGATION": {
     "type": "IRRIGATION",
     "strategy": "periodic",
     "interval": 3600,
     "last_run": "2025-11-17T09:00:00Z",
     "next_run": "2025-11-17T10:00:00Z"
   },
   "LIGHTING": {
     "type": "LIGHTING",
     "strategy": "periodic",
     "interval": 43200,
     "last_run": null,
     "next_run": null
   },
   "CLIMATE": {
     "type": "CLIMATE",
     "strategy": "periodic",
     "interval": 300,
     "last_run": "2025-11-17T09:55:00Z",
     "next_run": "2025-11-17T10:00:00Z"
   }
 }
}
```

---

## 5. Telemetry & History API

**Аутентификация:** Все эндпоинты требуют `auth:sanctum`.

### 5.1. GET /api/zones/{id}/telemetry/last

- **Аутентификация:** Требуется `auth:sanctum`
- Последние значения ключевых метрик по зоне.

### 5.2. GET /api/zones/{id}/telemetry/history

- **Аутентификация:** Требуется `auth:sanctum`
- Параметры:
  - `metric` — например, `PH`, `EC`, `TEMPERATURE`;
  - `from`, `to` — временной диапазон.
- Ответ — массив точек для графика.

### 5.3. GET /api/nodes/{id}/telemetry/last

- **Аутентификация:** Требуется `auth:sanctum`
- Последняя телеметрия по канальным метрикам узла.

---

## 6. Commands API

**Аутентификация:** Все эндпоинты требуют `auth:sanctum`, роль `operator`, `admin`, `agronomist` или `engineer`.

### 6.1. POST /api/zones/{id}/commands

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator`, `admin`, `agronomist` или `engineer`
- **Валидация:** Используется `StoreZoneCommandRequest` для валидации входных данных
- **Авторизация:** Проверка прав через `ZonePolicy::sendCommand`
- **HMAC подпись:** Команды автоматически подписываются HMAC с timestamp перед отправкой в Python-сервис
- Отправка команд на зону (через Python-сервис).
- Контракт strict: поле `cmd` обязательно, поле `type` отклоняется (`400`).
- Для зон с `automation_runtime='ae3'` команда `FORCE_IRRIGATION` сохраняет внешний контракт,
  но внутри Laravel должна маршрутизироваться в `POST /api/zones/{id}/start-irrigation`
  c `mode=force`; direct device-command publish для этого кейса запрещён.
- Примеры команд:
 - `FORCE_IRRIGATION` - принудительный полив (требует `params.duration_sec`);
 - `FORCE_DRAIN` - принудительный дренаж;
 - `FORCE_PH_CONTROL` - принудительный контроль pH;
 - `FORCE_EC_CONTROL` - принудительный контроль EC;
 - `FORCE_LIGHTING` - принудительное управление освещением;
 - `FORCE_CLIMATE` - принудительное управление климатом;
 - `FORCE_LIGHT_ON/OFF` - включение/выключение света (устаревшая, используйте `FORCE_LIGHTING`);
 - `ZONE_PAUSE/RESUME` - устаревшие команды управления зоной (предпочтителен lifecycle через grow-cycle endpoints).

Тело запроса:

```json
{
 "cmd": "FORCE_IRRIGATION",
 "params": {
 "duration_sec": 30
 }
}
```

Ответ:

```json
{
 "status": "ok",
 "data": {
 "command_id": "cmd- "
 }
}
```

### 6.1.1. GET /api/zones/{id}/commands

- **Аутентификация:** `auth:sanctum`, доступ к зоне через `ZonePolicy::view`
- **Назначение:** пагинированная история команд зоны с локализованными ошибками
- **Query:**
  - `per_page` (1–100, default 20)
  - `status` — фильтр по статусу (`DONE`, `ERROR`, `TIMEOUT`, …)
  - `active_only=1` — только не-terminal команды

Ответ:

```json
{
  "status": "ok",
  "data": [
    {
      "cmd_id": "cmd-history-1",
      "zone_id": 1,
      "node_id": 12,
      "channel": "pump_main",
      "cmd": "run_pump",
      "status": "ERROR",
      "error_code": "pump_busy",
      "error_message": "Pump is already running",
      "human_error_message": "Насос занят",
      "sent_at": "2026-06-23T10:00:00+00:00",
      "failed_at": "2026-06-23T10:00:05+00:00"
    }
  ],
  "meta": {
    "current_page": 1,
    "last_page": 1,
    "per_page": 20,
    "total": 1
  }
}
```

**Примечание:** live-статусы команд — WS `hydro.commands.{zoneId}`; журнал `command_status` в ленте событий — WS `EventCreated` на `hydro.zones.{zoneId}`.

### 6.2. POST /api/nodes/{id}/commands

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator`, `admin`, `agronomist` или `engineer`
- **Валидация:** Используется `StoreNodeCommandRequest` для валидации входных данных
- **Авторизация:** Проверка прав через `DeviceNodePolicy::sendCommand`
- **HMAC подпись:** Команды автоматически подписываются HMAC с timestamp перед отправкой в Python-сервис
- Низкоуровневые команды для конкретного узла (диагностика, калибровка).
- Frontend device-test mapping для production `storage_irrigation_node`:
  - `pump_main` и `valve_*` (`type=ACTUATOR`) публикуются как `set_relay`;
  - сервисный `storage_state` публикуется как `state`;
  - `level_*` switch test публикуется как `state` на канале `storage_state`;
  - manual pump test должен передавать `params.duration_ms=3000`; нода допускает такой dry-run без flow-path interlock и завершает его через `ACK -> DONE`;
  - manual valve test должен передавать `params.duration_ms=3000` и ждать `ACK -> DONE`, где `DONE` приходит после auto-close нодой;
  - `run_pump` на `pump_main` поддерживается (timed irrigation); на `valve_*` не использовать — вернётся `ERROR`/`unknown_command` или `unsupported`. Ручной device-test UI для IRR по-прежнему шлёт `set_relay`.

### 6.3. Zone correction / calibration API

- `GET /api/automation-configs/zone/{zone}/zone.correction`
  - возвращает authority-документ с `payload.base_config`, `payload.phase_overrides`, `payload.resolved_config`
  - `payload.resolved_config.meta.version` обязан отражать фактическую ревизию authority-документа
  - `payload.resolved_config.pump_calibration` обязателен для runtime correction path по задействованным dosing channels; отсутствие обязательной калибровки блокирует readiness/start fail-closed
  - `meta` включает defaults/catalog из authority metadata
- `PUT /api/automation-configs/zone/{zone}/zone.correction`
  - принимает полный authority payload
- `GET /api/zones/{zone}/pump-calibrations`
  - список дозирующих каналов с активной ручной калибровкой
  - включает zone-bound и `pending_zone_id` каналы, если у них уже есть active calibration даже без `channel_bindings`
- `PUT /api/zones/{zone}/pump-calibrations/{channelId}`
  - body: `{ "ml_per_sec": number, "k_ms_per_ml_l"?: number }`
  - validation min/max берётся из `system.pump_calibration_policy`
- `GET /api/zones/{zone}/sensor-calibrations/status`
  - агрегированный статус sensor channels зоны:
    `calibration_status = ok|warning|critical|never`
  - использует thresholds из `system.sensor_calibration_policy`
- `POST /api/zones/{zone}/sensor-calibrations`
  - body: `{ "node_channel_id": integer, "sensor_type": "ph"|"ec" }`
  - создаёт calibration session со статусом `started`
- `POST /api/zones/{zone}/sensor-calibrations/{id}/point`
  - body: `{ "stage": 1|2, "reference_value": number }`
  - публикует node command через history-logger `POST /commands`
  - publish blocked for offline node with `422`
  - success-path: `started -> point_1_pending -> point_1_done -> point_2_pending -> completed`
  - stage 2 `DONE` from `POST /api/python/commands/ack` only marks `meta.awaiting_config_report=true`; final `completed` is emitted after node `config_report` with persisted `NodeConfig.calibration`
  - fail-path: любой terminal status кроме `DONE` переводит session в `failed`
- `POST /api/zones/{zone}/sensor-calibrations/{id}/cancel`
  - переводит не-terminal session в `cancelled`
- `POST /api/zones/{zone}/calibrate-pump`
  - `duration_sec` uses `system.pump_calibration_policy`
  - `node_channel_id` is accepted when zone ownership resolves via `nodes.zone_id`, `nodes.pending_zone_id` or zone-level `channel_bindings`
  - orchestration is backend-owned: Laravel writes `zone_events`, persists canonical `pump_calibrations` and updates denormalized `node_channels.config.pump_calibration`
  - history-logger participates only as transport for physical `run_pump` publish via `POST /zones/{zone}/commands`
  - one-shot `run + actual_ml + save` is rejected; physical run and save-step are separate requests
  - first-step run response returns `202 Accepted`, `data.run_token` and `data.status=awaiting_actual_ml`
  - second-step save with `skip_run=true` requires `run_token`, unless caller explicitly sets `manual_override=true`
  - second-step save after a physical run is allowed only when the correlated command reached terminal `DONE`
  - successful save-step returns `200 OK` and does not expose synthetic `job_id`
  - `node_channels.config.pump_calibration` is updated through merge patch, not full overwrite
  - internal route `history-logger POST /zones/{zone_id}/calibrate-pump` is removed and returns `404 Not Found`; Laravel owns calibration orchestration

---

## 7. Alerts & Events API

**Аутентификация:** Все эндпоинты требуют `auth:sanctum`.

### 7.1. GET /api/alerts

- **Аутентификация:** Требуется `auth:sanctum`
- Список активных/исторических алертов.

### 7.2. GET /api/alerts/{id}

- **Аутентификация:** Требуется `auth:sanctum`
- Детальная информация об алерте.

### 7.3. PATCH /api/alerts/{id}/ack

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator`, `admin`, `agronomist` или `engineer`
- Подтверждение алерта оператором.

### 7.4. GET /api/alerts/stream

- **Аутентификация:** Требуется `auth:sanctum`
- Server-Sent Events поток алертов для realtime обновлений.

---

## 8. System API

### 8.1. GET /api/system/config/full

- **Аутентификация:** `verify.python.service` (Sanctum или service token)
- Полная конфигурация теплиц/зон/узлов/каналов для Python/AI.

### 8.2. GET /api/system/health

- **Аутентификация:** Публичный эндпоинт
- Проверка здоровья сервиса.

### 8.3. GET /api/system/scheduler/metrics

- **Аутентификация:** `verify.scheduler.metrics`; при заданном `AUTOMATION_LARAVEL_SCHEDULER_METRICS_TOKEN` требуется соответствующий Bearer token, иначе endpoint доступен без него.
- **Формат ответа:** `text/plain; version=0.0.4`
- **Назначение:** Prometheus scrape endpoint для Laravel scheduler.
- **Источник данных:** персистентные aggregate tables; `scheduler_logs` остаются diagnostics-only и не участвуют в реконструкции `counter`/`histogram`.
- **Экспортируемые метрики:**
  - `laravel_scheduler_dispatches_total{zone_id,task_type,result}`
  - `laravel_scheduler_cycle_duration_seconds{dispatch_mode}` (histogram)
  - `laravel_scheduler_active_tasks_count`

### 8.4. System authority namespaces

Канонический system-settings API:

- `GET /api/automation-configs/system/0/system.runtime`
- `PUT /api/automation-configs/system/0/system.runtime`
- `DELETE /api/automation-configs/system/0/system.runtime`
- `GET /api/automation-configs/system/0/system.automation_defaults`
- `PUT /api/automation-configs/system/0/system.automation_defaults`
- `DELETE /api/automation-configs/system/0/system.automation_defaults`
- `GET /api/automation-configs/system/0/system.command_templates`
- `PUT /api/automation-configs/system/0/system.command_templates`
- `DELETE /api/automation-configs/system/0/system.command_templates`
- `GET /api/automation-configs/system/0/system.process_calibration_defaults`
- `PUT /api/automation-configs/system/0/system.process_calibration_defaults`
- `DELETE /api/automation-configs/system/0/system.process_calibration_defaults`
- `GET /api/automation-configs/system/0/system.pump_calibration_policy`
- `PUT /api/automation-configs/system/0/system.pump_calibration_policy`
- `DELETE /api/automation-configs/system/0/system.pump_calibration_policy`
- `GET /api/automation-configs/system/0/system.sensor_calibration_policy`
- `PUT /api/automation-configs/system/0/system.sensor_calibration_policy`
- `DELETE /api/automation-configs/system/0/system.sensor_calibration_policy`

### 8.5. Reset system authority documents

- **Аутентификация:** требуется `auth:sanctum`; изменение `system.*` ограничено ролями, которым разрешён system authority write path.
- `DELETE /api/automation-configs/system/0/{namespace}` сбрасывает документ к catalog defaults или env/config-derived snapshot для `system.runtime`.

### 8.6. Inertia props для web-страниц

- `GET /settings` и `GET /system/settings` не публикуют authority config payload через Inertia props.
- web-страницы получают authority данные только через unified automation API.
- `Settings/Index` и `SystemSettings` читают `system.*` документы через `/api/automation-configs/system/0/{namespace}` и используют `DELETE` для reset path.
- Допустимые Inertia props в этих страницах: auth/user, page shell metadata, non-authority UI state.

---

## 9. Presets API

**Аутентификация:** Все эндпоинты требуют `auth:sanctum`.

### 9.1. GET /api/presets

- Список пресетов (шаблонов конфигураций).

### 9.2. POST /api/presets

- Создание нового пресета.

### 9.3. GET /api/presets/{id}

- Детальная информация о пресете.

### 9.4. PATCH /api/presets/{id}

- Обновление пресета.

### 9.5. DELETE /api/presets/{id}

- Удаление пресета.

---

## 10. Reports & Analytics API

**Аутентификация:** Все эндпоинты требуют `auth:sanctum`.

### 10.1. GET /api/recipes/{id}/analytics

- Аналитика по рецепту (статистика, эффективность, урожайность).

### 10.2. GET /api/zones/{id}/harvests

- История урожаев по зоне.

### 10.3. POST /api/harvests

- Регистрация нового урожая.

Тело запроса:
```json
{
  "zone_id": 1,
  "crop": "Tomato",
  "weight_kg": 15.5,
  "harvested_at": "2025-01-15T10:00:00Z",
  "notes": "First harvest of the season"
}
```

### 10.4. POST /api/recipes/comparison

- Сравнение нескольких рецептов по метрикам.

---

## 11. AI API

**Аутентификация:** Все эндпоинты требуют `auth:sanctum`.

### 11.1. POST /api/ai/predict

- Прогнозирование параметров для зоны.

Тело запроса:
```json
{
  "zone_id": 1,
  "metric_type": "PH",
  "horizon_minutes": 60
}
```

Ответ:
```json
{
  "status": "ok",
  "data": {
    "predicted_value": 6.2,
    "confidence": 0.85,
    "predicted_at": "2025-01-15T11:00:00Z",
    "horizon_minutes": 60
  }
}
```

### 11.2. POST /api/ai/explain_zone

- Объяснение текущего состояния зоны (AI анализ).

### 11.3. POST /api/ai/recommend

- Получение рекомендаций AI по оптимизации зоны.

### 11.4. POST /api/ai/diagnostics

- Запуск диагностики системы (анализ телеметрии, событий, выявление проблем).

---

## 12. Simulations API (Digital Twin)

**Аутентификация:** Все эндпоинты требуют `auth:sanctum`.

### 12.1. POST /api/simulations/zone/{zone}

- **Аутентификация:** Требуется `auth:sanctum`, роль `operator` или `admin` или `agronomist` или `engineer`
- Запуск симуляции Digital Twin для зоны.
  - `full_simulation` (bool, optional) — выполнить полный цикл с созданием сущностей и отчетом.

Тело запроса:
```json
{
  "scenario": "optimize_ph",
  "duration_hours": 24,
  "parameters": {
    "target_ph": 6.5
  },
  "full_simulation": false
}
```

### 12.2. GET /api/simulations/{job_id}

- **Аутентификация:** Требуется `auth:sanctum`
- Получение статуса симуляции (job), прогресса и отчета.

Ответ:
```json
{
  "status": "ok",
  "data": {
    "status": "processing",
    "simulation_id": 55,
    "report": {
      "id": 12,
      "simulation_id": 55,
      "zone_id": 12,
      "status": "completed",
      "started_at": "2026-01-26T09:10:00Z",
      "finished_at": "2026-01-26T09:11:00Z",
      "summary_json": { "simulation_zone_id": 99 },
      "phases_json": [],
      "metrics_json": { "phases_count": 3 },
      "errors_json": null
    }
  }
}
```

### 12.3. GET /api/simulations/{simulation}/events

- **Аутентификация:** Требуется `auth:sanctum`
- Возвращает события процесса симуляции (этапы, статусы, ошибки).

Параметры запроса (query):
```
limit (1..200, default 100)
order (asc|desc, default asc)
service (string)
stage (string)
status (string)
level (info|warning|error)
after_id (int)
since (ISO8601 date/time)
```

Ответ:
```json
{
  "status": "ok",
  "data": [
    {
      "id": 101,
      "simulation_id": 55,
      "zone_id": 12,
      "service": "digital-twin",
      "stage": "live_start",
      "status": "completed",
      "level": "info",
      "message": "Live-симуляция запущена",
      "payload": { "node_sim_session_id": "sim-12-1700000000" },
      "occurred_at": "2026-01-26T09:10:00Z",
      "created_at": "2026-01-26T09:10:00Z"
    }
  ],
  "meta": {
    "limit": 100,
    "order": "asc",
    "last_id": 101
  }
}
```

### 12.4. GET /api/simulations/{simulation}/events/stream

- **Аутентификация:** Требуется `auth:sanctum`
- SSE-стрим новых событий симуляции.

Параметры запроса (query):
```
last_id (int)
service (string)
stage (string)
status (string)
level (info|warning|error)
```

События приходят с именем `simulation_event`.

---

## 13. WebSocket / Realtime

Для realtime-обновлений используется **Laravel Reverb** (встроенный WebSocket сервер).

**Подключение:**
- WebSocket endpoint: `ws://localhost:6001` (или `wss://` для HTTPS)
- Используется библиотека `laravel-echo` и `pusher-js` на клиенте
- Аутентификация через тот же токен, что и REST API

**Основные каналы:**

- `hydro.zones.{id}` — обновления по зоне (`ZoneUpdated`, `NodeConfigUpdated`, `TelemetryBatchUpdated`);
- `hydro.alerts` — новые алерты (событие `AlertCreated`);
- `hydro.devices` — обновления устройств без зоны (fallback для `NodeConfigUpdated`), канал используется только ролями `admin` и `agronomist`.

**Формат событий:**
```json
{
  "event_type": "zone_state_updated",
  "event_id": "uuid-123",
  "occurred_at": "2025-01-15T12:00:00Z",
  "payload": {
    "zone_id": 1,
    "metrics": { "ph": 6.2, "ec": 1.8 }
  }
}
```

Подробнее см. `REALTIME_UPDATES_ARCH.md`.

---

## 13. Node Registration API

**Аутентификация:** Токен-базированная (service token), не требует `auth:sanctum`.

### 13.1. POST /api/nodes/register

- **Аутентификация:** **без** `auth:sanctum`; middleware `throttle:node_register` + `ip.whitelist`
- **Отличие от** `POST /api/nodes`: этот путь — device/self-registration ESP32; операторский CRUD — через sanctum `POST /api/nodes`
- **Rate Limiting:** `throttle:node_register` (см. AppServiceProvider / RateLimiter)
- **IP Whitelist:** `services.node_registration.allowed_ips` (поддержка CIDR)
- **Валидация:** `RegisterNodeRequest`
- Регистрация нового узла ESP32 в системе.

**Безопасность:**
- Rate limiting `throttle:node_register`
- IP whitelist (`ip.whitelist`)
- Защита от дублирования через уникальные ограничения в БД

Тело запроса (node_hello):
```json
{
  "message_type": "node_hello",
  "hardware_id": "ESP32-ABC123",
  "node_type": "ph",
  "fw_version": "2.0.1",
  "hardware_revision": "v1.0",
  "capabilities": {...},
  "provisioning_meta": {...}
}
```

Тело запроса (обычная регистрация):
```json
{
  "node_uid": "nd-001",
  "firmware_version": "2.0.1",
  "hardware_revision": "v1.0",
  "hardware_id": "ESP32-ABC123",
  "name": "pH Sensor Node",
  "type": "ph"
}
```

Ответ:
```json
{
  "status": "ok",
  "data": {
    "id": 1,
    "uid": "nd-001",
    "name": "pH Sensor Node",
    "type": "ph",
    "status": "offline",
    "lifecycle_state": "REGISTERED_BACKEND"
  }
}
```

---

## 14. Правила для ИИ-агентов

1. Все новые эндпоинты должны описываться здесь и в `REST_API_REFERENCE.md`.
2. Нельзя менять сигнатуру существующих эндпоинтов без явного указания версии (например, `/api/v2/`).
3. Все действия, влияющие на железо, должны проходить через Python-сервис (не ходить напрямую в MQTT из backend).
4. При добавлении нового эндпоинта обязательно указать требования аутентификации.
5. Публичные эндпоинты должны быть явно помечены как таковые.
6. Все мутирующие операции должны использовать FormRequest для валидации и Policy для авторизации.
7. Критичные операции (публикация конфигов, регистрация узлов) должны использовать блокировки и дедупликацию.

Этот документ задаёт **единый контракт** между UI и backend и служит опорой для дальнейшего развития системы.

Агрегаты диспетчера для UI: `GET /api/system/scheduler/observability` (session/Sanctum, read-only, global).
Поля и семантика наблюдений: [REST_API_REFERENCE](REST_API_REFERENCE.md#состояние-диспетчера-для-пользовательского-интерфейса).
Мониторинговый scrape-token не передаётся в браузер.

### GET и POST /api/zones/{id}/estop

`active` включает ожидание снятия. В ответ добавлены `unconfirmed_nodes` (UID),
`target_state` (unknown, empty, configured, changed) и `physical_active`.
`action=release` с причиной и `stop_event_id` текущего подтверждённого стопа инициирует сверку и возвращает `release_requested`.
После `release_status=confirmed` и местной проверки повторить release с причиной
и `confirm_release_id`, равным текущему `event_id`. Повтор без версии не завершает
сброс. При конфликте версии, активном входе, незавершённых командах, изменении
адресатов или занятой автоматике возвращается HTTP 409. Порядок переходов описан
в [контракте E-STOP](AE3_IRR_FAILSAFE_AND_ESTOP_CONTRACT.md).

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.
