# REST_API_REFERENCE.md
# Полный референс REST API для системы 2.0

Документ служит **справочником** по основным REST-эндпоинтам Laravel-backend,
которые используются фронтендом, Android и Python-сервисом (частично).

Он дополняет `API_SPEC_FRONTEND_BACKEND_FULL.md`, но сфокусирован именно на списке URL и их назначении.

Актуализация authority / AE3 (2026-03-24):
- канонический запуск workflow через internal AE endpoints `POST /zones/{id}/start-cycle`
  и `POST /zones/{id}/start-irrigation`;
- `POST /scheduler/task` и `GET /scheduler/task/{task_id}` удалены;
- runtime path automation-engine использует direct SQL read-model.

Актуализация AE3 irrigation runtime (2026-03-30):
- добавлен public operator endpoint `POST /api/zones/{id}/start-irrigation`;
- добавлен internal AE endpoint `POST /zones/{id}/start-irrigation`;
- `FORCE_IRRIGATION` сохраняет внешний контракт, но внутри маршрутизируется в AE3
  `start-irrigation`, а не в direct device command path;
- canonical `ae_tasks` расширены typed irrigation runtime columns; активная фаза полива — `irrigating`
  (`irrig_recirc` — legacy compat, не канон AE3).

Актуализация scheduler workspace (2026-03-27):
- public operator-contract `scheduler-tasks` удалён;
- вкладка зоны использует `GET /api/zones/{id}/schedule-workspace` и `GET /api/zones/{id}/executions/{executionId}`;
- `scheduler_logs` остаются diagnostics-only и не участвуют в operator UI / runtime decisions.


Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.
Breaking-change: обратная совместимость со старыми форматами и алиасами не поддерживается.

---

## 1. Auth

| Метод | Путь | Auth | Описание |
|-------|---------------------|------|-----------------------------------|
| POST | /api/auth/login | public | Вход, выдача токена |
| POST | /api/auth/logout | auth:sanctum | Выход, отзыв токена |
| GET | /api/auth/me | auth:sanctum | Инфо о текущем пользователе |

---

## 2. Greenhouses

| Метод | Путь | Auth | Описание |
|-------|-------------------------|------|-------------------------------|
| GET | /api/greenhouses | auth:sanctum | Список теплиц |
| POST | /api/greenhouses | auth:sanctum (operator/admin/agronomist/engineer) | Создать теплицу; duplicate `uid` auto-suffix, empty `greenhouse_type_id` -> `null`, new greenhouse auto-assigned in `user_greenhouses` |
| GET | /api/greenhouses/{id} | auth:sanctum | Детали теплицы |
| GET | /api/greenhouses/{greenhouse}/climate/state | auth:sanctum | Состояние greenhouse climate automation (snapshot для UI) |
| PATCH | /api/greenhouses/{id} | auth:sanctum (operator/admin/agronomist/engineer) | Обновить теплицу |
| DELETE| /api/greenhouses/{id} | auth:sanctum (operator/admin/agronomist/engineer) | Удалить (если безопасно) |

Доп. climate control (роль `operator|admin|agronomist|engineer` на `POST`/`DELETE`):

| Метод | Путь | Auth | Описание |
|-------|-------------------------|------|-------------------------------|
| POST | /api/greenhouses/{greenhouse}/climate/control-mode | auth:sanctum (operator/admin/agronomist/engineer) | `control_mode`: `auto` / `semi` / `manual` |
| POST | /api/greenhouses/{greenhouse}/climate/manual-override | auth:sanctum (operator/admin/agronomist/engineer) | Временный override позиций + TTL |
| DELETE | /api/greenhouses/{greenhouse}/climate/manual-override | auth:sanctum (operator/admin/agronomist/engineer) | Снять активный override |

`GET /api/greenhouses/{greenhouse}/climate/state` возвращает read-model
`greenhouse_automation_state`, включая `current/recommended/last_sent` позиции,
`decision_reason`, `decision_factors`, stale-флаги, `active_manual_override_id`,
`next_scheduled_tick_at`, `last_task_id`, `last_error_code`, `last_error_message`.

`POST /api/greenhouses/{greenhouse}/climate/manual-override` принимает:

```json
{
  "left_position_pct": 40,
  "right_position_pct": 40,
  "ttl_sec": 1800,
  "return_mode": "auto",
  "reason": "operator_request"
}
```

Команды actuator-ам после override публикует только `automation-engine` через
`history-logger POST /commands`; Laravel API не публикует MQTT напрямую.

---

## 3. Zones

| Метод | Путь | Auth | Описание |
|-------|-----------------------|------|------------------------------------------------|
| GET | /api/zones | auth:sanctum | Список зон (фильтры по теплице, статусу) |
| POST | /api/zones | auth:sanctum (operator/admin/agronomist/engineer) | Создать зону; new zone auto-assigned in `user_zones`, parent greenhouse backfilled in `user_greenhouses` |
| GET | /api/zones/{id} | auth:sanctum | Детали зоны + активный рецепт |
| PATCH | /api/zones/{id} | auth:sanctum (operator/admin/agronomist/engineer) | Обновить параметры зоны, включая `automation_runtime=ae3` |
| DELETE| /api/zones/{id} | auth:sanctum (operator/admin/agronomist/engineer) | Удалить зону (если нет активных зависимостей) |

Доп. действия:

