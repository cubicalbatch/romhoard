"""Background tasks using Procrastinate task queue."""

import logging
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import Count, OuterRef, Q, Subquery
from django.utils import timezone
from procrastinate import RetryStrategy, job_context
from procrastinate.contrib.django import app
from procrastinate.exceptions import JobAborted

if TYPE_CHECKING:
    from .lookup import LookupResult

from .metadata.screenscraper import ScreenScraperRateLimited
from .models import (
    DownloadJob,
    Game,
    GameImage,
    ImageMigrationJob,
    MetadataBatch,
    MetadataJob,
    ROM,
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

# Retry strategy for API calls (metadata fetching)
# Exponential backoff: 5s, 10s, 20s
api_retry = RetryStrategy(
    max_attempts=3,
    wait=5,
    exponential_wait=2,
)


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

    # Create job without a batch (standalone auto-queued job)
    job = MetadataJob.objects.create(
        task_id=None,
        batch=None,
        game=game,
    )

    # Enqueue the actual metadata fetch task
    # Use PRIORITY_BULK so scans take precedence over auto-queued metadata
    # Note: run_metadata_job_for_game is defined later in this file
    enqueue_job(
        job,
        run_metadata_job_for_game.configure(priority=PRIORITY_BULK),
        metadata_job_id=job.pk,
    )

    logger.info(f"Auto-queued metadata fetch for {game} (job {job.pk})")
    return True


@app.task(queue=QUEUE_BACKGROUND, pass_context=True)
def run_scan(context: job_context.JobContext, scan_job_id: int) -> dict:
    """Background task to scan a ROM directory."""
    scan_job = ScanJob.objects.get(pk=scan_job_id)
    scan_job.status = ScanJob.STATUS_RUNNING
    scan_job.scan_started_at = timezone.now()
    scan_job.save()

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

        scan_job.refresh_from_db()
        scan_job.status = ScanJob.STATUS_COMPLETED
        scan_job.added = result.get("added", 0)
        scan_job.skipped = result.get("skipped", 0)
        scan_job.deleted_roms = result.get("deleted_roms", 0)
        scan_job.images_added = result.get("images_added", 0)
        scan_job.images_skipped = result.get("images_skipped", 0)
        scan_job.metadata_queued = result.get("metadata_queued", 0)
        scan_job.errors = result.get("errors", [])
        scan_job.completed_at = timezone.now()
        scan_job.save()

        # Save/update the scanned path for future rescans
        scan_path, _ = ScanPath.objects.get_or_create(path=scan_job.path)
        scan_path.last_scanned = timezone.now()
        scan_path.use_hasheous = scan_job.use_hasheous
        scan_path.fetch_metadata = scan_job.fetch_metadata
        scan_path.save()

        # Auto-fetch system icons if any are missing
        auto_fetch_system_icons.defer()

        return result
    except JobAborted:
        # Task was cancelled - update job status
        scan_job.refresh_from_db()
        scan_job.status = ScanJob.STATUS_CANCELLED
        scan_job.completed_at = timezone.now()
        scan_job.save()
        raise
    except Exception as e:
        scan_job.refresh_from_db()
        scan_job.status = ScanJob.STATUS_FAILED
        scan_job.errors = [str(e)]
        scan_job.completed_at = timezone.now()
        scan_job.save()
        raise


@app.task(queue=QUEUE_USER_ACTIONS)
def create_download_bundle(download_job_id: int) -> dict:
    """Background task to create a multi-game download bundle."""
    job = DownloadJob.objects.get(pk=download_job_id)
    job.status = DownloadJob.STATUS_RUNNING
    job.save()

    def update_progress(progress) -> None:
        DownloadJob.objects.filter(pk=download_job_id).update(
            games_processed=progress.games_processed,
            current_game=progress.current_game[:255],
            bytes_written=progress.bytes_written,
        )

    try:
        # Get games from stored IDs
        games = list(Game.objects.filter(pk__in=job.game_ids))
        job.games_total = len(games)
        job.save()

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
        create_multi_game_bundle(
            games=games,
            zip_path=zip_path,
            progress_callback=update_progress,
            device_id=job.device_id,
        )

        # Refresh job from database to get updated progress values
        job.refresh_from_db()

        # Update job with results
        job.status = DownloadJob.STATUS_COMPLETED
        job.file_path = str(zip_path)
        job.file_name = filename
        job.file_size = zip_path.stat().st_size
        job.games_included = job.games_processed
        job.games_failed = len(games) - job.games_included
        job.completed_at = timezone.now()
        job.expires_at = job.completed_at + BUNDLE_LIFETIME
        job.save()

        return {
            "games_included": job.games_included,
            "file_size": job.file_size,
        }

    except Exception as e:
        job.status = DownloadJob.STATUS_FAILED
        job.errors = [str(e)]
        job.completed_at = timezone.now()
        job.save()
        raise


@app.task(queue=QUEUE_USER_ACTIONS, pass_context=True)
def run_send_upload(context: job_context.JobContext, send_job_id: int) -> dict:
    """Background task to upload games or specific ROMs to device via FTP/SFTP."""
    from devices.models import Device

    from .models import Game, ROM, SendJob
    from .send import SendProgress, send_games_to_device

    job = SendJob.objects.get(pk=send_job_id)
    job.status = SendJob.STATUS_TESTING
    job.started_at = timezone.now()
    job.save()

    def update_progress(progress: SendProgress) -> None:
        """Update job progress in database and check for abortion."""
        if context.should_abort():
            raise JobAborted()

        SendJob.objects.filter(pk=send_job_id).update(
            files_uploaded=progress.files_uploaded,
            files_skipped=progress.files_skipped,
            files_failed=progress.files_failed,
            current_file=progress.current_file[:255],
            bytes_uploaded=progress.bytes_uploaded,
            bytes_total=progress.bytes_total,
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
            games = list(Game.objects.filter(pk__in=job.game_ids))
            roms = None

        job.status = SendJob.STATUS_RUNNING
        job.save()

        uploaded, skipped, failed, image_results = send_games_to_device(
            games=games,
            device=device,
            progress_callback=update_progress,
            roms=roms,
        )

        job.status = SendJob.STATUS_COMPLETED

        # Store ROM results
        job.uploaded_files = [
            {
                "game_id": r.game_id,
                "filename": r.filename,
                "remote_path": r.remote_path,
                "bytes": r.bytes,
            }
            for r in uploaded
        ]
        job.skipped_files = [
            {
                "game_id": r.game_id,
                "filename": r.filename,
                "remote_path": r.remote_path,
                "reason": "same size",
            }
            for r in skipped
        ]
        job.failed_files = [
            {
                "game_id": r.game_id,
                "filename": r.filename,
                "remote_path": r.remote_path,
                "error": r.error,
            }
            for r in failed
        ]

        # Store image results
        job.uploaded_images = [
            {
                "game_id": r.game_id,
                "rom_filename": r.rom_filename,
                "remote_path": r.remote_path,
                "bytes": r.bytes,
            }
            for r in image_results
            if r.success and not r.skipped
        ]
        job.skipped_images = [
            {
                "game_id": r.game_id,
                "rom_filename": r.rom_filename,
                "remote_path": r.remote_path,
            }
            for r in image_results
            if r.skipped
        ]
        job.failed_images = [
            {
                "game_id": r.game_id,
                "rom_filename": r.rom_filename,
                "remote_path": r.remote_path,
                "error": r.error,
            }
            for r in image_results
            if not r.success and not r.skipped
        ]
        job.files_uploaded = len(uploaded)
        job.files_skipped = len(skipped)
        job.files_failed = len(failed)
        job.completed_at = timezone.now()
        job.save()

        return {
            "uploaded": len(uploaded),
            "skipped": len(skipped),
            "failed": len(failed),
        }

    except Exception as e:
        job.status = SendJob.STATUS_FAILED
        job.error = str(e)
        job.completed_at = timezone.now()
        job.save()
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

    # Skip if ScreenScraper credentials are not configured
    if not screenscraper_available():
        batch.status = MetadataBatch.STATUS_COMPLETED
        batch.completed_at = timezone.now()
        batch.save()
        return {"jobs_queued": 0, "skipped": "no credentials"}

    # Get games without metadata, filtered by system if specified
    games = Game.objects.filter(metadata_updated_at__isnull=True).exclude(
        metadata_jobs__status__in=MetadataJob.ACTIVE_STATUSES
    )
    if batch.system_slug:
        games = games.filter(system__slug=batch.system_slug)

    # By default, skip games that already tried and failed to match
    # Unless force_failed is True, in which case retry everything
    if not force_failed:
        games = games.filter(metadata_match_failed=False)

    job_count = 0
    for game in games:
        if job_count % BATCH_CANCEL_CHECK_INTERVAL == 0 and _batch_cancelled(batch_id):
            break
        job = MetadataJob.objects.create(
            task_id=None,
            batch=batch,
            game=game,
        )
        # Enqueue the actual metadata fetch task with bulk priority
        # (scans take precedence over batch metadata operations)
        enqueue_job(
            job,
            run_metadata_job_for_game.configure(priority=PRIORITY_BULK),
            metadata_job_id=job.pk,
        )
        job_count += 1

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
    """Background task to fetch metadata for a single game."""
    from .metadata.matcher import (
        apply_metadata_to_game,
        download_images_for_game,
        fetch_metadata_for_game,
    )

    try:
        job = MetadataJob.objects.select_related("batch").get(pk=metadata_job_id)
    except MetadataJob.DoesNotExist:
        # Job was deleted with its game or batch. A rescan deleting the game
        # may have removed the last job a batch was waiting for.
        logger.info(f"MetadataJob {metadata_job_id} no longer exists, skipping")
        complete_finished_batches()
        return {"status": "skipped", "reason": "job_deleted"}

    # Check if already cancelled (the job or its whole batch) before starting
    batch_cancelled = (
        job.batch is not None and job.batch.status == MetadataBatch.STATUS_CANCELLED
    )
    if (
        context.should_abort()
        or job.status == MetadataJob.STATUS_CANCELLED
        or batch_cancelled
    ):
        job.status = MetadataJob.STATUS_CANCELLED
        job.completed_at = timezone.now()
        job.save()
        _check_batch_completion(job.batch)
        raise JobAborted()

    # Mark as running
    job.status = MetadataJob.STATUS_RUNNING
    job.started_at = timezone.now()
    job.save()

    # Update batch started_at if this is the first job
    if job.batch_id:
        MetadataBatch.objects.filter(pk=job.batch_id, started_at__isnull=True).update(
            started_at=timezone.now()
        )
        # QUEUING must survive until the producer has created every job.
        MetadataBatch.objects.filter(
            pk=job.batch_id, status=MetadataBatch.STATUS_PENDING
        ).update(status=MetadataBatch.STATUS_RUNNING)

    game = Game.objects.filter(pk=job.game_id).first()
    if game is None:
        # Game was deleted (user removed entries / scan cleanup) - nothing to do
        logger.info(
            f"Game for MetadataJob {metadata_job_id} no longer exists, skipping"
        )
        job.delete()
        _check_batch_completion(job.batch)
        return {"status": "skipped", "reason": "game_deleted"}
    try:
        # Try to match and fetch metadata
        metadata = fetch_metadata_for_game(game)

        if metadata:
            # Apply metadata to game
            if apply_metadata_to_game(game, metadata):
                # Refresh job from database in case apply_metadata_to_game triggered
                # a merge (which updates job.game in the DB but not in memory)
                job.refresh_from_db()
                game = Game.objects.filter(pk=job.game_id).first()
                if game is None:
                    raise JobAborted()

                job.matched = True
                # Clear the failed flag if it was set before (e.g., from a force retry)
                if game.metadata_match_failed:
                    game.metadata_match_failed = False
                    game.save(update_fields=["metadata_match_failed"])

                # Download images if media is available
                media_list = metadata.get("media", [])
                if media_list:
                    job.images_downloaded = download_images_for_game(game, media_list)
        else:
            # No match found - mark the game as tried and failed
            game.metadata_match_failed = True
            game.save(update_fields=["metadata_match_failed"])

        job.status = MetadataJob.STATUS_COMPLETED
        job.completed_at = timezone.now()
        job.save()

        return {"matched": job.matched, "images": job.images_downloaded}

    except JobAborted:
        job.status = MetadataJob.STATUS_CANCELLED
        job.completed_at = timezone.now()
        job.save()
        raise
    except ScreenScraperRateLimited as e:
        # Rate limited - reschedule job to run after pause expires
        job.status = MetadataJob.STATUS_PENDING
        job.started_at = None
        job.save()

        delay_seconds = (e.retry_after - timezone.now()).total_seconds()
        delay_seconds = max(60, delay_seconds)  # At least 1 minute

        # Schedule new job for after pause expires
        enqueue_job(
            job,
            run_metadata_job_for_game.configure(
                schedule_in={"seconds": int(delay_seconds)}
            ),
            metadata_job_id=metadata_job_id,
        )

        logger.info(
            f"Rescheduled metadata job {metadata_job_id} for {e.retry_after} "
            f"(in {int(delay_seconds)}s) due to rate limiting"
        )
        return {"status": "rescheduled", "retry_after": e.retry_after.isoformat()}
    except Exception as e:
        job.status = MetadataJob.STATUS_FAILED
        job.error = str(e)
        job.completed_at = timezone.now()
        job.save()
        raise
    finally:
        _check_batch_completion(job.batch)
        game = Game.objects.filter(pk=job.game_id).first()
        if game:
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
    so the collage can use images from all matched games.
    """
    try:
        from romcollections.models import Collection, CollectionEntry
        from romcollections.tasks import maybe_generate_cover

        # Find all collections that contain this game (by name+system match)
        collection_ids = list(
            CollectionEntry.objects.filter(
                game_name__iexact=game.name,
                system_slug=game.system.slug,
            )
            .values_list("collection_id", flat=True)
            .distinct()
        )

        for col_id in collection_ids:
            # Check if any game in this collection still has a pending/running job
            col_entries = CollectionEntry.objects.filter(collection_id=col_id)
            still_pending = False
            for ce in col_entries:
                matched = Game.objects.filter(
                    name__iexact=ce.game_name, system__slug=ce.system_slug
                ).first()
                if (
                    matched
                    and MetadataJob.objects.filter(
                        game=matched,
                        status__in=[
                            MetadataJob.STATUS_PENDING,
                            MetadataJob.STATUS_RUNNING,
                        ],
                    ).exists()
                ):
                    still_pending = True
                    break

            if not still_pending:
                col = Collection.objects.get(pk=col_id)
                maybe_generate_cover(col)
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
    with transaction.atomic():
        game = Game.objects.select_for_update().filter(pk=game.pk).first()
        if game is None or (only_from and game.name_source != only_from):
            return None
        existing = (
            Game.objects.filter(name=result.name, system=game.system)
            .exclude(pk=game.pk)
            .first()
        )
        if existing:
            merge_games(existing, game)
            logger.info(f"Merged '{game.name}' into '{existing.name}' (hash match)")
            return Game.objects.get(pk=existing.pk)

        old_name = game.name
        game.name = result.name
        game.name_source = source
        fields = ["name", "name_source"]
        if result.screenscraper_id and not game.screenscraper_id:
            game.screenscraper_id = result.screenscraper_id
            fields.append("screenscraper_id")
        game.save(update_fields=fields)
    if old_name != game.name:
        logger.info(f"Renamed '{old_name}' -> '{game.name}' (source: {source})")
    else:
        logger.info(f"Confirmed name '{game.name}' (source: {source})")
    return game


@app.task(queue=QUEUE_USER_ACTIONS)
def run_hash_lookup(game_id: int) -> dict:
    """Background task to identify a game via hash lookup (game page action).

    Tries Hasheous, then ScreenScraper. Only processes games not already
    named from a hash database.
    """
    from .lookup import lookup_rom

    game = Game.objects.filter(pk=game_id).first()
    if not game:
        return {"matched": False, "error": "Game not found"}

    if game.name_source in Game.HASH_SOURCES:
        return {"matched": False, "skipped": "Already hash-based"}

    roms = ROM.objects.filter(rom_set__game=game).select_related("rom_set").all()

    for rom in roms:
        if not rom.crc32 and not rom.sha1:
            continue

        result = lookup_rom(
            system=game.system,
            crc32=rom.crc32,
            sha1=rom.sha1,
            file_path=rom.file_path,
            use_hasheous=True,
        )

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
    """Background task to fetch system metadata from ScreenScraper."""
    from .metadata.matcher import fetch_system_metadata_for_job

    job = SystemMetadataJob.objects.get(pk=job_id)
    job.status = SystemMetadataJob.STATUS_RUNNING
    job.started_at = timezone.now()
    job.save()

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

        job.refresh_from_db()
        job.status = SystemMetadataJob.STATUS_COMPLETED
        job.systems_updated = result.get("updated", 0)
        job.systems_skipped = result.get("skipped", 0)
        job.icons_downloaded = result.get("icons_downloaded", 0)
        job.completed_at = timezone.now()
        job.save()

        return result
    except JobAborted:
        job.status = SystemMetadataJob.STATUS_CANCELLED
        job.completed_at = timezone.now()
        job.save()
        raise
    except ScreenScraperRateLimited as e:
        # Rate limited - reschedule job to run after pause expires
        job.status = SystemMetadataJob.STATUS_PENDING
        job.started_at = None
        job.save()

        delay_seconds = (e.retry_after - timezone.now()).total_seconds()
        delay_seconds = max(60, delay_seconds)  # At least 1 minute

        # Schedule new job for after pause expires
        enqueue_job(
            job,
            run_system_metadata_fetch.configure(
                schedule_in={"seconds": int(delay_seconds)}
            ),
            job_id=job_id,
        )

        logger.info(
            f"Rescheduled system metadata job {job_id} for {e.retry_after} "
            f"(in {int(delay_seconds)}s) due to rate limiting"
        )
        return {"status": "rescheduled", "retry_after": e.retry_after.isoformat()}
    except Exception as e:
        job.status = SystemMetadataJob.STATUS_FAILED
        job.error = str(e)
        job.completed_at = timezone.now()
        job.save()
        raise


@app.task(queue=QUEUE_METADATA, retry=api_retry)
def auto_fetch_system_icons() -> dict:
    """Auto-fetch system icons if any are missing. No job tracking.

    Called automatically after scans and uploads complete.
    Reuses the existing fetch_system_metadata_for_job() which handles
    all the icon downloading logic and skips systems that already have icons.
    """
    from .metadata.matcher import fetch_system_metadata_for_job
    from .metadata.screenscraper import screenscraper_available

    if not screenscraper_available():
        return {"status": "skipped", "reason": "no_credentials"}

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
    result = fetch_system_metadata_for_job()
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


@app.task(queue=QUEUE_USER_ACTIONS, pass_context=True)
def process_upload_job(context: job_context.JobContext, upload_job_id: int) -> dict:
    """Process uploaded files - detect systems, handle duplicates, create DB records.

    The job's temp directory is deleted when the job ends, unless it awaits
    the user's system choice for unidentified files (`resolve_unidentified`
    then cleans up).
    """
    import os

    from .archive import is_archive_file
    from .extensions import get_full_extension, is_archive_extension
    from .upload import (
        check_duplicate,
        detect_system_from_extension,
        detect_systems_from_archive,
        get_library_root,
        get_upload_job_dir,
        identify_rom_by_hash,
        remove_upload_job_dir,
    )

    job = UploadJob.objects.get(pk=upload_job_id)
    job.status = UploadJob.STATUS_PROCESSING
    job.save()

    library_root = get_library_root()
    temp_dir = get_upload_job_dir(job.pk)

    if not os.path.exists(temp_dir):
        job.status = UploadJob.STATUS_FAILED
        job.errors = ["Upload temp directory not found"]
        job.completed_at = timezone.now()
        job.save()
        return {"error": "temp directory not found"}

    unidentified = []

    try:
        for filename in os.listdir(temp_dir):
            # Check for cancellation
            if context.should_abort():
                raise JobAborted()

            temp_path = os.path.join(temp_dir, filename)
            if not os.path.isfile(temp_path):
                continue

            job.current_file = filename
            job.save()

            # Detect system from extension
            system = detect_system_from_extension(filename)

            # For archives without exclusive extension, look inside
            if not system and is_archive_file(filename):
                identified_roms = detect_systems_from_archive(temp_path)
                if identified_roms:
                    # Extract and process each ROM individually
                    for path_in_archive, rom_system, crc32 in identified_roms:
                        _process_extracted_rom(
                            temp_path,
                            path_in_archive,
                            rom_system,
                            library_root,
                            job,
                            crc32,
                            fetch_metadata=job.fetch_metadata,
                        )
                    # Remove the original archive after processing
                    os.remove(temp_path)
                    continue
                # If nothing identified in archive, fall through to unidentified

            # For regular files, try Hasheous CRC32 lookup
            if not system:
                system = identify_rom_by_hash(temp_path)

            if not system:
                # Still can't identify - queue for user input
                unidentified.append(
                    {
                        "temp_path": temp_path,
                        "filename": filename,
                    }
                )
                continue

            # Check for duplicate
            if check_duplicate(filename, system):
                job.games_skipped += 1
                os.remove(temp_path)
                job.save()
                continue

            # Handle archives vs regular files
            ext = get_full_extension(filename)
            if is_archive_extension(ext):
                result = _process_uploaded_archive(
                    temp_path,
                    filename,
                    system,
                    library_root,
                    job,
                    fetch_metadata=job.fetch_metadata,
                )
            else:
                result = _process_uploaded_file(
                    temp_path,
                    filename,
                    system,
                    library_root,
                    job,
                    fetch_metadata=job.fetch_metadata,
                )

            if result["success"]:
                job.games_added += result.get("added", 1)
            else:
                job.games_failed += 1
                if result.get("error"):
                    job.errors = job.errors + [result["error"]]

            job.save()

        # Handle unidentified files
        if unidentified:
            job.unidentified_files = unidentified
            job.status = UploadJob.STATUS_AWAITING_INPUT
        else:
            job.status = UploadJob.STATUS_COMPLETED

        job.current_file = ""
        job.completed_at = timezone.now()
        job.save()

        # Auto-fetch system icons if any games were added
        if job.games_added > 0:
            auto_fetch_system_icons.defer()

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


def _process_uploaded_file(
    temp_path: str,
    filename: str,
    system,
    library_root: str,
    job: UploadJob,
    fetch_metadata: bool = True,
) -> dict:
    """Process a single uploaded ROM file."""
    import os

    from .chd import extract_chd_sha1, is_chd_file
    from .parser import parse_rom_filename
    from .scanner import get_or_create_rom_set, rom_file_crc32
    from .upload import ensure_destination_dir, move_uploaded_file

    try:
        # Ensure destination directory exists
        dest_dir = ensure_destination_dir(system.slug)
        dest_path = move_uploaded_file(temp_path, dest_dir, filename)

        # Parse filename and compute hashes (CHD files identify by internal SHA1)
        parsed = parse_rom_filename(filename, arcade=system.archive_as_rom)
        file_size = os.path.getsize(dest_path)
        crc32 = ""
        sha1 = ""

        # For CHD files, extract internal SHA1 (more useful than outer CRC32)
        if is_chd_file(filename):
            sha1 = extract_chd_sha1(dest_path) or ""
            # CRC32 of CHD container is not useful for lookup, skip it
        else:
            crc32 = rom_file_crc32(system, dest_path)

        # Create DB records using existing scanner logic
        rom_set, followup_needed = get_or_create_rom_set(
            name=parsed["name"],
            system=system,
            region=parsed["region"],
            revision=parsed["revision"],
            source_path=os.path.dirname(dest_path),
            crc32=crc32,
            sha1=sha1,
        )

        ROM.objects.create(
            rom_set=rom_set,
            file_path=dest_path,
            file_name=os.path.basename(dest_path),
            file_size=file_size,
            crc32=crc32,
            sha1=sha1,
            tags=parsed.get("tags", []),
            rom_number=parsed.get("rom_number", ""),
            disc=parsed.get("disc"),
        )

        # Recalculate default ROMSet now that a ROM exists
        from library.romset_scoring import recalculate_default_romset

        recalculate_default_romset(rom_set.game)
        if followup_needed:
            queue_game_followup(
                rom_set.game, use_hasheous=True, fetch_metadata=fetch_metadata
            )

        return {"success": True, "added": 1}

    except Exception as e:
        logger.exception(f"Failed to process uploaded file: {filename}")
        return {"success": False, "error": str(e)}


def _process_uploaded_archive(
    temp_path: str,
    filename: str,
    system,
    library_root: str,
    job: UploadJob,
    fetch_metadata: bool = True,
) -> dict:
    """Process an uploaded archive file.

    If archive contains a single game, keep as-is.
    If archive contains multiple games, extract and process individually.
    """
    import os

    from .archive import list_archive_contents
    from .scanner import (
        should_expand_archive,
        filter_rom_files_in_archive,
    )

    try:
        contents = list_archive_contents(temp_path)
        rom_files = filter_rom_files_in_archive(contents, system)

        if not rom_files:
            os.remove(temp_path)
            return {
                "success": False,
                "error": f"No valid ROM files in archive: {filename}",
            }

        # Check if archive contains multiple games
        if should_expand_archive(rom_files, arcade=system.archive_as_rom):
            # Multiple games - extract and process individually
            return _process_multi_game_archive(
                temp_path,
                filename,
                system,
                library_root,
                job,
                rom_files,
                fetch_metadata,
            )
        else:
            # Single game - keep archive intact
            return _process_single_game_archive(
                temp_path,
                filename,
                system,
                library_root,
                job,
                rom_files,
                fetch_metadata,
            )

    except Exception as e:
        logger.exception(f"Failed to process archive: {filename}")
        return {"success": False, "error": str(e)}


def _process_single_game_archive(
    temp_path: str,
    filename: str,
    system,
    library_root: str,
    job: UploadJob,
    rom_files: list,
    fetch_metadata: bool = True,
) -> dict:
    """Process archive containing a single game - keep archive intact."""
    import os

    from .parser import parse_rom_filename
    from .scanner import get_or_create_rom_set
    from .upload import ensure_destination_dir, move_uploaded_file

    try:
        # Use the first ROM file's info for naming
        first_rom = rom_files[0]

        # Ensure destination directory exists
        dest_dir = ensure_destination_dir(system.slug)
        dest_path = move_uploaded_file(temp_path, dest_dir, filename)

        # Parse filename; the identifying hash is the inner ROM member's CRC
        # (what identify_game looks up), not the outer archive's
        parsed = parse_rom_filename(first_rom.name, arcade=system.archive_as_rom)
        file_size = os.path.getsize(dest_path)
        rom_crc = first_rom.crc32 or ""

        # Create DB records
        rom_set, followup_needed = get_or_create_rom_set(
            name=parsed["name"],
            system=system,
            region=parsed["region"],
            revision=parsed["revision"],
            source_path=dest_path,  # Archive itself is the source
            crc32=rom_crc,
        )

        # Create ROM entry for archive
        ROM.objects.create(
            rom_set=rom_set,
            file_path=dest_path,
            file_name=os.path.basename(dest_path),
            file_size=file_size,
            crc32=rom_crc,
            tags=parsed.get("tags", []),
            rom_number=parsed.get("rom_number", ""),
            disc=parsed.get("disc"),
        )

        # Recalculate default ROMSet now that a ROM exists
        from library.romset_scoring import recalculate_default_romset

        recalculate_default_romset(rom_set.game)
        if followup_needed:
            queue_game_followup(
                rom_set.game, use_hasheous=True, fetch_metadata=fetch_metadata
            )

        return {"success": True, "added": 1}

    except Exception as e:
        logger.exception(f"Failed to process single-game archive: {filename}")
        return {"success": False, "error": str(e)}


def _process_multi_game_archive(
    temp_path: str,
    filename: str,
    system,
    library_root: str,
    job: UploadJob,
    rom_files: list,
    fetch_metadata: bool = True,
) -> dict:
    """Process archive containing multiple games - extract and process individually."""
    import os
    import tempfile
    import shutil

    from .archive import extract_from_archive
    from .upload import check_duplicate

    added = 0
    skipped = 0
    errors = []

    try:
        # Create temp directory for extraction
        extract_dir = tempfile.mkdtemp()

        try:
            for rom_info in rom_files:
                try:
                    # Extract individual file
                    extracted_path = os.path.join(
                        extract_dir, os.path.basename(rom_info.name)
                    )
                    extract_from_archive(temp_path, rom_info.name, extracted_path)

                    # Check for duplicate
                    extracted_filename = os.path.basename(rom_info.name)
                    if check_duplicate(extracted_filename, system):
                        os.remove(extracted_path)
                        skipped += 1
                        continue

                    # Process as regular file
                    result = _process_uploaded_file(
                        extracted_path,
                        extracted_filename,
                        system,
                        library_root,
                        job,
                        fetch_metadata=fetch_metadata,
                    )

                    if result["success"]:
                        added += result.get("added", 1)
                    else:
                        errors.append(result.get("error", "Unknown error"))

                except Exception as e:
                    errors.append(f"Failed to extract {rom_info.name}: {str(e)}")

        finally:
            # Clean up extraction directory
            shutil.rmtree(extract_dir, ignore_errors=True)

        # Remove original archive
        os.remove(temp_path)

        if errors:
            return {
                "success": added > 0,
                "added": added,
                "error": "; ".join(errors[:3]),
            }
        return {"success": True, "added": added}

    except Exception as e:
        logger.exception(f"Failed to process multi-game archive: {filename}")
        return {"success": False, "error": str(e)}


def _process_extracted_rom(
    archive_path: str,
    path_in_archive: str,
    system,
    library_root: str,
    job: UploadJob,
    crc32: str = "",
    fetch_metadata: bool = True,
) -> dict:
    """Process a ROM extracted from an archive with known system.

    This is used when we've identified the system for files inside an archive
    (via extension or hash lookup) and need to extract and process each file.
    The ROM is extracted next to the archive, inside the upload job's temp
    directory, so a killed worker leaves nothing outside it.

    Args:
        archive_path: Path to the archive file
        path_in_archive: Path of the ROM inside the archive
        system: The identified System object
        library_root: Library root path
        job: The UploadJob for tracking progress
        crc32: Pre-computed CRC32 from archive headers (optional)
        fetch_metadata: Auto-queue ScreenScraper metadata for new games

    Returns:
        Dict with success status and added count or error message.
    """
    import os
    import tempfile

    from .archive import extract_file_from_archive
    from .parser import parse_rom_filename
    from .scanner import get_or_create_rom_set
    from .upload import check_duplicate, ensure_destination_dir, move_uploaded_file

    try:
        filename = os.path.basename(path_in_archive)

        # Check for duplicate before extracting
        if check_duplicate(filename, system):
            job.games_skipped += 1
            job.save()
            return {"success": True, "added": 0, "skipped": 1}

        # Extract to a temp file, which the move consumes on success
        with tempfile.NamedTemporaryFile(
            delete=False, suffix=filename, dir=os.path.dirname(archive_path)
        ) as tmp:
            temp_path = tmp.name
        try:
            extract_file_from_archive(archive_path, path_in_archive, temp_path)
            dest_dir = ensure_destination_dir(system.slug)
            dest_path = move_uploaded_file(temp_path, dest_dir, filename)
        finally:
            Path(temp_path).unlink(missing_ok=True)

        # Parse filename
        parsed = parse_rom_filename(filename, arcade=system.archive_as_rom)
        file_size = os.path.getsize(dest_path)

        # Use pre-computed CRC32 if available, otherwise compute
        if not crc32:
            from .scanner import rom_file_crc32

            crc32 = rom_file_crc32(system, dest_path)

        # Create DB records
        rom_set, followup_needed = get_or_create_rom_set(
            name=parsed["name"],
            system=system,
            region=parsed["region"],
            revision=parsed["revision"],
            source_path=os.path.dirname(dest_path),
            crc32=crc32,
        )

        ROM.objects.create(
            rom_set=rom_set,
            file_path=dest_path,
            file_name=os.path.basename(dest_path),
            file_size=file_size,
            crc32=crc32,
            tags=parsed.get("tags", []),
            rom_number=parsed.get("rom_number", ""),
            disc=parsed.get("disc"),
        )

        # Recalculate default ROMSet now that a ROM exists
        from library.romset_scoring import recalculate_default_romset

        recalculate_default_romset(rom_set.game)
        if followup_needed:
            queue_game_followup(
                rom_set.game, use_hasheous=True, fetch_metadata=fetch_metadata
            )

        job.games_added += 1
        job.save()

        return {"success": True, "added": 1}

    except Exception as e:
        logger.exception(f"Failed to extract ROM from archive: {path_in_archive}")
        job.games_failed += 1
        job.save()
        return {"success": False, "error": str(e)}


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

        # Check if there's already an active scan for this path
        active_scan = ScanJob.objects.filter(
            path=scan_path.path,
            status__in=[ScanJob.STATUS_PENDING, ScanJob.STATUS_RUNNING],
        ).exists()

        if active_scan:
            logger.debug(
                f"Skipping scheduled scan for {scan_path.path}: scan already active"
            )
            continue

        # Create ScanJob and enqueue task
        scan_job = ScanJob.objects.create(
            path=scan_path.path,
            use_hasheous=scan_path.use_hasheous,
            fetch_metadata=scan_path.fetch_metadata,
            task_id=None,
        )

        # Use same priority as user-initiated scans
        enqueue_job(
            scan_job,
            run_scan.configure(priority=PRIORITY_LOW),
            scan_job_id=scan_job.pk,
        )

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
    """Fail abandoned uploads and delete upload temp files nothing needs."""
    from .upload import sweep_upload_temp_dirs

    removed = sweep_upload_temp_dirs()
    if removed:
        logger.info(f"Removed {removed} upload temp director(ies)")
    return {"removed": removed}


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
        job.total_images = len(files)
        job.save()

        processed = skipped = failed = 0
        errors = []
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
                            error = delete_downloaded_image(file_path)
            else:
                if action == ImageMigrationJob.ACTION_DELETE:
                    error = delete_downloaded_image(file_path)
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
                ImageMigrationJob.objects.filter(pk=migration_job_id).update(
                    processed_images=processed,
                    skipped_images=skipped,
                    failed_images=failed,
                )

        # Update final status
        job.processed_images = processed
        job.skipped_images = skipped
        job.failed_images = failed
        job.errors = errors[:50]  # Limit stored errors
        job.status = (
            ImageMigrationJob.STATUS_FAILED
            if failed
            else ImageMigrationJob.STATUS_COMPLETED
        )
        job.error_message = (
            f"{failed} metadata file(s) could not be processed. " + errors[0]
            if failed
            else ""
        )
        job.completed_at = timezone.now()
        job.save()

        return {
            "action": action,
            "processed": processed,
            "skipped": skipped,
            "failed": failed,
        }

    except JobAborted:
        job.status = ImageMigrationJob.STATUS_FAILED
        job.error_message = "Job was cancelled"
        job.completed_at = timezone.now()
        job.save()
        raise
    except Exception as e:
        logger.exception(f"Image migration job {migration_job_id} failed")
        job.status = ImageMigrationJob.STATUS_FAILED
        job.error_message = str(e)
        job.completed_at = timezone.now()
        job.save()
        raise
