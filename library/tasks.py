"""Background tasks using Procrastinate task queue."""

import logging
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from django.db import DatabaseError, IntegrityError, connection, models, transaction
from django.db.models import Count, Exists, OuterRef, Q, Subquery
from django.utils import timezone
from procrastinate import RetryStrategy, job_context
from procrastinate.job_context import AbortReason
from procrastinate.contrib.django import app
from procrastinate.exceptions import AlreadyEnqueued, JobAborted

if TYPE_CHECKING:
    from .archive import ArchiveInfo
    from .lookup import LookupResult
    from .scanner import ArchiveMember

from .metadata.screenscraper import ScreenScraperRateLimited
from .models import (
    DownloadJob,
    Game,
    GameImage,
    ImageMigrationJob,
    MetadataBatch,
    MetadataJob,
    ROM,
    ROMSet,
    ScanJob,
    ScanPath,
    System,
    SystemMetadataJob,
    UploadJob,
)
from .multidownload import (
    BUNDLE_LIFETIME,
    create_multi_game_bundle,
    get_bundle_path,
    sweep_download_bundles,
)
from .queues import (
    enqueue_job,
    QUEUE_BACKGROUND,
    QUEUE_IDENTIFICATION,
    QUEUE_METADATA,
    QUEUE_USER_ACTIONS,
)
from .scanner import scan_directory

logger = logging.getLogger(__name__)

# Retry strategy for API calls (metadata fetching). A job runs at most four
# times: Procrastinate's attempt counter (0 on the first run) must stay below
# max_attempts for a retry. Waits are wait + exponential_wait ** (attempts + 1):
# 7 s, 9 s, 13 s.
api_retry = RetryStrategy(
    max_attempts=3,
    wait=5,
    exponential_wait=2,
)

# Job models whose task can be retried or rescheduled after a ScreenScraper pause
RetryableJob = MetadataJob | SystemMetadataJob


def _user_cancelled(context: job_context.JobContext) -> bool:
    """Whether the user asked to abort this job (a worker shutdown is no cancel)."""
    return context.should_abort() and context.abort_reason() is not AbortReason.SHUTDOWN


def _will_retry(context: job_context.JobContext, error: BaseException) -> bool:
    """Whether Procrastinate runs this job again after ``error`` ends the run.

    Mirrors procrastinate's worker: an aborted job is retried only when the
    worker shuts down, and a job whose abort the user requested is failed
    instead of retried (procrastinate_retry_job). Otherwise the retry
    strategy decides from the job's attempt counter.
    """
    if _user_cancelled(context):
        return False
    if isinstance(error, JobAborted) and not context.should_abort():
        return False
    return api_retry.get_retry_exception(error, context.job) is not None


def _finish_job(job: models.Model, status: str, **fields) -> None:
    """Store a job's final status and results; a user's cancel keeps its status.

    Conditional updates also never resurrect a job deleted meanwhile (a
    metadata job goes with its game).
    """
    records = type(job).objects.filter(pk=job.pk)
    if fields:
        records.update(**fields)
    records.exclude(status=getattr(job, "STATUS_CANCELLED")).update(
        status=status, completed_at=timezone.now()
    )


def _cancel_job(job: models.Model) -> None:
    """Mark a job cancelled."""
    type(job).objects.filter(pk=job.pk).update(
        status=getattr(job, "STATUS_CANCELLED"), completed_at=timezone.now()
    )


def _locked_job_cancelled(
    context: job_context.JobContext, job: RetryableJob
) -> bool | None:
    """Lock a job (and its batch first) and tell whether it was cancelled.

    Must run in a transaction. A cancel view changing the batch or the job
    waits for the caller's commit, so it sees the status set meanwhile.

    Returns:
        None when the job no longer exists (deleted with its game), else
        whether the user cancelled the job, or the batch it belongs to.
    """
    batch_id = getattr(job, "batch_id", None)
    batch = (
        MetadataBatch.objects.select_for_update().filter(pk=batch_id).first()
        if batch_id
        else None
    )
    current = type(job).objects.select_for_update().filter(pk=job.pk).first()
    if current is None:
        return None
    return (
        _user_cancelled(context)
        or current.status == job.STATUS_CANCELLED
        or (batch is not None and batch.status == MetadataBatch.STATUS_CANCELLED)
    )


def _requeue_job(
    context: job_context.JobContext,
    job: RetryableJob,
    error: str = "",
    reschedule: Callable[[], object] | None = None,
) -> str:
    """Return a running job to PENDING for a later run, unless it was cancelled.

    Args:
        context: Worker context of the run
        job: The job
        error: Why the run ended, shown until the next run starts
        reschedule: Publishes the later run in the same transaction; None
            when Procrastinate itself retries the job

    Returns:
        The status stored: PENDING or CANCELLED, or "" when the job is gone.
    """
    with transaction.atomic():
        cancelled = _locked_job_cancelled(context, job)
        if cancelled is None:
            return ""
        if cancelled:
            _cancel_job(job)
            return job.STATUS_CANCELLED
        type(job).objects.filter(pk=job.pk).update(
            status=job.STATUS_PENDING, started_at=None, error=error
        )
        if reschedule is not None:
            reschedule()
    return job.STATUS_PENDING


def _record_ended_run(
    context: job_context.JobContext,
    job: RetryableJob,
    error: BaseException,
    cancelled: bool = False,
) -> str:
    """Record a run that ``error`` ended (JobAborted for a cancel or shutdown).

    Returns:
        The status stored: PENDING when Procrastinate retries the job,
        CANCELLED for a cancel, otherwise FAILED; "" when the job is gone.
    """
    if _will_retry(context, error):
        return _requeue_job(context, job, error=str(error))
    if not type(job).objects.filter(pk=job.pk).exists():
        return ""
    if cancelled or _user_cancelled(context):
        _cancel_job(job)
        return job.STATUS_CANCELLED
    # A JobAborted nobody asked for: the worker stopped for good
    message = "Worker stopped" if isinstance(error, JobAborted) else str(error)
    _finish_job(job, job.STATUS_FAILED, error=message)
    return job.STATUS_FAILED


def _reschedule_after_pause(
    context: job_context.JobContext,
    job: RetryableJob,
    pause: ScreenScraperRateLimited,
    task,
    **task_kwargs,
) -> dict:
    """Run a job again once a ScreenScraper pause ends, unless it was cancelled.

    Raises:
        JobAborted: The user cancelled the job; it is now CANCELLED.
    """
    delay = max(60, int((pause.retry_after - timezone.now()).total_seconds()))
    status = _requeue_job(
        context,
        job,
        reschedule=lambda: enqueue_job(
            job, task.configure(schedule_in={"seconds": delay}), **task_kwargs
        ),
    )
    if status == job.STATUS_CANCELLED:
        raise JobAborted()
    if not status:
        return {"status": "skipped", "reason": "job_deleted"}
    logger.info(
        f"Rescheduled {type(job).__name__} {job.pk} for {pause.retry_after} "
        f"(in {delay}s) due to rate limiting"
    )
    return {"status": "rescheduled", "retry_after": pause.retry_after.isoformat()}


def metadata_skip_reason(game: Game) -> str | None:
    """Return why a game should not get an automatic metadata fetch, or None.

    A game is skipped when ScreenScraper credentials are missing, it already
    has metadata, a previous match failed (the user can force a retry), its
    system has no ScreenScraper ID, or a metadata job is already pending.
    """
    from .metadata.screenscraper import screenscraper_available

    if not screenscraper_available():
        return "no ScreenScraper credentials"
    if game.metadata_updated_at:
        return "already has metadata"
    if game.metadata_match_failed:
        return "previously failed"
    if not game.system.screenscraper_id:
        return "system has no SS ID"
    if MetadataJob.objects.filter(
        game=game, status__in=MetadataJob.ACTIVE_STATUSES
    ).exists():
        return "job already pending"
    return None


def queue_game_metadata(game: Game) -> bool:
    """Queue metadata fetch for a single game immediately.

    Called after scans/uploads (directly or once Hasheous identification
    finished) for new games and games that gained a ROM without metadata.

    Returns:
        True if a job was queued, False if skipped (see metadata_skip_reason).
    """
    from .queues import PRIORITY_BULK

    reason = metadata_skip_reason(game)
    if reason:
        logger.debug(f"Skip metadata queue for {game}: {reason}")
        return False

    # A standalone job (no batch), published with its task or not at all.
    # PRIORITY_BULK lets scans take precedence over auto-queued metadata.
    with transaction.atomic():
        job = MetadataJob.objects.create(task_id=None, batch=None, game=game)
        enqueue_job(
            job,
            run_metadata_job_for_game.configure(priority=PRIORITY_BULK),
            metadata_job_id=job.pk,
        )

    logger.info(f"Auto-queued metadata fetch for {game} (job {job.pk})")
    return True


