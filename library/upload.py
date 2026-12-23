"""Upload handling utilities for adding games to the library.

This module provides utilities for:
- Getting the configured library root path
- Managing temporary upload directories
- Detecting systems from file extensions
- Checking for duplicate ROMs
- Identifying ROMs by hash via Hasheous
- Importing files whose system the user picked
"""

import logging
import os
import re
import shutil
import tempfile
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .archive import compute_file_crc32, is_archive_file, list_archive_contents
from .extensions import (
    build_exclusive_extension_map,
    get_full_extension,
    is_acceptable_extension,
    is_non_rom_extension,
    load_non_rom_filenames,
)
from .models import ROM, Setting, System, UploadJob
from .parser import get_stem_and_extension
from .scanner import ArchiveMember, is_binary_file, is_bios_file

if TYPE_CHECKING:
    from django.db.models import QuerySet

logger = logging.getLogger(__name__)


def get_library_root() -> str:
    """Get the configured library root for uploads.

    Returns:
        The library_root setting, or the ROM_LIBRARY_ROOT environment variable
        when that is missing or blank. Empty string if neither is configured.
    """
    return Setting.get("library_root") or getattr(settings, "ROM_LIBRARY_ROOT", "")


def get_upload_temp_dir() -> str:
    """Get temporary directory for uploads.

    Creates the directory if it doesn't exist.

    Returns:
        Path to the upload temp directory.
    """
    base = getattr(settings, "UPLOAD_TEMP_DIR", None)
    if not base:
        base = os.path.join(tempfile.gettempdir(), "romhoard_uploads")
    os.makedirs(base, exist_ok=True)
    return base


def get_upload_job_dir(job_id: int) -> str:
    """Get the temp directory holding one upload job's files.

    Args:
        job_id: UploadJob primary key

    Returns:
        Path to the job's directory inside the upload temp directory.
    """
    return os.path.join(get_upload_temp_dir(), str(job_id))


def remove_upload_job_dir(job_id: int) -> None:
    """Delete an upload job's temp directory and everything in it.

    Args:
        job_id: UploadJob primary key
    """
    shutil.rmtree(get_upload_job_dir(job_id), ignore_errors=True)


# An upload that received no file for this long was abandoned (browser closed
# mid-upload). Generous, because Django receives a whole file before the job
# records it and one huge file over a slow link can take hours.
UPLOAD_ABANDONED_AFTER = timedelta(hours=24)
ABANDONED_UPLOAD_ERROR = "Upload abandoned: no file arrived for 24 hours"

# Files still waiting for the user's system choice after this long are deleted,
# so forgotten uploads cannot fill the disk.
UPLOAD_CHOICE_EXPIRES_AFTER = timedelta(days=7)
EXPIRED_UPLOAD_ERROR = (
    "Upload expired: no system was chosen for {count} unidentified file(s) "
    "within 7 days, so they were deleted. Upload them again to import them."
)

# A web request resolving an upload inline (no task_id) saves the job after
# every file it imports; one silent this long lost its request (server stop).
# Generous like UPLOAD_ABANDONED_AFTER: one huge cross-filesystem copy to a
# slow NAS can take hours, and failing the job mid-copy would delete its files.
INLINE_IMPORT_ABANDONED_AFTER = timedelta(hours=24)
INTERRUPTED_IMPORT_ERROR = (
    "Import interrupted: the server stopped while importing the files you "
    "assigned. Upload the missing ones again."
)

# Statuses whose temp files are still needed. AWAITING_INPUT holds the files
# the user has yet to assign a system to.
UPLOAD_STATUSES_USING_TEMP_FILES = (
    UploadJob.STATUS_UPLOADING,
    UploadJob.STATUS_PROCESSING,
    UploadJob.STATUS_AWAITING_INPUT,
)


# Hidden name of an upload while it moves into its system folder
UPLOAD_PART_PREFIX = ".romhoard-upload-"
UPLOAD_PART_SUFFIX = ".part"

# A staging file untouched this long belongs to a killed import. A copy in
# progress keeps writing it; a rename into place updates its ctime.
STALE_UPLOAD_PART_AGE = timedelta(hours=24)

# Only a killed import leaves a staging file, and its job then ends FAILED.
# System folders are listed for this long after a failed upload only, so a
# NAS holding the library is not woken every half hour.
UPLOAD_PART_SWEEP_WINDOW = timedelta(days=7)


