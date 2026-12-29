# Проход по workflow AE3

**Дата:** 2026-12-29
**Статус:** guide. Исполняемый граф — `workflow_topology.py`.

Проверены стадии, `next_stage`, correction-ветки и fail-safe. Новых упрощений, которые сохраняют safety и не ломают события оператора, в этом проходе нет. Ниже причина по каждому контуру.

## two_tank

47 стадий. Старт выбирает clean fill или solution fill. Check-стадии держат timeout, source empty и leak отдельными stop-планами, чтобы terminal error оставался различим в событиях. Слить эти stop-стадии в одну нельзя: у них разные `terminal_error` и разные тексты для оператора.

`prepare_recirculation_check` при успехе коррекции идёт в stop_to_ready, при исчерпании окна — обратно в check. Это не дубль: окно ограничено отдельно от химического успеха.

`irrigation_check` возвращается в себя после `irrigation_pump_stop` и после коррекции. Имена стадий разные, потому что pump stop — отдельный command plan, а correction — вложенный цикл. Схлопывание скрыло бы, какой насосный импульс уже завершён.

`manual_hold` общий для manual/semi. Возврат полива идёт в `irrigation_stop_to_ready` без повторного импульса. Это уже минимальный безопасный путь.

## single_tank

Тот же граф без `clean_fill_*`. Отдельная оптимизация не нужна: отличие только в отсутствии чистого бака.

## two_tank_drip_substrate_trays

Тот же stage graph, другой `irrigation_binding`. Менять стадии ради имени binding нельзя: план команд полива отличается, граф нет.

## Раствор: drain, refill confirm, topup

`await_operator_drain_confirm` и `await_operator_refill_confirm` — операторские ворота. Их нельзя убрать в автоматический переход: semi-auto требует подтверждения.

Topup имеет guard, start, check, stop, complete и три terminal stop. Guard пропускает start, если долив не нужен. Terminal stop разделены по причине. Объединение потеряет код ошибки.

## lighting_tick

Одна стадия `apply`, один command batch, без flow-path. Упрощать нечего. Fail-safe полива к свету не применяется.

## generic_cycle_start

Одна диагностическая стадия `startup`. Гидравлики нет.

## greenhouse climate

Отдельный tick, не zone stage graph. Решение rule-based: при несвежем датчике вытяжка выключается. Lease на теплицу отдельный от zone lease. Переписывать decision engine без новых полевых порогов не стал.

## Коррекция внутри гидравлики

`corr_activate → wait_stable → check → dose/wait → check → deactivate`. Последовательность нужна, чтобы доза не шла по нестабильному датчику и чтобы EC и pH не дозировались одним неподтверждённым шагом. Формула PID разобрана в `AE3_CORRECTION_PID_REVIEW.md`.

Сделанные safety-правки этого цикла: stop дозы, flow OFF на mid-dose, потолок 60 с без зеркала узла.
