"""Image processing utilities for device exports and game image uploads."""

import io
import logging
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from django.conf import settings
from PIL import Image

if TYPE_CHECKING:
    from django.core.files.uploadedfile import UploadedFile

    from library.models import Game, GameImage

logger = logging.getLogger(__name__)


def validate_metadata_path(path: str | None) -> tuple[bool, str]:
    """Validate that a metadata storage path is usable.

    Args:
        path: The path to validate

    Returns:
        Tuple of (is_valid, status_message)
    """
    if not path:
        return False, "No path configured"

    path_obj = Path(path)

    if path_obj.exists():
        if not path_obj.is_dir():
            return False, "Path exists but is not a directory"
        # Test writability
        try:
            test_file = path_obj / ".romhoard_write_test"
            test_file.touch()
            test_file.unlink()
            return True, "Path exists and is writable"
        except OSError:
            return False, "Path exists but is not writable"

    # Path doesn't exist - check if parent is writable
    parent = path_obj.parent
    if not parent.exists():
        return False, "Parent directory does not exist"

    try:
        path_obj.mkdir(parents=False, exist_ok=True)
        return True, "Created directory successfully"
    except OSError as e:
        return False, f"Cannot create directory: {e}"


# Max dimensions for uploaded images
COVER_MAX_WIDTH = 1200
COVER_MAX_HEIGHT = 1200
SCREENSHOT_MAX_WIDTH = 1920
SCREENSHOT_MAX_HEIGHT = 1080


def _get_images_dir() -> Path:
    """Get computed default directory for storing images (no DB check)."""
    # Check dedicated image storage path first
    image_path = getattr(settings, "IMAGE_STORAGE_PATH", None)
    if image_path:
        return Path(image_path)
    # Fallback to ROM library root
    library_root = getattr(settings, "ROM_LIBRARY_ROOT", None)
    if library_root:
        return Path(library_root) / "images"
    if settings.MEDIA_ROOT:
        return Path(settings.MEDIA_ROOT) / "images"
    # Default to data/images/ in the project directory
    return settings.BASE_DIR / "data" / "images"


def get_image_storage_path() -> Path:
    """Get image storage path from DB setting, env var, or computed default.

    This is the single source of truth for where metadata images are stored.
    Checks in order:
    1. Database setting (metadata_image_path)
    2. Environment variable (IMAGE_STORAGE_PATH)
    3. Computed default from _get_images_dir()

    Returns:
        Path to the image storage directory
    """
    from library.models import Setting

    # Check database setting first
    setting = Setting.objects.filter(key="metadata_image_path").first()
    if setting and setting.value:
        return Path(setting.value)

    # Fall back to computed default (checks env var internally)
    return _get_images_dir()


def get_game_images_dir(game: "Game") -> Path:
    """Get the storage directory for a game's uploaded images.

    Creates the directory if it doesn't exist.

    Args:
        game: Game instance

    Returns:
        Path to the game's images directory
    """
    images_dir = get_image_storage_path() / "games" / game.system.slug / str(game.pk)
    images_dir.mkdir(parents=True, exist_ok=True)
    return images_dir


def _resolve_image_format(format_or_ext: str) -> tuple[str, str]:
    """Resolve an extension or Pillow format name to ``(PIL_FORMAT, extension)``."""
    normalized = format_or_ext.strip().lstrip(".").lower()
    if normalized in ("jpg", "jpeg"):
        return "JPEG", ".jpg"
    if normalized == "webp":
        return "WEBP", ".webp"
    return "PNG", ".png"


def _convert_image_for_format(img: Image.Image, output_format: str) -> Image.Image:
    """Convert an image to a Pillow mode compatible with ``output_format``.

    JPEG output composites alpha-bearing modes (``RGBA``, ``LA``, ``PA``, and
    palette ``P`` with transparency) onto a white RGB background and converts
    other non-RGB modes (such as ``CMYK`` or ``L``) to ``RGB``.
    """
    fmt = output_format.upper()
    has_palette_transparency = img.mode == "P" and "transparency" in img.info

    if fmt == "JPEG":
        if img.mode in ("RGBA", "LA", "PA") or has_palette_transparency:
            rgba = img.convert("RGBA")
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.getchannel("A"))
            return background
        if img.mode != "RGB":
            return img.convert("RGB")
        return img

    if img.mode in ("LA", "PA") or has_palette_transparency:
        return img.convert("RGBA")
    if img.mode not in ("RGB", "RGBA", "L"):
        return img.convert("RGB")
    return img