@app.task(queue=QUEUE_BACKGROUND, pass_context=True)
def run_scan(context: job_context.JobContext, scan_job_id: int) -> dict:
    """Background task to scan a ROM directory.

    A scan the user cancelled keeps that status, even when it finishes before
    noticing the cancel.
    """
    scan_job = ScanJob.objects.get(pk=scan_job_id)
    if (
        context.should_abort()
        or scan_job.status == ScanJob.STATUS_CANCELLED
        or not ScanJob.objects.filter(pk=scan_job_id)
        .exclude(status=ScanJob.STATUS_CANCELLED)
        .update(status=ScanJob.STATUS_RUNNING, scan_started_at=timezone.now())
    ):
        _finish_job(scan_job, ScanJob.STATUS_CANCELLED)
        raise JobAborted()

    # Create a callback function that updates ScanJob in the database
    # and checks for abort requests
    def update_progress(data: dict) -> None:
        # Check for cancellation
        if context.should_abort():
            raise JobAborted()

        ScanJob.objects.filter(pk=scan_job_id).update(
            files_processed=data["files_processed"],
            roms_found=data["roms_found"],
            images_found=data["images_found"],
            current_directory=data.get("current_directory", "")[:500],  # Truncate
        )

    try:
        result = scan_directory(
            scan_job.path,
            progress_callback=update_progress,
            use_hasheous=scan_job.use_hasheous,
            fetch_metadata=scan_job.fetch_metadata,
        )

        _finish_job(
            scan_job,
            ScanJob.STATUS_COMPLETED,
            added=result.get("added", 0),
            skipped=result.get("skipped", 0),
            deleted_roms=result.get("deleted_roms", 0),
            images_added=result.get("images_added", 0),
            images_skipped=result.get("images_skipped", 0),
            metadata_queued=result.get("metadata_queued", 0),
            errors=result.get("errors", []),
        )

        # Save/update the scanned path for future rescans
        scan_path, _ = ScanPath.objects.get_or_create(path=scan_job.path)
        scan_path.last_scanned = timezone.now()
        scan_path.use_hasheous = scan_job.use_hasheous
        scan_path.fetch_metadata = scan_job.fetch_metadata
        scan_path.save(update_fields=["last_scanned", "use_hasheous", "fetch_metadata"])

        # Auto-fetch system icons if any are missing
        queue_system_icon_fetch()

        return result
    except JobAborted:
        _finish_job(scan_job, ScanJob.STATUS_CANCELLED)
        raise
    except Exception as e:
        _finish_job(scan_job, ScanJob.STATUS_FAILED, errors=[str(e)])
        raise


@app.task(queue=QUEUE_USER_ACTIONS)
def create_download_bundle(download_job_id: int) -> dict:
    """Background task to create a multi-game or single-ROMSet download bundle."""
    job = DownloadJob.objects.get(pk=download_job_id)
    job.status = DownloadJob.STATUS_RUNNING
    job.save(update_fields=["status"])

    def update_progress(progress) -> None:
        DownloadJob.objects.filter(pk=download_job_id).update(
            games_processed=progress.games_processed,
            current_game=progress.current_game[:255],
            bytes_written=progress.bytes_written,
        )

    try:
        rom_set: ROMSet | None = None
        if job.rom_set_id:
            rom_set = (
                ROMSet.objects.select_related("game", "game__system")
                .filter(pk=job.rom_set_id)
                .first()
            )
            if rom_set is None:
                raise ValueError("Selected ROMSet no longer exists")
            games = [rom_set.game]
        else:
            # Get games from stored IDs
            games = list(
                Game.objects.filter(pk__in=job.game_ids).select_related(
                    "system", "default_rom_set"
                )
            )
        job.games_total = len(games)
        job.save(update_fields=["games_total"])

        # Generate bundle name
        bundle_name = job.system_slug

        # Add device suffix if present
        if job.device_id:
            from devices.models import Device

            device = Device.objects.filter(pk=job.device_id).first()
            if device:
                # Use device slug (already globally unique)
                bundle_name = f"{job.system_slug}_{device.slug}"

        # Add timestamp to filename
        timestamp = datetime.now().strftime("%Y-%m-%d-%H-%M")
        filename = f"{bundle_name}_{timestamp}.zip"

        # Create the bundle
        zip_path = get_bundle_path(job.pk)
        progress = create_multi_game_bundle(
            games=games,
            zip_path=zip_path,
            progress_callback=update_progress,
            device_id=job.device_id,
            rom_set=rom_set,
        )

        # Refresh job from database to get updated progress values
        job.refresh_from_db()

        # Update job with results
        job.status = DownloadJob.STATUS_COMPLETED
        job.file_path = str(zip_path)
        job.file_name = filename
        job.file_size = zip_path.stat().st_size
        job.games_included = progress.games_included
        job.games_failed = progress.games_failed
        job.errors = list(progress.missing_files)
        job.completed_at = timezone.now()
        job.expires_at = job.completed_at + BUNDLE_LIFETIME
        job.save(
            update_fields=[
                "status",
                "file_path",
                "file_name",
                "file_size",
                "games_included",
                "games_failed",
                "errors",
                "completed_at",
                "expires_at",
            ]
        )

        return {
            "games_included": job.games_included,
            "file_size": job.file_size,
        }

    except Exception as e:
        job.status = DownloadJob.STATUS_FAILED
        job.errors = [str(e)]
        job.completed_at = timezone.now()
        job.save(update_fields=["status", "errors", "completed_at"])
        raise


@app.task(queue=QUEUE_USER_ACTIONS, pass_context=True)
def run_send_upload(context: job_context.JobContext, send_job_id: int) -> dict:
    """Background task to upload games or specific ROMs to device via FTP/SFTP.

    Progress (bytes, ROM/image counters and the number of files the send
    really has, which a disc archive's parts raise above the view's estimate)
    is stored as it happens; the final and failure updates only add to it, so
    a cancelled or failed send still shows how far it got. Archived files are
    extracted into the job's own folder (`get_send_temp_dir`).
    """
    from devices.models import Device

    from .models import ROM, SendJob
    from .send import SendProgress, send_games_to_device

    job = SendJob.objects.get(pk=send_job_id)
    jobs = SendJob.objects.filter(pk=send_job_id)
    jobs.update(status=SendJob.STATUS_TESTING, started_at=timezone.now())

    def update_progress(progress: SendProgress) -> None:
        """Update job progress in database and check for abortion."""
        if context.should_abort():
            raise JobAborted()

        jobs.update(
            files_uploaded=progress.files_uploaded,
            files_skipped=progress.files_skipped,
            files_failed=progress.files_failed,
            images_uploaded=progress.images_uploaded,
            images_skipped=progress.images_skipped,
            images_failed=progress.images_failed,
            current_file=progress.current_file[:255],
            bytes_uploaded=progress.bytes_uploaded,
            bytes_total=progress.bytes_total,
            # A ROM standing for a disc archive sends each of its files
            files_total=progress.files_total,
        )

    try:
        device = Device.objects.get(pk=job.device_id)

        # Check if we're sending specific ROMs or all ROMs from games
        if job.rom_ids:
            roms = list(
                ROM.objects.filter(pk__in=job.rom_ids).select_related(
                    "rom_set__game", "rom_set__game__system"
                )
            )
            games = []
        else:
            games = list(
                Game.objects.filter(pk__in=job.game_ids).select_related("system")
            )
            roms = None

        jobs.update(status=SendJob.STATUS_RUNNING)

        uploaded, skipped, failed, image_results = send_games_to_device(
            games=games,
            device=device,
            progress_callback=update_progress,
            roms=roms,
            job_id=send_job_id,
        )
        uploaded_images = [r for r in image_results if r.success and not r.skipped]
        skipped_images = [r for r in image_results if r.skipped]
        failed_images = [r for r in image_results if not r.success and not r.skipped]

        jobs.update(
            status=SendJob.STATUS_COMPLETED,
            uploaded_files=[
                {
                    "game_id": r.game_id,
                    "filename": r.filename,
                    "remote_path": r.remote_path,
                    "bytes": r.bytes,
                }
                for r in uploaded
            ],
            skipped_files=[
                {
                    "game_id": r.game_id,
                    "filename": r.filename,
                    "remote_path": r.remote_path,
                    "reason": "same size",
                }
                for r in skipped
            ],
            failed_files=[
                {
                    "game_id": r.game_id,
                    "filename": r.filename,
                    "remote_path": r.remote_path,
                    "error": r.error,
                }
                for r in failed
            ],
            uploaded_images=[
                {
                    "game_id": r.game_id,
                    "rom_filename": r.rom_filename,
                    "remote_path": r.remote_path,
                    "bytes": r.bytes,
                }
                for r in uploaded_images
            ],
            skipped_images=[
                {
                    "game_id": r.game_id,
                    "rom_filename": r.rom_filename,
                    "remote_path": r.remote_path,
                }
                for r in skipped_images
            ],
            failed_images=[
                {
                    "game_id": r.game_id,
                    "rom_filename": r.rom_filename,
                    "remote_path": r.remote_path,
                    "error": r.error,
                }
                for r in failed_images
            ],
            files_uploaded=len(uploaded),
            files_skipped=len(skipped),
            files_failed=len(failed),
            images_uploaded=len(uploaded_images),
            images_skipped=len(skipped_images),
            images_failed=len(failed_images),
            current_file="",
            completed_at=timezone.now(),
        )

        return {
            "uploaded": len(uploaded),
            "skipped": len(skipped),
            "failed": len(failed),
        }

    except JobAborted:
        jobs.update(
            status=SendJob.STATUS_FAILED,
            error="Cancelled",
            completed_at=timezone.now(),
        )
        raise
    except Exception as e:
        jobs.update(
            status=SendJob.STATUS_FAILED, error=str(e), completed_at=timezone.now()
        )
        raise