| Метод | Путь | Auth | Описание |
|-------|-----------------------------------|------|------------------------------------|
| POST | /api/zones/{id}/calibrate-pump | auth:sanctum (operator/admin/agronomist/engineer) | Калибровка дозирующей помпы (ml/sec) |
| POST | /api/zones/{id}/grow-cycles | auth:sanctum (agronomist) | Создать новый grow cycle для зоны |
| GET | /api/zones/{id}/health | auth:sanctum | Состояние зоны + launch readiness для мастеров запуска |
| POST | /api/grow-cycles/{id}/pause | auth:sanctum (agronomist) | Пауза grow cycle |
| POST | /api/grow-cycles/{id}/resume | auth:sanctum (agronomist) | Возобновление grow cycle |
| POST | /api/grow-cycles/{id}/set-phase | auth:sanctum (agronomist) | Ручной переход фазы grow cycle |
| POST | /api/grow-cycles/{id}/advance-phase | auth:sanctum (agronomist) | Переход на следующую фазу grow cycle |
| POST | /api/zones/{id}/commands | auth:sanctum (operator/admin/agronomist/engineer) | Отправить команду зоне. Ручные актуаторные команды отклоняются при E-STOP любого узла зоны (`409 estop_active`), превышении разовой или суммарной дозы (`422 dose_limit_exceeded` / `dose_window_limit_exceeded`), интервале между дозами (`409 dose_interval_active`), низком `level_solution_min` (`409 solution_level_interlock`), offline целевого `node_uid` (`409 node_offline`) и rate limit (`429 manual_command_rate_limited`). Отказ пишется в `system_logs` и `zone_events` `MANUAL_COMMAND_REJECTED` |
| POST | /api/zones/{id}/start-irrigation | auth:sanctum (operator/admin/agronomist/engineer) | Канонический запуск AE3 irrigation workflow (`mode=normal|force`) |
| POST | /api/zones/{id}/start-cycle | auth:sanctum (operator/admin/agronomist/engineer) | Публичный wake-up / start-cycle зоны (Laravel → AE `POST /zones/{id}/start-cycle`) |
| POST | /api/zones/{id}/start-solution-topup | auth:sanctum (operator/admin/agronomist/engineer) | Запуск solution top-up workflow |
| POST | /api/zones/{id}/start-solution-change | auth:sanctum (operator/admin/agronomist/engineer) | Запуск solution change workflow |
| GET | /api/zones/{id}/state | auth:sanctum | Текущее состояние workflow автоматики зоны (`state`, `active_processes`, `current_levels`, `timeline`, `irr_node_state`, `observability`, `state_meta`) |
| GET | /api/zones/{id}/control-mode | auth:sanctum | Текущий режим управления автоматикой (`auto|semi|manual`) и доступные ручные шаги |
| POST | /api/zones/{id}/control-mode | auth:sanctum (operator/admin/agronomist/engineer) | Переключить режим управления автоматикой (`auto|semi|manual`) |
| POST | /api/zones/{id}/manual-step | auth:sanctum (operator/admin/agronomist/engineer) | Запустить ручной этап 2-бакового workflow (`manual`: из active/idle, `semi`: только active workflow-фаза) |
| GET | /api/zones/{id}/schedule-workspace | auth:sanctum | Scheduler workspace зоны: `control + capabilities + plan + execution`, query `horizon=24h|7d` |
| GET | /api/zones/{id}/manual-schedules | auth:sanctum (agronomist/admin) | Список ручных расписаний зоны |
| POST | /api/zones/{id}/manual-schedules | auth:sanctum (agronomist/admin) | Создать ручное расписание |
| PUT | /api/zones/{id}/manual-schedules/{manualSchedule} | auth:sanctum (agronomist/admin) | Обновить ручное расписание |
| DELETE | /api/zones/{id}/manual-schedules/{manualSchedule} | auth:sanctum (agronomist/admin) | Удалить ручное расписание |
| GET | /api/zones/{id}/config-mode | auth:sanctum | Текущий `config_mode` (`locked|live`) + TTL |
| PATCH | /api/zones/{id}/config-mode | auth:sanctum (operator+) | Переключить config mode |
| PATCH | /api/zones/{id}/config-mode/extend | auth:sanctum (operator+) | Продлить live TTL |
| GET | /api/zones/{id}/effective-targets | auth:sanctum | Effective targets зоны (UI/diagnostics; AE3 runtime читает SQL bundle) |
| POST | /api/internal/effective-targets/batch | verify.python.service (Sanctum или service token) | Batch effective targets для диагностики; AE3 runtime читает SQL bundle |
| GET | /api/zones/{id}/snapshot | auth:sanctum | Снимок зоны для UI/diagnostics. `data.tank_levels.solution_percent` / `clean_percent` / `buffer_percent` — уровень бака в процентах или `null`, если датчика нет. `data.estop.active` — защёлка E-STOP зоны |
| GET | /api/zones/{id}/estop | auth:sanctum | Текущая защёлка E-STOP зоны (`data.estop.active/source/since/node_uid/event_id`); дополнительные `stop_status` и `release_status`: `not_requested/pending/confirmed/failed`. `active` — блокировка команд, подтверждение физического отключения — только `stop_status=confirmed` |
| POST | /api/zones/{id}/estop | auth:sanctum (operator/admin/agronomist/engineer), Policy `engageEstop` / `releaseEstop` | `{"action":"engage"|"release","reason":string?}`. `release` требует `reason` ≥ 3 символов. Каждый вызов пишет audit в `system_logs` (кто, когда, зона, action, result). Engage фиксирует операторскую защёлку до отправки `enter_safe_mode` всем актуаторным узлам зоны через HL, включая offline. HTTP 200 ещё не означает OFF: нужны terminal DONE всех узлов. Release отклоняется с `409 ae3_zone_lease_held` при активной задаче/lease AE3, затем отправляет `exit_safe_mode`; автоматического восстановления выходов нет. Повторная команда позволяет повторить неудачную доставку |
| GET | /api/zones/{id}/executions/{executionId} | auth:sanctum | Детали одного execution run по canonical `ae_tasks.id` |
| GET | /api/zones/{id}/scheduler-diagnostics | auth:sanctum (admin/engineer) | Инженерный diagnostics path: dispatcher state + historical `scheduler_logs`, вне operator flow |
| GET | /api/zones/{id}/telemetry/last | auth:sanctum | Последняя телеметрия |
| GET | /api/zones/{id}/telemetry/history | auth:sanctum | История телеметрии по метрикам |

Контракт `PATCH /api/zones/{id}`:
- допускает `automation_runtime: "ae3"`
- при busy zone возвращает `409` с `code=runtime_switch_denied_zone_busy`
- busy zone определяется через active `ae_tasks`, active `ae_zone_leases` или indeterminate `ae_commands` state

Контракт `POST /api/zones/{id}/calibrate-pump`:
- не блокируется по `zones.status`;
- требует, чтобы `node_channel_id` принадлежал выбранной зоне по одному из допустимых ownership-path:
  `nodes.zone_id`, `nodes.pending_zone_id` или zone-scoped `channel_bindings`;
- orchestration выполняется в Laravel/backend automation layer: backend сам создаёт `zone_events`
  (`PUMP_CALIBRATION_STARTED` / `PUMP_CALIBRATION_RUN_SKIPPED` / `PUMP_CALIBRATION_FINISHED`),
  пишет canonical запись в `pump_calibrations` и обновляет зеркало в `node_channels.config`
  `node_channels.config.pump_calibration`;
- `history-logger` в этом flow является только transport-посредником для физического шага
  `run_pump` через `POST /zones/{zone}/commands` и не владеет tracking/persistence калибровки;
- one-shot запрос `skip_run=false` вместе с `actual_ml` запрещён: physical run и save-step разделены;
- `duration_sec` валидируется по `system.pump_calibration_policy`, а не по hardcoded controller-bound;
- первый шаг (`skip_run=false`, без `actual_ml`) возвращает `202 Accepted`, `data.run_token` и `data.status=awaiting_actual_ml` для двухшагового UX `run -> measure -> save`;
- второй шаг (`skip_run=true`, с `actual_ml`) требует `run_token`, если это сохранение после физического прогона; для явного manual persist без correlated run используется `manual_override=true`;
- save-step после физического прогона допускается только если связанная `commands.cmd_id` достигла terminal `DONE`;
- успешный save-step возвращает `200 OK` и больше не использует synthetic `job_id`/sync job wrapper;
- mirror в `node_channels.config.pump_calibration` обновляется merge-патчем и не должен затирать соседние config-ключи канала.

Контракт `GET /api/zones/{id}/health`:
- содержит агрегированный `readiness` для запуска цикла;
- readiness fail-closed учитывает не только bind-ы/калибровки/PID, но и `automation_engine.grow_cycle_start_dispatch_enabled`;
- readiness включает `blocking_alerts` для hard-block кодов automation-engine (`biz_zone_correction_config_missing`, `biz_zone_dosing_calibration_missing`).
- readiness payload обязан различать `checked=false` и `ready=false`:
  отсутствие ошибок при `checked=false` не считается launch-success;
- `canLaunch` на фронтенде допустим только при `readiness.checked=true` и `readiness.ready=true`.

Контракт `GET /api/zones/{id}/state`:
- `active_processes.ph_correction` и `active_processes.ec_correction` для `automation_runtime='ae3'` отражают активный correction sub-machine (`corr_dose_*` / `corr_wait_*`), а не только top-level stage.
- поле `solution_tank_guard` (если присутствует) отражает последний non-blocking startup guard по solution tank: `checked`, `reset`, `reason`, `sensor_label`, `sample_ts`.
- `current_levels.nutrient_tank_level_percent` для AE3 строится по канонической level-semantics:
  `100` при активном `solution_max`, `50` при активном `solution_min` без `solution_max`, `0` если `solution_min` не активен;
- если `zone_workflow_state` ссылается на уже terminal `ae_task` или отстаёт от `ae_tasks.updated_at`, endpoint обязан считать такой workflow snapshot stale и возвращать состояние по последней terminal task, а не показывать ложную active phase.
- для irrigation workflow endpoint обязан честно отражать `IRRIGATING` (и legacy `IRRIG_RECIRC` только как compat),
  а также last decision metadata (`strategy`, `config`, `bundle_revision`, `reason_code`, `degraded`) при наличии canonical `ae_task`.
