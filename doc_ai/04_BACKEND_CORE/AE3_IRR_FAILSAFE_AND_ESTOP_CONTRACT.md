# AE3 IRR Fail-Safe And E-Stop Contract

**Версия:** 1.1
**Дата:** 2026-08-17
**Статус:** Детализирующий контракт для AE3 / Laravel / firmware mirror

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.

---

## 1. Цель

Зафиксировать единый контракт защитной логики для production `storage_irrigation_node`
и правила, по которым эта логика должна дублироваться в AE3.

Документ описывает:
- где лежит source of truth для настраиваемых fail-safe guard'ов;
- как frontend сохраняет их в `zone.logic_profile`;
- как backend зеркалирует их в `NodeConfig`;
- какие локальные stop/action правила обязана выполнять прошивка;
- как AE3 обязан дублировать те же guards на своём runtime path;
- как трактуется физический `E-Stop`.

Документ не заменяет:
- `ae3lite.md` как канонический runtime-spec;
- `../02_HARDWARE_FIRMWARE/STORAGE_IRRIGATION_NODE_PROD_SPEC.md` как hardware/firmware-spec;
- `../03_TRANSPORT_MQTT/*` как transport source of truth.

---

## 2. Источники истины

Source of truth для editable guard-настроек:

```text
zone.logic_profile.active_profile.subsystems.diagnostics.execution.fail_safe_guards
```

Firmware mirror:

```text
NodeConfig.fail_safe_guards
```

Инварианты:
- frontend редактирует только `zone.logic_profile`;
- AE3 читает guard-конфиг из compiled runtime bundle;
- firmware guard-конфиг приходит только через `NodeConfig`;
- backend обязан зеркалировать zone-level guard-поля в `NodeConfig` всех `type=irrig` нод зоны;
- direct MQTT publish из AE3 для guard-логики запрещён.

---

## 3. Конфигурационный контракт

### 3.1. Zone logic_profile

Канонические поля:

```json
{
  "subsystems": {
    "diagnostics": {
      "execution": {
        "fail_safe_guards": {
          "clean_fill_min_check_delay_ms": 5000,
          "solution_fill_clean_min_check_delay_ms": 5000,
          "solution_fill_solution_min_check_delay_ms": 60000,
          "solution_topup_clean_min_check_delay_ms": 5000,
          "solution_topup_solution_min_check_delay_ms": 60000,
          "solution_topup_enabled": true,
          "recirculation_stop_on_solution_min": true,
          "irrigation_stop_on_solution_min": true,
          "estop_debounce_ms": 80
        }
      }
    }
  }
}
```

Смысл полей:
- `clean_fill_min_check_delay_ms` — **deprecated для `clean_fill`**: ранее использовался для проверки `level_clean_min`, но при пустом баке давал ложный `clean_fill_source_empty`; поле сохранено в конфиге для совместимости;
- `solution_fill_clean_min_check_delay_ms` — задержка перед проверкой `level_clean_min` после старта `solution_fill`;
- `solution_fill_solution_min_check_delay_ms` — задержка перед leak-check по `level_solution_min` после старта `solution_fill`;
- `solution_topup_clean_min_check_delay_ms` — то же для stage `solution_topup_check` (default = `solution_fill_clean_min_check_delay_ms`);
- `solution_topup_solution_min_check_delay_ms` — leak-check delay для `solution_topup` (default = `solution_fill_solution_min_check_delay_ms`);
- `solution_topup_enabled` — enable автодолива; в runtime_plan также читается из `execution.startup.solution_topup_enabled` (приоритетнее guards). Доменный consumer — `AE3_IRR_LEVEL_SWITCH_EVENT_CONTRACT.md` §7.5;
- `recirculation_stop_on_solution_min` — включать ли stop-guard `prepare_recirculation` по `level_solution_min=0`;
- `irrigation_stop_on_solution_min` — включать ли stop-guard `irrigation` по `level_solution_min=0`;
- `estop_debounce_ms` — debounce физической кнопки `E-Stop`.

### 3.2. NodeConfig mirror

Backend зеркалирует те же значения в `NodeConfig.fail_safe_guards`:

