"""Consolidate existing genres to canonical names."""

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils.text import slugify

from library.metadata.normalize import GENRE_NORMALIZATION_MAP
from library.models import Genre


def find_canonical_genre(name: str) -> Genre | None:
    """Find the genre holding a canonical name, or another spelling of it.

    A shared slug means the names differ only in case or punctuation
    ("Board game" and "Board Game"), so that row is the canonical genre too.
    """
    return (
        Genre.objects.filter(name=name).first()
        or Genre.objects.filter(slug=slugify(name)).first()
    )


@transaction.atomic
def consolidate_genre(old: Genre, new_name: str) -> None:
    """Make `new_name` the genre of everything filed under `old`.

    Renames `old` in place when it is the canonical genre under another
    spelling. Otherwise its games and subgenres move to the canonical genre
    (created if missing) and `old` is deleted.

    Args:
        old: Genre carrying a non-canonical name
        new_name: Canonical name
    """
    canonical = find_canonical_genre(new_name)
    if canonical is None:
        canonical = Genre.objects.create(name=new_name, slug=slugify(new_name))
    elif canonical.name != new_name:
        canonical.name = new_name
        canonical.save(update_fields=["name"])

    if canonical.pk == old.pk:
        return
    canonical.games.add(*old.games.all())
    old.children.exclude(pk=canonical.pk).update(parent=canonical)
    old.delete()


class Command(BaseCommand):
    help = "Normalize existing genres to canonical names"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would be normalized without making changes",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        prefix = "[DRY RUN] " if dry_run else ""

        if dry_run:
            self.stdout.write(self.style.WARNING("DRY RUN - no changes will be made\n"))

        normalized_count = 0
        deleted_count = 0

        for old_name, new_name in GENRE_NORMALIZATION_MAP.items():
            old_genre = Genre.objects.filter(name=old_name).first()
            if old_genre is None:
                continue

            game_count = old_genre.games.count()
            if not game_count and not old_genre.children.exists():
                if not dry_run:
                    old_genre.delete()
                self.stdout.write(f"{prefix}Deleted empty genre: {old_name}")
                deleted_count += 1
                continue

            self.stdout.write(f"{prefix}{old_name} -> {new_name} ({game_count} games)")
            normalized_count += 1
            if find_canonical_genre(new_name) != old_genre:
                deleted_count += 1
            if not dry_run:
                consolidate_genre(old_genre, new_name)

        self.stdout.write("")
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix}Normalized {normalized_count} genres, "
                f"deleted {deleted_count} old genres"
            )
        )
        self.stdout.write(
            self.style.SUCCESS(f"{prefix}Final genre count: {Genre.objects.count()}")
        )
