"""Tests for worker command and orphaned job cleanup."""

from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.utils import timezone

from library.job_cleanup import ORPHAN_ERROR, mark_orphaned_jobs
from library.management.commands.worker import Command as WorkerCommand
from library.models import (
    DownloadJob,
    Game,
    ImageMigrationJob,
    MetadataJob,
    ScanJob,
    SendJob,
    System,
    SystemMetadataJob,
    UploadJob,
)
from romcollections.models import Collection, CoverJob, ExportJob


def procrastinate_job(heartbeat_age_seconds: int | None, status: str = "doing") -> str:
    """Insert a Procrastinate job and return its ID as stored in task_id.

    Args:
        heartbeat_age_seconds: Age of the owning worker's last heartbeat, or
            None for a job without a worker (pruned worker or unclaimed job).
        status: Procrastinate job status.

    Returns:
        The job ID as text.
    """
    with connection.cursor() as cursor:
        worker_id = None
        if heartbeat_age_seconds is not None:
            cursor.execute(
                "INSERT INTO procrastinate_workers (last_heartbeat) "
                "VALUES (now() - make_interval(secs => %s)) RETURNING id",
                [heartbeat_age_seconds],
            )
            worker_id = cursor.fetchone()[0]
        cursor.execute(
            "INSERT INTO procrastinate_jobs (queue_name, task_name, status, worker_id) "
            "VALUES ('background', 'library.tasks.run_scan', %s, %s) RETURNING id",
            [status, worker_id],
        )
        return str(cursor.fetchone()[0])