# Games queued by queue_metadata_batch between checks for a cancelled batch
BATCH_CANCEL_CHECK_INTERVAL = 50


@app.task(queue=QUEUE_USER_ACTIONS)
def queue_metadata_batch(batch_id: int, force_failed: bool = False) -> dict:
    """Queue metadata jobs for all games in a batch.

    This task runs quickly and creates individual MetadataJob records
    for each game needing metadata, then defers the actual fetch tasks.
    Games that already have a pending or running job (e.g. queued by a scan)
    are skipped. Queueing stops once the user cancels the batch.

    Args:
        batch_id: ID of the MetadataBatch record
        force_failed: If True, also retry games that previously failed to match
    """
    from .metadata.screenscraper import screenscraper_available
    from .queues import PRIORITY_BULK

    batch = MetadataBatch.objects.get(pk=batch_id)
    if batch.status == MetadataBatch.STATUS_CANCELLED:
        return {"jobs_queued": 0, "skipped": "cancelled"}
    batches = MetadataBatch.objects.filter(pk=batch_id).exclude(
        status=MetadataBatch.STATUS_CANCELLED
    )

    # Skip if ScreenScraper credentials are not configured
    if not screenscraper_available():
        batches.update(
            status=MetadataBatch.STATUS_COMPLETED, completed_at=timezone.now()
        )
        return {"jobs_queued": 0, "skipped": "no credentials"}

    # Games without metadata whose system ScreenScraper knows
    games = (
        Game.objects.filter(metadata_updated_at__isnull=True)
        .exclude(system__screenscraper_ids=[])
        .exclude(metadata_jobs__status__in=MetadataJob.ACTIVE_STATUSES)
    )
    if batch.system_slug:
        games = games.filter(system__slug=batch.system_slug)

    # By default, skip games that already tried and failed to match
    # Unless force_failed is True, in which case retry everything
    if not force_failed:
        games = games.filter(metadata_match_failed=False)

    job_count = 0
    try:
        for game in games:
            if job_count % BATCH_CANCEL_CHECK_INTERVAL == 0 and _batch_cancelled(
                batch_id
            ):
                break
            # Bulk priority: scans take precedence over batch metadata. The job
            # and its task are published together or not at all.
            with transaction.atomic():
                job = MetadataJob.objects.create(task_id=None, batch=batch, game=game)
                enqueue_job(
                    job,
                    run_metadata_job_for_game.configure(priority=PRIORITY_BULK),
                    metadata_job_id=job.pk,
                )
            job_count += 1
    except Exception as e:
        logger.exception(f"Queueing metadata batch {batch_id} failed")
        batches.update(
            status=MetadataBatch.STATUS_FAILED,
            error=str(e),
            completed_at=timezone.now(),
        )
        raise

    # Workers can already have started or finished while we enqueue. Keep
    # their timestamps and a user's cancellation, then check current jobs.
    with transaction.atomic():
        batch = MetadataBatch.objects.select_for_update().get(pk=batch_id)
        if batch.status == MetadataBatch.STATUS_CANCELLED:
            # Jobs created after the cancel (before the next check) must not run.
            batch.jobs.filter(status=MetadataJob.STATUS_PENDING).update(
                status=MetadataJob.STATUS_CANCELLED, completed_at=timezone.now()
            )
        else:
            batch.status = (
                MetadataBatch.STATUS_RUNNING
                if batch.started_at
                else MetadataBatch.STATUS_PENDING
            )
            batch.save(update_fields=["status"])
    _check_batch_completion(batch)

    return {"jobs_queued": job_count}


@app.task(queue=QUEUE_METADATA, retry=api_retry, pass_context=True)
def run_metadata_job_for_game(
    context: job_context.JobContext, metadata_job_id: int
) -> dict:
    """Background task to fetch metadata for a single game.

    Status changes never overwrite a user's cancel, and never resurrect a job
    deleted with its game. A merge during the fetch moves the job to the
    surviving game, which then receives the metadata. A failed run that
    Procrastinate retries leaves the job PENDING; only a final outcome
    completes its batch and may trigger collection covers.
    """
    from .metadata.matcher import download_images_for_game, fetch_metadata_for_game

    job = MetadataJob.objects.select_related("batch").filter(pk=metadata_job_id).first()
    if job is None:
        # Job was deleted with its game or batch. A rescan deleting the game
        # may have removed the last job a batch was waiting for.
        logger.info(f"MetadataJob {metadata_job_id} no longer exists, skipping")
        complete_finished_batches()
        return {"status": "skipped", "reason": "job_deleted"}

    # Check if already cancelled (the job or its whole batch) before starting
    cancelled = job.status == MetadataJob.STATUS_CANCELLED or (
        job.batch is not None and job.batch.status == MetadataBatch.STATUS_CANCELLED
    )
    if cancelled or context.should_abort():
        status = _record_ended_run(context, job, JobAborted(), cancelled=cancelled)
        _after_metadata_run(job, status)
        raise JobAborted()

    # Mark as running, unless cancelled meanwhile
    if not (
        MetadataJob.objects.filter(pk=job.pk)
        .exclude(status=MetadataJob.STATUS_CANCELLED)
        .update(status=MetadataJob.STATUS_RUNNING, started_at=timezone.now(), error="")
    ):
        _check_batch_completion(job.batch)
        if MetadataJob.objects.filter(pk=job.pk).exists():
            raise JobAborted()
        return {"status": "skipped", "reason": "game_deleted"}

    # Update batch started_at if this is the first job
    if job.batch_id:
        MetadataBatch.objects.filter(pk=job.batch_id, started_at__isnull=True).update(
            started_at=timezone.now()
        )
        # QUEUING must survive until the producer has created every job.
        MetadataBatch.objects.filter(
            pk=job.batch_id, status=MetadataBatch.STATUS_PENDING
        ).update(status=MetadataBatch.STATUS_RUNNING)

    game = _metadata_job_game(job.pk)
    try:
        if game is not None:
            metadata = fetch_metadata_for_game(game)
            game, matched = _apply_metadata(job.pk, game, metadata)
        if game is None:
            # The game was deleted (user removed it, scan cleanup), its job too
            logger.info(f"Game of MetadataJob {metadata_job_id} is gone, skipping")
            _check_batch_completion(job.batch)
            return {"status": "skipped", "reason": "game_deleted"}

        images = 0
        if matched:
            Game.objects.filter(pk=game.pk, metadata_match_failed=True).update(
                metadata_match_failed=False
            )
            media_list = (metadata or {}).get("media") or []
            if media_list:
                images = download_images_for_game(game, media_list)
    except ScreenScraperRateLimited as e:
        try:
            return _reschedule_after_pause(
                context,
                job,
                e,
                run_metadata_job_for_game,
                metadata_job_id=metadata_job_id,
            )
        except JobAborted:
            _after_metadata_run(job, MetadataJob.STATUS_CANCELLED)
            raise
    except Exception as e:
        _after_metadata_run(job, _record_ended_run(context, job, e))
        raise

    _finish_job(
        job,
        MetadataJob.STATUS_COMPLETED,
        matched=matched,
        images_downloaded=images,
        error="",
    )
    _after_metadata_run(job, MetadataJob.STATUS_COMPLETED)
    return {"matched": matched, "images": images}


def _metadata_job_game(job_id: int) -> Game | None:
    """Return a metadata job's game; merges move jobs to the surviving game."""
    return (
        Game.objects.select_related("system").filter(metadata_jobs__pk=job_id).first()
    )


def _apply_metadata(
    job_id: int, game: Game, metadata: dict | None
) -> tuple[Game | None, bool]:
    """Apply fetched metadata to the job's game, following merges meanwhile.

    Hasheous naming can merge the game into another while ScreenScraper
    answers; the merge moves the job, and the metadata belongs to the game
    the job is on now.

    Args:
        job_id: The metadata job
        game: The game the metadata was fetched for
        metadata: Fetched metadata, or None when nothing matched

    Returns:
        The job's game now (None when it was deleted) and whether the
        metadata was applied to it.
    """
    from .metadata.matcher import apply_metadata_to_game

    current = _metadata_job_game(job_id)
    if not metadata:
        if current is not None and current.pk == game.pk:
            # Tried and failed; a merge survivor may still match on its own
            Game.objects.filter(pk=game.pk).update(metadata_match_failed=True)
        return current, False

    while current is not None:
        applied = apply_metadata_to_game(current, metadata)
        moved_to = _metadata_job_game(job_id)
        if applied or moved_to is None or moved_to.pk == current.pk:
            return moved_to, applied
        current = moved_to
    return None, False


