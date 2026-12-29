# Промпт для Codex: B8

Скопируйте текст ниже целиком.

---

Роль: инженер Hydro 2.0. Работай только над пунктом B8 плана `doc_ai/IMPROVEMENT_EXECUTION_PLAN.md`.

Цель: убрать документальный drift в обзорных guide, не меняя runtime.

Контекст:
- `doc_ai/01_SYSTEM/LOGIC_ARCH.md` описывает монолитный «Python Router + Cycle Controllers» и пример телеметрии с полем `metric`.
- Канон телеметрии: `metric_type` в `doc_ai/05_DATA_AND_STORAGE/TELEMETRY_PIPELINE.md` и `firmware/schemas/telemetry.schema.json`.
- `doc_ai/01_SYSTEM/REPO_MAPPING.md` содержит плейсхолдеры `<firmware_*_repo>` при фактическом монорепозитории.
- `doc_ai/05_DATA_AND_STORAGE/TELEMETRY_PIPELINE.md` местами называет ingest «Python Router»; фактический writer — history-logger.
- Runtime SoT — код. Эти файлы — guide, не защищённый контракт. Защищённые контракты не переписывай без нужды.

Ограничения:
- Только документация.
- Не менять код, схему, MQTT и AE3.
- Не выдавать guide за новый канон. Сошлись на существующие контракты.
- Пиши по-русски.

Что сделать:
1. В `LOGIC_ARCH.md` опиши текущий поток: ESP32 → MQTT → history-logger → PostgreSQL → Laravel/Vue; автоматизация — AE3; команды только через history-logger.
2. В примере телеметрии используй `metric_type`, если пример претендует на текущий payload.
3. В `REPO_MAPPING.md` замени плейсхолдеры на пути монорепозитория: `firmware/`, `backend/laravel/`, `backend/services/`, `mobile/`.
4. В `TELEMETRY_PIPELINE.md` назови writer history-logger, если текст всё ещё говорит «Python Router».

Приёмка:
- В этих трёх файлах нет утверждения, что команды идут через отдельный Python Router в обход history-logger.
- Пример телеметрии не использует устаревшее поле `metric` как канон.
- Код не изменён.

Тесты: не требуются. Сверь пути с деревом репозитория.

Зависимости: нет.
