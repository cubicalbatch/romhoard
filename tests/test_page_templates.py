"""Rendered behaviour of the settings, scan, edit and collection form templates."""

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest
from django.template.loader import render_to_string
from django.urls import reverse

from library.models import (
    Game,
    MetadataBatch,
    MetadataJob,
    ScanJob,
    System,
    SystemMetadataJob,
    UploadJob,
)
from romcollections.models import Collection

ROOT = Path(__file__).parent.parent
TEMPLATES = [
    path
    for app in ("library", "romcollections", "devices", "templates")
    for path in (ROOT / app).rglob("*.html")
]
# Templates covered by the "no inline styles" rule so far.
PAGE_TEMPLATES = [
    ROOT / "library/templates/library" / name
    for name in (
        "metadata.html",
        "scan.html",
        "upload.html",
        "_active_batches_status.html",
        "_game_edit_form.html",
        "_image_migration_status.html",
        "_recent_batches_status.html",
        "_saved_paths.html",
        "_scan_status.html",
        "_system_metadata_status.html",
        "_upload_status.html",
    )
] + [
    ROOT / "romcollections/templates/collections" / name
    for name in (
        "_cover_section.html",
        "collection_form.html",
        "import.html",
        "import_preview.html",
    )
]
CSS = (ROOT / "static/css/retro.css").read_text()
needs_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="Node.js is not installed"
)


class _Elements(HTMLParser):
    """Collect start tags as ``(tag, attributes)``, entity-decoded."""

    def __init__(self, html: str):
        super().__init__()
        self.found: list[tuple[str, dict[str, str]]] = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.found.append((tag, {name: value or "" for name, value in attrs}))


def _find(html: str, **wanted: str) -> dict[str, str]:
    """The first element whose attributes contain ``wanted`` (``_`` means ``-``)."""
    for tag, attrs in _Elements(html).found:
        if all(
            value == tag
            if name == "tag"
            else attrs.get(name.replace("_", "-")) == value
            for name, value in wanted.items()
        ):
            return attrs
    raise AssertionError(f"No element with {wanted}")


def _polling(html: str) -> list[str]:
    """Triggers that keep requesting on a timer."""
    triggers = [attrs.get("hx-trigger", "") for _, attrs in _Elements(html).found]
    return [trigger for trigger in triggers if "every" in trigger]


