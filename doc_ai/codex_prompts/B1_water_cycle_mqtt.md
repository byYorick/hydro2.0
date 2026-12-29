# Промпт для Codex: B1

Скопируйте текст ниже целиком.

---

Роль: инженер Hydro 2.0. Работай только над пунктом B1 плана `doc_ai/IMPROVEMENT_EXECUTION_PLAN.md`.

Цель: убрать прямой MQTT publish команд из `backend/services/common/water_cycle.py`. Команды на узлы публикует только history-logger через `POST /commands`. Модуль сейчас не импортируется runtime AE3, но содержит обход: `mqtt_client.publish_json(..., {"cmd": "set_relay_state", ...})` около строки 555.

Контекст:
- Канон: `AGENTS.md`, `doc_ai/ARCHITECTURE_FLOWS.md`.
- Файл: `backend/services/common/water_cycle.py`.
- Тест: `backend/services/common/test_water_cycle.py`.
- Импортов из automation-engine, history-logger и Laravel нет, только тест.

Ограничения:
- Не публиковать MQTT из Laravel или automation-engine.
- Не добавлять новый Python-сервис и новый AE3 `task_type`.
- Не менять схему БД, MQTT-топики и payload контракта команд.
- Не ослаблять E-STOP, fail-safe и DONE-only.
- Не трогать `backend/services/automation-engine/ae3lite/**`: этот контур ведёт другой исполнитель.
- Не делать force-push и не пушить в `main`, если владелец отдельно не разрешил. Подготовь изменения в своей ветке.

Что сделать:
1. Найди все `publish_json` и иные прямые командные publish в `water_cycle.py`.
2. Если функция не используется runtime, удали мёртвый путь публикации или весь неиспользуемый исполнительный контур, сохранив читающие helpers, которые покрыты тестом.
3. Если путь нужно сохранить, команды должны идти только через клиент history-logger `POST /commands` с существующим контрактом. Не изобретай новый транспорт.
4. Обнови `test_water_cycle.py`.

Приёмка:
- В `water_cycle.py` нет прямой публикации командного MQTT.
- Тесты модуля зелёные.
- AE3, Laravel scheduler и history-logger не изменены.

Тесты:
```bash
cd backend/services && python -m pytest -q common/test_water_cycle.py
```

Зависимости: нет. Можно делать параллельно с A5–A8.
