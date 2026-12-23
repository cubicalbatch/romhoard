"""ScreenScraper API client for game metadata fetching.

ScreenScraper API Authentication Requirements:
- User credentials: REQUIRED
  - Set via UI (stored in database) or environment variables (SCREENSCRAPER_USER, SCREENSCRAPER_PASSWORD)
  - These are your personal ScreenScraper.fr account credentials
  - Without these, metadata fetching is disabled

- App identifier: Built-in
  - Used by the application to identify itself to ScreenScraper
"""

import base64
import logging
import os
import re
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import requests
from django.db import transaction
from django.utils import timezone

from library.lookup.screenscraper import CONSOLE_TERMS, STOPWORDS, _clean_names
from library.lookup.session import http_session
from library.models import Setting
from library.parser import VERSION_AUTHOR_PATTERN

logger = logging.getLogger(__name__)

# ScreenScraper API base URL
SCREENSCRAPER_API_BASE = "https://api.screenscraper.fr/api2/"

# Rate limiting: Max requests per second (be conservative)
RATE_LIMIT_DELAY = 0.0  # Seconds between requests

# Media types to download, with the GameImage type each is stored as
MEDIA_IMAGE_TYPES = {
    "box-2D": "cover",
    "ss": "screenshot",
    "mixrbv1": "mix",
    "wheel": "wheel",
    "sstitle": "screenshot_title",
}
ALLOWED_MEDIA_TYPES = set(MEDIA_IMAGE_TYPES)

# Region priority for media selection (lower index = higher priority)
REGION_PRIORITY = ["wor", "us", "usa", "eu", "jp", "ss"]

# Region priority for release dates, and for names without a ScreenScraper
# title. Names prefer ScreenScraper's own title (region "ss"), which keeps
# them stable across rematches.
TEXT_REGION_PRIORITY = ["wor", "us", "usa", "eu", "uk", "ss", "jp"]
NAME_REGION = "ss"

# Throttling. ScreenScraper answers 429 when the per-minute/thread limit is
# hit, 430 when the daily request quota is used up, 431 when the daily quota
# of unmatched ("KO") lookups is used up, and 401/423 when the API is closed
# (overloaded or maintenance). Daily quotas reset at midnight server time.
PAUSE_SETTING_KEY = "screenscraper_pause"
QUOTA_SETTING_KEY = "screenscraper_quota"
QUOTA_RESET_TIMEZONE = ZoneInfo("Europe/Paris")
QUOTA_RESET_GRACE = timedelta(minutes=5)
THROTTLE_STATUS_REASONS = {
    429: "rate_limit",
    430: "daily_quota",
    431: "failed_quota",
    401: "unavailable",
    423: "unavailable",
}
PAUSE_DURATIONS = {
    "rate_limit": timedelta(minutes=1),
    "unavailable": timedelta(minutes=10),
}
QUOTA_WRITE_INTERVAL = 30.0  # seconds between quota usage snapshots

# Timeout configuration (connect_timeout, read_timeout)
# Popular games can take 60-90 seconds due to server-side processing
DEFAULT_TIMEOUT = (10, 180)  # 10s connect, 180s read
CREDENTIAL_PARAMS = ("devid", "devpassword", "ssid", "sspassword")
_CREDENTIAL_QUERY_PATTERN = re.compile(
    rf"([?&](?:{'|'.join(CREDENTIAL_PARAMS)})=)[^&\s]+", re.IGNORECASE
)

# Content types accepted as images, with the file extension each is saved as
IMAGE_CONTENT_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
}
MAX_IMAGE_BYTES = 25 * 1024 * 1024


def _redact_credentials(value: str) -> str:
    """Remove credential query values from URLs in errors and logs."""
    return _CREDENTIAL_QUERY_PATTERN.sub(r"\1[REDACTED]", value)


def _redact_log_record(record: logging.LogRecord) -> bool:
    """Logging filter: urllib3 logs full request URLs (all of them at DEBUG)."""
    record.msg = _redact_credentials(record.getMessage())
    record.args = ()
    return True


logging.getLogger("urllib3.connectionpool").addFilter(_redact_log_record)


def _with_credentials(url: str, credentials: dict[str, str]) -> str:
    """Return url with its credential query params replaced by `credentials`."""
    parts = urlsplit(url)
    params = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in CREDENTIAL_PARAMS
    ]
    params.extend(credentials.items())
    return urlunsplit(parts._replace(query=urlencode(params, safe="()")))


def strip_credentials(url: str) -> str:
    """Remove the credentials ScreenScraper echoes into its media URLs.

    Media URLs are stored without them (metadata.json); download_image adds
    the current credentials back when it fetches one.
    """
    return _with_credentials(url, {})


def _is_screenscraper_url(url: str) -> bool:
    """Whether url points at ScreenScraper (and may be sent credentials)."""
    host = urlsplit(url).hostname or ""
    return host == "screenscraper.fr" or host.endswith(".screenscraper.fr")


def _as_dicts(value: object) -> list[dict]:
    """Normalize an API list: null, one bare object, or a list of objects."""
    items = value if isinstance(value, list) else [value]
    return [item for item in items if isinstance(item, dict)]


def _field_text(record: dict, key: str) -> str:
    """Return the text of a {"text": ...} field that may be null or missing."""
    return str((record.get(key) or {}).get("text") or "")


def _normalize_search_name(name: str) -> str:
    """Normalize name for initial search query.

    - Remove leading "The " (ScreenScraper stores as "Name, The")
    - Normalize whitespace
    """
    # Remove leading "The " (case-insensitive)
    if name.lower().startswith("the "):
        name = name[4:]
    return name.strip()


def _roman_to_western(name: str) -> str | None:
    """Convert standalone uppercase Roman numerals to Western numbers.

    Only converts Roman numerals II-X when they appear as standalone words.
    Returns None if no conversion was made.

    Examples:
        "Final Fantasy V" -> "Final Fantasy 5"
        "Street Fighter II" -> "Street Fighter 2"
        "Vega" -> None (V is not standalone)
        "More x vision" -> None (x is lowercase)
    """
    roman_to_western = {
        "II": "2",
        "III": "3",
        "IV": "4",
        "V": "5",
        "VI": "6",
        "VII": "7",
        "VIII": "8",
        "IX": "9",
        "X": "10",
    }
    result = name
    for roman, western in roman_to_western.items():
        # Match standalone uppercase Roman numeral with word boundaries
        pattern = rf"\b{roman}\b"
        result = re.sub(pattern, western, result)

    return result if result != name else None