def _after_metadata_run(job: MetadataJob, status: str) -> None:
    """Finish the batch and trigger collection covers after a final status.

    A PENDING job runs again later, so it changes neither.
    """
    if status == MetadataJob.STATUS_PENDING:
        return
    _check_batch_completion(job.batch)
    game = _metadata_job_game(job.pk) if status else None
    if game is not None:
        _trigger_cover_for_collections_if_done(game)


def _check_batch_completion(batch):
    """Check if all jobs in batch are done and update batch status."""
    if not batch:
        return

    with transaction.atomic():
        batch = MetadataBatch.objects.select_for_update().filter(pk=batch.pk).first()
        if not batch or batch.status not in {
            MetadataBatch.STATUS_PENDING,
            MetadataBatch.STATUS_RUNNING,
        }:
            return
        if not batch.jobs.filter(status__in=MetadataJob.ACTIVE_STATUSES).exists():
            batch.status = MetadataBatch.STATUS_COMPLETED
            batch.completed_at = timezone.now()
            batch.save(update_fields=["status", "completed_at"])


def complete_finished_batches() -> None:
    """Complete every pending or running batch that has no active job left.

    Jobs can end without running to their completion check: deleted with
    their game, or failed by orphan cleanup after their worker died.
    """
    for batch in MetadataBatch.objects.filter(
        status__in=[MetadataBatch.STATUS_PENDING, MetadataBatch.STATUS_RUNNING]
    ):
        _check_batch_completion(batch)


def _batch_cancelled(batch_id: int) -> bool:
    """Return whether the user cancelled the batch."""
    return MetadataBatch.objects.filter(
        pk=batch_id, status=MetadataBatch.STATUS_CANCELLED
    ).exists()


def _trigger_cover_for_collections_if_done(game: Game) -> None:
    """Queue cover generation for collections containing this game, once all
    their pending metadata jobs have finished.

    Called after each metadata job reaches a terminal state. When the last
    pending job for any collection completes, this triggers cover generation
    so the collage can use images from all matched games. Collections that
    already have a cover are not looked at.
    """
    try:
        from romcollections.models import Collection
        from romcollections.tasks import maybe_generate_cover

        # Collections without a cover holding this game (by name+system match)
        collections = Collection.objects.filter(
            has_cover=False,
            entries__game_name__iexact=game.name,
            entries__system_slug=game.system.slug,
        ).distinct()
        active_job = MetadataJob.objects.filter(
            status__in=MetadataJob.ACTIVE_STATUSES,
            game__name__iexact=OuterRef("game_name"),
            game__system__slug=OuterRef("system_slug"),
        )
        for collection in collections:
            if not collection.entries.filter(Exists(active_job)).exists():
                maybe_generate_cover(collection)
    except Exception:
        logger.exception(f"Error checking cover generation for game {game}")


# ROMs tried per game: ROMs of one game are all known to Hasheous or none
# are, so a few cover multi-disc games without hammering the API.
MAX_HASHEOUS_ROMS = 5

# Hasheous-only retries after an outage, backing off from the outage
# cooldown (10 min, 20, 40, 80, 160: about 5 hours in all).
MAX_HASHEOUS_RETRIES = 5


def apply_hash_name(
    game: Game, result: "LookupResult", only_from: str | None = None
) -> Game | None:
    """Rename a game to its hash-database name.

    If another game of the same system already has that name, the two are
    the same game: this one is merged into it.

    Args:
        game: Game identified by hash
        result: Lookup result carrying the canonical name and its source
        only_from: Rename only if the game's name still has this source.
            Checked under a row lock, since the metadata job may have
            renamed the game while the lookup ran.

    Returns:
        The game now holding the ROMs (the merge target when merged), or
        None when the name source changed meanwhile and nothing was done.
    """
    from .merge import merge_games

    known_sources = Game.HASH_SOURCES | {Game.SOURCE_SCREENSCRAPER}
    source = result.source if result.source in known_sources else Game.SOURCE_HASHEOUS
    # A name taken during the rename (unique per system) is retried as a merge
    for _ in range(3):
        existing = _game_named(result.name, game)
        with transaction.atomic():
            # Lock both rows in ascending PK order, like merge_games, so two
            # identifications of the same pair cannot deadlock.
            pks = sorted({game.pk, existing.pk} if existing else {game.pk})
            locked = {
                row.pk: row
                for row in Game.objects.select_for_update()
                .filter(pk__in=pks)
                .order_by("pk")
            }
            current = locked.get(game.pk)
            if current is None or (only_from and current.name_source != only_from):
                return None
            if existing is not None:
                target = locked.get(existing.pk)
                if target is None or target.name.lower() != result.name.lower():
                    continue  # renamed or merged away meanwhile: look again
                merge_games(target, current)
                logger.info(
                    f"Merged '{current.name}' into '{target.name}' (hash match)"
                )
                return Game.objects.get(pk=target.pk)

            old_name = current.name
            current.name = result.name
            current.name_source = source
            fields = ["name", "name_source"]
            if result.screenscraper_id and not current.screenscraper_id:
                current.screenscraper_id = result.screenscraper_id
                fields.append("screenscraper_id")
            try:
                with transaction.atomic():
                    current.save(update_fields=fields)
            except IntegrityError:
                continue
        if old_name != current.name:
            logger.info(f"Renamed '{old_name}' -> '{current.name}' (source: {source})")
        else:
            logger.info(f"Confirmed name '{current.name}' (source: {source})")
        return current
    raise DatabaseError(f"Could not give '{game.name}' the name '{result.name}'")


def _game_named(name: str, game: Game) -> Game | None:
    """Return another game of ``game``'s system named ``name`` (any case)."""
    return (
        Game.objects.filter(name__iexact=name, system_id=game.system_id)
        .exclude(pk=game.pk)
        .order_by("pk")
        .first()
    )


@app.task(queue=QUEUE_USER_ACTIONS)
def run_hash_lookup(game_id: int) -> dict:
    """Background task to identify a game via hash lookup (game page action).

    Tries Hasheous, then ScreenScraper. Only processes games not already
    named from a hash database.
    """
    from .lookup import lookup_rom

    game = Game.objects.select_related("system").filter(pk=game_id).first()
    if not game:
        return {"matched": False, "error": "Game not found"}

    if game.name_source in Game.HASH_SOURCES:
        return {"matched": False, "skipped": "Already hash-based"}

    roms = ROM.objects.filter(rom_set__game=game).select_related("rom_set").all()

    for rom in roms:
        if not rom.crc32 and not rom.sha1:
            continue

        try:
            # Exact hash/filename matches only: a fuzzy name match must not
            # rename the game.
            result = lookup_rom(
                system=game.system,
                crc32=rom.crc32,
                sha1=rom.sha1,
                file_path=rom.file_path,
                use_hasheous=True,
                allow_name_search=False,
            )
        except ScreenScraperRateLimited as e:
            return {
                "matched": False,
                "error": f"ScreenScraper is paused until {e.retry_after:%Y-%m-%d %H:%M}",
            }

        if result:
            old_name = game.name
            game = apply_hash_name(game, result)
            if game is None:
                return {"matched": False, "error": "Game no longer exists"}
            return {
                "matched": True,
                "source": game.name_source,
                "new_name": game.name,
                "old_name": old_name,
            }

    return {"matched": False, "error": "No hash match found"}


def queue_game_followup(
    game: Game, use_hasheous: bool, fetch_metadata: bool
) -> tuple[bool, bool]:
    """Queue what a newly scanned/uploaded game needs next.

    The Hasheous naming job (free, no account needed) and the ScreenScraper
    metadata fetch run side by side on separate workers; neither waits for
    the other. Their order does not matter: an exact ScreenScraper match
    names the game either way, and Hasheous only names games whose name
    still comes from the filename. Arcade systems skip Hasheous (they are
    identified by MAME short name instead), as do systems that never hash
    their ROMs (Hasheous looks games up by hash only).

    Args:
        game: Game that was created or gained a ROMSet
        use_hasheous: Whether Hasheous naming is enabled for this scan
        fetch_metadata: Whether ScreenScraper metadata should be fetched

    Returns:
        Tuple of (identification_queued, metadata_queued).
    """
    from .queues import PRIORITY_NORMAL

    identification = (
        use_hasheous
        and game.name_source == Game.SOURCE_FILENAME
        and not game.system.archive_as_rom
        and not game.system.skip_checksum
    )
    if identification:
        identify_game.configure(priority=PRIORITY_NORMAL).defer(game_id=game.pk)
    metadata = fetch_metadata and queue_game_metadata(game)
    return identification, metadata


