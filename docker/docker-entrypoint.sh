#!/bin/bash
set -e

# Publish the key before root-run migrations or supervised processes import
# settings, and ensure the romhoard user can read it on every startup mode.
case "$1" in
    all|web|worker|migrate|collectstatic|shell)
        python -m romhoard.bootstrap
        ;;
esac

# Wait for database to be ready
wait_for_db() {
    echo "Waiting for database..."
    while ! python -c "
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
" 2>/dev/null; do
        sleep 1
    done
    echo "Database is ready!"
}

# Queue a rescan when the scanner's classification rules changed since the
# last start. Best effort: a failure must not keep the app from starting.
check_scanner_rules() {
    echo "Checking scanner rules..."
    python manage.py rescan_if_rules_changed \
        || echo "Scanner rules check failed; starting without a rescan" >&2
}

case "$1" in
    all)
        wait_for_db
        echo "Running migrations..."
        python manage.py migrate --no-input
        echo "Syncing system definitions..."
        python manage.py sync_systems
        check_scanner_rules
        echo "Syncing device presets..."
        python manage.py sync_presets
        echo "Starting supervisord..."
        exec supervisord -c /etc/supervisor/conf.d/romhoard.conf
        ;;
    web)
        wait_for_db
        echo "Running migrations..."
        python manage.py migrate --no-input
        echo "Syncing system definitions..."
        python manage.py sync_systems
        check_scanner_rules
        echo "Syncing device presets..."
        python manage.py sync_presets
        echo "Starting Gunicorn server..."
        exec gunicorn romhoard.wsgi:application \
            --bind 0.0.0.0:6766 \
            --workers ${GUNICORN_WORKERS:-2} \
            --threads ${GUNICORN_THREADS:-4} \
            --access-logfile - \
            --error-logfile -
        ;;
    worker)
        wait_for_db
        echo "Starting Procrastinate worker..."
        exec python manage.py worker \
            --queues=${WORKER_QUEUES:-user_actions,background,metadata,identification} \
            --concurrency=${WORKER_CONCURRENCY:-4}
        ;;
    migrate)
        wait_for_db
        echo "Running migrations..."
        exec python manage.py migrate --no-input
        ;;
    collectstatic)
        echo "Collecting static files..."
        exec python manage.py collectstatic --no-input
        ;;
    shell)
        wait_for_db
        exec python manage.py shell
        ;;
    *)
        # Pass through any other command
        exec "$@"
        ;;
esac
