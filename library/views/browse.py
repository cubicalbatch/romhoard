"""Dashboard and game browsing views."""

from itertools import groupby
from operator import attrgetter

from django.core.paginator import Paginator
from django.db.models import Case, Count, F, IntegerField, Q, Value, When
from django.shortcuts import get_object_or_404, render

from romcollections.models import Collection, CollectionEntry
from romcollections.search import search_collections

from ..models import ROM, Game, Genre, System
from .filters import rating_filter_q, text_search_q


def _systems_with_games():
    """Systems holding playable games, with game and ROM counts."""
    return (
        System.objects.annotate(
            game_count=Count(
                "games", filter=Q(games__rom_sets__isnull=False), distinct=True
            ),
            rom_count=Count("games__rom_sets__roms", distinct=True),
        )
        .filter(game_count__gt=0)
        .order_by("name")
    )


def _playable_games():
    """Games with ROMs, ready for the game list templates."""
    return (
        Game.objects.filter(rom_sets__isnull=False)
        .distinct()
        .select_related("system")
        .prefetch_related("images", "genres__parent")
        .annotate(rom_count=Count("rom_sets", distinct=True))
    )


def _sorted_games(request, games):
    """Order games by the sort the user picked; it is kept in the session.

    Returns:
        (ordered games, sort field, sort order)
    """
    sort_field = request.GET.get("sort")
    if sort_field in ("name", "rating"):
        request.session["games_sort"] = sort_field
    sort_order = request.GET.get("order")
    if sort_order in ("asc", "desc"):
        request.session["games_order"] = sort_order
    sort_field = request.session.get("games_sort", "name")
    sort_order = request.session.get("games_order", "asc")

    if sort_field == "rating":
        rating = F("rating")
        rating = (
            rating.desc(nulls_last=True)
            if sort_order == "desc"
            else rating.asc(nulls_last=True)
        )
        games = games.order_by(rating, "name", "pk")
    else:
        games = games.order_by("-name" if sort_order == "desc" else "name", "pk")
    return games, sort_field, sort_order


def _page_size(request, session_key: str, choices: list[int]) -> int:
    """The page size asked for or remembered, the first choice by default."""
    try:
        page_size = int(request.GET.get("page_size", request.session.get(session_key)))
    except (TypeError, ValueError):
        page_size = choices[0]
    return page_size if page_size in choices else choices[0]


def system_list(request):
    """List all systems with game counts, or search results if q param provided."""
    from ..metadata.screenscraper import get_credentials_valid, screenscraper_available

    if request.GET.get("q", "").strip():
        return global_search(request, full_page=True)

    systems = list(_systems_with_games())
    has_credentials = screenscraper_available()
    context = {
        "systems": systems,
        "total_systems": len(systems),
        "total_games": Game.objects.filter(rom_sets__isnull=False).distinct().count(),
        # ROM files, as the scan page counts them (a version can hold several)
        "total_roms": ROM.objects.count(),
        # Credential status for empty state messaging
        "has_screenscraper_credentials": has_credentials,
        "screenscraper_credentials_valid": (
            get_credentials_valid() if has_credentials else None
        ),
    }
    return render(request, "library/system_list.html", context)