@app.task(queue=QUEUE_IDENTIFICATION, pass_context=True)
def identify_game(
    context: job_context.JobContext, game_id: int, attempt: int = 0
) -> dict:
    """Name a scanned game from Hasheous (No-Intro/Redump/TOSEC).

    Runs alongside the ScreenScraper metadata fetch, never blocking it.
    When Hasheous is down, a retry is scheduled after the outage cooldown
    (with backoff), so a short outage does not cost the names of every game
    queued meanwhile.

    Args:
        game_id: Game to identify
        attempt: Number of earlier tries cut short by a Hasheous outage

    Returns:
        Dict with the identification outcome
    """
    from .lookup.hasheous import (
        OUTAGE_COOLDOWN,
        HasheousLookupService,
        hasheous_available,
    )
    from .queues import PRIORITY_LOW

    game = Game.objects.select_related("system").filter(pk=game_id).first()
    if game is None:
        return {"status": "skipped", "reason": "game_deleted"}

    old_name = game.name
    status = "skipped"
    if game.name_source == Game.SOURCE_FILENAME:
        status = "no_match"
        roms = (
            ROM.objects.filter(rom_set__game=game)
            .exclude(crc32="", sha1="")
            .order_by("pk")[:MAX_HASHEOUS_ROMS]
        )
        service = HasheousLookupService()
        try:
            for rom in roms:
                if context.should_abort():
                    raise JobAborted()
                result = service.lookup(
                    system=game.system, crc32=rom.crc32, sha1=rom.sha1
                )
                if result:
                    renamed = apply_hash_name(
                        game, result, only_from=Game.SOURCE_FILENAME
                    )
                    if renamed is None:
                        status = "skipped"  # named by ScreenScraper meanwhile
                    else:
                        game = renamed
                        status = "identified"
                    break
                if not hasheous_available():
                    status = "hasheous_unavailable"
                    break
        except JobAborted:
            raise
        except Exception:
            logger.exception(f"Hasheous identification failed for '{game.name}'")
            status = "error"

    if status == "hasheous_unavailable" and attempt < MAX_HASHEOUS_RETRIES:
        identify_game.configure(
            schedule_in={"seconds": OUTAGE_COOLDOWN * 2**attempt},
            priority=PRIORITY_LOW,
        ).defer(game_id=game.pk, attempt=attempt + 1)
        status = "retry_scheduled"

    return {
        "status": status,
        "game_id": game.pk,
        "old_name": old_name,
        "new_name": game.name,
    }


@app.task(queue=QUEUE_METADATA, retry=api_retry, pass_context=True)
def run_system_metadata_fetch(context: job_context.JobContext, job_id: int) -> dict:
    """Background task to fetch system metadata from ScreenScraper.

    Progress is stored as it happens and kept when the job fails or is
    cancelled. A user's cancel is never overwritten.
    """
    from .metadata.matcher import fetch_system_metadata_for_job

    job = SystemMetadataJob.objects.get(pk=job_id)
    cancelled = job.status == SystemMetadataJob.STATUS_CANCELLED
    if cancelled or context.should_abort():
        _record_ended_run(context, job, JobAborted(), cancelled=cancelled)
        raise JobAborted()
    if not (
        SystemMetadataJob.objects.filter(pk=job_id)
        .exclude(status=SystemMetadataJob.STATUS_CANCELLED)
        .update(
            status=SystemMetadataJob.STATUS_RUNNING,
            started_at=timezone.now(),
            error="",
        )
    ):
        raise JobAborted()

    def update_progress(data: dict) -> None:
        # Check for cancellation
        if context.should_abort():
            raise JobAborted()

        SystemMetadataJob.objects.filter(pk=job_id).update(
            systems_total=data.get("systems_total", 0),
            systems_processed=data.get("systems_processed", 0),
            current_system=data.get("current_system", "")[:100],
            systems_updated=data.get("systems_updated", 0),
            icons_downloaded=data.get("icons_downloaded", 0),
        )

    try:
        result = fetch_system_metadata_for_job(progress_callback=update_progress)
    except ScreenScraperRateLimited as e:
        return _reschedule_after_pause(
            context, job, e, run_system_metadata_fetch, job_id=job_id
        )
    except Exception as e:
        _record_ended_run(context, job, e)
        raise

    _finish_job(
        job,
        SystemMetadataJob.STATUS_COMPLETED,
        systems_updated=result.get("updated", 0),
        systems_skipped=result.get("skipped", 0),
        icons_downloaded=result.get("icons_downloaded", 0),
        error="",
    )
    return result


@app.task(queue=QUEUE_METADATA, queueing_lock="auto_fetch_system_icons")
def auto_fetch_system_icons() -> dict:
    """Auto-fetch system icons if any are missing. No job tracking.

    Queued after scans and uploads complete (see `queue_system_icon_fetch`);
    the queueing lock keeps one waiting job at most. Reuses
    fetch_system_metadata_for_job(), which skips systems that have icons.
    Not retried: Procrastinate cannot put a job back in the queue while
    another with its queueing lock waits, and the next scan queues one anyway.
    """
    from .metadata.matcher import fetch_system_metadata_for_job
    from .metadata.screenscraper import get_pause_until, screenscraper_available

    if not screenscraper_available():
        return {"status": "skipped", "reason": "no_credentials"}
    if get_pause_until():
        return {"status": "skipped", "reason": "paused"}

    # Quick check: any systems with games but no icon?
    systems_needing_icons = (
        System.objects.exclude(screenscraper_ids=[])
        .filter(
            games__isnull=False,
            icon_path="",
        )
        .distinct()
        .exists()
    )

    if not systems_needing_icons:
        logger.debug("No systems need icons, skipping auto-fetch")
        return {"status": "skipped", "reason": "no_systems_need_icons"}

    logger.info("Auto-fetching system icons")
    try:
        result = fetch_system_metadata_for_job()
    except ScreenScraperRateLimited:
        return {"status": "skipped", "reason": "paused"}
    return {"status": "completed", **result}


@app.task(queue=QUEUE_BACKGROUND)
def recalculate_all_default_romsets() -> dict:
    """Recalculate default ROMSet for all games after region preference change."""
    from .romset_scoring import recalculate_default_romset

    games = Game.objects.prefetch_related("rom_sets__roms")
    total = games.count()
    changed = 0
    for game in games.iterator(chunk_size=100):
        if recalculate_default_romset(game):
            changed += 1
    logger.info(f"Recalculated default ROMSets: {changed}/{total} changed")
    return {"total": total, "changed": changed}


def queue_system_icon_fetch() -> None:
    """Queue `auto_fetch_system_icons` unless one is already waiting to run.

    The savepoint keeps the caller's transaction usable when Procrastinate
    rejects the duplicate.
    """
    try:
        with transaction.atomic():
            auto_fetch_system_icons.defer()
    except AlreadyEnqueued:
        logger.debug("System icon fetch already queued")


# Result message of an uploaded BIOS file; scans skip them (is_bios_file)
BIOS_NOT_IMPORTED = "BIOS files are not imported"


@app.task(queue=QUEUE_USER_ACTIONS, pass_context=True)
def process_upload_job(context: job_context.JobContext, upload_job_id: int) -> dict:
    """Process uploaded files - detect systems, handle duplicates, create DB records.

    The job's temp directory is deleted when the job ends, unless it awaits
    the user's system choice for unidentified files (`resolve_unidentified`
    then cleans up).
    """
    import os

    from .archive import is_archive_file
    from .scanner import is_bios_file
    from .upload import (
        detect_system_from_extension,
        get_upload_job_dir,
        identify_rom_by_hash,
        remove_upload_job_dir,
        systems_accepting_upload,
    )

    job = UploadJob.objects.get(pk=upload_job_id)
    job.status = UploadJob.STATUS_PROCESSING
    job.save()

    temp_dir = get_upload_job_dir(job.pk)

    if not os.path.exists(temp_dir):
        job.status = UploadJob.STATUS_FAILED
        job.errors = ["Upload temp directory not found"]
        job.completed_at = timezone.now()
        job.save()
        return {"error": "temp directory not found"}

    unidentified: list[dict] = []

    try:
        for filename in sorted(os.listdir(temp_dir)):
            if context.should_abort():
                raise JobAborted()

            temp_path = os.path.join(temp_dir, filename)
            if not os.path.isfile(temp_path):
                continue

            job.current_file = filename[:255]
            job.save()

            # BIOS files and archives named as one: no lookup, no system choice
            if is_bios_file(filename, filename):
                Path(temp_path).unlink(missing_ok=True)
                _record_upload_result(job, filename, _bios_skipped())
                continue

            # Archives (never an exclusive extension) are judged by their members
            if is_archive_file(filename):
                _process_uploaded_archive(
                    context, temp_path, filename, job, unidentified
                )
                continue

            # Exclusive extension first, then Hasheous CRC32 lookup. A system
            # whose folder a rescan would drop the file from is no answer.
            system = detect_system_from_extension(temp_path) or identify_rom_by_hash(
                temp_path
            )
            if system is None or system not in systems_accepting_upload(
                temp_path, filename
            ):
                # Still can't identify - queue for user input
                unidentified.append({"temp_path": temp_path, "filename": filename})
                continue

            _record_imports(
                context,
                job,
                filename,
                import_uploaded_file(temp_path, filename, system, job.fetch_metadata),
            )

        job.current_file = ""
        if unidentified:
            # Not finished: the user still has to pick their systems
            job.unidentified_files = unidentified
            job.status = UploadJob.STATUS_AWAITING_INPUT
        else:
            job.status = UploadJob.STATUS_COMPLETED
            job.completed_at = timezone.now()
        job.save()

        if job.games_added > 0:
            queue_system_icon_fetch()

        return {
            "added": job.games_added,
            "skipped": job.games_skipped,
            "failed": job.games_failed,
            "unidentified": len(unidentified),
        }

    except JobAborted:
        job.status = UploadJob.STATUS_CANCELLED
        job.completed_at = timezone.now()
        job.save()
        raise
    except Exception as e:
        logger.exception(f"Upload job {upload_job_id} failed")
        job.status = UploadJob.STATUS_FAILED
        job.errors = job.errors + [str(e)]
        job.completed_at = timezone.now()
        job.save()
        raise
    finally:
        if job.status != UploadJob.STATUS_AWAITING_INPUT:
            remove_upload_job_dir(job.pk)


