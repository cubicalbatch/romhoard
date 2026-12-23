"""Game matching and metadata application logic."""

import json
import logging
import os
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import requests
from django.db import transaction
from django.utils import timezone
from PIL import Image

from library.merge import merge_games
from library.models import Game, GameImage, Setting, System
from library.metadata.screenscraper import (
    ALLOWED_MEDIA_TYPES,
    IMAGE_CONTENT_TYPES,
    MEDIA_IMAGE_TYPES,
    ScreenScraperClient,
    ScreenScraperRateLimited,
    strip_credentials,
)
from library.parser import parse_rom_filename
from library.slugs import sanitize_filename

logger = logging.getLogger(__name__)

# Name sources an exact ScreenScraper match may replace with its canonical name
RENAMEABLE_SOURCES = Game.HASH_SOURCES | {Game.SOURCE_FILENAME}

# Name sources more reliable than the ROM filename for a name search
TRUSTED_NAME_SOURCES = Game.HASH_SOURCES | {Game.SOURCE_MANUAL}

# Extensions a stored image may have (partial downloads end in .tmp)
IMAGE_EXTENSIONS = {*IMAGE_CONTENT_TYPES.values(), ".jpeg"}

if TYPE_CHECKING:
    from library.lookup.base import LookupResult
    from library.models import ROM


def _temp_sibling(directory: Path, stem: str) -> Path:
    """Return a unique temp path in directory, for an atomic os.replace().

    Concurrent jobs for the same game or system never share a temp file.
    """
    return directory / f"{stem}.{uuid.uuid4().hex}.tmp"


def _find_image(directory: Path, stem: str) -> Path | None:
    """Return an existing image named stem.<image extension> in directory."""
    return next(
        (
            path
            for path in sorted(directory.glob(f"{stem}.*"))
            if path.suffix.lower() in IMAGE_EXTENSIONS
        ),
        None,
    )


def _get_image_storage_path() -> str:
    """Get image storage path. Wrapper around shared function for compatibility."""
    from library.image_utils import get_image_storage_path

    return str(get_image_storage_path())


def create_wheel_mini(source_path: Path, target_height: int = 48) -> Path | None:
    """Create a resized wheel-mini thumbnail maintaining aspect ratio.

    Args:
        source_path: Path to the original wheel image
        target_height: Target height in pixels (default 48)

    Returns:
        Path to the created thumbnail, or None on failure
    """
    try:
        with Image.open(source_path) as img:
            # Keep the aspect ratio; very narrow wheels still get one column
            new_width = max(1, round(img.width * target_height / img.height))
            resized = img.resize((new_width, target_height), Image.Resampling.LANCZOS)

            # Same extension and format as the original, replaced atomically
            mini_path = source_path.with_name(f"wheel-mini{source_path.suffix}")
            temp_path = _temp_sibling(mini_path.parent, "wheel-mini")
            try:
                resized.save(temp_path, format=img.format, quality=95)
                os.replace(temp_path, mini_path)
            finally:
                temp_path.unlink(missing_ok=True)

            logger.info(
                f"Created wheel-mini: {mini_path} ({new_width}x{target_height})"
            )
            return mini_path
    except Exception as e:
        logger.error(f"Failed to create wheel-mini for {source_path}: {e}")
        return None


def parse_screenscraper_name(screenscraper_name: str) -> dict:
    """Parse ScreenScraper name into components.

    Reuses the same parsing logic as DAT/Hasheous lookups
    to ensure consistent game name handling.

    Args:
        screenscraper_name: Raw name from ScreenScraper API

    Returns:
        dict with 'name', 'region', 'revision', 'tags'

    Example:
        >>> parse_screenscraper_name("Super Mario World (USA)")
        {'name': 'Super Mario World', 'region': 'USA', ...}
    """
    # Add dummy extension since parser expects filename with extension; "/"
    # is part of titles ("Pokemon Red/Blue"), not a path separator
    parsed = parse_rom_filename(f"{screenscraper_name}.rom", strip_path=False)
    return {
        "name": parsed["name"],
        "region": parsed["region"],
        "revision": parsed["revision"],
        "tags": parsed["tags"],
    }


def _get_game_dir(game: Game, base_path: str) -> Path:
    """Return the game's metadata directory: {base}/{system slug}/{game name}.

    The name becomes a single safe path component, so names like ".." or
    "a/b" stay inside the system directory.
    """
    return Path(base_path) / game.system.slug / sanitize_filename(game.name)


