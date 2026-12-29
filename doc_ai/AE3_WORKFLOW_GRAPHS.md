# Графы логики AE3

**Дата:** 2026-12-29
**База:** `main` @ `9920f5c4`, сверка с `workflow_topology.py` и handlers.
**Статус:** guide. Исполняемый граф остаётся кодом.

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.

Статические рёбра задаёт `StageDef.next_stage` и correction-ветки. Динамические рёбра возвращают handlers. Проверка достижимости: `ae3lite.application.services.workflow_graph.analyze_topology`. На `two_tank` 47 стадий, недостижимых нет, тупиков нет. `single_tank` — тот же граф без `clean_fill_*`.

## FSM задачи

```mermaid
stateDiagram-v2
  [*] --> pending
  pending --> claimed: claim + zone lease
  claimed --> running: mark_running
  running --> waiting_command: команда опубликована
  waiting_command --> running: terminal DONE
  claimed --> pending: update_stage
  running --> pending: update_stage
  waiting_command --> pending: update_stage
  running --> completed
  running --> failed
  pending --> cancelled: Laravel GrowCycleAutomationCanceller
  claimed --> cancelled: Laravel
  running --> cancelled: Laravel
  waiting_command --> cancelled: Laravel
  completed --> [*]
  failed --> [*]
  cancelled --> [*]
```

`cancelled` пишет только Laravel. AE3 при переводе в manual пишет `failed` с `control_mode_switched_to_manual`.

## Подготовка two_tank

```mermaid
flowchart TD
  startup -->|ready| complete_ready
  startup -->|clean full или single_tank| solution_fill_start
  startup -->|clean empty| clean_fill_start
  clean_fill_start --> clean_fill_check
  clean_fill_check -->|полон| clean_fill_stop_to_solution
  clean_fill_check -->|retry| clean_fill_retry_stop --> clean_fill_start
  clean_fill_check -->|timeout / source empty| clean_fill_fail[terminal stop]
  clean_fill_stop_to_solution --> solution_fill_start
  solution_fill_start --> solution_fill_check
  solution_fill_check -->|цели| solution_fill_stop_to_ready --> complete_ready
  solution_fill_check -->|полон, цели нет| solution_fill_stop_to_prepare --> prepare_recirculation_start
  solution_fill_check -->|утечка / пустой источник / timeout| solution_fill_fail[terminal stop]
  prepare_recirculation_start --> prepare_recirculation_check
  prepare_recirculation_check -->|цели| prepare_recirculation_stop_to_ready --> complete_ready
  prepare_recirculation_check -->|окно| prepare_recirculation_window_exhausted --> prepare_recirculation_check
  prepare_recirculation_check -->|solution_min| prepare_recirculation_solution_low_stop --> startup
```

## Полив, долив, смена раствора

```mermaid
flowchart TD
  await_ready -->|ready| decision_gate
  decision_gate -->|run| irrigation_start --> irrigation_check
  decision_gate -->|skip| completed_skip
  irrigation_check -->|duration| irrigation_pump_stop --> irrigation_check
  irrigation_check -->|готово| irrigation_stop_to_ready --> completed_run
  irrigation_check -->|solution_min| irrigation_stop_to_setup --> startup
  solution_topup_guard -->|нужен| solution_topup_start --> solution_topup_check --> solution_topup_stop --> solution_topup_complete
  solution_topup_guard -->|не нужен| solution_topup_complete
  await_operator_drain_confirm --> solution_drain_start --> solution_drain_check --> solution_drain_stop_to_clean_fill
  solution_fill_stop_to_refill_confirm --> await_operator_refill_confirm --> prepare_recirculation_start
```

Check-стадии flow-path при manual/semi уходят в `manual_hold` после stop. Возврат в auto для полива идёт в `irrigation_stop_to_ready`, без повторного импульса насоса.

## Команда

```mermaid
flowchart TD
  allocate[ae_commands planner_step] --> publish[HL POST /commands]
  publish --> unconfirmed[published_unconfirmed]
  unconfirmed --> accepted[external_id связан]
  accepted --> poll{legacy status}
  poll -->|DONE| next[следующий шаг]
  poll -->|ERROR INVALID BUSY NO_EFFECT TIMEOUT SEND_FAILED| fail[fail задачи]
  poll -->|ACK SENT RUNNING| poll
  poll -->|ACCEPTED| violation[command_protocol_violation]
```

## Коррекция

```mermaid
stateDiagram-v2
  [*] --> corr_activate
  corr_activate --> corr_wait_stable
  corr_wait_stable --> corr_check
  corr_check --> corr_dose_ec
  corr_check --> corr_dose_ph
  corr_check --> corr_dilute_pulse
  corr_dose_ec --> corr_wait_ec --> corr_check
  corr_dose_ph --> corr_wait_ph --> corr_check
  corr_dilute_pulse --> corr_dilute_settle --> corr_check
  corr_check --> corr_deactivate
  corr_deactivate --> corr_done
```

## Более простой целевой контур

Текущий граф рабочий и покрыт тестами. Упрощение, которое не ослабляет safety:

1. Один реестр topology на процесс, а не новый `TopologyRegistry()` в каждом вызове.
2. Разрешённые переходы сверяются с графом до `update_stage`.
3. Отмена и fail идут через один fail-safe проход.
4. Терминальные `ready`-стадии остаются разными именами для событий, но завершаются одним путём.

Полная замена FSM новым движком в одном шаге отвергнута: слишком много safety-веток, которые сейчас держат тесты.