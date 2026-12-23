"""Background tasks for romcollections using Procrastinate task queue."""

import json
import logging
import os
import tempfile
import time
import uuid
import zipfile
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from procrastinate.contrib.django import app

from library.queues import PRIORITY_LOW, QUEUE_BACKGROUND, QUEUE_USER_ACTIONS, enqueue_job
from library.slugs import sanitize_filename

from .cover_utils import (
    atomic_write_bytes,
    create_collage_cover,
    get_collection_cover_path,
    get_sample_game_images,
    resize_cover_image,
)
from .models import Collection, CoverJob, ExportJob
from .search import prefetch_matched_games_for_entries
from .serializers import export_collection as serialize_export

logger = logging.getLogger(__name__)


def _get_exports_dir() -> Path:
    """Get directory for storing collection exports.

    Uses the same location as images but in an 'exports' subdirectory.
    Falls back to BASE_DIR/data/exports if no image storage is configured.

    Returns:
        Path to the exports directory
    """
    # Check dedicated image storage path first
    image_path = getattr(settings, "IMAGE_STORAGE_PATH", None)
    if image_path:
        return Path(image_path) / "exports"
    # Fallback to ROM library root
    library_root = getattr(settings, "ROM_LIBRARY_ROOT", None)
    if library_root:
        return Path(library_root) / "exports"
    if settings.MEDIA_ROOT:
        return Path(settings.MEDIA_ROOT) / "exports"
    # Default to data/exports/ in the project directory
    return settings.BASE_DIR / "data" / "exports"


def get_cover_upload_dir() -> Path:
    """Return the dedicated directory for temporary cover upload files.

    ``CoverJob.upload_path`` records each file, so ``cleanup_old_cover_jobs``
    can sweep the ones killed workers left behind.
    """
    upload_dir = Path(tempfile.gettempdir()) / "romhoard_cover_uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    return upload_dir


def export_game_metadata(game) -> dict:
    """Export game metadata to a dictionary.

    Uses ``game.genres.all()`` so prefetched genres do not issue extra queries.

    Args:
        game: Game instance

    Returns:
        Dictionary with game metadata
    """
    return {
        "name": game.name,
        "system_slug": game.system.slug,
        "screenscraper_id": game.screenscraper_id,
        "description": game.description,
        "genres": [genre.name for genre in game.genres.all()],
        "release_date": game.release_date.isoformat() if game.release_date else None,
        "developer": game.developer,
        "publisher": game.publisher,
        "players": game.players,
        "rating": game.rating,
        "rating_source": game.rating_source,
    }


