"""JSON serialization and ZIP import/export for collections."""

import io
import json
import logging
import re
import uuid
import zipfile
import zlib
from datetime import date
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_slug
from django.db import transaction
from django.utils import timezone
from PIL import Image

from library.extensions import IMAGE_EXTENSIONS
from library.image_utils import get_image_storage_path
from library.merge import find_existing_game
from library.metadata.screenscraper import ScreenScraperClient
from library.models import Game, GameImage, MetadataJob, System
from library.queues import enqueue_job
from library.slugs import reserved_words, sanitize_filename
from library.tasks import run_metadata_job_for_game

from .cover_utils import (
    atomic_write_bytes,
    get_collection_cover_path,
    resize_cover_image,
)
from .models import Collection, CollectionEntry
from .search import prefetch_matched_games_for_entries

logger = logging.getLogger(__name__)

EXPORT_VERSION = "1.0"

# Pillow decoders for library.extensions.IMAGE_EXTENSIONS.
IMPORT_IMAGE_FORMATS = ("PNG", "JPEG", "WEBP", "GIF", "BMP")
MAX_IMPORT_IMAGE_BYTES = 50 * 1024 * 1024
VALID_COVER_SOURCES = (
    Collection.COVER_SOURCE_UPLOADED,
    Collection.COVER_SOURCE_GENERATED,
)
VALID_COVER_GENERATION_TYPES = tuple(
    choice[0] for choice in Collection.COVER_TYPE_CHOICES
)
_DISAMBIGUATED_IMAGE_TYPE_RE = re.compile(r"^(.+)_\d+$")


def _is_unsafe_zip_member(name: str) -> bool:
    """Return True if a ZIP member name attempts path traversal or uses absolute paths.

    Normalizes both POSIX (``/``) and Windows (``\\``) path separators.
    """
    if not name or "\x00" in name:
        return True
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or PurePosixPath(normalized).is_absolute():
        return True
    if PureWindowsPath(name).is_absolute() or (
        len(normalized) >= 2 and normalized[1] == ":"
    ):
        return True
    if ".." in normalized.split("/"):
        return True
    return False


def _read_image_member(zipf: zipfile.ZipFile, member_name: str) -> bytes:
    """Read one image from a collection ZIP, refusing anything unusable.

    The extension allowlist and Pillow's ``Image.verify()`` keep files a browser
    could execute (``.svg``, ``.html``, HTML named ``.png``) out of the image
    folder.

    Args:
        zipf: Open collection ZIP.
        member_name: Name of the image member.

    Returns:
        The image file's bytes.

    Raises:
        UnusableImageError: Unsupported type, too large, or corrupt.
    """
    ext = Path(member_name).suffix.lower()
    if ext not in IMAGE_EXTENSIONS:
        raise UnusableImageError(f"{member_name} (unsupported type)")
    if zipf.getinfo(member_name).file_size > MAX_IMPORT_IMAGE_BYTES:
        raise UnusableImageError(f"{member_name} (too large)")
    try:
        raw_bytes = zipf.read(member_name)
        with Image.open(io.BytesIO(raw_bytes), formats=IMPORT_IMAGE_FORMATS) as img:
            img.verify()
    except Exception as exc:
        # zipfile and Pillow raise many types here, SyntaxError included.
        logger.warning("Unusable image %s: %s", member_name, exc)
        raise UnusableImageError(f"{member_name} (invalid image)") from exc
    return raw_bytes


def _skipped_images_warning(skipped: list[str]) -> str:
    """Sum up skipped images in one message, naming only the first few."""
    message = f"Skipped {len(skipped)} unusable image(s): {', '.join(skipped[:3])}"
    if len(skipped) > 3:
        message += f" and {len(skipped) - 3} more"
    return message


def _build_safe_image_filename(
    base_name: str,
    image_type: str,
    ext: str,
    counter: int | None = None,
) -> str:
    """Build a GameImage filename guaranteed to fit ``max_length=255`` and 255 UTF-8 bytes."""
    max_len = GameImage._meta.get_field("file_name").max_length or 255
    suffix = (
        f"_{image_type}_{counter}{ext}"
        if counter is not None
        else f"_{image_type}{ext}"
    )
    max_chars = max(1, max_len - len(suffix))
    max_bytes = max(1, 255 - len(suffix.encode("utf-8")))

    truncated = base_name[:max_chars]
    while truncated and len(truncated.encode("utf-8")) > max_bytes:
        truncated = truncated[:-1]
    truncated = truncated.rstrip(". ") or "_"
    return f"{truncated}{suffix}"