- `state_meta.source` (`live|cache`) и `state_meta.is_stale` обязательны; при cache fallback UI должен считать snapshot устаревшим.
- блок `observability` обогащается Laravel (`ZoneAutomationObservabilityService`): полная схема, hint-коды и merge-правила live/stale — `API_SPEC_FRONTEND_BACKEND_FULL.md` §3.5.7.
- при `state_details.failed=true` terminal error скрывается, если нет ACTIVE policy-managed alert в зоне (post-ack UX); humanization через `ErrorCodeCatalogService` выполняется до этой фильтрации.
- `last_terminal_failure` — read-only снимок последнего `ae_tasks.status=failed` из БД Laravel; **не** очищается post-ack (в отличие от `state_details.failed`); поля: `task_id`, `failed_at`, `error_code`, `error_message`, `human_error_message`.
- `day_balance` — read-only сумма commanded-полива за местные сутки теплицы; GET ничего не пишет. Поля: `local_date`, `window_start` (местная полночь в UTC), `window_end` (сейчас), `timezone_fallback` (true только если пояса нет, окно тогда UTC), `irrigation_commands`, `commanded_sec` (`SUM(commands.duration_ms) / 1000`; строка без `duration_ms` входит в число команд, но не в секунды), `commanded_ml`, `commanded_ml_status` (`ok` | `calibration_missing`). В сумму входят только `commands.status=DONE` этой зоны внутри окна, связанные `ae_commands.external_id = commands.id` с `ae_tasks.task_type=irrigation_start`, у которых `planner_step` равен `irrigation_start` или начинается с него. `clean_fill*`, `solution_fill*`, `prepare_recirculation*`, `solution_topup*` не входят. Нет активной `pump_calibrations.ml_per_sec` хотя бы у одной такой команды — `commanded_ml=null` и `calibration_missing`, частичная сумма не отдаётся. `dli_mol` и `dli_status` (`not_configured` | `sensor_unavailable` | `gap` | `capped` | `within_target`) считаются тем же чтением: `sum(ppfd * dt_sec) / 1_000_000` по каналу света зоны с единицей конфига `ppfd` или `umol_m2_s` за местные сутки; дыра больше 600 с даёт `gap` и `dli_mol=null`. Люкс не конвертируется. GET по-прежнему ничего не пишет.

Контракт `POST /api/zones/{id}/start-irrigation`:
- body: `{ "mode": "normal" | "force", "requested_duration_sec"?: number }`;
- `mode=normal` запускает irrigation workflow через decision-controller;
- active irrigation task фиксирует decision snapshot (`strategy/config/bundle_revision`) при создании canonical task под zone advisory lock; первый runtime pass только эмитит observability event, а последующие изменения `zone.logic_profile` применяются только к следующему irrigation task;
- `mode=force` bypass-ит decision-controller, но не bypass-ит AE3 runtime path;
- response возвращает canonical `task_id` AE3 и может использоваться фронтендом для polling через execution/task status path;
- endpoint не публикует device-команды напрямую.

Контракт `GET /api/zones/{id}/schedule-workspace`:
- используется только operator UI вкладки scheduler;
- `plan.windows[]` строятся planner-ом из runtime authority path, а не из history snapshots;
- `execution.active_run` / `recent_runs[]` строятся из `ae_tasks` и могут дополняться `zone_events`;
- `execution.active_run` / `recent_runs[]` для irrigation могут содержать locked decision snapshot (`decision_strategy`, `decision_config`, `decision_bundle_revision`) текущего task;
- `execution.counters.failed_24h` и `execution.latest_failure` учитывают failed/cancelled `zone_automation_intents`, если для них не было `ae_task`;
- `horizon` принимает только `24h` и `7d`, остальные значения приводятся к `24h`;
- `capabilities.executable_task_types` зеркалит dispatcher: `irrigation`, `lighting`, `solution_topup`, `solution_change`, `diagnostics`;
- `capabilities.ae3_irrigation_only_dispatch` и `capabilities.non_executable_planned_task_types` объясняют, какие окна плана не получают Laravel dispatch при AE3.

Контракт `GET /api/zones/{id}/executions/{executionId}`:
- `executionId` принимает только numeric `ae_tasks.id`;
- `lifecycle[]` нормализуется из canonical runtime state;
- `timeline[]` строится из `zone_events` по `task_id` и/или `correlation_id`;
- `timeline[].stage` передаётся для AE stage-hop событий, чтобы UI не терял смысл `AE_TASK_STARTED`;
- `scheduler_logs` в ответах не участвуют;
- `chain[]` (Phase 2 Cockpit-UI) — компактная причинно-следственная цепочка от
  `ExecutionChainAssembler`: `SNAPSHOT → DECISION → TASK → DISPATCH → RUNNING → COMPLETE|FAIL|SKIP`.
  Для SKIP-решений цепочка ограничена `SNAPSHOT + DECISION + TASK + SKIP`.
  `schedule-workspace.active_run` также содержит `chain[]`.

Пример `chain` в ответе:

```json
"chain": [
  { "step": "SNAPSHOT", "at": "2026-02-10T12:33:52Z", "ref": "8821", "detail": "PH=6.4 · EC=1.52 · tank_temp_c=22.1", "status": "ok" },
  { "step": "DECISION", "at": "2026-02-10T12:33:55Z", "ref": "cw-8821", "detail": "RUN · strategy=smart_v1 · bundle 3.1.7", "status": "ok" },
  { "step": "TASK",     "at": "2026-02-10T12:33:56Z", "ref": "T-551",   "detail": "ae_task #551 · irrigation_start · стадия startup", "status": "ok" },
  { "step": "DISPATCH", "at": "2026-02-10T12:34:07Z", "ref": "cmd-9931","detail": "history-logger → node#12 pump_acid · dose", "status": "ok" },
  { "step": "RUNNING",  "at": "2026-02-10T12:34:08Z", "ref": "ex-551",  "detail": "Активно: dosing_acid", "status": "run", "live": true }
]
```

Контракт `GET /api/zones/{id}/scheduler-diagnostics`:
- доступен только `admin|engineer`;
- может читать `laravel_scheduler_active_tasks` и `scheduler_logs`;
- используется только для инженерного блока/вкладки и не влияет на operator decision path;
- возвращает отдельные секции `summary`, `dispatcher_tasks[]`, `recent_logs[]`.

---

## 4. Nodes

| Метод | Путь | Auth | Описание |
|-------|----------------------|------|-----------------------------------------------|
| GET | /api/nodes | auth:sanctum | Список узлов |
| POST | /api/nodes | auth:sanctum (operator/admin/agronomist/engineer) | Создать/зарегистрировать узел оператором (UI/API) |
| GET | /api/nodes/{id} | auth:sanctum | Детали узла |
| PATCH | /api/nodes/{id} | auth:sanctum (operator/admin/agronomist/engineer) | Обновить метаданные узла (name, zone_id) |
| DELETE| /api/nodes/{id} | auth:sanctum (operator/admin/agronomist/engineer) | Удалить узел |
| POST | /api/nodes/register | `throttle:node_register` + `ip.whitelist` (без sanctum) | Device/self-registration ESP32 (отдельный путь от `POST /api/nodes`) |

Доп. действия:

| Метод | Путь | Auth | Описание |
|-------|------------------------------------|------|--------------------------------------------------|
| GET | /api/nodes/{id}/telemetry/last | auth:sanctum | Последняя телеметрия по узлу |
| GET | /api/nodes/{id}/config | auth:sanctum | Получить сохраненный NodeConfig (read-only) |
| POST | /api/nodes/{id}/commands | auth:sanctum (operator/admin/agronomist/engineer) | Низкоуровневые команды. `cmd` и ключи `params` — allow-list (`dose`=`ml`, `run_pump`=`duration_ms`, `set_relay`/`set_state`, `set_pwm`, `set_position`, `calibrate`, `test_sensor`, `restart`, `state`); неизвестная команда или лишний параметр → 422. Узел не `online` → `409 node_offline`. Те же safety-коды, что у zone commands. Fail-safe OFF (`set_relay state=false`, `set_pwm duty=0`) разрешён при E-STOP и lease |
| POST | /api/nodes/{id}/detach | auth:sanctum (operator+) | Detach/unbind узла от зоны (NodeConfig temp namespace) |
| POST | /api/nodes/{id}/swap | auth:sanctum (operator+) | Замена узла (swap hardware) |
| GET | /api/nodes/{id}/lifecycle/allowed-transitions | auth:sanctum | Допустимые lifecycle transitions |
| POST | /api/nodes/{id}/lifecycle/transition | auth:sanctum (operator+) | Выполнить lifecycle transition |
| PATCH | /api/node-channels/{id} | verify.python.service | Сервисное обновление `node_channels.config` (калибровки) |
| POST | /api/setup-wizard/validate-devices | auth:sanctum (operator/admin/agronomist/engineer) | Валидация zonal bindings внутри шага `4. Автоматика зоны` |
| POST | /api/setup-wizard/apply-device-bindings | auth:sanctum (operator/admin/agronomist/engineer) | Привязка zonal roles (`irrigation`, `ph/ec`, `light`, `zone_climate`) к каналам выбранных нод внутри блоков шага `4. Автоматика зоны` |
| POST | /api/setup-wizard/validate-greenhouse-climate-devices | auth:sanctum (operator/admin/agronomist/engineer) | Валидация greenhouse climate nodes для шага `1. Теплица` |
| POST | /api/setup-wizard/apply-greenhouse-climate-bindings | auth:sanctum (operator/admin/agronomist/engineer) | Привязка greenhouse roles (`climate_sensor`, `weather_station_sensor`, `vent_actuator`, `fan_actuator`) |