def _bios_skipped() -> dict:
    """Upload result of a BIOS file: skipped, since the next scan would drop it."""
    return {"success": True, "added": 0, "skipped": 1, "warning": BIOS_NOT_IMPORTED}


def _record_upload_result(job: UploadJob, name: str, result: dict) -> None:
    """Add one processed upload's outcome to the job's counters and errors.

    A failed archive still counts the ROMs it imported or skipped before. A
    result's warning (a skipped BIOS file) is listed with the errors.
    """
    job.games_added += result.get("added", 0)
    job.games_skipped += result.get("skipped", 0)
    if not result["success"]:
        job.games_failed += 1
        job.errors = job.errors + [f"{name}: {result['error']}"]
    elif "warning" in result:
        job.errors = job.errors + [f"{name}: {result['warning']}"]
    job.save()


def _record_imports(
    context: job_context.JobContext,
    job: UploadJob,
    name: str,
    results: Iterator[tuple[str, dict]],
) -> None:
    """Record each import outcome on the job, stopping once it is cancelled.

    Args:
        context: Worker context of the upload job
        job: Upload job receiving the outcomes
        name: Uploaded file the results come from; an error raised while
            producing them (unreadable archive) is recorded under it
        results: (name, result) pairs from `import_uploaded_file`
    """
    try:
        for item_name, result in results:
            _record_upload_result(job, item_name, result)
            if context.should_abort():
                raise JobAborted()
    except JobAborted:
        raise
    except Exception as e:
        logger.exception(f"Failed to import upload {name}")
        _record_upload_result(job, name, {"success": False, "error": str(e)})


def _process_uploaded_archive(
    context: job_context.JobContext,
    temp_path: str,
    filename: str,
    job: UploadJob,
    unidentified: list[dict],
) -> None:
    """Import an uploaded .zip/.7z, recording every outcome on the job.

    Members are identified by exclusive extension or Hasheous CRC. An archive
    is one system's when its identified members all belong to that system
    and the system takes its other ROM members too, when they all belong to
    archive-as-ROM systems (an arcade set), or, with no member identified,
    when Hasheous knows the archive's own CRC. Such an archive is imported
    the way a scan of it in the system's folder would import it (see
    `import_uploaded_file`); an unknown one waits intact. BIOS members play
    no part in this. In any other archive the BIOS members are skipped, the
    scanner's preferred dumps among the identified members are extracted
    and imported one by one, and the other ROM members are extracted next
    to it and join `unidentified`, waiting for the user's system choice like
    loose files.
    """
    from .scanner import select_preferred_dumps
    from .upload import detect_systems_from_archive, identify_rom_by_hash

    try:
        members = detect_systems_from_archive(temp_path)
        roms = [member for member in members if member.reason != "bios"]
        whole = _uploaded_archive_system(roms)
        bios_only = bool(members) and not roms
        if whole is None and not bios_only and not any(m.system for m in roms):
            whole = identify_rom_by_hash(temp_path)
            if whole is None:
                unidentified.append({"temp_path": temp_path, "filename": filename})
                return
    except Exception as e:
        logger.exception(f"Failed to process archive: {filename}")
        _record_upload_result(job, filename, {"success": False, "error": str(e)})
        return

    if whole is not None:
        _record_imports(
            context,
            job,
            filename,
            import_uploaded_file(temp_path, filename, whole, job.fetch_metadata),
        )
        return

    for member in members:
        if member.reason == "bios":
            _record_upload_result(job, member.item.name, _bios_skipped())
    for member in select_preferred_dumps([m for m in roms if m.system]):
        if context.should_abort():
            raise JobAborted()
        assert member.system is not None
        result = _import_archive_member(
            temp_path,
            member.item.name,
            member.system,
            member.item.crc32,
            job.fetch_metadata,
        )
        _record_upload_result(job, member.item.name, result)
    for member in roms:
        if member.system:
            continue
        if context.should_abort():
            raise JobAborted()
        path_in_archive = member.item.name
        try:
            member_path = _extract_upload_member(temp_path, path_in_archive)
        except Exception as e:
            logger.exception(f"Failed to extract {path_in_archive} from {filename}")
            _record_upload_result(
                job, path_in_archive, {"success": False, "error": str(e)}
            )
            continue
        unidentified.append(
            {"temp_path": member_path, "filename": Path(path_in_archive).name}
        )
    Path(temp_path).unlink(missing_ok=True)


def _uploaded_archive_system(members: "list[ArchiveMember]") -> System | None:
    """The one system an uploaded archive belongs to as a whole, if any.

    Args:
        members: The archive's ROM members (detect_systems_from_archive)

    Returns:
        The system of all identified members when those are archive-as-ROM
        systems (the first one), or when they share one system whose
        extensions also cover the unidentified members; else None.
    """
    from .extensions import get_full_extension, is_acceptable_extension

    systems = list(dict.fromkeys(m.system for m in members if m.system))
    if not systems:
        return None
    if all(system.archive_as_rom for system in systems):
        return systems[0]
    if len(systems) == 1 and all(
        is_acceptable_extension(get_full_extension(m.item.name), systems[0])
        for m in members
        if m.system is None
    ):
        return systems[0]
    return None


def import_uploaded_file(
    temp_path: str, filename: str, system: System, fetch_metadata: bool
) -> Iterator[tuple[str, dict]]:
    """Import an uploaded file under a known system, the way a scan would.

    A file already stored under its name for the system is a duplicate. An
    archive-as-ROM system keeps the archive itself as the game. Other
    archives get the scanner's plan for them in the system's folder
    (`plan_archive`): one game stays intact (one archived ROM record standing
    for the archive, like the scanner's), and an archive holding several is
    split into loose ROM files, one per preferred dump; its BIOS files are
    left out with a result of their own. Results come one by one, so a
    caller can stop between the ROMs of a large archive.

    Args:
        temp_path: Uploaded file; consumed when imported or a duplicate
        filename: Name the file was uploaded under
        system: The file's system
        fetch_metadata: Auto-queue ScreenScraper metadata for new games

    Yields:
        (name, result) for the file, or for each ROM split out of it. A result
        is ``{"success": True, "added": n, "skipped": n}`` or
        ``{"success": False, "error": str}``.

    Raises:
        IOError: The archive cannot be read.
    """
    from .archive import is_archive_file, list_archive_contents
    from .extensions import archive_has_game_content, build_exclusive_extension_map
    from .scanner import plan_archive
    from .upload import check_duplicate

    if check_duplicate(filename, system):
        Path(temp_path).unlink(missing_ok=True)
        yield filename, {"success": True, "added": 0, "skipped": 1}
        return
    if not is_archive_file(filename):
        yield filename, _import_rom_file(temp_path, filename, system, fetch_metadata)
        return

    contents = list_archive_contents(temp_path)
    if system.archive_as_rom:
        if archive_has_game_content([item.name for item in contents]):
            yield (
                filename,
                _import_whole_archive(temp_path, filename, system, fetch_metadata),
            )
        else:
            yield filename, {"success": False, "error": "Archive holds no game data"}
        return

    # Planned as stored: in the system's folder, named after its slug
    systems = list(System.objects.all())
    plan = plan_archive(
        str(Path(system.slug) / filename),
        contents,
        systems,
        build_exclusive_extension_map(systems),
    )
    if not plan.imports:
        yield filename, {"success": False, "error": f"No {system.name} ROMs in archive"}
    elif plan.expanded:
        for member in plan.members:
            if member.reason == "bios":
                yield member.item.name, _bios_skipped()
        for member in plan.imports:
            assert member.system is not None
            yield (
                member.item.name,
                _import_archive_member(
                    temp_path,
                    member.item.name,
                    member.system,
                    member.item.crc32,
                    fetch_metadata,
                ),
            )
        Path(temp_path).unlink(missing_ok=True)
    else:
        [member] = plan.imports
        assert member.system is not None
        yield (
            filename,
            _import_whole_archive(
                temp_path, filename, member.system, fetch_metadata, member=member.item
            ),
        )