def _parse_zip_image_type(filename: str, allowed_image_types: set[str]) -> str:
    """Extract a valid GameImage.image_type from a ZIP image filename.

    Handles disambiguated names like ``screenshot_2.png`` and ``unknown_2.png``.
    """
    stem = Path(filename).stem
    if stem == "unknown":
        return ""
    if stem in allowed_image_types:
        return stem
    match = _DISAMBIGUATED_IMAGE_TYPE_RE.match(stem)
    if match:
        base = match.group(1)
        if base == "unknown":
            return ""
        if base in allowed_image_types:
            return base
    return ""


def _game_has_metadata(game: Game) -> bool:
    """Return True if a game already has a ScreenScraper ID or descriptive metadata."""
    return bool(
        game.screenscraper_id
        or game.description
        or game.developer
        or game.publisher
        or game.release_date
        or game.players
        or game.rating is not None
        or game.genres.exists()
    )


def _queue_metadata_job_for_game(game: Game) -> None:
    """Create and enqueue a ScreenScraper MetadataJob for ``game`` atomically."""
    with transaction.atomic():
        temp_id = f"pending-{uuid.uuid4().hex[:8]}"
        job = MetadataJob.objects.create(task_id=temp_id, game=game)
        enqueue_job(job, run_metadata_job_for_game, metadata_job_id=job.pk)


def export_collection(collection: Collection) -> dict[str, Any]:
    """Export a collection to a portable JSON-serializable dict.

    Args:
        collection: Collection instance to export

    Returns:
        Dictionary ready for JSON serialization
    """
    entries_list = list(collection.entries.all().order_by("position"))
    matched_games = prefetch_matched_games_for_entries(entries_list)

    entries = []
    for entry in entries_list:
        entry_data = {
            "game_name": entry.game_name,
            "system_slug": entry.system_slug,
            "position": entry.position,
            "notes": entry.notes,
        }
        key = (entry.game_name.lower(), entry.system_slug)
        matched_game = matched_games.get(key)
        if matched_game and matched_game.screenscraper_id:
            entry_data["screenscraper_id"] = matched_game.screenscraper_id
        entries.append(entry_data)

    return {
        "romhoard_collection": {
            "version": EXPORT_VERSION,
            "exported_at": timezone.now().isoformat(),
        },
        "collection": {
            "slug": collection.slug,
            "name": collection.name,
            "description": collection.description,
            "creator": collection.creator,
            "is_public": collection.is_public,
            "is_community": collection.is_community,
            "tags": collection.tags,
            "created_at": collection.created_at.isoformat(),
            "updated_at": collection.updated_at.isoformat(),
            # Cover metadata
            "has_cover": collection.has_cover,
            "cover_source": collection.cover_source,
            "cover_generation_type": collection.cover_generation_type,
        },
        "entries": entries,
    }


class ImportError(Exception):
    """Raised when import validation fails."""

    pass


class UnusableImageError(Exception):
    """Raised for a ZIP image that cannot be imported; names the image."""


class ValidationResult:
    """Result of ZIP validation."""

    def __init__(
        self,
        is_valid: bool,
        errors: list[str] | None = None,
        warnings: list[str] | None = None,
        info: list[str] | None = None,
        compressed_size: int = 0,
        uncompressed_size: int = 0,
        has_collection_json: bool = False,
        has_cover: bool = False,
        game_count: int = 0,
        image_count: int = 0,
    ):
        self.is_valid = is_valid
        self.errors = errors or []
        self.warnings = warnings or []
        self.info = info or []
        self.compressed_size = compressed_size
        self.uncompressed_size = uncompressed_size
        self.has_collection_json = has_collection_json
        self.has_cover = has_cover
        self.game_count = game_count
        self.image_count = image_count

    def __bool__(self) -> bool:
        return self.is_valid


