from django.test import TestCase
from django.urls import reverse

from library.models import Game, ROM, ROMSet, System


class GlobalSearchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # Use unique slugs to avoid conflicts with synced systems
        cls.gba = System.objects.create(
            name="Game Boy Advance Test",
            slug="gba-test",
            extensions=["gba"],
            folder_names=["GBA"],
        )
        cls.nes = System.objects.create(
            name="Nintendo Entertainment System Test",
            slug="nes-test",
            extensions=["nes"],
            folder_names=["NES"],
        )

        cls.game1 = Game.objects.create(name="Advance Wars", system=cls.gba)
        cls.game2 = Game.objects.create(name="Sonic Advance", system=cls.gba)
        cls.game3 = Game.objects.create(name="Super Mario Bros", system=cls.nes)

        # Create ROM sets and ROMs so systems show up (game_count > 0)
        for game in [cls.game1, cls.game2, cls.game3]:
            romset = ROMSet.objects.create(game=game, region="USA")
            ROM.objects.create(
                rom_set=romset,
                file_path=f"/fake/{game.name}.rom",
                file_name=f"{game.name}.rom",
                file_size=1024,
            )

    def test_empty_query_returns_system_grid(self):
        """Empty query should return the default system grid partial."""
        response = self.client.get(reverse("library:global_search"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("systems", response.context)
        self.assertTemplateUsed(response, "library/_system_grid.html")

    def test_empty_query_with_whitespace(self):
        """Query with only whitespace should return the default system grid."""
        response = self.client.get(reverse("library:global_search"), {"q": "   "})
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "library/_system_grid.html")

    def test_search_finds_systems(self):
        """Searching for a system name should return matching systems."""
        response = self.client.get(reverse("library:global_search"), {"q": "advance"})
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "library/_global_search_results.html")
        self.assertIn(self.gba, list(response.context["matched_systems"]))

    def test_search_finds_games(self):
        """Searching for a game name should return matching games."""
        response = self.client.get(reverse("library:global_search"), {"q": "sonic"})
        self.assertEqual(response.status_code, 200)
        games_by_system = response.context["matched_games_by_system"]
        all_games = [g for _, games in games_by_system for g in games]
        self.assertIn(self.game2, all_games)

    def test_search_groups_games_by_system(self):
        """Games should be grouped by their system."""
        response = self.client.get(reverse("library:global_search"), {"q": "advance"})
        games_by_system = response.context["matched_games_by_system"]
        # Both "Advance Wars" and "Sonic Advance" match, grouped under GBA
        self.assertEqual(len(games_by_system), 1)
        system, games = games_by_system[0]
        self.assertEqual(system, self.gba)
        self.assertEqual(len(games), 2)

    def test_search_case_insensitive(self):
        """Search should be case insensitive."""
        response = self.client.get(reverse("library:global_search"), {"q": "MARIO"})
        games_by_system = response.context["matched_games_by_system"]
        all_games = [g for _, games in games_by_system for g in games]
        self.assertIn(self.game3, all_games)

    def test_no_results(self):
        """Query with no matches should return empty results."""
        response = self.client.get(
            reverse("library:global_search"), {"q": "zzzznotfound"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["matched_systems"]), 0)
        self.assertEqual(len(response.context["matched_games_by_system"]), 0)

    def test_systems_have_counts(self):
        """Matched systems should include game_count annotation."""
        response = self.client.get(reverse("library:global_search"), {"q": "advance"})
        matched_systems = list(response.context["matched_systems"])
        self.assertEqual(len(matched_systems), 1)
        gba = matched_systems[0]
        self.assertEqual(gba.game_count, 2)  # Advance Wars and Sonic Advance

    def test_query_in_context(self):
        """The query should be included in the context."""
        response = self.client.get(reverse("library:global_search"), {"q": "mario"})
        self.assertEqual(response.context["query"], "mario")

    def test_games_have_rom_count(self):
        """Games in results should have rom_count annotation."""
        response = self.client.get(reverse("library:global_search"), {"q": "advance"})
        games_by_system = response.context["matched_games_by_system"]
        for system, games in games_by_system:
            for game in games:
                self.assertTrue(hasattr(game, "rom_count"))
                self.assertEqual(game.rom_count, 1)  # Each test game has 1 romset

    def test_search_finds_systems_by_slug(self):
        """Searching for a system slug should return matching systems."""
        response = self.client.get(reverse("library:global_search"), {"q": "gba-test"})
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "library/_global_search_results.html")
        matched_systems = list(response.context["matched_systems"])
        self.assertEqual(len(matched_systems), 1)
        self.assertEqual(matched_systems[0], self.gba)

    def test_search_finds_systems_by_partial_slug(self):
        """Searching for partial slug should return matching systems."""
        response = self.client.get(reverse("library:global_search"), {"q": "nes-"})
        self.assertEqual(response.status_code, 200)
        matched_systems = list(response.context["matched_systems"])
        self.assertIn(self.nes, matched_systems)