def _store_upload(
    temp_path: str,
    filename: str,
    system: System,
    fetch_metadata: bool,
    create_records: Callable[[str], dict],
) -> dict:
    """Move an upload into the library and create its records, or do neither.

    Args:
        temp_path: Uploaded file; consumed by the move
        filename: Name to store the file under
        system: System whose library folder receives the file
        fetch_metadata: Auto-queue ScreenScraper metadata for new games
        create_records: Creates the records of the file at the library path
            it is given. Returns `added` and `skipped` counts and the
            `game_ids` needing follow-up jobs, like the scanner's functions.

    Returns:
        Dict with success status and added/skipped counts or error message.
    """
    from .upload import ensure_destination_dir, move_uploaded_file

    dest_path = ""
    try:
        # Follow-up jobs are published together with the records they use
        with transaction.atomic():
            dest_path = move_uploaded_file(
                temp_path, ensure_destination_dir(system.slug), filename
            )
            result = create_records(dest_path)
            for game in Game.objects.select_related("system").filter(
                pk__in=result["game_ids"]
            ):
                queue_game_followup(
                    game, use_hasheous=True, fetch_metadata=fetch_metadata
                )
    except Exception as e:
        logger.exception(f"Failed to import uploaded file: {filename}")
        if dest_path:
            Path(dest_path).unlink(missing_ok=True)
        return {"success": False, "error": str(e)}
    return {"success": True, "added": result["added"], "skipped": result["skipped"]}


def _import_rom_file(
    temp_path: str,
    filename: str,
    system: System,
    fetch_metadata: bool,
    crc32: str = "",
) -> dict:
    """Import one loose ROM file under a known system.

    Args:
        temp_path: Uploaded or extracted file; moved into the library
        filename: Name to store the file under
        system: The ROM's system
        fetch_metadata: Auto-queue ScreenScraper metadata for new games
        crc32: CRC32 already known from an archive header, if any

    Returns:
        Dict with success status and added/skipped counts or error message.
    """
    from .chd import extract_chd_sha1, is_chd_file
    from .parser import get_switch_content_info, parse_rom_filename
    from .romset_scoring import recalculate_default_romset
    from .scanner import get_or_create_rom_set, rom_file_crc32

    def create_records(dest_path: str) -> dict:
        parsed = parse_rom_filename(filename, arcade=system.archive_as_rom)
        # CHD files are identified by their internal SHA1; the CRC32 of the
        # container is useless for lookups.
        if is_chd_file(filename):
            hashes = {"crc32": "", "sha1": extract_chd_sha1(dest_path) or ""}
        else:
            hashes = {"crc32": crc32 or rom_file_crc32(system, dest_path), "sha1": ""}
        switch_title_id, content_type = (
            get_switch_content_info(filename) if system.slug == "switch" else ("", "")
        )
        rom_set, followup_needed = get_or_create_rom_set(
            name=parsed["name"],
            system=system,
            region=parsed["region"],
            revision=parsed["revision"],
            source_path=str(Path(dest_path).parent),
            **hashes,
        )
        ROM.objects.create(
            rom_set=rom_set,
            file_path=dest_path,
            file_name=Path(dest_path).name,
            file_size=Path(dest_path).stat().st_size,
            tags=parsed["tags"],
            rom_number=parsed["rom_number"],
            disc=parsed["disc"],
            content_type=content_type,
            switch_title_id=switch_title_id,
            **hashes,
        )
        # The default ROMSet can only be scored once a ROM exists
        recalculate_default_romset(rom_set.game)
        return {
            "added": 1,
            "skipped": 0,
            "game_ids": [rom_set.game_id] if followup_needed else [],
        }

    return _store_upload(temp_path, filename, system, fetch_metadata, create_records)


def _import_whole_archive(
    temp_path: str,
    filename: str,
    system: System,
    fetch_metadata: bool,
    member: "ArchiveInfo | None" = None,
) -> dict:
    """Import an uploaded archive kept intact, with the scanner's records.

    Args:
        temp_path: Uploaded archive; moved into the library
        filename: Name to store the archive under
        system: The game's system
        fetch_metadata: Auto-queue ScreenScraper metadata for new games
        member: The ROM member naming a single-game archive; None when the
            system treats the archive itself as the ROM (arcade sets)

    Returns:
        Dict with success status and added/skipped counts or error message.
    """
    from .scanner import create_archived_rom, create_rom_from_archive_as_rom

    def create_records(dest_path: str) -> dict:
        if member is None:
            result = create_rom_from_archive_as_rom(dest_path, system, seen_paths=set())
            if result["errors"]:
                raise OSError(result["errors"][0])
            return result
        return create_archived_rom(
            archive_path=dest_path,
            path_in_archive=member.name,
            file_size=member.size,
            system=system,
            seen_paths=set(),
            use_archive_as_filename=True,
            crc32=member.crc32,
            parsing_filename=member.name,
        )

    return _store_upload(temp_path, filename, system, fetch_metadata, create_records)


def _extract_upload_member(archive_path: str, path_in_archive: str) -> str:
    """Extract an archive member to a new temp file next to the archive.

    The archive sits in the upload job's temp directory, so a killed worker
    leaves nothing outside it. The caller owns the returned file.

    Args:
        archive_path: Path to the uploaded archive
        path_in_archive: Path of the member inside the archive

    Returns:
        Path of the extracted file; it keeps the member's extension.
    """
    import os
    import tempfile

    from .archive import extract_file_from_archive

    with tempfile.NamedTemporaryFile(
        delete=False,
        suffix=Path(path_in_archive).suffix,
        dir=os.path.dirname(archive_path),
    ) as tmp:
        temp_path = tmp.name
    try:
        extract_file_from_archive(archive_path, path_in_archive, temp_path)
    except BaseException:
        Path(temp_path).unlink(missing_ok=True)
        raise
    return temp_path


def _import_archive_member(
    archive_path: str,
    path_in_archive: str,
    system: System,
    crc32: str = "",
    fetch_metadata: bool = True,
) -> dict:
    """Import one ROM member of an uploaded archive as a loose ROM file.

    A member with a document extension (.md) that turns out to be text is
    not a ROM and is left out.

    Args:
        archive_path: Path to the archive file
        path_in_archive: Path of the ROM inside the archive
        system: The identified System object
        crc32: Pre-computed CRC32 from archive headers (optional)
        fetch_metadata: Auto-queue ScreenScraper metadata for new games

    Returns:
        Dict with success status and added/skipped count or error message.
    """
    from .extensions import get_full_extension, is_non_rom_extension
    from .scanner import is_binary_file
    from .upload import check_duplicate

    filename = Path(path_in_archive).name
    try:
        # Two archive folders may hold different builds under one name
        if check_duplicate(filename, system, crc32):
            return {"success": True, "added": 0, "skipped": 1}
        member_path = _extract_upload_member(archive_path, path_in_archive)
    except Exception as e:
        logger.exception(f"Failed to extract ROM from archive: {path_in_archive}")
        return {"success": False, "error": str(e)}
    try:
        if is_non_rom_extension(get_full_extension(filename)) and not is_binary_file(
            member_path
        ):
            return {"success": True, "added": 0, "skipped": 0}
        return _import_rom_file(member_path, filename, system, fetch_metadata, crc32)
    finally:
        Path(member_path).unlink(missing_ok=True)


# ScanJob statuses of a scan that has yet to finish
ACTIVE_SCAN_STATUSES = (ScanJob.STATUS_PENDING, ScanJob.STATUS_RUNNING)


def queue_path_scan(scan_path: ScanPath, priority: int) -> ScanJob | None:
    """Queue a scan of a saved path with its saved options.

    Every way of starting a scan (scan page, scheduler, rules-change rescan)
    comes here. A transaction-level advisory lock on the path makes the
    "already active?" check and the insert one step: a concurrent caller
    waits for this transaction to end, then sees its job. Called inside a
    larger transaction, the lock is held until that one ends.

    Args:
        scan_path: Saved path; its use_hasheous and fetch_metadata settings
            apply to the scan
        priority: Procrastinate priority of the scan task

    Returns:
        The queued ScanJob, or None when the path already has a pending or
        running scan.
    """
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext('romhoard.scan_path'), "
                "hashtext(%s))",
                [scan_path.path],
            )
        if ScanJob.objects.filter(
            path=scan_path.path, status__in=ACTIVE_SCAN_STATUSES
        ).exists():
            return None
        scan_job = ScanJob.objects.create(
            path=scan_path.path,
            use_hasheous=scan_path.use_hasheous,
            fetch_metadata=scan_path.fetch_metadata,
            task_id=None,
        )
        enqueue_job(
            scan_job,
            run_scan.configure(priority=priority),
            scan_job_id=scan_job.pk,
        )
    return scan_job