def _pokemon_accent(name: str) -> str | None:
    """Replace 'pokemon' with 'pokémon' (case-insensitive match).

    Returns None if no replacement was made.

    Examples:
        "Pokemon Red" -> "pokémon Red"
        "POKEMON Blue" -> "pokémon Blue"
        "Super Mario" -> None
    """
    result = re.sub(r"pokemon", "pokémon", name, flags=re.IGNORECASE)
    return result if result != name else None


def _get_app_identifier() -> tuple[str, str]:
    """Get the app identifier for API requests."""
    _OBF_DEVID = "=YTZ6FGbi1WR"
    _OBF_DEVPW = "=g3dDVVQBt0YzEHS"
    devid = base64.b64decode(_OBF_DEVID[::-1]).decode()
    devpw = base64.b64decode(_OBF_DEVPW[::-1]).decode()
    return devid, devpw


# Search variant regex patterns
DATE_PREFIX_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}\s+")
RANK_PREFIX_PATTERN = re.compile(
    r"^(?!007\s+(?:James|Bond)\b)(0\d{1,2})\s+(?=[A-Za-z])"
)
HARDWARE_PREFIX_PATTERN = re.compile(r"^2C0\d(-\d+)?\s+", re.IGNORECASE)
VS_PREFIX_PATTERN = re.compile(r"^VS\.\s+", re.IGNORECASE)
INVERTED_ARTICLE_PATTERN = re.compile(r"^(.*?),\s*(The|A|An)(\s+.*)?$", re.IGNORECASE)

PATCH_SUFFIX_PATTERN = re.compile(
    r"(?:\s*[-–—]\s*|\s+)(?:"
    r"PAL-to-NTSC\s*(?:\(?60Hz\)?)?(?:\s+Patched)?"
    r"|60Hz\s+Patched"
    r"|Save\s*Patched"
    r"|Savepatch"
    r"|Save\s*Patch"
    r"|EverDrive(?:-Patched)?"
    r"|\+Trainer"
    r"|Trainer"
    r"|Trained"
    r"|Bug-Fixed"
    r"|Bugfix"
    r"|Fixed"
    r"|Fix"
    r"|Improvement"
    r"|Speed-Up"
    r"|Enhanced"
    r"|Uncensored"
    r"|PTBR\+Save(?:\+Bugfixes)?"
    r"|MSX2SMS\s+Hack"
    r"|NES2PCE"
    r"|WIP"
    r"|DEMO"
    r")\s*$",
    re.IGNORECASE,
)

HACK_SUFFIX_PATTERN = re.compile(
    r"(?:\s*[-–—]\s*|\s+)Hacks?\s*$",
    re.IGNORECASE,
)

# Fan-translation markers are not part of the ScreenScraper title (P5).
TRANSLATION_MARKER_PATTERN = re.compile(
    r"(?:^|[\s\-–—(])(?:"
    r"T[+\-]Eng(?:lish)?\.?"
    r"|(?:English\s+)?(?:Fan\s+)?Translation"
    r"|Anime\s+Version"
    r"|English(?:\s+Version)?"
    r")(?=$|[\s\-–—)+])",
    re.IGNORECASE,
)


def _strip_translation_markers(text: str) -> str:
    """Remove fan-translation markers ("T+Eng", "English Translation", ...).

    Applied repeatedly so composite markers fully clear; separators left
    behind are trimmed.
    """
    prev = None
    while prev != text:
        prev = text
        text = TRANSLATION_MARKER_PATTERN.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip(" -–—")


# P2 search-variant gap patterns (each backed by an audit-measured case).

# P2 #9: possessive strip ("Popeye's" -> "Popeye"); SS noms carry the bare
# name, and plain apostrophe removal yields "Popeyes" which returns empty.
POSSESSIVE_PATTERN = re.compile(r"(\w)'s\b", re.IGNORECASE)

# P2 #8: digit-boundary split ("Phantom2040" -> "Phantom 2040").
DIGIT_BOUNDARY_PATTERN = re.compile(r"\b([A-Za-z]{2,})(\d+)\b")

# P2 #7: ASCII digraph drop ("Maerchen" -> "Marchen"); SS folds the digraph,
# its search does not answer the ASCII spelling.
DIGRAPH_DROP_PATTERN = re.compile(r"ae|oe|(?<!q)ue", re.IGNORECASE)

# P2 #4: lone letter immediately before a dash separator ("... B - X").
LONE_LETTER_DASH_PATTERN = re.compile(r"(?<=\s)([A-Za-z0-9])(?=\s+-\s+)")

# Edition token inside a retail title ("Micro Machines V3 Turbo", "Kingdom
# Hearts HD 1.5 ReMIX"); cutting the title right before it names another game.
EDITION_TOKEN_PATTERN = re.compile(r"(?:[vb]\d|\d+\.\d)", re.IGNORECASE)

# P2 #12: leading-acronym expansions.
ACRONYM_EXPANSIONS = {"SMB": "Super Mario Bros"}

# P2 #10: trailing "<word> Version" platform qualifier.
WORD_VERSION_SUFFIX_PATTERN = re.compile(r"\s+\S+\s+Version\s*$", re.IGNORECASE)


def _drop_digraph(match: re.Match) -> str:
    """Fold one ASCII digraph to its plain vowel, keeping case."""
    plain = {"ae": "a", "oe": "o", "ue": "u"}[match.group(0).lower()]
    return plain.capitalize() if match.group(0)[0].isupper() else plain


