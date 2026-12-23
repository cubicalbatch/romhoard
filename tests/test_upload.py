"""Tests for upload functionality."""

from pathlib import Path

import pytest
from unittest.mock import patch


class TestDetectSystemFromExtension:
    """Tests for detect_system_from_extension function."""

    @pytest.mark.django_db
    def test_detects_gba_extension(self):
        """Test that .gba files are detected as GBA system."""
        from library.upload import detect_system_from_extension
        from library.models import System

        # Get or create a GBA system with exclusive extension
        system, _ = System.objects.get_or_create(
            slug="gba",
            defaults={
                "name": "Game Boy Advance",
                "exclusive_extensions": [".gba"],
                "extensions": [".gba"],
                "folder_names": ["GBA", "gba"],
            },
        )
        # Ensure it has the exclusive extension
        if ".gba" not in system.exclusive_extensions:
            system.exclusive_extensions = [".gba"]
            system.save()

        result = detect_system_from_extension("Pokemon.gba")
        assert result is not None
        assert result.slug == "gba"

    @pytest.mark.django_db
    def test_returns_none_for_unknown_extension(self):
        """Test that unknown extensions return None."""
        from library.upload import detect_system_from_extension

        result = detect_system_from_extension("file.xyz")
        assert result is None

    @pytest.mark.django_db
    def test_handles_uppercase_extension(self):
        """Test that uppercase extensions are handled correctly."""
        from library.upload import detect_system_from_extension
        from library.models import System

        system, _ = System.objects.get_or_create(
            slug="nes",
            defaults={
                "name": "Nintendo Entertainment System",
                "exclusive_extensions": [".nes"],
                "extensions": [".nes"],
                "folder_names": ["NES", "nes"],
            },
        )
        # Ensure it has the exclusive extension
        if ".nes" not in system.exclusive_extensions:
            system.exclusive_extensions = [".nes"]
            system.save()

        result = detect_system_from_extension("Game.NES")
        assert result is not None
        assert result.slug == "nes"


class TestCheckDuplicate:
    """Tests for check_duplicate function."""

    @pytest.mark.django_db
    def test_detects_existing_rom(self):
        """Test that existing ROMs are detected as duplicates."""
        from library.upload import check_duplicate
        from library.models import System, Game, ROMSet, ROM

        system, _ = System.objects.get_or_create(
            slug="gba",
            defaults={
                "name": "GBA",
                "extensions": [".gba"],
                "folder_names": ["GBA"],
            },
        )
        game = Game.objects.create(name="Test Game Dup Check", system=system)
        romset = ROMSet.objects.create(game=game, region="USA")
        ROM.objects.create(
            rom_set=romset,
            file_path="/test/path_dup.gba",
            file_name="test_dup_check.gba",
            file_size=1000,
        )

        assert check_duplicate("test_dup_check.gba", system) is True

    @pytest.mark.django_db
    def test_no_duplicate_for_new_file(self):
        """Test that new files are not detected as duplicates."""
        from library.upload import check_duplicate
        from library.models import System

        system, _ = System.objects.get_or_create(
            slug="gba",
            defaults={
                "name": "GBA",
                "extensions": [".gba"],
                "folder_names": ["GBA"],
            },
        )
        assert check_duplicate("new_game_unique_12345.gba", system) is False


class TestGetLibraryRoot:
    """Tests for get_library_root function."""

    @pytest.mark.django_db
    def test_returns_empty_when_not_configured(self):
        """Test that empty string is returned when library_root is not set."""
        from library.upload import get_library_root

        result = get_library_root()
        assert result == ""

    @pytest.mark.django_db
    def test_returns_configured_path(self):
        """Test that configured path is returned."""
        from library.upload import get_library_root
        from library.models import Setting

        Setting.objects.create(key="library_root", value="/path/to/library")

        result = get_library_root()
        assert result == "/path/to/library"


    @pytest.mark.django_db
    def test_blank_setting_falls_back_to_environment_path(self, settings):
        """Clearing the field in the settings form stores an empty string."""
        from library.models import Setting
        from library.upload import get_library_root

        settings.ROM_LIBRARY_ROOT = "/roms"
        Setting.objects.create(key="library_root", value="")

        assert get_library_root() == "/roms"


