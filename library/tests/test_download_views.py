"""Download, preview and file serving views: errors, ROMSet choice, validation."""

import json
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from library.models import ROM, DownloadJob, Game, GameImage, ROMSet, System
from romcollections.models import Collection, CollectionEntry

pytestmark = pytest.mark.django_db

JSON_ENDPOINTS = ["start_multi_download", "selection_size", "preview_games"]


@pytest.fixture
def system():
    return System.objects.create(
        name="Download Test", slug="download-test", extensions=[], folder_names=[]
    )


def make_game(system: System, name: str, files: int = 1, region: str = "USA") -> Game:
    """Create a game whose only ROMSet, its default, holds `files` ROMs."""
    game = Game.objects.create(name=name, system=system)
    game.default_rom_set = add_romset(game, files, region)
    game.save()
    return game


def add_romset(game: Game, files: int, region: str) -> ROMSet:
    rom_set = ROMSet.objects.create(game=game, region=region)
    for disc in range(1, files + 1):
        name = f"{game.name} ({region}) (Disc {disc}).bin"
        ROM.objects.create(
            rom_set=rom_set,
            file_path=f"/roms/{name}",
            file_name=name,
            file_size=100,
            disc=disc,
        )
    return rom_set


def post_json(client, url: str, body) -> object:
    return client.post(url, json.dumps(body), content_type="application/json")


def endpoint_url(name: str, system: System) -> str:
    args = [system.slug] if name == "start_multi_download" else []
    return reverse(f"library:{name}", args=args)


class TestRomsetDownload:
    def test_job_remembers_the_chosen_romset(self, client, system):
        """The worker must bundle the ROMSet picked, not the game's default."""
        game = make_game(system, "Two Disc Game")
        japan = add_romset(game, files=2, region="Japan")

        with patch("library.views.download.create_download_bundle") as task:
            task.configure.return_value.defer.return_value = 1
            response = client.post(
                reverse("library:start_romset_download", args=[japan.pk])
            )

        job = DownloadJob.objects.get(pk=response.json()["job_id"])
        assert job.rom_set == japan
        assert job.task_id == "1"

    def test_empty_romset_error_is_json(self, client, system):
        game = Game.objects.create(name="Empty", system=system)
        rom_set = ROMSet.objects.create(game=game)

        response = client.post(
            reverse("library:start_romset_download", args=[rom_set.pk])
        )

        assert response.status_code == 404
        assert response.json() == {"error": "No available ROMs"}

    @pytest.mark.parametrize("endpoint", ["romset", "games"])
    def test_failed_enqueue_leaves_no_job(self, client, system, endpoint):
        """A job without a task would show as pending forever."""
        games = [make_game(system, name, files=2) for name in ("One", "Two")]
        if endpoint == "romset":
            url = reverse(
                "library:start_romset_download", args=[games[0].default_rom_set_id]
            )
        else:
            url = endpoint_url("start_multi_download", system)

        with (
            patch(
                "library.views.download.enqueue_job", side_effect=RuntimeError("down")
            ),
            pytest.raises(RuntimeError),
        ):
            post_json(client, url, {"game_ids": [g.pk for g in games]})

        assert not DownloadJob.objects.exists()

    def test_game_download_skips_empty_default_romset(self, client, system, tmp_path):
        """A default ROMSet that lost its ROMs must not hide the others."""
        game = make_game(system, "Survivor")
        rom = game.default_rom_set.roms.get()
        rom_file = tmp_path / rom.file_name
        rom_file.write_bytes(b"rom data")
        ROM.objects.filter(pk=rom.pk).update(file_path=str(rom_file))
        Game.objects.filter(pk=game.pk).update(
            default_rom_set=ROMSet.objects.create(game=game, region="Europe")
        )

        response = client.get(reverse("library:download_game", args=[game.pk]))

        assert response.status_code == 200
        assert b"".join(response.streaming_content) == b"rom data"


class TestMissingFiles:
    """Files gone from disk answer 404, never 500."""

    @pytest.mark.parametrize("exists_as", ["missing", "directory"])
    def test_image(self, client, system, tmp_path, exists_as):
        path = tmp_path / "cover.png"
        if exists_as == "directory":  # open() raises an OSError other than missing
            path.mkdir()
        image = GameImage.objects.create(
            game=Game.objects.create(name="Game", system=system),
            file_path=str(path),
            file_name=path.name,
        )

        response = client.get(reverse("library:serve_image", args=[image.pk]))

        assert response.status_code == 404

    @pytest.mark.parametrize("exists_as", ["missing", "directory"])
    def test_loose_rom(self, client, system, tmp_path, exists_as):
        path = tmp_path / "game.bin"
        if exists_as == "directory":
            path.mkdir()
        rom = make_game(system, "Game").default_rom_set.roms.get()
        ROM.objects.filter(pk=rom.pk).update(file_path=str(path))

        response = client.get(reverse("library:download_rom", args=[rom.pk]))

        assert response.status_code == 404

    def test_rom_in_corrupt_archive(self, client, system, tmp_path):
        archive = tmp_path / "games.zip"
        archive.write_bytes(b"not a zip")
        rom = make_game(system, "Game").default_rom_set.roms.get()
        ROM.objects.filter(pk=rom.pk).update(
            archive_path=str(archive), path_in_archive="game.bin"
        )

        response = client.get(
            reverse("library:download_rom", args=[rom.pk]), {"mode": "extract"}
        )

        assert response.status_code == 404

    def test_extracted_rom_is_served_and_cleaned_up(self, client, system, tmp_path):
        archive = tmp_path / "games.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("game.bin", b"rom data")
        rom = make_game(system, "Game").default_rom_set.roms.get()
        ROM.objects.filter(pk=rom.pk).update(
            archive_path=str(archive), path_in_archive="game.bin"
        )

        response = client.get(
            reverse("library:download_rom", args=[rom.pk]), {"mode": "extract"}
        )

        assert b"".join(response.streaming_content) == b"rom data"
        response.close()
        assert not Path(response.temp_path).exists()


