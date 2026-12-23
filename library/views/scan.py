"""ROM scanning views."""

import logging
import os

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.db.models import CharField, Exists, OuterRef, Q
from django.db.models.functions import Cast
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from procrastinate.contrib.django import app as procrastinate_app
from procrastinate.contrib.django.models import ProcrastinateJob

from ..metadata.screenscraper import screenscraper_available
from ..models import Game, GameImage, ROM, ROMSet, ScanJob, ScanPath
from ..queues import PRIORITY_LOW
from ..romset_scoring import recalculate_default_romset
from ..tasks import ACTIVE_SCAN_STATUSES, queue_path_scan
from ._common import OWNED_IMAGE_SOURCES, delete_images

logger = logging.getLogger(__name__)


def _get_path_counts(scan_path):
    """Get game, ROM, and image counts for a scan path.

    Args:
        scan_path: ScanPath instance

    Returns:
        dict with game_count, rom_count, image_count
    """
    base_path = scan_path.path
    if not base_path.endswith(os.sep):
        base_path = base_path + os.sep

    # Get ROMs under this path
    roms = ROM.objects.filter(
        Q(file_path__startswith=base_path) | Q(archive_path__startswith=base_path)
    )

    # Count unique games from ROMs
    game_count = roms.values("rom_set__game").distinct().count() if roms.exists() else 0
    rom_count = roms.count()

    # Count images that were scanned/uploaded from this path
    image_count = GameImage.objects.filter(
        Q(file_path__startswith=base_path),
        Q(source="scanned") | Q(source="uploaded"),
    ).count()

    return {
        "game_count": game_count,
        "rom_count": rom_count,
        "image_count": image_count,
    }


def _annotate_saved_paths_with_counts(saved_paths):
    """Annotate ScanPath queryset with game/ROM/image counts.

    Args:
        saved_paths: QuerySet or list of ScanPath instances

    Returns:
        List of ScanPath instances with count attributes added
    """
    paths_with_counts = []
    for scan_path in saved_paths:
        counts = _get_path_counts(scan_path)
        scan_path.game_count = counts["game_count"]
        scan_path.rom_count = counts["rom_count"]
        scan_path.image_count = counts["image_count"]
        paths_with_counts.append(scan_path)
    return paths_with_counts


def _render_saved_paths(request):
    """Render the saved paths section, swapped in after each change to a path."""
    context = {"saved_paths": _annotate_saved_paths_with_counts(ScanPath.objects.all())}
    return render(request, "library/_saved_paths.html", context)


def _scan_jobs_context() -> dict:
    """Active and recent scans, for the scan page and its status poll.

    Active scans are annotated with `cancelling`: the user asked the scan to
    stop and its worker has not stopped yet (Procrastinate's abort flag is set
    on the running job).
    """
    abort_requested = ProcrastinateJob.objects.annotate(
        id_text=Cast("id", CharField())
    ).filter(id_text=OuterRef("task_id"), status="doing", abort_requested=True)
    return {
        "active_jobs": ScanJob.objects.filter(status__in=ACTIVE_SCAN_STATUSES).annotate(
            cancelling=Exists(abort_requested)
        ),
        "recent_jobs": ScanJob.objects.filter(
            status__in=[
                ScanJob.STATUS_COMPLETED,
                ScanJob.STATUS_FAILED,
                ScanJob.STATUS_CANCELLED,
            ]
        )[:5],
    }


def _schedule_interval(request) -> str | None:
    """The posted schedule interval, or None when it is not a valid choice."""
    interval = request.POST.get("schedule_interval", ScanPath.SCHEDULE_DAILY)
    valid = {choice for choice, _ in ScanPath.SCHEDULE_CHOICES}
    return interval if interval in valid else None


def scan_form(request):
    """Form to trigger a ROM scan."""
    if request.method == "POST":
        error = _start_scan(request)
        if not error:
            # Redirect to same page to show in-progress scan
            return redirect("library:scan")
    else:
        error = None

    context = {
        "saved_paths": _annotate_saved_paths_with_counts(ScanPath.objects.all()),
        **_scan_jobs_context(),
        "default_path": getattr(settings, "ROM_LIBRARY_ROOT", ""),
        "screenscraper_configured": screenscraper_available(),
        "error": error,
    }
    return render(request, "library/scan.html", context)


