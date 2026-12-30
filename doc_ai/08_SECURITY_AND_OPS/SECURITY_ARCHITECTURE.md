# SECURITY_ARCHITECTURE.md
# Полная архитектура безопасности системы 2.0
# MQTT • LAN • Laravel API • Python Service • ESP32 • Tokens • Secrets • Docker

Документ описывает комплексную модель безопасности для гидропонной системы 2.0.
Файл предназначен для:
- backend‑разработчиков (Laravel),
- Python‑сервиса,
- архитекторов LAN/IoT,
- разработчиков прошивок ESP32,
- ИИ‑агентов.

Цель — создать защищённую, отказоустойчивую и расширяемую систему.


Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.
Breaking-change: обратная совместимость со старыми форматами и алиасами не поддерживается.

---

# 1. Основные принципы безопасности 2.0

1. **Zero‑Trust внутри LAN** 
 Каждый узел проверяет подлинность команд.

2. **Минимально необходимые права** 
 Узел может выполнять только команды по своему node_id.

3. **Разделение обязанностей** 
 - Python управляет MQTT и командами. 
 - Laravel управляет пользователями и UI. 
 - ESP32 управляет только собственными каналами.

4. **Защита от несанкционированного OTA** 
 Только сервер может инициировать OTA.

5. **Все операции должны быть журналируемыми** 
 События и алерты фиксируются в БД.

---

# 2. Слой безопасности MQTT

## 2.1. Dev-брокер (mosquitto.dev.conf)

Анонимные подключения **запрещены** (`allow_anonymous false`), включены `password_file` и `acl_file`.

`docker-compose.dev.yml` публикует MQTT `1883`, Postgres `5432` и Redis `6379` только на `127.0.0.1`. Контейнеры ходят друг к другу по сети compose. Для ESP32 в LAN задайте `MQTT_BIND_ADDR=0.0.0.0` (и при необходимости `POSTGRES_BIND_ADDR` / `REDIS_BIND_ADDR`).

Если `passwords.txt` отсутствует, `mosquitto-entrypoint.sh` собирает его из `MQTT_*_PASS`. Публичных паролей по умолчанию нет: пустая переменная останавливает entrypoint. `make ensure-dev-secrets` генерирует значения в `backend/.env` (и заменяет известные слабые `esp32_pass`, `logger_pass`, `bridge_pass`, `automation_pass`, `python_service_pass`). Grafana `GF_SECURITY_ADMIN_PASSWORD` тоже только из `GRAFANA_ADMIN_PASSWORD`. Файл паролей не коммитится.

`node_secret` не кладётся в MQTT NodeConfig открытым текстом. History-logger при заданном `NODE_SECRET_WRAP_PASSPHRASE` (должен совпадать с `mqtt.password` узла, обычно `MQTT_ESP32_NODE_PASS`) публикует `node_secret_enc`. Прошивка расшифровывает его и, если поля нет или расшифровка не удалась, оставляет секрет, уже записанный в NVS. Команды по-прежнему подписываются секретом из БД (`nodes.config.node_secret`).

Production `docker-compose.prod.yml` передаёт в сервис `history-logger` и `NODE_SECRET_WRAP_PASSPHRASE`, и `MQTT_ESP32_NODE_PASS` (оба обязательны, без значений по умолчанию). `setup-prod-env.sh` записывает passphrase равным `MQTT_ESP32_NODE_PASS`. Если переменные не доходят до контейнера, NodeConfig уходит без секрета и узел отвечает `missing_node_secret`.

## 2.2. Production

`mosquitto.prod.conf`: `allow_anonymous false`, `password_file`, `acl_file`, listener 1883.

TLS: `generate_mqtt_certs.sh` кладёт сертификат в `backend/services/mqtt-bridge/certs/`. Entrypoint добавляет listener **8883**, если есть `server.crt` и `server.key`. Клиенты: `MQTT_TLS=1`, `MQTT_PORT=8883`, `MQTT_CA_FILE`. После перевода всех клиентов — `MQTT_PLAINTEXT_ENABLED=0`. Пошагово: `configs/security/tls_mqtt_example.md`.

ACL (`backend/services/mqtt-bridge/acl`):

