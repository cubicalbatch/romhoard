"""Tests for devices app views."""

import json
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.urls import resolve, reverse
from devices.models import Device


@pytest.mark.django_db
def test_device_transfer_config(client):
    """Test that the transfer config form is pre-filled with existing device data."""
    device = Device.objects.create(
        name="Miyoo Mini",
        slug="miyoo-mini",
        root_path="Roms/",
        transfer_type=Device.TRANSFER_SFTP,
        transfer_host="192.168.1.100",
        transfer_port=22,
        transfer_user="user",
        transfer_password="password123",
    )

    # Request the transfer config form
    url = reverse("devices:device_transfer_config", kwargs={"device_id": device.pk})
    response = client.get(url)

    assert response.status_code == 200

    # Check that form is pre-filled with existing values
    content = response.content.decode()
    assert 'name="transfer_type"' in content
    assert "192.168.1.100" in content
    assert 'name="transfer_port"' in content
    assert 'name="transfer_user"' in content
    assert 'name="transfer_password"' in content


@pytest.mark.django_db
def test_device_transfer_config_empty(client):
    """Test that the transfer config form works with no existing config."""
    device = Device.objects.create(name="Miyoo Mini", slug="miyoo-mini")

    # Request the transfer config form
    url = reverse("devices:device_transfer_config", kwargs={"device_id": device.pk})
    response = client.get(url)

    assert response.status_code == 200
    content = response.content.decode()

    # Check that form fields exist but are empty/default
    assert 'name="transfer_type"' in content
    assert 'name="transfer_host"' in content
    assert 'name="transfer_port"' in content
    assert 'name="transfer_user"' in content
    assert 'name="transfer_password"' in content


@pytest.mark.django_db
def test_device_transfer_config_not_found(client):
    """Test that non-existent device returns 404."""
    url = reverse("devices:device_transfer_config", kwargs={"device_id": 99999})
    response = client.get(url)
    assert response.status_code == 404


@pytest.mark.django_db
def test_device_create(client):
    """Test creating a device."""
    url = reverse("devices:device_create")
    response = client.post(
        url,
        {
            "name": "New Device",
            "description": "Test device",
            "root_path": "Roms/",
        },
    )

    # Should redirect to device list page
    assert response.status_code == 302
    assert response.url == reverse("devices:device_list")

    # Verify device was created
    device = Device.objects.get(slug="new-device")
    assert device.name == "New Device"
    assert device.root_path == "Roms/"


LONG_DEVICE_NAME = (
    "Anbernic RG35XX Plus running the latest muOS build with a 256 GB card"
)
DEVICE_SLUG_MAX = Device._meta.get_field("slug").max_length


def _create_device(client, name):
    """Create a device through the form and check every page that links to it."""
    response = client.post(
        reverse("devices:device_create"), {"name": name, "root_path": "Roms/"}
    )
    assert response.status_code == 302
    assert response.url == reverse("devices:device_list")
    device = Device.objects.get(name=name)
    assert 0 < len(device.slug) <= DEVICE_SLUG_MAX
    assert client.get(response.url).status_code == 200
    edit_url = reverse("devices:device_edit", kwargs={"slug": device.slug})
    assert client.get(edit_url).status_code == 200
    return device


@pytest.mark.django_db
def test_device_create_long_name_truncates_slug(client):
    device = _create_device(client, LONG_DEVICE_NAME)
    assert device.slug == "anbernic-rg35xx-plus-running-the-latest-muos-build"


@pytest.mark.django_db
@pytest.mark.parametrize("name", ["ミヨミニ", "★★★", "🎮 🕹️"])
def test_device_create_name_without_ascii_falls_back(client, name):
    assert _create_device(client, name).slug == "device"


@pytest.mark.django_db
def test_device_create_fallback_slugs_are_unique(client):
    first = _create_device(client, "ミヨミニ")
    second = _create_device(client, "★★★")
    assert (first.slug, second.slug) == ("device", "device-1")


@pytest.mark.django_db
def test_device_create_counter_suffix_fits_at_max_length(client):
    Device.objects.create(name="Existing", slug="a" * 50)
    assert _create_device(client, "a" * 60).slug == "a" * 48 + "-1"


@pytest.mark.django_db
def test_device_create_repeated_long_names_stay_unique_and_short(client):
    slugs = {_create_device(client, f"{LONG_DEVICE_NAME} {i}").slug for i in range(11)}
    assert len(slugs) == 11
    assert "anbernic-rg35xx-plus-running-the-latest-muos-bu-10" in slugs


@pytest.mark.django_db
@pytest.mark.parametrize(
    "name,slug",
    [("Presets", "presets-1"), ("Import", "import-1"), ("New", "new")],
)
def test_device_named_like_static_route_keeps_working_links(client, name, slug):
    """``presets/<slug>/`` would capture ``presets/edit/`` before the device route."""
    device = _create_device(client, name)
    assert device.slug == slug
    for view in (
        "devices:device_edit",
        "devices:device_delete",
        "devices:export_device",
    ):
        url = reverse(view, kwargs={"slug": device.slug})
        assert resolve(url).view_name == view


@pytest.mark.django_db
def test_device_rename_keeps_slug(client):
    device = Device.objects.create(name="Miyoo", slug="miyoo")
    response = client.post(
        reverse("devices:device_edit", kwargs={"slug": "miyoo"}),
        {"name": "ミヨミニ", "root_path": "Roms/"},
    )
    assert response.status_code == 302
    device.refresh_from_db()
    assert (device.name, device.slug) == ("ミヨミニ", "miyoo")
    assert client.get(reverse("devices:device_list")).status_code == 200