class TestBuildExtensionMapForFrontend:
    """Tests for build_extension_map_for_frontend function."""

    @pytest.mark.django_db
    def test_returns_extension_to_slug_map(self):
        """Test that extension map contains correct mappings."""
        from library.upload import build_extension_map_for_frontend
        from library.models import System

        gba, _ = System.objects.get_or_create(
            slug="gba",
            defaults={
                "name": "Game Boy Advance",
                "exclusive_extensions": [".gba"],
                "extensions": [".gba"],
                "folder_names": ["GBA", "gba"],
            },
        )
        # Ensure it has the exclusive extension
        if ".gba" not in gba.exclusive_extensions:
            gba.exclusive_extensions = [".gba"]
            gba.save()

        nes, _ = System.objects.get_or_create(
            slug="nes",
            defaults={
                "name": "Nintendo Entertainment System",
                "exclusive_extensions": [".nes"],
                "extensions": [".nes"],
                "folder_names": ["NES", "nes"],
            },
        )
        # Ensure it has the exclusive extension
        if ".nes" not in nes.exclusive_extensions:
            nes.exclusive_extensions = [".nes"]
            nes.save()

        result = build_extension_map_for_frontend()

        assert result.get(".gba") == "gba"
        assert result.get(".nes") == "nes"


class TestGetUniquePath:
    """Tests for get_unique_filepath function."""

    def test_returns_original_if_not_exists(self, tmp_path):
        """Test that original path is returned if file doesn't exist."""
        from library.upload import get_unique_filepath

        result = get_unique_filepath(str(tmp_path), "test.gba")
        assert result == str(tmp_path / "test.gba")

    def test_appends_counter_if_exists(self, tmp_path):
        """Test that counter is appended if file exists."""
        from library.upload import get_unique_filepath

        # Create existing file
        (tmp_path / "test.gba").touch()

        result = get_unique_filepath(str(tmp_path), "test.gba")
        assert result == str(tmp_path / "test_1.gba")

    def test_increments_counter_for_multiple_duplicates(self, tmp_path):
        """Test that counter increments for multiple duplicates."""
        from library.upload import get_unique_filepath

        # Create multiple existing files
        (tmp_path / "test.gba").touch()
        (tmp_path / "test_1.gba").touch()
        (tmp_path / "test_2.gba").touch()

        result = get_unique_filepath(str(tmp_path), "test.gba")
        assert result == str(tmp_path / "test_3.gba")


    def test_counter_goes_before_a_compound_extension(self, tmp_path):
        """Cart.p8_1.png would no longer be recognized as a PICO-8 cartridge."""
        from library.upload import get_unique_filepath

        (tmp_path / "Cart.P8.PNG").touch()

        result = get_unique_filepath(str(tmp_path), "Cart.P8.PNG")
        assert result == str(tmp_path / "Cart_1.P8.PNG")


class TestUploadJob:
    """Tests for UploadJob model."""

    @pytest.mark.django_db
    def test_progress_percent_uploading_phase(self):
        """Test progress calculation during uploading phase."""
        from library.models import UploadJob

        job = UploadJob.objects.create(
            files_total=10,
            files_uploaded=5,
            status=UploadJob.STATUS_UPLOADING,
        )

        assert job.progress_percent == 50

    @pytest.mark.django_db
    def test_progress_percent_processing_phase(self):
        """Test progress calculation during processing phase."""
        from library.models import UploadJob

        job = UploadJob.objects.create(
            files_total=10,
            games_added=3,
            games_skipped=2,
            games_failed=1,
            status=UploadJob.STATUS_PROCESSING,
        )

        # 6 processed out of 10
        assert job.progress_percent == 60

    @pytest.mark.django_db
    def test_progress_percent_completed(self):
        """Test progress is 100% when completed."""
        from library.models import UploadJob

        job = UploadJob.objects.create(
            files_total=10,
            status=UploadJob.STATUS_COMPLETED,
        )

        assert job.progress_percent == 100

    @pytest.mark.django_db
    def test_files_processed_property(self):
        """Test files_processed calculation."""
        from library.models import UploadJob

        job = UploadJob.objects.create(
            files_total=10,
            games_added=3,
            games_skipped=2,
            games_failed=1,
        )

        assert job.files_processed == 6


