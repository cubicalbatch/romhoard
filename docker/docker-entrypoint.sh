#!/bin/bash
set -e

# Publish the key and give the romhoard user its data before dropping
# privileges (including files older root-run images wrote), so it can read
# the key and write data on every startup mode.
case "$1" in
    all|web|worker|migrate|collectstatic|shell)
        python -m romhoard.bootstrap
        ;;
esac

# setpriv keeps root's HOME; libpq reads SSL client files from ~/.postgresql.
APP_HOME=/home/romhoard

# Drop privileges to the romhoard user when running as root.
run_as_app() {
    if [ "$(id -u)" -eq 0 ]; then
        HOME="$APP_HOME" setpriv --reuid=romhoard --regid=romhoard --init-groups "$@"
    else
        "$@"
    fi
}

exec_as_app() {
    if [ "$(id -u)" -eq 0 ]; then
        HOME="$APP_HOME" exec setpriv --reuid=romhoard --regid=romhoard --init-groups "$@"
    else
        exec "$@"
    fi
}

# Wait for database to be ready
wait_for_db() {
    echo "Waiting for database..."
    local attempt=0
    local err=""
    while ! err=$(python -c "
import os
import psycopg
conn = psycopg.connect(
    dbname=os.environ.get('POSTGRES_DB', 'romhoard'),
    user=os.environ.get('POSTGRES_USER', 'romhoard'),
    password=os.environ.get('POSTGRES_PASSWORD', ''),
    host=os.environ.get('POSTGRES_HOST', 'localhost'),
    port=os.environ.get('POSTGRES_PORT', '5432'),
)
conn.close()
" 2>&1); do
        attempt=$((attempt + 1))
        if [ "$attempt" -eq 1 ] || [ $((attempt % 10)) -eq 0 ]; then
            echo "Database not ready yet (attempt ${attempt}): ${err}" >&2
        fi
        sleep 1
    done
    echo "Database is ready!"
}

# Queue a rescan when the scanner's classification rules changed since the
# last start. Best effort: a failure must not keep the app from starting.
check_scanner_rules() {
    echo "Checking scanner rules..."
    run_as_app python manage.py rescan_if_rules_changed \
        || echo "Scanner rules check failed; starting without a rescan" >&2
}

case "$1" in
    all)
        wait_for_db
        echo "Running migrations..."
        run_as_app python manage.py migrate --no-input
        echo "Syncing system definitions..."
        run_as_app python manage.py sync_systems
        check_scanner_rules
        echo "Syncing device presets..."
        run_as_app python manage.py sync_presets
        echo "Starting supervisord..."
        exec supervisord -c /etc/supervisor/conf.d/romhoard.conf
        ;;
    web)
        wait_for_db
        echo "Running migrations..."
        run_as_app python manage.py migrate --no-input
        echo "Syncing system definitions..."
        run_as_app python manage.py sync_systems
        check_scanner_rules
        echo "Syncing device presets..."
        run_as_app python manage.py sync_presets
        echo "Starting Gunicorn server..."
        exec_as_app gunicorn romhoard.wsgi:application \
            --bind 0.0.0.0:6766 \
            --workers ${GUNICORN_WORKERS:-2} \
            --threads ${GUNICORN_THREADS:-4} \
            --access-logfile - \
            --error-logfile -
        ;;
    worker)
        wait_for_db
        echo "Starting Procrastinate worker..."
        exec_as_app python manage.py worker \
            --queues=${WORKER_QUEUES:-user_actions,background,metadata,identification} \
            --concurrency=${WORKER_CONCURRENCY:-4}
        ;;
    migrate)
        wait_for_db
        echo "Running migrations..."
        exec_as_app python manage.py migrate --no-input
        ;;
    collectstatic)
        echo "Collecting static files..."
        exec python manage.py collectstatic --no-input
        ;;
    shell)
        wait_for_db
        exec_as_app python manage.py shell
        ;;
    *)
        # Pass through any other command
        exec "$@"
        ;;
esac