```json
{
  "fail_safe_guards": {
    "clean_fill_min_check_delay_ms": 5000,
    "solution_fill_clean_min_check_delay_ms": 5000,
    "solution_fill_solution_min_check_delay_ms": 60000,
    "recirculation_solution_min_guard_enabled": true,
    "irrigation_solution_min_guard_enabled": true,
    "estop_debounce_ms": 80
  }
}
```

Правила mapping:
- `recirculation_stop_on_solution_min` -> `recirculation_solution_min_guard_enabled`
- `irrigation_stop_on_solution_min` -> `irrigation_solution_min_guard_enabled`

Границы значений:
- `*_delay_ms`: `0..3600000`
- `estop_debounce_ms`: `20..5000`

Если zone-level поле отсутствует:
- backend обязан использовать system defaults / contract defaults;
- firmware не должна домысливать значения вне `NodeConfig` и compile-time defaults.

---

## 4. Локальная логика firmware

### 4.1. Clean fill

Условие активности:
- `valve_clean_fill == ON`

Правила:
1. `clean_fill_min_check_delay_ms` **не применяется** к `clean_fill`: пока бак наполняется,
   `level_clean_min` может оставаться неактивным до подъёма уровня; ранняя проверка min давала
   ложный `clean_fill_source_empty` и цикл ON/OFF клапана. Пустой источник определяется через
   AE3 timeout/retry (`clean_fill_timeout_sec`, `clean_fill_retry_cycles`).
2. Если `level_clean_max == 1`, прошивка обязана:
   - выключить `valve_clean_fill`;
   - опубликовать `clean_fill_completed`.

### 4.2. Solution fill

Условие активности:
- `pump_main == ON`
- `valve_clean_supply == ON`
- `valve_solution_fill == ON`

Правила:
1. После `solution_fill_clean_min_check_delay_ms` прошивка обязана проверять `level_clean_min`
   на каждом fail-safe scan до terminal event.
2. Если `level_clean_min == 0`, прошивка обязана:
   - выключить `pump_main`, `valve_clean_supply`, `valve_solution_fill`;
   - опубликовать `solution_fill_source_empty`.
3. После `solution_fill_solution_min_check_delay_ms` прошивка обязана проверять `level_solution_min`
   на каждом fail-safe scan до terminal event.
4. Если `level_solution_min == 0`, прошивка обязана:
   - выключить `pump_main`, `valve_clean_supply`, `valve_solution_fill`;
   - опубликовать `solution_fill_leak_detected`.
5. Если `level_solution_max == 1`, прошивка обязана:
   - выключить `pump_main`, `valve_clean_supply`, `valve_solution_fill`;
   - опубликовать `solution_fill_completed`.
6. Любой firmware terminal stop для `solution_fill` обязан снять активный stage-timeout guard
   этого stage, чтобы после `completed/source_empty/leak_detected` не появился поздний
   ложный `solution_fill_timeout`.

### 4.3. Prepare recirculation

Условие активности:
- `pump_main == ON`
- `valve_solution_supply == ON`
- `valve_solution_fill == ON`

Если `recirculation_solution_min_guard_enabled == true` и `level_solution_min == 0`,
прошивка обязана:
- выключить `pump_main`, `valve_solution_supply`, `valve_solution_fill`;
- снять активный stage-timeout guard `prepare_recirculation`;
- опубликовать `recirculation_solution_low`.

### 4.4. Irrigation

Условие активности (`storage_irrigation_node_is_irrigation_active_locked`):
- `valve_solution_supply == ON`
- `valve_irrigation == ON`
- насос **не** обязателен: после `pump_main/run_pump {duration_ms}` DONE насос гаснет, сифон/клапаны остаются OPEN до `irrigation_stop` или irrigation stage-guard.

Default AE3 `irrigation_start`: latched `set_relay true` на клапанах + timed `run_pump` на `pump_main`. Прошивка auto-arm'ит irrigation stage-guard на `fail_safe_guards.irrigation_timeout_ms` (default 600000) при открытии `valve_irrigation` без явного `timeout_ms/stage`. Уже взведённый потолок **не** укорачивается последующим `run_pump` (иначе `irrigation_check` упрётся в окно ~5 с). Явный `timeout_ms/stage` на `pump_main` перевзводит guard.

Если `irrigation_solution_min_guard_enabled == true` и `level_solution_min == 0`,
прошивка обязана:
- выключить `pump_main`, `valve_solution_supply`, `valve_irrigation`;
- снять активный stage-timeout guard `irrigation`, если такой guard был arm'нут;
- опубликовать `irrigation_solution_low`.