Примечание по доступу к unassigned-ноды:
- `admin` и `agronomist` видят узлы без `zone_id` в `/api/nodes`, `/api/nodes/{id}`, `/api/nodes/{id}/config`, `/api/nodes/{id}/telemetry/*` и в setup-wizard bind flows;
- `viewer`, `operator`, `engineer` видят узлы только через доступ к зоне/теплице.

Контракт `GET /api/nodes`:
- `channels[*]` не включает полный `config`;
- для calibration UX backend добавляет safe projection: `binding_role`, `pump_component`, `pump_calibration`;
- `channels[*].pump_calibration` читается из активной записи `pump_calibrations` и нужен, чтобы setup wizard / grow-cycle wizard не теряли уже сохранённые calibration после refresh списка нод;
- source of truth для dosing calibration остаётся `pump_calibrations`; `node_channels.config.pump_calibration` допускается только как денормализованное зеркало для узла.
- internal endpoint `history-logger POST /zones/{zone_id}/calibrate-pump` удалён (404); владельцем calibration orchestration остаётся Laravel.

Контракт manual device-test для `POST /api/nodes/{id}/commands`:
- production `irrig` actuator-каналы (`pump_main`, `valve_*`, `type=ACTUATOR`) в **ручном** device-test UI публикуются как `cmd=set_relay` (dry-run `duration_ms=3000`);
- сервисный канал `storage_state` у `irrig`-ноды должен тестироваться через `cmd=state`;
- `level_*` switch-каналы `irrig`-ноды тоже используют `cmd=state` на канале `storage_state`;
- manual pump test должен передавать `params.duration_ms=3000`; это единственный разрешённый dry-run bypass для `pump_main` без flow path, и нода завершает его через `ACK -> DONE`;
- manual valve test должен передавать `params.duration_ms=3000`; нода отвечает `ACK`, сама закрывает клапан через 3 секунды и завершает исходный `cmd_id` статусом `DONE`;
- `run_pump` на `pump_main` **поддерживается** прошивкой (обёртка над timed `set_relay`) и является каноном AE3 `irrigation_start`; не использовать `run_pump` для `valve_*`.

---

## 5. Recipes

| Метод | Путь | Auth | Описание |
|-------|--------------------------|------|-------------------------------------|
| GET | /api/recipes | auth:sanctum | Список рецептов |
| POST | /api/recipes | auth:sanctum (operator/admin/agronomist/engineer) | Создать рецепт |
| GET | /api/recipes/{id} | auth:sanctum | Детали рецепта |
| PATCH | /api/recipes/{id} | auth:sanctum (operator/admin/agronomist/engineer) | Обновить рецепт |
| DELETE| /api/recipes/{id} | auth:sanctum (operator/admin/agronomist/engineer) | Удалить рецепт |
| GET | /api/recipes/{id}/active-usage | auth:sanctum | Список активных grow-cycle (`status IN PLANNED|RUNNING|PAUSED`), использующих ревизии этого рецепта; UI использует для warning-баннера в редакторе |

### Ревизии рецептов (revisions-based)

| Метод | Путь | Auth | Описание |
|-------|-------------------------------|------|------------------------------------|
| POST | /api/recipes/{id}/revisions | auth:sanctum (agronomist) | Создать DRAFT-ревизию рецепта |
| PATCH | /api/recipe-revisions/{id} | auth:sanctum (agronomist) | Обновить DRAFT-ревизию |
| POST | /api/recipe-revisions/{id}/publish | auth:sanctum (agronomist) | Опубликовать DRAFT-ревизию |
| GET | /api/recipe-revisions/{id} | auth:sanctum | Получить ревизию рецепта |
| POST | /api/recipe-revisions/{id}/phases | auth:sanctum (operator/admin/agronomist/engineer) | Добавить фазу ревизии |
| PATCH | /api/recipe-revision-phases/{id} | auth:sanctum (operator/admin/agronomist/engineer) | Обновить фазу ревизии |
| DELETE| /api/recipe-revision-phases/{id} | auth:sanctum (operator/admin/agronomist/engineer) | Удалить фазу ревизии |

### Атомарное создание культуры и рецепта

| Метод | Путь | Auth | Описание |
|-------|-------------------------------|------|------------------------------------|
| POST | /api/plants/with-recipe | auth:sanctum (operator/admin/agronomist/engineer) | Атомарно создать `plant + recipe + draft revision + phases + publish` |

Канонический write-contract для phase payload в этом и обычных recipe endpoints:

- flat поля `recipe_revision_phases`;
- явные `ph_target/ph_min/ph_max` и `ec_target/ec_min/ec_max` обязательны для create phase;
- `target` валидируется относительно своего окна и должен лежать внутри `min..max`;
- `extensions.day_night`;
- `extensions.subsystems.irrigation.targets.system_type`.
- `extensions.subsystems.irrigation.targets.soil_moisture.{unit,min,max,target}` для smart irrigation decision-controller.

Поля `extensions.day_target/night_target` больше не используются.

### 5.x. Substrates (каталог субстратов)

Справочник субстратов, на которые ссылаются phase-snapshots через `recipe_revision_phases.substrate_type` (FK-by-code).

| Метод | Путь | Auth | Описание |
|-------|------|------|----------|
| GET | /api/substrates | auth:sanctum | Список субстратов |
| GET | /api/substrates/{substrate} | auth:sanctum | Детали субстрата |
| POST | /api/substrates | auth:sanctum (agronomist) | Создать (валидация: `code` уникален, сумма `components[].ratio_pct = 100%`) |
| PATCH | /api/substrates/{substrate} | auth:sanctum (agronomist) | Обновить |
| DELETE | /api/substrates/{substrate} | auth:sanctum (agronomist) | Удалить (не каскадирует на snapshot phase) |

Контроллер: `App\Http\Controllers\SubstrateController`. Form Request: `App\Http\Requests\SubstrateRequest`. Модель: `App\Models\Substrate`. Полная схема таблицы — `../05_DATA_AND_STORAGE/DATA_MODEL_REFERENCE.md` §5.2.2.

---

## 6. Telemetry / History

| Метод | Путь | Auth | Описание |
|-------|----------------------------------------------|------|-----------------------------------------------|
| GET | /api/zones/{id}/telemetry/last | auth:sanctum | Последние значения по зоне |
| GET | /api/zones/{id}/telemetry/history | auth:sanctum | История по зоне |
| GET | /api/nodes/{id}/telemetry/last | auth:sanctum | Последние значения по узлу |

---

## 7. Alerts / Events

| Метод | Путь | Auth | Описание |
|-------|------------------------------|------|-----------------------------------|
| GET | /api/alerts | auth:sanctum | Список алертов |
| GET | /api/alerts/{id} | auth:sanctum | Детали алерта |
| PATCH | /api/alerts/{id}/ack | auth:sanctum (operator/admin/agronomist/engineer) | Подтвердить/принять алерт |
| GET | /api/alerts/stream | auth:sanctum | Server-Sent Events поток алертов |

