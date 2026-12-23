"""Background task lifecycles: retries, cancellation, merges and one-transaction enqueues."""

import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.utils import timezone
from procrastinate.exceptions import JobAborted
from procrastinate.job_context import AbortReason

from library import tasks
from library.lookup.base import LookupResult
from library.metadata.screenscraper import ScreenScraperRateLimited
from library.models import (
    Game,
    ImageMigrationJob,
    MetadataBatch,
    MetadataJob,
    ScanJob,
    ScanPath,
    System,
    SystemMetadataJob,
)

pytestmark = pytest.mark.django_db

PAUSED = ScreenScraperRateLimited(timezone.now() + timedelta(hours=1))


@pytest.fixture
def system():
    return System.objects.create(
        name="Audit",
        slug="audit",
        extensions=[".rom"],
        folder_names=[],
        screenscraper_ids=[1],
    )


@pytest.fixture
def game(system):
    return Game.objects.create(name="Sonic", system=system)


@pytest.fixture
def no_followups():
    with patch("library.tasks._trigger_cover_for_collections_if_done") as cover:
        yield cover


def context(attempts=0, abort=None):
    """A worker context: `abort` is None or the AbortReason the worker reports."""
    ctx = MagicMock()
    ctx.job.attempts = attempts
    ctx.should_abort.side_effect = lambda: abort is not None
    ctx.abort_reason.side_effect = lambda: abort
    return ctx


def batch_with_job(game, **job_fields):
    batch = MetadataBatch.objects.create(
        status=MetadataBatch.STATUS_RUNNING, started_at=timezone.now()
    )
    job = MetadataJob.objects.create(batch=batch, game=game, **job_fields)
    return batch, job


def procrastinate_jobs(task_name: str) -> list[tuple[str, dict]]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT status, args FROM procrastinate_jobs WHERE task_name = %s",
            [task_name],
        )
        return [
            (status, json.loads(args) if isinstance(args, str) else args)
            for status, args in cursor.fetchall()
        ]


def run_metadata(job, ctx=None, metadata=None, side_effect=None):
    with patch(
        "library.metadata.matcher.fetch_metadata_for_game",
        return_value=metadata,
        side_effect=side_effect,
    ):
        return tasks.run_metadata_job_for_game.func(ctx or context(), job.pk)


# --- run_metadata_job_for_game ------------------------------------------------


class TestMetadataJobRetries:
    def test_failure_procrastinate_retries_leaves_job_pending(self, game, no_followups):
        batch, job = batch_with_job(game, status=MetadataJob.STATUS_PENDING)

        with pytest.raises(ConnectionError):
            run_metadata(job, context(attempts=1), side_effect=ConnectionError("reset"))

        job.refresh_from_db()
        assert (job.status, job.error) == (MetadataJob.STATUS_PENDING, "reset")
        assert job.started_at is None and job.completed_at is None
        batch.refresh_from_db()
        assert batch.status == MetadataBatch.STATUS_RUNNING
        no_followups.assert_not_called()

    def test_last_attempt_fails_the_job_and_finishes_the_batch(
        self, game, no_followups
    ):
        batch, job = batch_with_job(game)

        with pytest.raises(ConnectionError):
            run_metadata(job, context(attempts=3), side_effect=ConnectionError("reset"))

        job.refresh_from_db()
        assert (job.status, job.error) == (MetadataJob.STATUS_FAILED, "reset")
        assert job.completed_at is not None
        batch.refresh_from_db()
        assert batch.status == MetadataBatch.STATUS_COMPLETED
        no_followups.assert_called_once()

    def test_success_clears_the_previous_error(self, game, no_followups):
        _, job = batch_with_job(game, error="reset")

        run_metadata(job, metadata=None)

        job.refresh_from_db()
        assert (job.status, job.error) == (MetadataJob.STATUS_COMPLETED, "")

    def test_failure_of_a_job_the_user_aborted_is_not_retried(self, game, no_followups):
        """Procrastinate fails, not retries, a job whose abort was requested."""
        _, job = batch_with_job(game)
        ctx = context()

        def abort_then_fail(_game):
            ctx.should_abort.side_effect = lambda: True
            ctx.abort_reason.side_effect = lambda: AbortReason.USER_REQUEST
            raise ConnectionError("reset")

        with pytest.raises(ConnectionError):
            run_metadata(job, ctx, side_effect=abort_then_fail)

        job.refresh_from_db()
        assert job.status == MetadataJob.STATUS_CANCELLED

    def test_worker_shutdown_before_start_is_retried_not_cancelled(
        self, game, no_followups
    ):
        _, job = batch_with_job(game)

        with pytest.raises(JobAborted):
            run_metadata(job, context(abort=AbortReason.SHUTDOWN))

        job.refresh_from_db()
        assert job.status == MetadataJob.STATUS_PENDING

    def test_retry_decision_follows_procrastinate_attempt_counter(self):
        """api_retry allows three retries: attempts 0, 1 and 2 retry, 3 does not."""
        job = MagicMock()
        for attempts, retried in [(0, True), (2, True), (3, False)]:
            job.attempts = attempts
            decision = tasks.api_retry.get_retry_exception(RuntimeError(), job)
            assert (decision is not None) == retried