@pytest.mark.django_db
def test_device_form_limits_name_length(client):
    response = client.get(reverse("devices:device_create"))
    assert 'name="name" id="name" required maxlength="100"' in response.content.decode()


@pytest.mark.django_db
def test_device_picker_shows_device(client):
    """Test that device picker shows device."""
    device = Device.objects.create(
        name="Test Device", slug="test-device", root_path="Roms/"
    )

    url = reverse("devices:device_picker")
    response = client.get(url)

    assert response.status_code == 200
    content = response.content.decode()

    # Should show device name
    assert "Test Device" in content
    # Device ID should be in the click handler
    assert f"deviceId = '{device.id}'" in content


@pytest.mark.django_db
def test_device_picker_transfer_only_shows_wifi_devices(client):
    """Test that transfer_only mode only shows devices with WiFi capability."""
    # Device with WiFi and transfer config
    Device.objects.create(
        name="WiFi Device",
        slug="wifi-device",
        has_wifi=True,
        transfer_type=Device.TRANSFER_FTP,
        transfer_host="192.168.1.2",
    )

    # Device without WiFi
    Device.objects.create(
        name="No WiFi Device",
        slug="no-wifi-device",
        has_wifi=False,
    )

    # When transfer_only=1, only WiFi devices should show
    url = reverse("devices:device_picker")
    response = client.get(url, {"transfer_only": "1"})
    assert response.status_code == 200
    content = response.content.decode()

    # Only WiFi device should appear
    assert "WiFi Device" in content
    assert "No WiFi Device" not in content


@pytest.mark.django_db
def test_device_picker_shows_all_devices_without_transfer_only(client):
    """Test that all devices appear when transfer_only=0."""
    # Device with WiFi
    Device.objects.create(
        name="WiFi Device",
        slug="wifi-device",
        has_wifi=True,
    )

    # Device without WiFi
    Device.objects.create(
        name="No WiFi Device",
        slug="no-wifi-device",
        has_wifi=False,
    )

    url = reverse("devices:device_picker")
    response = client.get(url, {"transfer_only": "0"})

    assert response.status_code == 200
    content = response.content.decode()

    # Both devices should appear when not filtering for transfer
    assert "WiFi Device" in content
    assert "No WiFi Device" in content


