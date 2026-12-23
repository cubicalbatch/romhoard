"""Metadata management views."""

import os
from pathlib import Path

from django.contrib import messages
from django.db import transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from procrastinate.contrib.django import app as procrastinate_app

from ..metadata.screenscraper import (
    clear_credentials_valid,
    get_credentials_valid,
    get_quota_usage,
    screenscraper_available,
    set_credentials_valid,
    validate_credentials,
)
from ..models import (
    Game,
    ImageMigrationJob,
    MetadataBatch,
    MetadataJob,
    Setting,
    System,
    SystemMetadataJob,
)
from ..queues import PRIORITY_HIGH, enqueue_job
from ._common import fetch_metadata_now, parse_screenscraper_id, save_library_root


def metadata_page(request):
    """Metadata management page with settings and job history."""
    # Clear collection context when viewing metadata page
    request.session.pop("from_collection", None)

    if request.method == "POST":
        if "save_screenscraper_credentials" in request.POST:
            _save_credentials(request)
        elif "save_media_settings" in request.POST:
            Setting.set(
                "metadata_download_mix", request.POST.get("download_mix") == "1"
            )
        elif "save_image_settings" in request.POST:
            return _change_image_storage(request)
        elif "save_library_settings" in request.POST:
            save_library_root(request)
        return redirect("library:metadata")

    return _render_metadata_page(request)


def _save_credentials(request) -> None:
    """Save the ScreenScraper login, then verify it; blank fields clear it."""
    username = request.POST.get("screenscraper_username", "").strip()
    password = request.POST.get("screenscraper_password", "").strip()

    if not username and not password:
        # Fall back to the environment variables
        Setting.objects.filter(
            key__in=["screenscraper_username", "screenscraper_password"]
        ).delete()
        clear_credentials_valid()
        return

    # The form shows a saved password as "Leave blank to keep current"
    if not username or not (password or Setting.get("screenscraper_password")):
        messages.error(request, "Enter both your ScreenScraper username and password.")
        return

    Setting.set("screenscraper_username", username)
    if password:
        Setting.set("screenscraper_password", password)
    clear_credentials_valid()  # It described the previous login
    _verify_credentials(request)


def _verify_credentials(request) -> None:
    """Check the saved ScreenScraper login, store the verdict and flash it.

    When ScreenScraper cannot answer (paused, down) the stored status stays.
    """
    is_valid, error = validate_credentials()
    if is_valid is None:
        messages.warning(request, f"{error}; credentials not verified.")
        return

    set_credentials_valid(is_valid)
    if is_valid:
        messages.success(request, "ScreenScraper credentials verified.")
    else:
        messages.error(request, f"ScreenScraper credentials appear invalid: {error}")


def _change_image_storage(request):
    """Change the metadata storage path, migrating the files already stored.

    Stored files need a decision (move, delete or orphan), so the page is first
    rendered again with a modal asking for `image_action`.
    """
    from ..image_utils import (
        _get_images_dir,
        get_downloaded_images_stats,
        get_image_storage_path,
    )
    from ..metadata_storage import validate_storage_move
    from ..tasks import run_image_migration

    new_image_path = request.POST.get("image_path", "").strip()
    image_action = request.POST.get("image_action", "")
    if image_action == "cancel":
        return redirect("library:metadata")
    if _active_migration_jobs().exists():
        messages.error(request, "Wait for the current metadata migration to finish.")
        return redirect("library:metadata")
    if image_action and image_action not in {"move", "delete", "orphan"}:
        messages.error(request, "Choose a valid metadata migration action.")
        return redirect("library:metadata")

    old_base = get_image_storage_path().resolve()
    new_base = Path(new_image_path) if new_image_path else _get_images_dir()
    if not new_base.is_absolute():
        messages.error(request, "Metadata storage requires an absolute path.")
        return redirect("library:metadata")
    new_base = new_base.resolve()
    if old_base != new_base:
        try:
            validate_storage_move(old_base, new_base)
            if new_base.exists() and not new_base.is_dir():
                raise ValueError("Metadata storage must be a directory.")
            stats = get_downloaded_images_stats(old_base, new_base)
        except (OSError, ValueError) as e:
            messages.error(request, f"Cannot change metadata storage: {e}")
            return redirect("library:metadata")
        if stats["count"] > 0:
            if not image_action:
                return _render_metadata_page(
                    request,
                    image_path=new_image_path,
                    show_migration_modal=True,
                    migration_stats=stats,
                    migration_old_path=str(old_base),
                    migration_new_path=str(new_base),
                )
            # The path must not change without the job that moves the files
            with transaction.atomic():
                job = ImageMigrationJob.objects.create(
                    action=image_action,
                    old_path=str(old_base),
                    new_path=str(new_base),
                    total_images=stats["count"],
                )
                Setting.set("metadata_image_path", new_image_path)
                enqueue_job(job, run_image_migration, migration_job_id=job.pk)
            return redirect("library:metadata")
    Setting.set("metadata_image_path", new_image_path)
    return redirect("library:metadata")


