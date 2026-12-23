"""Stored strings reach Alpine exactly as stored.

User-typed values (device credentials, upload filenames) must never be spliced
into an Alpine expression: a ``'`` ends the JS string and breaks the whole
expression, and a ``\\`` is swallowed as an escape. These tests parse the
rendered HTML the way a browser does (attribute entities decoded) and evaluate
the Alpine expressions against the real stores with Node.
"""

import json
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest
from django.urls import reverse

from devices.models import Device
from library.models import Game, Setting, System, UploadJob

EVAL_SCRIPT = Path(__file__).parent / "js" / "alpine_eval.cjs"
needs_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="Node.js is not installed"
)

# Each breaks naive '{{ value }}' interpolation into a JS string differently.
NASTY_VALUES = [
    "pa'ss",
    "ab\\cd",
    'say "hi"',
    "</script><script>alert(1)</script>",
    "&amp; & <b>",
]


class _Page(HTMLParser):
    """Collect start tags' attributes (entity-decoded) and inline scripts."""

    def __init__(self):
        super().__init__()
        self.elements: list[dict[str, str]] = []
        self.scripts: list[str] = []
        self._in_script = False

    def handle_starttag(self, tag, attrs):
        self.elements.append({name: value or "" for name, value in attrs})
        self._in_script = tag == "script"

    def handle_endtag(self, tag):
        self._in_script = False

    def handle_data(self, data):
        if self._in_script:
            self.scripts.append(data)


def _parse(html: str) -> _Page:
    page = _Page()
    page.feed(html)
    page.close()
    return page


def _elements(html: str) -> list[dict[str, str]]:
    return _parse(html).elements


def _alpine_expressions(element: dict[str, str]) -> dict[str, str]:
    """Attributes whose values Alpine evaluates as JavaScript."""
    return {
        name: value
        for name, value in element.items()
        if name.startswith(("x-", "@", ":"))
    }


def _dataset(element: dict[str, str]) -> dict[str, str]:
    """The element's ``dataset`` as the browser exposes it."""

    def camel(name: str) -> str:
        head, *rest = name.split("-")
        return head + "".join(part.capitalize() for part in rest)

    return {
        camel(name.removeprefix("data-")): value
        for name, value in element.items()
        if name.startswith("data-")
    }


def _run_alpine(code: str):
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


