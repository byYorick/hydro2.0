# MQTT_NAMESPACE.md
# Полный справочник MQTT-топиков для системы 2.0

Документ описывает **единый MQTT-namespace**, используемый всеми компонентами:

- узлами ESP32,
- Python-сервисом,
- backend-сервисами.

Frontend и Android **не** обращаются к MQTT напрямую.

**Дата обновления:** 2026-11-06 (границы telemetry JSON Schema; `{channel}` = name/channel; `hydro/system/*` planned).

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.
Breaking-change: обратная совместимость со старыми форматами и алиасами не поддерживается.

Единственное служебное исключение для проверки брокера в production — `monitoring/mqtt/probe`. Учётная запись `mqtt_probe` имеет право чтения и записи только этого топика. Узлы и сервисные учётные записи в `hydro/#` в проверке не участвуют.

---

## 1. Базовый формат топиков

Общий паттерн для сообщений уровня канала (channel-level):

```text
hydro/{gh}/{zone}/{node}/{channel}/{message_type}
```

Для сообщений уровня узла (node-level, без канала) используется паттерн:

```text
hydro/{gh}/{zone}/{node}/{message_type}
```

Где:

- `{gh}` — UID теплицы (`greenhouses.uid`),
- `{zone}` — UID зоны (`zones.uid`). Для **greenhouse-only** приводов (например крышные форточки), когда физически нет «своей» зоны, в топике используется UID **anchor-зоны**, выбранной в `greenhouse.logic_profile` (DD-9, см. `GREENHOUSE_CLIMATE_CONTROL_SPEC.md`); иерархия сегментов топика не меняется.
- `{node}` — UID узла (`nodes.uid`),
- `{channel}` — имя канала: в NodeConfig — `channels.name` / `channels.channel` (одинаковое значение, напр. `ph_sensor`, `system`, `storage_state`); в БД — `node_channels.channel`. Поле `channels.key` **не используется**. Сегмент нужен только для channel-level сообщений,
- `{message_type}` — тип сообщения: 
 `telemetry`, `command`, `status`, `event`, `config` и т.п.

**Все сегменты строчные, без пробелов, с `-` или `_` по необходимости.**

### 1.1. Reserved site infrastructure UIDs

Паттерн топика **не меняется**. Для site-level устройств (общая метеостанция, DD-10) зарезервированы UID:

| Сегмент | Значение | Назначение |
|---|---|---|
| `{gh}` | `site` | Служебная system-теплица (`greenhouses.is_system=true`) |
| `{zone}` | `wx` | Служебная зона-якорь под `site` |

Пример телеметрии метеостанции:

```text
hydro/site/wx/{node}/outside_temp/telemetry
```

В UI станция показывается как независимое site-устройство; opt-in теплиц — через `greenhouses.shared_weather_station_node_id`, не через exclusive `channel_bindings`.

---

## 2. Типы сообщений

### 2.1. telemetry

Отправитель: **узел ESP32** 
Получатель: **Python-сервис**

Топик:

```text
hydro/{gh}/{zone}/{node}/{channel}/telemetry
```

Payload (пример):

```json
{
 "metric_type": "TEMPERATURE",
 "value": 23.4,
 "ts": 1737355600
}
```

> **Важно:** Формат соответствует эталону node-sim. Поля `node_id` и `channel` не включаются в JSON, так как они уже есть в топике. `metric_type` передается в UPPERCASE.
> Базовые `metric_type`, покрытые текущей JSON Schema: `PH`, `EC`, `TEMPERATURE`, `HUMIDITY`, `CO2`, `LIGHT_INTENSITY`, `WATER_LEVEL`, `WATER_LEVEL_SWITCH`, `SOIL_MOISTURE`, `SOIL_TEMP`, `WIND_SPEED`, `OUTSIDE_TEMP`, `FLOW_RATE`, `PUMP_CURRENT`.
>
> `WIND_DIRECTION`, `OUTSIDE_HUMIDITY`, `OUTSIDE_PRESSURE`, `OUTSIDE_LIGHT`, `RAIN_DETECTED`
> встречаются в weather/climate описаниях, но **не входят** в enum текущей строгой
> telemetry JSON Schema. Приём произвольной строки HL-моделью не доказывает
> поддержку конкретным sender/consumer или schema-validator. Границы и известное
> расхождение схемы с runtime — `MQTT_SPEC_FULL.md` §3.2.1.

### 2.2. command

Отправитель: **Python-сервис / Backend** 
Получатель: **узел ESP32**

