# OPERATIONS_GUIDE.md
# Эксплуатация Hydro 2.0

**Сверено с кодом:** 2026-11-07. Команды dev ниже выполняются из корня репозитория. Production использует `backend/docker-compose.prod.yml` и `backend/.env.prod`; доступность host-портов отличается от dev.

Compatible-With: Protocol 2.0, Backend >=3.0, Python >=3.0, Database >=3.0, Frontend >=3.0.

## Ежедневные проверки

```bash
# Dev: состав и состояние контейнеров
docker compose -f backend/docker-compose.dev.yml ps
make logs SERVICE=laravel TAIL=100

# Production: использовать отдельный Compose/env
make prod-ps
make prod-logs SERVICE=laravel TAIL=100
```

Логи с `-f` следуют за выводом; завершение просмотра — Ctrl+C. Core-стек содержит MQTT, PostgreSQL, Redis, Laravel, history-logger, mqtt-bridge, AE3 и telemetry-aggregator. В dev мониторинг включается профилем `obs` (`make up-obs`). В production профиль `obs` добавляет Grafana. Для simulation и ML есть отдельные профили.

Dev HTTP-проверки:

```bash
curl -fsS http://localhost:8080/api/system/health
curl -fsS http://localhost:9300/health
curl -fsS http://localhost:9405/health/live
curl -fsS http://localhost:9405/health/ready
```

В production HL/AE/DB/Redis не публикуют эти host-порты. Проверять их нужно внутри Compose-сети или через отдельно настроенный monitoring. `mqtt-bridge` предоставляет `/metrics` и live-status probe; команды публикует только history-logger.

`/api/system/scheduler/metrics` использует `verify.scheduler.metrics`: при настроенном `AUTOMATION_LARAVEL_SCHEDULER_METRICS_TOKEN` нужен соответствующий Bearer token. UI алертов — `/alerts`; ack переводит ACTIVE в RESOLVED. Доступ к данным определяется ролью и scope пользователя.

## Расписания и хранение

Для просмотра Laravel Schedule в dev:

```bash
docker compose -f backend/docker-compose.dev.yml exec -T laravel php artisan schedule:list
```

`Schedule::command` описывает план, а не факт успешного запуска. Проверяйте scheduler process, логи, метрики pending intents/active tasks и результаты jobs. `schedule:test` выполняет выбранное задание и не является просмотром последнего запуска.

Фактические jobs из `routes/console.php`:

| Job | Расписание / роль |
|---|---|
| `telemetry:cleanup-raw` | ежедневно 02:00, default 30d |
| `logs:cleanup --days=30` | воскресенье 02:00 |
| `ae3:cleanup-old-tasks --days=90` | ежедневно 03:30 |
| `backup:full` | ежедневно 03:00; application scope по умолчанию, см. ниже |
| `rotate_backups.sh` | ежедневно 03:30 из настроенного backup script directory |

Непрерывный writer агрегатов — Python telemetry-aggregator. `telemetry:aggregate` и `commands:archive` / `zone-events:archive` не включены в Schedule. Сроки и ограничения — [DATA_RETENTION_POLICY.md](../05_DATA_AND_STORAGE/DATA_RETENTION_POLICY.md).

## Проверка бэкапов

Проверяйте manifest, exit code, состав архивов и пробное восстановление в отдельную БД. Дата файла, успешный zip или запись в Schedule не доказывают восстановимость всей системы.

Стандартный dev/prod Compose предоставляет `/scripts/backup` и read-only `/backup-sources`. `backup:full` использует активный Laravel config для БД и APP_KEY; создаёт application backup без Docker daemon. Manifest явно показывает scope и пропущенные компоненты; ошибка запрошенного компонента завершает команду ошибкой. Для включения volume-компонента требуется отдельное подготовленное окружение и `BACKUP_INCLUDE_DOCKER_VOLUMES=true`.

`mqtt_backup.sh` сохраняет доступные dev/prod конфиги, обязательные passwords/ACL и certs; deployment env/Compose входят в Python config archive. Архивы закрыты `umask 077`. Per-node secrets находятся в БД/NVS; полный backup не заменяет отдельную копию NVS устройств.

`backup:database` — отдельная Artisan-команда с собственной ротацией 7d; её наличие не закрывает backup конфигураций и Docker volumes. Порядок и границы восстановления — [BACKUP_AND_RECOVERY.md](BACKUP_AND_RECOVERY.md), диагностика — [RUNBOOKS.md](RUNBOOKS.md).

## Еженедельное и ежемесячное обслуживание

- Проверять рост raw/aggregates, логов, DLQ, очередь команд, свободное место и результаты очистки. `telemetry_daily` и archive tables не имеют автоматического TTL.
- Проверять действующие DB retention jobs: миграции могут пропустить Timescale/pg_cron при отсутствии extension или ошибке.
- Проверять восстановление выбранного dump в изолированную БД; полный DR — на отдельном стенде. Логический dump вместе с WAL не образует физический PITR.
- Сверять обновления зависимостей через lockfiles и CI, выполнять Composer/NPM audit в контейнере. Не подменять deployment произвольным `composer update` / `npm update` на работающем сервере.
- Проверять MQTT ACL/пароли/TLS, токены сервисов и обратную связь от устройств. Открытый порт 8883 не подтверждает, что listener с TLS запущен.

