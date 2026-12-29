#!/usr/bin/env bash
# Восстановление только в заранее выбранный изолированный контур.
set -euo pipefail
umask 077
script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

if [[ $# != 1 || ! -d $1 ]]; then
    echo "Использование: bash $0 <backup_directory>" >&2
    exit 1
fi

for cmd in python3 pg_restore psql unzip install awk; do
    command -v "$cmd" >/dev/null || { echo "Не найден $cmd" >&2; exit 1; }
done
for component in postgres laravel; do
    handler="$script_dir/${component}_restore.sh"
    [[ -f $handler && -r $handler ]] && bash -n "$handler" || {
        echo "Недоступен обработчик $component" >&2
        exit 1
    }
done

# Read only validated, local paths. A failed preflight must stop the shell.
paths=$(python3 "$script_dir/validate_backup.py" "$1")
mapfile -t files <<< "$paths"
: "${DB_HOST:?Укажите целевой DB_HOST}" "${DB_NAME:?Укажите целевую DB_NAME}"
: "${LARAVEL_DIR:?Укажите целевой LARAVEL_DIR}"
if [[ ! -d $LARAVEL_DIR || ! -w $LARAVEL_DIR ]]; then
    echo "Недоступен целевой каталог Laravel" >&2
    exit 1
fi

echo "Будут перезаписаны БД $DB_HOST:${DB_PORT:-5432}/$DB_NAME и файлы $LARAVEL_DIR."
echo "Конфигурации Python, MQTT и включённые в копию тома требуют ручной сверки."
if [[ ${FORCE_RESTORE:-} != 1 ]]; then
    read -r -p "Продолжить? (yes/no) " confirm
    [[ $confirm == yes ]] || { echo "Отменено"; exit 1; }
fi

restore_component() {
    local component=$1 file=$2
    if FORCE_RESTORE=1 bash "$script_dir/${component}_restore.sh" "$file"; then
        echo "$component: выполнено"
    else
        echo "$component: ошибка, восстановление остановлено" >&2
        exit 1
    fi
}
restore_component postgres "${files[0]}"
restore_component laravel "${files[1]}"
echo "python: вручную — ${files[2]}"
echo "mqtt: вручную — ${files[3]}"
if [[ -n ${files[4]:-} ]]; then
    echo "docker: вручную — ${files[4]}"
fi
echo "Восстановление не завершено. Проверьте конфигурации, роли, очереди и состояние выходов до запуска служб."
exit 2
