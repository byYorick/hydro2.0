# Проход по workflow AE3

**Дата:** 2026-12-29
**Статус:** guide.

## two_tank, single_tank, two_tank_drip_substrate_trays

Граф: startup, clean fill, solution fill, prepare recirculation, irrigation, topup, drain, correction. Проверены fail-safe prefixes в `flow_path_guard.py` и topology pack `fail_safe_on_flow=True`.

Сделано:
- отмена, fail, stale и startup recovery на mid-dose гасят насосы ph/ec и flow-path;
- без зеркала узла доза не планируется длиннее 60 с.

Не менялось: порядок стадий, operator confirm, terminal stop планы. Они уже fail-closed и покрыты тестами. Переписывать граф новым движком не стал: safety-ветки держатся существующими тестами.

## lighting_tick

Одна стадия `apply`, command batch, `fail_safe_on_flow=False`. Поливный OFF к свету не применяется. Отдельного дефекта в этом проходе не найдено.

## generic_cycle_start

Диагностический command batch без гидравлики. Flow fail-safe не нужен.

## greenhouse climate

Отдельный контур `greenhouse_climate/`, не stage graph зоны. `exhaust_fan_on` при несвежем датчике возвращает False. Команды идут через history-logger. Переписывать decision engine без новых полевых данных не стал.

## Коррекция

См. `AE3_CORRECTION_PID_REVIEW.md`. Формула PID сохранена. Закрыты stop дозы и потолок без зеркала узла.

## Подсистемы вне AE3

- NodeConfig HMAC: mbedTLS, общие векторы, совместимость с узлами без проверки подписи.
- `duration_ms=0`: HL, sim, ph/ec. Старая прошивка отвечает INVALID, импульс кончается таймером.
- B1/B2/B3/B8 остаются у Codex.
- Android provisioning и живой MQTT TLS — чеклист железа, не правка контракта в этом проходе.
