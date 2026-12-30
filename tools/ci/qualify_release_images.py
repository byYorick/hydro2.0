"""Build/export the production image set for review, without pushing or deploying.

--plan needs only Git/Python. Real builds require a Docker-capable CI runner.
The manifest binds image IDs to the actual working tree, including new sources.
Standalone invocations use qualification values. Only the local release runner supplies site inputs.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BUILDS = (
    ("laravel", "backend/laravel", "Dockerfile.prod"),
    ("history-logger", "backend/services", "history-logger/Dockerfile"),
    ("automation-engine", "backend/services", "automation-engine/Dockerfile"),
    ("mqtt-bridge", "backend/services", "mqtt-bridge/Dockerfile"),
    ("telemetry-aggregator", "backend/services", "telemetry-aggregator/Dockerfile"),
)
INFRA = {
    "mqtt": "eclipse-mosquitto:2.0.22",
    "db": "timescale/timescaledb:2.28.2-pg16",
    "redis": "redis:7.4.9-alpine",
    "blackbox": "prom/blackbox-exporter:v0.28.0",
    "postgres-exporter": "prometheuscommunity/postgres-exporter:v0.20.1",
    "redis-exporter": "oliver006/redis_exporter:v1.87.0",
    "prometheus": "prom/prometheus:v3.13.1",
    "alertmanager": "prom/alertmanager:v0.28.1",
}


# Repository inputs mounted at runtime, never the interpolated Compose model,
# deployment .env, private MQTT bundles, certificates or backup contents.
RUNTIME_FILES = (
    "backend/docker-compose.prod.yml",
    "backend/configs/prod/alertmanager/config.yml",
    "backend/configs/prod/blackbox.yml",
    "backend/configs/prod/prometheus.yml",
    "backend/configs/prod/prometheus/alerts.yml",
    "backend/scripts/alertmanager-entrypoint.sh",
    "backend/services/mqtt-bridge/mosquitto-entrypoint.sh",
    "backend/services/mqtt-bridge/mosquitto.prod.conf",
    "backend/error_codes.json",
    "backend/api_error_raw_translations.json",
)


def runtime_files() -> dict[str, str]:
    paths = [ROOT / name for name in RUNTIME_FILES]
    paths.extend(sorted((ROOT / "backend/scripts/backup").glob("*.sh")))
    result = {}
    for path in paths:
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Missing or symlinked runtime file: {path.name}")
        with path.open("rb") as stream:
            result[path.relative_to(ROOT).as_posix()] = hashlib.file_digest(
                stream, "sha256"
            ).hexdigest()
    return result


def source_identity() -> dict:
    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
    ).strip()
    paths = subprocess.check_output(
        [
            "git",
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
            "--",
            "backend/laravel",
            "backend/services",
            "schemas",
        ],
        cwd=ROOT,
    ).split(b"\0")
    digest = hashlib.sha256()
    for raw in sorted(set(paths)):
        if not raw:
            continue
        path = ROOT / raw.decode("utf-8", errors="surrogateescape")
        if not path.is_file() or path.is_symlink():
            continue
        # Runtime secrets are not source and are excluded from the manifest.
        if path.name.startswith(".env") and path.name != ".env.example":
            continue
        digest.update(raw + b"\0")
        with path.open("rb") as stream:
            digest.update(hashlib.file_digest(stream, "sha256").digest())
    dirty = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT))
    return {
        "commit": commit,
        "working_tree_sha256": digest.hexdigest(),
        "runtime_files_sha256": runtime_files(),
        "dirty": dirty,
    }


def image_metadata(ref: str) -> dict:
    data = json.loads(
        subprocess.check_output(["docker", "image", "inspect", ref], text=True)
    )[0]
    return {key: data.get(key) for key in ("Id", "RepoDigests", "Architecture", "Os")}


def qualify(args: argparse.Namespace, *, site: dict | None = None) -> int:
    identity = source_identity()
    tag = (
        args.tag
        or datetime.now(UTC).strftime("%Y%m%d%H%M%S")
        + "-"
        + identity["working_tree_sha256"][:12]
    )
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,127}", tag):
        raise ValueError("Invalid local qualification tag")
    builds = [
        {
            "service": name,
            "context": context,
            "dockerfile": dockerfile,
            "image": f"hydro-qualified/{name}:{tag}",
        }
        for name, context, dockerfile in BUILDS
    ]
    infra = dict(INFRA)
    if site:
        if identity["dirty"]:
            raise ValueError("Production preparation requires a clean checkout")
        if "grafana" in site["services"]:
            infra["grafana"] = site["services"]["grafana"]["image"]
    manifest = {
        "format_version": 1,
        "qualification_only": site is None,
        "source": identity,
        "frontend_host": site["frontend"]["VITE_REVERB_HOST"] if site else "qualification.invalid",
        "builds": builds,
        "infra": infra,
        "status": "planned",
        "results": [],
        "pushed": False,
        "deployed": False,
    }
    if site:
        manifest["site_config_sha256"] = site["fingerprint"]
    for row in builds:
        if not (ROOT / row["context"] / row["dockerfile"]).is_file():
            raise ValueError("Missing production Dockerfile")
    if args.plan:
        print(json.dumps(manifest, indent=2))
        return 0
    if args.output is None:
        raise ValueError("--output is required for a real build")
    output = args.output.resolve()
    if site and output.parent != ROOT / "backend/.releases":
        raise ValueError("Site manifests must be in the local release directory")
    if not site and any(output.is_relative_to(ROOT / folder) for folder in ("backend", "schemas")):
        raise ValueError(
            "Build logs and archives must be outside application build contexts"
        )
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    manifest_path = output / "manifest.json"

    def save() -> None:
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")

    def execute(name: str, command: list[str]) -> None:
        with (output / (name + ".log")).open("w") as log:
            subprocess.run(
                command, cwd=ROOT, check=True, stdout=log, stderr=subprocess.STDOUT
            )

    save()
    try:
        subprocess.run(
            ["docker", "info"],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for row in builds:
            # Preserve any previously built candidate; use a fresh tag for a new run.
            exists = subprocess.run(
                ["docker", "image", "inspect", row["image"]],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if exists.returncode == 0:
                raise ValueError("Candidate tag already exists; choose another tag")
            command = [
                "docker",
                "build",
                "--pull",
                "--tag",
                row["image"],
                "--label",
                "org.opencontainers.image.revision=" + identity["commit"],
                "--label",
                "hydro.source-sha256=" + identity["working_tree_sha256"],
                "--file",
                str(ROOT / row["context"] / row["dockerfile"]),
            ]
            if row["service"] == "laravel":
                frontend = site["frontend"] if site else {
                    "VITE_REVERB_HOST": "qualification.invalid",
                    "VITE_WS_HOST": "qualification.invalid",
                    "VITE_REVERB_PORT": "443",
                    "VITE_WS_PORT": "443",
                    "VITE_WS_TLS": "true",
                    "VITE_REVERB_SCHEME": "https",
                    "VITE_REVERB_APP_KEY": "qualification-public-key",
                    "VITE_PUSHER_APP_KEY": "qualification-public-key",
                }
                for key, value in frontend.items():
                    command += ["--build-arg", key + "=" + value]
            else:
                command += ["--build-arg", "INSTALL_DEV_DEPS=false"]
            command.append(str(ROOT / row["context"]))
            execute(row["service"], command)
            manifest["results"].append(
                {
                    "service": row["service"],
                    "image": row["image"],
                    **image_metadata(row["image"]),
                }
            )
            save()
        for name, ref in infra.items():
            execute(name, ["docker", "pull", ref])
            manifest["results"].append(
                {"service": name, "image": ref, **image_metadata(ref)}
            )
            save()
        if args.export_images:
            refs = [row["image"] for row in manifest["results"]]
            archive = output / "images.tar.gz"
            process = subprocess.Popen(
                ["docker", "image", "save", *refs], stdout=subprocess.PIPE
            )
            try:
                with gzip.open(archive, "wb", compresslevel=1) as target:
                    shutil.copyfileobj(process.stdout, target)
                if process.wait() != 0:
                    raise RuntimeError("Image export failed")
            finally:
                if process.stdout is not None:
                    process.stdout.close()
                if process.poll() is None:
                    process.terminate()
                    process.wait()
            with archive.open("rb") as stream:
                manifest["archive"] = {
                    "name": archive.name,
                    "sha256": hashlib.file_digest(stream, "sha256").hexdigest(),
                }
        final = source_identity()
        for key in ("commit", "working_tree_sha256", "runtime_files_sha256"):
            if final[key] != identity[key]:
                raise ValueError("Release inputs changed during qualification")
        for row in manifest["results"]:
            if image_metadata(row["image"])["Id"] != row["Id"]:
                raise ValueError("Image tag changed during qualification")
        manifest["status"] = "built"
        save()
        print(
            "Images built and manifest written. No push or deployment performed."
        )
        return 0
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        manifest["status"] = "failed"
        manifest["error_type"] = type(error).__name__
        save()
        print(
            "Image qualification failed; inspect the private build logs and manifest.",
            file=sys.stderr,
        )
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--tag")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--export-images", action="store_true")
    args = parser.parse_args()
    try:
        return qualify(args)
    except (OSError, ValueError, subprocess.SubprocessError):
        print(
            "Invalid qualification input or unavailable source checkout.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
