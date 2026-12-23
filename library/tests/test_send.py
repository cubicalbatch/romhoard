"""Tests for FTP/SFTP send functionality."""

import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from library.tests.test_bundle_references import (
    GOODMERGE_DUMPS,
    PER_DISC_FOLDERS,
    WHOLE_ARCHIVE_GAMES,
    scan_archives,
    scan_whole_archive_game,
)


class TestFTPClientTestWrite:
    """Test FTPClient.test_write() creates parent directories."""

    def test_ftp_test_write_creates_parent_directories(self):
        """Bug #1: FTP test_write should create parent directories before writing.

        When the test path includes subdirectories (e.g., '/Roms/.romhoard_test'),
        FTP should create the parent directory first, just like SFTP does.
        """
        from library.send import FTPClient

        # Create FTP client
        client = FTPClient(
            host="test.example.com",
            port=21,
            user="user",
            password="pass",
            use_tls=False,
        )

        # Mock the FTP connection
        mock_ftp = MagicMock()
        client.ftp = mock_ftp

        # Simulate directories not existing: cwd raises error, mkd succeeds
        from ftplib import error_perm

        mock_ftp.cwd.side_effect = [
            None,  # The FTP root exists.
            error_perm("Directory does not exist"),
            None,  # Roms exists after mkd.
            error_perm("Directory does not exist"),
            None,  # subfolder exists after mkd.
        ]

        # Test path with subdirectory
        test_path = "/Roms/subfolder/.romhoard_test"

        # Call test_write
        assert client.test_write(test_path) == (True, "")

        # Verify ensure_directory was called for parent path
        # After cwd fails, mkd should be called to create directories
        calls = mock_ftp.mkd.call_args_list
        assert len(calls) >= 1, "ensure_directory should call mkd for parent dirs"

        # Check that storbinary was called
        assert mock_ftp.storbinary.called

    def test_ftp_test_write_with_root_path(self):
        """FTP test_write should work with paths at root level."""
        from library.send import FTPClient

        client = FTPClient(
            host="test.example.com",
            port=21,
            user="user",
            password="pass",
            use_tls=False,
        )

        mock_ftp = MagicMock()
        client.ftp = mock_ftp

        # Test path at root (no parent directory)
        test_path = ".romhoard_test"

        # Call test_write
        client.test_write(test_path)

        # Should NOT call mkd for root-level file
        assert not mock_ftp.mkd.called

        # Should still call storbinary
        assert mock_ftp.storbinary.called


class TestSFTPClientTestWrite:
    """Test SFTPClient.test_write() for reference (already works)."""

    def test_sftp_test_write_creates_parent_directories(self):
        """SFTP test_write already creates parent directories - verify it still works."""
        from library.send import SFTPClient

        client = SFTPClient(
            host="test.example.com",
            port=22,
            user="user",
            password="pass",
        )

        # Mock the SFTP connection
        mock_sftp = MagicMock()
        client.sftp = mock_sftp

        # Test path with subdirectory
        test_path = "/Roms/subfolder/.romhoard_test"

        # Call test_write
        client.test_write(test_path)

        # Verify mkdir was called for parent directories
        calls = mock_sftp.mkdir.call_args_list
        assert len(calls) >= 1, "ensure_directory should create parent dirs"

        # Check that open was called for writing
        assert mock_sftp.open.called

    def test_sftp_ensure_directory_absolute_path(self):
        """Verify that ensure_directory handles absolute paths correctly."""
        from library.send import SFTPClient

        client = SFTPClient(
            host="test.example.com",
            port=22,
            user="user",
            password="pass",
        )

        mock_sftp = MagicMock()
        client.sftp = mock_sftp

        # Test absolute path
        test_path = "/mnt/SDCARD/Roms/5200"

        # Call ensure_directory
        client.ensure_directory(test_path)

        # Verify mkdir was called with absolute paths
        calls = [call.args[0] for call in mock_sftp.mkdir.call_args_list]
        assert "/mnt" in calls
        assert "/mnt/SDCARD" in calls
        assert "/mnt/SDCARD/Roms" in calls
        assert "/mnt/SDCARD/Roms/5200" in calls
        # Ensure no relative paths were tried
        assert "mnt" not in calls


