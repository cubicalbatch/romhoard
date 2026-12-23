"""The three send endpoints save the send modal's transfer settings alike.

Library sends, collection sends and multi-collection sends all receive the
same payload from ``downloadManager.startSend`` and must persist every field
of it, and answer errors as JSON (the JS reads ``data.error``).
"""

import json
from unittest.mock import patch

import pytest
from django.urls import reverse

from devices.models import Device
from library.models import ROM, Game, ROMSet, SendJob, System
from romcollections.models import Collection, CollectionEntry

ENDPOINTS = ["start_send", "send_collection", "send_multi_collections"]


@pytest.fixture
def library(db):
    """A game with one ROM, listed in a collection."""
    system, _ = System.objects.get_or_create(
        slug="snes",
        defaults={
            "name": "Super Nintendo",
            "extensions": [".sfc"],
            "folder_names": ["SNES"],
        },
    )
    game = Game.objects.create(name="Super Mario World", system=system)
    rom_set = ROMSet.objects.create(game=game, region="USA")
    ROM.objects.create(
        rom_set=rom_set,
        file_path="/roms/snes/Super Mario World.sfc",
        file_name="Super Mario World.sfc",
        file_size=512 * 1024,
    )
    collection = Collection.objects.create(
        creator="local", slug="platformers", name="Platformers"
    )
    CollectionEntry.objects.create(
        collection=collection,
        game_name=game.name,
        system_slug=system.slug,
        position=0,
    )
    return {"system": system, "game": game, "collection": collection}


def _request(endpoint: str, library: dict) -> tuple[str, dict, str]:
    """URL, endpoint-specific body, and where that view enqueues the job."""
    collection = library["collection"]
    if endpoint == "start_send":
        return (
            reverse("library:start_send", kwargs={"slug": library["system"].slug}),
            {"game_ids": [library["game"].pk]},
            "library.views.send.enqueue_job",
        )
    if endpoint == "send_collection":
        return (
            reverse(
                "romcollections:send_collection",
                args=[collection.creator, collection.slug],
            ),
            {},
            "romcollections.views.enqueue_job",
        )
    return (
        reverse("romcollections:send_multi_collections"),
        {"collection_ids": [collection.pk]},
        "romcollections.views.enqueue_job",
    )


def _modal_payload(**overrides) -> dict:
    """What ``transferConfig.getPayload()`` posts."""
    return {
        "transfer_type": "ftp",
        "transfer_host": "192.168.1.50",
        "transfer_port": "2121",
        "transfer_user": "retro",
        "transfer_password": "s3cret",
        "transfer_anonymous": False,
        "transfer_path_prefix": "/mnt/SDCARD",
        **overrides,
    }


def _post(client, url: str, body: dict | str):
    data = body if isinstance(body, str) else json.dumps(body)
    return client.post(url, data=data, content_type="application/json")