class TestDetectSystemsFromArchive:
    """Tests for detect_systems_from_archive function."""

    @pytest.mark.django_db
    def test_detects_gba_from_archive_extension(self, tmp_path):
        """Test that .gba files inside archives are detected."""
        import zipfile
        from library.upload import detect_systems_from_archive
        from library.models import System

        # Create a GBA system with exclusive extension
        system, _ = System.objects.get_or_create(
            slug="gba",
            defaults={
                "name": "Game Boy Advance",
                "exclusive_extensions": [".gba"],
                "extensions": [".gba"],
                "folder_names": ["GBA", "gba"],
            },
        )
        if ".gba" not in system.exclusive_extensions:
            system.exclusive_extensions = [".gba"]
            system.save()

        # Create a test zip with a .gba file
        archive_path = tmp_path / "test.zip"
        with zipfile.ZipFile(archive_path, "w") as zf:
            zf.writestr("Pokemon.gba", b"fake rom data")

        result = detect_systems_from_archive(str(archive_path))

        assert len(result) == 1
        [member] = result
        assert member.item.name == "Pokemon.gba"
        assert member.system is not None and member.system.slug == "gba"
        assert member.item.crc32  # Should have a CRC32 value

    @pytest.mark.django_db
    def test_skips_non_rom_files(self, tmp_path):
        """Test that non-ROM files are skipped."""
        import zipfile
        from library.upload import detect_systems_from_archive
        from library.models import System

        # Create a system
        System.objects.get_or_create(
            slug="gba",
            defaults={
                "name": "Game Boy Advance",
                "exclusive_extensions": [".gba"],
                "extensions": [".gba"],
                "folder_names": ["GBA"],
            },
        )

        # Create a zip with non-ROM files only
        archive_path = tmp_path / "readme.zip"
        with zipfile.ZipFile(archive_path, "w") as zf:
            zf.writestr("readme.txt", b"some text")
            zf.writestr("image.png", b"fake png data")

        result = detect_systems_from_archive(str(archive_path))

        assert len(result) == 0

    @pytest.mark.django_db
    def test_detects_multiple_systems(self, tmp_path):
        """Test that files for multiple systems are detected."""
        import zipfile
        from library.upload import detect_systems_from_archive
        from library.models import System

        # Create multiple systems
        gba, _ = System.objects.get_or_create(
            slug="gba",
            defaults={
                "name": "Game Boy Advance",
                "exclusive_extensions": [".gba"],
                "extensions": [".gba"],
                "folder_names": ["GBA"],
            },
        )
        if ".gba" not in gba.exclusive_extensions:
            gba.exclusive_extensions = [".gba"]
            gba.save()

        nes, _ = System.objects.get_or_create(
            slug="nes",
            defaults={
                "name": "Nintendo Entertainment System",
                "exclusive_extensions": [".nes"],
                "extensions": [".nes"],
                "folder_names": ["NES"],
            },
        )
        if ".nes" not in nes.exclusive_extensions:
            nes.exclusive_extensions = [".nes"]
            nes.save()

        # Create a zip with files for multiple systems
        archive_path = tmp_path / "mixed.zip"
        with zipfile.ZipFile(archive_path, "w") as zf:
            zf.writestr("Pokemon.gba", b"gba rom data")
            zf.writestr("Mario.nes", b"nes rom data")

        result = detect_systems_from_archive(str(archive_path))

        assert len(result) == 2
        systems = {member.system.slug for member in result if member.system}
        assert systems == {"gba", "nes"}

    @pytest.mark.django_db
    def test_returns_empty_for_invalid_archive(self, tmp_path):
        """Test that invalid archives return empty list."""
        from library.upload import detect_systems_from_archive

        # Create a fake "archive" that isn't actually valid
        fake_archive = tmp_path / "not_real.zip"
        fake_archive.write_text("this is not a zip file")

        result = detect_systems_from_archive(str(fake_archive))

        assert result == []

    def test_reports_unidentified_rom_files(self, tmp_path, gba_system):
        """ROM files no extension or hash identifies are listed without a system."""
        import zipfile
        from library.upload import detect_systems_from_archive

        archive_path = tmp_path / "mixed.zip"
        with zipfile.ZipFile(archive_path, "w") as zf:
            zf.writestr("Alpha.gba", b"gba rom data")
            zf.writestr("Hacks/Beta (Hack).bin", b"unknown rom data")
            zf.writestr("readme.txt", b"some text")
            zf.writestr("Nested.zip", b"nested archive")

        with patch("library.upload.identify_system_by_hash", return_value=None):
            result = detect_systems_from_archive(str(archive_path))

        assert [(member.item.name, member.system) for member in result] == [
            ("Alpha.gba", gba_system),
            ("Hacks/Beta (Hack).bin", None),
        ]