## Обновление приложения

Развёртывание выполняется из выбранного и проверенного revision; build, миграции и health checks описаны в [FULL_STACK_DEPLOY_DOCKER.md](../04_BACKEND_CORE/FULL_STACK_DEPLOY_DOCKER.md).

Для production используйте [порядок выпуска H19](../04_BACKEND_CORE/FULL_STACK_DEPLOY_DOCKER.md#production).
После `make prod-check` выполните `prod-prepare`, `prod-verify` и `prod-up` с одним
`RELEASE`. Миграции входят в `prod-up`. Проверьте готовность и журналы.
Сохраните существующий `APP_KEY` и секреты. Запуск `prod-seed` нужен только при инициализации.

Перед рестартом AE3 проверьте active tasks/commands и владение lease. После рестарта проверяйте recovery/reconcile, а не отправляйте повторную физическую дозу из-за отсутствия прогресса UI. Точные инцидентные процедуры — [RUNBOOKS.md](RUNBOOKS.md).

Добавление зон/нод проходит через Laravel API/UI и подтверждённый binding `config_report`. Увеличение числа экземпляров worker не заменяет проверку single-writer/fencing; ограничения одной инсталляции — [SINGLE_INSTANCE_SPOF_RUNBOOK.md](SINGLE_INSTANCE_SPOF_RUNBOOK.md).


## H18 · Независимое оповещение

В production Prometheus, Alertmanager, Blackbox и экспортёры PostgreSQL и Redis
входят в стандартный запуск. Они запускаются независимо от доступности
Laravel, БД и прикладных сервисов. Интерфейс Grafana добавляется через
`COMPOSE_PROFILES=obs`. Когда профиль отключён, Docker DNS может не найти
имя grafana. В этом случае Prometheus пишет диагностическое сообщение
об обнаружении целей, а цель Grafana не создаётся.

### Подготовка приёмника вне площадки

До `make prod-check` в защищённом `backend/.env.prod` задайте три значения.
Старые ключи Laravel, БД и устройств сохраняйте. Не запускайте генератор
окружения с `--force` при обновлении.

| Переменная | Назначение |
|---|---|
| `HYDRO_SITE_ID` | Стабильный уникальный код объекта. Допустимы латинские буквы, цифры, точка, дефис и подчёркивание. Первый символ — буква или цифра. До 128 символов |
| `ALERTMANAGER_EXTERNAL_URL` | Адрес HTTPS для стандартного webhook Alertmanager v4 с доверенной цепочкой сертификатов, без встроенного пароля, query и fragment. Приёмник должен сохранить связь с дежурным при потере сети и питания всей площадки |
| `ALERTMANAGER_EXTERNAL_TOKEN` | Отдельный Bearer для внешнего приёмника. Выдаётся принимающей стороной. Не использовать ключ Laravel или токены управления |

Выберите доверенный приёмник, которому разрешена передача меток и аннотаций
критических тревог. Предварительно зарегистрируйте объект, часовой пояс,
основную и резервную смены, порядок эскалации и допустимые интервалы из H03.
Проверка конфигурации не устанавливает внешних соединений. Запуск production
после настройки начнёт отправлять сообщения. В dev этих отправок нет.

### Что должен делать внешний приёмник

1. Проверять Bearer и `alerts[].labels.site`. Для `severity=critical`
   открывать инцидент по объекту и fingerprint, показывать название, объект,
   зону и действие из `annotations.action` либо инструкции по типу тревоги.
   Повторы объединять. Доставлять изменения `firing` и `resolved` независимо
   от Laravel. Отметку HTTP 2xx хранить отдельно от подтверждения человеком.
2. Для `HydroSiteHeartbeat` принимать только `firing` и строго возрастающее
   `annotations.observed_at` в Unix-секундах UTC. Проверять часы и отвергать
   отметки из будущего сверх допустимого рассогласования. Отдельно следить за
   отсутствием самого первого сигнала. Включить контроль для каждого
   зарегистрированного объекта заранее. Не использовать время последнего HTTP
   запроса как признак исправности. Alertmanager может повторить старый сигнал
   несколько раз после остановки Prometheus.
3. При истечении интервала открыть инцидент потери связи вне площадки.
   На испытательном стенде интервал равен 35 с от последней свежей отметки.
   Для площадки согласовать с H03. Дежурному передать код объекта и указание
   проверить питание, канал связи и местную защиту. Закрывать потерю связи
   только по новому свежему сигналу. Окончание старой тревоги само по себе
   не доказывает восстановление.
4. При отсутствии ответа дежурного вызвать резервную смену по независимому
   каналу согласно H03. Отметить доставку, подтверждение и восстановление.
   Внутренний repeat_interval Alertmanager не заменяет эскалацию без ответа.

Для T18 отдельно отключить тестовый Laravel, Prometheus и весь изолированный
стенд, оставив приёмник за границей отказа. Для каждого опыта записать
внешние отметки времени отказа, начала тревоги, получения сообщения,
эскалации при пропуске ответа, подтверждения и сообщения о восстановлении.
До подтверждения дежурным не считать доставку принятой. Контрольный прогон
`python3 tools/ci/test_alert_delivery.py` работает с имитаторами в закрытой сети Docker.