### 4.5. Physical E-Stop

Аппаратный контракт firmware:
- выделенный вход `GPIO15` (`STORAGE_IRRIGATION_NODE_ESTOP_GPIO`);
- `active_low=true`;
- `pull-up`;
- `debounce_ms` берётся из `fail_safe_guards.estop_debounce_ms`.
- **Hardware caveat:** `GPIO15` — strapping pin ESP32; зажатый E-Stop (`LOW`) при
  power-on/reset может сорвать boot — не держать кнопку нажатой при старте.

Семантика:
- пока кнопка нажата, нода обязана удерживать все 6 актуаторов в `OFF`;
- обесточивание выполняется прямым GPIO safe-OFF и не отменяется таймаутом `g_actuator_mutex`.
  Если locked-path (snapshot, pause guards, `pump_driver` sync, событие) не успел взять мьютекс,
  нода логирует сбой, оставляет защёлку и повторяет bookkeeping. Событие `emergency_stop_activated`
  публикуется на фронт нажатия, даже если bookkeeping отложен;
- пока защёлка активна (кнопка нажата или bookkeeping отпускания ещё не завершён), MQTT
  `set_relay {state:true}` для actuator-каналов отклоняется
  immediate terminal response `ERROR` + `error_code=estop_active`;
- MQTT `set_relay {state:false}` остаётся разрешённым как fail-safe stop-команда;
- на фронт нажатия нода публикует `emergency_stop_activated`;
- после отпускания актуаторы **остаются OFF**; snapshot до нажатия **не** восстанавливается;
- stage-timeout guards disarm'ятся (не resume с оставшимся timeout);
- release не публикует отдельный domain event по умолчанию — AE3 видит
  `emergency_stop_activated` и обязан fail-closed, даже если probe совпал с expected ON.

---

## 5. Контракт дублирования в AE3

AE3 обязан дублировать те же stop-решения на уровне runtime state machine.

Это означает:
- channel-level и aggregate node events могут ускорять реакцию;
- но даже без них AE3 должен уметь прийти к тем же stop/outcome через DB-first reconcile.

### 5.1. Что именно должен дублировать AE3

AE3 обязан знать те же guard-конфиги (кроме `clean_fill_min_check_delay_ms` — для `clean_fill` не применяется):
- `solution_fill_clean_min_check_delay_ms`
- `solution_fill_solution_min_check_delay_ms`
- `solution_topup_clean_min_check_delay_ms`
- `solution_topup_solution_min_check_delay_ms`
- `solution_topup_enabled` (runtime_plan; source `startup` / `fail_safe_guards`)
- `recirculation_stop_on_solution_min`
- `irrigation_stop_on_solution_min`

AE3 обязан применять те же бизнес-решения:
- `clean_fill_completed` (production)
- `clean_fill_source_empty` (**legacy/compat**; production-нода обычно не публикует — AE3 timeout/retry)
- `solution_fill_source_empty`
- `solution_fill_leak_detected`
- `solution_fill_completed`
- `solution_topup_source_empty` / `solution_topup_leak_detected` (AE3 handler path; см. LEVEL_SWITCH §7.5)
- `recirculation_solution_low`
- `irrigation_solution_low`
- `emergency_stop_activated`

### 5.2. Допустимое использование node events

Node events разрешено использовать как:
- fast-path wake-up;
- explainability / timeline сигнал;
- shortcut для раннего reconcile.

Node events запрещено использовать как единственный source of truth для:
- terminal transition без DB confirmation;
- mutation `zone_workflow_state`;
- обхода `commands` / `telemetry_last` / `zone_events` reconcile;
- direct MQTT-side effects.

### 5.3. Каноническое поведение AE3

После получения `LEVEL_SWITCH_CHANGED` или guard-event AE3 обязан:
1. перечитать read-model зоны;
2. подтвердить, что stage всё ещё активен;
3. подтвердить состояние релевантных датчиков/событий;
4. выполнить тот же fail-closed outcome, который выполнила бы firmware.

Примеры:
- если runtime видит, что `solution_fill` активен, прошло окно `solution_fill_clean_min_check_delay_ms`,
  а `level_clean_min` подтверждённо `0`, AE3 обязан трактовать stage как fail-closed источник пустой воды;
