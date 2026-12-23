"""File serving and download views."""

import logging
import shutil
import tempfile
from contextlib import ExitStack
from pathlib import Path

from django.db import transaction
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.http.response import HttpResponseBase
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from romcollections.models import Collection
from romcollections.search import prefetch_matched_games_for_entries

from ._common import (
    TempFileResponse,
    json_error,
    parse_id,
    parse_ids,
    parse_json_object,
)
from ..download import (
    create_rom_bundle,
    create_romset_bundle,
    get_rom_file,
    get_rom_file_as_stored,
    rom_parts,
)
from ..models import DownloadJob, Game, GameImage, ROM, ROMSet, System
from ..multidownload import get_default_romset
from ..queues import PRIORITY_CRITICAL, enqueue_job
from ..selection import estimate_games_size
from ..tasks import create_download_bundle

logger = logging.getLogger(__name__)


def _serve_file(path: str, **kwargs) -> FileResponse:
    """Stream a file, or answer 404 when it is gone or unreadable."""
    try:
        return FileResponse(open(path, "rb"), **kwargs)
    except OSError as e:
        raise Http404("File not found") from e


def serve_image(request, pk):
    """Serve a game image from disk."""
    return _serve_file(get_object_or_404(GameImage, pk=pk).file_path)


def serve_system_icon(request, slug):
    """Serve a system icon from disk."""
    system = get_object_or_404(System, slug=slug)
    if not system.icon_path:
        return HttpResponse(status=404)
    return _serve_file(system.icon_path)


def _serve_rom_file(rom: ROM, context_manager) -> HttpResponseBase:
    """Serve a ROM file using the provided context manager.

    Args:
        rom: ROM instance to serve
        context_manager: Context manager that yields (file_path, filename)

    Returns:
        TempFileResponse or FileResponse for the file, or a 404 when the ROM
        is gone, unreadable, or cannot be extracted from its archive
    """
    with ExitStack() as cleanup:
        try:
            file_path, filename = cleanup.enter_context(context_manager)
            source = open(file_path, "rb")
        except OSError as e:
            logger.warning("Cannot serve ROM %s: %s", rom, e)
            return HttpResponse("ROM file not found", status=404)

        # Loose files and archives served whole need no temp cleanup
        if file_path == rom.file_path or (
            rom.is_archived and file_path == rom.archive_path
        ):
            return FileResponse(source, as_attachment=True, filename=filename)

        # An extracted file is removed on leaving its context: serve a copy
        temp_path = None
        try:
            with source, tempfile.NamedTemporaryFile(delete=False) as temp_file:
                temp_path = temp_file.name
                shutil.copyfileobj(source, temp_file, length=1024 * 1024)

            return TempFileResponse(
                open(temp_path, "rb"),
                as_attachment=True,
                filename=filename,
                temp_path=temp_path,
            )
        except Exception:
            if temp_path is not None:
                Path(temp_path).unlink(missing_ok=True)
            raise


def _serve_bundle(create_bundle, *args) -> HttpResponseBase:
    """Serve a temp ZIP bundle, or 404 when none of its files can be read.

    Args:
        create_bundle: `create_romset_bundle` or `create_rom_bundle`
        *args: Its arguments

    Returns:
        A TempFileResponse that removes the ZIP once sent, or a 404
    """
    try:
        temp_path, filename = create_bundle(*args)
    except FileNotFoundError:
        return HttpResponse("No available ROMs", status=404)
    return TempFileResponse(
        open(temp_path, "rb"),
        as_attachment=True,
        filename=filename,
        temp_path=temp_path,
    )


def download_rom(request, pk: int):
    """Download a single ROM file.

    A ROM delivered as several files (a disc's sheet and tracks) extracts
    to a ZIP of them all.

    Query params:
        mode: 'extract' to extract ROM from archive, default serves as-stored
    """
    rom = get_object_or_404(ROM, pk=pk)
    mode = request.GET.get("mode", "stored") if request else "stored"

    if mode == "extract":
        if len(rom_parts(rom)) > 1:
            return _serve_bundle(create_rom_bundle, rom)
        return _serve_rom_file(rom, get_rom_file(rom))
    return _serve_rom_file(rom, get_rom_file_as_stored(rom))


def download_romset(request, pk: int):
    """Download a ROMSet (single ROM or multi-disc bundle).

    Query params:
        mode: 'extract' to extract ROM from archive, default serves as-stored
    """
    rom_set = get_object_or_404(ROMSet, pk=pk)
    roms = list(rom_set.roms.all())

    if not roms:
        return HttpResponse("No available ROMs", status=404)

    if len(roms) == 1:
        # Forward the mode parameter to download_rom
        return download_rom(request, roms[0].pk)

    # Multi-disc: create ZIP bundle (always extracts ROMs for bundling)
    return _serve_bundle(create_romset_bundle, rom_set)


def romset_download_picker(request, pk: int):
    """HTMX partial for ROMSet download options modal."""
    rom_set = get_object_or_404(ROMSet, pk=pk)
    available_roms = rom_set.roms.order_by("disc", "file_name")

    return render(
        request,
        "library/_romset_download_picker.html",
        {
            "rom_set": rom_set,
            "game": rom_set.game,
            "roms": available_roms,
            "rom_count": available_roms.count(),
        },
    )


