"""Upload workflow views."""

import json
import os
import shutil

from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from ..models import ROM, System, UploadJob


def upload_page(request):
    """Render the upload page for adding games."""
    from ..upload import build_extension_map_for_frontend, get_library_root

    library_root = get_library_root()
    extension_map = build_extension_map_for_frontend()

    # Get all systems for unidentified resolution
    systems = System.objects.all().order_by("name")

    context = {
        "library_root": library_root,
        "extension_map": json.dumps(extension_map),
        "systems": systems,
    }
    return render(request, "library/upload.html", context)


@require_POST
def start_upload(request):
    """Create an upload job and return job ID."""
    from ..upload import get_library_root

    # Check library_root is configured
    if not get_library_root():
        return JsonResponse(
            {
                "error": "Upload destination not configured. Set Library Root Path in Metadata > Library Settings."
            },
            status=400,
        )

    try:
        file_count = int(request.POST.get("file_count", 0))
        total_size = int(request.POST.get("total_size", 0))
    except (TypeError, ValueError):
        return JsonResponse({"error": "Invalid file count or total size"}, status=400)
    fetch_metadata = request.POST.get("fetch_metadata") == "1"

    if file_count <= 0:
        return JsonResponse({"error": "No files selected"}, status=400)
    if file_count > 2**31 - 1 or not 0 <= total_size <= 2**63 - 1:
        return JsonResponse({"error": "Invalid file count or total size"}, status=400)

    # Create upload job
    job = UploadJob.objects.create(
        files_total=file_count,
        bytes_total=total_size,
        fetch_metadata=fetch_metadata,
    )

    return JsonResponse({"job_id": job.pk})


@require_POST
def check_duplicates(request):
    """Check if files already exist in library before upload.

    Accepts JSON body with list of {name, size} objects.
    Returns {duplicates: {filename: {game_id, game_name, system_slug, has_icon} | null}}.
    """
    try:
        files = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    if not isinstance(files, list):
        return JsonResponse({"error": "Expected list of files"}, status=400)

    duplicates = {}
    for f in files:
        if not isinstance(f, dict):
            return JsonResponse({"error": "Invalid file details"}, status=400)
        name = f.get("name")
        size = f.get("size")
        if (
            not isinstance(name, str)
            or type(size) is not int
            or not 0 <= size <= 2**63 - 1
        ):
            return JsonResponse({"error": "Invalid file name or size"}, status=400)
        if name and size is not None:
            rom = (
                ROM.objects.filter(file_name=name, file_size=size)
                .select_related("rom_set__game__system")
                .first()
            )
            if rom:
                game = rom.rom_set.game
                system = game.system
                duplicates[name] = {
                    "game_id": game.pk,
                    "game_name": game.name,
                    "system_slug": system.slug,
                    "has_icon": bool(system.icon_path),
                }
            else:
                duplicates[name] = None

    return JsonResponse({"duplicates": duplicates})


@require_POST
@transaction.atomic
def upload_file(request, job_id: int):
    """Handle individual file upload within a job."""
    from ..upload import get_upload_temp_dir

    job = get_object_or_404(UploadJob.objects.select_for_update(), pk=job_id)

    if job.status != UploadJob.STATUS_UPLOADING:
        return JsonResponse({"error": "Job not accepting uploads"}, status=400)

    uploaded_file = request.FILES.get("file")
    if not uploaded_file:
        return JsonResponse({"error": "No file provided"}, status=400)

    # Save to temp location
    temp_dir = get_upload_temp_dir()
    job_temp_dir = os.path.join(temp_dir, str(job.pk))
    os.makedirs(job_temp_dir, exist_ok=True)

    # Sanitize filename to prevent path traversal attacks
    # os.path.basename strips any directory components like "../" or "foo/bar"
    safe_filename = os.path.basename(uploaded_file.name)
    if not safe_filename:
        return JsonResponse({"error": "Invalid filename"}, status=400)
    temp_path = os.path.join(job_temp_dir, safe_filename)

    # Write chunks to avoid loading large files into memory
    try:
        dest = open(temp_path, "xb")
    except FileExistsError:
        return JsonResponse(
            {"error": "A file with this name was already uploaded"}, status=409
        )
    try:
        with dest:
            for chunk in uploaded_file.chunks():
                dest.write(chunk)
    except Exception:
        os.unlink(temp_path)
        raise

    # Update progress
    job.files_uploaded += 1
    job.bytes_uploaded += uploaded_file.size
    job.current_file = safe_filename  # Use sanitized filename
    job.save()

    return JsonResponse(
        {
            "status": "ok",
            "files_uploaded": job.files_uploaded,
            "files_total": job.files_total,
        }
    )