class TestSendGamesToDevice:
    """Test send_games_to_device ROM selection."""

    @pytest.fixture
    def mock_device(self, db):
        """Create a mock device for testing."""
        from devices.models import Device

        device = Device.objects.create(
            name="Test Device",
            slug="test-device",
            transfer_type=Device.TRANSFER_FTP,
            transfer_host="test.example.com",
            transfer_port=21,
            transfer_user="user",
        )
        device.transfer_password = "pass"
        device.save()
        return device

    @pytest.fixture
    def game_with_multiple_romsets(self, db):
        """Create a game with multiple ROMSets to test default selection."""
        from library.models import Game, ROM, ROMSet, System

        system, _ = System.objects.get_or_create(
            slug="gba",
            defaults={
                "name": "Game Boy Advance",
                "extensions": [".gba"],
                "folder_names": ["GBA"],
            },
        )
        game = Game.objects.create(name="Multi-ROMSet Game", system=system)

        # Create USA ROMSet (should be default based on region priority)
        romset_usa = ROMSet.objects.create(game=game, region="USA")
        ROM.objects.create(
            rom_set=romset_usa,
            file_path="/test/game_usa.gba",
            file_name="game_usa.gba",
            file_size=1024,
        )

        # Create Japan ROMSet (should NOT be sent)
        romset_japan = ROMSet.objects.create(game=game, region="Japan")
        ROM.objects.create(
            rom_set=romset_japan,
            file_path="/test/game_japan.gba",
            file_name="game_japan.gba",
            file_size=1024,
        )

        # Create Europe ROMSet (should NOT be sent)
        romset_europe = ROMSet.objects.create(game=game, region="Europe")
        ROM.objects.create(
            rom_set=romset_europe,
            file_path="/test/game_europe.gba",
            file_name="game_europe.gba",
            file_size=1024,
        )

        return game

    def test_send_games_uses_default_romset_only(
        self, mock_device, game_with_multiple_romsets
    ):
        """Bug #2: Send should only send the default ROMSet, not all ROMs.

        When sending by game (not specific ROM), the send function should
        use get_default_romset() to select only the best ROMSet's ROMs,
        just like the download feature does.
        """
        from library.send import send_games_to_device

        game = game_with_multiple_romsets

        # Mock the transfer client to avoid actual FTP connection
        with patch("library.send.create_transfer_client") as mock_create_client:
            mock_client = MagicMock()
            mock_client.connect.return_value = (True, "")
            mock_client.test_write.return_value = (True, "")
            mock_client.get_remote_size.return_value = None
            mock_create_client.return_value = mock_client

            # Mock get_rom_file to avoid file access
            with patch("library.send.get_rom_file") as mock_get_rom:
                # Make get_rom_file raise to see which ROMs it tries to send
                roms_attempted = []

                def track_rom_access(rom, member=None, temp_dir=None):
                    roms_attempted.append(rom.file_name)
                    raise FileNotFoundError("Test - tracking only")

                mock_get_rom.side_effect = track_rom_access

                # Send the game (not specific ROM)
                try:
                    send_games_to_device(
                        games=[game],
                        device=mock_device,
                    )
                except Exception:
                    pass  # Expected due to mocking

                # Bug: Before fix, all 3 ROMs would be attempted
                # After fix: Only 1 ROM (from default ROMSet) should be attempted
                assert len(roms_attempted) == 1, (
                    f"Expected 1 ROM (default ROMSet only), "
                    f"but got {len(roms_attempted)}: {roms_attempted}"
                )

    def test_send_specific_roms_sends_all_provided(
        self, mock_device, game_with_multiple_romsets
    ):
        """When specific ROMs are provided, all should be sent."""
        from library.models import ROM
        from library.send import send_games_to_device

        game = game_with_multiple_romsets
        all_roms = list(ROM.objects.filter(rom_set__game=game))

        with patch("library.send.create_transfer_client") as mock_create_client:
            mock_client = MagicMock()
            mock_client.connect.return_value = (True, "")
            mock_client.test_write.return_value = (True, "")
            mock_client.get_remote_size.return_value = None
            mock_create_client.return_value = mock_client

            with patch("library.send.get_rom_file") as mock_get_rom:
                roms_attempted = []

                def track_rom_access(rom, member=None, temp_dir=None):
                    roms_attempted.append(rom.file_name)
                    raise FileNotFoundError("Test - tracking only")

                mock_get_rom.side_effect = track_rom_access

                # Send specific ROMs (all of them)
                try:
                    send_games_to_device(
                        games=[game],
                        device=mock_device,
                        roms=all_roms,  # Explicit list of ROMs
                    )
                except Exception:
                    pass

                # When specific ROMs provided, all should be sent
                assert len(roms_attempted) == 3, (
                    f"Expected all 3 ROMs when explicitly provided, "
                    f"but got {len(roms_attempted)}: {roms_attempted}"
                )


class TestFTPClientGetRemoteSize:
    """Test FTPClient.get_remote_size() handles missing directories gracefully."""

    def test_get_remote_size_returns_none_when_directory_missing(self):
        """Bug: get_remote_size raises 550 when parent directory doesn't exist.

        When sending to a new console system for the first time, the system
        folder doesn't exist on the FTP server yet. get_remote_size should
        return None (file doesn't exist) instead of raising an error.
        """
        from ftplib import error_perm

        from library.send import FTPClient

        client = FTPClient(
            host="test.example.com",
            port=21,
            user="user",
            password="pass",
            use_tls=False,
        )

        mock_ftp = MagicMock()
        client.ftp = mock_ftp

        # Simulate the system folder not existing: cwd raises 550
        mock_ftp.cwd.side_effect = error_perm("550 Failed to change directory.")

        # Should return None, not raise an exception
        result = client.get_remote_size("/Roms/SG1000/Game.sg")
        assert result is None

    def test_get_remote_size_returns_none_when_file_missing(self):
        """get_remote_size should return None when directory exists but file doesn't."""
        from ftplib import error_perm

        from library.send import FTPClient

        client = FTPClient(
            host="test.example.com",
            port=21,
            user="user",
            password="pass",
            use_tls=False,
        )

        mock_ftp = MagicMock()
        client.ftp = mock_ftp

        # Directory exists (cwd succeeds), but file doesn't (size raises error_perm)
        mock_ftp.cwd.return_value = None
        mock_ftp.size.side_effect = error_perm("550 File not found.")

        result = client.get_remote_size("/Roms/SG1000/Game.sg")
        assert result is None

    def test_get_remote_size_returns_size_when_file_exists(self):
        """get_remote_size should return file size when file exists."""
        from library.send import FTPClient

        client = FTPClient(
            host="test.example.com",
            port=21,
            user="user",
            password="pass",
            use_tls=False,
        )

        mock_ftp = MagicMock()
        client.ftp = mock_ftp

        mock_ftp.cwd.return_value = None
        mock_ftp.size.return_value = 12345

        result = client.get_remote_size("/Roms/SG1000/Game.sg")
        assert result == 12345


