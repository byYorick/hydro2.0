# План исполнения: переработка AE3 и улучшения системы

**Дата:** 2026-12-29
**Статус:** plan. Пункт становится текущей работой только в рамках этого поручения.
**Правило пункта:** цель, критерий приёмки, статус, исполнитель. Статусы: `todo`, `doing`, `done`, `blocked`.
**Исполнители:** `я` — ядро AE3, этот агент. `Codex` — изолированные docs, CI и модуль `water_cycle`. Codex не берёт `ae3lite`. Промпты: `doc_ai/codex_prompts/`.

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.

Полная перепись AE3 одним коммитом не делается. Ниже поэтапная переработка: сначала safety, затем граф как проверяемый контракт переходов, затем упрощение runtime. Каждый пункт оставляет систему рабочей.

Инварианты, которые нельзя ослабить: E-STOP, interlock, fail-safe OFF, DONE-only, идемпотентность `cmd_id`, поздние и повторные подтверждения, recovery после restart, одна задача на зону, команды только через history-logger.

## Часть A. Переработка AE3

### A1. Зафиксировать текущие safety-инварианты тестами

- Цель: characterization до изменения логики.
- Приёмка: unit-тесты DONE-only, fail-safe flow-path, пропуска mid-dose и `TopologyRegistry.validate` зелёные.
- Статус: `done`. Исполнитель: `я`. Проверка: `pytest -q tests/unit/test_ae3lite_characterization_safety.py` — 14 passed.

### A2. Сделать граф workflow проверяемым

- Цель: статические и динамические рёбра собраны в одном модуле; недостижимые стадии и тупики ловятся тестом.
- Приёмка: `analyze_topology` для `two_tank`, `single_tank`, drip, lighting и diagnostics без unreachable/dead-end/missing refs.
- Статус: `done`. Исполнитель: `я`. Проверка: `pytest -q tests/unit/test_ae3lite_workflow_graph.py tests/unit/test_ae3lite_workflow_topology.py` — 40 passed.

### A3. Fail-safe после внешней отмены flow-path

- Цель: `cancelled` на стадии полива, наполнения, рециркуляции, долива или слива публикует OFF через history-logger и откатывает workflow, если зона не занята новой задачей.
- Приёмка: unit-тест публикации, повтор без маркера при ошибке публикации, mid-dose не запускает flow-stop. Командный контракт не меняется.
- Статус: `done`. Исполнитель: `я`. Проверка: `pytest -q tests/unit/test_ae3lite_cancelled_flow_fail_safe.py` — 3 passed.

### A4. E-STOP по защёлке `zone_estop_sources`

- Цель: активная защёлка останавливает check-стадию и коррекцию, даже если событие `storage_state` не прочиталось. Ошибка чтения — fail-closed.
- Приёмка: unit-тесты latch, ошибки чтения и неактивной защёлки. Probe по-прежнему не продолжает stage после E-STOP.
- Статус: `done`. Исполнитель: `я`. Проверка: `pytest -q tests/unit/test_ae3lite_estop_latch.py` и существующие estop handler-тесты.

### A5. Один TopologyRegistry на runtime

- Цель: убрать повторное создание реестра в safety и planning hot-path, сохранив тот же набор пакетов.
- Приёмка: существующие topology-тесты зелёные; вызовы идут через общий accessor.
- Статус: `done`. Исполнитель: `я`. Проверка: полный AE suite `2051 passed`.

### A6. Сверять переход стадии с графом

- Цель: `WorkflowRouter` отклоняет `next_stage`, которого нет среди разрешённых рёбер текущей topology.
- Приёмка: неизвестный переход даёт fail-closed, известные сценарии two_tank не меняются.
- Статус: `done`. Исполнитель: `я`. Проверка: полный AE suite `2055 passed`, включая integration.

### A7. Единый путь терминального завершения ready

- Цель: `complete_ready`, `completed_run`, `completed_skip` завершают задачу одним helper, имена стадий и события сохраняются.
- Приёмка: существующие router/handler тесты зелёные, внешний статус задачи не меняется.
- Статус: `done`. Исполнитель: `я`. Проверка: полный AE suite `2055 passed`.

### A8. Убрать мёртвый `complete_on_ack`

- Цель: не читать поле, которое контракт объявил no-op.
- Приёмка: gateway по-прежнему ждёт только `DONE`.
- Статус: `done`. Исполнитель: `я`. Проверка: полный AE suite `2055 passed`. Поле payload сохранено, gateway его больше не читает.

### A9. Документировать новый recovery отмены в ae3lite.md

- Цель: защищённый контракт recovery совпадает с кодом после A3 и A4.
- Приёмка: в `ae3lite.md` описаны cancelled fail-safe и проверка защёлки E-STOP.
- Статус: `done`. Исполнитель: `я`. Обновлены `ae3lite.md` §5.4 пункты 7 и 12.

### A10. Полный AE suite на hydro_test

