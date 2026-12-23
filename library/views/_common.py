"""Common utilities for views."""

import json
import logging
import os
from pathlib import Path
from typing import Any

from django.contrib import messages
from django.db import transaction
from django.db.models import QuerySet
from django.http import FileResponse, HttpRequest, JsonResponse

from ..models import OWNED_IMAGE_SOURCES, Game, GameImage, MetadataJob, Setting
from ..queues import PRIORITY_HIGH, enqueue_job, raise_priority

logger = logging.getLogger(__name__)

MAX_ID = 2**63 - 1  # PostgreSQL bigint
MAX_SCREENSCRAPER_ID = 2**31 - 1  # PostgreSQL integer


class TempFileResponse(FileResponse):
    """FileResponse that deletes temp file after streaming."""

    def __init__(self, *args, temp_path: str | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.temp_path = temp_path

    def close(self):
        super().close()
        if self.temp_path:
            Path(self.temp_path).unlink(missing_ok=True)


def json_error(message: str, status: int = 400) -> JsonResponse:
    """Answer a JSON endpoint's error the way the frontend reads it."""
    return JsonResponse({"error": message}, status=status)


def parse_json_object(request: HttpRequest) -> dict[str, Any]:
    """Decode a request body holding a JSON object.

    Raises:
        ValueError: The body is not JSON, or not an object.
    """
    try:
        data = json.loads(request.body)
    except ValueError:  # Also covers undecodable bytes
        raise ValueError("Invalid JSON") from None
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


def parse_id(value: object, name: str) -> int:
    """Validate a database ID sent as an integer or a numeric string.

    Raises:
        ValueError: Naming the field, when the value cannot be an ID.
    """
    if isinstance(value, str) and value.isdecimal():
        value = int(value)
    if type(value) is not int or not 1 <= value <= MAX_ID:
        raise ValueError(f"Invalid {name}")
    return value


def parse_ids(value: object, name: str) -> list[int]:
    """Validate a list of database IDs; see parse_id.

    Raises:
        ValueError: Naming the field, when it is not a list of IDs.
    """
    if not isinstance(value, list):
        raise ValueError(f"Invalid {name}")
    return [parse_id(item, name) for item in value]


def parse_screenscraper_id(value: str) -> int | None:
    """Validate a ScreenScraper game ID typed by the user; blank clears it.

    Raises:
        ValueError: With a message for the user.
    """
    value = value.strip()
    if not value:
        return None
    if not value.isdecimal() or not 1 <= int(value) <= MAX_SCREENSCRAPER_ID:
        raise ValueError("ScreenScraper ID must be a positive number")
    return int(value)


def fetch_metadata_now(game: Game) -> MetadataJob:
    """Queue a metadata fetch for the game the user is looking at.

    A game keeps at most one active job: clicking again, or clicking while a
    scan's job still waits, reuses that job instead of spending ScreenScraper
    quota twice. A waiting job moves up to high priority.
    """
    from ..tasks import run_metadata_job_for_game

    with transaction.atomic():
        # Lock the game so a double click cannot create two jobs
        Game.objects.select_for_update().get(pk=game.pk)
        job = game.metadata_jobs.filter(status__in=MetadataJob.ACTIVE_STATUSES).first()
        if job:
            raise_priority(job, PRIORITY_HIGH)
        else:
            job = MetadataJob.objects.create(task_id=None, game=game)
            enqueue_job(
                job,
                run_metadata_job_for_game.configure(priority=PRIORITY_HIGH),
                metadata_job_id=job.pk,
            )
    return job


def save_library_root(request: HttpRequest) -> None:
    """Save the Library Root form and flash the outcome.

    A blank path clears the setting. A relative one is refused: it would
    depend on the folder the server was started from.
    """
    library_root = request.POST.get("library_root", "").strip()
    if library_root and not os.path.isabs(library_root):
        messages.error(request, "Library Root Path must be an absolute path.")
        return
    Setting.set("library_root", library_root)
    messages.success(request, "Library settings saved.")


def delete_images(images: QuerySet[GameImage]) -> None:
    """Delete image records, and the files RomHoard itself created for them.

    Scanned artwork is the user's own file inside a ROM folder: only its record
    goes. Files are removed after the transaction commits, so a failed deletion
    loses nothing, and a file that cannot be removed is only logged.
    """
    paths = list(
        images.filter(source__in=OWNED_IMAGE_SOURCES).values_list(
            "file_path", flat=True
        )
    )
    images.delete()

    def unlink_files() -> None:
        in_use = set(
            GameImage.objects.filter(file_path__in=paths).values_list(
                "file_path", flat=True
            )
        )
        for path in paths:
            if path in in_use:
                continue
            try:
                Path(path).unlink(missing_ok=True)
            except OSError as e:
                logger.warning("Could not delete image file %s: %s", path, e)

    if paths:
        transaction.on_commit(unlink_files)