- если runtime видит `prepare_recirculation` и `level_solution_min=0` при включённом guard,
  AE3 обязан остановить recirculation (`prepare_recirculation_solution_low_stop`), снять
  no-effect correction block и перейти в `startup` для обычной подготовки раствора
  (не terminal fail);
- если runtime получает `clean_fill_source_empty` (legacy/compat event; production-нода обычно
  не публикует), он обязан идти в `clean_fill_retry_stop`, увеличить `clean_fill_cycle` и после
  исчерпания лимита `1 + runtime.clean_fill_retry_cycles` завершить stage через terminal
  `clean_fill_source_empty_stop` (тот же лимит, что и для AE3 timeout-retry);
- если runtime получает `emergency_stop_activated`, он обязан завершить stage
  fail-closed (`error_code=emergency_stop_activated`). Probe `irr_state` допустим
  только как диагностика фактического hardware; совпадение с expected ON **не**
  продолжает stage (firmware после отпускания E-Stop актуаторы не поднимает).

### 5.4. Manual mode на активном flow-path (PR7)

Когда `control_mode in (manual, semi)` и `semi_allows_active_flow=false` (default) на check-stage с активным flow-path
(`clean_fill_check`, `solution_fill_check`, `prepare_recirculation_check`, `irrigation_check`, `irrigation_recovery_check`):

1. AE3 обязан выполнить stop-план stage через history-logger (без прямого MQTT).
2. После terminal `DONE` stop-команд — probe `irr_state` с ожидаемым OFF-снимком.
3. При успехе — transition в `manual_hold` + zone_event `CONTROL_MODE_FLOW_STOPPED`.
4. При провале stop/probe — zone_event `FLOW_STOP_FAILED_HARDWARE_MAY_BE_ACTIVE`, critical biz-alert, terminal fail `ae3_flow_stop_unconfirmed`.
5. Publish-only HTTP accept, пустой snapshot и пропущенный probe не являются подтверждённым OFF. Ошибка загрузки адресов (`actuators_load_failed`) оставляет неопределённость и тот же critical alert; terminal `failed` сам по себе safe не означает. Ошибка одного узла не отменяет stop-попытку на остальных известных каналах.
5. Выход из `manual_hold`: `control_mode=auto` → возврат в сохранённый check-stage; operator manual step → тот же return-stage.

`startup` в manual без активного fill **не** считается flow-path: допустим poll до выбора operator action.

### 5.5. Гарантии stop-команд (PR7)

- `prepare_recirc_window` и аналогичные rollover-path **не глотают** ошибки stop-команд: используется `ensure_flow_stopped`.
- `startup_recovery_correction_interrupted` при dose-step (`corr_dose_*`, `corr_wait_*`)
  **не** эскалирует critical сразу: ставит `AE_CORRECTION_INTERRUPT_PENDING_VERIFY`
  + warning `biz_ae3_correction_interrupt_pending_verify`, ждёт online узлов и свежий
  `IRR_STATE_SNAPSHOT`. При OFF-снимке stage → `AE_CORRECTION_INTERRUPT_HARDWARE_SAFE`
  и (для `irrigation_start`) optional auto-replay intent
  (`AE_CORRECTION_INTERRUPT_REPLAY_IRRIGATION`, default off). Critical
  `FLOW_STOP_FAILED_HARDWARE_MAY_BE_ACTIVE` — только если после grace актуаторы ON
  или состояние не подтверждено.
- **v1 heuristic fallback:** если dose-step, но deferred verify недоступен — fail-closed
  эвристика по `corr_step` (см. `emit_correction_interrupted_hardware_risk`).
  Отдельный probe дозирующего EC/pH pump через telemetry — planned.

---

## 6. Event contract

Aggregate event-топик:

```text
hydro/{gh}/{zone}/{node}/storage_state/event
```

Коды:
- `clean_fill_completed`
- `solution_fill_source_empty`
- `solution_fill_leak_detected`
- `solution_fill_completed`
- `recirculation_solution_low`
- `irrigation_solution_low`
- `solution_fill_timeout`
- `prepare_recirculation_timeout`
- `emergency_stop_activated`

Channel-level event-топики:

```text
hydro/{gh}/{zone}/{node}/{level_channel}/event
```

