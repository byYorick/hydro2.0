# BACKEND_NODE_CONTRACT_FULL.md
# Полный детальный контракт между Backend и ESP32 узлами (2.0)

Документ формализует ВСЁ взаимодействие между Backend и узлами ESP32:
протоколы, структуры JSON, ответственность сторон, гарантии доставки,
обработку ошибок, синхронизацию состояний и правила безопасности.

**Дата обновления:** 2026-08-02

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.
Breaking-change: обратная совместимость со старыми форматами и алиасами не поддерживается.

Служебная проверка H17 в mqtt-bridge работает только в `monitoring/mqtt/probe` с отдельной учётной записью. ESP32 не подписываются на этот топик и не отвечают на него. Проверка не создаёт команд, событий и записей телеметрии.

---

# 1. Общие принципы контракта

Backend — единственный источник бизнес‑логики и решений. 
Node — исполнитель и источник телеметрии.

Контракт гарантирует:

- предсказуемое, строго определённое API между сторонами,
- совместимость прошивок узлов и backend,
- отсутствие скрытой логики в узлах,
- ясность форматов данных,
- безопасность и fault-tolerance.

---

# 2. Структура взаимодействия

Backend ⇄ MQTT Broker ⇄ ESP32 Nodes

Типы обмена:

1. **Telemetry** (node → backend)
2. **Status / LWT** (node → backend)
3. **Heartbeat** (node → backend)
4. **Command** (backend → node)
5. **Command Response** (node → backend)
6. **Event** (node → backend)
7. **NodeConfig** (backend → node)
8. **Config Response** (node → backend)

---

# 3. Ответственность сторон

## 3.1. Backend отвечает за:
- расчёты pH/EC/климата,
- принятие решений,
- определение расписаний,
- хранение NodeConfig из `config_report`,
- публикацию целевого NodeConfig на `.../config` через history-logger
  (`PublishNodeConfigJob`, bind/rebind/unbind),
- генерацию команд,
- контроль выполнения команд,
- обработку telemetry,
- генерацию ALERTS/EVENTS.

## 3.2. Узел отвечает за:
- чтение сенсоров,
- исправное выполнение команд,
- соблюдение безопасных таймеров,
- формирование NodeConfig в прошивке,
- корректную публикацию telemetry,
- сохранение NodeConfig в NVS,
- локальный SAFE MODE.

---

# 4. MQTT топики контракта

```
hydro/{gh}/{zone}/{node}/status
hydro/{gh}/{zone}/{node}/lwt
hydro/{gh}/{zone}/{node}/heartbeat
hydro/{gh}/{zone}/{node}/error
hydro/{gh}/{zone}/{node}/config_report
hydro/{gh}/{zone}/{node}/config
hydro/{gh}/{zone}/{node}/{channel}/telemetry
hydro/{gh}/{zone}/{node}/{channel}/command
hydro/{gh}/{zone}/{node}/{channel}/command_response
hydro/{gh}/{zone}/{node}/{channel}/event
```

---

# 5. NodeConfig Contract

NodeConfig хранится на ноде (прошивка/NVS), публикуется вверх в `config_report` и может
пушиться вниз backend'ом на `.../config` (Laravel → history-logger → MQTT) при bind/rebind/unbind
и обновлении mirror. См. `../02_HARDWARE_FIRMWARE/NODE_CONFIG_SPEC.md`,
`../01_SYSTEM/NODE_ASSIGNMENT_LOGIC.md`.

## 5.1. Payload

```json
{
 "node_id": "nd-ph-1",
 "version": 3,
 "type": "ph",
 "gh_uid": "gh-1",
 "zone_uid": "zn-3",
 "channels": [
 {
 "name": "ph_sensor",
 "type": "SENSOR",
 "metric": "PH",
 "poll_interval_ms": 3000
 },
 {
 "name": "pump_acid",
 "type": "ACTUATOR",
 "actuator_type": "PUMP",
 "safe_limits": {
 "max_duration_ms": 5000,
 "min_off_ms": 3000
 }
 }
 ],
 "wifi": {
 "ssid": "FarmWiFi",
 "pass": "12345678"
 },
 "mqtt": {
 "host": "192.168.1.50",
 "port": 1883,
 "keepalive": 30
 }
}
```