---

## 8. Users (Admin only)

| Метод | Путь | Auth | Описание |
|-------|--------------------------|------|-------------------------------------|
| GET | /api/users | auth:sanctum (admin) | Список пользователей (фильтры: role, search) |
| POST | /api/users | auth:sanctum (admin) | Создать пользователя |
| GET | /api/users/{id} | auth:sanctum (admin) | Детали пользователя |
| PATCH | /api/users/{id} | auth:sanctum (admin) | Обновить пользователя (имя, email, пароль, роль) |
| DELETE| /api/users/{id} | auth:sanctum (admin) | Удалить пользователя |

---

## 8.1 User Preferences

| Метод | Путь | Auth | Описание |
|-------|--------------------------|------|-------------------------------------|
| GET | /settings/preferences | web auth | Получить пользовательские UI-настройки |
| PATCH | /settings/preferences | web auth | Обновить пользовательские UI-настройки |

Текущее поле:
- `alert_toast_suppression_sec` (0..600) — окно подавления повторных toast-уведомлений алертов.

---

## 9. System

| Метод | Путь | Auth | Описание |
|-------|---------------------------------|------|-------------------------------------------|
| GET | /api/system/config/full | verify.python.service (Sanctum или service token) | Экспорт полной конфигурации (для Python сервисов) |
| GET | /api/system/health | public | Проверка здоровья сервиса |
| GET | /api/system/scheduler/metrics | verify.scheduler.metrics | Prometheus exposition для Laravel scheduler; при заданном `AUTOMATION_LARAVEL_SCHEDULER_METRICS_TOKEN` требуется Bearer token. Counter/histogram читаются из персистентных aggregate tables, а не из `scheduler_logs` |
| GET | /api/automation-configs/system/0/{namespace} | auth:sanctum (admin) | Получить system authority document |
| PUT | /api/automation-configs/system/0/{namespace} | auth:sanctum (admin) | Обновить system authority document |
| GET | /api/automation-configs/system/0/{namespace}/history | auth:sanctum (admin) | История версий system authority document |
| GET | /api/automation-bundles/system/0 | auth:sanctum (admin) | Получить compiled system bundle |
| POST | /api/automation-bundles/system/0/validate | auth:sanctum (admin) | Пересобрать и провалидировать system bundle |

Поддерживаемые system namespace:
- `system.runtime`
- `system.automation_defaults`
- `system.command_templates`
- `system.process_calibration_defaults`
- `system.pump_calibration_policy`
- `system.sensor_calibration_policy`

Authority-конфиги больше не публикуются в Inertia props для web-страниц.

---

## 10. Presets

| Метод | Путь | Auth | Описание |
|-------|------------------------------------------|------|-------------------------------------|
| GET | /api/automation-presets/{namespace} | auth:sanctum | Список preset-ов correction family по namespace |
| POST | /api/automation-presets/{namespace} | auth:sanctum (operator/admin/agronomist/engineer) | Создать custom preset |
| PUT/PATCH | /api/automation-presets/{id} | auth:sanctum (operator/admin/agronomist/engineer) | Обновить custom preset |
| DELETE | /api/automation-presets/{id} | auth:sanctum (operator/admin/agronomist/engineer) | Удалить custom preset |
| POST | /api/automation-presets/{id}/duplicate | auth:sanctum (operator/admin/agronomist/engineer) | Дублировать preset в custom copy |
| GET | /api/zone-automation-presets | auth:sanctum | Список zone automation presets |
| GET | /api/zone-automation-presets/{preset} | auth:sanctum | Детали zone automation preset |
| POST | /api/zone-automation-presets | auth:sanctum (agronomist/admin) | Создать zone automation preset |
| PUT/PATCH | /api/zone-automation-presets/{preset} | auth:sanctum (agronomist/admin) | Обновить |
| DELETE | /api/zone-automation-presets/{preset} | auth:sanctum (agronomist/admin) | Удалить |
| POST | /api/zone-automation-presets/{preset}/duplicate | auth:sanctum (agronomist/admin) | Дублировать |

Preset rules:
- system preset read-only;
- custom preset editable;
- preset не является runtime authority, пока payload не сохранён в authority document.

### 10.1 Launch flow / mobile sync

| Метод | Путь | Auth | Описание |
|-------|------|------|----------|
| GET | /api/launch-flow/manifest | auth:sanctum | Манифест шагов launch wizard (UI `/launch`) |
| GET | /api/sync/telemetry | auth:sanctum | Delta sync telemetry (mobile/offline) |
| GET | /api/sync/commands | auth:sanctum | Delta sync commands |
| GET | /api/sync/alerts | auth:sanctum | Delta sync alerts |
| GET | /api/sync/full | auth:sanctum | Full sync bundle |

---

## 11. Automation Authority API

| Метод | Путь | Auth | Описание |
|-------|---------------------------------------------------------------|------|-------------------------------------|
| GET | /api/automation-configs/{scopeType}/{scopeId}/{namespace} | auth:sanctum | Получить authority document |
| PUT | /api/automation-configs/{scopeType}/{scopeId}/{namespace} | auth:sanctum (scope-dependent role) | Обновить authority document |
| GET | /api/automation-configs/{scopeType}/{scopeId}/{namespace}/history | auth:sanctum | История версий authority document |
| GET | /api/automation-bundles/{scopeType}/{scopeId} | auth:sanctum | Получить compiled bundle |
| POST | /api/automation-bundles/{scopeType}/{scopeId}/validate | auth:sanctum (scope-dependent role) | Пересобрать и провалидировать bundle |

Поддерживаемые `scopeType`:

- `system`
- `zone`
- `grow_cycle`

Примеры namespace по scope:

- `system`: `system.runtime`, `system.automation_defaults`, `system.command_templates`
- `zone`: `zone.logic_profile`, `zone.correction`, `zone.pid.ph`, `zone.pid.ec`, `zone.process_calibration.*`
- `grow_cycle`: `cycle.start_snapshot`, `cycle.phase_overrides`, `cycle.manual_overrides`

Исключение:

- `greenhouse.logic_profile` читается и сохраняется через `/api/automation-configs/greenhouse/{id}/greenhouse.logic_profile`
- runtime читает compiled bundle `automation_effective_bundles(scope_type='greenhouse', scope_id={id})`;
  raw authority document не используется в hot path `automation-engine`
- `greenhouse.logic_profile` и greenhouse climate setup flows (`/api/setup-wizard/validate-greenhouse-climate-devices`, `/api/setup-wizard/apply-greenhouse-climate-bindings`) допускают `admin|agronomist` без explicit greenhouse ACL; `viewer|operator|engineer` требуют direct greenhouse ACL или доступ к зоне внутри теплицы

---

## 12. Reports & Analytics

| Метод | Путь | Auth | Описание |
|-------|-------------------------------------|------|-------------------------------------------|
| GET | /api/recipes/{id}/analytics | auth:sanctum | Аналитика по рецепту |
| GET | /api/zones/{id}/harvests | auth:sanctum | История урожаев по зоне |
| POST | /api/harvests | auth:sanctum (operator/admin/agronomist/engineer) | Регистрация урожая |
| POST | /api/recipes/comparison | auth:sanctum | Сравнение рецептов |

---

## 13. AI

| Метод | Путь | Auth | Описание |
|-------|-------------------------------------|------|-------------------------------------------|
| POST | /api/ai/predict | auth:sanctum | Прогнозирование параметров |
| POST | /api/ai/explain_zone | auth:sanctum | Объяснение состояния зоны |
| POST | /api/ai/recommend | auth:sanctum | Рекомендации AI |
| POST | /api/ai/diagnostics | auth:sanctum | Диагностика системы |

---

## 14. Simulations (Digital Twin)

| Метод | Путь | Auth | Описание |
|-------|-------------------------------------|------|-------------------------------------------|
| POST | /api/simulations/zone/{zone} | auth:sanctum (operator/admin/agronomist/engineer) | Запуск симуляции |
| GET | /api/simulations/{job_id} | auth:sanctum | Статус симуляции + отчет |
| GET | /api/simulations/{simulation}/events | auth:sanctum | События процесса симуляции |
| GET | /api/simulations/{simulation}/events/stream | auth:sanctum | SSE-стрим событий симуляции |

