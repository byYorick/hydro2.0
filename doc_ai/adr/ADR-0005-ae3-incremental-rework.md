# ADR-0005. Поэтапная переработка AE3 без замены FSM

**Версия:** 0.1
**Дата:** 2026-12-29
**Статус:** `proposed`
**Метки:** текущий runtime — **live**; целевые шаги плана — **planned**.

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.

## Связанные документы

- [ae3lite.md](../04_BACKEND_CORE/ae3lite.md)
- [AE3_WORKFLOW_GRAPHS.md](../AE3_WORKFLOW_GRAPHS.md)
- [IMPROVEMENT_EXECUTION_PLAN.md](../IMPROVEMENT_EXECUTION_PLAN.md)

## Контекст

AE3 уже разложен на handlers, topology packs и command gateway. Граф `two_tank` достижим и не содержит тупиков. При этом переходы частично живут в handlers, а отмена из Laravel не проходит fail-safe. Полная замена движка одним шагом ломает safety-тесты и контракт recovery.

## Решение

Перерабатывать AE3 поэтапно: сначала закрыть safety-разрывы, затем сделать граф проверяемым контрактом переходов, затем упростить runtime. Внешние ingress, task types и MQTT-контракт не расширять.

## Альтернативы

- Полная перепись FSM: отвергнута из-за риска для E-STOP, lease и command recovery.
- Оставить только точечные фиксы: недостаточно для поручения упростить логику, но safety-фиксы остаются первыми шагами.

## Последствия

Каждый шаг отдельно проверяется и может быть откачен. Поведение команд и статусов для Laravel не меняется, кроме того что отменённая flow-path задача получает stop.

## Задачи

Hydro2 Автоматика: пункты A1–A10 плана.

## Критерии приёмки

- Safety-тесты A1–A4 зелёные.
- Граф topology проходит `analyze_topology`.
- Ingress и DONE-only не изменены.
