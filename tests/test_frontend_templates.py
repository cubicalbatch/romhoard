"""Rendered pages of the library and collections frontend.

The pages are rendered by Django and parsed the way a browser does. Alpine
expressions that carry stored strings are evaluated with Node against the real
stores (tests/js/alpine_eval.cjs), so a quote or backslash in a game name
cannot break a button.
"""

import json
import shutil
import subprocess
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from django.contrib.auth.models import AnonymousUser
from django.contrib.messages import constants
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.backends.signed_cookies import SessionStore
from django.shortcuts import render
from django.test import RequestFactory
from django.urls import resolve, reverse

from library.models import ROM, Game, ROMSet, System
from romcollections.models import Collection, CollectionEntry

EVAL_SCRIPT = Path(__file__).parent / "js" / "alpine_eval.cjs"
needs_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="Node.js is not installed"
)

# Breaks naive interpolation into a JS string or an HTML attribute.
NASTY = 'Kirby\'s \\ "Dream" </script><b>&amp;'

HX = {"HTTP_HX_REQUEST": "true"}

# Each page that sends or downloads has these exactly once.
TRANSFER_IDS = {
    "modal-send",
    "modal-send-progress",
    "send-progress-content",
    "send-games-preview",
    "modal-device-picker",
    "modal-download-progress",
    "download-modal-content",
    "download-games-preview",
    "modal-romset-download",
    "romset-download-modal-content",
}


class Element:
    """A parsed start tag with its ancestors."""

    def __init__(self, tag: str, attrs: dict[str, str], parents: list["Element"]):
        self.tag = tag
        self.attrs = attrs
        self.parents = parents

    @property
    def classes(self) -> list[str]:
        return self.attrs.get("class", "").split()


class _Page(HTMLParser):
    VOID = {"input", "img", "br", "hr", "meta", "link", "source", "path", "circle"}

    def __init__(self):
        super().__init__()
        self.elements: list[Element] = []
        self.stack: list[Element] = []
        self.scripts: list[str] = []
        self._in_script = False

    def handle_starttag(self, tag, attrs):
        element = Element(tag, {k: v or "" for k, v in attrs}, list(self.stack))
        self.elements.append(element)
        if tag == "script":
            self._in_script = True
        if tag not in self.VOID:
            self.stack.append(element)

    def handle_startendtag(self, tag, attrs):
        self.elements.append(
            Element(tag, {k: v or "" for k, v in attrs}, list(self.stack))
        )

    def handle_endtag(self, tag):
        if tag == "script":
            self._in_script = False
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        if self._in_script:
            self.scripts.append(data)


def parse(html: str) -> _Page:
    page = _Page()
    page.feed(html)
    return page


def alpine_attributes(element: Element) -> dict[str, str]:
    return {k: v for k, v in element.attrs.items() if k.startswith(("x-", "@", ":"))}