def save_uploaded_image(
    game: "Game",
    uploaded_file: "UploadedFile",
    image_type: str,
    max_width: int | None = None,
    max_height: int | None = None,
) -> "GameImage":
    """Save an uploaded image file for a game.

    Processes the image (resize if needed), saves to disk, and creates
    a GameImage record.

    Args:
        game: Game instance
        uploaded_file: Django UploadedFile object
        image_type: Type of image ("cover", "screenshot", etc.)
        max_width: Maximum width (defaults based on image_type)
        max_height: Maximum height (defaults based on image_type)

    Returns:
        Created GameImage instance

    Raises:
        ValueError: If image processing fails
    """
    from library.models import GameImage

    # Set defaults based on image type
    if max_width is None:
        max_width = COVER_MAX_WIDTH if image_type == "cover" else SCREENSHOT_MAX_WIDTH
    if max_height is None:
        max_height = (
            COVER_MAX_HEIGHT if image_type == "cover" else SCREENSHOT_MAX_HEIGHT
        )

    # Save with an extension matching the actual encoded format.
    raw_ext = Path(uploaded_file.name or "").suffix.lower()
    if raw_ext in (".jpg", ".jpeg"):
        ext = raw_ext
        output_format = "JPEG"
    else:
        ext = ".png"
        output_format = "PNG"
    unique_name = f"{image_type}_{uuid.uuid4().hex[:8]}{ext}"

    # Get save directory
    save_dir = get_game_images_dir(game)
    save_path = save_dir / unique_name

    try:
        # Process and save image
        with Image.open(uploaded_file) as img:
            img = _convert_image_for_format(img, output_format)

            # Resize if needed (maintain aspect ratio)
            original_width, original_height = img.size
            if original_width > max_width or original_height > max_height:
                ratio = min(max_width / original_width, max_height / original_height)
                new_width = max(1, int(original_width * ratio))
                new_height = max(1, int(original_height * ratio))
                img = img.resize((new_width, new_height), Image.Resampling.LANCZOS)
                logger.debug(
                    f"Resized uploaded image from {original_width}x{original_height} "
                    f"to {new_width}x{new_height}"
                )

            # Save to disk
            if output_format == "JPEG":
                img.save(save_path, format="JPEG", quality=90)
            else:
                img.save(save_path, format="PNG")

        # Get file size
        file_size = save_path.stat().st_size

        # Create GameImage record
        game_image = GameImage.objects.create(
            game=game,
            file_path=str(save_path),
            file_name=unique_name,
            file_size=file_size,
            image_type=image_type,
            source="uploaded",
        )

        logger.info(
            f"Saved uploaded {image_type} image for game {game.pk}: {save_path}"
        )
        return game_image

    except Exception as e:
        # Clean up file if it was created
        if save_path.exists():
            save_path.unlink()
        logger.error(f"Failed to save uploaded image: {e}")
        raise ValueError(f"Failed to process image: {e}") from e


def get_game_image(game: "Game", image_type: str = "cover") -> "GameImage | None":
    """Get the preferred image for a game.

    Tries to get the specified image type first, then falls back to other types.

    Args:
        game: Game instance
        image_type: Preferred image type ("cover", "screenshot", "mix")

    Returns:
        GameImage instance or None if no image available
    """
    # Try preferred type first
    image = game.images.filter(image_type=image_type).first()
    if image:
        return image

    # Fallback order: cover -> mix -> screenshot
    fallback_order = ["cover", "mix", "screenshot"]
    for fallback_type in fallback_order:
        if fallback_type != image_type:
            image = game.images.filter(image_type=fallback_type).first()
            if image:
                return image

    return None


def resize_image_to_width(
    source_path: str,
    max_width: int | None,
    output_format: str = "PNG",
) -> io.BytesIO:
    """Resize an image to max width, maintaining aspect ratio.

    Args:
        source_path: Path to source image file
        max_width: Maximum width in pixels (None = no resize)
        output_format: Output format (PNG, JPEG)

    Returns:
        BytesIO containing the (possibly resized) image data

    Raises:
        FileNotFoundError: If source file doesn't exist
        IOError: If image processing fails
    """
    output = io.BytesIO()
    target_format = output_format.upper()

    with Image.open(source_path) as img:
        original_width = img.width
        original_height = img.height

        if max_width and max_width > 0 and img.width > max_width:
            # Calculate new height maintaining aspect ratio
            ratio = max_width / img.width
            new_height = max(1, int(img.height * ratio))

            # Resize with high-quality resampling
            img = img.resize((max_width, new_height), Image.Resampling.LANCZOS)
            logger.debug(
                f"Resized image from {original_width}x{original_height} "
                f"to {max_width}x{new_height}"
            )

        img = _convert_image_for_format(img, target_format)

        # Save to BytesIO
        save_kwargs = {"quality": 95} if target_format == "JPEG" else {}
        img.save(output, format=target_format, **save_kwargs)

    output.seek(0)
    return output