**Примечание:** `node_secret` обязателен на узле (NVS) и в `nodes.config` (длина ≥ 32), но **не передаётся** в MQTT plaintext. Server-push либо опускает поле (прошивка сохраняет NVS), либо присылает `node_secret_enc`.
Обязательные поля v3: `node_id`, `version`, `type`, `gh_uid`, `zone_uid`, `channels`, `wifi`, `mqtt`.

## 5.2. Требования
- Узел обязан валидировать весь конфиг.
- Версия `version` используется для контроля конфигурации и обновлений.
- Узел обязан сохранять конфиг в NVS.
- Узел обязан перезапускать каналы после применения.
- Узел обязан отправлять `config_report` при подключении и после успешного apply MQTT `.../config`.
- Backend обязан уметь публиковать целевой NodeConfig на `.../config` через history-logger.

---

# 6. Config Report Contract

## 6.1. Payload
```json
{
 "node_id": "nd-ph-1",
 "version": 3,
 "type": "ph",
 "gh_uid": "gh-1",
 "zone_uid": "zn-3",
 "channels": [
  {
   "name": "ph_sensor",
   "type": "SENSOR",
   "metric": "PH",
   "poll_interval_ms": 3000
  }
 ],
 "wifi": {
  "ssid": "FarmWiFi",
  "pass": "12345678"
 },
 "mqtt": {
  "host": "192.168.1.50",
  "port": 1883,
  "keepalive": 30
 }
}
```

## 6.2. Обработка на backend

Backend подписывается на топик `hydro/+/+/+/config_report` через сервис `history-logger` и обрабатывает сообщения:

- Сохраняет `nodes.config` и синхронизирует `node_channels`
- `history-logger` сообщает Laravel observed-факт `config_report` из конкретного MQTT namespace
- Laravel как canonical owner финализирует bind/rebind: `pending_zone_id -> zone_id`, затем переводит ноду в `ASSIGNED_TO_ZONE`

**Важно:** Переход в `ASSIGNED_TO_ZONE` происходит только после получения `config_report` от ноды. Это обеспечивает надежность привязки и гарантирует, что сервер использует актуальный конфиг.

**Примечание:** Если `config_report` пришёл в temp‑namespace до регистрации узла, History Logger буферизует его на короткое время и обрабатывает сразу после успешной регистрации. Параметры буфера задаются переменными `CONFIG_REPORT_BUFFER_TTL_SEC` и `CONFIG_REPORT_BUFFER_MAX`.

# 7. Telemetry Contract

## 7.1. Payload
```json
{
 "metric_type": "PH",
 "value": 5.83,
 "ts": 1710012345
}
```

**Обязательные поля:**
- `metric_type` (string, UPPERCASE) — тип метрики: `PH`, `EC`, `TEMPERATURE`, `HUMIDITY`, `WATER_LEVEL`, `WATER_LEVEL_SWITCH`, `SOIL_MOISTURE`, `SOIL_TEMP`, `WIND_SPEED`, `OUTSIDE_TEMP` и др.
- `value` (number) — значение метрики
- `ts` (integer) — UTC timestamp в секундах

**Опциональные поля:**
- `unit` (string) — единица измерения
- `raw` (integer) — сырое значение сенсора
- `stub` (boolean) — флаг симулированного значения
- `stable` (boolean) — флаг стабильности значения

> **Важно:** Формат соответствует эталону node-sim. Поля `node_id` и `channel` не включаются в JSON, так как они уже есть в топике.

## 7.2. Требования
- QoS=1
- Retain=false
- Узел обязан публиковать telemetry регулярно.
- Узел обязан фильтровать шумы (медиана/усреднение).
- Backend обязан сохранять sample в TSDB и кэшировать.

---

# 8. Status / LWT Contract

## 8.1. ONLINE