---

## 15. Admin (минимальный CRUD)

| Метод | Путь | Auth | Описание |
|-------|----------------------------------------|------|-------------------------------------------|
| POST | /api/admin/zones/quick-create | auth:sanctum (admin) | Быстрое создание зоны |

---

## 15. Python integration

| Метод | Путь | Auth | Описание |
|-------|-------------------------------------|------|-------------------------------------------|
| POST | /api/python/ingest/telemetry | token-based | Инжест телеметрии из Python‑сервисов |
| POST | /api/python/commands/ack | token-based | Подтверждение статусов команд (`SENT/ACK/DONE/NO_EFFECT/ERROR/INVALID/BUSY/TIMEOUT/SEND_FAILED`) |
| POST | /api/python/nodes/config-report-observed | token-based | Observation ingest: Laravel-owner финализация bind/rebind после `config_report` |

Примечание по `POST /api/python/commands/ack`:
- Терминальные статусы: `DONE`, `NO_EFFECT`, `ERROR`, `INVALID`, `BUSY`, `TIMEOUT`, `SEND_FAILED`.
- Переходы из terminal в non-terminal запрещены (anti-rollback guard).
- Для ACK и DONE команд enter_safe_mode и exit_safe_mode обязательны details.node_uid текущего узла в зоне команды и details.channel равный system. При несовпадении обработчик сохраняет прежний статус и возвращает HTTP 200 с сообщением `Command response target mismatch`. Это окончательный отказ без повтора.

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.

---

## 16. Webhooks

| Метод | Путь | Auth | Описание |
|-------|-------------------------------------|------|-------------------------------------------|
| POST | /api/alerts/webhook | verify.alertmanager.webhook + ip.whitelist | Webhook Alertmanager: секрет (Bearer / `X-Webhook-Secret` / Basic password) или configured allowed IP; анонимный fallback без секрета разрешён middleware только в local/testing/dev |
| POST | /api/internal/webhooks/history-logger/execution-event | HMAC-SHA256 | Live-обновления Scheduler Cockpit causal chain от history-logger |

### 16.1 Webhook history-logger → Laravel (Scheduler Cockpit causal chain)

**Назначение:** history-logger нотифицирует Laravel о добавлении нового шага
в causal chain исполнения (`DISPATCH/RUNNING/COMPLETE/FAIL/SKIP`) для
real-time обновления Cockpit-UI через Reverb (канал `hydro.zone.executions.{zoneId}`).

**Аутентификация:**

- Заголовок `X-Hydro-Timestamp: <unix_time>` (допустимый skew ±300 сек).
- Заголовок `X-Hydro-Signature: <hex>` — HMAC-SHA256 по строке
  `"{timestamp}.{raw_body}"`, ключ `services.history_logger.webhook_secret`
  (env `HISTORY_LOGGER_WEBHOOK_SECRET`).

**Request body:**

```json
{
  "zone_id": 42,
  "execution_id": "401",
  "step": "DISPATCH",
  "ref": "cmd-9931",
  "status": "ok",
  "detail": "history-logger → mqtt hydro/gh-1/z-12/nd-ph-1/pump_acid/cmd",
  "at": "2026-02-10T12:34:07Z",
  "live": false
}
```

Поля:

- `step`: `SNAPSHOT | DECISION | TASK | DISPATCH | RUNNING | COMPLETE | FAIL | SKIP`.
- `status`: `ok | err | skip | run | warn`.
- `ref`: строковый идентификатор (например `cmd-9931`, `ex-2042`, `ev-8821`).
- `detail`: читаемое описание для UI (≤512 символов).
- `at` (optional): ISO 8601 timestamp момента события.
- `live` (optional): true если шаг считается активным (обычно `RUNNING`).

**Ответы:**

- `200 OK` `{"status":"ok"}` — событие зарегистрировано, broadcast будет
  отправлен (или `{"status":"ok","debounced":true}` если попало в
  debounce-окно `HISTORY_LOGGER_WEBHOOK_DEBOUNCE_MS`).
- `401` — отсутствует/неверная подпись или stale timestamp.
- `422` — невалидные поля payload-а.
- `500` — в production, если `HISTORY_LOGGER_WEBHOOK_SECRET` не настроен.

**Broadcast:**

Laravel публикует `ExecutionChainUpdated` на приватный канал
`hydro.zone.executions.{zoneId}` с payload-ом:

```json
{
  "zone_id": 42,
  "execution_id": "401",
  "step": { "step": "DISPATCH", "at": "...", "ref": "cmd-9931", ... },
  "event_id": 12345,
  "server_ts": 1707560000
}
```

---

## 17. Правила расширения REST API для ИИ-агентов

1. **Не менять семантику существующих путей и HTTP-методов.**
2. Для принципиально новых возможностей — добавлять новые пути
 (или версию `/api/v2/ ` при необходимости).
3. Любой новый публичный эндпоинт должен быть:
 - описан здесь;
 - интегрирован в `API_SPEC_FRONTEND_BACKEND_FULL.md`;
 - покрыт базовыми тестами.
4. Все действия, влияющие на физическое оборудование,
 должны проходить через Python-сервис, а не напрямую в MQTT.

Этот документ должен использоваться как **справочник** и основа для автодокументации (например, Swagger).

---

## 18. Internal Python Services (service-to-service)

### 18.1 Automation-engine health endpoints

| Метод | Путь | Auth | Описание |
|-------|----------------------|------|----------------------------------------------|
| GET | /health/live | internal | Liveness: процесс API доступен |
| GET | /health/ready | internal | Readiness: `CommandBus`, DB и bootstrap lease-store готовы |

### 18.2 Automation-engine runtime endpoints

| Метод | Путь | Auth | Описание |
|-------|-------------------------------|------|----------------------------------------------------|
| POST | /zones/{id}/start-cycle | internal | Wake-up diagnostics / cycle_start (scheduler/manual) |
| POST | /zones/{id}/start-irrigation | internal | Wake-up irrigation workflow зоны (`normal|force|replay`) |
| POST | /zones/{id}/start-lighting-tick | internal | Wake-up lighting tick (`automation_runtime='ae3'`) |
| POST | /zones/{id}/start-solution-topup | internal | Wake-up solution top-up |
| POST | /zones/{id}/start-solution-change | internal | Wake-up solution change (semi-auto) |
| POST | /greenhouses/{id}/start-climate-tick | internal | Wake-up greenhouse climate tick |
| GET | /zones/{id}/state | internal | Полный runtime-state зоны для UI/интеграций (включая `observability`) |
| GET | /zones/{id}/control-mode | internal | Текущий `control_mode`, `current_stage`, `pending_manual_step` и public manual-step список |
| POST | /zones/{id}/control-mode | internal | Переключение режима (`auto|semi|manual`) |
| POST | /zones/{id}/manual-step | internal | Запрос public manual-step для active canonical AE3 task |
| POST | /zones/{id}/start-relay-autotune | internal | Запуск relay-autotune PID (`pid_type: ph|ec`) для активной зоны |

Инварианты manual-control runtime path:
- `GET /zones/{id}/control-mode` всегда возвращает только public/generic manual-step коды:
  `clean_fill_start`, `solution_fill_start`, `clean_fill_stop`, `solution_fill_stop`,
  `prepare_recirculation_stop`, `irrigation_stop`, `irrigation_recovery_stop`;
- `semi` паузит `startup` перед входом в следующую fill-фазу, пока оператор не отправит соответствующий `manual-step`;
- `manual` паузит `startup` и check-стадии two-tank workflow, пока оператор не отправит соответствующий `manual-step`;
- `POST /zones/{id}/manual-step` принимает только canonical active task и возвращает canonical numeric `task_id`
  (в JSON строкой для совместимости внешнего контракта);
- при переключении в `auto` active `pending_manual_step` сбрасывается fail-closed.