def _get_game_cache_path(game: Game, base_path: str) -> Path:
    """Get path to metadata.json cache file for a game.

    Args:
        game: Game instance
        base_path: Base metadata image path

    Returns:
        Path to the metadata.json file
    """
    return _get_game_dir(game, base_path) / "metadata.json"


def get_cached_metadata(game: Game) -> dict | None:
    """Load cached metadata from disk if it exists.

    Looks for metadata.json in the game's image directory.

    Args:
        game: Game instance to get cached metadata for

    Returns:
        Cached metadata dict if found, None otherwise
    """
    base_path = _get_image_storage_path()
    cache_path = _get_game_cache_path(game, base_path)

    if not cache_path.exists():
        return None

    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            cached = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        logger.warning(f"Failed to read metadata cache for '{game.name}': {e}")
        return None

    # Older caches stored media URLs with the ScreenScraper credentials.
    if _strip_media_credentials(cached):
        save_metadata_cache(game, cached)
    logger.info(f"Using cached metadata for '{game.name}'")
    return cached


def _strip_media_credentials(metadata: dict) -> bool:
    """Remove credentials from the media URLs in metadata, in place.

    Returns:
        True if any URL changed.
    """
    changed = False
    for media in metadata.get("media") or []:
        url = media.get("url")
        clean = strip_credentials(url) if url else url
        if clean != url:
            media["url"] = clean
            changed = True
    return changed


def save_metadata_cache(game: Game, metadata: dict) -> None:
    """Save metadata to disk cache.

    Saves metadata.json in the game's image directory.

    Args:
        game: Game instance
        metadata: Metadata dict from ScreenScraper API
    """
    base_path = _get_image_storage_path()
    cache_path = _get_game_cache_path(game, base_path)

    temp_path = None
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = _temp_sibling(cache_path.parent, "metadata")
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(metadata, f, indent=2, ensure_ascii=False)
        os.replace(temp_path, cache_path)
        logger.debug(f"Saved metadata cache for '{game.name}'")
    except OSError as e:
        logger.warning(f"Failed to save metadata cache for '{game.name}': {e}")
    finally:
        if temp_path:
            temp_path.unlink(missing_ok=True)


def _get_rom_for_lookup(game: Game) -> list["ROM"]:
    """Get the game's ROMs ordered for lookup, CRC-bearing ones first.

    P0-C: multi-ROM games must try every ROM — the first CRC-bearing ROM can
    be a known no-match while a sibling disc matches.

    Args:
        game: Game instance

    Returns:
        ROM instances, CRC-bearing first (stable order otherwise); empty list
        if the game has no ROMs
    """
    from library.models import ROM

    roms = list(ROM.objects.filter(rom_set__game=game).order_by("disc", "file_name"))
    return sorted(roms, key=lambda rom: 0 if rom.crc32 else 1)


def _rom_lookup_file_path(game: Game, rom: "ROM") -> str:
    """Build the file_path used for romnom lookup of one ROM."""
    if game.system.archive_as_rom and rom.is_archived:
        return rom.archive_path
    return rom.file_path


def _rom_lookup_identity(game: Game, roms: list["ROM"]) -> str:
    """Build the name-search identity from the ROM filename when possible.

    P5: filename-derived DB names can be poisoned by suffixes and list
    prefixes; the parsed ROM filename is the trustworthy identity. Names set
    by hand or from a hash database are better than any filename and are kept.
    Translation markers are not part of the ScreenScraper title and are
    stripped.
    """
    from library.lookup.screenscraper import _extract_romnom
    from library.metadata.screenscraper import _strip_translation_markers

    if not roms or game.name_source in TRUSTED_NAME_SOURCES:
        return game.name
    arcade = game.system.archive_as_rom
    stem = parse_rom_filename(
        _extract_romnom(_rom_lookup_file_path(game, roms[0]), arcade),
        arcade=arcade,
    )["name"].strip()
    stem = _strip_translation_markers(stem)
    return stem or game.name


