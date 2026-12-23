"""Hasheous.org API lookup service."""

import logging
import os
import re
import threading
import time
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Optional

import requests
from django.utils import timezone

from library.parser import parse_rom_filename, uninvert_article

from .base import LookupResult, LookupService
from .session import http_session

if TYPE_CHECKING:
    from library.models import System

logger = logging.getLogger(__name__)

# API configuration. HASHEOUS_API_BASE points at a local caching proxy in
# development (scripts/hasheous_proxy.py).
DEFAULT_API_BASE = "https://hasheous.org/api/v1/"
# (connect, read) seconds: fail fast when Hasheous is unreachable, but give a
# slow-but-alive Hasheous time (single lookups take up to ~6 s at times)
API_TIMEOUT = (5, 20)
REQUEST_DELAY = 0.5  # seconds between requests to be polite
OUTAGE_COOLDOWN = 600  # seconds to skip Hasheous after it fails to answer
# Hasheous keeps adding hashes: a remembered miss is asked again after this
MISS_CACHE_TTL = timedelta(days=30)

# Last request timestamp for rate limiting
_last_request_time = 0.0
# Serializes rate-limit slot claims so concurrent tasks cannot post together
_rate_limit_lock = threading.Lock()
# time.monotonic() until which Hasheous is treated as down (per process)
_unavailable_until = 0.0

# Mapping from Hasheous platform names to our system slugs
PLATFORM_TO_SLUG = {
    # Nintendo
    "Nintendo Super Nintendo Entertainment System": "snes",
    "Nintendo Game Boy": "gb",
    "Nintendo Game Boy Color": "gbc",
    "Nintendo Game Boy Advance": "gba",
    "Nintendo Entertainment System": "nes",
    "Super Nintendo Entertainment System": "snes",
    "Nintendo 64": "n64",
    "Nintendo DS": "nds",
    "Nintendo 3DS": "3ds",
    "Nintendo GameCube": "gamecube",
    "Nintendo Wii": "wii",
    "Nintendo Switch": "switch",
    "Nintendo Virtual Boy": "vb",
    "Pokemon Mini": "pokemini",
    # Sega
    "Sega Master System": "sms",
    "Sega Genesis": "genesis",
    "Sega Mega Drive": "genesis",
    "Sega Game Gear": "gg",
    "Sega CD": "segacd",
    "Sega 32X": "32x",
    "Sega Saturn": "saturn",
    "Sega Dreamcast": "dreamcast",
    "Sega SG-1000": "sg1000",
    # Sony
    "Sony PlayStation": "ps1",
    "Sony PlayStation 2": "ps2",
    "Sony PlayStation 3": "ps3",
    "Sony PlayStation Portable": "psp",
    # Atari
    "Atari 2600": "2600",
    "Atari 5200": "5200",
    "Atari 7800": "7800",
    "Atari Lynx": "lynx",
    "Atari Jaguar": "jaguar",
    "Atari ST": "atarist",
    # NEC
    "NEC PC Engine": "pce",
    "TurboGrafx-16": "pce",
    "NEC PC Engine SuperGrafx": "sgfx",
    # SNK
    "Neo Geo Pocket": "ngp",
    "Neo Geo Pocket Color": "ngp",
    "Neo Geo CD": "neocd",
    "Neo Geo": "neogeo",
    # Other
    "Arcade": "arcade",
    "MSX": "msx",
    "MSX2": "msx",
    "ColecoVision": "coleco",
    "Intellivision": "intv",
    "Vectrex": "vectrex",
    "WonderSwan": "ws",
    "WonderSwan Color": "ws",
    "Bandai WonderSwan": "ws",
    "Bandai WonderSwan Color": "ws",
    "Watara Supervision": "supervision",
    "Tiger Game.com": "gamecom",
    "Commodore 64": "c64",
    "Commodore Amiga": "amiga",
    "3DO": "3do",
}

# Hasheous platforms with no RomHoard system: never a match, but known, so
# they are not reported as missing from PLATFORM_TO_SLUG
UNSUPPORTED_PLATFORMS = frozenset(
    {"Nintendo Wii U", "Sony PlayStation Vita", "NEC PC-FX", "Philips CD-i"}
)


def _field(record: object, *keys: str) -> Any:
    """Read a nested response field, treating JSON null like a missing key."""
    for key in keys:
        record = record.get(key) if isinstance(record, dict) else None
    return record