def sweep_upload_temp_dirs() -> int:
    """Fail abandoned uploads and delete temp directories nothing needs.

    An upload still UPLOADING whose last file arrived more than
    `UPLOAD_ABANDONED_AFTER` ago is marked FAILED, and so is one awaiting the
    user's system choice for more than `UPLOAD_CHOICE_EXPIRES_AFTER`, and an
    inline import (PROCESSING without task_id) silent for longer than
    `INLINE_IMPORT_ABANDONED_AFTER`. A PROCESSING job with a task belongs to
    the worker orphan sweep. A job directory is then deleted unless its job is in
    `UPLOAD_STATUSES_USING_TEMP_FILES`; this catches finished jobs whose
    worker died before cleaning up and directories of deleted jobs. Entries
    not named after a job are ignored.

    Returns:
        Number of job directories deleted.
    """
    now = timezone.now()
    # An upload_file or resolve request holding a job's row lock saves it
    # first (bumping updated_at), so a job receiving files is never failed.
    _fail_uploads(
        UploadJob.objects.filter(
            status=UploadJob.STATUS_UPLOADING,
            updated_at__lt=now - UPLOAD_ABANDONED_AFTER,
        ),
        ABANDONED_UPLOAD_ERROR,
    )
    _fail_uploads(
        UploadJob.objects.filter(
            status=UploadJob.STATUS_AWAITING_INPUT,
            updated_at__lt=now - UPLOAD_CHOICE_EXPIRES_AFTER,
        ),
        EXPIRED_UPLOAD_ERROR,
    )
    _fail_uploads(
        UploadJob.objects.filter(
            status=UploadJob.STATUS_PROCESSING,
            task_id="",
            updated_at__lt=now - INLINE_IMPORT_ABANDONED_AFTER,
        ),
        INTERRUPTED_IMPORT_ERROR,
    )

    # List directories before reading jobs: a job exists before its directory
    # does, so one created during the sweep is never mistaken for an orphan.
    job_dirs = {
        int(entry.name): entry
        for entry in Path(get_upload_temp_dir()).iterdir()
        if entry.name.isascii() and entry.name.isdigit() and entry.is_dir()
    }
    in_use = set(
        UploadJob.objects.filter(
            pk__in=job_dirs, status__in=UPLOAD_STATUSES_USING_TEMP_FILES
        ).values_list("pk", flat=True)
    )
    orphans = [path for job_id, path in job_dirs.items() if job_id not in in_use]
    for path in orphans:
        shutil.rmtree(path, ignore_errors=True)
    return len(orphans)


def _fail_uploads(jobs: "QuerySet[UploadJob]", error: str) -> None:
    """Mark uploads FAILED, adding ``error`` to the errors they already have.

    The rows are locked and the filter checked again after the lock, so a
    request that has just changed a job (resolving it, say) is left alone.

    Args:
        jobs: Uploads to fail
        error: Message for the user; ``{count}`` becomes the number of files
            still waiting for a system choice
    """
    now = timezone.now()
    with transaction.atomic():
        for job in jobs.select_for_update():
            job.errors = [
                *job.errors,
                error.format(count=len(job.unidentified_files)),
            ]
            job.status = UploadJob.STATUS_FAILED
            job.unidentified_files = []
            job.completed_at = now
            job.save(
                update_fields=["status", "errors", "unidentified_files", "completed_at"]
            )


def sweep_stale_upload_parts() -> int:
    """Delete staging files that killed imports left in system folders.

    `move_uploaded_file` stages each upload as a hidden file in
    ``<library_root>/<slug>/``, so only those folders are listed, one level
    deep. They are listed only within `UPLOAD_PART_SWEEP_WINDOW` of a failed
    upload and never while an upload is importing, and only staging files
    unchanged for `STALE_UPLOAD_PART_AGE` (newest of mtime and ctime) go.

    Returns:
        Number of staging files deleted.
    """
    now = timezone.now()
    library_root = get_library_root()
    if (
        not library_root
        or not UploadJob.objects.filter(
            status=UploadJob.STATUS_FAILED,
            completed_at__gte=now - UPLOAD_PART_SWEEP_WINDOW,
        ).exists()
        or UploadJob.objects.filter(status=UploadJob.STATUS_PROCESSING).exists()
    ):
        return 0

    cutoff = (now - STALE_UPLOAD_PART_AGE).timestamp()
    removed = 0
    for slug in System.objects.values_list("slug", flat=True):
        folder = Path(library_root, slug)
        for part in folder.glob(f"{UPLOAD_PART_PREFIX}*{UPLOAD_PART_SUFFIX}"):
            try:
                info = part.stat()
                if max(info.st_mtime, info.st_ctime) < cutoff:
                    part.unlink()
                    removed += 1
            except OSError as e:
                logger.warning("Could not delete stale upload file %s: %s", part, e)
    return removed