class TestFTPClientKeepalive:
    """Test FTPClient keepalive methods."""

    def test_is_connected_returns_true_when_noop_succeeds(self):
        """is_connected should return True when NOOP command succeeds."""
        from library.send import FTPClient

        client = FTPClient(
            host="test.example.com",
            port=21,
            user="user",
            password="pass",
        )

        mock_ftp = MagicMock()
        client.ftp = mock_ftp

        assert client.is_connected() is True
        mock_ftp.voidcmd.assert_called_with("NOOP")

    def test_is_connected_returns_false_when_ftp_is_none(self):
        """is_connected should return False when ftp is None."""
        from library.send import FTPClient

        client = FTPClient(
            host="test.example.com",
            port=21,
            user="user",
            password="pass",
        )
        client.ftp = None

        assert client.is_connected() is False

    def test_is_connected_returns_false_when_noop_fails(self):
        """is_connected should return False when NOOP raises exception."""
        from library.send import FTPClient

        client = FTPClient(
            host="test.example.com",
            port=21,
            user="user",
            password="pass",
        )

        mock_ftp = MagicMock()
        mock_ftp.voidcmd.side_effect = Exception("Connection lost")
        client.ftp = mock_ftp

        assert client.is_connected() is False

    def test_send_keepalive_returns_true_on_success(self):
        """send_keepalive should return True when NOOP succeeds."""
        from library.send import FTPClient

        client = FTPClient(
            host="test.example.com",
            port=21,
            user="user",
            password="pass",
        )

        mock_ftp = MagicMock()
        client.ftp = mock_ftp

        assert client.send_keepalive() is True
        mock_ftp.voidcmd.assert_called_with("NOOP")

    def test_send_keepalive_returns_false_on_failure(self):
        """send_keepalive should return False when NOOP fails."""
        from library.send import FTPClient

        client = FTPClient(
            host="test.example.com",
            port=21,
            user="user",
            password="pass",
        )

        mock_ftp = MagicMock()
        mock_ftp.voidcmd.side_effect = Exception("Timeout")
        client.ftp = mock_ftp

        assert client.send_keepalive() is False

    def test_close_sets_ftp_to_none(self):
        """close() should set ftp to None after closing."""
        from library.send import FTPClient

        client = FTPClient(
            host="test.example.com",
            port=21,
            user="user",
            password="pass",
        )

        mock_ftp = MagicMock()
        client.ftp = mock_ftp

        client.close()

        assert client.ftp is None
        mock_ftp.quit.assert_called_once()


class TestSFTPClientKeepalive:
    """Test SFTPClient keepalive methods."""

    def test_is_connected_returns_true_when_stat_succeeds(self):
        """is_connected should return True when stat command succeeds."""
        from library.send import SFTPClient

        client = SFTPClient(
            host="test.example.com",
            port=22,
            user="user",
            password="pass",
        )

        mock_sftp = MagicMock()
        client.sftp = mock_sftp
        client.client = MagicMock()

        assert client.is_connected() is True
        mock_sftp.stat.assert_called_with(".")

    def test_is_connected_returns_false_when_sftp_is_none(self):
        """is_connected should return False when sftp is None."""
        from library.send import SFTPClient

        client = SFTPClient(
            host="test.example.com",
            port=22,
            user="user",
            password="pass",
        )
        client.sftp = None
        client.client = None

        assert client.is_connected() is False

    def test_is_connected_returns_false_when_stat_fails(self):
        """is_connected should return False when stat command fails."""
        from library.send import SFTPClient

        client = SFTPClient(
            host="test.example.com",
            port=22,
            user="user",
            password="pass",
        )

        mock_sftp = MagicMock()
        mock_sftp.stat.side_effect = Exception("Socket closed")
        client.sftp = mock_sftp
        client.client = MagicMock()

        assert client.is_connected() is False

    def test_send_keepalive_returns_true_on_success(self):
        """send_keepalive should return True when stat succeeds."""
        from library.send import SFTPClient

        client = SFTPClient(
            host="test.example.com",
            port=22,
            user="user",
            password="pass",
        )

        mock_sftp = MagicMock()
        client.sftp = mock_sftp

        assert client.send_keepalive() is True
        mock_sftp.stat.assert_called_with(".")

    def test_send_keepalive_returns_false_on_failure(self):
        """send_keepalive should return False when stat fails."""
        from library.send import SFTPClient

        client = SFTPClient(
            host="test.example.com",
            port=22,
            user="user",
            password="pass",
        )

        mock_sftp = MagicMock()
        mock_sftp.stat.side_effect = Exception("Connection closed")
        client.sftp = mock_sftp

        assert client.send_keepalive() is False

    def test_close_sets_sftp_and_client_to_none(self):
        """close() should set sftp and client to None after closing."""
        from library.send import SFTPClient

        client = SFTPClient(
            host="test.example.com",
            port=22,
            user="user",
            password="pass",
        )

        mock_sftp = MagicMock()
        mock_ssh = MagicMock()
        client.sftp = mock_sftp
        client.client = mock_ssh

        client.close()

        assert client.sftp is None
        assert client.client is None
        mock_sftp.close.assert_called_once()
        mock_ssh.close.assert_called_once()


class TestKeepaliveDuring:
    """Test keepalive_during context manager."""

    def test_starts_and_stops_background_thread(self):
        """keepalive_during should start a thread that stops on exit."""
        from library.send import keepalive_during

        mock_client = MagicMock()
        mock_client.send_keepalive.return_value = True

        # Check active threads before
        initial_threads = threading.active_count()

        with keepalive_during(mock_client, interval=0.1):
            # Give thread time to start
            time.sleep(0.05)
            # Thread should be running
            assert threading.active_count() >= initial_threads

        # After exit, thread should have stopped
        time.sleep(0.1)
        assert threading.active_count() == initial_threads

    def test_sends_keepalive_periodically(self):
        """keepalive_during should send keepalive at interval."""
        from library.send import keepalive_during

        mock_client = MagicMock()
        mock_client.send_keepalive.return_value = True

        with keepalive_during(mock_client, interval=0.05):
            time.sleep(0.15)

        # Should have been called multiple times
        assert mock_client.send_keepalive.call_count >= 2

    def test_stops_on_keepalive_failure(self):
        """Thread should stop when keepalive fails."""
        from library.send import keepalive_during

        mock_client = MagicMock()
        mock_client.send_keepalive.return_value = False

        with keepalive_during(mock_client, interval=0.05):
            time.sleep(0.2)

        # Should have been called at least once, but thread stops on failure
        assert mock_client.send_keepalive.call_count >= 1