- Цель: регрессия после A1–A9.
- Приёмка: pytest automation-engine на схеме после миграций. Без схемы пункт остаётся `blocked` с причиной.
- Статус: `done`. Исполнитель: `я`. Проверка: `pytest -q --timeout=120` на мигрированной `hydro_test` — `2055 passed`.

### A11. Correction/PID: не переписывать формулу, закрыть stop и симуляцию

- Цель: сохранить лимиты дозы и дать остановку насоса при отмене.
- Решение: ADR-0007. Формула planner не меняется. Добавлены stop `run_pump duration_ms=0` и симуляция повтора/потолка.
- Приёмка: planner-тесты и полный AE suite зелёные; mid-dose cancel публикует stop и flow OFF.
- Статус: `done`. Исполнитель: `я`. Разбор: `doc_ai/AE3_CORRECTION_PID_REVIEW.md`.

## Часть B. Система вне AE3

### B1. Удалить или изолировать прямой MQTT publish в `water_cycle.py`

- Цель: мёртвый обход history-logger не должен оставаться вызываемым.
- Приёмка: нет `publish` команд вне HL; тест water_cycle обновлён или модуль удалён, если не используется runtime.
- Статус: `todo`. Исполнитель: `Codex`. Промпт: `doc_ai/codex_prompts/B1_water_cycle_mqtt.md`.

### B2. Выровнять документальный drift mqtt-bridge 404/410

- Цель: `backend/services/README.md` совпадает с кодом.
- Приёмка: в README указан 404.
- Статус: `todo`. Исполнитель: `Codex`. Промпт: `doc_ai/codex_prompts/B2_mqtt_bridge_readme.md`.

### B3. Сделать protocol-check строгим для контрактных тестов

- Цель: `make protocol-check` не маскирует падение контрактных тестов.
- Приёмка: команда завершается ненулевым кодом при падении контракта. Chaos можно оставить отдельным nightly, если это явно записано.
- Статус: `todo`. Исполнитель: `Codex`. Промпт: `doc_ai/codex_prompts/B3_protocol_check.md`.

### B4. Подпись NodeConfig

- Цель: подпись покрывает весь JSON конфига, а не только `node_id|version|ts`.
- Приёмка: tamper channels ломает HMAC; после первой подписи unsigned отвергается; меньший `ts` отвергается.
- Статус: `done`. Исполнитель: `я`.

### B5. Разбор nightly Trivy

- Цель: прогнать scan текущего дерева и закрыть находки.
- Решение: filesystem HIGH/CRITICAL на lock-файлах чистый. Перевод Python-образов на `USER hydro` откатан: runtime на bind-mount и root-owned volumes не был проверен. Исключения DS-0002 возвращены с этой причиной.
- Статус: `done`. Исполнитель: `я`.

### B9. Stop `run_pump duration_ms=0` на всех узлах с этой командой

- Цель: ph, ec, pump и irrig принимают stop, в том числе при E-STOP, и не оставляют дозу без terminal.
- Статус: `done`. Исполнитель: `я`.

### B10. Убрать подпись команд в Laravel

- Цель: Laravel не читает `node_secret` ради подписи, которую history-logger всё равно пересчитывает.
- Статус: `done`. Исполнитель: `я`.

### B11. Android provisioning

- Цель: клиент совпадает с `POST /wifi/connect`.
- Решение: код уже отправляет этот контракт. Устаревшая строка в `ANDROID_APP_ARCH.md` исправлена. Железо — чеклист.
- Статус: `done`. Исполнитель: `я`.

### B6. Realhw E-STOP и полив

- Цель: подтвердить A3/A4 на узле.
- Статус: `blocked`. Исполнитель: не назначен. Причина: нужен физический `test_node` и MQTT 1884.

### B7. Production MQTT TLS и ACL

- Цель: закрыть plaintext в prod.
- Решение: код entrypoint, ACL и host-тесты безопасности брокера уже есть. Включение на живом брокере не делается из этого репозитория.
- Статус: `done` как проверка кода. Исполнитель: `я`. Живой брокер — чеклист.

### B8. Выровнять guide LOGIC_ARCH, REPO_MAPPING и TELEMETRY_PIPELINE

- Цель: обзорные guide совпадают с монорепозиторием и текущим ingest через history-logger.
- Приёмка: нет описания командного Python Router в обход history-logger; пример телеметрии использует `metric_type`.
- Статус: `todo`. Исполнитель: `Codex`. Промпт: `doc_ai/codex_prompts/B8_docs_drift.md`.

## Порядок

Ядро, последовательно: A1 → A2 → A3 → A4 → A5 → A6 → A7 → A8 → A9 → A10.

Параллельно Codex: B1, B2, B3, B8. Эти пункты не трогают `ae3lite`.

B1, B2, B3 и B8 остаются у Codex. B4, B5, B9, B10 и B11 закрыты в коде. Живое железо и production MQTT — чеклист.
