# NODE_CONFIG_SPEC.md
# Спецификация NodeConfig для ESP32-нод

Документ описывает структуру и формат NodeConfig — конфигурации узлов ESP32.

**ВАЖНО:** Эталонная версия этого документа находится здесь.  
Копия для разработчиков прошивок: `../../firmware/NODE_CONFIG_SPEC.md`.

**Связанные документы:**
- `../../firmware/NODE_CONFIG_SPEC.md` — копия для прошивки
- `../02_HARDWARE_FIRMWARE/NODE_ARCH_FULL.md` — архитектура нод
- `../02_HARDWARE_FIRMWARE/FIRMWARE_STRUCTURE.md` — структура прошивки
- `../03_TRANSPORT_MQTT/MQTT_SPEC_FULL.md` — MQTT протокол и топики
- `../01_SYSTEM/DATAFLOW_FULL.md` — потоки данных
- Шаблоны: `configs/nodes/*.json`


Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.
Breaking-change: обратная совместимость со старыми форматами и алиасами не поддерживается.

---

## 1. Общее описание

NodeConfig — это JSON-конфигурация узла ESP32, которая:
- Формируется на ноде и хранится в NVS (базовый шаблон прошивки + runtime-обновления)
- Определяет тип узла и его каналы (сенсоры/актуаторы)
- Задаёт параметры Wi‑Fi и MQTT
- Устанавливает безопасные лимиты и пороги
- Публикуется нодой на сервер после подключения через MQTT топик `hydro/{gh}/{zone}/{node}/config_report`
- Может быть опубликована сервером в MQTT `.../config` через pipeline
  `Laravel -> history-logger -> MQTT -> node` (например, при привязке/перепривязке)

---

## 2. Формат и структура

### 2.1. Базовый формат

```json
{
  "node_id": "nd-ph-1",
  "version": 3,
  "fw_version": "1.0.0",
  "type": "ph",
  "gh_uid": "gh-1",
  "zone_uid": "zn-3",
  "channels": [],
  "wifi": {...},
  "mqtt": {...},
  "limits": {...},
  "calibration": {...},
  "fail_safe_guards": {...}
}
```

### 2.2. Поля верхнего уровня

| Поле | Тип | Обязательное | Описание |
|------|-----|--------------|----------|
| `node_id` | string | Да | Уникальный идентификатор узла (UID) |
| `version` | integer | Да | Версия формата конфигурации (**канон формата = 3** в шаблонах `configs/nodes/*`; Laravel `NodeConfigService` при пустом DB-config может выставить `1` — это revision/default scaffold, не отдельный wire-format) |
| `fw_version` | string | Нет | Версия прикладной прошивки, которую сообщает сама нода в `config_report`/`heartbeat`; backend только сохраняет последнее полученное значение в `nodes.fw_version`. Не использовать версию ESP-IDF SDK как версию прошивки. |
| `type` | string | Да | Тип узла: `ph`, `ec`, `climate`, `irrig`, `light`, `relay`, `water_sensor`, `recirculation`, `unknown` |
| `gh_uid` | string | Да | Уникальный идентификатор теплицы (Greenhouse UID) |
| `zone_uid` | string | Да | Уникальный идентификатор зоны (Zone UID) |
| `channels` | array | Да | Массив каналов ноды (сенсоры/актуаторы) из текущего NodeConfig устройства; отправляется нодой на сервер в `config_report`. |
| `wifi` | object | Да* | Параметры Wi-Fi; server-push может прислать `{"configured": true}` или опустить (см. §3.7) |
| `mqtt` | object | Да* | Параметры MQTT; firmware **требует** секцию `mqtt` (полный объект или `{"configured": true}`) |
| `node_secret` | string | Нет | 32-байтный HMAC secret. **Не публикуется** в MQTT plaintext. Прошивка хранит его в NVS и сохраняет при server-push без поля. Первичная доставка и ротация — `node_secret_enc` (AES-256-GCM, ключ = SHA-256(`hydro.node_secret.wrap.v1` \|\| `mqtt.password` узла), AAD = `node_uid`). Не эхоить ни `node_secret`, ни `node_secret_enc` в `config_report` |
| `limits` | object | Нет | Безопасные лимиты (ток, время работы и т.д.) |
| `calibration` | object | Нет | Параметры калибровки (pH, EC) |
| `fail_safe_guards` | object | Нет | Локальные fail-safe guard-параметры узла; для `irrig` используются как mirror от `zone.logic_profile` |
| `link_loss_timeout_sec` | integer | Нет | Таймаут (сек) после `MQTT DISCONNECTED`, по истечении которого нода снимает все актуаторы. Зеркало — `fail_safe_guards.link_loss_timeout_sec`. Поля нет — 30 с. Если поле задано, это целое 10…300; `0`, дробное и любое значение вне диапазона отклоняют конфиг целиком (без клампа и без подмены дефолтом). Ноль таймер не выключает. После reconnect нода сама выходы не включает |
| `allow_legacy_hmac` | boolean | Нет | Разрешить команды без `ts`/`sig` (только dev). В production-сборке игнорируется, если `CONFIG_HYDRO_ALLOW_LEGACY_HMAC=n` |

