import json
import os
import tempfile
import uuid
import zipfile
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models import (
    Case,
    Count,
    IntegerField,
    Max,
    Q,
    Value,
    When,
)
from django.db.models.functions import Lower
from django.http import (
    FileResponse,
    HttpResponse,
    JsonResponse,
    RawPostDataException,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_POST

from devices.models import Device
from library.extensions import IMAGE_EXTENSIONS
from library.models import DownloadJob, Game, SendJob, System
from library.queues import enqueue_job
from library.send import SendRequestError, get_send_files, prepare_send_device
from library.slugs import fit_slug, reserved_words, unique_slug
from library.tasks import create_download_bundle, run_send_upload
from library.views.filters import rating_filter_q

from .models import Collection, CollectionEntry, CoverJob, ExportJob
from .search import (
    _annotate_collection_counts,
    _compute_matched_counts_bulk,
    apply_collection_search,
    build_collection_search_parts,
    prefetch_matched_games_for_entries,
)
from .serializers import (
    ImportError as SerializerImportError,
    export_collection as serialize_export,
    import_collection as serialize_import,
    import_collection_with_images,
    validate_collection_zip,
)
from .tasks import (
    create_collection_export,
    generate_collection_cover,
    get_cover_upload_dir,
    maybe_generate_cover,
    process_cover_upload,
)

# Character limits for text fields
MAX_NAME_LENGTH = 255
MAX_DESCRIPTION_LENGTH = 1000
MAX_NOTES_LENGTH = 1000
MAX_GAME_NAME_LENGTH = 255
MAX_SYSTEM_SLUG_LENGTH = 50
MAX_PG_BIGINT = 9223372036854775807

FORM_CONTENT_TYPES = ("multipart/form-data", "application/x-www-form-urlencoded")

COLLECTION_PAGE_SIZE = 12


def _parse_json_object(request) -> dict:
    """Decode request body as a JSON object (dict).

    Args:
        request: Django HttpRequest.

    Returns:
        Decoded dictionary.

    Raises:
        ValueError: If body is malformed JSON or not a JSON object.
    """
    try:
        data = json.loads(request.body)
    except (ValueError, RawPostDataException) as exc:
        # A multipart form's body is gone once the CSRF check has read the form.
        raise ValueError("Invalid JSON") from exc
    if not isinstance(data, dict):
        raise ValueError("Expected JSON object")
    return data


def _parse_options(request) -> Mapping:
    """Return the optional parameters of a POST sent as a form or as JSON.

    Raises:
        ValueError: If a JSON body is malformed or not an object.
    """
    if request.content_type in FORM_CONTENT_TYPES:
        return request.POST
    return _parse_json_object(request) if request.body else {}


def _parse_int_id(value, field_name: str) -> int:
    """Validate and parse a positive 64-bit integer ID."""
    if isinstance(value, bool):
        raise ValueError(f"Invalid {field_name}")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and value.strip().isdecimal():
        parsed = int(value.strip())
    else:
        raise ValueError(f"Invalid {field_name}")
    if not 1 <= parsed <= MAX_PG_BIGINT:
        raise ValueError(f"Invalid {field_name}")
    return parsed


def _parse_download_device(data: Mapping) -> int | None:
    """Return the ID of the device to format a download for, if one is given.

    Raises:
        ValueError: If the ID is malformed or the device no longer exists.
    """
    if data.get("device_id") in (None, ""):
        return None
    device_id = _parse_int_id(data["device_id"], "device ID")
    if not Device.objects.filter(pk=device_id).exists():
        raise ValueError("Device not found")
    return device_id


def _parse_int_id_list(value, field_name: str) -> list[int]:
    """Validate and parse a JSON list of positive integer IDs."""
    if not isinstance(value, list):
        raise ValueError(f"'{field_name}' must be a list of integers")
    return [_parse_int_id(item, field_name) for item in value]


def _build_entries_with_match(entries) -> list[dict]:
    """Resolve matched games, systems, and ROM availability in bulk."""
    entries_list = list(entries)
    system_map = {s.slug: s for s in System.objects.all()}
    matched_games = prefetch_matched_games_for_entries(
        entries_list,
        annotate_has_roms=True,
        prefetch_images=True,
        prefetch_genres=True,
    )

    entries_with_match = []
    for entry in entries_list:
        matched_game = matched_games.get((entry.game_name.lower(), entry.system_slug))
        system = system_map.get(entry.system_slug)
        has_roms = bool(matched_game.has_roms_annotated) if matched_game else False
        entries_with_match.append(
            {
                "entry": entry,
                "matched_game": matched_game,
                "is_matched": matched_game is not None,
                "has_roms": has_roms,
                "system": system,
            }
        )
    return entries_with_match


def _sort_collection_entries(
    entries_with_match: list[dict], sort: str, order: str
) -> None:
    """Sort resolved collection entry dicts in place.

    Treats ``rating is None`` (not falsy ``0``) as unrated and keeps unrated
    entries last in both ascending and descending rating sorts.
    """
    descending = order == "desc"
    if sort == "name":
        entries_with_match.sort(
            key=lambda x: x["entry"].game_name.lower(), reverse=descending
        )
    elif sort == "system":
        entries_with_match.sort(
            key=lambda x: x["entry"].system_slug.lower(), reverse=descending
        )
    elif sort == "rating":

        def _rating_key(item: dict) -> tuple[int, int]:
            rating = (
                item["matched_game"].rating
                if item["matched_game"] is not None
                else None
            )
            if rating is None:
                return (1, 0)
            return (0, -rating if descending else rating)

        entries_with_match.sort(key=_rating_key)
    elif sort == "status":
        entries_with_match.sort(key=lambda x: x["has_roms"], reverse=descending)
    else:  # position (default)
        entries_with_match.sort(
            key=lambda x: x["entry"].position, reverse=descending
        )


def _paginate_collections(queryset, page_number, page_size=COLLECTION_PAGE_SIZE):
    """Paginate collections and attach entry and matched counts efficiently.

    Key optimization: Paginate FIRST, then process only the displayed page.
    """
    # Ensure consistent ordering for pagination, but preserve existing ordering if set
    # (e.g., relevance-based ordering from search)
    # Use model's Meta ordering: Favorites first, then alphabetically by name
    if not queryset.query.order_by:
        queryset = queryset.order_by("-is_favorites", "name")

    # Annotate with entry_count before pagination
    queryset = _annotate_collection_counts(queryset)

    # Paginate first - only process what we need
    paginator = Paginator(queryset, page_size)
    page = paginator.get_page(page_number)

    # Bulk compute matched counts only for items on this page
    page_collections = list(page.object_list)
    _compute_matched_counts_bulk(page_collections)

    return page


def _paginate_collections_by_matched_count(
    queryset, page_number, page_size=COLLECTION_PAGE_SIZE
):
    """Paginate collections ordered by matched count (descending).

    Unlike _paginate_collections(), this computes matched counts for ALL
    collections first to enable sorting by matched count before pagination.
    Used for community collections where "most useful" (most matched games) should appear first.
    """
    # Annotate with entry_count
    queryset = _annotate_collection_counts(queryset)

    # Fetch all collections
    collections = list(queryset)

    # Compute matched counts for all
    _compute_matched_counts_bulk(collections)

    # Sort by matched_count descending, then name ascending as tiebreaker
    collections.sort(key=lambda c: (-c.matched_count_annotated, c.name.lower()))

    # Manual pagination
    paginator = Paginator(collections, page_size)
    page = paginator.get_page(page_number)

    return page


def collection_list(request):
    """List all collections split into personal and community."""
    personal = Collection.objects.filter(is_community=False)
    community = Collection.objects.filter(is_community=True)

    personal_page = request.GET.get("personal_page", 1)
    community_page = request.GET.get("community_page", 1)

    personal_page_obj = _paginate_collections(personal, personal_page)
    community_page_obj = _paginate_collections_by_matched_count(
        community, community_page
    )

    context = {
        "personal_collections": personal_page_obj,
        "community_collections": community_page_obj,
        "personal_page_obj": personal_page_obj,
        "community_page_obj": community_page_obj,
        "total_personal": personal.count(),
        "total_community": community.count(),
    }
    return render(request, "collections/collection_list.html", context)


def creator_page(request, creator: str):
    """Page showing all collections by a creator.

    Args:
        request: The HTTP request
        creator: The creator slug from the URL

    Returns:
        Rendered creator page template

    Raises:
        Http404: If no collections found for this creator
    """
    from django.http import Http404

    # Get all collections by this creator (no is_public filter for local instance)
    queryset = Collection.objects.filter(creator=creator)

    # If no collections found, return 404
    if not queryset.exists():
        raise Http404(f"No collections found for creator '{creator}'")

    # Pagination
    page_number = request.GET.get("page", 1)
    page_obj = _paginate_collections(queryset, page_number)

    # Stats
    total_collections = queryset.count()

    context = {
        "creator": creator,
        "collections": page_obj,
        "page_obj": page_obj,
        "total_collections": total_collections,
    }

    return render(request, "collections/creator.html", context)


def collection_search(request):
    """HTMX endpoint for searching/filtering collections.

    Searches across:
    - Collection name, description, tags, creator
    - Game names within collection entries
    - System/platform (by slug, name, or common aliases)
    """
    query = request.GET.get("q", "").strip()
    filter_type = request.GET.get("type", "all")  # all, personal, community

    personal = Collection.objects.filter(is_community=False)
    community = Collection.objects.filter(is_community=True)

    if query:
        search_parts = build_collection_search_parts(query)
        personal = apply_collection_search(personal, query, search_parts=search_parts)
        community = apply_collection_search(community, query, search_parts=search_parts)

    personal_page = request.GET.get("personal_page", 1)
    community_page = request.GET.get("community_page", 1)

    # Apply type filter for what sections to show
    show_personal = filter_type in ("all", "personal")
    show_community = filter_type in ("all", "community")

    personal_page_obj = (
        _paginate_collections(personal, personal_page) if show_personal else None
    )
    # Community collections: use matched count ordering when no search query,
    # otherwise preserve relevance-based ordering from search
    if show_community:
        if query:
            community_page_obj = _paginate_collections(community, community_page)
        else:
            community_page_obj = _paginate_collections_by_matched_count(
                community, community_page
            )
    else:
        community_page_obj = None

    context = {
        "personal_collections": personal_page_obj,
        "community_collections": community_page_obj,
        "personal_page_obj": personal_page_obj,
        "community_page_obj": community_page_obj,
        "total_personal": personal.count() if show_personal else 0,
        "total_community": community.count() if show_community else 0,
        "show_personal": show_personal,
        "show_community": show_community,
        "query": query,
        "filter_type": filter_type,
    }
    # Return partial for HTMX requests, full page for direct browser access
    if request.headers.get("HX-Request"):
        return render(request, "collections/_collection_search_results.html", context)
    return render(request, "collections/collection_list.html", context)


@require_POST
def adopt_collection(request, creator, slug):
    """Convert a community collection to personal."""
    collection = get_object_or_404(
        Collection, creator=creator, slug=slug, is_community=True
    )
    collection.is_community = False
    collection.save(update_fields=["is_community"])
    next_url = request.POST.get("next") or request.GET.get("next")
    # Security: Validate redirect URL to prevent open redirect attacks
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts=None):
        return redirect(next_url)
    return redirect("romcollections:collection_list")


