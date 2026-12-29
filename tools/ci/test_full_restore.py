"""T05. Build real application bundles. No PostgreSQL server or MQTT connection."""
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
import zipfile
import unittest

if __package__:
    from .test_backups import BackupFixture, SCRIPTS
else:
    from test_backups import BackupFixture, SCRIPTS


class FullRestoreTest(BackupFixture):
    def setUp(self):
        super().setUp()
        result = self.run_backup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.data = self.manifest()
        self.original = Path(self.data['backup_dir'])
        self.bundle = self.original.rename(self.root / 'moved set')
        self.rows = {row['component']: row for row in self.data['components']}
        self.handlers = self.root / 'restore'
        shutil.copytree(SCRIPTS.parent / 'restore', self.handlers)
        self.calls = self.root / 'handlers.log'
        self.env.update(DB_HOST='invalid.test', DB_NAME='restore_test', FORCE_RESTORE='1',
                        CALLS=str(self.calls))
        for name in ('postgres', 'laravel'):
            handler = self.handlers / f'{name}_restore.sh'
            handler.write_text('''echo "$#:$1" >> "$CALLS"
[[ "$#" == 1 && -s $1 && $FORCE_RESTORE == 1 && $0 != *"${FAIL:-none}_restore.sh" ]]
''')
            handler.chmod(0o600)
        for name, script in {
            'pg_restore': '[[ $1 == --format=custom && $2 == --file && $3 == /dev/null ]] && '
                          'grep -qx PGDMP-fixture "$4"',
            'psql': 'echo "unexpected connection" >> "$CALLS"; exit 1',
        }.items():
            exe = self.root / 'bin' / name
            exe.write_text('#!/bin/bash\n' + script + '\n')
            exe.chmod(0o700)

    def path(self, component):
        return self.bundle / Path(self.rows[component]['file']).relative_to(self.original)

    def restore(self):
        return subprocess.run(['bash', str(self.handlers / 'full_restore.sh'), str(self.bundle)],
                              env=self.env, text=True, capture_output=True, timeout=15)

    def reject(self):
        result = self.restore()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse(self.calls.exists())

    def write_manifest(self):
        (self.bundle / 'manifest.json').write_text(json.dumps(self.data))

    def test_empty_or_malformed_manifest(self):
        for content in ('{}', '{', ''):
            (self.bundle / 'manifest.json').write_text(content)
            self.reject()

    def test_missing_component_even_when_manual(self):
        self.path('mqtt').unlink()
        self.reject()

    def test_invalid_result_or_scope(self):
        for key, value in [('failed_count', 1), ('scope', 'partial_application'), ('success_count', 5)]:
            old = self.data[key]
            self.data[key] = value
            self.write_manifest()
            self.reject()
            self.data[key] = old
        self.rows['python']['status'] = 'failed'
        self.write_manifest()
        self.reject()

    def test_manifest_cannot_redirect_to_another_bundle(self):
        path = self.path('postgres')
        external = path.rename(self.root / 'external.dump')
        path.symlink_to(external)
        self.reject()
        self.rows['postgres']['file'] = str(external)
        self.write_manifest()
        self.reject()

    def test_same_size_corruption(self):
        for component in ('postgres', 'laravel', 'mqtt', 'python'):
            with self.subTest(component=component):
                path = self.path(component)
                original = path.read_bytes()
                self.assertEqual(len(self.rows[component]['sha256']), 64)
                path.write_bytes(b'X' + original[1:])
                self.reject()
                path.write_bytes(original)

    def test_legacy_dump_and_zip_are_read_before_any_handler(self):
        for row in self.rows.values():
            row.pop('sha256', None)
        self.write_manifest()
        for component in ('postgres', 'laravel', 'mqtt', 'python'):
            path = self.path(component)
            original = path.read_bytes()
            path.write_bytes(b'!' * len(original))
            self.reject()
            path.write_bytes(original)

    def test_missing_original_key(self):
        path = self.path('laravel')
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr('.env', 'APP_KEY=\n')
        meta = path.parent / 'manifest.json'
        meta.write_text(json.dumps(dict(json.loads(meta.read_text()), size_bytes=path.stat().st_size)))
        self.rows['laravel'].pop('sha256')
        self.write_manifest()
        self.reject()

    def test_valid_moved_bundle_explicit_paths_and_manual_status(self):
        result = self.restore()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(),
                         [f'1:{self.path(name)}' for name in ('postgres', 'laravel')])
        self.assertIn('python: вручную', result.stdout)
        self.assertIn('mqtt: вручную', result.stdout)
        self.assertNotIn('docker: вручную', result.stdout)

    def test_full_scope_validates_volume_before_restore(self):
        stamp = self.data['timestamp']
        directory = self.bundle / 'docker' / stamp
        directory.mkdir(parents=True)
        self.data.update(scope='full', skipped_count=0, success_count=5)
        self.rows['docker'].update(status='success', file=str(self.original / 'docker' / stamp))
        self.write_manifest()
        (directory / 'manifest.json').write_text(json.dumps(dict(
            timestamp=stamp, created_by='docker_volumes_backup.sh', volumes=['grafana_data'])))
        self.reject()
        with tarfile.open(directory / f'grafana_data_{stamp}.tar.gz', 'w:gz') as archive:
            archive.add(self.root / 'compose.yml', arcname='fixture')
        result = self.restore()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('docker: вручную', result.stdout)

    def test_stops_on_handler_error(self):
        for name, count in [('postgres', 1), ('laravel', 2)]:
            self.env['FAIL'] = name
            result = self.restore()
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(len(self.calls.read_text().splitlines()), count)
            self.calls.unlink()

    def test_missing_handler_or_target_does_not_start_postgres(self):
        self.env['LARAVEL_DIR'] = str(self.root / 'absent')
        self.reject()
        self.env['LARAVEL_DIR'] = str(self.laravel)
        (self.handlers / 'laravel_restore.sh').unlink()
        self.reject()

    def test_real_laravel_handler_preserves_key(self):
        shutil.copyfile(SCRIPTS.parent / 'restore/laravel_restore.sh', self.handlers / 'laravel_restore.sh')
        result = self.restore()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual((self.laravel / '.env').read_text(), 'APP_KEY=active-key\n')
        self.assertNotIn('active-key', result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main(verbosity=2)