class TestMetadataJobCancellation:
    def test_pause_reschedules_in_one_transaction(self, game, no_followups):
        _, job = batch_with_job(game)

        result = run_metadata(job, side_effect=PAUSED)

        assert result["status"] == "rescheduled"
        job.refresh_from_db()
        assert job.status == MetadataJob.STATUS_PENDING
        [(status, args)] = procrastinate_jobs("library.tasks.run_metadata_job_for_game")
        assert (status, args) == ("todo", {"metadata_job_id": job.pk})
        assert job.task_id is not None
        no_followups.assert_not_called()

    @pytest.mark.parametrize("cancel", ["batch", "abort"])
    def test_pause_does_not_resurrect_a_cancelled_job(self, game, no_followups, cancel):
        batch, job = batch_with_job(game)
        ctx = context()

        def cancel_during_fetch(_game):
            if cancel == "batch":
                MetadataBatch.objects.filter(pk=batch.pk).update(
                    status=MetadataBatch.STATUS_CANCELLED
                )
            else:
                ctx.should_abort.side_effect = lambda: True
                ctx.abort_reason.side_effect = lambda: AbortReason.USER_REQUEST
            raise PAUSED

        with pytest.raises(JobAborted):
            run_metadata(job, ctx, side_effect=cancel_during_fetch)

        job.refresh_from_db()
        assert job.status == MetadataJob.STATUS_CANCELLED
        assert procrastinate_jobs("library.tasks.run_metadata_job_for_game") == []

    def test_cancel_while_running_is_not_overwritten_by_completion(
        self, game, no_followups
    ):
        _, job = batch_with_job(game)

        def cancel(_game):
            MetadataJob.objects.filter(pk=job.pk).update(
                status=MetadataJob.STATUS_CANCELLED
            )

        run_metadata(job, side_effect=cancel)

        job.refresh_from_db()
        assert job.status == MetadataJob.STATUS_CANCELLED

    def test_cancel_between_load_and_start_is_honored(self, game, no_followups):
        _, job = batch_with_job(game)
        ctx = context()

        def cancel_now():
            MetadataJob.objects.filter(pk=job.pk).update(
                status=MetadataJob.STATUS_CANCELLED
            )
            return False

        ctx.should_abort.side_effect = cancel_now

        with pytest.raises(JobAborted):
            run_metadata(job, ctx)

        job.refresh_from_db()
        assert job.status == MetadataJob.STATUS_CANCELLED