def compute_destination_path(filename: str, system_slug: str) -> str:
    """Compute final destination path for uploaded file.

    Args:
        filename: The filename to store
        system_slug: The system slug for subfolder

    Returns:
        Full path where the file should be stored.

    Raises:
        ValueError: If library_root is not configured.
    """
    library_root = get_library_root()
    if not library_root:
        raise ValueError("library_root setting not configured")

    return os.path.join(library_root, system_slug, filename)


def detect_system_from_extension(file_path: str) -> System | None:
    """Detect system from file extension only (no folder context).

    Uses exclusive extension mapping to identify systems.
    Only works for extensions that uniquely identify a system. An extension
    that usually marks a document (.md) counts only when the file is binary.

    Args:
        file_path: Path of the uploaded file

    Returns:
        System object if detected, None otherwise.
    """
    ext = get_full_extension(Path(file_path).name)
    if is_non_rom_extension(ext) and not is_binary_file(file_path):
        return None
    return build_exclusive_extension_map(list(System.objects.all())).get(ext)


def systems_accepting_upload(file_path: str, filename: str) -> list[System]:
    """Systems an upload can be stored under so that rescans keep it.

    Uploads go to ``<library_root>/<slug>/``, where a scan imports a file only
    with an extension the folder's system takes or claims exclusively
    (archives always). A document extension (.md) counts only for its
    exclusive claimant, and only when the file is binary: a text file is
    never a ROM.

    Args:
        file_path: Path of the uploaded file
        filename: Name it was uploaded under

    Returns:
        The accepting systems, by name.
    """
    systems = list(System.objects.order_by("name"))
    ext = get_full_extension(filename)
    claimant = build_exclusive_extension_map(systems).get(ext)
    if is_non_rom_extension(ext):
        return [claimant] if claimant and is_binary_file(file_path) else []
    return [
        system
        for system in systems
        if system == claimant or is_acceptable_extension(ext, system)
    ]


def check_duplicate(filename: str, system: System, crc32: str = "") -> bool:
    """Check if ROM already exists in library for this system.

    A ROM of the same file name is a duplicate. With a CRC32, a same-named
    ROM holding another CRC32 is a different dump instead (archive folders
    holding builds named alike), which gets a numbered name when stored
    (`get_unique_filepath`); such a numbered ROM holding this CRC32 is then a
    duplicate too. Other names never count: disc games may hold identical
    tracks.

    Args:
        filename: The filename to check
        system: The system to check against
        crc32: The file's CRC32, when known (archive member headers)

    Returns:
        True if the file is already in the library for this system.
    """
    roms = ROM.objects.filter(rom_set__game__system=system)
    if not crc32:
        return roms.filter(file_name=filename).exists()
    crc32 = crc32.lower()
    if roms.filter(file_name=filename, crc32__in=["", crc32]).exists():
        return True
    stem, ext = _split_extension(filename)
    numbered = re.compile(rf"{re.escape(stem)}_\d+{re.escape(ext)}")
    return any(
        numbered.fullmatch(name)
        for name in roms.filter(crc32=crc32).values_list("file_name", flat=True)
    )


def build_extension_map_for_frontend() -> dict[str, str]:
    """Build extension to system slug map for frontend preview.

    Returns:
        Dict mapping extension (e.g., ".gba") to system slug (e.g., "gba")
    """
    all_systems = list(System.objects.all())
    exclusive_map = build_exclusive_extension_map(all_systems)

    return {ext: system.slug for ext, system in exclusive_map.items()}


def ensure_destination_dir(system_slug: str) -> str:
    """Ensure destination directory exists for a system.

    Args:
        system_slug: The system slug

    Returns:
        Path to the system directory.

    Raises:
        ValueError: If library_root is not configured.
    """
    library_root = get_library_root()
    if not library_root:
        raise ValueError("library_root setting not configured")

    dest_dir = os.path.join(library_root, system_slug)
    os.makedirs(dest_dir, exist_ok=True)
    return dest_dir


def _split_extension(filename: str) -> tuple[str, str]:
    """Split a filename into stem and extension, keeping the extension's case."""
    base, lowered_ext = get_stem_and_extension(filename)
    return base, filename[len(base) :] if lowered_ext else ""


