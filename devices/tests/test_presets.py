"""Tests for device preset functionality."""

import json
from pathlib import Path

import pytest

from devices.models import Device, DevicePreset
from devices.preset_loader import get_presets_config, sync_presets
from devices.serializers import export_device, import_device, validate_import_data


class TestDevicePresetModel:
    """Tests for DevicePreset model."""

    @pytest.mark.django_db
    def test_device_preset_creation(self):
        """Test creating a device preset."""
        preset = DevicePreset.objects.create(
            slug="test-preset",
            name="Test Preset",
            description="A test preset",
            tags=["test", "example"],
            is_builtin=False,
            folders_config={"root_path": "Roms/"},
            images_config={
                "path_template": "{root_path}/{system}/Imgs/{romname}.png",
                "max_width": 250,
            },
            transfer_config={"protocol": "ftp", "port": 21},
        )
        assert preset.slug == "test-preset"
        assert preset.name == "Test Preset"
        assert preset.has_folders is True
        assert preset.has_images is True
        assert preset.has_transfer is True

    @pytest.mark.django_db
    def test_device_preset_optional_sections(self):
        """Test preset with only some sections."""
        preset = DevicePreset.objects.create(
            slug="images-only",
            name="Images Only",
            images_config={"path_template": "{root_path}/{system}/Imgs/{romname}.png"},
        )
        assert preset.has_folders is False
        assert preset.has_images is True
        assert preset.has_transfer is False

    @pytest.mark.django_db
    def test_device_preset_has_transfer_false_when_protocol_null(self):
        """has_transfer must be False if transfer_config lacks a non-empty protocol."""
        preset = DevicePreset.objects.create(
            slug="null-proto",
            name="Null Proto",
            transfer_config={"protocol": None, "note": "No WiFi"},
        )
        assert preset.has_transfer is False


class TestDeviceApplyPreset:
    """Tests for Device.apply_preset method."""

    @pytest.mark.django_db
    def test_apply_preset_folders(self):
        """Test applying folder config from preset."""
        preset = DevicePreset.objects.create(
            slug="folder-preset",
            name="Folder Preset",
            folders_config={
                "root_path": "roms/",
                "system_paths": {"gba": {"folder": "Game Boy Advance"}},
            },
        )
        device = Device.objects.create(name="Test", slug="test-folders")
        device.apply_preset(preset)
        device.save()

        assert device.root_path == "roms/"
        assert device.system_paths == {"gba": {"folder": "Game Boy Advance"}}
        assert device.applied_preset == "folder-preset"

    @pytest.mark.django_db
    def test_apply_preset_images(self):
        """Test applying image config from preset."""
        preset = DevicePreset.objects.create(
            slug="image-preset",
            name="Image Preset",
            images_config={
                "path_template": "MUOS/info/catalogue/{system}/box/{romname}.png",
                "max_width": 515,
                "image_type": "cover",
            },
        )
        device = Device.objects.create(name="Test", slug="test-images")
        device.apply_preset(preset)
        device.save()

        assert device.include_images is True
        assert (
            device.image_path_template
            == "MUOS/info/catalogue/{system}/box/{romname}.png"
        )
        assert device.image_max_width == 515
        assert device.image_type == "cover"

    @pytest.mark.django_db
    def test_apply_preset_transfer(self):
        """Test applying transfer config from preset."""
        preset = DevicePreset.objects.create(
            slug="transfer-preset",
            name="Transfer Preset",
            transfer_config={
                "protocol": "ftp",
                "port": 21,
                "user": "root",
                "password": "root",
                "path_prefix": "/mnt/SDCARD",
            },
        )
        device = Device.objects.create(name="Test", slug="test-transfer")
        device.apply_preset(preset)
        device.save()

        assert device.has_wifi is True
        assert device.transfer_type == "ftp"
        assert device.transfer_port == 21
        assert device.transfer_user == "root"
        assert device.transfer_password == "root"
        assert device.transfer_path_prefix == "/mnt/SDCARD"

    @pytest.mark.django_db
    def test_apply_preset_coerces_null_transfer_fields_and_clears_wifi(self):
        """Applying a preset with null transfer fields never assigns None to CharFields."""
        preset = DevicePreset.objects.create(
            slug="null-transfer-preset",
            name="Null Transfer",
            transfer_config={
                "protocol": None,
                "port": None,
                "user": None,
                "password": None,
                "path_prefix": None,
            },
        )
        device = Device.objects.create(
            name="Test",
            slug="test-null-transfer",
            has_wifi=True,
            transfer_type=Device.TRANSFER_FTP,
            transfer_host="10.0.0.1",
            transfer_user="old",
            transfer_password="old",
            transfer_path_prefix="/old",
        )
        device.apply_preset(preset)
        device.save()

        assert device.has_wifi is False
        assert device.transfer_type == ""
        assert device.transfer_user == ""
        assert device.transfer_password == ""
        assert device.transfer_path_prefix == ""
        assert device.transfer_port is None
        assert device.transfer_anonymous is False

    @pytest.mark.django_db
    def test_apply_preset_coerces_null_optional_transfer_strings(self):
        """Null user/password/path_prefix inside an active transfer_config become ''."""
        preset = DevicePreset.objects.create(
            slug="anon-nulls",
            name="Anon Nulls",
            transfer_config={
                "protocol": "ftp",
                "port": 21,
                "user": None,
                "password": None,
                "anonymous": True,
                "path_prefix": None,
            },
        )
        device = Device.objects.create(name="Test", slug="test-anon-nulls")
        device.apply_preset(preset)
        device.save()

        assert device.has_wifi is True
        assert device.transfer_type == "ftp"
        assert device.transfer_user == ""
        assert device.transfer_password == ""
        assert device.transfer_path_prefix == ""
        assert device.transfer_anonymous is True

    @pytest.mark.django_db
    def test_apply_preset_merges_system_paths(self):
        """Test that applying preset merges system_paths with existing."""
        preset = DevicePreset.objects.create(
            slug="merge-preset",
            name="Merge Preset",
            folders_config={
                "system_paths": {"snes": {"folder": "SNES"}},
            },
        )
        device = Device.objects.create(
            name="Test",
            slug="test-merge",
            system_paths={"gba": {"folder": "GBA"}},
        )
        device.apply_preset(preset)
        device.save()

        # Both should be present
        assert device.system_paths["gba"] == {"folder": "GBA"}
        assert device.system_paths["snes"] == {"folder": "SNES"}