class TestIdentifyRomByHash:
    """Tests for identify_rom_by_hash function."""

    @pytest.mark.django_db
    def test_returns_none_for_unknown_hash(self, tmp_path):
        """Test that unknown hashes return None."""
        from library.upload import identify_rom_by_hash

        # Create a file with random content (won't be in Hasheous)
        test_file = tmp_path / "random.bin"
        test_file.write_bytes(b"random content that is not a known ROM")

        # Mock the Hasheous API to return None
        with patch("library.upload.identify_system_by_hash") as mock_identify:
            mock_identify.return_value = None
            result = identify_rom_by_hash(str(test_file))

        assert result is None

    @pytest.mark.django_db
    def test_handles_file_read_errors(self, tmp_path):
        """Test that file read errors return None."""
        from library.upload import identify_rom_by_hash

        # Try to read a non-existent file
        result = identify_rom_by_hash(str(tmp_path / "nonexistent.bin"))

        assert result is None

    @pytest.mark.django_db
    def test_uses_internal_sha1_for_chd_files(self, tmp_path):
        """Test that CHD files use internal SHA1 instead of file CRC32."""
        from library.upload import identify_rom_by_hash
        from library.models import System

        # Create a PS1 system
        ps1, _ = System.objects.get_or_create(
            slug="ps1",
            defaults={
                "name": "PlayStation",
                "extensions": [".chd", ".bin", ".cue"],
                "folder_names": ["PS1", "PlayStation"],
            },
        )

        # Create a fake CHD file
        test_file = tmp_path / "game.chd"
        test_file.write_bytes(b"fake chd content")

        # Mock CHD detection and SHA1 extraction (patch at source since imported inside function)
        with (
            patch("library.chd.is_chd_file") as mock_is_chd,
            patch("library.chd.extract_chd_sha1") as mock_extract,
            patch("library.upload.identify_system_by_hash") as mock_identify,
        ):
            mock_is_chd.return_value = True
            mock_extract.return_value = "7cfabe8b3589bc037eb7daf5e4bce27f15eb2d4c"
            mock_identify.return_value = ps1

            result = identify_rom_by_hash(str(test_file))

            # Verify SHA1 was used (not CRC32)
            mock_extract.assert_called_once_with(str(test_file))
            mock_identify.assert_called_once_with(
                sha1="7cfabe8b3589bc037eb7daf5e4bce27f15eb2d4c"
            )
            assert result == ps1

    @pytest.mark.django_db
    def test_returns_none_when_chd_sha1_extraction_fails(self, tmp_path):
        """Test that CHD files return None if SHA1 extraction fails."""
        from library.upload import identify_rom_by_hash

        # Create a fake CHD file
        test_file = tmp_path / "game.chd"
        test_file.write_bytes(b"fake chd content")

        # Mock CHD detection to return True but SHA1 extraction to fail
        with (
            patch("library.chd.is_chd_file") as mock_is_chd,
            patch("library.chd.extract_chd_sha1") as mock_extract,
        ):
            mock_is_chd.return_value = True
            mock_extract.return_value = None  # Extraction failed

            result = identify_rom_by_hash(str(test_file))

            assert result is None

    @pytest.mark.django_db
    def test_uses_crc32_for_non_chd_files(self, tmp_path):
        """Test that non-CHD files use CRC32."""
        from library.upload import identify_rom_by_hash
        from library.models import System

        # Create a GBA system
        gba, _ = System.objects.get_or_create(
            slug="gba",
            defaults={
                "name": "Game Boy Advance",
                "extensions": [".gba"],
                "folder_names": ["GBA"],
            },
        )

        # Create a regular ROM file
        test_file = tmp_path / "game.gba"
        test_file.write_bytes(b"fake gba content")

        # Mock the hash lookup
        with (
            patch("library.upload.compute_file_crc32") as mock_crc,
            patch("library.upload.identify_system_by_hash") as mock_identify,
        ):
            mock_crc.return_value = "12345678"
            mock_identify.return_value = gba

            result = identify_rom_by_hash(str(test_file))

            # Verify CRC32 was used
            mock_crc.assert_called_once()
            mock_identify.assert_called_once_with(crc32="12345678")
            assert result == gba


