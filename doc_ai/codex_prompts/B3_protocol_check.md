# Промпт для Codex: B3

Скопируйте текст ниже целиком.

---

Роль: инженер Hydro 2.0. Работай только над пунктом B3 плана `doc_ai/IMPROVEMENT_EXECUTION_PLAN.md`.

Цель: `make protocol-check` не должен маскировать падение контрактных тестов.

Контекст:
- `Makefile`, цель `protocol-check`.
- Сейчас legacy protocol и chaos запускаются с `|| echo "⚠️ ..."`, поэтому ошибка не валит цель.
- Nightly workflow: `.github/workflows/nightly.yml`.

Ограничения:
- Не ослаблять контрактные проверки.
- Не менять AE3 runtime и схему БД.
- Chaos можно оставить non-blocking только если это явно написано в `Makefile` и в плане. Контрактные `test_protocol_contracts.py` должны валить `protocol-check`.
- Команды backend по правилам репозитория рассчитаны на Docker. Если Docker недоступен, не подменяй проверку выдуманным успехом: опиши, что не удалось запустить.

Что сделать:
1. Убери `|| echo` у `test_protocol_contracts.py`.
2. Для `test_chaos.py` либо тоже сделай blocking, либо оставь non-blocking и явно напиши это в комментарии цели и в `doc_ai/13_TESTING/TESTING_OVERVIEW.md`, если такой файл описывает protocol-check.
3. Не меняй состав остальных шагов `protocol-check` без необходимости.

Приёмка:
- Падение `test_protocol_contracts.py` даёт ненулевой код `make protocol-check`.
- Поведение остальных обязательных шагов сохранено.

Тесты:
```bash
make protocol-check
```
Если полный `make protocol-check` недоступен без стека, проверь хотя бы синтаксис цели и что у контрактного pytest больше нет `|| echo`.

Зависимости: нет. Не пересекается с правками AE3.
