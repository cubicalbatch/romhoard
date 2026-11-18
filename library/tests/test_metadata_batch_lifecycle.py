"""Metadata jobs must not be duplicated, outlive a cancel, or strand a batch.

Every metadata job can spend ~100 ScreenScraper calls on a game with no
match, and exhausting the daily quotas pauses all metadata until Paris
midnight. These tests pin down when jobs are (not) created and run.
"""

from itertools import count
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.urls import reverse
from django.utils import timezone
from procrastinate.exceptions import JobAborted

from library.models import Game, MetadataBatch, MetadataJob, System
from library.queues import PRIORITY_BULK, PRIORITY_HIGH, enqueue_job
from library.tasks import (
    cleanup_orphaned_jobs,
    queue_metadata_batch,
    run_metadata_job_for_game,
)

TERMINAL_STATUSES = [
    MetadataJob.STATUS_COMPLETED,
    MetadataJob.STATUS_FAILED,
    MetadataJob.STATUS_CANCELLED,
]
ACTIVE_STATUSES = [MetadataJob.STATUS_PENDING, MetadataJob.STATUS_RUNNING]


@pytest.fixture
def system(db):
    return System.objects.create(
        name="Batch System",
        slug="batch-system",
        extensions=[".rom"],
        folder_names=[],
        screenscraper_ids=[1],
    )


@pytest.fixture
def games(system):
    return [Game.objects.create(name=f"Game {i}", system=system) for i in range(5)]


@pytest.fixture
def scraper_available():
    with patch(
        "library.metadata.screenscraper.screenscraper_available", return_value=True
    ):
        yield


@pytest.fixture
def mock_task():
    """Replace the metadata task so enqueueing records calls but runs nothing."""
    task_ids = count(1000)
    with patch("library.tasks.run_metadata_job_for_game") as task:
        task.configure.return_value.defer.side_effect = lambda **kw: next(task_ids)
        yield task


def _context():
    context = MagicMock()
    context.should_abort.return_value = False
    return context


def _run_batch(**kwargs) -> MetadataBatch:
    batch = MetadataBatch.objects.create(status=MetadataBatch.STATUS_QUEUING)
    queue_metadata_batch.func(batch.pk, **kwargs)
    batch.refresh_from_db()
    return batch


class TestBatchSkipsActiveJobs:
    @pytest.mark.parametrize("status", ACTIVE_STATUSES)
    def test_batch_skips_games_with_active_job(
        self, games, scraper_available, mock_task, status
    ):
        """A scan's auto-queued job must not get a twin from "Fetch all"."""
        busy = games[0]
        MetadataJob.objects.create(task_id="scan-job", game=busy, status=status)

        batch = _run_batch()

        assert busy.metadata_jobs.count() == 1
        queued = set(batch.jobs.values_list("game_id", flat=True))
        assert queued == {game.pk for game in games[1:]}

    @pytest.mark.parametrize("status", TERMINAL_STATUSES)
    def test_batch_includes_games_whose_jobs_finished(
        self, games, scraper_available, mock_task, status
    ):
        game = games[0]
        MetadataJob.objects.create(task_id="old-job", game=game, status=status)

        batch = _run_batch()

        assert batch.jobs.filter(game=game).exists()
        assert batch.jobs.count() == len(games)


class TestBatchCancellation:
    def test_producer_stops_queueing_after_cancel(
        self, games, scraper_available, mock_task
    ):
        """Cancelling while a large batch is still queueing stops the queueing."""
        batch = MetadataBatch.objects.create(status=MetadataBatch.STATUS_QUEUING)
        task_ids = count(2000)

        def cancel_after_first_job(**kwargs):
            MetadataBatch.objects.filter(pk=batch.pk).update(
                status=MetadataBatch.STATUS_CANCELLED
            )
            return next(task_ids)

        mock_task.configure.return_value.defer.side_effect = cancel_after_first_job
        with patch("library.tasks.BATCH_CANCEL_CHECK_INTERVAL", 2):
            queue_metadata_batch.func(batch.pk)

        batch.refresh_from_db()
        assert batch.status == MetadataBatch.STATUS_CANCELLED
        # Job 2 was created before the next check noticed the cancel.
        assert batch.jobs.count() == 2
        # Jobs created after the cancel must not run either.
        assert not batch.jobs.exclude(status=MetadataJob.STATUS_CANCELLED).exists()

    def test_queued_job_of_cancelled_batch_does_not_call_screenscraper(self, games):
        batch = MetadataBatch.objects.create(
            status=MetadataBatch.STATUS_CANCELLED, completed_at=timezone.now()
        )
        job = MetadataJob.objects.create(task_id="late-job", game=games[0], batch=batch)

        with (
            patch("library.metadata.matcher.fetch_metadata_for_game") as fetch,
            pytest.raises(JobAborted),
        ):
            run_metadata_job_for_game.func(_context(), job.pk)

        fetch.assert_not_called()
        job.refresh_from_db()
        assert job.status == MetadataJob.STATUS_CANCELLED
        batch.refresh_from_db()
        assert batch.status == MetadataBatch.STATUS_CANCELLED