def _lookup_romless_by_name(client: "ScreenScraperClient", game: Game):
    """P4: unconstrained exact-title passes over search query variants for
    games with zero ROMs.

    Each exact query variant from `_get_search_variants` is tried in order;
    a result is accepted only on normalized-title equality after removing
    spaces introduced by punctuation. Placeholder-prefixed entries are
    rejected by the clean-names rule. Cross-system attribution is fine:
    matched_system_id only steers media selection. ROM-backed games never
    take this path.
    """
    from library.lookup.base import LookupResult
    from library.lookup.screenscraper import _clean_names, normalize_name
    from library.metadata.screenscraper import _get_search_variants

    norm_identity = normalize_name(game.name).replace(" ", "")
    if not norm_identity:
        return None
    for variant in _get_search_variants(game.name):
        for entry in client.search_game(variant):
            if not entry.get("id"):
                continue
            names = _clean_names([entry.get("name", ""), *entry.get("all_names", [])])
            if not any(
                normalize_name(n).replace(" ", "") == norm_identity for n in names
            ):
                continue
            result = {
                "id": entry["id"],
                "name": entry.get("name", ""),
                "system_id": entry.get("system_id"),
                "confidence": 1.0,
            }
            logger.info(
                "romless exact-title match '%s' -> '%s' (ID: %s, system %s)",
                game.name,
                result["name"],
                result["id"],
                result["system_id"],
            )
            return LookupResult(
                name=result["name"],
                region="",
                revision="",
                tags=[],
                source="screenscraper",
                confidence=1.0,
                raw_name=result["name"],
                screenscraper_id=result["id"],
                match_type="name_romless",
                matched_system_id=result["system_id"],
            )
    return None


def _identify_game(
    game: Game, client: "ScreenScraperClient"
) -> Optional["LookupResult"]:
    """Identify a game: exact per-ROM lookups first, one name-only fallback last.

    Shared by fetch_metadata_for_game and rematch_library so both use the
    identical identity. Every ROM's exact evidence (CRC, romnom) is exhausted
    before any fuzzy name search, and the single name search uses the parsed
    ROM filename unless the game's name came from a person or a hash database.

    Args:
        game: Game instance to identify
        client: ScreenScraperClient used for the ROM-less exact-title pass

    Returns:
        LookupResult if identified, None otherwise
    """
    from library.lookup import lookup_rom

    roms = _get_rom_for_lookup(game)
    for rom in roms:
        result = lookup_rom(
            system=game.system,
            crc32=rom.crc32,
            file_path=_rom_lookup_file_path(game, rom),
            allow_name_search=False,
            use_hasheous=False,  # Hasheous naming runs in identify_game
        )
        if result and result.screenscraper_id:
            return result
    # P4: a game with zero ROMs gets one unconstrained exact-title pass.
    if not roms:
        return _lookup_romless_by_name(client, game)
    # All exact evidence failed: one name-only lookup from the ROM stem.
    return lookup_rom(
        system=game.system,
        game_name=_rom_lookup_identity(game, roms),
        allow_name_search=True,
        use_hasheous=False,
    )


def fetch_metadata_for_game(game: Game) -> dict | None:
    """Fetch metadata for a game using unified lookup chain.

    Uses the lookup module to identify the game if needed, then fetches
    full metadata from ScreenScraper.

    The identification chain (handled by lookup_rom):
    1. Hasheous (hash-based, cached)
    2. ScreenScraper CRC lookup (for non-arcade)
    3. ScreenScraper romnom lookup (filename-based)
    4. ScreenScraper name search (fuzzy matching)

    If game.screenscraper_id is already set (manual entry), uses that ID
    directly and always fetches fresh from API.

    Nothing is written here: apply_metadata_to_game stores the ID and caches
    the metadata to metadata.json under the game's final (renamed) name.

    Args:
        game: Game instance to fetch metadata for

    Returns:
        Dict with metadata if found, None otherwise
    """
    # Get all system IDs to try
    system_ids = game.system.all_screenscraper_ids
    if not system_ids:
        logger.warning(
            f"System {game.system.slug} has no ScreenScraper ID mappings, skipping"
        )
        return None

    client = ScreenScraperClient()

    try:
        # If game already has a ScreenScraper ID set (manual entry), use it directly
        # Skip cache check - always fetch fresh to honor manually set ID
        if game.screenscraper_id:
            logger.info(
                f"Using existing ScreenScraper ID {game.screenscraper_id} "
                f"for '{game.name}'"
            )
            metadata = client.get_game_info(
                game.screenscraper_id,
                media_types=ALLOWED_MEDIA_TYPES,
                game_name=game.name,
                system_id=system_ids[0],  # Use primary system ID for media
            )
            if not metadata.get("id"):
                return None
            metadata["_match_type"] = "manual_id"
            return metadata

        # Cached metadata came from a successful earlier ScreenScraper lookup;
        # applying it stores its ID, so the hit counts as matched.
        cached = get_cached_metadata(game)
        if cached and cached.get("id"):
            return cached

        # Identify via the shared chain: exact evidence for every ROM first,
        # then one name-only pass from the ROM stem (also used by rematch).
        result = _identify_game(game, client)

        if not result or not result.screenscraper_id:
            logger.info(f"No ScreenScraper match found for '{game.name}'")
            return None

        match_type = result.match_type
        matched_system_id = result.matched_system_id or system_ids[0]

        # Fetch full metadata using the identified ID
        metadata = client.get_game_info(
            result.screenscraper_id,
            media_types=ALLOWED_MEDIA_TYPES,
            game_name=result.name or game.name,
            system_id=matched_system_id,
        )
        if not metadata.get("id"):
            return None

        # Track match type for apply_metadata_to_game renaming logic
        metadata["_match_type"] = match_type
        metadata["_matched_system_id"] = matched_system_id
        if match_type in ("crc32", "romnom") and result.name:
            metadata["_screenscraper_name"] = result.raw_name
        return metadata
    except (ScreenScraperRateLimited, requests.RequestException):
        raise

    except Exception as e:
        logger.error(f"Error fetching metadata for game '{game.name}': {e}")
        raise


