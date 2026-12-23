"""Library send endpoint: request validation, queries and atomic queueing."""

import json
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from devices.models import Device
from library.models import ROM, Game, ROMSet, SendJob, System

pytestmark = pytest.mark.django_db


@pytest.fixture
def system() -> System:
    return System.objects.create(
        name="Send Test", slug="send-test", extensions=[], folder_names=[]
    )


@pytest.fixture
def device() -> Device:
    return Device.objects.create(
        name="Handheld",
        slug="handheld",
        transfer_type=Device.TRANSFER_FTP,
        transfer_host="192.168.1.50",
    )


def make_games(system: System, count: int, start: int = 0) -> list[Game]:
    games = []
    for i in range(start, start + count):
        game = Game.objects.create(name=f"Game {i}", system=system)
        game.default_rom_set = ROMSet.objects.create(game=game)
        game.save()
        for disc in (1, 2):
            ROM.objects.create(
                rom_set=game.default_rom_set,
                file_path=f"/roms/{i}-{disc}.bin",
                file_name=f"{i}-{disc}.bin",
                file_size=1,
                disc=disc,
            )
        games.append(game)
    return games


def send(client, system: System, body):
    return client.post(
        reverse("library:start_send", args=[system.slug]),
        body if isinstance(body, str) else json.dumps(body),
        content_type="application/json",
    )


@pytest.mark.parametrize("body", ["[]", '"text"', "null", "3"])
def test_body_must_be_an_object(client, system, body):
    response = send(client, system, body)

    assert response.status_code == 400
    assert response.json() == {"error": "Expected a JSON object"}


@pytest.mark.parametrize("field", ["game_ids", "rom_ids"])
@pytest.mark.parametrize("ids", ["1", 7, [None], ["x"], [True], [2**70]])
def test_ids_must_be_integers(client, system, device, field, ids):
    response = send(client, system, {"device_id": device.pk, field: ids})

    assert response.status_code == 400
    assert "Invalid" in response.json()["error"]
    assert not SendJob.objects.exists()


def test_counts_every_rom(client, system, device):
    games = make_games(system, 2)

    with patch("library.views.send.enqueue_job") as enqueue:
        response = send(
            client, system, {"device_id": device.pk, "game_ids": [g.pk for g in games]}
        )

    job = SendJob.objects.get(pk=response.json()["job_id"])
    assert job.files_total == 4  # Two discs per game
    assert sorted(job.game_ids) == sorted(g.pk for g in games)
    enqueue.assert_called_once()


def test_query_count_does_not_grow_with_games(client, system, device):
    def queries_for(games: list[Game]) -> int:
        with (
            patch("library.views.send.enqueue_job"),
            CaptureQueriesContext(connection) as queries,
        ):
            response = send(
                client,
                system,
                {"device_id": device.pk, "game_ids": [g.pk for g in games]},
            )
        assert response.status_code == 200
        return len(queries)

    assert queries_for(make_games(system, 2)) == queries_for(
        make_games(system, 10, start=2)
    )


def test_failed_enqueue_leaves_no_job(client, system, device):
    games = make_games(system, 1)

    with (
        patch("library.views.send.enqueue_job", side_effect=RuntimeError("down")),
        pytest.raises(RuntimeError),
    ):
        send(client, system, {"device_id": device.pk, "game_ids": [games[0].pk]})

    assert not SendJob.objects.exists()