@require_POST
def start_romset_download(request, pk: int):
    """Start an async ROMSet download job.

    Creates a background job to bundle the ROMSet files into a ZIP.
    Returns job_id for status polling.
    """
    rom_set = get_object_or_404(ROMSet.objects.select_related("game__system"), pk=pk)
    rom_pks = list(rom_set.roms.values_list("pk", flat=True))

    if not rom_pks:
        return json_error("No available ROMs", status=404)

    # Single ROM: redirect directly (no bundling needed)
    if len(rom_pks) == 1:
        return JsonResponse(
            {"redirect_url": reverse("library:download_rom", args=rom_pks)}
        )

    job = _queue_bundle(
        game_ids=[rom_set.game_id],
        system_slug=rom_set.game.system.slug,
        rom_set=rom_set,
    )
    return JsonResponse({"job_id": job.pk})


def _queue_bundle(game_ids: list[int], **job_fields) -> DownloadJob:
    """Create a bundle job and publish its task: both, or neither.

    The task gets the highest priority, as the user is waiting for it.
    """
    with transaction.atomic():
        job = DownloadJob.objects.create(
            game_ids=game_ids, games_total=len(game_ids), task_id=None, **job_fields
        )
        enqueue_job(
            job,
            create_download_bundle.configure(priority=PRIORITY_CRITICAL),
            download_job_id=job.pk,
        )
    return job


def download_game(request, pk: int):
    """Download game's default ROMSet.

    Query params:
        mode: 'extract' to extract ROM from archive, default serves as-stored
    """
    game = get_object_or_404(Game, pk=pk)
    rom_set = get_default_romset(game)

    if not rom_set:
        return HttpResponse("No available ROMs", status=404)

    # If the ROMSet has multiple files, we might want to show the picker
    # but only if requested via a parameter or if we're in a context that supports it.
    # To keep it simple and consistent with the plan, if it's multiple files
    # and we have 'picker=1' in the URL, we redirect to the picker.
    if request and request.GET.get("picker") == "1" and rom_set.rom_count > 1:
        return JsonResponse(
            {"picker_url": reverse("library:romset_download_picker", args=[rom_set.pk])}
        )

    # Forward the mode parameter to download_romset
    return download_romset(request, rom_set.pk)


@require_POST
def start_multi_download(request, slug):
    """Start a multi-game download job.

    POST body: { "game_ids": [1, 2, 3, ...], "device_id": 123 (optional) }
    Returns:
        - Single game: { "redirect_url": "/download/game/123/" }
        - Multiple games: { "job_id": 123 }
        - Invalid request: { "error": "..." } with status 400
    """
    try:
        data = parse_json_object(request)
        game_ids = parse_ids(data.get("game_ids", []), "game IDs")
        device_id = data.get("device_id") or None
        if device_id is not None:
            device_id = parse_id(device_id, "device ID")
    except ValueError as e:
        return json_error(str(e))

    if not game_ids:
        return json_error("No games selected")

    # Keep the games that exist and belong to the system
    system = get_object_or_404(System, slug=slug)
    valid_ids = list(
        Game.objects.filter(pk__in=game_ids, system=system).values_list("pk", flat=True)
    )

    if not valid_ids:
        return json_error("No valid games found")

    # Single game: redirect directly to download_game (no archive needed)
    if len(valid_ids) == 1:
        return JsonResponse(
            {"redirect_url": reverse("library:download_game", args=valid_ids)}
        )

    job = _queue_bundle(valid_ids, system_slug=slug, device_id=device_id)
    return JsonResponse({"job_id": job.pk})


@require_POST
def estimate_selection_size(request):
    """Estimate the total (deduplicated) byte size of a game selection.

    POST body: { "ids": [<game pk>, ...], "item_type": "game" }
    Returns: { "total_bytes": <int> }
    """
    try:
        data = parse_json_object(request)
        game_ids = parse_ids(data.get("ids", []), "IDs")
    except ValueError as e:
        return json_error(str(e))

    if data.get("item_type") != "game":
        return json_error("Unknown item_type")

    return JsonResponse({"total_bytes": estimate_games_size(game_ids)})


def download_status(request, job_id):
    """HTMX endpoint to poll download job status.

    Returns partial HTML for status display.
    When complete, includes auto-download trigger.
    """
    job = get_object_or_404(DownloadJob, pk=job_id)
    context = {"job": job}
    return render(request, "library/_download_status.html", context)


@require_POST
def preview_games(request):
    """Return a list of games for download/send preview modal.

    Accepts POST with either:
    - collection_creator and collection_slug: the collection's matched games
    - game_ids: list of game IDs (for multi-select)
    """
    try:
        data = parse_json_object(request)
        game_ids = parse_ids(data.get("game_ids", []), "game IDs")
    except ValueError as e:
        return json_error(str(e))

    if "collection_slug" in data:
        # Slugs are unique per creator only
        collection = get_object_or_404(
            Collection,
            creator=str(data.get("collection_creator", "")),
            slug=str(data["collection_slug"]),
        )
        entries = list(collection.entries.all())
        matches = prefetch_matched_games_for_entries(entries, require_roms=True)
        keys = [(entry.game_name.lower(), entry.system_slug) for entry in entries]
        games = [matches[key] for key in dict.fromkeys(keys) if key in matches]
    else:
        games = list(Game.objects.filter(pk__in=game_ids).select_related("system"))

    return render(request, "library/_games_preview.html", {"games": games})


def serve_download_bundle(request, job_id):
    """Serve the completed download bundle file."""
    job = get_object_or_404(DownloadJob, pk=job_id)

    if job.status != DownloadJob.STATUS_COMPLETED:
        return HttpResponse("Download not ready", status=400)

    if not job.file_path or not Path(job.file_path).exists():
        return HttpResponse("Download file not found", status=404)

    if job.is_expired:
        return HttpResponse("Download has expired", status=410)

    return _serve_file(job.file_path, as_attachment=True, filename=job.file_name)
