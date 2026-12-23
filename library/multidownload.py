"""Multi-game download bundling service.

This module provides functions to create ZIP bundles containing multiple games.
Designed to be reusable by the Collections feature (Phase 2).
"""

import os
import shutil
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Callable, Generator

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from .download import deduplicate_zip_path, get_rom_file, plan_delivery
from .image_utils import prepare_image_for_device
from .models import DownloadJob, Game, ROMSet, SendJob
from .slugs import sanitize_filename

# A finished bundle stays downloadable this long; a failed job's record is
# kept as long so the user can read its error.
BUNDLE_LIFETIME = timedelta(hours=1)


@dataclass
class BundleProgress:
    """Progress tracking for bundle creation."""

    total_games: int
    games_processed: int = 0
    games_included: int = 0
    games_failed: int = 0
    current_game: str = ""
    bytes_written: int = 0
    images_added: int = 0
    missing_files: list[str] = field(default_factory=list)


def get_download_bundle_dir() -> Path:
    """Get the directory holding download bundles and extraction folders.

    It holds each download job's bundle (`get_bundle_path`) and the folders
    download and send jobs extract archived ROMs into (`<job_id>/`,
    `get_send_temp_dir`), all named after their job so `sweep_download_bundles`
    finds those of killed workers.

    Creates the directory if it doesn't exist.

    Returns:
        Path to the bundle directory.
    """
    base = getattr(settings, "DOWNLOAD_BUNDLE_DIR", None)
    if not base:
        base = os.path.join(tempfile.gettempdir(), "romhoard_downloads")
    os.makedirs(base, exist_ok=True)
    return Path(base)


def get_bundle_path(job_id: int) -> Path:
    """Return the path a DownloadJob's bundle is written to.

    The name derives from the job ID so `sweep_download_bundles` can find the
    partial bundle of a killed worker, which never records `file_path`.

    Args:
        job_id: DownloadJob primary key

    Returns:
        Path of the job's bundle inside the bundle directory.
    """
    return get_download_bundle_dir() / f"{job_id}.zip"


def get_send_temp_dir(job_id: int) -> Path:
    """Return the folder a SendJob extracts archived ROMs into.

    Args:
        job_id: SendJob primary key

    Returns:
        Path of the job's folder inside the bundle directory.
    """
    return get_download_bundle_dir() / f"send-{job_id}"


def get_default_romset(game: Game) -> ROMSet | None:
    """Get the ROMSet to use for a game download.

    Uses ``game.default_rom_set`` when present and non-empty, falling back
    to scoring-based selection via ``get_best_romset(game)``.

    Args:
        game: Game instance

    Returns:
        ROMSet to download, or None if no available ROMs
    """
    if game.default_rom_set_id:
        default_rs = game.default_rom_set
        if default_rs is not None and default_rs.roms.exists():
            return default_rs

    from .romset_scoring import get_best_romset

    return get_best_romset(game)


def iter_romset_files(
    rom_set: ROMSet, temp_dir: Path | None = None
) -> Generator[tuple[str, str], None, None]:
    """Yield ``(path_in_game_folder, temp_or_real_file_path)`` for a ROMSet.

    The paths are the sanitized ones of `plan_delivery`: every file each ROM
    is delivered as, disc numbers added where no sheet or playlist names the
    files, folders kept where names would collide. Archived ROMs are
    extracted to temp files that are removed once the caller moves on.

    Args:
        rom_set: ROMSet whose ROMs to yield
        temp_dir: Folder to extract into; the system temp folder when None

    Yields:
        Tuple of (path_for_zip, file_path_to_add)
    """
    for file in plan_delivery(list(rom_set.roms.all())):
        with get_rom_file(file.rom, file.part.member, temp_dir) as (file_path, _):
            yield (file.path, file_path)


def _add_game_image_to_zip(
    zipf: zipfile.ZipFile,
    game: Game,
    device,
    rom_filename: str,
    used_paths: set[str] | None = None,
) -> bool:
    """Add game image to ZIP archive.

    Args:
        zipf: Open ZipFile to write to
        game: Game to get image for
        device: Device with image configuration
        rom_filename: Sanitized ROM filename (used for image path building)
        used_paths: Optional set of lowercased ZIP member paths already written

    Returns:
        True if image was added, False otherwise
    """
    if not device or not device.include_images:
        return False

    # Get image path from device configuration using the sanitized ROM filename
    image_path = device.get_image_path(
        game.system.slug, sanitize_filename(rom_filename)
    )
    if not image_path:
        return False

    # Derive target format from device path extension so .png paths receive PNG bytes
    target_ext = Path(image_path).suffix.lower()
    result = prepare_image_for_device(
        game=game,
        image_type=device.image_type,
        max_width=device.image_max_width,
        output_format=target_ext or None,
    )
    if not result:
        return False

    image_data, _ext = result

    if used_paths is not None:
        image_path = deduplicate_zip_path(image_path, used_paths)

    # Add to ZIP
    try:
        zipf.writestr(image_path, image_data.read())
        return True
    except Exception:
        return False


