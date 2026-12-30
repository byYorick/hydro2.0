"""T19: exercise the release runner on an isolated Compose project with inert workloads.

The separate Laravel contract tests exercise real PostgreSQL migrations. Here
the php stand-in records whether the scheduler was ever allowed to start.
"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

import production_release as release


class ReleaseGateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        self.events = root / "events"
        self.events.touch()
        self.project = "t19-" + uuid.uuid4().hex[:12]
        file = root / "compose.json"
        self.compose = ["docker", "compose", "-p", self.project, "-f", str(file)]
        self.enterContext(patch.object(release, "COMPOSE", self.compose))
        self.enterContext(patch.object(release, "STATE", root))
        self.enterContext(patch.object(release.images, "source_identity", return_value={"dirty": False}))
        self.enterContext(patch.object(release, "site_config", side_effect=lambda: self.site))

        # Two distinct local image IDs. No ports, production env or broker.
        base = "alpine:3.23"
        try:
            self.old = release.images.image_metadata(base)
        except subprocess.CalledProcessError:
            release.run("docker", "pull", base)
            self.old = release.images.image_metadata(base)
        cid = release.run("docker", "create", "--network", "none", base, "true").strip()
        try:
            new_id = release.run("docker", "commit", "--change", "LABEL test=t19", cid).strip()
        finally:
            release.run("docker", "rm", cid)
        self.new = release.images.image_metadata(new_id)
        self.addCleanup(lambda: release.run("docker", "image", "rm", new_id))
        # Remove the disposable project before releasing its images.
        self.addCleanup(lambda: release.run(*self.compose, "down", "--timeout", "1"))

        php = root / "php"
        php.write_text("""#!/bin/sh
set -eu
echo "$2" >> /fixture/events
case "$2" in
    migrate) test ! -f /fixture/fail-migration ;;
    release:check) test ! -f /fixture/bad-schema ;;
    schedule:work|queue:work) exec sleep 600 ;;
    *) exit 2 ;;
esac
""")
        php.chmod(0o755)
        gate = release.BACKEND / "laravel/scripts/await-release.sh"
        services = {}
        for name in release.APPLICATIONS + list(release.images.INFRA):
            services[name] = {
                "image": base,
                "network_mode": "none",
                "stop_grace_period": "1s",
                "command": ["sleep", "600"],
            }
        for name in release.APPLICATIONS:
            services[name]["build"] = {"context": str(root), "dockerfile": "absent"}
        services["automation-engine"].update({
            "volumes": [f"{root}:/fixture:ro"],
            "healthcheck": {"test": ["CMD", "test", "!", "-f", "/fixture/not-ready"],
                            "interval": "1s", "retries": 2},
        })
        services["laravel"].update({
            "environment": {"HYDRO_RELEASE_REQUIRED": "1"},
            "volumes": [f"{root}:/fixture", f"{php}:/usr/local/bin/php:ro", f"{gate}:/gate.sh:ro"],
            "command": ["sh", "-ec", "mkdir -p /etc/hydro; sh /gate.sh php artisan queue:work & "
                        "exec sh /gate.sh php artisan schedule:work"],
        })
        file.write_text(json.dumps({"services": services}))
        self.site = {"fingerprint": "current", "services": services}
        self.manifest = {
            "format_version": 1, "qualification_only": False, "status": "built",
            "source": {"dirty": False, "commit": "fixture"},
            "site_config_sha256": "current",
            "builds": [{"service": name, "image": base} for name in release.APPLICATIONS],
            "results": [{"service": name, "image": base, **self.old} for name in services],
        }
        release.images.source_identity.return_value = self.manifest["source"]

    def wait_for_dispatch(self, count):
        for _ in range(50):
            events = self.events.read_text().splitlines()
            if events.count("schedule:work") == events.count("queue:work") == count:
                return
            time.sleep(0.2)
        self.fail("Dispatcher did not start")

    def test_release_failure_and_compatible_rollback(self):
        for field, value in [("qualification_only", True), ("status", "planned"),
                             ("site_config_sha256", "changed"), ("results", [])]:
            with self.assertRaises(ValueError):
                release.apply(dict(self.manifest, **{field: value}), "up")
        self.assertFalse(self.events.read_text())
        release.apply(self.manifest, "up")
        self.wait_for_dispatch(1)
        previous = self.events.read_text()
        candidate = dict(self.manifest, results=[
            {**row, **self.new} if row["service"] in release.APPLICATIONS else row
            for row in self.manifest["results"]
        ])
        (self.root / "fail-migration").touch()
        with self.assertRaises(subprocess.CalledProcessError):
            release.apply(candidate, "up")
        self.assertEqual(self.events.read_text(), previous + "migrate\n")
        self.assertFalse(release.run(*self.compose, "ps", "-q", *release.WORKERS).strip())

        (self.root / "bad-schema").touch()
        with self.assertRaises(subprocess.CalledProcessError):
            release.apply(self.manifest, "rollback")
        self.assertFalse(release.run(*self.compose, "ps", "-q", *release.WORKERS).strip())
        self.assertEqual(self.events.read_text(), previous + "migrate\nrelease:check\n")
        (self.root / "bad-schema").unlink()

        (self.root / "not-ready").touch()
        with self.assertRaises(subprocess.CalledProcessError):
            release.apply(self.manifest, "rollback")
        self.assertFalse(release.run(*self.compose, "ps", "-q", *release.WORKERS).strip())
        self.assertEqual(self.events.read_text(), previous + "migrate\nrelease:check\nrelease:check\n")
        (self.root / "not-ready").unlink()
        release.apply(self.manifest, "rollback")
        self.wait_for_dispatch(2)
        history = self.events.read_text()
        self.assertTrue(history.startswith(previous))
        self.assertEqual(history.count("migrate"), 2)
        self.assertEqual(history.count("schedule:work"), 2)
        journal = [json.loads(line) for line in (self.root / "journal.jsonl").read_text().splitlines()]
        self.assertEqual([e["stage"] for e in journal if e["stage"].startswith("failed_")],
                         ["failed_migrate", "failed_schema", "failed_readiness"])
        self.assertEqual(journal[0]["release"], journal[-1]["release"])
        if output := os.getenv("T19_EVIDENCE_FILE"):
            Path(output).write_text(json.dumps({
                "test_only": True, "project": self.project, "previous": self.manifest,
                "candidate": candidate, "journal": journal, "events": history.splitlines(),
            }, indent=2) + "\n")
        print("T19 history:", history.splitlines(), flush=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