@app.periodic(cron="*/10 * * * *")
@app.task(queue=QUEUE_BACKGROUND, queueing_lock="scan_scheduler")
def check_scheduled_scans(timestamp) -> dict:
    """Check for paths due for scheduled scanning and trigger scans.

    Runs every 10 minutes. Checks all scheduled paths and queues scans for those that are due.
    Uses a queueing lock to prevent multiple instances from running simultaneously.
    """
    from .queues import PRIORITY_LOW

    scheduled_paths = ScanPath.objects.filter(schedule_enabled=True)

    scans_triggered = 0
    for scan_path in scheduled_paths:
        if not scan_path.is_due_for_scan():
            continue

        # Same priority as user-initiated scans
        if queue_path_scan(scan_path, priority=PRIORITY_LOW) is None:
            logger.debug(
                f"Skipping scheduled scan for {scan_path.path}: scan already active"
            )
            continue

        logger.info(f"Triggered scheduled scan for {scan_path.path}")
        scans_triggered += 1

    return {"scans_triggered": scans_triggered}


# A game whose metadata job failed this many times is left for a manual retry.
MAX_METADATA_JOB_FAILURES = 3


@app.periodic(cron="*/5 * * * *")
@app.task(queue=QUEUE_BACKGROUND, queueing_lock="cleanup_orphaned_jobs")
def cleanup_orphaned_jobs(timestamp) -> dict:
    """Fail job records whose worker died (crash, OOM kill, container stop)."""
    from .job_cleanup import mark_orphaned_jobs

    failed = mark_orphaned_jobs()
    complete_finished_batches()
    return {"failed": failed}


@app.periodic(cron="*/10 * * * *")
@app.task(queue=QUEUE_BACKGROUND, queueing_lock="cleanup_download_bundles")
def cleanup_download_bundles(timestamp) -> dict:
    """Delete expired multi-game download bundles and those of dead jobs."""
    deleted = sweep_download_bundles()
    if deleted:
        logger.info(f"Deleted {deleted} download bundle(s)")
    return {"deleted": deleted}


@app.periodic(cron="*/30 * * * *")
@app.task(queue=QUEUE_BACKGROUND, queueing_lock="cleanup_upload_temp_dirs")
def cleanup_upload_temp_dirs(timestamp) -> dict:
    """Fail abandoned uploads and delete upload temp files nothing needs.

    Also deletes the staging files that killed imports left in the library.
    """
    from .upload import sweep_stale_upload_parts, sweep_upload_temp_dirs

    removed = sweep_upload_temp_dirs()
    if removed:
        logger.info(f"Removed {removed} upload temp director(ies)")
    parts_removed = sweep_stale_upload_parts()
    if parts_removed:
        logger.info(f"Removed {parts_removed} stale upload staging file(s)")
    return {"removed": removed, "parts_removed": parts_removed}


@app.periodic(cron="*/30 * * * *")
@app.task(queue=QUEUE_BACKGROUND, queueing_lock="resume_stranded_metadata")
def resume_stranded_metadata(timestamp) -> dict:
    """Re-queue metadata for games whose last fetch job died.

    Jobs that hit a ScreenScraper pause reschedule themselves, but jobs can
    still die from transient errors (network failures after retries, worker
    restarts). Without this sweep those games would stay unresolved until
    the user retried by hand. Waits while ScreenScraper is paused; games
    whose jobs failed MAX_METADATA_JOB_FAILURES times are left alone, as are
    games whose last job the user cancelled.
    """
    from .metadata.screenscraper import get_pause_until, screenscraper_available

    if not screenscraper_available() or get_pause_until():
        return {"queued": 0}

    last_job_status = Subquery(
        MetadataJob.objects.filter(game=OuterRef("pk"))
        .order_by("-created_at", "-pk")
        .values("status")[:1]
    )
    stranded = (
        Game.objects.filter(
            metadata_updated_at__isnull=True, metadata_match_failed=False
        )
        .annotate(
            last_job_status=last_job_status,
            failed_jobs=Count(
                "metadata_jobs",
                filter=Q(metadata_jobs__status=MetadataJob.STATUS_FAILED),
            ),
        )
        .filter(
            last_job_status=MetadataJob.STATUS_FAILED,
            failed_jobs__lt=MAX_METADATA_JOB_FAILURES,
        )
        .select_related("system")
    )
    queued = sum(queue_game_metadata(game) for game in stranded.iterator())
    if queued:
        logger.info(f"Re-queued metadata for {queued} stranded game(s)")
    return {"queued": queued}


@app.task(queue=QUEUE_BACKGROUND, pass_context=True)
def run_image_migration(context: job_context.JobContext, migration_job_id: int) -> dict:
    """Migrate metadata files and their database references within one root.

    Handles three actions:
    - move: Move images from old path to new path, update DB records
    - delete: Delete images from disk, clear DB records
    - orphan: Just clear DB records, leave files on disk
    """
    from .image_utils import (
        delete_downloaded_image,
        move_downloaded_image,
    )

    job = ImageMigrationJob.objects.get(pk=migration_job_id)
    job.status = ImageMigrationJob.STATUS_RUNNING
    job.started_at = timezone.now()
    job.save()

    processed = skipped = failed = 0
    errors: list[str] = []

    def save_progress(**fields) -> None:
        ImageMigrationJob.objects.filter(pk=migration_job_id).update(
            processed_images=processed,
            skipped_images=skipped,
            failed_images=failed,
            errors=errors[:50],
            **fields,
        )

    try:
        action = job.action
        old_path = job.old_path
        new_path = job.new_path

        from .metadata_storage import metadata_inventory, validate_storage_move

        if action not in {
            ImageMigrationJob.ACTION_MOVE,
            ImageMigrationJob.ACTION_DELETE,
            ImageMigrationJob.ACTION_ORPHAN,
        }:
            raise ValueError("Unknown metadata migration action")
        if action == ImageMigrationJob.ACTION_MOVE:
            validate_storage_move(old_path, new_path)
        files = metadata_inventory(old_path)
        ImageMigrationJob.objects.filter(pk=migration_job_id).update(
            total_images=len(files)
        )

        # Empty folders are removed up to the old storage root, never above
        old_root = Path(old_path)
        for file_path, entry in files.items():
            if context.should_abort():
                raise JobAborted()
            error = None
            if action == ImageMigrationJob.ACTION_MOVE:
                expected_destination = Path(new_path).resolve() / file_path.relative_to(
                    Path(old_path).resolve()
                )
                # Check ownership before touching either copy.
                conflict = GameImage.objects.filter(file_path=str(expected_destination))
                if (
                    entry.images
                    and conflict.exclude(
                        game_id__in=[image.game_id for image in entry.images]
                    ).exists()
                ):
                    error = (
                        f"Destination belongs to another game: {expected_destination}"
                    )
                else:
                    destination, error = move_downloaded_image(
                        file_path, old_path, new_path
                    )
                    if destination is not None:
                        for image in entry.images:
                            if conflict.exclude(pk=image.pk).exists():
                                image.delete()
                            else:
                                GameImage.objects.filter(pk=image.pk).update(
                                    file_path=str(destination)
                                )
                        for system in entry.systems:
                            System.objects.filter(pk=system.pk).update(
                                icon_path=str(destination)
                            )
                        if error == "skipped":
                            # Relink first, then remove the verified original.
                            skipped += 1
                            error = delete_downloaded_image(file_path, old_root)
            else:
                if action == ImageMigrationJob.ACTION_DELETE:
                    error = delete_downloaded_image(file_path, old_root)
                if not error:
                    for image in entry.images:
                        Game.objects.filter(pk=image.game_id).update(
                            metadata_updated_at=None
                        )
                        image.delete()
                    for system in entry.systems:
                        System.objects.filter(pk=system.pk).update(
                            icon_path="", metadata_updated_at=None
                        )
            if error:
                failed += 1
                if len(errors) < 50:
                    errors.append(f"{file_path.name}: {error}")
            processed += 1
            if processed % 50 == 0:
                save_progress()

        save_progress(
            status=(
                ImageMigrationJob.STATUS_FAILED
                if failed
                else ImageMigrationJob.STATUS_COMPLETED
            ),
            error_message=(
                f"{failed} metadata file(s) could not be processed. " + errors[0]
                if failed
                else ""
            ),
            completed_at=timezone.now(),
        )

        return {
            "action": action,
            "processed": processed,
            "skipped": skipped,
            "failed": failed,
        }

    except JobAborted:
        save_progress(
            status=ImageMigrationJob.STATUS_FAILED,
            error_message="Job was cancelled",
            completed_at=timezone.now(),
        )
        raise
    except Exception as e:
        logger.exception(f"Image migration job {migration_job_id} failed")
        save_progress(
            status=ImageMigrationJob.STATUS_FAILED,
            error_message=str(e),
            completed_at=timezone.now(),
        )
        raise