def validate_collection_zip(
    zip_path: str,
    max_size: int = 0,
    max_uncompressed: int = 0,
) -> ValidationResult:
    """Validate a collection ZIP file without extracting it.

    Performs safety checks to prevent zip bomb attacks and path traversal, and
    validates the collection data. Images are only counted by extension here: an
    unusable one is skipped by ``import_collection_with_images``, which checks
    their content, and never makes the collection itself invalid.

    Args:
        zip_path: Path to the ZIP file
        max_size: Maximum allowed file size (defaults to COLLECTION_IMPORT_MAX_SIZE)
        max_uncompressed: Maximum allowed uncompressed size (defaults to
                         COLLECTION_IMPORT_MAX_UNCOMPRESSED_SIZE)

    Returns:
        ValidationResult with validation status and details
    """
    max_size = max_size or getattr(
        settings, "COLLECTION_IMPORT_MAX_SIZE", 1024 * 1024 * 1024
    )
    max_uncompressed = max_uncompressed or getattr(
        settings, "COLLECTION_IMPORT_MAX_UNCOMPRESSED_SIZE", 2 * 1024 * 1024 * 1024
    )

    errors: list[str] = []
    warnings: list[str] = []
    info: list[str] = []

    zip_file = Path(zip_path)
    if not zip_file.exists():
        return ValidationResult(is_valid=False, errors=["ZIP file not found"])

    compressed_size: int = zip_file.stat().st_size

    if compressed_size > max_size:
        size_mb = compressed_size / (1024 * 1024)
        max_mb = max_size / (1024 * 1024)
        return ValidationResult(
            is_valid=False,
            errors=[f"File too large: {size_mb:.1f}MB (max {max_mb:.0f}MB)"],
            compressed_size=compressed_size,
        )

    try:
        with zipfile.ZipFile(zip_path, "r") as zipf:
            try:
                total_uncompressed: int = sum(
                    item.file_size for item in zipf.infolist()
                )
            except (RuntimeError, OSError) as e:
                return ValidationResult(
                    is_valid=False,
                    errors=[f"Cannot read ZIP contents: {e}"],
                    compressed_size=compressed_size,
                )

            if total_uncompressed > max_uncompressed:
                return ValidationResult(
                    is_valid=False,
                    errors=[
                        f"ZIP would expand to {total_uncompressed / (1024 * 1024 * 1024):.1f}GB "
                        f"(max {max_uncompressed / (1024 * 1024 * 1024):.0f}GB). "
                        "This may be a zip bomb or contain too much data."
                    ],
                    compressed_size=compressed_size,
                    uncompressed_size=total_uncompressed,
                )

            if compressed_size > 0 and total_uncompressed / compressed_size > 100:
                warnings.append(
                    "Very high compression ratio detected. Import may take a while."
                )

            try:
                namelist = zipf.namelist()
            except (RuntimeError, OSError) as e:
                return ValidationResult(
                    is_valid=False,
                    errors=[f"Cannot read ZIP file list: {e}"],
                    compressed_size=compressed_size,
                    uncompressed_size=total_uncompressed,
                )

            # Check for path traversal (both / and \) before reading any member
            suspicious = [n for n in namelist if _is_unsafe_zip_member(n)]
            if suspicious:
                return ValidationResult(
                    is_valid=False,
                    errors=[f"ZIP contains suspicious paths: {suspicious}"],
                    compressed_size=compressed_size,
                    uncompressed_size=total_uncompressed,
                )

            if "collection.json" not in namelist:
                errors.append("Missing required file: collection.json")
                return ValidationResult(
                    is_valid=False,
                    errors=errors,
                    compressed_size=compressed_size,
                    uncompressed_size=total_uncompressed,
                )

            has_collection_json = True
            info.append("Found collection.json")

            game_count = 0

            try:
                with zipf.open("collection.json") as f:
                    collection_content = f.read().decode("utf-8")
                    collection_data = json.loads(collection_content)
                    validate_import_data(collection_data)

                    entries = collection_data.get("entries", [])
                    game_count = len(entries)
                    info.append(f"Collection contains {game_count} game(s)")

                    coll_meta = collection_data.get("collection", {})
                    coll_name = coll_meta.get("name", "Unnamed")
                    info.append(f"Collection name: {coll_name}")
            except UnicodeDecodeError as e:
                errors.append(f"collection.json is not valid UTF-8: {e}")
            except json.JSONDecodeError as e:
                errors.append(f"collection.json is not valid JSON: {e}")
            except ImportError as e:
                errors.append(f"Invalid collection data: {e}")

            cover_files = [n for n in namelist if n.startswith("cover.")]
            has_cover = len(cover_files) > 0
            if has_cover:
                ext = Path(cover_files[0]).suffix.lower()
                if ext in IMAGE_EXTENSIONS:
                    info.append(f"Found cover image: {cover_files[0]}")
                else:
                    warnings.append(f"Cover image has unusual extension: {ext}")

            # Check games/ folder
            game_files = [
                n
                for n in namelist
                if n.replace("\\", "/").startswith("games/") and n.endswith(".json")
            ]
            if game_files:
                info.append(f"Found {len(game_files)} game metadata file(s)")

            images = [
                n
                for n in namelist
                if n.replace("\\", "/").startswith("images/") and not n.endswith("/")
            ]
            image_count = sum(
                Path(n).suffix.lower() in IMAGE_EXTENSIONS for n in images
            )
            if image_count > 0:
                info.append(f"Found {image_count} image(s)")
            if image_count < len(images):
                warnings.append(
                    f"Found {len(images) - image_count} file(s) with "
                    "non-standard image extensions"
                )

            is_valid = len(errors) == 0

            return ValidationResult(
                is_valid=is_valid,
                errors=errors,
                warnings=warnings,
                info=info,
                compressed_size=compressed_size,
                uncompressed_size=total_uncompressed,
                has_collection_json=has_collection_json,
                has_cover=has_cover,
                game_count=game_count,
                image_count=image_count,
            )

    except zipfile.BadZipFile:
        return ValidationResult(
            is_valid=False,
            errors=["File is not a valid ZIP archive"],
            compressed_size=compressed_size,
        )
    except (IOError, OSError) as e:
        return ValidationResult(
            is_valid=False,
            errors=[f"Cannot read ZIP file: {e}"],
            compressed_size=compressed_size,
        )