def _start_scan(request) -> str | None:
    """Queue the scan the form asks for.

    Returns:
        An error message for the form, or None once the scan is queued.
    """
    path = request.POST.get("path", "").strip()
    if not path:
        return "Enter the path of a ROM directory."
    path = os.path.normpath(os.path.abspath(path))
    if not os.path.isdir(path):
        return f"Path does not exist or is not a directory: {path}"

    options = {
        "use_hasheous": request.POST.get("use_hasheous") == "on",
        "fetch_metadata": request.POST.get("fetch_metadata") == "on",
    }
    schedule_enabled = request.POST.get("schedule_enabled") == "on"
    schedule_interval = _schedule_interval(request)
    if schedule_enabled and schedule_interval is None:
        return "Choose a valid schedule interval."

    if schedule_enabled:
        # The scan saves the path when it ends; save its schedule now, so the
        # user sees it at once.
        ScanPath.objects.update_or_create(
            path=path,
            defaults={
                **options,
                "schedule_enabled": True,
                "schedule_interval": schedule_interval,
            },
        )

    # A path not saved yet scans with the options posted
    if queue_path_scan(ScanPath(path=path, **options), PRIORITY_LOW) is None:
        return "A scan of this path is already running."
    return None


@require_POST
def rescan_path(request, pk):
    """Rescan a saved path with its saved options."""
    scan_path = get_object_or_404(ScanPath, pk=pk)
    if queue_path_scan(scan_path, PRIORITY_LOW) is None:
        messages.info(request, "A scan of this path is already running.")
    return redirect("library:scan")


def _get_roms_under_path(base_path: str):
    """Get all ROMs under a scan path.

    Matches ROMs where file_path or archive_path starts with the base path.
    """
    # Ensure trailing separator for prefix matching
    if not base_path.endswith(os.sep):
        base_path = base_path + os.sep

    return ROM.objects.filter(
        Q(file_path__startswith=base_path) | Q(archive_path__startswith=base_path)
    )


def _count_orphans_for_deletion(roms_to_delete):
    """Count ROMSets and Games that would become orphaned if these ROMs are deleted.

    Returns:
        Tuple of (orphan_romset_count, orphan_game_count, orphan_game_pks)
    """
    # Materialize the affected ROMs once. Passing the lazy QuerySet into later
    # `pk__in` filters would re-run the (potentially expensive) path-prefix scan
    # on every iteration, and the old implementation ran an O(romsets^2) nest of
    # per-pair queries that hung scan paths with many ROMSets.
    rom_rows = list(roms_to_delete.values_list("pk", "rom_set_id"))
    if not rom_rows:
        return 0, 0, set()
    rom_pks = {rom_pk for rom_pk, _ in rom_rows}
    romset_ids = {romset_id for _, romset_id in rom_rows}

    # A ROMSet is orphaned if none of its ROMs survive the deletion.
    surviving_romset_ids = set(
        ROM.objects.filter(rom_set_id__in=romset_ids)
        .exclude(pk__in=rom_pks)
        .values_list("rom_set_id", flat=True)
    )
    orphan_romset_ids = romset_ids - surviving_romset_ids

    if not orphan_romset_ids:
        return len(orphan_romset_ids), 0, set()

    # A Game is orphaned only if every one of its ROMSets is orphaned, i.e. it
    # has no surviving ROM anywhere (including ROMSets untouched by this path).
    game_ids = set(
        ROMSet.objects.filter(pk__in=orphan_romset_ids).values_list(
            "game_id", flat=True
        )
    )
    surviving_game_ids = set(
        ROM.objects.filter(rom_set__game_id__in=game_ids)
        .exclude(pk__in=rom_pks)
        .values_list("rom_set__game_id", flat=True)
    )
    orphan_game_pks = game_ids - surviving_game_ids

    return len(orphan_romset_ids), len(orphan_game_pks), orphan_game_pks


def scan_path_delete_info(request, pk):
    """Return deletion counts for a scan path (for confirmation modal)."""
    scan_path = get_object_or_404(ScanPath, pk=pk)

    # Find ROMs under this path
    roms = _get_roms_under_path(scan_path.path)
    rom_count = roms.count()

    # Count orphans
    orphan_romsets, orphan_games, orphan_game_pks = _count_orphans_for_deletion(roms)

    # Only images RomHoard made are removed from disk with their game
    image_count = GameImage.objects.filter(
        game_id__in=orphan_game_pks, source__in=OWNED_IMAGE_SOURCES
    ).count()

    context = {
        "scan_path": scan_path,
        "rom_count": rom_count,
        "romset_count": orphan_romsets,
        "game_count": orphan_games,
        "image_count": image_count,
    }
    return render(request, "library/_scan_path_delete_confirm.html", context)


