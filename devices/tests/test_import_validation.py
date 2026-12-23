"""Malformed device imports must fail before overwriting working settings."""

import json

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from devices.models import Device
from devices.serializers import ImportError, import_device, validate_import_data


def device_data():
    return {
        "romhoard_device": {"version": "3.0"},
        "device": {"slug": "handheld", "name": "Handheld"},
    }


@pytest.mark.parametrize("value", [None, [], "slug name", 1])
def test_device_must_be_an_object(value):
    data = device_data()
    data["device"] = value
    with pytest.raises(ImportError, match="must be an object"):
        validate_import_data(data)


@pytest.mark.parametrize(
    "field,value",
    [
        ("slug", "../bad"),
        ("name", None),
        ("system_paths", []),
        ("system_paths", {"gba": None}),
        ("system_paths", {"gba": {"folder": 42}}),
        ("system_paths", {"gba": {"game_folders": "yes"}}),
        ("has_wifi", "false"),
        ("image_max_width", -1),
        ("image_max_width", True),
        ("image_type", "invalid"),
    ],
)
def test_device_rejects_invalid_settings(field, value):
    data = device_data()
    data["device"][field] = value
    with pytest.raises(ImportError):
        validate_import_data(data)


@pytest.mark.django_db
def test_invalid_overwrite_keeps_device_configuration():
    original = import_device(device_data())
    data = device_data()
    data["device"].update(name="Replacement", system_paths=["invalid"])
    with pytest.raises(ImportError):
        import_device(data, overwrite=True)
    original.refresh_from_db()
    assert original.name == "Handheld"
    assert original.system_paths == {}


@pytest.mark.django_db
def test_zero_image_width_still_means_no_resize():
    data = device_data()
    data["device"]["image_max_width"] = 0
    assert import_device(data).image_max_width == 0


@pytest.mark.django_db
def test_invalid_utf8_upload_returns_import_error(client):
    upload = SimpleUploadedFile(
        "device.json", b"\xff\xfe", content_type="application/json"
    )
    response = client.post(reverse("devices:import_device"), {"file": upload})
    assert response.status_code == 200
    assert "Invalid JSON file" in response.content.decode()
    assert not Device.objects.filter(slug="handheld").exists()


@pytest.mark.parametrize("reserved_slug", ["presets", "import"])
def test_import_rejects_reserved_slugs(reserved_slug):
    """Reserved route slugs like 'presets' and 'import' must be rejected on import."""
    data = device_data()
    data["device"]["slug"] = reserved_slug
    with pytest.raises(ImportError, match="reserved"):
        validate_import_data(data)


@pytest.mark.parametrize(
    "field,value",
    [
        ("root_path", "../escape"),
        ("root_path", "Roms\\GBA"),
        ("root_path", "Roms/\nBad"),
        ("system_paths", {"gba": {"folder": "GB\x00A"}}),
        ("system_paths", {"gba": {"folder": "../escape"}}),
        ("system_paths", {"gba": "a\\b"}),
        ("image_path_template", "{unknown}/{romname}.png"),
        ("image_path_template", "{romname:9999999}.png"),
        ("image_path_template", "{root_path}/../{romname}.png"),
        ("image_path_template", "{root_path}\\{romname}.png"),
    ],
)
def test_import_rejects_unsafe_paths_and_templates(field, value):
    """Import uses the shared validator for recursive NUL, traversal, and templates."""
    data = device_data()
    data["device"][field] = value
    with pytest.raises(ImportError):
        validate_import_data(data)


@pytest.mark.django_db
def test_import_accepts_mix_image_type():
    """Imported devices with image_type='mix' are accepted."""
    data = device_data()
    data["device"].update(
        include_images=True,
        image_type="mix",
        image_path_template="{root_path}/{system}/images/{romname}-image.png",
    )
    device = import_device(data)
    assert device.image_type == Device.IMAGE_TYPE_MIX


@pytest.mark.django_db
def test_import_overwrite_with_has_wifi_false_clears_transfer_fields():
    """Overwriting an existing WiFi device with has_wifi=False clears transfer_* fields."""
    existing = Device.objects.create(
        name="Old",
        slug="handheld",
        has_wifi=True,
        transfer_type=Device.TRANSFER_SFTP,
        transfer_host="10.0.0.5",
        transfer_port=2222,
        transfer_user="retro",
        transfer_password="secret",
        transfer_anonymous=True,
        transfer_path_prefix="/mnt/SDCARD",
    )
    data = device_data()
    data["device"]["has_wifi"] = False
    import_device(data, overwrite=True)

    existing.refresh_from_db()
    assert existing.has_wifi is False
    assert existing.transfer_type == ""
    assert existing.transfer_host == ""
    assert existing.transfer_port is None
    assert existing.transfer_user == ""
    assert existing.transfer_password == ""
    assert existing.transfer_anonymous is False
    assert existing.transfer_path_prefix == ""
    assert existing.has_transfer_config is False


@pytest.mark.django_db
def test_import_file_upload_enforces_max_json_size(client):
    """Uploaded JSON files larger than MAX_JSON_SIZE_BYTES (1 MB) are rejected."""
    from romhoard.url_fetch import MAX_JSON_SIZE_BYTES

    oversized = SimpleUploadedFile(
        "huge.json",
        b" " * (MAX_JSON_SIZE_BYTES + 1),
        content_type="application/json",
    )
    response = client.post(reverse("devices:import_device"), {"file": oversized})
    assert response.status_code == 200
    assert "too large" in response.content.decode().lower()


def _upload(client, device: dict):
    """POST ``device`` as an uploaded export file; JSON escapes keep lone surrogates."""
    body = {"romhoard_device": {"version": "3.0"}, "device": device}
    upload = SimpleUploadedFile("device.json", json.dumps(body).encode())
    return client.post(reverse("devices:import_device"), {"file": upload})


@pytest.mark.django_db
@pytest.mark.parametrize(
    "device",
    [
        {"slug": "handheld", "name": "\ud800"},
        {"slug": "handheld", "name": "ok", "root_path": "\ud800"},
        {
            "slug": "handheld",
            "name": "ok",
            "system_paths": {"gba": {"folder": "\udfff"}},
        },
        {"slug": "handheld", "name": "ok", "system_paths": {"\ud800": {"folder": "a"}}},
        {"slug": "handheld", "name": "ok", "\ud800": "\ud800"},
    ],
)
def test_import_rejects_lone_surrogates(client, device):
    """Text PostgreSQL cannot store is a validation error, not a server error."""
    response = _upload(client, device)
    assert response.status_code == 200
    assert "valid Unicode" in response.content.decode()
    assert not Device.objects.exists()


@pytest.mark.django_db
def test_import_rejects_template_that_renders_dotdot(client):
    response = _upload(
        client,
        {
            "slug": "handheld",
            "name": "ok",
            "include_images": True,
            "system_paths": {"gba": {"folder": "."}},
            "image_path_template": "{system}./x/{romname}.png",
        },
    )
    assert response.status_code == 200
    assert "leaves its folder" in response.content.decode()
    assert not Device.objects.exists()
