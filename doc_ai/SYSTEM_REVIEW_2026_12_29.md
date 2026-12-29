# Разбор системы Hydro 2.0

**Дата:** 2026-12-29
**База разбора:** `main` @ `b2bce5b1`, затем правки этого прохода.
**Статус:** guide. Runtime определяется кодом. Документ не заменяет защищённые контракты.

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.

## Карта исполнения

```text
ESP32 → MQTT → history-logger → PostgreSQL/Timescale → Laravel → Vue / Android
                                      ↑
                               AE3 ae3lite
                                      │
                                      └── POST /commands и POST /nodes/{uid}/config
                                          только через history-logger → MQTT
```

Схему меняют только Laravel-миграции. Команды и NodeConfig на брокер публикует только history-logger. Успех мутирующей команды — только `DONE`.

## Прошивка

Владеет узлами `ph`, `ec`, `climate`, `pump`, `light`, `relay`, `storage_irrigation` и стендовым `test_node`. Общий каркас: `firmware/nodes/common/components/node_framework/`.

Команды проверяют HMAC и окно timestamp (`node_command_handler.c`, `verify_command_signature`, допуск около 10 с). Нет секрета — команда отвергается.

До этого прохода `node_config_handler_validate` (`node_config_handler.c`) проверял только структуру: `node_id`, `version`, `type`, `channels`, `mqtt`. Поля `sig` и `ts` не читались. `ConfigSignatureService` в Laravel существовал и не вызывался из `PublishNodeConfigJob`.

Дозирование: `handle_dose` и `handle_run_pump` на ph/ec. `run_pump` принимал только `duration_ms` от 1 до 60000. Отдельной команды stop не было. Внутренний `pump_driver_stop` вызывался при ошибке тока и failsafe, но не по команде отмены. Импульс дозы ограничен таймером, поэтому насос не крутится бесконечно, но после отмены он мог доработать остаток импульса, до 60 с.

E-STOP irrig-ноды обесточивает актуаторы независимо от mutex (`estop_lock_policy.h`). После отпускания актуаторы сами не восстанавливаются. Link-loss failsafe ограничивает потерю связи.

Решение этого прохода: `run_pump` с `duration_ms=0` гасит канал и отвечает `DONE`. NodeConfig с непустым `sig` проверяется HMAC `node_id|version|ts`. Конфиг без `sig` пока принимается, чтобы старый publisher не оставил узел без конфигурации. Возраст `ts` для retained-конфига не режется окном 60 с: иначе узел после перезагрузки отверг бы сохранённый конфиг.

## MQTT

Конфиги: `backend/services/mqtt-bridge/mosquitto.dev.conf`, `mosquitto.prod.conf`, ACL и `mosquitto-entrypoint.sh`. Анонимный доступ закрыт. Писать в `hydro/#` может только `history_logger`. Узел читает свой config/command по client id.

TLS listener поднимается entrypoint, если есть сертификаты. `MQTT_PLAINTEXT_ENABLED=0` выключает plaintext. Наличие кода не доказывает, что production уже слушает только TLS. Это пункт аппаратного и production-чеклиста.

Общий пароль `esp32_node` — текущая модель идентичности, не per-node MQTT user. Компенсация — HMAC команды и, после этого прохода, HMAC конфига при наличии подписи.

## history-logger

Владеет ingest телеметрии в `telemetry_samples` / `telemetry_last`, таблицей `commands`, публикацией команд и конфигов, operator E-STOP.

`POST /commands` переподписывает команду секретом узла и отбрасывает подпись вызывающего (`command_service.py`). Sanity: `ml` и `duration_ms`. До этого прохода `duration_ms<=0` отвергался всегда, поэтому stop `run_pump` с нулём не прошёл бы. Теперь ноль разрешён только для `run_pump`.

`prepare_node_config_for_mqtt` снимал plaintext-секрет и клал `node_secret_enc`. Подпись конфига не ставилась. Теперь при известном секрете history-logger добавляет `ts` и `sig`.

E-STOP admission отвечает 409, пока защёлка активна. Это сохраняется.

## Прочие Python-сервисы

`mqtt-bridge` больше не командный путь: старые маршруты отвечают 404. `backend/services/README.md` всё ещё пишет 410 — пункт B2 для Codex.

`telemetry-aggregator` пишет `telemetry_agg_*`.