@require_POST
def unadopt_collection(request, creator, slug):
    """Convert a personal collection back to community."""
    collection = get_object_or_404(
        Collection, creator=creator, slug=slug, is_community=False
    )
    if collection.is_favorites:
        return HttpResponse(
            "Cannot move the Favorites collection to community", status=400
        )
    collection.is_community = True
    collection.save(update_fields=["is_community"])
    next_url = request.POST.get("next") or request.GET.get("next")
    # Security: Validate redirect URL to prevent open redirect attacks
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts=None):
        return redirect(next_url)
    return redirect("romcollections:collection_list")


@require_POST
def toggle_favorite(request, game_pk):
    """Toggle a game's presence in the Favorites collection."""
    game = get_object_or_404(Game, pk=game_pk)
    favorites = get_object_or_404(Collection, is_favorites=True)

    entry = CollectionEntry.objects.filter(
        collection=favorites,
        game_name__iexact=game.name,
        system_slug=game.system.slug,
    ).first()

    if entry:
        entry.delete()
        is_favorite = False
    else:
        max_position = (
            favorites.entries.aggregate(Max("position"))["position__max"] or 0
        )
        CollectionEntry.objects.create(
            collection=favorites,
            game_name=game.name,
            system_slug=game.system.slug,
            position=max_position + 1,
        )
        is_favorite = True

    return JsonResponse({"is_favorite": is_favorite})


def collection_game_detail(request, creator, slug, game_pk):
    """Show game detail with collection context for breadcrumb navigation.

    This view renders the standard game_detail template but with collection
    context for the breadcrumb: Collections > {Collection} > {Game}
    """
    collection = get_object_or_404(Collection, creator=creator, slug=slug)
    game = get_object_or_404(Game, pk=game_pk)

    # Call the library game_detail view with from_collection in context
    # We need to render the same template but with our collection context
    from library.metadata.screenscraper import screenscraper_available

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
    hero_image = None
    wheel_image = None
    cover_image = None
    screenshots = []

    for img in images:
        if img.image_type == "mix" and not hero_image:
            hero_image = img
        elif img.image_type == "cover":
            if not cover_image:
                cover_image = img
            if not hero_image:
                hero_image = img
        elif img.image_type == "screenshot":
            screenshots.append(img)
        elif img.image_type == "wheel":
            wheel_image = img

    # If no mix or cover, use first screenshot as hero
    if not hero_image and screenshots:
        hero_image = screenshots[0]

    context = {
        "game": game,
        "rom_sets": rom_sets,
        "images": images,
        "hero_image": hero_image,
        "cover_image": cover_image,
        "wheel_image": wheel_image,
        "screenshots": screenshots,
        "collection_entries": collection_entries,
        "from_collection": collection,  # This is the key context for breadcrumb
        "is_favorite": is_favorite,
        "screenscraper_configured": screenscraper_available(),
    }
    return render(request, "library/game_detail.html", context)


def collection_detail(request, creator, slug):
    """Show collection with entries and match status."""
    collection = get_object_or_404(Collection, creator=creator, slug=slug)

    # Note: Collection context for breadcrumb is now handled via URL
    # /collections/{slug}/{game_pk}/ instead of session-based tracking

    # Get sort parameters
    sort = request.GET.get("sort", "position")
    order = request.GET.get("order", "asc")

    entries_with_match = _build_entries_with_match(collection.entries.all())
    matched_count = sum(1 for e in entries_with_match if e["has_roms"])

    _sort_collection_entries(entries_with_match, sort, order)

    # Pagination
    page_size = request.GET.get(
        "page_size", request.session.get("collection_page_size", 25)
    )
    try:
        page_size = int(page_size)
        if page_size not in [25, 50, 100, 200]:
            page_size = 25
    except (ValueError, TypeError):
        page_size = 25

    request.session["collection_page_size"] = page_size

    paginator = Paginator(entries_with_match, page_size)
    page_number = request.GET.get("page", 1)
    page_obj = paginator.get_page(page_number)

    context = {
        "collection": collection,
        "entries": page_obj,
        "page_obj": page_obj,
        "current_page_size": page_size,
        "matched_count": matched_count,
        "total_count": len(entries_with_match),
        "current_sort": sort,
        "current_order": order,
    }
    return render(request, "collections/collection_detail.html", context)