@require_POST
@transaction.atomic
def finalize_upload(request, job_id: int):
    """Called when all files uploaded - trigger processing."""
    from ..queues import PRIORITY_CRITICAL, enqueue_job
    from ..tasks import process_upload_job

    job = get_object_or_404(UploadJob.objects.select_for_update(), pk=job_id)

    # A retry or double click must not enqueue a second worker or restart a
    # finished job. The row lock also waits for an in-flight file upload.
    if job.status != UploadJob.STATUS_UPLOADING:
        return JsonResponse({"status": job.status, "job_id": job.pk})

    if job.files_uploaded == 0:
        job.status = UploadJob.STATUS_FAILED
        job.errors = ["No files were uploaded"]
        job.completed_at = timezone.now()
        job.save()
        return JsonResponse({"status": "failed", "error": "No files uploaded"})

    job.status = UploadJob.STATUS_PROCESSING
    job.upload_completed_at = timezone.now()
    job.save()

    # Enqueue background processing task
    enqueue_job(
        job,
        process_upload_job.configure(priority=PRIORITY_CRITICAL),
        upload_job_id=job.pk,
    )

    return JsonResponse({"status": "processing", "job_id": job.pk})


def upload_status(request, job_id: int):
    """HTMX endpoint to poll upload job status."""
    job = get_object_or_404(UploadJob, pk=job_id)
    systems = System.objects.all().order_by("name")
    return render(
        request, "library/_upload_status.html", {"job": job, "systems": systems}
    )


@require_POST
def resolve_unidentified(request, job_id: int):
    """Handle user system selection for unidentified games."""
    from ..parser import parse_rom_filename
    from ..scanner import get_or_create_rom_set, rom_file_crc32
    from ..upload import (
        check_duplicate,
        ensure_destination_dir,
        move_uploaded_file,
        get_upload_temp_dir,
    )

    job = get_object_or_404(UploadJob, pk=job_id)

    # Prevent double-processing from rapid button clicks
    if job.status != UploadJob.STATUS_AWAITING_INPUT:
        return JsonResponse(
            {"error": "Job is not awaiting input", "status": job.status}, status=400
        )

    # Validate the entire request before claiming the job or moving any files.
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    assignments = data.get("assignments") if isinstance(data, dict) else None
    if not isinstance(assignments, dict) or any(
        not isinstance(value, str) for value in assignments.values()
    ):
        return JsonResponse({"error": "Invalid system assignments"}, status=400)
    expected_paths = {item["temp_path"] for item in job.unidentified_files}
    if set(assignments) != expected_paths:
        return JsonResponse(
            {"error": "Select a system or skip for every file"}, status=400
        )
    system_slugs = set(assignments.values()) - {"skip"}
    valid_slugs = set(
        System.objects.filter(slug__in=system_slugs).values_list("slug", flat=True)
    )
    if system_slugs != valid_slugs:
        return JsonResponse({"error": "Unknown system selected"}, status=400)

    # Atomically claim the job; a concurrent request must not process it twice.
    # Dropping the finished worker task's ID marks the job as processed inline,
    # so the orphan sweep does not take this request for a dead worker.
    if not UploadJob.objects.filter(
        pk=job.pk, status=UploadJob.STATUS_AWAITING_INPUT
    ).update(status=UploadJob.STATUS_PROCESSING, task_id=""):
        return JsonResponse({"error": "Job is already being processed"}, status=409)
    job.status = UploadJob.STATUS_PROCESSING
    job.task_id = ""

    processed_count = 0
    for item in job.unidentified_files:
        temp_path = item.get("temp_path")
        filename = item.get("filename")

        if temp_path not in assignments:
            continue

        system_slug = assignments[temp_path]
        if system_slug == "skip":
            # Remove temp file and skip
            if os.path.exists(temp_path):
                os.remove(temp_path)
            job.games_skipped += 1
            processed_count += 1
            continue

        try:
            system = System.objects.get(slug=system_slug)

            # Check for duplicate
            if check_duplicate(filename, system):
                job.games_skipped += 1
                if os.path.exists(temp_path):
                    os.remove(temp_path)
                processed_count += 1
                continue

            # Ensure destination directory exists
            dest_dir = ensure_destination_dir(system_slug)
            dest_path = move_uploaded_file(temp_path, dest_dir, filename)

            # Parse filename and compute hash
            parsed = parse_rom_filename(filename, arcade=system.archive_as_rom)
            file_size = os.path.getsize(dest_path)
            crc32 = rom_file_crc32(system, dest_path)

            # Create DB records using existing scanner logic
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
                from ..tasks import queue_game_followup

                queue_game_followup(
                    rom_set.game, use_hasheous=True, fetch_metadata=job.fetch_metadata
                )

            job.games_added += 1
            processed_count += 1

        except System.DoesNotExist:
            job.games_failed += 1
            job.errors.append(f"Unknown system: {system_slug}")
            processed_count += 1
        except Exception as e:
            job.games_failed += 1
            job.errors.append(f"Failed to process {filename}: {str(e)}")
            processed_count += 1

    # Clear unidentified list and mark completed
    job.unidentified_files = []
    job.status = UploadJob.STATUS_COMPLETED
    job.completed_at = timezone.now()
    job.save()

    # Cleanup temp directory
    temp_dir = os.path.join(get_upload_temp_dir(), str(job.pk))
    if os.path.exists(temp_dir):
        shutil.rmtree(temp_dir, ignore_errors=True)

    return JsonResponse({"status": "completed", "processed": processed_count})
