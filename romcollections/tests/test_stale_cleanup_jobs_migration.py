"""Queued jobs of removed or reshaped cleanup tasks are dropped on upgrade."""

import json
from importlib import import_module

import pytest
from django.db import connection

from romcollections.tasks import cleanup_old_cover_jobs

migration = import_module("romcollections.migrations.0009_drop_stale_cleanup_jobs")

EXPORTS = "romcollections.tasks.cleanup_expired_exports"
COVERS = "romcollections.tasks.cleanup_old_cover_jobs"
COVERS_LOCK = "cleanup_old_cover_jobs"


def _job(task_name, args, status="todo", queueing_lock=None) -> int:
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO procrastinate_jobs "
            "(queue_name, task_name, args, status, queueing_lock) "
            "VALUES ('background', %s, %s::jsonb, %s, %s) RETURNING id",
            [task_name, json.dumps(args), status, queueing_lock],
        )
        return cursor.fetchone()[0]


def _remaining() -> set[int]:
    with connection.cursor() as cursor:
        cursor.execute("SELECT id FROM procrastinate_jobs")
        return {row[0] for row in cursor.fetchall()}


def _drop_stale_jobs() -> None:
    with connection.cursor() as cursor:
        cursor.execute(migration.DROP_STALE_JOBS)


@pytest.mark.django_db
def test_drops_waiting_jobs_of_the_removed_and_old_style_tasks():
    _job(EXPORTS, {}, queueing_lock="cleanup_expired_exports")
    _job(COVERS, {"max_age_days": 7}, queueing_lock=COVERS_LOCK)
    _job(COVERS, {})
    kept = {
        _job(EXPORTS, {}, status="succeeded"),
        _job(COVERS, {"max_age_days": 7}, status="failed"),
        _job("library.tasks.run_scan", {"scan_job_id": 1}),
    }

    _drop_stale_jobs()

    assert _remaining() == kept


@pytest.mark.django_db
def test_keeps_the_periodic_cover_cleanup():
    periodic = _job(COVERS, {"timestamp": 1_800_000_000}, queueing_lock=COVERS_LOCK)

    _drop_stale_jobs()

    assert _remaining() == {periodic}


@pytest.mark.django_db
def test_frees_the_queueing_lock_for_the_periodic_run():
    _job(COVERS, {"max_age_days": 7}, queueing_lock=COVERS_LOCK)

    _drop_stale_jobs()

    assert cleanup_old_cover_jobs.defer(timestamp=1_800_000_000)


def test_runs_after_procrastinate_tables_exist_and_reverses_as_noop():
    from django.db import migrations

    dependencies = migration.Migration.dependencies
    assert ("procrastinate", "0041_post_retry_failed_job") in dependencies
    assert ("romcollections", "0008_remove_exportjob_expires_at") in dependencies
    (operation,) = migration.Migration.operations
    assert operation.sql == migration.DROP_STALE_JOBS
    assert operation.reverse_sql == migrations.RunSQL.noop