def _get_search_variants(name: str) -> list[str]:
    """Generate search query variants for retry logic.

    Returns list of names to try in order:
    1. Normalized name (leading "The" removed)
    2. Prefix-stripped variants (date, rank, hardware, VS)
    3. Inverted article variants ("Title, The" -> "The Title", "Title")
    4. Suffix-stripped variants (retail patch, version/author, hack)
    5. With & replaced by "and" (if applicable)
    6. With dashes removed (if applicable)
    7. With colons removed (if applicable)
    8. Main title only - text before first colon or dash (if applicable)
    9. Subtitle only - text after first colon or dash (if applicable)
    10. With apostrophes removed (if applicable)
    11. Leading 2-3 words for long titles (if applicable)
    12. Roman numerals converted to Western numbers (if applicable)
    13. Pokemon -> Pokémon (if applicable)
    14. Content before parentheses (if applicable)
    15. Content inside parentheses - for alt names/Japanese (if applicable)
    16. Slash-separated parts (if applicable)
    """
    variants = []

    def _add_variant(v: str) -> None:
        v = re.sub(r"\s+", " ", v).strip()
        # Short titles exist ("Ys", "D2", "N"); short fragments are noise.
        if not v or (len(v) < 3 and not v.isalnum()):
            return
        if v.lower() in CONSOLE_TERMS or (len(v) == 2 and v.lower() in STOPWORDS):
            return
        if v not in variants:
            variants.append(v)

    # Start with normalized name
    base = _normalize_search_name(name)
    _add_variant(base)

    # a) Date prefix removal: ISO dates (YYYY-MM-DD)
    # "1984-11-30 Excitebike" -> "Excitebike"
    # "1985-11-29 The Portopia Serial Murder Incident" -> "The Portopia Serial Murder Incident"
    date_stripped = DATE_PREFIX_PATTERN.sub("", base).strip()
    if date_stripped != base:
        _add_variant(date_stripped)
        _add_variant(_normalize_search_name(date_stripped))

    # b) Numbered rank prefix removal: 2- or 3-digit rank followed by letters
    # "089 Ice Climber" -> "Ice Climber"
    rank_stripped = RANK_PREFIX_PATTERN.sub("", base).strip()
    if rank_stripped != base:
        _add_variant(rank_stripped)
        _add_variant(_normalize_search_name(rank_stripped))

    # c) Hardware / revision prefixes: VS System PPU (2C03, 2C04-01, etc.)
    # "2C03 Pinball" -> "Pinball", "2C04-01 Gradius" -> "Gradius"
    hw_stripped = HARDWARE_PREFIX_PATTERN.sub("", base).strip()
    if hw_stripped != base:
        _add_variant(hw_stripped)
        _add_variant(_normalize_search_name(hw_stripped))

    # d) VS. arcade prefix:
    # "VS. Duck Hunt" -> "Duck Hunt", "VS. Goonies" -> "Goonies"
    vs_stripped = VS_PREFIX_PATTERN.sub("", base).strip()
    if vs_stripped != base:
        _add_variant(vs_stripped)
        _add_variant(_normalize_search_name(vs_stripped))

    # e) Inverted articles:
    # "Berenstain Bears' Camping Adventure, The" -> "The Berenstain Bears' Camping Adventure", "Berenstain Bears' Camping Adventure"
    for current in list(variants):
        inv_match = INVERTED_ARTICLE_PATTERN.match(current)
        if inv_match:
            core = inv_match.group(1).strip()
            article = inv_match.group(2).strip().capitalize()
            rest = inv_match.group(3) or ""
            _add_variant(f"{article} {core}{rest}")
            _add_variant(f"{core}{rest}")

    # Suffix removal variants:
    # f) Quality-of-Life Patch / Edition / Mod suffixes
    # g) Unbracketed Version and Author suffixes
    # h) Trailing "Hack" suffix
    suffix_patterns = [
        PATCH_SUFFIX_PATTERN,
        VERSION_AUTHOR_PATTERN,
        HACK_SUFFIX_PATTERN,
    ]
    for current in list(variants):
        for pat in suffix_patterns:
            stripped = pat.sub("", current).strip().rstrip("-").strip()
            if stripped != current and len(stripped) >= 2:
                _add_variant(stripped)
                _add_variant(_normalize_search_name(stripped))
                for pat2 in suffix_patterns:
                    stripped2 = pat2.sub("", stripped).strip().rstrip("-").strip()
                    if stripped2 != stripped and len(stripped2) >= 2:
                        _add_variant(stripped2)
                        _add_variant(_normalize_search_name(stripped2))

    # Variant: replace & with "and"
    if "&" in base:
        _add_variant(base.replace("&", "and"))

    # Variant: remove dashes (normalize spaces around them)
    if "-" in base:
        # "Metroid - Mission Zero" -> "Metroid Mission Zero"
        no_dash = re.sub(r"\s*-\s*", " ", base)
        no_dash = re.sub(r"\s+", " ", no_dash).strip()
        _add_variant(no_dash)

    # Variant: replace colons with " - " (e.g., "Game: Subtitle" -> "Game - Subtitle")
    if ":" in base:
        colon_to_dash = base.replace(":", " -")
        colon_to_dash = re.sub(r"\s+", " ", colon_to_dash).strip()
        _add_variant(colon_to_dash)

    # Variant: remove colons (normalize spaces around them)
    if ":" in base:
        # "Castlevania: Symphony of the Night" -> "Castlevania Symphony of the Night"
        no_colon = re.sub(r"\s*:\s*", " ", base)
        no_colon = re.sub(r"\s+", " ", no_colon).strip()
        _add_variant(no_colon)

    # Variant: main title only - search for text before first colon or dash
    # "Castlevania: Symphony of the Night" -> "Castlevania"
    # "SNK vs. Capcom: Card Fighters' Clash" -> "SNK vs. Capcom"
    separator_match = re.search(r"[:\-]", base)
    if separator_match:
        main_title = base[: separator_match.start()].strip()
        _add_variant(main_title)

    # Variant: subtitle only - search for text after first colon or dash
    # "Castlevania: Symphony of the Night" -> "Symphony of the Night"
    # "Metroid - Mission Zero" -> "Mission Zero"
    if separator_match:
        subtitle = base[separator_match.end() :].strip()
        _add_variant(subtitle)

    # Variant: remove apostrophes (possessives cause matching issues)
    # "SNK Gals' Fighters" -> "SNK Gals Fighters"
    if "'" in base:
        no_apostrophe = base.replace("'", "")
        no_apostrophe = re.sub(r"\s+", " ", no_apostrophe).strip()
        _add_variant(no_apostrophe)

    # Variant: leading 2-3 words for long titles (4+ words)
    # "Sonic the Hedgehog Pocket Adventure" -> "Sonic the Hedgehog"
    # P2 #2/#3 relax the "never extract a single word" rule: a significant
    # leading token (>= 5 chars) is a valid SS AND-free probe.
    skip_words = STOPWORDS | {"vs."}
    words = base.split()
    significant = [
        w
        for w in words
        if w.lower() not in skip_words and w.lower() not in CONSOLE_TERMS
    ]

    def _cuts_edition(leading: list[str]) -> bool:
        """Whether leading words stop right before the title's edition token."""
        rest = words[len(leading) :]
        return words[: len(leading)] == leading and bool(
            rest and EDITION_TOKEN_PATTERN.match(rest[0])
        )

    if len(words) >= 4:
        # Take first 3 words
        f3 = list(words[:3])
        while len(f3) > 2 and f3[-1].lower() in skip_words:
            f3.pop()
        if not _cuts_edition(f3):
            _add_variant(" ".join(f3))

        # Take first 2 words (if 2nd word is not a stopword)
        if words[1].lower() not in skip_words and not _cuts_edition(words[:2]):
            _add_variant(" ".join(words[:2]))

    # P2 #3: single leading significant token ("Ristar the Shooting Star"
    # -> "Ristar"; "Jeopardy! Sports Edition" -> "Jeopardy!").
    if (
        len(words) >= 3
        and significant
        and len(significant[0]) >= 5
        and not _cuts_edition(significant[:1])
    ):
        _add_variant(significant[0])

    # P2 #2: leading 1-2 significant tokens for dash-heavy 4+ word titles
    # ("Doraemon Nora No Suke No Yabou" -> "Doraemon Nora", "Doraemon");
    # SS AND-search breaks on dash-separated multi-token titles.
    if len(words) >= 4 and "-" in base and significant:
        _add_variant(" ".join(significant[:2]))
        if len(significant[0]) >= 5:
            _add_variant(significant[0])

    # Variant: first word from subtitles containing stopwords (3+ words)
    # "Rondo of Blood" -> "Rondo" (helps find "Akumajou Dracula X - Chi No Rondo")
    # Only if subtitle has 3+ words and contains stopwords
    if separator_match:
        subtitle = base[separator_match.end() :].strip()
        subtitle_words = subtitle.split()
        if len(subtitle_words) >= 3:
            has_stopword = any(w.lower() in skip_words for w in subtitle_words)
            if has_stopword:
                first_word = None
                for word in subtitle_words:
                    if word.lower() not in skip_words and len(word) >= 3:
                        first_word = word
                        break
                if first_word:
                    _add_variant(first_word)

    # Variant: Roman numerals converted to Western numbers
    # "Final Fantasy V" -> "Final Fantasy 5"
    western_variant = _roman_to_western(base)
    if western_variant:
        _add_variant(western_variant)

    # Variant: Pokemon -> Pokémon
    # "Pokemon Red" -> "Pokémon Red"
    pokemon_variant = _pokemon_accent(base)
    if pokemon_variant:
        _add_variant(pokemon_variant)

    # Variant: content before parentheses
    # "Donkey Kong (Donkey Kong '94)" -> "Donkey Kong"
    # "Kid Icarus (Hikari Shinwa: Palutena no Kagami)" -> "Kid Icarus"
    paren_match = re.search(r"\s*\([^)]+\)", base)
    if paren_match:
        before_paren = base[: paren_match.start()].strip()
        _add_variant(before_paren)

    # Variant: content inside parentheses (for alt names, Japanese titles)
    # "Kid Icarus (Hikari Shinwa: Palutena no Kagami)" -> "Hikari Shinwa"
    # Also handles nested colons by taking first part
    paren_content_match = re.search(r"\(([^)]+)\)", base)
    if paren_content_match:
        paren_content = paren_content_match.group(1).strip()
        # Remove year patterns like "94" or "'94" that might be in parens
        if not re.match(r"^'?\d{2,4}$", paren_content):
            # If content has separator, try the first part
            inner_sep = re.search(r"[:\-]", paren_content)
            if inner_sep:
                first_part = paren_content[: inner_sep.start()].strip()
                _add_variant(first_part)
            # Also try the full parenthetical content
            _add_variant(paren_content)
    # P2 #4: SS keeps mid-query lone-letter tokens ("SD Gundam Generation
    # B - Gryps Senki" finds nothing) and drops trailing lone letters;
    # emit the lone-letter-dropped form, and let lone alnum segments pass
    # the length guard.
    lone_dropped = LONE_LETTER_DASH_PATTERN.sub("", base)
    if lone_dropped != base:
        _add_variant(lone_dropped)

    # P2 #1: hyphen-kept variant — SS tokenizes hyphenated names as one
    # token ("Coca-Cola Kid", "Kuni-chan"); space forms return empty.
    if len(words) >= 2:
        rest = " ".join(words[2:])
        _add_variant(f"{words[0]}-{words[1]}{(' ' + rest) if rest else ''}")

    # P2 #5/#6: joined-token variant for 2-word names ("Black Jack" ->
    # "BlackJack", "Castle Boy" -> "CastleBoy").
    if len(words) == 2:
        _add_variant(words[0] + words[1])

    # P2 #7: ASCII digraph folds, both directions.
    if re.search(r"ä|ö|ü|æ", base, re.IGNORECASE):
        _add_variant(
            base.replace("ä", "ae")
            .replace("ö", "oe")
            .replace("ü", "ue")
            .replace("æ", "ae")
            .replace("Ä", "Ae")
            .replace("Ö", "Oe")
            .replace("Ü", "Ue")
            .replace("Æ", "Ae")
        )
    if DIGRAPH_DROP_PATTERN.search(base):
        _add_variant(DIGRAPH_DROP_PATTERN.sub(_drop_digraph, base))

    # P2 #8: digit-boundary split ("Phantom2040" -> "Phantom 2040").
    if DIGIT_BOUNDARY_PATTERN.search(base):
        _add_variant(DIGIT_BOUNDARY_PATTERN.sub(r"\1 \2", base))

    # P2 #9: possessive strip ("Popeye's" -> "Popeye").
    if POSSESSIVE_PATTERN.search(base):
        _add_variant(POSSESSIVE_PATTERN.sub(r"\1", base))

    # P2 #10: trailing "<word> Version" platform qualifier
    # ("Puzzle Land Vircon32 Version" -> "Puzzle Land").
    if WORD_VERSION_SUFFIX_PATTERN.search(base):
        _add_variant(WORD_VERSION_SUFFIX_PATTERN.sub("", base))

    # P2 #12: leading-acronym expansion ("SMB Special" -> "Super Mario
    # Bros Special").
    for acronym, expansion in ACRONYM_EXPANSIONS.items():
        if re.match(rf"{acronym}\b", base, re.IGNORECASE):
            _add_variant(
                re.sub(rf"{acronym}\b", expansion, base, count=1, flags=re.IGNORECASE)
            )

    # P2 #13: leave-one-word-out for exactly-3-word titles (<= 3 outputs);
    # SS strict-AND fails when one token is not in the index.
    if len(words) == 3:
        for i in range(3):
            _add_variant(" ".join(w for j, w in enumerate(words) if j != i))

    # Variant: split on slash for multi-version titles
    # "Pokemon Red/Blue" -> "Pokemon Red", "Pokemon Blue"
    if "/" in base:
        slash_parts = base.split("/")
        if len(slash_parts) == 2:
            left, right = slash_parts[0].strip(), slash_parts[1].strip()
            # Find the common prefix (words before the slash)
            # "Pokemon Red/Blue" -> prefix="Pokemon ", left_part="Red", right_part="Blue"
            left_words = left.rsplit(" ", 1)
            if len(left_words) == 2:
                prefix, left_part = left_words
                # Try "prefix left_part" (usually already in variants as base)
                full_left = f"{prefix} {left_part}"
                _add_variant(full_left)
                # Try "prefix right_part"
                full_right = f"{prefix} {right}"
                _add_variant(full_right)

    # P5 #2: fan-translation markers are not part of the SS title.
    marker_stripped = _strip_translation_markers(base)
    if marker_stripped != base:
        _add_variant(marker_stripped)

    # P2: keep the per-game variant count bounded.
    return variants[:40]