def get_unique_filepath(dest_dir: str, filename: str) -> str:
    """Get a unique filepath, appending _1, _2 etc if file exists.

    Args:
        dest_dir: Destination directory
        filename: Desired filename

    Returns:
        Path that doesn't already exist.
    """
    dest_path = os.path.join(dest_dir, filename)

    if not os.path.lexists(dest_path):
        return dest_path

    base, ext = _split_extension(filename)
    counter = 1
    while os.path.lexists(dest_path):
        dest_path = os.path.join(dest_dir, f"{base}_{counter}{ext}")
        counter += 1

    return dest_path


def move_uploaded_file(temp_path: str, dest_dir: str, filename: str) -> str:
    """Move an upload without overwriting concurrent uploads or existing files.

    The file first moves to a hidden sibling, which takes long when the upload
    directory is on another filesystem. Only the complete file then gets its
    final name, so a scan running meanwhile never sees a partial ROM. The name
    is reserved with exclusive creation; a competing upload that selected the
    same name retries with a new suffix. Failures remove whatever was written.
    """
    if not filename or filename in {".", ".."} or Path(filename).name != filename:
        raise ValueError("Upload filename must not contain a directory path")

    handle, staged_path = tempfile.mkstemp(
        dir=dest_dir, prefix=UPLOAD_PART_PREFIX, suffix=UPLOAD_PART_SUFFIX
    )
    os.close(handle)
    try:
        shutil.move(temp_path, staged_path)
        while True:
            dest_path = get_unique_filepath(dest_dir, filename)
            try:
                with open(dest_path, "xb"):
                    pass
            except FileExistsError:
                continue
            break
        try:
            # Files extracted from archives start as private (0600) temp files
            shutil.copymode(dest_path, staged_path)
            os.replace(staged_path, dest_path)
        except BaseException:
            Path(dest_path).unlink(missing_ok=True)
            raise
    finally:
        Path(staged_path).unlink(missing_ok=True)
    return dest_path


def identify_system_by_hash(
    crc32: str = "",
    sha1: str = "",
    md5: str = "",
) -> System | None:
    """Identify system from ROM hash via Hasheous lookup.

    Unlike the regular lookup functions, this doesn't require a system
    upfront - it returns the system identified from the Hasheous response.

    Args:
        crc32: CRC32 hash (8 hex chars)
        sha1: SHA1 hash (40 hex chars)
        md5: MD5 hash (32 hex chars)

    Returns:
        System object if identified, None otherwise.
    """
    from .lookup.hasheous import PLATFORM_TO_SLUG, HasheousLookupService

    service = HasheousLookupService()

    # Try each hash type in order of reliability
    for hash_type, hash_value in [("sha1", sha1), ("md5", md5), ("crc32", crc32)]:
        if not hash_value:
            continue

        # Use internal _api_lookup to get raw response
        if hash_type == "sha1":
            result = service._api_lookup(sha1=hash_value)
        elif hash_type == "md5":
            result = service._api_lookup(md5=hash_value)
        else:
            result = service._api_lookup(crc=hash_value)

        if not result:
            continue

        # Extract platform from response and map to our system
        platform_name = (result.get("platform") or {}).get("name") or ""
        if not platform_name:
            continue

        system_slug = PLATFORM_TO_SLUG.get(platform_name)
        if not system_slug:
            logger.debug(
                "Hasheous returned unknown platform '%s' for hash %s",
                platform_name,
                hash_value[:8],
            )
            continue

        try:
            system = System.objects.get(slug=system_slug)
            logger.info(
                "Identified system '%s' from %s=%s via Hasheous",
                system.name,
                hash_type,
                hash_value[:8],
            )
            return system
        except System.DoesNotExist:
            logger.warning(
                "System slug '%s' from Hasheous not found in database",
                system_slug,
            )
            continue

    return None


def identify_rom_by_hash(file_path: str) -> System | None:
    """Identify system for a ROM file via hash lookup.

    For CHD files, extracts the internal SHA1 hash (same as scanner.py).
    For other files, computes CRC32.

    Args:
        file_path: Path to the ROM file

    Returns:
        System object if identified, None otherwise.
    """
    from .chd import extract_chd_sha1, is_chd_file

    try:
        filename = os.path.basename(file_path)

        # CHD files need internal SHA1 (same pattern as scanner.py:1010-1018)
        if is_chd_file(filename):
            sha1 = extract_chd_sha1(file_path)
            if sha1:
                return identify_system_by_hash(sha1=sha1)
            logger.debug("Could not extract SHA1 from CHD: %s", filename)
            return None

        # Regular files use CRC32
        crc32 = compute_file_crc32(file_path)
        return identify_system_by_hash(crc32=crc32)
    except Exception as e:
        logger.warning("Failed to compute hash for %s: %s", file_path, e)
        return None


