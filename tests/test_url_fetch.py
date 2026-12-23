"""Tests for URL fetch utility."""

import pytest
from unittest.mock import MagicMock, patch

import httpx

from romhoard.url_fetch import (
    URLFetchError,
    fetch_json_from_url,
    fetch_zip_from_url,
    validate_url,
    MAX_JSON_SIZE_BYTES,
    MAX_ZIP_SIZE_BYTES,
)


class TestValidateUrl:
    """Tests for URL validation."""

    def test_accepts_http_url(self):
        """Test that http URLs are accepted."""
        url = validate_url("http://example.com/data.json")
        assert url == "http://example.com/data.json"

    def test_accepts_https_url(self):
        """Test that https URLs are accepted."""
        url = validate_url("https://example.com/data.json")
        assert url == "https://example.com/data.json"

    def test_rejects_empty_url(self):
        """Test that empty URLs are rejected."""
        with pytest.raises(URLFetchError, match="URL is required"):
            validate_url("")

    def test_rejects_whitespace_url(self):
        """Test that whitespace-only URLs are rejected."""
        with pytest.raises(URLFetchError, match="URL is required"):
            validate_url("   ")

    def test_rejects_file_scheme(self):
        """Test that file:// URLs are rejected."""
        with pytest.raises(URLFetchError, match="http or https"):
            validate_url("file:///etc/passwd")

    def test_rejects_ftp_scheme(self):
        """Test that ftp:// URLs are rejected."""
        with pytest.raises(URLFetchError, match="http or https"):
            validate_url("ftp://example.com/data.json")

    def test_rejects_missing_hostname(self):
        """Test that URLs without hostnames are rejected."""
        with pytest.raises(URLFetchError, match="hostname"):
            validate_url("http:///path/to/file")

    def test_strips_whitespace(self):
        """Test that leading/trailing whitespace is stripped."""
        url = validate_url("  https://example.com/data.json  ")
        assert url == "https://example.com/data.json"

    @pytest.mark.parametrize(
        "url",
        [
            "https://example.com:bad/file",
            "https://example.com:65536/file",
            "https://user@/file",
        ],
    )
    def test_rejects_malformed_authority(self, url):
        with pytest.raises(URLFetchError):
            validate_url(url)


