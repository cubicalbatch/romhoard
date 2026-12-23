"""Tests for game-related views (delete, edit, merge, detail)."""

import re
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from library.models import Game, GameImage, ROM, ROMSet, System
from romcollections.models import Collection, CollectionEntry
from tests.conftest import create_test_image


@pytest.fixture
def system(db):
    """Create a test system."""
    return System.objects.create(
        name="Test System",
        slug="test-system",
        extensions=[".rom"],
        folder_names=["test"],
    )


@pytest.fixture
def game(db, system):
    """Create a test game."""
    return Game.objects.create(
        name="Test Game",
        system=system,
        name_source=Game.SOURCE_FILENAME,
    )


def add_image(
    game: Game, path: Path, source: str, image_type: str = "cover"
) -> GameImage:
    """Register an image file, written to disk, for a game."""
    path.write_bytes(b"fake image data")
    return GameImage.objects.create(
        game=game,
        file_path=str(path),
        file_name=path.name,
        file_size=15,
        image_type=image_type,
        source=source,
    )


class TestDeleteGameView:
    def test_delete_game_requires_post(self, client, game):
        """Test that delete_game requires POST method."""
        response = client.get(reverse("library:delete_game", args=[game.pk]))
        assert response.status_code == 405  # Method Not Allowed

    def test_delete_game_success(self, client, game):
        """Test successful game deletion."""
        response = client.post(reverse("library:delete_game", args=[game.pk]))
        assert response.status_code == 200
        assert response["HX-Redirect"] == reverse(
            "library:game_list", args=[game.system.slug]
        )
        assert not Game.objects.filter(pk=game.pk).exists()

    @pytest.mark.parametrize("source", ["downloaded", "uploaded"])
    def test_delete_game_removes_images_romhoard_made(
        self, client, game, tmp_path, source, django_capture_on_commit_callbacks
    ):
        """Downloaded and uploaded artwork goes away with its game."""
        image = add_image(game, tmp_path / "cover.png", source)

        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(reverse("library:delete_game", args=[game.pk]))

        assert response.status_code == 200
        assert not Path(image.file_path).exists()

    def test_delete_game_keeps_artwork_from_rom_folder(
        self, client, game, tmp_path, django_capture_on_commit_callbacks
    ):
        """Scanned artwork is the user's own file, never ours to delete."""
        image = add_image(game, tmp_path / "Test Game.png", "scanned")

        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(reverse("library:delete_game", args=[game.pk]))

        assert response.status_code == 200
        assert not Game.objects.filter(pk=game.pk).exists()
        assert Path(image.file_path).exists()

    def test_delete_game_survives_undeletable_image(
        self, client, game, tmp_path, django_capture_on_commit_callbacks
    ):
        """A read-only image folder does not turn the deletion into an error."""
        add_image(game, tmp_path / "cover.png", "downloaded")

        with (
            patch.object(Path, "unlink", side_effect=PermissionError("read-only")),
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = client.post(reverse("library:delete_game", args=[game.pk]))

        assert response.status_code == 200
        assert not Game.objects.filter(pk=game.pk).exists()

    def test_failed_delete_keeps_image_files(
        self, client, game, tmp_path, django_capture_on_commit_callbacks
    ):
        """Files go only once the rows are gone, so an error loses nothing."""
        image = add_image(game, tmp_path / "cover.png", "downloaded")

        with (
            patch.object(Game, "delete", side_effect=RuntimeError("db error")),
            django_capture_on_commit_callbacks(execute=True),
            pytest.raises(RuntimeError),
        ):
            client.post(reverse("library:delete_game", args=[game.pk]))

        assert Path(image.file_path).exists()
        assert GameImage.objects.filter(pk=image.pk).exists()

    def test_delete_game_not_found(self, client, db):
        """Test deleting a non-existent game returns 404."""
        response = client.post(reverse("library:delete_game", args=[99999]))
        assert response.status_code == 404

    def test_delete_game_cascades_to_romsets(self, client, game):
        """Test that deleting a game also deletes its ROMSets."""
        rom_set = ROMSet.objects.create(game=game, region="US")
        rom_set_pk = rom_set.pk

        response = client.post(reverse("library:delete_game", args=[game.pk]))
        assert response.status_code == 200
        assert not ROMSet.objects.filter(pk=rom_set_pk).exists()


class TestEditGameView:
    """Tests for edit_game view (system change functionality)."""

    def test_edit_game_get_includes_systems(self, client, game, system, db):
        """Test that GET request includes all systems in context."""
        # Create additional systems
        System.objects.create(
            name="Another System",
            slug="another-system",
            extensions=[".bin"],
            folder_names=["another"],
        )
        response = client.get(
            reverse("library:edit_game", args=[game.pk]),
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == 200
        # Both systems should be in the dropdown
        assert b"Test System" in response.content
        assert b"Another System" in response.content

    def test_edit_game_change_system_success(self, client, game, db):
        """Test successfully changing a game's system."""
        new_system = System.objects.create(
            name="New System",
            slug="new-system",
            extensions=[".bin"],
            folder_names=["new"],
        )
        response = client.post(
            reverse("library:edit_game", args=[game.pk]),
            {"name": game.name, "system": new_system.slug},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == 200

        game.refresh_from_db()
        assert game.system == new_system

    def test_edit_game_change_system_invalid(self, client, game):
        """Test that changing to an invalid system fails."""
        response = client.post(
            reverse("library:edit_game", args=[game.pk]),
            {"name": game.name, "system": "nonexistent-system"},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == 200  # HTMX swaps no 4xx response
        assert b"Invalid system selected" in response.content

    def test_edit_game_change_system_duplicate_name(self, client, game, db):
        """Test that changing to a system where game name already exists fails."""
        new_system = System.objects.create(
            name="New System",
            slug="new-system",
            extensions=[".bin"],
            folder_names=["new"],
        )
        # Create a game with the same name in the target system
        Game.objects.create(
            name=game.name,
            system=new_system,
            name_source=Game.SOURCE_FILENAME,
        )

        response = client.post(
            reverse("library:edit_game", args=[game.pk]),
            {"name": game.name, "system": new_system.slug},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == 200  # HTMX swaps no 4xx response
        assert (
            b"A game with this name already exists in the selected system"
            in response.content
        )

    def test_edit_game_change_system_updates_collection_entries(self, client, game, db):
        """Test that changing system updates CollectionEntry references."""
        new_system = System.objects.create(
            name="New System",
            slug="new-system",
            extensions=[".bin"],
            folder_names=["new"],
        )
        # Create a collection with an entry for this game
        collection = Collection.objects.create(
            slug="test-collection",
            name="Test Collection",
        )
        entry = CollectionEntry.objects.create(
            collection=collection,
            game_name=game.name,
            system_slug=game.system.slug,
            position=0,
        )

        response = client.post(
            reverse("library:edit_game", args=[game.pk]),
            {"name": game.name, "system": new_system.slug},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == 200

        entry.refresh_from_db()
        assert entry.system_slug == new_system.slug

    def test_edit_game_change_name_and_system(self, client, game, db):
        """Test changing both name and system simultaneously."""
        new_system = System.objects.create(
            name="New System",
            slug="new-system",
            extensions=[".bin"],
            folder_names=["new"],
        )
        new_name = "Renamed Game"

        response = client.post(
            reverse("library:edit_game", args=[game.pk]),
            {"name": new_name, "system": new_system.slug},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == 200

        game.refresh_from_db()
        assert game.name == new_name
        assert game.system == new_system

    def test_edit_game_same_system_succeeds(self, client, game, system):
        """Test that keeping the same system works."""
        new_name = "Updated Name"
        response = client.post(
            reverse("library:edit_game", args=[game.pk]),
            {"name": new_name, "system": system.slug},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == 200

        game.refresh_from_db()
        assert game.name == new_name
        assert game.system == system


class TestEditGameValidation:
    """Invalid input changes nothing and is shown in the form."""

    def post(self, client, game, **data):
        return client.post(
            reverse("library:edit_game", args=[game.pk]),
            {"name": game.name, "system": game.system.slug, **data},
            HTTP_HX_REQUEST="true",
        )

    @pytest.mark.parametrize(
        "data, error",
        [
            ({"name": "  "}, "Name cannot be empty"),
            ({"screenscraper_id": "abc"}, "ScreenScraper ID must be a positive"),
            ({"screenscraper_id": "-1"}, "ScreenScraper ID must be a positive"),
            ({"screenscraper_id": str(2**31)}, "ScreenScraper ID must be a positive"),
            ({"delete_images": "x"}, "Invalid image selection"),
        ],
    )
    def test_invalid_input_saves_nothing(self, client, game, data, error):
        response = self.post(
            client, game, description="New text", fetch_metadata_on_save="1", **data
        )

        assert response.status_code == 200
        assert "library/_game_edit_form.html" in [t.name for t in response.templates]
        assert any(error in message for message in response.context["errors"])
        assert not response.context.get("saved")
        game.refresh_from_db()
        assert game.description == ""
        assert not game.metadata_jobs.exists()

    def test_form_keeps_what_the_user_typed(self, client, game):
        response = self.post(
            client, game, name="Typed Name", description="Typed", screenscraper_id="x"
        )

        assert b'value="Typed Name"' in response.content
        assert b">Typed</textarea>" in response.content

    def test_case_insensitive_duplicate_is_refused(self, client, game, system):
        """Collections match games by name regardless of case."""
        Game.objects.create(name="Other Game", system=system)

        response = self.post(client, game, name="OTHER GAME")

        assert response.context["errors"] == [
            "A game with this name already exists in the selected system"
        ]

    def test_case_only_rename_is_allowed(self, client, game):
        self.post(client, game, name="TEST GAME")

        game.refresh_from_db()
        assert game.name == "TEST GAME"


class TestEditGameSaving:
    def post(self, client, game, files=None, **data):
        return client.post(
            reverse("library:edit_game", args=[game.pk]),
            {"name": game.name, "system": game.system.slug, **data, **(files or {})},
            HTTP_HX_REQUEST="true",
        )

    def test_description_edit_keeps_name_source(self, client, game):
        """Rescans and ScreenScraper may still improve a name not chosen by hand."""
        self.post(client, game, description="Better text")

        game.refresh_from_db()
        assert game.description == "Better text"
        assert game.name_source == Game.SOURCE_FILENAME

    def test_rename_marks_name_as_manual(self, client, game):
        self.post(client, game, name="My Name")

        game.refresh_from_db()
        assert (game.name, game.name_source) == ("My Name", Game.SOURCE_MANUAL)

    @pytest.mark.parametrize(
        "data", [{"description": "Mine now"}, {"screenscraper_id": "77"}, {}]
    )
    def test_any_edit_of_a_collection_placeholder_makes_it_manual(
        self, client, game, data
    ):
        """The hub's cleanup deletes collection placeholders; an edited one is the user's."""
        game.name_source = Game.SOURCE_COLLECTION
        game.save()

        self.post(client, game, **data)

        game.refresh_from_db()
        assert game.name_source == Game.SOURCE_MANUAL

    def test_refused_edit_keeps_the_collection_source(self, client, game):
        game.name_source = Game.SOURCE_COLLECTION
        game.save()

        self.post(client, game, name="  ")

        game.refresh_from_db()
        assert game.name_source == Game.SOURCE_COLLECTION

    def test_saved_edit_reloads_the_game_page(self, client, game):
        """The page behind the modal shows the new name, with a confirmation."""
        response = self.post(client, game, name="Fresh Name")

        url = reverse("library:game_detail", args=[game.pk])
        assert response.status_code == 200
        assert response["HX-Redirect"] == url
        page = client.get(url).content.decode()
        assert "<h1" in page and "Fresh Name</h1>" in page
        assert "Changes saved" in page

    def test_failed_image_upload_is_reported_on_the_reloaded_page(
        self, client, game, tmp_path, settings
    ):
        settings.IMAGE_STORAGE_PATH = str(tmp_path / "metadata")
        upload = SimpleUploadedFile("bad.png", b"not an image", content_type="image/png")

        response = self.post(client, game, files={"cover_image": upload})

        assert response["HX-Redirect"] == reverse("library:game_detail", args=[game.pk])
        page = client.get(response["HX-Redirect"]).content.decode()
        assert "Cover upload failed" in page

    def test_screenscraper_id_is_saved_and_cleared(self, client, game):
        self.post(client, game, screenscraper_id=" 1234 ")
        game.refresh_from_db()
        assert game.screenscraper_id == 1234

        self.post(client, game, screenscraper_id="")
        game.refresh_from_db()
        assert game.screenscraper_id is None

    def test_rename_moves_collection_entries_whatever_their_case(
        self, client, game, system
    ):
        collection = Collection.objects.create(slug="mine", name="Mine")
        entry = CollectionEntry.objects.create(
            collection=collection,
            game_name="TEST game",
            system_slug=system.slug,
            position=0,
        )

        self.post(client, game, name="Renamed Game")

        entry.refresh_from_db()
        assert entry.game_name == "Renamed Game"

    def test_rename_onto_an_entry_already_listed(self, client, game, system):
        """A collection listing both names keeps one entry, without a crash."""
        collection = Collection.objects.create(slug="mine", name="Mine")
        for position, name in enumerate(["Test Game", "renamed game"]):
            CollectionEntry.objects.create(
                collection=collection,
                game_name=name,
                system_slug=system.slug,
                position=position,
            )

        response = self.post(client, game, name="Renamed Game")

        assert response.status_code == 200
        assert list(collection.entries.values_list("game_name", flat=True)) == [
            "renamed game"
        ]

    def test_failed_save_keeps_collection_entries(self, client, game, system):
        """The rename and its collection entries change together or not at all."""
        collection = Collection.objects.create(slug="mine", name="Mine")
        entry = CollectionEntry.objects.create(
            collection=collection,
            game_name=game.name,
            system_slug=system.slug,
            position=0,
        )

        with (
            patch(
                "library.views.game.CollectionEntry.objects.filter",
                side_effect=RuntimeError("db error"),
            ),
            pytest.raises(RuntimeError),
        ):
            self.post(client, game, name="Renamed Game")

        game.refresh_from_db()
        entry.refresh_from_db()
        assert game.name == entry.game_name == "Test Game"

    def test_new_cover_replaces_the_old_one(
        self, client, game, tmp_path, settings, django_capture_on_commit_callbacks
    ):
        """Only the uploaded cover's file goes; a scanned one is the user's."""
        settings.IMAGE_STORAGE_PATH = str(tmp_path / "metadata")
        old_covers = [
            add_image(game, tmp_path / "downloaded.png", "downloaded"),
            add_image(game, tmp_path / "Test Game.png", "scanned"),
        ]
        screenshot = add_image(
            game, tmp_path / "shot.png", "downloaded", image_type="screenshot"
        )
        upload = SimpleUploadedFile(
            "new.png", create_test_image(10, 10), content_type="image/png"
        )

        with django_capture_on_commit_callbacks(execute=True):
            response = self.post(client, game, files={"cover_image": upload})

        assert response.status_code == 200
        [cover] = game.images.filter(image_type="cover")
        assert cover.source == "uploaded"
        assert game.images.filter(pk=screenshot.pk).exists()
        assert not Path(old_covers[0].file_path).exists()
        assert Path(old_covers[1].file_path).exists()

    def test_removed_images_keep_user_files(
        self, client, game, tmp_path, django_capture_on_commit_callbacks
    ):
        images = [
            add_image(game, tmp_path / "uploaded.png", "uploaded"),
            add_image(game, tmp_path / "scanned.png", "scanned"),
        ]

        with django_capture_on_commit_callbacks(execute=True):
            self.post(client, game, delete_images=[str(i.pk) for i in images])

        assert not game.images.exists()
        assert not Path(images[0].file_path).exists()
        assert Path(images[1].file_path).exists()

    def test_other_games_images_are_untouched(self, client, game, system, tmp_path):
        other = Game.objects.create(name="Other", system=system)
        image = add_image(other, tmp_path / "other.png", "downloaded")

        self.post(client, game, delete_images=[str(image.pk)])

        assert GameImage.objects.filter(pk=image.pk).exists()


class TestGameMergeSearchView:
    """Tests for game_search_for_merge view."""

    def test_search_returns_matching_games(self, client, game, system):
        """Test that search returns games matching query."""
        # Create additional games
        Game.objects.create(
            name="Another Test Game",
            system=system,
            name_source=Game.SOURCE_FILENAME,
        )
        response = client.get(
            reverse("library:game_merge_search", args=[game.pk]),
            {"q": "Another"},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == 200
        assert b"Another Test Game" in response.content

    def test_search_excludes_current_game(self, client, game, system):
        """Test that search excludes the current game from results."""
        response = client.get(
            reverse("library:game_merge_search", args=[game.pk]),
            {"q": "Test Game"},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == 200
        # Current game should not appear in results
        assert b"Test Game" not in response.content or b"No matching games found" in response.content

    def test_search_only_same_system(self, client, game, db):
        """Test that search only returns games from the same system."""
        other_system = System.objects.create(
            name="Other System",
            slug="other-system",
            extensions=[".bin"],
            folder_names=["other"],
        )
        Game.objects.create(
            name="Matching Game",
            system=other_system,
            name_source=Game.SOURCE_FILENAME,
        )
        response = client.get(
            reverse("library:game_merge_search", args=[game.pk]),
            {"q": "Matching"},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == 200
        # Game from different system should not appear
        assert b"Matching Game" not in response.content

    def test_search_minimum_query_length(self, client, game):
        """Test that search requires minimum 2 characters."""
        response = client.get(
            reverse("library:game_merge_search", args=[game.pk]),
            {"q": "A"},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == 200
        # Should return empty results
        assert b"No matching games found" in response.content

    def test_search_empty_query(self, client, game):
        """Test that empty query returns empty results."""
        response = client.get(
            reverse("library:game_merge_search", args=[game.pk]),
            {"q": ""},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == 200


class TestMergeGameView:
    """Tests for merge_game view."""

    def test_merge_requires_post(self, client, game):
        """Test that merge requires POST method."""
        response = client.get(reverse("library:merge_game", args=[game.pk]))
        assert response.status_code == 405

    def test_merge_success(self, client, game, system):
        """Test successful game merge."""
        target_game = Game.objects.create(
            name="Target Game",
            system=system,
            name_source=Game.SOURCE_FILENAME,
        )
        # Create a ROM set on the source game
        source_romset = ROMSet.objects.create(game=game, region="US")

        response = client.post(
            reverse("library:merge_game", args=[game.pk]),
            {"target_game_id": target_game.pk},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == 200
        assert response["HX-Redirect"] == reverse(
            "library:game_detail", args=[target_game.pk]
        )

        # Verify source game was deleted
        assert not Game.objects.filter(pk=game.pk).exists()
        # Verify ROM set was moved to target
        source_romset.refresh_from_db()
        assert source_romset.game == target_game

    def assert_refused(self, response, game, error: str) -> None:
        """A refused merge answers 200 so HTMX shows the error in the edit form."""
        assert response.status_code == 200
        assert "library/_game_edit_form.html" in [t.name for t in response.templates]
        assert any(error in message for message in response.context["errors"])
        assert error in response.content.decode()
        assert "HX-Redirect" not in response
        assert Game.objects.filter(pk=game.pk).exists()

    def test_merge_requires_target_game_id(self, client, game):
        """Test that merge requires target_game_id."""
        response = client.post(
            reverse("library:merge_game", args=[game.pk]),
            {},
            HTTP_HX_REQUEST="true",
        )
        self.assert_refused(response, game, "Target game is required")

    @pytest.mark.parametrize("target", ["abc", "1.5", "-3", str(2**70)])
    def test_merge_invalid_target(self, client, game, target):
        response = client.post(
            reverse("library:merge_game", args=[game.pk]),
            {"target_game_id": target},
            HTTP_HX_REQUEST="true",
        )
        self.assert_refused(response, game, "Invalid target game")

    def test_merge_target_not_found(self, client, game):
        """Test that merge fails if target game doesn't exist."""
        response = client.post(
            reverse("library:merge_game", args=[game.pk]),
            {"target_game_id": 99999},
            HTTP_HX_REQUEST="true",
        )
        self.assert_refused(response, game, "Target game not found")

    def test_merge_different_systems_fails(self, client, game, db):
        """Test that merge fails if games are from different systems."""
        other_system = System.objects.create(
            name="Other System",
            slug="other-system",
            extensions=[".bin"],
            folder_names=["other"],
        )
        target_game = Game.objects.create(
            name="Target Game",
            system=other_system,
            name_source=Game.SOURCE_FILENAME,
        )
        response = client.post(
            reverse("library:merge_game", args=[game.pk]),
            {"target_game_id": target_game.pk},
            HTTP_HX_REQUEST="true",
        )
        self.assert_refused(
            response, game, "Cannot merge games from different systems"
        )

    def test_merge_into_itself_fails(self, client, game):
        """Test that merge fails if trying to merge game into itself."""
        response = client.post(
            reverse("library:merge_game", args=[game.pk]),
            {"target_game_id": game.pk},
            HTTP_HX_REQUEST="true",
        )
        self.assert_refused(response, game, "Cannot merge a game into itself")

    def test_merge_source_not_found(self, client, db):
        """Test that merge fails if source game doesn't exist."""
        response = client.post(
            reverse("library:merge_game", args=[99999]),
            {"target_game_id": 1},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == 404


class _BadgeParser(HTMLParser):
    """Collect retro-badge spans from rendered HTML."""

    def __init__(self):
        super().__init__()
        self.badges = []
        self._current = None

    def handle_starttag(self, tag, attrs):
        if tag != "span":
            return
        attributes = dict(attrs)
        if "retro-badge" in attributes.get("class", "").split():
            self._current = {"attrs": attributes, "text": ""}

    def handle_data(self, data):
        if self._current is not None:
            self._current["text"] += data

    def handle_endtag(self, tag):
        if tag == "span" and self._current is not None:
            self.badges.append(self._current)
            self._current = None


class TestGameDetailReleaseTags:
    """Per-ROM release tags on the game detail page."""

    @pytest.fixture
    def tagged_game(self, game):
        verified_set = ROMSet.objects.create(game=game, region="USA")
        ROM.objects.create(
            rom_set=verified_set,
            file_path="/tmp/verified.bin",
            file_name="verified.bin",
            file_size=1024,
            tags=["!"],
        )
        trained_set = ROMSet.objects.create(game=game, region="Japan")
        ROM.objects.create(
            rom_set=trained_set,
            file_path="/tmp/trained.bin",
            file_name="trained.bin",
            file_size=1024,
            tags=["t +2", "unmapped-tag"],
        )
        return game

    def test_each_rom_renders_its_own_known_tag(self, client, tagged_game):
        response = client.get(
            reverse("library:game_detail", args=[tagged_game.pk])
        )

        assert response.status_code == 200
        content = response.content.decode()
        rows = re.findall(r"<tr\b.*?</tr>", content, re.S)

        verified_row = next(row for row in rows if "verified.bin" in row)
        trained_row = next(row for row in rows if "trained.bin" in row)

        assert "Verified good dump" in verified_row
        assert "2 trainers added" not in verified_row
        assert "2 trainers added" in trained_row
        assert "Verified good dump" not in trained_row

    def test_old_first_rom_tags_card_is_gone(self, client, tagged_game):
        response = client.get(
            reverse("library:game_detail", args=[tagged_game.pk])
        )

        assert b"<h3>Tags</h3>" not in response.content

    def test_known_badges_have_tooltip_and_accessible_name(
        self, client, tagged_game
    ):
        response = client.get(
            reverse("library:game_detail", args=[tagged_game.pk])
        )

        parser = _BadgeParser()
        parser.feed(response.content.decode())

        verified_badges = [b for b in parser.badges if b["text"] == "!"]
        trained_badges = [b for b in parser.badges if b["text"] == "t +2"]

        # Desktop and mobile render the same information.
        assert len(verified_badges) == 2
        assert len(trained_badges) == 2

        for badge in verified_badges:
            assert badge["attrs"]["title"] == "Verified good dump"
            assert badge["attrs"]["tabindex"] == "0"
            assert badge["attrs"]["aria-label"] == "!: Verified good dump"

        for badge in trained_badges:
            assert badge["attrs"]["title"] == "Trained: 2 trainers added"
            assert badge["attrs"]["tabindex"] == "0"
            assert (
                badge["attrs"]["aria-label"]
                == "t +2: Trained: 2 trainers added"
            )

    def test_unknown_tag_is_verbatim_without_tooltip(self, client, tagged_game):
        response = client.get(
            reverse("library:game_detail", args=[tagged_game.pk])
        )

        parser = _BadgeParser()
        parser.feed(response.content.decode())

        unknown_badges = [
            b for b in parser.badges if b["text"] == "unmapped-tag"
        ]
        assert len(unknown_badges) == 2
        for badge in unknown_badges:
            assert "title" not in badge["attrs"]
            assert "tabindex" not in badge["attrs"]
            assert "aria-label" not in badge["attrs"]

    def test_rendering_tags_adds_no_queries(self, client, tagged_game):
        roms = ROM.objects.filter(rom_set__game=tagged_game)
        roms.update(tags=[])
        url = reverse("library:game_detail", args=[tagged_game.pk])

        with CaptureQueriesContext(connection) as baseline:
            client.get(url)

        roms.update(tags=["t +2", "!"])
        with CaptureQueriesContext(connection) as with_tags:
            client.get(url)

        assert len(with_tags) == len(baseline)


class TestGameDetail:
    def test_mix_image_is_the_hero(self, client, game, tmp_path):
        """The mix shows box, screen and logo together: it wins over the cover."""
        add_image(game, tmp_path / "cover.png", "downloaded")
        mix = add_image(game, tmp_path / "mix.png", "downloaded", image_type="mix")

        response = client.get(reverse("library:game_detail", args=[game.pk]))

        assert response.context["hero_image"] == mix
        assert response.context["cover_image"].image_type == "cover"

    def test_cover_then_screenshot_are_fallbacks(self, client, game, tmp_path):
        shot = add_image(game, tmp_path / "s.png", "downloaded", image_type="screenshot")
        url = reverse("library:game_detail", args=[game.pk])
        assert client.get(url).context["hero_image"] == shot

        cover = add_image(game, tmp_path / "c.png", "downloaded")
        assert client.get(url).context["hero_image"] == cover

    def test_collections_listed_whatever_the_case(self, client, game, system):
        collection = Collection.objects.create(creator="me", slug="mine", name="Mine")
        CollectionEntry.objects.create(
            collection=collection,
            game_name="TEST GAME",
            system_slug=system.slug,
            position=0,
        )

        response = client.get(reverse("library:game_detail", args=[game.pk]))

        assert [e.collection for e in response.context["collection_entries"]] == [
            collection
        ]

    def test_query_count_does_not_grow_with_genres(self, client, game):
        from library.models import Genre

        url = reverse("library:game_detail", args=[game.pk])

        def add_genres(names: list[str]) -> None:
            for name in names:
                parent = Genre.objects.create(name=name, slug=name.lower())
                child = Genre.objects.create(
                    name=f"{name} / Sub", slug=f"{name.lower()}-sub", parent=parent
                )
                game.genres.add(child)

        add_genres(["Action"])
        with CaptureQueriesContext(connection) as few:
            client.get(url)
        add_genres(["Puzzle", "Racing", "Sports"])
        with CaptureQueriesContext(connection) as many:
            client.get(url)

        assert len(many) == len(few)
