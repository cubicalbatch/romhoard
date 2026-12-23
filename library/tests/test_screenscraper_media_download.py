"""ScreenScraper media downloads: no leaked credentials, no partial files, throttling.

Media URLs are ScreenScraper API calls (mediaJeu.php). ScreenScraper echoes
the app and account credentials into their query string; RomHoard stores them
without credentials and adds the current ones when downloading. They count
against the same quotas as any other request.
"""

import json
import os
from collections import Counter
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from library.lookup.base import LookupResult
from library.metadata.matcher import (
    apply_metadata_to_game,
    download_images_for_game,
    fetch_metadata_for_game,
    get_cached_metadata,
)
from library.metadata.screenscraper import (
    ScreenScraperClient,
    ScreenScraperRateLimited,
    clear_pause,
    get_pause,
    set_pause,
)
from library.models import Game, GameImage, MetadataJob, Setting, System
from library.tasks import run_metadata_job_for_game

ACCOUNT_USER = "hoard-user-7f3a"
ACCOUNT_PASSWORD = "s3cret-pass-91c2"
OLD_PASSWORD = "old-pass-5d1e"
DEV_PASSWORD = "dev-pass-e04b"
CREDENTIALS = {
    "SCREENSCRAPER_USER": ACCOUNT_USER,
    "SCREENSCRAPER_PASSWORD": ACCOUNT_PASSWORD,
}
SECRETS = (ACCOUNT_USER, ACCOUNT_PASSWORD, OLD_PASSWORD, DEV_PASSWORD)
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
SS_ID = 1931


def _media_url(media: str, password: str = ACCOUNT_PASSWORD) -> str:
    """A media URL as ScreenScraper returns it, credentials included."""
    return (
        "https://neoclone.screenscraper.fr/api2/mediaJeu.php?devid=romhoard-dev"
        f"&devpassword={DEV_PASSWORD}&softname=romhoard&ssid={ACCOUNT_USER}"
        f"&sspassword={password}&systemeid=1&jeuid={SS_ID}&media={media}"
    )


BOX_URL = _media_url("box-2D(us)")
SS_URL = _media_url("ss(us)")
CLEAN_BOX_URL = (
    "https://neoclone.screenscraper.fr/api2/mediaJeu.php"
    f"?softname=romhoard&systemeid=1&jeuid={SS_ID}&media=box-2D(us)"
)
IDENTIFIED = LookupResult(
    name="Sonic",
    region="",
    revision="",
    tags=[],
    source="screenscraper",
    confidence=1.0,
    raw_name="Sonic",
    screenscraper_id=SS_ID,
    match_type="crc32",
    matched_system_id=1,
)


class _Body:
    """Raw HTTP body serving `chunks`, then raising `error` if given."""

    def __init__(self, chunks, error=None):
        self._chunks = list(chunks)
        self._error = error

    def read(self, size=-1):
        if self._chunks:
            return self._chunks.pop(0)
        if self._error:
            raise self._error
        return b""

    def close(self):
        pass


def _response(
    status=200, chunks=(PNG,), error=None, url=BOX_URL, content_type="image/png"
):
    response = requests.Response()
    response.status_code = status
    response.url = url
    response.headers["Content-Type"] = content_type
    response.raw = _Body(chunks, error)
    return response


@pytest.fixture
def client():
    with patch.dict(os.environ, CREDENTIALS):
        yield ScreenScraperClient()


@pytest.fixture
def game(db, tmp_path):
    Setting.objects.create(key="metadata_image_path", value=str(tmp_path))
    system = System.objects.create(
        name="Media System",
        slug="media-system",
        extensions=[".bin"],
        folder_names=[],
        screenscraper_ids=[1],
    )
    return Game.objects.create(name="Sonic", system=system)


def _game_dir(game: Game, tmp_path: Path) -> Path:
    return tmp_path / game.system.slug / game.name


@pytest.mark.django_db
class TestCredentialRedaction:
    @pytest.mark.parametrize(
        "failure",
        [
            # requests puts the request path (with the query) in connection errors
            requests.ConnectionError(
                "HTTPSConnectionPool(host='neoclone.screenscraper.fr', port=443): "
                f"Max retries exceeded with url: {BOX_URL.split('.fr', 1)[1]}"
            ),
            # raise_for_status() puts the full URL in HTTP errors
            _response(status=404),
        ],
        ids=["connection-error", "http-404"],
    )
    def test_failed_download_logs_no_credentials(
        self, client, tmp_path, all_logs, failure
    ):
        side_effect = failure if isinstance(failure, Exception) else None
        with patch(
            "library.metadata.screenscraper.requests.Session.get",
            side_effect=side_effect,
            return_value=failure,
        ):
            assert client.download_image(BOX_URL, str(tmp_path / "box.tmp")) is None

        assert "mediaJeu.php" in all_logs.text
        assert "[REDACTED]" in all_logs.text
        for secret in SECRETS:
            assert secret not in all_logs.text