def collection_entry_search(request, creator, slug):
    """HTMX endpoint for searching/filtering collection entries.

    Query params:
        q: Text search (game name)
        system: Comma-separated system slugs (OR logic)
        genre: Comma-separated genre slugs (OR logic)
        rating_op: Rating operator (gte, lte, eq, between)
        rating_min: Minimum rating value
        rating_max: Maximum rating (only for 'between')
        status: Match status filter ('all', 'in_library', 'not_in_library')
        sort: Sort field (position, name, system, rating, status)
        order: Sort order (asc, desc)
    """
    collection = get_object_or_404(Collection, creator=creator, slug=slug)

    # Parse query parameters
    query = request.GET.get("q", "").strip()
    system_slugs = [s for s in request.GET.get("system", "").split(",") if s]
    genre_slugs = [g for g in request.GET.get("genre", "").split(",") if g]
    rating_op = request.GET.get("rating_op", "").strip()
    rating_min = request.GET.get("rating_min", "").strip()
    rating_max = request.GET.get("rating_max", "").strip()
    status_filter = request.GET.get("status", "all").strip()
    sort = request.GET.get("sort", "position")
    order = request.GET.get("order", "asc")

    entries_with_match = _build_entries_with_match(collection.entries.all())

    # Apply text search filter (game name)
    if query:
        entries_with_match = [
            e
            for e in entries_with_match
            if query.lower() in e["entry"].game_name.lower()
        ]

    # Apply system filter
    if system_slugs:
        entries_with_match = [
            e for e in entries_with_match if e["entry"].system_slug in system_slugs
        ]

    # Apply genre filter (requires matched game with genres)
    if genre_slugs:
        entries_with_match = [
            e
            for e in entries_with_match
            if e["matched_game"]
            and any(g.slug in genre_slugs for g in e["matched_game"].genres.all())
        ]

    # Apply rating filter (requires matched game with rating)
    rating_q = rating_filter_q(request.GET)
    if rating_q:
        matched_ids = [
            e["matched_game"].pk for e in entries_with_match if e["matched_game"]
        ]
        rated_ids = set(
            Game.objects.filter(rating_q, pk__in=matched_ids).values_list(
                "pk", flat=True
            )
        )
        entries_with_match = [
            e
            for e in entries_with_match
            if e["matched_game"] and e["matched_game"].pk in rated_ids
        ]

    # Apply status filter
    if status_filter == "in_library":
        entries_with_match = [e for e in entries_with_match if e["has_roms"]]
    elif status_filter == "not_in_library":
        entries_with_match = [e for e in entries_with_match if not e["has_roms"]]

    # Calculate matched count for context
    matched_count = sum(1 for e in entries_with_match if e["has_roms"])

    # Sort the list
    _sort_collection_entries(entries_with_match, sort, order)

    # Pagination
    page_size = request.GET.get(
        "page_size", request.session.get("collection_page_size", 25)
    )
    try:
        page_size = int(page_size)
        if page_size not in [25, 50, 100, 200]:
            page_size = 25
    except (ValueError, TypeError):
        page_size = 25

    request.session["collection_page_size"] = page_size

    paginator = Paginator(entries_with_match, page_size)
    page_number = request.GET.get("page", 1)
    page_obj = paginator.get_page(page_number)

    context = {
        "collection": collection,
        "entries": page_obj,
        "page_obj": page_obj,
        "current_page_size": page_size,
        "matched_count": matched_count,
        "total_count": len(entries_with_match),
        "current_sort": sort,
        "current_order": order,
        # Filter state for preserving in pagination
        "filter_query": query,
        "filter_systems": system_slugs,
        "filter_genres": genre_slugs,
        "filter_rating_op": rating_op,
        "filter_rating_min": rating_min,
        "filter_rating_max": rating_max,
        "filter_status": status_filter,
    }
    return render(request, "collections/_collection_entries_content.html", context)


def collection_filter_systems(request, creator, slug):
    """Return systems in a collection with entry counts for filter dropdown.

    Query params:
        q: Optional search query to filter systems
        selected: Comma-separated slugs of currently selected systems
        Other filter params are used to compute accurate counts
    """
    collection = get_object_or_404(Collection, creator=creator, slug=slug)

    query = request.GET.get("q", "").strip()

    # Get system slugs with their entry counts from this collection
    # CollectionEntry.system_slug is a CharField, not a FK, so we aggregate directly
    system_slug_counts = (
        collection.entries.values("system_slug")
        .annotate(entry_count=Count("id"))
        .order_by()
    )
    slug_to_count = {
        item["system_slug"]: item["entry_count"] for item in system_slug_counts
    }

    # Get system objects for these slugs
    systems = System.objects.filter(slug__in=slug_to_count.keys()).order_by("name")

    if query:
        systems = systems.filter(Q(name__icontains=query) | Q(slug__icontains=query))

    # Attach entry counts to each system
    systems_with_counts = []
    for system in systems:
        system.entry_count = slug_to_count.get(system.slug, 0)
        systems_with_counts.append(system)

    context = {
        "systems": systems_with_counts,
        "collection_creator": creator,
        "collection_slug": slug,
    }
    return render(
        request, "collections/_collection_filter_systems_options.html", context
    )


def collection_filter_genres(request, creator, slug):
    """Return genres from matched games in collection for filter dropdown.

    Query params:
        q: Optional search query to filter genres
        selected: Comma-separated slugs of currently selected genres
        system: Comma-separated system slugs to filter counts by
    """
    from library.models import Genre

    collection = get_object_or_404(Collection, creator=creator, slug=slug)

    query = request.GET.get("q", "").strip()
    system_slugs = [s for s in request.GET.get("system", "").split(",") if s]

    # Get matched games for entries in this collection in bulk
    entries = collection.entries.all()
    if system_slugs:
        entries = entries.filter(system_slug__in=system_slugs)

    matched_games = prefetch_matched_games_for_entries(list(entries))
    matched_game_ids = [game.pk for game in matched_games.values()]

    # Get genres from matched games with counts
    genres = (
        Genre.objects.filter(games__pk__in=matched_game_ids)
        .annotate(
            game_count=Count(
                "games", filter=Q(games__pk__in=matched_game_ids), distinct=True
            )
        )
        .filter(game_count__gt=0)
        .select_related("parent")
        .order_by("name")
    )

    if query:
        genres = genres.filter(Q(name__icontains=query) | Q(slug__icontains=query))

    # Build hierarchical structure
    parent_genres = [g for g in genres if g.parent is None]
    child_genres = [g for g in genres if g.parent is not None]

    children_map = {}
    for child in child_genres:
        if child.parent_id not in children_map:
            children_map[child.parent_id] = []
        children_map[child.parent_id].append(child)

    parent_genre_ids = {p.pk for p in parent_genres}

    hierarchical_genres = []
    for parent in parent_genres:
        hierarchical_genres.append({"genre": parent, "level": 0})
        for child in children_map.get(parent.pk, []):
            hierarchical_genres.append({"genre": child, "level": 1})

    # Add orphan children
    for parent_id, children in children_map.items():
        if parent_id not in parent_genre_ids:
            for child in children:
                hierarchical_genres.append({"genre": child, "level": 0})

    context = {
        "genres": hierarchical_genres,
    }
    # Reuse library's genre filter template
    return render(request, "library/_filter_genres_options.html", context)


def collection_create(request):
    """Create a new collection."""
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        # Normalize line endings (\r\n -> \n) to match frontend character count
        description = request.POST.get("description", "").replace("\r\n", "\n").strip()
        creator_input = request.POST.get("creator", "").strip()
        tags_str = request.POST.get("tags", "").strip()

        if not name:
            context = {"error": "Name is required", "is_create": True}
            return render(request, "collections/collection_form.html", context)

        if len(name) > MAX_NAME_LENGTH:
            context = {
                "error": f"Name must be {MAX_NAME_LENGTH} characters or less",
                "is_create": True,
            }
            return render(request, "collections/collection_form.html", context)

        if not creator_input:
            context = {"error": "Creator is required", "is_create": True}
            return render(request, "collections/collection_form.html", context)

        if len(description) > MAX_DESCRIPTION_LENGTH:
            context = {
                "error": f"Description must be {MAX_DESCRIPTION_LENGTH} characters or less",
                "is_create": True,
            }
            return render(request, "collections/collection_form.html", context)

        # Slugify creator for URL-safe value
        creator = fit_slug(
            creator_input, Collection._meta.get_field("creator").max_length
        )
        if not creator:
            context = {
                "error": "Creator must contain URL-safe characters",
                "is_create": True,
            }
            return render(request, "collections/collection_form.html", context)
        if creator in reserved_words("romcollections.urls"):
            context = {
                "error": f"Creator '{creator}' is reserved by RomHoard's collection URLs",
                "is_create": True,
            }
            return render(request, "collections/collection_form.html", context)

        slug = unique_slug(Collection, name, "collection", creator=creator)
        tags = [t.strip() for t in tags_str.split(",") if t.strip()] if tags_str else []

        collection = Collection.objects.create(
            slug=slug,
            name=name,
            description=description,
            creator=creator,
            tags=tags,
        )
        return redirect(
            "romcollections:collection_detail",
            creator=collection.creator,
            slug=collection.slug,
        )

    return render(request, "collections/collection_form.html", {"is_create": True})