\* На устройстве после provisioning `wifi`/`mqtt` обязательны как полные объекты. При **server-push** из Laravel допустимы placeholders `{"configured": true}` (сохранить NVS). Пустой `nodes.config` в БД не обязан содержать `wifi`/`mqtt` до merge с шаблоном — перед publish Laravel должен обеспечить валидный `mqtt` для firmware.

---

## 3. Детальное описание полей

### 3.1. `node_id`

Уникальный строковый идентификатор узла. Используется в:
- MQTT топиках
- Телеметрии
- Командах

**Примеры:**
- `"nd-ph-1"` — pH-нода #1
- `"nd-ec-2"` — EC-нода #2
- `"nd-irrig-1"` — нода полива #1

### 3.2. `version`

Версия **формата** конфигурации. При breaking-изменении структуры формата увеличивается.

**Канон формата:** `3` (шаблоны `configs/nodes/*_template.json`).

Laravel `NodeConfigService` при отсутствии сохранённого config может подставлять `version: 1` как scaffold revision — не трактовать это как отдельный wire-format; целевые шаблоны и firmware ожидают format **3**.

### 3.3. `type`

Тип узла. Определяет базовое поведение и доступные каналы.

**Возможные значения:**
- `ph` — нода измерения pH
- `ec` — нода измерения EC (электропроводности)
- `climate` — нода климата (температура, влажность, CO₂)
- `irrig` — нода управления насосами
- `light` — нода управления освещением
- `relay` — релейная нода (клапаны/реле)
- `water_sensor` — нода уровня воды и расхода (water_level/flow_present)
- `recirculation` — нода рециркуляции
- `unknown` — fallback-тип для неклассифицированных узлов

### 3.4. `gh_uid`

Уникальный строковый идентификатор теплицы (Greenhouse UID). Используется в:
- MQTT топиках для маршрутизации сообщений
- Идентификации принадлежности узла к теплице

**Примеры:**
- `"gh-1"` — теплица #1
- `"gh-main"` — главная теплица

### 3.5. `zone_uid`

Уникальный строковый идентификатор зоны (Zone UID). Используется в:
- MQTT топиках для маршрутизации сообщений
- Идентификации принадлежности узла к зоне внутри теплицы

**Примеры:**
- `"zn-3"` — зона #3
- `"zn-main"` — главная зона

**Физические шины I²C** (GPIO SDA/SCL, скорость, внутренние pull-up) **не** описываются в NodeConfig: они задаются кодом ноды (`*_defaults.h`, `*_init_steps.c`, вызовы `i2c_bus_init` / `i2c_bus_init_bus`). Вспомогательная функция `i2c_bus_init_from_config()` в компоненте `i2c_bus` поднимает только шину **0** с дефолтами компонента и **не** читает JSON конфигурации.

### 3.6. `channels`

Поле описывает фактические каналы из текущего NodeConfig на ноде.
Нода публикует этот список в `config_report`, сервер хранит и использует его для команд и телеметрии.

Массив каналов узла. Каждый канал — это сенсор или актуатор.

#### 3.4.1. Канал сенсора

```json
{
  "name": "ph_sensor",
  "type": "SENSOR",
  "metric": "PH",
  "poll_interval_ms": 3000,
  "unit": "pH",
  "precision": 2
}
```