class TestIdentifySystemByHash:
    """Tests for identify_system_by_hash function."""

    @pytest.mark.django_db
    def test_returns_system_on_match(self):
        """Test that matching hash returns correct system."""
        from library.upload import identify_system_by_hash
        from library.models import System

        # Create a system that matches Hasheous platform
        gba, _ = System.objects.get_or_create(
            slug="gba",
            defaults={
                "name": "Game Boy Advance",
                "extensions": [".gba"],
                "folder_names": ["GBA"],
            },
        )

        # Mock the Hasheous API
        with patch(
            "library.lookup.hasheous.HasheousLookupService._api_lookup"
        ) as mock_api:
            mock_api.return_value = {
                "name": "Test Game",
                "platform": {"name": "Nintendo Game Boy Advance"},
            }

            result = identify_system_by_hash(crc32="12345678")

        assert result is not None
        assert result.slug == "gba"

    @pytest.mark.django_db
    def test_returns_none_for_unknown_platform(self):
        """Test that unknown platforms return None."""
        from library.upload import identify_system_by_hash

        # Mock the Hasheous API with unknown platform
        with patch(
            "library.lookup.hasheous.HasheousLookupService._api_lookup"
        ) as mock_api:
            mock_api.return_value = {
                "name": "Test Game",
                "platform": {"name": "Unknown Console XYZ"},
            }

            result = identify_system_by_hash(crc32="12345678")

        assert result is None

    @pytest.mark.django_db
    def test_returns_none_when_no_hash_provided(self):
        """Test that no hash returns None."""
        from library.upload import identify_system_by_hash

        result = identify_system_by_hash()

        assert result is None