class TestPresetLoader:
    """Tests for preset loading from JSON."""

    def test_get_presets_config(self):
        """Test loading presets from JSON file."""
        presets = get_presets_config()
        assert isinstance(presets, list)
        assert len(presets) == 13
        slugs = [p["slug"] for p in presets]
        assert "onionos" in slugs
        assert "muos" in slugs
        assert "minui" in slugs
        assert "arkos" in slugs

    @pytest.mark.django_db
    def test_sync_presets(self):
        """Test syncing presets to database."""
        count = sync_presets()
        assert count == 13

        # Verify presets exist in database
        assert DevicePreset.objects.filter(slug="onionos").exists()
        assert DevicePreset.objects.filter(slug="muos").exists()

        # Verify is_builtin is set
        preset = DevicePreset.objects.get(slug="muos")
        assert preset.is_builtin is True

    @pytest.mark.django_db
    def test_sync_presets_updates_existing(self):
        """Test that sync updates existing presets."""
        # Create a preset manually
        DevicePreset.objects.create(
            slug="muos",
            name="Old Name",
            is_builtin=True,
        )

        # Sync should update it
        sync_presets()

        preset = DevicePreset.objects.get(slug="muos")
        assert preset.name == "muOS"

    @pytest.mark.django_db
    def test_sync_presets_prunes_deleted_builtins_and_keeps_custom(self):
        """sync_presets removes stale built-in presets without deleting custom ones."""
        DevicePreset.objects.create(
            slug="removed-builtin",
            name="Removed Builtin",
            is_builtin=True,
        )
        DevicePreset.objects.create(
            slug="user-custom",
            name="User Custom",
            is_builtin=False,
        )

        sync_presets()

        assert not DevicePreset.objects.filter(slug="removed-builtin").exists()
        assert DevicePreset.objects.filter(slug="user-custom").exists()


