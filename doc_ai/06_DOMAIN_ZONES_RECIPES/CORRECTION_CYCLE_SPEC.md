# CORRECTION_CYCLE_SPEC.md
# Спецификация циклов коррекции раствора

Документ описывает state machine, режимы коррекции и логику управления измерением pH/EC с учетом необходимости наличия потока раствора.

**Дата создания:** 2026-02-14
**Дата обновления:** 2026-10-12 (command admission/reconciliation; terminal chemistry outcome; PID-deadband parity; bounded irrigation component budget)
**Статус:** Канонический контракт AE3-Lite correction pipeline

---

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.

---

Актуализация authority / AE3 (2026-03-24):
- команды к нодам идут только через `history-logger /commands`;
- запуск цикла автоматики выполняется через `POST /zones/{id}/start-cycle`;
- runtime-резолв target/config выполняется через SQL read-model (effective-targets API не используется в runtime path).

### Authority matrix (correction / PID, 2026-07-20)

| Параметр | Source of truth |
|----------|-----------------|
| target pH/EC | recipe phase only |
| kp/ki/kd, dead/close/far zones | `zone.pid.{ph,ec}` |
| min_interval_sec, max_dose_ml, **max_integral**, derivative_filter_alpha, observe | `zone.correction.controllers.*` |
| process gains, transport_delay, settle | `zone.process_calibration.*` |
| per-component EC gains | `zone.process_calibration.*.ec_component_gains.{calcium\|magnesium\|npk\|micro}` |
| min/max_dose_ms, ml_per_sec | pump_calibration |
| dilute-on-overshoot (recirc) | `zone.correction.recirc.ec_overshoot_dilute_*` |

- `targets.*.controller` в effective-targets — **не** AE3 authority;
- discard дозы (`below_min_dose_ms`, saturation clamp, sensor OOB) ≠
  `CORRECTION_SKIPPED_DEAD_ZONE` (gap внутри deadband / нет needs_*);
- dead code `DosePlan.deferred_action` / `CORRECTION_ACTION_DEFERRED` удалён
  из planner/handler (исторические UI labels событий могут оставаться).

### Sequential nutrient correction (канон, 2026-07-22)

| Фаза | Химия | Примечание |
|------|-------|------------|
| `solution_fill` | **только calcium** (`pump_b`) | **без pH**; после water-baseline |
| `prepare_recirculation` / `tank_recirc` | `Ca → pH → Mg → pH → NPK → pH → Micro → финальный pH` | interleaved pipeline, не batch multi одного gap |
| `irrigation` | **pH + EC** (один компонент: `calcium`\|`npk`) | `irrigation.execution.irrigation_ec_component`; Mg/Micro на поливе запрещены |
| post-irrigation | **нет** nutrient recovery | убраны `irrig_recirc` / `irrigation_recovery_*` chemistry |

**Water baseline:** при старте набора — стабильный замер EC/pH чистой воды →
`nutrient_budget = target_ec − water_ec` → кумулятивные `T_*` по recipe ratios
(см. `EFFECTIVE_TARGETS_SPEC.md` §9). Persist: `zone_prepare_baselines` + `ae_tasks.corr_*`.

**Dilute (recirc):** при `current_ec > T_step * (1 + ec_overshoot_dilute_pct/100)` —
импульс чистой воды через `valve_clean_supply` (`recirc.dilute_*`), затем continue
текущего шага pipeline. EC PID вверх-only: overshoot лечится **только dilute**, не «доза вниз».

**Actuators (канон):** `pump_a=npk`, `pump_b=calcium`, `pump_c=magnesium`, `pump_d=micro`,
`pump_acid`/`pump_base` для pH.

**PID invariants:** gap = `T_step − current_ec`; reset I на смене компонента/dilute;
freeze EC на pH-gate; per-component gains; fill_ca → recirc_ca **без** reset I.
Детали — `PID_CONFIG_REFERENCE.md` §11.

Актуализация day/night (2026-04-13; уточнено 2026-07-22):
- полный `target_ec` / night override остаётся recipe-owned; prepare больше **не** масштабируется через `npk_ec_share`;
- cumulative `T_*` пересчитываются от `(target_ec_effective − water_ec) × ratios` при night override;
- legacy поля `target_ec_prepare` / `npk_ec_share` — **deprecated / removed as prepare owner** (см. `EFFECTIVE_TARGETS_SPEC.md` §9);
- `build_dose_plan` / `is_within_tolerance` / `_targets_reached` обязаны использовать active pipeline step target (`T_step`), не сырой `runtime["target_ec"]`.

Актуализация AE3 in-flow correction (2026-03-15):
- correction decision больше не строится по одному `telemetry_last` sample;
- для `EC` и `pH` используется модель `dose -> hold -> observe -> decide`;
- окно наблюдения собирается из `telemetry_samples`, а не из одного текущего значения;
- на входе в correction-window planner может одновременно определить потребность и в `EC`, и в `pH`;
- выполнение доз остаётся последовательным: между `EC` и `pH` обязателен повторный `observe-step`;
- если planner видит одновременно `EC` и `pH`, обе потребности остаются в одном correction-window и не требуют повторного входа parent-stage;
- `3` consecutive `no-effect` для одного `pid_type` дают alert и fail-closed ветку correction window;
- обычные correction attempts и `no-effect` attempts — независимые лимиты.

Актуализация partial EC batch failure MVP (2026-07-09; scope сужен 2026-07-22):
- `multi_parallel` / legacy `multi_sequential` batch одного gap — только если явно нужен внутри одного компонента (обычно single pump per component);
- prepare/recirc канон — **pipeline FSM** (один активный компонент / pH-gate за шаг), не batch split полного gap;
- при ошибке компонента `N` после успешных `0..N-1` в batch-режиме эмитится `EC_BATCH_PARTIAL_FAILURE` (`status=degraded`), correction window закрывается fail-closed;
- метрика `ae3_correction_ec_batch_partial_failure_total{mode=...}`;
- auto-enqueue post-irrigation recovery — **удалён из канона** (chemistry recovery removed; см. §3.7 / §9.6).

Observability (UI/Grafana, 2026-07-09):
- панель «Коррекция / дозирование» в AutomationObservabilityPanel показывает причину пропуска дозы, шаг `corr_step`, последнюю дозу и `targets_in_tolerance` / `workflow_ready`;
- `latest_skip` / readiness фильтруются по `task_id` активной задачи и TTL (~30 мин); карточка не открывается на idle только из‑за старых событий;
- приоритет причины: hard-fail skip → активное дозирование → `control_mode` → soft skip;
- Grafana dashboard `automation-engine` — rate/sum для `dose_clamped`, `observe_out_of_bounds`, `no_effect`, `estop_interrupt`, `control_mode_blocked`, `ec_batch_partial_failure`.

---

## 1. Проблема и решение

### 1.1. Проблема

**Измерения pH и EC достоверны только при наличии потока раствора через датчики.**

Без потока:
- Датчики измеряют стоячий раствор
- Показания могут быть неточными
- Стратификация раствора в баке
- Коррекция на основе таких данных приводит к ошибкам

### 1.2. Решение

**Ноды pH и EC работают в двух режимах:**

1. **IDLE (ожидание)** — без активации
   - Отправляют только heartbeat и LWT
   - НЕ отправляют telemetry сенсоров
   - НЕ принимают команды коррекции

2. **ACTIVE (активный)** — после активации
   - Сразу начинают отправлять telemetry
   - После стабилизации разрешают коррекцию
   - Automation-engine управляет активацией

**Активация нод происходит когда:**
- Включается поток раствора (pump_in или circulation_pump)
- Начинается режим коррекции

**Деактивация нод происходит когда:**
- Поток останавливается
- Режим коррекции завершен

---

## 2. State Machine зоны коррекции

### 2.1. Состояния (Zone Correction States)

```
┌──────────────┐
│   IDLE       │  ◄─── Начальное состояние
│              │       Нет потока, датчики неактивны
└──────┬───────┘
       │ start_tank_fill
       │
       ▼
┌──────────────┐
│ TANK_FILLING │  ◄─── solution_fill: water baseline → только Ca (`pump_b`)
│              │       Поток активен; pH на fill запрещён
└──────┬───────┘
       │ T_ca reached / fill complete
       │
       ▼
┌──────────────┐
│ TANK_RECIRC  │  ◄─── Pipeline Ca→pH→Mg→pH→NPK→pH→Micro→финальный pH
│              │       (+ dilute-on-overshoot через valve_clean_supply)
└──────┬───────┘
       │ pipeline complete (T_full + final pH)
       │
       ▼
┌──────────────┐
│  READY       │  ◄─── Раствор готов
│              │       Ожидание полива
└──────┬───────┘
       │ start_irrigation
       │
       ▼
┌──────────────┐
│ IRRIGATING   │  ◄─── Полив зоны
│              │       pH + optional EC (`calcium|npk`) в component budget
└──────┬───────┘
       │ irrigation_complete
       │
       ▼
     READY / IDLE
```

> **Legacy:** фаза `IRRIG_RECIRC` / stages `irrigation_recovery_*` удалены из канона
> sequential nutrient (2026-07-22). После полива → `irrigation_stop_to_ready` без
> post-irrigation chemistry.

### 2.2. Описание состояний

| Состояние | Поток | pH/EC активны | Коррекция | Типы корр-и |
|-----------|-------|---------------|-----------|-------------|
| **IDLE** | ❌ Нет | ❌ Нет | ❌ Нет | - |
| **TANK_FILLING** | ✅ Да | ✅ Да (EC) | ✅ Да | только Ca (`pump_b`); без pH |
| **TANK_RECIRC** | ✅ Да | ✅ Да | ✅ Да | pipeline Ca/pH/Mg/pH/NPK/pH/Micro/pH (+ dilute) |
| **READY** | ❌ Нет | ❌ Нет | ❌ Нет | - |
| **IRRIGATING** | ✅ Да | ✅ Да (pH/EC) | конфиг | pH + один EC-компонент (`calcium|npk`) |

### 2.3. События (Triggers)

