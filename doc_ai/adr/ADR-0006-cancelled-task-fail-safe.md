# ADR-0006. Отмена AE3-задачи обязана остановить flow-path

**Версия:** 0.1
**Дата:** 2026-12-29
**Статус:** `proposed`
**Метки:** разрыв — **live** на `9920f5c4`; закрытие — **planned** пунктом A3.

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.

## Связанные документы

- [AE3_IRR_FAILSAFE_AND_ESTOP_CONTRACT.md](../04_BACKEND_CORE/AE3_IRR_FAILSAFE_AND_ESTOP_CONTRACT.md)
- [IMPROVEMENT_EXECUTION_PLAN.md](../IMPROVEMENT_EXECUTION_PLAN.md)

## Контекст

`GrowCycleAutomationCanceller` переводит активные `ae_tasks` в `cancelled` и не публикует stop. Worker освобождает lease после тика, а check-стадия к этому моменту уже могла включить насос и клапаны и вернуть задачу в `pending`. Для `pending` worker задачу не claim'ит.

## Решение

AE3 janitor находит недавно отменённые flow-path задачи без маркера и публикует publish-only OFF через history-logger. Mid-dose не использует flow-probe: для `corr_dose_*` / `corr_wait_*` janitor публикует `run_pump` с `duration_ms=0` на каналы ph/ec. Workflow откатывается только если на зоне нет другой активной задачи.

## Альтернативы

- Laravel сам вызывает history-logger: дублирует AE3 safety-path и обходит единый fail-safe.
- Запретить Laravel писать `cancelled`: ломает текущий lifecycle цикла.

## Последствия

Отмена цикла перестаёт оставлять полив или наполнение включёнными, если AE3 worker жив. Если history-logger недоступен, маркер не пишется и следующий тик повторяет stop.

## Задачи

Hydro2 Автоматика: пункт A3. Hydro2 Бэк: не менять cancel SQL, пока AE3 не закрывает stop.

## Критерии приёмки

- Unit-тест: cancelled `irrigation_check` публикует fail-safe.
- Ошибка публикации не пишет маркер.
- Mid-dose не вызывает flow fail-safe.
