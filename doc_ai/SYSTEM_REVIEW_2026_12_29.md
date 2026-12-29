# Разбор системы Hydro 2.0

**Дата:** 2026-12-29
**База:** `main` @ `9920f5c4`
**Статус:** guide. Runtime определяется кодом. Этот документ не заменяет защищённые контракты.

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.

## Карта

```text
ESP32 → MQTT → history-logger → PostgreSQL → Laravel → Vue/Android
                     ↑
              automation-engine (AE3)
                     │
                     └── POST /commands → history-logger → MQTT
```

Команды на узлы публикует только `history-logger`. Laravel и AE3 в MQTT не пишут. Схема БД меняется только Laravel-миграциями.

| Слой | Владелец записи | Что читает |
|---|---|---|
| Конфигурация зон, рецепты, bundle | Laravel | AE3 SQL read-model |
| Телеметрия `telemetry_samples` / `telemetry_last` | history-logger | Laravel, AE3, aggregator |
| Команды `commands` | history-logger | AE3 poll, Laravel API |
| `ae_tasks`, lease, intents lifecycle исполнения | AE3 | Laravel |
| `zone_estop_sources` | trigger `hydro_capture_estop` | HL, Laravel, AE3 |

## Находки по влиянию

### Высокие

1. **Отмена цикла Laravel не останавливает flow-path.** `GrowCycleAutomationCanceller` ставит `ae_tasks.status=cancelled` без `POST /commands`. Если задача уже вернулась в `pending` после тика check-стадии, worker её не исполняет, а клапаны и насос могут остаться включёнными. Контраст: `SetControlModeUseCase` сначала делает fail-safe, потом fail. Доказательство: `backend/laravel/app/Services/GrowCycle/GrowCycleAutomationCanceller.php`, `backend/services/automation-engine/ae3lite/application/use_cases/set_control_mode.py`.
2. **HMAC NodeConfig на прошивке не проверяется.** `SECURITY_ARCHITECTURE.md` помечает подпись конфига как planned. `PublishNodeConfigJob` не вызывает `ConfigSignatureService`. Риск: при компрометации учётки history-logger узел примет чужой конфиг. Опора сейчас на MQTT ACL.
3. **Nightly Trivy красный.** Сигнал уязвимостей образов не работает как gate. Нужен разбор конкретных CVE; это отдельный ops-пункт.
4. **Мёртвый прямой MQTT publish** в `backend/services/common/water_cycle.py` (`set_relay_state` без HL). Из AE3 не импортируется. Опасен при повторном подключении.

### Средние

5. Документальный drift: `backend/services/README.md` пишет 410 для старых маршрутов mqtt-bridge, код и канон отвечают 404. `LOGIC_ARCH.md` и `REPO_MAPPING.md` описывают прежнюю раскладку репозиториев.
6. Laravel `CommandSignatureService` подписывает команду, history-logger подпись отбрасывает и подписывает сам. На wire это согласовано, в пути Laravel лишний секрет.
7. `make protocol-check` часть контрактных и chaos-проверок делает non-blocking.
8. `mqtt-bridge` остаётся в default `make up` как probe. Лишняя поверхность, не командный путь.
9. Mid-dose коррекции fail-safe flow-path намеренно пропускается: нет единого probe дозирующих насосов (`flow_path_guard.py`). При отмене во время дозы насос дозы может остаться активным до recovery-алерта.

### Низкие

10. `complete_on_ack` читается и отбрасывается.
11. Три терминальные стадии `complete_ready` / `completed_run` / `completed_skip` ведут в один handler `ready`.
12. `TopologyRegistry()` создаётся заново во многих hot-path местах. Это не гонка, но лишняя работа и риск разъехаться, если реестр когда-нибудь станет конфигурируемым.

## CI

Прогон #1004 упал на `migrate:fresh`: `function "hydro_estop_source" already exists`. Исправлено коммитом `efc60982` (`CREATE OR REPLACE`). Текущий `main` @ `9920f5c4`, CI #1006 — success. Это не регрессия текущей работы.

## Что держится

- Единственная публикация команд через history-logger.
- Одна активная задача на зону: partial unique и `ae_zone_leases`.
- Успех мутирующей команды только `DONE`; `ACK` не терминальный; `ACCEPTED` — protocol violation.
- E-STOP прошивки обесточивает актуаторы и не восстанавливает их после отпускания.
- Runtime DB roles и запрет DDL из runtime.
- Граф `two_tank` / `single_tank` после сверки статических и динамических рёбер достижим от входных стадий и не имеет тупиков, кроме терминалов. `lighting_tick` и `generic_cycle_start` — command batch из одной стадии.

## Границы проверки

Железо, realhw YAML и production не запускались. Полный AE pytest требует схему `hydro_test` после Laravel-миграций.