def create_multi_game_bundle(
    games: list[Game],
    zip_path: Path,
    progress_callback: Callable[[BundleProgress], None] | None = None,
    device_id: int | None = None,
    rom_set: ROMSet | None = None,
) -> BundleProgress:
    """Create ZIP bundle containing multiple games (or one specific ROMSet).

    Games are organized into folders by game name (prefixed with system slug
    when bundling games from multiple systems without a device). Multi-disc
    games have their ROMs added directly to the game folder (not nested
    archives).

    Handles missing files gracefully by skipping them and adding a
    "missing_files.txt" log to the ZIP. The ZIP is removed if bundling fails.
    Archived ROMs are extracted into a folder named after the ZIP
    (`<job_id>/` next to `<job_id>.zip`), removed when bundling ends; the
    bundle sweep removes the folder of a killed worker.

    Args:
        games: List of Game instances to bundle
        zip_path: Where to write the ZIP (see `get_bundle_path`)
        progress_callback: Optional callback called as games are processed
        device_id: Optional Device ID for device-specific path configuration
        rom_set: Optional explicit ROMSet to bundle instead of selecting the
            game's default ROMSet

    Returns:
        Final BundleProgress with included/failed counts and missing file notes.

    Raises:
        ValueError: If no games provided or all games have no available ROMs
    """
    if not games:
        raise ValueError("No games provided for bundling")

    resolved_romsets: dict[int, ROMSet] = {}
    games_with_roms: list[Game] = []
    games_without_roms: list[Game] = []

    if rom_set is not None:
        if not rom_set.roms.exists():
            raise ValueError("No games have available ROMs")
        target_game = games[0]
        resolved_romsets[target_game.pk] = rom_set
        games_with_roms = [target_game]
    else:
        for g in games:
            selected = get_default_romset(g)
            if selected is not None:
                resolved_romsets[g.pk] = selected
                games_with_roms.append(g)
            else:
                games_without_roms.append(g)

    if not games_with_roms:
        raise ValueError("No games have available ROMs")

    # Get device config if specified
    device = None
    if device_id:
        from devices.models import Device

        device = Device.objects.filter(pk=device_id).first()

    multi_system = len({g.system.slug for g in games_with_roms}) > 1
    progress = BundleProgress(total_games=len(games_with_roms))
    for g in games_without_roms:
        progress.games_failed += 1
        progress.missing_files.append(f"{g.name}: No available ROMs")

    work_dir = zip_path.with_suffix("")
    try:
        work_dir.mkdir(parents=True, exist_ok=True)
        added_files = 0
        used_paths: set[str] = set()

        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as zipf:
            for game in games_with_roms:
                progress.current_game = game.name

                # Create game folder path - sanitize name for filesystem
                game_folder = sanitize_filename(game.name)
                game_files_added = 0
                game_failed = False

                try:
                    first_rom_filename: str | None = None
                    for path, file_path in iter_romset_files(
                        resolved_romsets[game.pk], work_dir
                    ):
                        # Full path in ZIP
                        if device:
                            # Use device-specific path configuration
                            zip_internal_path = device.get_rom_path(
                                system_slug=game.system.slug,
                                game_name=game_folder,
                                filename=path,
                            )
                        elif multi_system:
                            zip_internal_path = (
                                f"{game.system.slug}/{game_folder}/{path}"
                            )
                        else:
                            # Default: GameName/filename.ext
                            zip_internal_path = f"{game_folder}/{path}"

                        zip_internal_path = deduplicate_zip_path(
                            zip_internal_path, used_paths
                        )
                        # Track the actual (possibly deduplicated) ROM filename
                        # in the ZIP so the paired image matches it.
                        if first_rom_filename is None:
                            first_rom_filename = Path(zip_internal_path).name

                        zipf.write(file_path, zip_internal_path)
                        progress.bytes_written += Path(file_path).stat().st_size
                        added_files += 1
                        game_files_added += 1

                    # Add image for this game (after all ROMs added)
                    if first_rom_filename and device and device.include_images:
                        if _add_game_image_to_zip(
                            zipf,
                            game,
                            device,
                            first_rom_filename,
                            used_paths=used_paths,
                        ):
                            progress.images_added += 1

                except (OSError, ValueError) as e:
                    # Missing file or unreadable archive member (ValueError
                    # covers unsafe member paths): log it, go to the next game
                    game_failed = True
                    progress.missing_files.append(f"{game.name}: {e}")

                if game_failed or game_files_added == 0:
                    progress.games_failed += 1
                else:
                    progress.games_included += 1

                progress.games_processed += 1
                if progress_callback:
                    progress_callback(progress)

            # Add missing files log if any files were skipped
            if progress.missing_files:
                missing_content = "The following games could not be included:\n\n"
                missing_content += "\n".join(progress.missing_files)
                zipf.writestr(
                    deduplicate_zip_path("missing_files.txt", used_paths),
                    missing_content,
                )

        # Raise error only if ALL files failed
        if added_files == 0 and progress.missing_files:
            raise ValueError(
                f"All game files are missing: {', '.join(progress.missing_files)}"
            )

        return progress

    except Exception:
        zip_path.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _job_entries(
    prefix: str = "", suffix: str = "", folders: bool = False
) -> dict[int, Path]:
    """Map job IDs to the bundle-directory files (or folders) named after them.

    Args:
        prefix: Text before the job ID in the name
        suffix: Text after the job ID in the name
        folders: Whether to list folders instead of files

    Returns:
        ``{job_id: path}``
    """
    entries = {}
    for path in get_download_bundle_dir().iterdir():
        name = path.name
        if path.is_dir() != folders or not (
            name.startswith(prefix) and name.endswith(suffix)
        ):
            continue
        job_id = name[len(prefix) : len(name) - len(suffix)]
        if job_id.isascii() and job_id.isdigit():
            entries[int(job_id)] = path
    return entries


