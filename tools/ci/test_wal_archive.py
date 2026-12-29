"""T04. Start only a disposable PG16 container, without network or production data."""
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / 'backend/docker-compose.prod.yml'


def db_config():
    env = {key: secrets.token_hex(16) for key in re.findall(r'\$\{(\w+):\?', COMPOSE.read_text())}
    for key in ('MQTT_PRODUCTION_PASSWORD_FILE', 'MQTT_PRODUCTION_ACL_FILE', 'MQTT_NODE_PASSWORDS_FILE'):
        env[key] = os.devnull
    result = subprocess.check_output([
        'docker', 'compose', '--env-file', os.devnull, '-f', str(COMPOSE),
        'config', '--format', 'json',
    ], env={**os.environ, **env}, text=True)
    return json.loads(result)['services']['db']


class WalArchiveTest(unittest.TestCase):
    def run_db(self, *args, expected=0):
        result = subprocess.run(['docker', 'exec', '-u', 'postgres', self.container, *args],
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result.stdout.strip()

    def sql(self, query):
        return self.run_db('psql', '-XAtq', '-v', 'ON_ERROR_STOP=1', '-U', 'postgres', '-c', query)

    def wait_for(self, condition, seconds=100):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if condition():
                return
            time.sleep(1)
        self.fail('Timeout waiting for archiver')

    def test_isolated_archive(self):
        db = db_config()
        entry, *args = db['entrypoint']
        cmd = ['docker', 'run', '-d', '--network', 'none', '-e', 'POSTGRES_USER=postgres',
               '-e', 'POSTGRES_DB=postgres', '-e', 'POSTGRES_PASSWORD=' + secrets.token_hex(32),
               '-v', '/wal_archive', '--entrypoint', entry]
        for mount in db['volumes']:
            if mount['type'] == 'bind':
                self.assertTrue(mount['read_only'])
                self.assertEqual(Path(mount['source']).parent, ROOT / 'backend/scripts/backup')
                cmd.extend(['-v', f"{mount['source']}:{mount['target']}:ro"])
        cmd += [os.environ.get('T04_IMAGE', db['image']), *args, *db['command']]
        self.container = subprocess.check_output(cmd, text=True).strip()
        self.addCleanup(subprocess.run, ['docker', 'rm', '-fv', self.container], check=True)
        try:
            self.exercise_archive()
        except Exception:
            subprocess.run(['docker', 'logs', '--tail', '30', self.container])
            raise

    def exercise_archive(self):
        self.wait_for(lambda: subprocess.run(
            ['docker', 'exec', self.container, 'pg_isready', '-h', '127.0.0.1', '-U', 'postgres'],
            stdout=subprocess.DEVNULL).returncode == 0, 40)
        version = self.sql("SELECT version(), extversion FROM pg_extension WHERE extname='timescaledb'")
        print(version)
        self.assertRegex(version, r'^PostgreSQL 16\..*\|2\.28\.2$')
        print(self.sql("SHOW archive_command"))

        def switch():
            self.sql("SELECT pg_create_restore_point('T04')")
            name = self.sql("SELECT pg_walfile_name(pg_switch_wal())")
            self.assertRegex(name, r'^[0-9A-F]{24}$')
            return name

        def archived(name):
            self.wait_for(lambda: self.sql("SELECT last_archived_wal FROM pg_stat_archiver") == name)
            self.run_db('sh', '-ec', 'cmp "$PGDATA/pg_wal/$1" "/wal_archive/$1"', 'sh', name)
            print(self.run_db('ls', '-l', '/wal_archive/' + name))

        first = switch()
        archived(first)
        self.run_db('wal_archive.sh', '/var/lib/postgresql/data/pg_wal/' + first)
        self.run_db('sh', '-ec', 'echo conflict > "/tmp/$1"', 'sh', first)
        self.run_db('wal_archive.sh', '/tmp/' + first, expected=1)
        archived(first)
        self.run_db('wal_status.sh', '99999999999', expected=1)
        self.run_db('chmod', '0500', '/wal_archive')
        second = switch()
        self.wait_for(lambda: self.sql("SELECT last_failed_wal FROM pg_stat_archiver") == second)
        failed = self.run_db('wal_status.sh', '1', expected=1)
        print(failed)
        self.assertRegex(failed, r'ready=[1-9]')
        self.run_db('chmod', '0700', '/wal_archive')
        archived(second)
        print(self.run_db('wal_status.sh', '1'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