| Событие | Описание | Откуда |
|---------|----------|--------|
| `start_tank_fill` | Начать набор бака | Laravel dispatch / Manual |
| `start_irrigation` | Начать полив | Laravel dispatch / Manual |
| `targets_achieved` | Целевые значения достигнуты | Automation-engine |
| `targets_not_achieved` | Целевые значения НЕ достигнуты | Automation-engine |
| `need_correction` | Нужна коррекция во время полива | Automation-engine |
| `irrigation_complete` | Полив завершен | Pump node |
| `timeout` | Таймаут режима | Automation-engine |
| `error` | Ошибка (нет данных, нет нод) | Automation-engine |

---

## 3. Режимы коррекции

### 3.0. Базовый runtime-контракт correction sub-machine

Для `EC` и `pH` действует единая семантика:

1. `dose` — отправляется одна доза;
2. `hold` — до `hold_until` новые решения запрещены;
3. `observe` — после `transport_delay_sec` собирается окно samples из `telemetry_samples`;
4. `decide` — по агрегированному отклику (`median`/устойчивое окно), а не по одному sample,
   принимается решение `done / next dose / no-effect / exhausted`.

Обязательные правила:
- `transport_delay_sec` и `settle_sec` берутся из authority-документов `zone.process_calibration.*`;
- runtime phase нормализуется к canonical process-calibration key:
  `tank_filling -> solution_fill`,
  `prepare_recirculation -> tank_recirc`,
  `irrigating -> irrigation`;
- если process calibration отсутствует, новый in-flow correction path идёт fail-closed;
- `zone.correction.payload.resolved_config` считается полным runtime-контрактом:
  если обязательный correction/runtime/tolerance/controller parameter отсутствует,
  correction path идёт fail-closed и не добирает значение из seed/default или
  устаревшие `diagnostics.execution.*`;
- `telemetry_max_age_sec` должен быть согласован с фактической частотой telemetry;
- для production in-flow режима ожидается telemetry cadence порядка `2 сек`;
- если в `corr_check` или `corr_wait_{ec|ph}` telemetry временно stale/unavailable,
  correction path не падает сразу, а перепланирует тот же шаг с retry delay
  `retry.telemetry_stale_retry_sec`;
- если decision-window ещё не готово (`insufficient_samples` / `unstable`) или пришло non-finite значение,
  correction path перепланирует повторную проверку в рамках текущего stage/window
  через `retry.decision_window_retry_sec`, без silent success;
- если correction временно заблокирован по low-water guard, повторная проверка идёт через
  `retry.low_water_retry_sec`;
- retry из `min_interval_sec`, stale telemetry и unready decision-window не образует автономный бесконечный loop:
  correction sub-machine всегда ограничен parent stage deadline, а для `prepare_recirculation`
  ещё и `prepare_recirculation_max_attempts` на уровне окон;
- `EC` и `pH` имеют отдельные `no_effect_count`, отдельные process gains и отдельные observation thresholds.
- В `prepare_recirculation` EC-планирование консервативно: learned `pid_state`
  может улучшать оценку, но не может опускать `EC gain` ниже authoritative
  `process_calibrations.tank_recirc.ec_gain_per_ml` floor.
- если planner одновременно вернул `needs_ec=true` и `needs_ph_{up|down}=true`, runtime обязан сохранить оба действия
  в `CorrectionState`; первым исполняется ближайший шаг sub-machine, а второй остаётся в том же correction-window
  до следующего `corr_check` после обязательного `observe-step`.
- каждый ready `observe` шаг обязан писать zone-event с `baseline_value`, `observed_value`,
  `actual_effect`, `expected_effect`, `threshold_effect` и итогом `is_no_effect`, чтобы
  exhaustion/no-effect диагностика была читаема без ручного анализа telemetry SQL.
- `expected_effect` считается как `effective_process_gain * amount_ml`, где
  `effective_process_gain` — тот же auth⊕learned blend (с clamps / tank_recirc EC floor),
  что использует `CorrectionPlanner` при расчёте дозы. Порог no-effect и sizing дозы
  не должны расходиться по источнику gain.
- Adaptive stats (`pid_state.stats.adaptive`): gain / effectiveness / retention / wave
  observations инкрементируются только при валидном learning update
  (`dose_amount_ml > 0` и `learning_effect > 0`); timing EMA — отдельно (audit B10).
- Integral PID: накопление `gap×dt` только на active measurement ticks; hold/observe
  dead time не раздувает I. При saturation дозы (`gap/gain`, `max_dose_ml`,
  `clamped_to_max_dose_ms`) ΔI тика не персистится (conditional integration).
- runtime PID-тюнинг использует zoned PID-профили из `zone.pid.{ph|ec}`:
  `dead_zone` задаёт deadband, а `zone_coeffs.close|far` выбираются по величине текущего gap
  (`<= close_zone` -> close, `> close_zone` -> far), чтобы далеко от target дозы были грубее,
  а при приближении к target — мягче.
- `zone.pid.*` не содержит target, `max_output` или `min_interval_ms`:
  target берётся только из recipe phase, а дозовые лимиты/интервалы — только из
  `zone.correction.resolved_config.controllers.*`.
- `cycle.phase_overrides`, `cycle.manual_overrides` и `zone.logic_profile` не могут менять
  canonical `target_ph/target_ec` и их windows; runtime допускает из них только execution/config
  параметры, не chemical setpoints.
- correction success (`CorrectionPlanner.is_within_tolerance`, `_targets_reached`) = canonical
  target в controller deadband (`zone.pid.*.dead_zone`, fallback `controllers.*.deadband`);
  достижение pH/EC проверяется симметрично; EC control gap остаётся upward-only, а
  перелёт обрабатывается dilute/safety guards;
- `workflow_ready` (`_workflow_ready_reached`, переходы `*_stop_to_ready`) может быть **строже** correction-success:
  если runtime уже имеет явные `target_*_min/max`, именно они используются как explicit ready band;
- fallback на `prepare_tolerance` для `workflow_ready` допустим только если explicit ready band отсутствует;
- `target_*_min/max` и широкий `prepare_tolerance` не считаются ранним success:
  нижняя граница recipe band не останавливает движение к setpoint.
- события `CORRECTION_COMPLETE`, `CORRECTION_INTERRUPTED_STAGE_COMPLETE` и успешный
  `CORRECTION_SKIPPED_DEAD_ZONE` публикуют явные флаги `targets_in_tolerance` и `workflow_ready`
  (legacy alias `targets_reached` = `workflow_ready` для solution_fill routing).
- `no-effect` определяется по факту наблюдаемой реакции на дозу (`peak_effect` в observe-window),
  а не только по tail-median; это нужно для проточных систем, где отклик может быть волнообразным.
- learned runtime metrics (`gain_ema`, `retention_ema`, `wave_score_ema`, learned timing) сохраняются
  в `pid_state.stats` и переживают рестарт automation-engine.
- recipe `target_*_min/max` — агрономический/ready диапазон, controller deadband —
  единственная граница dose decision, PID reset и chemistry success; hard sensor/safety
  bounds остаются отдельными fail-closed ограничениями;
- persistent stages `solution_fill_check`, `prepare_recirculation_check`,
  `irrigation_check` активируют sensor mode при входе и не публикуют повторный
  `activate_sensor_mode` перед каждой дозой. Реактивация допустима только после
  подтверждённой потери active/telemetry state;
- перед каждым импульсом pH и EC, в том числе внутри пакета компонентов,
  AE3 проверяет принадлежность калибровки каналу, её версию, компонент,
  расход и срок до конца расчётного импульса. Отказ `dose_calibration_invalid`
  до HTTP исключает подачу по устаревшему плану;
- до публикации `dose` gateway требует остаток stage budget не меньше
  `duration_ms + command_poll_margin + stop_reserve`. После публикации stage deadline
  больше не обрывает reconcile: команда ждёт свой terminal poll deadline;
- command poll timeout после publish — fail-closed и запускает fail-safe stop. Только
  pre-publish admission refusal может завершить correction window как исчерпанный budget;
- startup и периодический terminal-command recovery сверяют `accepted` и
  `published_unconfirmed` без terminal status, а также `DONE` dose без маркера
  учёта. Источник результата — `commands`; неизвестный результат не синтезируется.
  Перед отправкой dose в локальном `ae_commands.payload._ae3_dose_context`
  сохраняются PID-контур, направление и рассчитанная длительность hold. Контекст
  не передаётся в MQTT/HL params. Repair восстанавливает `last_dose_at` и hold
  от времени DONE, для EC — также hold pH, не сокращая более новую выдержку.
  `_ae3_dose_accounted=true` записывается только после PID persistence. Для старых
  команд без контекста repair использует доступную `correction.stabilization_sec`;
  историческая точная выдержка по утраченному config не реконструируется.
- rollover рециркуляции сохраняет фазу компонентов и dilute attempts в baseline
  той же task атомарно с очисткой correction и переходом стадии, после проверки
  claim generation. Пауза рециркуляции сохраняет этот же прогресс.
- observe/no-effect и EC→pH feedforward используют подтверждённый объём дозы.
  Компонентный gain применяется одинаково при расчёте дозы и ожидаемого эффекта.
- `ec_pid_frozen` запрещает дозирование, но не исключает включённый EC из
  chemistry outcome. Только явный `irrigation_ec_component=none` задаёт pH-only.

### 3.1. Режим 1: TANK_FILLING (Набор бака)

**Цель:** снять water baseline и во время набора довести EC только calcium-компонентом
до cumulative target `T_ca`. pH на этом этапе не корректируется.