def collection_edit(request, creator, slug):
    """Edit an existing collection."""
    collection = get_object_or_404(Collection, creator=creator, slug=slug)

    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        # Normalize line endings (\r\n -> \n) to match frontend character count
        description = request.POST.get("description", "").replace("\r\n", "\n").strip()
        # Creator cannot be changed after creation (it's part of the URL)
        tags_str = request.POST.get("tags", "").strip()

        if not name:
            context = {"collection": collection, "error": "Name is required"}
            return render(request, "collections/collection_form.html", context)

        if len(name) > MAX_NAME_LENGTH:
            context = {
                "collection": collection,
                "error": f"Name must be {MAX_NAME_LENGTH} characters or less",
                "tags_str": tags_str,
            }
            return render(request, "collections/collection_form.html", context)

        if len(description) > MAX_DESCRIPTION_LENGTH:
            context = {
                "collection": collection,
                "error": f"Description must be {MAX_DESCRIPTION_LENGTH} characters or less",
                "tags_str": tags_str,
            }
            return render(request, "collections/collection_form.html", context)

        collection.name = name
        collection.description = description
        # Note: creator is not editable - it's part of the URL identity
        collection.tags = (
            [t.strip() for t in tags_str.split(",") if t.strip()] if tags_str else []
        )
        collection.save()

        return redirect(
            "romcollections:collection_detail",
            creator=collection.creator,
            slug=collection.slug,
        )

    context = {
        "collection": collection,
        "is_create": False,
        "tags_str": ", ".join(collection.tags) if collection.tags else "",
    }
    return render(request, "collections/collection_form.html", context)


@require_POST
def collection_delete(request, creator, slug):
    """Delete a collection."""
    collection = get_object_or_404(Collection, creator=creator, slug=slug)

    if collection.is_favorites:
        return HttpResponse("Cannot delete the Favorites collection", status=400)

    collection.delete()

    if request.headers.get("HX-Request"):
        response = HttpResponse()
        response["HX-Redirect"] = reverse("romcollections:collection_list")
        return response

    return redirect("romcollections:collection_list")


@require_POST
def add_entry(request, creator, slug):
    """Add an entry to a collection (HTMX/JSON)."""
    collection = get_object_or_404(Collection, creator=creator, slug=slug)

    game_name = request.POST.get("game_name", "").strip()
    system_slug = request.POST.get("system_slug", "").strip()
    # Normalize line endings (\r\n -> \n) to match frontend character count
    notes = request.POST.get("notes", "").replace("\r\n", "\n").strip()

    if not game_name or not system_slug:
        return JsonResponse(
            {"error": "Game name and system are required"}, status=400
        )

    if len(game_name) > MAX_GAME_NAME_LENGTH:
        return JsonResponse(
            {"error": f"Game name must be {MAX_GAME_NAME_LENGTH} characters or less"},
            status=400,
        )

    if len(system_slug) > MAX_SYSTEM_SLUG_LENGTH:
        return JsonResponse(
            {
                "error": f"System slug must be {MAX_SYSTEM_SLUG_LENGTH} characters or less"
            },
            status=400,
        )

    if len(notes) > MAX_NOTES_LENGTH:
        return JsonResponse(
            {"error": f"Notes must be {MAX_NOTES_LENGTH} characters or less"},
            status=400,
        )

    if CollectionEntry.objects.filter(
        collection=collection, game_name__iexact=game_name, system_slug=system_slug
    ).exists():
        return JsonResponse(
            {"error": "Entry already exists in collection"}, status=400
        )

    max_position = collection.entries.aggregate(Max("position"))["position__max"]
    position = (max_position or 0) + 1

    CollectionEntry.objects.create(
        collection=collection,
        game_name=game_name,
        system_slug=system_slug,
        position=position,
        notes=notes,
    )

    # Return JSON success for AJAX calls
    return JsonResponse(
        {"success": True, "collection_name": collection.name, "game_name": game_name}
    )


@require_POST
def remove_entry(request, creator, slug, pk):
    """Remove an entry from a collection (HTMX)."""
    collection = get_object_or_404(Collection, creator=creator, slug=slug)
    entry = get_object_or_404(CollectionEntry, pk=pk, collection=collection)
    entry.delete()
    return HttpResponse("")


@require_POST
def bulk_remove_entries(request, creator, slug):
    """Remove multiple entries from a collection."""
    collection = get_object_or_404(Collection, creator=creator, slug=slug)

    try:
        data = _parse_json_object(request)
        entry_ids = _parse_int_id_list(data.get("entry_ids", []), "entry_ids")
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    if not entry_ids:
        return JsonResponse({"error": "No entries specified"}, status=400)

    deleted_count = CollectionEntry.objects.filter(
        collection=collection, pk__in=entry_ids
    ).delete()[0]

    return JsonResponse({"deleted": deleted_count})


@require_POST
def reorder_entries(request, creator, slug):
    """Reorder entries in a collection while preserving pagination slot ranges."""
    collection = get_object_or_404(Collection, creator=creator, slug=slug)

    try:
        data = _parse_json_object(request)
        raw_order = _parse_int_id_list(data.get("order", []), "order")
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    deduped_ids = list(dict.fromkeys(raw_order))
    if not deduped_ids:
        return JsonResponse({"success": True})

    with transaction.atomic():
        entries_by_id = {
            entry.pk: entry
            for entry in CollectionEntry.objects.select_for_update().filter(
                collection=collection, pk__in=deduped_ids
            )
        }
        ordered_entries = [
            entries_by_id[eid] for eid in deduped_ids if eid in entries_by_id
        ]
        if not ordered_entries:
            return JsonResponse({"success": True})

        slots = sorted(entry.position for entry in ordered_entries)
        if len(set(slots)) < len(slots):
            # Resolve tied positions across the collection into sequential slots
            all_entries = list(
                CollectionEntry.objects.select_for_update()
                .filter(collection=collection)
                .order_by("position", "pk")
            )
            all_by_id = {entry.pk: entry for entry in all_entries}
            for idx, entry in enumerate(all_entries):
                entry.position = idx

            ordered_entries = [all_by_id[entry.pk] for entry in ordered_entries]
            slots = sorted(entry.position for entry in ordered_entries)
            for entry, slot in zip(ordered_entries, slots):
                entry.position = slot

            CollectionEntry.objects.bulk_update(all_entries, ["position"])
        else:
            for entry, slot in zip(ordered_entries, slots):
                entry.position = slot
            CollectionEntry.objects.bulk_update(ordered_entries, ["position"])

    return JsonResponse({"success": True})


@require_POST
def update_entry_notes(request, creator, slug, pk):
    """Update notes for a collection entry (HTMX)."""
    collection = get_object_or_404(Collection, creator=creator, slug=slug)
    entry = get_object_or_404(CollectionEntry, pk=pk, collection=collection)

    # Update notes from modal form
    # Normalize line endings (\r\n -> \n) to match frontend character count
    notes = request.POST.get("notes", "").replace("\r\n", "\n").strip()

    if len(notes) > MAX_NOTES_LENGTH:
        return HttpResponse(
            f"Notes must be {MAX_NOTES_LENGTH} characters or less", status=400
        )

    entry.notes = notes
    entry.save(update_fields=["notes"])

    # Get matched game info for rendering
    matched_game = entry.get_matched_game()
    has_roms = matched_game.rom_sets.exists() if matched_game else False
    system = System.objects.filter(slug=entry.system_slug).first()

    context = {
        "entry": entry,
        "matched_game": matched_game,
        "is_matched": matched_game is not None,
        "has_roms": has_roms,
        "system": system,
        "collection": collection,
    }

    return render(request, "collections/_entry_card.html", context)