def validate_import_data(data: dict[str, Any]) -> None:
    """Validate import data structure.

    Args:
        data: Dictionary from JSON import

    Raises:
        ImportError: If validation fails
    """
    if not isinstance(data, dict):
        raise ImportError("Invalid format: expected JSON object")

    if "romhoard_collection" not in data:
        raise ImportError("Invalid format: missing 'romhoard_collection' header")

    header = data["romhoard_collection"]
    if not isinstance(header, dict) or "version" not in header:
        raise ImportError("Invalid format: invalid header")

    if "collection" not in data:
        raise ImportError("Invalid format: missing 'collection' data")

    collection_data = data["collection"]
    if not isinstance(collection_data, dict):
        raise ImportError("Invalid format: 'collection' must be an object")
    required_fields = ["slug", "name"]
    for field in required_fields:
        if field not in collection_data:
            raise ImportError(f"Invalid format: missing required field '{field}'")

    for field, max_length in (("slug", 50), ("name", 255)):
        _validate_string(collection_data[field], field, max_length, required=True)
    try:
        validate_slug(collection_data["slug"])
    except ValidationError as exc:
        raise ImportError(
            "Invalid format: 'slug' must contain only letters, numbers, hyphens or underscores"
        ) from exc
    if "description" in collection_data:
        _validate_string(collection_data["description"], "description", 1000)
    if collection_data.get("creator") is not None:
        # null (older exports) and "" import into the default local creator.
        _validate_string(collection_data["creator"], "creator", 255)
        if collection_data["creator"]:
            _validate_creator(collection_data["creator"])
    for field in ("is_public", "is_community", "is_personal"):
        if field in collection_data and not isinstance(collection_data[field], bool):
            raise ImportError(f"Invalid format: '{field}' must be a boolean")
    tags = collection_data.get("tags", [])
    if not isinstance(tags, list) or any(
        not isinstance(tag, str) or "\x00" in tag for tag in tags
    ):
        raise ImportError(
            "Invalid format: 'tags' must be an array of strings without NUL characters"
        )

    if "entries" not in data:
        raise ImportError("Invalid format: missing 'entries' array")

    if not isinstance(data["entries"], list):
        raise ImportError("Invalid format: 'entries' must be an array")

    seen_entries: set[tuple[str, str]] = set()
    for i, entry in enumerate(data["entries"]):
        if not isinstance(entry, dict):
            raise ImportError(f"Invalid format: entry {i} is not an object")
        if "game_name" not in entry:
            raise ImportError(f"Invalid format: entry {i} missing 'game_name'")
        if "system_slug" not in entry:
            raise ImportError(f"Invalid format: entry {i} missing 'system_slug'")
        _validate_string(entry["game_name"], f"entry {i} game_name", 255, required=True)
        _validate_string(
            entry["system_slug"], f"entry {i} system_slug", 50, required=True
        )
        _validate_string(entry.get("notes", ""), f"entry {i} notes", 1000)
        position = entry.get("position", i)
        if type(position) is not int or not 0 <= position <= 2147483647:
            raise ImportError(
                f"Invalid format: entry {i} position must be a nonnegative integer"
            )
        ss_id = entry.get("screenscraper_id")
        if ss_id is not None and (
            type(ss_id) is not int or not 1 <= ss_id <= 2147483647
        ):
            raise ImportError(
                f"Invalid format: entry {i} screenscraper_id must be a positive integer"
            )
        key = (entry["game_name"].lower(), entry["system_slug"])
        if key in seen_entries:
            raise ImportError(
                f"Invalid format: duplicate entry {i}: {entry['game_name']}"
            )
        seen_entries.add(key)