@pytest.mark.django_db
class TestNoPartialFiles:
    def _broken_stream(self, **kwargs):
        return _response(
            chunks=[PNG],
            error=requests.exceptions.ChunkedEncodingError("Connection broken"),
            **kwargs,
        )

    def test_download_image_removes_partial_file(self, client, tmp_path):
        save_path = tmp_path / "box-2D.tmp"
        with patch(
            "library.metadata.screenscraper.requests.Session.get",
            return_value=self._broken_stream(),
        ):
            assert client.download_image(BOX_URL, str(save_path)) is None

        assert not save_path.exists()

    def test_mid_stream_failure_leaves_no_temp_or_final_image(self, game, tmp_path):
        with (
            patch.dict(os.environ, CREDENTIALS),
            patch(
                "library.metadata.screenscraper.requests.Session.get",
                return_value=self._broken_stream(),
            ),
        ):
            count = download_images_for_game(game, [{"type": "box-2D", "url": BOX_URL}])

        assert count == 0
        assert list(_game_dir(game, tmp_path).iterdir()) == []
        assert not GameImage.objects.filter(game=game).exists()


@pytest.mark.django_db
class TestThrottling:
    @pytest.mark.parametrize(
        "status,reason",
        [
            (430, "daily_quota"),
            (429, "rate_limit"),
            (431, "failed_quota"),
            (401, "unavailable"),
            (423, "unavailable"),
        ],
    )
    def test_throttle_status_pauses_and_raises(self, client, tmp_path, status, reason):
        save_path = tmp_path / "box-2D.tmp"
        with patch(
            "library.metadata.screenscraper.requests.Session.get",
            return_value=_response(status=status, chunks=[b"quota exceeded"]),
        ):
            with pytest.raises(ScreenScraperRateLimited) as exc_info:
                client.download_image(BOX_URL, str(save_path))

        pause = get_pause()
        assert pause.reason == reason
        assert exc_info.value.retry_after == pause.until
        assert not save_path.exists()

    def test_active_pause_makes_no_request(self, client, tmp_path):
        until = set_pause("daily_quota")

        with patch("library.metadata.screenscraper.requests.Session.get") as mock_get:
            with pytest.raises(ScreenScraperRateLimited) as exc_info:
                client.download_image(BOX_URL, str(tmp_path / "box-2D.tmp"))

        mock_get.assert_not_called()
        assert exc_info.value.retry_after == until

    def test_throttle_mid_game_keeps_earlier_images_and_no_temp(self, game, tmp_path):
        responses = [_response(), _response(status=430, url=SS_URL)]
        media = [{"type": "box-2D", "url": BOX_URL}, {"type": "ss", "url": SS_URL}]

        with (
            patch.dict(os.environ, CREDENTIALS),
            patch("library.metadata.screenscraper.requests.Session.get", side_effect=responses),
        ):
            with pytest.raises(ScreenScraperRateLimited):
                download_images_for_game(game, media)

        files = sorted(p.name for p in _game_dir(game, tmp_path).iterdir())
        assert files == ["box-2D.png"]
        assert list(game.images.values_list("image_type", flat=True)) == ["cover"]


def _context():
    context = MagicMock()
    context.should_abort.return_value = False
    return context


class _FakeScreenScraper:
    """Routes ScreenScraper GETs: jeuInfos JSON, media images or throttling.

    While `throttling`, the first media download succeeds and later ones get
    a 430 (the media order in the jeuInfos result is not fixed).
    """

    def __init__(self):
        self.throttling = True
        self.downloaded: Counter[str] = Counter()

    def __call__(self, url, timeout=None, stream=False):
        if "jeuInfos.php" in url:
            response = MagicMock(status_code=200)
            response.json.return_value = {
                "response": {
                    "jeu": {
                        "id": str(SS_ID),
                        "noms": [{"region": "wor", "text": "Sonic"}],
                        "medias": [
                            {"type": "box-2D", "region": "us", "url": BOX_URL},
                            {"type": "ss", "region": "us", "url": SS_URL},
                        ],
                    }
                }
            }
            return response
        if self.throttling and self.downloaded:
            return _response(status=430, url=url)
        self.downloaded[url.rsplit("media=", 1)[1].split("(")[0]] += 1
        return _response(url=url)