class TestReconnectOnFailure:
    """Test automatic reconnection when connection is lost."""

    def test_reconnect_calls_close_then_connect(self):
        """reconnect() should close then reconnect."""
        from library.send import FTPClient

        client = FTPClient(
            host="test.example.com",
            port=21,
            user="user",
            password="pass",
        )

        mock_ftp = MagicMock()
        client.ftp = mock_ftp

        # Mock connect to succeed
        with patch.object(client, "connect", return_value=(True, "")) as mock_connect:
            success, error = client.reconnect()

        assert success is True
        assert error == ""
        mock_ftp.quit.assert_called_once()  # close was called
        mock_connect.assert_called_once()  # connect was called

    def test_reconnect_returns_failure_if_connect_fails(self):
        """reconnect() should return failure if connect fails."""
        from library.send import FTPClient

        client = FTPClient(
            host="test.example.com",
            port=21,
            user="user",
            password="pass",
        )

        mock_ftp = MagicMock()
        client.ftp = mock_ftp

        # Mock connect to fail
        with patch.object(
            client, "connect", return_value=(False, "Connection refused")
        ) as mock_connect:
            success, error = client.reconnect()

        assert success is False
        assert error == "Connection refused"
        mock_connect.assert_called_once()

    @pytest.fixture
    def mock_device(self, db):
        """Create a mock device for testing."""
        from devices.models import Device

        device = Device.objects.create(
            name="Test Device",
            slug="test-device-reconnect",
            transfer_type=Device.TRANSFER_FTP,
            transfer_host="test.example.com",
            transfer_port=21,
            transfer_user="user",
        )
        device.transfer_password = "pass"
        device.save()
        return device

    @pytest.fixture
    def game_with_rom(self, db):
        """Create a game with a single ROM."""
        from library.models import Game, ROM, ROMSet, System

        system, _ = System.objects.get_or_create(
            slug="nes",
            defaults={
                "name": "NES",
                "extensions": [".nes"],
                "folder_names": ["NES"],
            },
        )
        game = Game.objects.create(name="Test Game", system=system)
        romset = ROMSet.objects.create(game=game, region="USA")
        ROM.objects.create(
            rom_set=romset,
            file_path="/test/game.nes",
            file_name="game.nes",
            file_size=1024,
        )
        return game

    def test_reconnect_triggered_on_connection_loss(self, mock_device, game_with_rom):
        """Upload retry should reconnect when connection is lost."""
        from library.send import send_games_to_device

        with patch("library.send.create_transfer_client") as mock_create_client:
            mock_client = MagicMock()
            mock_client.connect.return_value = (True, "")
            mock_client.test_write.return_value = (True, "")
            mock_client.get_remote_size.return_value = None  # File doesn't exist

            # First call: connection is lost
            # Second call: reconnected successfully
            mock_client.is_connected.side_effect = [False, True]
            mock_client.reconnect.return_value = (True, "")

            mock_create_client.return_value = mock_client

            with patch("library.send.get_rom_file") as mock_get_rom:
                # Make get_rom_file succeed
                import tempfile

                with tempfile.NamedTemporaryFile(delete=False) as f:
                    f.write(b"ROM data")
                    temp_path = f.name

                try:

                    class FakeContextManager:
                        def __enter__(self):
                            return (temp_path, "game.nes")

                        def __exit__(self, *args):
                            pass

                    mock_get_rom.return_value = FakeContextManager()

                    # Run the send
                    send_games_to_device(
                        games=[game_with_rom],
                        device=mock_device,
                    )

                    # Verify reconnect was called due to is_connected returning False
                    mock_client.reconnect.assert_called_once()
                finally:
                    import os

                    os.unlink(temp_path)


class TestFTPDirectorySafety:
    def test_failed_directory_creation_never_uploads_in_parent(self):
        from ftplib import error_perm

        from library.send import FTPClient

        client = FTPClient("example.com", 21, "user", "password")
        client.ftp = MagicMock()

        def cwd(path):
            if path != "/":
                raise error_perm("550 denied")

        client.ftp.cwd.side_effect = cwd
        client.ftp.mkd.side_effect = error_perm("550 denied")

        success, _ = client.test_write("/Roms/nes/.romhoard_test")

        assert success is False
        client.ftp.storbinary.assert_not_called()

    def test_upload_navigates_to_requested_directory(self, tmp_path):
        from library.send import FTPClient

        local = tmp_path / "game.gba"
        local.write_bytes(b"ROM")
        client = FTPClient("example.com", 21, "user", "password")
        client.ftp = MagicMock()
        client._current_dir = "Images"

        client.upload_file(str(local), "/Roms/gba/game.gba")

        assert [call.args[0] for call in client.ftp.cwd.call_args_list] == [
            "/",
            "Roms",
            "gba",
        ]
        client.ftp.storbinary.assert_called_once()

    def test_initial_root_navigation_is_not_skipped(self):
        from library.send import FTPClient

        client = FTPClient("example.com", 21, "user", "password")
        client.ftp = MagicMock()

        client.ensure_directory("Roms")

        assert [call.args[0] for call in client.ftp.cwd.call_args_list] == ["/", "Roms"]


