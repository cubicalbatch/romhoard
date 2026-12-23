"""Tests for devices app models."""

import pytest
from devices.models import Device


@pytest.mark.parametrize(
    "prefix, root, expected",
    [
        ("", "Roms/", "Roms"),
        ("/mnt/SDCARD", "Roms/", "/mnt/SDCARD/Roms"),
        ("/mnt/SDCARD/", "Roms/", "/mnt/SDCARD/Roms"),
        ("/mnt/SDCARD", "/Roms/", "/mnt/SDCARD/Roms"),
        ("/mnt/SDCARD/", "/Roms/", "/mnt/SDCARD/Roms"),
        ("storage", "roms", "storage/roms"),
    ],
)
def test_device_get_effective_transfer_path(prefix, root, expected):
    """Test smart merging of FTP root and root path on Device."""
    device = Device(transfer_path_prefix=prefix, root_path=root)
    assert device.get_effective_transfer_path() == expected


def test_device_get_effective_transfer_path_with_relative():
    """Test merging with an additional relative path."""
    device = Device(transfer_path_prefix="/mnt/SDCARD", root_path="Roms/")
    assert (
        device.get_effective_transfer_path("GBA/game.gba")
        == "/mnt/SDCARD/Roms/GBA/game.gba"
    )


@pytest.mark.django_db
def test_device_has_wifi_default():
    """Test that has_wifi defaults to True."""
    device = Device.objects.create(name="Test Device", slug="test-device")
    assert device.has_wifi is True


@pytest.mark.django_db
def test_device_has_transfer_config():
    """Test the has_transfer_config property."""
    # Device without transfer config
    device = Device.objects.create(name="No Transfer", slug="no-transfer")
    assert device.has_transfer_config is False

    # Device with transfer config
    device_with_config = Device.objects.create(
        name="With Transfer",
        slug="with-transfer",
        transfer_type=Device.TRANSFER_FTP,
        transfer_host="192.168.1.100",
    )
    assert device_with_config.has_transfer_config is True


@pytest.mark.django_db
def test_device_root_path_default():
    """Test that root_path defaults to Roms/."""
    device = Device.objects.create(name="Test Device", slug="test-device-path")
    assert device.root_path == "Roms/"


@pytest.mark.django_db
def test_device_get_system_folder():
    """Test getting system folder from system_paths."""
    device = Device.objects.create(
        name="Test Device",
        slug="test-device-system",
        root_path="Roms/",
        system_paths={"gba": {"folder": "GBA"}, "snes": {"folder": "SNES"}},
    )

    # Custom system folder (just the folder name, not full path)
    assert device.get_system_folder("gba") == "GBA"
    assert device.get_system_folder("snes") == "SNES"

    # Fallback to slug uppercase
    assert device.get_system_folder("nes") == "NES"


@pytest.mark.django_db
def test_device_use_game_folders_for_system():
    """Test game folders setting per system."""
    device = Device.objects.create(
        name="Test Device",
        slug="test-device-folders",
        system_paths={
            "arcade": {"folder": "ARCADE", "game_folders": False},
            "psx": {"folder": "PS", "game_folders": True},
        },
    )

    # Defaults to False when not configured
    assert device.use_game_folders_for_system("gba") is False

    # System-specific settings
    assert device.use_game_folders_for_system("arcade") is False
    assert device.use_game_folders_for_system("psx") is True


@pytest.mark.django_db
def test_device_get_rom_path():
    """Test building full ROM path."""
    device = Device.objects.create(
        name="Test Device",
        slug="test-device-rom-path",
        root_path="Roms/",
        system_paths={
            "gba": {"folder": "GBA"},
            "psx": {"folder": "PS", "game_folders": True},
        },
    )

    # Without game folders (default)
    path = device.get_rom_path("gba", "Super Mario", "rom.gba")
    assert path == "Roms/GBA/rom.gba"

    # With game folders (per-system)
    path = device.get_rom_path("psx", "Crash Bandicoot", "game.bin")
    assert path == "Roms/PS/Crash Bandicoot/game.bin"


# Image path tests


@pytest.mark.django_db
def test_device_get_image_path_disabled():
    """Image path returns None when include_images is False."""
    device = Device.objects.create(
        name="Test",
        slug="test-image-disabled",
        include_images=False,
        image_path_template="{root_path}/{system}/Imgs/{romname}.png",
    )
    assert device.get_image_path("gba", "mario.gba") is None


@pytest.mark.django_db
def test_device_get_image_path_no_template():
    """Image path returns None when no template is set."""
    device = Device.objects.create(
        name="Test",
        slug="test-image-no-template",
        include_images=True,
        image_path_template="",
    )
    assert device.get_image_path("gba", "mario.gba") is None