- `history_logger` — `readwrite hydro/#` (единственная широкая учётка: команды, config, телеметрия).
- `mqtt_bridge` — чтение status/lwt/heartbeat/telemetry.
- `mqtt_probe` — только readwrite `monitoring/mqtt/probe` в production. Отдельный пароль `MQTT_PROBE_PASS`, без прав на `hydro/#`.
- `automation_engine`, `python_service` — без топиков (AE пишет команды через REST history-logger).
- Dev-only `esp32_node` — pattern по `%c` (client id = `node_uid`): запись telemetry/status/heartbeat/lwt/diagnostics/error/config_report/command_response/event, чтение `config` и `command`. Плюс `node_hello`, `time/request` (write), `time/response` (read) и тот же набор на pre-bind `gh-temp` (command/config там тоже только чтение).

Старые прошивки с client id = MAC не попадут в зональные топики, пока их не перешьют этой версией `mqtt_manager`.

## 2.3. Подпись команд и конфигураций

### 2.3.1. Подпись команд

Каждая команда должна содержать HMAC‑подпись с timestamp:

```json
{
 "cmd": "dose",
 "params": {"ml": 1.0},
 "ts": 1737355500,
 "sig": "hmacsha256(node_secret, canonical_json(command_without_sig))"
}
```

`canonical_json` — каноническая JSON-строка команды без `sig`:
- ключи объектов отсортированы лексикографически,
- порядок массивов сохраняется,
- сериализация без пробелов,
- числа форматируются как в cJSON (int если целое, иначе 15/17 значащих),
- строки JSON-экранируются, UTF-8, слэши не экранируются.

**Допустимый offset — не более 10 секунд** (см. `HMAC_TIMESTAMP_TOLERANCE_SEC` в `firmware/nodes/common/components/node_framework/node_command_handler.c` и `_MAX_COMMAND_TS_OFFSET_SEC` в `backend/services/history-logger/command_service.py`). HL формирует `ts`, если он отсутствует, и всегда вычисляет `sig` сервером; caller-подпись не используется.

> История: ранние версии этого документа упоминали «не старше 30 секунд». Это устаревший прицел — реальный firmware/HL контракт `±10 сек`. Точка синхронизации с `COMMAND_VALIDATION_ENGINE.md` §4.1 и §5.1.

### 2.3.2. Подпись конфигураций

Каждая конфигурация узла должна содержать HMAC‑подпись с timestamp:

```json
{
 "node_id": "nd-001",
 "version": 3,
 "ts": 1737355500,
 "sig": "hmacsha256(node_secret, exact_json_bytes_without_sig)"
}
```

**Контракт:** узлы ESP32 проверяют HMAC точных JSON-байт без поля `sig`. Окно 60 секунд не используется; `ts` меньше уже принятого отвергается.

**Status: implemented.** history-logger подписывает точные байты NodeConfig без поля `sig` (`json.dumps` с `separators=(",", ":")`, `sig` добавляется последним). Прошивка проверяет HMAC этих байт, а не строку `node_id|version|ts`, поэтому изменение channels, limits или mqtt ломает подпись. До первой принятой подписи unsigned конфиг ещё принимается: первичная выдача и узлы без секрета не блокируются. После первой принятой подписи unsigned конфиг отвергается. `ts` меньше уже принятого отвергается; равный `ts` допустим для повторной доставки. Окно 60 секунд не используется. Ротация секрета подписывается текущим секретом; новый секрет приходит в `node_secret_enc`. См. ADR-0007.

---

# 3. Секреты узлов (Node Secrets)

Каждый узел получает уникальный секрет:

```
node_secret = random(32 bytes)
```

Он хранится в:
- таблице `nodes`,
- конфигурации ESP32 (NVS),
- переменных среды Python‑сервиса.

Используется для:
- HMAC подписи команд,
- валидации OTA.

---

# 4. API-безопасность (Laravel)

## 4.1. Аутентификация

Используется **Laravel Sanctum** (session-cookie для SPA + Personal Access Token / Bearer для API). Passport и JWT в проекте не подключены и не поддерживаются.

Middleware aliases:
- `auth.token` — `AuthenticateWithApiToken` (Session + Bearer)
- `auth:sanctum` — стандартный Sanctum guard для API-роутов
- `admin` — `EnsureAdmin`
- `role` — `EnsureUserHasRole` (со списком ролей в route definition)