class TestMetadataJobMerges:
    def test_metadata_follows_a_merge_during_the_fetch(self, game, no_followups):
        """identify_game merged the game away while ScreenScraper answered."""
        from library.merge import merge_games

        canonical = Game.objects.create(name="Sonic the Hedgehog", system=game.system)
        _, job = batch_with_job(game)

        def merge_then_answer(_game):
            merge_games(canonical, game)
            return {"id": 7, "media": []}

        with patch(
            "library.metadata.matcher.apply_metadata_to_game", return_value=True
        ) as apply:
            result = run_metadata(job, side_effect=merge_then_answer)

        assert result == {"matched": True, "images": 0}
        assert apply.call_args.args[0].pk == canonical.pk
        job.refresh_from_db()
        assert (job.game_id, job.status) == (canonical.pk, MetadataJob.STATUS_COMPLETED)

    def test_game_deleted_during_the_fetch_is_skipped(self, game, no_followups):
        batch, job = batch_with_job(game)

        def delete(_game):
            Game.objects.filter(pk=game.pk).delete()
            return {"id": 7}

        with patch("library.metadata.matcher.apply_metadata_to_game") as apply:
            apply.return_value = False
            result = run_metadata(job, side_effect=delete)

        assert result == {"status": "skipped", "reason": "game_deleted"}
        batch.refresh_from_db()
        assert batch.status == MetadataBatch.STATUS_COMPLETED

    def test_failure_after_the_game_was_deleted_does_not_resurrect_the_job(
        self, game, no_followups
    ):
        _, job = batch_with_job(game)

        def delete_then_fail(_game):
            Game.objects.filter(pk=game.pk).delete()
            raise ConnectionError("reset")

        with pytest.raises(ConnectionError):
            run_metadata(job, context(attempts=3), side_effect=delete_then_fail)

        assert not MetadataJob.objects.filter(pk=job.pk).exists()

    def test_no_match_after_a_merge_does_not_mark_the_survivor(
        self, game, no_followups
    ):
        from library.merge import merge_games

        canonical = Game.objects.create(name="Sonic 1", system=game.system)
        _, job = batch_with_job(game)

        run_metadata(job, side_effect=lambda _game: merge_games(canonical, game))

        canonical.refresh_from_db()
        assert canonical.metadata_match_failed is False


# --- run_system_metadata_fetch -------------------------------------------------


class TestSystemMetadataJob:
    def run(self, job, ctx=None, side_effect=None):
        with patch(
            "library.metadata.matcher.fetch_system_metadata_for_job",
            side_effect=side_effect,
            return_value={"updated": 1, "skipped": 0, "icons_downloaded": 0},
        ):
            return tasks.run_system_metadata_fetch.func(ctx or context(), job.pk)

    def test_job_cancelled_while_pending_never_runs(self):
        job = SystemMetadataJob.objects.create(
            task_id="1", status=SystemMetadataJob.STATUS_CANCELLED
        )
        fetch = MagicMock()

        with pytest.raises(JobAborted):
            self.run(job, side_effect=fetch)

        fetch.assert_not_called()
        job.refresh_from_db()
        assert job.status == SystemMetadataJob.STATUS_CANCELLED

    def test_pause_after_cancel_does_not_reschedule(self):
        job = SystemMetadataJob.objects.create(task_id="1")

        def cancel_then_pause(progress_callback):
            SystemMetadataJob.objects.filter(pk=job.pk).update(
                status=SystemMetadataJob.STATUS_CANCELLED
            )
            raise PAUSED

        with pytest.raises(JobAborted):
            self.run(job, side_effect=cancel_then_pause)

        job.refresh_from_db()
        assert job.status == SystemMetadataJob.STATUS_CANCELLED
        assert procrastinate_jobs("library.tasks.run_system_metadata_fetch") == []

    @pytest.mark.parametrize(
        ("attempts", "status"),
        [(0, SystemMetadataJob.STATUS_PENDING), (3, SystemMetadataJob.STATUS_FAILED)],
    )
    def test_failure_keeps_progress(self, attempts, status):
        job = SystemMetadataJob.objects.create(task_id="1")

        def fail_midway(progress_callback):
            progress_callback({"systems_total": 9, "systems_processed": 4})
            raise ConnectionError("reset")

        with pytest.raises(ConnectionError):
            self.run(job, context(attempts=attempts), side_effect=fail_midway)

        job.refresh_from_db()
        assert (job.status, job.error) == (status, "reset")
        assert (job.systems_total, job.systems_processed) == (9, 4)

    def test_cancel_keeps_progress(self):
        job = SystemMetadataJob.objects.create(task_id="1")
        ctx = context()

        def cancel_midway(progress_callback):
            progress_callback({"systems_total": 9, "systems_processed": 4})
            ctx.should_abort.side_effect = lambda: True
            ctx.abort_reason.side_effect = lambda: AbortReason.USER_REQUEST
            progress_callback({"systems_total": 9, "systems_processed": 5})

        with pytest.raises(JobAborted):
            self.run(job, ctx, side_effect=cancel_midway)

        job.refresh_from_db()
        assert job.status == SystemMetadataJob.STATUS_CANCELLED
        assert job.systems_processed == 4


# --- Batch and single-job queueing ------------------------------------------