Код:
- `level_switch_changed`

---

## 7. Laravel / frontend obligations

Laravel обязан:
1. сохранять editable guard-настройки в `zone.logic_profile`;
2. после изменения `zone.logic_profile` репаблишить `NodeConfig` всех `irrig`-нод зоны;
3. не публиковать device-команды напрямую в MQTT;
4. сохранять совместимость поля `subsystems.irrigation.safety.stop_on_solution_min`
   как fallback для irrigation guard, пока UI/runtime полностью не опираются только на `fail_safe_guards`.

Frontend обязан:
1. редактировать guard-поля только через UI automation profile;
2. явно показывать, что это fail-safe настройки водного контура;
3. не писать firmware mirror напрямую в `NodeConfig`.

---

## 7a. IRR state probe backoff (resilient probing для polling-stages)

`irrigation_check` и `irrigation_recovery_check` опрашивают IRR-ноду каждые
`level_poll_interval_sec` через `_probe_irr_state` (`storage_state` команда +
ожидание `IRR_STATE_SNAPSHOT` zone_event). На реальном железе нода может быть
временно недоступна (Wi-Fi/MQTT hiccup, reboot ESP32, OTA, кратковременный
power-glitch). Жёсткий fail-closed на каждом poll-итерации без backoff
приводит к ложным `irrigation_start` failure'ам и преждевременной эскалации
recovery, тогда как нода восстановится через 5-15 секунд.

### 7a.1. Backoff контракт

`BaseStageHandler._probe_irr_state_with_backoff()` оборачивает probe и
действует так:

1. **Pre-probe liveness check** (вариант C). Перед публикацией
   `storage_state` команды читается `nodes.status` и `nodes.last_heartbeat_at`
   через `runtime_monitor.read_node_liveness(node_uid)`. Если нода
   `status='offline'` или `heartbeat_age_sec >
   _IRR_PROBE_NODE_UNREACHABLE_HEARTBEAT_AGE_SEC` (по умолчанию 30 s) —
   probe пропускается, инкрементируется streak, возвращается
   `StageOutcome(kind="poll")`. Экономит HL roundtrip и MQTT публикацию.
2. **Resilient probe** (вариант B). Если нода кажется живой — выполняется
   обычный `_probe_irr_state`. На `irr_state_unavailable` или
   `irr_state_stale` `TaskExecutionError` НЕ пробрасывается: streak
   инкрементируется, эмитится zone-event `IRR_STATE_PROBE_DEFERRED`,
   возвращается `poll`.
3. **Streak limit / fail-closed**. При достижении
   `_IRR_PROBE_FAILURE_STREAK_LIMIT` (по умолчанию 5 подряд идущих
   deferred probes) handler возвращает `exhausted_outcome` (для
   `irrigation_check` — `transition: irrigation_stop_to_recovery`, для
   `irrigation_recovery_check` — `fail:
   irrigation_recovery_probe_exhausted`). Эмитится
   `IRR_STATE_PROBE_STREAK_EXHAUSTED` zone-event и
   `biz_irr_probe_streak_exhausted` alert (severity `warning`).
4. **Reset streak**. После успешного probe `ae_tasks.irr_probe_failure_streak`
   обнуляется (UPDATE с `WHERE streak <> 0`, чтобы не плодить лишние UPDATE).
5. **Hardware mismatch — без backoff**. `irr_state_mismatch` (snapshot
   получен, но valve/pump state не совпадает с `expected`) пробрасывается
   как TaskExecutionError немедленно. Это safety boundary: расхождение
   физического состояния — не transient ошибка, а потенциально опасное
   состояние, требующее fail-closed.

### 7a.2. Где применяется

| Stage | Backoff | Exhausted outcome |
|-------|---------|-------------------|
| `irrigation_check` | да | `transition: irrigation_stop_to_recovery` |
| `irrigation_recovery_check` | да | `fail: irrigation_recovery_probe_exhausted` |
| `startup`, `clean_fill`, `solution_fill`, `prepare_recirc`, `correction` | нет (strict `_probe_irr_state`) | TaskExecutionError fail-closed |

Полив (poll-based stages) работает в режиме deferred backoff. Setup-stages
(fill / startup / correction-window) сохраняют строгое поведение — там
nodes уже должны быть available, transient failure даёт реальные диагнозы,
а скрытие через streak усложнило бы расследование.