class TestTransferIntegrity:
    @pytest.fixture
    def transfer(self, tmp_path):
        from types import SimpleNamespace

        local = tmp_path / "game.gba"
        local.write_bytes(b"ROM content")
        game = SimpleNamespace(
            pk=1, name="Test Game", system=SimpleNamespace(slug="gba")
        )
        rom = SimpleNamespace(
            file_name="game.gba",
            file_size=local.stat().st_size,
            is_archived=False,
            rom_set_id=1,
            disc=None,
        )
        device = MagicMock()
        device.include_images = False
        device.get_system_folder.return_value = "gba"
        device.use_game_folders_for_system.return_value = False
        device.get_effective_transfer_path.side_effect = lambda path: f"Roms/{path}"
        client = MagicMock()
        client.connect.return_value = (True, "")
        client.test_write.return_value = (True, "")
        client.get_remote_size.return_value = None
        client.is_connected.return_value = True
        return local, game, rom, device, client

    def test_keepalive_stops_before_remote_operations(self, transfer):
        from contextlib import contextmanager

        from library.send import send_games_to_device

        local, game, rom, device, client = transfer
        keeping_alive = False

        @contextmanager
        def keepalive(_client):
            nonlocal keeping_alive
            keeping_alive = True
            try:
                yield
            finally:
                keeping_alive = False

        @contextmanager
        def extract(_rom, _member=None, _temp_dir=None):
            assert keeping_alive
            yield str(local), rom.file_name

        def upload(*_args):
            assert not keeping_alive, "keepalive must not race the upload connection"

        client.upload_file.side_effect = upload
        with (
            patch("library.send.get_send_files", return_value=[(game, rom, None)]),
            patch("library.send.create_transfer_client", return_value=client),
            patch("library.send.get_rom_file", extract),
            patch("library.send.keepalive_during", keepalive),
        ):
            uploaded, _, failed, _ = send_games_to_device([], device, max_retries=1)

        assert len(uploaded) == 1
        assert failed == []

    def test_retries_do_not_double_count_progress(self, transfer):
        from contextlib import nullcontext

        from library.send import send_games_to_device

        local, game, rom, device, client = transfer
        attempts = 0
        observed = []

        def upload(_local_path, _remote_path, callback):
            nonlocal attempts
            attempts += 1
            callback(5, rom.file_size)
            if attempts == 1:
                raise OSError("connection lost")
            callback(rom.file_size, rom.file_size)

        client.upload_file.side_effect = upload
        with (
            patch("library.send.get_send_files", return_value=[(game, rom, None)]),
            patch("library.send.create_transfer_client", return_value=client),
            patch(
                "library.send.get_rom_file",
                return_value=nullcontext((str(local), rom.file_name)),
            ),
            patch("time.sleep"),
        ):
            uploaded, _, failed, _ = send_games_to_device(
                [],
                device,
                progress_callback=lambda progress: observed.append(
                    progress.bytes_uploaded
                ),
            )

        assert len(uploaded) == 1
        assert failed == []
        assert observed[-1] == rom.file_size
        assert max(observed) <= rom.file_size

    @pytest.mark.parametrize(
        "name", ["../game", "folder/game", "folder\\game", "..", "game\r\n"]
    )
    def test_remote_names_cannot_create_path_components(self, transfer, name):
        """Game and ROM names never add, climb or break remote path components."""
        from contextlib import nullcontext

        from library.send import send_games_to_device

        local, game, rom, device, client = transfer
        game.name = name
        rom.file_name = name
        device.use_game_folders_for_system.return_value = True
        with (
            patch("library.send.get_send_files", return_value=[(game, rom, None)]),
            patch("library.send.create_transfer_client", return_value=client),
            patch(
                "library.send.get_rom_file",
                return_value=nullcontext((str(local), name)),
            ),
        ):
            uploaded, _, failed, _ = send_games_to_device([], device, max_retries=1)

        assert failed == []
        remote_path = client.upload_file.call_args.args[1]
        assert remote_path == uploaded[0].remote_path
        root, system_folder, game_folder, filename = remote_path.split("/")
        assert (root, system_folder) == ("Roms", "gba")
        for component in (game_folder, filename):
            assert component not in {"", ".", ".."}
            assert not any(character in component for character in "\\\r\n")

    def test_unsafe_archive_member_fails_only_its_rom(self, transfer):
        from library.archive import ZipSlipError
        from library.send import send_games_to_device

        _, game, rom, device, client = transfer
        with (
            patch("library.send.get_send_files", return_value=[(game, rom, None)]),
            patch("library.send.create_transfer_client", return_value=client),
            patch("library.send.get_rom_file", side_effect=ZipSlipError("../x")),
        ):
            uploaded, _, failed, _ = send_games_to_device([], device, max_retries=1)

        assert uploaded == []
        assert [result.error for result in failed] == ["../x"]

    def test_image_filename_matches_sanitized_rom_filename(self, transfer):
        from io import BytesIO

        from library.send import SendProgress, _upload_game_image

        _, game, _, device, client = transfer
        device.get_effective_image_path.return_value = "Images/Game_ Title.png"
        with patch(
            "library.image_utils.prepare_image_for_device",
            return_value=(BytesIO(b"image"), ".png"),
        ):
            result = _upload_game_image(
                client, game, "Game: Title.gba", device, SendProgress(files_total=1)
            )

        device.get_effective_image_path.assert_called_once_with(
            "gba", "Game_ Title.gba"
        )
        assert result.success

    def test_sftp_channel_operations_have_a_timeout(self):
        from library.send import SFTPClient

        with patch("library.send.paramiko.SSHClient") as ssh:
            client = SFTPClient("example.com", 22, "user", "password")
            assert client.connect() == (True, "")

        ssh.return_value.open_sftp.return_value.get_channel.return_value.settimeout.assert_called_once_with(
            30
        )


