# Разбор correction/PID AE3

**Дата:** 2026-12-29
**Статус:** guide. Формула runtime остаётся в коде.

## Что просмотрено

- `correction_planner.py`: `build_dose_plan`, deadband, sequential EC, сброс интеграла при смене направления pH.
- `correction_pid_math.py`: `_compute_amount_ml`, `_next_pid_state`, gap/gain cap, `max_dose_ml`, freeze интеграла при saturation.
- `correction_ph_planning.py` и `correction_ec_planning.py`: выбор канала, discard, clamp длительности.
- `correction_calibration.py`: `_dose_ml_to_ms`, `_resolve_max_dose_ms`, dual calibration.
- `correction_dose_accounting.py`: пересчёт `effective_ml` по ACK `duration_limited`.
- Обработчик `correction.py`: шаги `corr_dose_*` / `corr_wait_*`, persist PID только после маршрута дозы.
- Прошивка ph/ec: `dose` считает длительность из `ml`, `run_pump` ограничен 60 с, default `safe_limits.max_duration_ms`.

## Почему формулу не переписывали

Контур уже держит отдельные защиты: deadband, min interval, gap/gain cap против перелёта, controller и contract `max_dose_ml`, min dose discard, conditional integration, запрет отрицательной дозы EC, fail-closed без process gain. Существующие тесты planner покрывают эти ветки. Замена PID новым законом без стендовой химии увеличила бы риск дозы и не закрыла найденный разрыв потолков.

## Потолки 300 с и 60 с

Это разные ограничители.

- Firmware ph/ec по умолчанию режет импульс на `CORRECTION_NODE_ACTUATOR_MAX_DURATION_MS` = 60 с.
- Зонный `pump_calibration.max_dose_ms` по умолчанию тоже 60 с. Его можно поднять до 300 с только вместе с `safe_limits.max_duration_ms` узла. 300 с — потолок history-logger, не рабочий default.
- Если зеркало узла есть, planner берёт `min(zone, node)`.
- Если зеркала не было, planner раньше оставлял зонный cap. При зонном 300 с и узле 60 с AE планировал объём, который узел не доливал. Учёт мог поправиться только по ACK.

Решение: нет зеркала узла — planner не поднимается выше 60 с. Зона с длинным импульсом обязана иметь `max_duration_ms` в calibration snapshot. Тест `test_missing_node_cap_cannot_plan_past_firmware_default` фиксирует это. Тесты, которым нужен импульс 100–300 с, явно передают узловой cap.

## Симуляция

`test_ae3lite_correction_dose_bounds.py` повторяет один вход planner и проверяет потолок. Это регрессия, не замена разбора выше. Полный AE suite после правки cap: 2060 passed на `hydro_test`.
