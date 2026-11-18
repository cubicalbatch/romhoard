"""FTP/SFTP upload functionality for sending ROMs to devices."""

import ftplib
import logging
import os
import threading
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

import paramiko

if TYPE_CHECKING:
    from library.send import TransferClient

from devices.models import Device
from library.download import get_rom_file
from library.models import Game, ROM

logger = logging.getLogger(__name__)


@contextmanager
def keepalive_during(client: "TransferClient", interval: float = 15.0):
    """Send keepalive commands in background during long operations.

    This prevents FTP/SFTP server timeouts during lengthy ROM extraction.
    A background thread sends periodic NOOP/stat commands to keep the
    connection alive.

    Args:
        client: TransferClient instance to keep alive
        interval: Seconds between keepalive commands (default: 15)
    """
    stop_event = threading.Event()

    def keepalive_loop():
        while not stop_event.wait(timeout=interval):
            if not client.send_keepalive():
                logger.warning("Keepalive failed, connection may be lost")
                break

    thread = threading.Thread(target=keepalive_loop, daemon=True, name="keepalive")
    thread.start()

    try:
        yield
    finally:
        stop_event.set()
        # Wait for an in-flight command to finish before the main thread uses
        # the connection again. FTP and SFTP clients are not safe to share.
        thread.join()


@dataclass
class SendProgress:
    """Progress tracking for send operations."""

    files_total: int
    files_uploaded: int = 0
    files_skipped: int = 0
    files_failed: int = 0
    current_file: str = ""
    bytes_uploaded: int = 0
    bytes_total: int = 0
    # Image tracking
    images_uploaded: int = 0
    images_skipped: int = 0
    images_failed: int = 0


@dataclass
class FileResult:
    """Result of a single file upload."""

    game_id: int
    filename: str
    remote_path: str
    success: bool
    skipped: bool = False
    error: str = ""
    bytes: int = 0


@dataclass
class ImageResult:
    """Result of a single image upload."""

    game_id: int
    rom_filename: str
    remote_path: str
    success: bool
    skipped: bool = False
    error: str = ""
    bytes: int = 0


class TransferClient:
    """Abstract base for FTP/SFTP clients."""

    def connect(self) -> tuple[bool, str]:
        """Connect and authenticate. Returns (success, error_msg)."""
        raise NotImplementedError

    def test_write(self, test_path: str) -> tuple[bool, str]:
        """Test write permissions. Returns (success, error_msg)."""
        raise NotImplementedError

    def get_remote_size(self, remote_path: str) -> Optional[int]:
        """Get remote file size, or None if doesn't exist."""
        raise NotImplementedError

    def ensure_directory(self, remote_path: str) -> None:
        """Create remote directory tree if needed."""
        raise NotImplementedError

    def upload_file(
        self,
        local_path: str,
        remote_path: str,
        progress_callback: Optional[Callable[[int, int], None]] = None,
    ) -> None:
        """Upload file to remote path."""
        raise NotImplementedError

    def upload_data(self, data: BytesIO, remote_path: str) -> None:
        """Upload data from a BytesIO object to remote path."""
        raise NotImplementedError

    def close(self) -> None:
        """Close connection."""
        raise NotImplementedError

    def is_connected(self) -> bool:
        """Check if connection is still alive."""
        raise NotImplementedError

    def send_keepalive(self) -> bool:
        """Send a keepalive command. Returns True if successful."""
        raise NotImplementedError

    def reconnect(self) -> tuple[bool, str]:
        """Close and reconnect. Returns (success, error_msg)."""
        self.close()
        return self.connect()