class ScreenScraperRateLimited(Exception):
    """Raised while ScreenScraper calls are paused (throttling, quota, closure)."""

    def __init__(self, retry_after: datetime):
        self.retry_after = retry_after
        super().__init__(f"ScreenScraper rate limited until {retry_after}")


@dataclass(frozen=True)
class ScreenScraperPause:
    """An active pause on ScreenScraper calls and why it happened."""

    until: datetime
    reason: str

    @property
    def resumes_at_reset(self) -> bool:
        """Whether the pause waits for the daily quota reset."""
        return self.reason in ("daily_quota", "failed_quota")


def next_quota_reset(now: datetime | None = None) -> datetime:
    """Return when ScreenScraper's daily quotas next reset (plus a grace period).

    Args:
        now: Reference time (defaults to the current time)

    Returns:
        Timezone-aware datetime of the next Paris midnight plus grace.
    """
    local_now = (now or timezone.now()).astimezone(QUOTA_RESET_TIMEZONE)
    next_day = local_now.date() + timedelta(days=1)
    midnight = datetime.combine(next_day, datetime.min.time(), QUOTA_RESET_TIMEZONE)
    return midnight + QUOTA_RESET_GRACE


def _active_pause(value: object) -> ScreenScraperPause | None:
    """Parse a stored pause, or return None if it is malformed or over."""
    if not isinstance(value, dict):
        return None
    try:
        until = datetime.fromisoformat(value["until"])
    except (KeyError, TypeError, ValueError):
        return None
    if until <= timezone.now():
        return None
    return ScreenScraperPause(until=until, reason=value.get("reason", "rate_limit"))


