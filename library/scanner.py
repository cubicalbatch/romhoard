"""ROM directory scanner.

Scans directories for ROM files and adds them to the database.
"""

import hashlib
import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

from django.conf import settings
from django.db import DatabaseError, IntegrityError, models, transaction
from procrastinate.exceptions import JobAborted

from . import archive as archive_utils
from .chd import extract_chd_sha1, is_chd_file
from .extensions import (
    archive_has_game_content,
    build_exclusive_extension_map,
    get_full_extension,
    is_acceptable_extension,
    is_compound_rom_extension,
    is_non_rom_extension,
    load_non_rom_extensions,
    load_non_rom_filenames,
    COMPRESSED_EXTENSIONS,
    IMAGE_EXTENSIONS,
)
from .merge import find_existing_game
from .models import Game, GameImage, ROM, ROMSet, System
from .parser import (
    get_switch_content_info,
    parse_rom_filename,
)
from .system_loader import get_systems_config
import logging

logger = logging.getLogger(__name__)

# Most seconds between progress reports. Each report also lets the callback
# cancel the scan (run_scan raises JobAborted from it), so this bounds how long
# a cancelled scan keeps going beyond the file it is working on.
PROGRESS_INTERVAL_SECONDS = 1.0

# BIOS file names: the word "bios" in the title, before the first tag
# ("bios7.bin", "gba_bios.bin", "GBA BIOS.zip"; a neighbouring letter means a
# title such as "BioShock" or "Symbiosis"), or an exact "[BIOS]"/"(BIOS)" tag
# (No-Intro's "[BIOS] Game Boy Advance (World).gba"). A tag that merely
# mentions a BIOS describes a game: "[req BS-X bios]", "(No BIOS)",
# "(Uni-BIOS)". So does a title combining a game with its BIOS: only the part
# before a " + " counts (GoodSNES's "Poi Poi Ninja + ST BIOS"; some tools turn
# the "+" into a run of spaces).
BIOS_TITLE_PATTERN = re.compile(r"(?<![a-z])bios(?![a-z])", re.IGNORECASE)
BIOS_TAG_PATTERN = re.compile(r"\[bios\]|\(bios\)", re.IGNORECASE)
TITLE_COMBINATION_PATTERN = re.compile(r"\s\+\s|\s{3,}")

# Version of the scanner's classification code: which files are imported as
# ROMs, and under which system. Bump it when a change to this module or to
# library/extensions.py changes that outcome for files already on disk (e.g.
# the BIOS name rule). Each container start compares
# classification_rules_fingerprint() with the one last applied and, when they
# differ, rescans every saved path (manage.py rescan_if_rules_changed).
# Edits to systems.json and non_rom_extensions.json need no bump.
SCANNER_RULES_VERSION = 2

# systems.json fields the scanner classifies with, and the value an entry
# that omits one gets (as sync_systems fills it in). The name counts because
# the scanner walks systems in name order (System.Meta.ordering), which
# settles an exclusive extension two systems both claim.
CLASSIFICATION_SYSTEM_FIELDS = {
    "slug": "",
    "name": "",
    "extensions": [],
    "exclusive_extensions": [],
    "folder_names": [],
    "archive_as_rom": False,
}


class ScanProgress:
    """Scan counters, reported to the scan's progress callback.

    The first report goes out at once, later ones at most every
    PROGRESS_INTERVAL_SECONDS, at file and archive-member boundaries. The
    callback may raise JobAborted to cancel the scan: report outside per-file
    error handlers, or re-raise JobAborted ahead of them, so the abort reaches
    the caller instead of being logged as a failed file.

    Attributes:
        files_processed: Files walked plus members of the archives opened
        roms_found: ROMs added so far
        images_found: Images found so far
        current_directory: What the scan is working on
    """

    def __init__(self, callback: Callable[[dict], None] | None) -> None:
        self.callback = callback
        self.files_processed = 0
        self.roms_found = 0
        self.images_found = 0
        self.current_directory = ""
        self._last_report: float | None = None

    def file_seen(self) -> None:
        """Count one file or archive member and report if a report is due."""
        self.files_processed += 1
        self.report()

    def report(self, force: bool = False) -> None:
        """Send the counters to the callback when a report is due (or forced)."""
        if self.callback is None:
            return
        now = time.monotonic()
        if (
            not force
            and self._last_report is not None
            and now - self._last_report < PROGRESS_INTERVAL_SECONDS
        ):
            return
        self._last_report = now
        self.callback(
            {
                "files_processed": self.files_processed,
                "roms_found": self.roms_found,
                "images_found": self.images_found,
                "current_directory": self.current_directory,
            }
        )


def _classification_fields(system: dict) -> dict:
    """Return a systems.json entry's CLASSIFICATION_SYSTEM_FIELDS, lists sorted."""
    fields = {}
    for name, default in CLASSIFICATION_SYSTEM_FIELDS.items():
        value = system.get(name, default)
        fields[name] = sorted(value) if isinstance(value, list) else value
    return fields


