"""Shared collection search and bulk-lookup utilities.

This module provides collection search and entry-matching helpers shared by
the romcollections app and the library app (for global search).
"""

from collections import defaultdict

from django.db import connection
from django.db.models import (
    Case,
    Count,
    Exists,
    F,
    IntegerField,
    OuterRef,
    Q,
    Value,
    When,
)
from django.db.models.functions import Lower

from library.models import Game, ROMSet, System

from .models import Collection, CollectionEntry

# Search relevance weights (higher = more relevant)
WEIGHT_NAME = 1000  # Title match is most important
WEIGHT_TAGS = 750  # Tags are explicit categorization
WEIGHT_GENRE = 600  # Genre match (games with matching genre)
WEIGHT_DESCRIPTION = 500  # Description provides context
WEIGHT_SYSTEM = 400  # System/platform match
WEIGHT_CREATOR = 250  # Creator name match
WEIGHT_GAME = 100  # Per matching game in collection


def prefetch_matched_games_for_entries(
    entries: list[CollectionEntry],
    *,
    require_roms: bool = False,
    annotate_has_roms: bool = False,
    prefetch_images: bool = False,
    prefetch_genres: bool = False,
) -> dict[tuple[str, str], Game]:
    """Batch-fetch matched library Games for a list of collection entries.

    Groups lookups by ``system_slug`` and uses ``Lower("name")`` so large
    collections execute in a single query instead of N+1 lookups or thousands
    of OR predicates.

    Args:
        entries: CollectionEntry instances to resolve.
        require_roms: If True, only match games that have at least one ROMSet.
        annotate_has_roms: If True, annotate ``has_roms_annotated`` boolean on
            each returned Game.
        prefetch_images: If True, prefetch ``images`` on matched games.
        prefetch_genres: If True, prefetch ``genres__parent`` on matched games.

    Returns:
        Dict mapping ``(game_name.lower(), system_slug)`` to matched ``Game``.
    """
    if not entries:
        return {}

    names_by_system: dict[str, set[str]] = defaultdict(set)
    for entry in entries:
        names_by_system[entry.system_slug].add(entry.game_name.lower())

    filters = Q()
    for system_slug, lower_names in names_by_system.items():
        filters |= Q(system__slug=system_slug, _name_lower__in=lower_names)

    qs = (
        Game.objects.annotate(_name_lower=Lower("name"))
        .filter(filters)
        .select_related("system")
        .order_by("pk")
    )

    if require_roms:
        qs = qs.filter(Exists(ROMSet.objects.filter(game=OuterRef("pk"))))

    if annotate_has_roms:
        qs = qs.annotate(
            has_roms_annotated=Exists(ROMSet.objects.filter(game=OuterRef("pk")))
        )

    prefetches: list[str] = []
    if prefetch_images:
        prefetches.append("images")
    if prefetch_genres:
        prefetches.append("genres__parent")
    if prefetches:
        qs = qs.prefetch_related(*prefetches)

    result: dict[tuple[str, str], Game] = {}
    for game in qs:
        key = (game.name.lower(), game.system.slug)
        result.setdefault(key, game)

    return result


def _build_relevance_annotations(query, matching_system_slugs):
    """Build annotations for search relevance scoring.

    Returns a dict of annotations that compute a relevance score based on
    where the query matches (name, tags, description, etc.).
    """
    annotations = {
        "score_name": Case(
            When(name__icontains=query, then=Value(WEIGHT_NAME)),
            default=Value(0),
            output_field=IntegerField(),
        ),
        "score_tags": Case(
            When(tags__icontains=query, then=Value(WEIGHT_TAGS)),
            default=Value(0),
            output_field=IntegerField(),
        ),
        "score_description": Case(
            When(description__icontains=query, then=Value(WEIGHT_DESCRIPTION)),
            default=Value(0),
            output_field=IntegerField(),
        ),
        "score_creator": Case(
            When(creator__icontains=query, then=Value(WEIGHT_CREATOR)),
            default=Value(0),
            output_field=IntegerField(),
        ),
        # Count matching games - each match adds WEIGHT_GAME points
        "game_match_count": Count(
            "entries", filter=Q(entries__game_name__icontains=query)
        ),
    }

    # System match scoring (if query matches any system)
    if matching_system_slugs:
        annotations["score_system"] = Case(
            When(
                Exists(
                    CollectionEntry.objects.filter(
                        collection=OuterRef("pk"),
                        system_slug__in=matching_system_slugs,
                    )
                ),
                then=Value(WEIGHT_SYSTEM),
            ),
            default=Value(0),
            output_field=IntegerField(),
        )
    else:
        annotations["score_system"] = Value(0, output_field=IntegerField())

    # Genre match scoring - check if any game in the collection has a matching genre
    # Uses nested subquery: CollectionEntry -> Game (by name+system) -> Genre
    annotations["score_genre"] = Case(
        When(
            Exists(
                CollectionEntry.objects.filter(
                    collection=OuterRef("pk"),
                ).filter(
                    Exists(
                        Game.objects.filter(
                            name__iexact=OuterRef("game_name"),
                            system__slug=OuterRef("system_slug"),
                            genres__name__icontains=query,
                        )
                    )
                )
            ),
            then=Value(WEIGHT_GENRE),
        ),
        default=Value(0),
        output_field=IntegerField(),
    )

    return annotations


