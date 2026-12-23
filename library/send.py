"""FTP/SFTP upload functionality for sending ROMs to devices."""

import errno
import ftplib
import logging
import os
import shutil
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from io import BytesIO
from itertools import groupby
from operator import attrgetter
from pathlib import Path, PurePosixPath
from typing import Callable, Generator, Optional, TypeVar

import paramiko
from procrastinate.exceptions import JobAborted

from devices.models import Device
from library.download import DeliveredFile, get_rom_file, plan_delivery
from library.models import Game, ROM
from library.slugs import sanitize_filename

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

_TRANSPORT_ERRORS = (
    *ftplib.all_errors,
    paramiko.SSHException,
    EOFError,
    OSError,
)

_VALID_TRANSFER_TYPES = frozenset(
    {Device.TRANSFER_FTP, Device.TRANSFER_FTPS, Device.TRANSFER_SFTP}
)


def _split_remote_path(remote_path: str) -> tuple[str, str]:
    """Split a remote path into ``(parent_dir, filename)``, preserving leading ``/``."""
    cleaned = remote_path.rstrip("/")
    parent_dir, sep, filename = cleaned.rpartition("/")
    if sep and not parent_dir and cleaned.startswith("/"):
        parent_dir = "/"
    return parent_dir, filename


def _call_with_reconnect(
    client: "TransferClient",
    operation: Callable[[], _T],
    max_attempts: int = 2,
) -> _T:
    """Run a remote transfer operation, reconnecting once on a transport drop."""
    for attempt in range(max_attempts):
        try:
            return operation()
        except JobAborted:
            raise
        except _TRANSPORT_ERRORS as exc:
            if attempt >= max_attempts - 1:
                raise
            logger.warning("Remote operation failed (%s), attempting reconnect...", exc)
            success, error = client.reconnect()
            if not success:
                raise IOError(f"Reconnect failed: {error}") from exc
    raise RuntimeError("Unreachable")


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
        self._initial_dir: str | None = None
        self._current_dir: str | None = None

    def _require_ftp(self) -> ftplib.FTP:
        """Return the active FTP connection or raise IOError."""
        if self.ftp is None:
            raise IOError("FTP client is not connected")
        return self.ftp

    def _resolve_target(self, target_dir: str) -> tuple[str, list[str], str]:
        """Resolve ``target_dir`` into ``(anchor, segments, canonical_dir)``.

        Absolute paths anchor at ``/``; relative paths anchor at the initial
        working directory recorded by ``connect()`` (or ``/`` when unknown).
        """
        is_absolute = target_dir.startswith("/")
        anchor = "/" if is_absolute else (self._initial_dir or "/")
        segments = [part for part in target_dir.strip("/").split("/") if part]
        if anchor == "/":
            canonical = "/" + "/".join(segments) if segments else "/"
        else:
            canonical = (
                f"{anchor.rstrip('/')}/{'/'.join(segments)}"
                if segments
                else anchor.rstrip("/") or "/"
            )
        return anchor, segments, canonical

    def _step_current_dir(self, part: str) -> None:
        if not self._current_dir or self._current_dir == "/":
            self._current_dir = f"/{part}"
        else:
            self._current_dir = f"{self._current_dir.rstrip('/')}/{part}"

    def _cwd_to(self, target_dir: str) -> None:
        """Change to target directory, preserving relative FTP paths."""
        ftp = self._require_ftp()
        anchor, segments, canonical = self._resolve_target(target_dir)

        if self._current_dir == canonical:
            return

        # Fast-path: step forward if target is strictly below _current_dir
        if self._current_dir is not None:
            current_norm = self._current_dir.rstrip("/") or "/"
            prefix = "/" if current_norm == "/" else f"{current_norm}/"
            if canonical.startswith(prefix):
                relative = canonical[len(prefix) :]
                for part in relative.split("/"):
                    if part:
                        ftp.cwd(part)
                        self._step_current_dir(part)
                return

        if self._current_dir != anchor:
            ftp.cwd(anchor)
            self._current_dir = anchor

        for part in segments:
            ftp.cwd(part)
            self._step_current_dir(part)

    def connect(self) -> tuple[bool, str]:
        """Connect and authenticate."""
        protocol = "FTPS" if self.use_tls else "FTP"
        user_desc = "anonymous" if not self.user else self.user
        logger.debug(
            f"{protocol}: Connecting to {self.host}:{self.port} as {user_desc}"
        )
        try:
            if self.use_tls:
                ftp: ftplib.FTP = ftplib.FTP_TLS()
            else:
                ftp = ftplib.FTP()
            self.ftp = ftp
            ftp.connect(self.host, self.port, timeout=30)
            ftp.set_pasv(True)
            if self.user:
                ftp.login(self.user, self.password)
            else:
                ftp.login()
            if isinstance(ftp, ftplib.FTP_TLS):
                ftp.prot_p()
            try:
                pwd = ftp.pwd()
                initial = (
                    pwd.rstrip("/") or "/" if isinstance(pwd, str) and pwd else "/"
                )
            except Exception:
                initial = "/"
            self._initial_dir = initial
            self._current_dir = initial
            logger.debug(
                f"{protocol}: Connected successfully to {self.host}:{self.port}"
            )
            return True, ""
        except Exception as e:
            logger.debug(
                f"{protocol}: Connection failed to {self.host}:{self.port}: {e}"
            )
            self.close()
            return False, str(e)

    def test_write(self, test_path: str) -> tuple[bool, str]:
        """Test write permissions by uploading small test file."""
        protocol = "FTPS" if self.use_tls else "FTP"
        logger.debug(f"{protocol}: Testing write permissions at {test_path}")
        try:
            ftp = self._require_ftp()
            parent_dir, filename = _split_remote_path(test_path)

            if parent_dir:
                self.ensure_directory(parent_dir)
            else:
                self._cwd_to("")

            test_data = b"RomHoard test"
            test_file = BytesIO(test_data)
            ftp.storbinary(f"STOR {filename}", test_file)
            try:
                ftp.delete(filename)
            except Exception:
                pass
            logger.debug(f"{protocol}: Write test successful at {test_path}")
            return True, ""
        except Exception as e:
            logger.debug(f"{protocol}: Write test failed at {test_path}: {e}")
            return False, str(e)

    def get_remote_size(self, remote_path: str) -> Optional[int]:
        """Get remote file size, or None if doesn't exist."""
        ftp = self._require_ftp()
        parent_dir, filename = _split_remote_path(remote_path)

        try:
            self._cwd_to(parent_dir)
        except ftplib.error_perm:
            return None

        try:
            return ftp.size(filename)
        except ftplib.error_perm:
            return None

    def ensure_directory(self, remote_path: str) -> None:
        """Create remote directory tree if needed."""
        ftp = self._require_ftp()
        if not remote_path:
            return

        anchor, parts, _ = self._resolve_target(remote_path)
        if self._current_dir != anchor:
            ftp.cwd(anchor)
            self._current_dir = anchor

        for part in parts:
            try:
                ftp.cwd(part)
                self._step_current_dir(part)
            except ftplib.error_perm:
                try:
                    ftp.mkd(part)
                except ftplib.error_perm:
                    # Another client may have just created it; cwd is the
                    # authoritative check. Never continue in the parent folder.
                    pass
                ftp.cwd(part)
                self._step_current_dir(part)

    def upload_file(
        self,
        local_path: str,
        remote_path: str,
        progress_callback: Optional[Callable[[int, int], None]] = None,
    ) -> None:
        """Upload file to remote path."""
        ftp = self._require_ftp()
        file_size = os.path.getsize(local_path)
        bytes_sent = [0]  # Use list to modify in nested function

        def callback(data):
            """Called for each block sent."""
            bytes_sent[0] += len(data)
            if progress_callback:
                progress_callback(bytes_sent[0], file_size)

        parent_dir, filename = _split_remote_path(remote_path)
        self._cwd_to(parent_dir)
        with open(local_path, "rb") as f:
            ftp.storbinary(f"STOR {filename}", f, callback=callback)

    def upload_data(self, data: BytesIO, remote_path: str) -> None:
        """Upload data from BytesIO to remote path."""
        ftp = self._require_ftp()
        data.seek(0)
        parent_dir, filename = _split_remote_path(remote_path)
        self._cwd_to(parent_dir)
        ftp.storbinary(f"STOR {filename}", data)

    def close(self) -> None:
        """Close connection."""
        ftp = self.ftp
        self.ftp = None
        self._initial_dir = None
        self._current_dir = None
        if ftp is not None:
            try:
                ftp.quit()
            except Exception:
                pass
            finally:
                try:
                    ftp.close()
                except Exception:
                    pass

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

    def _require_sftp(self) -> paramiko.SFTPClient:
        """Return the active SFTP session or raise IOError."""
        if self.sftp is None:
            raise IOError("SFTP client is not connected")
        return self.sftp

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
            channel = self.sftp.get_channel()
            if channel is not None:
                channel.settimeout(30)
            logger.debug(f"SFTP: Connected successfully to {self.host}:{self.port}")
            return True, ""
        except Exception as e:
            logger.debug(f"SFTP: Connection failed to {self.host}:{self.port}: {e}")
            self.close()
            return False, str(e)

    def test_write(self, test_path: str) -> tuple[bool, str]:
        """Test write permissions by uploading small test file."""
        logger.debug(f"SFTP: Testing write permissions at {test_path}")
        try:
            sftp = self._require_sftp()
            # Ensure parent directory exists first
            parent_dir, _ = _split_remote_path(test_path)
            if parent_dir:
                self.ensure_directory(parent_dir)

            test_data = b"RomHoard test"
            with sftp.open(test_path, "wb") as f:
                f.write(test_data)
            # Try to delete the test file
            try:
                sftp.remove(test_path)
            except Exception:
                pass  # OK if delete fails
            logger.debug(f"SFTP: Write test successful at {test_path}")
            return True, ""
        except Exception as e:
            logger.debug(f"SFTP: Write test failed at {test_path}: {e}")
            return False, str(e)

    def get_remote_size(self, remote_path: str) -> Optional[int]:
        """Get remote file size, or None if doesn't exist."""
        sftp = self._require_sftp()
        try:
            return sftp.stat(remote_path).st_size
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                return None
            raise

    def ensure_directory(self, remote_path: str) -> None:
        """Create remote directory tree if needed."""
        sftp = self._require_sftp()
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
                sftp.mkdir(current)
            except OSError as exc:
                # Directory may already exist; verify via stat so transport or
                # permission errors are not silently swallowed.
                try:
                    sftp.stat(current)
                except OSError:
                    raise exc

    def upload_file(
        self,
        local_path: str,
        remote_path: str,
        progress_callback: Optional[Callable[[int, int], None]] = None,
    ) -> None:
        """Upload file to remote path."""
        sftp = self._require_sftp()
        sftp.put(local_path, remote_path, callback=progress_callback)

    def upload_data(self, data: BytesIO, remote_path: str) -> None:
        """Upload data from BytesIO to remote path."""
        sftp = self._require_sftp()
        data.seek(0)
        with sftp.open(remote_path, "wb") as remote_file:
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
        SendRequestError: No or unknown device, no WiFi, invalid protocol or
            port, or settings without a protocol and host.
    """
    raw_device_id = data.get("device_id")
    if raw_device_id in (None, ""):
        raise SendRequestError("Device not selected")
    if isinstance(raw_device_id, bool):
        raise SendRequestError("Invalid device ID")
    try:
        device_id = int(raw_device_id)
    except (TypeError, ValueError):
        raise SendRequestError("Invalid device ID") from None

    device = Device.objects.filter(pk=device_id).first()
    if device is None:
        raise SendRequestError("Device not found")
    if not device.has_wifi:
        raise SendRequestError("Device does not have WiFi")

    if "transfer_port" in data:
        raw_port = data["transfer_port"]
        if isinstance(raw_port, bool):
            raise SendRequestError("Invalid port number")
        if raw_port is not None and str(raw_port).strip() != "":
            try:
                parsed_port = int(str(raw_port).strip())
            except ValueError:
                raise SendRequestError("Invalid port number") from None
            if not 1 <= parsed_port <= 65535:
                raise SendRequestError("Port must be between 1 and 65535")

    try:
        device.apply_transfer_settings(data)
    except ValueError as e:
        raise SendRequestError(str(e)) from e

    if device.transfer_type and device.transfer_type not in _VALID_TRANSFER_TYPES:
        raise SendRequestError("Invalid transfer protocol")
    if device.transfer_port is not None and not 1 <= device.transfer_port <= 65535:
        raise SendRequestError("Port must be between 1 and 65535")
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
            # Flags that an image is intended for this ROM (for counting); the
            # sent image is named after the ROM's first delivered file.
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

    # Get remote image path using the shared filename sanitizer
    image_remote_path = device.get_effective_image_path(
        game.system.slug, sanitize_filename(rom_filename)
    )
    if not image_remote_path:
        return None

    # Derive target format from remote path suffix so .png paths receive PNG bytes
    target_ext = Path(image_remote_path).suffix.lower()
    result = prepare_image_for_device(
        game=game,
        image_type=device.image_type,
        max_width=device.image_max_width,
        output_format=target_ext or None,
    )
    if not result:
        # Not sent: reported with its reason, never as already present
        progress.images_failed += 1
        return ImageResult(
            game_id=game.pk,
            rom_filename=rom_filename,
            remote_path=image_remote_path,
            success=False,
            error="No image available",
        )

    image_data, _ext = result
    data_size = len(image_data.getvalue())
    remote_dir, _ = _split_remote_path(image_remote_path)

    try:
        # Check if image already exists with same size
        remote_size = _call_with_reconnect(
            client, lambda: client.get_remote_size(image_remote_path)
        )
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

        def _ensure_and_upload() -> None:
            if remote_dir:
                client.ensure_directory(remote_dir)
            client.upload_data(image_data, image_remote_path)

        _call_with_reconnect(client, _ensure_and_upload)
        progress.images_uploaded += 1
        logger.info(f"Uploaded image for {game.name} -> {image_remote_path}")
        return ImageResult(
            game_id=game.pk,
            rom_filename=rom_filename,
            remote_path=image_remote_path,
            success=True,
            bytes=data_size,
        )
    except JobAborted:
        raise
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


def _send_file(
    client: TransferClient,
    device: Device,
    game: Game,
    file: DeliveredFile,
    progress: SendProgress,
    progress_callback: Optional[Callable[[SendProgress], None]],
    max_retries: int,
    temp_dir: Path,
) -> FileResult:
    """Upload one file of a ROM, unless the device has it already.

    A remote file of the same size counts as present and is skipped without
    extracting anything. Updates the progress counters.

    Args:
        client: Connected TransferClient instance
        device: Device with transfer configuration
        game: Game the ROM belongs to
        file: The file and its delivered path (`plan_delivery`)
        progress: SendProgress to update
        progress_callback: Optional callback for progress updates
        max_retries: Number of upload attempts
        temp_dir: Folder to extract archived files into

    Returns:
        The FileResult, named after the delivered file; `skipped` when already
        present, `success` False on failure.
    """
    part = file.part
    actual_filename = PurePosixPath(file.path).name
    progress.current_file = actual_filename

    # Relative path: system folder, optional game folder, delivered path
    system_folder = device.get_system_folder(game.system.slug)
    if device.use_game_folders_for_system(game.system.slug):
        relative_path = f"{system_folder}/{sanitize_filename(game.name)}/{file.path}"
    else:
        relative_path = f"{system_folder}/{file.path}"

    # Get full remote path including transfer_path_prefix
    remote_path = device.get_effective_transfer_path(relative_path)

    # Check if file already exists with same size (BEFORE extraction)
    try:
        remote_size = _call_with_reconnect(
            client, lambda: client.get_remote_size(remote_path)
        )
    except _TRANSPORT_ERRORS as e:
        logger.warning(f"Could not check remote size for {actual_filename}: {e}")
        remote_size = None

    if remote_size is not None and remote_size == part.size:
        # Skip - same size, no need to extract
        progress.files_skipped += 1
        logger.info(f"Skipped {actual_filename} (same size)")
        return FileResult(
            game_id=game.pk,
            filename=actual_filename,
            remote_path=remote_path,
            success=True,
            skipped=True,
            bytes=part.size,
        )

    # Need to upload - now extract the file (with keepalive during extraction)
    try:
        with ExitStack() as file_stack:
            with keepalive_during(client):
                local_path, _ = file_stack.enter_context(
                    get_rom_file(file.rom, part.member, temp_dir)
                )
            local_size = os.path.getsize(local_path)
            remote_dir, _ = _split_remote_path(remote_path)

            # Upload with retries (directory creation is inside the retry
            # loop so transient WiFi drops recover via reconnect)
            last_error = ""
            bytes_before = progress.bytes_uploaded
            for attempt in range(max_retries):
                try:
                    # Check connection before upload, reconnect if needed
                    logger.debug(f"Attempt {attempt + 1}: checking connection...")
                    if not client.is_connected():
                        logger.info("Connection lost, attempting reconnect...")
                        success, error = client.reconnect()
                        if not success:
                            logger.warning(f"Reconnect failed: {error}")
                            last_error = f"Reconnect failed: {error}"
                            continue
                        logger.info("Reconnected successfully")

                    if remote_dir:
                        client.ensure_directory(remote_dir)

                    def file_progress(bytes_transferred, total_bytes):
                        progress.bytes_uploaded = bytes_before + bytes_transferred
                        if progress_callback:
                            progress_callback(progress)

                    client.upload_file(local_path, remote_path, file_progress)
                    progress.bytes_uploaded = bytes_before + local_size
                    progress.files_uploaded += 1
                    logger.info(f"Uploaded {actual_filename} -> {remote_path}")
                    return FileResult(
                        game_id=game.pk,
                        filename=actual_filename,
                        remote_path=remote_path,
                        success=True,
                        bytes=local_size,
                    )
                except JobAborted:
                    raise
                except Exception as e:
                    progress.bytes_uploaded = bytes_before
                    last_error = str(e)
                    logger.warning(
                        f"Upload attempt {attempt + 1}/{max_retries} failed for {actual_filename}: {e}"
                    )
                    if attempt < max_retries - 1:
                        time.sleep(1)

            progress.files_failed += 1
            logger.error(f"Failed to upload {actual_filename}: {last_error}")
            return FileResult(
                game_id=game.pk,
                filename=actual_filename,
                remote_path=remote_path,
                success=False,
                error=last_error,
            )
    except JobAborted:
        raise
    except (*_TRANSPORT_ERRORS, ValueError) as e:
        # File missing, extraction failed (ValueError: unsafe archive
        # member path) or the transport broke
        progress.files_failed += 1
        logger.error(f"Failed to access {actual_filename}: {e}")
        return FileResult(
            game_id=game.pk,
            filename=actual_filename,
            remote_path="",
            success=False,
            error=str(e),
        )


def _plan_sends(
    items: list[tuple[Game, ROM, Optional[str]]],
) -> list[tuple[Game, list[DeliveredFile]]]:
    """Plan the files of send items, ROM set by ROM set (`plan_delivery`).

    The ROMs of one set land in one remote folder, so they are planned
    together: discs that share file names keep their folders.

    Args:
        items: `get_send_files` items

    Returns:
        (game, files of one ROM) pairs, in item order.
    """
    rom_sets: dict[int, tuple[Game, list[ROM]]] = {}
    for game, rom, _image in items:
        rom_sets.setdefault(rom.rom_set_id, (game, []))[1].append(rom)
    return [
        (game, list(files))
        for game, roms in rom_sets.values()
        for _rom, files in groupby(plan_delivery(roms), key=attrgetter("rom"))
    ]


@contextmanager
def _extraction_dir(job_id: Optional[int]) -> Generator[Path, None, None]:
    """Yield the folder a send extracts archived files into; remove it after.

    A send job's folder is named after it (`get_send_temp_dir`), so the
    bundle sweep removes the folder of a killed worker.
    """
    from .multidownload import get_send_temp_dir

    if job_id is None:
        path = Path(tempfile.mkdtemp(prefix="romhoard_send_"))
    else:
        path = get_send_temp_dir(job_id)
        path.mkdir(parents=True, exist_ok=True)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def send_games_to_device(
    games: list[Game],
    device: Device,
    progress_callback: Optional[Callable[[SendProgress], None]] = None,
    max_retries: int = 3,
    roms: Optional[list[ROM]] = None,
    job_id: Optional[int] = None,
) -> tuple[list[FileResult], list[FileResult], list[FileResult], list[ImageResult]]:
    """
    Upload games and images to device via FTP/SFTP.

    Each ROM is sent as the files it is delivered as, under the paths a
    bundle gives them (`plan_delivery`): a ROM standing for a whole disc
    archive sends every file of the archive. A game's image is sent after
    its ROM's files, paired with the first one.

    Args:
        games: List of games to upload (ignored if roms is provided)
        device: Device with transfer configuration
        progress_callback: Optional callback for progress updates
        max_retries: Number of retry attempts per file (default: 3)
        roms: Optional list of specific ROMs to upload (takes precedence over games)
        job_id: The SendJob's ID, which names the folder archived files are
            extracted into (`get_send_temp_dir`)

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
    rom_files = _plan_sends(all_items)
    total_bytes = sum(file.part.size for _, files in rom_files for file in files)
    total_files = sum(len(files) for _, files in rom_files)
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

        # 5. Upload each ROM's files, then its image
        with _extraction_dir(job_id) as temp_dir:
            for game, files in rom_files:
                results = []
                for file in files:
                    result = _send_file(
                        client,
                        device,
                        game,
                        file,
                        progress,
                        progress_callback,
                        max_retries,
                        temp_dir,
                    )
                    if result.skipped:
                        skipped.append(result)
                    elif result.success:
                        uploaded.append(result)
                    else:
                        failed.append(result)
                    results.append(result)
                    if progress_callback:
                        progress_callback(progress)

                # Upload (or keep) the image of a ROM that arrived complete
                if device.include_images and all(r.success for r in results):
                    image_result = _upload_game_image(
                        client=client,
                        game=game,
                        rom_filename=results[0].filename,
                        device=device,
                        progress=progress,
                    )
                    if image_result:
                        image_results.append(image_result)
                        if progress_callback:
                            progress_callback(progress)

    finally:
        client.close()

    return uploaded, skipped, failed, image_results