**Поля:**
- `name` (string, обязательное) — имя канала
- `type` (string, обязательное) — `"SENSOR"`
- `metric` (string, обязательное) — тип метрики: `PH`, `EC`, `TEMPERATURE`, `HUMIDITY`, `CO2`, `LIGHT_INTENSITY`, `WATER_LEVEL`, `FLOW_RATE`, `PUMP_CURRENT`
- `poll_interval_ms` (integer, обязательное) — интервал опроса в миллисекундах
- `unit` (string, необязательное) — единица измерения
- `precision` (integer, необязательное) — точность (количество знаков после запятой)

#### 3.4.2. Канал актуатора

```json
{
  "name": "pump_acid",
  "type": "ACTUATOR",
  "actuator_type": "PUMP",
  "safe_limits": {
    "max_duration_ms": 5000,
    "min_off_ms": 3000,
    "fail_safe_mode": "NO"
  },
  "channel": "pump_in"
}
```

Пример для реле:

```json
{
  "name": "fan_1",
  "type": "ACTUATOR",
  "actuator_type": "FAN",
  "relay_type": "NO",
  "gpio": 27
}
```

**Поля:**
- `name` (string, обязательное) — имя канала
- `type` (string, обязательное) — `"ACTUATOR"`
- `actuator_type` (string, обязательное) — тип актуатора: `PUMP`, `PERISTALTIC_PUMP`, `RELAY`, `VALVE`, `DRIVE`, `FAN`, `HEATER`, `LED`, `PWM`, `SYSTEM`
  - `SYSTEM` — firmware-locked service channel без GPIO (irrig: `storage_state`; см. `STORAGE_IRRIGATION_NODE_PROD_SPEC.md`)
- `safe_limits` (object, необязательное) — безопасные лимиты:
  - `max_duration_ms` — максимальная длительность работы в мс
  - `min_off_ms` — минимальное время простоя в мс
  - `fail_safe_mode` — режим НЗ/НО: `NC` или `NO` (для насосов/приводов)
  - `max_dose_ml` (number, необязательное) — потолок одной команды `dose`, мл. Только дозирующие каналы `pump_acid`, `pump_base`, `pump_a`…`pump_d` (алиасы `ph_doser_down` → `pump_acid`, `ph_doser_up` → `pump_base`). Нет поля — дефолт прошивки: pH **35**, EC **80**
  - `max_daily_ml` (number, необязательное) — потолок суммы миллилитров за скользящие 24 ч на этом канале. Те же каналы. Нет поля — дефолт: pH **200**, EC **500**

**Валидация `max_dose_ml` / `max_daily_ml`:** поле можно не присылать. Если оно есть, это конечное число **больше 0**. `max_dose_ml` не выше **500**, `max_daily_ml` не выше **2000**. После подстановки дефолта для отсутствующего поля должно быть `max_daily_ml >= max_dose_ml`. Ноль, отрицательное, NaN, нечисло и значение выше физического потолка отклоняют **весь** NodeConfig. Кламп и тихая подмена дефолтом запрещены. Границы 500 и 2000 принимаются. Другие каналы эти поля не проверяют.
- `relay_type` (string, обязательное для `RELAY`/`VALVE`/`FAN`/`HEATER`) — тип реле: `NC` или `NO`
- `channel` (string, необязательное) — физический канал (для irrig)

#### 3.4.3. Канал актуатора DRIVE (привод)

```json
{
  "name": "vent_drive",
  "type": "ACTUATOR",
  "actuator_type": "DRIVE",
  "gpio_open": 25,
  "gpio_close": 26,
  "limit_switches": {
    "open_gpio": 32,
    "close_gpio": 33
  },
  "drive": {
    "travel_ms": 15000,
    "position_percent": 0
  },
  "safe_limits": {
    "max_duration_ms": 20000,
    "min_off_ms": 1000,
    "fail_safe_mode": "NO"
  }
}
```

**Поля:**
- `gpio_open` / `gpio_close` (integer, обязательное) — GPIO для направления открытия/закрытия
- `limit_switches.open_gpio` / `limit_switches.close_gpio` (integer, обязательное) — GPIO концевиков
- `drive.travel_ms` (integer, обязательное) — полный ход привода в мс (закрыто → открыто)
- `drive.position_percent` (integer, необязательное) — текущая/начальная позиция (0–100), рассчитывается по `travel_ms`

