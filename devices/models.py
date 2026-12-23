"""Device and DevicePreset models for ROM organization and transfer configuration."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from django.core.exceptions import ValidationError
from django.core.validators import validate_slug
from django.db import models

from library.crypto import decrypt_value, encrypt_value

_IMAGE_PLACEHOLDER_RE = re.compile(r"\{(root_path|system|romname|romname_ext)\}")
_MAX_INT32 = 2147483647
_SYSTEM_PATH_KEYS = frozenset({"folder", "game_folders"})


def _check_text(value: Any, label: str) -> None:
    """Recursively reject text PostgreSQL cannot store in strings, dicts and lists.

    That is NUL characters and lone surrogates (JSON allows ``"\\ud800"``).

    Args:
        value: Value to check, including nested keys and items.
        label: How error messages name the value, e.g. ``"'name'"``.

    Raises:
        ValueError: A string contains NUL or is not valid Unicode.
    """
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError(f"{label} must not contain NUL characters")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError(f"{label} must be valid Unicode text") from None
    elif isinstance(value, Mapping):
        for key, item in value.items():
            _check_text(key, label)
            _check_text(item, label)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_text(item, label)


def _has_control_chars(value: str) -> bool:
    """Return True if value contains any ASCII control character."""
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _validate_path_string(value: str, field: str) -> None:
    """Validate a device path field against traversal, backslashes, and control chars."""
    if _has_control_chars(value):
        raise ValueError(f"'{field}' must not contain control characters")
    if "\\" in value:
        raise ValueError(f"'{field}' must not contain backslashes")
    if any(segment == ".." for segment in value.split("/")):
        raise ValueError(f"'{field}' must not contain '..' path segments")


def _validate_image_path_template(template: str) -> None:
    """Validate an image_path_template string and its placeholders."""
    _validate_path_string(template, "image_path_template")
    if not template:
        return
    remainder = _IMAGE_PLACEHOLDER_RE.sub("", template)
    if "{" in remainder or "}" in remainder:
        raise ValueError(
            "Invalid placeholder in 'image_path_template'. "
            "Allowed placeholders: {root_path}, {system}, {romname}, {romname_ext}"
        )
    # Catch patterns like "{root_path}../foo" that collapse to ".." when root_path is empty
    collapsed = template.replace("{root_path}", "")
    if any(segment == ".." for segment in collapsed.split("/")):
        raise ValueError(
            "'image_path_template' must not contain '..' path segments"
        )


def _safe_device_path(path: str, *, relative: bool = True) -> str:
    """Return a rendered device path if writing to it stays inside its folder.

    Args:
        path: "/"-separated path built from the device configuration.
        relative: Whether the path must also be relative (ZIP members and
            paths below the transfer prefix).

    Returns:
        ``path`` unchanged.

    Raises:
        ValueError: The path has a ``..`` segment, or is absolute although it
            must be relative.
    """
    if ".." in path.split("/") or (relative and path.startswith("/")):
        raise ValueError(
            f"Path '{path}' leaves its folder: it must be relative "
            "and contain no '..' segments"
        )
    return path


def _check_rendered_paths(data: Mapping[str, Any]) -> None:
    """Render the ROM and image paths of every configured system and check them.

    Placeholders can join harmless pieces into ``..`` (a ``.`` folder next to
    a ``.`` in the template), so the rendered paths are what counts.

    Raises:
        ValueError: A rendered path leaves its folder.
    """
    fields = ("root_path", "system_paths", "image_path_template")
    probe = Device(include_images=True, **{f: data[f] for f in fields if f in data})
    for system in {*probe.system_paths, "system"}:
        probe.get_rom_path(system, "Game", "game.bin")
        probe.get_image_path(system, "game.bin")


def validate_device_config(
    data: Mapping[str, Any], *, require_slug: bool = False
) -> None:
    """Validate device configuration fields for forms and JSON imports.

    Args:
        data: Mapping of Device field names to values.
        require_slug: Whether ``slug`` must be present and non-empty.

    Raises:
        ValueError: If any field fails type, length, range, path, or schema checks.
    """
    for field, value in data.items():
        _check_text(field, "Field names")
        _check_text(value, f"'{field}'")

    required = ["name"]
    if require_slug:
        required.append("slug")
    for field in required:
        if field not in data:
            raise ValueError(f"missing required field '{field}'")

    string_fields = (
        "slug",
        "name",
        "description",
        "root_path",
        "transfer_type",
        "transfer_host",
        "transfer_user",
        "transfer_password",
        "transfer_path_prefix",
        "image_type",
        "image_path_template",
    )
    for field in string_fields:
        if field not in data:
            continue
        value = data[field]
        if not isinstance(value, str):
            raise ValueError(f"'{field}' must be a string")
        if field in required and not value.strip():
            raise ValueError(f"'{field}' must not be empty")
        if field != "transfer_password":
            max_length = Device._meta.get_field(field).max_length
            if max_length and len(value) > max_length:
                raise ValueError(f"'{field}' exceeds {max_length} characters")

    if "slug" in data:
        try:
            validate_slug(data["slug"])
        except ValidationError as exc:
            raise ValueError(
                "'slug' must contain only letters, numbers, hyphens or underscores"
            ) from exc

    if "transfer_host" in data and _has_control_chars(data["transfer_host"]):
        raise ValueError("'transfer_host' must not contain control characters")

    for path_field in ("root_path", "transfer_path_prefix"):
        if path_field in data:
            _validate_path_string(data[path_field], path_field)

    if "image_path_template" in data:
        _validate_image_path_template(data["image_path_template"])

    for bool_field in ("has_wifi", "transfer_anonymous", "include_images"):
        if bool_field in data and not isinstance(data[bool_field], bool):
            raise ValueError(f"'{bool_field}' must be a boolean")

    if "transfer_type" in data:
        if data["transfer_type"] not in dict(Device.TRANSFER_CHOICES):
            raise ValueError("unsupported 'transfer_type'")

    if "transfer_port" in data and data["transfer_port"] is not None:
        port = data["transfer_port"]
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("'transfer_port' must be an integer between 1 and 65535")

    if "image_type" in data:
        if data["image_type"] not in dict(Device.IMAGE_TYPE_CHOICES):
            raise ValueError("unsupported 'image_type'")

    if "image_max_width" in data and data["image_max_width"] is not None:
        width = data["image_max_width"]
        if type(width) is not int or not 0 <= width <= _MAX_INT32:
            raise ValueError("'image_max_width' must be a nonnegative integer")

    if "system_paths" in data:
        system_paths = data["system_paths"]
        if not isinstance(system_paths, dict):
            raise ValueError("'system_paths' must be an object")
        for system, config in system_paths.items():
            if (
                not isinstance(system, str)
                or not system.strip()
                or _has_control_chars(system)
                or "/" in system
                or "\\" in system
                or system == ".."
            ):
                raise ValueError("Invalid system key in 'system_paths'")
            if isinstance(config, str):
                if len(config) > 255:
                    raise ValueError("system folder exceeds 255 characters")
                _validate_path_string(config, f"system_paths.{system}")
            elif isinstance(config, dict):
                unknown = set(config) - _SYSTEM_PATH_KEYS
                if unknown:
                    raise ValueError(
                        f"Unsupported keys in system_paths['{system}']: "
                        f"{', '.join(sorted(unknown))}"
                    )
                if "folder" in config:
                    folder = config["folder"]
                    if not isinstance(folder, str):
                        raise ValueError("system folder must be a string")
                    if len(folder) > 255:
                        raise ValueError("system folder exceeds 255 characters")
                    _validate_path_string(folder, f"system_paths.{system}.folder")
                if "game_folders" in config and not isinstance(
                    config["game_folders"], bool
                ):
                    raise ValueError("game_folders must be a boolean")
            else:
                raise ValueError("each system path must be a string or object")

    _check_rendered_paths(data)


class DevicePreset(models.Model):
    """Pre-configured device settings that can be applied to devices."""

    slug = models.SlugField(unique=True, primary_key=True)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    tags = models.JSONField(
        default=list, help_text="Search tags like ['muos', 'anbernic']"
    )
    is_builtin = models.BooleanField(
        default=False, help_text="True for repo-shipped presets"
    )

    # Configuration sections (each optional)
    folders_config = models.JSONField(
        null=True,
        blank=True,
        help_text="Folder settings: {root_path, system_paths}",
    )
    images_config = models.JSONField(
        null=True,
        blank=True,
        help_text="Image settings: {path_template, max_width, image_type}",
    )
    transfer_config = models.JSONField(
        null=True,
        blank=True,
        help_text="Transfer settings: {protocol, port, user, password, path_prefix, anonymous}",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name

    @property
    def has_folders(self) -> bool:
        """Check if preset has folder configuration."""
        return bool(self.folders_config)

    @property
    def has_images(self) -> bool:
        """Check if preset has image configuration."""
        return bool(self.images_config)

    @property
    def has_transfer(self) -> bool:
        """Check if preset has transfer configuration."""
        return bool(self.transfer_config and self.transfer_config.get("protocol"))


class Device(models.Model):
    """A gaming device with ROM organization and optional transfer configuration."""

    # Device identity
    name = models.CharField(max_length=100)
    slug = models.SlugField(unique=True)
    description = models.TextField(blank=True)

    # ROM Organization
    root_path = models.CharField(
        max_length=255,
        default="Roms/",
        help_text="Root path in ZIP (e.g., 'Roms/', '/Roms/', 'ROMS/')",
    )
    system_paths = models.JSONField(
        default=dict,
        help_text="Per-system folder config: {system_slug: {folder: str, game_folders?: bool}}",
    )

    # WiFi capability
    has_wifi = models.BooleanField(
        default=True,
        help_text="Whether this device has WiFi capability for FTP/SFTP transfers",
    )

    # Transfer configuration
    TRANSFER_NONE = ""
    TRANSFER_FTP = "ftp"
    TRANSFER_FTPS = "ftps"
    TRANSFER_SFTP = "sftp"
    TRANSFER_CHOICES = [
        (TRANSFER_NONE, "None"),
        (TRANSFER_FTP, "FTP"),
        (TRANSFER_FTPS, "FTPS (TLS)"),
        (TRANSFER_SFTP, "SFTP (SSH)"),
    ]

    transfer_type = models.CharField(
        max_length=10,
        choices=TRANSFER_CHOICES,
        default=TRANSFER_NONE,
        blank=True,
        help_text="Protocol for transferring ROMs to device",
    )
    transfer_host = models.CharField(
        max_length=255, blank=True, help_text="FTP/SFTP server hostname or IP"
    )
    transfer_port = models.IntegerField(
        null=True,
        blank=True,
        help_text="Port (default: 21 for FTP/FTPS, 22 for SFTP)",
    )
    transfer_user = models.CharField(max_length=100, blank=True, help_text="Username")
    _transfer_password = models.TextField(
        blank=True,
        default="",
        help_text="Encrypted password",
        db_column="transfer_password",  # Keep same DB column name
    )
    transfer_anonymous = models.BooleanField(
        default=False,
        help_text="Use anonymous FTP login (no credentials)",
    )
    transfer_path_prefix = models.CharField(
        max_length=255,
        blank=True,
        help_text="Absolute path to storage mount point on device (e.g., '/mnt/SDCARD')",
    )

    # Image configuration
    IMAGE_TYPE_COVER = "cover"
    IMAGE_TYPE_SCREENSHOT = "screenshot"
    IMAGE_TYPE_MIX = "mix"
    IMAGE_TYPE_CHOICES = [
        (IMAGE_TYPE_COVER, "Box Art"),
        (IMAGE_TYPE_SCREENSHOT, "Screenshot"),
        (IMAGE_TYPE_MIX, "Mix Art"),
    ]

    include_images = models.BooleanField(
        default=False,
        help_text="Include images when sending/downloading games to this device",
    )
    image_type = models.CharField(
        max_length=20,
        choices=IMAGE_TYPE_CHOICES,
        default=IMAGE_TYPE_COVER,
        help_text="Default image type to include",
    )

    # Preset tracking
    applied_preset = models.CharField(
        max_length=50,
        blank=True,
        help_text="Slug of last applied preset (informational only)",
    )
    image_path_template = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Path pattern for images. Placeholders: {root_path}, {system}, {romname}, {romname_ext}",
    )
    image_max_width = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Maximum image width in pixels (resizes maintaining aspect ratio)",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name

    # Password encryption property
    @property
    def transfer_password(self) -> str:
        """Get decrypted transfer password."""
        if not self._transfer_password:
            return ""
        decrypted = decrypt_value(self._transfer_password)
        if decrypted is None:
            # Decryption failed (e.g., SECRET_KEY changed) - return empty
            return ""
        return decrypted

    @transfer_password.setter
    def transfer_password(self, value: str | None) -> None:
        """Set and encrypt transfer password."""
        if not value:
            self._transfer_password = ""
        else:
            self._transfer_password = encrypt_value(value)

    # ROM path methods

    def _configured_folder(self, system_slug: str) -> str:
        """The folder configured for a system, or "" if none."""
        config = self.system_paths.get(system_slug, {})
        if isinstance(config, str):
            # Handle legacy simple string format
            return config.strip("/")
        if isinstance(config, dict):
            return str(config.get("folder") or "").strip("/")
        return ""

    def get_system_folder(self, system_slug: str) -> str:
        """Get the folder name for a system.

        An unconfigured system falls back to its slug, lowercased when every
        configured folder is lowercase (EmulationStation OSes such as Batocera
        and ROCKNIX name all their case-sensitive folders that way), else
        uppercased.

        Args:
            system_slug: System identifier (e.g., "gba")

        Returns:
            Folder name (e.g., "GBA")
        """
        folder = self._configured_folder(system_slug)
        if folder:
            return folder
        configured = "".join(map(self._configured_folder, self.system_paths))
        return system_slug.lower() if configured.islower() else system_slug.upper()

    def use_game_folders_for_system(self, system_slug: str) -> bool:
        """Check if game folders should be used for a system.

        Args:
            system_slug: System identifier (e.g., "gba")

        Returns:
            Whether to use game folders for this system (defaults to False)
        """
        config = self.system_paths.get(system_slug, {})
        if isinstance(config, dict):
            return config.get("game_folders", False)
        return False

    def get_rom_path(self, system_slug: str, game_name: str, filename: str) -> str:
        """Build the full path for a ROM in the ZIP.

        Args:
            system_slug: System identifier (e.g., "gba")
            game_name: Sanitized game name
            filename: ROM filename

        Returns:
            Full path like "Roms/GBA/game.gba" or "Roms/GBA/Game Name/game.gba"

        Raises:
            ValueError: The path would leave the device's folders.
        """
        parts: list[str] = []
        root = self.root_path.strip("/")
        if root:
            parts.append(root)
        parts.append(self.get_system_folder(system_slug))

        if self.use_game_folders_for_system(system_slug):
            parts.append(game_name)

        parts.append(filename)
        return _safe_device_path("/".join(parts))

    # Transfer methods

    @property
    def default_port(self) -> int:
        """Get default port for transfer type."""
        if self.transfer_type == self.TRANSFER_SFTP:
            return 22
        return 21

    @property
    def effective_port(self) -> int:
        """Get configured port or default."""
        return self.transfer_port or self.default_port

    @property
    def has_transfer_config(self) -> bool:
        """Check if transfer is configured and WiFi is enabled."""
        return bool(self.has_wifi and self.transfer_type and self.transfer_host)

    def clear_transfer_config(self) -> None:
        """Clear all transfer configuration fields."""
        self.transfer_type = self.TRANSFER_NONE
        self.transfer_host = ""
        self.transfer_port = None
        self.transfer_user = ""
        self.transfer_password = ""
        self.transfer_anonymous = False
        self.transfer_path_prefix = ""

    def apply_transfer_settings(self, data: Mapping[str, Any]) -> None:
        """Copy posted transfer settings onto this device; the caller saves.

        ``data`` is the send modal's JSON payload or the device form's POST
        data, keyed by field name (``transfer_host``, ...). Only keys present in
        ``data`` change anything. Values are applied as posted (blank clears),
        except that a blank password keeps the stored one. Whitespace is
        trimmed from every value but the password. ``transfer_anonymous``
        accepts a JSON boolean or a checkbox value.

        Args:
            data: Posted transfer settings.

        Raises:
            ValueError: ``transfer_port`` is not a whole number in 1..65535.
        """
        for field in (
            "transfer_type",
            "transfer_host",
            "transfer_user",
            "transfer_path_prefix",
        ):
            if field in data:
                setattr(self, field, str(data[field] or "").strip())
        if "transfer_port" in data:
            port = str(data["transfer_port"] or "").strip()
            try:
                parsed_port = int(port) if port else None
            except ValueError:
                raise ValueError("Invalid port number") from None
            if parsed_port is not None and not 1 <= parsed_port <= 65535:
                raise ValueError("Port must be between 1 and 65535")
            self.transfer_port = parsed_port
        if data.get("transfer_password"):
            self.transfer_password = str(data["transfer_password"])
        if "transfer_anonymous" in data:
            self.transfer_anonymous = data["transfer_anonymous"] in (True, "on", "true")

    def get_effective_transfer_path(self, relative_path: str = "") -> str:
        """Build the full remote path for FTP/SFTP transfers.

        Combines transfer_path_prefix, root_path, and optional relative_path.

        Args:
            relative_path: Optional path relative to the root_path

        Returns:
            Full absolute or relative remote path

        Raises:
            ValueError: The path would leave the device's folders.
        """
        prefix = self.transfer_path_prefix.rstrip("/")
        root = self.root_path.strip("/")

        # Determine if we should treat this as an absolute path
        is_absolute = self.transfer_path_prefix.startswith("/")

        if prefix:
            path = f"{prefix}/{root}" if root else prefix
        else:
            path = root

        if relative_path:
            rel = relative_path.lstrip("/")
            path = f"{path}/{rel}" if path else rel

        if is_absolute and not path.startswith("/"):
            path = f"/{path}"

        return _safe_device_path(path, relative=False)

    # Image path methods

    def get_image_path(self, system_slug: str, rom_filename: str) -> str | None:
        """Build the path for an image file (for ZIP archives).

        Uses strict allowlist placeholder substitution on ``image_path_template``
        and strips empty path segments so empty ``root_path`` never produces a
        leading slash.

        Args:
            system_slug: System identifier (e.g., "gba")
            rom_filename: The ROM filename including extension (e.g., "mario.gba")

        Returns:
            Image path or None if images not enabled

        Raises:
            ValueError: The rendered path would leave the device's folders.
        """
        if not self.include_images or not self.image_path_template:
            return None

        system_folder = self.get_system_folder(system_slug)
        rom_path = Path(rom_filename)
        values = {
            "root_path": self.root_path.strip("/"),
            "system": system_folder,
            "romname": rom_path.stem,
            "romname_ext": rom_filename,
        }

        rendered = _IMAGE_PLACEHOLDER_RE.sub(
            lambda match: values[match.group(1)], self.image_path_template
        )
        normalized = "/".join(part for part in rendered.split("/") if part)
        return _safe_device_path(normalized) if normalized else None

    def get_effective_image_path(
        self, system_slug: str, rom_filename: str
    ) -> str | None:
        """Build the full remote path for an image including transfer_path_prefix.

        Args:
            system_slug: System identifier
            rom_filename: ROM filename with extension

        Returns:
            Full remote path for FTP/SFTP or None if images not enabled

        Raises:
            ValueError: The path would leave the device's folders.
        """
        image_path = self.get_image_path(system_slug, rom_filename)
        if not image_path:
            return None

        prefix = self.transfer_path_prefix.rstrip("/")
        is_absolute = self.transfer_path_prefix.startswith("/")

        if prefix:
            path = f"{prefix}/{image_path.lstrip('/')}"
        else:
            path = image_path.lstrip("/")

        if is_absolute and not path.startswith("/"):
            path = f"/{path}"

        return _safe_device_path(path, relative=False)

    # Preset methods

    def apply_preset(self, preset: DevicePreset) -> None:
        """Apply a preset configuration to this device.

        Copies all available configuration from the preset to this device.

        Args:
            preset: DevicePreset to apply
        """
        if preset.folders_config:
            config = preset.folders_config
            if "root_path" in config:
                self.root_path = config["root_path"] or ""
            if "system_paths" in config and isinstance(config["system_paths"], dict):
                # Merge with existing, preset takes precedence
                self.system_paths = {**self.system_paths, **config["system_paths"]}

        if preset.images_config:
            config = preset.images_config
            self.include_images = True
            if "path_template" in config:
                self.image_path_template = config["path_template"] or ""
            if "max_width" in config:
                self.image_max_width = config["max_width"]
            if "image_type" in config:
                self.image_type = config["image_type"] or self.IMAGE_TYPE_COVER

        if preset.has_transfer:
            config = preset.transfer_config
            self.has_wifi = True
            self.transfer_type = config.get("protocol") or ""
            self.transfer_port = config.get("port")
            self.transfer_user = config.get("user") or ""
            self.transfer_password = config.get("password") or ""
            self.transfer_anonymous = bool(config.get("anonymous", False))
            self.transfer_path_prefix = config.get("path_prefix") or ""
        else:
            self.has_wifi = False
            self.clear_transfer_config()

        self.applied_preset = preset.slug
