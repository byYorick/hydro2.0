"""T18. Exercise the shipped alert routes with no host ports or external network."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
CONFIG = BACKEND / "configs/prod"


def docker(*args, check=True):
    return subprocess.run(["docker", *args], check=check, capture_output=True, text=True, timeout=120)


def exercise(directory):
    prefix = "t18-" + uuid.uuid4().hex[:10]
    containers = []
    certs = directory / "certs"
    subprocess.run(["sh", BACKEND / "services/mqtt-bridge/generate_mqtt_certs.sh", certs],
                   env={**os.environ, "MQTT_CERT_SAN": "DNS:receiver"}, capture_output=True, check=True)
    for source in [CONFIG / "prometheus.yml", CONFIG / "prometheus/alerts.yml",
                   CONFIG / "alertmanager/config.yml", BACKEND / "scripts/alertmanager-entrypoint.sh"]:
        path = directory / source.name
        path.write_bytes(source.read_bytes())
        path.chmod(0o644)

    def start(alias, *args):
        name = f"{prefix}-{alias}"
        containers.append(name)
        docker("run", "-d", "--name", name, "--network", prefix, "--network-alias", alias, *args)
        return name

    def events():
        lines = docker("logs", sink).stdout.splitlines()
        for line in lines:
            if not line.startswith("["):
                raise AssertionError("Invalid webhook destination or credentials")
            received, route, site, name, state, observed, action = json.loads(line)
            if site != "ci-18" or (route != "external" and name == "HydroSiteHeartbeat"):
                raise AssertionError(f"Incorrect site or route for {name}: {site} {route}")
            if route == "external":
                yield received, name, state, observed, action

    def wait_for(name, state, since):
        while time.time() - since < 60:
            for received, alert, status, observed, action in events():
                if alert != name or status != state or received < since:
                    continue
                if name == "HydroSiteHeartbeat" and float(observed) < since:
                    continue  # An old retry is not recovery.
                if not action:
                    raise AssertionError("Missing operator action")
                print(name, state, round(received - since, 1), "s", flush=True)
                return
            time.sleep(1)
        raise AssertionError(f"No {name} {state} within 60s")

    def check_loss(*services):
        print("Stopping", "Prometheus only" if len(services) == 1 else "Prometheus and Alertmanager", flush=True)
        stopped = time.time()
        docker("stop", *services)
        # Simulate the independent receiver. Silence is timed from the last
        # advancing Prometheus sample, never the last HTTP delivery.
        while time.time() - stopped < 60:
            fresh = max(float(ts) for _, name, state, ts, _ in events()
                        if name == "HydroSiteHeartbeat" and state == "firing")
            if time.time() - fresh >= 35:
                print("Heartbeat expired", round(time.time() - stopped, 1), "s", flush=True)
                break
            time.sleep(1)
        else:
            raise AssertionError("Loss was not detected")
        restarted = time.time()
        docker("start", *reversed(services))
        wait_for("HydroSiteHeartbeat", "firing", restarted)

    docker("network", "create", "--internal", prefix)
    try:
        sink = start("receiver", "--network-alias", "laravel",
                     "-v", f"{certs}:/certs:ro",
                     "-v", f"{ROOT}/tools/ci/fixtures/alert_receiver.py:/fixture.py:ro",
                     "python:3.11-slim", "python", "/fixture.py")
        am = start("alertmanager", "--entrypoint", "sh", "--tmpfs", "/tmp:mode=1777",
                   "--tmpfs", "/alertmanager:mode=1777", "-e", "ALERTMANAGER_EXTERNAL_REQUIRED=1",
                   "-e", "ALERTMANAGER_EXTERNAL_URL=https://receiver:8443/notify",
                   "-e", "ALERTMANAGER_EXTERNAL_TOKEN=outside", "-e", "ALERTMANAGER_WEBHOOK_SECRET=inside",
                   "-e", "SSL_CERT_FILE=/ca.crt", "-v", f"{certs}/ca.crt:/ca.crt:ro",
                   "-v", f"{directory}/config.yml:/config.yml:ro",
                   "-v", f"{directory}/alertmanager-entrypoint.sh:/start.sh:ro",
                   "prom/alertmanager:v0.28.1", "/start.sh", "--config.file=/config.yml",
                   "--storage.path=/alertmanager")
        started = time.time()
        prom = start("prometheus", "--tmpfs", "/prometheus:mode=1777", "-e", "HYDRO_SITE_ID=ci-18",
                     "-v", f"{directory}/prometheus.yml:/etc/prometheus/prometheus.yml:ro",
                     "-v", f"{directory}/alerts.yml:/etc/prometheus/alerts.yml:ro",
                     "prom/prometheus:v3.13.1", "--config.file=/etc/prometheus/prometheus.yml",
                     "--storage.tsdb.path=/prometheus", "--rules.alert.resend-delay=10s")
        wait_for("HydroSiteHeartbeat", "firing", started)
        wait_for("HydroSiteHeartbeat", "firing", time.time())
        stopped = time.time()
        docker("exec", sink, "touch", "/tmp/stop-laravel")
        wait_for("LaravelSchedulerUnavailable", "firing", stopped)
        restored = time.time()
        docker("exec", sink, "rm", "/tmp/stop-laravel")
        wait_for("LaravelSchedulerUnavailable", "resolved", restored)
        check_loss(prom)
        check_loss(prom, am)
    finally:
        for name in reversed(containers):
            docker("rm", "-fv", name, check=False)
        docker("network", "rm", prefix, check=False)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work:
        exercise(Path(work))