def classification_rules_fingerprint() -> str:
    """Hash every input that decides which files a scan imports, and where.

    Covers SCANNER_RULES_VERSION, the CLASSIFICATION_SYSTEM_FIELDS of each
    systems.json entry, and the non-ROM extension and filename lists. Fields
    detection ignores (screenscraper_ids, skip_checksum), the order of
    entries and the order within their lists are left out: none of them
    changes a scan's result.

    Returns:
        Hex SHA-256 digest; an unchanged digest means a rescan would classify
        every file the way the last one did.
    """
    systems = sorted(
        (_classification_fields(system) for system in get_systems_config()),
        key=lambda system: system["slug"],
    )
    rules = {
        "version": SCANNER_RULES_VERSION,
        "systems": systems,
        "non_rom_extensions": sorted(load_non_rom_extensions()),
        "non_rom_filenames": sorted(load_non_rom_filenames()),
    }
    encoded = json.dumps(rules, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def get_library_root() -> str:
    """Get the configured library root path."""
    return getattr(settings, "ROM_LIBRARY_ROOT", "")


def to_absolute_path(storage_path: str) -> str:
    """Convert a storage path to an absolute path.

    If ROM_LIBRARY_ROOT is set and path is relative, prepends the root.
    Otherwise returns the path unchanged.
    """
    library_root = get_library_root()
    if not library_root:
        return storage_path

    if os.path.isabs(storage_path):
        return storage_path

    return os.path.join(library_root, storage_path)


def is_bios_file(filename: str, file_path: str) -> bool:
    """
    Check if a file is a BIOS file based on filename or path.

    A file is BIOS when its title (the name before the first tag, up to a
    " + " naming what it is combined with) holds the word "bios", when it has
    a "[BIOS]" or "(BIOS)" tag, or when any folder in its path is "bios".
    "BioShock (USA).iso", "Game (No BIOS).chd" and "Game + ST BIOS (ST).smc"
    are games.

    Args:
        filename: The file name (e.g., "bios.bin")
        file_path: The full file path (e.g., "/roms/snes/bios/bios.bin")

    Returns:
        True if the file is a BIOS file, False otherwise
    """
    title = re.split(r"[(\[]", filename, maxsplit=1)[0]
    title = TITLE_COMBINATION_PATTERN.split(title, maxsplit=1)[0]
    if BIOS_TITLE_PATTERN.search(title) or BIOS_TAG_PATTERN.search(filename):
        return True

    # Check if any directory component in the path is "bios" (case-insensitive)
    path = Path(file_path)
    for part in path.parts:
        if part.lower() == "bios":
            return True

    return False


def _has_image_word(path_lower: str, *words: str) -> bool:
    """Whether a word starts somewhere in the path ("boxart", "_box", not
    "xbox")."""
    return any(re.search(rf"(?<![a-z]){word}", path_lower) for word in words)


def detect_image_type(file_path: str) -> str:
    """Detect image type from words in its path ("box", "cover", "mix",
    "screenshot"); pass the path below the scan root, so where the library
    is mounted says nothing."""
    path_lower = file_path.lower()

    if _has_image_word(path_lower, "mix"):
        return "mix"

    has_cover = _has_image_word(path_lower, "box", "cover")
    has_screenshot = _has_image_word(path_lower, "screenshot")

    if has_cover and has_screenshot:
        return "mix"
    if has_cover:
        return "cover"
    if has_screenshot:
        return "screenshot"

    return ""


def scanned_image_type(relative_path: str, game: Game) -> str:
    """Type of a scanned image of a game.

    Words in its path decide (detect_image_type). An image without one,
    named exactly like one of the game's ROM files ("Game (USA).png" next to
    "Game (USA).nes", case aside), is the game's cover unless it already has
    one.

    Args:
        relative_path: Image path below the scan root
        game: Game the image was matched to

    Returns:
        A GameImage.image_type value; "" when unknown.
    """
    image_type = detect_image_type(relative_path)
    if image_type or game.images.filter(image_type="cover").exists():
        return image_type
    stem = Path(relative_path).stem.casefold()
    rom_names = ROM.objects.filter(rom_set__game=game).values_list(
        "file_name", flat=True
    )
    named_like_a_rom = any(Path(name).stem.casefold() == stem for name in rom_names)
    return "cover" if named_like_a_rom else ""


def build_extension_map(systems: list) -> dict:
    """Build map of exclusive extensions to systems.

    Uses explicit exclusive_extensions field from system config.

    Args:
        systems: List of System objects

    Returns:
        dict mapping extension to System for exclusive extensions only
    """
    return build_exclusive_extension_map(systems)


def match_by_folder(path: Path, systems: list) -> Optional[System]:
    """Return the system whose folder alias claims the path component nearest
    the filename; config order breaks shared-alias ties. None if no match."""
    for part in reversed(path.parts[:-1]):
        part_lower = part.lower()
        for system in systems:
            if any(name.lower() == part_lower for name in system.folder_names):
                return system
    return None


def is_binary_file(file_path: str) -> bool:
    """Return whether a file looks binary (has NUL bytes in its first 4 KiB).

    Unreadable files count as binary so a read failure never reclassifies a
    stored ROM as a text document.
    """
    try:
        with open(file_path, "rb") as f:
            return b"\0" in f.read(4096)
    except OSError:
        return True


def resolve_folder_decision(
    file_path: str, systems_cache: list, internal_path: str = ""
) -> tuple[Optional[System], str]:
    """Return (nearest folder system, decision path) for a disk file or
    archive member; the internal member folder is consulted first and a
    matched inner folder is final. (None, "") if no alias matched anywhere."""
    if internal_path:
        system = match_by_folder(Path(internal_path), systems_cache)
        if system:
            return system, internal_path
    system = match_by_folder(Path(file_path), systems_cache)
    if system:
        return system, file_path
    return None, ""


def detect_system_details(
    file_path: str,
    systems_cache: list,
    exclusive_map: dict,
    internal_path: str = "",
) -> tuple[Optional[System], str]:
    """Classify a disk file or archive member as (system, reason).

    The nearest folder wins when it accepts the extension; non-ROM extensions
    pass only through their configured exclusive claimant's folder (.md in
    Genesis) or, for files on disk, when the content is binary (a Mega Drive
    .md ROM, not markdown); otherwise the exclusive extension mapping falls
    back, and a rejecting folder without one blocks the file.
    """
    path = Path(internal_path or file_path)
    extension = get_full_extension(path.name)
    if not extension:
        return None, "no_extension"

    folder_system, folder_path = resolve_folder_decision(
        file_path, systems_cache, internal_path
    )
    if internal_path:
        folder_reason = (
            "internal_folder" if folder_path == internal_path else "archive_folder"
        )
    else:
        folder_reason = "folder"
    exclusive_system = exclusive_map.get(extension)

    if is_non_rom_extension(extension):
        # The blocklist yields only to the claimant's own folder context, or
        # to a binary file on disk: text formats never contain NUL bytes.
        if exclusive_system is not None and (
            exclusive_system == folder_system
            or (not internal_path and is_binary_file(file_path))
        ):
            return exclusive_system, "exclusive_extension"
        return None, "non_rom_extension"

    if folder_system is not None:
        if is_acceptable_extension(extension, folder_system):
            # Keep the common same-system exclusive reason stable.
            if exclusive_system == folder_system:
                return folder_system, "exclusive_extension"
            return folder_system, folder_reason
        if exclusive_system is not None:
            return exclusive_system, "exclusive_extension"
        return None, "unsupported_extension"

    if exclusive_system is not None:
        return exclusive_system, "exclusive_extension"
    return None, "no_folder_match"


def detect_system_for_archived_file(
    archive_path: str,
    internal_path: str,
    systems_cache: list,
    exclusive_map: dict,
) -> Optional[System]:
    """Detect the system for a ROM inside an archive."""
    system, reason = detect_system_details(
        archive_path, systems_cache, exclusive_map, internal_path
    )
    if system or reason == "unsupported_extension":
        logger.debug(
            "Archive member %s!%s: %s (%s)",
            archive_path,
            internal_path,
            system,
            reason,
        )
    return system


def detect_system(
    file_path: str,
    systems_cache: list,
    exclusive_map: dict,
) -> Optional[System]:
    """Detect the system for a ROM file."""
    system, reason = detect_system_details(file_path, systems_cache, exclusive_map)
    if system or reason == "unsupported_extension":
        logger.debug("File %s: %s (%s)", file_path, system, reason)
    return system


def normalize_name_for_matching(name: str) -> str:
    """Normalize a name for comparison by lowercasing and removing punctuation."""
    # Convert to lowercase and replace underscores with spaces
    name = name.lower().replace("_", " ")
    # Remove punctuation except spaces
    name = re.sub(r"[^\w\s]", "", name)
    # Normalize whitespace
    name = re.sub(r"\s+", " ", name).strip()
    return name


def match_image_to_game(
    image_name: str,
    system: System,
    games_with_normalized: list[tuple[Game, str]] | None = None,
) -> Optional[Game]:
    """
    Find a game matching the image filename using smart matching.

    Matching strategy (in order of priority):
    1. Exact normalized match (case-insensitive)
    2. Game name starts with image name at word boundary
       - Allows "Zelda" to match "Zelda - A Link to the Past"
       - Still prevents "Mario" matching "Mario Kart" (see below)
    3. Image name starts with game name at word boundary

    The key insight is that image names are typically shortened versions of
    game names ("Zelda" for "Zelda - A Link to the Past"), not ambiguous
    prefixes. We allow these matches but verify it's the best match.

    Args:
        image_name: Image filename without extension (e.g., "Wario Land 4")
        system: System to search within
        games_with_normalized: Optional preloaded list of (Game, normalized_name)
            pairs for this system to avoid repeated DB queries during scans

    Returns:
        Game instance or None if no match
    """
    normalized_image = normalize_name_for_matching(image_name)
    if not normalized_image:
        return None

    if games_with_normalized is None:
        games_with_normalized = [
            (game, normalize_name_for_matching(game.name))
            for game in Game.objects.filter(system=system)
        ]

    # Strategy 1: Exact normalized match (highest priority)
    for game, game_norm in games_with_normalized:
        if game_norm == normalized_image:
            return game

    # Strategy 2 & 3: Prefix matching with scoring
    # Find all matches and pick the best one
    matches = []

    for game, game_norm in games_with_normalized:
        if not game_norm:
            continue

        # Check if game name starts with image name
        if game_norm.startswith(normalized_image):
            remainder = game_norm[len(normalized_image) :]
            # Must be word boundary (empty or space)
            if not remainder or remainder.startswith(" "):
                # Score based on how much of the game name is matched
                score = len(normalized_image) / len(game_norm)
                matches.append((game, score))

        # Check if image name starts with game name
        elif normalized_image.startswith(game_norm):
            remainder = normalized_image[len(game_norm) :]
            if not remainder or remainder.startswith(" "):
                score = len(game_norm) / len(normalized_image)
                matches.append((game, score))

    # Return the best match (highest score = closest match)
    if matches:
        matches.sort(key=lambda x: x[1], reverse=True)
        return matches[0][0]

    return None


def get_source_path(
    file_path: str, archive_path: str = "", path_in_archive: str = ""
) -> str:
    """Get source identifier for ROMSet grouping.

    For archived ROMs: archive_path + parent folder within archive
    For loose files: parent directory

    This ensures ROMs in different folders within an archive get separate ROMSets,
    while multi-disc games in the same folder stay grouped.
    """
    if archive_path:
        if path_in_archive:
            parent_in_archive = os.path.dirname(path_in_archive)
            if parent_in_archive:
                return f"{archive_path}/{parent_in_archive}"
        return archive_path
    return os.path.dirname(file_path)


def rom_file_crc32(system: System, file_path: str) -> str:
    """CRC32 of a whole ROM file, or "" for systems that skip checksums.

    Switch dumps are multi-gigabyte and their CRC almost never identifies a
    game that ScreenScraper's filename lookups miss, so hashing them only
    costs hours of disk reads.

    Args:
        system: System the file belongs to
        file_path: Path to the ROM file

    Returns:
        Lowercase hex CRC32, or "" when the system skips checksums.
    """
    if system.skip_checksum:
        return ""
    return archive_utils.compute_file_crc32(file_path)


def get_or_create_rom_set(
    name: str,
    system: System,
    region: str,
    revision: str,
    source_path: str = "",
    crc32: str = "",
    sha1: str = "",
) -> tuple[ROMSet, bool]:
    """
    Find or create a Game and ROMSet.

    Identification (Hasheous naming, ScreenScraper metadata) runs after the
    scan in background jobs; see `queue_game_followup`.

    Args:
        name: Game name (from parsed filename)
        system: System instance
        region: Region string (may be empty)
        revision: Revision string (may be empty)
        source_path: Source identifier for grouping (archive path or parent dir)
        crc32: Optional CRC32 hash used to find an existing game
        sha1: Optional SHA1 hash used to find an existing game (CHD files)

    Returns:
        Tuple of (ROMSet, followup_needed). followup_needed is True for new
        games and for unidentified games that just gained a ROMSet; the
        caller queues their identification/metadata once its writes finish.
    """
    # Resolve-lock-or-create in one bounded flow. Every existing candidate is
    # reloaded with select_for_update() before use so a concurrent merge
    # cannot delete it between selection and ROMSet/ROM creation. A candidate
    # that vanished before its lock is re-resolved (its ROMs may have moved to
    # the canonical game); a create that loses a constraint race re-resolves
    # and returns to the same lock path. Creation runs behind a savepoint so
    # a constraint conflict leaves the caller's transaction usable. After the
    # bounded attempts, fail rather than continue with an unlocked game.
    game = find_existing_game(name=name, system=system, crc32=crc32, sha1=sha1)
    game_created = False
    for _ in range(3):
        if game is not None and transaction.get_connection().in_atomic_block:
            try:
                game = Game.objects.select_for_update().get(pk=game.pk)
            except Game.DoesNotExist:
                logger.debug("Game pk=%s vanished before lock; re-resolving", game.pk)
                game = find_existing_game(
                    name=name, system=system, crc32=crc32, sha1=sha1
                )
                continue
        try:
            with transaction.atomic():
                if game:
                    logger.debug(f"Found existing game: {game} (pk={game.pk})")
                else:
                    game = Game.objects.create(
                        name=name, system=system, name_source=Game.SOURCE_FILENAME
                    )
                    game_created = True
                    logger.debug(f"Created new game: {game} (pk={game.pk})")
                break
        except IntegrityError:
            # Savepoint rolled back: another scan created the game first.
            # Re-resolve and loop back to the lock path above; the recovered
            # candidate is locked before use.
            logger.debug(
                f"IntegrityError creating game '{name}' - finding existing game"
            )
            game = find_existing_game(name=name, system=system)
            game_created = False
    else:
        raise DatabaseError(
            f"Could not resolve a locked or create a new game '{name}' for "
            f"system '{system.slug}' after 3 attempts; refusing to continue "
            "with an unlocked game"
        )

    # Find or create rom set for this region/revision/source
    rom_set, rom_set_created = ROMSet.objects.get_or_create(
        game=game,
        region=region,
        revision=revision,
        source_path=source_path,
    )

    # Note: default ROMSet recalculation happens AFTER ROM creation in the caller,
    # since the ROMSet needs at least one ROM for scoring to work.

    # Follow-up candidates: new games, or existing games without a
    # screenscraper_id that just gained a ROMSet. Callers queue later.
    followup_needed = game_created or (not game.screenscraper_id and rom_set_created)

    return rom_set, followup_needed


def filter_rom_files_in_archive(
    contents: list[archive_utils.ArchiveInfo], system: System
) -> list[archive_utils.ArchiveInfo]:
    """
    Filter archive contents to valid ROM files for a system.

    Args:
        contents: List of ArchiveInfo objects from archive
        system: System to filter for

    Returns:
        List of ArchiveInfo objects that are valid ROM files
    """
    raw_exclusive = getattr(system, "exclusive_extensions", None)
    exclusive_exts = (
        {e.lower() for e in raw_exclusive}
        if isinstance(raw_exclusive, (list, tuple, set))
        else set()
    )

    valid = []
    for item in contents:
        # Skip nested archives - treat them as opaque files
        if archive_utils.is_nested_archive(item.name):
            continue

        ext = get_full_extension(item.name)
        if not ext:
            continue

        # Skip blocklisted non-ROM extensions unless exclusively claimed by
        # this system (e.g. Genesis .md).
        if is_non_rom_extension(ext) and ext not in exclusive_exts:
            continue

        # Check if extension is valid for this system (case-insensitive)
        if is_acceptable_extension(ext, system):
            valid.append(item)

    return valid


# Disc sheets and playlists name the other files of their game; an archive
# holding one is a single disc game, whatever its members' tags say.
DISC_SHEET_EXTENSIONS = {".cue", ".gdi", ".m3u", ".ccd", ".toc", ".mds"}

# Tags numbering a game's floppy disks or tape sides: "(Disk 1 of 2)",
# "(Disk B)", "[Side A]". Like disc numbers, they mark files that only work
# together.
MEDIA_NUMBER_TAG = re.compile(r"[(\[](?:disk|side)\s*(?:\d+|[a-z])\b", re.IGNORECASE)

# GoodTools dump flags and their rank (lower is better). A plain dump, with
# none of these flags, ranks PLAIN_DUMP_RANK. Translations rank with hacks:
# they are modified dumps, not another release.
VERIFIED_DUMP_FLAG = "!"
PLAIN_DUMP_RANK = 1
DUMP_FLAG_RANKS = (
    (re.compile(r"a\d*"), 2),  # alternate
    (re.compile(r"f\d*|BF"), 3),  # fixed
    (re.compile(r"o\d*"), 4),  # overdump
    (re.compile(r"T[+-].*"), 5),  # translation
    (re.compile(r"h(?:\d.*|[A-Z].*)?"), 6),  # hack
    (re.compile(r"p\d*"), 7),  # pirate
    (re.compile(r"t\d*(?:\+\d*)?"), 8),  # trainer
    (re.compile(r"b\d*"), 9),  # bad dump
)


@dataclass(frozen=True)
class ArchiveMember:
    """A member of a regular archive and the scanner's verdict on it.

    Attributes:
        item: The member as listed in the archive
        system: System it would be imported under, or None when skipped
        reason: Why: "nested_archive", "bios", or a detect_system_details()
            reason
    """

    item: archive_utils.ArchiveInfo
    system: Optional[System]
    reason: str = ""


@dataclass(frozen=True)
class ArchivePlan:
    """What a scan imports from a regular (not archive-as-ROM) archive.

    Attributes:
        members: Every member, in archive order
        imports: The ROM members that get a ROM record
        expanded: True when each import is its own ROM; False when the one
            import stands for the whole archive
    """

    members: list[ArchiveMember]
    imports: list[ArchiveMember]
    expanded: bool


def is_disc_set(member_names: Iterable[str]) -> bool:
    """Whether archive members are the files of one multi-file disc game.

    True for two or more names when one of them is a disc sheet or playlist
    (DISC_SHEET_EXTENSIONS: .cue, .gdi, .m3u, .ccd, .toc, .mds) or carries a
    disc number: a disc or track the parser reads ("(Disc 2)", "(Track 01)",
    " - CD1"), or a floppy disk or tape side ("(Disk 1 of 2)", "(Side B)").
    Such files only work together: the archive is never split by release,
    and a ROM standing for it is delivered as all of them. Copies of one
    game that differ in region or dump flags (a GoodMerge pack) are not a
    disc set. Only base names count, and whether the members are one game
    at all is the caller's question (should_expand_archive compares parsed
    names first).

    Args:
        member_names: Names (or paths) of the archive's game files

    Returns:
        True when the members form a disc set.
    """
    names = [Path(name).name for name in member_names]
    return len(names) > 1 and any(
        get_full_extension(name) in DISC_SHEET_EXTENSIONS
        or parse_rom_filename(name)["disc"] is not None
        or MEDIA_NUMBER_TAG.search(name)
        for name in names
    )


def should_expand_archive(
    rom_files: list[archive_utils.ArchiveInfo],
    arcade: bool = False,
    systems: list[System] | None = None,
) -> bool:
    """Determine whether an archive should be expanded into individual ROMs.

    An archive expands when its ROMs belong to several systems or parse to
    several game names, or when it holds several releases of one game
    (a GoodMerge pack: "(USA)" and "(Japan)", or "(USA)" and "(USA) (Rev 1)").
    A member without a region tells nothing about its release ("Wild
    Arms.bin" next to "Wild Arms (USA).cue"). A disc game (is_disc_set)
    never expands on releases: a download of one of its files alone would
    be unplayable.

    Args:
        rom_files: List of ArchiveInfo objects for ROM files
        arcade: Passed through to parse_rom_filename (VS-cabinet synthesis)
        systems: Optional parallel list of detected System objects for each item

    Returns:
        True if archive should be expanded, False if it holds one release
    """
    if len(rom_files) <= 1:
        return False

    if systems is not None and len(set(systems)) > 1:
        return True

    names = [Path(item.name).name for item in rom_files]
    parsed = [parse_rom_filename(name, arcade=arcade) for name in names]
    if len({p["name"].lower().strip() for p in parsed}) > 1:
        return True

    if is_disc_set(names):
        return False

    releases = {
        (p["region"].lower().strip(), p["revision"].lower().strip())
        for p in parsed
        if p["region"]
    }
    return len(releases) > 1


def dump_rank(tags: list[str]) -> tuple[int, list[str]]:
    """Rank a dump by its GoodTools flags.

    Args:
        tags: Tags from parse_rom_filename

    Returns:
        (rank, remaining tags): 0 for a verified "[!]" dump, PLAIN_DUMP_RANK
        without flags, else the rank of the worst flag; then the tags that
        are not dump flags.
    """
    ranks: list[int] = []
    other: list[str] = []
    for tag in tags:
        if tag == VERIFIED_DUMP_FLAG:
            continue
        rank = next(
            (rank for flag, rank in DUMP_FLAG_RANKS if flag.fullmatch(tag)), None
        )
        if rank is None:
            other.append(tag)
        else:
            ranks.append(rank)
    if ranks:
        return max(ranks), other
    return (0 if VERIFIED_DUMP_FLAG in tags else PLAIN_DUMP_RANK), other


def select_preferred_dumps(roms: list[ArchiveMember]) -> list[ArchiveMember]:
    """Keep the best dump among members that differ only in dump flags.

    A GoodMerge pack holds "Contra (U) [!]" next to "[b1]", "[h1]" and "[t1]"
    copies. They would all land in the USA ROMSet, so a download would
    bundle every copy; only the best-ranked one is imported. A release whose
    dumps all carry flags keeps its best one, so no release is dropped.

    Args:
        roms: ROM members of one archive, in archive order

    Returns:
        The kept members, in archive order.
    """
    best: dict[tuple, tuple[int, int]] = {}
    for index, member in enumerate(roms):
        assert member.system is not None
        name = Path(member.item.name).name
        parsed = parse_rom_filename(name, arcade=member.system.archive_as_rom)
        rank, other_tags = dump_rank(parsed["tags"])
        key = (
            member.system.pk,
            os.path.dirname(member.item.name),
            parsed["name"].lower(),
            parsed["region"],
            parsed["revision"],
            parsed["disc"],
            get_full_extension(name),
            tuple(other_tags),
        )
        if key not in best or rank < best[key][0]:
            best[key] = (rank, index)
    kept = {index for _, index in best.values()}
    return [member for index, member in enumerate(roms) if index in kept]


def _member_dump_rank(member: ArchiveMember) -> int:
    """Rank an archive member's dump by its GoodTools flags (see dump_rank)."""
    assert member.system is not None
    name = Path(member.item.name).name
    return dump_rank(
        parse_rom_filename(name, arcade=member.system.archive_as_rom)["tags"]
    )[0]


def select_archive_imports(
    roms: list[ArchiveMember],
) -> tuple[list[ArchiveMember], bool]:
    """Choose which ROM members of an archive get ROM records.

    Args:
        roms: The archive's ROM members (system set), in archive order

    Returns:
        (imports, expanded): every preferred dump with expanded=True when the
        archive expands (should_expand_archive). Otherwise one member stands
        for the whole archive: the first of a disc set (is_disc_set), else
        the best of its preferred dumps, so a single-release GoodMerge pack
        is stored as its verified dump, CRC and all, not as whichever copy
        comes first.
    """
    if not roms:
        return [], False
    systems = [member.system for member in roms if member.system is not None]
    arcade = len(set(systems)) == 1 and systems[0].archive_as_rom
    if should_expand_archive([m.item for m in roms], arcade=arcade, systems=systems):
        return select_preferred_dumps(roms), True
    if is_disc_set(member.item.name for member in roms):
        return roms[:1], False
    return [min(select_preferred_dumps(roms), key=_member_dump_rank)], False


def classify_archive_member(
    archive_path: str, member: str, systems_cache: list, exclusive_map: dict
) -> tuple[Optional[System], str]:
    """Classify one archive member as (system, reason), as a scan does.

    Nested archives and BIOS files are skipped; everything else follows
    detect_system_details().
    """
    if archive_utils.is_nested_archive(member):
        return None, "nested_archive"
    if is_bios_file(Path(member).name, member):
        return None, "bios"
    return detect_system_details(archive_path, systems_cache, exclusive_map, member)


def plan_archive(
    archive_path: str,
    contents: list[archive_utils.ArchiveInfo],
    systems_cache: list,
    exclusive_map: dict,
) -> ArchivePlan:
    """Decide what a scan imports from a regular archive, without the DB.

    process_archive() imports exactly plan.imports; diagnose_roms reports
    from the same plan.

    Args:
        archive_path: Path to the archive file
        contents: The archive's members
        systems_cache: List of all System objects
        exclusive_map: Map of exclusive extensions to systems

    Returns:
        The ArchivePlan.
    """
    members = [
        ArchiveMember(
            item,
            *classify_archive_member(
                archive_path, item.name, systems_cache, exclusive_map
            ),
        )
        for item in contents
    ]
    imports, expanded = select_archive_imports([m for m in members if m.system])
    return ArchivePlan(members=members, imports=imports, expanded=expanded)


def delete_rom_and_orphans(rom: ROM) -> tuple[int, int]:
    """Delete a ROM plus the ROMSet and Game it leaves empty.

    Returns:
        (ROMSets deleted, Games deleted)
    """
    rom_set = rom.rom_set
    game = rom_set.game
    rom.delete()
    if rom_set.roms.exists():
        return 0, 0
    rom_set.delete()
    if game.rom_sets.exists():
        from .romset_scoring import recalculate_default_romset

        game.refresh_from_db(fields=["default_rom_set"])
        recalculate_default_romset(game)
        return 1, 0
    game.delete()
    return 1, 1


def reconcile_stored_rom(system: System, **lookup) -> str:
    """Check a stored ROM against the system detected for it now.

    A ROM stored under another system (an older detector misread its folder)
    is deleted with its orphans so the caller re-imports it; a system the
    user picked by hand always stands.

    Args:
        system: System the current detector assigns to the file
        **lookup: ROM field filters identifying the stored record

    Returns:
        "absent" (nothing stored), "current" (keep it) or "reclassified"
        (stale record removed; import the file again)
    """
    rom = ROM.objects.filter(**lookup).select_related("rom_set__game").first()
    if rom is None:
        return "absent"
    game = rom.rom_set.game
    if game.system_id == system.pk or game.name_source == Game.SOURCE_MANUAL:
        return "current"
    logger.info(
        "Reclassifying %s: system %s -> %s",
        rom.file_path,
        game.system_id,
        system.slug,
    )
    with transaction.atomic():
        delete_rom_and_orphans(rom)
    return "reclassified"


def stored_rom_matches_system(system: System, **lookup) -> bool:
    """Check whether an existing ROM can be kept without modifying it."""
    return (
        ROM.objects.filter(**lookup)
        .filter(
            models.Q(rom_set__game__system=system)
            | models.Q(rom_set__game__name_source=Game.SOURCE_MANUAL)
        )
        .exists()
    )


def stored_archive_rom(archive_path: str, system: System) -> ROM | None:
    """Return the one stored ROM of an archive, when it can stand for it.

    A collapsed archive has a single ROM record, standing for the whole
    archive. It qualifies when it is the archive's only record and stays
    under the detected system (or the user's), as stored_rom_matches_system
    requires.

    Args:
        archive_path: Path to the archive
        system: System the scan detects for the archive's representative

    Returns:
        The stored ROM, or None.
    """
    roms = list(
        ROM.objects.filter(archive_path=archive_path).select_related(
            "rom_set__game"
        )[:2]
    )
    if len(roms) != 1:
        return None
    game = roms[0].rom_set.game
    if game.system_id == system.pk or game.name_source == Game.SOURCE_MANUAL:
        return roms[0]
    return None


def keep_stored_archive_roms(archive_path: str, seen_paths: set) -> None:
    """Mark an unreadable archive's stored ROMs as seen so cleanup keeps them."""
    seen_paths.update(
        ROM.objects.filter(
            models.Q(archive_path=archive_path) | models.Q(file_path=archive_path)
        ).values_list("file_path", flat=True)
    )


def create_rom_from_archive_as_rom(
    archive_path: str,
    system: System,
    seen_paths: set,
) -> dict:
    """Create ROM entry for an archive that IS the ROM (e.g., MAME ZIPs)."""
    results = {
        "added": 0,
        "skipped": 0,
        "reclassified": 0,
        "errors": [],
        "game_ids": [],
    }

    seen_paths.add(archive_path)

    if stored_rom_matches_system(system, file_path=archive_path, archive_path=""):
        logger.debug("Skipped existing archive-as-ROM: %s", archive_path)
        results["skipped"] = 1
        return results

    filename = Path(archive_path).name
    parsed = parse_rom_filename(filename, arcade=system.archive_as_rom)

    try:
        file_size = os.path.getsize(archive_path)
    except OSError as e:
        results["errors"].append(f"Cannot read size: {archive_path}: {e}")
        keep_stored_archive_roms(archive_path, seen_paths)
        return results

    stored = reconcile_stored_rom(system, file_path=archive_path, archive_path="")
    results["reclassified"] = int(stored == "reclassified")

    # Compute CRC32 for the archive file itself
    try:
        crc32 = rom_file_crc32(system, archive_path)
    except Exception:
        crc32 = ""

    # Arcade games (archive_as_rom) are identified later by the metadata job
    # via ScreenScraper romnom (the archive name is the MAME short name).
    rom_set, followup_needed = get_or_create_rom_set(
        parsed["name"],
        system,
        parsed["region"],
        parsed["revision"],
        source_path=archive_path,  # Archive itself is the source
        crc32=crc32,
    )

    # Extract Switch content type if applicable
    switch_title_id, content_type = (
        get_switch_content_info(filename) if system.slug == "switch" else ("", "")
    )

    ROM.objects.create(
        rom_set=rom_set,
        file_path=archive_path,
        file_name=filename,
        file_size=file_size,
        crc32=crc32,
        tags=parsed["tags"],
        rom_number=parsed["rom_number"],
        disc=parsed["disc"],
        content_type=content_type,
        switch_title_id=switch_title_id,
    )

    # Recalculate default ROMSet now that a ROM exists
    from .romset_scoring import recalculate_default_romset

    recalculate_default_romset(rom_set.game)

    logger.debug(
        "Added archive-as-ROM: %s (system: %s, crc32: %s)",
        filename,
        system.name,
        crc32 or "(none)",
    )
    results["added"] = 1
    if followup_needed:
        # Follow-up jobs are queued by scan_directory after all scan writes
        # finish, so a merge cannot race this transaction.
        results["game_ids"].append(rom_set.game_id)
    return results


def create_archived_rom(
    archive_path: str,
    path_in_archive: str,
    file_size: int,
    system: System,
    seen_paths: set,
    use_archive_as_filename: bool = False,
    display_filename: str | None = None,
    crc32: str = "",
    parsing_filename: str | None = None,
) -> dict:
    """
    Create a ROM record for a file inside an archive.

    When the ROM stands for its whole archive (use_archive_as_filename) and
    the archive already has its one record for another member, that record
    is moved to this member in place: a rescan that picks the archive's
    verified dump instead of its first member keeps the game, its ROMSet,
    metadata and collection entries, even after the game was renamed.

    Args:
        archive_path: Path to the archive file
        path_in_archive: Path to ROM within archive
        file_size: Uncompressed size of the ROM
        system: System instance
        seen_paths: Set of paths seen in scan (for deduplication)
        use_archive_as_filename: If True, the ROM stands for the whole
            archive and displays the archive's name
        display_filename: If provided, override computed filename with this value
        crc32: Pre-computed CRC32 hash (from archive header if available)
        parsing_filename: If provided, use this exact filename for parsing instead of deriving from path_in_archive

    Returns:
        dict with keys: added (0 or 1), skipped (0 or 1), reclassified (0 or
        1), game_ids (games needing follow-up jobs)
    """
    # Composite path for uniqueness checking
    composite_path = f"{archive_path}!{path_in_archive}"
    seen_paths.add(composite_path)

    stored = reconcile_stored_rom(
        system, archive_path=archive_path, path_in_archive=path_in_archive
    )
    if stored == "current":
        logger.debug("Skipped existing archived ROM: %s", composite_path)
        return {
            "added": 0,
            "skipped": 1,
            "reclassified": 0,
            "game_ids": [],
        }

    # Parse filename (use internal file's name for metadata)
    if parsing_filename:
        internal_filename = Path(parsing_filename).name
    else:
        internal_filename = Path(path_in_archive).name

    parsed = parse_rom_filename(internal_filename, arcade=system.archive_as_rom)

    # Determine display filename
    if display_filename:
        final_display_filename = display_filename
    elif use_archive_as_filename:
        final_display_filename = Path(archive_path).name
    else:
        final_display_filename = internal_filename

    # Compute CRC32 if not already provided (skip re-opening for 0-byte members)
    if not crc32 and file_size > 0:
        crc32 = (
            archive_utils.compute_archived_file_crc32(archive_path, path_in_archive)
            or ""
        )

    # Extract Switch content type if applicable
    switch_title_id, content_type = (
        get_switch_content_info(internal_filename)
        if system.slug == "switch"
        else ("", "")
    )
    member_fields = {
        "file_path": composite_path,  # Logical path for display
        "file_name": final_display_filename,
        "file_size": file_size,
        "path_in_archive": path_in_archive,
        "crc32": crc32,
        "tags": parsed["tags"],
        "rom_number": parsed["rom_number"],
        "disc": parsed["disc"],
        "content_type": content_type,
        "switch_title_id": switch_title_id,
    }
    from .romset_scoring import recalculate_default_romset

    stored_rom = (
        stored_archive_rom(archive_path, system)
        if use_archive_as_filename and stored == "absent"
        else None
    )
    if stored_rom is not None:
        logger.info(
            "Archive %s now stands for %s (was %s)",
            archive_path,
            path_in_archive,
            stored_rom.path_in_archive,
        )
        for name, value in member_fields.items():
            setattr(stored_rom, name, value)
        stored_rom.save(update_fields=list(member_fields))
        recalculate_default_romset(stored_rom.rom_set.game)
        return {"added": 0, "skipped": 1, "reclassified": 0, "game_ids": []}

    rom_set, followup_needed = get_or_create_rom_set(
        parsed["name"],
        system,
        parsed["region"],
        parsed["revision"],
        source_path=get_source_path("", archive_path, path_in_archive),
        crc32=crc32,
    )

    # Create ROM record with archive info
    ROM.objects.create(rom_set=rom_set, archive_path=archive_path, **member_fields)

    # Recalculate default ROMSet now that a ROM exists
    recalculate_default_romset(rom_set.game)

    logger.debug(
        "Added archived ROM: %s (game: %s, system: %s, region: %s, crc32: %s)",
        final_display_filename,
        rom_set.game.name,
        system.name,
        rom_set.region or "(none)",
        crc32 or "(none)",
    )

    return {
        "added": 1,
        "skipped": 0,
        "reclassified": int(stored == "reclassified"),
        # Follow-up jobs are queued by scan_directory after all writes finish.
        "game_ids": [rom_set.game_id] if followup_needed else [],
    }


def process_archive(
    archive_path: str,
    systems_cache: list,
    exclusive_map: dict,
    seen_paths: set,
    progress: ScanProgress | None = None,
) -> dict:
    """
    Process an archive file, potentially extracting multiple ROMs.

    Strategy:
    1. Check if archive should be treated as ROM (e.g., Arcade/MAME)
    2. List archive contents first (always open archives now)
    3. Plan the import (plan_archive): classify each member, then either
       keep one ROM standing for the archive (one release of one game) or
       import each preferred dump on its own

    Args:
        archive_path: Path to archive file
        systems_cache: List of all System objects
        exclusive_map: Map of exclusive extensions to systems
        seen_paths: Set of paths seen in scan
        progress: Scan progress; each ROM member counts as a processed file
            and its reports may raise JobAborted to cancel the scan

    Returns:
        dict with keys: added, skipped, reclassified, errors, game_ids
        (games needing follow-up identification/metadata)
    """
    results = {
        "added": 0,
        "skipped": 0,
        "reclassified": 0,
        "errors": [],
        "game_ids": [],
    }
    progress = progress or ScanProgress(None)

    # List archive contents first (we always open archives now)
    contents: list[archive_utils.ArchiveInfo] | None = None
    read_error: Exception | None = None
    try:
        contents = archive_utils.list_archive_contents(archive_path)
    except Exception as e:
        read_error = e

    # Check if archive should be treated as ROM (e.g., Arcade/MAME)
    system = detect_system(archive_path, systems_cache, exclusive_map)
    if system and system.archive_as_rom:
        # Docs/config/source bundles (emulator INI packs, plugin sources)
        # living in an arcade folder are not games. An unreadable archive is
        # still imported: its content cannot be judged.
        if contents is not None and not archive_has_game_content(
            [item.name for item in contents]
        ):
            logger.debug("Skipped archive without game data: %s", archive_path)
            return results
        # Treat archive itself as the ROM, don't look inside
        return create_rom_from_archive_as_rom(
            archive_path=archive_path,
            system=system,
            seen_paths=seen_paths,
        )

    if contents is None:
        logger.error("Failed to read archive %s: %s", archive_path, read_error)
        results["errors"].append(f"Failed to read archive {archive_path}: {read_error}")
        keep_stored_archive_roms(archive_path, seen_paths)
        return results

    plan = plan_archive(archive_path, contents, systems_cache, exclusive_map)
    # Members represented by an import still count as processed files.
    for member in plan.members:
        if member.system and member not in plan.imports:
            progress.file_seen()
            if plan.expanded:
                logger.info(
                    "Skipped %s!%s: a better dump of the same release is imported",
                    archive_path,
                    member.item.name,
                )

    for member in plan.imports:
        progress.file_seen()
        assert member.system is not None
        result = create_archived_rom(
            archive_path=archive_path,
            path_in_archive=member.item.name,
            file_size=member.item.size,  # Uncompressed size
            system=member.system,
            seen_paths=seen_paths,
            # A collapsed archive's one ROM stands for the whole archive
            use_archive_as_filename=not plan.expanded,
            crc32=member.item.crc32,  # From the archive header if available
            parsing_filename=member.item.name,
        )
        results["added"] += result["added"]
        results["skipped"] += result["skipped"]
        results["reclassified"] += result["reclassified"]
        results["game_ids"].extend(result.get("game_ids", []))
        progress.roms_found += result["added"]

    return results


@dataclass
class ScanResult:
    """Outcome of one scan_directory call, returned to callers as a dict.

    Attributes:
        added: Number of new ROMs added
        skipped: Number of existing ROMs skipped
        reclassified: Number of ROMs re-imported under another system
        deleted_roms: Number of ROMs deleted (gone or no longer ROMs)
        images_added: Number of new images added
        images_skipped: Number of existing images skipped
        identification_queued: Number of Hasheous identification jobs
        metadata_queued: Number of games whose metadata fetch was queued
        errors: List of error messages
    """

    added: int = 0
    skipped: int = 0
    reclassified: int = 0
    deleted_roms: int = 0
    images_added: int = 0
    images_skipped: int = 0
    identification_queued: int = 0
    metadata_queued: int = 0
    errors: list[str] = field(default_factory=list)


def scan_directory(
    base_path: str,
    progress_callback: Optional[Callable[[dict], None]] = None,
    use_hasheous: bool = False,
    fetch_metadata: bool = True,
) -> dict:
    """
    Scan a directory for ROMs and images, adding them to the database.

    Stored ROMs are reconciled with the current detector: a ROM detected as
    another system is re-imported there (unless the user set its system by
    hand), and a stored ROM the scan no longer finds as a ROM, on disk or as
    a recognized archive member, is deleted along with any orphaned ROMSets
    and Games. ROMs inside unreadable archives or directories are kept, and
    nothing is deleted when the path holds no files at all (an unmounted
    drive looks exactly like that); an error reports the skipped cleanup.

    Args:
        base_path: Path to scan recursively
        progress_callback: Optional callback receiving progress dicts (see
            ScanProgress); it may raise JobAborted to cancel the scan, which
            then propagates before any stored ROM is deleted
        use_hasheous: If True, queue Hasheous naming for new games (runs
            alongside their metadata fetch)
        fetch_metadata: If True, auto-queue ScreenScraper metadata for new games

    Returns:
        The ScanResult fields as a dict, with every key always present.
    """
    base_path = os.path.abspath(base_path)
    logger.info("Starting scan of directory: %s", base_path)

    if not os.path.isdir(base_path):
        logger.error("Directory not found: %s", base_path)
        return asdict(ScanResult(errors=[f"Directory not found: {base_path}"]))

    added = 0
    skipped = 0
    reclassified = 0
    errors = []
    seen_paths = set()
    unreadable_dirs: list[str] = []
    images_added = 0
    images_skipped = 0
    followup_game_ids = []  # Games to identify/fetch metadata for, after all writes
    collected_images = []  # [(file_path, filename, system), ...]

    # Cache all systems and build extension map
    all_systems = list(System.objects.all())
    exclusive_map = build_extension_map(all_systems)

    progress = ScanProgress(progress_callback)

    def walk_error(error: OSError) -> None:
        """Record directories os.walk cannot list; their ROMs must survive."""
        logger.error("Cannot read directory %s: %s", error.filename, error)
        errors.append(f"Cannot read directory {error.filename}: {error}")
        unreadable_dirs.append(os.path.join(str(error.filename), ""))

    # Walk directory - process ALL files, let detect_system filter
    for root, _dirs, files in os.walk(base_path, onerror=walk_error):
        progress.current_directory = root
        for filename in files:
            # Re-sync live counts (an archive rolled back may have bumped them).
            progress.roms_found = added
            progress.images_found = len(collected_images)
            progress.file_seen()

            file_path = os.path.join(root, filename)
            extension = Path(filename).suffix.lower()

            if not extension:
                continue

            if is_bios_file(filename, file_path):
                logger.debug("Skipped BIOS file: %s", file_path)
                continue

            # Check compound ROM extensions BEFORE image check
            if is_compound_rom_extension(filename):
                extension = get_full_extension(filename)
                # Fall through to normal ROM processing
            elif extension in IMAGE_EXTENSIONS:
                # Existing image handling
                system = match_by_folder(Path(file_path), all_systems)
                if system:
                    collected_images.append((file_path, filename, system))
                continue

            # Handle archives specially - look inside for ROMs
            if extension in COMPRESSED_EXTENSIONS:
                try:
                    with transaction.atomic():
                        archive_results = process_archive(
                            file_path,
                            all_systems,
                            exclusive_map,
                            seen_paths,
                            progress=progress,
                        )
                except JobAborted:
                    # Cancelled mid-archive: the savepoint rolled the archive
                    # back; stop the scan instead of logging a broken archive.
                    raise
                except Exception as e:
                    logger.error("Failed to process %s: %s", file_path, e)
                    errors.append(f"Failed to process {file_path}: {e}")
                    keep_stored_archive_roms(file_path, seen_paths)
                    continue
                added += archive_results["added"]
                skipped += archive_results["skipped"]
                reclassified += archive_results["reclassified"]
                followup_game_ids.extend(archive_results.get("game_ids", []))
                errors.extend(archive_results["errors"])
                continue

            # Detect system (folder match + valid ext, or exclusive ext)
            system = detect_system(file_path, all_systems, exclusive_map)
            if not system:
                # Not a recognized ROM file, skip silently
                continue

            seen_paths.add(file_path)

            # Skip if already stored under the detected system
            if stored_rom_matches_system(system, file_path=file_path):
                logger.debug("Skipped existing ROM: %s", file_path)
                skipped += 1
                continue

            # Parse filename
            try:
                parsed = parse_rom_filename(filename, arcade=system.archive_as_rom)
            except Exception as e:
                logger.error("Parse error for %s: %s", filename, e)
                errors.append(f"Parse error for {filename}: {e}")
                continue

            # Get file size
            try:
                file_size = os.path.getsize(file_path)
            except OSError as e:
                logger.error("Cannot read file size for %s: %s", file_path, e)
                errors.append(f"Cannot read file size for {file_path}: {e}")
                continue

            # Compute hashes for the ROM file
            crc32 = ""
            sha1 = ""

            # For CHD files, extract internal SHA1 (more useful than outer CRC32)
            if is_chd_file(filename):
                sha1 = extract_chd_sha1(file_path) or ""
                # CRC32 of CHD container is not useful for lookup, skip it
            else:
                try:
                    crc32 = rom_file_crc32(system, file_path)
                except Exception:
                    pass

            # A savepoint lets PostgreSQL recover after one file fails.
            try:
                with transaction.atomic():
                    # Removing the previous classification and creating its
                    # replacement must either both succeed or both roll back.
                    stored = reconcile_stored_rom(system, file_path=file_path)
                    if stored == "current":
                        skipped += 1
                        continue
                    rom_set, followup_needed = get_or_create_rom_set(
                        parsed["name"],
                        system,
                        parsed["region"],
                        parsed["revision"],
                        source_path=os.path.dirname(file_path),  # Group by directory
                        crc32=crc32,
                        sha1=sha1,
                    )

                    # Extract Switch content type if applicable
                    switch_title_id, content_type = (
                        get_switch_content_info(filename)
                        if system.slug == "switch"
                        else ("", "")
                    )

                    # Create ROM record
                    rom = ROM.objects.create(
                        rom_set=rom_set,
                        file_path=file_path,
                        file_name=filename,
                        file_size=file_size,
                        crc32=crc32,
                        sha1=sha1,
                        tags=parsed["tags"],
                        rom_number=parsed["rom_number"],
                        disc=parsed["disc"],
                        content_type=content_type,
                        switch_title_id=switch_title_id,
                    )

                    # Recalculate default ROMSet now that a ROM exists
                    from .romset_scoring import recalculate_default_romset

                    recalculate_default_romset(rom_set.game)
            except Exception as e:
                logger.error("Failed to process %s: %s", file_path, e)
                errors.append(f"Failed to process {file_path}: {e}")
                continue

            added += 1
            reclassified += int(stored == "reclassified")
            if followup_needed:
                # Follow-up jobs are queued after all scan writes finish, so
                # a merge cannot race this transaction.
                followup_game_ids.append(rom_set.game_id)
            hash_info = f"sha1={sha1}" if sha1 else f"crc32={crc32 or '(none)'}"
            logger.debug(
                "Added ROM: %s (game: %s, system: %s, region: %s, %s)",
                filename,
                rom_set.game.name,
                system.name,
                rom_set.region or "(none)",
                hash_info,
            )

    # Process collected images - match to games using a per-system cache
    progress.roms_found = added
    progress.images_found = len(collected_images)
    progress.current_directory = "(matching images)"
    games_by_system: dict[int, list[tuple[Game, str]]] = {}
    if collected_images:
        image_system_ids = {img_system.pk for _, _, img_system in collected_images}
        for sys_id in image_system_ids:
            games_by_system[sys_id] = []
        for game in Game.objects.filter(system_id__in=image_system_ids):
            games_by_system[game.system_id].append(
                (game, normalize_name_for_matching(game.name))
            )

    # Images whose path names their type first, so a bare image named like
    # the ROM becomes the cover only when nothing else claims it.
    collected_images.sort(
        key=lambda image: not detect_image_type(os.path.relpath(image[0], base_path))
    )
    for img_path, img_filename, img_system in collected_images:
        progress.report()  # Matching can take long; let a cancel stop it
        relative_path = os.path.relpath(img_path, base_path)

        # Skip if already in database; a bare image stored before it could
        # be typed becomes its game's cover when the rule now says so.
        stored_image = (
            GameImage.objects.filter(file_path=img_path).select_related("game").first()
        )
        if stored_image is not None:
            if (
                not stored_image.image_type
                and scanned_image_type(relative_path, stored_image.game) == "cover"
            ):
                stored_image.image_type = "cover"
                stored_image.save(update_fields=["image_type"])
            images_skipped += 1
            continue

        # Get image name without extension for matching
        image_name = Path(img_filename).stem

        # Try to match to a game (fuzzy match)
        game = match_image_to_game(
            image_name, img_system, games_by_system.get(img_system.pk, [])
        )
        if not game:
            # No matching game found, skip silently
            images_skipped += 1
            continue

        # Get file size
        try:
            file_size = os.path.getsize(img_path)
        except OSError:
            file_size = 0

        try:
            with transaction.atomic():
                GameImage.objects.create(
                    game=game,
                    file_path=img_path,
                    file_name=img_filename,
                    file_size=file_size,
                    image_type=scanned_image_type(relative_path, game),
                )
        except Exception as e:
            logger.error("Failed to process %s: %s", img_path, e)
            errors.append(f"Failed to process {img_path}: {e}")
            continue
        images_added += 1

    # Final progress update (and last chance to cancel) before deleting
    # missing ROMs
    progress.roms_found = added
    progress.images_found = images_added
    progress.current_directory = "(cleaning up)"
    progress.report(force=True)

    # Delete stored ROMs this scan did not find as ROMs: files gone from disk,
    # files no longer recognized (e.g. now non-ROM types), and stale members
    # of archives that are now imported differently. Every ROM found or kept
    # by this scan is in seen_paths.
    deleted_roms = 0
    deleted_romsets = 0
    deleted_games = 0

    roms_under_path = ROM.objects.filter(
        file_path__startswith=os.path.join(base_path, ""),
    ).select_related("rom_set", "rom_set__game")

    # A path with no files at all is more likely an unmounted drive than a
    # library the user emptied; keep its ROMs rather than wipe them.
    if progress.files_processed == 0 and roms_under_path.exists():
        message = (
            f"No files found under {base_path}; kept its stored ROMs instead "
            "of deleting them. Is the drive mounted?"
        )
        logger.warning(message)
        errors.append(message)
        roms_under_path = ROM.objects.none()

    for rom in roms_under_path:
        if rom.file_path in seen_paths:
            continue
        container = rom.archive_path or rom.file_path
        if any(container.startswith(folder) for folder in unreadable_dirs):
            continue
        romsets, games = delete_rom_and_orphans(rom)
        deleted_roms += 1
        deleted_romsets += romsets
        deleted_games += games
        logger.debug("Deleted ROM: %s", rom.file_path)

    # Queue follow-up jobs only after all scan writes and orphan cleanup are
    # done, so a merge cannot race the scan's own inserts. Deduplicate:
    # multi-ROM archives can touch the same game repeatedly.
    identification_queued = 0
    metadata_queued = 0
    from .tasks import queue_game_followup

    for game_pk in dict.fromkeys(followup_game_ids):
        game = Game.objects.select_related("system").filter(pk=game_pk).first()
        if game is None:
            continue  # Merged away by a concurrent job; nothing to do
        identified, metadata = queue_game_followup(
            game, use_hasheous=use_hasheous, fetch_metadata=fetch_metadata
        )
        identification_queued += identified
        metadata_queued += metadata

    logger.info(
        "Scan complete: added=%d, skipped=%d, reclassified=%d, "
        "deleted_roms=%d (romsets=%d, games=%d), "
        "images_added=%d, images_skipped=%d, identification_queued=%d, "
        "metadata_queued=%d, errors=%d",
        added,
        skipped,
        reclassified,
        deleted_roms,
        deleted_romsets,
        deleted_games,
        images_added,
        images_skipped,
        identification_queued,
        metadata_queued,
        len(errors),
    )
    return asdict(
        ScanResult(
            added=added,
            skipped=skipped,
            reclassified=reclassified,
            deleted_roms=deleted_roms,
            images_added=images_added,
            images_skipped=images_skipped,
            identification_queued=identification_queued,
            metadata_queued=metadata_queued,
            errors=errors,
        )
    )