def _parse_release_date(value: object) -> date | None:
    """Parse a ScreenScraper release date ("1991-11-21", "1991-11", "1991")."""
    for fmt in ("%Y-%m-%d", "%Y-%m", "%Y"):
        try:
            return datetime.strptime(str(value), fmt).date()
        except ValueError:
            continue
    return None


def _text(value: object, max_length: int) -> str:
    """Coerce an API text field to a string that fits its column."""
    return str(value or "")[:max_length]


def _lock_with_holder(game: Game, ss_id: int) -> Game | None:
    """Lock the game and another game of its system holding ss_id.

    Both rows are locked in ascending pk order, the order merge_games uses,
    so two jobs that each find the other's game wait instead of deadlocking.
    The passed instance is refreshed from its locked row.

    Returns:
        The locked game that holds ss_id, or None.

    Raises:
        Game.DoesNotExist: The game is gone (e.g. merged away meanwhile).
    """
    holder_pk = (
        Game.objects.filter(screenscraper_id=ss_id, system_id=game.system_id)
        .exclude(pk=game.pk)
        .values_list("pk", flat=True)
        .first()
    )
    locked = {
        row.pk: row
        for row in Game.objects.select_for_update()
        .filter(pk__in=[pk for pk in (game.pk, holder_pk) if pk is not None])
        .order_by("pk")
    }
    if game.pk not in locked:
        raise Game.DoesNotExist(f"Game pk={game.pk} no longer exists")
    game.refresh_from_db()
    holder = locked.get(holder_pk)
    if holder and holder.screenscraper_id == ss_id and holder.system_id == game.system_id:
        return holder
    return None


