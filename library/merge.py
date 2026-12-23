"""
Game deduplication and merge utilities.

Provides functions for:
- Finding existing games by hash, screenscraper_id, or case-insensitive name
- Selecting the canonical game when duplicates are found
- Merging duplicate games into a canonical one
"""

from collections import defaultdict
import logging
from pathlib import Path

from django.db import transaction
from django.db.models import Count

from library.models import Game, GameImage, MetadataJob, ROM, ROMSet, System

logger = logging.getLogger(__name__)

# Hashes of empty/zeroed files must never match unrelated games as duplicates.
ZERO_CRC32 = "00000000"
ZERO_SHA1 = "0" * 40


# Name source priority (higher = more authoritative)
NAME_SOURCE_PRIORITY = {
    Game.SOURCE_MANUAL: 110,
    "NoIntros": 100,
    "Redump": 90,
    Game.SOURCE_HASHEOUS: 80,
    Game.SOURCE_SCREENSCRAPER: 70,
    Game.SOURCE_COLLECTION: 60,
    Game.SOURCE_FILENAME: 50,
}


def _unique_romset_revision(
    canonical: Game,
    region: str,
    source_path: str,
    existing_revision: str,
    content_label: str,
) -> str:
    """Return a revision guaranteed unique on canonical for (region, source_path).

    Preserves any existing revision and appends a numeric suffix (2, 3, ...) if
    needed so merging 3+ incompatible Switch ROMSets never violates
    ROMSet's unique constraint.
    """
    taken = set(
        canonical.rom_sets.filter(
            region=region, source_path=source_path
        ).values_list("revision", flat=True)
    )
    max_len = ROMSet._meta.get_field("revision").max_length or 100
    suffix = f"({content_label})"
    if existing_revision:
        max_prefix = max_len - len(suffix) - 1
        prefix = existing_revision[:max_prefix].rstrip()
        base = f"{prefix} {suffix}".strip()
    else:
        base = suffix[:max_len]

    if base not in taken:
        return base

    counter = 2
    while True:
        num_suffix = f" {counter}"
        candidate = f"{base[: max_len - len(num_suffix)].rstrip()}{num_suffix}"
        if candidate not in taken:
            return candidate
        counter += 1


def _unlink_image_if_unreferenced(file_path: str) -> None:
    """Remove a dropped downloaded image file if no GameImage uses it."""
    if GameImage.objects.filter(file_path=file_path).exists():
        return
    try:
        Path(file_path).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Failed to remove duplicate image %s: %s", file_path, exc)


def _drop_image(image: GameImage, paths_to_unlink: list[str]) -> None:
    """Delete a GameImage that lost a merge, keeping user files on disk.

    Only downloaded artwork is a re-fetchable cache whose file may go.
    Scanned images belong to the ROM library and uploaded ones to the
    user, so their files are never unlinked.
    """
    if image.source == "downloaded" and image.file_path:
        paths_to_unlink.append(image.file_path)
    image.delete()


def _merge_images(canonical: Game, duplicate: Game, summary: dict) -> None:
    """Move the duplicate's images to canonical, one image per type.

    Screenshots all move. For other types canonical keeps its image, except
    that a user-uploaded image replaces non-uploaded ones. When both games
    have an uploaded image of a type, both stay so no upload is lost.
    """
    paths_to_unlink: list[str] = []

    for dup_image in duplicate.images.all():
        rivals = (
            []
            if dup_image.image_type == "screenshot"
            else list(canonical.images.filter(image_type=dup_image.image_type))
        )
        if rivals and dup_image.source != "uploaded":
            _drop_image(dup_image, paths_to_unlink)
            summary["images_deleted"] += 1
            continue
        if not any(rival.source == "uploaded" for rival in rivals):
            for rival in rivals:
                _drop_image(rival, paths_to_unlink)
                summary["images_deleted"] += 1
        dup_image.game = canonical
        dup_image.save(update_fields=["game"])
        summary["images_moved"] += 1

    if paths_to_unlink:
        def _cleanup_dropped_images(paths: list[str] = paths_to_unlink) -> None:
            for path in paths:
                _unlink_image_if_unreferenced(path)

        transaction.on_commit(_cleanup_dropped_images)