```text
hydro/{gh}/{zone}/{node}/{channel}/command
```

Payload (пример):

```json
{
 "cmd_id": "cmd-2025-01-01-12-00-00-001",
 "cmd": "set_pwm",
 "params": {
   "duty": 50
 },
 "ts": 1737355112,
 "sig": "a1b2c3d4e5f6..."
}
```

Текущие `climate_node` и `test_node` принимают `duty` в процентах `0..100`, включая выход AE3. Старый `value` сохранён с разными шкалами — см. `COMMAND_VALIDATION_ENGINE.md` §4.2. Для установленных старых бинарников требуется обновление прошивки.

### 2.3. status

Отправитель: **узел ESP32** 
Получатель: **Python-сервис**

```text
hydro/{gh}/{zone}/{node}/status
```

Payload (пример):

```json
{
 "status": "ONLINE",
 "ts": 1710001555
}
```

> `status` является node-level сообщением и публикуется без сегмента `{channel}`.

### 2.3.1. command_response

Отправитель: **узел ESP32**  
Получатель: **Python-сервис / Backend**

```text
hydro/{gh}/{zone}/{node}/{channel}/command_response
```

Канонические `status`: `ACK`, `DONE`, `ERROR`, `INVALID`, `BUSY`, `NO_EFFECT`, `TIMEOUT`.  
Статусы `ACCEPTED` и `FAILED` (вне канона) запрещены.
Для ответа на `dose` значения `node` и `channel` должны совпадать с адресатом
исходной команды. Один `cmd_id` не подтверждает совпадение адресата.

Статус `SEND_FAILED` относится к backend/publish-layer и не публикуется нодой в MQTT `command_response`.

### 2.4. event

Отправитель: **узел ESP32 / Python-сервис** 
Получатель: **Python-сервис / Backend**

```text
hydro/{gh}/{zone}/{node}/{channel}/event
```

Примеры событий:

- `SENSOR_ERROR`, `SENSOR_CALIBRATION_REQUIRED`;
- `ACTUATOR_FAULT`, `PUMP_OVERCURRENT`;
- `PH_DRIFT_TOO_HIGH`, `EC_OUT_OF_RANGE`.

Для канала `storage_state` (контур `2 бака`) payload события должен включать `event_code`.
Для level-switch каналов `level_clean_min|level_clean_max|level_solution_min|level_solution_max`
production `storage_irrigation_node` публикует channel-level события в
`hydro/{gh}/{zone}/{node}/{channel}/event` с `event_code="level_switch_changed"` и полями:
- `channel` — firmware channel id датчика;
- `state` — новое подтверждённое bool-состояние после debounce;
- `initial` — `true` для первой публикации состояния после boot/reconnect+time-sync, иначе `false`;
- `snapshot` — полный `IRR_STATE_SNAPSHOT` на момент события.

Для aggregate-канала `storage_state/event` production `storage_irrigation_node` использует как минимум коды:
- `clean_fill_completed`
- `solution_fill_source_empty`
- `solution_fill_leak_detected`
- `solution_fill_completed`
- `recirculation_solution_low`
- `irrigation_solution_low`
- `solution_fill_timeout`
- `prepare_recirculation_timeout`
- `emergency_stop_activated`

`clean_fill_source_empty` — **legacy/compat** (AE3 timeout/retry path); production-нода не публикует.

На стороне backend (`history-logger`) `event_code` нормализуется в `zone_events.type`:
- `UPPERCASE`, замена не `[A-Z0-9]` на `_`, схлопывание повторов `_`;
- если после нормализации длина >255, тип усекётся детерминированно с suffix `_{SHA1_10}`;
- пустой код заменяется на `NODE_EVENT`.

---

## 3. Системный namespace

> **Status: planned / not implemented** для ветки `hydro/system/{ota,announce,health,metrics}` —
> в текущем firmware/`history-logger` подписок и publish на эти топики нет.
> Не путать с **channel-level** `…/{node}/system/command` (service channel `channel=system` — реализован).

Для будущих служебных задач зарезервирована ветка:

```text
hydro/system/{subtopic}
```

Примеры (planned):

- `hydro/system/ota/{node_uid}` — управление OTA;
- `hydro/system/announce/{node_uid}` — объявление новых узлов;
- `hydro/system/health/{node_uid}` — отчёт о состоянии узла;
- `hydro/system/metrics/{service}` — метрики Python-сервиса и backend.