def get_pause() -> ScreenScraperPause | None:
    """Return the active pause, or None when ScreenScraper calls may proceed."""
    return _active_pause(Setting.get(PAUSE_SETTING_KEY))


def get_pause_until() -> datetime | None:
    """Return when the active pause ends, or None if not paused."""
    pause = get_pause()
    return pause.until if pause else None


def set_pause(reason: str) -> datetime:
    """Pause ScreenScraper calls for a throttling reason.

    Quota pauses last until the daily reset; other reasons use a fixed delay.
    An active pause that ends later is kept: a request still in flight when the
    quota ran out must not shorten the quota pause with its own 429.

    Args:
        reason: One of "rate_limit", "daily_quota", "failed_quota", "unavailable"

    Returns:
        When calls resume.
    """
    if reason in PAUSE_DURATIONS:
        until = timezone.now() + PAUSE_DURATIONS[reason]
    else:
        until = next_quota_reset()
    value = {"until": until.isoformat(), "reason": reason}
    with transaction.atomic():
        setting, created = Setting.objects.select_for_update().get_or_create(
            key=PAUSE_SETTING_KEY, defaults={"value": value}
        )
        if not created:
            active = _active_pause(setting.value)
            if active and active.until >= until:
                return active.until
            setting.value = value
            setting.save(update_fields=["value"])
    logger.warning("ScreenScraper paused until %s (%s)", until, reason)
    return until


def clear_pause():
    """Clear the pause setting to resume API calls."""
    deleted, _ = Setting.objects.filter(key=PAUSE_SETTING_KEY).delete()
    if deleted:
        logger.info("ScreenScraper pause cleared, API calls resumed")


_quota_written_at = 0.0


def record_quota_usage(ssuser: dict) -> None:
    """Store the quota counters ScreenScraper sends with each response.

    Writes are throttled per process; an exhausted quota is stored and paused
    immediately so no request is wasted on a guaranteed refusal.

    Args:
        ssuser: The response's `ssuser` block
    """
    global _quota_written_at
    try:
        used, limit = int(ssuser["requeststoday"]), int(ssuser["maxrequestsperday"])
        failed, failed_limit = (
            int(ssuser["requestskotoday"]),
            int(ssuser["maxrequestskoperday"]),
        )
    except (KeyError, TypeError, ValueError):
        return

    exhausted = None
    if limit and used >= limit:
        exhausted = "daily_quota"
    elif failed_limit and failed >= failed_limit:
        exhausted = "failed_quota"

    now = time.monotonic()
    if not exhausted and now - _quota_written_at < QUOTA_WRITE_INTERVAL:
        return
    _quota_written_at = now
    usage = {
        "requests_today": used,
        "max_requests_per_day": limit,
        "failed_today": failed,
        "max_failed_per_day": failed_limit,
        "updated_at": timezone.now().isoformat(),
    }
    Setting.objects.update_or_create(key=QUOTA_SETTING_KEY, defaults={"value": usage})
    if exhausted:
        set_pause(exhausted)


def get_quota_usage() -> dict | None:
    """Return today's quota counters, or None if none were seen since the reset."""
    usage = Setting.get(QUOTA_SETTING_KEY)
    if not isinstance(usage, dict):
        return None
    try:
        updated_at = datetime.fromisoformat(usage["updated_at"])
    except (KeyError, TypeError, ValueError):
        return None
    if next_quota_reset(updated_at) <= timezone.now():
        return None
    return usage


def screenscraper_available() -> bool:
    """Check if ScreenScraper user credentials are configured (DB or env).

    This is a lightweight check that doesn't require instantiating the client.
    Use this to conditionally show/hide UI elements that require ScreenScraper.

    Returns:
        True if username and password are configured, False otherwise
    """
    username = Setting.get("screenscraper_username") or os.environ.get(
        "SCREENSCRAPER_USER"
    )
    password = Setting.get("screenscraper_password") or os.environ.get(
        "SCREENSCRAPER_PASSWORD"
    )
    return bool(username and password)


CREDENTIALS_VALID_KEY = "screenscraper_credentials_valid"