def _run_js(code: str, **values):
    """Run a JS function body with ``values`` as JSON constants."""
    constants = "".join(
        f"const {name} = {json.dumps(value)};\n" for name, value in values.items()
    )
    result = subprocess.run(
        ["node", "-"],
        input=(
            f"const main = () => {{\n{constants}{code}\n}};\n"
            "process.stdout.write(JSON.stringify(main()));"
        ),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.fixture(autouse=True)
def isolated_settings(settings, tmp_path, monkeypatch):
    settings.IMAGE_STORAGE_PATH = str(tmp_path / "metadata")
    monkeypatch.setenv("SCREENSCRAPER_USER", "user")
    monkeypatch.setenv("SCREENSCRAPER_PASSWORD", "password")


@pytest.fixture
def system(db) -> System:
    return System.objects.create(
        name="NES",
        slug="nes",
        extensions=[".nes"],
        folder_names=[],
        screenscraper_ids=[3],
    )


@pytest.fixture
def game(system) -> Game:
    return Game.objects.create(name="Kirby", system=system)


# ---------------------------------------------------------------------------
# Settings page: polling
# ---------------------------------------------------------------------------


def _settings_page(client) -> str:
    response = client.get(reverse("library:metadata"))
    assert response.status_code == 200
    return response.content.decode()


@pytest.mark.django_db
def test_settings_page_does_not_poll_when_idle(client):
    MetadataBatch.objects.create(status=MetadataBatch.STATUS_COMPLETED)
    html = _settings_page(client)
    assert _polling(html) == []
    # Jobs the page does not render itself are fetched once, on load.
    assert _find(html, id="system-metadata-status")["hx-trigger"] == "load"


@pytest.mark.django_db
def test_settings_page_polls_while_a_batch_is_active(client):
    MetadataBatch.objects.create(status=MetadataBatch.STATUS_RUNNING)
    container = _find(_settings_page(client), id="metadata-status-container")
    assert container["hx-trigger"] == "every 3s"
    assert container["hx-swap"] == "outerHTML"
    assert container["hx-get"] == reverse("library:metadata_status") + "?type=active"


def test_settings_page_polls_again_after_starting_a_batch(client, game):
    assert _polling(_settings_page(client)) == []
    response = client.post(
        reverse("library:start_metadata_job"), {"system_slug": ""}, follow=True
    )
    assert _polling(response.content.decode()) == ["every 3s"]


@pytest.mark.django_db
def test_batch_status_stops_polling_once_nothing_is_active(client):
    url = reverse("library:metadata_status")
    batch = MetadataBatch.objects.create(status=MetadataBatch.STATUS_QUEUING)
    html = client.get(url, {"type": "active"}).content.decode()
    assert _polling(html) == ["every 3s"]
    assert _find(html, id="metadata-status-container")["data-active-ids"] == str(
        batch.pk
    )

    batch.status = MetadataBatch.STATUS_COMPLETED
    batch.save()
    html = client.get(url, {"type": "active"}).content.decode()
    assert _polling(html) == []
    assert _find(html, id="metadata-status-container")["data-active-ids"] == ""


@pytest.mark.django_db
def test_system_metadata_status_polls_only_while_active(client):
    url = reverse("library:system_metadata_status")
    assert _polling(client.get(url).content.decode()) == []
    SystemMetadataJob.objects.create(status=SystemMetadataJob.STATUS_RUNNING)
    html = client.get(url).content.decode()
    container = _find(html, id="system-metadata-status")
    assert container["hx-trigger"] == "every 3s"
    assert container["hx-swap"] == "outerHTML"


@pytest.mark.django_db
def test_recent_batches_refresh_with_the_active_poll(client):
    """The history has no timer of its own; it follows the active batches."""
    html = _settings_page(client)
    section = _find(html, id="metadata-status-section")
    assert "@htmx:after-swap" in section
    recent = _find(html, id="recent-batches-container")
    assert recent["hx-trigger"] == "htmx:afterSwap from:#metadata-status-section"


@needs_node
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("page", "status_id"),
    [
        ("library:metadata", "metadata-status-container"),
        ("library:metadata", "system-metadata-status"),
        ("library:scan", "scan-status-container"),
    ],
)
def test_pages_reload_only_when_active_work_finishes(client, page, status_id):
    """Includes work that finishes before the first poll (a very short scan)."""
    html = client.get(reverse(page)).content.decode()
    elements = [attrs for _, attrs in _Elements(html).found]
    index = next(i for i, e in enumerate(elements) if e.get("id") == status_id)
    wrapper = next(e for e in reversed(elements[:index]) if "@htmx:after-swap" in e)
    code = """
        const reloads = [];
        const location = { reload: () => reloads.push(1) };
        const swap = (before, after) => {
            const $event = {
                target: { dataset: after }, detail: { target: { dataset: before } },
            };
            reloads.length = 0;
            new Function('$event', 'location', expression)($event, location);
            return reloads.length;
        };
        return {
            finished: swap({ activeIds: '1' }, { activeIds: '' }),
            running: swap({ activeIds: '1' }, { activeIds: '1' }),
            firstLoad: swap({}, { activeIds: '' }),
        };
    """
    result = _run_js(code, expression=wrapper["@htmx:after-swap"])
    assert result == {"finished": 1, "running": 0, "firstLoad": 0}


@pytest.mark.django_db
def test_scan_status_exposes_active_ids(client):
    job = ScanJob.objects.create(path="/roms", status=ScanJob.STATUS_RUNNING)
    html = client.get(reverse("library:scan")).content.decode()
    container = _find(html, id="scan-status-container")
    assert container["data-active-ids"] == str(job.pk)
    assert container["hx-trigger"] == "every 3s"


# ---------------------------------------------------------------------------
# Settings page: batches and fetch buttons
# ---------------------------------------------------------------------------


def test_recent_batch_shows_unmatched_count(client, game):
    batch = MetadataBatch.objects.create(status=MetadataBatch.STATUS_COMPLETED)
    for matched, status in (
        (True, MetadataJob.STATUS_COMPLETED),
        (False, MetadataJob.STATUS_COMPLETED),
        (False, MetadataJob.STATUS_COMPLETED),
        (False, MetadataJob.STATUS_FAILED),
    ):
        MetadataJob.objects.create(
            game=game, batch=batch, matched=matched, status=status
        )
    html = render_to_string(
        "library/_recent_batches_status.html", {"recent_batches": [batch]}
    )
    stats = re.findall(
        r'retro-mini-stat-value[^>]*>([^<]*)</div>\s*<div class="retro-mini-stat-label">([^<]*)<',
        html,
    )
    assert {label: value for value, label in stats} == {
        "Total": "4",
        "Matched": "1",
        "Unmatched": str(batch.unmatched_count),
        "Images": "0",
    }