class TestImportWholeArchive:
    """Tests for the _import_whole_archive task function."""

    @pytest.mark.django_db
    def test_stores_member_crc_not_archive_crc(self, tmp_path, gba_system, monkeypatch):
        """Uploaded single-game archives identify by the inner member's CRC."""
        import zlib
        import zipfile

        from library.archive import list_archive_contents
        from library.models import ROM, Setting
        from library.scanner import filter_rom_files_in_archive
        from library.tasks import _import_whole_archive

        library = tmp_path / "library"
        Setting.objects.create(key="library_root", value=str(library))
        monkeypatch.setattr(
            "library.tasks.queue_game_followup",
            lambda game, use_hasheous, fetch_metadata: (False, True),
        )

        archive_path = tmp_path / "Pokemon - Red.zip"
        with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_STORED) as zf:
            zf.writestr("Pokemon - Red.gba", b"fake gba rom data")

        rom_files = filter_rom_files_in_archive(
            list_archive_contents(str(archive_path)), gba_system
        )
        member_crc = rom_files[0].crc32

        # Guard: the outer archive CRC differs from the member CRC, so the
        # assertion below cannot pass by accident
        outer_crc = format(zlib.crc32(archive_path.read_bytes()) & 0xFFFFFFFF, "08x")
        assert outer_crc != member_crc

        result = _import_whole_archive(
            str(archive_path),
            "Pokemon - Red.zip",
            gba_system,
            fetch_metadata=False,
            member=rom_files[0],
        )

        assert result["success"] is True
        rom = ROM.objects.get(file_name="Pokemon - Red.zip")
        assert rom.crc32 == member_crc
        assert rom.archive_path == str(library / gba_system.slug / "Pokemon - Red.zip")
        assert rom.path_in_archive == "Pokemon - Red.gba"


class TestImportRomFile:
    """Tests for the _import_rom_file task function."""

    @pytest.mark.django_db
    def test_chd_upload_stores_header_sha1(self, tmp_path, ps1_system, monkeypatch):
        """Uploaded CHD files identify by the internal header SHA1, not the container CRC."""
        import struct

        from library.models import ROM, Setting
        from library.tasks import _import_rom_file

        library = tmp_path / "library"
        Setting.objects.create(key="library_root", value=str(library))
        monkeypatch.setattr(
            "library.tasks.queue_game_followup",
            lambda game, use_hasheous, fetch_metadata: (False, True),
        )

        # Minimal CHD v5 header carrying the internal disc SHA1
        sha1_hex = "5e9463fa3c0181d4fc7cf3354c50893ab6ad37d2"
        header = bytearray(124)
        header[0:8] = b"MComprHD"
        header[8:16] = struct.pack(">II", 124, 5)  # header length, version 5
        header[84:104] = bytes.fromhex(sha1_hex)
        chd_path = tmp_path / "Game.chd"
        chd_path.write_bytes(bytes(header))

        result = _import_rom_file(
            str(chd_path), "Game.chd", ps1_system, fetch_metadata=False
        )

        assert result["success"] is True
        rom = ROM.objects.get(file_name="Game.chd")
        assert rom.sha1 == sha1_hex
        assert rom.crc32 == ""  # CHD container CRC is not useful for lookup

    @pytest.mark.django_db
    def test_regular_upload_stores_crc32(self, tmp_path, gba_system, monkeypatch):
        """Non-CHD uploads still store the whole-file CRC32."""
        from library.archive import compute_file_crc32
        from library.models import ROM, Setting
        from library.tasks import _import_rom_file

        library = tmp_path / "library"
        Setting.objects.create(key="library_root", value=str(library))
        monkeypatch.setattr(
            "library.tasks.queue_game_followup",
            lambda game, use_hasheous, fetch_metadata: (False, True),
        )

        rom_path = tmp_path / "Pokemon - Red.gba"
        rom_path.write_bytes(b"fake gba rom data")

        result = _import_rom_file(
            str(rom_path), "Pokemon - Red.gba", gba_system, fetch_metadata=False
        )

        assert result["success"] is True
        rom = ROM.objects.get(file_name="Pokemon - Red.gba")
        # The upload moved the source file into the library; hash it there
        assert rom.file_path == str(library / gba_system.slug / "Pokemon - Red.gba")
        assert not rom_path.exists()
        assert rom.crc32 == compute_file_crc32(rom.file_path)
        assert rom.sha1 == ""