@require_POST
def delete_scan_path(request, pk):
    """Delete a saved scan path with its ROMs and the games left without any.

    Only database records and images RomHoard made go; the files in the
    scanned folder stay.
    """
    scan_path = get_object_or_404(ScanPath, pk=pk)

    with transaction.atomic():
        roms = _get_roms_under_path(scan_path.path)
        game_pks = set(roms.values_list("rom_set__game_id", flat=True))
        roms.delete()
        ROMSet.objects.filter(game_id__in=game_pks, roms__isnull=True).delete()

        orphan_games = Game.objects.filter(pk__in=game_pks, rom_sets__isnull=True)
        delete_images(GameImage.objects.filter(game__in=orphan_games))
        orphan_games.delete()
        for game in Game.objects.filter(pk__in=game_pks).select_related("system"):
            recalculate_default_romset(game)

        scan_path.delete()

    return _render_saved_paths(request)


@require_POST
def toggle_hasheous_path(request, pk):
    """Toggle Hasheous setting for a saved scan path."""
    scan_path = get_object_or_404(ScanPath, pk=pk)
    scan_path.use_hasheous = not scan_path.use_hasheous
    scan_path.save(update_fields=["use_hasheous"])
    return _render_saved_paths(request)


@require_POST
def toggle_fetch_metadata_path(request, pk):
    """Toggle fetch_metadata setting for a saved scan path."""
    scan_path = get_object_or_404(ScanPath, pk=pk)
    scan_path.fetch_metadata = not scan_path.fetch_metadata
    scan_path.save(update_fields=["fetch_metadata"])
    return _render_saved_paths(request)


@require_POST
def update_scan_schedule(request, pk):
    """Update schedule settings for a saved scan path.

    An unknown interval leaves the schedule as it was.
    """
    scan_path = get_object_or_404(ScanPath, pk=pk)
    schedule_interval = _schedule_interval(request)
    if schedule_interval is not None:
        scan_path.schedule_enabled = request.POST.get("schedule_enabled") == "on"
        scan_path.schedule_interval = schedule_interval
        scan_path.save(update_fields=["schedule_enabled", "schedule_interval"])
    return _render_saved_paths(request)


@require_POST
def clear_library(request):
    """Delete all games and ROMs from the database.

    Image files RomHoard downloaded or the user uploaded go with them;
    scanned artwork stays in the ROM folders.
    """
    with transaction.atomic():
        delete_images(GameImage.objects.all())
        ROM.objects.all().delete()
        Game.objects.all().delete()

    response = HttpResponse()
    response["HX-Redirect"] = reverse("library:system_list")
    return response


def scan_status(request):
    """HTMX endpoint to poll scan status."""
    return render(request, "library/_scan_status.html", _scan_jobs_context())


@require_POST
def cancel_scan_job(request, job_id):
    """Cancel a scan job.

    A pending scan has not started, so it is cancelled at once (Procrastinate
    drops its queued task). A running scan is only asked to abort: it stays
    active, shown as cancelling, until its worker stops and run_scan records
    CANCELLED. Until then the path still counts as busy, so neither the user
    nor the scheduler can start a second scan of it. A running record whose
    task cannot be aborted any more (finished, or unknown) is cancelled at once.
    """
    job = get_object_or_404(ScanJob, pk=job_id)
    if job.status not in ACTIVE_SCAN_STATUSES:
        return redirect("library:scan")

    try:
        abort_requested = procrastinate_app.job_manager.cancel_job_by_id(
            int(job.task_id), abort=True
        )
    except Exception as e:
        logger.warning("Could not cancel task of scan job %s: %s", job.pk, e)
        abort_requested = False

    # Conditional update: a scan that finished meanwhile keeps its result,
    # and one that started meanwhile records CANCELLED once its worker stops.
    statuses = (ScanJob.STATUS_PENDING,) if abort_requested else ACTIVE_SCAN_STATUSES
    ScanJob.objects.filter(pk=job.pk, status__in=statuses).update(
        status=ScanJob.STATUS_CANCELLED, completed_at=timezone.now()
    )

    return redirect("library:scan")
