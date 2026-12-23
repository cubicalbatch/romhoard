"""Filters and tags shared by the retro-styled templates."""

import html
import zlib
from typing import Any

from django import template
from django.template.base import FilterExpression, NodeList, Parser, Token
from django.template.context import Context
from django.templatetags.static import static
from django.utils.html import escapejs, format_html
from django.utils.safestring import SafeString

register = template.Library()

# 15 colors for header hashing (excludes gray/cream which are special purpose)
HEADER_COLORS = [
    "magenta",
    "blue",
    "purple",
    "teal",
    "green",
    "orange",
    "red",
    "navy",
    "gold",
    "slate",
    "olive",
    "maroon",
    "indigo",
    "coral",
    "cyan",
]


@register.filter
def header_color(slug: str) -> str:
    """Return consistent header color class based on slug hash.

    CRC32 gives every process the same color, unlike hash(), which is salted.
    The Collection Hub's own filter of this name computes the same colors.

    Args:
        slug: The slug to hash for color selection.

    Returns:
        CSS class name like 'retro-header-magenta'.
    """
    if not slug:
        return "retro-header-magenta"
    # Special case: Favorites collection always gets gold
    if slug == "favorites":
        return "retro-header-gold"
    hash_val = zlib.crc32(slug.encode("utf-8"))
    return f"retro-header-{HEADER_COLORS[hash_val % len(HEADER_COLORS)]}"


@register.filter
def in_set(value, collection):
    """Check if a value is in a collection (set, list, etc.)."""
    if collection is None:
        return False
    return value in collection


@register.filter
def unescape(value):
    """Decode HTML entities in a string (e.g., &amp; → &)."""
    if value is None:
        return ""
    return html.unescape(str(value))


# Region name to flag image file mapping
REGION_TO_FLAG = {
    "usa": "us",
    "us": "us",
    "united states": "us",
    "europe": "eu",
    "eu": "eu",
    "japan": "jp",
    "jp": "jp",
    "uk": "gb",
    "united kingdom": "gb",
    "great britain": "gb",
    "gb": "gb",
    "germany": "de",
    "de": "de",
    "france": "fr",
    "fr": "fr",
    "spain": "es",
    "es": "es",
    "italy": "it",
    "it": "it",
    "australia": "au",
    "au": "au",
    "korea": "kr",
    "kr": "kr",
    "china": "cn",
    "cn": "cn",
    "brazil": "br",
    "br": "br",
    "netherlands": "nl",
    "nl": "nl",
    "sweden": "se",
    "se": "se",
    "russia": "ru",
    "ru": "ru",
}


@register.filter
def region_flag(value: str | None) -> SafeString:
    """Convert a region name to a flag image tag."""
    region = value or "Unknown"
    flag_code = REGION_TO_FLAG.get(str(region).lower(), "un")
    return format_html(
        '<img src="{}" alt="{}" class="inline-block h-4 w-auto" title="{}">',
        static(f"img/flags/{flag_code}.png"),
        region,
        region,
    )


MODAL_SIZE_CLASSES = {
    "sm": "max-w-sm",
    "md": "max-w-md",
    "lg": "max-w-lg",
    "xl": "max-w-xl",
    "2xl": "max-w-2xl",
}


@register.tag(name="retro_modal")
def do_retro_modal(parser: Parser, token: Token) -> "RetroModalNode":
    """Parse {% retro_modal id=... title=... [size=...] [close_btn=...] %}."""
    kwargs = {}
    for bit in token.split_contents()[1:]:
        key, separator, value = bit.partition("=")
        if not separator:
            raise template.TemplateSyntaxError(
                f"Invalid argument: {bit}. Use format: key=value"
            )
        kwargs[key] = parser.compile_filter(value)

    for required in ("id", "title"):
        if required not in kwargs:
            raise template.TemplateSyntaxError(
                f"{{% retro_modal %}} requires '{required}'"
            )

    nodelist = parser.parse(("endretro_modal",))
    parser.delete_first_token()

    return RetroModalNode(nodelist, kwargs)


class RetroModalNode(template.Node):
    """Render a modal opened and closed through Alpine's `modals` store."""

    def __init__(self, nodelist: NodeList, kwargs: dict[str, FilterExpression]):
        self.nodelist = nodelist
        self.kwargs = kwargs

    def _resolve(self, name: str, context: Context, default: Any = None) -> Any:
        """Return an argument's value, or `default` when the tag omits it."""
        expression = self.kwargs.get(name)
        return expression.resolve(context) if expression else default

    def render(self, context: Context) -> SafeString:
        """Render the modal around its body."""
        modal_id = self._resolve("id", context)
        title = self._resolve("title", context)
        size = self._resolve("size", context, "md")
        # escapejs also escapes "-", which is harmless in a quoted attribute
        # and common in modal IDs; keep those readable.
        js_id = escapejs(modal_id).replace("\\u002D", "-")
        close_unless_locked = format_html(
            "!$store.modals.isLocked('{}') && $store.modals.close('{}')", js_id, js_id
        )

        close_button = ""
        if self._resolve("close_btn", context, True):
            close_button = format_html(
                '<button @click="{}" class="retro-modal-close">&times;</button>',
                close_unless_locked,
            )

        header = ""
        if title or close_button:
            header = format_html(
                """<div class="retro-modal-header">
            <h3 class="retro-modal-title">{}</h3>
            {}
        </div>""",
                title,
                close_button,
            )

        return format_html(
            """
<div id="modal-{id}" x-data class="fixed inset-0 retro-modal-backdrop z-50 hidden items-center justify-center p-4" data-modal="{id}" @click.self="{close}">
    <div class="retro-modal {size}">
        {header}
        {body}
    </div>
</div>
""",
            id=modal_id,
            close=close_unless_locked,
            size=MODAL_SIZE_CLASSES.get(size, MODAL_SIZE_CLASSES["md"]),
            header=header,
            body=self.nodelist.render(context),
        )