@pytest.mark.django_db
def test_failed_batch_shows_badge_and_escaped_error():
    batch = MetadataBatch.objects.create(
        status=MetadataBatch.STATUS_FAILED, error="Worker died <b>hard</b>"
    )
    html = render_to_string(
        "library/_recent_batches_status.html", {"recent_batches": [batch]}
    )
    assert re.search(r"retro-badge retro-badge-danger[^>]*>\s*Failed\s*<", html)
    assert "Worker died &lt;b&gt;hard&lt;/b&gt;" in html


@needs_node
def test_system_fetch_button_is_disabled_when_nothing_would_be_fetched(client, game):
    Game.objects.filter(pk=game.pk).update(metadata_match_failed=True)
    html = _settings_page(client)
    forms = re.findall(
        r'<form method="post" action="[^"]*metadata/start/" class="flex-1".*?</form>',
        html,
        re.DOTALL,
    )
    button = _find(forms[0], tag="button", type="submit")
    code = """
        const disabled = new Function(
            'submitting', 'fetching', 'forceFailed', `return ${expression}`);
        return [disabled(false, false, false), disabled(false, false, true)];
    """
    assert _run_js(code, expression=button[":disabled"]) == [True, False]


# ---------------------------------------------------------------------------
# Inline ScreenScraper ID form
# ---------------------------------------------------------------------------


def test_missing_list_id_form_updates_only_itself(client, game):
    html = client.get(
        reverse("library:games_missing_metadata", args=["nes"])
    ).content.decode()
    form = _find(html, hx_post=reverse("library:set_screenscraper_id", args=[game.pk]))
    assert form["hx-target"] == "this"
    assert form["hx-swap"] == "outerHTML"
    assert _find(html, name="inline")["value"] == "1"


def test_inline_id_form_shows_error_and_confirmation(game):
    template = "library/_screenscraper_id_input.html"
    html = render_to_string(
        template, {"game": game, "inline": True, "error": "ID must be <1..9>"}
    )
    assert "ID must be &lt;1..9&gt;" in html
    assert _find(html, name="screenscraper_id")["aria-invalid"] == "true"
    html = render_to_string(
        template,
        {"game": game, "inline": True, "saved": True, "fetch_triggered": True},
    )
    assert "Saved &amp; fetching" in html


# ---------------------------------------------------------------------------
# Edit game form
# ---------------------------------------------------------------------------


def test_edit_form_submits_once(client, game):
    """``type=submit`` already submits the form; a click handler sent it twice."""
    html = client.get(reverse("library:edit_game", args=[game.pk])).content.decode()
    button = _find(html, tag="button", form="edit-game-form")
    assert button["type"] == "submit"
    assert "onclick" not in button
    assert "requestSubmit" not in html


def test_edit_form_shows_validation_errors(game):
    html = render_to_string(
        "library/_game_edit_form.html",
        {"game": game, "systems": [game.system], "errors": ["Bad <i>name</i>"]},
    )
    assert "Bad &lt;i&gt;name&lt;/i&gt;" in html


# ---------------------------------------------------------------------------
# Upload status
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "failed,color", [(0, "--color-text-muted"), (1, "--color-danger")]
)
def test_completed_upload_lists_its_messages(failed, color):
    """Skip notices share the list with errors; only failures color it red."""
    job = UploadJob(
        status=UploadJob.STATUS_COMPLETED,
        games_failed=failed,
        errors=["Pack.zip: md_bios.bin: BIOS files are not imported"],
    )
    html = render_to_string("library/_upload_status.html", {"job": job})
    summary = re.search(r'<summary class="([^"]*)"[^>]*>\s*([^<]*?)\s*<', html)
    assert summary is not None
    assert summary[2] == "Show 1 message(s)"
    assert f"text-[var({color})]" in summary[1].split()


# ---------------------------------------------------------------------------
# Collections: cover upload, form and import
# ---------------------------------------------------------------------------


@pytest.fixture
def collection(db) -> Collection:
    return Collection.objects.create(name="Best", slug="best", creator="me")


def _collection_edit_page(client, collection) -> str:
    url = reverse(
        "romcollections:collection_edit", args=[collection.creator, collection.slug]
    )
    return client.get(url).content.decode()


def test_cover_upload_keeps_the_form(client, collection):
    """The JSON answer must not replace the form, and Firefox has no ``event``."""
    form = _find(_collection_edit_page(client, collection), id="cover-upload-form")
    assert form["hx-swap"] == "none"
    assert form["@htmx:after-request"] == "handleUploadResponse($event)"