class TestMetadataQueueing:
    @pytest.fixture(autouse=True)
    def credentials(self):
        with patch(
            "library.metadata.screenscraper.screenscraper_available", return_value=True
        ):
            yield

    def test_batch_skips_systems_screenscraper_does_not_know(self, game):
        unknown = System.objects.create(
            name="Unknown", slug="unknown", extensions=[], folder_names=[]
        )
        Game.objects.create(name="Homebrew", system=unknown)
        batch = MetadataBatch.objects.create(status=MetadataBatch.STATUS_QUEUING)

        tasks.queue_metadata_batch.func(batch.pk)

        assert list(batch.jobs.values_list("game_id", flat=True)) == [game.pk]

    def test_batch_that_cannot_queue_fails_with_its_error(self, game):
        Game.objects.create(name="Tails", system=game.system)
        batch = MetadataBatch.objects.create(status=MetadataBatch.STATUS_QUEUING)
        enqueue = tasks.enqueue_job
        calls = []

        def fail_second(job, task, **kwargs):
            calls.append(job)
            if len(calls) == 2:
                raise RuntimeError("queue unavailable")
            return enqueue(job, task, **kwargs)

        with (
            patch("library.tasks.enqueue_job", side_effect=fail_second),
            pytest.raises(RuntimeError),
        ):
            tasks.queue_metadata_batch.func(batch.pk)

        batch.refresh_from_db()
        assert (batch.status, batch.error) == (
            MetadataBatch.STATUS_FAILED,
            "queue unavailable",
        )
        assert batch.completed_at is not None
        # The job whose task was never published was rolled back with it.
        assert batch.jobs.count() == 1
        assert not batch.jobs.filter(task_id__isnull=True).exists()

    def test_single_game_job_is_not_left_without_a_task(self, game):
        with (
            patch("library.tasks.enqueue_job", side_effect=RuntimeError("down")),
            pytest.raises(RuntimeError),
        ):
            tasks.queue_game_metadata(game)

        assert not MetadataJob.objects.exists()

    def test_scan_is_not_left_without_a_task(self, tmp_path):
        scan_path = ScanPath.objects.create(path=str(tmp_path))
        with (
            patch("library.tasks.enqueue_job", side_effect=RuntimeError("down")),
            pytest.raises(RuntimeError),
        ):
            tasks.queue_path_scan(scan_path, priority=10)

        assert not ScanJob.objects.exists()


# --- apply_hash_name and run_hash_lookup --------------------------------------


def hash_result(name: str) -> LookupResult:
    return LookupResult(
        name=name,
        region="",
        revision="",
        tags=[],
        source="NoIntros",
        confidence=1.0,
        raw_name=name,
    )


class TestHashNaming:
    def test_name_differing_only_in_case_merges(self, game):
        existing = Game.objects.create(name="SONIC THE HEDGEHOG", system=game.system)

        survivor = tasks.apply_hash_name(game, hash_result("Sonic the Hedgehog"))

        assert survivor is not None and survivor.pk == existing.pk
        assert not Game.objects.filter(pk=game.pk).exists()

    def test_name_taken_during_the_rename_merges_instead_of_failing(self, game):
        """A concurrent rename/insert wins the unique (name, system) race."""
        find = tasks._game_named
        rival: list[Game] = []

        def taken_after_lookup(name, game):
            found = find(name, game)
            if not rival:
                rival.append(Game.objects.create(name=name, system=game.system))
            return found

        with patch("library.tasks._game_named", side_effect=taken_after_lookup):
            survivor = tasks.apply_hash_name(game, hash_result("Sonic the Hedgehog"))

        assert survivor is not None and survivor.pk == rival[0].pk
        assert not Game.objects.filter(pk=game.pk).exists()

    def test_hash_lookup_reports_a_screenscraper_pause(self, game):
        from library.models import ROM, ROMSet

        ROM.objects.create(
            rom_set=ROMSet.objects.create(game=game),
            file_path="/roms/sonic.rom",
            file_name="sonic.rom",
            file_size=1,
            crc32="deadbeef",
        )

        with patch("library.lookup.lookup_rom", side_effect=PAUSED) as lookup:
            result = tasks.run_hash_lookup.func(game.pk)

        assert result["matched"] is False
        assert "paused" in result["error"]
        assert lookup.call_args.kwargs["allow_name_search"] is False


# --- System icons ---------------------------------------------------------------