Инварианты `GET /zones/{id}/state`:
- response включает блок `observability` (`runtime`, `nodes`, `hang_hints`, `overall_health`);
- hint generation: `ae3lite/application/services/automation_observability.py`;
- Laravel proxy и merge-правила live/stale — `API_SPEC_FRONTEND_BACKEND_FULL.md` §3.5.7;
- `scheduler_intent_*` hints на AE3-path **не** генерируются (только Laravel enrichment).

Инварианты `POST /zones/{id}/operator-unblock` (Laravel proxy → AE3):
- роль `operator|admin|agronomist|engineer`; тело `reason` (min 3) + `confirm=true`;
- AE3: fail-safe OFF irrig-актуаторов через history-logger, `ae_tasks` → `failed` (`operator_unblocked`),
  release lease, terminal intents, `zone_workflow_state` → `idle`/`startup`, audit `OPERATOR_UNBLOCKED`;
- Laravel после 200 закрывает только blocking-алерты задачи/hang-hints, **не** config-дыры (pid/correction/targets);
- не DELETE `zone_workflow_state`; safety-critical железо-алерты не ack.

Инварианты `POST /zones/{id}/start-cycle`:
- endpoint не несет device-level payload (минимальный wake-up контракт);
- endpoint принимает только `source` и `idempotency_key`;
- фактические действия определяются pending intent-ами в БД;
- повторный вызов с тем же `idempotency_key` не должен создавать дублирующее выполнение;
- при активном intent этой же зоны (другой `idempotency_key`) endpoint возвращает `409 start_cycle_zone_busy`;
- при активном execution run зоны (`accepted|running` в canonical `ae_tasks`) endpoint возвращает `409 start_cycle_zone_busy`
  с `active_task_id` и `active_task_status`;
- при блокирующей `workflow_phase` без активного execution run endpoint выполняет auto-heal/reset в `idle`,
  если возраст фазы превышает `AE_START_CYCLE_ORPHAN_PHASE_AUTO_HEAL_SEC` (по умолчанию 600 сек);
- если зона была в `ready`, но канонический monitor больше не подтверждает наличие
  раствора по `solution_min` (`is_triggered=false`), AE3 перед обработкой wake-up
  сбрасывает `zone_workflow_state` в `idle` с `payload.ae3_cycle_start_stage='startup'`,
  чтобы зона перестала считаться готовой к поливу и следующий `cycle_start`
  шёл через refill/startup path;
- если execution самого `solution_tank` startup guard завершился инфраструктурной ошибкой,
  endpoint fail-closed отвечает `503 start_cycle_solution_tank_guard_failed`
  и не claim-ит новый intent/task;
- при terminal intent endpoint возвращает `accepted=false`, `runner_state=terminal`,
  `task_status` и `reason=start_cycle_intent_terminal`.
- для зон с `zones.automation_runtime='ae3'` поле `task_id` содержит canonical numeric AE3 task id
  (в JSON остаётся строкой для совместимости внешнего контракта);
- если AE3-ответ не содержит canonical numeric `task_id`, Laravel scheduler трактует submit как failed/retryable
  и не создаёт fallback snapshot с `intent-*`;
- снимки задач с префиксом `intent-*` удалены; runtime обязан возвращать canonical numeric `task_id`.

Инварианты `POST /zones/{id}/start-irrigation`:
- endpoint принимает `source`, `idempotency_key`, `mode`, `requested_duration_sec`;
- `mode=normal` проходит через configured irrigation decision strategy (`task|smart_soil_v1`);
- неизвестная irrigation decision strategy считается ошибкой конфигурации, завершает task fail-closed с `irrigation_decision_strategy_unknown` и поднимает `biz_irrigation_decision_fail`;
- `mode=force` обходит выбор почвенной стратегии, но сохраняет температурный guard и проверки исполнения canonical `ae_task`;
- при `decision=skip` runtime завершает task успешно без device-command publish;
- если во время irrigation `solution_min` перестал подтверждать наличие раствора
  (`is_triggered=false`), runtime обязан остановить irrigation path, вернуть зону
  в setup через `cycle_start` path и выполнить не более одного auto-replay исходного полива;
- второе такое срабатывание после replay завершает task ошибкой `irrigation_solution_min_replay_exhausted`;
- при active task зоны endpoint возвращает `409 irrigation_zone_busy`.

Контракт `POST /zones/{id}/start-relay-autotune`:
- тело запроса: `{ "pid_type": "ph" | "ec" }`;
- endpoint требует активную фазу workflow зоны (не `idle`), иначе `409 relay_autotune_zone_inactive`;
- при уже запущенном autotune для зоны/типа возвращает `409 relay_autotune_already_running`.

Минимальный request:
```json
{
  "source": "laravel_scheduler",
  "idempotency_key": "sch:z12:irrigation:2026-02-21T10:00:00Z"
}
```

Response:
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

Response (terminal intent):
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

Response (zone busy, active intent):
```json
{
  "detail": {
    "error": "start_cycle_zone_busy",
    "zone_id": 12,
    "active_intent_id": 889,
    "active_status": "running"
  }
}
```

Response (zone busy, active task):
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

Response (solution tank guard failed):
```json
{
  "detail": {
    "error": "start_cycle_solution_tank_guard_failed",
    "zone_id": 12,
    "message": "solution tank startup guard failed"
  }
}
```

### 18.3 Scheduler intents lifecycle (DB contract)

Канонические zone wake-up: `start-cycle`, `start-irrigation`, `start-lighting-tick`, `start-solution-topup`, `start-solution-change` (плюс greenhouse `start-climate-tick`). Фактическое действие берётся из `zone_automation_intents` / greenhouse intents.

Lifecycle intents:
- `pending`
- `claimed`
- `running`
- `completed`
- `failed`
- `cancelled`

Правила:
- scheduler сначала пишет intent (`pending`) в БД, затем вызывает соответствующий wake-up endpoint;
- `automation-engine` claim-ит intent через row lock (`FOR UPDATE SKIP LOCKED`);
- при повторном `idempotency_key` для active intent endpoint возвращает
  `accepted=true` + `deduplicated=true` без повторного выполнения device-команд;
- если после claim обнаружен активный execution run зоны, intent переводится обратно в `pending`,
  а endpoint возвращает `409 start_cycle_zone_busy`;
- если обнаружена orphan/stuck `workflow_phase` без активного execution run и возраст фазы выше
  `AE_START_CYCLE_ORPHAN_PHASE_AUTO_HEAL_SEC`, runtime сбрасывает `zone_workflow_state.workflow_phase` в `idle`
  и продолжает старт цикла;
- при повторном `idempotency_key` для terminal intent endpoint возвращает
  `accepted=false` + `runner_state=terminal` + `task_status`;
- stale `claimed` intent может быть re-claimed после таймаута
  `AE_START_CYCLE_CLAIM_STALE_SEC` (по умолчанию 180 сек) c инкрементом `retry_count`.

`zone_automation_intents.payload` (wake-up only):
```json
{
  "source": "laravel_scheduler",
  "task_type": "irrigation_start",
  "workflow": "irrigation_start",
  "topology": "two_tank_drip_substrate_trays",
  "grow_cycle_id": 123,
  "mode": "normal",
  "requested_duration_sec": 120
}
```

Ограничения payload:
- `task_payload` и `schedule_payload` запрещены;
- любые device-level steps/commands запрещены;
- при наличии устаревших ключей runtime трактует их как невалидные для контракта wake-up only.

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0

### 18.4 PID Advanced (Laravel API)

Новые публичные endpoint-ы для панели PID/калибровок (frontend):