**Последовательность:**
```
1. Automation-engine через History Logger активирует EC sensor mode
2. Automation-engine → MQTT: start pump_in (набор бака)
3. Ожидание стабилизации (60-120 сек, настраиваемо)
4. EC-нода публикует telemetry при активном потоке
5. После стабилизации: stable: true
6. Пока `solution_max` ещё не сработал, AE3 выполняет
   `calcium dose → hold → EC observe → decide` к `T_ca`.
7. Возврат correction в `solution_fill_check` не открывает новый timeout-window:
   - wall-clock deadline = `solution_fill_timeout_sec + solution_fill_correction_slack_sec`
     (аналогично `prepare_recirculation_*`; оба поля из zone correction config,
     slack default `900`);
    - attempt-based exhaustion внутри `solution_fill` не должна останавливать коррекцию раньше времени:
      stage остаётся в одном correction window до этого deadline либо до fail-closed по `no-effect`;
    - fail-closed по `no-effect` в `solution_fill` реализуется как переход в `solution_fill_timeout_stop`,
      а не как silent poll без новой correction window.
8. Когда `solution_max` сработал, fill останавливается и workflow переходит в
   `prepare_recirculation`, где продолжается полный sequential pipeline.
```

**Коррекция:** calcium (`pump_b`) к `T_ca`; pH, Mg, NPK и Micro на fill запрещены.

### 3.2. Режим 2: TANK_RECIRC (Рециркуляция бака)

**Цель:** завершить interleaved pipeline
`Ca → pH → Mg → pH → NPK → pH → Micro → final pH`.

**Последовательность:**
```
1. pH/EC ноды уже активны (из TANK_FILLING)
2. Automation-engine → MQTT: start circulation_pump (рециркуляция)
3. Ожидание стабилизации (30 сек, короче чем при filling)
4. Выполнение одного активного component/pH-gate шага за раз к cumulative `T_*`;
   между дозами обязательны hold и observe.
5. Если targets достигнуты после N timeout-window:
   - → Состояние READY
   - Automation-engine → MQTT: stop circulation_pump
   - Automation-engine → MQTT: deactivate ph_node, ec_node
6. Внутри каждого window используются независимые лимиты `max_ec_correction_attempts` и `max_ph_correction_attempts`
   плюс верхний guard `prepare_recirculation_max_correction_attempts`;
   если верхний guard не задан, runtime использует `max(max_ec_correction_attempts, max_ph_correction_attempts)`,
   но никогда не превышает соответствующие per-PID лимиты
7. Если текущий window исчерпан без достижения targets:
   - остановить recirculation
   - перезапустить следующий window, пока не исчерпан `prepare_recirculation_max_attempts`
   - timeout window ограничивает не только `corr_check`, но и весь активный correction sub-machine;
     при истечении deadline текущий correction window должен быть немедленно прерван
8. Если targets НЕ достигнуты после исчерпания `prepare_recirculation_max_attempts`:
   - → Состояние IDLE (с ошибкой)
   - terminal error: `prepare_recirculation_attempt_limit_reached`
   - alert code: `biz_prepare_recirculation_retry_exhausted`
```

Дополнение по fail-closed:
- если один и тот же `EC` или `pH` contour трижды подряд не даёт наблюдаемого отклика,
  correction window завершается alert-ом `no-effect`;
- `no-effect` не равен обычной недокоррекции: при наличии физического отклика correction может
  продолжаться большим числом малых доз до общего attempt/time limit.

**Макс timeout-window:** 5
**Интервал между попытками:** 2 мин

### 3.3. Режим 3: IRRIGATING (Полив)

**Цель:** выдержать hydraulic duration и, если разрешено, выполнить bounded inline
коррекцию без продления подачи воды ради химии.

1. На входе в stage sensor mode активируется один раз.
2. `pump_main/run_pump` ограничен `duration_sec`; клапаны закрываются штатным stop-path.
3. pH корректируется к recipe setpoint. EC выключен при
   `irrigation_ec_component=none`; иначе разрешён ровно `calcium` или `npk`.
4. EC target для выбранного компонента ограничивается cumulative target из последнего
   совместимого water baseline. Missing/stale baseline или исчерпанный component budget
   блокирует EC, создаёт `IRRIGATION_EC_COMPONENT_BUDGET_EXHAUSTED` и alert; pH может продолжиться.
5. Stage deadline равен `min(duration_sec + correction_slack_sec,
   stage_timeout_sec, 86400)`, с якорем на фактический старт полива. Pump при этом
   не работает дольше `duration_sec`.
6. После hydraulic stop task не запускает новый полив и не переходит в post-irrigation
   recovery. Итог химии фиксируется отдельно как `targets_achieved`,
   `targets_not_achieved` или `unknown`.

### 3.4. Удалённый post-irrigation recovery

Отдельной фазы рециркуляции после полива нет. После `irrigation_check` выполняется
`irrigation_stop_to_ready`. Исторические `irrigation_recovery_*` stages и их timing
параметры не входят в runtime-контракт и не должны возвращаться как способ скрыть
недостижение pH/EC.

---

### 3.5. Ограничения дозы (dose limits)

Контракт ограничений per dose реализован в `backend/services/automation-engine/ae3lite/domain/services/correction_planner.py::_dose_ml_to_ms` и `_resolve_dose_duration`.

**Из `pump_calibration` (zone policy, `system.pump_calibration_policy`):**
- `pump_calibration.max_dose_ms` — **runaway guard** и согласование с firmware: hard cap длительности одной дозы на стороне AE3. Default `60_000` ms (60 с — совпадает с `CORRECTION_NODE_ACTUATOR_MAX_DURATION_MS` / `safe_limits.max_duration_ms` ph_node/ec_node). Если расчётный `duration_ms` больше, длительность **clamps** до cap, а объём пересчитывается: `effective_ml = ml_per_sec * clamped_ms / 1000`. В MQTT-команде `params.ml` = `effective_ml`; в zone events `EC_DOSING` / `PH_CORRECTED` публикуются **оба** поля: `effective_ml` и `requested_ml` (исходный объём до clamp). PID/attempt-логика оперирует `effective_ml`. Для зон с увеличенным NodeConfig cap задайте `max_dose_ms` явно (≤ `_MAX_DURATION_MS_SANITY` history-logger = 300_000).
- `pump_calibration.min_dose_ms` — **нижний порог**. Если расчётный `duration_ms` ниже — доза **discarded** с reason `below_min_dose_ms` (без публикации команды). Это защита от микро-доз ниже физического разрешения насоса.
- **Discard ≠ deadband:** `CORRECTION_SKIPPED_DOSE_DISCARDED` — доза отброшена (ниже min / partial multi-component и т.п.), targets могут оставаться out of tolerance. Runtime **не** эмитит `CORRECTION_SKIPPED_DEAD_ZONE` и **не** завершает окно как `success=True`; вместо этого retry `corr_check` с backoff (`decision_window_retry_sec` или `level_poll_interval_sec` в prepare) и инкрементом `attempt` (включая prepare), плюс clock-touch `last_measurement_at` без commit plan integral.
- **Clamp ≠ discard:** `clamped_to_max_dose_ms` пишется в `dose_clamped_*` и эмитит `CORRECTION_DOSE_CLAMPED` (доза всё ещё уходит). Не маскируется под `CORRECTION_SKIPPED_DOSE_DISCARDED`.
- **True deadband:** `CORRECTION_SKIPPED_DEAD_ZONE` + `success=True` — только когда planner не видит дозы вне deadband **и** нет `dose_discarded_reason`.
- **PID persist timing:** plan updates (`integral` / `prev_*`) персистятся только после подтверждения маршрута дозы (не на flow_hold / discard / cooldown). При dual EC+PH commit I только для controller, чья dose уходит сейчас; peer — clock-touch без ΔI. `last_dose_at` — только после terminal `DONE`.

**Dual calibration (AE3 ↔ firmware) — ops checklist:**
- AE3 планирует `params.ml` по DB `pump_calibrations.ml_per_sec`; ph_node/ec_node исполняют dose по NodeConfig `ml_per_second` и **игнорируют** `params.duration_ms` (если передан).
- `ml_per_sec` в БД **должен совпадать** с `ml_per_second` в NodeConfig actuator channel; иначе фактический объём на ноде расходится с планом AE3.
- Laravel `PublishNodeConfigJob` / apply channel config зеркалит `ml_per_second` → `pump_calibrations` (source `node_config_publish` / `node_channel_config_apply`).
- AE3 runtime: при наличии обоих источников сравнивает значения по `system.pump_calibration_policy.ml_per_sec_mismatch_pct` (default 10%); warn → `PUMP_CALIBRATION_MIRROR_MISMATCH` + metric, fail-closed → `pump_calibration_dual_source_mismatch` (policy flag).
- Per-pump cap: если в calibration actuator задан `max_duration_ms` (зеркало NodeConfig), AE3 берёт `min(zone.max_dose_ms, calibration.max_duration_ms)`. Если зеркала нет, AE3 не планирует импульс длиннее firmware default 60 000 ms, даже когда зонный `max_dose_ms` выше.
- Firmware при превышении cap публикует в ACK `details.duration_limited=true` и фактический `details.duration_ms`.
- После terminal `DONE` correction handler читает `response_details` из batch result (`commands.duration_ms` + ACK-поля) и при `duration_limited` или `actual_duration_ms < planned` пересчитывает `effective_ml = ml_per_sec * actual_duration_ms / 1000` (DB calibration). Без details поведение прежнее: planned `effective_ml`.
- В `EC_DOSING` / `PH_CORRECTED` и `pid_state.last_output_ms` пишутся фактические значения после node feedback.

**Ops checklist (при смене калибровки или NodeConfig):**
1. Обновить `pump_calibrations.ml_per_sec` в БД (Laravel calibrate-pump flow).
2. Перепубликовать NodeConfig с тем же `ml_per_second` на соответствующем actuator channel.
3. Сверить `pump_calibration.max_dose_ms` (zone policy) с `safe_limits.max_duration_ms` в NodeConfig.
4. Smoke: одна тестовая `dose` с известным `ml`, сравнить фактический расход / ACK `details` с ожиданием.

**Из `dosing` / `correction_config`:**
- `solution_volume_l` — **обязателен** (fail-closed) для полноты zone config и UI/metadata (объём бака/контура). Отсутствие или неположительное значение → `PlannerConfigurationError` на этапе build плана. **Не участвует** в PID ml math (`_compute_amount_ml`); доза считается по process gain + controller caps, не как доля от литража.