Подробнее — `AUTH_SYSTEM.md`.

## 4.2. Права пользователей (Roles)

Роли:
- **admin** — доступ ко всему,
- **operator** — управление зонами,
- **viewer** — только просмотр,
- **agronomist** — управление grow-cycle и рецептами,
- **engineer** — инженерные операции и сервисная диагностика.

## 4.3. Ограничения API

Источник: `backend/laravel/routes/api.php`.

- **Стандартные API**: 120 запросов/мин/IP (production); 1000 (testing/e2e); 2000 (local). Переопределяется через `API_THROTTLE` env.
- **System endpoints** (`/api/system/health`, `/api/system/scheduler/metrics`): 300 запросов/мин/IP — выше для polling мониторинга.
- **Auth endpoints** (`/api/auth/login|logout|me`): 10 запросов/мин/IP + 5 неудачных попыток per `email|IP` (защита от брутфорса).
- **Node register** (`/api/nodes/register`): 10 запросов/мин на `node_uid`/`hardware_id` + burst 120/мин/IP bridge.
- **IP whitelist** для регистрации узлов: `services.node_registration.allowed_ips`. **Канонический тип значения — массив CIDR/IP-строк.** Middleware `NodeRegistrationIpWhitelist` ожидает массив; до миграции `2026_05_28_*` (и фиксации `config/services.php` той же датой) значение приходило строкой и whitelist де-факто пропускал любой запрос. После фикса значение приводится к массиву через `explode(',', ...)` + `array_map('trim')` в `services.php`. ENV: `NODE_REGISTRATION_ALLOWED_IPS` (значение через запятую). Default: `10.0.0.0/8,172.16.0.0/12,192.168.0.0/16`.
- Все изменения рецептов/зон логируются в `zone_events`.

## 4.4. Блокировки и дедупликация

### 4.4.1. Pessimistic Locking при публикации конфигураций

При публикации конфигурации узла используется pessimistic locking (SELECT FOR UPDATE) для предотвращения одновременной публикации одной и той же конфигурации.

### 4.4.2. Optimistic Locking при публикации конфигураций

Дополнительно используется optimistic locking через версионирование (updated_at timestamp) для проверки, что узел не был изменен во время публикации.

### 4.4.3. Advisory Lock для дедупликации

Используется PostgreSQL advisory lock для предотвращения одновременной публикации конфигурации одного узла из разных процессов/потоков.

### 4.4.4. Кеш-дедупликация

Дополнительный уровень защиты через кеш: конфигурации с одинаковым хешем не публикуются повторно в течение 60 секунд.

## 4.5. FormRequest и Policy

Все мутирующие операции защищены через:
- **FormRequest** классы для валидации входных данных
- **Policy** классы для проверки прав доступа
- **API Resource** классы для стандартизации ответов

Доступные Policy (`backend/laravel/app/Policies/`):
- `ZonePolicy` — управление зонами (view, update, setLive, manageCycle, ...)
- `DeviceNodePolicy` — управление узлами
- `CommandPolicy` — управление командами
- `GrowCyclePolicy` — управление grow-циклами (advance, pause, harvest, abort)
- `RecipeRevisionPolicy` — управление ревизиями рецептов
- `PlantPolicy` — каталог культур: чтение для любой роли, запись для `admin` / `operator` / `agronomist` / `engineer`. `viewer` не создаёт, не меняет и не удаляет растения
- `RecipePolicy` — то же разделение для рецептов. Страницы `/recipes/create` и `/recipes/{id}/edit` вызывают policy; API-мутации дополнительно закрыты `role`-middleware

Регистрация — `app/Providers/AuthServiceProvider.php`.

## 4.6. Доверенные proxy

`TrustProxies` не использует `*`. Список задаёт `TRUSTED_PROXIES` (через запятую: IP или CIDR). Если переменная не задана, доверяются только частные сети Docker/RFC1918: `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`. Пустая строка не доверяет никому. Значение `*` включает доверие любому proxy и в production не рекомендуется.

`X-Forwarded-For` от клиента вне этого списка не подменяет `request->ip()`.

---

# 5. Python Service Security

## 5.1. Ограничения