class FTPClient(TransferClient):
    """FTP/FTPS client implementation using ftplib."""

    def __init__(
        self, host: str, port: int, user: str, password: str, use_tls: bool = False
    ):
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.use_tls = use_tls
        self.ftp: Optional[ftplib.FTP] = None
        self._current_dir: str | None = None

    def _cwd_to(self, target_dir: str) -> None:
        """Change to target directory, using relative path if possible."""
        target_dir = target_dir.strip("/")
        if self._current_dir == target_dir:
            return
        if not target_dir:
            self.ftp.cwd("/")
            self._current_dir = ""
            return

        if self._current_dir and target_dir.startswith(self._current_dir + "/"):
            relative = target_dir[len(self._current_dir) + 1 :]
            for part in relative.split("/"):
                if part:
                    self.ftp.cwd(part)
                    self._current_dir = (
                        f"{self._current_dir}/{part}" if self._current_dir else part
                    )
            return

        self.ftp.cwd("/")
        self._current_dir = ""
        for part in target_dir.strip("/").split("/"):
            if part:
                self.ftp.cwd(part)
                self._current_dir = (
                    f"{self._current_dir}/{part}" if self._current_dir else part
                )

    def connect(self) -> tuple[bool, str]:
        """Connect and authenticate."""
        protocol = "FTPS" if self.use_tls else "FTP"
        user_desc = "anonymous" if not self.user else self.user
        logger.debug(
            f"{protocol}: Connecting to {self.host}:{self.port} as {user_desc}"
        )
        try:
            if self.use_tls:
                self.ftp = ftplib.FTP_TLS()
            else:
                self.ftp = ftplib.FTP()
            self.ftp.connect(self.host, self.port, timeout=30)
            self.ftp.set_pasv(True)
            if self.user:
                self.ftp.login(self.user, self.password)
            else:
                self.ftp.login()
            if self.use_tls:
                self.ftp.prot_p()
            self._current_dir = None
            logger.debug(
                f"{protocol}: Connected successfully to {self.host}:{self.port}"
            )
            return True, ""
        except Exception as e:
            logger.debug(
                f"{protocol}: Connection failed to {self.host}:{self.port}: {e}"
            )
            return False, str(e)

    def test_write(self, test_path: str) -> tuple[bool, str]:
        """Test write permissions by uploading small test file."""
        protocol = "FTPS" if self.use_tls else "FTP"
        logger.debug(f"{protocol}: Testing write permissions at {test_path}")
        try:
            parts = test_path.rstrip("/").split("/")
            parent_dir = "/".join(parts[:-1])
            filename = parts[-1]

            if parent_dir:
                self.ensure_directory(parent_dir)
            else:
                self._cwd_to("")

            test_data = b"RomHoard test"
            test_file = BytesIO(test_data)
            self.ftp.storbinary(f"STOR {filename}", test_file)
            try:
                self.ftp.delete(filename)
            except Exception:
                pass
            logger.debug(f"{protocol}: Write test successful at {test_path}")
            return True, ""
        except Exception as e:
            logger.debug(f"{protocol}: Write test failed at {test_path}: {e}")
            return False, str(e)

    def get_remote_size(self, remote_path: str) -> Optional[int]:
        """Get remote file size, or None if doesn't exist."""
        parts = remote_path.rstrip("/").split("/")
        filename = parts[-1]
        parent_dir = "/".join(parts[:-1])

        try:
            self._cwd_to(parent_dir)
        except ftplib.error_perm:
            return None

        try:
            return self.ftp.size(filename)
        except ftplib.error_perm:
            return None

    def ensure_directory(self, remote_path: str) -> None:
        """Create remote directory tree if needed."""
        if not remote_path:
            return

        self._cwd_to("")

        parts = remote_path.strip("/").split("/")
        for part in parts:
            if not part:
                continue
            try:
                self.ftp.cwd(part)
                self._current_dir = (
                    f"{self._current_dir}/{part}" if self._current_dir else part
                )
            except ftplib.error_perm:
                try:
                    self.ftp.mkd(part)
                except ftplib.error_perm:
                    # Another client may have just created it; cwd is the
                    # authoritative check. Never continue in the parent folder.
                    pass
                self.ftp.cwd(part)
                self._current_dir = (
                    f"{self._current_dir}/{part}" if self._current_dir else part
                )

    def upload_file(
        self,
        local_path: str,
        remote_path: str,
        progress_callback: Optional[Callable[[int, int], None]] = None,
    ) -> None:
        """Upload file to remote path."""
        file_size = os.path.getsize(local_path)
        bytes_sent = [0]  # Use list to modify in nested function

        def callback(data):
            """Called for each block sent."""
            bytes_sent[0] += len(data)
            if progress_callback:
                progress_callback(bytes_sent[0], file_size)

        self._cwd_to("/".join(remote_path.split("/")[:-1]))
        filename = remote_path.split("/")[-1]
        with open(local_path, "rb") as f:
            self.ftp.storbinary(f"STOR {filename}", f, callback=callback)

    def upload_data(self, data: BytesIO, remote_path: str) -> None:
        """Upload data from BytesIO to remote path."""
        data.seek(0)
        self._cwd_to("/".join(remote_path.split("/")[:-1]))
        filename = remote_path.split("/")[-1]
        self.ftp.storbinary(f"STOR {filename}", data)

    def close(self) -> None:
        """Close connection."""
        if self.ftp:
            try:
                self.ftp.quit()
            except Exception:
                pass
            self.ftp = None

    def is_connected(self) -> bool:
        """Check if FTP connection is still alive by testing it."""
        if not self.ftp:
            return False
        # Actually test the connection
        return self.send_keepalive()

    def send_keepalive(self) -> bool:
        """Send NOOP command to keep FTP connection alive."""
        if not self.ftp:
            return False
        try:
            self.ftp.voidcmd("NOOP")
            return True
        except Exception as e:
            logger.debug(f"FTP keepalive failed: {e}")
            return False


