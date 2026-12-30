# Аудит прошивок Hydro 2.0

**Дата:** 2026-12-30  
**База аудита:** `main` @ `14fd6f02`  
**Закрытие прохода:** `main` @ `055c7f84`  
**Статус:** пункты 1–19 закрыты в коде и контрактных документах; аппаратная приёмка остаётся на стенде

Поведение runtime сверено с кодом. Контракты MQTT, команд и NodeConfig не ослабляются.

## Область

Ноды: `ph_node`, `ec_node`, `climate_node`, `pump_node`, `light_node`, `relay_node`, `storage_irrigation_node`, `test_node`.  
Общий код: `firmware/nodes/common/components`, включая `node_framework`, драйверы, датчики, Wi-Fi, MQTT, NVS, setup portal.

Сборка CI: `espressif/idf:v5.5.7`. До этого прохода CI собирал `espressif/idf:release-v5.5`. Линии 6.x — отдельный мажор, в этот проход не входят.

## Что уже держит инварианты

- HMAC команд, окно `ts` 10 с, отказ без синхронизации времени.
- `run_pump duration_ms=0` останавливает насос на ph/ec/pump/storage.
- E-STOP на ph/ec/pump/storage/climate/relay: выходы OFF, отпускание не восстанавливает состояние.
- Link-loss гасит актуаторы через safe-mode callback, без auto-resume GPIO. Пока latch жив, ON отвергается.
- Dose limit fail-closed, лимит длительности дозы.
- Подпись NodeConfig по wire-байтам, rollback `ts`, latch только после реальной проверки.
- Boot path pump/relay ставит выходы в OFF после `gpio_config`.
- Task WDT panic включён: зависание перезагружает ноду, boot path гасит актуаторы.
- OTA в runtime нет. Таблицы разделов — только `factory`. Это совпадает со статусом `planned` в `OTA_UPDATE_PROTOCOL.md`.

## Находки и статус

### Критичные

1. **climate_node, E-STOP не гасит нагрев и PWM.**  
   **Закрыто** (`b866ac1d`, `f0fad0cc`). `estop_safe_state` вызывает `climate_node_force_all_actuators_off`. Реле и PWM гасятся через драйверы, без разбора NodeConfig. ON и `duty>0` отвергаются при E-STOP и при latch link-loss.

2. **ec_node, температурная компенсация EC не получает температуру раствора.**  
   **Закрыто** (`86173a4a`). DS18B20 на GPIO 4, свежая температура пишется в `config_storage_set_last_temperature`.

### Высокие

3. **relay_node без аппаратного E-STOP.** **Закрыто** (`3a29caf1`). GPIO 4, active-low.

4. **relay_node, сбой auto-off оставляет реле ON.** **Закрыто** (`3a29caf1`). Если таймер не взведён, реле сразу OPEN, ответ `ERROR`.

5. **test_node восстанавливает полив после E-STOP.** **Закрыто** (`07eda84a`).

6. **pump_node, неинициализированный `wifi_manager_config_t`.** **Закрыто** (`4eb20d6e`).

7. **Wi-Fi backoff спит в event handler.** **Закрыто** (`7621f83a`). Reconnect без `vTaskDelay` в обработчике WIFI_EVENT.

8. **Task WDT без panic.** **Закрыто** (`88f7c3dc`). `trigger_panic = true`, `CONFIG_ESP_TASK_WDT_PANIC=y` на всех нодах.

9. **relay_node отключает проверку переполнения стека.** **Закрыто** (`88f7c3dc`). Canary включён.

10. **EC calibrate отвечает DONE до конца калибровки модуля.** **Закрыто** (`eda40311`). Ожидание завершения и `CALC_ERR`.

### Средние

11. Latch подписи при пустом секрете. **Закрыто** (`5479f058`). Latch только после реальной проверки.

12. `TIMEOUT` нормализуется в `ERROR`, кэш хранит только `DONE`/`ERROR`. **Закрыто** (`5bc13063`). `TIMEOUT` канонический, кэш хранит все терминальные статусы.