def apply_metadata_to_game(game: Game, metadata: dict) -> bool:
    """Apply fetched metadata to a game and cache it to metadata.json.

    A CRC32/romnom match renames a game whose name came from its filename or a
    hash database to the ScreenScraper canonical name. If another game of the
    system already has the ScreenScraper ID, this game is merged into it and
    the metadata goes to that game. The passed instance is refreshed with the
    saved values.

    Args:
        game: Game instance to update
        metadata: Metadata dict from ScreenScraper

    Returns:
        True if metadata was applied, False if there was none or the game no
        longer exists (deleted, e.g. merged away by a concurrent job).

    Raises:
        DatabaseError: Unexpected database failures propagate.
    """
    from library.metadata.genres import get_or_create_genre_with_parent
    from library.metadata.normalize import normalize_genres

    if not metadata or not metadata.get("id"):
        return False
    new_ss_id = int(metadata["id"])

    with transaction.atomic():
        # Hasheous naming and other metadata jobs run in parallel: lock the
        # rows and decide from their current state, and never save (INSERT)
        # a game that is gone.
        try:
            existing = _lock_with_holder(game, new_ss_id)
        except Game.DoesNotExist:
            logger.info(f"Game pk={game.pk} no longer exists, metadata not applied")
            return False

        # Exact CRC32/romnom matches give the ScreenScraper canonical name to
        # games named from their filename or by Hasheous, so names stay the
        # same whether or not Hasheous ran. Manual and collection names stay.
        update_fields = [
            "screenscraper_id",
            "description",
            "developer",
            "publisher",
            "players",
            "rating",
            "rating_source",
            "release_date",
            "metadata_updated_at",
            "updated_at",
        ]
        if (
            metadata.get("_match_type") in ("crc32", "romnom")
            and game.name_source in RENAMEABLE_SOURCES
            and metadata.get("_screenscraper_name")
        ):
            new_name = _text(
                parse_screenscraper_name(metadata["_screenscraper_name"])["name"], 255
            ).strip()
            if new_name and new_name != game.name:
                if (
                    Game.objects.filter(name=new_name, system_id=game.system_id)
                    .exclude(pk=game.pk)
                    .exists()
                ):
                    logger.warning(
                        f"Cannot rename '{game.name}' to '{new_name}' - "
                        "a game with that name already exists"
                    )
                else:
                    logger.info(
                        f"Renamed game '{game.name}' -> '{new_name}' "
                        "(ScreenScraper CRC32 match)"
                    )
                    game.name = new_name
                    game.name_source = Game.SOURCE_SCREENSCRAPER
                    update_fields += ["name", "name_source"]

        # Another game already holding this ScreenScraper ID is the same game
        if existing:
            logger.info(
                f"Found existing game with screenscraper_id {new_ss_id}: "
                f"'{existing.name}' (pk={existing.pk}). "
                f"Merging '{game.name}' (pk={game.pk}) into it."
            )
            merge_games(existing, game)
            # merge_games saved a fresh copy of the target; the rename was
            # meant for the merged-away game
            existing.refresh_from_db()
            game = existing
            update_fields = [f for f in update_fields if f not in ("name", "name_source")]

        game.screenscraper_id = new_ss_id
        game.description = str(metadata.get("description") or "")
        game.developer = _text(metadata.get("developer"), 200)
        game.publisher = _text(metadata.get("publisher"), 200)
        game.players = _text(metadata.get("players"), 50)
        rating = metadata.get("rating")
        game.rating = rating if isinstance(rating, int) else None
        game.rating_source = _text(metadata.get("rating_source"), 50)
        release_date = _parse_release_date(metadata.get("release_date"))
        if release_date:
            game.release_date = release_date
        game.metadata_updated_at = timezone.now()
        game.save(update_fields=update_fields)

        genre_names = [
            name
            for name in normalize_genres(metadata.get("genres") or [])
            if name and isinstance(name, str)
        ]
        game.genres.set([get_or_create_genre_with_parent(name) for name in genre_names])

    save_metadata_cache(game, metadata)
    logger.info(f"Applied metadata to game '{game.name}'")
    return True


def _ensure_image_in_db(game: Game, image_path: Path, image_type: str) -> bool:
    """Ensure an existing image on disk is tracked in the database.

    Args:
        game: Game instance
        image_path: Path to existing image file
        image_type: One of "cover", "screenshot", "mix"

    Returns:
        True if record was created, False if already exists
    """
    file_path_str = str(image_path)

    try:
        _, created = GameImage.objects.get_or_create(
            file_path=file_path_str,
            defaults={
                "game": game,
                "file_name": image_path.name,
                "file_size": image_path.stat().st_size,
                "image_type": image_type,
                "source": "downloaded",  # Cached artwork in managed storage
            },
        )
    except OSError as e:
        logger.error(f"Error creating GameImage record for {image_path}: {e}")
        return False
    if created:
        logger.info(f"Added {image_type} image to database for '{game.name}'")
    return created


def download_images_for_game(game: Game, media_list: list[dict]) -> int:
    """Download and save images for a game.

    Args:
        game: Game instance
        media_list: List of media dicts from ScreenScraper API

    Returns:
        Number of images downloaded

    Raises:
        ScreenScraperRateLimited: When ScreenScraper is paused or throttles a
            download; images downloaded before it are kept.
    """
    if not media_list:
        return 0

    game_dir = _get_game_dir(game, _get_image_storage_path())
    game_dir.mkdir(parents=True, exist_ok=True)

    client = ScreenScraperClient()
    downloaded = 0

    download_mix = Setting.get("metadata_download_mix", True)
    for media in media_list:
        media_type = media.get("type", "")
        media_url = media.get("url", "")
        image_type = MEDIA_IMAGE_TYPES.get(media_type)

        if not media_url or not image_type:
            logger.debug(f"Skipping unsupported media type: {media_type}")
            continue
        if media_type == "mixrbv1" and not download_mix:
            continue

        # Images already on disk (any extension) are only tracked
        existing = _find_image(game_dir, media_type)
        if existing:
            logger.info(
                f"Skipping {media_type} download for '{game.name}' - "
                f"image exists: {existing.name}"
            )
            _ensure_image_in_db(game, existing, image_type)
            if media_type == "wheel":
                existing_mini = _find_image(game_dir, "wheel-mini")
                if existing_mini:
                    _ensure_image_in_db(game, existing_mini, "wheel_mini")
            continue

        # Download to a temp file first (the Content-Type gives the
        # extension); only a complete download gets its final name. A
        # throttled download raises ScreenScraperRateLimited so the job
        # reschedules and its rerun downloads the images still missing.
        temp_path = _temp_sibling(game_dir, media_type)
        ext = client.download_image(media_url, str(temp_path))
        if not ext:
            continue
        final_path = game_dir / f"{media_type}{ext}"
        os.replace(temp_path, final_path)
        downloaded += 1
        logger.info(f"Downloaded {media_type} image for '{game.name}'")
        _ensure_image_in_db(game, final_path, image_type)

        if media_type == "wheel":
            mini_path = create_wheel_mini(final_path)
            if mini_path:
                downloaded += 1
                _ensure_image_in_db(game, mini_path, "wheel_mini")

    return downloaded


