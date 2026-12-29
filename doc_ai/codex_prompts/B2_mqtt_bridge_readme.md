# Промпт для Codex: B2

Скопируйте текст ниже целиком.

---

Роль: инженер Hydro 2.0. Работай только над пунктом B2 плана `doc_ai/IMPROVEMENT_EXECUTION_PLAN.md`.

Цель: убрать документальный drift. `backend/services/README.md` пишет, что старые command routes mqtt-bridge отвечают 410. Код и канон отвечают 404.

Контекст:
- `backend/services/README.md`, абзац про `POST http://localhost:9000/bridge/zones/{zone_id}/commands`.
- Канон: `doc_ai/04_BACKEND_CORE/PYTHON_SERVICES_ARCH.md` и `backend/services/mqtt-bridge/README.md` уже говорят, что command/config routes удалены.
- Тест: `backend/services/mqtt-bridge/test_main.py` ожидает 404.

Ограничения:
- Меняй только документацию этого drift. Не возвращай маршруты mqtt-bridge.
- Не трогай AE3 runtime.
- Не меняй протокол.

Что сделать:
1. В `backend/services/README.md` замени 410 на 404 и убери формулировку, что роуты «живут до P1», если код их уже удалил.
2. Проверь, что `mqtt-bridge/README.md` и `PYTHON_SERVICES_ARCH.md` не противоречат этой правке. Если противоречат только README сервисов, ограничься им.

Приёмка:
- В `backend/services/README.md` для снятых command routes указан 404.
- Код не изменён.

Тесты: код не меняется. Достаточно сверки с `backend/services/mqtt-bridge/test_main.py`.

Зависимости: нет.