**Из `controllers.{ec,ph}` (per controller):**
- `controllers.{ec,ph}.max_dose_ml` — controller-level cap per dose в мл (применяется до перевода в ms).
- `controllers.{ec,ph}.min_interval_sec` — минимальный интервал между дозами одного controller'а. Конфигурируемо per controller; типовые production-значения: pH 60–120 с, EC 60–120 с. Прежние комментарии «pH ≥ 20 с, EC ≥ 10 с» устарели — на них не опираться.
- `last_dose_at` в `pid_state` пишется **только после terminal `DONE`** дозирующей команды в correction handler (не на этапе планирования). Timestamp якорится на момент подтверждённого DONE (`utcnow` после успешного `run_batch`), а не на старт tick handler'а. Это предотвращает фантомный cooldown при fail/TIMEOUT дозы и ранний старт `min_interval_sec`.
- `hold_until`, persisted `corr_wait_until` и scheduler `due_at` вычисляются от
  того же terminal-`DONE` якоря. Задержка публикации, ACK и terminal polling не
  сокращает `transport_delay_sec + settle_sec`; правило также применяется к
  sensor-mode stabilization и dilute pulse/settle.
- Plan `integral` / `prev_*` коммитятся в `_finalize_dose_plan_routing` **после** подтверждения dose routing (не до control_mode gate, не при discard/cooldown). Observe finalize трогает только `last_measurement_at` (без ΔI) — эквивалент `accumulate_integral=False`.

**Из `pid_configs.{ec,ph}`:**
- `close_zone` / `far_zone` — зоны PID-коэффициентов. При `far_zone <= close_zone` → `PlannerConfigurationError` на этапе build плана.

**Sanity bounds decision/observation windows (`metric_window_validator`):**
- Единый валидатор: `ae3lite/domain/services/metric_window_validator.py` (используется в `DecisionWindowReader`, `BaseStageHandler._read_target_metric_window` и post-dose `CorrectionObservationReader`).
- pH ∈ `[0, 14]`, EC ∈ `[0, 20]` mS/cm.
- Выход за пределы (error code типа `-1` / `999`, NaN, inf) → reason `sensor_out_of_bounds`, окно не ready, PID-state не обновляется, доза не публикуется.
- Count/slope недостаточно: window дополнительно обязан покрывать
  `decision_window_sec`. Покрытие периодического ряда =
  `last_ts - first_ts + telemetry_period_sec`; future sample с опережением
  runtime clock более 2 секунд не участвует в решении. До готовности handler
  делает bounded retry и не обновляет PID/no-effect state.

**Alert-block retry cap:**
- При `safety.block_on_active_no_effect_alert=true` и активном no-effect alert handler retry'ит `corr_check` с backoff 60 с, но не более `AE_CORRECTION_ALERT_BLOCK_MAX_RETRIES` (default `10`). По исчерпании — terminal fail с кодом `correction_blocked_by_no_effect_alert`.

**No-effect лимит:**
- `3` consecutive `no-effect` для одного `pid_type` → alert + fail-closed correction window. Обычные attempts и `no-effect` attempts считаются отдельно.

### 3.6. `ec_dosing_mode` для EC контура

Параметр `correction_config.ec_dosing_mode` / top-level `ec_dosing_mode` (recipe inject) —
legacy/compat knob. Для two-tank prepare **канон — sequential nutrient pipeline**
(§3.7), а не batch-split одного полного gap на все компоненты.

Допустимые значения (schema):
- `single` (default) — один pump на весь EC контур (legacy / SUBSTRATE без компонентов).
- `multi_sequential` — **deprecated для prepare owner**; допускается только как legacy batch
  последовательности импульсов внутри одного `corr_dose_ec` (не заменяет pipeline FSM).
- `multi_parallel` — gap делится по `ec_component_ratios` и компоненты передаются **одним batch**
  в `SequentialCommandGateway`; gateway исполняет команды последовательно, дожидаясь terminal `DONE`
  каждой команды через `history-logger`. **Fail-closed:** distinct `(node_uid, channel)` per компонент —
  `_assert_distinct_parallel_actuators`.

**`ec_excluded_components` (канон 2026-07-22):**
- `solution_fill`: фактически один компонент `calcium` (planner `active_component=calcium`);
- `tank_recirc` / `prepare_recirculation`: pipeline шагает по компонентам; batch exclude не owner;
- `irrigation`: EC выключен при `irrigation_ec_component=none`; при `calcium|npk`
  разрешён ровно выбранный компонент, Mg/Micro и batch запрещены.

### 3.7. Sequential nutrient pipeline (канон)

```
water baseline → solution_fill(Ca only)
              → prepare_recirc: Ca → pH → Mg → pH → NPK → pH → Micro → final pH
              → ready
irrigation: pH + optional Ca/NPK → stop → ready   (нет post-irrigation recovery)
```

#### 3.7.1. Water baseline и кумулятивные targets

1. На входе в `solution_fill` (чистая вода в solution tank) снять стабильные `water_ec`, `water_ph`.
2. `nutrient_budget = target_ec − water_ec` (fail-closed если `water_ec >= target_ec` / stale / missing).
3. Кумулятивные EC-цели (ratios `r_*` из recipe `ec_component_ratios`, сумма нормализуется к 1.0):

| Символ | Формула | Активный шаг |
|--------|---------|--------------|
| `T_ca` | `water_ec + budget * r_ca` | Ca |
| `T_ca_mg` | `water_ec + budget * (r_ca + r_mg)` | Mg |
| `T_ca_mg_npk` | `water_ec + budget * (r_ca + r_mg + r_npk)` | NPK |
| `T_full` | `water_ec + budget` (= `target_ec`) | Micro |

4. Persist: строка `zone_prepare_baselines` + freeze в `ae_tasks.corr_water_*` /
   `corr_nutrient_budget` / `corr_component_targets_json`. Event: `WATER_BASELINE_CAPTURED`.

#### 3.7.2. `solution_fill` — только calcium

- Активный компонент: `calcium` → actuator `pump_b`.
- pH-дозы на fill **запрещены**.
- EC gap = `T_ca − current_ec` (не полный `target_ec`, не legacy `target_ec_prepare`/`npk_ec_share`).
- После достижения `T_ca` в EC controller deadband → stop fill → `prepare_recirculation`.

#### 3.7.3. `prepare_recirculation` — interleaved pipeline

Порядок шагов (один активный за раз; между EC-компонентом и следующим — обязательный pH-gate):

1. `Ca` → `T_ca`
2. `pH` → recipe `target_ph`
3. `Mg` → `T_ca_mg`
4. `pH`
5. `NPK` → `T_ca_mg_npk` (`pump_a`)
6. `pH`
7. `Micro` → `T_full` (`pump_d`)
8. финальный `pH`

Persistence pipeline: `corr_pipeline_phase`, `corr_active_component`, `corr_ec_pid_frozen`
(см. `DATA_MODEL_REFERENCE.md` §6.11.1 / §6.12). Events: `PIPELINE_STEP_CHANGED`.

#### 3.7.4. Dilute-on-overshoot (только recirc)

Конфиг `zone.correction.recirc` (defaults):

| Key | Default | Смысл |
|-----|---------|--------|
| `ec_overshoot_dilute_pct` | `15` | порог: `current_ec > T_step * (1 + pct/100)` |
| `dilute_pulse_sec` | `10` | длительность импульса чистой воды |
| `dilute_max_attempts` | `3` | max попыток за окно recirc |
| `dilute_settle_sec` | `30` | settle/observe после импульса |

Гидравлика: command plan `recirc_dilute_start/stop` через канал **`valve_clean_supply`**
(из clean tank в solution path). Level guard: при `solution_max` уже ON —
fail-closed / alert `recirc_dilute_blocked_solution_max`.

После dilute: reset EC integral + no_effect counters; продолжить **текущий** pipeline step.
Events: `RECIRC_DILUTE_STARTED` / `RECIRC_DILUTE_COMPLETED`.

#### 3.7.5. Irrigation — inline pH и опциональный EC

- `correction_during_irrigation=false`: target-check/correction не запускаются.
- При `true` pH проверяется всегда; `irrigation_ec_component=calcium|npk` разрешает
  один соответствующий насос, но не разрешает этим reagent закрывать весь full EC gap.
- Для `calcium` effective EC target ограничен `T_ca`, для `npk` — `T_ca_mg_npk`
  из последнего baseline, у которого `T_full` совпадает с текущим recipe target в EC
  deadband. Missing/stale/mismatched baseline и достигнутый component target блокируют
  дальнейшую EC-дозу fail-closed и создают event/alert component-budget exhausted.
- `irrigation_ec_component=none` оставляет коррекцию pH-only.
- Post-irrigation chemistry **удалена**: нет перехода в `irrig_recirc` /
  `irrigation_recovery_*` ради доведения EC/компонентов.
- После полива → `irrigation_stop_to_ready` → `ready`/`idle`.
- Config keys `retry.irrigation_recovery_correction_slack_sec`,
  `diagnostics.execution.irrigation_recovery.*` — **deprecated/removed**
  (см. `AUTOMATION_CONFIG_AUTHORITY.md`).

#### 3.7.6. Actuator resolve (fail-closed)

| Component | Channel |
|-----------|---------|
| npk | `pump_a` |
| calcium | `pump_b` |
| magnesium | `pump_c` |
| micro | `pump_d` |
| ph_down | `pump_acid` |
| ph_up | `pump_base` |

Resolve обязан заполнять `ec_actuators["calcium"]=…` из `pump_calibrations.component`
**или** channel/role map `pump_b`→`calcium`. Missing actuator на активном шаге →
`ae3_ec_actuator_component_unresolved`.

---

## 4. Команды активации/деактивации нод

### 4.1. Команда ACTIVATE (для ph_node, ec_node)

**Topic:** `hydro/{gh}/{zone}/{node}/system/command`

**Payload:**
```json
{
  "cmd": "activate_sensor_mode",
  "params": {
    "stabilization_time_sec": 60  // Время до stable: true
  },
  "cmd_id": "cmd-activate-123",
  "ts": 1710001234,
  "sig": "a1b2c3..."
}
```

