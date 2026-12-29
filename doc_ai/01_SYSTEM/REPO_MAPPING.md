# Карта монорепозитория Hydro 2.0

Это обзорное руководство связывает разделы [документации](../INDEX.md) с кодом.
Все пути в таблице указаны от корня монорепозитория.

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.

## Где искать код

| Компонент | Путь | Документация |
|---|---|---|
| Прошивки и общие компоненты ESP32 | [`firmware/`](../../firmware/) | [Устройства и прошивки](../02_HARDWARE_FIRMWARE/README.md) |
| Laravel, API, планировщик и миграции | [`backend/laravel/`](../../backend/laravel/) | [Серверная часть](../04_BACKEND_CORE/README.md), [модель данных](../05_DATA_AND_STORAGE/DATA_MODEL_REFERENCE.md) |
| Интерфейс Vue | [`backend/laravel/resources/js/`](../../backend/laravel/resources/js/) | [Веб-интерфейс](../07_FRONTEND/README.md) |
| Сервисы Python и общая библиотека | [`backend/services/`](../../backend/services/) | [Архитектура сервисов Python](../04_BACKEND_CORE/PYTHON_SERVICES_ARCH.md) |
| Мобильное приложение | [`mobile/`](../../mobile/), проект [`mobile/app/android/`](../../mobile/app/android/) | [Android](../12_ANDROID_APP/README.md) |

## Прошивки узлов

В [`firmware/nodes/`](../../firmware/nodes/) находятся проекты узлов
[pH](../../firmware/nodes/ph_node/), [EC](../../firmware/nodes/ec_node/),
[климата](../../firmware/nodes/climate_node/), [освещения](../../firmware/nodes/light_node/),
[насосов](../../firmware/nodes/pump_node/), [реле](../../firmware/nodes/relay_node/)
и [полива с накопительным баком](../../firmware/nodes/storage_irrigation_node/).
Общие компоненты ESP-IDF расположены в [`firmware/nodes/common/components/`](../../firmware/nodes/common/components/).

Для работы с прошивками см. [правила разработки на C](../02_HARDWARE_FIRMWARE/ESP32_C_CODING_STANDARDS.md)
и [профили SDKCONFIG](../02_HARDWARE_FIRMWARE/SDKCONFIG_PROFILES.md).

## Телеметрия и команды

- [history-logger](../../backend/services/history-logger/) принимает сообщения узлов,
  пишет телеметрию в PostgreSQL и публикует команды в MQTT.
- [automation-engine](../../backend/services/automation-engine/) выполняет задачи
  [AE3](../04_BACKEND_CORE/ae3lite.md) и передаёт команды в [API history-logger](../04_BACKEND_CORE/HISTORY_LOGGER_API.md).
- [mqtt-bridge](../../backend/services/mqtt-bridge/) обслуживает метрики и проверку доступности узлов.
- [telemetry-aggregator](../../backend/services/telemetry-aggregator/) рассчитывает агрегаты измерений.

Топики и сообщения описаны в [спецификации MQTT](../03_TRANSPORT_MQTT/MQTT_SPEC_FULL.md).
Например, схему телеметрии можно сверить в [общей библиотеке](../../backend/services/common/schemas/telemetry.schema.json)
и [прошивке](../../firmware/schemas/telemetry.schema.json).