class TestSystemIcons:
    def test_only_one_icon_fetch_waits_at_a_time(self):
        tasks.queue_system_icon_fetch()
        tasks.queue_system_icon_fetch()

        assert len(procrastinate_jobs("library.tasks.auto_fetch_system_icons")) == 1

    @pytest.mark.parametrize("paused_how", ["setting", "raised"])
    def test_icon_fetch_waits_out_a_pause(self, game, paused_how):
        from library.metadata.screenscraper import set_pause

        if paused_how == "setting":
            set_pause("rate_limit")
        with (
            patch(
                "library.metadata.screenscraper.screenscraper_available",
                return_value=True,
            ),
            patch(
                "library.metadata.matcher.fetch_system_metadata_for_job",
                side_effect=PAUSED,
            ) as fetch,
        ):
            result = tasks.auto_fetch_system_icons.func()

        assert result == {"status": "skipped", "reason": "paused"}
        assert fetch.called == (paused_how == "raised")


# --- run_scan -------------------------------------------------------------------


class TestScanJob:
    def test_scan_cancelled_while_pending_never_runs(self):
        job = ScanJob.objects.create(path="/roms", status=ScanJob.STATUS_CANCELLED)

        with (
            patch("library.tasks.scan_directory") as scan,
            pytest.raises(JobAborted),
        ):
            tasks.run_scan.func(context(), job.pk)

        scan.assert_not_called()
        job.refresh_from_db()
        assert job.status == ScanJob.STATUS_CANCELLED

    def test_cancel_during_the_scan_is_not_overwritten(self):
        job = ScanJob.objects.create(path="/roms")

        def cancel(*args, **kwargs):
            ScanJob.objects.filter(pk=job.pk).update(status=ScanJob.STATUS_CANCELLED)
            return {"added": 2}

        with (
            patch("library.tasks.scan_directory", side_effect=cancel),
            patch("library.tasks.auto_fetch_system_icons"),
        ):
            tasks.run_scan.func(context(), job.pk)

        job.refresh_from_db()
        assert (job.status, job.added) == (ScanJob.STATUS_CANCELLED, 2)


# --- run_image_migration ----------------------------------------------------------


class TestImageMigration:
    def test_cancel_keeps_progress(self, tmp_path, game):
        old = tmp_path / "old"
        for index in range(3):
            path = old / "games" / f"{index}.png"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"png")
        job = ImageMigrationJob.objects.create(action="orphan", old_path=str(old))
        ctx = context()
        calls = iter([False, False, True])
        ctx.should_abort.side_effect = lambda: next(calls)

        with pytest.raises(JobAborted):
            tasks.run_image_migration.func(ctx, job.pk)

        job.refresh_from_db()
        assert job.status == ImageMigrationJob.STATUS_FAILED
        assert (job.total_images, job.processed_images) == (3, 2)

    def test_delete_removes_empty_folders_of_the_old_location(self, tmp_path, game):
        old, new = tmp_path / "old", tmp_path / "new"
        image = old / "games" / "audit" / "1" / "cover.png"
        image.parent.mkdir(parents=True)
        image.write_bytes(b"png")
        job = ImageMigrationJob.objects.create(
            action="delete", old_path=str(old), new_path=str(new)
        )

        with patch("library.image_utils.get_image_storage_path", return_value=new):
            tasks.run_image_migration.func(context(), job.pk)

        assert not (old / "games").exists()
        assert old.exists()


# --- Cover generation trigger -----------------------------------------------------


class TestCoverTrigger:
    def test_collections_with_a_cover_are_not_checked(
        self, game, django_assert_max_num_queries
    ):
        from romcollections.models import Collection, CollectionEntry

        for slug, has_cover in [("covered", True), ("bare", False)]:
            collection = Collection.objects.create(
                slug=slug, name=slug, creator="me", has_cover=has_cover
            )
            CollectionEntry.objects.bulk_create(
                CollectionEntry(
                    collection=collection,
                    game_name=name,
                    system_slug=game.system.slug,
                    position=position,
                )
                for position, name in enumerate(["Sonic", *map(str, range(30))])
            )

        with (
            patch("romcollections.tasks.maybe_generate_cover") as generate,
            django_assert_max_num_queries(4),
        ):
            tasks._trigger_cover_for_collections_if_done(game)

        assert [call.args[0].slug for call in generate.call_args_list] == ["bare"]