| Метод | Путь | Auth | Описание |
|-------|---------------------------------------------|------|-------------------------------------------|
| GET | /api/zones/{zone}/pump-calibrations | auth:sanctum (viewer+) | Список дозирующих насосов зоны с активной калибровкой |
| PUT | /api/zones/{zone}/pump-calibrations/{channelId} | auth:sanctum (operator+) | Сохранить новую калибровку `ml_per_sec` (создаёт новую запись в `pump_calibrations`) |
| GET | /api/zones/{zone}/sensor-calibrations | auth:sanctum | История calibration sessions по pH/EC сенсорам зоны |
| GET | /api/zones/{zone}/sensor-calibrations/status | auth:sanctum | Статус по каждому sensor channel: `ok|warning|critical|never` и наличие active session |
| GET | /api/zones/{zone}/sensor-calibrations/{id} | auth:sanctum | Детали одной calibration session |
| POST | /api/zones/{zone}/sensor-calibrations | auth:sanctum (operator+) | Создать calibration session для `node_channel_id` и `sensor_type=ph|ec` |
| POST | /api/zones/{zone}/sensor-calibrations/{id}/point | auth:sanctum (operator+) | Отправить stage 1 или stage 2 через `history-logger POST /commands` |
| POST | /api/zones/{zone}/sensor-calibrations/{id}/cancel | auth:sanctum (operator+) | Отменить не-terminal calibration session |
| POST | /api/zones/{zone}/relay-autotune | auth:sanctum (operator+) | Запуск relay-autotune через proxy в automation-engine |
| GET | /api/zones/{zone}/relay-autotune/status | auth:sanctum (viewer+) | Статус relay-autotune через proxy в automation-engine |

Контракт `PUT /api/zones/{zone}/pump-calibrations/{channelId}`:
- request body: `{ "ml_per_sec": number, "k_ms_per_ml_l"?: number }`;
- min/max validation и default duration берутся из `system.pump_calibration_policy`;
- деактивирует предыдущую активную калибровку `node_channel_id`;
- пишет `source=manual_calibration` и создаёт `zone_event` типа `PUMP_CALIBRATION_FINISHED`.

Контракт `GET /api/zones/{zone}/pump-calibrations`:
- возвращает zone-bound dosing channels и pending-zone channels, если у них уже есть active calibration;
- для unbound calibrated channels `role` восстанавливается по `pump_calibrations.component`, чтобы frontend не терял сохранённую calibration после refresh.

Контракт `GET/PUT /api/automation-configs/zone/{zone}/zone.correction`:
- `payload.resolved_config.pump_calibration` обязателен для correction runtime;
- `payload.base_config.pump_calibration` хранит только zone-level override diff;
- история документа доступна через `GET /api/automation-configs/zone/{zone}/zone.correction/history`.

Контракт `POST /api/zones/{zone}/sensor-calibrations/{id}/point`:
- request body: `{ "stage": 1|2, "reference_value": number }`;
- `reference_value` валидируется против `system.sensor_calibration_policy`;
- при создании сессии фиксируется узел канала. Смена узла или зоны, отключение канала и несовпадение типа датчика блокируют отправку с HTTP 422 и `sensor_calibration_channel_contract`.
- для завершения требуется отчёт, принятый при ожидающей второй точке. Старое содержимое `nodes.config` само по себе не подтверждает новую калибровку.
- `stage=1` допустим только из `started`;
- `stage=2` допустим только из `point_1_done`;
- publish calibration command запрещён для offline-ноды и возвращает `422`, не переводя сессию в pending по timeout-path;
- успешный enqueue переводит session в `point_1_pending` или `point_2_pending`;
- terminal status `DONE` приходит через `POST /api/python/commands/ack` и переводит session в `point_1_done` либо оставляет stage 2 в `point_2_pending` с `meta.awaiting_config_report=true`;
- финальный переход в `completed` для stage 2 происходит только после `config_report` от ноды с persisted calibration namespace (`NodeConfig.calibration`);
- terminal status `NO_EFFECT|ERROR|INVALID|BUSY|TIMEOUT|SEND_FAILED` переводит session в `failed`.

Контракт `POST /api/zones/{zone}/relay-autotune`:
- request body: `{ "pid_type": "ph" | "ec" }`;
- требует активный grow cycle зоны;
- создаёт `zone_event` типа `RELAY_AUTOTUNE_STARTED`;
- проксирует запрос в automation-engine endpoint `/zones/{id}/start-relay-autotune`.


Дополнительные причины отказа существующего `start-irrigation` workflow:
`smart_soil_target_invalid` (цель влажности/единицы/границы) и
`irrigation_decision_invalid_outcome` (неизвестный результат контроллера).
Они сохраняются как error_code задачи и имеют русские сообщения в общем каталоге.
HTTP ingress и поля запроса не меняются; force обходит выбор стратегии, а
проверки исполнения и температурный guard остаются в canonical workflow.

`GET /api/zones/{id}/state` дополнен optional `irrigation_decision` — снимком
последней задачи полива, включая завершённый пропуск. Он содержит task id/status,
стратегию, полный config snapshot, outcome/reason/degraded, версию настроек и
`details` соответствующего `IRRIGATION_DECISION_EVALUATED`. Совпадение события
проверяется по зоне, задаче, outcome и reason; поиск ограничен временем создания
задачи. Даты возвращаются в UTC ISO8601. У pending-задачи без решения нет
измерений или даты решения предыдущей задачи. `run` — разрешение, не доставка
воды; cache/live состояние оборудования по-прежнему определяется `state_meta`.

В системном `field_catalog` string-поля с фиксированным выбором могут содержать
`options[]` и `option_labels{value:label}`. Передаются прежние машинные значения;
человеческие подписи не являются значениями API. Неизвестный вариант и неверное
время `*_hhmm` отклоняются при сохранении. `none` для EC сохраняет режим только pH.

Диапазоны форм/пресетов согласованы с исполнителем: подача 1–3600 сек,
интервал 1–1440 целых минут в профиле; для почвенного решения lookback 60–86400 сек,
min_samples 1–100, stale_after 30–86400 сек, hysteresis/spread 0–100 п.п.
Проверка вложенных параметров действует как при создании, так и при обновлении
пресета. Верхние границы времени фазы рецепта — 3600 сек подачи и 86400 сек
интервала; прежняя nullable/min:0 семантика хранения рецепта не расширяет
допуски исполняемого RuntimePlan.

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0

### Состояние диспетчера для пользовательского интерфейса

`GET /api/system/scheduler/observability` — read-only JSON endpoint для
аутентифицированных пользователей (session/Sanctum), включая viewer. Не требует
и не возвращает scrape-token. Защита существующего Prometheus endpoint
`/api/system/scheduler/metrics` не меняется. Ответ: `{status: "ok", data: {...}}`,
`Cache-Control: no-store`.

`data` содержит `scope="global"`, UTC `generated_at`, `enabled`,
`dispatch_interval_sec`, `last_cycle_at`, `last_cycle_age_sec`,
`cycle_observation` (`disabled|not_observed|recent|delayed`),
`pending_intents`, `oldest_pending_age_sec`, `cycle_duration_p99_sec`,
`cycle_overrun_sec`. Это агрегаты всех зон, без идентификаторов зон и секретов.
`null` означает отсутствие наблюдения; при пустой очереди возраст старейшего
запроса отсутствует. Последний записанный цикл определяется по `updated_at`
агрегата длительности `start_cycle` с ненулевым числом наблюдений.
`delayed` означает возраст записи более двух интервалов; это диагностическая
подсказка интерфейса, а не изменение политики запуска или доказательство отказа.
Наличие недавнего цикла не подтверждает исправность оборудования. p99 вычисляется
по накопленному распределению; превышение интервала не равно задержке отдельной задачи.

Ручные расписания полива принимают целую длительность подачи 1–3600 секунд
при создании и обновлении (включая частичный PUT без task_type). Остальные типы
сохраняют прежнюю валидацию payload. Разрешённые типы, права на изменение и
защищённый путь публикации команд не меняются.

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0

Исключение для остановки старых правил: частичный PUT только с `enabled=false`
выключает правило без изменения старых параметров, даже если они больше не проходят
актуальную валидацию. Созданные задачи и last_dispatched_at не меняются; повторное
включение требует валидных параметров и соблюдения прежних условий once.

`dispatch_token_configured` — только boolean наличия настроенных учётных данных
диспетчера. Значение токена не возвращается. Наличие не проверяет его актуальность
или доступность службы выполнения; UI сообщает об отсутствии настройки отдельно.
