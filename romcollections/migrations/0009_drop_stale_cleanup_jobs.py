"""Drop queued jobs of cleanup tasks that were removed or reshaped.

`cleanup_expired_exports` no longer exists, so its waiting jobs can only fail
as unknown tasks. `cleanup_old_cover_jobs` became a periodic task taking a
`timestamp`: a waiting job of the old self-rescheduling version (no
`timestamp`, maybe `max_age_days`) fails on its arguments and, until then,
holds the queueing lock that blocks the periodic run.
"""

from django.db import migrations

DROP_STALE_JOBS = """
DELETE FROM procrastinate_jobs
WHERE status = 'todo'
  AND (
      task_name = 'romcollections.tasks.cleanup_expired_exports'
      OR (
          task_name = 'romcollections.tasks.cleanup_old_cover_jobs'
          AND NOT (args ? 'timestamp')
      )
  );
"""


class Migration(migrations.Migration):
    dependencies = [
        ("romcollections", "0008_remove_exportjob_expires_at"),
        ("procrastinate", "0041_post_retry_failed_job"),
    ]

    operations = [migrations.RunSQL(DROP_STALE_JOBS, migrations.RunSQL.noop)]
