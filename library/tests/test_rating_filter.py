"""Rating filter (rating_op / rating_min / rating_max) across every search endpoint.

The System and Genre filter dropdowns always send the rating params, so a bad
lookup there 500s the dropdown whenever a rating filter is active. Every
endpoint must agree on which games a rating filter keeps.
"""

import pytest
from django.urls import reverse

from library.models import Game, Genre, ROMSet, System
from library.views.filters import rating_filter_q
from romcollections.models import Collection, CollectionEntry

ALL_GAMES = {"High Game", "Mid Game", "Zero Game", "Unrated Game"}

# (query params, names of the games the filter keeps)
RATING_CASES = [
    pytest.param({"rating_op": "gte", "rating_min": "70"}, {"High Game"}, id="gte"),
    pytest.param(
        {"rating_op": "lte", "rating_min": "70"}, {"Mid Game", "Zero Game"}, id="lte"
    ),
    pytest.param({"rating_op": "eq", "rating_min": "60"}, {"Mid Game"}, id="eq"),
    pytest.param({"rating_op": "eq", "rating_min": "0"}, {"Zero Game"}, id="eq-zero"),
    pytest.param(
        {"rating_op": "between", "rating_min": "50", "rating_max": "95"},
        {"High Game", "Mid Game"},
        id="between",
    ),
    pytest.param(
        {"rating_op": "between", "rating_min": "61", "rating_max": "89"},
        set(),
        id="between-empty",
    ),
    # Inputs the filter ignores (the global search's behavior)
    pytest.param(
        {"rating_op": "", "rating_min": "", "rating_max": ""}, ALL_GAMES, id="blank"
    ),
    pytest.param({"rating_op": "gte", "rating_min": "abc"}, ALL_GAMES, id="bad-min"),
    pytest.param(
        {"rating_op": "between", "rating_min": "50", "rating_max": "x"},
        ALL_GAMES,
        id="bad-max",
    ),
    pytest.param(
        {"rating_op": "between", "rating_min": "50", "rating_max": ""},
        ALL_GAMES,
        id="between-no-max",
    ),
    pytest.param({"rating_op": "gt", "rating_min": "50"}, ALL_GAMES, id="unknown-op"),
]


@pytest.fixture
def rated_library(db):
    """Two systems, two genres and four games spanning the rating edge cases.

    Returns:
        Dict mapping game name to its Game.
    """
    sys_a = System.objects.create(
        name="Rating Test A", slug="rating-test-a", extensions=["rta"], folder_names=[]
    )
    sys_b = System.objects.create(
        name="Rating Test B", slug="rating-test-b", extensions=["rtb"], folder_names=[]
    )
    action = Genre.objects.create(name="Rating Test Action", slug="rating-test-action")
    puzzle = Genre.objects.create(name="Rating Test Puzzle", slug="rating-test-puzzle")

    games = {}
    for name, system, genre, rating in [
        ("High Game", sys_a, action, 90),
        ("Unrated Game", sys_a, action, None),
        ("Mid Game", sys_b, puzzle, 60),
        ("Zero Game", sys_b, puzzle, 0),
    ]:
        game = Game.objects.create(name=name, system=system, rating=rating)
        game.genres.add(genre)
        ROMSet.objects.create(game=game, region="USA")
        games[name] = game
    return games


def _per_group_counts(games: dict[str, Game], names: set[str], key) -> dict[str, int]:
    """Count the kept games per slug returned by ``key``."""
    counts: dict[str, int] = {}
    for name in names:
        slug = key(games[name])
        counts[slug] = counts.get(slug, 0) + 1
    return counts


@pytest.mark.parametrize(("params", "expected"), RATING_CASES)
def test_filter_systems_counts_respect_rating(client, rated_library, params, expected):
    """The System dropdown counts only games that pass the rating filter."""
    response = client.get(reverse("library:filter_systems"), params)

    assert response.status_code == 200
    counts = {
        s.slug: s.game_count
        for s in response.context["systems"]
        if s.slug.startswith("rating-test-")
    }
    assert counts == _per_group_counts(rated_library, expected, lambda g: g.system.slug)