**Действия ноды после получения:**
1. Переход в режим ACTIVE
2. Начать отправку telemetry каждые 5 сек
3. В первых сообщениях: `stable: false`
4. Через `stabilization_time_sec`: `stable: true`
5. Разрешить команды дозирования (если есть)

**Telemetry во время активации:**
```json
{
  "metric_type": "PH",
  "value": 5.86,
  "ts": 1710001234,
  "flow_active": true,    // ← поток активен
  "stable": false,        // ← еще не стабилизировалось
  "stabilization_progress_sec": 15  // ← прогресс стабилизации
}
```

После стабилизации:
```json
{
  "metric_type": "PH",
  "value": 5.92,
  "ts": 1710001294,
  "flow_active": true,
  "stable": true,         // ← стабилизировалось!
  "corrections_allowed": true  // ← можно дозировать
}
```

### 4.2. Команда DEACTIVATE

**Topic:** `hydro/{gh}/{zone}/{node}/system/command`

**Payload:**
```json
{
  "cmd": "deactivate_sensor_mode",
  "params": {},
  "cmd_id": "cmd-deactivate-456",
  "ts": 1710002000,
  "sig": "b2c3d4..."
}
```

**Действия ноды после получения:**
1. Переход в режим IDLE
2. Прекратить отправку telemetry сенсоров
3. Отправлять только heartbeat и LWT
4. Игнорировать команды дозирования (если будут)

### 4.3. Новый topic для system команд

Для команд управления режимом (не относятся к каналам):

**Format:** `hydro/{gh}/{zone}/{node}/system/command`

**Примеры:**
- `hydro/gh-1/zn-1/nd-ph-1/system/command`
- `hydro/gh-1/zn-1/nd-ec-1/system/command`

### 4.4. Диаграмма жизненного цикла сенсорной ноды

Визуализация переходов между режимами IDLE и ACTIVE для pH/EC нод:

```
         SENSOR NODE LIFECYCLE (pH/EC nodes)

              ┌────────────────────────┐
              │        IDLE            │
              │                        │
              │ Режим ожидания:        │
              │ • Нет измерений        │
              │ • Нет telemetry        │
              │ • Только heartbeat     │
              │ • LWT активен          │
              └───────────┬────────────┘
                          │
                          │ activate_sensor_mode
                          │ {stabilization_time_sec: 90}
                          │
                          ▼
              ┌────────────────────────┐
              │       ACTIVE           │
              │                        │
              │ ┌────────────────────┐ │
              │ │  Stabilizing       │ │
              │ │  (0-90 sec)        │ │
              │ │                    │ │
              │ │  • Измерения ON    │ │
              │ │  • Telemetry ON    │ │
              │ │  • flow_active:    │ │
              │ │    true            │ │
              │ │  • stable: false   │ │
              │ │  • corrections_    │ │
              │ │    allowed: false  │ │
              │ │                    │ │
              │ │  Прогресс:         │ │
              │ │  stabilization_    │ │
              │ │  progress_sec:     │ │
              │ │  0→15→30→60→90     │ │
              │ └──────┬─────────────┘ │
              │         │               │
              │         │ Время прошло  │
              │         │ (90 sec)      │
              │         │               │
              │         ▼               │
              │ ┌────────────────────┐ │
              │ │  Stable & Ready    │ │
              │ │  for corrections   │ │
              │ │                    │ │
              │ │  • Измерения ON    │ │
              │ │  • Telemetry ON    │ │
              │ │  • flow_active:    │ │
              │ │    true            │ │
              │ │  • stable: true    │ │
              │ │  • corrections_    │ │
              │ │    allowed: true   │ │
              │ │                    │ │
              │ │  Automation-engine │ │
              │ │  может дозировать! │ │
              │ └────────────────────┘ │
              └───────────┬────────────┘
                          │
                          │ deactivate_sensor_mode
                          │ {}
                          │
                          ▼
              ┌────────────────────────┐
              │        IDLE            │
              │                        │
              │ Возврат в ожидание:    │
              │ • Измерения OFF        │
              │ • Telemetry OFF        │
              │ • Только heartbeat     │
              └────────────────────────┘


      Управляющие команды:

      ┌─────────────────────────────────────────────────────┐
      │  MQTT Topic:                                        │
      │  hydro/{gh}/{zone}/{node}/system/command            │
      │                                                     │
      │  Commands:                                          │
      │  • activate_sensor_mode   → IDLE → ACTIVE          │
      │  • deactivate_sensor_mode → ACTIVE → IDLE          │
      └─────────────────────────────────────────────────────┘
```

**Ключевые моменты:**

1. **IDLE режим:** Экономия ресурсов (нет измерений, нет MQTT трафика)
2. **Stabilizing период:** Сенсор адаптируется к потоку, измерения ещё неточные
3. **Stable режим:** Можно доверять измерениям и выполнять коррекции
4. **Переходы управляются automation-engine** через системные команды

**Применение в correction cycle:**

| Переход state machine | Команда ноде |
|-----------------------|--------------|
| IDLE → TANK_FILLING | `activate_sensor_mode` (90s) |
| TANK_FILLING → TANK_RECIRC | Нода остается ACTIVE (30s) |
| READY → IDLE | `deactivate_sensor_mode` |
| READY → IRRIGATING | `activate_sensor_mode` (30s) |
| IRRIGATING → READY | `deactivate_sensor_mode` после stop-path |

На persistent check-stages активное состояние сохраняется через все
`dose → hold → observe` итерации. `ensure_active_for_dosing()` там выполняет no-op;
повторная активация — только recovery после подтверждённого inactive/empty state.

---

## 5. Временные параметры (семантика effective-targets, источник runtime — authority bundle)

### 5.1. Параметры стабилизации

```typescript
interface CorrectionTimings {
  // Время стабилизации после активации
  tank_fill_stabilization_sec: number;     // По умолчанию: 90
  tank_recirc_stabilization_sec: number;   // По умолчанию: 30
  irrigation_stabilization_sec: number;    // По умолчанию: 30

  // Время ожидания после дозирования
  npk_mix_time_sec: number;                // По умолчанию: 120
  ph_mix_time_sec: number;                 // По умолчанию: 60
  ca_mg_mix_time_sec: number;              // По умолчанию: 90

  // Интервалы коррекции
  min_correction_interval_sec: number;     // По умолчанию: 300 (5 мин)

  // Макс попытки
  max_tank_recirc_attempts: number;        // По умолчанию: 5

  // Timeout режимов
  tank_fill_timeout_sec: number;           // По умолчанию: 1800 (30 мин)
  tank_recirc_timeout_sec: number;         // По умолчанию: 3600 (1 час)
  irrigation_timeout_sec: number;          // По умолчанию: 600 (10 мин)
}
```

### 5.2. Derived shape в effective-targets

Эти параметры могут публиковаться в derived `effective-targets` для диагностики и integration tooling.
В runtime automation-engine эквивалентные значения читаются из compiled authority bundle
(`zone.correction.resolved_config` + `zone.process_calibration.*`):

```json
{
  "cycle_id": 123,
  "targets": {
    "ph": {...},
    "ec": {...},
    "correction_timings": {
      "tank_fill_stabilization_sec": 90,
      "tank_recirc_stabilization_sec": 30,
      "irrigation_stabilization_sec": 30,
      "npk_mix_time_sec": 120,
      "ph_mix_time_sec": 60,
      "min_correction_interval_sec": 300,
      "max_tank_recirc_attempts": 5
    }
  }
}
```

---

## 6. Логика automation-engine

### 6.1. Реализация correction sub-machine

Отдельного `CorrectionStateMachine` класса и автономного workflow нет. Каноническая
реализация расширяет существующий AE3-Lite path:

- orchestration: `ae3lite/application/handlers/correction.py`;
- parent stages: `solution_fill_check`, `prepare_recirculation_check`, `irrigation_check`;
- dose math/deadbands: `ae3lite/domain/services/correction_planner.py`;
- чистый выбор направления и snapshot дозы: `domain/services/correction_dose_routing.py`;
- calibration/feedback и post-persist accounting marker: `application/services/correction_dose_accounting.py`;
- EC sequence parse/dispatch/resume: `application/services/correction_ec_dose_executor.py`;
- failed-index/partial classifier: `domain/services/ec_batch_failure.py`;
- sequential nutrient FSM/component budget: `application/services/correction_pipeline.py`;
- sensor lifecycle: `application/services/sensor_mode_controller.py`;
- post-dose telemetry validation: `application/services/correction_observation_reader.py`;
- post-dose effect/no-effect и подготовка PID/state update: `application/services/correction_observation_finalizer.py`;
- publish/reconcile: `infrastructure/gateways/sequential_command_gateway.py`.

Reader проверяет наличие baseline до SQL-чтения, затем freshness, устойчивость,
sanity bounds и временной охват окна. Возвращаемый `ObservationRetry` содержит
задержку; handler применяет прежнюю проверку stage deadline через
`_enter_correction_after_delay_or_interrupt`. Накопление samples/временного охвата
не создаёт повторяющиеся zone events; недопустимые и будущие значения остаются
видимыми в диагностике. Вычисления отклика, adaptive/PID update и следующего
correction snapshot выделены в stateless finalizer helpers. Handler сохраняет
evaluated event → PID persistence → no-effect limit/outcome в прежнем порядке;
helpers не выполняют I/O и не публикуют команд. No-effect использует peak effect,
integral остаётся замороженным, feedforward bias и противоположная pending dose
сохраняются по прежним правилам. FSM и authority matrix не изменены.

`route_dose_plan` вызывается после safety/cooldown/discard/attempt gates; он не
пишет integral и не отправляет команды. Pending pH получает прежний приоритет,
метаданные доз сериализуются в прежнем формате. Accounting helper получает callback
маркера явно; handler вызывает его после успешного PID persist для подтверждённой
дозы. Выбор callback и проверка наличия PID repository остаются в handler adapter.
Terminal repair и его правила идемпотентности не менялись; partial EC batch не
становится успешным из-за выделения этих helpers.