def global_search(request, full_page: bool = False):
    """Global system/game search with multi-faceted filters.

    HTMX requests get the results partial; any other request (a reload, an
    opened link) gets the whole library page showing them.

    Query params:
        q: Text search (name or genre)
        system: Comma-separated system slugs (OR logic)
        genre: Comma-separated genre slugs (OR logic)
        rating_op: Rating operator (gte, lte, eq, between)
        rating_min: Minimum rating value
        rating_max: Maximum rating (only for 'between')
    """
    full_page = full_page or not request.headers.get("HX-Request")
    query = request.GET.get("q", "").strip()
    system_slugs = [s for s in request.GET.get("system", "").split(",") if s]
    genre_slugs = [g for g in request.GET.get("genre", "").split(",") if g]
    rating_op = request.GET.get("rating_op", "").strip()
    rating_min = request.GET.get("rating_min", "").strip()
    rating_max = request.GET.get("rating_max", "").strip()
    rating_q = rating_filter_q(request.GET)

    if not (query or system_slugs or genre_slugs or rating_q):
        # Nothing to search: the default system grid
        if full_page:
            return system_list(request)
        return render(
            request, "library/_system_grid.html", {"systems": _systems_with_games()}
        )

    games = _playable_games().filter(text_search_q(query), rating_q)
    if system_slugs:
        games = games.filter(system__slug__in=system_slugs)
    if genre_slugs:
        games = games.filter(genres__slug__in=genre_slugs)
    games = games.order_by("system__name", "name", "pk")

    # Systems match the text only, not the filters
    matched_systems = []
    if query:
        matched_systems = _systems_with_games().filter(
            Q(name__icontains=query) | Q(slug__icontains=query)
        )

    page_size = _page_size(request, "global_search_page_size", [25, 50, 100, 200])
    request.session["global_search_page_size"] = page_size
    page_obj = Paginator(games, page_size).get_page(request.GET.get("page", 1))

    # Group current page's games by system
    matched_games_by_system = [
        (system, list(system_games))
        for system, system_games in groupby(page_obj, key=attrgetter("system"))
    ]

    # Search collections only if text query is provided
    matched_collections = []
    collections_truncated = False
    if query:
        matched_collections = search_collections(query, limit=6)
        collections_truncated = len(matched_collections) >= 6

    # Build active filters context for displaying chips
    active_filters = []
    if system_slugs:
        systems_map = dict(
            System.objects.filter(slug__in=system_slugs).values_list("slug", "name")
        )
        active_filters += [
            {"type": "system", "slug": slug, "name": systems_map.get(slug, slug)}
            for slug in system_slugs
        ]
    if genre_slugs:
        genres_map = dict(
            Genre.objects.filter(slug__in=genre_slugs).values_list("slug", "name")
        )
        active_filters += [
            {"type": "genre", "slug": slug, "name": genres_map.get(slug, slug)}
            for slug in genre_slugs
        ]
    if rating_q:
        if rating_op == "between":
            name = f"Rating {rating_min}-{rating_max}"
        else:
            symbol = {"gte": ">=", "lte": "<=", "eq": "="}[rating_op]
            name = f"Rating {symbol} {rating_min}"
        active_filters.append({"type": "rating", "name": name})

    context = {
        "query": query,
        "matched_systems": matched_systems,
        "matched_games_by_system": matched_games_by_system,
        "page_obj": page_obj,
        "current_page_size": page_size,
        "matched_collections": matched_collections,
        "collections_truncated": collections_truncated,
        # Filter state for persistence
        "active_filters": active_filters,
        "filter_systems": system_slugs,
        "filter_genres": genre_slugs,
        "filter_rating_op": rating_op,
        "filter_rating_min": rating_min,
        "filter_rating_max": rating_max,
    }

    if full_page:
        context["is_search_results"] = True
        return render(request, "library/system_list.html", context)
    return render(request, "library/_global_search_results.html", context)


def game_list(request, slug):
    """List games for a specific system (only games with romsets)."""
    system = get_object_or_404(System, slug=slug)
    games, sort_field, sort_order = _sorted_games(
        request, _playable_games().filter(system=system)
    )

    page_size = _page_size(request, "games_page_size", [50, 100, 200])
    request.session["games_page_size"] = page_size
    paginator = Paginator(games, page_size)
    page_obj = paginator.get_page(request.GET.get("page", 1))

    # Collection integration
    # Filter entries to only those matching games we have with romsets for this system
    game_names = (
        Game.objects.filter(system=system, rom_sets__isnull=False)
        .distinct()
        .values_list("name", flat=True)
    )

    total_in_collections = (
        CollectionEntry.objects.filter(
            system_slug=system.slug, game_name__in=game_names
        )
        .values("game_name")
        .distinct()
        .count()
    )

    system_collections = (
        Collection.objects.filter(
            entries__system_slug=system.slug, entries__game_name__in=game_names
        )
        .annotate(
            system_count=Count(
                "entries",
                filter=Q(
                    entries__system_slug=system.slug, entries__game_name__in=game_names
                ),
                distinct=True,
            )
        )
        .order_by("-system_count")
    )

    context = {
        "system": system,
        "games": page_obj,
        "page_obj": page_obj,
        "total_games": paginator.count,
        "total_in_collections": total_in_collections,
        "system_collections": system_collections,
        "current_page_size": page_size,
        "current_sort": sort_field,
        "current_order": sort_order,
    }
    return render(request, "library/game_list.html", context)


