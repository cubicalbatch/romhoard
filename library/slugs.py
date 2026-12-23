"""URL slugs and filename sanitization helpers."""

import re
from collections.abc import Collection
from functools import cache
from importlib import import_module

from django.db import models
from django.utils.text import slugify

_UNSAFE_FILENAME_CHARS = frozenset('<>:"/\\|?*')
_EDGE_DOTS_AND_SPACE = re.compile(r"^[\s.]+|[\s.]+$")


def sanitize_filename(name: str, fallback: str = "_") -> str:
    """Sanitize ``name`` for safe use as a single filename or folder name.

    Replaces filesystem-unsafe characters (``<>:"/\\|?*``) and ASCII control
    characters (``< 0x20`` and ``0x7f``) with ``_``, strips leading and
    trailing dots and whitespace, and returns ``fallback`` if nothing safe
    remains (including empty strings, ``.``, or ``..``).

    Args:
        name: Unsanitized filename or folder name.
        fallback: Replacement returned when sanitization yields an empty or
            dot-only name.

    Returns:
        A single safe path component.
    """
    cleaned = "".join(
        "_"
        if char in _UNSAFE_FILENAME_CHARS or ord(char) < 0x20 or ord(char) == 0x7F
        else char
        for char in name
    )
    cleaned = _EDGE_DOTS_AND_SPACE.sub("", cleaned)
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    return cleaned


def fit_slug(text: str, max_length: int) -> str:
    """Slugify ``text`` to ASCII and cut it to ``max_length`` characters.

    URL patterns use Django's ASCII-only ``slug`` converter, so non-ASCII
    characters are dropped rather than kept as unicode.

    Args:
        text: User-typed text.
        max_length: Maximum slug length.

    Returns:
        The slug without a trailing separator; empty if ``text`` has no ASCII
        letters or digits.
    """
    return slugify(text)[:max_length].rstrip("-_")


@cache
def reserved_words(urlconf: str) -> frozenset[str]:
    """Literal first path segments that static routes in ``urlconf`` continue past.

    A slug used as the first segment of a longer route must avoid these:
    ``presets/<slug>/`` captures ``presets/edit/`` before ``<slug>/edit/`` is
    tried. A route that ends after its literal segment (``new/``) never matches
    a longer path, so it reserves nothing.

    Args:
        urlconf: Dotted path of an app's URL module (e.g. ``"devices.urls"``).

    Returns:
        The words a first-segment slug must not equal.
    """
    words = set()
    for pattern in import_module(urlconf).urlpatterns:
        head, _, rest = str(pattern.pattern).partition("/")
        if rest and "<" not in head:
            words.add(head)
    return frozenset(words)


def unique_slug(
    model: type[models.Model],
    name: str,
    fallback: str,
    *,
    reserved: Collection[str] = (),
    exclude_pk: object = None,
    **scope: object,
) -> str:
    """Build a slug for ``name`` that is unused in ``model`` within ``scope``.

    The slug fits the model's ``slug`` field, falls back to ``fallback`` when
    ``name`` slugifies to nothing, and gets a ``-N`` counter when taken or
    reserved, shortening the base so the counter still fits.

    Args:
        model: Model with a ``slug`` field.
        name: User-typed name to derive the slug from.
        fallback: Slug base used when ``name`` has no ASCII letters or digits.
        reserved: Slugs that would collide with static URL routes.
        exclude_pk: Optional primary key to exclude from uniqueness checks
            (useful when regenerating a slug on an existing record).
        **scope: Field filters the slug must be unique within (e.g. ``creator``).

    Returns:
        A non-empty slug free within ``scope`` and not in ``reserved``.
    """
    slug_field = model._meta.get_field("slug")
    max_length = getattr(slug_field, "max_length", None)
    if not isinstance(max_length, int) or max_length <= 0:
        raise TypeError(f"{model.__name__}.slug must define a positive max_length")
    base = fit_slug(name, max_length) or fallback
    taken = model.objects.filter(**scope)
    if exclude_pk is not None:
        taken = taken.exclude(pk=exclude_pk)
    slug = base
    counter = 1
    while slug in reserved or taken.filter(slug=slug).exists():
        suffix = f"-{counter}"
        slug = base[: max_length - len(suffix)].rstrip("-_") + suffix
        counter += 1
    return slug