class TestSendAuditFixes:
    """Regression tests for send.py and run_send_upload fixes."""

    def test_disconnected_ftp_and_sftp_raise_ioerror_not_attribute_error(
        self, tmp_path
    ):
        from io import BytesIO
        from library.send import FTPClient, SFTPClient

        local = tmp_path / "rom.gba"
        local.write_bytes(b"rom")

        for client in (
            FTPClient("example.com", 21, "user", "pass"),
            SFTPClient("example.com", 22, "user", "pass"),
        ):
            with pytest.raises(IOError, match="not connected"):
                client.get_remote_size("/Roms/rom.gba")
            with pytest.raises(IOError, match="not connected"):
                client.ensure_directory("/Roms/gba")
            with pytest.raises(IOError, match="not connected"):
                client.upload_file(str(local), "/Roms/rom.gba")
            with pytest.raises(IOError, match="not connected"):
                client.upload_data(BytesIO(b"data"), "/Roms/rom.gba")

    def test_ftp_close_always_closes_socket_and_failed_connect_cleans_up(self):
        from library.send import FTPClient, SFTPClient

        ftp_client = FTPClient("example.com", 21, "user", "pass")
        mock_ftp = MagicMock()
        mock_ftp.quit.side_effect = OSError("broken pipe")
        ftp_client.ftp = mock_ftp

        ftp_client.close()
        assert ftp_client.ftp is None
        mock_ftp.close.assert_called_once()

        # Failed FTP connect cleans up socket
        with patch("library.send.ftplib.FTP") as ftp_cls:
            inst = ftp_cls.return_value
            inst.login.side_effect = OSError("auth failed")
            ok, _ = ftp_client.connect()
            assert ok is False
            assert ftp_client.ftp is None
            inst.close.assert_called()

        # Failed SFTP connect closes SSH client
        sftp_client = SFTPClient("example.com", 22, "user", "pass")
        with patch("library.send.paramiko.SSHClient") as ssh_cls:
            ssh_inst = ssh_cls.return_value
            ssh_inst.open_sftp.side_effect = OSError("sftp subsystem disabled")
            ok, _ = sftp_client.connect()
            assert ok is False
            assert sftp_client.client is None
            assert sftp_client.sftp is None
            ssh_inst.close.assert_called_once()

    def test_ftp_relative_paths_respect_initial_pwd_and_do_not_cwd_root(self, tmp_path):
        from library.send import FTPClient

        local = tmp_path / "game.gba"
        local.write_bytes(b"ROM")

        with patch("library.send.ftplib.FTP") as ftp_cls:
            mock_ftp = ftp_cls.return_value
            mock_ftp.pwd.return_value = "/home/retro"

            client = FTPClient("example.com", 21, "user", "pass")
            assert client.connect() == (True, "")

            client.ensure_directory("Roms/gba")
            client.upload_file(str(local), "Roms/nes/game.nes")
            client.upload_file(str(local), "/mnt/SDCARD/Roms/gba/game.gba")

        cwd_args = [call.args[0] for call in mock_ftp.cwd.call_args_list]
        # Relative calls stay under /home/retro without ever cd'ing to "/"
        assert cwd_args[:5] == ["Roms", "gba", "/home/retro", "Roms", "nes"]
        # Absolute call explicitly starts from "/"
        assert cwd_args[5:] == ["/", "mnt", "SDCARD", "Roms", "gba"]

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "payload,expected_msg",
        [
            ({"device_id": "not-an-int"}, "Invalid device ID"),
            ({"device_id": True}, "Invalid device ID"),
            ({"transfer_type": "http"}, "Invalid transfer protocol"),
            ({"transfer_port": 0}, "Port must be between 1 and 65535"),
            ({"transfer_port": 70000}, "Port must be between 1 and 65535"),
        ],
    )
    def test_prepare_send_device_validates_inputs(self, payload, expected_msg):
        from devices.models import Device
        from library.send import SendRequestError, prepare_send_device

        device = Device.objects.create(
            name="Validate Device",
            slug="validate-device",
            has_wifi=True,
            transfer_type=Device.TRANSFER_FTP,
            transfer_host="192.168.1.50",
        )
        data = {"device_id": device.pk, **payload}
        with pytest.raises(SendRequestError, match=expected_msg):
            prepare_send_device(data)

    def test_send_aborts_immediately_on_job_aborted_without_retrying(self, tmp_path):
        from contextlib import nullcontext
        from types import SimpleNamespace
        from procrastinate.exceptions import JobAborted
        from library.send import send_games_to_device

        local = tmp_path / "game.gba"
        local.write_bytes(b"ROM content")
        game = SimpleNamespace(
            pk=1, name="Test Game", system=SimpleNamespace(slug="gba")
        )
        rom = SimpleNamespace(
            file_name="game.gba",
            file_size=local.stat().st_size,
            is_archived=False,
            rom_set_id=1,
            disc=None,
        )
        device = MagicMock()
        device.include_images = False
        device.get_system_folder.return_value = "gba"
        device.use_game_folders_for_system.return_value = False
        device.get_effective_transfer_path.side_effect = lambda p: f"Roms/{p}"

        client = MagicMock()
        client.connect.return_value = (True, "")
        client.test_write.return_value = (True, "")
        client.get_remote_size.return_value = None
        client.is_connected.return_value = True

        def upload(_local, _remote, callback):
            callback(4, rom.file_size)

        client.upload_file.side_effect = upload

        def abort_on_progress(_progress):
            raise JobAborted()

        with (
            patch("library.send.get_send_files", return_value=[(game, rom, None)]),
            patch("library.send.create_transfer_client", return_value=client),
            patch(
                "library.send.get_rom_file",
                return_value=nullcontext((str(local), rom.file_name)),
            ),
            patch("time.sleep") as mock_sleep,
        ):
            with pytest.raises(JobAborted):
                send_games_to_device(
                    [], device, progress_callback=abort_on_progress, max_retries=3
                )

        assert client.upload_file.call_count == 1
        mock_sleep.assert_not_called()

    def test_send_recovers_from_transport_drop_on_remote_size_and_image_dir(
        self, tmp_path
    ):
        import ftplib
        from contextlib import nullcontext
        from io import BytesIO
        from types import SimpleNamespace
        from library.send import send_games_to_device

        local = tmp_path / "game.gba"
        local.write_bytes(b"ROM content")
        game = SimpleNamespace(
            pk=1, name="Test Game", system=SimpleNamespace(slug="gba")
        )
        rom = SimpleNamespace(
            file_name="game.gba",
            file_size=local.stat().st_size,
            is_archived=False,
            rom_set_id=1,
            disc=None,
        )
        device = MagicMock()
        device.include_images = True
        device.image_type = "cover"
        device.image_max_width = None
        device.get_system_folder.return_value = "gba"
        device.use_game_folders_for_system.return_value = False
        device.get_effective_transfer_path.side_effect = lambda p: f"Roms/{p}"
        device.get_effective_image_path.return_value = "Imgs/gba/game.png"

        client = MagicMock()
        client.connect.return_value = (True, "")
        client.test_write.return_value = (True, "")
        client.is_connected.return_value = True
        client.reconnect.return_value = (True, "")
        # First get_remote_size drops with FTP temp error; retry succeeds
        # Image get_remote_size returns None; image ensure_directory drops twice -> fails image cleanly
        client.get_remote_size.side_effect = [
            ftplib.error_temp("421 Timeout"),
            None,
            None,
        ]
        client.ensure_directory.side_effect = [
            None,  # ROM dir succeeds
            EOFError("dropped"),
            EOFError("still dropped"),
        ]

        with (
            patch(
                "library.send.get_send_files",
                return_value=[(game, rom, "Imgs/gba/game.png")],
            ),
            patch("library.send.create_transfer_client", return_value=client),
            patch(
                "library.send.get_rom_file",
                return_value=nullcontext((str(local), rom.file_name)),
            ),
            patch(
                "library.image_utils.prepare_image_for_device",
                return_value=(BytesIO(b"img"), ".png"),
            ),
        ):
            uploaded, skipped, failed, image_results = send_games_to_device(
                [], device, max_retries=2
            )

        assert len(uploaded) == 1
        assert failed == []
        assert len(image_results) == 1
        assert image_results[0].success is False
        assert client.reconnect.call_count >= 2

    @pytest.mark.django_db
    def test_upload_game_image_converts_jpg_source_to_png_for_png_template(
        self, tmp_path
    ):
        from io import BytesIO
        from PIL import Image
        from devices.models import Device
        from library.models import Game, GameImage, System
        from library.send import SendProgress, _upload_game_image

        system = System.objects.create(
            name="GBA Img", slug="gba-send-img", extensions=[".gba"], folder_names=[]
        )
        game = Game.objects.create(name="Send Img Game", system=system)
        jpg_path = tmp_path / "cover.jpg"
        buf = BytesIO()
        Image.new("RGB", (60, 60), color="green").save(buf, format="JPEG")
        jpg_path.write_bytes(buf.getvalue())
        GameImage.objects.create(
            game=game,
            file_path=str(jpg_path),
            file_name="cover.jpg",
            image_type="cover",
        )
        device = Device.objects.create(
            name="Img Device",
            slug="img-send-dev",
            include_images=True,
            image_type="cover",
            image_path_template="Imgs/{system}/{romname}.png",
        )
        client = MagicMock()
        client.get_remote_size.return_value = None
        captured = {}

        def capture_upload(data: BytesIO, remote_path: str):
            captured["bytes"] = data.getvalue()
            captured["path"] = remote_path

        client.upload_data.side_effect = capture_upload

        result = _upload_game_image(
            client, game, "game.gba", device, SendProgress(files_total=2)
        )
        assert result is not None and result.success is True
        img = Image.open(BytesIO(captured["bytes"]))
        assert img.format == "PNG"

    @pytest.mark.django_db
    def test_run_send_upload_preserves_bytes_and_tracks_images_and_abort(self):
        from devices.models import Device
        from procrastinate.exceptions import JobAborted
        from library.models import SendJob
        from library.send import FileResult, ImageResult, SendProgress
        from library.tasks import run_send_upload

        device = Device.objects.create(
            name="Run Send Dev",
            slug="run-send-dev",
            transfer_type=Device.TRANSFER_FTP,
            transfer_host="192.168.1.50",
            include_images=True,
        )
        job = SendJob.objects.create(
            device=device, game_ids=[], files_total=2, task_id="send-1"
        )
        context = MagicMock()
        context.should_abort.return_value = False

        def fake_send(games, device, progress_callback=None, roms=None, job_id=None):
            progress = SendProgress(
                files_total=2,
                files_uploaded=1,
                images_uploaded=1,
                bytes_uploaded=4096,
                bytes_total=4096,
                current_file="mario.gba",
            )
            if progress_callback:
                progress_callback(progress)
            return (
                [FileResult(1, "mario.gba", "/Roms/mario.gba", True, bytes=4096)],
                [],
                [],
                [ImageResult(1, "mario.gba", "/Imgs/mario.png", True, bytes=512)],
            )

        with patch("library.send.send_games_to_device", side_effect=fake_send):
            run_send_upload.func(context, job.pk)

        job.refresh_from_db()
        assert job.status == SendJob.STATUS_COMPLETED
        assert job.bytes_uploaded == 4096
        assert job.bytes_total == 4096
        assert job.images_uploaded == 1
        assert job.progress_percent == 100

        # Abort test: records "Cancelled" and preserves progress counters
        job2 = SendJob.objects.create(
            device=device, game_ids=[], files_total=2, task_id="send-2"
        )
        abort_ctx = MagicMock()
        abort_ctx.should_abort.side_effect = [False, True]

        def abort_mid_send(
            games, device, progress_callback=None, roms=None, job_id=None
        ):
            if progress_callback:
                progress_callback(
                    SendProgress(
                        files_total=2,
                        files_uploaded=1,
                        bytes_uploaded=2048,
                        bytes_total=4096,
                    )
                )
                progress_callback(
                    SendProgress(
                        files_total=2,
                        files_uploaded=1,
                        bytes_uploaded=2048,
                        bytes_total=4096,
                    )
                )
            return ([], [], [], [])

        with patch("library.send.send_games_to_device", side_effect=abort_mid_send):
            with pytest.raises(JobAborted):
                run_send_upload.func(abort_ctx, job2.pk)

        job2.refresh_from_db()
        assert job2.status == SendJob.STATUS_FAILED
        assert job2.error == "Cancelled"
        assert job2.files_uploaded == 1
        assert job2.bytes_uploaded == 2048