class TestBatchCompletion:
    def _running_batch_with_job(self, game):
        batch = MetadataBatch.objects.create(
            status=MetadataBatch.STATUS_RUNNING, started_at=timezone.now()
        )
        job = MetadataJob.objects.create(task_id=None, game=game, batch=batch)
        return batch, job

    def test_game_deleted_while_job_starts_completes_batch(self, games):
        """The batch's last job finding its game gone must still finish it."""
        game = games[0]
        batch, job = self._running_batch_with_job(game)
        context = MagicMock()

        def delete_game():
            game.delete()
            return False

        context.should_abort.side_effect = delete_game

        with patch("library.metadata.matcher.fetch_metadata_for_game") as fetch:
            result = run_metadata_job_for_game.func(context, job.pk)

        assert result == {"status": "skipped", "reason": "game_deleted"}
        fetch.assert_not_called()
        batch.refresh_from_db()
        assert batch.status == MetadataBatch.STATUS_COMPLETED
        assert batch.completed_at is not None

    def test_job_deleted_with_its_game_completes_batch(self, games):
        """A rescan deleting the game cascades the job; its task still runs."""
        game = games[0]
        batch, job = self._running_batch_with_job(game)
        game.delete()

        result = run_metadata_job_for_game.func(_context(), job.pk)

        assert result == {"status": "skipped", "reason": "job_deleted"}
        batch.refresh_from_db()
        assert batch.status == MetadataBatch.STATUS_COMPLETED

    def test_vanished_job_leaves_batches_with_live_jobs_running(self, games):
        batch, _ = self._running_batch_with_job(games[1])
        gone_batch, gone_job = self._running_batch_with_job(games[0])
        games[0].delete()

        run_metadata_job_for_game.func(_context(), gone_job.pk)

        batch.refresh_from_db()
        gone_batch.refresh_from_db()
        assert batch.status == MetadataBatch.STATUS_RUNNING
        assert gone_batch.status == MetadataBatch.STATUS_COMPLETED

    def test_orphan_cleanup_completes_batches_without_live_jobs(self, games):
        """Orphan cleanup fails a dead worker's job; nobody else finishes the batch."""
        stranded, job = self._running_batch_with_job(games[0])
        MetadataJob.objects.filter(pk=job.pk).update(
            status=MetadataJob.STATUS_FAILED, completed_at=timezone.now()
        )
        live = MetadataBatch.objects.create(status=MetadataBatch.STATUS_RUNNING)
        MetadataJob.objects.create(task_id=None, game=games[1], batch=live)

        cleanup_orphaned_jobs.func(0)

        stranded.refresh_from_db()
        live.refresh_from_db()
        assert stranded.status == MetadataBatch.STATUS_COMPLETED
        assert live.status == MetadataBatch.STATUS_RUNNING


class TestFetchGameMetadataView:
    def _fetch(self, client, game, **headers):
        return client.post(
            reverse("library:fetch_game_metadata", args=[game.pk]), **headers
        )

    def test_double_click_creates_one_job(self, client, games, mock_task):
        game = games[0]

        self._fetch(client, game)
        self._fetch(client, game)

        assert game.metadata_jobs.count() == 1
        assert mock_task.configure.return_value.defer.call_count == 1

    @pytest.mark.parametrize("status", ACTIVE_STATUSES)
    def test_active_job_is_reused(self, client, games, mock_task, status):
        game = games[0]
        job = MetadataJob.objects.create(task_id="1", game=game, status=status)

        response = self._fetch(client, game, HTTP_HX_REQUEST="true")

        assert response.status_code == 200
        assert response.context["job"] == job
        assert list(game.metadata_jobs.all()) == [job]
        mock_task.configure.return_value.defer.assert_not_called()

    def test_waiting_job_moves_up_to_high_priority(self, client, games):
        """The user is on the game page; a scan's bulk job must not stay last."""
        game = games[0]
        job = MetadataJob.objects.create(task_id=None, game=game)
        task_id = enqueue_job(
            job,
            run_metadata_job_for_game.configure(priority=PRIORITY_BULK),
            metadata_job_id=job.pk,
        )

        self._fetch(client, game)

        assert list(game.metadata_jobs.all()) == [job]
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT priority FROM procrastinate_jobs WHERE id = %s", [task_id]
            )
            assert cursor.fetchone()[0] == PRIORITY_HIGH

    def test_refresh_allowed_once_previous_job_finished(self, client, games, mock_task):
        """A deliberate refresh of a game that already has metadata still works."""
        game = games[0]
        game.screenscraper_id = 42
        game.metadata_updated_at = timezone.now()
        game.save()
        MetadataJob.objects.create(
            task_id="done", game=game, status=MetadataJob.STATUS_COMPLETED
        )

        response = self._fetch(client, game)

        assert response.status_code == 302
        assert game.metadata_jobs.filter(status=MetadataJob.STATUS_PENDING).count() == 1
        mock_task.configure.assert_called_once_with(priority=PRIORITY_HIGH)