class TestBuiltinPresetIntegrity:
    """Verify all 13 built-in device presets against library/systems.json and Device."""

    def _canonical_system_slugs(self) -> set[str]:
        systems_file = (
            Path(__file__).resolve().parents[2] / "library" / "systems.json"
        )
        data = json.loads(systems_file.read_text(encoding="utf-8"))
        return {entry["slug"] for entry in data["systems"]}

    def test_all_builtin_presets_use_canonical_system_slugs(self):
        """Every key in folders.system_paths must match a slug in library/systems.json."""
        valid_slugs = self._canonical_system_slugs()
        presets = get_presets_config()
        assert len(presets) == 13

        for preset in presets:
            system_paths = (preset.get("folders") or {}).get("system_paths") or {}
            invalid = sorted(set(system_paths) - valid_slugs)
            assert not invalid, f"{preset['slug']} has non-canonical slugs: {invalid}"

    def test_all_builtin_presets_use_valid_image_types(self):
        """Every preset's images.image_type must be in Device.IMAGE_TYPE_CHOICES."""
        valid_image_types = set(dict(Device.IMAGE_TYPE_CHOICES))
        for preset in get_presets_config():
            images = preset.get("images")
            if images and "image_type" in images:
                assert images["image_type"] in valid_image_types, (
                    f"{preset['slug']} has invalid image_type: {images['image_type']!r}"
                )

    def test_wifiless_presets_have_null_transfer(self):
        """WiFi-less presets (minui, garlicos, stockos) must have transfer=None."""
        by_slug = {p["slug"]: p for p in get_presets_config()}
        for slug in ("minui", "garlicos", "stockos"):
            assert by_slug[slug]["transfer"] is None, f"{slug} transfer should be None"

    @pytest.mark.django_db
    def test_no_builtin_preset_doubles_roms_path(self):
        """Effective transfer and image paths must never double /roms/roms/."""
        sync_presets()
        expected_paths = {
            "arkos": "/roms",
            "rocknix": "/storage/roms",
            "amberelec": "/storage/roms",
            "emuelec": "/storage/roms",
            "batocera": "/userdata/roms",
            "knulli": "/userdata/roms",
            "recalbox": "/recalbox/share/roms",
            "onionos": "/Roms",
            "spruceos": "/mnt/SDCARD/Roms",
            "muos": "/SD2 (sdcard)/ROMS",
        }
        for slug, expected in expected_paths.items():
            preset = DevicePreset.objects.get(slug=slug)
            device = Device(name=preset.name, slug=f"test-{slug}")
            device.apply_preset(preset)
            effective = device.get_effective_transfer_path()
            assert effective == expected, (
                f"{slug}: expected {expected!r}, got {effective!r}"
            )
            assert "/roms/roms" not in effective.lower()
            img_path = device.get_effective_image_path("gba", "mario.gba")
            assert img_path is not None
            assert "/roms/roms" not in img_path.lower()
            assert img_path.startswith("/"), f"{slug} image path not absolute: {img_path}"

    @pytest.mark.django_db
    def test_all_builtin_presets_apply_save_and_export_import_roundtrip(self):
        """Every built-in preset must apply, save, export, validate, and re-import."""
        sync_presets()
        presets = list(DevicePreset.objects.filter(is_builtin=True))
        assert len(presets) == 13

        for preset in presets:
            device = Device(name=preset.name, slug=f"rt-{preset.slug}")
            device.apply_preset(preset)
            device.save()

            exported = export_device(device)
            validate_import_data(exported)

            # Re-import under a fresh slug to verify full round-trip
            exported["device"]["slug"] = f"imp-{preset.slug}"
            imported = import_device(exported)
            assert imported.root_path == device.root_path
            assert imported.system_paths == device.system_paths
            assert imported.has_wifi == preset.has_transfer
            assert imported.image_type == device.image_type
            assert imported.image_path_template == device.image_path_template
            assert imported.image_max_width == device.image_max_width


def _preset_device(slug: str) -> Device:
    preset = next(p for p in get_presets_config() if p["slug"] == slug)
    folders = preset["folders"]
    return Device(root_path=folders["root_path"], system_paths=folders["system_paths"])


class TestPresetFoldersMatchTheOS:
    """Folders checked against each OS's own source (see the fix's report)."""

    @pytest.mark.parametrize(
        "preset,system,folder",
        [
            # Batocera es_systems.yml keys are the /userdata/roms folders;
            # Sega CD is megacd since Batocera 42 (wiki.batocera.org/systems:megacd).
            ("batocera", "segacd", "megacd"),
            ("batocera", "odyssey2", "odyssey2"),
            ("batocera", "vic20", "c20"),
            ("batocera", "cd32", "amigacd32"),
            ("batocera", "naomi", "naomi"),
            # ROCKNIX config/emulators/<system>.conf SYSTEM_PATH=/storage/roms/<folder>.
            ("rocknix", "ws", "wonderswan"),
            ("rocknix", "neocd", "neocd"),
            ("rocknix", "coleco", "coleco"),
            ("rocknix", "dos", "pc"),
            ("rocknix", "pico8", "pico-8"),
            ("rocknix", "tic80", "tic-80"),
            ("rocknix", "vic20", "vic20"),
        ],
    )
    def test_system_folder(self, preset, system, folder):
        assert _preset_device(preset).get_system_folder(system) == folder


@pytest.mark.parametrize(
    "system_paths,expected",
    [
        ({"gba": {"folder": "gba"}, "ps1": "psx"}, "naomi"),
        ({"gba": {"folder": "gba"}, "ps1": {"folder": "PS"}}, "NAOMI"),
        ({"gba": {"folder": "Game Boy Advance (GBA)"}}, "NAOMI"),
        ({"2600": {"folder": "2600"}}, "NAOMI"),
        ({}, "NAOMI"),
    ],
)
def test_unmapped_system_folder_follows_configured_case(system_paths, expected):
    """All-lowercase devices (Batocera, ROCKNIX, ...) get lowercase folders."""
    assert Device(system_paths=system_paths).get_system_folder("naomi") == expected