**ОБЯЗАТЕЛЬНО:** Узел публикует `status` только после успешной синхронизации времени через `hydro/time/response`.
Публикация `status` сразу после `MQTT_EVENT_CONNECTED` (до time sync) **запрещена**.

**Топик:**
```
hydro/{gh}/{zone}/{node}/status
```

**Payload:**
```json
{
 "status": "ONLINE",
 "ts": 1710012000
}
```

**Требования:**
- QoS = 1
- Retain = true
- Публикация выполняется только после time sync через `hydro/time/response`
- Поле `ts` содержит Unix timestamp в секундах

**Каноническая последовательность при подключении:**
1. Установка LWT при инициализации MQTT клиента
2. Подключение к брокеру (`MQTT_EVENT_CONNECTED`)
3. Подписка на `hydro/time/response`, `.../+/command` и `.../config`
4. Публикация `hydro/time/request`
5. Получение `hydro/time/response` (time sync)
6. Только после time sync: публикация `status` / `telemetry` / `event` (и прочих сообщений с `ts`)

**Backend обязан:**
- обновить `nodes.status = 'ONLINE'`
- обновить `nodes.last_seen_at = NOW()`
- обработать статус для мониторинга зон

## 8.2. OFFLINE (LWT)

Payload:
```
"offline"
```

**Требования:**
- LWT настраивается при инициализации MQTT клиента
- Брокер автоматически публикует LWT при неожиданном отключении узла
- QoS = 1, Retain = true
- Для node-sim в режиме preconfig допустим temp-namespace:
  `hydro/gh-temp/zn-temp/{node_uid_or_hw}/lwt`

**Backend обязан:**
- отметить node OFFLINE,
- создать ALERT,
- переключить зоны в WARNING/ALARM.

---

# 9. Heartbeat Contract

## 9.1. Payload
```json
{
 "uptime": 3600,
 "free_heap": 102300,
 "rssi": -56
}
```

**Обязательные поля:**
- `uptime` (integer) — время работы узла в секундах
- `free_heap` (integer) — свободная память в байтах

**Опциональные поля:**
- `rssi` (integer) — сила сигнала Wi-Fi в dBm

> **Важно:** Поле `ts` **не включается** в heartbeat согласно эталону node-sim.

Backend обязан сохранять heartbeat для диагностики.

---

# 10. Command Contract

Backend → Node

## 10.1. Payload
```json
{
 "cmd_id": "cmd-9123",
 "cmd": "run_pump",
 "params": {
   "duration_ms": 2500
 },
 "ts": 1737355112,
 "sig": "a1b2c3d4e5f6..."
}
```

Для volume-based correction dosing канонический payload:
```json
{
 "cmd_id": "cmd-9124",
 "cmd": "dose",
 "params": {
   "ml": 2.5
 },
 "ts": 1737355113,
 "sig": "b2c3d4e5f6a1..."
}
```

Правило:
- `run_pump + duration_ms` используется для time-based actuator channels;
- `dose + params.ml` используется для volume-based dosing channels;
- для pH/EC correction effect source of truth на ноде — только `params.ml` (duration считается локально из `ml_per_second`);
- DB `pump_calibrations.ml_per_sec` должен зеркалить NodeConfig `ml_per_second`; AE3 `pump_calibration.max_dose_ms` — NodeConfig `safe_limits.max_duration_ms` (default 60_000 ms).

**Позиция привода (roof vent, greenhouse climate):**
- `cmd`: `set_position`
- `params`: обязательный `position_pct` (0..100), опционально `max_step_pct` (0..100)
- каналы: `roof_vent_left`, `roof_vent_right` (см. `NODE_CHANNELS_REFERENCE.md`, `GREENHOUSE_CLIMATE_CONTROL_SPEC.md`).

**Тест сенсора канала:**
- `cmd`: `test_sensor`
- `params`: `{}` (канал определяется из MQTT топика)
**Правило (для всех нод):** команда `test_sensor` обязательна для любых узлов, у которых есть
каналы типа `SENSOR`. Узел выполняет разовое чтение датчика для канала из топика
`.../{channel}/command` и отвечает:
- при успехе: `command_response` содержит `details.value`, `details.unit`, `details.metric_type`
  (доп. поля допустимы);
