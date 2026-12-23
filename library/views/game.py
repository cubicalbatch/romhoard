"""Game CRUD views."""

from django.contrib import messages
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from romcollections.models import CollectionEntry

from ..image_utils import save_uploaded_image
from ..merge import merge_games
from ..models import Game, System
from ._common import (
    delete_images,
    fetch_metadata_now,
    parse_id,
    parse_ids,
    parse_screenscraper_id,
)


@require_POST
def delete_game(request, pk):
    """Delete a game from the library.

    Its downloaded and uploaded images are removed from disk. ROM files and
    artwork scanned from ROM folders stay: the user manages those.
    """
    game = get_object_or_404(Game.objects.select_related("system"), pk=pk)
    system_slug = game.system.slug

    with transaction.atomic():
        delete_images(game.images.all())
        game.delete()  # Cascades to ROMSets, ROMs and MetadataJobs

    # Redirect to game list for this system
    response = HttpResponse()
    response["HX-Redirect"] = reverse("library:game_list", args=[system_slug])
    return response


def edit_game(request, pk):
    """Edit a game's name, system, description, ScreenScraper ID and images.

    GET: Render the edit form (HTMX partial)
    POST: Save changes and reload the game page, which shows them. Invalid
    input saves nothing and answers 200 with the form and `errors`: HTMX does
    not swap 4xx responses.
    """
    game = get_object_or_404(Game.objects.select_related("system"), pk=pk)
    if request.method != "POST":
        return _render_edit_form(request, game)

    # Assigned to the unsaved instance, so a refused form shows what was typed
    old_name, old_system = game.name, game.system
    game.name = request.POST.get("name", "").strip()
    game.description = request.POST.get("description", "").strip()
    errors = []

    system_slug = request.POST.get("system", "").strip()
    if system_slug and system_slug != old_system.slug:
        new_system = System.objects.filter(slug=system_slug).first()
        if new_system is None:
            errors.append("Invalid system selected")
        else:
            game.system = new_system
    renamed = game.name != old_name or game.system != old_system

    if not game.name:
        errors.append("Name cannot be empty")
    elif (
        renamed
        and Game.objects.filter(name__iexact=game.name, system=game.system)
        .exclude(pk=pk)
        .exists()
    ):
        errors.append("A game with this name already exists in the selected system")

    try:
        game.screenscraper_id = parse_screenscraper_id(
            request.POST.get("screenscraper_id", "")
        )
    except ValueError as e:
        errors.append(str(e))

    try:
        delete_ids = parse_ids(request.POST.getlist("delete_images"), "image selection")
    except ValueError as e:
        errors.append(str(e))
        delete_ids = []

    if errors:
        if request.headers.get("HX-Request"):
            return _render_edit_form(request, game, errors=errors)
        messages.error(request, "; ".join(errors))
        return redirect("library:game_detail", pk=pk)

    # A name chosen by hand is kept by rescans and metadata matches. A
    # collection placeholder the user edited is theirs: the hub's cleanup
    # deletes only untouched ones.
    if renamed or game.name_source == Game.SOURCE_COLLECTION:
        game.name_source = Game.SOURCE_MANUAL
    with transaction.atomic():
        game.save(
            update_fields=[
                "name",
                "system",
                "description",
                "name_source",
                "screenscraper_id",
                "updated_at",
            ]
        )
        if renamed:
            _move_collection_entries(
                old_name, old_system.slug, game.name, game.system.slug
            )

    errors = _save_image_changes(request, game, delete_ids)

    if request.POST.get("fetch_metadata_on_save") == "1" and game.screenscraper_id:
        fetch_metadata_now(game)

    messages.success(request, "Changes saved")
    for error in errors:
        messages.error(request, error)
    return _reload_game_page(request, game)


def _reload_game_page(request, game: Game) -> HttpResponse:
    """Show the game's page again: a redirect HTMX follows as a page load."""
    url = reverse("library:game_detail", args=[game.pk])
    if not request.headers.get("HX-Request"):
        return redirect(url)
    response = HttpResponse()
    response["HX-Redirect"] = url
    return response