def collection_picker(request):
    """HTMX partial for collection picker dropdown."""
    # Annotate entry counts upfront so rendering avoids N+1 COUNT queries
    all_collections = list(
        Collection.objects.annotate(entry_count_annotated=Count("entries")).order_by(
            "-is_favorites", "name"
        )
    )
    personal_collections = [c for c in all_collections if not c.is_community]
    community_collections = [c for c in all_collections if c.is_community]

    # Check for single game
    game_name = request.GET.get("game_name")
    system_slug = request.GET.get("system_slug")

    # Check for bulk games (JSON in query param)
    games_json = request.GET.get("games")

    existing_ids: set[int] = set()

    if game_name and system_slug:
        # Single game mode - find collection IDs containing this game
        existing_ids = set(
            CollectionEntry.objects.filter(
                game_name__iexact=game_name, system_slug=system_slug
            ).values_list("collection_id", flat=True)
        )
    elif games_json:
        # Bulk mode - find collections containing ALL selected games in a single query
        try:
            games = json.loads(games_json)
            if isinstance(games, list) and games:
                requested_pairs: set[tuple[str, str]] = set()
                names_by_system: dict[str, set[str]] = defaultdict(set)
                for game in games:
                    if not isinstance(game, dict):
                        continue
                    g_name = game.get("game_name")
                    s_slug = game.get("system_slug")
                    if isinstance(g_name, str) and isinstance(s_slug, str):
                        pair = (g_name.lower(), s_slug)
                        requested_pairs.add(pair)
                        names_by_system[s_slug].add(g_name.lower())

                if requested_pairs:
                    filters = Q()
                    for s_slug, lower_names in names_by_system.items():
                        filters |= Q(system_slug=s_slug, _name_lower__in=lower_names)

                    matching_rows = (
                        CollectionEntry.objects.annotate(
                            _name_lower=Lower("game_name")
                        )
                        .filter(filters)
                        .values_list("collection_id", "_name_lower", "system_slug")
                    )
                    collections_by_pair: dict[tuple[str, str], set[int]] = defaultdict(
                        set
                    )
                    for col_id, name_lower, s_slug in matching_rows:
                        collections_by_pair[(name_lower, s_slug)].add(col_id)

                    intersected = {c.pk for c in all_collections}
                    for pair in requested_pairs:
                        intersected &= collections_by_pair.get(pair, set())
                    existing_ids = intersected
        except (json.JSONDecodeError, ValueError):
            pass

    favorites_collection = next(
        (c for c in personal_collections if c.is_favorites), None
    )

    return render(
        request,
        "collections/_collection_picker.html",
        {
            "personal_collections": personal_collections,
            "community_collections": community_collections,
            "existing_collection_ids": existing_ids,
            "favorites_collection": favorites_collection,
        },
    )


