# Путь телеметрии от ESP32 до интерфейса

Это обзорное руководство по приёму, хранению и чтению измерений.
Формат сообщений определяет [спецификация MQTT](../03_TRANSPORT_MQTT/MQTT_SPEC_FULL.md),
структуру таблиц описывает [справочник модели данных](DATA_MODEL_REFERENCE.md).

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.
Breaking-change: обратная совместимость со старыми форматами и алиасами не поддерживается.

---

## 1. Цепочка телеметрии

```text
ESP32 → MQTT → history-logger → PostgreSQL → Laravel → Vue/Android
```

Узел публикует измерение в MQTT. Записью исходных измерений в PostgreSQL занимается `history-logger`.

---

## 2. Сообщения от узлов в MQTT

Формат топика: `hydro/{gh}/{zone}/{node}/{channel}/telemetry`.

Пример сообщения датчика температуры по [схеме телеметрии](../../firmware/schemas/telemetry.schema.json).

```json
{
 "metric_type": "TEMPERATURE",
 "value": 23.4,
 "ts": 1737355600
}
```

**Обязательные поля:**
- `metric_type` (string, UPPERCASE) — тип метрики: `PH`, `EC`, `TEMPERATURE`, `HUMIDITY`, `CO2`, `LIGHT_INTENSITY`, `WATER_LEVEL`, `FLOW_RATE`, `PUMP_CURRENT` и т.д.
- `value` (float или int) — значение метрики
- `ts` (integer) — unix-время в секундах (не миллисекундах)

**Опциональные поля:**
- `unit` (string) — единица измерения
- `raw` (integer) — сырое значение сенсора
- `stub` (boolean) — флаг симулированного значения
- `stable` (boolean) — флаг стабильности значения
- `flow_active` (boolean) — признак потока через датчик pH или EC
- `corrections_allowed` (boolean) — доменный флаг разрешения коррекций

Узел и канал определяются по топику. В JSON их дублировать не нужно.
Различия между строгой схемой и тем, что принимает `history-logger`, разобраны
в [разделе 3.2.1 спецификации MQTT](../03_TRANSPORT_MQTT/MQTT_SPEC_FULL.md).

Частота публикаций настраивается (обычно 1–15 секунд).

---

## 3. Подписки MQTT

[history-logger](../../backend/services/history-logger/app.py) подписывается на отдельные
топики. Например, для телеметрии используется `hydro/+/+/+/+/telemetry`.
События канала, включая `storage_state/event`, поступают через `hydro/+/+/+/+/event`.
Полный перечень подписок приведён в [спецификации MQTT](../03_TRANSPORT_MQTT/MQTT_SPEC_FULL.md).

---

## 4. Как history-logger записывает измерения в PostgreSQL

1. [Обработчик телеметрии](../../backend/services/history-logger/telemetry/ingress.py)
   проверяет сообщение, нормализует время и помещает измерение в очередь Redis.
2. При обработке очереди сервис определяет зону и узел, затем
   [находит датчик](../../backend/services/history-logger/telemetry/runtime_sensor_resolution.py)
   по зоне, узлу, типу метрики и каналу.
3. [Модуль записи](../../backend/services/history-logger/telemetry/runtime_persistence.py)
   сохраняет измерение в `telemetry_samples`. В `telemetry_last` хранится последнее
   пригодное значение для каждого `sensor_id`. Его заменяет только более позднее
   измерение с качеством GOOD. Исходная метка устройства, время приёма и причина
   подстановки записаны в `metadata.time`. См. [H14](DATA_MODEL_REFERENCE.md#h14--время-измерения-телеметрии).

Например, если после измерения pH за 12:05 пришло показание за 12:03, оно попадает
в историю, а в `telemetry_last` остаётся значение за 12:05.

---

## 5. Laravel → UI/Android

Laravel предоставляет [маршруты чтения телеметрии](../../backend/laravel/routes/api.php) для интерфейса и мобильного приложения.

- `/api/zones/{id}/telemetry/last` — последние значения;
- `/api/zones/{id}/telemetry/history` — историю по метрикам;
- `/api/nodes/{id}/telemetry/last` — последние значения по узлу.

Фронтенд и Android используют эти эндпоинты для графиков и карточек.

---

## 6. Сроки хранения и агрегация

Сроки хранения определяет [политика хранения данных](DATA_RETENTION_POLICY.md).
Исходные измерения записывает `history-logger`. Сводные значения в `telemetry_agg_1m`,
`telemetry_agg_1h` и `telemetry_daily` регулярно обновляет
[telemetry-aggregator](../../backend/services/telemetry-aggregator/main.py)
с помощью `ON CONFLICT DO UPDATE`.

В [расписании Laravel](../../backend/laravel/routes/console.php) на 02:00 назначена
ежедневная очистка исходных измерений `telemetry:cleanup-raw`. Срок задаётся
через `TELEMETRY_RETENTION_DAYS`, по умолчанию 30 дней.
Команда `telemetry:aggregate` используется для начального заполнения и восстановления
пропусков вручную. Она пропускает существующие записи (`ON CONFLICT DO NOTHING`)
и не запускается по расписанию.

---

## 7. Правила для ИИ-агентов

1. Не расширять payload телеметрии произвольными полями без необходимости.
2. Любые изменения в структуре таблиц `telemetry_samples`/`telemetry_last`
 должны быть согласованы и задокументированы.
3. Нельзя писать в БД из ESP32 или фронтенда напрямую — только из Python-сервиса и Laravel.

Телеметрический pipeline — критический путь, и он должен оставаться простым и устойчивым.
