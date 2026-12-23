"""FTP/SFTP send views."""

from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_POST

from ..models import Game, ROM, SendJob, System
from ..queues import PRIORITY_CRITICAL, enqueue_job
from ..send import SendRequestError, get_send_files, prepare_send_device
from ..tasks import run_send_upload
from ._common import json_error, parse_ids, parse_json_object


@require_POST
def start_send(request, slug):
    """Start sending selected games or specific ROMs to a device via FTP/SFTP.

    POST body: {
        "game_ids": [1, 2, 3, ...],  # Send default ROMs from these games
        "rom_ids": [1, 2, 3, ...],   # OR send specific ROMs (takes precedence)
        "device_id": 123,
        "transfer_type": "sftp", "transfer_host": "...", ...
    }
    Returns: { "job_id": 123 }, or { "error": "..." } with a 4xx status
    """
    try:
        data = parse_json_object(request)
        game_ids = parse_ids(data.get("game_ids", []), "game IDs")
        rom_ids = parse_ids(data.get("rom_ids", []), "ROM IDs")
        device = prepare_send_device(data)
    except (ValueError, SendRequestError) as e:
        return json_error(str(e))

    system = get_object_or_404(System, slug=slug)

    # Only ROMs and games of this system
    if rom_ids:
        roms = list(
            ROM.objects.filter(
                pk__in=rom_ids, rom_set__game__system=system
            ).select_related("rom_set__game__system")
        )
        if not roms:
            return json_error("No valid ROMs selected")
        games = None
    else:
        games = list(
            Game.objects.filter(pk__in=game_ids, system=system)
            .select_related("system", "default_rom_set")
            .prefetch_related("default_rom_set__roms")
        )
        if not games:
            return json_error("No valid games selected")
        roms = None

    # Each item is (game, rom, image_path); an image path is one more file
    send_items = get_send_files(
        games=games, roms=roms, include_images=device.include_images, device=device
    )
    files_total = len(send_items) + sum(1 for _, _, image in send_items if image)
    if files_total == 0:
        return json_error("No ROM files to upload")

    with transaction.atomic():
        job = SendJob.objects.create(
            game_ids=[game.pk for game in games or []],
            rom_ids=[rom.pk for rom in roms or []],
            device=device,
            files_total=files_total,
            task_id=None,
        )
        # Highest priority: the user is waiting
        enqueue_job(
            job,
            run_send_upload.configure(priority=PRIORITY_CRITICAL),
            send_job_id=job.pk,
        )

    return JsonResponse({"job_id": job.pk})


def send_status(request, job_id):
    """HTMX endpoint to poll send job status.

    Returns partial HTML for status display.
    """
    job = get_object_or_404(SendJob, pk=job_id)
    context = {"job": job}
    return render(request, "library/_send_status.html", context)