def procrastinate_status(task_id: str) -> str:
    """Return the Procrastinate status of a job."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT status FROM procrastinate_jobs WHERE id = %s", [int(task_id)]
        )
        return cursor.fetchone()[0]


class TestCleanupOrphanedJobs(TestCase):
    """Test the cleanup_orphaned_jobs functionality."""

    def setUp(self):
        """Set up test data."""
        self.command = WorkerCommand()

        # Create a test system and game for MetadataJob
        self.system = System.objects.create(
            name="Test System",
            slug="test",
            extensions=[".test"],
            folder_names=["test"],
        )
        self.game = Game.objects.create(
            name="Test Game",
            system=self.system,
        )

    def test_cleanup_running_scan_jobs(self):
        """Test that RUNNING ScanJobs are marked as FAILED."""
        job = ScanJob.objects.create(
            path="/test/path",
            task_id="scan-task-1",
            status=ScanJob.STATUS_RUNNING,
        )

        cleaned = self.command.cleanup_orphaned_jobs()

        job.refresh_from_db()
        self.assertEqual(cleaned, 1)
        self.assertEqual(job.status, ScanJob.STATUS_FAILED)
        self.assertEqual(job.errors, ["Worker crashed during execution"])
        self.assertIsNotNone(job.completed_at)

    def test_cleanup_running_download_jobs(self):
        """Test that RUNNING DownloadJobs are marked as FAILED."""
        job = DownloadJob.objects.create(
            task_id="download-task-1",
            status=DownloadJob.STATUS_RUNNING,
            game_ids=[1, 2, 3],
            system_slug="test",
        )

        cleaned = self.command.cleanup_orphaned_jobs()

        job.refresh_from_db()
        self.assertEqual(cleaned, 1)
        self.assertEqual(job.status, DownloadJob.STATUS_FAILED)
        self.assertEqual(job.errors, ["Worker crashed during execution"])
        self.assertIsNotNone(job.completed_at)

    def test_cleanup_running_metadata_jobs(self):
        """Test that RUNNING MetadataJobs are marked as FAILED."""
        job = MetadataJob.objects.create(
            task_id="metadata-task-1",
            status=MetadataJob.STATUS_RUNNING,
            game=self.game,
        )

        cleaned = self.command.cleanup_orphaned_jobs()

        job.refresh_from_db()
        self.assertEqual(cleaned, 1)
        self.assertEqual(job.status, MetadataJob.STATUS_FAILED)
        self.assertEqual(job.error, "Worker crashed during execution")
        self.assertIsNotNone(job.completed_at)

    def test_cleanup_running_system_metadata_jobs(self):
        """Test that RUNNING SystemMetadataJobs are marked as FAILED."""
        job = SystemMetadataJob.objects.create(
            task_id="sysmeta-task-1",
            status=SystemMetadataJob.STATUS_RUNNING,
        )

        cleaned = self.command.cleanup_orphaned_jobs()

        job.refresh_from_db()
        self.assertEqual(cleaned, 1)
        self.assertEqual(job.status, SystemMetadataJob.STATUS_FAILED)
        self.assertEqual(job.error, "Worker crashed during execution")
        self.assertIsNotNone(job.completed_at)

    def test_cleanup_does_not_affect_pending_jobs(self):
        """Test that PENDING jobs are not affected."""
        job = ScanJob.objects.create(
            path="/test/path",
            task_id="pending-task-1",
            status=ScanJob.STATUS_PENDING,
        )

        cleaned = self.command.cleanup_orphaned_jobs()

        job.refresh_from_db()
        self.assertEqual(cleaned, 0)
        self.assertEqual(job.status, ScanJob.STATUS_PENDING)

    def test_cleanup_does_not_affect_completed_jobs(self):
        """Test that COMPLETED jobs are not affected."""
        job = ScanJob.objects.create(
            path="/test/path",
            task_id="completed-task-1",
            status=ScanJob.STATUS_COMPLETED,
            completed_at=timezone.now(),
        )

        cleaned = self.command.cleanup_orphaned_jobs()

        job.refresh_from_db()
        self.assertEqual(cleaned, 0)
        self.assertEqual(job.status, ScanJob.STATUS_COMPLETED)

    def test_cleanup_does_not_affect_failed_jobs(self):
        """Test that already FAILED jobs are not affected."""
        job = ScanJob.objects.create(
            path="/test/path",
            task_id="failed-task-1",
            status=ScanJob.STATUS_FAILED,
            errors=["Original error"],
            completed_at=timezone.now(),
        )

        cleaned = self.command.cleanup_orphaned_jobs()

        job.refresh_from_db()
        self.assertEqual(cleaned, 0)
        self.assertEqual(job.status, ScanJob.STATUS_FAILED)
        self.assertEqual(job.errors, ["Original error"])

    def test_cleanup_multiple_job_types(self):
        """Test cleanup of multiple job types in one call."""
        scan_job = ScanJob.objects.create(
            path="/test/path",
            task_id="scan-multi-1",
            status=ScanJob.STATUS_RUNNING,
        )
        download_job = DownloadJob.objects.create(
            task_id="download-multi-1",
            status=DownloadJob.STATUS_RUNNING,
            game_ids=[1],
            system_slug="test",
        )
        metadata_job = MetadataJob.objects.create(
            task_id="metadata-multi-1",
            status=MetadataJob.STATUS_RUNNING,
            game=self.game,
        )

        cleaned = self.command.cleanup_orphaned_jobs()

        self.assertEqual(cleaned, 3)

        scan_job.refresh_from_db()
        download_job.refresh_from_db()
        metadata_job.refresh_from_db()

        self.assertEqual(scan_job.status, ScanJob.STATUS_FAILED)
        self.assertEqual(download_job.status, DownloadJob.STATUS_FAILED)
        self.assertEqual(metadata_job.status, MetadataJob.STATUS_FAILED)

    def test_cleanup_returns_zero_when_no_running_jobs(self):
        """Test that cleanup returns 0 when there are no running jobs."""
        # Create only completed jobs
        ScanJob.objects.create(
            path="/test/path",
            task_id="completed-1",
            status=ScanJob.STATUS_COMPLETED,
        )

        cleaned = self.command.cleanup_orphaned_jobs()

        self.assertEqual(cleaned, 0)


class TestOrphanDetectionRespectsLiveWorkers(TestCase):
    """A starting worker must not fail jobs that other live workers are running."""

    def _procrastinate_job(self, heartbeat_age_seconds: int | None) -> str:
        return procrastinate_job(heartbeat_age_seconds)

    def _running_scan(self, task_id: str) -> ScanJob:
        return ScanJob.objects.create(
            path="/roms", task_id=task_id, status=ScanJob.STATUS_RUNNING
        )

    def test_job_held_by_live_worker_is_kept(self):
        scan = self._running_scan(self._procrastinate_job(heartbeat_age_seconds=5))

        cleaned = WorkerCommand().cleanup_orphaned_jobs()

        scan.refresh_from_db()
        self.assertEqual(cleaned, 0)
        self.assertEqual(scan.status, ScanJob.STATUS_RUNNING)

    def test_job_of_worker_with_stale_heartbeat_is_failed(self):
        scan = self._running_scan(self._procrastinate_job(heartbeat_age_seconds=600))

        WorkerCommand().cleanup_orphaned_jobs()

        scan.refresh_from_db()
        self.assertEqual(scan.status, ScanJob.STATUS_FAILED)

    def test_job_whose_worker_was_pruned_is_failed(self):
        scan = self._running_scan(self._procrastinate_job(heartbeat_age_seconds=None))

        WorkerCommand().cleanup_orphaned_jobs()

        scan.refresh_from_db()
        self.assertEqual(scan.status, ScanJob.STATUS_FAILED)

    def test_metadata_job_held_by_live_worker_is_kept(self):
        system = System.objects.create(
            name="Live", slug="live", extensions=[".x"], folder_names=[]
        )
        job = MetadataJob.objects.create(
            task_id=self._procrastinate_job(heartbeat_age_seconds=1),
            status=MetadataJob.STATUS_RUNNING,
            game=Game.objects.create(name="G", system=system),
        )

        WorkerCommand().cleanup_orphaned_jobs()

        job.refresh_from_db()
        self.assertEqual(job.status, MetadataJob.STATUS_RUNNING)

    def test_periodic_sweep_fails_orphans(self):
        from library.tasks import cleanup_orphaned_jobs

        scan = self._running_scan(self._procrastinate_job(heartbeat_age_seconds=600))

        result = cleanup_orphaned_jobs.func(0)

        scan.refresh_from_db()
        self.assertEqual(result, {"failed": 1})
        self.assertEqual(scan.status, ScanJob.STATUS_FAILED)

    def test_job_started_mid_cleanup_is_respected(self):
        """A job enqueued, claimed and started while cleanup runs must survive.

        The live-worker check has to happen inside the UPDATE statement: a
        snapshot of live jobs taken before the update would not contain this
        job and would falsely fail the record a worker just started.
        """
        scan = ScanJob.objects.create(path="/roms")  # enqueue_job placeholder
        intercepted: list[str] = []

        def start_before_update(execute, sql, params, many, context):
            # Just before cleanup updates scan jobs, enqueue_job saves the
            # task id, a live worker claims the job and the task marks the
            # record RUNNING.
            if not intercepted and sql.startswith(f'UPDATE "{ScanJob._meta.db_table}"'):
                intercepted.append(sql)
                ScanJob.objects.filter(pk=scan.pk).update(
                    task_id=procrastinate_job(heartbeat_age_seconds=0),
                    status=ScanJob.STATUS_RUNNING,
                )
            return execute(sql, params, many, context)

        with connection.execute_wrapper(start_before_update):
            cleaned = WorkerCommand().cleanup_orphaned_jobs()

        self.assertTrue(intercepted)
        self.assertEqual(cleaned, 0)
        scan.refresh_from_db()
        self.assertEqual(scan.status, ScanJob.STATUS_RUNNING)


class TestOrphanCleanupCoversEveryJobModel(TestCase):
    """Every job model a worker runs is failed when its worker dies."""

    def setUp(self):
        self.collection = Collection.objects.create(
            slug="orphans", name="Orphans", creator="tester"
        )

    def _jobs(self, heartbeat_age_seconds: int) -> list[tuple[object, str]]:
        """Create one record per job model in each status a worker runs it in.

        Args:
            heartbeat_age_seconds: Heartbeat age of the worker running each.

        Returns:
            (record, name of the field holding its job-level error) pairs.
        """
        # One Procrastinate job per record: most task_id columns are unique.
        ids = iter(lambda: procrastinate_job(heartbeat_age_seconds), None)
        return [
            (
                ImageMigrationJob.objects.create(
                    task_id=next(ids),
                    status=ImageMigrationJob.STATUS_RUNNING,
                    action=ImageMigrationJob.ACTION_MOVE,
                    old_path="/old",
                    new_path="/new",
                ),
                "error_message",
            ),
            (
                CoverJob.objects.create(
                    task_id=next(ids),
                    status=CoverJob.STATUS_RUNNING,
                    collection=self.collection,
                    job_type=CoverJob.JOB_TYPE_GENERATE,
                ),
                "error",
            ),
            (
                SendJob.objects.create(
                    task_id=next(ids), status=SendJob.STATUS_TESTING
                ),
                "error",
            ),
            (
                SendJob.objects.create(
                    task_id=next(ids), status=SendJob.STATUS_RUNNING
                ),
                "error",
            ),
            (
                ExportJob.objects.create(
                    task_id=next(ids),
                    status=ExportJob.STATUS_RUNNING,
                    collection=self.collection,
                ),
                "error",
            ),
            (
                UploadJob.objects.create(
                    task_id=next(ids),
                    status=UploadJob.STATUS_PROCESSING,
                    errors=["bad.zip: corrupt archive"],
                ),
                "errors",
            ),
        ]

    def test_records_of_dead_worker_are_failed(self):
        jobs = self._jobs(heartbeat_age_seconds=600)

        cleaned = mark_orphaned_jobs()

        self.assertEqual(cleaned, len(jobs))
        for job, error_field in jobs:
            with self.subTest(model=type(job).__name__, status=job.status):
                job.refresh_from_db()
                self.assertEqual(job.status, type(job).STATUS_FAILED)
                self.assertIsNotNone(job.completed_at)
                error = getattr(job, error_field)
                if isinstance(error, list):
                    # Errors gathered before the crash are kept.
                    self.assertEqual(error, ["bad.zip: corrupt archive", ORPHAN_ERROR])
                else:
                    self.assertEqual(error, ORPHAN_ERROR)

    def test_records_of_live_worker_are_kept(self):
        jobs = self._jobs(heartbeat_age_seconds=5)
        before = [(job.status, getattr(job, field)) for job, field in jobs]

        cleaned = mark_orphaned_jobs()

        self.assertEqual(cleaned, 0)
        for (job, error_field), expected in zip(jobs, before, strict=True):
            with self.subTest(model=type(job).__name__, status=job.status):
                job.refresh_from_db()
                self.assertEqual((job.status, getattr(job, error_field)), expected)
                self.assertIsNone(job.completed_at)

    def test_unblocks_metadata_storage_and_cover_generation(self):
        """The user-visible locks a killed worker left behind are released."""
        dead = procrastinate_job(heartbeat_age_seconds=600)
        ImageMigrationJob.objects.create(
            task_id=dead,
            status=ImageMigrationJob.STATUS_RUNNING,
            action=ImageMigrationJob.ACTION_MOVE,
            old_path="/old",
            new_path="/new",
        )
        CoverJob.objects.create(
            task_id=procrastinate_job(heartbeat_age_seconds=600),
            status=CoverJob.STATUS_RUNNING,
            collection=self.collection,
            job_type=CoverJob.JOB_TYPE_GENERATE,
        )

        mark_orphaned_jobs()

        self.assertFalse(
            ImageMigrationJob.objects.filter(
                status__in=[
                    ImageMigrationJob.STATUS_PENDING,
                    ImageMigrationJob.STATUS_RUNNING,
                ]
            ).exists()
        )
        with patch("romcollections.views.generate_collection_cover") as task:
            task.configure.return_value.defer.return_value = 4242
            response = self.client.post(
                f"/collections/{self.collection.creator}/{self.collection.slug}"
                "/cover/generate/"
            )
        self.assertEqual(response.status_code, 200, response.content)

    def test_queued_upload_is_kept(self):
        """finalize_upload sets PROCESSING before a worker claims the task."""
        upload = UploadJob.objects.create(
            task_id=procrastinate_job(heartbeat_age_seconds=None, status="todo"),
            status=UploadJob.STATUS_PROCESSING,
        )

        mark_orphaned_jobs()

        upload.refresh_from_db()
        self.assertEqual(upload.status, UploadJob.STATUS_PROCESSING)
        self.assertEqual(upload.errors, [])

    def test_records_without_task_id_are_left_alone(self):
        """No Procrastinate job runs a record without a task id.

        enqueue_job saves the task id in the transaction that publishes the
        task, so a worker never runs such a record; worker heartbeats say
        nothing about whoever drives it.
        """
        scan = ScanJob.objects.create(
            path="/roms", task_id=None, status=ScanJob.STATUS_RUNNING
        )
        migration = ImageMigrationJob.objects.create(
            status=ImageMigrationJob.STATUS_RUNNING,
            action=ImageMigrationJob.ACTION_ORPHAN,
            old_path="/old",
        )

        cleaned = mark_orphaned_jobs()

        self.assertEqual(cleaned, 0)
        scan.refresh_from_db()
        migration.refresh_from_db()
        self.assertEqual(scan.status, ScanJob.STATUS_RUNNING)
        self.assertEqual(migration.status, ImageMigrationJob.STATUS_RUNNING)


class TestUploadResolveIsNotOrphaned(TestCase):
    """Resolving unidentified uploads runs inline in a web request."""

    def test_cleanup_during_resolve_keeps_the_upload(self):
        import tempfile
        from pathlib import Path

        system = System.objects.create(
            name="Resolve", slug="resolve", extensions=[".bin"], folder_names=[]
        )
        # The worker task that found the unidentified file has finished.
        finished = procrastinate_job(heartbeat_age_seconds=None, status="succeeded")
        temp_dir = Path(tempfile.mkdtemp())
        rom = temp_dir / "mystery.bin"
        rom.write_bytes(b"\x00rom")
        upload = UploadJob.objects.create(
            task_id=finished,
            status=UploadJob.STATUS_AWAITING_INPUT,
            unidentified_files=[{"temp_path": str(rom), "filename": rom.name}],
        )
        seen: list[tuple[str, list[str]]] = []

        def sweep_mid_request(filename, system):
            # The periodic orphan sweep runs while the request is processing.
            mark_orphaned_jobs()
            row = UploadJob.objects.get(pk=upload.pk)
            seen.append((row.status, row.errors))
            return True  # duplicate: skip the file

        with (
            self.settings(UPLOAD_TEMP_DIR=str(temp_dir)),
            patch("library.upload.check_duplicate", side_effect=sweep_mid_request),
        ):
            response = self.client.post(
                f"/upload/{upload.pk}/resolve/",
                {"assignments": {str(rom): system.slug}},
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(seen, [(UploadJob.STATUS_PROCESSING, [])])
        upload.refresh_from_db()
        self.assertEqual(upload.status, UploadJob.STATUS_COMPLETED)
        self.assertNotIn(ORPHAN_ERROR, upload.errors)


class TestCheckQueueFixOrphaned(TestCase):
    """check_queue --fix-orphaned must leave live workers' jobs alone."""

    def test_fails_only_jobs_without_a_live_worker(self):
        live = procrastinate_job(heartbeat_age_seconds=5)
        dead = procrastinate_job(heartbeat_age_seconds=600)
        pruned = procrastinate_job(heartbeat_age_seconds=None)
        live_send = SendJob.objects.create(task_id=live, status=SendJob.STATUS_RUNNING)
        dead_send = SendJob.objects.create(task_id=dead, status=SendJob.STATUS_RUNNING)

        call_command("check_queue", "--fix-orphaned", stdout=StringIO())

        self.assertEqual(procrastinate_status(live), "doing")
        self.assertEqual(procrastinate_status(dead), "failed")
        self.assertEqual(procrastinate_status(pruned), "failed")
        live_send.refresh_from_db()
        dead_send.refresh_from_db()
        self.assertEqual(live_send.status, SendJob.STATUS_RUNNING)
        self.assertEqual(dead_send.status, SendJob.STATUS_FAILED)
        self.assertEqual(dead_send.error, ORPHAN_ERROR)

    def test_warning_counts_only_jobs_without_a_live_worker(self):
        procrastinate_job(heartbeat_age_seconds=5)
        procrastinate_job(heartbeat_age_seconds=600)
        out = StringIO()

        call_command("check_queue", stdout=out)

        self.assertIn("1 'doing' job(s) have no live worker", out.getvalue())