def fetch_system_metadata_for_job(progress_callback=None) -> dict:
    """Fetch metadata for systems with games from ScreenScraper.

    Only fetches for systems that have at least 1 game in the library.

    Args:
        progress_callback: Optional callback for progress updates

    Returns:
        Dict with 'updated', 'skipped', and 'icons_downloaded' counts
    """
    from django.db.models import Count

    client = ScreenScraperClient()
    systems_data = client.get_systems_list()

    # Build lookup by ScreenScraper ID
    ss_systems = {s["id"]: s for s in systems_data}

    updated = 0
    skipped = 0
    icons_downloaded = 0
    processed = 0

    # Get image storage path
    base_path = Path(_get_image_storage_path())

    # Only fetch for systems with at least 1 game and at least 1 screenscraper_id
    systems = list(
        System.objects.exclude(screenscraper_ids=[])
        .annotate(game_count=Count("games"))
        .filter(game_count__gt=0)
    )

    total = len(systems)

    # Initial progress update
    if progress_callback:
        progress_callback(
            {
                "systems_total": total,
                "systems_processed": 0,
                "current_system": "",
                "systems_updated": 0,
                "icons_downloaded": 0,
            }
        )

    for system in systems:
        processed += 1

        # Update progress
        if progress_callback:
            progress_callback(
                {
                    "systems_total": total,
                    "systems_processed": processed,
                    "current_system": system.name,
                    "systems_updated": updated,
                    "icons_downloaded": icons_downloaded,
                }
            )

        ss_data = ss_systems.get(system.screenscraper_id)
        if not ss_data:
            logger.debug(
                f"System {system.slug} (ID {system.screenscraper_id}) "
                "not found in ScreenScraper"
            )
            skipped += 1
            continue

        # Update release year
        system.release_year = ss_data.get("release_year", "")

        # Download the icon unless an earlier run already has
        system_dir = base_path / "systems" / system.slug
        icon_path = _find_image(system_dir, "icon")
        icon_url = ss_data.get("icon_url")
        if not icon_path and icon_url:
            icon_path = _download_system_icon(system, icon_url, base_path, client)
            if icon_path:
                icons_downloaded += 1
        if icon_path:
            system.icon_path = str(icon_path)

        system.metadata_updated_at = timezone.now()
        system.save()
        updated += 1
        logger.info(f"Updated metadata for system '{system.name}'")

    return {
        "updated": updated,
        "skipped": skipped,
        "icons_downloaded": icons_downloaded,
    }


def _download_system_icon(
    system: System, icon_url: str, base_path: Path, client: ScreenScraperClient
) -> Path | None:
    """Download icon for a system.

    Args:
        system: System instance
        icon_url: URL to download icon from
        base_path: Base path for storing metadata images
        client: ScreenScraper client for downloading

    Returns:
        Path to the saved icon, or None if the download failed
    """
    system_dir = base_path / "systems" / system.slug
    system_dir.mkdir(parents=True, exist_ok=True)

    # download_image removes the temp file if the download fails
    temp_path = _temp_sibling(system_dir, "icon")
    ext = client.download_image(icon_url, str(temp_path))
    if not ext:
        return None

    final_path = system_dir / f"icon{ext}"
    os.replace(temp_path, final_path)
    logger.info(f"Downloaded icon for system '{system.name}'")
    return final_path