def run_alpine(code: str):
    """Run a JS function body (with ``$store``) and return its JSON result."""
    result = subprocess.run(
        ["node", str(EVAL_SCRIPT)],
        input=json.dumps({"code": code}),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def get(client, url: str, **headers) -> str:
    response = client.get(url, **headers)
    assert response.status_code == 200, url
    return response.content.decode()


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------


@pytest.fixture
def library(db):
    """A system with a multi-disc game, a nasty name and enough games to paginate."""
    system = System.objects.create(
        slug="testsys",
        name="Test System",
        extensions=[".bin"],
        folder_names=["testsys"],
    )
    games = []
    for index in range(60):
        game = Game.objects.create(name=f"Game {index:02d}", system=system, rating=50)
        rom_set = ROMSet.objects.create(game=game, region="USA")
        ROM.objects.create(
            rom_set=rom_set,
            file_path=f"/roms/game{index}.bin",
            file_name=f"game{index}.bin",
            file_size=1024,
        )
        games.append(game)
    nasty = Game.objects.create(name=NASTY, system=system, rating=90)
    rom_set = ROMSet.objects.create(game=nasty, region="USA")
    for disc in (1, 2):
        ROM.objects.create(
            rom_set=rom_set,
            file_path=f"/roms/nasty{disc}.bin",
            file_name=f"nasty{disc}.bin",
            file_size=2048,
            disc=disc,
        )
    nasty.default_rom_set = rom_set
    nasty.save()
    return {"system": system, "games": games, "nasty": nasty}


@pytest.fixture
def collection(library):
    """A personal collection holding every library game plus one game not in the library."""
    collection = Collection.objects.create(
        slug="best",
        name=f"Best {NASTY}",
        creator="me",
        description=NASTY,
        has_cover=True,
        cover_image_path="/nowhere/cover.png",
    )
    names = [g.name for g in library["games"]] + [library["nasty"].name, "Missing Game"]
    for position, name in enumerate(names):
        CollectionEntry.objects.create(
            collection=collection,
            game_name=name,
            system_slug="testsys",
            position=position,
            notes=NASTY if name == "Missing Game" else "",
        )
    return collection


def transfer_pages(library, collection) -> dict[str, str]:
    return {
        "library": reverse("library:system_list"),
        "library search": reverse("library:system_list") + "?q=Game",
        "game list": reverse("library:game_list", args=["testsys"]),
        "game detail": reverse("library:game_detail", args=[library["nasty"].pk]),
        "collection game detail": reverse(
            "romcollections:collection_game_detail",
            args=[collection.creator, collection.slug, library["nasty"].pk],
        ),
        "collection list": reverse("romcollections:collection_list"),
        "collection detail": reverse(
            "romcollections:collection_detail",
            args=[collection.creator, collection.slug],
        ),
        "creator": reverse("romcollections:creator_page", args=[collection.creator]),
    }


# ---------------------------------------------------------------------------
# One set of modals, unique IDs
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_transfer_pages_have_each_modal_once_and_unique_ids(
    client, library, collection
):
    for name, url in transfer_pages(library, collection).items():
        page = parse(get(client, url))
        ids = Counter(e.attrs["id"] for e in page.elements if "id" in e.attrs)
        duplicates = {i: n for i, n in ids.items() if n > 1}
        assert not duplicates, f"{name}: duplicate IDs {duplicates}"
        missing = TRANSFER_IDS - set(ids)
        assert not missing, f"{name}: missing {missing}"
        # The old per-page variants are gone for good
        assert not {
            "modal-send-picker",
            "modal-send-single-game",
            "download-progress-content",
        } & set(ids), name


@pytest.mark.django_db
def test_fragments_add_no_duplicate_ids(client, library, collection):
    fragments = [
        reverse("library:global_search") + "?q=Game",
        reverse("library:game_search", args=["testsys"]) + "?page=2",
        reverse("romcollections:collection_entry_search", args=["me", "best"])
        + "?page=2",
        reverse("romcollections:collection_search") + "?q=Best",
    ]
    for url in fragments:
        page = parse(get(client, url, **HX))
        ids = Counter(e.attrs["id"] for e in page.elements if "id" in e.attrs)
        assert all(n == 1 for n in ids.values()), (url, ids)


@pytest.mark.django_db
def test_every_send_and_download_goes_through_the_download_manager(
    client, library, collection
):
    """No page keeps its own send/download state or handlers any more."""
    for name, url in transfer_pages(library, collection).items():
        html = get(client, url)
        for stale in (
            "singleGameSend",
            "startDownloadWithDevice",
            "open-send-for-game",
            "downloadManager.collectionSlug =",
            "sendSelected()",
            "downloadSelected()",
        ):
            assert stale not in html.replace(
                "$store.downloadManager.sendSelected()", ""
            ).replace("$store.downloadManager.downloadSelected()", ""), (
                f"{name}: {stale}"
            )


# ---------------------------------------------------------------------------
# Stored strings in Alpine expressions and scripts
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_stored_strings_never_reach_js_unescaped(client, library, collection):
    pages = transfer_pages(library, collection)
    pages["collection entries"] = (
        reverse("romcollections:collection_entry_search", args=["me", "best"])
        + "?q=Missing"
    )
    for name, url in pages.items():
        page = parse(get(client, url))
        for element in page.elements:
            for attr, expression in alpine_attributes(element).items():
                assert NASTY not in expression, f"{name}: {attr}={expression!r}"
                assert "Kirby's" not in expression, f"{name}: {attr}={expression!r}"
        for script in page.scripts:
            assert "Kirby" not in script, f"{name}: stored text inside <script>"


@needs_node
@pytest.mark.django_db
def test_game_buttons_pass_the_exact_stored_name(client, library):
    """The add-to-collection button of a game hands over its real name."""
    html = get(client, reverse("library:game_list", args=["testsys"]) + "?page=2")
    page = parse(html)
    buttons = [
        e.attrs["@click"]
        for e in page.elements
        if "collectionPicker.openForGame" in e.attrs.get("@click", "")
        and "Kirby" in e.attrs["@click"].encode().decode("unicode_escape")
    ]
    assert len(buttons) == 2, "desktop row and mobile card"
    for expression in buttons:
        code = (
            "let got; $store.collectionPicker.openForGame = (game) => { got = game; };\n"
            f"{expression};\nreturn got;"
        )
        assert run_alpine(code) == {"gameName": NASTY, "systemSlug": "testsys"}


@needs_node
@pytest.mark.django_db
def test_collection_buttons_target_the_right_collection(client, library, collection):
    html = get(client, reverse("romcollections:collection_list"))
    clicks = [
        e.attrs["@click"]
        for e in parse(html).elements
        if "downloadManager.openSend" in e.attrs.get("@click", "")
        and "'best'" in e.attrs["@click"]
    ]
    assert clicks
    code = (
        "let got; $store.downloadManager.openSend = (target) => { got = target; };\n"
        f"{clicks[0]};\nreturn got;"
    )
    assert run_alpine(code) == {
        "collectionCreator": "me",
        "collectionSlug": "best",
        "matchedCount": 61,
    }


@needs_node
@pytest.mark.django_db
def test_store_endpoints_exist(library, collection):
    """Every URL the download manager builds resolves to the intended view."""
    targets = {
        "start_send": ("send", {"systemSlug": "testsys", "gameIds": [1]}),
        "start_multi_download": ("download", {"systemSlug": "testsys", "gameIds": [1]}),
        "send_collection": (
            "send",
            {"collectionCreator": "me", "collectionSlug": "best"},
        ),
        "download_collection": (
            "download",
            {"collectionCreator": "me", "collectionSlug": "best", "entryIds": [1]},
        ),
        "send_multi_collections": ("send", {"collectionIds": [1]}),
        "download_multi_collections": ("download", {"collectionIds": [1]}),
    }
    code = (
        "const m = $store.downloadManager; return {"
        + ",".join(
            f"{name}: (m.setTarget({json.dumps(target)}), m.requestFor('{action}').url)"
            for name, (action, target) in targets.items()
        )
        + "};"
    )
    for view_name, url in run_alpine(code).items():
        assert resolve(url).url_name == view_name, url


# ---------------------------------------------------------------------------
# Pagination, sorting and filters
# ---------------------------------------------------------------------------


def pagination(page: _Page) -> list[Element]:
    return [
        e
        for e in page.elements
        if e.tag == "nav" and e.attrs.get("aria-label") == "Pagination"
    ]


def links_in(page: _Page, nav: Element) -> list[str]:
    return [e.attrs["href"] for e in page.elements if e.tag == "a" and nav in e.parents]


@pytest.mark.django_db
def test_game_list_pagination_is_reachable_on_mobile(client, library):
    page = parse(get(client, reverse("library:game_list", args=["testsys"])))
    [nav] = pagination(page)
    for parent in nav.parents:
        assert "hidden" not in parent.classes, (
            "pagination sits inside the desktop-only table"
        )
    assert any(e.tag == "table" for e in page.elements)
    assert not [e for e in page.elements if e.tag == "tfoot"]


@pytest.mark.django_db
def test_page_and_sort_links_keep_the_other_parameters(client, library):
    base = reverse("library:game_list", args=["testsys"])
    page = parse(
        get(
            client,
            reverse("library:game_search", args=["testsys"])
            + "?page_size=50&sort=name&order=asc",
            **HX,
        )
    )
    [nav] = pagination(page)
    next_link = next(href for href in links_in(page, nav) if "page=2" in href)
    assert urlsplit(next_link).path == base
    assert parse_qs(urlsplit(next_link).query) == {
        "page_size": ["50"],
        "sort": ["name"],
        "order": ["asc"],
        "page": ["2"],
    }

    # While searching, sort links keep the search
    page = parse(
        get(
            client,
            reverse("library:game_search", args=["testsys"]) + "?q=R%26B&genre=rpg",
            **HX,
        )
    )
    sort_links = [
        e.attrs["href"]
        for e in page.elements
        if e.tag == "a" and "sort=" in e.attrs.get("href", "")
    ]
    assert len(sort_links) == 2
    for href in sort_links:
        assert urlsplit(href).path == base
        query = parse_qs(urlsplit(href).query)
        assert query["q"] == ["R&B"] and query["genre"] == ["rpg"], href
        assert "R%26B" in href


@pytest.mark.django_db
def test_global_search_pagination_keeps_filters_url_encoded(client, library):
    url = (
        reverse("library:global_search")
        + "?q=Game&system=testsys&rating_op=gte&rating_min=10&page_size=25"
    )
    page = parse(get(client, url, **HX))
    [nav] = pagination(page)
    hrefs = links_in(page, nav)
    assert hrefs and all(
        urlsplit(h).path == reverse("library:global_search") for h in hrefs
    )
    query = parse_qs(urlsplit(hrefs[0]).query)
    assert (
        query["system"] == ["testsys"]
        and query["rating_min"] == ["10"]
        and query["q"] == ["Game"]
    )
    assert not [e for e in page.elements if "hx-push-url" in e.attrs], (
        "the store owns history"
    )


@pytest.mark.django_db
def test_collection_entry_pagination_keeps_filters(client, library, collection):
    url = (
        reverse("romcollections:collection_entry_search", args=["me", "best"])
        + "?status=in_library&sort=name&order=desc&page_size=25"
    )
    page = parse(get(client, url, **HX))
    [nav] = pagination(page)
    next_link = next(href for href in links_in(page, nav) if "page=2" in href)
    assert urlsplit(next_link).path == reverse(
        "romcollections:collection_detail", args=["me", "best"]
    )
    assert parse_qs(urlsplit(next_link).query)["status"] == ["in_library"]
    assert parse_qs(urlsplit(next_link).query)["sort"] == ["name"]


@pytest.mark.django_db
def test_collection_search_pagination_keeps_query_and_type(client, library):
    for index in range(14):
        Collection.objects.create(
            slug=f"c{index}", name=f"Retro & Co {index}", creator="me"
        )
    url = reverse("romcollections:collection_search") + "?q=Retro+%26+Co&type=personal"
    page = parse(get(client, url, **HX))
    [nav] = pagination(page)
    link = next(e for e in page.elements if e.tag == "a" and nav in e.parents)
    assert link.attrs["href"] == link.attrs["hx-get"]
    query = parse_qs(urlsplit(link.attrs["href"]).query)
    assert query == {"q": ["Retro & Co"], "type": ["personal"], "personal_page": ["2"]}

    # Reloading that URL shows the same search, not both sections
    html = get(client, url)
    page = parse(html)
    search = next(e for e in page.elements if e.attrs.get("id") == "collection-search")
    assert search.attrs["value"] == "Retro & Co"
    assert "Community Collections" not in html
    assert "No Collections Yet" not in html


@pytest.mark.django_db
def test_creator_page_paginates_without_htmx(client):
    for index in range(14):
        Collection.objects.create(slug=f"c{index}", name=f"C {index}", creator="solo")
    page = parse(get(client, reverse("romcollections:creator_page", args=["solo"])))
    [nav] = pagination(page)
    links = [e for e in page.elements if e.tag == "a" and nav in e.parents]
    assert links and all("hx-get" not in link.attrs for link in links)
    assert links[0].attrs["href"] == "?page=2"
    assert not [e for e in page.elements if "collection-checkbox" in e.classes]


# ---------------------------------------------------------------------------
# Collections
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_collection_cards_nest_no_controls_in_links(client, library, collection):
    page = parse(get(client, reverse("romcollections:collection_list")))
    for element in page.elements:
        if element.tag in {"a", "button", "input", "form", "select"}:
            assert not any(p.tag == "a" for p in element.parents), element.attrs
    assert [e for e in page.elements if "collection-checkbox" in e.classes]


@pytest.mark.django_db
def test_favorites_cannot_be_deleted_or_unfavorited(client, library):
    favorites = Collection.objects.get(is_favorites=True)
    detail = get(
        client,
        reverse(
            "romcollections:collection_detail", args=[favorites.creator, favorites.slug]
        ),
    )
    for marker in (
        "modal-delete-collection",
        'data-modal-open="delete-collection"',
        "modal-unfavorite-collection",
    ):
        assert marker not in detail
    grid = get(client, reverse("romcollections:collection_list"))
    unadopt = reverse(
        "romcollections:unadopt_collection", args=[favorites.creator, favorites.slug]
    )
    assert unadopt not in grid


@pytest.mark.django_db
def test_cover_urls_change_when_the_collection_does(client, library, collection):
    cover = reverse("romcollections:serve_cover", args=["me", "best"])
    expected = f"{cover}?t={int(collection.updated_at.timestamp())}"
    for url in (
        reverse("romcollections:collection_list"),
        reverse("romcollections:collection_detail", args=["me", "best"]),
    ):
        html = get(client, url)
        assert expected in html, url
        assert f'src="{cover}"' not in html, url


@pytest.mark.django_db
def test_selected_entries_toolbar_and_reordering_are_wired(client, library, collection):
    html = get(client, reverse("romcollections:collection_detail", args=["me", "best"]))
    assert "containerIdForSwap: 'collection-entries-container'" in html
    assert "collection: { creator: 'me', slug: 'best' }" in html
    assert (
        "RomHoard.initEntryReordering('/collections/me/best/entries/reorder/')" in html
    )
    assert "$store.downloadManager.sendSelected()" in html


# ---------------------------------------------------------------------------
# Device pickers
# ---------------------------------------------------------------------------


def _picker_component(client, **params) -> tuple[Element, list[Element]]:
    """The rendered device picker's root and its device options."""
    html = get(client, reverse("devices:device_picker") + "?" + urlencode(params))
    page = parse(html)
    root = next(e for e in page.elements if "syncPicker" in e.attrs.get("x-data", ""))
    options = [e for e in page.elements if "retro-select-option" in e.classes]
    return root, options


@needs_node
@pytest.mark.django_db
def test_send_and_download_pickers_keep_their_own_device(client):
    """Sending to the Wi-Fi handheld must not change what downloads use, nor the reverse."""
    from devices.models import Device
    from library.models import Setting

    handheld = Device.objects.create(name="Handheld", slug="handheld", has_wifi=False)
    wifi = Device.objects.create(name="Wifi", slug="wifi", has_wifi=True)
    Setting.objects.create(key="default_device_id", value=str(handheld.pk))
    download, download_options = _picker_component(client)
    send, send_options = _picker_component(client, transfer_only="1")
    [pick_wifi] = [o for o in send_options if f"'{wifi.pk}'" in o.attrs["@click"]]
    [pick_none] = [o for o in download_options if "deviceId = ''" in o.attrs["@click"]]

    result = run_alpine(f"""
        const htmx = {{ ajax() {{}} }};
        const make = (source) => Object.assign(eval(`(${{source}})`), {{ $refs: {{}} }});
        const click = (component, handler) => new Function('c', `with (c) {{ ${{handler}} }}`)(component);
        const download = make({json.dumps(download.attrs["x-data"])});
        const send = make({json.dumps(send.attrs["x-data"])});
        download.syncPicker();
        send.syncPicker();
        const loaded = [download.deviceId, send.deviceId];
        click(send, {json.dumps(pick_wifi.attrs["@click"])});
        send.syncPicker();     // the send modal opens again
        download.syncPicker();
        const afterSend = [download.deviceId, send.deviceId];
        click(download, {json.dumps(pick_none.attrs["@click"])});
        send.syncPicker();
        download.syncPicker();
        return [loaded, afterSend, [download.deviceId, send.deviceId]];
    """)

    assert result == [
        [str(handheld.pk), ""],
        [str(handheld.pk), str(wifi.pk)],
        ["", str(wifi.pk)],
    ]


@needs_node
@pytest.mark.django_db
def test_escape_in_collection_search_closes_only_the_dropdown(client, collection):
    page = parse(get(client, reverse("romcollections:collection_picker")))
    root = next(e for e in page.elements if "closeDropdown" in e.attrs.get("x-data", ""))
    [search] = [e for e in page.elements if e.attrs.get("x-ref") == "searchInput"]
    keydown = {k: v for k, v in search.attrs.items() if k.startswith("@keydown")}
    assert "@keydown.stop" not in keydown, "Escape never reached the dropdown"
    [(event, handler)] = [(k, v) for k, v in keydown.items() if ".escape" in k]
    assert "stop" in event.split("."), "the modal behind stays open"

    result = run_alpine(f"""
        const picker = eval(`(${{{json.dumps(root.attrs["x-data"])}}})`);
        picker.$refs = {{ trigger: {{ focus() {{ picker.focused = true; }} }} }};
        Object.assign(picker, {{ open: true, searchQuery: 'best' }});
        new Function('c', `with (c) {{ ${{{json.dumps(handler)}}} }}`)(picker);
        return [picker.open, picker.searchQuery, picker.focused === true];
    """)

    assert result == [False, "", True]


@pytest.mark.django_db
def test_refused_merge_replaces_the_edit_form(client, library):
    """The merge view answers a refusal with the edit form; it must land in the modal."""
    game = library["games"][0]
    detail = get(client, reverse("library:game_detail", args=[game.pk]))
    assert 'id="edit-game-form-container"' in detail
    page = parse(get(client, reverse("library:edit_game", args=[game.pk]), **HX))
    merge_url = reverse("library:merge_game", args=[game.pk])
    [button] = [e for e in page.elements if e.attrs.get("hx-post") == merge_url]
    inherited = [p.attrs for p in [*button.parents, button] if "hx-target" in p.attrs]
    assert inherited[-1]["hx-target"] == "#edit-game-form-container"
    assert inherited[-1].get("hx-swap", "innerHTML") == "innerHTML"


# ---------------------------------------------------------------------------
# Library home and global search
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_library_home_counts_rom_files_like_the_scan_page(client, library):
    """61 versions hold 62 files (one game has two discs); ROMs are files."""
    page = get(client, reverse("library:system_list"))
    assert "61 games · 62 ROMs" in page


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("params", "message"),
    [
        ("q=zzz", 'No results found for "zzz"'),
        ("system=testsys&rating_op=gte&rating_min=100", "No games match these filters"),
        (
            "q=zzz&system=testsys",
            'No results found for "zzz" with these filters',
        ),
    ],
)
def test_empty_search_names_what_was_searched(client, library, params, message):
    html = get(client, f"{reverse('library:global_search')}?{params}", **HX)
    assert message in html
    assert 'for ""' not in html