@needs_node
@pytest.mark.parametrize(
    ("body", "message"),
    [
        ('{"error": "File too large (max 10MB)"}', "File too large (max 10MB)"),
        ("<h1>Bad gateway</h1>", "Upload failed. Please try again."),
    ],
)
def test_cover_upload_shows_the_server_error(client, collection, body, message):
    section = _find(_collection_edit_page(client, collection), id="cover-section")
    code = f"""
        const section = ({section["x-data"]});
        let resets = 0;
        section.handleUploadResponse({{ detail: {{
            successful: false,
            elt: {{ reset: () => resets++ }},
            xhr: {{ responseText: body }},
        }} }});
        return [section.errorMessage, section.uploading, resets];
    """
    assert _run_js(code, body=body) == [message, False, 1]


def test_creator_is_required_on_create_and_read_only_on_edit(client, collection):
    html = client.get(reverse("romcollections:collection_create")).content.decode()
    creator = _find(html, id="creator")
    assert "required" in creator
    assert "readonly" not in creator

    creator = _find(_collection_edit_page(client, collection), id="creator")
    assert "readonly" in creator
    assert creator["value"] == "me"


@needs_node
@pytest.mark.django_db
def test_import_page_forgets_the_rejected_file_when_switching_to_url(client):
    html = client.get(reverse("romcollections:import_collection")).content.decode()
    root = next(
        attrs
        for _, attrs in _Elements(html).found
        if "validateFile" in attrs.get("x-data", "")
    )
    button = next(
        attrs
        for _, attrs in _Elements(html).found
        if "url" in attrs.get("@click", "").lower()
    )
    code = f"""
        const page = ({root["x-data"]});
        page.$refs = {{ fileInput: {{ value: 'bad.txt' }} }};
        page.file = {{ name: 'bad.txt', size: 1 }};
        page.validateFile();
        const rejected = page.fileError !== '';
        new Function('page', `with (page) {{ ${{click}} }}`)(page);
        return [rejected, page.mode, page.file, page.fileError, page.$refs.fileInput.value];
    """
    assert _run_js(code, click=button["@click"]) == [True, "url", None, "", ""]
    assert _find(html, id="file")["x-ref"] == "fileInput"


# ---------------------------------------------------------------------------
# Stylesheet
# ---------------------------------------------------------------------------


def _without_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)


def test_css_custom_properties_used_in_templates_are_defined():
    defined = set(re.findall(r"(--[\w-]+)\s*:", _without_comments(CSS)))
    undefined = {
        f"{path.relative_to(ROOT)}: {name}"
        for path in TEMPLATES
        for name in re.findall(r"var\((--[\w-]+)", path.read_text())
        if name not in defined
    }
    assert undefined == set()


def test_retro_classes_used_in_templates_are_defined():
    defined = set(re.findall(r"\.(retro-[\w-]+)", _without_comments(CSS)))
    undefined = {
        f"{path.relative_to(ROOT)}: {name}"
        for path in TEMPLATES
        for name in re.findall(r"(?<![\w-])(retro-[a-z][\w-]*\w)", path.read_text())
        if name not in defined
    }
    assert undefined == set()


@pytest.mark.parametrize("path", PAGE_TEMPLATES, ids=lambda path: path.name)
def test_page_templates_have_no_inline_styles_or_missing_plugins(path):
    """Only a progress bar's width, which is data, is set inline."""
    source = path.read_text()
    styles = re.findall(r'(?<![\w:-])style="([^"]*)"', source)
    assert [s for s in styles if not re.fullmatch(r"width: \{\{[^}]*\}\}%", s)] == []
    assert "x-collapse" not in source


def test_dark_theme_overrides_the_status_colors():
    """Colors tuned for the light panels are unreadable on the dark ones."""
    css = _without_comments(CSS)
    light = css[css.index(":root {") :].split("}", 1)[0]
    dark = css[css.index('[data-theme="dark"] {') :].split("}", 1)[0]
    for name in ("--color-warning", "--color-warning-bg", "--color-danger-bg"):
        assert f"{name}:" in light, name
        assert f"{name}:" in dark, name