def write_collection_export_zip(
    collection: Collection,
    dest_path: Path,
    *,
    include_images: bool = True,
    on_totals: Callable[[int, int], None] | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> dict[str, int]:
    """Write a collection export ZIP atomically to ``dest_path``.

    Shared by ``create_collection_export`` and the ``export_collections``
    management command. Uses bulk-prefetched games/images/genres, disambiguates
    duplicate image types per game (``screenshot.png``, ``screenshot_2.png``),
    and writes via a sibling temp file + ``os.replace()``.

    Args:
        collection: Collection to export.
        dest_path: Final path for the ZIP archive.
        include_images: When True, include ``games/*.json`` and ``images/*``.
        on_totals: Optional callback ``(entries_total, images_total)``.
        on_progress: Optional callback ``(entries_processed, images_processed, current_game)``.

    Returns:
        Dict with ``games_exported`` and ``images_exported`` counts.
    """
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    matched_games: list = []
    total_images = 0
    if include_images:
        entries_list = list(collection.entries.all().order_by("position"))
        matched_map = prefetch_matched_games_for_entries(
            entries_list, prefetch_images=True, prefetch_genres=True
        )
        seen_game_pks: set[int] = set()
        for entry in entries_list:
            game = matched_map.get((entry.game_name.lower(), entry.system_slug))
            if game and game.pk not in seen_game_pks:
                seen_game_pks.add(game.pk)
                game_imgs = list(game.images.all())
                matched_games.append((game, game_imgs))
                total_images += len(game_imgs)

    if on_totals is not None:
        on_totals(len(matched_games), total_images)

    # Not NamedTemporaryFile: its 0600 mode would carry over to dest_path.
    tmp_path = dest_path.with_name(f".tmp-{uuid.uuid4().hex}.zip")
    entries_processed = 0
    images_processed = 0
    games_exported = 0
    images_exported = 0

    try:
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zipf:
            # Add collection.json
            collection_data = serialize_export(collection)
            zipf.writestr(
                "collection.json",
                json.dumps(collection_data, indent=2, ensure_ascii=False),
            )

            # Add collection cover image if exists
            if (
                collection.has_cover
                and collection.cover_image_path
                and os.path.exists(collection.cover_image_path)
            ):
                try:
                    ext = Path(collection.cover_image_path).suffix.lower() or ".png"
                    zipf.write(collection.cover_image_path, f"cover{ext}")
                except (IOError, OSError) as e:
                    logger.warning(f"Failed to add cover image: {e}")

            if include_images:
                written_members: set[str] = set()
                for game, game_imgs in matched_games:
                    if on_progress is not None:
                        on_progress(entries_processed, images_processed, game.name)

                    safe_name = sanitize_filename(f"{game.name}_{game.system.slug}")

                    metadata = export_game_metadata(game)
                    meta_member = f"games/{safe_name}.json"
                    if meta_member not in written_members:
                        zipf.writestr(
                            meta_member,
                            json.dumps(metadata, indent=2, ensure_ascii=False),
                        )
                        written_members.add(meta_member)

                    entries_processed += 1
                    games_exported += 1

                    # Disambiguate multiple images of the same image_type per game
                    type_counts: dict[str, int] = {}
                    for image in game_imgs:
                        if image.file_path and os.path.exists(image.file_path):
                            try:
                                ext = Path(image.file_path).suffix.lower() or ".png"
                                base_type = image.image_type or "unknown"
                                count = type_counts.get(base_type, 0) + 1
                                type_counts[base_type] = count
                                stem = (
                                    base_type if count == 1 else f"{base_type}_{count}"
                                )
                                image_path = f"images/{safe_name}/{stem}{ext}"
                                while image_path in written_members:
                                    count += 1
                                    type_counts[base_type] = count
                                    image_path = (
                                        f"images/{safe_name}/{base_type}_{count}{ext}"
                                    )

                                zipf.write(image.file_path, image_path)
                                written_members.add(image_path)
                                images_exported += 1
                            except (IOError, OSError) as e:
                                logger.warning(
                                    f"Failed to add image {image.file_path}: {e}"
                                )

                        images_processed += 1
                        if on_progress is not None:
                            on_progress(entries_processed, images_processed, game.name)

        os.replace(tmp_path, dest_path)
        return {
            "games_exported": games_exported,
            "images_exported": images_exported,
        }
    finally:
        tmp_path.unlink(missing_ok=True)


@app.task(queue=QUEUE_USER_ACTIONS)
def create_collection_export(export_job_id: int) -> dict:
    """Background task to create a collection export ZIP with images.

    Creates a ZIP file containing:
    - collection.json: The standard collection export
    - games/: Folder with metadata JSON for each matched game
    - images/: Folder with all game images organized by game name

    Args:
        export_job_id: ID of ExportJob to process

    Returns:
        Dict with export results
    """
    try:
        job = ExportJob.objects.select_related("collection").get(pk=export_job_id)
    except ExportJob.DoesNotExist:
        logger.warning(f"ExportJob {export_job_id} not found (may have been deleted)")
        return {"error": "Job not found"}

    job.status = ExportJob.STATUS_RUNNING
    job.save(update_fields=["status"])

    def on_totals(entries_total: int, images_total: int) -> None:
        job.entries_total = entries_total
        job.images_total = images_total
        ExportJob.objects.filter(pk=export_job_id).update(
            entries_total=entries_total,
            images_total=images_total,
        )

    def on_progress(
        entries_processed: int, images_processed: int, current_game: str
    ) -> None:
        job.entries_processed = entries_processed
        job.images_processed = images_processed
        job.current_game = current_game[:255]
        ExportJob.objects.filter(pk=export_job_id).update(
            entries_processed=entries_processed,
            images_processed=images_processed,
            current_game=job.current_game,
        )

    try:
        collection = job.collection
        exports_dir = _get_exports_dir()
        collection_export_dir = exports_dir / str(collection.pk)
        collection_export_dir.mkdir(parents=True, exist_ok=True)

        # Each job owns its file, so concurrent exports cannot truncate or move
        # one another's archive.
        final_zip_path = collection_export_dir / f"export-{job.pk}.zip"

        counts = write_collection_export_zip(
            collection,
            final_zip_path,
            include_images=True,
            on_totals=on_totals,
            on_progress=on_progress,
        )

        # Complete the job
        job.status = ExportJob.STATUS_COMPLETED
        job.file_path = str(final_zip_path)
        job.file_name = f"{collection.slug}_with_images.zip"
        job.file_size = final_zip_path.stat().st_size
        job.games_exported = counts["games_exported"]
        job.images_exported = counts["images_exported"]
        job.completed_at = timezone.now()
        job.save()

        # Preserve the previous usable export until the replacement is
        # complete. Never delete a newer job that finished ahead of us.
        old_jobs = ExportJob.objects.filter(
            collection=collection,
            status=ExportJob.STATUS_COMPLETED,
            created_at__lt=job.created_at,
        )
        for old_job in old_jobs:
            shared_file = (
                ExportJob.objects.filter(file_path=old_job.file_path)
                .exclude(pk=old_job.pk)
                .exists()
            )
            if (
                old_job.file_path
                and old_job.file_path != str(final_zip_path)
                and not shared_file
            ):
                try:
                    Path(old_job.file_path).unlink(missing_ok=True)
                except OSError:
                    logger.warning(
                        "Could not remove old export %s", old_job.file_path
                    )
            old_job.delete()

        return {
            "games_exported": job.games_exported,
            "images_exported": job.images_exported,
            "file_size": job.file_size,
        }

    except Exception as e:
        job.status = ExportJob.STATUS_FAILED
        job.error = str(e)
        job.completed_at = timezone.now()
        job.save(update_fields=["status", "error", "completed_at"])
        logger.exception(f"Export job {export_job_id} failed")
        raise


def _commit_cover_if_current(
    job: CoverJob,
    cover_data: bytes,
    *,
    source: str,
    generation_type: str | None = None,
) -> Path | None:
    """Atomically write ``cover.png`` and complete ``job`` if not superseded.

    Acquires a row lock on the owning ``Collection`` and verifies that ``job``
    is still ``STATUS_RUNNING`` and no newer active or completed ``CoverJob``
    exists for the collection before replacing ``cover.png``.

    Returns:
        Path to written ``cover.png``, or ``None`` if the job was cancelled or
        superseded.
    """
    with transaction.atomic():
        locked_collection = Collection.objects.select_for_update().get(
            pk=job.collection_id
        )
        still_running = CoverJob.objects.filter(
            pk=job.pk, status=CoverJob.STATUS_RUNNING
        ).exists()
        superseded = CoverJob.objects.filter(
            collection=locked_collection,
            pk__gt=job.pk,
            status__in=[
                CoverJob.STATUS_PENDING,
                CoverJob.STATUS_RUNNING,
                CoverJob.STATUS_COMPLETED,
            ],
        ).exists()
        if not still_running or superseded:
            if still_running:
                CoverJob.objects.filter(pk=job.pk).update(
                    status=CoverJob.STATUS_FAILED,
                    error="Superseded by newer cover job",
                    completed_at=timezone.now(),
                )
            logger.info(
                f"Skipping cover write for cancelled/superseded CoverJob {job.pk}"
            )
            return None

        cover_path = get_collection_cover_path(
            locked_collection.slug, collection_id=locked_collection.pk
        )
        atomic_write_bytes(cover_path, cover_data)

        locked_collection.set_cover(
            path=str(cover_path),
            source=source,
            generation_type=generation_type,
        )

        CoverJob.objects.filter(pk=job.pk).update(
            status=CoverJob.STATUS_COMPLETED,
            completed_at=timezone.now(),
        )
        return cover_path


@app.task(queue=QUEUE_USER_ACTIONS)
def process_cover_upload(cover_job_id: int) -> dict:
    """Process an uploaded cover image.

    Atomically claims a pending ``CoverJob``, resizes the uploaded image,
    writes ``cover.png`` atomically if no newer job superseded it, and always
    cleans up the temporary upload file.

    Args:
        cover_job_id: ID of CoverJob to process

    Returns:
        Dict with processing results
    """
    claimed = CoverJob.objects.filter(
        pk=cover_job_id, status=CoverJob.STATUS_PENDING
    ).update(status=CoverJob.STATUS_RUNNING)
    if claimed == 0:
        existing = CoverJob.objects.filter(pk=cover_job_id).first()
        if existing and existing.status == CoverJob.STATUS_FAILED and existing.upload_path:
            Path(existing.upload_path).unlink(missing_ok=True)
        logger.info(
            f"CoverJob {cover_job_id} is not pending (missing, cancelled, or already claimed)"
        )
        return {"skipped": True}

    job = CoverJob.objects.select_related("collection").get(pk=cover_job_id)
    upload_path = job.upload_path

    try:
        collection = job.collection

        if not upload_path or not Path(upload_path).exists():
            raise FileNotFoundError(f"Upload file not found: {upload_path}")

        cover_data = resize_cover_image(upload_path)
        cover_path = _commit_cover_if_current(
            job, cover_data, source=Collection.COVER_SOURCE_UPLOADED
        )
        if cover_path is None:
            return {"skipped": True}

        logger.info(f"Cover upload processed for collection {collection.slug}")
        return {
            "collection_slug": collection.slug,
            "cover_path": str(cover_path),
        }

    except Exception as e:
        CoverJob.objects.filter(pk=job.pk, status=CoverJob.STATUS_RUNNING).update(
            status=CoverJob.STATUS_FAILED,
            error=str(e),
            completed_at=timezone.now(),
        )
        logger.exception(f"Cover upload job {cover_job_id} failed")
        raise

    finally:
        if upload_path:
            try:
                Path(upload_path).unlink(missing_ok=True)
            except OSError:
                pass


@app.task(queue=QUEUE_BACKGROUND)
def generate_collection_cover(cover_job_id: int) -> dict:
    """Generate a cover collage from game images.

    Atomically claims a pending ``CoverJob``, builds a collage from sample game
    images, and writes ``cover.png`` atomically if no newer job superseded it.

    Args:
        cover_job_id: ID of CoverJob to process

    Returns:
        Dict with generation results
    """
    claimed = CoverJob.objects.filter(
        pk=cover_job_id, status=CoverJob.STATUS_PENDING
    ).update(status=CoverJob.STATUS_RUNNING)
    if claimed == 0:
        logger.info(
            f"CoverJob {cover_job_id} is not pending (missing, cancelled, or already claimed)"
        )
        return {"skipped": True}

    job = CoverJob.objects.select_related("collection").get(pk=cover_job_id)

    try:
        collection = job.collection
        image_type = job.image_type or Collection.COVER_TYPE_COVER

        game_images = get_sample_game_images(collection, image_type=image_type, limit=5)
        if not game_images:
            raise ValueError(f"No games with {image_type} images found in collection")

        cover_data = create_collage_cover(game_images)
        cover_path = _commit_cover_if_current(
            job,
            cover_data,
            source=Collection.COVER_SOURCE_GENERATED,
            generation_type=image_type,
        )
        if cover_path is None:
            return {"skipped": True}

        logger.info(
            f"Cover generated for collection {collection.slug} "
            f"using {len(game_images)} {image_type} images"
        )

        return {
            "collection_slug": collection.slug,
            "cover_path": str(cover_path),
            "images_used": len(game_images),
            "image_type": image_type,
        }

    except Exception as e:
        CoverJob.objects.filter(pk=job.pk, status=CoverJob.STATUS_RUNNING).update(
            status=CoverJob.STATUS_FAILED,
            error=str(e),
            completed_at=timezone.now(),
        )
        logger.exception(f"Cover generation job {cover_job_id} failed")
        raise


def maybe_generate_cover(collection: "Collection") -> "CoverJob | None":
    """Trigger cover generation for a collection if it has matched games with images.

    Creates the ``CoverJob`` and enqueues the Procrastinate task inside a single
    database transaction so enqueue failures never leave orphan PENDING jobs.

    Args:
        collection: Collection to generate cover for

    Returns:
        CoverJob if generation was queued, None otherwise
    """
    if collection.has_cover:
        return None

    sample_images = get_sample_game_images(collection, limit=1)
    if not sample_images:
        return None

    with transaction.atomic():
        locked_collection = Collection.objects.select_for_update().get(pk=collection.pk)

        if locked_collection.has_cover:
            return None

        existing_job = locked_collection.cover_jobs.filter(
            status__in=[CoverJob.STATUS_PENDING, CoverJob.STATUS_RUNNING]
        ).first()
        if existing_job:
            return None

        job = CoverJob.objects.create(
            collection=locked_collection,
            task_id=None,
            job_type=CoverJob.JOB_TYPE_GENERATE,
            image_type=Collection.COVER_TYPE_COVER,
        )
        enqueue_job(
            job,
            generate_collection_cover.configure(priority=PRIORITY_LOW),
            cover_job_id=job.pk,
        )

    return job


# Finished cover jobs are kept this long before the daily cleanup drops them.
COVER_JOB_RETENTION = timedelta(days=7)
# Younger upload files may belong to a CoverJob that is not committed yet.
COVER_UPLOAD_MIN_AGE_SECONDS = 3600


def sweep_cover_upload_temp_files() -> int:
    """Remove old cover upload temp files that no active CoverJob still needs.

    Returns:
        Number of orphaned files deleted.
    """
    active_paths = set(
        CoverJob.objects.filter(
            status__in=[CoverJob.STATUS_PENDING, CoverJob.STATUS_RUNNING]
        ).values_list("upload_path", flat=True)
    )
    cutoff = time.time() - COVER_UPLOAD_MIN_AGE_SECONDS
    removed = 0
    for path in get_cover_upload_dir().iterdir():
        try:
            if str(path) not in active_paths and path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            pass  # Already gone or not ours; the next sweep retries.
    return removed


@app.periodic(cron="30 3 * * *")
@app.task(queue=QUEUE_BACKGROUND, queueing_lock="cleanup_old_cover_jobs")
def cleanup_old_cover_jobs(timestamp: int) -> int:
    """Delete old finished cover jobs and sweep orphaned cover upload temp files.

    Runs daily.

    Args:
        timestamp: Scheduled run time (Unix seconds), passed by Procrastinate.

    Returns:
        Number of jobs deleted.
    """
    count, _ = CoverJob.objects.filter(
        status__in=[CoverJob.STATUS_COMPLETED, CoverJob.STATUS_FAILED],
        created_at__lt=timezone.now() - COVER_JOB_RETENTION,
    ).delete()

    swept = sweep_cover_upload_temp_files()

    if count:
        logger.info(f"Cleaned up {count} old cover jobs")
    if swept:
        logger.info(f"Swept {swept} orphaned cover upload temp file(s)")
    return count