# --- Full-page search, shared predicates and query counts -----------------

import pytest  # noqa: E402
from django.db import connection  # noqa: E402
from django.test.utils import CaptureQueriesContext  # noqa: E402

from library.models import GameImage, Genre  # noqa: E402

HTMX = {"HTTP_HX_REQUEST": "true"}


@pytest.fixture
def library(db):
    """A system whose games have genres (with parents), images and ratings."""
    system = System.objects.create(
        name="Search Test", slug="search-test", extensions=[], folder_names=[]
    )
    parent = Genre.objects.create(name="Shooter", slug="shooter")
    child = Genre.objects.create(name="Shooter / Vertical", slug="vertical", parent=parent)
    return {"system": system, "genre": child}


def add_games(library, count: int, start: int = 0, rating: int | None = 50) -> None:
    for i in range(start, start + count):
        game = Game.objects.create(name=f"Game {i:02d}", system=library["system"], rating=rating)
        game.genres.add(library["genre"])
        ROM.objects.create(
            rom_set=ROMSet.objects.create(game=game),
            file_path=f"/roms/{i}.bin",
            file_name=f"{i}.bin",
            file_size=1,
        )
        for image_type in ("cover", "wheel_mini"):
            GameImage.objects.create(
                game=game,
                file_path=f"/images/{i}-{image_type}.png",
                file_name=f"{i}-{image_type}.png",
                image_type=image_type,
            )


def top_template(response) -> str:
    return response.templates[0].name


class TestFullPageSearch:
    """Reloading or opening a /search/ URL shows the whole page."""

    def test_search_url_renders_full_page(self, client, library):
        add_games(library, 1)

        response = client.get(reverse("library:global_search"), {"q": "game"})

        assert top_template(response) == "library/system_list.html"
        assert response.context["is_search_results"] is True
        assert [g.name for _, games in response.context["matched_games_by_system"] for g in games] == ["Game 00"]

    def test_htmx_search_renders_results_only(self, client, library):
        add_games(library, 1)

        response = client.get(reverse("library:global_search"), {"q": "game"}, **HTMX)

        assert top_template(response) == "library/_global_search_results.html"

    def test_empty_search_url_renders_the_library(self, client, library):
        add_games(library, 2)

        response = client.get(reverse("library:global_search"))

        assert top_template(response) == "library/system_list.html"
        assert response.context["total_games"] == 2
        assert list(response.context["systems"]) == [library["system"]]


class TestSearchPredicates:
    def test_game_search_matches_genre_names(self, client, library):
        """Every search box finds games by name or by genre."""
        add_games(library, 1)

        response = client.get(
            reverse("library:game_search", args=["search-test"]), {"q": "vertical"}
        )

        assert [g.name for g in response.context["games"]] == ["Game 00"]

    def test_invalid_rating_is_no_filter(self, client, library):
        add_games(library, 1)
        params = {"rating_op": "gte", "rating_min": "abc"}

        global_response = client.get(reverse("library:global_search"), params, **HTMX)
        game_response = client.get(
            reverse("library:game_search", args=["search-test"]), params
        )

        assert top_template(global_response) == "library/_system_grid.html"
        assert game_response.context["search_mode"] is False

    @pytest.mark.parametrize("order", ["asc", "desc"])
    def test_rating_sort_breaks_ties_by_name(self, client, library, order):
        for name in ("Bravo", "Alpha", "Charlie"):
            game = Game.objects.create(name=name, system=library["system"], rating=70)
            ROMSet.objects.create(game=game)

        response = client.get(
            reverse("library:game_list", args=["search-test"]),
            {"sort": "rating", "order": order},
        )

        assert [g.name for g in response.context["games"]] == ["Alpha", "Bravo", "Charlie"]


@pytest.mark.parametrize(
    "url_name, args, params",
    [
        ("game_list", ["search-test"], {}),
        ("game_search", ["search-test"], {"q": "game"}),
        ("game_search", ["search-test"], {}),
        ("global_search", [], {"q": "game"}),
        ("global_search", [], {"genre": "vertical"}),
    ],
)
def test_query_count_does_not_grow_with_games(client, library, url_name, args, params):
    url = reverse(f"library:{url_name}", args=args)

    def queries() -> int:
        with CaptureQueriesContext(connection) as captured:
            response = client.get(url, params, **HTMX)
        assert response.status_code == 200
        return len(captured)

    add_games(library, 2)
    few = queries()
    add_games(library, 8, start=2)
    assert queries() == few
