"""Multi-game download bundling service.

This module provides functions to create ZIP bundles containing multiple games.
Designed to be reusable by the Collections feature (Phase 2).
"""

import os
import tempfile
import zipfile
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Callable, Generator

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from .download import get_rom_file, roms_have_file_references
from .image_utils import prepare_image_for_device
from .models import DownloadJob, Game, ROMSet

# A finished bundle stays downloadable this long; a failed job's record is
# kept as long so the user can read its error.
BUNDLE_LIFETIME = timedelta(hours=1)


@dataclass
class BundleProgress:
    """Progress tracking for bundle creation."""

    total_games: int
    games_processed: int = 0
    current_game: str = ""
    bytes_written: int = 0
    images_added: int = 0


def get_download_bundle_dir() -> Path:
    """Get the directory holding multi-game download bundles.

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


def get_default_romset(game: Game) -> ROMSet | None:
    """Get the ROMSet to use for a game download.

    Uses scoring-based selection to pick the best available ROMSet,
    considering region priority and archive type (standalone preferred).

    Args:
        game: Game instance

    Returns:
        ROMSet to download, or None if no available ROMs
    """
    from .romset_scoring import get_best_romset

    return get_best_romset(game)


def iter_game_files(
    game: Game,
) -> Generator[tuple[str, str], None, None]:
    """Yield (filename_in_zip, temp_or_real_file_path) tuples for a game.

    Adds disc numbers unless a descriptor or playlist requires original names.

    Args:
        game: Game instance to get files for

    Yields:
        Tuple of (filename_for_zip, file_path_to_add)
    """
    rom_set = get_default_romset(game)
    if not rom_set:
        return

    roms = list(rom_set.roms.all())
    preserve_filenames = roms_have_file_references(roms)
    for rom in roms:
        with get_rom_file(rom) as (file_path, filename):
            # For multi-disc, include disc number
            if rom.disc is not None and not preserve_filenames:
                name_stem = Path(filename).stem
                extension = Path(filename).suffix
                filename = f"{name_stem} (Disc {rom.disc}){extension}"

            yield (filename, file_path)


def _add_game_image_to_zip(
    zipf: zipfile.ZipFile,
    game: Game,
    device,
    rom_filename: str,
) -> bool:
    """Add game image to ZIP archive.

    Args:
        zipf: Open ZipFile to write to
        game: Game to get image for
        device: Device with image configuration
        rom_filename: ROM filename (used for image path building)

    Returns:
        True if image was added, False otherwise
    """
    if not device or not device.include_images:
        return False

    # Get image path from device configuration
    image_path = device.get_image_path(game.system.slug, rom_filename)
    if not image_path:
        return False

    # Prepare image data
    result = prepare_image_for_device(
        game=game,
        image_type=device.image_type,
        max_width=device.image_max_width,
    )
    if not result:
        return False

    image_data, ext = result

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
) -> None:
    """Create ZIP bundle containing multiple games.

    Games are organized into folders by game name. Multi-disc games have their
    ROMs added directly to the game folder (not nested archives).

    Handles missing files gracefully by skipping them and adding a
    "missing_files.txt" log to the ZIP. The ZIP is removed if bundling fails.

    Args:
        games: List of Game instances to bundle
        zip_path: Where to write the ZIP (see `get_bundle_path`)
        progress_callback: Optional callback called as games are processed
        device_id: Optional Device ID for device-specific path configuration

    Raises:
        ValueError: If no games provided or all games have no available ROMs
    """
    if not games:
        raise ValueError("No games provided for bundling")

    # Filter to games with available ROMs
    games_with_roms = [g for g in games if get_default_romset(g) is not None]
    if not games_with_roms:
        raise ValueError("No games have available ROMs")

    # Get device config if specified
    device = None
    if device_id:
        from devices.models import Device

        device = Device.objects.filter(pk=device_id).first()

    progress = BundleProgress(total_games=len(games_with_roms))

    try:
        missing_files = []
        added_files = 0

        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as zipf:
            for game in games_with_roms:
                progress.current_game = game.name

                # Create game folder path - sanitize name for filesystem
                game_folder = _sanitize_filename(game.name)

                try:
                    first_rom_filename = None
                    for filename, file_path in iter_game_files(game):
                        # Track first ROM filename for image path building
                        if first_rom_filename is None:
                            first_rom_filename = filename

                        # Full path in ZIP
                        if device:
                            # Use device-specific path configuration
                            zip_internal_path = device.get_rom_path(
                                system_slug=game.system.slug,
                                game_name=game_folder,
                                filename=filename,
                            )
                        else:
                            # Default: GameName/filename.ext
                            zip_internal_path = f"{game_folder}/{filename}"

                        zipf.write(file_path, zip_internal_path)
                        progress.bytes_written += Path(file_path).stat().st_size
                        added_files += 1

                    # Add image for this game (after all ROMs added)
                    if first_rom_filename and device and device.include_images:
                        if _add_game_image_to_zip(
                            zipf, game, device, first_rom_filename
                        ):
                            progress.images_added += 1

                except (FileNotFoundError, IOError, OSError) as e:
                    # Log the missing file and continue with next game
                    missing_files.append(f"{game.name}: {e}")

                progress.games_processed += 1
                if progress_callback:
                    progress_callback(progress)

            # Add missing files log if any files were skipped
            if missing_files:
                missing_content = "The following games could not be included:\n\n"
                missing_content += "\n".join(missing_files)
                zipf.writestr("missing_files.txt", missing_content)

        # Raise error only if ALL files failed
        if added_files == 0 and missing_files:
            raise ValueError(f"All game files are missing: {', '.join(missing_files)}")

    except Exception:
        zip_path.unlink(missing_ok=True)
        raise


def _sanitize_filename(name: str) -> str:
    """Sanitize a string for use as a filename/folder name.

    Removes/replaces characters that are problematic in filenames.
    """
    # Replace problematic characters
    replacements = {
        "/": "-",
        "\\": "-",
        ":": " -",
        "*": "",
        "?": "",
        '"': "'",
        "<": "",
        ">": "",
        "|": "-",
    }
    for char, replacement in replacements.items():
        name = name.replace(char, replacement)

    # Trim whitespace and dots from ends
    return name.strip(". ")


def sweep_download_bundles() -> int:
    """Delete expired download jobs and every bundle no live job owns.

    Completed jobs expire `BUNDLE_LIFETIME` after completion; failed jobs are
    dropped `BUNDLE_LIFETIME` after they failed. A bundle is kept only while
    its job is pending, running, or completed and unexpired. Any other bundle
    is deleted: one of a failed job (`cleanup_orphaned_jobs` fails the jobs of
    killed workers), of a deleted job, or of an expired one.

    Returns:
        Number of bundle files deleted.
    """
    now = timezone.now()
    DownloadJob.objects.filter(
        Q(expires_at__lt=now)
        | Q(status=DownloadJob.STATUS_FAILED, completed_at__lt=now - BUNDLE_LIFETIME)
    ).delete()

    # List files before reading jobs: a job exists before its bundle does, so
    # a bundle started during the sweep is never mistaken for an orphan.
    bundles = {
        int(path.stem): path
        for path in get_download_bundle_dir().glob("*.zip")
        if path.stem.isdigit()
    }
    owned = set(
        DownloadJob.objects.filter(pk__in=bundles)
        .exclude(status=DownloadJob.STATUS_FAILED)
        .values_list("pk", flat=True)
    )
    orphans = [path for job_id, path in bundles.items() if job_id not in owned]
    for path in orphans:
        path.unlink(missing_ok=True)
    return len(orphans)