def _active_batches():
    """Batches still queueing or fetching."""
    return MetadataBatch.objects.filter(
        status__in=[
            MetadataBatch.STATUS_QUEUING,
            MetadataBatch.STATUS_PENDING,
            MetadataBatch.STATUS_RUNNING,
        ]
    )


def _recent_batches():
    """The last batches that ended, however they did."""
    return MetadataBatch.objects.filter(
        status__in=[
            MetadataBatch.STATUS_COMPLETED,
            MetadataBatch.STATUS_FAILED,
            MetadataBatch.STATUS_CANCELLED,
        ]
    )[:5]


def _active_migration_jobs():
    """Image migrations waiting or running; there is at most one."""
    return ImageMigrationJob.objects.filter(
        status__in=[ImageMigrationJob.STATUS_PENDING, ImageMigrationJob.STATUS_RUNNING]
    )


def _migration_context() -> dict:
    """The image migration in progress and the last one that ended."""
    return {
        "active_migration_job": _active_migration_jobs().first(),
        "recent_migration_job": ImageMigrationJob.objects.filter(
            status__in=[
                ImageMigrationJob.STATUS_COMPLETED,
                ImageMigrationJob.STATUS_FAILED,
            ]
        ).first(),
    }


def _coverage_counts(prefix: str = "") -> dict[str, Count]:
    """Aggregates counting all, matched and unmatchable games.

    Args:
        prefix: Lookup path from the queried model to Game: "" for Game,
            "games__" for System.
    """
    missing = Q(**{f"{prefix}metadata_updated_at__isnull": True})
    games = f"{prefix}pk"
    return {
        "total": Count(games),
        "with_metadata": Count(
            games, filter=Q(**{f"{prefix}metadata_updated_at__isnull": False})
        ),
        "match_failed": Count(
            games, filter=missing & Q(**{f"{prefix}metadata_match_failed": True})
        ),
    }


def _coverage_percentages(
    total: int, with_metadata: int, match_failed: int
) -> tuple[int, int]:
    """Matched and failed shares of the three-state coverage bar."""
    if not total:
        return 100, 0
    matched = int(with_metadata / total * 100)
    if with_metadata + match_failed == total:
        return matched, 100 - matched  # Rounding must not leave a gap
    return matched, int(match_failed / total * 100)