EC executor получает dispatch/failure/calibration/feedback callbacks явно.
Online checks и checked single-command path остаются в handler adapter.
Sequential resume не повторяет завершённые компоненты; logical parallel сохраняет
один batch с ожиданием DONE по каждой команде внутри прежнего gateway. Отмена и
необработанные ошибки не преобразуются в успешный progress. Чистый classifier не
классифицирует poll deadline как partial degrade; запись события, метрики и failure
outcome остаётся в handler. PID persist, hold anchoring и dose-accounted markers
не перенесены в executor и сохраняют прежний порядок.

Каждый tick выполняет не более одного chemical action. Переходы correction state,
attempt counters, `wait_until`, pipeline phase и PID state сохраняются в PostgreSQL,
поэтому requeue/restart не создаёт второй runtime и не повторяет подтверждённую дозу.

### 6.2. Политика partial EC batch failure (обновление 2026-07-09)

**Status: MVP implemented (detect + event + fail window).** Полный компенсационный путь (enqueue `irrigation_recovery`) — **out-of-scope MVP / v2+**.

Для каждой помпы pH и каждого компонента EC до выдачи команды сохраняется
доступная калибровка в мл/с. При восстановлении расчётный объём берётся из
записи `_ae3_dose_receipt` подтверждённого шага. Смена калибровки между
отправкой и сверкой не пересчитывает этот объём. Если длительность
неизвестна, автоматика не подставляет план и блокирует следующие дозы зоны.

Для EC-коррекции, где дозирование идет батчем по компонентам (`npk -> calcium -> magnesium -> micro` в `multi_sequential` и `multi_parallel`; оба режима исполняются последовательно gateway), действует fail-safe правило:

1. Если компонент `N` завершился ошибкой после успешной дозировки предыдущих компонентов (`0..N-1`):
   - batch немедленно прерывается;
   - correction window закрывается как **fail** (`outcome_success=false`); EC-target **не** считается достигнутым;
   - фиксируется событие `EC_BATCH_PARTIAL_FAILURE` с деталями:
     - `successful_components`
     - `failed_component`
     - `remaining_components`
     - `target_ec` / `current_ec`
     - `status=degraded`
     - `mode` (`multi_sequential` | `multi_parallel`), `error_code`, `failed_index`;
   - метрика: `ae3_correction_ec_batch_partial_failure_total{mode=...}`.
2. **MVP не делает** auto-enqueue diagnostics workflow (`irrigation_recovery`) и не шлёт infra-alert `infra_ec_batch_partial_failure_compensation_enqueue_failed` — это целевой контракт v2+.
3. Ошибка на **первом** компоненте batch (нет prior success) остаётся обычным fail-closed `TaskExecutionError` без события partial failure.

**Тестовое покрытие MVP (§6.2):**

| Уровень | Файл | Кейсы |
|---------|------|-------|
| Unit (`_run_dose_ec`) | `backend/services/automation-engine/tests/unit/test_ae3lite_correction_handler_multi_dose.py` | `test_corr_dose_ec_dispatches_sequence_ca_mg_micro`, `test_corr_dose_ec_partial_failure_emits_event_and_fails_window`, `test_corr_dose_ec_first_component_failure_raises` |
| Integration (`CorrectionHandler.run` + `CorrectionEventLogger` + gateway `command_statuses`) | `backend/services/automation-engine/tests/unit/test_ae3lite_correction_handler_multi_dose_integration.py` | happy path sequential; sequential/parallel partial (`status=degraded`, enrichment, metric, `current_ec`); first-fail sequential + parallel без partial event |

YAML E2E сценарий для partial failure **не добавлен**: полный two-tank/irrigation прогон хрупкий без node_sim; pytest AE3 даёт воспроизводимое покрытие без железа.

---

## 7. Изменения в прошивках нод

### 7.1. pH node / EC node

**Новые состояния:**
```c
typedef enum {
    SENSOR_MODE_IDLE,      // Только heartbeat/LWT
    SENSOR_MODE_ACTIVE,    // Telemetry + corrections
} sensor_mode_t;
```

**Новая логика:**
```c
// В main loop ноды
void sensor_node_loop() {
    if (sensor_mode == SENSOR_MODE_IDLE) {
        // Отправлять только heartbeat каждые 60 сек
        send_heartbeat();
        vTaskDelay(60000 / portTICK_PERIOD_MS);
        return;
    }

    // SENSOR_MODE_ACTIVE
    if (!stable) {
        // Еще не стабилизировалось
        stabilization_elapsed_sec += 5;
        if (stabilization_elapsed_sec >= stabilization_target_sec) {
            stable = true;
        }
    }

    // Измерить и отправить telemetry
    float ph_value = read_ph_sensor();
    send_telemetry(ph_value, stable);

    vTaskDelay(5000 / portTICK_PERIOD_MS);  // Каждые 5 сек
}

// Command handler
void handle_system_command(const char* cmd, cJSON* params) {
    if (strcmp(cmd, "activate_sensor_mode") == 0) {
        sensor_mode = SENSOR_MODE_ACTIVE;
        stable = false;
        stabilization_elapsed_sec = 0;
        stabilization_target_sec = cJSON_GetNumberValue(cJSON_GetObjectItem(params, "stabilization_time_sec"));
        ESP_LOGI(TAG, "Sensor mode activated, stabilization: %d sec", stabilization_target_sec);

    } else if (strcmp(cmd, "deactivate_sensor_mode") == 0) {
        sensor_mode = SENSOR_MODE_IDLE;
        stable = false;
        ESP_LOGI(TAG, "Sensor mode deactivated");
    }
}
```

---

## 8. Frontend настройки

### 8.1. Секция "Коррекция" в Zone Settings

```vue
<template>
  <div class="correction-settings">
    <h3>Параметры коррекции раствора</h3>

    <div class="timing-group">
      <label>Время стабилизации (набор бака)</label>
      <input v-model="timings.tank_fill_stabilization_sec" type="number" />
      <span>секунд</span>
    </div>

    <div class="timing-group">
      <label>Время смешивания NPK</label>
      <input v-model="timings.npk_mix_time_sec" type="number" />
      <span>секунд</span>
    </div>

    <div class="timing-group">
      <label>Время смешивания pH</label>
      <input v-model="timings.ph_mix_time_sec" type="number" />
      <span>секунд</span>
    </div>

    <div class="timing-group">
      <label>Макс попыток рециркуляции бака</label>
      <input v-model="timings.max_tank_recirc_attempts" type="number" min="1" max="10" />
    </div>

    <button @click="saveTimings">Сохранить</button>
  </div>
</template>
```

---

## 9. Логирование событий коррекции в zone_events

### 9.1. Создаваемые события

`CorrectionHandler` создаёт записи в `zone_events` как для дозирования, так и для fail-closed / retry наблюдаемости:

| Тип события                      | Шаг/контекст        | Когда создаётся                                                      |
|----------------------------------|---------------------|----------------------------------------------------------------------|
| `EC_DOSING`                      | `corr_dose_ec`      | После успешной отправки команды насосу EC                            |
| `PH_CORRECTED`                   | `corr_dose_ph`      | После успешной отправки команды насосу pH                            |
| `CORRECTION_DECISION_MADE`       | `corr_check`        | Когда planner/runtime выбрал следующий correction contour в окне     |
| `CORRECTION_COMPLETE`            | `corr_check`        | Когда `pH/EC` вошли в целевое окно                                   |
| `CORRECTION_SKIPPED_COOLDOWN`    | `corr_check`        | Когда PID-контур ещё в `min_interval_sec` и доза откладывается       |
| `CORRECTION_SKIPPED_DOSE_DISCARDED` | `corr_check`     | Доза discarded (`below_min_dose_ms` / partial multi-component и т.п.); не success |
| `CORRECTION_DOSE_CLAMPED`         | `corr_check`        | Saturation clamp (`clamped_to_max_dose_ms`); доза уходит, не discard |
| `CORRECTION_SKIPPED_DEAD_ZONE`   | `corr_check`        | Истинный deadband (нет `dose_discarded_reason`); success=True        |
| `CORRECTION_NO_EFFECT_RESET_FAILED` | `corr_check`    | Fail-closed: не удалось сбросить `no_effect_count` после success     |
| `CORRECTION_LIMIT_POLICY_APPLIED` | `corr_check` / fill-start | Когда `solution_fill` запускает continuous correction без attempt caps |
| `CORRECTION_ATTEMPT_CAP_IGNORED` | `corr_check` / fill | Когда `solution_fill` сознательно игнорирует достигнутый attempt cap |
| `CORRECTION_SKIPPED_WATER_LEVEL` | `corr_check`        | Когда correction пропущен из-за низкого уровня воды                  |
| `CORRECTION_SKIPPED_FRESHNESS`   | `corr_check`/observe| Когда decision/observe window не может использовать свежую телеметрию |
| `CORRECTION_SKIPPED_WINDOW_NOT_READY` | `corr_check`/observe | Когда окно наблюдения ещё не прошло `window_min_samples/stability` |
| `CORRECTION_OBSERVATION_EVALUATED` | `corr_wait_ec/ph` | Когда observe-window оценён и runtime понял, есть ли реакция         |
| `CORRECTION_NO_EFFECT`           | `corr_wait_ec/ph`   | Когда достигнут `no_effect_consecutive_limit` и correction fail-closed |
| `CORRECTION_EXHAUSTED`           | любой correction    | Когда исчерпаны configured attempts и runtime уходит в fail-closed   |

### 9.2. Структура payload

**EC_DOSING:**
```json
{
  "task_id": 73,
  "stage": "solution_fill_check",
  "workflow_phase": "tank_filling",
  "correction_window_id": "task:73:tank_filling:solution_fill_check",
  "corr_step": "corr_dose_ec",
  "observe_seq": 2,
  "node_uid": "ec-node-uid",
  "channel": "pump_a",
  "amount_ml": 2.5,
  "duration_ms": 2500,
  "current_ec": 1.2,
  "target_ec": 1.5,
  "target_ec_min": 1.4,
  "target_ec_max": 1.6,
  "attempt": 1,
  "source": "correction_handler"
}
```