def _delete_redundant_metadata_jobs(canonical: Game, duplicate: Game) -> None:
    """Delete the duplicate's pending metadata jobs that canonical won't need.

    Canonical needs one active job at most: none if it has metadata or an
    active job of its own, else the duplicate's running job or its oldest
    pending one. Redundant jobs are deleted, not cancelled: a cancelled job
    would be canonical's newest and hide a later failure of its own job from
    resume_stranded_metadata. Their queued tasks find no job and skip; batches
    left without active jobs complete once the merge commits.
    """
    pending = duplicate.metadata_jobs.filter(status=MetadataJob.STATUS_PENDING)
    canonical_covered = (
        canonical.metadata_updated_at is not None
        or canonical.metadata_jobs.filter(
            status__in=MetadataJob.ACTIVE_STATUSES
        ).exists()
        or duplicate.metadata_jobs.filter(status=MetadataJob.STATUS_RUNNING).exists()
    )
    if not canonical_covered:
        oldest = pending.order_by("created_at", "pk").first()
        if oldest:
            pending = pending.exclude(pk=oldest.pk)

    redundant = list(pending.values_list("pk", "batch_id"))
    if not redundant:
        return
    MetadataJob.objects.filter(pk__in=[pk for pk, _ in redundant]).delete()
    if any(batch_id for _, batch_id in redundant):
        from library.tasks import complete_finished_batches

        transaction.on_commit(complete_finished_batches)


def _migrate_collection_entries(canonical: Game, duplicate: Game) -> None:
    """Point collection entries from duplicate.name to canonical.name.

    Entries naming another existing game exactly (e.g. "Tetris" while
    "TETRIS" merges away) keep pointing at that game. Collections that
    already reference canonical.name (case-insensitively) drop their
    colliding duplicate entry before any rename so unique_together never
    raises IntegrityError.
    """
    from romcollections.models import CollectionEntry

    system_slug = canonical.system.slug
    other_names = Game.objects.filter(
        system_id=canonical.system_id, name__iexact=duplicate.name
    ).exclude(pk=duplicate.pk)
    dup_entries = list(
        CollectionEntry.objects.filter(
            game_name__iexact=duplicate.name,
            system_slug=system_slug,
        )
        .exclude(game_name=canonical.name)
        .exclude(game_name__in=other_names.values("name"))
        .order_by("position", "pk")
    )
    if not dup_entries:
        return

    dup_pks = {entry.pk for entry in dup_entries}
    seen_collections = set(
        CollectionEntry.objects.filter(
            game_name__iexact=canonical.name,
            system_slug=system_slug,
        )
        .exclude(pk__in=dup_pks)
        .values_list("collection_id", flat=True)
    )

    to_delete_pks: list[int] = []
    to_update: list[CollectionEntry] = []
    for entry in dup_entries:
        if entry.collection_id in seen_collections:
            to_delete_pks.append(entry.pk)
        else:
            seen_collections.add(entry.collection_id)
            to_update.append(entry)

    if to_delete_pks:
        CollectionEntry.objects.filter(pk__in=to_delete_pks).delete()
    for entry in to_update:
        entry.game_name = canonical.name
        entry.save(update_fields=["game_name"])


def _rom_hashes(rom: ROM) -> set[str]:
    """Return the ROM's usable hashes (CRC32, SHA1), never zeroed ones."""
    return {
        value
        for value, zero in ((rom.crc32, ZERO_CRC32), (rom.sha1, ZERO_SHA1))
        if value and value != zero
    }


def _same_dump_set(existing: ROMSet, incoming: ROMSet) -> bool:
    """Whether incoming's ROMs belong in existing, which has the same key.

    They do when existing is empty, or when each is a copy of one of
    existing's dumps (same CRC32 or SHA1) or another disc of its game (a
    disc number existing lacks).
    Anything else is a different dump, maybe of another game the user
    merged, or a Switch update next to its base: folding it in would make a
    download bundle both.

    Args:
        existing: Canonical's ROMSet
        incoming: The duplicate's ROMSet with the same region, revision and
            source path

    Returns:
        True when incoming's ROMs can join existing.
    """
    existing_roms = list(existing.roms.all())
    if not existing_roms:
        return True
    hashes = set().union(*(_rom_hashes(rom) for rom in existing_roms))
    discs = {rom.disc for rom in existing_roms if rom.disc is not None}
    return all(
        _rom_hashes(rom) & hashes or (discs and rom.disc not in (None, *discs))
        for rom in incoming.roms.all()
    )