@pytest.mark.django_db
def test_device_get_image_path_onionos():
    """OnionOS-style image path."""
    device = Device.objects.create(
        name="Test",
        slug="test-image-onionos",
        root_path="Roms/",
        include_images=True,
        image_path_template="{root_path}/{system}/Imgs/{romname}.png",
        system_paths={"gba": {"folder": "GBA"}},
    )
    path = device.get_image_path("gba", "mario.gba")
    assert path == "Roms/GBA/Imgs/mario.png"


@pytest.mark.django_db
def test_device_get_image_path_minui():
    """MinUI-style image path with romname_ext (includes ROM extension)."""
    device = Device.objects.create(
        name="Test",
        slug="test-image-minui",
        root_path="Roms/",
        include_images=True,
        image_path_template="{root_path}/{system}/.res/{romname_ext}.png",
        system_paths={"gba": {"folder": "GBA"}},
    )
    path = device.get_image_path("gba", "mario.gba")
    assert path == "Roms/GBA/.res/mario.gba.png"


@pytest.mark.django_db
def test_device_get_image_path_muos():
    """muOS-style image path (absolute, not under root_path)."""
    device = Device.objects.create(
        name="Test",
        slug="test-image-muos",
        root_path="Roms/",
        include_images=True,
        image_path_template="MUOS/info/catalogue/{system}/box/{romname}.png",
        system_paths={"gba": {"folder": "GBA"}},
    )
    path = device.get_image_path("gba", "mario.gba")
    assert path == "MUOS/info/catalogue/GBA/box/mario.png"


@pytest.mark.django_db
def test_device_get_image_path_arkos():
    """ArkOS/JELOS/Batocera-style image path."""
    device = Device.objects.create(
        name="Test",
        slug="test-image-arkos",
        root_path="roms/",
        include_images=True,
        image_path_template="{root_path}/{system}/media/images/{romname}.png",
        system_paths={"gba": {"folder": "gba"}},
    )
    path = device.get_image_path("gba", "Super Mario Advance 4 (USA).gba")
    assert path == "roms/gba/media/images/Super Mario Advance 4 (USA).png"


@pytest.mark.django_db
def test_device_get_image_path_system_folder_fallback():
    """Image path uses uppercase system slug when no folder configured."""
    device = Device.objects.create(
        name="Test",
        slug="test-image-fallback",
        root_path="Roms/",
        include_images=True,
        image_path_template="{root_path}/{system}/Imgs/{romname}.png",
    )
    path = device.get_image_path("snes", "zelda.sfc")
    assert path == "Roms/SNES/Imgs/zelda.png"


@pytest.mark.django_db
def test_device_get_effective_image_path():
    """Effective image path includes transfer_path_prefix."""
    device = Device.objects.create(
        name="Test",
        slug="test-effective-image",
        root_path="Roms/",
        transfer_path_prefix="/mnt/SDCARD",
        include_images=True,
        image_path_template="{root_path}/{system}/Imgs/{romname}.png",
        system_paths={"gba": {"folder": "GBA"}},
    )
    path = device.get_effective_image_path("gba", "mario.gba")
    assert path == "/mnt/SDCARD/Roms/GBA/Imgs/mario.png"


@pytest.mark.django_db
def test_device_get_effective_image_path_no_prefix():
    """Effective image path without transfer_path_prefix."""
    device = Device.objects.create(
        name="Test",
        slug="test-effective-image-no-prefix",
        root_path="Roms/",
        transfer_path_prefix="",
        include_images=True,
        image_path_template="{root_path}/{system}/Imgs/{romname}.png",
        system_paths={"gba": {"folder": "GBA"}},
    )
    path = device.get_effective_image_path("gba", "mario.gba")
    assert path == "Roms/GBA/Imgs/mario.png"


@pytest.mark.django_db
def test_device_get_effective_image_path_disabled():
    """Effective image path returns None when images disabled."""
    device = Device.objects.create(
        name="Test",
        slug="test-effective-image-disabled",
        include_images=False,
    )
    assert device.get_effective_image_path("gba", "mario.gba") is None


@pytest.mark.django_db
def test_device_image_defaults():
    """Test default values for image fields."""
    device = Device.objects.create(name="Test Device", slug="test-defaults")
    assert device.include_images is False
    assert device.applied_preset == ""
    assert device.image_type == "cover"
    assert device.image_path_template == ""
    assert device.image_max_width is None


def test_device_image_type_mix_choice():
    """IMAGE_TYPE_MIX ('mix', 'Mix Art') must be in Device.IMAGE_TYPE_CHOICES."""
    assert Device.IMAGE_TYPE_MIX == "mix"
    assert dict(Device.IMAGE_TYPE_CHOICES)["mix"] == "Mix Art"


