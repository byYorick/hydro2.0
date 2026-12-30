# Аудит прошивок Hydro 2.0

**Дата:** 2026-12-30  
**База:** `main` @ `14fd6f02`  
**Статус:** аудит и план исполнения

Поведение runtime сверено с кодом. Контракты MQTT, команд и NodeConfig не ослабляются.

## Область

Ноды: `ph_node`, `ec_node`, `climate_node`, `pump_node`, `light_node`, `relay_node`, `storage_irrigation_node`, `test_node`.  
Общий код: `firmware/nodes/common/components`, включая `node_framework`, драйверы, датчики, Wi-Fi, MQTT, NVS, setup portal.

Сборка CI: `espressif/idf:release-v5.5`. На 2026-12-30 последний патч линии 5.5 — **v5.5.7**. Линии 6.x — отдельный мажор, в этот проход не входят.

## Что уже держит инварианты

- HMAC команд, окно `ts` 10 с, отказ без синхронизации времени.
- `run_pump duration_ms=0` останавливает насос на ph/ec/pump/storage.
- E-STOP на ph/ec/pump/storage/climate-форточках: выходы OFF, отпускание не восстанавливает состояние.
- Link-loss гасит актуаторы через safe-mode callback, без auto-resume GPIO.
- Dose limit fail-closed, лимит длительности дозы.
- Подпись NodeConfig по wire-байтам, rollback `ts`, latch после проверенной подписи.
- Boot path pump/relay ставит выходы в OFF после `gpio_config`.
- OTA в runtime нет. Таблицы разделов — только `factory`. Это совпадает со статусом `planned` в `OTA_UPDATE_PROTOCOL.md`.

## Находки

### Критичные

1. **climate_node, E-STOP не гасит нагрев и PWM.**  
   `estop_safe_state` в `climate_node_control.c:332` вызывает только `control_tick`, который останавливает форточки и вытяжку. Полный OFF реле/PWM есть только в safe-mode callback `climate_node_framework_integration.c:718`.  
   `handle_set_relay` (`:250`) и `handle_set_pwm` (`:302`) не проверяют `actuator_failsafe_is_latched()`. Команда ON проходит при зажатом E-STOP.

2. **ec_node, температурная компенсация EC не получает температуру раствора.**  
   `ec_node_framework_integration.c:171` читает `config_storage_get_last_temperature`. Запись `config_storage_set_last_temperature` нигде не вызывается. Компенсация остаётся около 25 °C. На ec_node нет опроса DS18B20. GPIO 27 на этой плате занят насосом B, копировать пин ph_node нельзя.

### Высокие

3. **relay_node без аппаратного E-STOP.** Реле `fill_valve` / `water_control` / `drain_valve` включаются по MQTT. Link-loss гасит их через safe-mode, локальной кнопки нет. `relay_node_framework_integration.c` не подключает `actuator_failsafe`.

4. **relay_node, сбой auto-off оставляет реле ON.** `relay_node_schedule_auto_off` при ошибке таймера только пишет лог (`:247-279`). Обработчик всё равно отвечает `ACK` (`:543-545`).

5. **test_node восстанавливает полив после E-STOP.** `test_node_app.c:1816-1841` возвращает насос и клапаны из снимка. Production `storage_irrigation_fw_fail_safe.c` этого не делает.

6. **pump_node, неинициализированный `wifi_manager_config_t`.** `pump_node_init.c:192-204` задаёт только ssid/password. Поля reconnect читаются из стека.

7. **Wi-Fi backoff спит в event handler.** `wifi_manager.c:112` вызывает `vTaskDelay` до 60 с внутри обработчика WIFI_EVENT.

8. **Task WDT без panic.** `node_framework.c:154` ставит `trigger_panic = false`. При `CONFIG_ESP_TASK_WDT_INIT` `node_watchdog.c:48` не меняет уже поднятый TWDT. В committed/default sdkconfig panic выключен. Зависшая задача не гарантирует reboot и boot-OFF.

9. **relay_node отключает проверку переполнения стека.** `relay_node/sdkconfig.defaults:91` — `CONFIG_FREERTOS_CHECK_STACKOVERFLOW_NONE`.

