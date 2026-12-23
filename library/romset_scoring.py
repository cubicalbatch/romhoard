"""ROMSet priority scoring for intelligent default selection.

Assigns scores to ROMSets based on configurable factors like region,
archive type (standalone vs multi-ROM), and availability.

Higher score = better ROMSet for default selection.
"""

from django.db.models import Count

from .models import ROM, ROMSet, Setting

# Default region priorities (higher = better)
DEFAULT_REGION_PRIORITIES = {
    "USA": 1000,
    "Europe": 800,
    "Japan": 600,
    "World": 400,
}
DEFAULT_REGION_SCORE = 200
# Step between adjacent ranked list regions: strictly larger than the maximum
# archive score swing (LOOSE_FILE_BONUS + MAX_ARCHIVE_PENALTY = 225) so region
# preference always outweighs archive packaging.
REGION_PRIORITY_STEP = 300

# Archive scoring (higher = better)
LOOSE_FILE_BONUS = 150              # Best: direct file access
SINGLE_ROM_ARCHIVE_BONUS = 100      # Good: small archive to extract
ARCHIVE_PENALTY_PER_ROM = 2         # Penalty multiplier for multi-ROM archives
MAX_ARCHIVE_PENALTY = 75            # Cap to avoid overwhelming region scores

# Legacy alias for backward compatibility
STANDALONE_ARCHIVE_BONUS = SINGLE_ROM_ARCHIVE_BONUS

# Switch content type penalty - disqualify update/DLC-only ROMSets
NO_BASE_GAME_PENALTY = -5000


def get_region_priorities() -> dict[str, int]:
    """Get region priorities - generates scores from ordered list or dict."""
    try:
        setting = Setting.objects.get(key="region_priorities")
        if isinstance(setting.value, list):
            regions = setting.value
            count = len(regions)
            return {
                region: DEFAULT_REGION_SCORE + (count - i) * REGION_PRIORITY_STEP
                for i, region in enumerate(regions)
            }
        return setting.value
    except Setting.DoesNotExist:
        return DEFAULT_REGION_PRIORITIES


def get_all_known_regions() -> list[str]:
    """Get all known regions: defaults + unique regions from database."""
    default_regions = list(DEFAULT_REGION_PRIORITIES.keys())
    db_regions = (
        ROMSet.objects.exclude(region="").values_list("region", flat=True).distinct()
    )
    all_regions = default_regions[:]
    for region in db_regions:
        for r in region.split(","):
            r = r.strip()
            if r and r not in all_regions:
                all_regions.append(r)
    return all_regions


def get_region_score(
    region: str, priorities: dict[str, int] | None = None
) -> int:
    """Get score for a region string.

    Handles multi-region strings like "USA, Europe" by taking the highest.
    """
    if priorities is None:
        priorities = get_region_priorities()

    # Handle multi-region strings
    if "," in region:
        regions = [r.strip() for r in region.split(",")]
        return max(priorities.get(r, DEFAULT_REGION_SCORE) for r in regions)

    return priorities.get(region, DEFAULT_REGION_SCORE)


def get_content_type_penalty(
    rom_set: ROMSet,
    system_slug: str | None = None,
    roms: list[ROM] | None = None,
) -> int:
    """Calculate content type penalty for Switch ROMSets.

    Only applies to Nintendo Switch system. ROMSets containing only
    update or DLC ROMs (no base game) receive a large penalty to
    prevent them from being selected as default.

    Args:
        rom_set: ROMSet to evaluate
        system_slug: Optional preloaded system slug to avoid extra queries
        roms: Optional preloaded list of ROM objects for this ROMSet

    Returns:
        0 for non-Switch or ROMSets with base game, negative penalty otherwise
    """
    slug = system_slug if system_slug is not None else rom_set.game.system.slug
    if slug != "switch":
        return 0

    if roms is None:
        content_types = set(
            rom_set.roms.values_list("content_type", flat=True).distinct()
        )
    else:
        content_types = {rom.content_type for rom in roms}

    # No content type info available (old data or not NSP files)
    if not content_types or content_types == {""}:
        return 0

    # If we have content type info but no base game, penalize
    if "base" not in content_types:
        return NO_BASE_GAME_PENALTY

    return 0