class SFTPClient(TransferClient):
    """SFTP client implementation using paramiko."""

    def __init__(self, host: str, port: int, user: str, password: str):
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.client: Optional[paramiko.SSHClient] = None
        self.sftp: Optional[paramiko.SFTPClient] = None

    def connect(self) -> tuple[bool, str]:
        """Connect and authenticate."""
        logger.debug(f"SFTP: Connecting to {self.host}:{self.port} as {self.user}")
        try:
            self.client = paramiko.SSHClient()
            # Auto-accept host keys - required for connecting to gaming devices
            self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            self.client.connect(
                self.host,
                port=self.port,
                username=self.user,
                password=self.password,
                timeout=30,
                allow_agent=False,
                look_for_keys=False,
            )
            self.sftp = self.client.open_sftp()
            self.sftp.get_channel().settimeout(30)
            logger.debug(f"SFTP: Connected successfully to {self.host}:{self.port}")
            return True, ""
        except Exception as e:
            logger.debug(f"SFTP: Connection failed to {self.host}:{self.port}: {e}")
            return False, str(e)

    def test_write(self, test_path: str) -> tuple[bool, str]:
        """Test write permissions by uploading small test file."""
        logger.debug(f"SFTP: Testing write permissions at {test_path}")
        try:
            # Ensure parent directory exists first
            parent_dir = "/".join(test_path.split("/")[:-1])
            if parent_dir:
                self.ensure_directory(parent_dir)

            test_data = b"RomHoard test"
            with self.sftp.open(test_path, "wb") as f:
                f.write(test_data)
            # Try to delete the test file
            try:
                self.sftp.remove(test_path)
            except Exception:
                pass  # OK if delete fails
            logger.debug(f"SFTP: Write test successful at {test_path}")
            return True, ""
        except Exception as e:
            logger.debug(f"SFTP: Write test failed at {test_path}: {e}")
            return False, str(e)

    def get_remote_size(self, remote_path: str) -> Optional[int]:
        """Get remote file size, or None if doesn't exist."""
        try:
            return self.sftp.stat(remote_path).st_size
        except IOError:
            return None

    def ensure_directory(self, remote_path: str) -> None:
        """Create remote directory tree if needed."""
        is_absolute = remote_path.startswith("/")
        parts = remote_path.strip("/").split("/")
        current = "/" if is_absolute else ""

        for part in parts:
            if not part:
                continue

            if current == "/":
                current = f"/{part}"
            elif current:
                current = f"{current}/{part}"
            else:
                current = part

            try:
                self.sftp.mkdir(current)
            except IOError:
                # Directory likely exists, continue
                pass

    def upload_file(
        self,
        local_path: str,
        remote_path: str,
        progress_callback: Optional[Callable[[int, int], None]] = None,
    ) -> None:
        """Upload file to remote path."""
        self.sftp.put(local_path, remote_path, callback=progress_callback)

    def upload_data(self, data: BytesIO, remote_path: str) -> None:
        """Upload data from BytesIO to remote path."""
        data.seek(0)
        with self.sftp.open(remote_path, "wb") as remote_file:
            remote_file.write(data.read())

    def close(self) -> None:
        """Close connection."""
        if self.sftp:
            try:
                self.sftp.close()
            except Exception:
                pass
            self.sftp = None
        if self.client:
            try:
                self.client.close()
            except Exception:
                pass
            self.client = None

    def is_connected(self) -> bool:
        """Check if SFTP connection is still alive by testing it."""
        if not self.sftp or not self.client:
            return False
        # Actually test the connection - transport.is_active() is unreliable
        return self.send_keepalive()

    def send_keepalive(self) -> bool:
        """Send stat command to keep SFTP connection alive."""
        if not self.sftp:
            return False
        try:
            self.sftp.stat(".")
            return True
        except Exception as e:
            logger.debug(f"SFTP keepalive failed: {e}")
            return False


class SendRequestError(Exception):
    """A send request that cannot start; the message is shown in the send modal."""