Python‑сервис:
- НЕ может выполнять команды вне MQTT,
- НЕ имеет доступа к UI,
- НЕ меняет рецепты/зоны.

## 5.2. Секреты и переменные среды

В docker:

```
PYTHON_DB_URL=
MQTT_USER=
MQTT_PASS=
NODE_SECRET_PATH=/secrets/nodes.json
```

## 5.3. Валидация команд

Перед отправкой узлу Python должен проверять:

1. channel разрешён? 
2. node принадлежит zone? 
3. команду отправил авторизованный пользователь? 
4. команда подписана? 

---

# 6. ESP32 Security

## 6.1. Защита OTA

**Status: planned / not implemented** (нет firmware OTA engine, нет `/api/ota/*`).

Target checks:
- SHA256,
- версия,
- signed URL,
- HMAC запроса / команды (dispatch через history-logger).

## 6.2. Защита команд

Каждая команда:
- проверяет timestamp (не старше 10 секунд),
- проверяет подпись.

## 6.3. Защита хранения секретов

Секреты хранятся в:
- secure NVS partition,
- не читаются через OTA,
- не выводятся в логи.

---

# 7. Docker Security

## 7.1. Сетевые ограничения

**Target prod posture:** изолированная Docker-сеть (`internal: true` / без publish лишних портов) + reverse-proxy только для UI/API.

**Текущий dev** (`backend/docker-compose.dev.yml`): обычный `bridge`, сервисы с `ports:` (8080, 5432, 9300, …) — **не** `internal: true`. Не описывать local-dev как закрытую сеть.

## 7.2. Разделение контейнеров

- MQTT
- Python-сервисы (AE / HL / mqtt-bridge)
- Laravel Backend
- PostgreSQL
- WebSockets (optional)
- Grafana (optional)

Каждый сервис — свой контейнер.

---

# 8. Стратегия резервного копирования

## 8.1. Что нужно бэкапить:

- PostgreSQL (полные и инкрементальные)
- .env Laravel
- .env Python
- MQTT ACL/пароли
- OTA‑файлы

## 8.2. Частота

- полные бэкапы — каждый день,
- инкрементальные — каждые 6 часов.

---

# 9. Политика обновления безопасности

## 9.1. Узлы ESP32

- обязательная проверка sha256,
- обязательная проверка подписи,
- откат при сбое OTA.

## 9.2. Python

- ежемесячные обновления зависимостей,
- запрет запуска кода извне.

## 9.3. Laravel

- обновление composer зависимостей,
- security patches,
- запрет на публичный доступ к /storage.

---

# 10. Правила для ИИ

ИИ может:
- улучшать проверку сигнатур,
- предлагать новые методы защиты,
- добавлять роли пользователей,
- улучшать мониторинг безопасности.

ИИ НЕ может:
- отключать подпись команд,
- ослаблять права пользователей,
- менять ACL MQTT на менее безопасный,
- отключать SECRET‑валидацию OTA.

---

# 11. Чек-лист безопасности перед релизом

1. MQTT закрыт для внешних сетей? 
2. Узлы имеют уникальные node_secret? 
3. Все команды подписаны HMAC с timestamp? 
4. Config HMAC реализован (§2.3.2): прошивка проверяет HMAC полного payload.
5. OTA sha256/подпись — **planned** (§6.1); runtime не реализован 

6. Laravel API защищён Sanctum? 
7. Tokens имеют роли? 
8. Rate limiting настроен для всех критичных эндпоинтов? 
9. IP whitelist настроен для регистрации узлов? 
10. Pessimistic/Optimistic locking используется при публикации конфигов? 
11. Advisory lock используется для дедупликации? 
12. FormRequest и Policy используются для всех мутирующих операций? 
13. Python использует Rate Limit команд? 
14. Docker network internal настроен? 
15. Бэкапы выполняются ежедневно? 
16. ACL MQTT актуальны?

---

# Конец файла SECURITY_ARCHITECTURE.md


## Исправления аудита 2026-11-14

Production MQTT требует индивидуальных username/password и явного ACL; см. [порядок миграции и ограничения проверки](AUDIT_FIXES_2026_11_14.md). Внутренний Laravel service middleware больше не принимает Sanctum по умолчанию. Config HMAC реализован: см. §2.3.2.