def _move_collection_entries(
    old_name: str, old_slug: str, new_name: str, new_slug: str
) -> None:
    """Point collection entries of a renamed game at its new name and system.

    Entries match names regardless of case. A collection that would list the
    game twice keeps only its first entry.
    """
    entries = CollectionEntry.objects.filter(
        game_name__iexact=old_name, system_slug=old_slug
    )
    listed = set(
        CollectionEntry.objects.filter(game_name__iexact=new_name, system_slug=new_slug)
        .exclude(pk__in=entries)
        .values_list("collection_id", flat=True)
    )
    duplicates = []
    for pk, collection_id in entries.order_by("position", "pk").values_list(
        "pk", "collection_id"
    ):
        if collection_id in listed:
            duplicates.append(pk)
        listed.add(collection_id)
    CollectionEntry.objects.filter(pk__in=duplicates).delete()
    entries.update(game_name=new_name, system_slug=new_slug)


def _save_image_changes(request, game: Game, delete_ids: list[int]) -> list[str]:
    """Store the uploaded cover and screenshots and remove the marked images.

    A new cover replaces the old ones. Returns an error per failed upload.
    """
    errors = []
    if "cover_image" in request.FILES:
        try:
            cover = save_uploaded_image(game, request.FILES["cover_image"], "cover")
        except ValueError as e:
            errors.append(f"Cover upload failed: {e}")
        else:
            delete_images(game.images.filter(image_type="cover").exclude(pk=cover.pk))

    for screenshot_file in request.FILES.getlist("screenshots"):
        try:
            save_uploaded_image(game, screenshot_file, "screenshot")
        except ValueError as e:
            errors.append(f"Screenshot upload failed: {e}")

    if delete_ids:
        delete_images(game.images.filter(pk__in=delete_ids))
    return errors


def _render_edit_form(request, game: Game, **extra):
    """Render the edit form with the game's current images."""
    images = list(game.images.all())
    return render(
        request,
        "library/_game_edit_form.html",
        {
            "game": game,
            "cover_image": next(
                (img for img in images if img.image_type == "cover"), None
            ),
            "screenshots": [
                img
                for img in images
                if img.image_type in ("screenshot", "screenshot_title")
            ],
            "systems": System.objects.order_by("name"),
            **extra,
        },
    )


def game_search_for_merge(request, pk):
    """Search for games to merge into (HTMX endpoint).

    GET params:
        q: Search query (minimum 2 characters)

    Returns HTML list of matching games from the same system.
    """
    game = get_object_or_404(Game, pk=pk)
    query = request.GET.get("q", "").strip()

    if len(query) < 2:
        return render(request, "library/_merge_search_results.html", {"games": []})

    # Search games in the same system, excluding the current game
    matching_games = (
        Game.objects.filter(system=game.system, name__icontains=query)
        .exclude(pk=pk)
        .select_related("system")
        .prefetch_related("rom_sets")
        .order_by("name")[:10]
    )

    return render(
        request,
        "library/_merge_search_results.html",
        {"games": matching_games},
    )


@require_POST
def merge_game(request, pk):
    """Merge current game into another game.

    POST params:
        target_game_id: ID of the game to merge into

    Moves all ROM sets from this game to the target game, deletes this game
    and opens the target's page. A refused merge answers 200 with the edit
    form showing why: HTMX does not swap 4xx responses.
    """
    source_game = get_object_or_404(Game.objects.select_related("system"), pk=pk)
    try:
        target_game = _merge_target(source_game, request.POST.get("target_game_id"))
    except ValueError as e:
        return _render_edit_form(request, source_game, errors=[str(e)])

    # Perform the merge (target is canonical, source is duplicate)
    merge_games(target_game, source_game)
    return _reload_game_page(request, target_game)


def _merge_target(source_game: Game, target_game_id: str | None) -> Game:
    """The game `source_game` may be merged into.

    Raises:
        ValueError: With a message for the user, when the merge cannot happen.
    """
    if not target_game_id:
        raise ValueError("Target game is required")
    target_game = Game.objects.filter(
        pk=parse_id(target_game_id, "target game")
    ).first()
    if target_game is None:
        raise ValueError("Target game not found")
    if target_game.system_id != source_game.system_id:
        raise ValueError("Cannot merge games from different systems")
    if target_game.pk == source_game.pk:
        raise ValueError("Cannot merge a game into itself")
    return target_game
