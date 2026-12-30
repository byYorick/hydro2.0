#!/usr/bin/env bash
# Проверка готовности к запуску backend/docker-compose.prod.yml
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
ENV_FILE="${BACKEND_DIR}/.env.prod"
COMPOSE_FILE="${BACKEND_DIR}/docker-compose.prod.yml"
DOCKER_COMPOSE="${DOCKER_COMPOSE:-$(command -v docker-compose >/dev/null 2>&1 && echo docker-compose || echo "docker compose")}"

errors=0

fail() {
    echo "✗ $1" >&2
    errors=$((errors + 1))
}

ok() {
    echo "✓ $1"
}

require_file() {
    local path="$1"
    local label="$2"
    if [ ! -f "${path}" ]; then
        fail "${label} не найден: ${path}"
        return 1
    fi
    ok "${label}"
}

require_file "${ENV_FILE}" "backend/.env.prod"
# shellcheck disable=SC1090
set -a
source "${ENV_FILE}"
set +a

required_vars=(
    PUBLIC_HOST
    APP_URL
    APP_KEY
    POSTGRES_PASSWORD
    REDIS_PASSWORD
    REVERB_APP_KEY
    REVERB_APP_SECRET
    REVERB_ALLOWED_ORIGINS
    SANCTUM_STATEFUL_DOMAINS
    PY_API_TOKEN
    PY_INGEST_TOKEN
    LARAVEL_API_TOKEN
    HISTORY_LOGGER_AE_TOKEN
    MQTT_PROBE_PASS
    MQTT_MQTT_BRIDGE_PASS
    MQTT_AUTOMATION_ENGINE_PASS
    MQTT_HISTORY_LOGGER_PASS
    MQTT_ESP32_NODE_PASS
    NODE_SECRET_WRAP_PASSPHRASE
    GRAFANA_ADMIN_PASSWORD
    ALERTMANAGER_WEBHOOK_SECRET
    HYDRO_SITE_ID
    ALERTMANAGER_EXTERNAL_URL
    ALERTMANAGER_EXTERNAL_TOKEN
)

for var in "${required_vars[@]}"; do
    value="${!var:-}"
    if [ -z "${value}" ]; then
        fail "Пустая переменная: ${var}"
        continue
    fi
    case "${value}" in
        your-server.example.com|change-me|*example.com*)
            if [ "${var}" != "REVERB_APP_ID" ]; then
                fail "${var} содержит placeholder — задайте реальное значение"
            fi
            ;;
        esp32_pass|logger_pass|bridge_pass|automation_pass|python_service_pass)
            fail "${var} использует публичный dev-пароль"
            ;;
        admin)
            if [ "${var}" = "GRAFANA_ADMIN_PASSWORD" ]; then
                fail "GRAFANA_ADMIN_PASSWORD не может быть admin"
            fi
            ;;
    esac
done

if [ -n "${HISTORY_LOGGER_AE_TOKEN:-}" ]; then
    if [ "${HISTORY_LOGGER_AE_TOKEN}" = "${HISTORY_LOGGER_API_TOKEN:-}" ] || [ "${HISTORY_LOGGER_AE_TOKEN}" = "${PY_INGEST_TOKEN:-}" ]; then
        fail "HISTORY_LOGGER_AE_TOKEN должен отличаться от HISTORY_LOGGER_API_TOKEN и PY_INGEST_TOKEN"
    fi
fi

if [ "${errors}" -eq 0 ]; then
    ok "Обязательные переменные заданы"
fi

echo ""
echo "Проверка независимого маршрута Alertmanager..."
if ! python3 - <<'PYTHON'
import ipaddress
import os
import re
import sys
from urllib.parse import urlsplit

if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", os.environ.get("HYDRO_SITE_ID", "")):
    sys.exit("Проверьте HYDRO_SITE_ID")
url = os.environ.get("ALERTMANAGER_EXTERNAL_URL", "")
try:
    target = urlsplit(url)
    host = (target.hostname or "").rstrip(".")
    port = target.port
except ValueError:
    sys.exit("Некорректный адрес внешнего приёмника")