def prepare_image_for_device(
    game: "Game",
    image_type: str,
    max_width: int | None,
    output_format: str | None = None,
) -> tuple[io.BytesIO, str] | None:
    """Prepare a game image for device transfer.

    Gets the preferred image for the game, resizes if needed, and returns
    the image data as a BytesIO object.

    Args:
        game: Game instance
        image_type: Preferred image type ("cover", "screenshot")
        max_width: Maximum width for resize (None = no resize)
        output_format: Optional target format or file extension (e.g. "PNG",
            "JPEG", ".png", ".jpg"). Defaults to matching the source file.

    Returns:
        Tuple of (image_data BytesIO, extension) or None if no image
    """
    image = get_game_image(game, image_type)
    if not image:
        return None

    source_path = image.file_path
    if not Path(source_path).exists():
        logger.warning(f"Image file not found: {source_path}")
        return None

    # Determine output format from explicit override or source extension
    if output_format:
        pil_format, ext = _resolve_image_format(output_format)
    else:
        source_ext = Path(source_path).suffix.lower()
        if source_ext in (".jpg", ".jpeg"):
            pil_format = "JPEG"
            ext = source_ext
        else:
            pil_format = "PNG"
            ext = ".png"

    try:
        image_data = resize_image_to_width(source_path, max_width, pil_format)
        return (image_data, ext)
    except Exception as e:
        logger.error(f"Failed to process image {source_path}: {e}")
        return None


def humanize_bytes(size_bytes: int | float) -> str:
    """Convert bytes to human-readable string.

    Args:
        size_bytes: Size in bytes

    Returns:
        Human-readable string like "1.5 GB"
    """
    size: float = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(size) < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} PB"


def get_downloaded_images_stats(old_base=None, new_base=None) -> dict:
    """Measure all metadata files, including cached artwork and JSON caches.

    Missing references remain in the count so a manually moved directory can
    be relinked. Their destination copy is used for size when available.
    """
    from .metadata_storage import metadata_inventory

    base = Path(old_base or get_image_storage_path()).resolve()
    total_size = 0
    missing = 0
    files = metadata_inventory(base)
    for path in files:
        candidate = path
        if not candidate.exists() and new_base:
            candidate = Path(new_base) / path.relative_to(base)
        try:
            total_size += candidate.stat().st_size
        except FileNotFoundError:
            missing += 1
    return {
        "count": len(files),
        "size_bytes": total_size,
        "size_human": humanize_bytes(total_size),
        "missing_count": missing,
    }


def move_downloaded_image(
    old_path: str | Path,
    old_base: str | Path,
    new_base: str | Path,
) -> tuple[Path | None, str | None]:
    """Move a metadata file, or adopt an identical/already moved copy.

    An existing destination is never overwritten. Both files are retained
    when their contents differ. Return the destination even when no copy is
    needed, so callers always update database references.
    """
    import hashlib
    import shutil

    from .metadata_storage import validate_storage_move

    old_path = Path(old_path)
    old_base = Path(old_base).resolve()
    new_base = Path(new_base).resolve()
    try:
        validate_storage_move(old_base, new_base)
        relative_path = old_path.relative_to(old_base)
        new_path = new_base / relative_path
        if old_path.resolve() != old_path or new_path.resolve() != new_path:
            return None, "Cannot migrate through a symbolic link"
        if new_path.exists():
            if not new_path.is_file():
                return None, f"Destination is not a file: {new_path}"
            if old_path.exists():

                def digest(path):
                    with path.open("rb") as stream:
                        return hashlib.file_digest(stream, "sha256").digest()

                if old_path.stat().st_size != new_path.stat().st_size or digest(
                    old_path
                ) != digest(new_path):
                    return None, f"Destination contains a different file: {new_path}"
            return new_path, "skipped"
        if not old_path.exists():
            return None, f"Source file not found: {old_path}"
        new_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(old_path), str(new_path))
        return new_path, None
    except (OSError, ValueError) as e:
        return None, str(e)


def delete_downloaded_image(
    file_path: str | Path,
    stop_at: Path | None = None,
) -> str | None:
    """Delete a downloaded image file from disk.

    Args:
        file_path: Path to the image file
        stop_at: Directory boundary that empty-directory cleanup will not
            remove or cross (defaults to the configured image storage path)

    Returns:
        None on success, error message on failure
    """
    file_path = Path(file_path)

    if not file_path.exists():
        return None  # Already gone, not an error

    try:
        file_path.unlink()
        logger.debug(f"Deleted image: {file_path}")

        boundary = stop_at if stop_at is not None else get_image_storage_path()
        _cleanup_empty_dirs(file_path.parent, stop_at=boundary)

        return None
    except Exception as e:
        return str(e)


def _cleanup_empty_dirs(
    directory: Path,
    max_depth: int = 3,
    stop_at: Path | None = None,
) -> None:
    """Remove empty directories up the tree without crossing ``stop_at``.

    Args:
        directory: Starting directory
        max_depth: Maximum number of parent levels to clean
        stop_at: Optional boundary directory; neither ``stop_at`` itself nor
            any directory outside/above it will ever be removed.
    """
    current = directory.resolve()
    stop_root = stop_at.resolve() if stop_at is not None else None
    for _ in range(max_depth):
        if stop_root is not None and (
            current == stop_root or not current.is_relative_to(stop_root)
        ):
            break
        if current == current.parent:
            break
        if not current.exists():
            current = current.parent
            continue

        try:
            # Only remove if empty
            if not any(current.iterdir()):
                current.rmdir()
                logger.debug(f"Removed empty directory: {current}")
                current = current.parent
            else:
                break
        except OSError:
            break