def _system_coverage(active_slugs: set[str]) -> list[dict]:
    """Metadata coverage per system, the most incomplete first.

    Args:
        active_slugs: Systems a batch is fetching metadata for
    """
    systems = (
        System.objects.exclude(screenscraper_ids=[])
        .annotate(**_coverage_counts("games__"))
        .filter(total__gt=0)
        .order_by("name")
    )
    stats = []
    for system in systems:
        counts = (system.total, system.with_metadata, system.match_failed)
        percentage, failed_percentage = _coverage_percentages(*counts)
        stats.append(
            {
                "system": system,
                "total": system.total,
                "with_metadata": system.with_metadata,
                "match_failed": system.match_failed,
                "not_tried": system.total - system.with_metadata - system.match_failed,
                "percentage": percentage,
                "failed_percentage": failed_percentage,
                "is_complete": system.with_metadata == system.total,
                "has_active_batch": system.slug in active_slugs,
            }
        )
    stats.sort(
        key=lambda item: (item["is_complete"], item["with_metadata"] - item["total"])
    )
    return stats


def _render_metadata_page(request, **overrides):
    """Render the metadata page.

    Args:
        request: Current request
        **overrides: Context replacing the saved state: the path being entered
            and the migration modal asking what to do with the stored files
    """
    from ..image_utils import get_image_storage_path, validate_metadata_path
    from ..romset_scoring import get_all_known_regions, get_region_priorities

    screenscraper_configured = screenscraper_available()
    db_username = Setting.get("screenscraper_username")

    effective_metadata_path = str(get_image_storage_path())
    metadata_path_valid, metadata_path_status = validate_metadata_path(
        effective_metadata_path
    )

    # An empty slug is an "all systems" batch
    active_batches = _active_batches()
    active_batch_slugs = {batch.system_slug for batch in active_batches}

    coverage = Game.objects.aggregate(**_coverage_counts())
    coverage_percentage, failed_percentage = _coverage_percentages(**coverage)

    # Region preferences for default ROM selection
    priorities = get_region_priorities()
    region_order = sorted(
        get_all_known_regions(),
        key=lambda region: priorities.get(region, 200),
        reverse=True,
    )

    context = {
        "screenscraper_username": db_username
        or os.environ.get("SCREENSCRAPER_USER", ""),
        "screenscraper_configured": screenscraper_configured,
        "screenscraper_from_db": bool(db_username),
        "screenscraper_credentials_valid": (
            get_credentials_valid() if screenscraper_configured else None
        ),
        "quota_usage": get_quota_usage(),
        "image_path": Setting.get("metadata_image_path", ""),
        "download_mix": Setting.get("metadata_download_mix", True),
        "effective_metadata_path": effective_metadata_path,
        "metadata_path_valid": metadata_path_valid,
        "metadata_path_status": metadata_path_status,
        "library_root": Setting.get("library_root", ""),
        "total_games": coverage["total"],
        "games_with_metadata": coverage["with_metadata"],
        "games_match_failed": coverage["match_failed"],
        "games_not_tried": coverage["total"]
        - coverage["with_metadata"]
        - coverage["match_failed"],
        "coverage_percentage": coverage_percentage,
        "failed_percentage": failed_percentage,
        "systems_with_stats": _system_coverage(active_batch_slugs),
        "active_batches": active_batches,
        "recent_batches": _recent_batches(),
        "fetching_all": "" in active_batch_slugs,
        "region_order": region_order,
        **_migration_context(),
        **overrides,
    }
    return render(request, "library/metadata.html", context)


def image_migration_status(request):
    """HTMX endpoint to poll image migration job status."""
    return render(
        request, "library/_image_migration_status.html", _migration_context()
    )


@require_POST
def start_metadata_job(request):
    """Start metadata fetch jobs for games without metadata."""
    from ..tasks import queue_metadata_batch

    # The task creates the jobs: it runs fast, at high priority
    with transaction.atomic():
        batch = MetadataBatch.objects.create(
            system_slug=request.POST.get("system_slug", "").strip(),
            status=MetadataBatch.STATUS_QUEUING,
        )
        enqueue_job(
            batch,
            queue_metadata_batch.configure(priority=PRIORITY_HIGH),
            batch_id=batch.pk,
            force_failed=request.POST.get("force_failed") == "1",
        )

    return redirect("library:metadata")