**Примечание:** команды для привода используют `direction` (OPEN/CLOSE/STOP) и/или `target_percent`, вычисляя время работы от `travel_ms`. Полное открытие/закрытие подтверждается концевиками.

### 3.7. `wifi`

Параметры подключения к Wi-Fi.

```json
{
  "ssid": "HydroFarm",
  "pass": "12345678",
  "auto_reconnect": true,
  "timeout_sec": 30
}
```

**Поля:**
- `ssid` (string, обязательное) — имя сети Wi-Fi
- `pass` (string, обязательное) — пароль Wi-Fi
- `auto_reconnect` (boolean, необязательное) — автоматическое переподключение (по умолчанию: `true`)
- `timeout_sec` (integer, необязательное) — таймаут подключения в секундах (по умолчанию: `30`)

**Примечание:** после первичной настройки допускается присылать `wifi: {"configured": true}` или полностью опускать секцию `wifi`, чтобы сохранить текущие настройки на устройстве.

### 3.8. `mqtt`

Параметры подключения к MQTT брокеру.

```json
{
  "host": "192.168.1.10",
  "port": 1883,
  "keepalive": 30,
  "client_id": "nd-ph-1",
  "user": null,
  "pass": null,
  "tls": false
}
```

**Поля:**
- `host` (string, обязательное) — IP-адрес или hostname MQTT брокера
- `port` (integer, обязательное) — порт MQTT брокера (обычно `1883` или `8883` для TLS)
- `keepalive` (integer, необязательное) — интервал keepalive в секундах (по умолчанию: `30`)
- `client_id` (string, необязательное) — MQTT client ID (по умолчанию: `node_id`)
- `user` (string, необязательное) — имя пользователя для аутентификации
- `pass` (string, необязательное) — пароль для аутентификации
- `tls` (boolean, необязательное) — использование TLS (по умолчанию: `false`)

**Server-push:** допускается `mqtt: {"configured": true}` — сохранить текущие MQTT credentials в NVS (аналогично `wifi`). Firmware отклоняет config **без** секции `mqtt`.

**HMAC config:** history-logger подписывает точные JSON-байты без поля `sig` и добавляет `sig` последним. Прошивка проверяет HMAC этих байт. До первой успешно проверенной подписи unsigned конфиг принимается. После неё unsigned конфиг и `ts` меньше уже принятого отвергаются. Latch ставится только если секрет был на узле и проверка прошла.

**Temp binding:** пока узел в temp-namespace (`gh-temp` / `zn-temp`), повторный temp→temp config может быть ACK без apply; полный apply — после user binding в реальную зону (`CONFIG_REPORT_HANDLING.md`).

### 3.9. `limits`

Безопасные лимиты для узла (особенно для irrig).

```json
{
  "currentMin": 0.1,
  "currentMax": 2.5,
  "max_runtime_sec": 300,
  "cooldown_sec": 60
}
```

**Поля:**
- `currentMin` (float, необязательное) — минимальный ток для обнаружения работы (для INA209)
- `currentMax` (float, необязательное) — максимальный допустимый ток
- `max_runtime_sec` (integer, необязательное) — максимальное время непрерывной работы в секундах
- `cooldown_sec` (integer, необязательное) — время охлаждения после работы в секундах

### 3.10. `calibration`

Параметры калибровки сенсоров (pH, EC).

```json
{
  "ph": {
    "point1": {"raw": 1000, "value": 4.0},
    "point2": {"raw": 2000, "value": 7.0},
    "point3": {"raw": 3000, "value": 10.0}
  },
  "ec": {
    "k_value": 1.0,
    "temperature_compensation": true
  }
}
```

**Поля:**
- `ph` (object, необязательное) — калибровка pH (2-3 точки)
- `ec` (object, необязательное) — калибровка EC (K-значение, компенсация температуры)

---

## 4. Примеры конфигураций

### 4.1. pH-нода