def _run_async(code: str, **values):
    """Run an async JS function body with ``values`` as JSON constants."""
    constants = "".join(
        f"const {name} = {json.dumps(value)};\n" for name, value in values.items()
    )
    result = subprocess.run(
        ["node", "--input-type=module", "-"],
        input=(
            f"const main = async () => {{\n{constants}{code}\n}};\n"
            "process.stdout.write(JSON.stringify(await main()));"
        ),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _nasty_device(value: str) -> Device:
    return Device.objects.create(
        name="Handheld",
        slug="handheld",
        transfer_type=Device.TRANSFER_SFTP,
        transfer_host=f"host-{value}",
        transfer_port=2222,
        transfer_user=f"user-{value}",
        transfer_password=f"pw-{value}",
        transfer_path_prefix=f"/mnt/{value}",
    )


def _transfer_form_pages(client, device: Device) -> dict[str, str]:
    """Pages that render the transfer form: the send modal partial and device edit."""
    urls = {
        "send modal": reverse(
            "devices:device_transfer_config", kwargs={"device_id": device.pk}
        ),
        "device edit": reverse("devices:device_edit", kwargs={"slug": device.slug}),
    }
    pages = {}
    for page, url in urls.items():
        response = client.get(url)
        assert response.status_code == 200
        pages[page] = response.content.decode()
    return pages


def _transfer_form_root(html: str) -> dict[str, str]:
    return next(
        element
        for element in _elements(html)
        if "$store.transferConfig" in element.get("x-init", "")
    )


@pytest.mark.django_db
@pytest.mark.parametrize("value", NASTY_VALUES)
def test_transfer_form_keeps_device_strings_out_of_alpine_expressions(client, value):
    device = _nasty_device(value)
    for page, html in _transfer_form_pages(client, device).items():
        for element in _elements(html):
            for name, expression in _alpine_expressions(element).items():
                assert value not in expression, f"{page}: {name}={expression!r}"


@needs_node
@pytest.mark.django_db
@pytest.mark.parametrize("value", NASTY_VALUES)
def test_transfer_form_fills_store_with_exact_device_values(client, value):
    """The store gets non-secret values unchanged and never receives cleartext passwords."""
    device = _nasty_device(value)
    expected_store = {
        "type": "sftp",
        "host": f"host-{value}",
        "port": "2222",
        "user": f"user-{value}",
        "password": "",
        "anonymous": False,
        "pathPrefix": f"/mnt/{value}",
    }
    expected_payload = {
        "transfer_type": "sftp",
        "transfer_host": f"host-{value}",
        "transfer_port": "2222",
        "transfer_user": f"user-{value}",
        "transfer_password": "",
        "transfer_anonymous": False,
        "transfer_path_prefix": f"/mnt/{value}",
    }
    for page, html in _transfer_form_pages(client, device).items():
        assert f"pw-{value}" not in html, f"{page}: cleartext password leaked in HTML"
        root = _transfer_form_root(html)
        dataset = _dataset(root)
        assert dataset.get("hasPassword") == "true", page
        assert dataset.get("password") == "", page
        code = "\n".join(
            [
                f"const $el = {{ dataset: {json.dumps(dataset)} }};",
                root["x-init"],
                "const s = $store.transferConfig;",
                "return {",
                "  store: { type: s.type, host: s.host, port: String(s.port),",
                "           user: s.user, password: s.password,",
                "           anonymous: s.anonymous, pathPrefix: s.pathPrefix },",
                f"  payload: s.getPayload({json.dumps(str(device.pk))}),",
                "};",
            ]
        )
        result = _run_alpine(code)
        assert result["store"] == expected_store, page
        result["payload"]["transfer_port"] = str(result["payload"]["transfer_port"])
        assert result["payload"] == expected_payload, page


@needs_node
@pytest.mark.django_db
def test_transfer_form_loads_anonymous_ftp_device(client):
    device = Device.objects.create(
        name="Anon",
        slug="anon",
        transfer_type=Device.TRANSFER_FTP,
        transfer_host="10.0.0.2",
        transfer_anonymous=True,
    )
    html = client.get(
        reverse("devices:device_transfer_config", kwargs={"device_id": device.pk})
    ).content.decode()
    root = _transfer_form_root(html)
    code = "\n".join(
        [
            f"const $el = {{ dataset: {json.dumps(_dataset(root))} }};",
            root["x-init"],
            "const s = $store.transferConfig;",
            "return { type: s.type, anonymous: s.anonymous, port: s.port, user: s.user };",
        ]
    )
    assert _run_alpine(code) == {
        "type": "ftp",
        "anonymous": True,
        "port": "",
        "user": "",
    }


@needs_node
def test_send_payload_only_carries_settings_loaded_for_that_device():
    """A send never posts the store's defaults or another device's settings.

    The modal fills the store when the device's transfer form loads; until it
    has, posting the store would overwrite the device with defaults
    (``type: 'ftp'``, empty path prefix).
    """
    code = """
        const s = $store.transferConfig;
        const before = s.getPayload('7');
        s.load({ deviceId: '7', type: 'sftp', host: 'h', port: '22', user: 'u',
                 password: 'p', anonymous: 'false', pathPrefix: '/mnt' });
        return { before, loaded: s.getPayload('7'), other: s.getPayload('8') };
    """
    result = _run_alpine(code)
    assert result["before"] == {}
    assert result["other"] == {}
    assert result["loaded"] == {
        "transfer_type": "sftp",
        "transfer_host": "h",
        "transfer_port": "22",
        "transfer_user": "u",
        "transfer_password": "p",
        "transfer_anonymous": False,
        "transfer_path_prefix": "/mnt",
    }


@pytest.fixture
def resolver_system(db) -> System:
    """A system the test uploads may be assigned to (only accepting ones are offered)."""
    return System.objects.create(
        slug="nes", name="NES", extensions=[".bin", ".zip"], folder_names=["nes"]
    )


@pytest.mark.django_db
def test_upload_resolver_keeps_filenames_out_of_alpine_expressions(
    client, tmp_path, resolver_system
):
    rom = tmp_path / "Kirby's Adventure (USA) \\ v1.zip"
    job = UploadJob.objects.create(
        status=UploadJob.STATUS_AWAITING_INPUT,
        unidentified_files=[{"temp_path": str(rom), "filename": rom.name}],
    )
    html = client.get(reverse("library:upload_status", args=[job.pk])).content.decode()
    for element in _elements(html):
        for name, expression in _alpine_expressions(element).items():
            assert str(rom) not in expression, f"{name}={expression!r}"


@needs_node
@pytest.mark.django_db
def test_upload_resolver_keys_assignments_by_exact_temp_path(
    client, tmp_path, resolver_system
):
    """ROM names often contain apostrophes; the resolver must post the real path."""
    rom = tmp_path / "Kirby's Adventure (USA) \\ v1.zip"
    job = UploadJob.objects.create(
        status=UploadJob.STATUS_AWAITING_INPUT,
        unidentified_files=[{"temp_path": str(rom), "filename": rom.name}],
    )
    html = client.get(reverse("library:upload_status", args=[job.pk])).content.decode()
    select = next(e for e in _elements(html) if "assignments" in e.get("x-model", ""))
    code = f"const assignments = {{}}; {select['x-model']} = 'nes'; return Object.keys(assignments);"
    assert _run_alpine(code) == [str(rom)]


# ---------------------------------------------------------------------------
# Settings page: ScreenScraper username
# ---------------------------------------------------------------------------


@pytest.fixture
def settings_html(client, settings, tmp_path):
    """Render the settings page for a stored ScreenScraper username."""
    settings.IMAGE_STORAGE_PATH = str(tmp_path / "metadata")

    def render(username: str) -> str:
        Setting.set("screenscraper_username", username)
        Setting.set("screenscraper_password", "secret")
        response = client.get(reverse("library:metadata"))
        assert response.status_code == 200
        return response.content.decode()

    return render


@pytest.mark.django_db
@pytest.mark.parametrize("value", NASTY_VALUES)
def test_settings_page_keeps_username_out_of_alpine_expressions(settings_html, value):
    page = _parse(settings_html(value))
    for element in page.elements:
        for name, expression in _alpine_expressions(element).items():
            assert value not in expression, f"{name}={expression!r}"
    assert not any("alert(1)" in script for script in page.scripts)


@needs_node
@pytest.mark.django_db
@pytest.mark.parametrize("value", NASTY_VALUES)
def test_settings_page_prefills_exact_username(settings_html, value):
    form = next(
        e for e in _elements(settings_html(value)) if "username:" in e.get("x-data", "")
    )
    code = f"""
        const $el = {{ dataset }};
        const state = ({form["x-data"]});
        new Function('$el', 'state', `with (state) {{ ${{init}} }}`)($el, state);
        return state.username;
    """
    assert _run_async(code, dataset=_dataset(form), init=form["x-init"]) == value


# ---------------------------------------------------------------------------
# Merge search: game names
# ---------------------------------------------------------------------------


@needs_node
@pytest.mark.django_db
@pytest.mark.parametrize("value", NASTY_VALUES)
def test_merge_search_passes_exact_game_name(client, value):
    system = System.objects.create(
        name="NES", slug="nes", extensions=[".nes"], folder_names=[]
    )
    game = Game.objects.create(name="Source", system=system)
    target = Game.objects.create(name=f"Target {value}", system=system)
    html = client.get(
        reverse("library:game_merge_search", args=[game.pk]), {"q": "Target"}
    ).content.decode()
    row = next(e for e in _elements(html) if "selectMergeTarget" in e.get("@click", ""))
    code = f"const selectMergeTarget = (...args) => args; return {row['@click']};"
    assert _run_async(code) == [target.pk, target.name]


# ---------------------------------------------------------------------------
# Upload resolver: assigning systems to unidentified files
# ---------------------------------------------------------------------------


def _resolver_html(client, *paths: str) -> str:
    job = UploadJob.objects.create(
        status=UploadJob.STATUS_AWAITING_INPUT,
        unidentified_files=[
            {"temp_path": path, "filename": Path(path).name} for path in paths
        ],
    )
    return client.get(reverse("library:upload_status", args=[job.pk])).content.decode()


def _resolve(html: str, response: str, assign: dict[str, str] | None = None) -> dict:
    """Submit the resolver against a fake server answering with ``response`` (JS)."""
    resolver = next(
        e for e in _elements(html) if "submitResolutions" in e.get("x-data", "")
    )
    code = f"""
        const sent = [], reloads = [];
        globalThis.RomHoard = {{ getCsrfToken: () => 'token' }};
        globalThis.htmx = {{ ajax: (...args) => reloads.push(args) }};
        globalThis.fetch = async (url, options) => {{
            sent.push(JSON.parse(options.body).assignments);
            return {response};
        }};
        const resolver = ({resolver["x-data"]});
        const unassigned = resolver.unassignedCount;
        Object.assign(resolver.assignments, assign);
        await resolver.submitResolutions();
        return {{
            unassigned, sent, reloads: reloads.length,
            error: resolver.errorMessage, submitting: resolver.submitting,
        }};
    """
    return _run_async(code, assign=assign or {})


@needs_node
@pytest.mark.django_db
def test_upload_resolver_sends_skip_for_unassigned_files(client, resolver_system):
    """The server rejects a request that leaves a file out, so every file is sent."""
    kirby, other = "/tmp/up/Kirby's Adventure \\ v1.zip", "/tmp/up/other.bin"
    result = _resolve(
        _resolver_html(client, kirby, other), "{ ok: true }", {kirby: "nes"}
    )
    assert result["unassigned"] == 2
    assert result["sent"] == [{kirby: "nes", other: "skip"}]
    assert result["reloads"] == 1
    assert result["error"] == ""


@needs_node
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("response", "message"),
    [
        (
            "{ ok: false, status: 400, json: async () => ({ error: 'Unknown system' }) }",
            "Unknown system",
        ),
        (
            "{ ok: false, status: 502, json: async () => { throw new SyntaxError('<') } }",
            "Server error (502)",
        ),
    ],
)
def test_upload_resolver_shows_server_errors_and_stays_usable(
    client, response, message, resolver_system
):
    html = _resolver_html(client, "/tmp/up/a.bin")
    result = _resolve(html, response)
    assert result["error"] == message
    assert result["submitting"] is False
    assert result["reloads"] == 0
    assert any(e.get("x-text") == "errorMessage" for e in _elements(html))