- при ошибке чтения/инициализации или если канал не является `SENSOR`: `status=ERROR`/`INVALID`
  и `error_code`/`error_message`.

**Перезапуск ноды:**
- `cmd`: `restart`
- `params`: `{}`
**Правило (для всех нод):** узел обязан отправить `command_response` со статусом `DONE`,
после чего выполнить перезагрузку.

**Снимок состояния IRR-ноды:**
- `cmd`: `state`
- `params`: `{}`
**Правило (для нод типа `irrig`):** узел обязан вернуть `command_response` со статусом `DONE`
и `details.snapshot` (все дискретные поля только `bool`):
- `clean_level_max`, `clean_level_min`
- `solution_level_max`, `solution_level_min`
- `valve_clean_fill`, `valve_clean_supply`
- `valve_solution_fill`, `valve_solution_supply`
- `valve_irrigation`
- `pump_main`

## 10.2. Требования
- Узел обязан:
 - валидировать команду (HMAC подпись, timestamp, параметры),
 - учитывать safe_limits,
 - выполнить действие,
 - отправить command_response.

Дополнительное требование для 2-бакового контура:
- для `valve_clean_fill` и `valve_solution_fill` узел обязан локально завершать наполнение по датчику `*_max`
  и отправлять подтверждение в backend без ожидания внешней stop-команды.

## 10.3. HMAC проверка команд

**Формат подписи:**
```
sig = HMAC_SHA256(node_secret, canonical_json(command_without_sig))
```

`canonical_json` — каноническая JSON-строка команды без `sig`:
- ключи объектов отсортированы лексикографически,
- порядок массивов сохраняется,
- сериализация без пробелов,
- числа форматируются как в cJSON (int если целое, иначе 15/17 значащих),
- строки JSON-экранируются, UTF-8, слэши не экранируются.

**Проверки на узле:**
1. **Timestamp проверка:**
   - `abs(now - ts) <= 10 секунд`
   - Если timestamp истек, команда отклоняется с ошибкой `timestamp_expired`

2. **HMAC подпись проверка:**
   - Узел получает `node_secret` из NodeConfig (поле `node_secret`)
   - Вычисляется ожидаемая подпись: `HMAC_SHA256(node_secret, canonical_json(command_without_sig))`
   - Сравнивается с полученной подписью `sig` без учёта регистра hex. Текущий `node_signature_matches` проверяет все 64 символа с накоплением mismatch без раннего выхода; применяется также к разрешённой dev legacy-подписи. Ожидаемая и полученная подписи в лог не выводятся.
   - Если подписи не совпадают, команда отклоняется с ошибкой `invalid_signature`

3. **Требования к полям:**
   - `ts` и `sig` обязательны. При отсутствии любого из полей команда отклоняется с ошибкой `invalid_hmac_format`.

**Статус реализации:** ✅ **РЕАЛИЗОВАНО** (node_command_handler.c)

---

# 11. Command Response Contract

## 11.1. Успех
```json
{
 "cmd_id": "cmd-9123",
 "status": "ACK",
 "ts": 1710012930123
}
```

## 11.2. Ошибка
```json
{
 "cmd_id": "cmd-9123",
 "status": "ERROR",
 "ts": 1710012930123,
 "error_code": "pump_in_cooldown",
 "error_message": "Pump is in cooldown period",
 "details": {
  "cooldown_ms": 1200
 }
}
```

**Важно:** Поле `ts` содержит UTC timestamp в **миллисекундах** (не секундах).

## 11.3. Ошибки валидации HMAC

Если команда отклонена из-за невалидной HMAC подписи:
```json
{
 "cmd_id": "cmd-9123",
 "status": "ERROR",
 "ts": 1710012930123,
 "error_code": "invalid_signature",
 "error_message": "Command HMAC signature verification failed"
}
```