# Dark theme contrast: the dark palette lightens the accent colors so they
# read as text on dark panels; surfaces filled with them must not keep light
# text. Each case: element, its background's selectors, its text's selectors
# and property, all in ascending order of the rules that would apply.
_BADGES = ("primary", "success", "purple", "teal", "danger", "gold", "warning")
_HEADERS = sorted(set(re.findall(r"\.retro-header-([a-z]+)\b", CSS)))
_TEXT_ON_FILLS = [
    ("sort button", [".retro-sort-btn", ".retro-sort-btn.active"], None, "color"),
    ("modal header", [".retro-modal-header"], [".retro-modal-title"], "color"),
    ("card header", [".retro-card-header"], None, "color"),
    ("collection header", [".retro-collection-header"], None, "color"),
    ("table header", [".retro-table-header"], [".retro-table-header th"], "color"),
    (
        "dropdown item",
        [".retro-dropdown-item", ".retro-dropdown-item:hover"],
        None,
        "color",
    ),
    (
        "teal card",
        [".retro-radio-card", ".retro-radio-card.selected-teal"],
        None,
        "color",
    ),
    ("filter count", [".retro-filter-badge"], None, "color"),
    *[
        (f"{b} badge", [".retro-badge", f".retro-badge-{b}"], None, "color")
        for b in _BADGES
    ],
    *[
        (f"{t} toast", [".retro-toast", f".retro-toast-{t}"], None, "color")
        for t in ("success", "error", "info")
    ],
    *[
        (
            f"{h} header",
            [f".retro-header-{h}"],
            [".retro-system-card-header h3", f".retro-header-{h} h3"],
            "color",
        )
        for h in _HEADERS
    ],
]
# Marks inside a control need 3:1 against its fill (WCAG non-text contrast).
_MARKS_ON_FILLS = [
    (
        "checkbox",
        [".retro-checkbox", ".retro-checkbox:checked"],
        [".retro-checkbox:checked::after"],
        "border",
    ),
    (
        "checkbox visual",
        [".retro-checkbox-visual", ".retro-checkbox-visual.checked"],
        [".retro-checkbox-visual.checked::after"],
        "border",
    ),
    (
        "radio",
        [".retro-radio", ".retro-radio:checked"],
        [".retro-radio:checked::after"],
        "background",
    ),
]


def _css_rules() -> list[tuple[list[str], dict[str, str]]]:
    """``(selectors, declarations)`` per rule in source order (@media unwrapped)."""
    rules = []
    css = _without_comments(CSS)
    for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        declarations = {}
        for declaration in body.split(";"):
            name, _, value = declaration.partition(":")
            if value.strip():
                # background-color and the background shorthand set the same color
                declarations[name.strip().removesuffix("-color")] = value.strip()
        rules.append(([s.strip() for s in selectors.split(",")], declarations))
    return rules


def _specificity(selector: str) -> tuple[int, int]:
    simple = re.sub(r"::[\w-]+", "", selector)
    return simple.count("#"), len(re.findall(r"\.[\w-]+|\[[^\]]*\]|:[\w-]+", simple))


def _dark_colors(rules, selectors: list[str], prop: str) -> list[str]:
    """The colors the winning dark-theme declaration of ``prop`` paints."""
    dark = '[data-theme="dark"]'
    variables = {}
    for rule_selectors, declarations in rules:
        if rule_selectors in ([":root"], [dark]):
            variables |= {k: v for k, v in declarations.items() if k.startswith("--")}
    declared = [
        (_specificity(selector), index, declarations[prop])
        for index, (rule_selectors, declarations) in enumerate(rules)
        for selector in rule_selectors
        if selector.removeprefix(f"{dark} ") in selectors and prop in declarations
    ]
    value = max(declared)[2] if declared else "var(--color-text)"
    while match := re.search(r"var\((--[\w-]+)\)", value):
        value = value.replace(match.group(0), variables[match.group(1)])
    value = value.replace("white", "#ffffff").replace("black", "#000000")
    colors = [
        c if len(c) == 7 else "#" + "".join(2 * d for d in c[1:])
        for c in re.findall(r"#[0-9a-fA-F]{3,6}\b", value)
    ]
    assert colors, (selectors, prop, value)
    return colors


def _contrast(first: str, second: str) -> float:
    def luminance(color: str) -> float:
        channels = [int(color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = [
            c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
            for c in channels
        ]
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    light, dark = sorted([luminance(first), luminance(second)], reverse=True)
    return (light + 0.05) / (dark + 0.05)


@pytest.mark.parametrize(
    ("fill", "ink", "prop", "minimum"),
    [pytest.param(*case, 4.5, id=name) for name, *case in _TEXT_ON_FILLS]
    + [pytest.param(*case, 3.0, id=name) for name, *case in _MARKS_ON_FILLS],
)
def test_dark_theme_fills_keep_their_text_readable(fill, ink, prop, minimum):
    rules = _css_rules()
    for background in _dark_colors(rules, fill, "background"):
        for foreground in _dark_colors(rules, ink or fill, prop):
            ratio = _contrast(background, foreground)
            assert ratio >= minimum, f"{foreground} on {background}: {ratio:.2f}:1"
