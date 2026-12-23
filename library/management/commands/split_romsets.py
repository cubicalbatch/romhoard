"""Management command to split ROMSets with ROMs from different sources."""

from collections import defaultdict
from pathlib import Path

from django.core.management.base import BaseCommand
from django.db import transaction

from library.extensions import is_archive_extension
from library.models import ROM, Game, ROMSet
from library.romset_scoring import recalculate_default_romset
from library.scanner import get_source_path


def get_rom_source(rom: ROM) -> str:
    """Return the source the scanner groups a ROM under.

    An archive that is itself the ROM (e.g. MAME) is its own source, so
    variants in one folder stay separate ROMSets.
    """
    if not rom.archive_path and is_archive_extension(Path(rom.file_path).suffix):
        return rom.file_path
    return get_source_path(rom.file_path, rom.archive_path, rom.path_in_archive)


def group_by_source(rom_set: ROMSet) -> list[tuple[str, list[ROM]]]:
    """Group a ROMSet's ROMs by source.

    Returns:
        (source, ROMs) pairs. The ROMSet keeps the first one: the source it is
        already labelled with if any ROM comes from there.
    """
    groups: dict[str, list[ROM]] = defaultdict(list)
    for rom in rom_set.roms.all():
        groups[get_rom_source(rom)].append(rom)
    return sorted(groups.items(), key=lambda group: group[0] != rom_set.source_path)


@transaction.atomic
def split_rom_set(pk: int) -> int:
    """Leave one source in a ROMSet and label it; move other ROMs to their own.

    ROMs join the game's ROMSet for their source if there is one already.

    Args:
        pk: Primary key of the ROMSet

    Returns:
        Number of ROMSets created.
    """
    rom_set = ROMSet.objects.select_for_update().filter(pk=pk).first()
    groups = group_by_source(rom_set) if rom_set else []
    if not rom_set or not groups:
        return 0  # Merged or deleted since the caller listed it

    variant = {
        "game_id": rom_set.game_id,
        "region": rom_set.region,
        "revision": rom_set.revision,
    }
    (kept_source, kept_roms), *others = groups
    created_count = 0
    for source, roms in others:
        target, created = ROMSet.objects.get_or_create(**variant, source_path=source)
        ROM.objects.filter(pk__in=[rom.pk for rom in roms]).update(rom_set=target)
        created_count += created

    if rom_set.source_path != kept_source:
        existing = ROMSet.objects.filter(**variant, source_path=kept_source).first()
        if existing:
            ROM.objects.filter(pk__in=[rom.pk for rom in kept_roms]).update(
                rom_set=existing
            )
            rom_set.delete()
        else:
            rom_set.source_path = kept_source
            rom_set.save(update_fields=["source_path"])

    recalculate_default_romset(Game.objects.get(pk=variant["game_id"]))
    return created_count


class Command(BaseCommand):
    help = "Split ROMSets that have ROMs from different sources into separate ROMSets"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would be changed without making changes",
        )
        parser.add_argument(
            "--system",
            type=str,
            help="Limit to specific system slug (e.g., gb, gba)",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        system_slug = options["system"]

        if dry_run:
            self.stdout.write(self.style.WARNING("DRY RUN - no changes will be made\n"))

        # Get all ROMSets, optionally filtered by system
        romsets = ROMSet.objects.select_related("game").prefetch_related("roms")
        if system_slug:
            romsets = romsets.filter(game__system__slug=system_slug)
            self.stdout.write(f"Filtering by system: {system_slug}\n")

        total_updated = 0
        total_split = 0
        total_new_romsets = 0

        for romset in romsets:
            groups = group_by_source(romset)
            if not groups:
                continue

            if len(groups) > 1:
                total_split += 1
                self.stdout.write(
                    f"\nROMSet {romset.pk}: {romset.game.name} "
                    f"({romset.region or 'no region'}) "
                    f"has ROMs from {len(groups)} sources:"
                )
                for source, roms in groups:
                    self.stdout.write(f"  - {len(roms)} ROMs: {source}")
            elif romset.source_path != groups[0][0]:
                total_updated += 1
            else:
                continue

            if not dry_run:
                total_new_romsets += split_rom_set(romset.pk)

        # Summary
        self.stdout.write("")
        if dry_run:
            self.stdout.write(
                self.style.SUCCESS(
                    f"Would update {total_updated} ROMSets with source_path"
                )
            )
            self.stdout.write(
                self.style.SUCCESS(
                    f"Would split {total_split} ROMSets with mixed sources"
                )
            )
        else:
            self.stdout.write(
                self.style.SUCCESS(f"Updated {total_updated} ROMSets with source_path")
            )
            self.stdout.write(
                self.style.SUCCESS(
                    f"Split {total_split} ROMSets, created {total_new_romsets} new ROMSets"
                )
            )