**PH_CORRECTED:**
```json
{
  "task_id": 73,
  "stage": "solution_fill_check",
  "workflow_phase": "tank_filling",
  "correction_window_id": "task:73:tank_filling:solution_fill_check",
  "corr_step": "corr_dose_ph",
  "observe_seq": 2,
  "node_uid": "ph-node-uid",
  "channel": "pump_base",
  "amount_ml": 1.2,
  "duration_ms": 1200,
  "direction": "up",
  "current_ph": 5.8,
  "target_ph": 6.2,
  "target_ph_min": 6.0,
  "target_ph_max": 6.5,
  "attempt": 1,
  "source": "correction_handler"
}
```

**CORRECTION_DECISION_MADE:**
```json
{
  "task_id": 73,
  "stage": "solution_fill_check",
  "workflow_phase": "tank_filling",
  "correction_window_id": "task:73:tank_filling:solution_fill_check",
  "corr_step": "corr_dose_ph",
  "selected_action": "ph_down",
  "decision_reason": "prioritize_pending_ph_after_ec_observe",
  "current_ph": 6.83,
  "current_ec": 0.52,
  "target_ph_min": 5.6,
  "target_ph_max": 6.0,
  "target_ec_min": 1.2,
  "target_ec_max": 1.6,
  "needs_ec": true,
  "needs_ph_up": false,
  "needs_ph_down": true
}
```

**CORRECTION_OBSERVATION_EVALUATED:**
```json
{
  "task_id": 73,
  "stage": "solution_fill_check",
  "workflow_phase": "tank_filling",
  "correction_window_id": "task:73:tank_filling:solution_fill_check",
  "corr_step": "corr_wait_ph",
  "pid_type": "ph",
  "observe_seq": 2,
  "baseline_value": 6.916,
  "observed_value": 6.832,
  "expected_effect": 0.15,
  "actual_effect": 0.084,
  "threshold_effect": 0.0375,
  "is_no_effect": false
}
```

**CORRECTION_SKIPPED_FRESHNESS:**
```json
{
  "stage": "solution_fill_check",
  "workflow_phase": "tank_filling",
  "corr_step": "corr_check",
  "sensor_scope": "decision_window",
  "sensor_type": "EC",
  "reason": "EC telemetry stale/unavailable during observation window",
  "retry_after_sec": 30.0,
  "attempt": 2
}
```

**CORRECTION_LIMIT_POLICY_APPLIED:**
```json
{
  "stage": "solution_fill_check",
  "workflow_phase": "tank_filling",
  "corr_step": "corr_check",
  "attempt_caps_enforced": false,
  "stop_conditions": ["no_effect", "stage_timeout"],
  "stage_timeout_sec": 900,
  "policy": "fill_continuous_until_no_effect_or_timeout"
}
```

**CORRECTION_ATTEMPT_CAP_IGNORED:**
```json
{
  "stage": "solution_fill_check",
  "workflow_phase": "tank_filling",
  "corr_step": "corr_check",
  "cap_type": "overall",
  "current_value": 6,
  "limit_value": 5,
  "policy": "fill_continuous_until_no_effect_or_timeout"
}
```

**CORRECTION_SKIPPED_WATER_LEVEL:**
```json
{
  "stage": "solution_fill_check",
  "workflow_phase": "tank_filling",
  "corr_step": "corr_check",
  "water_level_pct": 12.0,
  "retry_after_sec": 60.0,
  "current_ph": 6.3,
  "current_ec": 1.1,
  "target_ph": 6.0,
  "target_ec": 2.0,
  "attempt": 2
}
```

**CORRECTION_NO_EFFECT:**
```json
{
  "stage": "solution_fill_check",
  "workflow_phase": "tank_filling",
  "corr_step": "corr_wait_ec",
  "pid_type": "ec",
  "baseline_value": 1.0,
  "observed_value": 1.02,
  "expected_effect": 0.4,
  "actual_effect": 0.02,
  "threshold_effect": 0.1,
  "no_effect_limit": 3,
  "attempt": 2
}
```

**CORRECTION_SKIPPED_WINDOW_NOT_READY:**
```json
{
  "stage": "solution_fill_check",
  "workflow_phase": "tank_filling",
  "corr_step": "corr_wait_ec",
  "sensor_scope": "observe_window",
  "sensor_type": "EC",
  "pid_type": "ec",
  "reason": "insufficient_samples",
  "sample_count": 2,
  "retry_after_sec": 2
}
```

### 9.3. Источник current_ph / current_ec

Значения `current_ph` и `current_ec` берутся **из таблицы `pid_state`** (метод `PgPidStateRepository.read_measured_value`), а не из `plan.runtime`.

**Причина:** `plan` не обновляется между шагами коррекции — `_run_check` и `_run_dose_ec`/`_run_dose_ph` выполняются в разных итерациях основного цикла executor'а. В `_run_check` выполняется `_persist_pid_state_updates`, который записывает `last_measured_value` в `pid_state`. Таким образом, чтение из `pid_state` гарантирует, что событие содержит актуальное измерение.

### 9.4. Обработка ошибок логирования

Ошибки создания событий логируются как WARNING (`_logger.warning`), но **не прерывают** выполнение шага коррекции. Это намеренно — ошибки логирования не должны влиять на бизнес-логику дозирования.

### 9.5. Канонический context payload

Для correction-runtime событий `payload_json` обязан по возможности включать:
- `stage`
- `workflow_phase`
- `corr_step`
- `attempt`
- `ec_attempt`
- `ph_attempt`

Это требуется для Laravel/UI diagnostics и для безопасной отладки fail-closed веток без чтения raw `ae_tasks`.

### 9.6. Коррекция во время полива (inline irrigation)

AE3-Lite поддерживает вход в коррекцию **во время стадии** `irrigation_check` (фаза `irrigating`), без остановки гидравлики полива:
- стадия `irrigation_check` помечена `has_correction=true` и возвращается обратно в `irrigation_check`;
- `correction_during_irrigation=true` включает inline-коррекцию **pH + EC**;
- `irrigation_ec_component`:
  - `calcium` — pH + Ca (`pump_b`), `pipeline_phase=irrigation_calcium`;
  - `npk` — pH + NPK (`pump_a`), `pipeline_phase=irrigation_npk`;
  - `none` — pH-only;
- для `calcium|npk` full recipe target остаётся итоговой diagnostic целью, а dose target
  ограничен cumulative `T_ca` / `T_ca_mg_npk`; так один reagent не закрывает весь full gap;
- Mg / Micro / multi-component batch на поливе **запрещены**;
- dilute на поливе не используется (бак обычно у `solution_max`);
- post-irrigation nutrient recovery (`irrig_recirc`, `irrigation_recovery_*`) — **удалён из канона**;
- после полива → `irrigation_stop_to_ready` → `ready` (без chemistry recovery window).

Полная компонентная сборка EC — только в prepare (`solution_fill` Ca + `prepare_recirculation` pipeline, §3.7).
Inline Ca/NPK на поливе — **поддерживающий** top-up, не замена prepare.

### 9.7. Независимый terminal chemistry outcome

Успешный hydraulic stop не означает достижения setpoint. На manual stop, stage deadline
или исчерпании flow-probe AE3 читает свежие fail-closed decision windows и пишет:

- `CORRECTION_COMPLETE` только когда все разрешённые контуры находятся в PID deadband;
- `CORRECTION_TARGETS_NOT_ACHIEVED`, если свежие значения вне deadband;
- `CORRECTION_TARGET_OUTCOME_UNKNOWN`, если telemetry unavailable/stale или окно не готово.

Payload содержит `current_ph/current_ec`, `target_ph/target_ec`, resolved deadbands,
`allow_ph/allow_ec`, `task_id` и completion reason. `AE_TASK_COMPLETED` переносит
`chemistry_outcome` и `chemistry_diagnostics` в terminal read-model. Miss/unknown создаёт
business alert, но сам по себе не повторяет гидравлический полив.

---

## 10. Полуавтоматическая подмена раствора (`solution_change` v1)

> **Полуавтоматическая подмена раствора.**
> **Статус:** doc-first SPEC (реализация runtime — отдельный PR после принятия контракта).  
> **Связанные документы:** `doc_ai/04_BACKEND_CORE/ae3lite.md` §1 / §7.2.3, `WATER_FLOW_ENGINE.md` §19 (out-of-scope sibling `solution_topup`), `CONTROL_MODES_SPEC.md` §5.

### 10.1. Проблема и цель

Для длинных циклов плодовых раствор деградирует; штатный startup (`cycle_start`) покрывает только первичное наполнение, а не **полную замену** раствора в работающей зоне.

**Цель v1 (полуавтомат):** оператор инициирует подмену одной командой; AE3 проводит зону через drain → refill → recirc → `ready`, но **останавливается на явных точках подтверждения** перед сливом и после наполнения. Полный автомат без подтверждений и CIP — этап D.2.

### 10.2. Предусловия ingress

Подмена разрешена только если одновременно:

| Условие | Fail-closed code (черновик) |
|---------|----------------------------|
| `zone_workflow_state.workflow_phase = 'ready'` | `solution_change_zone_not_ready` |
| Нет active `ae_tasks` / active lease на зоне | `start_solution_change_zone_busy` |
| Нет активного полива (`irrigating`) | `solution_change_active_irrigation` |
| Two-tank topology (`tanks_count >= 2`, IRR-нода online) | `solution_change_topology_unsupported` |
| `subsystems.solution_change.enabled = true` в effective targets / zone bundle | `solution_change_disabled` |

Ingress (целевой контракт):

- **Ручной:** `POST /zones/{id}/start-solution-change` (`source`, `idempotency_key`, опционально `trigger=operator|scheduler`).
- **По расписанию:** Laravel `ScheduleDispatcher` создаёт intent `SOLUTION_CHANGE_TICK` и вызывает тот же endpoint; в v1 task **не начинает drain** до первого operator confirm (см. §10.4).

Команды на узлы — только через `history-logger` → MQTT (инвариант AE3).

### 10.3. Workflow (reuse two-tank stages)

