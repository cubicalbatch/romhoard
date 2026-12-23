"""Custom worker command with orphaned job cleanup.

Periodic maintenance (orphan sweeps, temp file cleanup, old job records) runs
as `@app.periodic` tasks, which every worker's periodic deferrer schedules.
"""

import logging

from django.core.management import call_command
from django.core.management.base import BaseCommand

from library.job_cleanup import mark_orphaned_jobs
from library.tasks import complete_finished_batches

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Start Procrastinate worker with orphaned job cleanup"

    def add_arguments(self, parser):
        # Accept all arguments that procrastinate worker accepts
        parser.add_argument("--concurrency", type=int, default=1)
        parser.add_argument("--queues", type=str, default="")
        parser.add_argument("--name", type=str, default="")

    def handle(self, *args, **options):
        # Cleanup orphaned jobs from crashed worker
        cleaned = self.cleanup_orphaned_jobs()
        if cleaned:
            logger.info(
                f"Marked {cleaned} orphaned job(s) as FAILED from previous worker crash"
            )

        # Build args for procrastinate worker
        worker_args = ["worker"]
        if options["concurrency"]:
            worker_args.extend(["--concurrency", str(options["concurrency"])])
        if options["queues"]:
            worker_args.extend(["--queues", options["queues"]])
        if options["name"]:
            worker_args.extend(["--name", options["name"]])

        # Delegate to procrastinate worker
        call_command("procrastinate", *worker_args)

    def cleanup_orphaned_jobs(self) -> int:
        """Fail jobs whose worker is gone and complete the batches they held up."""
        failed = mark_orphaned_jobs()
        complete_finished_batches()
        return failed