@pytest.mark.django_db
def test_rescheduled_job_downloads_images_it_missed(game, tmp_path):
    """A throttled image download after metadata was applied must not be lost.

    The job reschedules itself; its rerun fetches the game again by the
    ScreenScraper ID the first run stored and downloads the missing image.
    """
    job = MetadataJob.objects.create(task_id="1", game=game)
    scraper = _FakeScreenScraper()

    with (
        patch.dict(os.environ, CREDENTIALS),
        patch("library.metadata.screenscraper.requests.Session.get", side_effect=scraper),
        patch("library.metadata.matcher._identify_game", return_value=IDENTIFIED),
        patch("library.tasks.enqueue_job") as enqueue,
    ):
        first = run_metadata_job_for_game.func(_context(), job.pk)

        assert first["status"] == "rescheduled"
        assert get_pause().reason == "daily_quota"
        enqueue.assert_called_once()
        job.refresh_from_db()
        assert job.status == MetadataJob.STATUS_PENDING
        game.refresh_from_db()
        assert game.metadata_updated_at is not None
        game_dir = _game_dir(game, tmp_path)
        # The image downloaded before the 430 is kept; no .tmp, no partial image.
        files = {p.name for p in game_dir.iterdir()}
        assert files in (
            {"box-2D.png", "metadata.json"},
            {"ss.png", "metadata.json"},
        )
        assert game.images.count() == 1

        # The pause expires and the rescheduled task runs.
        clear_pause()
        scraper.throttling = False
        second = run_metadata_job_for_game.func(_context(), job.pk)

    assert second == {"matched": True, "images": 1}
    job.refresh_from_db()
    assert job.status == MetadataJob.STATUS_COMPLETED
    assert sorted(p.name for p in game_dir.iterdir()) == [
        "box-2D.png",
        "metadata.json",
        "ss.png",
    ]
    assert sorted(game.images.values_list("image_type", flat=True)) == [
        "cover",
        "screenshot",
    ]
    # Each image was downloaded exactly once across both runs.
    assert scraper.downloaded == {"box-2D": 1, "ss": 1}


def _query(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query)


def _write_cache(game: Game, tmp_path: Path, media_url: str) -> Path:
    cache = _game_dir(game, tmp_path) / "metadata.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(
        json.dumps(
            {
                "id": str(SS_ID),
                "name": "Sonic",
                "media": [{"type": "box-2D", "url": media_url}],
            }
        )
    )
    return cache


@pytest.mark.django_db
class TestCredentialsAtRest:
    def test_saved_cache_has_no_credentials(self, game, tmp_path):
        with (
            patch.dict(os.environ, CREDENTIALS),
            patch(
                "library.metadata.screenscraper.requests.Session.get",
                side_effect=_FakeScreenScraper(),
            ),
            patch("library.metadata.matcher._identify_game", return_value=IDENTIFIED),
        ):
            metadata = fetch_metadata_for_game(game)
        assert apply_metadata_to_game(game, metadata)  # writes metadata.json

        cache = (_game_dir(game, tmp_path) / "metadata.json").read_text()
        for secret in SECRETS:
            assert secret not in cache
            assert secret not in json.dumps(metadata)
        urls = {media["type"]: media["url"] for media in metadata["media"]}
        assert urls["box-2D"] == CLEAN_BOX_URL

    def test_url_from_stripped_cache_downloads_with_current_credentials(
        self, client, game, tmp_path
    ):
        _write_cache(game, tmp_path, CLEAN_BOX_URL)
        cached = get_cached_metadata(game)

        with patch(
            "library.metadata.screenscraper.requests.Session.get", return_value=_response()
        ) as mock_get:
            assert download_images_for_game(game, cached["media"]) == 1

        query = _query(mock_get.call_args.args[0])
        assert query["devid"] == [client.devid]
        assert query["devpassword"] == [client.devpassword]
        assert query["ssid"] == [ACCOUNT_USER]
        assert query["sspassword"] == [ACCOUNT_PASSWORD]
        assert query["jeuid"] == [str(SS_ID)]
        assert query["media"] == ["box-2D(us)"]

    def test_stale_credentials_in_url_are_replaced_by_current_ones(
        self, client, tmp_path
    ):
        """A URL carrying an old password still downloads after a password change."""
        stale = _media_url("box-2D(us)", password=OLD_PASSWORD)

        with patch(
            "library.metadata.screenscraper.requests.Session.get", return_value=_response()
        ) as mock_get:
            assert client.download_image(stale, str(tmp_path / "box.tmp")) == ".png"

        query = _query(mock_get.call_args.args[0])
        assert query["sspassword"] == [ACCOUNT_PASSWORD]
        assert query["ssid"] == [ACCOUNT_USER]

    def test_old_cache_with_credentials_is_rewritten_clean_on_read(
        self, game, tmp_path
    ):
        cache = _write_cache(game, tmp_path, BOX_URL)

        cached = get_cached_metadata(game)

        assert cached["media"][0]["url"] == CLEAN_BOX_URL
        on_disk = cache.read_text()
        for secret in SECRETS:
            assert secret not in on_disk
        assert json.loads(on_disk) == cached

    def test_non_screenscraper_url_gets_no_credentials(self, client, tmp_path):
        url = "https://images.example.invalid/box.png?size=large"

        with patch(
            "library.metadata.screenscraper.requests.Session.get",
            return_value=_response(url=url),
        ) as mock_get:
            assert client.download_image(url, str(tmp_path / "box.tmp")) == ".png"

        assert mock_get.call_args.args[0] == url