@pytest.mark.django_db
def test_transfer_connection_missing_host(client):
    """Test that test-connection returns error when host is missing."""
    url = reverse("devices:test_transfer_connection")
    response = client.post(
        url,
        {
            "transfer_type": "sftp",
            "transfer_host": "",
            "transfer_port": "",
            "transfer_user": "user",
            "transfer_password": "pass",
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["success"] is False
    assert "Host is required" in data["error"]


@pytest.mark.django_db
def test_transfer_connection_missing_type(client):
    """Test that test-connection returns error when type is missing."""
    url = reverse("devices:test_transfer_connection")
    response = client.post(
        url,
        {
            "transfer_type": "",
            "transfer_host": "192.168.1.100",
            "transfer_port": "",
            "transfer_user": "user",
            "transfer_password": "pass",
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["success"] is False
    assert "Transfer protocol is required" in data["error"]


@pytest.mark.django_db
def test_transfer_connection_invalid_type(client):
    """Test that test-connection returns error for invalid type."""
    url = reverse("devices:test_transfer_connection")
    response = client.post(
        url,
        {
            "transfer_type": "invalid",
            "transfer_host": "192.168.1.100",
            "transfer_port": "",
            "transfer_user": "user",
            "transfer_password": "pass",
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["success"] is False
    assert "Unknown transfer type" in data["error"]


@pytest.mark.django_db
def test_transfer_connection_invalid_port(client):
    """Test that test-connection returns error for invalid port."""
    url = reverse("devices:test_transfer_connection")
    response = client.post(
        url,
        {
            "transfer_type": "sftp",
            "transfer_host": "192.168.1.100",
            "transfer_port": "invalid",
            "transfer_user": "user",
            "transfer_password": "pass",
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["success"] is False
    assert "Invalid port number" in data["error"]


@pytest.mark.django_db
def test_transfer_connection_sftp_success(client):
    """Test successful SFTP connection."""
    # Mock the SFTPClient
    mock_client = MagicMock()
    mock_client.connect.return_value = (True, "")
    mock_client.test_write.return_value = (True, "")

    with patch("library.send.SFTPClient", return_value=mock_client) as mock_sftp_class:
        url = reverse("devices:test_transfer_connection")
        response = client.post(
            url,
            {
                "transfer_type": "sftp",
                "transfer_host": "192.168.1.100",
                "transfer_port": "22",
                "transfer_user": "user",
                "transfer_password": "pass",
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True

        # Verify client was created with correct params
        mock_sftp_class.assert_called_once_with(
            host="192.168.1.100",
            port=22,
            user="user",
            password="pass",
        )
        mock_client.connect.assert_called_once()
        mock_client.test_write.assert_called_once_with(".romhoard_test")
        mock_client.close.assert_called_once()


@pytest.mark.django_db
def test_transfer_connection_ftp_success(client):
    """Test successful FTP connection."""
    # Mock the FTPClient
    mock_client = MagicMock()
    mock_client.connect.return_value = (True, "")
    mock_client.test_write.return_value = (True, "")

    with patch("library.send.FTPClient", return_value=mock_client) as mock_ftp_class:
        url = reverse("devices:test_transfer_connection")
        response = client.post(
            url,
            {
                "transfer_type": "ftp",
                "transfer_host": "192.168.1.100",
                "transfer_port": "",  # Should use default 21
                "transfer_user": "user",
                "transfer_password": "pass",
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True

        # Verify client was created with correct params
        mock_ftp_class.assert_called_once_with(
            host="192.168.1.100",
            port=21,  # Default FTP port
            user="user",
            password="pass",
            use_tls=False,
        )


@pytest.mark.django_db
def test_transfer_connection_ftps_success(client):
    """Test successful FTPS connection."""
    # Mock the FTPClient
    mock_client = MagicMock()
    mock_client.connect.return_value = (True, "")
    mock_client.test_write.return_value = (True, "")

    with patch("library.send.FTPClient", return_value=mock_client) as mock_ftp_class:
        url = reverse("devices:test_transfer_connection")
        response = client.post(
            url,
            {
                "transfer_type": "ftps",
                "transfer_host": "192.168.1.100",
                "transfer_port": "990",
                "transfer_user": "user",
                "transfer_password": "pass",
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True

        # Verify client was created with use_tls=True
        mock_ftp_class.assert_called_once_with(
            host="192.168.1.100",
            port=990,
            user="user",
            password="pass",
            use_tls=True,
        )


@pytest.mark.django_db
def test_transfer_connection_connect_failure(client):
    """Test connection failure is reported correctly."""
    # Mock the SFTPClient
    mock_client = MagicMock()
    mock_client.connect.return_value = (False, "Connection refused")

    with patch("library.send.SFTPClient", return_value=mock_client):
        url = reverse("devices:test_transfer_connection")
        response = client.post(
            url,
            {
                "transfer_type": "sftp",
                "transfer_host": "192.168.1.100",
                "transfer_port": "22",
                "transfer_user": "user",
                "transfer_password": "pass",
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is False
        assert "Connection refused" in data["error"]


@pytest.mark.django_db
def test_transfer_connection_write_failure(client):
    """Test write test failure is reported correctly."""
    # Mock the SFTPClient
    mock_client = MagicMock()
    mock_client.connect.return_value = (True, "")
    mock_client.test_write.return_value = (False, "Permission denied")

    with patch("library.send.SFTPClient", return_value=mock_client):
        url = reverse("devices:test_transfer_connection")
        response = client.post(
            url,
            {
                "transfer_type": "sftp",
                "transfer_host": "192.168.1.100",
                "transfer_port": "22",
                "transfer_user": "user",
                "transfer_password": "pass",
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is False
        assert "Permission denied" in data["error"]


@pytest.mark.django_db
def test_transfer_connection_with_prefix(client):
    """Test connection with transfer_path_prefix."""
    # Mock the SFTPClient
    mock_client = MagicMock()
    mock_client.connect.return_value = (True, "")
    mock_client.test_write.return_value = (True, "")

    with patch("library.send.SFTPClient", return_value=mock_client):
        url = reverse("devices:test_transfer_connection")
        response = client.post(
            url,
            {
                "transfer_type": "sftp",
                "transfer_host": "192.168.1.100",
                "transfer_user": "user",
                "transfer_password": "pass",
                "transfer_path_prefix": "/mnt/SDCARD",
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True

        # Verify test_write was called with prefixed path
        mock_client.test_write.assert_called_with("/mnt/SDCARD/.romhoard_test")


@pytest.mark.django_db
def test_transfer_connection_without_prefix(client):
    """Test connection without transfer_path_prefix."""
    # Mock the SFTPClient
    mock_client = MagicMock()
    mock_client.connect.return_value = (True, "")
    mock_client.test_write.return_value = (True, "")

    with patch("library.send.SFTPClient", return_value=mock_client):
        url = reverse("devices:test_transfer_connection")
        response = client.post(
            url,
            {
                "transfer_type": "sftp",
                "transfer_host": "192.168.1.100",
                "transfer_user": "user",
                "transfer_password": "pass",
                "transfer_path_prefix": "",
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True

        # Verify test_write was called with default path
        mock_client.test_write.assert_called_with(".romhoard_test")


@pytest.mark.django_db
def test_device_edit(client):
    """Test editing a device."""
    device = Device.objects.create(
        name="Old Name",
        slug="old-name",
        root_path="Old/",
    )

    url = reverse("devices:device_edit", kwargs={"slug": device.slug})
    response = client.post(
        url,
        {
            "name": "New Name",
            "description": "Updated",
            "root_path": "New/",
        },
    )

    # Should redirect to device list page
    assert response.status_code == 302
    assert response.url == reverse("devices:device_list")

    device.refresh_from_db()
    assert device.name == "New Name"
    assert device.root_path == "New/"


def _edit_form(**transfer):
    """Device edit POST with WiFi on; unchecked checkboxes are simply absent."""
    return {"name": "Handheld", "root_path": "Roms/", "has_wifi": "on", **transfer}


@pytest.mark.django_db
def test_device_edit_saves_transfer_settings_verbatim(client):
    """Passwords keep their spaces; unchecking Anonymous turns it off."""
    device = Device.objects.create(
        name="Handheld",
        slug="handheld",
        transfer_type=Device.TRANSFER_FTP,
        transfer_host="10.0.0.2",
        transfer_anonymous=True,
    )
    response = client.post(
        reverse("devices:device_edit", kwargs={"slug": device.slug}),
        _edit_form(
            transfer_type="sftp",
            transfer_host=" 10.0.0.3 ",
            transfer_port="2222",
            transfer_user="retro",
            transfer_password=" pa'ss\\word ",
            transfer_path_prefix="/mnt/SDCARD",
        ),
    )

    assert response.status_code == 302
    device.refresh_from_db()
    assert device.transfer_type == Device.TRANSFER_SFTP
    assert device.transfer_host == "10.0.0.3"
    assert device.transfer_port == 2222
    assert device.transfer_user == "retro"
    assert device.transfer_password == " pa'ss\\word "
    assert device.transfer_anonymous is False
    assert device.transfer_path_prefix == "/mnt/SDCARD"


@pytest.mark.django_db
def test_device_edit_blank_password_keeps_stored_one(client):
    device = Device.objects.create(
        name="Handheld",
        slug="handheld",
        transfer_type=Device.TRANSFER_SFTP,
        transfer_host="10.0.0.2",
        transfer_user="retro",
        transfer_password="keep-me",
    )
    client.post(
        reverse("devices:device_edit", kwargs={"slug": device.slug}),
        _edit_form(
            transfer_type="sftp",
            transfer_host="10.0.0.2",
            transfer_port="",
            transfer_user="retro",
            transfer_password="",
            transfer_path_prefix="",
        ),
    )

    device.refresh_from_db()
    assert device.transfer_password == "keep-me"
    assert device.transfer_port is None


@pytest.mark.django_db
def test_device_edit_checking_anonymous_keeps_credentials(client):
    """Anonymous disables (so omits) the credential inputs; they are kept for later."""
    device = Device.objects.create(
        name="Handheld",
        slug="handheld",
        transfer_type=Device.TRANSFER_FTP,
        transfer_host="10.0.0.2",
        transfer_user="retro",
        transfer_password="s3cret",
    )
    client.post(
        reverse("devices:device_edit", kwargs={"slug": device.slug}),
        _edit_form(
            transfer_type="ftp",
            transfer_host="10.0.0.2",
            transfer_port="",
            transfer_anonymous="on",
            transfer_path_prefix="",
        ),
    )

    device.refresh_from_db()
    assert device.transfer_anonymous is True
    assert device.transfer_user == "retro"
    assert device.transfer_password == "s3cret"


@pytest.mark.django_db
def test_device_create_saves_transfer_settings(client):
    client.post(
        reverse("devices:device_create"),
        _edit_form(
            transfer_type="ftp",
            transfer_host="10.0.0.2",
            transfer_port="2121",
            transfer_user="retro",
            transfer_password=" s3cret",
            transfer_anonymous="on",
            transfer_path_prefix="/mnt/SDCARD",
        ),
    )

    device = Device.objects.get(slug="handheld")
    assert device.transfer_type == Device.TRANSFER_FTP
    assert device.transfer_host == "10.0.0.2"
    assert device.transfer_port == 2121
    assert device.transfer_user == "retro"
    assert device.transfer_password == " s3cret"
    assert device.transfer_anonymous is True
    assert device.transfer_path_prefix == "/mnt/SDCARD"


@pytest.mark.django_db
def test_transfer_connection_tests_password_verbatim(client):
    """Test Connection uses the password exactly as typed, like the save does."""
    mock_client = MagicMock()
    mock_client.connect.return_value = (True, "")
    mock_client.test_write.return_value = (True, "")

    with patch("library.send.SFTPClient", return_value=mock_client) as mock_sftp_class:
        client.post(
            reverse("devices:test_transfer_connection"),
            {
                "transfer_type": "sftp",
                "transfer_host": "192.168.1.100",
                "transfer_user": "user",
                "transfer_password": " pa ss ",
            },
        )

    assert mock_sftp_class.call_args.kwargs["password"] == " pa ss "


# Validation & atomic save tests for device_create and device_edit


@pytest.mark.django_db
@pytest.mark.parametrize(
    "overrides",
    [
        {"has_wifi": "on", "transfer_type": "sftp", "transfer_port": "not-a-port"},
        {"has_wifi": "on", "transfer_type": "sftp", "transfer_port": "70000"},
        {"has_wifi": "on", "transfer_type": "telnet"},
        {"include_images": "on", "image_max_width": "abc"},
        {"include_images": "on", "image_max_width": "-10"},
        {"include_images": "on", "image_type": "mixed"},
        {"include_images": "on", "image_path_template": "{evil}/{romname}.png"},
        {"include_images": "on", "image_path_template": "{romname:999999}.png"},
        {"root_path": "../escape"},
        {"system_paths": "[]"},
        {"system_paths": '{"gba": {"folder": "../escape"}}'},
        {"name": "x" * 101},
    ],
)
def test_device_create_validation_error_leaves_no_orphan_and_preserves_input(
    client, overrides
):
    """Invalid POST to device_create must not create a DB row and must preserve input."""
    payload = {
        "name": "My Custom Handheld",
        "description": "Preserve this note",
        "root_path": "Roms/",
        "system_paths": '{"gba": {"folder": "GBA"}}',
        **overrides,
    }
    response = client.post(reverse("devices:device_create"), payload)

    assert response.status_code == 200
    assert Device.objects.count() == 0
    html = response.content.decode()
    assert "Preserve this note" in html
    assert "New Device" in html


@pytest.mark.django_db
@pytest.mark.parametrize(
    "overrides",
    [
        {"has_wifi": "on", "transfer_type": "sftp", "transfer_port": "0"},
        {"has_wifi": "on", "transfer_type": "sftp", "transfer_port": "99999"},
        {"has_wifi": "on", "transfer_type": "invalid"},
        {"include_images": "on", "image_max_width": "not-an-int"},
        {"include_images": "on", "image_max_width": "-5"},
        {"include_images": "on", "image_path_template": "{unknown}.png"},
        {"root_path": "Roms\\Bad"},
        {"system_paths": '["not-a-dict"]'},
    ],
)
def test_device_edit_validation_error_does_not_mutate_db(client, overrides):
    """Invalid POST to device_edit must leave the existing DB record untouched."""
    device = Device.objects.create(
        name="Original Name",
        slug="original-name",
        description="Original Desc",
        root_path="Roms/",
        system_paths={"gba": {"folder": "GBA"}},
    )
    payload = {
        "name": "Edited Name",
        "description": "Edited Desc",
        "root_path": "Roms/",
        "system_paths": '{"gba": {"folder": "GBA"}}',
        **overrides,
    }
    response = client.post(
        reverse("devices:device_edit", kwargs={"slug": device.slug}), payload
    )

    assert response.status_code == 200
    html = response.content.decode()
    assert "Edited Desc" in html
    device.refresh_from_db()
    assert device.name == "Original Name"
    assert device.description == "Original Desc"


# device_delete & default_device_id cleanup


@pytest.mark.django_db
def test_device_delete_clears_matching_default_device_setting(client):
    """Deleting the default device clears Setting('default_device_id')."""
    from library.models import Setting

    default_dev = Device.objects.create(name="Default", slug="default-dev")
    other_dev = Device.objects.create(name="Other", slug="other-dev")
    Setting.objects.update_or_create(
        key="default_device_id", defaults={"value": default_dev.pk}
    )

    # Deleting another device keeps the setting intact
    resp = client.post(
        reverse("devices:device_delete", kwargs={"slug": other_dev.slug})
    )
    assert resp.status_code == 302
    assert Setting.objects.filter(key="default_device_id").exists()

    # Deleting the default device removes the setting
    resp = client.post(
        reverse("devices:device_delete", kwargs={"slug": default_dev.slug})
    )
    assert resp.status_code == 302
    assert not Setting.objects.filter(key="default_device_id").exists()


# device_picker stale/non-WiFi default_device_id handling


@pytest.mark.django_db
def test_device_picker_clears_default_when_deleted_or_non_wifi(client):
    """device_picker sets default_device_id=None if default is missing from results."""
    from library.models import Setting

    wifi_dev = Device.objects.create(name="WiFi", slug="wifi", has_wifi=True)
    no_wifi_dev = Device.objects.create(name="NoWiFi", slug="nowifi", has_wifi=False)

    # Default points to non-WiFi device: valid for download picker, None for transfer_only
    Setting.objects.update_or_create(
        key="default_device_id", defaults={"value": no_wifi_dev.pk}
    )
    resp_all = client.get(reverse("devices:device_picker"))
    assert resp_all.context["default_device_id"] == no_wifi_dev.pk

    resp_tx = client.get(reverse("devices:device_picker"), {"transfer_only": "1"})
    assert resp_tx.context["default_device_id"] is None

    # Default points to deleted device ID
    Setting.objects.update_or_create(
        key="default_device_id", defaults={"value": wifi_dev.pk + 9999}
    )
    resp_stale = client.get(reverse("devices:device_picker"))
    assert resp_stale.context["default_device_id"] is None


# test_transfer_connection improvements


@pytest.mark.django_db
@pytest.mark.parametrize("bad_port", ["0", "-1", "65536", "99999"])
def test_transfer_connection_rejects_out_of_range_port(client, bad_port):
    """Port must be within 1..65535."""
    response = client.post(
        reverse("devices:test_transfer_connection"),
        {
            "transfer_type": "sftp",
            "transfer_host": "192.168.1.100",
            "transfer_port": bad_port,
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is False
    assert "65535" in data["error"]


@pytest.mark.django_db
def test_transfer_connection_always_closes_client_on_error(client):
    """client.close() is called in finally on connect failure and test_write error."""
    # Connect failure
    mock_client = MagicMock()
    mock_client.connect.return_value = (False, "Auth failed")
    with patch("library.send.SFTPClient", return_value=mock_client):
        response = client.post(
            reverse("devices:test_transfer_connection"),
            {
                "transfer_type": "sftp",
                "transfer_host": "192.168.1.100",
                "transfer_user": "user",
                "transfer_password": "wrong",
            },
        )
    assert response.json()["success"] is False
    mock_client.close.assert_called_once()

    # Exception during test_write
    mock_client2 = MagicMock()
    mock_client2.connect.return_value = (True, "")
    mock_client2.test_write.side_effect = RuntimeError("Disk full")
    with patch("library.send.SFTPClient", return_value=mock_client2):
        response = client.post(
            reverse("devices:test_transfer_connection"),
            {
                "transfer_type": "sftp",
                "transfer_host": "192.168.1.100",
                "transfer_user": "user",
                "transfer_password": "pass",
            },
        )
    assert response.json()["success"] is False
    mock_client2.close.assert_called_once()


@pytest.mark.django_db
def test_transfer_connection_falls_back_to_saved_password_and_root_path(client):
    """Blank password with device_id uses saved password and effective transfer path."""
    device = Device.objects.create(
        name="Handheld",
        slug="handheld-pw",
        root_path="roms/",
        transfer_type=Device.TRANSFER_SFTP,
        transfer_host="192.168.1.100",
        transfer_user="retro",
        transfer_password="saved-secret-password",
        transfer_path_prefix="/storage",
    )
    mock_client = MagicMock()
    mock_client.connect.return_value = (True, "")
    mock_client.test_write.return_value = (True, "")

    with patch("library.send.SFTPClient", return_value=mock_client) as mock_sftp:
        response = client.post(
            reverse("devices:test_transfer_connection"),
            {
                "device_id": str(device.pk),
                "transfer_type": "sftp",
                "transfer_host": "192.168.1.100",
                "transfer_user": "retro",
                "transfer_password": "",
                "transfer_path_prefix": "/storage",
            },
        )

    assert response.json()["success"] is True
    assert mock_sftp.call_args.kwargs["password"] == "saved-secret-password"
    mock_client.test_write.assert_called_once_with("/storage/roms/.romhoard_test")


@pytest.mark.django_db
def test_transfer_connection_uses_posted_root_path_and_root_slash_prefix(client):
    """Explicit root_path POST param overrides device root_path; '/' stays absolute."""
    mock_client = MagicMock()
    mock_client.connect.return_value = (True, "")
    mock_client.test_write.return_value = (True, "")

    with patch("library.send.SFTPClient", return_value=mock_client):
        response = client.post(
            reverse("devices:test_transfer_connection"),
            {
                "transfer_type": "sftp",
                "transfer_host": "192.168.1.100",
                "transfer_user": "ark",
                "transfer_password": "ark",
                "transfer_path_prefix": "/",
                "root_path": "roms/",
            },
        )

    assert response.json()["success"] is True
    mock_client.test_write.assert_called_once_with("/roms/.romhoard_test")


# device_list, apps, admin checks


@pytest.mark.django_db
def test_device_list_omits_dead_context_keys(client):
    """device_list should not compute unused default_device_id / count stats."""
    Device.objects.create(name="One", slug="one")
    response = client.get(reverse("devices:device_list"))
    assert response.status_code == 200
    for dead_key in ("default_device_id", "device_count", "transfer_ready_count"):
        assert dead_key not in response.context


def test_devices_app_config_has_no_db_access_in_ready():
    """DevicesConfig should not override ready() with DB queries / dead db_worker."""
    from django.apps import AppConfig
    from devices.apps import DevicesConfig

    assert DevicesConfig.ready is AppConfig.ready


def test_device_admin_fieldsets_and_password_strip_false():
    """DeviceAdmin exposes all image/transfer/preset fields and preserves password spaces."""
    from devices.admin import DeviceAdmin, DeviceAdminForm

    all_fieldset_fields = {
        field
        for _, opts in DeviceAdmin.fieldsets
        for field in opts["fields"]
    }
    for expected in (
        "transfer_anonymous",
        "include_images",
        "image_type",
        "image_path_template",
        "image_max_width",
        "applied_preset",
    ):
        assert expected in all_fieldset_fields

    form = DeviceAdminForm()
    assert form.fields["transfer_password"].strip is False


# Template security & behavior tests


@pytest.mark.django_db
def test_transfer_config_template_never_emits_cleartext_password_and_fixes_controls(
    client,
):
    """_transfer_config_form must not leak password and must disable anonymous for SFTP."""
    device = Device.objects.create(
        name="Secret Handheld",
        slug="secret-handheld",
        root_path="ROMS/",
        transfer_type=Device.TRANSFER_SFTP,
        transfer_host="10.0.0.5",
        transfer_user="retro",
        transfer_password="SUPER_SECRET_CLEARTEXT_PW",
        transfer_path_prefix="/storage",
    )
    html = client.get(
        reverse("devices:device_transfer_config", kwargs={"device_id": device.pk})
    ).content.decode()

    assert "SUPER_SECRET_CLEARTEXT_PW" not in html
    assert 'data-password=""' in html
    assert 'data-has-password="true"' in html
    assert "Leave blank to keep saved password" in html
    assert 'data-root-path="ROMS/"' in html
    assert "$watch" not in html
    assert ":disabled=\"$store.transferConfig.type === 'sftp'\"" in html


@pytest.mark.django_db
def test_device_picker_template_removes_duplicate_ids_and_checks_has_transfer_config(
    client,
):
    """_device_picker avoids duplicate IDs, uses x-ref, and checks has_transfer_config."""
    # WiFi device with transfer_type set but NO host -> has_transfer_config is False
    Device.objects.create(
        name="Hostless",
        slug="hostless",
        has_wifi=True,
        transfer_type=Device.TRANSFER_FTP,
        transfer_host="",
    )
    # WiFi device with full transfer config -> has_transfer_config is True
    Device.objects.create(
        name="Configured",
        slug="configured",
        has_wifi=True,
        transfer_type=Device.TRANSFER_SFTP,
        transfer_host="10.0.0.9",
    )

    html = client.get(
        reverse("devices:device_picker"), {"transfer_only": "1"}
    ).content.decode()

    assert 'id="transfer-config-container"' not in html
    assert 'id="save-as-default"' not in html
    assert 'x-ref="transferConfig"' in html
    assert "$refs.transferConfig" in html
    # SFTP badge appears (trigger + option = 2), FTP badge for hostless must NOT appear
    assert ">SFTP<" in html
    assert ">FTP<" not in html


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
@pytest.mark.django_db
def test_send_picker_asks_for_a_device_until_an_offered_one_is_chosen(client):
    """The "Select a device..." placeholder shows before the picker loaded,
    with nothing chosen and for a device the picker no longer offers; a
    re-sync drops such a choice and clears the stale transfer form."""
    device = Device.objects.create(
        name="Handheld", slug="handheld", transfer_type="ftp", transfer_host="h"
    )
    html = client.get(
        reverse("devices:device_picker"), {"transfer_only": "1"}
    ).content.decode()
    elements = _start_tags(html)
    placeholder = next(
        i
        for i, e in enumerate(elements)
        if e.get("class") == "retro-select-placeholder"
    )
    shown = json.dumps(elements[placeholder - 1]["x-if"])

    states = _run_send_picker(
        html,
        f"""
        const shown = () => run({shown});
        const states = {{ unloaded: shown() }};
        $store.downloadManager.deviceIds.send = '{device.pk}';
        states.chosen = shown();
        $store.downloadManager.deviceIds.send = '{device.pk + 1}';
        states.gone = shown();
        run('syncPicker()');
        states.resynced = [picker.deviceId, shown(), picker.$refs.transferConfig.innerHTML];
        states.ajax = ajax;
        return states;
        """,
    )

    assert states == {
        "unloaded": True,
        "chosen": False,
        "gone": True,
        "resynced": ["", True, ""],
        "ajax": [],
    }


@pytest.mark.django_db
def test_device_form_template_mix_option_min_zero_delete_button_and_load_preset(client):
    """device_form exposes Mix Art, min=0 width, Delete button on edit, and safe loadPreset."""
    create_html = client.get(reverse("devices:device_create")).content.decode()
    assert '<option value="mix"' in create_html
    assert "Mix Art" in create_html
    assert 'min="0"' in create_html
    assert 'min="50"' not in create_html
    assert "resp.ok" in create_html
    assert "delete-device" not in create_html

    device = Device.objects.create(
        name="Editable",
        slug="editable",
        include_images=True,
        image_type=Device.IMAGE_TYPE_MIX,
        image_max_width=0,
    )
    edit_html = client.get(
        reverse("devices:device_edit", kwargs={"slug": device.slug})
    ).content.decode()
    delete_url = reverse("devices:device_delete", kwargs={"slug": device.slug})
    assert delete_url in edit_html
    assert "Delete Device" in edit_html
    assert 'value="0"' in edit_html


@pytest.mark.django_db
def test_import_templates_disable_inactive_input_and_preview_defaults(client):
    """import.html disables inactive mode input; import_preview defaults has_wifi & overwrite."""
    import_html = client.get(reverse("devices:import_device")).content.decode()
    assert ":disabled=\"mode !== 'file'\"" in import_html
    assert ":disabled=\"mode !== 'url'\"" in import_html
    assert "same slug" in import_html
    assert "same name" not in import_html

    # Preview with omitted has_wifi and existing device -> WiFi Yes & Confirm gated on willOverwrite
    Device.objects.create(name="Existing", slug="existing-dev")
    session = client.session
    session["import_device_tok123"] = {
        "data": {
            "romhoard_device": {"version": "3.0"},
            "device": {"slug": "existing-dev", "name": "Existing New"},
        },
        "url": "https://example.com/device.json",
        "overwrite": False,
    }
    session.save()

    preview_html = client.get(
        reverse("devices:import_device_preview", kwargs={"token": "tok123"})
    ).content.decode()
    assert 'x-data="{ willOverwrite: false }"' in preview_html
    assert ':disabled="!willOverwrite"' in preview_html
    # Omitted has_wifi defaults to Yes
    assert '<span class="text-[var(--color-success)]">Yes</span>' in preview_html


# A password typed into a form that fails validation is never saved


PASSWORD_HINT = "Leave blank to keep saved password"
REENTER_MESSAGE = "was not saved"


def _password_input(html: str) -> str:
    """The rendered ``<input name="transfer_password" ...>`` tag."""
    start = html.index('name="transfer_password"')
    return html[html.rindex("<input", 0, start) : html.index(">", start) + 1]


@pytest.mark.django_db
@pytest.mark.parametrize("stored", ["", "oldpw"])
@pytest.mark.parametrize(
    "bad",
    [{"system_paths": "{"}, {"root_path": "../x"}, {"transfer_port": "99999"}],
)
def test_device_edit_error_asks_again_for_the_unsaved_password(client, stored, bad):
    """The page must not claim a typed but unsaved password is kept."""
    device = Device(name="Handheld", slug="handheld", transfer_type="ftp")
    device.transfer_password = stored
    device.save()

    html = client.post(
        reverse("devices:device_edit", kwargs={"slug": device.slug}),
        _edit_form(
            transfer_type="ftp", transfer_host="h", transfer_password="newpw", **bad
        ),
    ).content.decode()

    device.refresh_from_db()
    assert device.transfer_password == stored
    assert "newpw" not in html
    assert PASSWORD_HINT not in html
    assert REENTER_MESSAGE in html
    assert " required" in _password_input(html)
    has_saved = "true" if stored else "false"
    assert f'data-has-password="{has_saved}"' in html


@pytest.mark.django_db
def test_device_edit_error_without_typed_password_keeps_saved_hint(client):
    device = Device(name="Handheld", slug="handheld", transfer_type="ftp")
    device.transfer_password = "oldpw"
    device.save()

    html = client.post(
        reverse("devices:device_edit", kwargs={"slug": device.slug}),
        _edit_form(transfer_type="ftp", transfer_host="h", system_paths="{"),
    ).content.decode()

    assert PASSWORD_HINT in html
    assert REENTER_MESSAGE not in html
    assert " required" not in _password_input(html)


@pytest.mark.django_db
def test_device_create_error_asks_again_for_the_unsaved_password(client):
    html = client.post(
        reverse("devices:device_create"),
        _edit_form(
            transfer_type="ftp",
            transfer_host="h",
            transfer_password="newpw",
            system_paths="{",
        ),
    ).content.decode()

    assert not Device.objects.exists()
    assert "newpw" not in html
    assert REENTER_MESSAGE in html
    assert " required" in _password_input(html)


@pytest.mark.django_db
def test_device_edit_rejects_template_that_renders_dotdot(client):
    device = Device.objects.create(name="Handheld", slug="handheld")
    response = client.post(
        reverse("devices:device_edit", kwargs={"slug": device.slug}),
        {
            "name": "Handheld",
            "root_path": "Roms/",
            "system_paths": '{"gba": {"folder": "."}}',
            "include_images": "on",
            "image_type": "cover",
            "image_path_template": "{system}./x/{romname}.png",
        },
    )
    assert response.status_code == 200
    assert "leaves its folder" in response.content.decode()
    device.refresh_from_db()
    assert device.system_paths == {}
    assert device.image_path_template == ""


# The send picker refreshes the device form whenever its modal opens

APP_HARNESS = Path(__file__).resolve().parents[2] / "tests" / "js" / "app_harness.cjs"

# Opens a modal with the real store and reports, per listener target, the
# modal IDs a listener there receives, with DOM propagation rules: document
# listeners get events dispatched on document; window listeners get events
# dispatched on window plus bubbling ones dispatched on document.
_MODAL_EVENTS_JS = """
const { loadApp } = require(%s);
const app = loadApp();
const onWindow = [];
app.context.dispatchEvent = (event) => onWindow.push(event);
app.store('modals').open(%s);
const opened = (events) => events.filter((e) => e.type === 'modal-opened');
const onDocument = opened(app.calls.events);
process.stdout.write(JSON.stringify({
    document: onDocument.map((e) => e.detail.id),
    window: [...opened(onWindow), ...onDocument.filter((e) => e.bubbles)].map((e) => e.detail.id),
    "": [],
}));
"""


EVAL_SCRIPT = APP_HARNESS.with_name("alpine_eval.cjs")


class _StartTags(HTMLParser):
    """Collect start tags' attributes, entity-decoded as a browser has them."""

    def __init__(self):
        super().__init__()
        self.elements: list[dict[str, str]] = []

    def handle_starttag(self, tag, attrs):
        self.elements.append({name: value or "" for name, value in attrs})


def _start_tags(html: str) -> list[dict[str, str]]:
    parser = _StartTags()
    parser.feed(html)
    parser.close()
    return parser.elements


def _run_send_picker(html: str, body: str):
    """Run `body` against the send picker's Alpine component and real stores.

    `body` sees `picker` (the component, its transfer form ref holding a stale
    form), `ajax` (URLs htmx loaded), `$store`, and `run(expression, scope)`,
    which evaluates an Alpine expression or handler in the component's scope
    plus `scope`. Returns what `body` returns.
    """
    [x_data] = [
        element["x-data"]
        for element in _start_tags(html)
        if "syncPicker" in element.get("x-data", "")
    ]
    code = f"""
    const ajax = [];
    globalThis.htmx = {{ ajax: (method, url) => ajax.push(url) }};
    const picker = ({x_data});
    picker.$refs = {{ transferConfig: {{ innerHTML: 'stale form' }} }};
    // Like Alpine: an expression's value, else run as statements (handlers)
    const run = (expression, scope = {{}}) => {{
        let evaluate;
        try {{
            evaluate = new Function(
                'picker', 'scope', `with (picker) with (scope) return (${{expression}});`
            );
        }} catch {{
            evaluate = new Function(
                'picker', 'scope', `with (picker) with (scope) {{ ${{expression}} }}`
            );
        }}
        return evaluate(picker, scope);
    }};
    {body}
    """
    result = subprocess.run(
        ["node", str(EVAL_SCRIPT)],
        input=json.dumps({"code": code}),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _modal_opened_receivers(modal_id: str) -> dict[str, list[str]]:
    script = _MODAL_EVENTS_JS % (json.dumps(str(APP_HARNESS)), json.dumps(modal_id))
    result = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
@pytest.mark.django_db
def test_send_picker_listens_where_the_modal_store_announces(client):
    """Opening the send modal must reload the selected device's settings."""
    device = Device.objects.create(
        name="Handheld", slug="handheld", transfer_type="ftp"
    )
    html = client.get(
        reverse("devices:device_picker"), {"transfer_only": "1"}
    ).content.decode()
    [(modifiers, handler)] = [
        (name.removeprefix("@modal-opened"), value)
        for element in _start_tags(html)
        for name, value in element.items()
        if name.startswith("@modal-opened")
    ]
    target = next((m for m in ("window", "document") if f".{m}" in modifiers), "")

    assert "send" in _modal_opened_receivers("send")[target]
    # The handler acts on events for the modal that contains the picker, by
    # re-syncing it: the chosen device's transfer form is loaded again.
    reloads = _run_send_picker(
        html,
        f"""
        $store.downloadManager.deviceIds.send = '{device.pk}';
        const $el = {{ closest: () => ({{ dataset: {{ modal: 'send' }} }}) }};
        const open = (id) => run({json.dumps(handler)}, {{ $el, $event: {{ detail: {{ id }} }} }});
        open('device-picker');
        const other = [...ajax];
        open('send');
        return [other, ajax];
        """,
    )

    assert reloads == [[], [f"/devices/{device.pk}/transfer-config/"]]
