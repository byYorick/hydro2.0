"""T17. Isolated production TLS, credentials, bridge and Prometheus. No published ports."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote
import uuid

ROOT = Path(__file__).resolve().parents[2]
BRIDGE = ROOT / "backend/services/mqtt-bridge"
CONFIG = ROOT / "backend/configs/prod"
sys.path.insert(0, str(ROOT / "tools/mqtt"))
from prepare_node_credentials import prepare  # noqa: E402

PROM = "prom/prometheus:v3.13.1"
BROKER = "eclipse-mosquitto:2.0.22"
BLACKBOX = "prom/blackbox-exporter:v0.28.0"


def docker(*args, check=True):
    return subprocess.run(["docker", *args], text=True, capture_output=True, check=check, timeout=100)


def run(directory):
    prefix = "t17-" + uuid.uuid4().hex[:10]
    containers = []
    certs = directory / "certs"
    bundle = directory / "bundle"
    subprocess.run(["sh", BRIDGE / "generate_mqtt_certs.sh", certs], check=True, capture_output=True)
    prepare([], {"history_logger": "h"*40, "mqtt_bridge": "b"*40, "mqtt_probe": "p"*40}, bundle)
    # Test the exact production scrape and evaluation intervals.
    for source in [CONFIG / "prometheus.yml", CONFIG / "prometheus/alerts.yml", CONFIG / "blackbox.yml"]:
        target = directory / source.name
        target.write_text(source.read_text())
        target.chmod(0o644)
    (certs / "ca.crt").chmod(0o644)
    (bundle / "production.acl").chmod(0o644)

    def start(alias, *args):
        name = f"{prefix}-{alias}"
        containers.append(name)
        docker("run", "-d", "--name", name, "--network", prefix, "--network-alias", alias, *args)
        return name

    def query():
        expr = ('probe_success{job="mqtt-broker"} or mqtt_probe_success{job="mqtt-bridge"} '
                'or ALERTS{alertname=~"MQTTBrokerDown|MQTTSessionDown",alertstate="firing"}')
        url = "http://127.0.0.1:9090/api/v1/query?query=" + quote(expr)
        result = docker("exec", prom, "wget", "-Y", "off", "-qO-", url, check=False)
        if result.returncode:
            return {}
        return {s["metric"].get("alertname", s["metric"]["__name__"]): int(s["value"][1])
                for s in json.loads(result.stdout)["data"]["result"]}

    def wait_for(phase, tls, session, broker_alarm, session_alarm):
        # Guard detection latency separately from the external T18 delivery test.
        timeout = 60 if phase in ("auth_denied", "disconnected") else 115
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            data = query()
            state = (data.get("probe_success"), data.get("mqtt_probe_success"),
                     data.get("MQTTBrokerDown", 0), data.get("MQTTSessionDown", 0))
            print(round(time.monotonic() - started), phase, *state, flush=True)
            if phase == "auth_denied" and (state[0] != 1 or state[2]):
                raise AssertionError(f"Auth test lost TLS or raised a broker alarm: {state}")
            if state == (tls, session, broker_alarm, session_alarm):
                return
            time.sleep(3)
        raise AssertionError(f"{phase}: last observation {state}")

    docker("network", "create", "--internal", prefix)
    try:
        broker = start("mqtt", "--entrypoint", "sh", "-e", "MQTT_PLAINTEXT_ENABLED=0",
                       "-e", "MQTT_REQUIRE_STRONG_PASSWORDS=1",
                       "-v", f"{BRIDGE}/mosquitto-entrypoint.sh:/start.sh:ro",
                       "-v", f"{BRIDGE}/mosquitto.prod.conf:/mosquitto/config/mosquitto.conf:ro",
                       "-v", f"{bundle}/passwords:/mosquitto/config/passwords:ro",
                       "-v", f"{bundle}/production.acl:/mosquitto/config/acl:ro",
                       "-v", f"{certs}:/mosquitto/certs:ro", BROKER, "/start.sh")
        start("blackbox", "-v", f"{directory}/blackbox.yml:/etc/blackbox/blackbox.yml:ro",
              "-v", f"{certs}/ca.crt:/etc/blackbox/ca.crt:ro", BLACKBOX,
              "--config.file=/etc/blackbox/blackbox.yml")
        start("mqtt-bridge", "-w", "/app", "-e", "MQTT_PROBE_ENABLED=1",
              "-e", "MQTT_PROBE_PASS=" + "p"*40, "-e", "APP_ENV=testing",
              "-v", f"{certs}/ca.crt:/etc/mqtt/certs/ca.crt:ro",
              os.getenv("MQTT_TEST_BRIDGE_IMAGE", "hydro-t17-bridge"),
              "python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "9000")
        prom = start("prometheus", "--tmpfs", "/prometheus:mode=1777",
                     "-v", f"{directory}/prometheus.yml:/etc/prometheus/prometheus.yml:ro",
                     "-v", f"{directory}/alerts.yml:/etc/prometheus/alerts.yml:ro", PROM)
        started = time.monotonic()
        print("seconds phase TLS MQTT MQTTBrokerDown MQTTSessionDown", flush=True)
        wait_for("healthy", 1, 1, 0, 0)
        if docker("exec", broker, "nc", "-z", "localhost", "1883", check=False).returncode == 0:
            raise AssertionError("Unexpected plaintext listener")
        # Remove only the probe identity from the runtime copy. TLS stays up.
        docker("exec", broker, "sh", "-ec",
               "sed '/^mqtt_probe:/d' /tmp/mosquitto.passwords > /tmp/denied && "
               "cat /tmp/denied > /tmp/mosquitto.passwords && kill -HUP 1")
        wait_for("auth_denied", 1, 0, 0, 1)
        docker("stop", broker)
        wait_for("disconnected", 0, 0, 1, 1)
        docker("start", broker)  # fresh copy of the original password file
        wait_for("restored", 1, 1, 0, 0)
    finally:
        for name in reversed(containers):
            docker("rm", "-fv", name, check=False)
        docker("network", "rm", prefix, check=False)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work:
        run(Path(work))