def get_archive_score(
    rom_set: ROMSet,
    roms: list[ROM] | None = None,
    archive_counts: dict[str, int] | None = None,
) -> int:
    """Calculate archive-based score for a ROMSet.

    Tiers:
    - Loose files: +150 (no extraction needed)
    - Single-ROM archives: +100 (small archive)
    - Multi-ROM archives: penalty based on size (capped at -75)

    For multi-ROM ROMSets, returns the worst (minimum) score.
    """
    rom_list = list(rom_set.roms.all()) if roms is None else roms
    if not rom_list:
        return 0

    scores = []
    for rom in rom_list:
        if not rom.archive_path:
            scores.append(LOOSE_FILE_BONUS)
        else:
            if archive_counts is not None and rom.archive_path in archive_counts:
                archive_rom_count = archive_counts[rom.archive_path]
            else:
                archive_rom_count = ROM.objects.filter(
                    archive_path=rom.archive_path
                ).count()
                if archive_counts is not None:
                    archive_counts[rom.archive_path] = archive_rom_count
            if archive_rom_count == 1:
                scores.append(SINGLE_ROM_ARCHIVE_BONUS)
            else:
                penalty = min(
                    archive_rom_count * ARCHIVE_PENALTY_PER_ROM,
                    MAX_ARCHIVE_PENALTY,
                )
                scores.append(-penalty)

    return min(scores)


def is_standalone_archive(rom_set: ROMSet) -> bool:
    """Check if ROMSet's ROMs are in standalone archives.

    Deprecated: Use get_archive_score() instead for more granular scoring.

    A standalone archive contains only this game's ROMs, making downloads
    faster and cleaner than extracting from multi-game collections.
    """
    return get_archive_score(rom_set) >= SINGLE_ROM_ARCHIVE_BONUS


def calculate_romset_score(
    rom_set: ROMSet,
    *,
    priorities: dict[str, int] | None = None,
    system_slug: str | None = None,
    roms: list[ROM] | None = None,
    archive_counts: dict[str, int] | None = None,
) -> int:
    """Calculate priority score for a ROMSet.

    Higher score = better choice for default selection.
    """
    rom_list = list(rom_set.roms.all()) if roms is None else roms
    score = get_region_score(rom_set.region, priorities=priorities)

    if rom_list:
        score += get_archive_score(
            rom_set, roms=rom_list, archive_counts=archive_counts
        )

    score += get_content_type_penalty(
        rom_set, system_slug=system_slug, roms=rom_list
    )

    return score


def get_best_romset(game) -> ROMSet | None:
    """Get the best ROMSet for a game based on scoring.

    Priority:
    1. Highest-scoring ROMSet with available ROMs
    """
    rom_sets = list(game.rom_sets.prefetch_related("roms"))
    if not rom_sets:
        return None

    non_empty: list[tuple[ROMSet, list[ROM]]] = []
    for rom_set in rom_sets:
        roms = list(rom_set.roms.all())
        if roms:
            non_empty.append((rom_set, roms))

    if not non_empty:
        return None

    priorities = get_region_priorities()
    system_slug = game.system.slug
    archive_counts: dict[str, int] = {}

    archive_paths = {
        rom.archive_path
        for _, roms in non_empty
        for rom in roms
        if rom.archive_path
    }
    if archive_paths:
        archive_counts = dict(
            ROM.objects.filter(archive_path__in=archive_paths)
            .values_list("archive_path")
            .annotate(count=Count("id"))
        )

    def rank(item: tuple[ROMSet, list[ROM]]) -> tuple[bool, int]:
        """Base games first, whatever a long region list scores; then score."""
        rom_set, roms = item
        has_base_game = (
            get_content_type_penalty(rom_set, system_slug=system_slug, roms=roms) == 0
        )
        score = calculate_romset_score(
            rom_set,
            priorities=priorities,
            system_slug=system_slug,
            roms=roms,
            archive_counts=archive_counts,
        )
        return has_base_game, score

    best_romset, _ = max(non_empty, key=rank)
    return best_romset


def recalculate_default_romset(game) -> bool:
    """Recalculate and update the default_rom_set for a game.

    Returns True if the default was changed.
    """
    best = get_best_romset(game)
    best_id = best.pk if best else None
    if best_id != game.default_rom_set_id:
        game.default_rom_set = best
        game.save(update_fields=["default_rom_set"])
        return True
    return False