class TestJsonValidation:
    @pytest.mark.parametrize("endpoint", JSON_ENDPOINTS)
    @pytest.mark.parametrize("body", ["nope", "[1, 2]", '"text"', "null", b"\xff"])
    def test_body_must_be_an_object(self, client, system, endpoint, body):
        response = client.post(
            endpoint_url(endpoint, system), body, content_type="application/json"
        )

        assert response.status_code == 400
        assert response.json()["error"]

    @pytest.mark.parametrize("endpoint", JSON_ENDPOINTS)
    @pytest.mark.parametrize(
        "ids", ["12", 5, {"a": 1}, ["x"], [None], [[1]], [True], [1.5], [2**70]]
    )
    def test_ids_must_be_integers(self, client, system, endpoint, ids):
        response = post_json(
            client,
            endpoint_url(endpoint, system),
            {"game_ids": ids, "ids": ids, "item_type": "game"},
        )

        assert response.status_code == 400
        assert response.json()["error"]

    def test_numeric_string_ids_are_accepted(self, client, system):
        """Checkbox IDs reach the JS as strings."""
        game = make_game(system, "Game")

        response = post_json(
            client,
            endpoint_url("start_multi_download", system),
            {"game_ids": [str(game.pk)]},
        )

        assert response.json() == {
            "redirect_url": reverse("library:download_game", args=[game.pk])
        }

    @pytest.mark.parametrize(
        "game_ids, message",
        [([], "No games selected"), ([999999], "No valid games found")],
    )
    def test_nothing_to_download(self, client, system, game_ids, message):
        response = post_json(
            client, endpoint_url("start_multi_download", system), {"game_ids": game_ids}
        )

        assert response.status_code == 400
        assert response.json() == {"error": message}

    def test_device_id_must_be_an_integer(self, client, system):
        games = [make_game(system, name) for name in ("One", "Two")]

        response = post_json(
            client,
            endpoint_url("start_multi_download", system),
            {"game_ids": [g.pk for g in games], "device_id": "abc"},
        )

        assert response.status_code == 400
        assert not DownloadJob.objects.exists()


class TestPreviewGames:
    def make_collection(self, creator: str, games: list[Game]) -> Collection:
        collection = Collection.objects.create(
            creator=creator, slug="favorites-mix", name=f"{creator}'s mix"
        )
        for position, game in enumerate(games):
            CollectionEntry.objects.create(
                collection=collection,
                game_name=game.name.upper(),  # Matching ignores case
                system_slug=game.system.slug,
                position=position,
            )
        return collection

    def preview(self, client, collection: Collection):
        return post_json(
            client,
            reverse("library:preview_games"),
            {
                "collection_creator": collection.creator,
                "collection_slug": collection.slug,
            },
        )

    def test_same_slug_from_two_creators(self, client, system):
        """Slugs are unique per creator only."""
        mine = self.make_collection("me", [make_game(system, "My Game")])
        self.make_collection("you", [make_game(system, "Your Game")])

        response = self.preview(client, mine)

        assert response.status_code == 200
        assert [g.name for g in response.context["games"]] == ["My Game"]

    def test_games_without_roms_are_left_out(self, client, system):
        games = [
            make_game(system, "Zelda"),
            Game.objects.create(name="Placeholder", system=system),
            make_game(system, "Asteroids"),
        ]

        response = self.preview(client, self.make_collection("me", games))

        # In collection order
        assert [g.name for g in response.context["games"]] == ["Zelda", "Asteroids"]

    def test_query_count_does_not_grow_with_entries(self, client, system):
        small = self.make_collection("me", [make_game(system, "Only")])
        large = self.make_collection(
            "you", [make_game(system, f"Game {i}") for i in range(10)]
        )

        counts = []
        for collection in (small, large):
            with CaptureQueriesContext(connection) as queries:
                assert self.preview(client, collection).status_code == 200
            counts.append(len(queries))

        assert counts[0] == counts[1]