def detect_systems_from_archive(archive_path: str) -> list[ArchiveMember]:
    """Detect systems for all ROM files inside an archive.

    Examines each file in the archive and attempts to identify its system
    using extension matching first, then Hasheous CRC32 lookup as fallback;
    Hasheous naming a system that does not take the file's extension leaves
    it unidentified, unless that system keeps whole archives as its ROMs
    (arcade chip files). Non-ROM files (by extension or name) and nested
    archives are not ROM files. BIOS files (by name or folder) are listed
    unlooked-up with reason "bios": a scan skips them.

    Args:
        archive_path: Path to the archive file (.zip or .7z)

    Returns:
        One ArchiveMember per ROM or BIOS file, in archive order; its system
        is None when the file cannot be identified or is a BIOS. Empty for
        unreadable archives.
    """
    try:
        contents = list_archive_contents(archive_path)
    except Exception as e:
        logger.warning("Failed to read archive %s: %s", archive_path, e)
        return []

    # Build exclusive extension map once
    all_systems = list(System.objects.all())
    exclusive_map = build_exclusive_extension_map(all_systems)

    roms: list[ArchiveMember] = []

    for item in contents:
        filename = Path(item.name).name
        ext = get_full_extension(filename)

        # Skip non-ROM files
        if is_non_rom_extension(ext) or filename.lower() in load_non_rom_filenames():
            continue

        # Skip nested archives
        if is_archive_file(filename):
            continue

        if is_bios_file(filename, item.name):
            roms.append(ArchiveMember(item, None, "bios"))
            continue

        # Try exclusive extension first, then a Hasheous CRC32 lookup. A
        # system whose folder would not keep the file loose identifies
        # nothing; an archive-as-ROM system keeps the whole archive.
        system = exclusive_map.get(ext)
        if system is None and item.crc32:
            system = identify_system_by_hash(crc32=item.crc32)
            if (
                system is not None
                and not system.archive_as_rom
                and not is_acceptable_extension(ext, system)
            ):
                system = None
        if system:
            logger.debug("Identified %s in archive as %s", filename, system.slug)
        roms.append(ArchiveMember(item, system))

    return roms


def import_resolved_upload_file(
    job: UploadJob, temp_path: str, filename: str, system: System
) -> dict:
    """Import an uploaded file under the system the user picked for it.

    Archives are imported like a scan would: an archive-as-ROM system keeps
    the archive as the game, a single-game archive stays intact, and a
    multi-game archive is split into its ROMs, one preferred dump per
    release (GoodMerge packs). Never raises for a bad file,
    and a failed import leaves no file in the library. The job is only read;
    the caller updates its counters and status.

    Args:
        job: Upload the file belongs to; its fetch_metadata option applies
        temp_path: Path of the file in the upload's temp directory; gone
            after a success
        filename: Name the file was uploaded under
        system: System the user picked

    Returns:
        ``{"success": True, "added": n, "skipped": n}`` (skipped files are
        duplicates and BIOS files) or ``{"success": False, "error": str}``.
        When only some ROMs of an archive failed, the error names them and
        added/skipped count the others. A ``warning`` names the BIOS files
        an archive's split left out.
    """
    from .tasks import import_uploaded_file

    try:
        results = list(
            import_uploaded_file(temp_path, filename, system, job.fetch_metadata)
        )
    except Exception as e:
        logger.exception("Failed to import upload %s", filename)
        return {"success": False, "error": str(e)}

    failures = [
        (name, result["error"]) for name, result in results if not result["success"]
    ]
    if len(results) == 1 and failures:
        return {"success": False, "error": failures[0][1]}
    summary: dict = {
        key: sum(result.get(key, 0) for _, result in results)
        for key in ("added", "skipped")
    }
    warnings = [
        f"{name}: {result['warning']}"
        for name, result in results
        if "warning" in result
    ]
    if warnings:
        summary["warning"] = "; ".join(warnings)
    if failures:
        details = "; ".join(f"{name}: {error}" for name, error in failures)
        error = f"{len(failures)} of {len(results)} ROMs failed: {details}"
        return {"success": False, "error": error, **summary}
    return {"success": True, **summary}