Если команда отклонена из-за истекшего timestamp:
```json
{
 "cmd_id": "cmd-9123",
 "status": "ERROR",
 "ts": 1710012930123,
 "error_code": "timestamp_expired",
 "error_message": "Command timestamp is outside acceptable range"
}
```

Канонические статусы `command_response`: `ACK`, `DONE`, `ERROR`, `INVALID`, `BUSY`, `NO_EFFECT`, `TIMEOUT`.
Статусы `ACCEPTED` и `FAILED` (вне канона) запрещены.
HL принимает ответ на сохранённую команду `dose` только от её узла и канала.
Повторный `DONE` с тем же `cmd_id` не означает дополнительную подачу.

Статус `SEND_FAILED` фиксируется на backend-слое при ошибке публикации и не приходит от ноды как `command_response`.

## 11.4. Подтверждение fail-safe событий two-tank IRR

Для production `storage_irrigation_node` нода обязана публиковать события состояния по следующим правилам:

1. `level_clean_max`:
   - локально закрыть `valve_clean_fill` и снять stage-guard;
   - опубликовать `clean_fill_completed` один раз на эпизод `clean_fill`.
2. `level_solution_max`:
   - локально выключить `pump_main/valve_solution_fill/valve_clean_supply` и снять stage-guard;
   - опубликовать `solution_fill_completed` один раз на эпизод `solution_fill`.
3. Для `clean_fill` проверка `level_clean_min` / `clean_fill_source_empty` **не применяется**
   (`clean_fill_min_check_delay_ms` deprecated, mirror-only). Пустой источник — AE3
   `clean_fill_timeout_sec` + `clean_fill_retry_cycles`.
4. Для `solution_fill` после `solution_fill_clean_min_check_delay_ms` нода обязана **непрерывно**
   проверять `level_clean_min` до terminal event; если датчик `0` — выключить
   `pump_main/valve_solution_fill/valve_clean_supply`, снять stage-guard и опубликовать
   `solution_fill_source_empty`.
5. Для `solution_fill` после `solution_fill_solution_min_check_delay_ms` нода обязана **непрерывно**
   проверять `level_solution_min` до terminal event; если датчик `0` — выключить
   `pump_main/valve_solution_fill/valve_clean_supply`, снять stage-guard и опубликовать
   `solution_fill_leak_detected`.
6. Для `prepare_recirculation` при включённом `recirculation_solution_min_guard_enabled` нода обязана
    остановить `pump_main/valve_solution_fill/valve_solution_supply` по `level_solution_min=0`,
    снять stage-guard и опубликовать `recirculation_solution_low`.
7. Для `irrigation` при включённом `irrigation_solution_min_guard_enabled` нода обязана
    остановить `pump_main/valve_solution_supply/valve_irrigation` по `level_solution_min=0`,
    снять stage-guard и опубликовать `irrigation_solution_low`.
8. Пока физическая кнопка `E-Stop` удерживается нажатой, нода обязана держать все 6 актуаторов в `OFF`;
    на факт нажатия публикуется `emergency_stop_activated`. Новые `set_relay {state:true}`
    отклоняются с `ERROR` / `error_code=estop_active`; OFF-команды разрешены.
9. Для каждого подтверждённого изменения `level_clean_min|level_clean_max|level_solution_min|level_solution_max`
    нода обязана публиковать channel-level событие:

```text
hydro/{gh}/{zone}/{node}/{level_channel}/event
```

```json
{
  "event_code": "level_switch_changed",
  "channel": "level_solution_min",
  "state": true,
  "initial": false,
  "ts": 1710012929,
  "snapshot": {
    "clean_level_min": true,
    "clean_level_max": false,
    "solution_level_min": true,
    "solution_level_max": false
  }
}
```

Требования:
- событие публикуется на переходах `0 -> 1` и `1 -> 0`;
- `state` содержит debounce-подтверждённое состояние;
- после boot/reconnect нода обязана один раз опубликовать initial-state событие для каждого
  `level_*` канала после завершения time sync.