def prepare_send_device(data: dict) -> Device:
    """Resolve a send request's device and save the modal's transfer settings.

    Settings are saved only when they leave the device able to transfer, so a
    rejected send never overwrites a working configuration.

    Args:
        data: Decoded send request: ``device_id`` plus the send modal's
            ``transfer_*`` fields (see ``Device.apply_transfer_settings``).

    Returns:
        The device, saved with the posted settings.

    Raises:
        SendRequestError: No or unknown device, no WiFi, an invalid port, or
            settings without a protocol and host.
    """
    device_id = data.get("device_id")
    if not device_id:
        raise SendRequestError("Device not selected")
    device = Device.objects.filter(pk=device_id).first()
    if device is None:
        raise SendRequestError("Device not found")
    if not device.has_wifi:
        raise SendRequestError("Device does not have WiFi")
    try:
        device.apply_transfer_settings(data)
    except ValueError as e:
        raise SendRequestError(str(e)) from e
    if not device.has_transfer_config:
        raise SendRequestError("Device has no transfer configuration")
    device.save()
    return device


def create_transfer_client(device: Device) -> TransferClient:
    """Factory function to create appropriate transfer client."""
    if device.transfer_type == Device.TRANSFER_SFTP:
        return SFTPClient(
            host=device.transfer_host,
            port=device.effective_port,
            user=device.transfer_user,
            password=device.transfer_password,
        )
    else:
        # Use empty credentials for anonymous FTP
        user = "" if device.transfer_anonymous else device.transfer_user
        password = "" if device.transfer_anonymous else device.transfer_password
        return FTPClient(
            host=device.transfer_host,
            port=device.effective_port,
            user=user,
            password=password,
            use_tls=(device.transfer_type == Device.TRANSFER_FTPS),
        )


def _sanitize_filename(name: str) -> str:
    """Sanitize filename for safe remote storage."""
    # Remove or replace unsafe characters
    unsafe_chars = '<>:"|?*/\\'
    for char in unsafe_chars:
        name = name.replace(char, "_")
    name = "".join("_" if ord(char) < 32 or ord(char) == 127 else char for char in name)
    return name.strip(". ") or "_"


def get_send_files(
    games: Optional[list[Game]] = None,
    roms: Optional[list[ROM]] = None,
    include_images: bool = False,
    device: Optional[Device] = None,
) -> list[tuple[Game, ROM, Optional[str]]]:
    """
    Collect all files (ROMs and optionally images) to be sent to a device.

    This consolidates the selection logic for both single game/ROM sends
    and collection-wide sends.

    Args:
        games: List of games to collect ROMs/images for.
        roms: Specific list of ROMs to send (takes precedence over games).
        include_images: Whether to include images in the results.
        device: Optional device instance for image path/type configuration.

    Returns:
        List of (Game, ROM, Optional[remote_image_path]) tuples.
        If a ROM has an associated image to be sent, remote_image_path is set.
    """
    from .multidownload import get_default_romset

    files = []
    rom_list = []

    if roms:
        # 1. Use specific ROMs provided (already select_related in the task usually)
        for r in roms:
            rom_list.append((r.rom_set.game, r))
    elif games:
        # 2. Collect ROMs from default ROMSet only (like downloads)
        for game in games:
            rom_set = get_default_romset(game)
            if rom_set:
                for r in rom_set.roms.all():
                    rom_list.append((game, r))

    # 3. Add images if requested
    for game, rom in rom_list:
        image_remote_path = None
        if include_images and device:
            # Building remote path here for counting/verification consistency
            # However, iter_game_files / get_rom_file might change the final actual_filename
            # so we'll just flag that an image is INTENDED for this ROM.
            # We use the ROM filename as the key.
            image_remote_path = device.get_effective_image_path(
                game.system.slug, rom.file_name
            )

        files.append((game, rom, image_remote_path))

    return files