def _validate_creator(creator: str) -> None:
    """Reject a creator the collection URLs cannot carry.

    The creator is the first URL segment and, with the slug, identifies the
    collection across exports, so it is refused rather than rewritten.
    """
    _validate_string(creator, "creator", 255, required=True)
    try:
        validate_slug(creator)
    except ValidationError as exc:
        raise ImportError(
            "Invalid format: 'creator' must contain only letters, numbers, hyphens or underscores"
        ) from exc
    if creator in reserved_words("romcollections.urls"):
        raise ImportError(
            f"Invalid format: 'creator' '{creator}' is reserved by RomHoard's collection URLs"
        )


def _validate_string(
    value, field: str, max_length: int, *, required: bool = False
) -> None:
    if not isinstance(value, str) or "\x00" in value:
        raise ImportError(
            f"Invalid format: '{field}' must be a string without NUL characters"
        )
    if required and not value.strip():
        raise ImportError(f"Invalid format: '{field}' must not be empty")
    if len(value) > max_length:
        raise ImportError(f"Invalid format: '{field}' exceeds {max_length} characters")


@transaction.atomic
def import_collection(
    data: dict[str, Any],
    overwrite: bool = False,
    creator_override: str | None = None,
    force_public: bool = False,
    force_community: bool = False,
    source_url: str | None = None,
    preserve_community: bool = False,
    queue_metadata: bool = True,
) -> dict[str, Any]:
    """Import a collection from JSON data.

    Creates Game records for entries that don't match existing games.
    Queues metadata lookup for newly created games if ScreenScraper credentials
    are configured and no screenscraper_id is provided.

    Args:
        data: Dictionary from JSON import (should be validated first)
        overwrite: If True, overwrite existing collection with same slug
        creator_override: If provided, use this as the creator instead of JSON value
        force_public: If True, set is_public=True regardless of JSON value
        force_community: If True, set is_community=True regardless of JSON value
        source_url: If provided, save as the collection's source URL for syncing
        preserve_community: If True and overwriting an existing collection,
            preserve its current ``is_community`` flag (used when syncing).
        queue_metadata: If True, enqueue ScreenScraper metadata jobs for newly
            created games lacking a ``screenscraper_id``.

    Returns:
        Dict with keys:
            - collection: Collection instance
            - entries_imported: number of entries imported
            - games_created: number of new Game records created
            - created_game_ids: PKs of those games
            - metadata_jobs_queued: number of metadata jobs queued
            - warnings: list of warning messages

    Raises:
        ImportError: If import fails
    """
    validate_import_data(data)

    collection_data = data["collection"]
    slug = collection_data["slug"]

    # Creator: use override if provided, otherwise fall back to JSON value or "local"
    creator = creator_override or collection_data.get("creator") or "local"

    # Check for existing collection with same creator+slug
    _validate_creator(creator)
    existing = (
        Collection.objects.select_for_update()
        .filter(creator=creator, slug=slug)
        .first()
    )
    if existing:
        if existing.is_favorites:
            raise ImportError("Cannot overwrite the Favorites collection.")
        if not overwrite:
            raise ImportError(
                f"Collection '{creator}/{slug}' already exists. "
                "Use overwrite=True to replace it."
            )
        existing.entries.all().delete()
        collection = existing
    else:
        collection = Collection(slug=slug)

    collection.name = collection_data["name"]
    collection.description = collection_data.get("description", "")
    collection.creator = creator
    collection.is_public = (
        True if force_public else collection_data.get("is_public", True)
    )
    # Handle is_community: preserve on sync, else force_community, is_personal, JSON value
    if preserve_community and existing is not None:
        pass
    elif force_community:
        collection.is_community = True
    elif collection_data.get("is_personal", False):
        collection.is_community = False
    else:
        collection.is_community = collection_data.get("is_community", True)
    collection.tags = collection_data.get("tags", [])
    if source_url:
        collection.source_url = source_url
        collection.last_synced_at = timezone.now()
    collection.save()

    entries_imported = 0
    created_game_ids: list[int] = []
    metadata_jobs_queued = 0
    warnings = []
    invalid_systems = set()

    has_credentials = queue_metadata and ScreenScraperClient().has_credentials()

    entries_data = data["entries"]
    for entry_data in entries_data:
        entry = CollectionEntry.objects.create(
            collection=collection,
            game_name=entry_data["game_name"],
            system_slug=entry_data["system_slug"],
            position=entry_data.get("position", entries_imported),
            notes=entry_data.get("notes", ""),
        )
        entries_imported += 1

        matched_game = entry.get_matched_game()
        ss_id = entry_data.get("screenscraper_id")

        if matched_game:
            if ss_id and not matched_game.screenscraper_id:
                matched_game.screenscraper_id = ss_id
                matched_game.save(update_fields=["screenscraper_id"])
        else:
            system = System.objects.filter(slug=entry_data["system_slug"]).first()
            if system:
                game = find_existing_game(
                    name=entry_data["game_name"],
                    system=system,
                    screenscraper_id=ss_id,
                )
                if game:
                    if ss_id and not game.screenscraper_id:
                        game.screenscraper_id = ss_id
                        game.save(update_fields=["screenscraper_id"])
                else:
                    game = Game.objects.create(
                        name=entry_data["game_name"],
                        system=system,
                        name_source=Game.SOURCE_COLLECTION,
                        screenscraper_id=ss_id,
                    )
                    created_game_ids.append(game.pk)
                    if not ss_id and has_credentials and system.screenscraper_id:
                        _queue_metadata_job_for_game(game)
                        metadata_jobs_queued += 1
            else:
                invalid_systems.add(entry_data["system_slug"])

    if invalid_systems:
        warnings.append(
            f"Could not create games for unknown systems: {', '.join(sorted(invalid_systems))}"
        )

    return {
        "collection": collection,
        "entries_imported": entries_imported,
        "games_created": len(created_game_ids),
        "created_game_ids": created_game_ids,
        "metadata_jobs_queued": metadata_jobs_queued,
        "warnings": warnings,
    }