10. `pump_main/set_relay {state:true, timeout_ms, stage}` (stage-arm) поддерживает stage-level timeout guard
   только для `stage in {"solution_fill", "prepare_recirculation"}`:
   - immediate terminal ответ: `DONE` (AE3 ждёт `DONE`; `complete_on_ack` deprecated);
   - guard остаётся armed после ответа;
   - timeout / fail-safe stop: локальный stop path + `storage_state/event`, **без** второго terminal
     по arm-`cmd_id`;
   - явный `pump_main OFF` (другой `cmd_id`) снимает guard и может дополнительно опубликовать
     `DONE` для arm-`cmd_id` с `details.reason_code=stage_stopped_by_command`.
11. Остальной latched `set_relay` (без `duration_ms`) для production `storage_irrigation_node`
    остаётся immediate terminal командой `DONE/ERROR`; transient `duration_ms`/`run_pump` —
    `ACK` → terminal `DONE`/`ERROR`.

Топик события:

```text
hydro/{gh}/{zone}/{node}/storage_state/event
```

Payload:
```json
{
  "event_code": "clean_fill_completed",
  "ts": 1710012930,
  "snapshot": {
    "clean_level_min": true,
    "clean_level_max": true,
    "solution_level_min": false,
    "solution_level_max": false,
    "pump_main": false
  },
  "state": {
    "level_clean_min": 1,
    "level_clean_max": 1,
    "level_solution_min": 0,
    "level_solution_max": 0
  }
}
```

Для fail-safe и stage timeout нода публикует события из набора:

- `clean_fill_completed` (production)
- `clean_fill_source_empty` (**legacy/compat**; production `storage_irrigation_node` не публикует)
- `solution_fill_source_empty`
- `solution_fill_leak_detected`
- `solution_fill_completed`
- `recirculation_solution_low`
- `irrigation_solution_low`
- `solution_fill_timeout`
- `prepare_recirculation_timeout`
- `emergency_stop_activated`

## 11.5. Ответ `command_response` для `cmd=state` (IRR)

```json
{
  "cmd_id": "cmd-9201",
  "status": "DONE",
  "ts": 1710012930123,
  "details": {
    "snapshot": {
      "clean_level_max": true,
      "clean_level_min": true,
      "solution_level_max": false,
      "solution_level_min": true,
      "valve_clean_fill": false,
      "valve_clean_supply": true,
      "valve_solution_fill": true,
      "valve_solution_supply": false,
      "valve_irrigation": false,
      "pump_main": true
    },
    "sample_ts": 1710012930
  }
}
```

Требования:
- `details.snapshot.*` — только `bool`;
- отсутствие ключа трактуется backend как `unknown`;
- `details.sample_ts` используется automation-engine для freshness-check.

Нормализация `event_code` в backend:
- источник: `event_code` (fallback: `event`, `type`);
- целевое поле: `zone_events.type`;
- правило: `UPPERCASE` + замена неалфанумерических символов на `_` + схлопывание повторяющихся `_`;
- если код пустой, используется `NODE_EVENT`.
- лимит `zone_events.type` = 255 символов; при превышении код усечётся детерминированно с suffix
  `_{SHA1_10}` (первые 10 hex-символов SHA1 от нормализованного кода).

Ограничение кардинальности метрик backend:
- `history-logger` инкрементирует `node_event_received_total{event_code=...}` только для
  разрешённого набора кодов, включая `level_switch_changed`, `clean_fill_completed`,
  `clean_fill_source_empty` (legacy/compat), `solution_fill_source_empty`,
  `solution_fill_leak_detected`, `recirculation_solution_low`, `irrigation_solution_low`,
  `emergency_stop_activated`, `link_loss_failsafe`;
- неизвестные/кастомные коды агрегируются в `event_code="OTHER"`.

Backend обязан:
- принимать оба канала подтверждения (response + event);
- сохранять событие в `zone_events`;
- для `storage_state/event` извлекать `IRR_STATE_SNAPSHOT` из `snapshot` (основное поле) или `state` (fallback);
- для `level_*/event` сохранять `payload_json.channel`, `payload_json.state`, `payload_json.initial`
  и использовать общий `snapshot` как canonical runtime snapshot;