### 7a.3. Поля и события

- `ae_tasks.irr_probe_failure_streak` — счётчик подряд идущих deferred
  probes. Сбрасывается при успехе.
- `IRR_STATE_PROBE_DEFERRED` — zone-event на каждый отложенный probe;
  payload `{stage, workflow_phase, reason, streak, streak_limit, expected,
  node_uid, node_status, heartbeat_age_sec}`.
- `IRR_STATE_PROBE_STREAK_EXHAUSTED` — zone-event при достижении лимита.
- `biz_irr_probe_streak_exhausted` — biz alert (severity `warning`).

`reason` принимает значения: `node_unreachable`, `irr_state_unavailable`,
`irr_state_stale`.

### 7a.4. Heuristic detection node reboot

При классификации probe failure как `mismatch` runtime дополнительно
проверяет паттерн boot defaults: если **все** ожидаемые truthy ключи
(`valve_*=True`, `pump_*=True`) в snapshot стали `False` — это типичный
result после ESP32 reset / firmware fail-safe (watchdog, brownout) /
сработавшего firmware-side guard, который сбрасывает всё в OFF.

В этом случае перед `raise TaskExecutionError("irr_state_mismatch", ...)`
эмитится диагностический zone-event `NODE_REBOOT_DETECTED` с payload:

```json
{
  "stage": "...",
  "workflow_phase": "...",
  "node_uid": "...",
  "expected": {...},
  "snapshot": {...},
  "diverged_keys": ["valve_irrigation", "valve_solution_supply", "pump_main"],
  "detection_reason": "all_expected_truthy_diverged_to_false",
  "node_status": "online|offline|null",
  "heartbeat_age_sec": 0.5,
  "last_seen_age_sec": 0.5,
  "irr_probe_failure_streak": 4
}
```

Detection **не подавляет** последующий fail-closed — это диагностический
сигнал для post-mortem. `irr_state_mismatch` остаётся safety boundary
(см. §7a.1). Эвристика false-positive-safe: partial divergence (только
часть ключей) НЕ считается reboot и не эмитит event.

Если detection срабатывает часто (Grafana counter / log signal) —
индикатор нестабильности firmware: brownout, недостаток питания,
короткий watchdog, либо OTA не завершилась чисто. Действия —
проверить ESP32 boot-логи (`rst:0x...` reason).

---

## 8. Инварианты и fail-closed

1. Firmware и AE3 обязаны останавливаться в одну и ту же безопасную сторону: `OFF`, а не retry-first.
2. При расхождении `NodeConfig` и runtime bundle source of truth остаётся у `zone.logic_profile`,
   а backend обязан как можно быстрее переиздать mirror.
3. `E-Stop` всегда имеет приоритет над обычными workflow-stage и correction-переходами.
4. Отпускание `E-Stop` не отменяет общую обязанность AE3 перепроверить read-model до продолжения логики.
5. Новые event-коды и config-поля не должны ломать защищённый pipeline
   `ESP32 -> MQTT -> Python -> PostgreSQL -> Laravel -> Vue`.
6. `irr_state_mismatch` — safety boundary, не оборачивается probe backoff'ом
   (см. §7a). `irr_state_unavailable` / `irr_state_stale` в polling-стейджах
   допускают отложенный retry до `_IRR_PROBE_FAILURE_STREAK_LIMIT`, после
   чего обязательно эскалируются (recovery transition или fail-closed).


## Операторский E-STOP (исправление 2026-11-16)

`POST /api/zones/{id}/estop` сначала фиксирует независимую операторскую защёлку
в `zone_events` (`source=operator`, `channel=storage_state`), затем через HL
посылает `enter_safe_mode` на `system` каждого actuator-узла зоны. Новая команда
добавляет вход в уже существующий firmware safe_mode; HMAC, ts, cmd_id и топики
Protocol2.0 прежние. Firmware ставит gate до вызова зарегистрированного actuator
OFF callback и отмены очередей. Повторный stop и OFF разрешены; ON блокируется.
Нет callback/ошибка OFF — ERROR, не DONE. Старые прошивки вернут unsupported:
такой узел нельзя считать остановленным без обновления прошивки/аппаратной проверки.

