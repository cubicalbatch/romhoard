"""FTP/SFTP send views."""

import json

from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_POST

from ..queues import enqueue_job
from ..models import Game, ROM, SendJob, System


@require_POST
def start_send(request, slug):
    """Start sending selected games or specific ROMs to a device via FTP/SFTP.

    POST body: {
        "game_ids": [1, 2, 3, ...],  # Send default ROMs from these games
        "rom_ids": [1, 2, 3, ...],   # OR send specific ROMs (takes precedence)
        "device_id": 123,
        "transfer_type": "sftp", "transfer_host": "...", ...
    }
    Returns: { "job_id": 123 }
    """
    from ..queues import PRIORITY_CRITICAL
    from ..send import SendRequestError, get_send_files, prepare_send_device
    from ..tasks import run_send_upload

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    try:
        device = prepare_send_device(data)
    except SendRequestError as e:
        return JsonResponse({"error": str(e)}, status=400)

    game_ids = data.get("game_ids", [])
    rom_ids = data.get("rom_ids", [])

    system = get_object_or_404(System, slug=slug)

    # Calculate games and ROMs to send
    if rom_ids:
        # Validate ROMs exist and belong to the system
        valid_roms = list(
            ROM.objects.filter(pk__in=rom_ids, rom_set__game__system=system)
        )
        if not valid_roms:
            return JsonResponse({"error": "No valid ROMs selected"}, status=400)
        valid_games = None
    else:
        # Validate games exist and belong to the system
        valid_games = list(Game.objects.filter(pk__in=game_ids, system=system))
        if not valid_games:
            return JsonResponse({"error": "No valid games selected"}, status=400)
        valid_roms = None

    # Use the utility to collect all files (ROMs + optionally images) to count total
    all_send_items = get_send_files(
        games=valid_games,
        roms=valid_roms,
        include_images=device.include_images,
        device=device,
    )

    files_total = len(all_send_items)
    if device.include_images:
        # Each item in all_send_items is (game, rom, image_path)
        # We count the ROM itself, and if image_path is set, we count the image too
        files_total = len(all_send_items) + sum(
            1 for g, r, img in all_send_items if img
        )

    if files_total == 0:
        return JsonResponse({"error": "No ROM files to upload"}, status=400)

    # Prepare IDs for the job
    job_game_ids = [g.pk for g in valid_games] if valid_games else []
    job_rom_ids = [r.pk for r in valid_roms] if valid_roms else []

    # Create job
    job = SendJob.objects.create(
        game_ids=job_game_ids,
        rom_ids=job_rom_ids,
        device=device,
        files_total=files_total,
        task_id=None,
    )

    # Enqueue with high priority (user is waiting)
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