10. **EC calibrate отвечает DONE до конца калибровки модуля.** `trema_ec_calibrate` (`trema_ec.c:530`) возвращает успех сразу после записи команды. У pH есть ожидание и проверка `CALC_ERR`.

### Средние

11. Подпись конфига при пустом секрете не проверяется, но после apply latch `cfg_sig_req` всё равно ставится (`node_config_handler.c:341-453`). Первая выдача без секрета нужна, запирать узел по непроверенной подписи нельзя.

12. `TIMEOUT` нормализуется в `ERROR` (`node_command_handler.c:167`). Кэш идемпотентности хранит только `DONE`/`ERROR` (`:1360`).

13. После time sync retained `status=ONLINE` не публикуется сразу (`mqtt_manager.c:1386`). У climate/light нет периодического status task.

14. В safe_mode нельзя послать `run_pump` с `duration_ms=0` (`node_safe_mode_policy.c`). OFF реле уже разрешён.

15. storage_irrigation блокирует ON при link-loss только пока MQTT не подключён (`storage_irrigation_fw_commands.c:145`). Пока latch жив, ON должен быть запрещён независимо от MQTT.

16. `pump_driver_force_deenergize` при занятом mutex оставляет внутренний state «running» (`pump_driver.c:727`). `pump_driver_emergency_stop` при timeout mutex не трогает GPIO (`:746`).

17. `light_node` в channel map пишет metric `LIGHT`, телеметрия публикует `LIGHT_INTENSITY`.

18. Документы всё ещё называют Config HMAC planned. Runtime уже проверяет полный payload.

19. Flash size в defaults climate/pump/relay не везде зафиксирован как 4MB, factory 1792K при этом влезает и в 2MB. Профиль должен быть единым: 4MB.

### Не входит в этот проход

- Полноценный OTA, signed URL, anti-rollback eFuse. Нет слотов `ota_0`/`ota_1`, backend не публикует OTA-команду. Включать неподписанный OTA нельзя. Смена partition table требует полной USB-перепрошивки каждой ноды.
- Переход на ESP-IDF 6.x.
- INA209 calibration register: нужна сверка шунта на плате, иначе можно ухудшить порог сухого хода.
- Dual-slot NVS и шифрование flash.
- Hostname в setup portal и Android `/api/provision`.

## Решения

- Исправить пункты 1–17 в коде, каждый пункт отдельным коммитом в `main`.
- Пункт 18 — обновить контрактные документы вместе с уже существующим runtime, без смены wire-формата.
- ESP-IDF: закрепить CI на `espressif/idf:v5.5.7`. Мажор 6.x не брать.
- OTA не включать. Обновление и откат — USB, шаги в `HARDWARE_PRODUCTION_CHECKLIST.md`.
- Совместимость: старые ноды без новой прошивки продолжают работать. Новые отказы (E-STOP, auto-off, подпись) только ужесточают fail-closed.

## План исполнения

1. climate_node: полный OFF на E-STOP и запрет ON/`duty>0` при latch.
2. relay_node: E-STOP GPIO 4, запрет ON, fail-closed auto-off.
3. test_node: после E-STOP не восстанавливать полив.
4. pump_node: нулевая инициализация Wi-Fi config.
5. Wi-Fi reconnect без сна в event handler.
6. ec_node: DS18B20 на GPIO 4, запись температуры, компенсация по свежему измерению.
7. EC calibrate: ждать завершения и `CALC_ERR`.
8. Config latch только после реальной проверки подписи.
9. `TIMEOUT` и полный кэш терминальных статусов.
10. `status=ONLINE` сразу после time sync.
11. safe_mode разрешает stop насоса.
12. link-loss latch запрещает ON без оглядки на MQTT.
13. Синхронизация pump state после force deenergize; emergency stop гасит GPIO без mutex.
14. Task WDT panic и canary stack на actuator-нодах; flash 4MB в defaults.
15. light metric `LIGHT_INTENSITY`.
16. Документы HMAC, чеклист прошивки и отката, пин ESP-IDF v5.5.7.
17. Сборка всех нод, host-тесты, protocol/node-sim, размеры, полный CI.