Canonical business task: `task_type='solution_change'`.  
Внутри task переиспользуются существующие stage handlers two-tank контура; отличие — **prefixed drain-подконтур** и **operator gates**.

```
workflow_phase=ready
    │
    ▼
await_operator_drain_confirm          ◄── GATE 1 (UI confirm)
    │
    ▼
solution_drain_start → solution_drain_check
    │                      (до solution_min=false или timeout)
    ▼
clean_fill_start → clean_fill_check
    │
    ▼
solution_fill_start → solution_fill_check
    │                      (+ штатная EC/pH correction, prepare-targets)
    ▼
solution_fill_stop_to_refill_confirm  ◄── stop + sensor_mode_deactivate
    │                      (в т.ч. если solution_max сработал во время correction)
    ▼
await_operator_refill_confirm         ◄── GATE 2 (UI confirm)
    │
    ▼
prepare_recirculation_start → prepare_recirculation_check
    │                              (+ correction window)
    ▼
complete_ready  →  workflow_phase='ready'
```

**Семантика drain (новые stages, черновик):**

- `solution_drain_start` — открыть drain path (клапан слива / насос слива по topology IRR-ноды); зеркалит паттерн `clean_fill_start` / `solution_fill_start`.
- `solution_drain_check` — poll read-model до подтверждения опустошения бака раствора (`level_solution_min` **not triggered** / coarse percent ниже порога); fail-safe по `solution_drain_timeout_sec`.
- При `solution_drain_check` success AE3 **не** переводит зону в `idle/startup reset` — task продолжается в refill-ветку (в отличие от guard depletion в `ready`).

**Reuse без изменения контракта handlers:**

- `clean_fill_*`, `solution_fill_*`, `prepare_recirculation_*` — те же stage keys, correction sub-machine, terminal codes (`solution_fill_leak_stop`, `prepare_recirculation_attempt_limit_reached`, …) что и в `cycle_start`.
- `workflow_phase` во время task: `tank_filling` (drain+clean+solution fill) → `tank_recirc` (prepare recirc) → `ready`.

### 10.4. Точки подтверждения оператора

| Gate | Stage key | Когда | Действие оператора | Manual step (черновик) |
|------|-----------|-------|--------------------|------------------------|
| **G1 — перед drain** | `await_operator_drain_confirm` | Task создана, физическая подготовка (отключение полива, доступ к сливу) | Подтвердить начало слива | `solution_drain_confirm` |
| **G2 — после refill** | `await_operator_refill_confirm` | `solution_fill_check` успешно завершён (`solution_max`, targets в tolerance или operator override) | Подтвердить переход к перемешиванию/коррекции | `solution_refill_confirm` |

Поведение gates:

1. Task в gate-stage переводится в `poll` / `manual_hold` (аналог startup manual); **клапаны и насосы OFF** до confirm.
2. Таймаут ожидания: `solution_change_operator_confirm_timeout_sec` (default **3600**); истечение → `solution_change_operator_timeout` + fail-safe stop + task `failed`.
3. Оператор может отменить: `solution_change_abort` → `solution_change_aborted_by_operator`, workflow → `idle`, alert info.
4. В `control_mode='auto'` gates **не bypass** — semi-auto v1 всегда требует confirm (расписание только будит intent и показывает badge в UI).

Scheduler v1: intent `SOLUTION_CHANGE_TICK` переводится в «ожидает подтверждения»; автоматический drain **запрещён**.

### 10.5. UI flow (Vue, без реализации в этом PR)

Источник истины для кнопок: `allowed_manual_steps[]` из AE3 (`GET /api/zones/{id}/automation-state` → proxy AE3), **не** хардкод в UI (`CLAUDE.md`, `FRONTEND_UI_UX_SPEC.md`).

**Существующие компоненты (расширить, не дублировать):**

| Компонент / composable | Роль для `solution_change` |
|------------------------|----------------------------|
| `Pages/Zones/Tabs/ZoneAutomationTab.vue` | Контейнер вкладки «Автоматика»; прокидывает `allowedManualSteps`, `@run-manual-step` |
| `Components/ZoneAutomationOpsPanel.vue` | Кнопки manual steps + primary action «Подмена раствора» (новый emit `start-solution-change`) |
| `Components/ZoneAutomation/AutomationObservabilityPanel.vue` | Badge `pending_manual_step` / stage label на gate |
| `composables/useZoneAutomationScheduler.ts` | `runManualStep()` → `POST /api/zones/{id}/manual-step` |
| `composables/zoneAutomationUtils.ts` | Зеркало `manual_control_contract.py`; добавить mapping для gate stages |
| `types/Automation.ts` | Расширить union `AutomationManualStep` новыми step codes |
| `composables/useZoneScheduleWorkspace.ts` | Label `solution_change` уже есть («Смена раствора») |

**Целевой UX v1:**

1. В `ready` + `semi|manual`: кнопка **«Подмена раствора»** рядом с «Запустить полив» / «Диагностика» (`ZoneAutomationOpsPanel`).
2. Modal confirm для G1/G2 с checklist (слив подготовлен / уровень после refill OK); confirm отправляет соответствующий `manual_step`.
3. На gate stages в `allowed_manual_steps` только confirm/abort; на fill/recirc stages — существующие `*_stop` (как в startup).
4. Timeline / observability: события `SOLUTION_CHANGE_STARTED`, `SOLUTION_CHANGE_GATE_PASSED`, `SOLUTION_CHANGE_COMPLETED` (см. §10.7).
5. Schedule workspace: `task_type=solution_change` показывает «ожидает подтверждения оператора», если intent pending на G1.

**Новые manual steps (черновик, добавить в контракт AE3 + Vue union):**

| Step | Label (RU) | Stage |
|------|------------|-------|
| `solution_drain_confirm` | Подтвердить слив | `await_operator_drain_confirm` |
| `solution_refill_confirm` | Подтвердить наполнение | `await_operator_refill_confirm` |
| `solution_change_abort` | Отменить подмену | любой pre-terminal stage gate/fill |

Существующие steps (`clean_fill_start`, `solution_fill_stop`, …) остаются для `control_mode=manual` **внутри** fill-подконтура; в v1 полуавтомат fill-stages идут автоматически после G1, stop-кнопки доступны как emergency override.

### 10.6. Intent / task / API (черновик контракта)

| Поле | Значение |
|------|----------|
| Scheduler `task_type` | `solution_change` |
| DB `zone_automation_intents.intent_type` | `SOLUTION_CHANGE_TICK` (manual start — `SOLUTION_CHANGE_START`, опционально) |
| AE3 `ae_tasks.task_type` | `solution_change` (новое значение CHECK constraint — миграция Laravel) |
| Ingress endpoint | `POST /zones/{id}/start-solution-change` |
| Payload intent (optional) | `{ "trigger": "operator\|scheduler", "requested_by_user_id": … }` |
| Idempotency | `(zone_id, idempotency_key)` как у `start-irrigation` |

Recipe / effective targets (уже частично в UI):

```json
{
  "extensions": {
    "subsystems": {
      "solution_change": {
        "enabled": true,
        "execution": {
          "interval_sec": 10800,
          "duration_sec": 120
        }
      }
    }
  }
}
```

Парсер: `resources/js/services/automation/subsystemParsers/solutionChangeParser.ts`.  
Runtime bundle keys (черновик): `solution_drain_timeout_sec`, `solution_change_operator_confirm_timeout_sec`.

### 10.7. Error codes (черновик)

Добавить в `ERROR_CODE_CATALOG.md` после принятия SPEC:

| code | Домен | Когда |
|------|-------|-------|
| `start_solution_change_zone_busy` | `ae3_ingress` | Active task/lease при ingress |
| `solution_change_zone_not_ready` | `ae3_ingress` | `workflow_phase != ready` |
| `solution_change_active_irrigation` | `ae3_ingress` | Полив активен |
| `solution_change_disabled` | `ae3_config` | Subsystem disabled в bundle |
| `solution_change_topology_unsupported` | `ae3_config` | Не two-tank / нет IRR |
| `solution_drain_timeout_stop` | `solution_drain_check` | Слив не завершён за timeout |
| `solution_drain_incomplete_stop` | `solution_drain_check` | Уровень не подтверждён empty |
| `solution_change_operator_timeout` | `await_operator_*` | Истёк таймаут gate |
| `solution_change_aborted_by_operator` | `solution_change` | Cancel manual step |
| `solution_change_gate_invalid_step` | `ae3_manual` | Неверный manual step для stage |

Terminal failure обязан: fail-safe OFF актуаторов, sync `workflow_phase='idle'` (инвариант ae3lite §5.4.13).

### 10.8. Критерии приёмки D.1 (документ)

1. Оператор может инициировать подмену; SPEC фиксирует drain→refill→ready с двумя gates.
2. Переиспользованы two-tank stages и существующие fail-safe codes fill/recirc.
3. UI contract описан через `allowed_manual_steps` и существующие Vue-компоненты automation tab.
4. `solution_change` снят с out-of-scope AE3 v1 в `ae3lite.md` как **doc-first semi-auto v1**.

---

## 11. Связанные документы

- `ARCHITECTURE_FLOWS.md` — архитектурные схемы и пайплайны
- `EFFECTIVE_TARGETS_SPEC.md` — спецификация effective-targets
- `doc_ai/04_BACKEND_CORE/ae3lite.md` — runtime AE3, ingress `start-solution-change`
- `doc_ai/06_DOMAIN_ZONES_RECIPES/WATER_FLOW_ENGINE.md` — гидравлические подсистемы
- `doc_ai/06_DOMAIN_ZONES_RECIPES/CONTROL_MODES_SPEC.md` — manual steps baseline
- `../03_TRANSPORT_MQTT/MQTT_SPEC_FULL.md` — MQTT протокол
- `../02_HARDWARE_FIRMWARE/NODE_CHANNELS_REFERENCE.md` — каналы нод

---

**Документ создан после обсуждения логики коррекции 2026-02-14**
**Обновлён 2026-03-11: добавлен раздел 9 (логирование событий коррекции)**
**Обновлён 2026-07-08: добавлен раздел 10 (solution_change semi-auto v1, этап D.1)**