def _platform_matches(platform_name: str, system: "System") -> bool:
    """Check if a Hasheous platform is our target system."""
    slug = PLATFORM_TO_SLUG.get(platform_name)
    if slug is None:
        if platform_name not in UNSUPPORTED_PLATFORMS:
            logger.warning(
                "Hasheous returned unknown platform '%s' - add to PLATFORM_TO_SLUG",
                platform_name,
            )
        return False
    return slug == system.slug


def _result_from_cache(cached: dict, system: "System") -> Optional[LookupResult]:
    """Build the result of a cached match, or None if it is another platform's.

    The cache stores what the first lookup parsed: the name and the region,
    revision and tags of the matched ROM.
    """
    platform_name = _field(cached, "platform", "name") or ""
    if platform_name and not _platform_matches(platform_name, system):
        return None
    # Matches cached while another system asked were never parsed
    name = uninvert_article(cached["_game_name"]) or _clean_name(cached["name"])
    if not name:
        return None
    return LookupResult(
        name=name,
        region=cached["_region"],
        revision=cached["_revision"],
        tags=cached["_tags"],
        source=_field(cached, "signature", "rom", "signatureSource") or "hasheous",
        confidence=0.9,
        raw_name=cached["name"],
    )


def _clean_name(name: str) -> str:
    """Clean up a Hasheous name by removing catalog number prefixes.

    Hasheous names often include prefixes like "0983 - " from No-Intro numbering.
    """
    # Remove leading number prefixes like "0983 - " or "1234 - "
    cleaned = re.sub(r"^\d{3,4}\s*-\s*", "", name)
    # "Grinch, The" -> "The Grinch", matching filename-derived names
    return uninvert_article(cleaned.strip())


def _check_cache(hash_type: str, hash_value: str) -> tuple[bool, dict | None]:
    """Check cache for a hash lookup.

    Args:
        hash_type: Type of hash ("crc32", "sha1", "md5")
        hash_value: The hash value to look up

    Returns:
        Tuple of (found_in_cache, cached_result).
        If found_in_cache is True but cached_result is None, it means
        the hash was previously looked up and had no match.
    """
    from library.models import HasheousCache

    try:
        cache_entry = HasheousCache.objects.get(
            hash_type=hash_type, hash_value=hash_value.lower()
        )

        if not cache_entry.matched:
            if cache_entry.created_at <= timezone.now() - MISS_CACHE_TTL:
                return False, None
            # Known no-match
            logger.debug(
                "Hasheous cache hit (no match): %s=%s", hash_type, hash_value[:8]
            )
            return True, None

        # Reconstruct the API response format
        cached_result = {
            "name": cache_entry.raw_name,
            "platform": {"name": cache_entry.platform_name},
            "signature": {
                "rom": {"signatureSource": cache_entry.source},
            },
            # Store parsed data for convenience
            "_cached": True,
            "_game_name": cache_entry.game_name,
            "_region": cache_entry.region,
            "_revision": cache_entry.revision,
            "_tags": cache_entry.tags,
        }
        logger.debug(
            "Hasheous cache hit (matched): %s=%s -> %s",
            hash_type,
            hash_value[:8],
            cache_entry.game_name,
        )
        return True, cached_result

    except HasheousCache.DoesNotExist:
        return False, None


def _save_to_cache(
    hash_type: str,
    hash_value: str,
    api_response: dict | None,
    parsed: "LookupResult | None" = None,
) -> None:
    """Save lookup result to cache.

    Args:
        hash_type: Type of hash ("crc32", "sha1", "md5")
        hash_value: The hash value
        api_response: Raw API response dict, or None if no match
        parsed: Parsed LookupResult (if available) for storing game info
    """
    from library.models import HasheousCache

    try:
        if api_response is None:
            # Cache a no-match
            HasheousCache.objects.update_or_create(
                hash_type=hash_type,
                hash_value=hash_value.lower(),
                defaults={"matched": False, "created_at": timezone.now()},
            )
            logger.debug(
                "Hasheous cache saved (no match): %s=%s", hash_type, hash_value[:8]
            )
        else:
            # Cache a match
            defaults = {
                "matched": True,
                "raw_name": api_response.get("name") or "",
                "platform_name": _field(api_response, "platform", "name") or "",
                "source": _field(api_response, "signature", "rom", "signatureSource")
                or "hasheous",
            }

            # Add parsed info if available
            if parsed:
                defaults.update(
                    {
                        "game_name": parsed.name,
                        "region": parsed.region,
                        "revision": parsed.revision,
                        "tags": parsed.tags,
                    }
                )

            HasheousCache.objects.update_or_create(
                hash_type=hash_type,
                hash_value=hash_value.lower(),
                defaults=defaults,
            )
            logger.debug(
                "Hasheous cache saved (matched): %s=%s -> %s",
                hash_type,
                hash_value[:8],
                defaults.get("game_name", defaults["raw_name"]),
            )

    except Exception as e:
        # Don't fail the lookup if caching fails
        logger.warning("Failed to save Hasheous cache: %s", e)