def find_existing_game(
    name: str,
    system: System,
    crc32: str = "",
    sha1: str = "",
    screenscraper_id: int | None = None,
) -> Game | None:
    """
    Find an existing game by multiple criteria.

    Check order (returns first match):
    1. Hash match: Find ROM with same CRC32 or SHA1, return its game
    2. ScreenScraper ID match: Find game with same screenscraper_id + system
    3. Case-insensitive name match: Find game with same name (iexact) + system

    Args:
        name: Game name to search for
        system: System to search within
        crc32: Optional CRC32 hash to match
        sha1: Optional SHA1 hash to match
        screenscraper_id: Optional ScreenScraper game ID to match

    Returns:
        Existing Game or None if no match found
    """
    # 1. Hash match - most reliable
    if crc32 and crc32 != ZERO_CRC32:
        rom = (
            ROM.objects.select_related("rom_set__game__system")
            .filter(crc32=crc32, rom_set__game__system=system)
            .first()
        )
        if rom:
            logger.debug(f"Found game by CRC32 {crc32}: {rom.game}")
            return rom.game

    if sha1 and sha1 != ZERO_SHA1:
        rom = (
            ROM.objects.select_related("rom_set__game__system")
            .filter(sha1=sha1, rom_set__game__system=system)
            .first()
        )
        if rom:
            logger.debug(f"Found game by SHA1 {sha1}: {rom.game}")
            return rom.game

    # 2. ScreenScraper ID match
    if screenscraper_id:
        game = Game.objects.filter(
            screenscraper_id=screenscraper_id, system=system
        ).first()
        if game:
            logger.debug(f"Found game by ScreenScraper ID {screenscraper_id}: {game}")
            return game

    # 3. Case-insensitive name match
    game = Game.objects.filter(name__iexact=name, system=system).first()
    if game:
        logger.debug(f"Found game by case-insensitive name '{name}': {game}")
        return game

    return None


def select_canonical_game(games: list[Game]) -> Game:
    """
    Select the best game to keep when merging duplicates.

    Priority (in order):
    1. Has screenscraper_id set
    2. Has metadata_updated_at set
    3. Has more images
    4. Higher-authority name_source
    5. Lower pk (older record)

    Args:
        games: List of duplicate Game objects

    Returns:
        The game to keep as canonical
    """
    if len(games) == 1:
        return games[0]

    def score_game(game: Game) -> tuple:
        """Higher score = better candidate for canonical."""
        has_ss_id = 1 if game.screenscraper_id else 0
        has_metadata = 1 if game.metadata_updated_at else 0
        image_count = game.images.count()
        name_priority = NAME_SOURCE_PRIORITY.get(game.name_source, 0)
        # Negate pk so lower pk = higher score
        pk_score = -game.pk

        return (has_ss_id, has_metadata, image_count, name_priority, pk_score)

    return max(games, key=score_game)