class TestCheckDuplicatesEndpoint:
    """Tests for check_duplicates view endpoint."""

    @pytest.mark.django_db
    def test_detects_duplicate_by_name_and_size(self, client):
        """Test that existing ROMs are detected as duplicates with game info."""
        from library.models import System, Game, ROMSet, ROM

        # Create a ROM in the database
        system, _ = System.objects.get_or_create(
            slug="gba",
            defaults={
                "name": "GBA",
                "extensions": [".gba"],
                "folder_names": ["GBA"],
            },
        )
        game = Game.objects.create(name="Test Game", system=system)
        romset = ROMSet.objects.create(game=game, region="USA")
        ROM.objects.create(
            rom_set=romset,
            file_path="/test/existing.gba",
            file_name="existing.gba",
            file_size=1024,
        )

        # Check for duplicates
        response = client.post(
            "/upload/check-duplicates/",
            data=[
                {"name": "existing.gba", "size": 1024},  # Should be duplicate
                {"name": "new_game.gba", "size": 2048},  # Should not be duplicate
            ],
            content_type="application/json",
        )

        assert response.status_code == 200
        data = response.json()
        # Duplicate returns game info with system details
        dup_info = data["duplicates"]["existing.gba"]
        assert dup_info is not None
        assert dup_info["game_id"] == game.pk
        assert dup_info["game_name"] == "Test Game"
        assert dup_info["system_slug"] == "gba"
        assert dup_info["has_icon"] is False
        # Non-duplicate returns None
        assert data["duplicates"]["new_game.gba"] is None

    @pytest.mark.django_db
    def test_same_name_different_size_not_duplicate(self, client):
        """Test that same filename with different size is not a duplicate."""
        from library.models import System, Game, ROMSet, ROM

        system, _ = System.objects.get_or_create(
            slug="gba",
            defaults={
                "name": "GBA",
                "extensions": [".gba"],
                "folder_names": ["GBA"],
            },
        )
        game = Game.objects.create(name="Test Game 2", system=system)
        romset = ROMSet.objects.create(game=game, region="USA")
        ROM.objects.create(
            rom_set=romset,
            file_path="/test/game.gba",
            file_name="game.gba",
            file_size=1024,
        )

        # Check with different size
        response = client.post(
            "/upload/check-duplicates/",
            data=[{"name": "game.gba", "size": 2048}],
            content_type="application/json",
        )

        assert response.status_code == 200
        data = response.json()
        assert data["duplicates"]["game.gba"] is None

    @pytest.mark.django_db
    def test_handles_empty_list(self, client):
        """Test that empty list returns empty duplicates."""
        response = client.post(
            "/upload/check-duplicates/",
            data=[],
            content_type="application/json",
        )

        assert response.status_code == 200
        data = response.json()
        assert data["duplicates"] == {}

    @pytest.mark.django_db
    def test_rejects_invalid_json(self, client):
        """Test that invalid JSON returns error."""
        response = client.post(
            "/upload/check-duplicates/",
            data="not valid json",
            content_type="application/json",
        )

        assert response.status_code == 400
        data = response.json()
        assert "error" in data

    @pytest.mark.django_db
    def test_rejects_non_list_input(self, client):
        """Test that non-list input returns error."""
        response = client.post(
            "/upload/check-duplicates/",
            data={"name": "test.gba", "size": 1024},
            content_type="application/json",
        )

        assert response.status_code == 400
        data = response.json()
        assert data["error"] == "Expected list of files"