```json
{
  "node_id": "nd-ph-1",
  "type": "ph",
  "version": 3,
  "gh_uid": "gh-1",
  "zone_uid": "zn-3",
  "channels": [
    {
      "name": "ph_sensor",
      "type": "SENSOR",
      "metric": "PH",
      "poll_interval_ms": 3000,
      "unit": "pH",
      "precision": 2
    },
    {
      "name": "pump_acid",
      "type": "ACTUATOR",
      "actuator_type": "PERISTALTIC_PUMP",
      "safe_limits": {
        "max_duration_ms": 5000,
        "min_off_ms": 3000,
        "fail_safe_mode": "NO",
        "max_dose_ml": 35,
        "max_daily_ml": 200
      }
    }
  ],
  "wifi": {
    "ssid": "HydroFarm",
    "pass": "12345678"
  },
  "mqtt": {
    "host": "192.168.1.10",
    "port": 1883,
    "keepalive": 30
  },
  "calibration": {
    "ph": {
      "point1": {"raw": 1000, "value": 4.0},
      "point2": {"raw": 2000, "value": 7.0}
    }
  }
}
```

### 4.2. Насосная нода (irrig)

```json
{
  "node_id": "nd-irrig-1",
  "type": "irrig",
  "version": 3,
  "gh_uid": "gh-1",
  "zone_uid": "zn-3",
  "channels": [
    {
      "name": "pump_main",
      "type": "ACTUATOR",
      "actuator_type": "PUMP",
      "channel": "pump_main",
      "safe_limits": {
        "max_duration_ms": 60000,
        "min_off_ms": 5000,
        "fail_safe_mode": "NO"
      }
    },
    {
      "name": "valve_clean_fill",
      "type": "ACTUATOR",
      "actuator_type": "VALVE",
      "channel": "valve_clean_fill",
      "safe_limits": {
        "max_duration_ms": 60000,
        "min_off_ms": 5000,
        "fail_safe_mode": "NO"
      }
    },
    {
      "name": "level_clean_min",
      "type": "SENSOR",
      "metric": "WATER_LEVEL_SWITCH",
      "poll_interval_ms": 5000,
      "unit": "bool"
    }
  ],
  "fail_safe_guards": {
    "clean_fill_min_check_delay_ms": 5000,
    "solution_fill_clean_min_check_delay_ms": 5000,
    "solution_fill_solution_min_check_delay_ms": 60000,
    "recirculation_solution_min_guard_enabled": true,
    "irrigation_solution_min_guard_enabled": true,
    "estop_debounce_ms": 80,
    "link_loss_timeout_sec": 120
  },
  "wifi": {
    "ssid": "HydroFarm",
    "pass": "12345678"
  },
  "mqtt": {
    "host": "192.168.1.10",
    "port": 1883,
    "keepalive": 30
  },
  "limits": {
    "currentMin": 0.1,
    "currentMax": 2.5,
    "max_runtime_sec": 300,
    "cooldown_sec": 60
  }
}
```

Примечание для `irrig`:
- `fail_safe_guards` не задаёт GPIO или channel map и не может переопределить firmware-locked каналы;
- backend зеркалирует сюда значения из `zone.logic_profile.active_profile.subsystems.diagnostics.execution.fail_safe_guards`;
- `clean_fill_min_check_delay_ms` — **deprecated/mirror-only**: clean_fill min-guard не применяется
  (см. `AE3_IRR_FAILSAFE_AND_ESTOP_CONTRACT` §4.1); поле сохраняется для совместимости NodeConfig;
- поля `recirculation_solution_min_guard_enabled` и `irrigation_solution_min_guard_enabled` являются firmware mirror
  для frontend/AE3-полей `recirculation_stop_on_solution_min` и `irrigation_stop_on_solution_min`;
- `link_loss_timeout_sec` (top-level или в `fail_safe_guards`) — единая policy link-loss fail-safe. Поля нет — 30 с.
  Иначе оба заданных значения — одинаковое целое 10…300; `0` и прочие значения вне диапазона отклоняют весь NodeConfig,
  прошивка остаётся на прежнем валидном конфиге. По истечении таймаута после `MQTT DISCONNECTED` нода снимает насос полива
  и все клапаны, прерывает активную команду и не продолжает её после reconnect. Новая команда сервера нужна отдельно.
  Когда связь есть, публикуется `event_code=link_loss_failsafe` на канале `system`.

### 4.3. Климатическая нода (climate)