@transaction.atomic
def merge_games(canonical: Game, duplicate: Game) -> dict:
    """
    Merge a duplicate game into the canonical game.

    Moves all related objects from duplicate to canonical:
    - ROMSets (and their ROMs)
    - GameImages
    - MetadataJobs

    Args:
        canonical: The game to keep
        duplicate: The game to merge and delete

    Returns:
        Summary dict with counts of merged objects
    """
    if canonical.pk == duplicate.pk:
        raise ValueError("Cannot merge a game with itself")

    # Lock both rows in stable ascending-PK order so concurrent merges
    # serialize instead of deadlocking, and work on fresh instances (the
    # passed ones may be stale). If either row vanished, fail clearly.
    locked = {
        game.pk: game
        for game in Game.objects.select_for_update()
        .filter(pk__in=(canonical.pk, duplicate.pk))
        .order_by("pk")
    }
    if canonical.pk not in locked or duplicate.pk not in locked:
        missing = canonical.pk if canonical.pk not in locked else duplicate.pk
        raise Game.DoesNotExist(f"Game pk={missing} no longer exists; cannot merge")
    canonical = locked[canonical.pk]
    duplicate = locked[duplicate.pk]

    if canonical.system_id != duplicate.system_id:
        raise ValueError("Cannot merge games from different systems")

    summary = {
        "romsets_moved": 0,
        "roms_moved": 0,
        "images_moved": 0,
        "images_deleted": 0,
        "metadata_jobs_moved": 0,
    }

    logger.info(
        f"Merging game '{duplicate}' (pk={duplicate.pk}) into '{canonical}' (pk={canonical.pk})"
    )

    # 1. Move ROMSets (handle region/revision/source_path conflicts)
    for dup_romset in duplicate.rom_sets.all():
        # Match on full unique key (region, revision, source_path) so distinct
        # loose/archived/directory ROMSets stay separate.
        existing_romset = canonical.rom_sets.filter(
            region=dup_romset.region,
            revision=dup_romset.revision,
            source_path=dup_romset.source_path,
        ).first()

        if existing_romset and _same_dump_set(existing_romset, dup_romset):
            # Move ROMs to existing ROMSet
            roms_count = dup_romset.roms.count()
            dup_romset.roms.update(rom_set=existing_romset)
            summary["roms_moved"] += roms_count
            logger.debug(
                f"Moved {roms_count} ROMs from duplicate ROMSet to existing "
                f"'{existing_romset.region}' '{existing_romset.revision}'"
            )
            # Delete empty ROMSet
            dup_romset.delete()
        elif existing_romset:
            # ROMSets share (region, revision, source_path) but hold different
            # dumps (another game's file, a Switch update next to its base).
            # Preserve the revision and make it unique on canonical.
            content_types = set(dup_romset.roms.values_list("content_type", flat=True))
            content_types.discard("")
            content_label = "-".join(sorted(content_types)) if content_types else "merged"
            dup_romset.game = canonical
            dup_romset.revision = _unique_romset_revision(
                canonical,
                dup_romset.region,
                dup_romset.source_path,
                dup_romset.revision,
                content_label,
            )
            dup_romset.save()
            summary["romsets_moved"] += 1
            summary["roms_moved"] += dup_romset.roms.count()
            logger.debug(
                f"Moved ROMSet '{dup_romset.region}' to canonical with unique revision '{dup_romset.revision}'"
            )
        else:
            # Move entire ROMSet to canonical
            dup_romset.game = canonical
            dup_romset.save()
            summary["romsets_moved"] += 1
            summary["roms_moved"] += dup_romset.roms.count()
            logger.debug(
                f"Moved ROMSet '{dup_romset.region}' '{dup_romset.revision}' to canonical"
            )

    # 2. Move GameImages (preserve extra screenshots and uploads)
    _merge_images(canonical, duplicate, summary)

    # 3. Move MetadataJobs (delete redundant pending jobs first)
    _delete_redundant_metadata_jobs(canonical, duplicate)
    jobs_count = duplicate.metadata_jobs.count()
    duplicate.metadata_jobs.update(game=canonical)
    summary["metadata_jobs_moved"] = jobs_count

    # 4. Update canonical with duplicate's metadata if canonical is missing it
    if duplicate.screenscraper_id and not canonical.screenscraper_id:
        canonical.screenscraper_id = duplicate.screenscraper_id
        logger.debug(
            f"Copied screenscraper_id {duplicate.screenscraper_id} to canonical"
        )

    # Copy individual metadata fields if canonical is missing them
    metadata_fields = [
        "description",
        "release_date",
        "developer",
        "publisher",
        "players",
        "rating",
        "rating_source",
        "metadata_updated_at",
    ]
    copied_fields = []
    for field in metadata_fields:
        dup_value = getattr(duplicate, field)
        can_value = getattr(canonical, field)
        # Copy if duplicate has value and canonical doesn't
        if dup_value and not can_value:
            setattr(canonical, field, dup_value)
            copied_fields.append(field)

    if "metadata_updated_at" in copied_fields:
        canonical.metadata_match_failed = False

    # Handle genres M2M separately
    if not canonical.genres.exists() and duplicate.genres.exists():
        canonical.genres.set(duplicate.genres.all())
        copied_fields.append("genres")

    if copied_fields:
        logger.debug(
            f"Copied metadata fields from duplicate to canonical: {copied_fields}"
        )

    # 5. Migrate declarative collection entries referencing duplicate.name
    _migrate_collection_entries(canonical, duplicate)

    # Recalculate default ROMSet now that all ROMSets have been moved
    from .romset_scoring import get_best_romset
    canonical.default_rom_set = get_best_romset(canonical)
    canonical.save()

    # 6. Delete the duplicate game
    duplicate_name = str(duplicate)
    duplicate.delete()
    logger.info(f"Deleted duplicate game '{duplicate_name}'")

    return summary


def find_duplicate_groups_by_screenscraper_id(
    system_slug: str | None = None,
) -> list[list[Game]]:
    """
    Find groups of games with the same screenscraper_id within the same system.

    Args:
        system_slug: Optional system to filter by

    Returns:
        List of lists, each containing games that share the same screenscraper_id
    """
    queryset = Game.objects.exclude(screenscraper_id__isnull=True)

    if system_slug:
        queryset = queryset.filter(system__slug=system_slug)

    # Find screenscraper_ids that appear more than once per system
    duplicates = (
        queryset.values("screenscraper_id", "system")
        .annotate(count=Count("id"))
        .filter(count__gt=1)
    )

    groups = []
    for dup in duplicates:
        games = list(
            Game.objects.filter(
                screenscraper_id=dup["screenscraper_id"], system_id=dup["system"]
            ).order_by("pk")
        )
        groups.append(games)

    return groups


