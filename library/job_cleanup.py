"""Fail job records whose worker died mid-run."""

import json
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from django.db import ProgrammingError, connection, models
from django.utils import timezone

from romcollections.models import CoverJob, ExportJob

from .models import (
    DownloadJob,
    ImageMigrationJob,
    MetadataBatch,
    MetadataJob,
    ScanJob,
    SendJob,
    SystemMetadataJob,
    UploadJob,
)

logger = logging.getLogger(__name__)

ORPHAN_ERROR = "Worker crashed during execution"

# PostgreSQL SQLSTATE for undefined_table (tables not yet migrated).
_SQLSTATE_UNDEFINED_TABLE = "42P01"

# A worker is alive while its heartbeat is recent. Procrastinate beats every
# 10 s and prunes workers silent for 30 s; 60 s leaves room for slow beats.
LIVE_WORKER_WINDOW = timedelta(seconds=60)

# SQL condition: the Procrastinate job aliased `j` belongs to a worker with a
# recent heartbeat. Takes LIVE_WORKER_WINDOW as its only parameter.
HAS_LIVE_WORKER_SQL = (
    "EXISTS (SELECT 1 FROM procrastinate_workers w"
    " WHERE w.id = j.worker_id AND w.last_heartbeat > now() - %s)"
)


def _is_missing_table_error(exc: ProgrammingError) -> bool:
    """Return True when ``exc`` is PostgreSQL's undefined_table (42P01) error."""
    cause = exc.__cause__
    sqlstate = getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)
    return sqlstate == _SQLSTATE_UNDEFINED_TABLE


@dataclass(frozen=True)
class OrphanSpec:
    """Which records of a job model a dead worker leaves behind.

    Attributes:
        model: Job model with `status`, `task_id`, `completed_at` and a
            `STATUS_FAILED` constant.
        active_statuses: Statuses its task sets while a worker runs it.
        error_field: Field that receives ORPHAN_ERROR. A JSON list gets it
            appended; a text field is overwritten.
    """

    model: type[models.Model]
    active_statuses: tuple[str, ...]
    error_field: str

    def set_error_sql(self) -> tuple[str, str]:
        """Return the SET clause recording ORPHAN_ERROR and its parameter."""
        field = self.model._meta.get_field(self.error_field)
        if not isinstance(field, models.Field) or not field.column:
            raise TypeError(
                f"{self.model.__name__}.{self.error_field} has no database column"
            )
        column = connection.ops.quote_name(field.column)
        if isinstance(field, models.JSONField):
            return f"{column} = {column} || %s::jsonb", json.dumps([ORPHAN_ERROR])
        return f"{column} = %s", ORPHAN_ERROR


ORPHAN_SPECS = (
    OrphanSpec(ScanJob, (ScanJob.STATUS_RUNNING,), "errors"),
    OrphanSpec(DownloadJob, (DownloadJob.STATUS_RUNNING,), "errors"),
    OrphanSpec(MetadataBatch, (MetadataBatch.STATUS_QUEUING,), "error"),
    OrphanSpec(MetadataJob, (MetadataJob.STATUS_RUNNING,), "error"),
    OrphanSpec(SystemMetadataJob, (SystemMetadataJob.STATUS_RUNNING,), "error"),
    OrphanSpec(SendJob, (SendJob.STATUS_TESTING, SendJob.STATUS_RUNNING), "error"),
    # PROCESSING also covers an upload queued by finalize_upload (its task is
    # still 'todo') and an inline resolve_unidentified request (no task_id).
    OrphanSpec(UploadJob, (UploadJob.STATUS_PROCESSING,), "errors"),
    OrphanSpec(ImageMigrationJob, (ImageMigrationJob.STATUS_RUNNING,), "error_message"),
    OrphanSpec(ExportJob, (ExportJob.STATUS_RUNNING,), "error"),
    OrphanSpec(CoverJob, (CoverJob.STATUS_RUNNING,), "error"),
)


def mark_orphaned_jobs() -> int:
    """Mark active job records as FAILED when no worker will run their task.

    Several workers share the database (one per queue group), so a starting
    worker must leave jobs of its live siblings alone. A record in an active
    status is orphaned when its Procrastinate job is neither waiting to run
    ('todo': the task resets the record when it starts) nor being run by a
    worker with a recent heartbeat. A worker that just crashed still looks
    alive for up to LIVE_WORKER_WINDOW; the periodic `cleanup_orphaned_jobs`
    task catches it.

    Also transitions dead ``'doing'`` rows in ``procrastinate_jobs`` to
    ``'failed'`` so crashed workers do not leave phantom in-progress rows.

    Records without a task_id are left alone. `enqueue_job` saves the task ID
    in the transaction that publishes the task, so a worker never runs a
    record without one; such a record is driven inline (an upload resolved by
    a web request), and worker heartbeats say nothing about it.

    Each model is updated by a single statement whose live-worker check runs
    inside the UPDATE, so a job claimed by a starting worker is never judged
    against a stale snapshot and falsely failed.

    Returns:
        Number of application job records marked FAILED.
    """
    cleaned = 0
    now = timezone.now()
    try:
        with connection.cursor() as cursor:
            for spec in ORPHAN_SPECS:
                set_error, error_param = spec.set_error_sql()
                statuses = ", ".join(["%s"] * len(spec.active_statuses))
                params: list[Any] = [
                    getattr(spec.model, "STATUS_FAILED"),
                    now,
                    error_param,
                    *spec.active_statuses,
                    LIVE_WORKER_WINDOW,
                ]
                cursor.execute(
                    f"UPDATE {connection.ops.quote_name(spec.model._meta.db_table)} "
                    f"SET status = %s, completed_at = %s, {set_error} "
                    f"WHERE status IN ({statuses}) "
                    "AND task_id <> '' "  # also false for NULL
                    "AND task_id NOT IN ("
                    "    SELECT j.id::text FROM procrastinate_jobs j"
                    "    WHERE j.status = 'todo'"
                    f"      OR (j.status = 'doing' AND {HAS_LIVE_WORKER_SQL}))",
                    params,
                )
                count = cursor.rowcount
                if count:
                    logger.info(
                        f"Marked {count} orphaned {spec.model.__name__}(s) as FAILED"
                    )
                cleaned += count

            procrastinate_params: list[Any] = [LIVE_WORKER_WINDOW]
            cursor.execute(
                "UPDATE procrastinate_jobs AS j SET status = 'failed' "
                f"WHERE j.status = 'doing' AND NOT {HAS_LIVE_WORKER_SQL}",
                procrastinate_params,
            )
            if cursor.rowcount:
                logger.info(
                    f"Marked {cursor.rowcount} orphaned Procrastinate job(s) as failed"
                )
    except ProgrammingError as exc:
        if _is_missing_table_error(exc):
            logger.debug("Skipping orphan cleanup - tables not yet created")
            return 0
        raise
    return cleaned