class TestMoveUploadedFile:
    def test_concurrent_same_name_uploads_keep_both_files(self, tmp_path, monkeypatch):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier, local

        from library import upload

        destination = tmp_path / "library"
        destination.mkdir()
        sources = [tmp_path / "first.tmp", tmp_path / "second.tmp"]
        for index, source in enumerate(sources):
            source.write_bytes(f"ROM {index}".encode())
        barrier = Barrier(2)
        thread_state = local()
        get_unique_filepath = upload.get_unique_filepath

        def contested_filename(dest_dir, filename):
            candidate = get_unique_filepath(dest_dir, filename)
            if not getattr(thread_state, "waited", False):
                thread_state.waited = True
                barrier.wait(timeout=5)
            return candidate

        monkeypatch.setattr(upload, "get_unique_filepath", contested_filename)
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(
                executor.map(
                    lambda source: upload.move_uploaded_file(
                        str(source), str(destination), "game.gba"
                    ),
                    sources,
                )
            )

        assert len(set(results)) == 2
        assert {Path(path).read_bytes() for path in results} == {b"ROM 0", b"ROM 1"}
        assert all(not source.exists() for source in sources)

    def test_failed_move_preserves_source_and_removes_partial_destination(
        self, tmp_path, monkeypatch
    ):
        from library import upload

        source = tmp_path / "source.tmp"
        source.write_bytes(b"original ROM")
        destination = tmp_path / "library"
        destination.mkdir()

        def failed_move(source_path, destination_path):
            Path(destination_path).write_bytes(b"partial")
            raise OSError("disk full")

        monkeypatch.setattr(upload.shutil, "move", failed_move)
        with pytest.raises(OSError, match="disk full"):
            upload.move_uploaded_file(str(source), str(destination), "game.gba")

        assert source.read_bytes() == b"original ROM"
        assert list(destination.iterdir()) == []

    def test_cross_filesystem_move_keeps_content(self, tmp_path, monkeypatch):
        import errno

        from library import upload

        source = tmp_path / "source.tmp"
        source.write_bytes(b"ROM contents")
        destination = tmp_path / "library"
        destination.mkdir()

        def cross_device_rename(*args):
            raise OSError(errno.EXDEV, "Cross-device link")

        monkeypatch.setattr(upload.shutil.os, "rename", cross_device_rename)
        result = upload.move_uploaded_file(str(source), str(destination), "game.gba")

        assert Path(result).read_bytes() == b"ROM contents"
        assert not source.exists()

    def test_file_appears_under_its_name_only_when_complete(
        self, tmp_path, monkeypatch
    ):
        """A scan running during a slow copy must not import a partial ROM."""
        from library import upload
        from library.extensions import get_full_extension

        source = tmp_path / "source.tmp"
        source.write_bytes(b"ROM contents")
        destination = tmp_path / "library"
        destination.mkdir()
        during_copy: list[str] = []
        move = upload.shutil.move

        def slow_copy(source_path, destination_path):
            during_copy.extend(path.name for path in destination.iterdir())
            return move(source_path, destination_path)

        monkeypatch.setattr(upload.shutil, "move", slow_copy)
        result = upload.move_uploaded_file(str(source), str(destination), "game.gba")

        assert all(
            name.startswith(".") and get_full_extension(name) != ".gba"
            for name in during_copy
        )
        assert Path(result).read_bytes() == b"ROM contents"
        assert [path.name for path in destination.iterdir()] == ["game.gba"]

    def test_private_temp_file_becomes_readable_in_the_library(self, tmp_path):
        """Files extracted from archives start as 0600 temp files."""
        import os

        from library.upload import move_uploaded_file

        source = tmp_path / "source.tmp"
        source.write_bytes(b"ROM contents")
        source.chmod(0o600)
        umask = os.umask(0o022)
        try:
            result = move_uploaded_file(str(source), str(tmp_path), "game.gba")
        finally:
            os.umask(umask)

        assert Path(result).stat().st_mode & 0o777 == 0o644

    def test_dangling_symlink_does_not_get_overwritten(self, tmp_path):
        from library.upload import move_uploaded_file

        source = tmp_path / "source.tmp"
        source.write_bytes(b"ROM contents")
        destination = tmp_path / "library"
        destination.mkdir()
        link = destination / "game.gba"
        link.symlink_to(tmp_path / "missing.gba")

        result = move_uploaded_file(str(source), str(destination), "game.gba")

        assert Path(result).name == "game_1.gba"
        assert link.is_symlink()
        assert not (tmp_path / "missing.gba").exists()

    @pytest.mark.parametrize("filename", ["", ".", "..", "../game.gba", "/game.gba"])
    def test_directory_paths_are_rejected(self, tmp_path, filename):
        from library.upload import move_uploaded_file

        with pytest.raises(ValueError):
            move_uploaded_file("source", str(tmp_path), filename)