**Реализовано** отдельно от `hydro/system/*` — глобальный канал синхронизации времени:

```text
hydro/time/request
hydro/time/response
```

Правила:
- `hydro/time/request` публикует узел после MQTT connect и/или reconnect;
- `hydro/time/response` публикует `history-logger` c payload `{"message_type":"time_response","unix_ts":...,"server_time":...}`;
- до получения `hydro/time/response` узел не должен публиковать telemetry/status/event payload'ы с полем `ts`.

`hydro/{gh}/{zone}/{node}/diagnostics` используется для structured diagnostics payload'ов инженерного назначения.
Такие сообщения могут содержать вложенные объекты и массивы и не должны отправляться в `.../{channel}/telemetry`,
где действует scalar telemetry contract.

---

## 4. Правила именования каналов

Имена каналов (`{channel}`) соответствуют `channels.name` / `channels.channel` (NodeConfig)
и `node_channels.channel` (БД); описаны в
`../02_HARDWARE_FIRMWARE/NODE_CHANNELS_REFERENCE.md`.

Примеры MQTT topic ids (firmware `channels.channel` / `node_channels.channel`):

- `ph_sensor`, `ec_sensor` (не domain-ключи `ph_main`/`ec_main` — те для UI/bindings);
- `temp_air`, `temp_water`, `solution_temp_c`;
- `pump_acid`, `pump_base`, `pump_a`…`pump_d`;
- `pump_main` (IRR production); `pump_in` — legacy/catalog, не production IRR map;
- `level_clean_min`, `level_clean_max`, `level_solution_min`, `level_solution_max`;
- `valve_clean_fill`, `valve_clean_supply`, `valve_solution_fill`, `valve_solution_supply`, `valve_irrigation`;
- `storage_state` (service/event channel для 2-бакового контура);
- `system` (service commands: sensor mode и т.п.);
- `light` (сенсор light_node);
- `fan_in`, `fan_out`.

**Запрещается**:

- использовать случайные ключи без отражения в БД;
- вводить новые каналы без правки справочника каналов и миграций.

---

## 5. Версионирование протокола

Для будущих изменений возможен формат:

```text
hydro/v2/{gh}/{zone}/{node}/{channel}/{message_type}
```

Но по умолчанию используется **v1 без явного сегмента**.

Конкретные изменения протокола должны быть задокументированы и отражены в:

- `../05_DATA_AND_STORAGE/TELEMETRY_PIPELINE.md`,
- `../02_HARDWARE_FIRMWARE/NODE_CHANNELS_REFERENCE.md`,
- `../10_AI_DEV_GUIDES/MQTT_TOPICS_SPEC_AI_GUIDE.md`.

---

## 6. Правила для ИИ-агентов

1. Не менять базовые паттерны:
 - channel-level: `hydro/{gh}/{zone}/{node}/{channel}/{message_type}`;
 - node-level: `hydro/{gh}/{zone}/{node}/{message_type}`.
2. Любые новые темы должны быть расширением, а не заменой.
3. Все изменения должны быть:

 - согласованы с `../05_DATA_AND_STORAGE/DATA_MODEL_REFERENCE.md`;
 - отражены в `../10_AI_DEV_GUIDES/PYTHON_MQTT_SERVICE_AI_GUIDE.md` и `../10_AI_DEV_GUIDES/MQTT_TOPICS_SPEC_AI_GUIDE.md`.

MQTT-namespace — это **хребет системы 2.0**, поэтому изменения здесь должны происходить крайне аккуратно.

## 7. Source Of Truth для runtime-схем

- Источник схем: `backend/services/common/schemas`
- Зеркало для прошивки: `firmware/schemas`
- Проверка паритета: `./tools/check_runtime_schema_parity.sh`
- Синхронизация зеркала: `./tools/sync_runtime_schemas.sh`


## Уточнения по результатам исправлений аудита

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0

Исправления аудита 2026-11-14: production требует MQTT_PRODUCTION_ACL_FILE с явными user/topic правилами, сгенерированными tools/mqtt/generate_node_acl.py. Идентичность определяется username и отдельным паролем устройства, не client_id. Shared esp32_node ACL остаётся только для совместимости dev и не должен использоваться в production. Генератор ограничивает normal topics конкретным node_uid, pre-bind — конкретным hardware_id. Пароли должны быть добавлены в mounted Mosquitto password file, совпадать с NodeConfig mqtt.password и MQTT_NODE_PASSWORDS_FILE (JSON node_uid -> password для wrapping в HL).