def _rate_limit():
    """Enforce rate limiting between API requests."""
    global _last_request_time
    with _rate_limit_lock:
        elapsed = time.monotonic() - _last_request_time
        if elapsed < REQUEST_DELAY:
            time.sleep(REQUEST_DELAY - elapsed)
        _last_request_time = time.monotonic()


def _lookup_url() -> str:
    """Return the Lookup/ByHash endpoint, honoring HASHEOUS_API_BASE."""
    base = os.environ.get("HASHEOUS_API_BASE") or DEFAULT_API_BASE
    return base.rstrip("/") + "/Lookup/ByHash"


def hasheous_available() -> bool:
    """Return whether Hasheous may be called (no recent outage)."""
    return time.monotonic() >= _unavailable_until


def _mark_unavailable(reason: str) -> None:
    """Skip Hasheous API calls for OUTAGE_COOLDOWN after it fails to answer.

    An unresponsive Hasheous would otherwise cost a full timeout per ROM.
    """
    global _unavailable_until
    _unavailable_until = time.monotonic() + OUTAGE_COOLDOWN
    logger.warning(
        "Hasheous unavailable (%s); skipping it for %d minutes",
        reason,
        OUTAGE_COOLDOWN // 60,
    )


def lookup_hasheous_cache(
    system: "System",
    crc32: str = "",
    sha1: str = "",
    md5: str = "",
) -> Optional[LookupResult]:
    """Check Hasheous cache for a match without making API calls.

    Cached matches of another platform are not results for this system.

    Args:
        system: Target system for validation
        crc32: CRC32 hash to look up
        sha1: SHA1 hash to look up
        md5: MD5 hash to look up

    Returns:
        LookupResult if cached match found, None otherwise
    """
    # Try each hash type in order of preference (SHA1 > MD5 > CRC32)
    for hash_type, hash_value in [("sha1", sha1), ("md5", md5), ("crc32", crc32)]:
        if not hash_value:
            continue
        _, cached = _check_cache(hash_type, hash_value)
        result = _result_from_cache(cached, system) if cached else None
        if result:
            logger.info(
                "Hasheous cache lookup hit for %s: '%s' [%s]",
                system.slug,
                result.name,
                result.region or "no region",
            )
            return result

    return None


# _api_lookup() keyword for each hash type
_LOOKUP_ARGS = {"sha1": "sha1", "md5": "md5", "crc32": "crc"}