def build_collection_search_parts(query: str) -> tuple[Q, dict]:
    """Build the shared search Q filter and relevance annotation dict for ``query``.

    Matches collection name, description, tags, creator, entry game names,
    systems (by slug, name, or folder_names), and matched game genres.

    Args:
        query: Non-empty search string.

    Returns:
        Tuple of ``(search_filter, relevance_annotations)``.
    """
    search_filter = (
        Q(name__icontains=query)
        | Q(description__icontains=query)
        | Q(tags__icontains=query)
        | Q(creator__icontains=query)
    )

    entry_game_match = CollectionEntry.objects.filter(
        collection=OuterRef("pk"), game_name__icontains=query
    )
    search_filter |= Exists(entry_game_match)

    matching_system_slugs = list(
        System.objects.filter(
            Q(slug__iexact=query)
            | Q(name__icontains=query)
            | Q(folder_names__icontains=query)
        ).values_list("slug", flat=True)
    )

    if matching_system_slugs:
        entry_system_match = CollectionEntry.objects.filter(
            collection=OuterRef("pk"), system_slug__in=matching_system_slugs
        )
        search_filter |= Exists(entry_system_match)

    entry_genre_match = CollectionEntry.objects.filter(
        collection=OuterRef("pk"),
    ).filter(
        Exists(
            Game.objects.filter(
                name__iexact=OuterRef("game_name"),
                system__slug=OuterRef("system_slug"),
                genres__name__icontains=query,
            )
        )
    )
    search_filter |= Exists(entry_genre_match)

    relevance_annotations = _build_relevance_annotations(query, matching_system_slugs)
    return search_filter, relevance_annotations


def apply_collection_search(queryset, query: str, search_parts=None):
    """Filter, score, and relevance-order a Collection queryset for ``query``.

    Args:
        queryset: Base Collection queryset.
        query: Non-empty search string.
        search_parts: Optional precomputed result of
            ``build_collection_search_parts(query)`` to avoid repeating the
            System lookup when filtering multiple querysets.

    Returns:
        Filtered, annotated, and relevance-ordered Collection queryset.
    """
    search_filter, relevance_annotations = (
        search_parts
        if search_parts is not None
        else build_collection_search_parts(query)
    )
    return (
        queryset.filter(search_filter)
        .annotate(
            **relevance_annotations,
            relevance=(
                F("score_name")
                + F("score_tags")
                + F("score_genre")
                + F("score_description")
                + F("score_creator")
                + F("score_system")
                + (F("game_match_count") * WEIGHT_GAME)
            ),
        )
        .order_by("-relevance", "name")
    )


def _annotate_collection_counts(queryset):
    """Annotate collections with entry_count in an efficient query."""
    return queryset.annotate(entry_count_annotated=Count("entries"))


def _compute_matched_counts_bulk(collections):
    """Compute matched_count for multiple collections efficiently.

    Uses a JOIN-based query instead of building OR conditions, which is
    orders of magnitude faster for large numbers of entries.
    """
    if not collections:
        return

    collection_ids = [c.pk for c in collections]

    # Use a raw SQL query with JOIN instead of building thousands of OR conditions
    # This is ~150x faster than the ORM approach with Q() objects
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT ce.collection_id, COUNT(DISTINCT (g.name, s.slug))
            FROM romcollections_collectionentry ce
            JOIN library_game g ON LOWER(g.name) = LOWER(ce.game_name)
            JOIN library_system s ON g.system_id = s.id AND s.slug = ce.system_slug
            JOIN library_romset rs ON g.id = rs.game_id
            WHERE ce.collection_id = ANY(%s)
            GROUP BY ce.collection_id
            """,
            [collection_ids],
        )
        results = {row[0]: row[1] for row in cursor.fetchall()}

    # Attach to collection objects
    for c in collections:
        c.matched_count_annotated = results.get(c.pk, 0)


def search_collections(query, limit=6):
    """Search collections by query, return scored/annotated results.

    This function is used by the library's global search to include collection
    results. It uses the same scoring system as the collection search page.

    Args:
        query: Search query string (must be non-empty)
        limit: Maximum collections to return (default 6 for preview)

    Returns:
        List of Collection objects with:
        - entry_count_annotated: Total entries in collection
        - matched_count_annotated: Entries with matching games in library
        - relevance: Search relevance score
    """
    if not query:
        return []

    collections = _annotate_collection_counts(
        apply_collection_search(Collection.objects.all(), query)
    )[:limit]

    collections_list = list(collections)
    _compute_matched_counts_bulk(collections_list)

    return collections_list