@pytest.mark.django_db
def test_search_results_can_select_all_games(client, library):
    """Like a game list: one Select all for the games of the results page."""
    full = get(client, reverse("library:system_list") + "?q=Game")
    assert "selectAllId: 'select-all'" in full
    partial = get(client, reverse("library:global_search") + "?q=Game", **HX)
    for html in (full, partial):
        page = parse(html)
        [select_all] = [e for e in page.elements if e.attrs.get("id") == "select-all"]
        assert select_all.attrs["type"] == "checkbox"
        assert "game-checkbox" not in select_all.classes

    systems_only = get(client, reverse("library:global_search") + "?q=Test+System", **HX)
    assert 'id="select-all"' not in systems_only
    assert 'id="select-all"' not in get(client, reverse("library:system_list"))


# ---------------------------------------------------------------------------
# Messages and assets
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_messages_render_escaped_once(db):
    request = RequestFactory().get("/")
    request.session = SessionStore()
    request._messages = FallbackStorage(request)
    request.user = AnonymousUser()
    request._messages.add(constants.SUCCESS, "Saved <b>it</b>")
    request._messages.add(constants.ERROR, "Broke & <script>alert(1)</script>")

    html = render(request, "library/system_list.html", {"systems": []}).content.decode()
    page = parse(html)
    messages = [e for e in page.elements if "retro-message" in e.classes]
    assert [m.attrs["role"] for m in messages] == ["status", "alert"]
    assert "retro-message-success" in messages[0].classes
    assert "retro-message-error" in messages[1].classes
    assert "Saved &lt;b&gt;it&lt;/b&gt;" in html
    assert "Broke &amp; &lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<script>alert(1)" not in html


