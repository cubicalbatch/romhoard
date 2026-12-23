"""Upload workflow views."""

import json
import logging
import os

from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from ..models import ROM, System, UploadJob
from ._common import json_error, parse_json_object, save_library_root

logger = logging.getLogger(__name__)


def upload_page(request):
    """Render the upload page for adding games and save its library settings."""
    from ..upload import build_extension_map_for_frontend, get_library_root

    if request.method == "POST":
        save_library_root(request)
        return redirect("library:upload")

    context = {
        "library_root": get_library_root(),
        "extension_map": json.dumps(build_extension_map_for_frontend()),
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
    from ..upload import get_upload_job_dir

    job = get_object_or_404(UploadJob.objects.select_for_update(), pk=job_id)

    if job.status != UploadJob.STATUS_UPLOADING:
        return JsonResponse({"error": "Job not accepting uploads"}, status=400)

    uploaded_file = request.FILES.get("file")
    if not uploaded_file:
        return JsonResponse({"error": "No file provided"}, status=400)

    # Save to temp location
    job_temp_dir = get_upload_job_dir(job.pk)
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


@require_POST
def cancel_upload(request, job_id: int):
    """End an upload the browser stopped sending and delete its files.

    Only an upload still receiving files is cancelled; one being processed
    or finished is left alone. The row lock waits for a file upload in
    flight, and a file arriving later finds the job closed.
    """
    from ..upload import remove_upload_job_dir

    with transaction.atomic():
        job = get_object_or_404(UploadJob.objects.select_for_update(), pk=job_id)
        cancelled = job.status == UploadJob.STATUS_UPLOADING
        if cancelled:
            job.status = UploadJob.STATUS_CANCELLED
            job.completed_at = timezone.now()
            job.save()
    if cancelled:
        remove_upload_job_dir(job.pk)
    return JsonResponse({"status": job.status})


def upload_status(request, job_id: int):
    """HTMX endpoint to poll upload job status.

    Each file awaiting a system choice comes with the systems that accept it
    (`systems_accepting_upload`) and its extension.
    """
    from ..extensions import get_full_extension
    from ..upload import systems_accepting_upload

    job = get_object_or_404(UploadJob, pk=job_id)
    files = []
    if job.status == UploadJob.STATUS_AWAITING_INPUT:
        files = [
            {
                **item,
                "extension": get_full_extension(item["filename"]),
                "systems": systems_accepting_upload(
                    item["temp_path"], item["filename"]
                ),
            }
            for item in job.unidentified_files
        ]
    return render(request, "library/_upload_status.html", {"job": job, "files": files})


@require_POST
def resolve_unidentified(request, job_id: int):
    """Import the files whose system the user picked; the rest are skipped.

    POST body: { "assignments": { "<temp_path>": "<system slug>" | "skip" } }
    Every file needs an explicit choice, so none is dropped by mistake, and
    a system must accept its file (`systems_accepting_upload`): the next
    rescan would delete it again otherwise.
    """
    from ..tasks import queue_system_icon_fetch
    from ..upload import (
        import_resolved_upload_file,
        remove_upload_job_dir,
        systems_accepting_upload,
    )

    job = get_object_or_404(UploadJob, pk=job_id)

    # Prevent double-processing from rapid button clicks
    if job.status != UploadJob.STATUS_AWAITING_INPUT:
        return JsonResponse(
            {"error": "Job is not awaiting input", "status": job.status}, status=400
        )

    # Validate the entire request before claiming the job or moving any files.
    try:
        assignments = parse_json_object(request).get("assignments")
    except ValueError as e:
        return json_error(str(e))
    if not isinstance(assignments, dict) or any(
        not isinstance(value, str) for value in assignments.values()
    ):
        return json_error("Invalid system assignments")
    expected_paths = {item["temp_path"] for item in job.unidentified_files}
    if set(assignments) != expected_paths or not all(assignments.values()):
        return json_error("Select a system or skip for every file")
    slugs = set(assignments.values()) - {"skip"}
    systems = {system.slug: system for system in System.objects.filter(slug__in=slugs)}
    if slugs != set(systems):
        return json_error("Unknown system selected")
    for item in job.unidentified_files:
        choice = assignments[item["temp_path"]]
        if choice != "skip" and systems[choice] not in systems_accepting_upload(
            item["temp_path"], item["filename"]
        ):
            return json_error(
                f"{systems[choice].name} does not accept {item['filename']}. "
                "Choose another system or skip it."
            )

    # Atomically claim the job; a concurrent request must not process it twice.
    # Dropping the finished worker task's ID marks the job as processed inline,
    # so the orphan sweep does not take this request for a dead worker.
    # update() skips auto_now: without updated_at, the upload sweep would take
    # a job that waited over INLINE_IMPORT_ABANDONED_AFTER (24 hours) for the
    # user for a silent inline import and fail it. Each file's progress save
    # below refreshes it again.
    if not UploadJob.objects.filter(
        pk=job.pk, status=UploadJob.STATUS_AWAITING_INPUT
    ).update(status=UploadJob.STATUS_PROCESSING, task_id="", updated_at=timezone.now()):
        return json_error("Job is already being processed", status=409)

    job.status = UploadJob.STATUS_PROCESSING
    job.task_id = ""

    error = None
    final_status = UploadJob.STATUS_FAILED
    try:
        for item in job.unidentified_files:
            temp_path, filename = item["temp_path"], item["filename"]
            choice = assignments[temp_path]
            if choice == "skip":
                result = {"success": True, "skipped": 1}
            else:
                result = import_resolved_upload_file(
                    job, temp_path, filename, systems[choice]
                )
            _count_result(job, filename, result)
        final_status = UploadJob.STATUS_COMPLETED
    except Exception as e:
        logger.exception("Resolving upload job %s failed", job.pk)
        error = f"Import failed: {e}"
        job.errors.append(error)
    finally:
        # The sweep would fail the job only 24 hours later, so whatever
        # interrupts this request (the server stopping included) ends it now.
        job.status = final_status
        job.unidentified_files = []
        job.completed_at = timezone.now()
        job.save()
        remove_upload_job_dir(job.pk)

    if job.games_added:
        queue_system_icon_fetch()

    if error:
        return json_error(error, status=500)
    return JsonResponse({"status": "completed", "processed": len(assignments)})


def _count_result(job: UploadJob, filename: str, result: dict) -> None:
    """Add one file's import result to the job and save its progress.

    A failed archive may still have imported some of its ROMs: they count.
    A result's warning (BIOS files an archive's split left out, counted as
    skipped) is listed with the errors, also when part of the archive failed.
    """
    job.games_added += result.get("added", 0)
    job.games_skipped += result.get("skipped", 0)
    if not result["success"]:
        job.games_failed += 1
        job.errors.append(f"{filename}: {result['error']}")
    if "warning" in result:
        job.errors.append(f"{filename}: {result['warning']}")
    job.save()