class TestFetchJsonFromUrl:
    """Tests for fetching JSON from URLs."""

    def test_fetches_valid_json(self):
        """Test successful JSON fetch."""
        mock_response = MagicMock()
        mock_response.headers = {"content-type": "application/json"}
        mock_response.content = b'{"key": "value"}'
        mock_response.iter_bytes.return_value = [mock_response.content]
        mock_response.raise_for_status = MagicMock()

        with patch("romhoard.url_fetch.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.stream.return_value.__enter__.return_value = mock_response
            result = fetch_json_from_url("https://example.com/data.json")

        assert result == {"key": "value"}

    def test_rejects_html_response(self):
        """Test that HTML responses are rejected."""
        mock_response = MagicMock()
        mock_response.headers = {"content-type": "text/html; charset=utf-8"}
        mock_response.content = b"<html></html>"
        mock_response.iter_bytes.return_value = [mock_response.content]
        mock_response.raise_for_status = MagicMock()

        with patch("romhoard.url_fetch.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.stream.return_value.__enter__.return_value = mock_response
            with pytest.raises(URLFetchError, match="HTML instead of JSON"):
                fetch_json_from_url("https://example.com/page.html")

    def test_rejects_oversized_content_by_header(self):
        """Test that oversized content is rejected via content-length header."""
        mock_response = MagicMock()
        mock_response.headers = {"content-length": str(MAX_JSON_SIZE_BYTES + 1)}
        mock_response.iter_bytes.return_value = [mock_response.content]
        mock_response.raise_for_status = MagicMock()

        with patch("romhoard.url_fetch.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.stream.return_value.__enter__.return_value = mock_response
            with pytest.raises(URLFetchError, match="too large"):
                fetch_json_from_url("https://example.com/large.json")

    def test_rejects_oversized_content_by_actual_size(self):
        """Test that oversized content is rejected after download."""
        mock_response = MagicMock()
        mock_response.headers = {}  # No content-length header
        mock_response.content = b"x" * (MAX_JSON_SIZE_BYTES + 1)
        mock_response.iter_bytes.return_value = [mock_response.content]
        mock_response.raise_for_status = MagicMock()

        with patch("romhoard.url_fetch.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.stream.return_value.__enter__.return_value = mock_response
            with pytest.raises(URLFetchError, match="too large"):
                fetch_json_from_url("https://example.com/large.json")

    def test_handles_invalid_json(self):
        """Test that invalid JSON is rejected."""
        mock_response = MagicMock()
        mock_response.headers = {"content-type": "application/json"}
        mock_response.content = b"not valid json"
        mock_response.iter_bytes.return_value = [mock_response.content]
        mock_response.raise_for_status = MagicMock()

        with patch("romhoard.url_fetch.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.stream.return_value.__enter__.return_value = mock_response
            with pytest.raises(URLFetchError, match="Invalid JSON"):
                fetch_json_from_url("https://example.com/invalid.json")

    def test_handles_timeout(self):
        """Test that timeouts are handled."""
        with patch("romhoard.url_fetch.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.stream.side_effect = (
                httpx.TimeoutException("Connection timed out")
            )
            with pytest.raises(URLFetchError, match="timed out"):
                fetch_json_from_url("https://example.com/slow.json")

    def test_handles_too_many_redirects(self):
        """Test that too many redirects are handled."""
        with patch("romhoard.url_fetch.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.stream.side_effect = (
                httpx.TooManyRedirects("Exceeded max redirects")
            )
            with pytest.raises(URLFetchError, match="redirects"):
                fetch_json_from_url("https://example.com/loop.json")

    def test_handles_http_errors(self):
        """Test that HTTP errors are handled."""
        mock_response = MagicMock()
        mock_response.status_code = 404

        with patch("romhoard.url_fetch.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.stream.side_effect = (
                httpx.HTTPStatusError("Not found", request=None, response=mock_response)
            )
            with pytest.raises(URLFetchError, match="HTTP error 404"):
                fetch_json_from_url("https://example.com/missing.json")

    def test_handles_connection_errors(self):
        """Test that connection errors are handled."""
        with patch("romhoard.url_fetch.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.stream.side_effect = (
                httpx.ConnectError("Connection refused")
            )
            with pytest.raises(URLFetchError, match="Request failed"):
                fetch_json_from_url("https://example.com/down.json")

    def test_stops_reading_oversized_stream(self):
        """Reject an unbounded response before consuming the remaining body."""
        response = MagicMock(headers={})

        def chunks():
            yield b"x" * MAX_JSON_SIZE_BYTES
            yield b"x"
            pytest.fail("Read past the JSON size limit")

        response.iter_bytes.side_effect = lambda **kwargs: chunks()
        with patch("romhoard.url_fetch.httpx.Client") as client:
            client.return_value.__enter__.return_value.stream.return_value.__enter__.return_value = response
            with pytest.raises(URLFetchError, match="too large"):
                fetch_json_from_url("https://example.com/unbounded.json")
            client.return_value.__enter__.return_value.get.assert_not_called()

    def test_http_compression_limit_applies_to_decoded_body(self):
        import gzip

        compressed = gzip.compress(b"x" * (MAX_JSON_SIZE_BYTES + 1))
        transport = httpx.MockTransport(
            lambda request: httpx.Response(
                200, headers={"content-encoding": "gzip"}, content=compressed
            )
        )
        client = httpx.Client(transport=transport)
        with patch("romhoard.url_fetch.httpx.Client", return_value=client):
            with pytest.raises(URLFetchError, match="too large"):
                fetch_json_from_url("https://example.com/compressed.json")


class TestCollectionUrlImport:
    """Tests for collection URL import views."""

    @pytest.mark.django_db
    def test_url_import_fetches_and_shows_preview(self, client):
        """Test that URL import fetches JSON and redirects to preview."""
        valid_collection = {
            "romhoard_collection": {"version": "1.0"},
            "collection": {"slug": "test-collection", "name": "Test Collection"},
            "entries": [],
        }

        with patch("romhoard.url_fetch.fetch_json_from_url") as mock_fetch:
            mock_fetch.return_value = valid_collection

            response = client.post(
                "/collections/import/",
                {"url": "https://example.com/collection.json"},
            )

        assert response.status_code == 302
        assert "/collections/import/preview/" in response.url

    @pytest.mark.django_db
    def test_url_import_shows_error_for_fetch_failure(self, client):
        """Test that URL import shows error when fetch fails."""
        with patch("romhoard.url_fetch.fetch_json_from_url") as mock_fetch:
            mock_fetch.side_effect = URLFetchError("Connection failed")

            response = client.post(
                "/collections/import/",
                {"url": "https://example.com/bad.json"},
            )

        assert response.status_code == 200
        assert b"Failed to fetch URL" in response.content

    @pytest.mark.django_db
    def test_url_import_shows_error_for_invalid_format(self, client):
        """Test that URL import shows error for invalid collection format."""
        invalid_data = {"not": "a collection"}

        with patch("romhoard.url_fetch.fetch_json_from_url") as mock_fetch:
            mock_fetch.return_value = invalid_data

            response = client.post(
                "/collections/import/",
                {"url": "https://example.com/invalid.json"},
            )

        assert response.status_code == 200
        assert b"Invalid format" in response.content

    @pytest.mark.django_db
    def test_preview_page_shows_collection_details(self, client):
        """Test that preview page displays collection details."""
        valid_collection = {
            "romhoard_collection": {"version": "1.0"},
            "collection": {
                "slug": "preview-test",
                "name": "Preview Test Collection",
                "description": "A test description",
            },
            "entries": [
                {"game_name": "Game 1", "system_slug": "gba"},
                {"game_name": "Game 2", "system_slug": "nes"},
            ],
        }

        with patch("romhoard.url_fetch.fetch_json_from_url") as mock_fetch:
            mock_fetch.return_value = valid_collection

            # First, submit the URL to get the preview token
            response = client.post(
                "/collections/import/",
                {"url": "https://example.com/collection.json"},
                follow=True,
            )

        assert response.status_code == 200
        assert b"Preview Test Collection" in response.content
        assert b"2 game" in response.content

    @pytest.mark.django_db
    def test_preview_confirm_imports_collection(self, client):
        """Test that confirming preview imports the collection."""
        from romcollections.models import Collection

        valid_collection = {
            "romhoard_collection": {"version": "1.0"},
            "collection": {
                "slug": "confirm-test",
                "name": "Confirm Test Collection",
            },
            "entries": [],
        }

        with patch("romhoard.url_fetch.fetch_json_from_url") as mock_fetch:
            mock_fetch.return_value = valid_collection

            # Submit URL
            response = client.post(
                "/collections/import/",
                {"url": "https://example.com/collection.json"},
            )

            # Get the preview token from redirect URL
            preview_url = response.url

            # Confirm import
            response = client.post(preview_url, {"action": "confirm"}, follow=True)

        assert response.status_code == 200
        assert Collection.objects.filter(slug="confirm-test").exists()

    @pytest.mark.django_db
    def test_preview_cancel_returns_to_import(self, client):
        """Test that canceling preview returns to import page."""
        from romcollections.models import Collection

        valid_collection = {
            "romhoard_collection": {"version": "1.0"},
            "collection": {
                "slug": "cancel-test",
                "name": "Cancel Test Collection",
            },
            "entries": [],
        }

        with patch("romhoard.url_fetch.fetch_json_from_url") as mock_fetch:
            mock_fetch.return_value = valid_collection

            # Submit URL
            response = client.post(
                "/collections/import/",
                {"url": "https://example.com/collection.json"},
            )

            # Cancel
            response = client.post(response.url, {"action": "cancel"}, follow=True)

        assert response.status_code == 200
        assert b"Import Collection" in response.content
        assert not Collection.objects.filter(slug="cancel-test").exists()


class TestDeviceUrlImport:
    """Tests for device URL import views."""

    @pytest.mark.django_db
    def test_url_import_fetches_and_shows_preview(self, client):
        """Test that URL import fetches JSON and redirects to preview."""
        valid_device = {
            "romhoard_device": {"version": "3.0"},
            "device": {
                "slug": "test-device",
                "name": "Test Device",
                "root_path": "Roms/",
                "system_paths": {},
            },
        }

        with patch("romhoard.url_fetch.fetch_json_from_url") as mock_fetch:
            mock_fetch.return_value = valid_device

            response = client.post(
                "/devices/import/",
                {"url": "https://example.com/device.json"},
            )

        assert response.status_code == 302
        assert "/devices/import/preview/" in response.url

    @pytest.mark.django_db
    def test_preview_confirm_imports_device(self, client):
        """Test that confirming preview imports the device."""
        from devices.models import Device

        valid_device = {
            "romhoard_device": {"version": "3.0"},
            "device": {
                "slug": "confirm-device",
                "name": "Confirm Device",
                "root_path": "Roms/",
                "system_paths": {"gba": "GBA"},
            },
        }

        with patch("romhoard.url_fetch.fetch_json_from_url") as mock_fetch:
            mock_fetch.return_value = valid_device

            # Submit URL
            response = client.post(
                "/devices/import/",
                {"url": "https://example.com/device.json"},
            )

            # Confirm import
            response = client.post(response.url, {"action": "confirm"}, follow=True)

        assert response.status_code == 200
        assert Device.objects.filter(slug="confirm-device").exists()
        device = Device.objects.get(slug="confirm-device")
        assert device.name == "Confirm Device"
        assert device.system_paths == {"gba": "GBA"}


class TestFetchZipFromUrl:
    """Tests for fetching ZIP files from URLs."""

    def test_fetches_valid_zip(self, tmp_path):
        """Test successful ZIP fetch."""
        zip_content = b"PK\x03\x04test zip content"
        dest_path = tmp_path / "test.zip"

        mock_response = MagicMock()
        mock_response.headers = {"content-length": str(len(zip_content))}
        mock_response.iter_bytes = MagicMock(return_value=[zip_content])
        mock_response.raise_for_status = MagicMock()

        with patch("romhoard.url_fetch.httpx.Client") as mock_client:
            mock_stream = MagicMock()
            mock_stream.__enter__ = MagicMock(return_value=mock_response)
            mock_stream.__exit__ = MagicMock(return_value=False)
            mock_client.return_value.__enter__.return_value.stream.return_value = (
                mock_stream
            )
            fetch_zip_from_url("https://example.com/collection.zip", str(dest_path))

        assert dest_path.exists()
        assert dest_path.read_bytes() == zip_content

    def test_rejects_oversized_zip_by_header(self, tmp_path, settings):
        """Test that oversized ZIP is rejected via content-length header."""
        settings.COLLECTION_IMPORT_MAX_SIZE = MAX_ZIP_SIZE_BYTES
        dest_path = tmp_path / "test.zip"

        mock_response = MagicMock()
        mock_response.headers = {"content-length": str(MAX_ZIP_SIZE_BYTES + 1)}
        mock_response.raise_for_status = MagicMock()

        with patch("romhoard.url_fetch.httpx.Client") as mock_client:
            mock_stream = MagicMock()
            mock_stream.__enter__ = MagicMock(return_value=mock_response)
            mock_stream.__exit__ = MagicMock(return_value=False)
            mock_client.return_value.__enter__.return_value.stream.return_value = (
                mock_stream
            )
            with pytest.raises(URLFetchError, match="too large"):
                fetch_zip_from_url("https://example.com/large.zip", str(dest_path))

    def test_rejects_oversized_zip_during_streaming(self, tmp_path, settings):
        """Test that oversized ZIP is rejected during download."""
        settings.COLLECTION_IMPORT_MAX_SIZE = MAX_ZIP_SIZE_BYTES
        dest_path = tmp_path / "test.zip"

        # Simulate streaming chunks that exceed max size
        chunk_size = 10 * 1024 * 1024  # 10MB chunks
        num_chunks = (MAX_ZIP_SIZE_BYTES // chunk_size) + 2
        chunks = [b"x" * chunk_size for _ in range(num_chunks)]

        mock_response = MagicMock()
        mock_response.headers = {}  # No content-length header
        mock_response.iter_bytes = MagicMock(return_value=iter(chunks))
        mock_response.raise_for_status = MagicMock()

        with patch("romhoard.url_fetch.httpx.Client") as mock_client:
            mock_stream = MagicMock()
            mock_stream.__enter__ = MagicMock(return_value=mock_response)
            mock_stream.__exit__ = MagicMock(return_value=False)
            mock_client.return_value.__enter__.return_value.stream.return_value = (
                mock_stream
            )
            with pytest.raises(URLFetchError, match="too large"):
                fetch_zip_from_url("https://example.com/huge.zip", str(dest_path))

    def test_handles_timeout(self, tmp_path):
        """Test that timeouts are handled."""
        dest_path = tmp_path / "test.zip"

        with patch("romhoard.url_fetch.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.stream.side_effect = (
                httpx.TimeoutException("Connection timed out")
            )
            with pytest.raises(URLFetchError, match="timed out"):
                fetch_zip_from_url("https://example.com/slow.zip", str(dest_path))

    def test_handles_http_errors(self, tmp_path):
        """Test that HTTP errors are handled."""
        dest_path = tmp_path / "test.zip"
        mock_response = MagicMock()
        mock_response.status_code = 404

        with patch("romhoard.url_fetch.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.stream.side_effect = (
                httpx.HTTPStatusError("Not found", request=None, response=mock_response)
            )
            with pytest.raises(URLFetchError, match="HTTP error 404"):
                fetch_zip_from_url("https://example.com/missing.zip", str(dest_path))

    @pytest.mark.parametrize("existing", [False, True])
    def test_failed_stream_preserves_destination_and_cleans_partial_file(
        self, tmp_path, existing
    ):
        destination = tmp_path / "collection.zip"
        if existing:
            destination.write_bytes(b"original")

        def chunks():
            yield b"partial download"
            raise httpx.ReadTimeout("Connection lost")

        response = MagicMock(headers={})
        response.iter_bytes.side_effect = lambda **kwargs: chunks()
        with patch("romhoard.url_fetch.httpx.Client") as client:
            client.return_value.__enter__.return_value.stream.return_value.__enter__.return_value = response
            with pytest.raises(URLFetchError, match="timed out"):
                fetch_zip_from_url(
                    "https://example.com/collection.zip", str(destination)
                )

        assert destination.exists() is existing
        if existing:
            assert destination.read_bytes() == b"original"
        assert list(tmp_path.iterdir()) == ([destination] if existing else [])

    def test_respects_collection_import_max_size_setting(self, tmp_path, settings):
        """fetch_zip_from_url uses settings.COLLECTION_IMPORT_MAX_SIZE."""
        settings.COLLECTION_IMPORT_MAX_SIZE = 1024
        dest_path = tmp_path / "small-limit.zip"

        mock_response = MagicMock()
        mock_response.headers = {"content-length": "2048"}
        mock_response.iter_bytes = MagicMock(return_value=[b"x" * 2048])
        mock_response.raise_for_status = MagicMock()

        with patch("romhoard.url_fetch.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.stream.return_value.__enter__.return_value = mock_response
            with pytest.raises(URLFetchError, match="too large"):
                fetch_zip_from_url("https://example.com/small.zip", str(dest_path))

    def test_wraps_local_oserror_into_url_fetch_error_and_cleans_temp(self, tmp_path):
        """Local write/replace OSError raises URLFetchError and removes temp file."""
        dest_path = tmp_path / "dest.zip"
        dest_path.write_bytes(b"original")

        mock_response = MagicMock()
        mock_response.headers = {}
        mock_response.iter_bytes = MagicMock(return_value=[b"new-zip"])
        mock_response.raise_for_status = MagicMock()

        with (
            patch("romhoard.url_fetch.httpx.Client") as mock_client,
            patch("romhoard.url_fetch.os.replace", side_effect=OSError("disk full")),
        ):
            mock_client.return_value.__enter__.return_value.stream.return_value.__enter__.return_value = mock_response
            with pytest.raises(URLFetchError, match="disk full"):
                fetch_zip_from_url("https://example.com/ok.zip", str(dest_path))

        assert dest_path.read_bytes() == b"original"
        assert list(tmp_path.iterdir()) == [dest_path]
