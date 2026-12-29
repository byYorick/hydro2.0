"""Read-only preflight for the bundle produced by full_backup.sh."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import zipfile

COMPONENTS = ('postgres', 'laravel', 'python', 'mqtt', 'docker')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def manifest(directory):
    path = directory / 'manifest.json'
    require(path.is_file() and not path.is_symlink(), f'Нет манифеста {directory.name}')
    return json.loads(path.read_text(encoding='utf-8'))


def validate_zip(path, component):
    with zipfile.ZipFile(path) as archive:
        names = {item.filename for item in archive.infolist() if item.file_size}
        require(len(archive.namelist()) == len(set(archive.namelist())), f'Дубликат в ZIP {component}')
        for item in archive.infolist():
            name = item.filename
            require(not (Path(name).is_absolute() or '..' in Path(name).parts
                         or stat.S_ISLNK(item.external_attr >> 16)),
                    f'{component} содержит небезопасный путь')
        require(archive.testzip() is None, f'Повреждён ZIP {component}')
        if component == 'laravel':
            subprocess.run(['unzip', '-tqq', path], check=True, stdin=subprocess.DEVNULL)
            keys = re.findall(rb'^APP_KEY=(.*)$', archive.read('.env'), re.MULTILINE)
            require(len(keys) == 1 and re.search(rb'[a-zA-Z0-9]', keys[0].partition(b'=')[0]),
                    'В копии нет однозначного исходного APP_KEY')
        elif component == 'python':
            require({'deployment/compose.env', 'deployment/docker-compose.yml'} <= names,
                    'Неполная конфигурация Compose')
        else:
            require({'mqtt-bridge/passwords.txt', 'mqtt-bridge/acl'} <= names and
                    names.intersection({'mqtt-bridge/mosquitto.dev.conf', 'mqtt-bridge/mosquitto.prod.conf'}),
                    'Неполная конфигурация MQTT')


def validate_volumes(directory, meta):
    volumes = meta['volumes']
    require(isinstance(volumes, list) and volumes and len(volumes) == len(set(volumes)),
            'Нет однозначного списка томов')
    for volume in volumes:
        require(re.fullmatch(r'[\w.-]+', volume), 'Недопустимое имя тома')
        path = directory / f'{volume}_{directory.name}.tar.gz'
        require(path.is_file() and not path.is_symlink(), 'Нет архива тома')
        subprocess.run(['tar', '-tzf', path], stdout=subprocess.DEVNULL, check=True)


def validate(root):
    data = manifest(root)
    require(data['created_by'] == 'full_backup.sh' and data['scope'] in ('application', 'full')
            and re.fullmatch(r'\d{8}_\d{6}', data['timestamp']), 'Неизвестный или частичный комплект')
    skip = int(data['scope'] == 'application')
    require(data['total_components'] == len(data['components']) == len(COMPONENTS)
            and data['failed_count'] == 0 and data['failed_components'] == []
            and data['skipped_count'] == skip and data['success_count'] == len(COMPONENTS) - skip,
            'Ошибки или неверные счётчики в манифесте')
    rows = {row['component']: row for row in data['components']}
    require(set(rows) == set(COMPONENTS), 'Неверный список компонентов')
    original = Path(data['backup_dir'])
    require(original.is_absolute(), 'Не указан исходный каталог копии')
    paths = []
    for component in COMPONENTS:
        row = rows[component]
        if component == 'docker' and skip:
            require(row['status'] == 'skipped', 'Статус Docker не соответствует scope')
            continue
        require(row['status'] == 'success', f'Нет успешной копии {component}')
        # A copied bundle may have moved. Never follow the old absolute path.
        relative = Path(row['file']).relative_to(original)
        path = root / relative
        directory = path if component == 'docker' else path.parent
        require(directory.parent == root / component and re.fullmatch(r'\d{8}_\d{6}', directory.name)
                and path.resolve(strict=True) == path and '\n' not in str(path),
                f'Недопустимый путь {component}')
        meta = manifest(directory)
        producer = 'docker_volumes' if component == 'docker' else component
        require(meta['timestamp'] == directory.name and meta['created_by'] == f'{producer}_backup.sh',
                f'Неверный манифест {component}')
        if component == 'docker':
            validate_volumes(directory, meta)
        else:
            if component == 'postgres':
                require(meta['format'] == 'custom', 'Нужен custom dump')
                expected = f"postgres_{meta['database']}_{directory.name}.dump"
            else:
                expected = f'{component}_{directory.name}.zip'
            require(path.is_file() and path.name == meta['backup_file'] == expected
                    and path.stat().st_size == meta['size_bytes'] > 0,
                    f'Отсутствует или изменён файл {component}')
            if 'sha256' in row:
                with path.open('rb') as stream:
                    digest = hashlib.sha256()
                    for block in iter(lambda: stream.read(1024 * 1024), b''):
                        digest.update(block)
                require(digest.hexdigest() == row['sha256'], f'Ошибка SHA-256 {component}')
            else:
                print(f'{component}: старая копия без SHA-256', file=sys.stderr)
            if component != 'postgres':
                validate_zip(path, component)
        paths.append(path)
    # Read data blocks too. Listing the TOC alone misses truncated custom dumps.
    subprocess.run(['pg_restore', '--format=custom', '--file', os.devnull, paths[0]], check=True)
    return paths


if __name__ == '__main__':
    try:
        for artifact in validate(Path(sys.argv[1]).resolve(strict=True)):
            print(artifact)
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, zipfile.BadZipFile,
            subprocess.CalledProcessError) as error:
        sys.exit(f'Копия отклонена до восстановления: {error}')