# ---------------------------------------------------------------------------
# Upload page: progress panel
# ---------------------------------------------------------------------------


@pytest.fixture
def upload_page(client, tmp_path) -> _Page:
    Setting.set("library_root", str(tmp_path))
    return _parse(client.get(reverse("library:upload")).content.decode())


@pytest.mark.django_db
def test_upload_progress_renders_file_names_as_text(upload_page):
    """An uploaded file name must never be parsed as HTML."""
    assert not any(".innerHTML" in script for script in upload_page.scripts)
    assert any(e.get("x-text") == "currentFileName" for e in upload_page.elements)


UPLOAD_HARNESS = """
    globalThis.RomHoard = { getCsrfToken: () => 'token' };
    const closed = [], polled = [], alerts = [], requests = [];
    globalThis.Alpine = { store: () => ({
        open() {}, lock() {}, close: id => closed.push(id),
    }) };
    globalThis.htmx = { ajax: (...args) => polled.push(args[1]) };
    globalThis.alert = message => alerts.push(message);
    globalThis.fetch = async url => {
        requests.push(url);
        return url.endsWith('/finalize/') ? responses.finalize : responses.start;
    };
    const ok = data => ({ ok: true, status: 200, json: async () => data });
    const responses = { start: ok({ job_id: 7 }), finalize: ok({ status: 'processing' }) };
    const manager = new Function(`${script}; return uploadManager();`)();
    manager.files = [{ name: 'a.nes', size: 10, file: {} }];
"""