@require_POST
def bulk_add_entries(request, creator, slug):
    """Add multiple games to a collection (JSON API)."""
    collection = get_object_or_404(Collection, creator=creator, slug=slug)

    try:
        data = _parse_json_object(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    games = data.get("games", [])
    if not isinstance(games, list) or not games:
        return JsonResponse({"error": "No games specified"}, status=400)

    added_count = 0
    skipped_count = 0

    max_position = collection.entries.aggregate(Max("position"))["position__max"] or 0

    for game_data in games:
        if not isinstance(game_data, dict):
            continue
        raw_name = game_data.get("game_name", "")
        raw_slug = game_data.get("system_slug", "")
        if not isinstance(raw_name, str) or not isinstance(raw_slug, str):
            continue

        game_name = raw_name.strip()
        system_slug = raw_slug.strip()

        if (
            not game_name
            or not system_slug
            or len(game_name) > MAX_GAME_NAME_LENGTH
            or len(system_slug) > MAX_SYSTEM_SLUG_LENGTH
        ):
            continue

        # Skip if already exists
        if CollectionEntry.objects.filter(
            collection=collection, game_name__iexact=game_name, system_slug=system_slug
        ).exists():
            skipped_count += 1
            continue

        max_position += 1
        CollectionEntry.objects.create(
            collection=collection,
            game_name=game_name,
            system_slug=system_slug,
            position=max_position,
        )
        added_count += 1

    return JsonResponse(
        {
            "success": True,
            "added": added_count,
            "skipped": skipped_count,
            "collection_name": collection.name,
        }
    )


def export_collection(request, creator, slug):
    """Export collection as JSON file download."""
    collection = get_object_or_404(Collection, creator=creator, slug=slug)
    data = serialize_export(collection)

    response = JsonResponse(data, json_dumps_params={"indent": 2})
    response["Content-Disposition"] = f'attachment; filename="{collection.slug}.json"'
    return response


@require_POST
def start_export_with_images(request, creator, slug):
    """Start background export with images (returns job ID for polling)."""
    from library.queues import PRIORITY_CRITICAL

    collection = get_object_or_404(Collection, creator=creator, slug=slug)

    with transaction.atomic():
        job = ExportJob.objects.create(
            collection=collection,
            task_id=None,
        )
        enqueue_job(
            job,
            create_collection_export.configure(priority=PRIORITY_CRITICAL),
            export_job_id=job.pk,
        )

    return JsonResponse({"job_id": job.pk})


def export_status(request, creator, slug):
    """HTMX endpoint to poll export status."""
    raw_job_id = request.GET.get("job_id")
    if not raw_job_id:
        return HttpResponse("Missing job_id", status=400)
    try:
        job_id = _parse_int_id(raw_job_id, "job_id")
    except ValueError:
        return HttpResponse("Invalid job_id", status=400)

    job = get_object_or_404(
        ExportJob, pk=job_id, collection__creator=creator, collection__slug=slug
    )

    context = {"job": job, "collection": job.collection}
    return render(request, "collections/_export_status.html", context)


def download_export(request, creator, slug, job_id):
    """Serve completed export file."""
    job = get_object_or_404(
        ExportJob, pk=job_id, collection__creator=creator, collection__slug=slug
    )

    if job.status != ExportJob.STATUS_COMPLETED:
        return HttpResponse("Export not ready", status=400)

    if not job.file_path or not os.path.exists(job.file_path):
        return HttpResponse("Export file not found", status=404)

    response = FileResponse(
        open(job.file_path, "rb"),
        as_attachment=True,
        filename=job.file_name,
    )
    return response


def _is_collection_zip_url(url: str) -> bool:
    """Recognize ZIP downloads even when the URL includes query parameters."""
    try:
        path = urlsplit(url).path.lower()
    except ValueError:
        return False  # The fetch helper reports malformed URLs to the user.
    if path.endswith(".json"):
        return False
    return path.endswith(".zip") or "/download" in path


def _import_collection_zip(
    request, zip_path: str, overwrite: bool, source_url: str | None = None
) -> Collection:
    """Validate and import a collection ZIP, then report the outcome as messages.

    Args:
        request: Request the messages are attached to.
        zip_path: Path to the ZIP file.
        overwrite: Replace an existing collection with the same identity.
        source_url: URL the ZIP came from, if any.

    Returns:
        The imported collection.

    Raises:
        SerializerImportError: If the ZIP is not a valid collection.
    """
    validation = validate_collection_zip(zip_path)
    if not validation.is_valid:
        raise SerializerImportError("Import failed: " + "; ".join(validation.errors))

    result = import_collection_with_images(
        zip_path, overwrite=overwrite, source_url=source_url
    )
    collection = result["collection"]

    for warning in result["warnings"]:
        messages.warning(request, warning)

    summary = [f"{result['entries_imported']} entries"]
    if result["games_created"]:
        summary.append(f"{result['games_created']} new game(s)")
    if result["images_imported"]:
        summary.append(f"{result['images_imported']} image(s)")
    if result["metadata_jobs_queued"]:
        summary.append(f"{result['metadata_jobs_queued']} metadata lookup(s) queued")
    messages.success(
        request, f"Imported collection '{collection.name}': {', '.join(summary)}."
    )

    if not collection.has_cover:
        maybe_generate_cover(collection)
    return collection


def import_collection(request):
    """Import collection from JSON file upload or URL.

    For URL imports, redirects to a preview page before committing.
    For file uploads, imports directly (existing behavior).
    """
    from romhoard.url_fetch import (
        URLFetchError,
        fetch_json_from_url,
        fetch_zip_from_url,
    )

    from .serializers import validate_import_data

    if request.method == "POST":
        url = request.POST.get("url", "").strip()
        uploaded_file = request.FILES.get("file")
        overwrite = request.POST.get("overwrite") == "on"

        # URL import - fetch and show preview (or import directly for ZIPs)
        if url:
            # Check if URL points to a ZIP file
            is_zip_url = _is_collection_zip_url(url)

            if is_zip_url:
                # Handle ZIP URL - download and import directly
                try:
                    with tempfile.NamedTemporaryFile(
                        delete=False, suffix=".zip"
                    ) as tmp:
                        tmp_path = tmp.name

                    try:
                        fetch_zip_from_url(url, tmp_path)

                        collection = _import_collection_zip(
                            request, tmp_path, overwrite, source_url=url
                        )
                        return redirect(collection)
                    finally:
                        # Clean up temp file
                        if os.path.exists(tmp_path):
                            os.unlink(tmp_path)

                except URLFetchError as e:
                    context = {"error": f"Failed to fetch URL: {e}"}
                    return render(request, "collections/import.html", context)
                except zipfile.BadZipFile:
                    context = {"error": "Invalid ZIP file"}
                    return render(request, "collections/import.html", context)
                except SerializerImportError as e:
                    context = {"error": str(e)}
                    return render(request, "collections/import.html", context)
            else:
                # Handle JSON URL - fetch and show preview
                try:
                    data = fetch_json_from_url(url)
                    validate_import_data(data)

                    # Store in session for preview
                    token = uuid.uuid4().hex
                    request.session[f"import_collection_{token}"] = {
                        "data": data,
                        "url": url,
                        "overwrite": overwrite,
                    }

                    return redirect(
                        "romcollections:import_collection_preview", token=token
                    )

                except URLFetchError as e:
                    context = {"error": f"Failed to fetch URL: {e}"}
                    return render(request, "collections/import.html", context)
                except SerializerImportError as e:
                    context = {"error": str(e)}
                    return render(request, "collections/import.html", context)

        # File upload - import directly (existing behavior)
        if not uploaded_file:
            context = {"error": "Please provide a file or URL"}
            return render(request, "collections/import.html", context)

        filename = uploaded_file.name.lower()

        # Handle ZIP files
        if filename.endswith(".zip"):
            # Check file size first (prevent uploading obviously too-large files)
            max_size = getattr(
                settings, "COLLECTION_IMPORT_MAX_SIZE", 1024 * 1024 * 1024
            )
            if uploaded_file.size > max_size:
                size_mb = uploaded_file.size / (1024 * 1024)
                max_mb = max_size / (1024 * 1024)
                context = {
                    "error": f"File too large: {size_mb:.1f}MB (max {max_mb:.0f}MB)"
                }
                return render(request, "collections/import.html", context)

            try:
                # Save to temp file for zipfile to read
                with tempfile.NamedTemporaryFile(delete=False, suffix=".zip") as tmp:
                    for chunk in uploaded_file.chunks():
                        tmp.write(chunk)
                    tmp_path = tmp.name

                try:
                    collection = _import_collection_zip(request, tmp_path, overwrite)
                    return redirect(collection)
                finally:
                    # Clean up temp file
                    if os.path.exists(tmp_path):
                        os.unlink(tmp_path)

            except zipfile.BadZipFile:
                context = {"error": "Invalid ZIP file"}
                return render(request, "collections/import.html", context)
            except SerializerImportError as e:
                context = {"error": str(e)}
                return render(request, "collections/import.html", context)

        # Handle JSON files
        else:
            from romhoard.url_fetch import MAX_JSON_SIZE_BYTES

            max_mb = MAX_JSON_SIZE_BYTES // (1024 * 1024)
            if uploaded_file.size is not None and uploaded_file.size > MAX_JSON_SIZE_BYTES:
                context = {"error": f"File too large (max {max_mb}MB)"}
                return render(request, "collections/import.html", context)

            raw_bytes = uploaded_file.read(MAX_JSON_SIZE_BYTES + 1)
            if len(raw_bytes) > MAX_JSON_SIZE_BYTES:
                context = {"error": f"File too large (max {max_mb}MB)"}
                return render(request, "collections/import.html", context)

            try:
                content = raw_bytes.decode("utf-8")
                data = json.loads(content)
            except (UnicodeDecodeError, json.JSONDecodeError) as e:
                context = {"error": f"Invalid JSON file: {e}"}
                return render(request, "collections/import.html", context)

            try:
                result = serialize_import(data, overwrite=overwrite)
                collection = result["collection"]

                # Show warnings for invalid systems
                for warning in result.get("warnings", []):
                    messages.warning(request, warning)

                # Show info about games created
                games_created = result.get("games_created", 0)
                metadata_jobs = result.get("metadata_jobs_queued", 0)
                if games_created > 0:
                    if metadata_jobs > 0:
                        messages.info(
                            request,
                            f"Created {games_created} new game(s). "
                            f"Queued {metadata_jobs} metadata lookup(s).",
                        )
                    else:
                        messages.info(request, f"Created {games_created} new game(s).")

                # Auto-generate cover if collection has matched games with images
                maybe_generate_cover(collection)

                return redirect(
                    "romcollections:collection_detail",
                    creator=collection.creator,
                    slug=collection.slug,
                )
            except SerializerImportError as e:
                context = {"error": str(e)}
                return render(request, "collections/import.html", context)

    return render(request, "collections/import.html")


def import_collection_preview(request, token):
    """Preview and confirm URL import for a collection."""
    session_key = f"import_collection_{token}"
    session_data = request.session.get(session_key)

    if not session_data:
        messages.error(request, "Import session expired. Please try again.")
        return redirect("romcollections:import_collection")

    data = session_data["data"]
    url = session_data["url"]
    overwrite = session_data["overwrite"]

    collection_data = data.get("collection", {})
    entries = data.get("entries", [])
    slug = collection_data.get("slug", "")

    # Check if collection already exists
    creator = collection_data.get("creator") or "local"
    existing = (
        Collection.objects.filter(creator=creator, slug=slug).first() if slug else None
    )

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "cancel":
            # Clean up session and return to import page
            del request.session[session_key]
            return redirect("romcollections:import_collection")

        if action == "confirm":
            # Check if overwrite was selected on this page
            if request.POST.get("overwrite"):
                overwrite = True

            # Perform the import
            try:
                result = serialize_import(data, overwrite=overwrite, source_url=url)
                collection = result["collection"]

                # Clean up session
                del request.session[session_key]

                # Show warnings for invalid systems
                for warning in result.get("warnings", []):
                    messages.warning(request, warning)

                # Show info about games created
                games_created = result.get("games_created", 0)
                metadata_jobs = result.get("metadata_jobs_queued", 0)
                if games_created > 0:
                    if metadata_jobs > 0:
                        messages.info(
                            request,
                            f"Created {games_created} new game(s). "
                            f"Queued {metadata_jobs} metadata lookup(s).",
                        )
                    else:
                        messages.info(request, f"Created {games_created} new game(s).")

                # Auto-generate cover if collection has matched games with images
                maybe_generate_cover(collection)

                messages.success(
                    request, f"Successfully imported collection '{collection.name}'"
                )
                return redirect(
                    "romcollections:collection_detail",
                    creator=collection.creator,
                    slug=collection.slug,
                )
            except SerializerImportError as e:
                # Clean up session on error too
                del request.session[session_key]
                messages.error(request, str(e))
                return redirect("romcollections:import_collection")

    context = {
        "token": token,
        "url": url,
        "overwrite": overwrite,
        "collection_data": collection_data,
        "entry_count": len(entries),
        "existing_collection": existing,
    }
    return render(request, "collections/import_preview.html", context)


@require_POST
def sync_collection_from_source(request, creator, slug):
    """Re-fetch collection from its source URL and update."""
    from romhoard.url_fetch import (
        URLFetchError,
        fetch_json_from_url,
        fetch_zip_from_url,
    )

    from .serializers import validate_import_data

    collection = get_object_or_404(Collection, creator=creator, slug=slug)

    if not collection.source_url:
        messages.error(request, "This collection has no source URL.")
        return redirect("romcollections:collection_detail", creator=creator, slug=slug)

    def validate_source(data):
        validate_import_data(data)
        source = data["collection"]
        identity = (source.get("creator") or "local", source["slug"])
        if identity != (collection.creator, collection.slug):
            raise SerializerImportError(
                "The source now identifies a different collection. "
                "Import it separately to keep this collection unchanged."
            )

    try:
        if _is_collection_zip_url(collection.source_url):
            with tempfile.TemporaryDirectory(prefix="romhoard-sync-") as temp_dir:
                zip_path = str(Path(temp_dir) / "collection.zip")
                fetch_zip_from_url(collection.source_url, zip_path)
                validation = validate_collection_zip(zip_path)
                if not validation.is_valid:
                    raise SerializerImportError("; ".join(validation.errors))
                with zipfile.ZipFile(zip_path) as archive:
                    validate_source(json.loads(archive.read("collection.json")))
                result = import_collection_with_images(
                    zip_path,
                    overwrite=True,
                    source_url=collection.source_url,
                    preserve_community=True,
                )
        else:
            data = fetch_json_from_url(collection.source_url)
            validate_source(data)
            result = serialize_import(
                data,
                overwrite=True,
                source_url=collection.source_url,
                preserve_community=True,
            )

        # Show warnings for invalid systems
        for warning in result.get("warnings", []):
            messages.warning(request, warning)

        # Show info about games created
        games_created = result.get("games_created", 0)
        metadata_jobs = result.get("metadata_jobs_queued", 0)
        entries_imported = result.get("entries_imported", 0)

        info_parts = [f"Synced {entries_imported} entries"]
        if games_created > 0:
            info_parts.append(f"created {games_created} new game(s)")
        if metadata_jobs > 0:
            info_parts.append(f"queued {metadata_jobs} metadata lookup(s)")

        messages.success(request, ". ".join(info_parts) + ".")

        # Auto-generate cover if collection has matched games with images
        maybe_generate_cover(result["collection"])

    except URLFetchError as e:
        messages.error(request, f"Failed to fetch source: {e}")
    except SerializerImportError as e:
        messages.error(request, f"Sync failed: {e}")
    except zipfile.BadZipFile:
        messages.error(request, "Sync failed: Invalid ZIP file")

    return redirect("romcollections:collection_detail", creator=creator, slug=slug)


def _resolve_matched_games_for_entries(entries) -> list[Game]:
    """Resolve entries to deduplicated library Games that have at least one ROMSet."""
    entries_list = list(entries)
    if not entries_list:
        return []

    matched_map = prefetch_matched_games_for_entries(entries_list, require_roms=True)
    seen_pk: set[int] = set()
    matched_games: list[Game] = []
    for entry in entries_list:
        game = matched_map.get((entry.game_name.lower(), entry.system_slug))
        if game and game.pk not in seen_pk:
            seen_pk.add(game.pk)
            matched_games.append(game)
    return matched_games


def _start_download(
    games: list[Game], system_slug: str, device_id: int | None
) -> JsonResponse:
    """Queue a download bundle, or point at the game itself if there is only one."""
    from library.queues import PRIORITY_CRITICAL

    if len(games) == 1:
        return JsonResponse(
            {"redirect_url": reverse("library:download_game", args=[games[0].pk])}
        )

    with transaction.atomic():
        job = DownloadJob.objects.create(
            game_ids=[game.pk for game in games],
            system_slug=system_slug,
            games_total=len(games),
            task_id=None,
            device_id=device_id,
        )
        enqueue_job(
            job,
            create_download_bundle.configure(priority=PRIORITY_CRITICAL),
            download_job_id=job.pk,
        )
    return JsonResponse({"job_id": job.pk})


def _start_send(games: list[Game], device: Device) -> JsonResponse:
    """Queue the upload of ``games`` to ``device``."""
    from library.queues import PRIORITY_CRITICAL

    send_items = get_send_files(
        games=games, include_images=device.include_images, device=device
    )
    files_total = len(send_items)
    if device.include_images:
        files_total += sum(1 for _game, _rom, image in send_items if image)
    if files_total == 0:
        return JsonResponse({"error": "No ROM files to upload"}, status=400)

    with transaction.atomic():
        job = SendJob.objects.create(
            game_ids=[game.pk for game in games],
            device=device,
            files_total=files_total,
            task_id=None,
        )
        enqueue_job(
            job,
            run_send_upload.configure(priority=PRIORITY_CRITICAL),
            send_job_id=job.pk,
        )
    return JsonResponse({"job_id": job.pk})


@require_POST
def download_collection(request, creator, slug):
    """Start downloading matched games (all or selected ``entry_ids``) in a collection."""
    collection = get_object_or_404(Collection, creator=creator, slug=slug)

    try:
        data = _parse_options(request)
        device_id = _parse_download_device(data)
        raw_entry_ids = data.get("entry_ids")
        entry_ids = (
            _parse_int_id_list(raw_entry_ids, "entry_ids")
            if raw_entry_ids is not None
            else None
        )
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    entries_qs = (
        collection.entries.filter(pk__in=entry_ids)
        if entry_ids is not None
        else collection.entries.all()
    )
    matched_games = _resolve_matched_games_for_entries(entries_qs)

    if not matched_games:
        return JsonResponse({"error": "No matched games to download"}, status=400)

    return _start_download(matched_games, collection.slug, device_id)


@require_POST
def send_collection(request, creator, slug):
    """Start sending matched games (all or selected ``entry_ids``) to a device."""
    collection = get_object_or_404(Collection, creator=creator, slug=slug)

    try:
        data = _parse_json_object(request)
        raw_entry_ids = data.get("entry_ids")
        entry_ids = (
            _parse_int_id_list(raw_entry_ids, "entry_ids")
            if raw_entry_ids is not None
            else None
        )
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    try:
        device = prepare_send_device(data)
    except SendRequestError as e:
        return JsonResponse({"error": str(e)}, status=400)

    entries_qs = (
        collection.entries.filter(pk__in=entry_ids)
        if entry_ids is not None
        else collection.entries.all()
    )
    matched_games = _resolve_matched_games_for_entries(entries_qs)

    if not matched_games:
        return JsonResponse({"error": "No matched games to send"}, status=400)

    return _start_send(matched_games, device)


def _resolve_matched_games_for_collections(collection_ids):
    """Resolve and deduplicate playable matched games across multiple collections.

    Returns games that have at least one ROMSet, deduplicated by primary key
    (preserving collection/entry order).
    """
    if not collection_ids:
        return []
    entries = CollectionEntry.objects.filter(
        collection_id__in=collection_ids
    ).order_by("collection_id", "position")
    return _resolve_matched_games_for_entries(entries)


def _matched_game_ids_raw(filter_column: str, ids: list[int]) -> list[int]:
    """Return distinct library Game PKs matched by collection entries.

    Uses the same JOIN-based matching as the matched-count query in
    ``search._compute_matched_counts_bulk`` (case-insensitive name + system
    slug), restricted to games that have at least one ROMSet. ``filter_column``
    is either ``"collection_id"`` or ``"id"`` (the entry PK).

    Args:
        filter_column: Column to filter on within
            ``romcollections_collectionentry``.
        ids: Values for that column.

    Returns:
        Distinct matched Game primary keys.
    """
    if not ids:
        return []
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            SELECT DISTINCT g.id
            FROM romcollections_collectionentry ce
            JOIN library_game g ON LOWER(g.name) = LOWER(ce.game_name)
            JOIN library_system s ON g.system_id = s.id AND s.slug = ce.system_slug
            JOIN library_romset rs ON g.id = rs.game_id
            WHERE ce.{filter_column} = ANY(%s)
            """,
            [list(ids)],
        )
        return [row[0] for row in cursor.fetchall()]


@require_POST
def download_multi_collections(request):
    """Download all matched games across multiple collections as one bundle.

    POST body: { "collection_ids": [...], "device_id": <int|null> }
    Games shared between collections are included only once (deduped by PK).
    """
    try:
        data = _parse_json_object(request)
        collection_ids = _parse_int_id_list(
            data.get("collection_ids", []), "collection_ids"
        )
        device_id = _parse_download_device(data)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    matched_games = _resolve_matched_games_for_collections(collection_ids)
    if not matched_games:
        return JsonResponse({"error": "No matched games to download"}, status=400)

    return _start_download(matched_games, "collections", device_id)


@require_POST
def send_multi_collections(request):
    """Send all matched games across multiple collections to a device.

    POST body: { "collection_ids": [...], "device_id": <int>, ...transfer config }
    Games shared between collections are sent only once (deduped by PK).
    """
    try:
        data = _parse_json_object(request)
        collection_ids = _parse_int_id_list(
            data.get("collection_ids", []), "collection_ids"
        )
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    try:
        device = prepare_send_device(data)
    except SendRequestError as e:
        return JsonResponse({"error": str(e)}, status=400)

    matched_games = _resolve_matched_games_for_collections(collection_ids)
    if not matched_games:
        return JsonResponse({"error": "No matched games to send"}, status=400)

    return _start_send(matched_games, device)


@require_POST
def estimate_selection_size(request):
    """Estimate the total (deduplicated) byte size of a selection.

    POST body: { "ids": [...], "item_type": "collection" | "entry" }
    Returns: { "total_bytes": <int> }

    Games shared between selected collections (or entries) are counted once.
    """
    try:
        data = _parse_json_object(request)
        ids = _parse_int_id_list(data.get("ids", []), "ids")
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    item_type = data.get("item_type")

    from library.selection import estimate_games_size

    if item_type == "collection":
        game_ids = _matched_game_ids_raw("collection_id", ids)
    elif item_type == "entry":
        game_ids = _matched_game_ids_raw("id", ids)
    else:
        return JsonResponse({"error": "Unknown item_type"}, status=400)

    return JsonResponse({"total_bytes": estimate_games_size(game_ids)})


# ============================================================================
# Cover Image Endpoints
# ============================================================================


def serve_cover(request, creator, slug):
    """Serve collection cover image."""
    collection = get_object_or_404(Collection, creator=creator, slug=slug)

    if not collection.has_cover:
        return HttpResponse("No cover image", status=404)

    # Handle race condition where file may be deleted between check and open
    try:
        return FileResponse(
            open(collection.cover_image_path, "rb"),
            content_type="image/png",
        )
    except FileNotFoundError:
        collection.has_cover = False
        collection.cover_image_path = ""
        collection.cover_source = Collection.COVER_SOURCE_NONE
        collection.save(
            update_fields=[
                "has_cover",
                "cover_image_path",
                "cover_source",
                "updated_at",
            ]
        )
        return HttpResponse("Cover image not found", status=404)


@require_POST
def upload_cover(request, creator, slug):
    """Handle cover image upload and atomically enqueue processing."""
    from library.queues import PRIORITY_CRITICAL

    collection = get_object_or_404(Collection, creator=creator, slug=slug)

    uploaded_file = request.FILES.get("cover_image")
    if not uploaded_file:
        return JsonResponse({"error": "No file uploaded"}, status=400)

    # Validate file size (10MB max)
    max_size = 10 * 1024 * 1024
    if uploaded_file.size > max_size:
        return JsonResponse({"error": "File too large (max 10MB)"}, status=400)

    # Validate file type
    content_type = uploaded_file.content_type
    if not content_type or not content_type.startswith("image/"):
        return JsonResponse({"error": "File must be an image"}, status=400)

    # Only names the temp file: the worker detects the format from the content
    # and re-encodes the cover as PNG.
    extension = Path(uploaded_file.name or "").suffix.lower()
    safe_ext = extension if extension in IMAGE_EXTENSIONS else ""

    upload_dir = get_cover_upload_dir()
    staging_path: Path | None = None
    final_upload_path: Path | None = None

    try:
        with tempfile.NamedTemporaryFile(
            dir=upload_dir,
            prefix=".staging-",
            suffix=safe_ext,
            delete=False,
        ) as tmp:
            staging_path = Path(tmp.name)
            for chunk in uploaded_file.chunks():
                tmp.write(chunk)

        with transaction.atomic():
            locked_collection = Collection.objects.select_for_update().get(
                pk=collection.pk
            )

            # Cancel any active cover jobs and queue cleanup for pending uploads
            pending_paths = list(
                locked_collection.cover_jobs.filter(status=CoverJob.STATUS_PENDING)
                .exclude(upload_path="")
                .values_list("upload_path", flat=True)
            )
            locked_collection.cover_jobs.filter(
                status__in=[CoverJob.STATUS_PENDING, CoverJob.STATUS_RUNNING]
            ).update(
                status=CoverJob.STATUS_FAILED,
                error="Cancelled by new upload",
                completed_at=timezone.now(),
            )

            job = CoverJob.objects.create(
                collection=locked_collection,
                task_id=None,
                job_type=CoverJob.JOB_TYPE_UPLOAD,
                upload_path="",
            )
            final_upload_path = upload_dir / f"{job.pk}{safe_ext}"
            os.replace(staging_path, final_upload_path)
            staging_path = None

            CoverJob.objects.filter(pk=job.pk).update(
                upload_path=str(final_upload_path)
            )
            job.upload_path = str(final_upload_path)

            enqueue_job(
                job,
                process_cover_upload.configure(priority=PRIORITY_CRITICAL),
                cover_job_id=job.pk,
            )

            if pending_paths:
                transaction.on_commit(
                    lambda paths=pending_paths: [
                        Path(p).unlink(missing_ok=True) for p in paths
                    ]
                )

    except Exception:
        if staging_path is not None:
            staging_path.unlink(missing_ok=True)
        if final_upload_path is not None:
            final_upload_path.unlink(missing_ok=True)
        raise

    return JsonResponse({"job_id": job.pk})


@require_POST
def generate_cover(request, creator, slug):
    """Start cover generation job atomically."""
    from library.queues import PRIORITY_NORMAL

    collection = get_object_or_404(Collection, creator=creator, slug=slug)

    try:
        data = _parse_options(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    image_type = data.get("image_type") or Collection.COVER_TYPE_COVER

    valid_types = [choice[0] for choice in Collection.COVER_TYPE_CHOICES]
    if image_type not in valid_types:
        return JsonResponse(
            {"error": f"Invalid image type. Must be one of: {', '.join(valid_types)}"},
            status=400,
        )

    with transaction.atomic():
        locked_collection = Collection.objects.select_for_update().get(pk=collection.pk)

        existing_job = locked_collection.cover_jobs.filter(
            status__in=[CoverJob.STATUS_PENDING, CoverJob.STATUS_RUNNING]
        ).first()
        if existing_job:
            return JsonResponse(
                {"error": "Cover job already in progress", "job_id": existing_job.pk},
                status=409,
            )

        job = CoverJob.objects.create(
            collection=locked_collection,
            task_id=None,
            job_type=CoverJob.JOB_TYPE_GENERATE,
            image_type=image_type,
        )
        enqueue_job(
            job,
            generate_collection_cover.configure(priority=PRIORITY_NORMAL),
            cover_job_id=job.pk,
        )

    return JsonResponse({"job_id": job.pk})


@require_POST
def remove_cover(request, creator, slug):
    """Delete collection cover."""
    collection = get_object_or_404(Collection, creator=creator, slug=slug)

    collection.delete_cover()

    # Check if HTMX request
    if request.headers.get("HX-Request"):
        return render(
            request,
            "collections/_cover_section.html",
            {
                "collection": collection,
            },
        )

    return redirect("romcollections:collection_edit", creator=creator, slug=slug)


@require_GET
def cover_status(request, creator, slug):
    """HTMX endpoint to poll cover job status."""
    raw_job_id = request.GET.get("job_id")
    if not raw_job_id:
        return HttpResponse("Missing job_id", status=400)
    try:
        job_id = _parse_int_id(raw_job_id, "job_id")
    except ValueError:
        return HttpResponse("Invalid job_id", status=400)

    job = get_object_or_404(
        CoverJob, pk=job_id, collection__creator=creator, collection__slug=slug
    )

    context = {"job": job, "collection": job.collection}
    return render(request, "collections/_cover_status.html", context)
