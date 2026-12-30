"""Validate Compose schemas with generated test values, without starting services."""
import contextlib
import hashlib
import io
import os
import sys
import json
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
FILES = [
    'backend/docker-compose.dev.yml', 'backend/docker-compose.dev.win.yml',
    'backend/docker-compose.ci.yml', 'backend/docker-compose.prod.yml',
    'tests/e2e/docker-compose.e2e.yml', 'infra/hil/docker-compose.hil.yml',
]


class ComposeConfigsTest(unittest.TestCase):
    def test_compose_schemas_and_interpolation(self):
        env = os.environ.copy()
        # Do not use deployed credentials or the repository's local .env files.
        for name in FILES:
            for key in re.findall(r'\$\{([A-Z][A-Z0-9_]*):\?', (ROOT / name).read_text()):
                env[key] = str(ROOT / "backend/services/mqtt-bridge/acl") if key in {"MQTT_PRODUCTION_ACL_FILE", "MQTT_NODE_PASSWORDS_FILE", "MQTT_PRODUCTION_PASSWORD_FILE"} else secrets.token_hex(32)
        with tempfile.NamedTemporaryFile() as empty_env:
            for name in FILES:
                with self.subTest(compose=name):
                    result = subprocess.run([
                        'docker', 'compose', '--env-file', empty_env.name,
                        '-f', str(ROOT / name), 'config', '--quiet',
                    ], env=env, capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_release_plan_covers_default_production_services(self):
        compose = ROOT / "backend/docker-compose.prod.yml"
        env = dict(os.environ, COMPOSE_PROFILES="")
        for key in re.findall(r'\$\{([A-Z][A-Z0-9_]*):\?', compose.read_text()):
            env[key] = os.devnull if key.endswith("_FILE") else secrets.token_hex(32)
        services = json.loads(subprocess.check_output([
            "docker", "compose", "--env-file", os.devnull, "-f", str(compose),
            "config", "--format", "json",
        ], env=env, timeout=30))["services"]
        plan = json.loads(subprocess.check_output([
            sys.executable, str(ROOT / "tools/ci/qualify_release_images.py"), "--plan",
        ], timeout=60))
        self.assertTrue(plan["qualification_only"])
        self.assertEqual(plan["status"], "planned")
        self.assertEqual(plan["infra"], {
            key: value["image"] for key, value in services.items() if "build" not in value
        })
        builds = {row["service"]: row for row in plan["builds"]}
        self.assertEqual(set(builds), {k for k, v in services.items() if "build" in v})
        for service, row in builds.items():
            build = services[service]["build"]
            self.assertEqual(ROOT / row["context"], Path(build["context"]))
            self.assertEqual(row["dockerfile"], build.get("dockerfile", "Dockerfile"))
        files = plan["source"]["runtime_files_sha256"]
        self.assertIn("backend/docker-compose.prod.yml", files)
        for service in services.values():
            for volume in service.get("volumes", []):
                if volume["type"] != "bind" or volume["target"].startswith("/backup-sources/"):
                    continue
                path = Path(volume["source"])
                if not path.is_relative_to(ROOT) or "certs" in path.parts:
                    continue
                for item in (path.glob("*.sh") if path.is_dir() else [path]):
                    self.assertIn(item.relative_to(ROOT).as_posix(), files)
        for name, digest in files.items():
            self.assertNotIn(".env", name)
            self.assertNotIn("certs/", name)
            self.assertEqual(hashlib.sha256((ROOT / name).read_bytes()).hexdigest(), digest)

    def test_qualification_rejects_configuration_and_image_changes(self):
        # Simulate the build driver only. No images are created or pulled here.
        with patch.object(sys, "path", [str(ROOT / "tools/ci"), *sys.path]):
            import qualify_release_images as release

        def simulate_docker(command, **kwargs):
            self.assertEqual(command[0], "docker")
            # The candidate tag is unused. All build and pull calls succeed.
            missing = command[1:3] == ["image", "inspect"]
            return SimpleNamespace(returncode=1 if missing else 0)

        initial = {"commit": "rev", "working_tree_sha256": "src",
                   "runtime_files_sha256": {"prometheus.yml": "v1"}}
        count = len(release.INFRA) + len(release.BUILDS)
        for change in ("none", "configuration", "tag"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as work:
                final = dict(initial)
                if change == "configuration":
                    final["runtime_files_sha256"] = {"prometheus.yml": "v2"}
                ids = [{"Id": str(i)} for i in range(count)]
                checked = ids.copy()
                if change == "tag":
                    checked[-1] = {"Id": "retagged"}
                args = SimpleNamespace(plan=False, export_images=False, tag="fixture",
                                       output=Path(work) / "result")
                with (
                    patch.object(release, "source_identity", side_effect=[initial, final]),
                    patch.object(release, "image_metadata", side_effect=ids + checked),
                    patch.object(release.subprocess, "run", side_effect=simulate_docker),
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    code = release.qualify(args)
                manifest = json.loads((args.output / "manifest.json").read_text())
                self.assertEqual(code, 0 if change == "none" else 1)
                self.assertEqual(manifest["status"], "built" if change == "none" else "failed")
                self.assertFalse(manifest["deployed"])

    def test_application_backup_sources_are_read_only_without_docker_socket(self):
        env = os.environ.copy()
        files = ['backend/docker-compose.dev.yml', 'backend/docker-compose.prod.yml']
        for name in files:
            for key in re.findall(r'\$\{([A-Z][A-Z0-9_]*):\?', (ROOT / name).read_text()):
                env[key] = str(ROOT / "backend/services/mqtt-bridge/acl") if key in {"MQTT_PRODUCTION_ACL_FILE", "MQTT_NODE_PASSWORDS_FILE", "MQTT_PRODUCTION_PASSWORD_FILE"} else secrets.token_hex(32)
        with tempfile.NamedTemporaryFile() as empty_env:
            for name in files:
                with self.subTest(compose=name):
                    result = subprocess.run([
                        'docker', 'compose', '--env-file', empty_env.name,
                        '-f', str(ROOT / name), 'config', '--format', 'json',
                    ], env=env, capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    services = json.loads(result.stdout)['services']
                    if name.endswith('.prod.yml'):
                        for required in ('blackbox', 'prometheus', 'alertmanager',
                                         'redis-exporter', 'postgres-exporter'):
                            self.assertIn(required, services)
                            self.assertFalse(services[required].get('profiles'))
                            self.assertFalse(services[required].get('depends_on'))
                            self.assertFalse(services[required].get('ports'))
                        self.assertEqual(services['alertmanager']['environment']['ALERTMANAGER_EXTERNAL_REQUIRED'], '1')
                    laravel = services['laravel']
                    mounts = {volume['target']: volume for volume in laravel['volumes']}
                    for target in ['/scripts/backup', '/backup-sources/services',
                                   '/backup-sources/configs', '/backup-sources/compose.env',
                                   '/backup-sources/docker-compose.yml']:
                        self.assertIn(target, mounts)
                        self.assertTrue(mounts[target]['read_only'])
                    self.assertNotIn('/var/run/docker.sock', mounts)
                    self.assertEqual(laravel['environment']['BACKUP_SOURCE_ROOT'], '/backup-sources')


if __name__ == '__main__':
    unittest.main(verbosity=2)
