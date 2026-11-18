"""Tests for devices app views."""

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