try:
    address = ipaddress.ip_address(host)
    local = address.is_loopback or address.is_unspecified or address.is_link_local
except ValueError:
    local = host in {"localhost", "laravel", "alertmanager", "prometheus"} or host.endswith(".localhost")
if (not url.startswith("https://") or not host or local or target.username is not None
        or target.query or target.fragment or any(c.isspace() for c in url)
        or host == os.environ.get("PUBLIC_HOST", "").lower().rstrip(".")
        or host.endswith((".invalid", ".example")) or port == 0):
    sys.exit("Требуется независимый HTTPS-приёмник без встроенных учётных данных")
token = os.environ.get("ALERTMANAGER_EXTERNAL_TOKEN", "")
if not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token) or token == os.environ.get("ALERTMANAGER_WEBHOOK_SECRET"):
    sys.exit("Требуется отдельный Bearer для внешнего приёмника")
PYTHON
then
    fail "Проверьте внешний адрес, объект и секрет Alertmanager"
fi
am_config="${BACKEND_DIR}/configs/prod/alertmanager/config.yml"
for required in 'url_file: /tmp/hydro-external-url' 'credentials_file: /tmp/hydro-external-token' 'credentials_file: /tmp/hydro-laravel-token' 'HydroSiteHeartbeat'; do
    if ! grep -Fq "$required" "$am_config"; then
        fail "Не настроены маршруты Alertmanager для внешнего приёмника и Laravel"
    fi
done

echo ""
echo "Проверка mounts и project name в production Compose..."
if ! ${DOCKER_COMPOSE} --env-file "${ENV_FILE}" -f "${COMPOSE_FILE}" config --format json | python3 -c '
import json, sys
from pathlib import Path
config = json.load(sys.stdin)
if config["name"] != "hydro-prod":
    sys.exit("Неверное имя Compose-проекта")
for name in ("prometheus", "alertmanager", "blackbox", "postgres-exporter", "redis-exporter"):
    service = config["services"].get(name, {})
    if not service or service.get("profiles") or service.get("depends_on"):
        sys.exit(f"Проверьте обязательный независимый запуск {name}")
def mount(service, target):
    return next(v for v in config["services"][service]["volumes"] if v["target"] == target)
if mount("laravel", "/backups")["source"] != "backups_data":
    sys.exit("Отсутствует том backups_data")
for service, target in [("mqtt", "/mosquitto/config/passwords"), ("mqtt", "/mosquitto/config/acl"),
                        ("history-logger", "/run/secrets/mqtt_node_passwords.json")]:
    path = Path(mount(service, target)["source"])
    if not path.is_file() or not path.stat().st_size:
        sys.exit(f"Проверьте файл для {service} {target}")
passwords = Path(mount("mqtt", "/mosquitto/config/passwords")["source"])
if not any(line.startswith("mqtt_probe:") for line in passwords.read_text().splitlines()):
    sys.exit("Обновите production bundle для mqtt_probe")
acl = Path(mount("mqtt", "/mosquitto/config/acl")["source"])
user = None
rights = []
for raw in acl.read_text().splitlines():
    line = raw.strip()
    if not line or line.startswith("#"):
        continue
    parts = line.split()
    if parts[0] == "user":
        user = parts[-1]
    elif user == "mqtt_probe" or parts[0] == "pattern":
        rights.append(" ".join(parts))
if rights != ["topic readwrite monitoring/mqtt/probe"]:
    sys.exit("Проверьте изоляцию mqtt_probe в production ACL")
certs = Path(mount("mqtt", "/mosquitto/certs")["source"])
for name in ("server.crt", "server.key", "ca.crt"):
    if not (certs / name).is_file():
        sys.exit(f"Отсутствует MQTT {name}")
if not (certs / "ca.crt").stat().st_mode & 0o004:
    sys.exit("Blackbox нужен доступ на чтение публичного ca.crt")
'; then
    fail "Production Compose не прошёл проверку"
fi

echo ""
if [ "${errors}" -gt 0 ]; then
    echo "Проверка не пройдена: ${errors} проблем(ы)." >&2
    exit 1
fi

echo "Конфигурация проверена. Доставка и эскалация требуют отдельной проверки T18."