def find_duplicate_groups_by_name_case(
    system_slug: str | None = None,
) -> list[list[Game]]:
    """
    Find groups of games that differ only in case (e.g., 'galaga' vs 'Galaga').

    Args:
        system_slug: Optional system to filter by

    Returns:
        List of lists, each containing games with case-insensitive matching names
    """
    from django.db.models.functions import Lower

    queryset = Game.objects.all()

    if system_slug:
        queryset = queryset.filter(system__slug=system_slug)

    # Find names that appear more than once per system (case-insensitive)
    duplicates = (
        queryset.annotate(name_lower=Lower("name"))
        .values("name_lower", "system")
        .annotate(count=Count("id"))
        .filter(count__gt=1)
    )

    groups = []
    for dup in duplicates:
        games = list(
            Game.objects.filter(
                name__iexact=dup["name_lower"], system_id=dup["system"]
            ).order_by("pk")
        )
        groups.append(games)

    return groups


def find_duplicate_groups_by_hash(system_slug: str | None = None) -> list[list[Game]]:
    """
    Find groups of games whose ROMs share the same hash (CRC32 or SHA1).

    This finds different Game records within the same system that have ROMs
    with identical hashes, merging overlapping hash chains into disjoint
    connected components via union-find.

    Args:
        system_slug: Optional system to filter by

    Returns:
        List of disjoint lists, each containing games whose ROMs share a hash
    """
    parent: dict[int, int] = {}

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    for hash_field, excluded_values in (
        ("crc32", ("", ZERO_CRC32)),
        ("sha1", ("", ZERO_SHA1)),
    ):
        queryset = ROM.objects.exclude(**{f"{hash_field}__in": excluded_values})
        if system_slug:
            queryset = queryset.filter(rom_set__game__system__slug=system_slug)

        duplicates = (
            queryset.values(hash_field, "rom_set__game__system")
            .annotate(game_count=Count("rom_set__game", distinct=True))
            .filter(game_count__gt=1)
        )

        for dup in duplicates:
            game_ids = list(
                ROM.objects.filter(
                    **{
                        hash_field: dup[hash_field],
                        "rom_set__game__system_id": dup["rom_set__game__system"],
                    }
                )
                .values_list("rom_set__game_id", flat=True)
                .distinct()
            )
            if len(game_ids) < 2:
                continue
            for gid in game_ids:
                parent.setdefault(gid, gid)
            first = game_ids[0]
            for gid in game_ids[1:]:
                _union(first, gid)

    if not parent:
        return []

    components: dict[int, list[int]] = defaultdict(list)
    for gid in parent:
        components[_find(gid)].append(gid)

    games_by_id = {
        game.pk: game for game in Game.objects.filter(pk__in=parent.keys())
    }

    groups: list[list[Game]] = []
    for member_ids in components.values():
        group = sorted(
            (games_by_id[gid] for gid in member_ids if gid in games_by_id),
            key=lambda g: g.pk,
        )
        if len(group) > 1:
            groups.append(group)

    groups.sort(key=lambda g: g[0].pk)
    return groups


def merge_duplicate_group(games: list[Game]) -> dict | None:
    """
    Merge a group of duplicate games into the canonical one.

    Args:
        games: List of duplicate Game objects

    Returns:
        Summary dict with merge results, or None if no merge needed
    """
    if len(games) < 2:
        return None

    canonical = select_canonical_game(games)
    duplicates = [g for g in games if g.pk != canonical.pk]

    total_summary = {
        "canonical": canonical,
        "merged_count": 0,
        "romsets_moved": 0,
        "roms_moved": 0,
        "images_moved": 0,
        "images_deleted": 0,
        "metadata_jobs_moved": 0,
    }

    for duplicate in duplicates:
        summary = merge_games(canonical, duplicate)
        total_summary["merged_count"] += 1
        total_summary["romsets_moved"] += summary["romsets_moved"]
        total_summary["roms_moved"] += summary["roms_moved"]
        total_summary["images_moved"] += summary["images_moved"]
        total_summary["images_deleted"] += summary["images_deleted"]
        total_summary["metadata_jobs_moved"] += summary["metadata_jobs_moved"]

    canonical.refresh_from_db()
    return total_summary