def sweep_download_bundles() -> int:
    """Delete expired download jobs, and every bundle or folder no live job owns.

    Completed jobs expire `BUNDLE_LIFETIME` after completion; failed jobs are
    dropped `BUNDLE_LIFETIME` after they failed. A bundle is kept only while
    its job is pending, running, or completed and unexpired. Any other bundle
    is deleted: one of a failed job (`cleanup_orphaned_jobs` fails the jobs of
    killed workers), of a deleted job, or of an expired one. An extraction
    folder (`<job_id>/` of a download job, `send-<job_id>/` of a send job) is
    kept only while its job has not finished: a worker removes its folder
    when done, so any other was left by a killed worker.

    Returns:
        Number of bundles and folders deleted.
    """
    now = timezone.now()
    DownloadJob.objects.filter(
        Q(expires_at__lt=now)
        | Q(status=DownloadJob.STATUS_FAILED, completed_at__lt=now - BUNDLE_LIFETIME)
    ).delete()

    # List files before reading jobs: a job exists before its files do, so a
    # file started during the sweep is never mistaken for an orphan.
    bundles = _job_entries(suffix=".zip")
    bundle_folders = _job_entries(folders=True)
    send_folders = _job_entries(prefix="send-", folders=True)
    owned = set(
        DownloadJob.objects.filter(pk__in=bundles)
        .exclude(status=DownloadJob.STATUS_FAILED)
        .values_list("pk", flat=True)
    )
    bundling = set(
        DownloadJob.objects.filter(
            pk__in=bundle_folders,
            status__in=[DownloadJob.STATUS_PENDING, DownloadJob.STATUS_RUNNING],
        ).values_list("pk", flat=True)
    )
    sending = set(
        SendJob.objects.filter(
            pk__in=send_folders,
            status__in=[
                SendJob.STATUS_PENDING,
                SendJob.STATUS_TESTING,
                SendJob.STATUS_RUNNING,
            ],
        ).values_list("pk", flat=True)
    )
    orphans = [path for job_id, path in bundles.items() if job_id not in owned]
    for path in orphans:
        path.unlink(missing_ok=True)
    folders = [
        path for job_id, path in bundle_folders.items() if job_id not in bundling
    ] + [path for job_id, path in send_folders.items() if job_id not in sending]
    for path in folders:
        shutil.rmtree(path, ignore_errors=True)
    return len(orphans) + len(folders)