@pytest.mark.parametrize(("params", "expected"), RATING_CASES)
def test_filter_genres_counts_respect_rating(client, rated_library, params, expected):
    """The Genre dropdown counts only games that pass the rating filter."""
    response = client.get(reverse("library:filter_genres"), params)

    assert response.status_code == 200
    counts = {
        item["genre"].slug: item["genre"].game_count
        for item in response.context["genres"]
        if item["genre"].slug.startswith("rating-test-")
    }
    assert counts == _per_group_counts(
        rated_library, expected, lambda g: g.genres.get().slug
    )


def test_filter_systems_combines_rating_with_genre(client, rated_library):
    """Rating and genre filters both narrow the System dropdown counts."""
    response = client.get(
        reverse("library:filter_systems"),
        {"genre": "rating-test-puzzle", "rating_op": "gte", "rating_min": "50"},
    )

    assert response.status_code == 200
    counts = {
        s.slug: s.game_count
        for s in response.context["systems"]
        if s.slug.startswith("rating-test-")
    }
    assert counts == {"rating-test-b": 1}


@pytest.mark.parametrize(("params", "expected"), RATING_CASES)
def test_global_search_respects_rating(client, rated_library, params, expected):
    """The global search keeps only games that pass the rating filter."""
    response = client.get(
        reverse("library:global_search"),
        {"system": "rating-test-a,rating-test-b", **params},
    )

    assert response.status_code == 200
    names = {
        game.name
        for _, games in response.context["matched_games_by_system"]
        for game in games
    }
    assert names == expected


@pytest.mark.parametrize(("params", "expected"), RATING_CASES)
def test_game_search_respects_rating(client, rated_library, params, expected):
    """The per-system game search keeps only games that pass the rating filter."""
    names = set()
    for slug in ("rating-test-a", "rating-test-b"):
        response = client.get(reverse("library:game_search", args=[slug]), params)
        assert response.status_code == 200
        names |= {game.name for game in response.context["games"]}

    assert names == expected


@pytest.mark.parametrize(("params", "expected"), RATING_CASES)
def test_collection_entry_search_respects_rating(
    client, rated_library, params, expected
):
    """Collection entry search keeps only entries whose game passes the filter."""
    collection = Collection.objects.create(
        slug="rating-test", name="Rating Test", creator="tester"
    )
    for position, game in enumerate(rated_library.values()):
        CollectionEntry.objects.create(
            collection=collection,
            game_name=game.name,
            system_slug=game.system.slug,
            position=position,
        )
    CollectionEntry.objects.create(
        collection=collection,
        game_name="Not In Library",
        system_slug="rating-test-a",
        position=99,
    )

    response = client.get(
        reverse(
            "romcollections:collection_entry_search", args=["tester", "rating-test"]
        ),
        params,
    )

    assert response.status_code == 200
    names = {item["entry"].game_name for item in response.context["entries"]}
    if expected == ALL_GAMES:
        # An ignored filter keeps every entry, including unmatched ones
        expected = ALL_GAMES | {"Not In Library"}
    assert names == expected


class TestRatingFilterQ:
    """Direct checks of the shared helper's prefix handling."""

    def test_prefix_is_prepended_to_lookups(self):
        """The prefix routes the lookups through a relation."""
        q = rating_filter_q({"rating_op": "gte", "rating_min": "70"}, "games__")
        assert q.children == [("games__rating__gte", 70)]

    def test_between_builds_both_bounds(self):
        """'between' produces an inclusive lower and upper bound."""
        q = rating_filter_q(
            {"rating_op": "between", "rating_min": "10", "rating_max": "20"}
        )
        assert sorted(q.children) == [("rating__gte", 10), ("rating__lte", 20)]

    def test_missing_params_give_empty_q(self):
        """No rating params means no condition at all."""
        assert not rating_filter_q({})