def _run_upload(page: _Page, code: str) -> dict:
    script = next(s for s in page.scripts if "function uploadManager" in s)
    return _run_async(UPLOAD_HARNESS + code, script=script)


@needs_node
@pytest.mark.django_db
def test_cancelled_upload_can_be_restarted(upload_page):
    """Cancelling used to leave ``uploading`` set, disabling Upload for good."""
    result = _run_upload(
        upload_page,
        """
        manager.uploadFileWithProgress = async () => {
            manager.cancelUpload();
            throw new Error('Upload cancelled');
        };
        await manager.startUpload();
        return { uploading: manager.uploading, closed, polled, alerts, requests };
        """,
    )
    assert result["uploading"] is False
    assert result["closed"] == ["upload-progress"]
    assert result["polled"] == result["alerts"] == []
    assert not any("finalize" in url for url in result["requests"])


@needs_node
@pytest.mark.django_db
def test_finished_upload_polls_the_job(upload_page):
    result = _run_upload(
        upload_page,
        """
        manager.uploadFileWithProgress = async () => {};
        await manager.startUpload();
        return { uploading: manager.uploading, closed, polled, alerts };
        """,
    )
    assert result == {
        "uploading": False,
        "closed": [],
        "polled": ["/upload/7/status/"],
        "alerts": [],
    }


@needs_node
@pytest.mark.django_db
@pytest.mark.parametrize("step", ["start", "finalize"])
def test_failed_upload_request_is_reported(upload_page, step):
    """A non-JSON error page must not surface as a JSON parser message."""
    result = _run_upload(
        upload_page,
        f"""
        responses.{step} = {{
            ok: false, status: 502, json: async () => {{ throw new SyntaxError('<') }},
        }};
        manager.uploadFileWithProgress = async () => {{}};
        await manager.startUpload();
        return {{ uploading: manager.uploading, closed, polled, alerts }};
        """,
    )
    assert result == {
        "uploading": False,
        "closed": ["upload-progress"],
        "polled": [],
        "alerts": ["Upload failed: Server error (502)"],
    }