def validate_credentials() -> tuple[bool | None, str | None]:
    """Validate ScreenScraper credentials by making a test API call.

    Uses the ssuserInfos endpoint to verify credentials work.

    Returns:
        Tuple of (is_valid, message): (True, None) when accepted, (False,
        message) when missing or rejected, and (None, message) when
        ScreenScraper is paused or did not answer, so nothing was learned.
        Messages are short and never quote the request (it carries the
        credentials).
    """
    if not screenscraper_available():
        return False, "No credentials configured"

    try:
        data = ScreenScraperClient()._make_request("ssuserInfos", {})
    except ScreenScraperRateLimited as e:
        resumes = timezone.localtime(e.retry_after)
        return None, f"ScreenScraper is paused until {resumes:%Y-%m-%d %H:%M}"
    except (requests.ConnectionError, requests.Timeout):
        return None, "ScreenScraper could not be reached"
    except requests.RequestException as e:
        error = str(e).lower()
        # Wrong logins are answered with HTTP 403 or an "Erreur de login" body
        if error.startswith("403") or "login" in error or "identifiant" in error:
            return False, "Invalid credentials"
        status = re.match(r"\d{3}\b", error)
        return None, "ScreenScraper could not check the credentials" + (
            f" (HTTP {status.group()})" if status else ""
        )

    if isinstance(data["response"].get("ssuser"), dict):
        return True, None
    return None, "ScreenScraper sent an unexpected answer"


def get_credentials_valid() -> bool | None:
    """Get cached credential validation status.

    Returns:
        True if validated successfully, False if validation failed, None if never validated
    """
    value = Setting.get(CREDENTIALS_VALID_KEY)
    if value is None:
        return None
    return value is True or value == "true"


def set_credentials_valid(is_valid: bool):
    """Cache the credential validation status."""
    Setting.set(CREDENTIALS_VALID_KEY, is_valid)


def clear_credentials_valid():
    """Clear cached validation status (when credentials change)."""
    Setting.objects.filter(key=CREDENTIALS_VALID_KEY).delete()


def screenscraper_usable() -> bool:
    """Check if ScreenScraper can be used (credentials exist AND are valid).

    Use this to gate metadata functionality instead of screenscraper_available().
    """
    if not screenscraper_available():
        return False
    valid = get_credentials_valid()
    # If never validated, assume usable. If explicitly invalid, not usable.
    return valid is not False