class TestSendWholeArchiveGames:
    """A ROM standing for its whole archive is sent as its whole game."""

    @pytest.fixture
    def device(self):
        device = MagicMock()
        device.include_images = True
        device.image_type = "cover"
        device.image_max_width = None
        device.get_system_folder.side_effect = lambda slug: slug
        device.use_game_folders_for_system.return_value = False
        device.get_effective_transfer_path.side_effect = lambda path: f"Roms/{path}"
        device.get_effective_image_path.side_effect = (
            lambda slug, name: f"Imgs/{slug}/{name.rsplit('.', 1)[0]}.png"
        )
        return device

    @pytest.fixture
    def client(self):
        client = MagicMock()
        client.connect.return_value = (True, "")
        client.test_write.return_value = (True, "")
        client.get_remote_size.return_value = None
        client.is_connected.return_value = True
        client.received = {}

        def upload(local_path, remote_path, callback):
            client.received[remote_path] = Path(local_path).read_bytes()

        client.upload_file.side_effect = upload
        return client

    def send(self, game, device, client):
        from io import BytesIO

        from library.send import send_games_to_device

        with (
            patch("library.send.create_transfer_client", return_value=client),
            patch(
                "library.image_utils.prepare_image_for_device",
                return_value=(BytesIO(b"image"), ".png"),
            ),
        ):
            return send_games_to_device([game], device, max_retries=1)

    @pytest.mark.django_db
    @pytest.mark.parametrize("case", list(WHOLE_ARCHIVE_GAMES))
    def test_every_file_of_the_game_is_sent(self, tmp_path, device, client, case):
        game, expected = scan_whole_archive_game(tmp_path, case)
        slug = game.system.slug

        uploaded, skipped, failed, images = self.send(game, device, client)

        assert (skipped, failed) == ([], [])
        assert [result.filename for result in uploaded] == list(expected)
        assert client.received == {
            f"Roms/{slug}/{name}": data for name, data in expected.items()
        }
        # One image, paired with the file frontends list
        entry_stem = next(iter(expected)).rsplit(".", 1)[0]
        assert [image.remote_path for image in images] == [
            f"Imgs/{slug}/{entry_stem}.png"
        ]

    @pytest.mark.django_db
    def test_files_already_on_the_device_are_skipped_by_their_own_size(
        self, tmp_path, device, client
    ):
        game, expected = scan_whole_archive_game(tmp_path, "disc")
        sizes = {f"Roms/ps1/{name}": len(data) for name, data in expected.items()}
        client.get_remote_size.side_effect = lambda path: (
            sizes[path] if path.endswith(".bin") else None
        )

        uploaded, skipped, failed, _ = self.send(game, device, client)

        assert [result.filename for result in skipped] == [
            "Wild Arms (USA) (Track 1).bin"
        ]
        assert [result.filename for result in uploaded] == [
            "Wild Arms (USA).cue",
            "Wild Arms (USA) (Track 2).wav",
        ]
        assert failed == []

    @pytest.mark.django_db
    def test_discs_sharing_file_names_keep_their_folders(
        self, tmp_path, device, client
    ):
        """Disc 2 is not skipped as disc 1's "same size" file, nor renamed."""
        game = scan_archives(tmp_path, {"ps1/Epic (USA).zip": PER_DISC_FOLDERS})

        uploaded, skipped, failed, images = self.send(game, device, client)

        assert (skipped, failed) == ([], [])
        assert client.received == {
            f"Roms/ps1/{name}": data for name, data in PER_DISC_FOLDERS.items()
        }
        assert [image.remote_path for image in images] == ["Imgs/ps1/Epic.png"]

    @pytest.mark.django_db
    def test_single_release_goodmerge_pack_sends_only_its_stored_dump(
        self, tmp_path, device, client
    ):
        game = scan_archives(tmp_path, {"nes/Contra.zip": GOODMERGE_DUMPS})

        uploaded, skipped, failed, _ = self.send(game, device, client)

        assert (skipped, failed) == ([], [])
        assert client.received == {"Roms/nes/Contra (U) [!].nes": b"\x00verified"}

    @pytest.mark.django_db
    def test_a_send_job_extracts_into_its_own_folder(
        self, tmp_path, settings, device, client
    ):
        """The sweep finds a killed worker's files by the job's ID."""
        from library.multidownload import get_send_temp_dir

        settings.DOWNLOAD_BUNDLE_DIR = str(tmp_path / "bundles")
        game, expected = scan_whole_archive_game(tmp_path, "disc")
        folders = set()

        def upload(local_path, remote_path, callback):
            folders.add(Path(local_path).parent)

        client.upload_file.side_effect = upload
        with patch("library.send.create_transfer_client", return_value=client):
            from library.send import send_games_to_device

            uploaded, *_ = send_games_to_device([game], device, job_id=42)

        assert len(uploaded) == len(expected)
        assert folders == {get_send_temp_dir(42)}
        assert not get_send_temp_dir(42).exists()