`backend/services/common/water_cycle.py` содержит прямой `publish` `set_relay_state`. Из AE3 модуль не импортируется. Пункт B1 для Codex: удалить или изолировать.

`protocol-check` и документальный drift guide — B3 и B8, Codex.

## Laravel

Владеет схемой, API, Sanctum, scheduler `automation:dispatch-schedules`, генерацией NodeConfig, циклами выращивания.

`GrowCycleAutomationCanceller` ставит `cancelled` и сам stop не публикует. Stop делает AE3 janitor.

`PublishNodeConfigJob` шлёт конфиг в history-logger без секрета в открытом виде. Подпись ставит history-logger, потому что только он публикует на MQTT и уже держит секрет узла. Дублировать подпись в Laravel не нужно: узел проверяет подпись publisher.

`PythonBridgeService` подписывает команду, history-logger подпись игнорирует. На wire согласовано. Лишний доступ Laravel к секрету остаётся долгом, не блокером safety.

## Vue

`backend/laravel/resources/js/`: единый dashboard, зоны, устройства, алерты, рецепты. Inertia props и роли. В этом проходе UI не менялся. Критичных обходов командного пути в просмотренных страницах нет.

## Android

`mobile/app/android/`: операторский API, зоны, телеметрия, алерты, цикл. Provisioning scaffold не совпадает с captive portal ESP32 (`/api/provision` против `/wifi/connect`). Это отдельный клиентский дефект, не путь дозирования. В этом проходе не переписывался: контракт прошивки portal менять без стенда нельзя.

## Модель данных

Писатели разделены: history-logger — телеметрия и команды; AE3 — `ae_tasks`, lease, lifecycle intents; trigger — `zone_estop_sources`; aggregator — агрегаты. Runtime DDL запрещён тестом `test_no_runtime_schema_ddl.py`.

## Безопасность

| Контур | Состояние после прохода |
|---|---|
| HMAC команд | Работает: history-logger подписывает, прошивка проверяет |
| HMAC NodeConfig | Publisher подписывает; прошивка проверяет, если `sig` есть |
| MQTT ACL | Запись команд только у history-logger |
| MQTT TLS | Код готов; включение на живом брокере — чеклист |
| OTA-подпись | Не реализована, вне этого прохода |
| Dose stop | `run_pump duration_ms=0` |

## Наблюдаемость

Prometheus и Grafana описаны в `docker-compose.dev.yml`. Метрики history-logger и AE3 есть в dev-контуре. Production-сбор метрик этим проходом не проверялся.

## Тесты, CI, поставка

CI: `.github/workflows/ci.yml`, включая firmware host `tools/ci/test_firmware_host.sh`. Nightly Trivy #324 упал на filesystem scan коммита `4f7ab2c5` (ноябрь): `laravel/framework` CVE-2026-142610 / CVE-2026-142612 и `ws` CVE-2026-140009. На текущем `main` lock уже содержит `laravel/framework` v12.78.0 и `ws` 8.23.4, то есть версии с исправлением. Красный nightly не описывает текущий tip. Повторный scan нужен на актуальном `main`.

`.trivyignore.yaml` содержит исключения с `expired_at: 2026-12-01`. После истечения config scan может снова стать красным. Смена `USER` в supervisor-образах без миграции ownership ломает старт, поэтому исключение нельзя просто продлить молча: это отдельный ops-пункт чеклиста.

Полный AE suite этого прохода: 2059 passed на схеме `hydro_test` после Laravel-миграций.

## AE3

Граф workflow уже используется как guard переходов. Ready-стадии сходятся в один helper. `complete_on_ack` runtime больше не читает.

Коррекция/PID: `CorrectionPlanner.build_dose_plan` считает импульс, режет по `max_dose_ml`, `max_dose_ms` и `node_max_dose_ms`. Переписывать PID целиком нет оснований: существующие тесты фиксируют deadband, component policy, clamp и dual calibration. Решение — не менять формулу, а закрепить симуляцией повтор того же входа и потолок узла 60 с. Лимиты не ослаблены.

Отмена mid-dose раньше пропускала fail-safe и только поднимала алерт. Теперь janitor публикует stop дозирующих насосов ph/ec. Flow-probe по-прежнему не используется для dose-каналов: у них нет irr_state.

## Что остаётся на железо и production

См. `doc_ai/HARDWARE_PRODUCTION_CHECKLIST.md`.