class ScreenScraperClient:
    """Client for ScreenScraper API."""

    def __init__(self):
        """Initialize client with credentials from settings."""
        self.last_request_time = 0
        self._load_credentials()

    def _load_credentials(self):
        """Load credentials from database, falling back to environment variables."""
        # User credentials: DB first, then env fallback
        self.username = Setting.get("screenscraper_username") or os.environ.get(
            "SCREENSCRAPER_USER"
        )
        self.password = Setting.get("screenscraper_password") or os.environ.get(
            "SCREENSCRAPER_PASSWORD"
        )

        # App identifier (devid, devpassword) from obfuscated constants
        self.devid, self.devpassword = _get_app_identifier()

        if not self.username or not self.password:
            logger.debug("ScreenScraper user credentials not configured.")

    def _check_credentials(self):
        """Check if credentials are configured."""
        if not self.username or not self.password:
            raise ValueError(
                "ScreenScraper credentials not configured. "
                "Set credentials in Settings > Metadata or via environment variables."
            )
        if not self.devid or not self.devpassword:
            raise ValueError("ScreenScraper app identifier not available.")

    def _rate_limit(self):
        """Enforce rate limiting between requests."""
        elapsed = time.time() - self.last_request_time
        if elapsed < RATE_LIMIT_DELAY:
            time.sleep(RATE_LIMIT_DELAY - elapsed)
        self.last_request_time = time.time()

    def _build_url(self, endpoint: str, params: dict[str, Any]) -> str:
        """Build full API URL with authentication params."""
        self._check_credentials()

        # Add authentication params
        auth_params = {
            "devid": self.devid,
            "devpassword": self.devpassword,
            "softname": "romhoard",
            "ssid": self.username,
            "sspassword": self.password,
            "output": "json",  # Request JSON format instead of XML
        }

        # Merge with request params
        all_params = {**auth_params, **params}

        # Dev proxy support: SCREENSCRAPER_API_BASE routes requests to a local
        # caching proxy (default stays the official API).
        base = (
            os.environ.get("SCREENSCRAPER_API_BASE") or SCREENSCRAPER_API_BASE
        ).rstrip("/") + "/"
        return f"{base}{endpoint}.php?{urlencode(all_params)}"

    def _authorize(self, url: str) -> str:
        """Put the current credentials on a ScreenScraper media URL.

        Stored media URLs carry no credentials, and URLs that still carry old
        ones get the current values. Other hosts never receive credentials.
        """
        if not _is_screenscraper_url(url):
            return url
        self._check_credentials()  # raises unless all four are set
        return _with_credentials(
            url,
            {
                "devid": self.devid or "",
                "devpassword": self.devpassword or "",
                "ssid": self.username or "",
                "sspassword": self.password or "",
            },
        )

    def _get(self, url: str, **kwargs: Any) -> requests.Response:
        """GET a ScreenScraper URL (API or media), honoring throttling pauses.

        Args:
            url: Full URL, including credentials
            **kwargs: Extra arguments for Session.get (e.g. stream=True)

        Returns:
            The response for any non-throttling status.

        Raises:
            ScreenScraperRateLimited: While paused, or when ScreenScraper answers
                with a throttling or closure status (which starts the pause).
        """
        pause_until = get_pause_until()
        if pause_until:
            raise ScreenScraperRateLimited(pause_until)

        self._rate_limit()
        response = http_session().get(url, timeout=DEFAULT_TIMEOUT, **kwargs)

        reason = THROTTLE_STATUS_REASONS.get(response.status_code)
        if reason:
            response.close()
            raise ScreenScraperRateLimited(set_pause(reason))
        return response

    def _make_request(self, endpoint: str, params: dict[str, Any]) -> dict:
        """Make an API request, keeping the credentials out of any error.

        Returns:
            The decoded answer with a `response` dict, or {} for a documented
            no-match answer.

        Raises:
            ScreenScraperRateLimited: While paused or throttled.
            requests.RequestException: On any other failure.
        """
        try:
            return self._request_json(endpoint, params)
        except requests.exceptions.RequestException as e:
            # The original error holds the credentials in its message, request
            # and chained causes. Raise a clean copy outside this block, where
            # it gets no __context__ pointing back to the original.
            error = type(e)(_redact_credentials(str(e)))
        logger.error("ScreenScraper %s request failed: %s", endpoint, error)
        raise error

    def _request_json(self, endpoint: str, params: dict[str, Any]) -> dict:
        """Request an endpoint and return its checked JSON answer.

        Errors may contain the credentials; only _make_request may call this.
        """
        url = self._build_url(endpoint, params)
        logger.debug("ScreenScraper request: %s with params %s", endpoint, params)
        response = self._get(url)

        # A missing game is a documented no-match response. ScreenScraper
        # also answers 400 for values it has no entry for (e.g. unknown
        # CRC); treat those as no-match so the lookup chain can fall
        # through to romnom/name search instead of aborting.
        if response.status_code in (400, 404) and endpoint in {
            "jeuInfos",
            "jeuRecherche",
        }:
            return {}

        response.raise_for_status()

        try:
            data = response.json()
        except ValueError as e:
            raise requests.RequestException(
                "ScreenScraper returned invalid JSON"
            ) from e

        if not isinstance(data, dict) or not isinstance(data.get("response"), dict):
            raise requests.RequestException("ScreenScraper returned an invalid response")

        if isinstance(data["response"].get("ssuser"), dict):
            record_quota_usage(data["response"]["ssuser"])

        if "erreur" in data["response"]:
            raise requests.exceptions.HTTPError(
                f"ScreenScraper API error: {data['response']['erreur']}"
            )

        return data

    def _extract_text(
        self, items: list[dict] | None, language: str = "en", fallback: bool = True
    ) -> str:
        """Extract text from a multilingual or multi-region API list.

        Args:
            items: List of {langue/region: X, text: Y} dicts
            language: Preferred language or region code (e.g. 'en', 'fr', or
                NAME_REGION for names)
            fallback: If True, fall back to the best region, then the first entry

        Returns:
            Extracted text or empty string. Placeholder names ("ZZZ(notgame)")
            are used only when there is no other.
        """
        texts = [
            (item.get("langue") or item.get("region") or "", item["text"])
            for item in _as_dicts(items)
            if item.get("text")
        ]
        clean = set(_clean_names([text for _, text in texts]))
        texts = [entry for entry in texts if entry[1] in clean] or texts
        if not fallback:
            texts = [entry for entry in texts if entry[0] == language]
        if not texts:
            return ""

        priority = [language, *TEXT_REGION_PRIORITY]
        return min(
            texts,
            key=lambda entry: (
                priority.index(entry[0]) if entry[0] in priority else len(priority)
            ),
        )[1]

    def _select_best_media(
        self,
        medias: list[dict],
        media_type: str,
        region_priority: list[str] | None = None,
    ) -> dict | None:
        """Select the best media of a given type by region priority.

        Args:
            medias: List of media dicts from API response
            media_type: The type of media to select (e.g., "wheel", "box-2D")
            region_priority: Optional custom region priority list. If None, uses default.

        Returns:
            The best matching media dict, or None if not found
        """
        candidates = [m for m in medias if m.get("type") == media_type and m.get("url")]
        if not candidates:
            return None

        # Use custom region priority if provided, otherwise default
        priority = region_priority if region_priority is not None else REGION_PRIORITY

        def region_score(m: dict) -> int:
            region = (m.get("region") or "").lower()
            try:
                return priority.index(region)
            except ValueError:
                return len(priority)  # Unknown regions last

        candidates.sort(key=region_score)
        return candidates[0]

    def search_by_crc(self, crc32: str, system_id: int) -> dict | None:
        """Search for a game by CRC32 hash.

        This is more accurate than name-based matching as it identifies
        the exact ROM dump.

        Args:
            crc32: CRC32 hash as 8-character hex string
            system_id: ScreenScraper system ID

        Returns:
            Game dict if found, None otherwise
        """
        if not crc32:
            return None

        params = {
            "crc": crc32.upper(),  # ScreenScraper expects uppercase
            "systemeid": system_id,
        }

        games = self._request_games("jeuInfos", "jeu", params)
        if not games:
            logger.debug("No CRC32 match for %s on system %s", crc32, system_id)
            return None

        logger.info("Found game by CRC32 %s: %s", crc32, games[0]["id"])
        return self._summarize(games[0], system_id)

    def _request_games(
        self, endpoint: str, key: str, params: dict[str, Any]
    ) -> list[dict]:
        """Return the games listed under response[key] that have an ID."""
        response = self._make_request(endpoint, params).get("response") or {}
        return [game for game in _as_dicts(response.get(key)) if game.get("id")]

    def _summarize(self, game: dict, requested_system_id: int | None) -> dict:
        """Reduce an API game to the fields the matching code compares."""
        return {
            "id": game["id"],
            "name": self._extract_text(game.get("noms"), language=NAME_REGION),
            "all_names": [
                name["text"] for name in _as_dicts(game.get("noms")) if name.get("text")
            ],
            "system_id": self._game_system_id(game, requested_system_id),
        }

    def has_credentials(self) -> bool:
        """Check if ScreenScraper credentials are configured.

        Returns:
            True if both username and password are set, False otherwise
        """
        return bool(self.username and self.password)

    def search_by_romnom(self, romnom: str, system_id: int) -> dict | None:
        """Search for an arcade game by ROM name (MAME short name).

        This is the most accurate method for arcade ROMs where the ZIP filename
        (e.g., 'pacman', 'galaga') directly identifies the game. Uses the
        jeuInfos endpoint with the romnom parameter.

        Args:
            romnom: ROM name (filename without extension, e.g., 'pacman')
            system_id: ScreenScraper system ID (75 for MAME/Arcade)

        Returns:
            Dict with 'id', 'name', 'all_names', 'system_id' if found, None
            otherwise
        """
        if not romnom:
            return None

        params = {
            "romnom": romnom,
            "systemeid": system_id,
        }

        games = self._request_games("jeuInfos", "jeu", params)
        if not games:
            logger.debug("No romnom match for %r on system %s", romnom, system_id)
            return None

        result = self._summarize(games[0], system_id)
        logger.info(
            "Found game by romnom %r: ID=%s, Name=%r",
            romnom,
            result["id"],
            result["name"],
        )
        return result

    def search_game(self, name: str, system_id: int | None = None) -> list[dict]:
        """Search for games by name and, optionally, system.

        Args:
            name: Game name to search
            system_id: Optional ScreenScraper system ID constraint; omit for
                an unconstrained search (romless exact-title pass)

        Returns:
            List of matching game dicts with basic info
        """
        params: dict[str, Any] = {"recherche": name}
        if system_id is not None:
            params["systemeid"] = system_id

        return [
            self._summarize(game, system_id)
            for game in self._request_games("jeuRecherche", "jeux", params)
        ]

    @staticmethod
    def _game_system_id(game: dict, requested_system_id: int | None) -> int | None:
        """Return the system the game belongs to, not the system we queried."""
        system = game.get("systeme") or {}
        try:
            return int(system.get("id", requested_system_id))
        except (TypeError, ValueError):
            return requested_system_id

    def get_game_info(
        self,
        game_id: int | str,
        media_types: set[str] | None = None,
        game_name: str | None = None,
        system_id: int | None = None,
    ) -> dict:
        """Get full game details by ScreenScraper game ID.

        Falls back to 'jeuRecherche' if 'jeuInfos' times out or fails,
        provided game_name and system_id are supplied.

        Args:
            game_id: ScreenScraper game ID
            media_types: Optional set of media types to include.
            game_name: Optional game name for fallback search
            system_id: Optional system ID for fallback search

        Returns:
            Dict with game details
        """
        # Use default allowed media types if none specified
        if media_types is None:
            media_types = ALLOWED_MEDIA_TYPES

        game = None

        try:
            games = self._request_games("jeuInfos", "jeu", {"gameid": game_id})
            game = games[0] if games else None

        except requests.exceptions.RequestException as e:
            # If no fallback info, re-raise
            if not game_name or not system_id:
                logger.warning(f"ScreenScraper jeuInfos failed for ID {game_id}: {e}")
                raise

            logger.warning(
                f"ScreenScraper jeuInfos timed out/failed for ID {game_id}, "
                f"attempting fallback search for '{game_name}'"
            )

            # Fallback: Try searching for the game to get details
            # jeuRecherche usually returns a list, we need to find our ID
            search_params = {
                "recherche": game_name,
                "systemeid": system_id,
            }

            try:
                for g in self._request_games("jeuRecherche", "jeux", search_params):
                    # IDs are strings in JSON, but ensure comparison works
                    if str(g["id"]) == str(game_id):
                        game = g
                        logger.info(
                            f"Successfully retrieved metadata via fallback search for ID {game_id}"
                        )
                        break
            except ScreenScraperRateLimited:
                raise
            except Exception as search_e:
                logger.error(f"Fallback search also failed: {search_e}")
                # Raise the original exception if fallback fails
                raise e

            # If still no game found after fallback
            if not game:
                logger.warning(f"Fallback search found results but not ID {game_id}")
                raise e

        if not game:
            return {}

        # Extract metadata (common logic for both endpoints)
        info = {
            "id": game["id"],
            "name": self._extract_text(game.get("noms"), language=NAME_REGION),
            "description": self._extract_text(game.get("synopsis")),
            "release_date": self._extract_text(game.get("dates")),
            "developer": _field_text(game, "developpeur"),
            "publisher": _field_text(game, "editeur"),
            "players": _field_text(game, "joueurs"),
            "genres": [],
            "media": [],
            "rating": None,
            "rating_source": None,
        }

        for genre in _as_dicts(game.get("genres")):
            genre_text = self._extract_text(genre.get("noms"))
            if genre_text:
                info["genres"].append(genre_text)

        # The note field is a 0-20 scale; ratings are stored as 0-100
        note = _field_text(game, "note")
        if note.isdigit():
            info["rating"] = int(int(note) / 20 * 100)
            info["rating_source"] = "screenscraper"

        medias = _as_dicts(game.get("medias"))

        # Select best media for each allowed type by region priority
        for media_type in media_types:
            best = self._select_best_media(medias, media_type)
            if best:
                info["media"].append(
                    {"type": media_type, "url": strip_credentials(best["url"])}
                )

        return info

    def download_image(self, url: str, save_path: str) -> str | None:
        """Download a ScreenScraper media URL to a local path.

        Media URLs are API calls: the current credentials are added at request
        time (and redacted from logs), and they are throttled like any other
        request. A failed download, including an empty or oversized body or a
        non-image one such as ScreenScraper's "NOMEDIA" text, leaves nothing at
        save_path.

        Args:
            url: Media URL from a ScreenScraper response
            save_path: Local path to save image

        Returns:
            The file extension (e.g., '.jpg') if successful, None if this image
            could not be downloaded.

        Raises:
            ScreenScraperRateLimited: While paused or when the download was
                throttled, so the caller can retry once the pause ends.
        """
        try:
            with closing(self._get(self._authorize(url), stream=True)) as response:
                response.raise_for_status()

                # Strip parameters (e.g., "image/jpeg; charset=utf-8")
                content_type = response.headers.get("Content-Type", "")
                media_type = content_type.split(";")[0].strip().lower()
                ext = IMAGE_CONTENT_TYPES.get(media_type)
                if not ext:
                    raise ValueError(f"not an image (Content-Type {content_type!r})")

                length = str(response.headers.get("Content-Length") or "")
                if length.isdigit() and int(length) > MAX_IMAGE_BYTES:
                    raise ValueError(f"image too large ({length} bytes)")

                written = 0
                with open(save_path, "wb") as f:
                    for chunk in response.iter_content(chunk_size=8192):
                        written += len(chunk)
                        if written > MAX_IMAGE_BYTES:
                            raise ValueError("image too large")
                        f.write(chunk)
                if not written:
                    raise ValueError("empty response body")
        except ScreenScraperRateLimited:
            raise
        except Exception as e:
            Path(save_path).unlink(missing_ok=True)
            logger.error(
                "Failed to download image from %s: %s",
                _redact_credentials(url),
                _redact_credentials(str(e)),
            )
            return None

        logger.info("Downloaded image to %s", save_path)
        return ext

    def get_systems_list(self) -> list[dict]:
        """Fetch all systems from ScreenScraper.

        Returns:
            List of system dicts with id, name, release_year, icon_url
        """
        data = self._make_request("systemesListe", {})
        results = []
        for system in _as_dicts((data.get("response") or {}).get("systemes")):
            icon_url = next(
                (
                    strip_credentials(media["url"])
                    for media in _as_dicts(system.get("medias"))
                    if media.get("type") == "icon" and media.get("url")
                ),
                None,
            )
            results.append(
                {
                    "id": system.get("id"),
                    "name": (system.get("noms") or {}).get("nom_eu") or "",
                    "release_year": system.get("datedebut") or "",
                    "icon_url": icon_url,
                }
            )

        return results