def metadata_status(request):
    """HTMX endpoint to poll metadata batch status.

    Query parameters:
        type: "recent" for the batches that ended, else the active ones
    """
    if request.GET.get("type") == "recent":
        return render(
            request,
            "library/_recent_batches_status.html",
            {"recent_batches": _recent_batches()},
        )
    return render(
        request,
        "library/_active_batches_status.html",
        {"active_batches": _active_batches()},
    )


@require_POST
def clear_screenscraper_pause(request):
    """Clear the ScreenScraper rate limit pause to resume API calls early."""
    from ..metadata.screenscraper import clear_pause

    clear_pause()
    messages.success(request, "ScreenScraper API calls resumed.")
    return redirect("library:metadata")


@require_POST
def revalidate_screenscraper(request):
    """Re-validate ScreenScraper credentials."""
    if screenscraper_available():
        _verify_credentials(request)
    else:
        messages.warning(request, "No ScreenScraper credentials configured.")
    return redirect("library:metadata")


@require_POST
def cancel_metadata_batch(request, batch_id):
    """Cancel all pending jobs in a metadata batch."""
    batch = get_object_or_404(MetadataBatch, pk=batch_id)

    # Mark the batch first: a producer still queueing stops, and any job it
    # creates meanwhile aborts when a worker picks it up.
    batch.status = MetadataBatch.STATUS_CANCELLED
    batch.completed_at = timezone.now()
    batch.save()

    # Cancel pending jobs in Procrastinate and mark in Django
    pending_jobs = batch.jobs.filter(status=MetadataJob.STATUS_PENDING)
    for job in pending_jobs:
        try:
            procrastinate_app.job_manager.cancel_job_by_id(int(job.task_id), abort=True)
        except (ValueError, Exception):
            pass  # Job may have already started or finished

    # Mark all pending jobs as cancelled in Django
    pending_jobs.update(
        status=MetadataJob.STATUS_CANCELLED,
        completed_at=timezone.now(),
    )

    # Also try to abort any running jobs
    running_jobs = batch.jobs.filter(status=MetadataJob.STATUS_RUNNING)
    for job in running_jobs:
        try:
            procrastinate_app.job_manager.cancel_job_by_id(int(job.task_id), abort=True)
        except (ValueError, Exception):
            pass  # Job may have already finished

    return redirect("library:metadata")


@require_POST
def fetch_system_metadata(request):
    """Start background system metadata fetch job."""
    from ..queues import PRIORITY_NORMAL
    from ..tasks import run_system_metadata_fetch

    with transaction.atomic():
        job = SystemMetadataJob.objects.create(task_id=None)
        enqueue_job(
            job,
            run_system_metadata_fetch.configure(priority=PRIORITY_NORMAL),
            job_id=job.pk,
        )

    return redirect("library:metadata")


def system_metadata_status(request):
    """HTMX endpoint to poll system metadata job status."""
    active_jobs = SystemMetadataJob.objects.filter(
        status__in=[SystemMetadataJob.STATUS_PENDING, SystemMetadataJob.STATUS_RUNNING]
    )
    recent_jobs = SystemMetadataJob.objects.filter(
        status__in=[
            SystemMetadataJob.STATUS_COMPLETED,
            SystemMetadataJob.STATUS_FAILED,
            SystemMetadataJob.STATUS_CANCELLED,
        ]
    ).order_by("-completed_at")[:3]

    context = {"active_jobs": active_jobs, "recent_jobs": recent_jobs}
    return render(request, "library/_system_metadata_status.html", context)


@require_POST
def cancel_system_metadata_job(request, job_id):
    """Cancel a system metadata fetch job."""
    job = get_object_or_404(SystemMetadataJob, pk=job_id)

    if job.status in [
        SystemMetadataJob.STATUS_PENDING,
        SystemMetadataJob.STATUS_RUNNING,
    ]:
        # Cancel in Procrastinate
        try:
            procrastinate_app.job_manager.cancel_job_by_id(int(job.task_id), abort=True)
        except (ValueError, Exception):
            pass  # Job may have already finished

        # Update Django model
        job.status = SystemMetadataJob.STATUS_CANCELLED
        job.completed_at = timezone.now()
        job.save()

    return redirect("library:metadata")