@pytest.mark.django_db
class TestNonImageResponses:
    @pytest.mark.parametrize(
        "content_type", ["text/html; charset=utf-8", "text/plain", ""]
    )
    def test_non_image_body_is_a_failed_image(
        self, client, tmp_path, all_logs, content_type
    ):
        save_path = tmp_path / "box-2D.tmp"
        with patch(
            "library.metadata.screenscraper.requests.Session.get",
            return_value=_response(chunks=[b"NOMEDIA"], content_type=content_type),
        ):
            assert client.download_image(BOX_URL, str(save_path)) is None

        assert not save_path.exists()
        assert "Failed to download image" in all_logs.text
        assert "[REDACTED]" in all_logs.text
        for secret in SECRETS:
            assert secret not in all_logs.text

    def test_nomedia_body_leaves_no_image_for_the_game(self, game, tmp_path):
        with (
            patch.dict(os.environ, CREDENTIALS),
            patch(
                "library.metadata.screenscraper.requests.Session.get",
                return_value=_response(chunks=[b"NOMEDIA"], content_type="text/html"),
            ),
        ):
            count = download_images_for_game(game, [{"type": "box-2D", "url": BOX_URL}])

        assert count == 0
        assert list(_game_dir(game, tmp_path).iterdir()) == []
        assert not game.images.exists()


@pytest.mark.django_db
class TestStage3AMediaDownloadGuards:
    """Test-first regressions for streaming socket close, size cap & 0-byte rejection."""

    def test_throttle_closes_streaming_response(self, client, tmp_path):
        """_get() must close the response before raising ScreenScraperRateLimited."""
        resp = MagicMock()
        resp.status_code = 429
        with (
            patch("library.metadata.screenscraper.requests.Session.get", return_value=resp),
            patch("library.metadata.screenscraper.requests.Session.get", return_value=resp),
        ):
            with pytest.raises(ScreenScraperRateLimited):
                client.download_image(BOX_URL, str(tmp_path / "box.tmp"))
        resp.close.assert_called_once()

    def test_download_image_rejects_oversized_content_length(self, client, tmp_path):
        """Content-Length above MAX_IMAGE_BYTES is rejected before saving."""
        resp = _response(chunks=[PNG])
        resp.headers["Content-Length"] = str(30 * 1024 * 1024)
        save_path = tmp_path / "huge.tmp"
        with (
            patch("library.metadata.screenscraper.requests.Session.get", return_value=resp),
            patch("library.metadata.screenscraper.requests.Session.get", return_value=resp),
        ):
            assert client.download_image(BOX_URL, str(save_path)) is None
        assert not save_path.exists()

    def test_download_image_rejects_oversized_stream_without_content_length(
        self, client, tmp_path
    ):
        """Streamed bytes exceeding MAX_IMAGE_BYTES abort and leave no file."""
        from library.metadata import screenscraper as ss_mod

        resp = _response(chunks=[b"x" * 64, b"y" * 64])
        save_path = tmp_path / "stream_huge.tmp"
        with (
            patch.object(ss_mod, "MAX_IMAGE_BYTES", 100),
            patch("library.metadata.screenscraper.requests.Session.get", return_value=resp),
            patch("library.metadata.screenscraper.requests.Session.get", return_value=resp),
        ):
            assert client.download_image(BOX_URL, str(save_path)) is None
        assert not save_path.exists()

    def test_download_image_rejects_zero_byte_body(self, client, tmp_path):
        """0-byte image bodies are rejected and leave no 0-byte file on disk."""
        resp = _response(chunks=[b""])
        save_path = tmp_path / "empty.tmp"
        with (
            patch("library.metadata.screenscraper.requests.Session.get", return_value=resp),
            patch("library.metadata.screenscraper.requests.Session.get", return_value=resp),
        ):
            assert client.download_image(BOX_URL, str(save_path)) is None
        assert not save_path.exists()
