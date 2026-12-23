"""Genre creation utilities for maintaining parent-child relationships."""

import re

from library.models import Genre

GENRE_NAME_MAX_LENGTH = 100


def _match_key(name: str) -> str:
    """Spelling-insensitive genre key: "Shoot'em Up" == "Shoot-em up"."""
    return re.sub(r"[\W_]+", "", name.casefold())


def get_or_create_genre_with_parent(genre_name: str) -> Genre:
    """Get or create a genre, linking every level of its " / " hierarchy.

    For "Action / Platform / Run & Jump" the genre's parent is
    "Action / Platform", whose parent is "Action". A name that differs from
    an existing genre only by case or punctuation is that genre. Slugs are
    made unique by Genre.save().

    Args:
        genre_name: The full genre name (e.g., "Action / Labyrinth")

    Returns:
        The Genre instance (created or existing)
    """
    genre_name = genre_name.strip(" /")[:GENRE_NAME_MAX_LENGTH]
    genre = Genre.objects.filter(name=genre_name).first()
    if genre is None:
        key = _match_key(genre_name)
        genre = next(
            (g for g in Genre.objects.all() if key and _match_key(g.name) == key),
            None,
        )
    if genre is None:
        genre, _ = Genre.objects.get_or_create(name=genre_name)

    if " / " in genre_name and genre.parent is None:
        parent_name = genre_name.rsplit(" / ", 1)[0].strip()
        parent = get_or_create_genre_with_parent(parent_name) if parent_name else None
        if parent and parent.pk != genre.pk:
            genre.parent = parent
            genre.save(update_fields=["parent"])

    return genre