@pytest.fixture
def anonymous_device(db):
    return Device.objects.create(
        name="Anon FTP",
        slug="anon-ftp",
        transfer_type=Device.TRANSFER_FTP,
        transfer_host="192.168.1.50",
        transfer_anonymous=True,
    )


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_send_saves_every_modal_field(client, library, anonymous_device, endpoint):
    """Unchecking Anonymous and entering credentials sticks, as does the prefix."""
    url, body, enqueue = _request(endpoint, library)
    with patch(enqueue) as enqueue_job:
        response = _post(
            client, url, {"device_id": anonymous_device.pk, **_modal_payload(), **body}
        )

    assert response.status_code == 200, response.content
    assert SendJob.objects.filter(pk=response.json()["job_id"]).exists()
    enqueue_job.assert_called_once()
    device = Device.objects.get(pk=anonymous_device.pk)
    assert device.transfer_anonymous is False
    assert device.transfer_user == "retro"
    assert device.transfer_password == "s3cret"
    assert device.transfer_path_prefix == "/mnt/SDCARD"
    assert device.transfer_port == 2121
    assert device.transfer_type == Device.TRANSFER_FTP


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_send_can_switch_device_to_anonymous(client, library, endpoint):
    device = Device.objects.create(
        name="FTP",
        slug="ftp",
        transfer_type=Device.TRANSFER_FTP,
        transfer_host="192.168.1.50",
        transfer_user="retro",
        transfer_password="s3cret",
    )
    url, body, enqueue = _request(endpoint, library)
    with patch(enqueue):
        response = _post(
            client,
            url,
            {"device_id": device.pk, **_modal_payload(transfer_anonymous=True), **body},
        )

    assert response.status_code == 200, response.content
    device.refresh_from_db()
    assert device.transfer_anonymous is True


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_send_blank_password_keeps_stored_one(client, library, endpoint):
    device = Device.objects.create(
        name="SFTP",
        slug="sftp",
        transfer_type=Device.TRANSFER_SFTP,
        transfer_host="192.168.1.50",
        transfer_user="retro",
        transfer_password="keep-me",
    )
    payload = _modal_payload(
        transfer_type="sftp", transfer_password="", transfer_path_prefix=""
    )
    url, body, enqueue = _request(endpoint, library)
    with patch(enqueue):
        response = _post(client, url, {"device_id": device.pk, **payload, **body})

    assert response.status_code == 200, response.content
    device.refresh_from_db()
    assert device.transfer_password == "keep-me"
    assert device.transfer_type == Device.TRANSFER_SFTP
    assert device.transfer_path_prefix == ""


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_send_without_transfer_fields_keeps_stored_settings(client, library, endpoint):
    device = Device.objects.create(
        name="SFTP",
        slug="sftp",
        transfer_type=Device.TRANSFER_SFTP,
        transfer_host="192.168.1.50",
        transfer_user="retro",
        transfer_password="s3cret",
        transfer_path_prefix="/mnt/SDCARD",
    )
    url, body, enqueue = _request(endpoint, library)
    with patch(enqueue):
        response = _post(client, url, {"device_id": device.pk, **body})

    assert response.status_code == 200, response.content
    device.refresh_from_db()
    assert device.transfer_type == Device.TRANSFER_SFTP
    assert device.transfer_user == "retro"
    assert device.transfer_password == "s3cret"
    assert device.transfer_path_prefix == "/mnt/SDCARD"


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize(
    "case,message",
    [
        ("invalid_json", "Invalid JSON"),
        ("no_device", "Device not selected"),
        ("invalid_device_id", "Invalid device ID"),
        ("unknown_device", "Device not found"),
        ("no_wifi", "Device does not have WiFi"),
        ("no_transfer_config", "Device has no transfer configuration"),
        ("bad_port", "Invalid port number"),
        ("port_out_of_range", "Port must be between 1 and 65535"),
        ("bad_protocol", "Invalid transfer protocol"),
    ],
)
def test_send_errors_are_json(client, library, endpoint, case, message):
    device = Device.objects.create(
        name="Handheld",
        slug="handheld",
        has_wifi=case != "no_wifi",
        transfer_type=Device.TRANSFER_FTP,
        transfer_host="" if case == "no_transfer_config" else "192.168.1.50",
    )
    url, body, enqueue = _request(endpoint, library)
    payload: dict | str = {"device_id": device.pk, **body}
    if case == "invalid_json":
        payload = "not json"
    elif case == "no_device":
        del payload["device_id"]
    elif case == "invalid_device_id":
        payload["device_id"] = "abc"
    elif case == "unknown_device":
        payload["device_id"] = device.pk + 1000
    elif case == "bad_port":
        payload.update(_modal_payload(transfer_port="21a"))
    elif case == "port_out_of_range":
        payload.update(_modal_payload(transfer_port="70000"))
    elif case == "bad_protocol":
        payload.update(_modal_payload(transfer_type="smb"))

    with patch(enqueue) as enqueue_job:
        response = _post(client, url, payload)

    assert response.status_code in (400, 404)
    assert response.json() == {"error": message}
    enqueue_job.assert_not_called()


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_rejected_send_leaves_stored_settings_alone(client, library, endpoint):
    """Settings that cannot work (no host) are reported, not saved."""
    device = Device.objects.create(
        name="SFTP",
        slug="sftp",
        transfer_type=Device.TRANSFER_SFTP,
        transfer_host="192.168.1.50",
        transfer_user="retro",
    )
    url, body, enqueue = _request(endpoint, library)
    with patch(enqueue):
        response = _post(
            client,
            url,
            {"device_id": device.pk, **_modal_payload(transfer_host=""), **body},
        )

    assert response.status_code == 400
    assert response.json() == {"error": "Device has no transfer configuration"}
    device.refresh_from_db()
    assert device.transfer_host == "192.168.1.50"
    assert device.transfer_type == Device.TRANSFER_SFTP


@pytest.mark.parametrize(
    "endpoint,message",
    [
        ("start_send", "No valid games selected"),
        ("send_collection", "No matched games to send"),
        ("send_multi_collections", "No matched games to send"),
    ],
)
def test_send_nothing_to_send_is_json(client, library, endpoint, message):
    device = Device.objects.create(
        name="FTP",
        slug="ftp",
        transfer_type=Device.TRANSFER_FTP,
        transfer_host="192.168.1.50",
    )
    # Build the request first: it holds the game's ID, which delete() clears
    url, body, enqueue = _request(endpoint, library)
    library["game"].delete()
    with patch(enqueue):
        response = _post(client, url, {"device_id": device.pk, **body})

    assert response.status_code == 400
    assert response.json() == {"error": message}


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_send_without_rom_files_is_json(client, library, endpoint):
    device = Device.objects.create(
        name="FTP",
        slug="ftp",
        transfer_type=Device.TRANSFER_FTP,
        transfer_host="192.168.1.50",
    )
    ROM.objects.all().delete()
    url, body, enqueue = _request(endpoint, library)
    with patch(enqueue):
        response = _post(client, url, {"device_id": device.pk, **body})

    assert response.status_code == 400
    assert response.json() == {"error": "No ROM files to upload"}