- использовать poll как fallback-контроль при потере event.

---

# 12. Error Contract

Типы ошибок:

- invalid_json
- invalid_channel
- invalid_command
- cooldown_active
- duration_exceeds_safe_limits
- config_invalid
- wifi_error
- mqtt_error
- sensor_error
- actuator_error

Backend обязан логировать.

---

# 13. Safety Contract

Узел обязан:

- ограничивать max_duration насосов,
- соблюдать min_off_time,
- предотвращать повторные команды,
- безопасно завершать действие при потере MQTT (link-loss fail-safe: `link_loss_timeout_sec` 10…300 с, нет поля = 30, `0` отклоняет конфиг; event `link_loss_failsafe` после reconnect; нода сама полив не возобновляет);
- на невалидный JSON команды отвечать `command_response` со статусом `INVALID` и `error_code=invalid_json`, если извлекается `cmd_id`;

Backend обязан:
- учитывать время выполнения команды,
- отслеживать TIMEOUT,
- переводить команду в ERROR при отсутствии ответа.

---

# 14. Synchronization Contract

## Узел обязан:
- публиковать config_report при подключении,
- подтверждать command_response,
- публиковать status/heartbeat,
- хранить version NodeConfig.

## Backend обязан:
- хранить NodeConfig от ноды и использовать его в сервисах,
- синхронизировать состояния зон,
- публиковать целевой NodeConfig на `.../config` через history-logger при bind/rebind/unbind
  и обновлении mirror (`PublishNodeConfigJob` и related; не обходить HL прямым MQTT publish).

---

# 15. Контракт совместимости

- Если backend повышает version → узлы должны уметь игнорировать неизвестные поля.
- Если узлы повышают version → backend валидирует node_type/hw_version.
- `node_type` в payload-ах (`node_hello`, registration, config-report metadata) допускает только канонические
  значения: `ph|ec|climate|irrig|light|relay|water_sensor|recirculation|unknown`.
- Алиасы `node_type` вне канона (`pump_node`, `irrigation`, `climate_node`, `lighting_node` и т.п.) не поддерживаются.

---

# Конец файла BACKEND_NODE_CONTRACT_FULL.md


## Уточнения по результатам исправлений аудита

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0

Исправления аудита 2026-11-14: production MQTT использует отдельный username/password на устройство и явные ACL для node_uid/hardware_id. Генератор: tools/mqtt/generate_node_acl.py. Общие credentials и client_id не являются идентичностью. При migration нужно установить индивидуальные mqtt.username/password в NodeConfig/NVS, добавить password hash на брокере и node_uid -> MQTT password в secret mount HL. Во время изменения credentials остановить автоматизацию и проверить config_report/подписи до возобновления. Форматы MQTT не изменены.


### Operator E-STOP: latch and delivery confirmation

Operator E-STOP is an independent zone latch stored in existing `zone_events`
(`EMERGENCY_STOP_ACTIVATED` / `EMERGENCY_STOP_RELEASED`, `payload_json.source=operator`,
`channel=storage_state`). Optional `payload_json.dispatch` contains `action` and
`commands[]` (`node_uid`, `cmd_id`, optional `error`). No schema change.
Laravel dispatches signed Protocol 2.0 `enter_safe_mode` / existing `exit_safe_mode`
on the existing `system` channel via HL. Stop confirms only after all targeted
actuator nodes report terminal DONE; missing replies stay pending, errors fail.
Status API adds `stop_status` and `release_status` (`not_requested`, `pending`,
`confirmed`, `failed`) without removing existing fields. `active` is the admission
latch, not proof of physical OFF. Old firmware rejecting `enter_safe_mode` must
remain visibly unconfirmed; updated firmware and deferred hardware acceptance
are required before physical guarantees. Release requires no active AE task/lease
and never restores outputs. See AE3_IRR_FAILSAFE_AND_ESTOP_CONTRACT.md.

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0