HL отвергает ON при операторской защёлке для всех principals, включая AE.
На DB-error admission — fail-closed; OFF/enter_safe_mode доступны. AE listener
принимает operator activation и будит обычный reconcile; flow handlers видят
storage_state event. Нода не исполняет накопленные ON в safe_mode.

`data.estop.active` подтверждает защёлку, не физический OFF. `stop_status`:
`pending` до terminal DONE от всех узлов, `confirmed` только при всех DONE,
`failed` при отправке/terminal error. HTTP200 подтверждает принятие запроса.
Release требует причины и отсутствия активных AE tasks/lease; он посылает
существующий `exit_safe_mode`, не восстанавливает выходы, оставляет физический
E-STOP независимым. `release_status` отдельно показывает подтверждение команды.

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.

Операторская активация публикует `ae_zone_event` через PostgreSQL NOTIFY в той
же транзакции, что и защёлка; доставка происходит после commit. Reconnect replay
AE3 включает operator `EMERGENCY_STOP_ACTIVATED`. Защёлки физических узлов
учитываются независимо по `node_uid`: отпускание одного узла или операторского
стопа не скрывает активный стоп другого узла. Release также блокируется активным
climate tick/lease теплицы. Истёкший greenhouse lease нельзя продлить прежнему
владельцу: требуется новое получение lease в очередном tick.

## H06 · Контракт программного запрета на стенде

Обновлять схему Laravel, роли, history-logger, API и Vue совместно при остановленной
публикации команд. Операторские события и физические входы сохраняются раздельно
в `zone_estop_sources`. Потеря истории не снимает запрет. Для неизвестного входа
нужна сверка на месте. Версия операции в API — идентификатор события оператора.

| Условие | Решение сервера и интерфейса |
|---|---|
| Операторский STOP, в том числе повтор | Зафиксировать новый запрет и набор узлов с отдельными cmd_id до отправки. Отменить прежнюю попытку снятия. |
| Нет адресатов, состав неизвестен либо изменился | Не подтверждать доставку и не начинать сброс. Сверить конфигурацию и повторить STOP. |
| ACK, SENT, часть DONE или нет ответа | Запрет сохраняется. Показать узлы без DONE. Ошибка и неподдерживаемая прошивка дают failed. |
| Все ожидаемые команды завершены DONE | Подтверждена только команда. Физическое состояние требует обратной связи. |
| Местное срабатывание | Блокировать включения. Отпускание относится только к своему входу. После срабатывания требуется отдельный операторский сброс. |
| Запрос снятия | Нужны причина, stop_event_id подтверждённой остановки, свободная автоматика, отсутствие активных местных входов и неизменный набор узлов. Зафиксировать EMERGENCY_STOP_RELEASE_REQUESTED. |
| Ожидание снятия | Запрет остаётся. Только exit_safe_mode с зарезервированной парой node_uid и cmd_id на system может пройти для этой операции. Повтор безопасного STOP доступен. |
| Отдельное подтверждение снятия | POST release с confirm_release_id текущей операции после всех DONE. Снова проверить состав, местные входы, версию и занятость AE3. Только тогда записать EMERGENCY_STOP_RELEASED. Команды включения не посылать. |
| Новое срабатывание или устаревший ответ | Старое подтверждение не снимает новый запрет. Требуется новая остановка и сверка. |
| Нет доступа к состоянию | Отказ во включении. HL сохраняет доступность безопасного выключения и чтения. |

До H02, H07–H08 и H12 этот контракт ограничен серверной частью. Нумерация
событий сервера не устанавливает порядок входов на устройстве. Защита от старых
пакетов после перезагрузки, независимая отсечка, допустимые сроки и отдельное
разрешение на новый технологический цикл требуют собственной приёмки.

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.

## H12 · Доставка операторского STOP

Laravel в одной транзакции фиксирует событие, состояние запрета и по одной
команде на каждый известный исполнительный узел, включая отключённые от сети.
Ответ API может вернуть pending до первой публикации. После commit доставкой
владеет history-logger. Пропущенное уведомление или остановка PHP не отменяют
задания. При смене операции либо привязки узла старое задание утрачивает силу.
Авария между MQTT и записью SENT допускает повтор только того же безопасного
STOP с тем же cmd_id. После ошибки отправки оператор сверяет оборудование и
повторяет STOP. Запрос снятия остаётся отдельной операцией без фоновых повторов.

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.
