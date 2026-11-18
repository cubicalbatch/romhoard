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
from library.models import UploadJob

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


class _StartTags(HTMLParser):
    """Collect each start tag's attributes, entity-decoded like a browser."""

    def __init__(self):
        super().__init__()
        self.elements: list[dict[str, str]] = []

    def handle_starttag(self, tag, attrs):
        self.elements.append({name: value or "" for name, value in attrs})


def _elements(html: str) -> list[dict[str, str]]:
    parser = _StartTags()
    parser.feed(html)
    return parser.elements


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
    """The store (and so the send payload) gets the stored values unchanged."""
    device = _nasty_device(value)
    expected_store = {
        "type": "sftp",
        "host": f"host-{value}",
        "port": "2222",
        "user": f"user-{value}",
        "password": f"pw-{value}",
        "anonymous": False,
        "pathPrefix": f"/mnt/{value}",
    }
    expected_payload = {
        "transfer_type": "sftp",
        "transfer_host": f"host-{value}",
        "transfer_port": "2222",
        "transfer_user": f"user-{value}",
        "transfer_password": f"pw-{value}",
        "transfer_anonymous": False,
        "transfer_path_prefix": f"/mnt/{value}",
    }
    for page, html in _transfer_form_pages(client, device).items():
        root = _transfer_form_root(html)
        code = "\n".join(
            [
                f"const $el = {{ dataset: {json.dumps(_dataset(root))} }};",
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


@pytest.mark.django_db
def test_upload_resolver_keeps_filenames_out_of_alpine_expressions(client, tmp_path):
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
def test_upload_resolver_keys_assignments_by_exact_temp_path(client, tmp_path):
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