13. После time sync retained `status=ONLINE` не публикуется сразу. **Закрыто** (`caff8621`). Периодический status task на climate/light по-прежнему отсутствует: это наблюдаемость, не контур безопасности. retained ONLINE после time sync закрывает исходный отказ.

14. В safe_mode нельзя послать `run_pump` с `duration_ms=0`. **Закрыто** (`5bc13063`). Stop насоса разрешён.

15. storage_irrigation блокирует ON при link-loss только пока MQTT не подключён. **Закрыто** (`d60e3d72`). Дополнительно (`f0fad0cc`) pump/relay/PWM драйверы отвергают ON, пока жив общий latch link-loss.

16. `pump_driver_force_deenergize` / `emergency_stop` при занятом mutex. **Закрыто** (`1b34442f`). GPIO гасится без mutex. Аналогично (`f0fad0cc`) реле и PWM climate_node.

17. `light_node` metric `LIGHT` vs `LIGHT_INTENSITY`. **Закрыто** (`ccd5b9a9`).

18. Документы называли Config HMAC planned. **Закрыто** (`d19793eb`, `055c7f84`). Runtime проверяет полный payload; канон, skill и `firmware/NODE_CONFIG_SPEC.md` совпадают с кодом.

19. Flash size 4MB в defaults climate/pump/relay. **Закрыто** (`88f7c3dc`). Профиль единый: 4MB, factory 1792K.

### Дополнительно закрыто в этом продолжении

20. **Реле и PWM climate не гасились при занятом mutex; climate OFF зависел от разбора NodeConfig.** **Закрыто** (`f0fad0cc`). Emergency stop пишет безопасный GPIO/duty до mutex.

21. **Медианный фильтр pH выделял память на каждом измерении.** **Закрыто** (`f87f5bc6`). Буфер статический.

### Не входит в этот проход

- Полноценный OTA, signed URL, anti-rollback eFuse. Нет слотов `ota_0`/`ota_1`, backend не публикует OTA-команду. Включать неподписанный OTA нельзя. Смена partition table требует полной USB-перепрошивки каждой ноды.
- Переход на ESP-IDF 6.x.
- INA209 calibration register: нужна сверка шунта на плате, иначе можно ухудшить порог сухого хода.
- Dual-slot NVS и шифрование flash.
- Hostname в setup portal и Android `/api/provision`.
- Периодический MQTT status на climate_node и light_node.
- Аппаратная прошивка и стендовая проверка E-STOP/EC/link-loss: код и CI это не закрывают.

## Решения

- Пункты 1–17 и 19 исправлены в коде, отдельные коммиты в `main`.
- Пункт 18 — контрактные документы совпадают с runtime, wire-формат не менялся.
- ESP-IDF: CI закреплён на `espressif/idf:v5.5.7`. Мажор 6.x не брать.
- OTA не включать. Подпись образов и anti-rollback eFuse не внедрять, пока нет dual-slot OTA и отдельного ключа. Обновление и откат — USB, шаги в `HARDWARE_PRODUCTION_CHECKLIST.md`.
- Совместимость: старые ноды без новой прошивки продолжают работать. Новые отказы (E-STOP, auto-off, подпись, latch link-loss) только ужесточают fail-closed.

## Проверки этого продолжения

- Host-тесты: `bash tools/ci/test_firmware_host.sh`.
- Контрактные тесты: schemas, runtime parity, `run_contract_tests.sh` — 96 passed.
- Локальная сборка ESP-IDF 5.5.7 всех восьми целей.
- CI `ci` и `Protocol Contract Tests` на `055c7f84` — green.

Размер образа CI (`idf.py size`, байт), `d350f30a` → `055c7f84`:

| Нода | Было | Стало | Δ |
|---|---:|---:|---:|
| ph_node | 985579 | 986031 | +452 |
| ec_node | 983251 | 983707 | +456 |
| pump_node | 1115105 | 1115617 | +512 |
| storage_irrigation_node | 1034611 | 1034859 | +248 |
| climate_node | 1192909 | 1193989 | +1080 |
| light_node | 1223092 | 1223280 | +188 |
| relay_node | 1007475 | 1008091 | +616 |
| test_node | 1260605 | 1260605 | 0 |

Все образы остаются внутри factory 1792K.