class TestImageOutcome:
    """The send summary reports what really happened to each image."""

    def test_a_game_without_image_is_reported_with_the_reason(self):
        from types import SimpleNamespace

        from library.send import SendProgress, _upload_game_image

        game = SimpleNamespace(pk=1, name="Bare", system=SimpleNamespace(slug="gba"))
        device = MagicMock()
        device.get_effective_image_path.return_value = "Imgs/gba/Bare.png"
        progress = SendProgress(files_total=2)

        with patch("library.image_utils.prepare_image_for_device", return_value=None):
            result = _upload_game_image(MagicMock(), game, "Bare.gba", device, progress)

        assert (result.success, result.skipped) == (False, False)
        assert result.error == "No image available"
        assert (progress.images_skipped, progress.images_failed) == (0, 1)

    @pytest.mark.django_db
    def test_summary_shows_each_image_outcome(self):
        from django.template.loader import render_to_string

        from library.models import SendJob

        job = SendJob(
            status=SendJob.STATUS_COMPLETED,
            uploaded_images=[{"remote_path": "Imgs/sent.png"}],
            skipped_images=[{"remote_path": "Imgs/present.png"}],
            failed_images=[
                {"remote_path": "Imgs/bare.png", "error": "No image available"}
            ],
        )

        html = render_to_string("library/_send_status.html", {"job": job})

        assert "Imgs/sent.png" in html
        assert "Imgs/present.png - already on the device" in html
        assert "Imgs/bare.png" in html and "No image available" in html
        assert "Imgs/bare.png - already" not in html