def import_collection_with_images(
    zip_path: str,
    overwrite: bool = False,
    creator_override: str | None = None,
    force_public: bool = False,
    force_community: bool = False,
    source_url: str | None = None,
    preserve_community: bool = False,
) -> dict[str, Any]:
    """Import a collection from a ZIP file with images.

    The ZIP should contain:
    - collection.json: The collection data
    - games/: Folder with metadata JSON for each game (optional)
    - images/: Folder with images organized by game name

    Unusable images (unsupported type, corrupt, too large) are skipped with a
    warning; the rest of the collection still imports. ZIP metadata is applied
    before deciding whether to queue ScreenScraper jobs, and files are stored
    under ``library.image_utils.get_image_storage_path()``.

    Args:
        zip_path: Path to the ZIP file
        overwrite: If True, overwrite existing collection with same slug
        creator_override: If provided, use this as the creator instead of JSON value
        force_public: If True, set is_public=True regardless of JSON value
        force_community: If True, set is_community=True regardless of JSON value
        source_url: Optional URL the collection was imported from
        preserve_community: If True and overwriting an existing collection,
            preserve its current ``is_community`` flag.

    Returns:
        Dict with keys:
            - collection: Collection instance
            - entries_imported: number of entries imported
            - games_created: number of new Game records created
            - images_imported: number of images imported
            - cover_imported: bool indicating whether collection cover was imported
            - metadata_jobs_queued: number of metadata jobs queued
            - warnings: list of warning messages

    Raises:
        ImportError: If import fails
    """
    max_uncompressed = getattr(
        settings, "COLLECTION_IMPORT_MAX_UNCOMPRESSED_SIZE", 2 * 1024 * 1024 * 1024
    )

    with zipfile.ZipFile(zip_path, "r") as zipf:
        namelist = zipf.namelist()

        # Validate all member paths and total size before reading any member
        suspicious = [n for n in namelist if _is_unsafe_zip_member(n)]
        if suspicious:
            raise ImportError(f"ZIP contains suspicious paths: {suspicious}")

        total_uncompressed = sum(item.file_size for item in zipf.infolist())
        if total_uncompressed > max_uncompressed:
            raise ImportError(
                "ZIP uncompressed size exceeds maximum allowed import size"
            )

        if "collection.json" not in namelist:
            raise ImportError("ZIP file does not contain collection.json")

        try:
            with zipf.open("collection.json") as f:
                collection_data = json.loads(f.read().decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise ImportError(f"Invalid collection.json in ZIP: {e}") from e

        # Import collection first WITHOUT queueing ScreenScraper jobs yet
        result = import_collection(
            collection_data,
            overwrite=overwrite,
            creator_override=creator_override,
            force_public=force_public,
            force_community=force_community,
            source_url=source_url,
            preserve_community=preserve_community,
            queue_metadata=False,
        )
        collection = result["collection"]

        # Import collection cover image if present and valid
        cover_imported = False
        skipped_images: list[str] = []
        cover_files = [
            n
            for n in namelist
            if n.replace("\\", "/").startswith("cover.")
            and "/" not in n.replace("\\", "/")
        ]
        if cover_files:
            try:
                raw_cover = _read_image_member(zipf, cover_files[0])
                cover_path = get_collection_cover_path(
                    collection.slug, collection_id=collection.pk
                )
                atomic_write_bytes(
                    cover_path, resize_cover_image(io.BytesIO(raw_cover))
                )
            except UnusableImageError as e:
                skipped_images.append(str(e))
            except (OSError, ValueError, SyntaxError) as e:
                # Passed verify() but cannot be decoded, or the disk refused it.
                logger.warning(f"Failed to import cover image: {e}")
                skipped_images.append(f"{cover_files[0]} (could not be saved)")
            else:
                source = collection_data["collection"].get("cover_source")
                generation_type = collection_data["collection"].get(
                    "cover_generation_type"
                )
                collection.set_cover(
                    path=str(cover_path),
                    source=(
                        source
                        if source in VALID_COVER_SOURCES
                        else Collection.COVER_SOURCE_UPLOADED
                    ),
                    generation_type=(
                        generation_type
                        if generation_type in VALID_COVER_GENERATION_TYPES
                        else None
                    ),
                )
                cover_imported = True

        # Build index of game metadata files and images in ZIP
        allowed_image_types = {
            v for v, _ in GameImage._meta.get_field("image_type").choices
        }
        game_metadata: dict[str, dict[str, Any]] = {}
        game_images: dict[str, list[tuple[str, str]]] = {}

        for name in namelist:
            normalized = name.replace("\\", "/")
            if normalized.startswith("games/") and normalized.endswith(".json"):
                safe_name = PurePosixPath(normalized).stem
                try:
                    with zipf.open(name) as f:
                        parsed = json.loads(f.read().decode("utf-8"))
                    if isinstance(parsed, dict):
                        game_metadata[safe_name] = parsed
                except (ValueError, zipfile.BadZipFile, zlib.error) as e:
                    logger.warning(f"Skipping unreadable game metadata {name}: {e}")

            elif normalized.startswith("images/") and not normalized.endswith("/"):
                parts = PurePosixPath(normalized).parts
                if len(parts) >= 3:
                    safe_name = parts[1]
                    image_filename = parts[2]
                    image_type = _parse_zip_image_type(
                        image_filename, allowed_image_types
                    )
                    game_images.setdefault(safe_name, []).append((image_type, name))

        images_imported = 0
        images_dir = get_image_storage_path()

        entries_list = list(collection.entries.all())
        matched_games = prefetch_matched_games_for_entries(entries_list)

        game_ids = [g.id for g in matched_games.values()]
        existing_images_qs = GameImage.objects.filter(game_id__in=game_ids).values_list(
            "game_id", "image_type"
        )
        preexisting_images_by_game: dict[int, set[str]] = {}
        for game_id, image_type in existing_images_qs:
            preexisting_images_by_game.setdefault(game_id, set()).add(image_type)

        for entry in entries_list:
            key = (entry.game_name.lower(), entry.system_slug)
            game = matched_games.get(key)
            if not game:
                continue

            safe_name = sanitize_filename(f"{game.name}_{game.system.slug}")

            if safe_name in game_metadata:
                _apply_metadata_to_game(game, game_metadata[safe_name])

            if safe_name in game_images:
                preexisting_types = preexisting_images_by_game.get(game.id, set())

                for image_type, zip_image_path in game_images[safe_name]:
                    if image_type not in allowed_image_types:
                        image_type = ""

                    if image_type in preexisting_types:
                        continue

                    ext = Path(zip_image_path).suffix.lower()
                    try:
                        raw_bytes = _read_image_member(zipf, zip_image_path)
                        dest_dir = images_dir / game.system.slug
                        base_name = sanitize_filename(game.name)
                        dest_filename = _build_safe_image_filename(
                            base_name, image_type, ext
                        )
                        dest_path = dest_dir / dest_filename

                        counter = 1
                        while dest_path.exists():
                            dest_filename = _build_safe_image_filename(
                                base_name, image_type, ext, counter=counter
                            )
                            dest_path = dest_dir / dest_filename
                            counter += 1

                        atomic_write_bytes(dest_path, raw_bytes)
                        try:
                            GameImage.objects.create(
                                game=game,
                                file_path=str(dest_path),
                                file_name=dest_filename,
                                file_size=dest_path.stat().st_size,
                                image_type=image_type,
                                source="downloaded",
                            )
                        except Exception:
                            dest_path.unlink(missing_ok=True)
                            raise

                        images_imported += 1

                    except UnusableImageError as e:
                        skipped_images.append(str(e))
                    except OSError as e:
                        logger.warning(f"Could not store {zip_image_path}: {e}")
                        skipped_images.append(f"{zip_image_path} (could not be saved)")

        if skipped_images:
            result["warnings"].append(_skipped_images_warning(skipped_images))

        # Enqueue ScreenScraper metadata jobs ONLY for newly created games that
        # still lack a ScreenScraper ID and descriptive metadata after ZIP apply.
        if result["created_game_ids"] and ScreenScraperClient().has_credentials():
            created_games = (
                Game.objects.filter(pk__in=result["created_game_ids"])
                .select_related("system")
                .prefetch_related("genres")
            )
            for game in created_games:
                if game.system.screenscraper_id and not _game_has_metadata(game):
                    _queue_metadata_job_for_game(game)
                    result["metadata_jobs_queued"] += 1

    result["images_imported"] = images_imported
    result["cover_imported"] = cover_imported
    return result


def _clean_metadata_str(value: Any, max_length: int | None = None) -> str | None:
    """Validate and sanitize a metadata string, truncating to ``max_length``."""
    if not isinstance(value, str):
        return None
    cleaned = value.replace("\x00", "")
    if not cleaned:
        return None
    if max_length is not None:
        cleaned = cleaned[:max_length]
    return cleaned


def _apply_metadata_to_game(game: Game, metadata: dict[str, Any]) -> None:
    """Apply validated metadata from import to a game if fields are missing.

    Only updates fields that are currently empty on the game.
    """
    if not isinstance(metadata, dict):
        return

    updated = False

    if not game.description:
        description = _clean_metadata_str(metadata.get("description"))
        if description:
            game.description = description
            updated = True

    raw_genres = metadata.get("genres")
    if (
        not game.genres.exists()
        and isinstance(raw_genres, list)
        and raw_genres
    ):
        from library.metadata.genres import get_or_create_genre_with_parent
        from library.metadata.normalize import normalize_genres

        valid_genres = [
            g.replace("\x00", "")
            for g in raw_genres
            if isinstance(g, str) and g.replace("\x00", "").strip()
        ]
        for genre_name in normalize_genres(valid_genres):
            if genre_name and isinstance(genre_name, str):
                genre = get_or_create_genre_with_parent(genre_name[:100])
                game.genres.add(genre)

    raw_release_date = metadata.get("release_date")
    if not game.release_date and isinstance(raw_release_date, str) and raw_release_date:
        try:
            game.release_date = date.fromisoformat(raw_release_date)
            updated = True
        except (ValueError, TypeError):
            pass

    if not game.developer:
        developer = _clean_metadata_str(metadata.get("developer"), max_length=200)
        if developer:
            game.developer = developer
            updated = True

    if not game.publisher:
        publisher = _clean_metadata_str(metadata.get("publisher"), max_length=200)
        if publisher:
            game.publisher = publisher
            updated = True

    if not game.players:
        players = _clean_metadata_str(metadata.get("players"), max_length=50)
        if players:
            game.players = players
            updated = True

    raw_rating = metadata.get("rating")
    if (
        game.rating is None
        and type(raw_rating) is int
        and 0 <= raw_rating <= 100
    ):
        game.rating = raw_rating
        raw_source = _clean_metadata_str(metadata.get("rating_source"), max_length=50)
        game.rating_source = (
            raw_source if raw_source and raw_source.strip() else "imported"
        )
        updated = True

    raw_ss_id = metadata.get("screenscraper_id")
    if (
        not game.screenscraper_id
        and type(raw_ss_id) is int
        and 1 <= raw_ss_id <= 2147483647
    ):
        game.screenscraper_id = raw_ss_id
        updated = True

    if updated:
        game.save()