class HasheousLookupService(LookupService):
    """Hasheous.org API lookup service."""

    name = "hasheous"

    def lookup(  # noqa: ARG002
        self,
        system: "System",
        crc32: str = "",
        sha1: str = "",
        md5: str = "",
        file_path: str = "",
        game_name: str = "",
        allow_name_search: bool = True,
    ) -> Optional[LookupResult]:
        """Look up ROM by hash using Hasheous API.

        Note: For arcade ROMs (archive_as_rom systems), this service is skipped.
        Arcade identification uses ScreenScraper's romnom lookup instead, which
        matches the MAME short name (ZIP filename) directly to games.

        Note: game_name is not used by Hasheous (hash-only lookup), but is
        accepted for interface compatibility.
        Note: allow_name_search is accepted for interface compatibility but
        ignored — Hasheous is a hash-only lookup service.
        """
        # Skip arcade systems - they use ScreenScraper romnom lookup instead
        # Individual file CRC lookups don't work for arcade because many ROM chips
        # (palette PROMs, timing circuits) are shared across different games
        if system.archive_as_rom:
            return None

        # Prefer SHA1 > MD5 > CRC32 (more reliable matches); the first hash
        # Hasheous knows decides
        for hash_type, hash_value in (("sha1", sha1), ("md5", md5), ("crc32", crc32)):
            if not hash_value:
                continue
            response = self._api_lookup(**{_LOOKUP_ARGS[hash_type]: hash_value})
            if not response:
                continue
            if response.get("_cached"):
                return _result_from_cache(response, system)
            parsed = self._parse_response(response, system)
            if parsed:
                _save_to_cache(hash_type, hash_value, response, parsed)
            return parsed

        return None

    def is_available(self, system: "System") -> bool:
        """Hasheous is always available (external service)."""
        return True

    def _api_lookup(
        self,
        crc: str = "",
        sha1: str = "",
        md5: str = "",
    ) -> Optional[dict[str, Any]]:
        """Make API request to Hasheous with caching.

        Checks the cache first before making an API call. Caches both
        successful matches and known misses to avoid repeated API calls.

        Args:
            crc: CRC32 hash
            sha1: SHA1 hash
            md5: MD5 hash

        Returns:
            Response dict if found, None otherwise
        """
        # Determine which hash to use (prefer SHA1 > MD5 > CRC32)
        if sha1:
            hash_type, hash_value = "sha1", sha1.lower()
        elif md5:
            hash_type, hash_value = "md5", md5.lower()
        elif crc:
            hash_type, hash_value = "crc32", crc.lower()
        else:
            return None

        # Check cache first
        found_in_cache, cached_result = _check_cache(hash_type, hash_value)
        if found_in_cache:
            return cached_result  # Could be dict or None (no-match)

        if not hasheous_available():
            return None

        # Rate limit only for actual API calls
        _rate_limit()

        # Build request body
        body = {}
        if crc:
            body["crc"] = crc.lower()
        if sha1:
            body["shA1"] = sha1.lower()
        if md5:
            body["mD5"] = md5.lower()

        try:
            response = http_session().post(
                _lookup_url(),
                json=body,
                timeout=API_TIMEOUT,
                headers={"Content-Type": "application/json"},
            )
        except requests.RequestException as e:
            _mark_unavailable(type(e).__name__)
            return None

        if response.status_code == 404:
            # Not found - cache the miss
            _save_to_cache(hash_type, hash_value, None)
            return None

        if response.status_code == 429 or response.status_code >= 500:
            _mark_unavailable(f"HTTP {response.status_code}")
            return None

        if response.status_code != 200:
            # Don't cache errors - might be transient
            logger.warning(
                "Hasheous API error: status=%d, body=%s",
                response.status_code,
                response.text[:200],
            )
            return None

        try:
            result = response.json()
        except ValueError:
            _mark_unavailable("invalid JSON response")
            return None
        if not isinstance(result, dict):
            logger.warning("Hasheous API returned unexpected payload: %r", result)
            return None

        # Cache the successful result (parsed info added later in _parse_response)
        _save_to_cache(hash_type, hash_value, result)
        return result

    def _platform_matches(self, platform_name: str, system: "System") -> bool:
        """Check if Hasheous platform matches our target system."""
        return _platform_matches(platform_name, system)

    def _parse_response(
        self, response: dict[str, Any], system: "System"
    ) -> Optional[LookupResult]:
        """Parse Hasheous response into LookupResult.

        Args:
            response: Raw API response dict
            system: Target system for validation

        Returns:
            LookupResult if valid, None if platform mismatch
        """
        # The top-level "name" is the clean database name without tags
        game_name = response.get("name") or _field(
            response, "signature", "game", "name"
        )
        if not game_name:
            return None

        # Validate platform matches our system. Arcade sets are identified by
        # romnom instead (lookup() skips archive_as_rom systems), so an
        # "Arcade" answer is just another platform.
        platform_name = _field(response, "platform", "name") or ""
        if platform_name and not _platform_matches(platform_name, system):
            logger.debug(
                "Hasheous platform mismatch: got '%s', expected system '%s'",
                platform_name,
                system.slug,
            )
            return None

        signature_source = _field(response, "signature", "rom", "signatureSource")
        cleaned_game_name = _clean_name(game_name)

        # The matched ROM's filename carries its tags: "... (USA) (Rev 1).nes"
        rom_name = _field(response, "signature", "rom", "name")
        parsed = parse_rom_filename(rom_name) if rom_name else None

        logger.debug(
            "Hasheous match: '%s' -> name='%s', region='%s', source='%s'",
            game_name,
            cleaned_game_name,
            (parsed and parsed["region"]) or "(none)",
            signature_source or "unknown",
        )

        return LookupResult(
            name=cleaned_game_name,
            region=parsed["region"] if parsed else "",
            revision=parsed["revision"] if parsed else "",
            tags=parsed["tags"] if parsed else [],
            source=signature_source or "hasheous",
            confidence=0.9,  # Slightly less than DAT (external service)
            raw_name=game_name,
        )