@pytest.mark.django_db
def test_page_without_messages_has_no_message_area(client, library):
    html = get(client, reverse("library:system_list"))
    assert "retro-message" not in html


@pytest.mark.django_db
def test_scripts_are_versioned_together(client, library):
    """Browsers fetch the new script pair, never a new utils with an old app."""
    page = parse(get(client, reverse("library:system_list")))
    versions = {
        Path(urlsplit(e.attrs["src"]).path).name.split(".")[0]: urlsplit(
            e.attrs["src"]
        ).query
        for e in page.elements
        if e.tag == "script"
        and "/js/" in e.attrs.get("src", "")
        and "vendor" not in e.attrs["src"]
    }
    assert versions["alpine-app"] == versions["romhoard-utils"] == "v=7"


@pytest.mark.django_db
def test_nav_search_stays_on_the_search_url(client, library):
    page = parse(get(client, reverse("library:system_list")))
    form = next(e for e in page.elements if e.attrs.get("id") == "nav-search-form")
    assert form.attrs["action"] == reverse("library:global_search")
    assert "searchFor(searchQuery)" in form.attrs["@submit"]


@pytest.mark.django_db
def test_empty_game_list_renders_a_balanced_page(client):
    System.objects.create(
        slug="empty", name="Empty", extensions=[".x"], folder_names=["empty"]
    )
    html = get(client, reverse("library:game_list", args=["empty"]))
    assert "No games found for Empty." in html
    page = parse(html)
    assert not page.stack, [e.tag for e in page.stack]