@pytest.mark.django_db
def test_device_long_transfer_password_roundtrip():
    """_transfer_password TextField must store encrypted passwords longer than 255 chars."""
    long_password = "p" * 300
    device = Device.objects.create(
        name="Long PW",
        slug="long-pw",
        transfer_password=long_password,
    )
    device.refresh_from_db()
    assert len(device._transfer_password) > 255
    assert device.transfer_password == long_password


@pytest.mark.django_db
def test_device_password_starting_with_enc_prefix_roundtrips():
    """A literal password starting with 'enc:' must still be encrypted and decrypted."""
    literal = "enc:not-a-fernet-token"
    device = Device.objects.create(
        name="Enc Prefix PW",
        slug="enc-prefix-pw",
        transfer_password=literal,
    )
    device.refresh_from_db()
    assert device._transfer_password != literal
    assert device._transfer_password.startswith("enc:")
    assert device.transfer_password == literal


@pytest.mark.django_db
def test_device_has_transfer_config_requires_wifi():
    """has_transfer_config must be False when has_wifi is False."""
    device = Device.objects.create(
        name="No WiFi",
        slug="no-wifi-with-host",
        has_wifi=False,
        transfer_type=Device.TRANSFER_FTP,
        transfer_host="192.168.1.50",
    )
    assert device.has_transfer_config is False


def test_device_get_system_folder_empty_falls_back_to_upper():
    """Empty configured folder string must fall back to system_slug.upper()."""
    device = Device(
        system_paths={
            "gba": {"folder": ""},
            "snes": "",
            "nes": {"folder": "/"},
        }
    )
    assert device.get_system_folder("gba") == "GBA"
    assert device.get_system_folder("snes") == "SNES"
    assert device.get_system_folder("nes") == "NES"


@pytest.mark.parametrize("root_path", ["", "/"])
def test_device_get_rom_path_omits_empty_root_path(root_path):
    """Empty or '/' root_path must never produce a leading slash in ZIP paths."""
    device = Device(root_path=root_path, system_paths={"gba": {"folder": "GBA"}})
    assert device.get_rom_path("gba", "Mario", "mario.gba") == "GBA/mario.gba"


@pytest.mark.parametrize("root_path", ["", "/"])
def test_device_get_image_path_omits_empty_root_path(root_path):
    """Empty or '/' root_path must never produce a leading slash in image paths."""
    device = Device(
        root_path=root_path,
        include_images=True,
        image_path_template="{root_path}/{system}/Imgs/{romname}.png",
        system_paths={"gba": {"folder": "GBA"}},
    )
    assert device.get_image_path("gba", "mario.gba") == "GBA/Imgs/mario.png"


def test_device_get_effective_image_path_preserves_root_slash_prefix():
    """transfer_path_prefix='/' must produce an absolute image path matching transfer path."""
    device = Device(
        root_path="Roms/",
        transfer_path_prefix="/",
        include_images=True,
        image_path_template="{root_path}/{system}/Imgs/{romname}.png",
        system_paths={"gba": {"folder": "GBA"}},
    )
    assert device.get_effective_image_path("gba", "mario.gba") == (
        "/Roms/GBA/Imgs/mario.png"
    )


def test_device_get_image_path_safe_placeholder_substitution():
    """get_image_path must never use str.format() (no KeyError/ValueError/OOM/double-sub)."""
    # Width-specifier OOM attempt or unknown placeholder must not crash or expand
    for template in (
        "{romname:999999999}.png",
        "{unknown}/{romname}.png",
        "{romname.__class__}.png",
        "unclosed/{romname",
    ):
        device = Device(
            root_path="Roms/",
            include_images=True,
            image_path_template=template,
        )
        result = device.get_image_path("gba", "mario.gba")
        assert result is not None
        assert len(result) < 200

    # Filename literally containing '{system}' must not be substituted twice
    device = Device(
        root_path="Roms/",
        include_images=True,
        image_path_template="{root_path}/{system}/Imgs/{romname}.png",
        system_paths={"gba": {"folder": "GBA"}},
    )
    assert (
        device.get_image_path("gba", "Game {system}.gba")
        == "Roms/GBA/Imgs/Game {system}.png"
    )