def game_search(request, slug):
    """HTMX endpoint for live game search (only games with romsets)."""
    system = get_object_or_404(System, slug=slug)
    query = request.GET.get("q", "").strip()
    genre_slugs = [g.strip() for g in request.GET.get("genre", "").split(",")]
    genre_slugs = [g for g in genre_slugs if g]
    rating_q = rating_filter_q(request.GET)

    games = _playable_games().filter(system=system).filter(
        text_search_q(query), rating_q
    )
    if genre_slugs:
        games = games.filter(genres__slug__in=genre_slugs)
    games, sort_field, sort_order = _sorted_games(request, games)

    context = {
        "system": system,
        "current_sort": sort_field,
        "current_order": sort_order,
    }
    if query or genre_slugs or rating_q:
        # Search/filter mode: show all results without pagination
        context |= {"games": games, "search_mode": True}
    else:
        page_size = _page_size(request, "games_page_size", [50, 100, 200])
        page_obj = Paginator(games, page_size).get_page(request.GET.get("page", 1))
        context |= {
            "games": page_obj,
            "page_obj": page_obj,
            "search_mode": False,
            "current_page_size": page_size,
        }

    return render(request, "library/_game_list_content.html", context)


def game_detail(request, pk):
    """Show game details with all ROM variants and images."""
    from ..metadata.screenscraper import screenscraper_available

    game = get_object_or_404(
        Game.objects.select_related("system", "default_rom_set").prefetch_related(
            "genres__parent"
        ),
        pk=pk,
    )
    # Order romsets with default first
    rom_sets = (
        game.rom_sets.prefetch_related("roms")
        .annotate(
            is_default=Case(
                When(pk=game.default_rom_set_id, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            )
        )
        .order_by("is_default", "region")
    )
    images = list(game.images.all())

    # Collection context is now passed via URL (/collections/{slug}/{game_pk}/)
    # not session-based tracking
    from_collection = None

    # Get collections this game is in
    collection_entries = (
        CollectionEntry.objects.filter(
            game_name__iexact=game.name, system_slug=game.system.slug
        )
        .select_related("collection")
        .order_by("collection__name")
    )

    # Check if game is in Favorites collection
    favorites = Collection.objects.filter(is_favorites=True).first()
    is_favorite = False
    if favorites:
        is_favorite = CollectionEntry.objects.filter(
            collection=favorites,
            game_name__iexact=game.name,
            system_slug=game.system.slug,
        ).exists()

    # Organize images by type for the redesigned template
    def first(image_type: str):
        return next((img for img in images if img.image_type == image_type), None)

    cover_image = first("cover")
    wheel_image = first("wheel")
    screenshots = [img for img in images if img.image_type == "screenshot"]
    # The mix shows box, screen and logo together; it wins over the cover
    hero_image = first("mix") or cover_image or next(iter(screenshots), None)

    context = {
        "game": game,
        "rom_sets": rom_sets,
        "images": images,
        "hero_image": hero_image,
        "cover_image": cover_image,
        "wheel_image": wheel_image,
        "screenshots": screenshots,
        "collection_entries": collection_entries,
        "from_collection": from_collection,
        "is_favorite": is_favorite,
        "screenscraper_configured": screenscraper_available(),
    }
    return render(request, "library/game_detail.html", context)