@require_POST
def fetch_game_metadata(request, pk):
    """Fetch (or refresh) metadata for a single game."""
    game = get_object_or_404(Game, pk=pk)
    job = fetch_metadata_now(game)

    # Return partial for HTMX requests
    if request.headers.get("HX-Request"):
        return render(
            request, "library/_game_fetch_status.html", {"game": game, "job": job}
        )

    # Redirect to game detail page for regular form submissions
    return redirect("library:game_detail", pk=pk)


def games_missing_metadata(request, system_slug):
    """HTMX endpoint to load games missing metadata for a system."""
    system = get_object_or_404(System, slug=system_slug)
    games = Game.objects.filter(
        system=system, metadata_updated_at__isnull=True
    ).order_by("name")[:20]
    total_missing = Game.objects.filter(
        system=system, metadata_updated_at__isnull=True
    ).count()
    return render(
        request,
        "library/_games_missing_list.html",
        {
            "games": games,
            "system": system,
            "total_missing": total_missing,
            "showing": min(20, total_missing),
        },
    )


@require_POST
def hash_lookup(request, pk):
    """Trigger hash-based ROM identification for a single game."""
    from ..tasks import run_hash_lookup

    game = get_object_or_404(Game, pk=pk)

    # Enqueue task with high priority (user is viewing this game)
    run_hash_lookup.configure(priority=PRIORITY_HIGH).defer(game_id=game.pk)

    # Redirect to game detail page
    return redirect("library:game_detail", pk=pk)


@require_POST
def set_screenscraper_id(request, pk):
    """Set the ScreenScraper ID for a game manually.

    POST params:
        screenscraper_id: The ScreenScraper game ID (integer or empty to clear)
        fetch_metadata: Optional, if "1" triggers immediate metadata fetch
        inline: "1" from the compact form in the missing games list

    An invalid ID answers 200 with `error`: HTMX does not swap 4xx responses.
    """
    game = get_object_or_404(Game, pk=pk)
    error = ""
    fetch_triggered = False

    try:
        game.screenscraper_id = parse_screenscraper_id(
            request.POST.get("screenscraper_id", "")
        )
    except ValueError as e:
        error = str(e)
    else:
        update_fields = ["screenscraper_id", "updated_at"]
        # Hub cleanup deletes collection placeholders: one the user identified
        # here is theirs now.
        if game.name_source == Game.SOURCE_COLLECTION:
            game.name_source = Game.SOURCE_MANUAL
            update_fields.append("name_source")
        game.save(update_fields=update_fields)
        if game.screenscraper_id and request.POST.get("fetch_metadata") == "1":
            fetch_metadata_now(game)
            fetch_triggered = True

    # Return partial for HTMX requests
    if request.headers.get("HX-Request"):
        return render(
            request,
            "library/_screenscraper_id_input.html",
            {
                "game": game,
                "saved": not error,
                "error": error,
                "fetch_triggered": fetch_triggered,
                "inline": request.POST.get("inline") == "1",
            },
        )

    if error:
        messages.error(request, error)
    return redirect("library:game_detail", pk=pk)


@require_POST
def save_region_preferences(request):
    """Save region preference order and trigger recalculation."""
    from ..queues import PRIORITY_LOW
    from ..tasks import recalculate_all_default_romsets

    region_order = request.POST.getlist("region_order[]")
    if region_order:
        Setting.set("region_priorities", region_order)
        recalculate_all_default_romsets.configure(priority=PRIORITY_LOW).defer()
        messages.success(
            request,
            "Region preferences saved. Default ROMs are being recalculated in the background.",
        )
    return redirect("library:metadata")