def test_validate_device_config_rejects_bad_inputs():
    """Shared validate_device_config rejects NUL, traversal, bad schema, ports, templates."""
    from devices.models import validate_device_config

    # Valid config passes
    validate_device_config(
        {
            "name": "Handheld",
            "slug": "handheld",
            "root_path": "Roms/",
            "system_paths": {"gba": {"folder": "GBA", "game_folders": False}},
            "has_wifi": True,
            "transfer_type": "sftp",
            "transfer_host": "10.0.0.2",
            "transfer_port": 22,
            "transfer_user": "retro",
            "transfer_password": "secret",
            "transfer_anonymous": False,
            "transfer_path_prefix": "/mnt/SDCARD",
            "include_images": True,
            "image_type": "mix",
            "image_path_template": "{root_path}/{system}/Imgs/{romname}.png",
            "image_max_width": 0,
        }
    )

    bad_cases = [
        {"name": "Bad\x00Name"},
        {"system_paths": {"gba": {"folder": "GB\x00A"}}},
        {"system_paths": {"gb\x00a": {"folder": "GBA"}}},
        {"root_path": "../escape"},
        {"root_path": "Roms\\GBA"},
        {"root_path": "Roms/\nEvil"},
        {"transfer_path_prefix": "/mnt/../etc"},
        {"transfer_path_prefix": "\\mnt\\SDCARD"},
        {"transfer_path_prefix": "/mnt/\r\nSDCARD"},
        {"system_paths": {"gba": {"folder": "../escape"}}},
        {"system_paths": {"gba": {"folder": "a\\b"}}},
        {"system_paths": {"gba": {"folder": "GBA\x1b"}}},
        {"system_paths": {"gba": ".."}},
        {"system_paths": {"gba": {"folder": "GBA", "extra": True}}},
        {"transfer_type": "telnet"},
        {"transfer_port": 0},
        {"transfer_port": 65536},
        {"transfer_port": True},
        {"image_type": "mixed"},
        {"image_max_width": -1},
        {"image_max_width": True},
        {"name": "a" * 101},
        {"root_path": "a" * 256},
        {"transfer_host": "a" * 256},
        {"transfer_user": "a" * 101},
        {"transfer_path_prefix": "a" * 256},
        {"image_path_template": "a" * 256},
        {"image_path_template": "{unknown}/{romname}.png"},
        {"image_path_template": "{romname:1000000}.png"},
        {"image_path_template": "{romname!r}.png"},
        {"image_path_template": "{romname.__class__}.png"},
        {"image_path_template": "{root_path}/../{romname}.png"},
        {"image_path_template": "{root_path}../{romname}.png"},
        {"image_path_template": "{root_path}\\{romname}.png"},
        {"image_path_template": "{root_path}/{romname"},
    ]
    for override in bad_cases:
        payload = {"name": "Handheld", "root_path": "Roms/", **override}
        with pytest.raises(ValueError, match=".+"):
            validate_device_config(payload)


# Rendered paths never leave their folder


def test_image_path_rejects_dotdot_built_from_placeholders():
    """A '.' folder next to a '.' in the template renders '..'."""
    device = Device(
        root_path="Roms/",
        include_images=True,
        system_paths={"gba": {"folder": "."}},
        image_path_template="{system}./x/{romname}.png",
        transfer_path_prefix="/mnt/SDCARD",
    )
    with pytest.raises(ValueError, match="leaves its folder"):
        device.get_image_path("gba", "g.gba")
    with pytest.raises(ValueError, match="leaves its folder"):
        device.get_effective_image_path("gba", "g.gba")


@pytest.mark.parametrize(
    "fields",
    [
        {"root_path": "../x"},
        {"root_path": "Roms", "system_paths": {"gba": {"folder": "a/../../b"}}},
        {"root_path": "Roms", "system_paths": {"gba": ".."}},
    ],
)
def test_rom_and_transfer_paths_reject_dotdot(fields):
    """Configs saved before validation existed are still refused at send time."""
    device = Device(transfer_path_prefix="/mnt/SDCARD", **fields)
    with pytest.raises(ValueError, match="leaves its folder"):
        device.get_rom_path("gba", "Game", "g.gba")
    with pytest.raises(ValueError, match="leaves its folder"):
        device.get_effective_transfer_path(f"{device.get_system_folder('gba')}/g.gba")


def test_transfer_path_rejects_dotdot_in_relative_part():
    device = Device(root_path="Roms/", transfer_path_prefix="/mnt/SDCARD")
    with pytest.raises(ValueError, match="leaves its folder"):
        device.get_effective_transfer_path("GBA/../../etc/g.gba")


@pytest.mark.parametrize(
    "fields",
    [
        {
            "system_paths": {"gba": {"folder": "."}},
            "image_path_template": "{system}./x/{romname}.png",
        },
        {"root_path": ".", "image_path_template": "{root_path}./{romname}.png"},
        {
            "system_paths": {"gba": "."},
            "image_path_template": ".{system}/{romname}.png",
        },
    ],
)
def test_validate_device_config_renders_paths(fields):
    from devices.models import validate_device_config

    with pytest.raises(ValueError, match="leaves its folder"):
        validate_device_config({"name": "Handheld", **fields})