def _upload_game_image(
    client: TransferClient,
    game: Game,
    rom_filename: str,
    device: Device,
    progress: SendProgress,
) -> ImageResult | None:
    """Upload image for a game to device.

    Args:
        client: Connected TransferClient instance
        game: Game to upload image for
        rom_filename: The ROM filename (used for image path building)
        device: Device with image configuration
        progress: SendProgress to update

    Returns:
        ImageResult or None if images not enabled
    """
    from library.image_utils import prepare_image_for_device

    # Get remote image path
    image_remote_path = device.get_effective_image_path(
        game.system.slug, _sanitize_filename(rom_filename)
    )
    if not image_remote_path:
        return None

    # Prepare image data (with optional resize)
    result = prepare_image_for_device(
        game=game,
        image_type=device.image_type,
        max_width=device.image_max_width,
    )
    if not result:
        progress.images_skipped += 1
        return ImageResult(
            game_id=game.pk,
            rom_filename=rom_filename,
            remote_path=image_remote_path,
            success=False,
            skipped=True,
            error="No image available",
        )

    image_data, ext = result

    # Check if image already exists with same size
    data_size = len(image_data.getvalue())
    remote_size = client.get_remote_size(image_remote_path)
    if remote_size is not None and remote_size == data_size:
        progress.images_skipped += 1
        return ImageResult(
            game_id=game.pk,
            rom_filename=rom_filename,
            remote_path=image_remote_path,
            success=True,
            skipped=True,
            bytes=data_size,
        )

    # Ensure directory exists
    remote_dir = "/".join(image_remote_path.split("/")[:-1])
    if remote_dir:
        client.ensure_directory(remote_dir)

    # Upload
    try:
        client.upload_data(image_data, image_remote_path)
        progress.images_uploaded += 1
        logger.info(f"Uploaded image for {game.name} -> {image_remote_path}")
        return ImageResult(
            game_id=game.pk,
            rom_filename=rom_filename,
            remote_path=image_remote_path,
            success=True,
            bytes=data_size,
        )
    except Exception as e:
        progress.images_failed += 1
        logger.error(f"Failed to upload image for {game.name}: {e}")
        return ImageResult(
            game_id=game.pk,
            rom_filename=rom_filename,
            remote_path=image_remote_path,
            success=False,
            error=str(e),
        )