```json
{
  "node_id": "nd-climate-1",
  "type": "climate",
  "version": 3,
  "gh_uid": "gh-1",
  "zone_uid": "zn-3",
  "channels": [
    {
      "name": "temperature",
      "type": "SENSOR",
      "metric": "TEMPERATURE",
      "poll_interval_ms": 5000,
      "unit": "°C",
      "precision": 1
    },
    {
      "name": "humidity",
      "type": "SENSOR",
      "metric": "HUMIDITY",
      "poll_interval_ms": 5000,
      "unit": "%",
      "precision": 1
    },
    {
      "name": "co2",
      "type": "SENSOR",
      "metric": "CO2",
      "poll_interval_ms": 10000,
      "unit": "ppm",
      "precision": 0
    }
  ],
  "wifi": {
    "ssid": "HydroFarm",
    "pass": "12345678"
  },
  "mqtt": {
    "host": "192.168.1.10",
    "port": 1883,
    "keepalive": 30
  }
}
```

Примечание: прошивка `climate` при получении NodeConfig через MQTT
дополняет отсутствующие сенсорные каналы `temperature`, `humidity`, `co2`
параметрами по умолчанию (как в примере выше). Если `channels` пустой или
не содержит этих каналов, они будут добавлены и попадут в `config_report`.

---

## 5. Процесс загрузки и применения

### 5.1. При первом запуске

1. Узел загружает NodeConfig из NVS (если есть), иначе использует встроенный (firmware) вариант
2. Если конфигурации нет и нет встроенной — узел переходит в режим provisioning
3. Узел подключается к MQTT и публикует NodeConfig в `hydro/{gh}/{zone}/{node}/config_report`
4. Сервер сохраняет конфигурацию в БД и синхронизирует каналы

### 5.2. При обновлении конфигурации

1. Конфигурация может обновляться:
   - локально на ноде (прошивка/provisioning),
   - удалённо через MQTT `.../config` (публикация сервером через history-logger).
2. Узел валидирует payload, применяет изменения и сохраняет NodeConfig в NVS.
3. После успешного apply узел публикует актуальный `config_report`
   (ACK/OK используется как внутренний статус apply в обработчике конфигурации).
4. Сервер обновляет сохранённую конфигурацию и `node_channels`.

### 5.3. Валидация

Узел должен проверить:
- Наличие обязательных полей (включая `gh_uid` и `zone_uid`)
- Корректность типов данных
- Допустимые значения (порты, интервалы)
- Соответствие типа узла и каналов

При ошибке валидации узел логирует проблему и остаётся на текущей конфигурации.

---

## 6. Хранение в NVS

NodeConfig сохраняется в NVS (Non-Volatile Storage) ESP32:
- Ключ: `node_config`
- Формат: JSON (может быть сжат или сериализован в CBOR)
- Размер: ограничен размером NVS раздела (обычно 4-16 KB)

При загрузке узел:
1. Читает конфигурацию из NVS
2. Парсит JSON
3. Применяет параметры Wi-Fi и MQTT
4. Инициализирует каналы согласно конфигурации

---

## 7. Генерация конфигурации

NodeConfig формируется и поддерживается на ноде:
- базовый шаблон задаётся прошивкой;
- рабочая версия хранится в NVS и может меняться через MQTT `.../config`.

Сервер:
- получает `config_report` от ноды и синхронизирует БД;
- при необходимости инициирует публикацию config в ноду через history-logger API.

---

## 8. Версионирование

При изменении структуры NodeConfig:
1. Увеличивается версия формата
2. Обновляется документация
3. Обеспечивается обратная совместимость (если возможно)
4. Узлы с старой версией могут запросить обновление

**Текущая версия:** `3`

---

## 9. Ссылки

- Шаблоны конфигураций: `configs/nodes/*.json`
- Архитектура нод: `../02_HARDWARE_FIRMWARE/NODE_ARCH_FULL.md`
- MQTT протокол: `../03_TRANSPORT_MQTT/MQTT_SPEC_FULL.md`
- Структура прошивки: `../02_HARDWARE_FIRMWARE/FIRMWARE_STRUCTURE.md`
- Потоки данных: `../01_SYSTEM/DATAFLOW_FULL.md`

---

## 10. Примечания

- NodeConfig хранится на ноде (NVS) и публикуется в `config_report`
- Сервер может публиковать config в ноду через `history-logger` (`POST /nodes/{node_uid}/config`)
- Обновление конфигурации возможно через MQTT `.../config`, прошивку и provisioning
- При ошибке применения локальной конфигурации узел остаётся в текущем состоянии и сообщает об ошибке
