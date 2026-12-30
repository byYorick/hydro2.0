"""H19. Local, single-host production releases. No implicit build, pull or DB downgrade."""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import qualify_release_images as images

ROOT = images.ROOT
BACKEND = ROOT / "backend"
STATE = BACKEND / ".releases"
COMPOSE = ["docker", "compose", "--env-file", str(BACKEND / ".env.prod"),
           "-f", str(BACKEND / "docker-compose.prod.yml")]
APPLICATIONS = [name for name, _, _ in images.BUILDS]
WORKERS = ["laravel", "automation-engine", "history-logger", "mqtt-bridge", "telemetry-aggregator"]
MONITORING = ["prometheus", "alertmanager", "blackbox", "postgres-exporter", "redis-exporter"]
ID = re.compile(r"sha256:[0-9a-f]{64}")


def run(*command):
    # Compose diagnostics and migration output can include credentials.
    return subprocess.run(command, cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, check=True).stdout


def site_config():
    model = json.loads(run(*COMPOSE, "config", "--format", "json"))
    services = model["services"]
    required = set(APPLICATIONS) | set(images.INFRA)
    if model["name"] != "hydro-prod" or set(services) - {"grafana"} != required:
        raise ValueError("Unexpected production service set")
    for name, ref in images.INFRA.items():
        if services[name]["image"] != ref:
            raise ValueError(f"Unexpected image for {name}")
    for name, context, dockerfile in images.BUILDS:
        build = services[name]["build"]
        if Path(build["context"]) != ROOT / context or build["dockerfile"] != dockerfile:
            raise ValueError(f"Unexpected build for {name}")
    if services["laravel"]["environment"].get("HYDRO_RELEASE_REQUIRED") != "1":
        raise ValueError("Missing scheduler gate")
    # Keep interpolated values, TLS files and credentials out of the manifest.
    digest = hashlib.sha256(json.dumps(model, sort_keys=True).encode())
    for name, target in [("mqtt", "/mosquitto/config/passwords"), ("mqtt", "/mosquitto/config/acl"),
                         ("history-logger", "/run/secrets/mqtt_node_passwords.json")]:
        mounts = {v["target"]: v["source"] for v in services[name]["volumes"]}
        digest.update(hashlib.sha256(Path(mounts[target]).read_bytes()).digest())
    certs = BACKEND / "services/mqtt-bridge/certs"
    for filename in ("server.crt", "server.key", "ca.crt"):
        digest.update(hashlib.sha256((certs / filename).read_bytes()).digest())
    if "grafana" in services:
        for path in sorted((BACKEND / "configs/prod/grafana").rglob("*")):
            if path.is_file():
                digest.update(str(path.relative_to(ROOT)).encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return {"fingerprint": digest.hexdigest(), "services": services,
            "frontend": services["laravel"]["build"]["args"]}


def verify(manifest, site):
    if (manifest.get("format_version") != 1 or manifest.get("qualification_only") is not False
            or manifest.get("status") != "built"):
        raise ValueError("Expected a completed site build, not a plan or qualification image")
    if manifest["source"]["dirty"] or manifest["source"] != images.source_identity():
        raise ValueError("Checkout does not match the release")
    if manifest["site_config_sha256"] != site["fingerprint"]:
        raise ValueError("Production configuration changed")
    rows = manifest["results"]
    ids = {row["service"]: row["Id"] for row in rows}
    if set(ids) != set(site["services"]) or len(rows) != len(ids):
        raise ValueError("Incomplete or duplicate image set")
    refs = {row["service"]: row["image"] for row in manifest["builds"]}
    for row in rows:
        name, image = row["service"], row["Id"]
        expected = refs[name] if name in APPLICATIONS else site["services"][name]["image"]
        if row["image"] != expected or not ID.fullmatch(image):
            raise ValueError(f"Invalid image reference for {name}")
        local = images.image_metadata(image)
        # Registry aliases may be added or removed without changing the content.
        if any(local[key] != row[key] for key in ("Id", "Architecture", "Os")):
            raise ValueError(f"Local image mismatch for {name}")
    return ids


def deploy(compose, ids, release_id, mode, check_inputs, record):
    """Stop writers before migrations. A failed stage leaves dispatch disabled."""
    def up(names, *, recreate=False):
        compose("up", "-d", "--no-deps", "--no-build", "--pull", "never",
                "--wait", "--wait-timeout", "240", *(["--force-recreate"] if recreate else []), *names)
        for name in names:
            cid = compose("ps", "-q", name).strip()
            if not cid or run("docker", "inspect", "-f", "{{.Image}}", cid).strip() != ids[name]:
                raise ValueError(f"Unexpected running image for {name}")

    def artisan(*args):
        compose("run", "--rm", "-T", "--no-deps", "--pull", "never", "--entrypoint", "php",
                "--name", "hydro-prod-release-check", "laravel", "artisan", *args)

    stage = "stop"
    try:
        # --no-deps prevents a health dependency from starting Laravel or AE3.
        record(stage)
        compose("stop", *WORKERS)
        if compose("ps", "-q", *WORKERS).strip():
            raise ValueError("Application containers are still running")
        stage = "infrastructure"
        record(stage)
        up(MONITORING)
        up(["db", "redis", "mqtt"])
        if mode != "rollback":
            stage = "migrate"
            record(stage)
            artisan("migrate", "--force", "--no-interaction")
        stage = "schema"
        record(stage)
        artisan("release:check")
        check_inputs()
        if mode == "migrate":
            record("migrated_dispatch_off")
            return
        stage = "readiness"
        record(stage)
        up(["laravel", "telemetry-aggregator"], recreate=True)
        up(["mqtt-bridge", "history-logger"], recreate=True)
        if "grafana" in ids:
            up(["grafana"])
        up(["automation-engine"], recreate=True)
        stage = "verify"
        record(stage)
        check_inputs()
        compose("exec", "-T", "laravel", "php", "artisan", "release:check")
        stage = "dispatch"
        record(stage)
        compose("exec", "-T", "laravel", "sh", "-ec",
                'test "$HYDRO_RELEASE_ID" = "$1"; printf "%s" "$1" > /etc/hydro/approved', "sh", release_id)
        record("ready")
    except BaseException:
        try:
            record("failed_" + stage)
        finally:
            compose("stop", *WORKERS)
        raise


def apply(manifest, mode):
    site = site_config()
    ids = verify(manifest, site)
    release_id = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()

    def check_inputs():
        if verify(manifest, site_config()) != ids:
            raise ValueError("Release inputs changed during deployment")

    def record(stage):
        event = {"utc": datetime.now(timezone.utc).isoformat(), "release": release_id,
                 "revision": manifest["source"]["commit"], "mode": mode, "stage": stage}
        with (STATE / "journal.jsonl").open("a") as log:
            log.write(json.dumps(event) + "\n")
            log.flush()
            os.fsync(log.fileno())
        print(stage, flush=True)

    with tempfile.NamedTemporaryFile(mode="w", suffix=".yml") as overlay:
        overlay.write("services:\n")
        for name, image in ids.items():
            overlay.write(f"  {name}:\n    image: {image}\n    pull_policy: never\n")
            if name in APPLICATIONS:
                overlay.write("    build: !reset null\n")
            if name == "laravel":
                overlay.write(f'    environment:\n      HYDRO_RELEASE_ID: "{release_id}"\n')
        overlay.flush()

        def compose(*args):
            return run(*COMPOSE, "-f", overlay.name, *args)

        resolved = json.loads(compose("config", "--format", "json"))["services"]
        if {name: s["image"] for name, s in resolved.items()} != ids:
            raise ValueError("Compose did not preserve the image IDs")
        if any("build" in s or s["pull_policy"] != "never" for s in resolved.values()):
            raise ValueError("Unexpected build or pull policy")
        if resolved["laravel"]["environment"].get("HYDRO_RELEASE_ID") != release_id:
            raise ValueError("Compose did not preserve the release gate")
        if mode == "verify":
            print("Release inputs verified. No services started.")
            return
        deploy(compose, ids, release_id, mode, check_inputs, record)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["prepare", "verify", "up", "migrate", "rollback"])
    parser.add_argument("--release", required=True, help="Local release name in backend/.releases")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,100}", args.release):
        parser.error("Use a nonempty lowercase release name")
    STATE.mkdir(mode=0o700, exist_ok=True)
    output = STATE / args.release
    with (STATE / "deploy.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        subprocess.run(["bash", "backend/scripts/check-prod-ready.sh"], cwd=ROOT, check=True)
        if args.mode == "prepare":
            site = site_config()
            build = argparse.Namespace(tag=args.release, output=output, plan=False, export_images=False)
            if images.qualify(build, site=site):
                return 1
        manifest = json.loads((output / "manifest.json").read_text())
        apply(manifest, "verify" if args.mode == "prepare" else args.mode)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        # Never echo the rendered Compose model, environment or build arguments.
        sys.exit(f"Release failed ({type(exc).__name__}). Check the manifest, preflight and local journal.")