def send_games_to_device(
    games: list[Game],
    device: Device,
    progress_callback: Optional[Callable[[SendProgress], None]] = None,
    max_retries: int = 3,
    roms: Optional[list[ROM]] = None,
) -> tuple[list[FileResult], list[FileResult], list[FileResult], list[ImageResult]]:
    """
    Upload games and images to device via FTP/SFTP.

    Args:
        games: List of games to upload (ignored if roms is provided)
        device: Device with transfer configuration
        progress_callback: Optional callback for progress updates
        max_retries: Number of retry attempts per file (default: 3)
        roms: Optional list of specific ROMs to upload (takes precedence over games)

    Returns:
        Tuple of (uploaded, skipped, failed, image_results) file results

    Raises:
        Exception: If connection fails or other critical error occurs
    """
    uploaded = []
    skipped = []
    failed = []
    image_results = []

    # 1. Collect all ROM files and images to upload
    all_items = get_send_files(
        games=games,
        roms=roms,
        include_images=device.include_images,
        device=device,
    )

    if not all_items:
        return uploaded, skipped, failed, image_results

    # Calculate totals
    rom_files = [(game, rom) for game, rom, img in all_items]
    total_bytes = sum(rom.file_size for game, rom in rom_files)
    total_files = len(rom_files)
    if device.include_images:
        # Each ROM might have 1 image (if configured and available)
        total_files += sum(1 for game, rom, img in all_items if img)

    progress = SendProgress(files_total=total_files, bytes_total=total_bytes)

    # 3. Create transfer client and connect
    client = create_transfer_client(device)
    success, error = client.connect()
    if not success:
        raise Exception(f"Failed to connect: {error}")

    try:
        # 4. Test connection with write test
        test_path = device.get_effective_transfer_path(".romhoard_test")
        success, error = client.test_write(test_path)
        if not success:
            raise Exception(f"Write test failed: {error}")

        logger.info(
            f"Connected to {device.transfer_host} via {device.transfer_type.upper()}"
        )

        # 5. Upload each file
        for game, rom in rom_files:
            progress.current_file = rom.file_name

            # Determine actual filename without extraction
            if rom.is_archived:
                actual_filename = Path(rom.path_in_archive).name
            else:
                actual_filename = rom.file_name

            # Build remote path using sanitized names
            game_name_safe = _sanitize_filename(game.name)
            filename_safe = _sanitize_filename(actual_filename)

            # Build relative path (system folder + optional game folder + filename)
            system_folder = device.get_system_folder(game.system.slug)
            if device.use_game_folders_for_system(game.system.slug):
                relative_path = f"{system_folder}/{game_name_safe}/{filename_safe}"
            else:
                relative_path = f"{system_folder}/{filename_safe}"

            # Get full remote path including transfer_path_prefix
            remote_path = device.get_effective_transfer_path(relative_path)

            # Check if file already exists with same size (BEFORE extraction)
            remote_size = client.get_remote_size(remote_path)
            if remote_size is not None and remote_size == rom.file_size:
                # Skip - same size, no need to extract
                result = FileResult(
                    game_id=game.pk,
                    filename=actual_filename,
                    remote_path=remote_path,
                    success=True,
                    skipped=True,
                    bytes=rom.file_size,
                )
                skipped.append(result)
                progress.files_skipped += 1
                logger.info(f"Skipped {actual_filename} (same size)")

                # Still upload image even if ROM was skipped
                if device.include_images:
                    image_result = _upload_game_image(
                        client=client,
                        game=game,
                        rom_filename=actual_filename,
                        device=device,
                        progress=progress,
                    )
                    if image_result:
                        image_results.append(image_result)
                        if progress_callback:
                            progress_callback(progress)

                if progress_callback:
                    progress_callback(progress)
                continue

            # Need to upload - now extract the ROM (with keepalive during extraction)
            try:
                with ExitStack() as file_stack:
                    with keepalive_during(client):
                        local_path, extracted_filename = file_stack.enter_context(
                            get_rom_file(rom)
                        )
                    # Use extracted filename in case it differs
                    actual_filename = extracted_filename
                    local_size = os.path.getsize(local_path)

                    # Ensure remote directory exists
                    remote_dir = "/".join(remote_path.split("/")[:-1])
                    if remote_dir:
                        client.ensure_directory(remote_dir)

                    # Upload with retries
                    last_error = ""
                    upload_success = False
                    bytes_before = progress.bytes_uploaded
                    for attempt in range(max_retries):
                        try:
                            # Check connection before upload, reconnect if needed
                            logger.debug(
                                f"Attempt {attempt + 1}: checking connection..."
                            )
                            if not client.is_connected():
                                logger.info("Connection lost, attempting reconnect...")
                                success, error = client.reconnect()
                                if not success:
                                    logger.warning(f"Reconnect failed: {error}")
                                    last_error = f"Reconnect failed: {error}"
                                    continue
                                logger.info("Reconnected successfully")
                                # Re-navigate to directory after reconnect
                                if remote_dir:
                                    client.ensure_directory(remote_dir)

                            def file_progress(bytes_transferred, total_bytes):
                                progress.bytes_uploaded = (
                                    bytes_before + bytes_transferred
                                )
                                if progress_callback:
                                    progress_callback(progress)

                            client.upload_file(local_path, remote_path, file_progress)
                            upload_success = True
                            progress.bytes_uploaded = bytes_before + local_size
                            break
                        except Exception as e:
                            progress.bytes_uploaded = bytes_before
                            last_error = str(e)
                            logger.warning(
                                f"Upload attempt {attempt + 1}/{max_retries} failed for {actual_filename}: {e}"
                            )
                            if attempt < max_retries - 1:
                                import time

                                time.sleep(1)

                    if upload_success:
                        result = FileResult(
                            game_id=game.pk,
                            filename=actual_filename,
                            remote_path=remote_path,
                            success=True,
                            bytes=local_size,
                        )
                        uploaded.append(result)
                        progress.files_uploaded += 1
                        logger.info(f"Uploaded {actual_filename} -> {remote_path}")

                        # Upload image for this game if enabled
                        if device.include_images:
                            image_result = _upload_game_image(
                                client=client,
                                game=game,
                                rom_filename=actual_filename,
                                device=device,
                                progress=progress,
                            )
                            if image_result:
                                image_results.append(image_result)
                                if progress_callback:
                                    progress_callback(progress)
                    else:
                        result = FileResult(
                            game_id=game.pk,
                            filename=actual_filename,
                            remote_path=remote_path,
                            success=False,
                            error=last_error,
                        )
                        failed.append(result)
                        progress.files_failed += 1
                        logger.error(
                            f"Failed to upload {actual_filename}: {last_error}"
                        )

                    if progress_callback:
                        progress_callback(progress)

            except (FileNotFoundError, IOError, OSError) as e:
                # File missing or extraction failed
                result = FileResult(
                    game_id=game.pk,
                    filename=rom.file_name,
                    remote_path="",
                    success=False,
                    error=str(e),
                )
                failed.append(result)
                progress.files_failed += 1
                logger.error(f"Failed to access {rom.file_name}: {e}")
                if progress_callback:
                    progress_callback(progress)

    finally:
        client.close()

    return uploaded, skipped, failed, image_results
