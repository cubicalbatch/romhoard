"""Tests for ScreenScraper metadata fetching."""

import os
from unittest.mock import Mock, patch

import pytest
from requests import Response

from library.metadata.screenscraper import ScreenScraperClient


class TestScreenScraperClient:
    """Test ScreenScraper API client authentication and functionality."""

    @patch("library.metadata.screenscraper.Setting.get", return_value=None)
    @patch.dict(
        os.environ,
        {"SCREENSCRAPER_USER": "testuser", "SCREENSCRAPER_PASSWORD": "testpass"},
    )
    def test_load_credentials_user_only(self, mock_setting_get):
        """Test loading user credentials from env vars (DB returns None)."""
        client = ScreenScraperClient()

        assert client.username == "testuser"
        assert client.password == "testpass"
        # App identifier is now built-in (obfuscated)
        assert client.devid is not None
        assert client.devpassword is not None

    @patch("library.metadata.screenscraper.Setting.get", return_value=None)
    @patch.dict(
        os.environ,
        {
            "SCREENSCRAPER_USER": "testuser",
            "SCREENSCRAPER_PASSWORD": "testpass",
        },
    )
    def test_load_credentials_with_developer(self, mock_setting_get):
        """Test loading user credentials - app identifier is always available."""
        client = ScreenScraperClient()

        assert client.username == "testuser"
        assert client.password == "testpass"
        # App identifier is built-in
        assert client.devid is not None
        assert client.devpassword is not None

    @patch("library.metadata.screenscraper.Setting.get", return_value=None)
    @patch.dict(os.environ, {}, clear=True)
    def test_check_credentials_missing_user(self, mock_setting_get):
        """Test that missing user credentials raise ValueError."""
        client = ScreenScraperClient()
        assert client.username is None
        assert client.password is None

        client.username = None
        client.password = "test"

        with pytest.raises(
            ValueError, match="ScreenScraper credentials not configured"
        ):
            client._check_credentials()

        client.username = "test"
        client.password = None

        with pytest.raises(
            ValueError, match="ScreenScraper credentials not configured"
        ):
            client._check_credentials()

    @patch("library.metadata.screenscraper.Setting.get", return_value=None)
    @patch.dict(os.environ, {}, clear=True)
    def test_load_credentials_none_when_env_missing(self, mock_setting_get):
        """Test credentials are None when environment variables not set."""
        client = ScreenScraperClient()

        assert client.username is None
        assert client.password is None

    @patch("library.metadata.screenscraper.Setting.get", return_value=None)
    @patch("library.metadata.screenscraper._get_app_identifier", return_value=("", ""))
    @patch.dict(
        os.environ,
        {"SCREENSCRAPER_USER": "testuser", "SCREENSCRAPER_PASSWORD": "testpass"},
    )
    def test_check_credentials_missing_developer(
        self, mock_app_identifier, mock_setting_get
    ):
        """Test that missing app identifier raises ValueError."""
        client = ScreenScraperClient()
        assert client.username == "testuser"
        assert client.password == "testpass"
        assert client.devid == ""
        assert client.devpassword == ""

        with pytest.raises(ValueError, match="ScreenScraper app identifier"):
            client._check_credentials()

    @patch("library.metadata.screenscraper.Setting.get", return_value=None)
    @patch.dict(
        os.environ,
        {
            "SCREENSCRAPER_USER": "testuser",
            "SCREENSCRAPER_PASSWORD": "testpass",
        },
    )
    def test_build_url_with_developer_credentials(self, mock_setting_get):
        """Test building URL with configured credentials (app id is built-in)."""
        client = ScreenScraperClient()

        # Explicitly neutralize any ambient dev proxy override.
        with patch.dict(os.environ, {}, clear=False) as env:
            env.pop("SCREENSCRAPER_API_BASE", None)
            url = client._build_url(
                "jeuRecherche", {"recherche": "test", "systemeid": 1}
            )

        assert url.startswith("https://api.screenscraper.fr/api2/jeuRecherche.php?")
        # App identifier is built-in, just verify user credentials
        assert "ssid=testuser" in url
        assert "sspassword=testpass" in url
        assert "softname=romhoard" in url
        assert "output=json" in url
        assert "recherche=test" in url
        assert "systemeid=1" in url
        # Should also have devid/devpassword from built-in app identifier
        assert "devid=" in url
        assert "devpassword=" in url

    @patch("library.metadata.screenscraper.Setting.get", return_value=None)
    @patch.dict(
        os.environ,
        {
            "SCREENSCRAPER_USER": "testuser",
            "SCREENSCRAPER_PASSWORD": "testpass",
            "SCREENSCRAPER_API_BASE": "http://127.0.0.1:8765/api2",
        },
    )
    def test_build_url_with_api_base_override(self, mock_setting_get):
        """SCREENSCRAPER_API_BASE routes URLs to the local proxy, exactly one slash."""
        client = ScreenScraperClient()

        url = client._build_url("jeuRecherche", {"recherche": "test"})

        assert url.startswith("http://127.0.0.1:8765/api2/jeuRecherche.php?")

    @patch("library.metadata.screenscraper.Setting.get", return_value=None)
    @patch.dict(
        os.environ,
        {
            "SCREENSCRAPER_USER": "testuser",
            "SCREENSCRAPER_PASSWORD": "testpass",
        },
    )
    @patch("library.metadata.screenscraper.get_pause_until", return_value=None)
    @patch("library.metadata.screenscraper.requests.Session.get")
    @patch("library.metadata.screenscraper.time.sleep")
    def test_search_game_success(
        self, mock_sleep, mock_get, mock_pause, mock_setting_get
    ):
        """Test successful game search."""
        # Mock API response
        mock_response = Mock(spec=Response)
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "response": {
                "jeux": [{"id": "123", "noms": [{"text": "Test Game", "langue": "en"}]}]
            }
        }
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        client = ScreenScraperClient()

        results = client.search_game("Test Game", 1)

        assert len(results) == 1
        assert results[0]["id"] == "123"
        assert results[0]["name"] == "Test Game"
        assert results[0]["system_id"] == 1

    @patch("library.metadata.screenscraper.Setting.get", return_value=None)
    @patch.dict(
        os.environ,
        {
            "SCREENSCRAPER_USER": "testuser",
            "SCREENSCRAPER_PASSWORD": "testpass",
        },
    )
    @patch("library.metadata.screenscraper.get_pause_until", return_value=None)
    @patch("library.metadata.screenscraper.requests.Session.get")
    @patch("library.metadata.screenscraper.time.sleep")
    def test_search_game_no_results(
        self, mock_sleep, mock_get, mock_pause, mock_setting_get
    ):
        """Test game search with no results."""
        # Mock API response
        mock_response = Mock(spec=Response)
        mock_response.status_code = 200
        mock_response.json.return_value = {"response": {"jeux": []}}
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        client = ScreenScraperClient()

        results = client.search_game("Nonexistent Game", 1)

        assert len(results) == 0

    def test_extract_text_preferred_language(self):
        """Test text extraction with preferred language."""
        # Create client manually without database access
        client = object.__new__(ScreenScraperClient)

        items = [
            {"text": "English Name", "langue": "en"},
            {"text": "French Name", "langue": "fr"},
            {"text": "German Name", "langue": "de"},
        ]

        # Should return English name
        assert client._extract_text(items, language="en") == "English Name"

        # Should return French name
        assert client._extract_text(items, language="fr") == "French Name"

    def test_extract_text_fallback(self):
        """Test text extraction fallback behavior."""
        # Create client manually without database access
        client = object.__new__(ScreenScraperClient)

        items = [
            {"text": "Japanese Name", "langue": "jp"},
            {"text": "French Name", "langue": "fr"},
        ]

        # Should return first available when preferred not found
        assert (
            client._extract_text(items, language="en", fallback=True) == "Japanese Name"
        )

        # Should return empty string when no fallback
        assert client._extract_text(items, language="en", fallback=False) == ""

    def test_extract_text_empty_list(self):
        """Test text extraction with empty list."""
        # Create client manually without database access
        client = object.__new__(ScreenScraperClient)

        assert client._extract_text([]) == ""
        assert client._extract_text([], language="fr") == ""

    def test_select_best_media_prioritizes_us_region(self):
        """Test that US region is prioritized for media selection."""
        client = object.__new__(ScreenScraperClient)

        medias = [
            {"type": "wheel", "url": "http://example.com/wheel_eu", "region": "eu"},
            {"type": "wheel", "url": "http://example.com/wheel_us", "region": "us"},
            {"type": "wheel", "url": "http://example.com/wheel_jp", "region": "jp"},
        ]

        best = client._select_best_media(medias, "wheel")
        assert best is not None
        assert best["region"] == "us"
        assert best["url"] == "http://example.com/wheel_us"

    def test_select_best_media_falls_back_to_eu(self):
        """Test fallback to EU when US not available."""
        client = object.__new__(ScreenScraperClient)

        medias = [
            {"type": "wheel", "url": "http://example.com/wheel_jp", "region": "jp"},
            {"type": "wheel", "url": "http://example.com/wheel_eu", "region": "eu"},
        ]

        best = client._select_best_media(medias, "wheel")
        assert best is not None
        assert best["region"] == "eu"

    def test_select_best_media_returns_none_when_type_not_found(self):
        """Test None returned when media type not found."""
        client = object.__new__(ScreenScraperClient)

        medias = [
            {"type": "box-2D", "url": "http://example.com/box", "region": "us"},
        ]

        best = client._select_best_media(medias, "wheel")
        assert best is None

    def test_select_best_media_handles_unknown_regions(self):
        """Test unknown regions are sorted last."""
        client = object.__new__(ScreenScraperClient)

        medias = [
            {"type": "wheel", "url": "http://example.com/wheel_xx", "region": "xx"},
            {"type": "wheel", "url": "http://example.com/wheel_wor", "region": "wor"},
        ]

        best = client._select_best_media(medias, "wheel")
        assert best is not None
        assert best["region"] == "wor"  # wor is in priority list, xx is not

    @patch("library.metadata.screenscraper.Setting.get", return_value=None)
    @patch.dict(
        os.environ,
        {
            "SCREENSCRAPER_USER": "testuser",
            "SCREENSCRAPER_PASSWORD": "testpass",
        },
    )
    @patch("library.metadata.screenscraper.get_pause_until", return_value=None)
    @patch("library.metadata.screenscraper.requests.Session.get")
    @patch("library.metadata.screenscraper.time.sleep")
    def test_get_systems_list_success(
        self, mock_sleep, mock_get, mock_pause, mock_setting_get
    ):
        """Test fetching systems list from API."""
        # Mock API response
        mock_response = Mock(spec=Response)
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "response": {
                "systemes": [
                    {
                        "id": 12,
                        "noms": {"nom_eu": "Game Boy Advance"},
                        "datedebut": "2001",
                        "medias": [
                            {"type": "icon", "url": "http://example.com/gba.png"}
                        ],
                    },
                    {
                        "id": 3,
                        "noms": {"nom_eu": "NES"},
                        "datedebut": "1985",
                        "medias": [],
                    },
                ]
            }
        }
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        client = ScreenScraperClient()
        results = client.get_systems_list()

        assert len(results) == 2
        assert results[0]["id"] == 12
        assert results[0]["name"] == "Game Boy Advance"
        assert results[0]["release_year"] == "2001"
        assert results[0]["icon_url"] == "http://example.com/gba.png"
        assert results[1]["id"] == 3
        assert results[1]["name"] == "NES"
        assert results[1]["icon_url"] is None


@pytest.mark.django_db
class TestSystemMetadataFetching:
    """Test system metadata fetching functions."""

    @patch("library.metadata.matcher.ScreenScraperClient")
    def test_fetch_system_metadata_updates_systems_with_games(self, mock_client_class):
        """Test that fetch_system_metadata_for_job updates systems that have games."""
        from library.metadata.matcher import fetch_system_metadata_for_job
        from library.models import Game, System

        # Create or get test system (may already exist from fixtures)
        system, _ = System.objects.update_or_create(
            slug="gba",
            defaults={
                "name": "Game Boy Advance",
                "extensions": [".gba"],
                "folder_names": ["GBA"],
                "screenscraper_ids": [12],
                "release_year": "",  # Clear any existing value
            },
        )

        # Create a game for this system so it has > 0 games
        Game.objects.get_or_create(
            name="Test Game",
            system=system,
        )

        # Mock the client
        mock_client = Mock()
        mock_client.get_systems_list.return_value = [
            {
                "id": 12,
                "name": "Game Boy Advance",
                "release_year": "2001",
                "icon_url": None,  # No icon to download
            }
        ]
        mock_client_class.return_value = mock_client

        result = fetch_system_metadata_for_job()

        assert result["updated"] >= 1
        assert result["icons_downloaded"] == 0

        # Reload and check
        system.refresh_from_db()
        assert system.release_year == "2001"
        assert system.metadata_updated_at is not None

    @patch("library.metadata.matcher.ScreenScraperClient")
    def test_fetch_system_metadata_skips_systems_without_games(self, mock_client_class):
        """Test that systems without games are not processed."""
        from library.metadata.matcher import fetch_system_metadata_for_job
        from library.models import Game, System

        # Clear any systems that might be matched by the mock response
        System.objects.filter(screenscraper_ids__contains=[12]).update(
            screenscraper_ids=[]
        )

        # Create test system with no games
        system, _ = System.objects.update_or_create(
            slug="test_no_games",
            defaults={
                "name": "System Without Games",
                "extensions": [".nog"],
                "folder_names": ["NoGames"],
                "screenscraper_ids": [999],
            },
        )

        # Ensure no games for this system
        Game.objects.filter(system=system).delete()

        # Mock the client
        mock_client = Mock()
        mock_client.get_systems_list.return_value = [
            {"id": 999, "name": "NoGames", "release_year": "2000", "icon_url": None}
        ]
        mock_client_class.return_value = mock_client

        result = fetch_system_metadata_for_job()

        # System should not be updated because it has no games
        assert result["updated"] == 0

    @patch("library.metadata.matcher.ScreenScraperClient")
    def test_fetch_system_metadata_skips_unknown_systems(self, mock_client_class):
        """Test that systems not in ScreenScraper are skipped."""
        from library.metadata.matcher import fetch_system_metadata_for_job
        from library.models import Game, System

        # Clear any systems that might be matched by the mock response
        System.objects.filter(screenscraper_ids__contains=[12]).update(
            screenscraper_ids=[]
        )

        # Create test system with non-matching screenscraper_id
        system, _ = System.objects.update_or_create(
            slug="test_unknown",
            defaults={
                "name": "Unknown System",
                "extensions": [".unk"],
                "folder_names": ["Unknown"],
                "screenscraper_ids": [9999],  # Not in mock response
            },
        )

        # Add a game so it's included in processing
        Game.objects.get_or_create(name="Test Game Unknown", system=system)

        # Mock the client
        mock_client = Mock()
        mock_client.get_systems_list.return_value = [
            {"id": 12, "name": "GBA", "release_year": "2001", "icon_url": None}
        ]
        mock_client_class.return_value = mock_client

        result = fetch_system_metadata_for_job()

        # This system has games but ID 9999 is not in the mock response
        assert result["skipped"] >= 1


@pytest.mark.django_db
class TestMetadataCache:
    """Test ScreenScraper metadata caching functionality."""

    def test_get_cached_metadata_returns_none_when_no_cache(self, tmp_path):
        """get_cached_metadata returns None when no cache exists."""
        from library.metadata.matcher import get_cached_metadata
        from library.models import Game, Setting, System

        # Create test system and game
        system, _ = System.objects.update_or_create(
            slug="test_cache",
            defaults={
                "name": "Test System",
                "extensions": [".test"],
                "folder_names": ["TestCache"],
                "screenscraper_ids": [100],
            },
        )
        game, _ = Game.objects.update_or_create(name="Cache Test Game", system=system)

        # Set metadata path
        Setting.objects.update_or_create(
            key="metadata_image_path", defaults={"value": str(tmp_path)}
        )

        result = get_cached_metadata(game)
        assert result is None

    def test_save_and_get_cached_metadata(self, tmp_path):
        """save_metadata_cache and get_cached_metadata work together."""
        from library.metadata.matcher import get_cached_metadata, save_metadata_cache
        from library.models import Game, Setting, System

        # Create test system and game
        system, _ = System.objects.update_or_create(
            slug="test_cache2",
            defaults={
                "name": "Test System 2",
                "extensions": [".test2"],
                "folder_names": ["TestCache2"],
                "screenscraper_ids": [101],
            },
        )
        game, _ = Game.objects.update_or_create(name="Cache Test Game 2", system=system)

        # Set metadata path
        Setting.objects.update_or_create(
            key="metadata_image_path", defaults={"value": str(tmp_path)}
        )

        # Create test metadata
        metadata = {
            "id": 12345,
            "name": "Cache Test Game 2",
            "description": "A test game",
            "developer": "Test Dev",
            "publisher": "Test Pub",
            "_match_type": "crc32",
        }

        # Save to cache
        save_metadata_cache(game, metadata)

        # Verify file was created
        cache_file = tmp_path / "test_cache2" / "Cache Test Game 2" / "metadata.json"
        assert cache_file.exists()

        # Retrieve from cache
        cached = get_cached_metadata(game)
        assert cached is not None
        assert cached["id"] == 12345
        assert cached["description"] == "A test game"
        assert cached["_match_type"] == "crc32"

    @patch("library.metadata.matcher.ScreenScraperClient")
    def test_fetch_metadata_backfills_id_from_cache(self, mock_client_class, tmp_path):
        """A successful disk cache restores the matching ID without an API call.

        fetch only returns the cached metadata; applying it stores the ID.
        """
        from library.metadata.matcher import (
            apply_metadata_to_game,
            fetch_metadata_for_game,
            save_metadata_cache,
        )
        from library.models import Game, Setting, System

        system, _ = System.objects.update_or_create(
            slug="test_cache_id",
            defaults={
                "name": "Test Cache ID System",
                "extensions": [".cacheid"],
                "folder_names": ["TestCacheId"],
                "screenscraper_ids": [102],
            },
        )
        game, _ = Game.objects.update_or_create(
            name="Cached Match",
            system=system,
            defaults={"screenscraper_id": None},
        )
        game.screenscraper_id = None
        game.save(update_fields=["screenscraper_id"])
        Setting.objects.update_or_create(
            key="metadata_image_path", defaults={"value": str(tmp_path)}
        )
        save_metadata_cache(game, {"id": 12345, "name": game.name})

        metadata = fetch_metadata_for_game(game)
        assert metadata["id"] == 12345
        assert apply_metadata_to_game(game, metadata)
        game.refresh_from_db()
        assert game.screenscraper_id == 12345
        mock_client_class.return_value.get_game_info.assert_not_called()

    def test_get_cached_metadata_uses_fallback_path_when_no_setting(self, tmp_path):
        """get_cached_metadata uses computed fallback path when no setting configured."""
        from library.metadata.matcher import get_cached_metadata
        from library.models import Game, Setting, System

        # Remove any existing metadata path setting
        Setting.objects.filter(key="metadata_image_path").delete()

        # Create test system and game
        system, _ = System.objects.update_or_create(
            slug="test_cache3",
            defaults={
                "name": "Test System 3",
                "extensions": [".test3"],
                "folder_names": ["TestCache3"],
                "screenscraper_ids": [102],
            },
        )
        game, _ = Game.objects.update_or_create(name="Cache Test Game 3", system=system)

        # Without a cache file, should return None (but doesn't fail)
        result = get_cached_metadata(game)
        assert result is None

    def test_cache_handles_special_characters_in_name(self, tmp_path):
        """Cache handles game names with special characters."""
        from library.metadata.matcher import get_cached_metadata, save_metadata_cache
        from library.models import Game, Setting, System

        # Create test system and game with special characters
        system, _ = System.objects.update_or_create(
            slug="test_cache4",
            defaults={
                "name": "Test System 4",
                "extensions": [".test4"],
                "folder_names": ["TestCache4"],
                "screenscraper_ids": [103],
            },
        )
        game, _ = Game.objects.update_or_create(
            name="Game: The Sequel?",
            system=system,  # Has : and ? which are special
        )

        # Set metadata path
        Setting.objects.update_or_create(
            key="metadata_image_path", defaults={"value": str(tmp_path)}
        )

        metadata = {"id": 999, "name": "Game: The Sequel?"}
        save_metadata_cache(game, metadata)

        # Should work with sanitized folder name (: and ? replaced with _)
        cached = get_cached_metadata(game)
        assert cached is not None
        assert cached["id"] == 999


class TestWheelMiniGeneration:
    """Tests for wheel-mini thumbnail generation."""

    def test_create_wheel_mini_maintains_aspect_ratio(self, tmp_path):
        """Test that wheel-mini maintains original aspect ratio."""
        from PIL import Image

        from library.metadata.matcher import create_wheel_mini

        # Create a wide test image (200x100 = 2:1 ratio)
        test_image = tmp_path / "wheel.png"
        img = Image.new("RGBA", (200, 100), color="red")
        img.save(test_image)

        # Create mini version
        mini_path = create_wheel_mini(test_image)

        assert mini_path is not None
        assert mini_path.exists()
        assert mini_path.name == "wheel-mini.png"

        with Image.open(mini_path) as mini_img:
            assert mini_img.height == 48
            # Width should maintain 2:1 ratio
            assert mini_img.width == 96

    def test_create_wheel_mini_tall_image(self, tmp_path):
        """Test wheel-mini with tall image."""
        from PIL import Image

        from library.metadata.matcher import create_wheel_mini

        # Create a tall test image (50x200 = 1:4 ratio)
        test_image = tmp_path / "wheel.png"
        img = Image.new("RGBA", (50, 200), color="blue")
        img.save(test_image)

        mini_path = create_wheel_mini(test_image)

        assert mini_path is not None
        with Image.open(mini_path) as mini_img:
            assert mini_img.height == 48
            # Width should maintain 1:4 ratio (48 / 4 = 12)
            assert mini_img.width == 12

    def test_create_wheel_mini_custom_height(self, tmp_path):
        """Test wheel-mini with custom target height."""
        from PIL import Image

        from library.metadata.matcher import create_wheel_mini

        test_image = tmp_path / "wheel.png"
        img = Image.new("RGBA", (100, 100), color="green")
        img.save(test_image)

        mini_path = create_wheel_mini(test_image, target_height=32)

        assert mini_path is not None
        with Image.open(mini_path) as mini_img:
            assert mini_img.height == 32
            assert mini_img.width == 32

    def test_create_wheel_mini_invalid_file_returns_none(self, tmp_path):
        """Test that invalid file returns None without raising."""
        from library.metadata.matcher import create_wheel_mini

        fake_image = tmp_path / "not_an_image.txt"
        fake_image.write_text("not an image")

        result = create_wheel_mini(fake_image)
        assert result is None

    @pytest.mark.django_db
    def test_existing_wheel_and_wheel_mini_registered_from_cache(self, tmp_path):
        """Test that existing wheel and wheel-mini images are registered in DB from cache."""
        from PIL import Image

        from library.metadata.matcher import download_images_for_game
        from library.models import Game, GameImage, Setting, System

        # Create system and game
        system = System.objects.create(
            name="Test System", slug="test", extensions=[".rom"], folder_names=["test"]
        )
        game = Game.objects.create(name="Test Game", system=system)

        # Set up metadata_image_path
        Setting.objects.create(key="metadata_image_path", value=str(tmp_path))

        # Create game directory with pre-existing wheel and wheel-mini images
        game_dir = tmp_path / "test" / "Test Game"
        game_dir.mkdir(parents=True)

        # Create wheel image
        wheel_path = game_dir / "wheel.png"
        img = Image.new("RGBA", (200, 100), color="red")
        img.save(wheel_path)

        # Create wheel-mini image (as if previously generated)
        wheel_mini_path = game_dir / "wheel-mini.png"
        mini_img = Image.new("RGBA", (96, 48), color="red")
        mini_img.save(wheel_mini_path)

        # Call download_images_for_game with wheel in the media list
        media_list = [{"type": "wheel", "url": "http://example.com/wheel.png"}]

        # No actual download should happen since images exist
        downloaded = download_images_for_game(game, media_list)

        # Should report 0 downloads since images already exist
        assert downloaded == 0

        # Both images should be registered in the database
        wheel_record = GameImage.objects.filter(game=game, image_type="wheel").first()
        assert wheel_record is not None
        assert wheel_record.file_name == "wheel.png"
        assert wheel_record.source == "downloaded"

        wheel_mini_record = GameImage.objects.filter(
            game=game, image_type="wheel_mini"
        ).first()
        assert wheel_mini_record is not None
        assert wheel_mini_record.file_name == "wheel-mini.png"
        assert wheel_mini_record.source == "downloaded"


class TestRatingSupport:
    """Test rating extraction, conversion, and application."""

    def test_rating_conversion_20_to_100(self):
        """Test that ScreenScraper 0-20 scale converts to 0-100 scale."""
        # Create client manually without database access
        object.__new__(ScreenScraperClient)

        # Mock game response with note=16 (out of 20)
        game_response = {
            "note": {"text": "16"},
            "noms": [{"text": "Test Game", "langue": "en"}],
            "synopsis": [],
            "dates": [],
            "developpeur": {},
            "editeur": {},
            "joueurs": {},
            "genres": [],
            "medias": [],
        }

        # Simulate the rating extraction logic
        note_text = game_response.get("note", {}).get("text", "")
        if note_text and note_text.isdigit():
            rating_20 = int(note_text)
            rating_100 = (rating_20 / 20) * 100
            rating = int(rating_100)
            rating_source = "screenscraper"
        else:
            rating = None
            rating_source = None

        assert rating == 80  # 16/20 * 100 = 80
        assert rating_source == "screenscraper"

    def test_rating_conversion_boundary_values(self):
        """Test boundary values for rating conversion."""
        test_cases = [
            ("0", 0),
            ("1", 5),
            ("10", 50),
            ("20", 100),
            ("15", 75),
        ]

        for note_text, expected_rating in test_cases:
            if note_text.isdigit():
                rating_20 = int(note_text)
                rating_100 = (rating_20 / 20) * 100
                rating = int(rating_100)
                assert rating == expected_rating, f"Failed for note={note_text}"

    def test_rating_missing_in_response(self):
        """Test that missing rating returns None values."""
        # Test with empty note
        game_response = {"note": {}, "noms": []}

        note_text = game_response.get("note", {}).get("text", "")
        if note_text and note_text.isdigit():
            rating = int((int(note_text) / 20) * 100)
            rating_source = "screenscraper"
        else:
            rating = None
            rating_source = None

        assert rating is None
        assert rating_source is None

    def test_rating_non_numeric_returns_none(self):
        """Test that non-numeric rating text returns None."""
        test_cases = [
            {"note": {"text": "N/A"}},
            {"note": {"text": "unknown"}},
            {"note": {"text": ""}},
            {"note": {"text": "16.5"}},  # Non-integer
        ]

        for game_response in test_cases:
            note_text = game_response.get("note", {}).get("text", "")
            if note_text and note_text.isdigit():
                rating = int((int(note_text) / 20) * 100)
            else:
                rating = None

            assert rating is None, f"Should be None for: {game_response}"

    @pytest.mark.django_db
    def test_rating_application_to_game(self):
        """Test that rating is applied to Game instance."""
        from library.metadata.matcher import apply_metadata_to_game
        from library.models import Game, System

        system, _ = System.objects.update_or_create(
            slug="test_rating",
            defaults={
                "name": "Test System Rating",
                "extensions": [".test"],
                "folder_names": ["TestRating"],
                "screenscraper_ids": [200],
            },
        )
        game, _ = Game.objects.update_or_create(name="Rating Test Game", system=system)

        metadata = {
            "id": "123",
            "rating": 85,
            "rating_source": "screenscraper",
            "description": "Test description",
        }

        result = apply_metadata_to_game(game, metadata)

        assert result is True
        game.refresh_from_db()
        assert game.rating == 85
        assert game.rating_source == "screenscraper"

    @pytest.mark.django_db
    def test_rating_none_clears_existing(self):
        """Test that None rating clears existing rating."""
        from library.metadata.matcher import apply_metadata_to_game
        from library.models import Game, System

        system, _ = System.objects.update_or_create(
            slug="test_rating_clear",
            defaults={
                "name": "Test System Rating Clear",
                "extensions": [".test"],
                "folder_names": ["TestRatingClear"],
                "screenscraper_ids": [201],
            },
        )
        game, _ = Game.objects.update_or_create(
            name="Rating Clear Test Game",
            system=system,
            defaults={"rating": 90, "rating_source": "screenscraper"},
        )

        metadata = {
            "id": "124",
            "rating": None,
            "rating_source": None,
            "description": "Updated description",
        }

        result = apply_metadata_to_game(game, metadata)

        assert result is True
        game.refresh_from_db()
        assert game.rating is None
        assert game.rating_source == ""

    @pytest.mark.django_db
    def test_rating_cache_persistence(self, tmp_path):
        """Test that rating is saved to and loaded from disk cache."""
        from library.metadata.matcher import get_cached_metadata, save_metadata_cache
        from library.models import Game, Setting, System

        # Create a game
        system, _ = System.objects.update_or_create(
            slug="test_rating_cache",
            defaults={
                "name": "Test System Rating Cache",
                "extensions": [".test"],
                "folder_names": ["TestRatingCache"],
                "screenscraper_ids": [202],
            },
        )
        game, _ = Game.objects.update_or_create(
            name="Cache Rating Test Game", system=system
        )

        # Configure temp cache path
        Setting.objects.update_or_create(
            key="metadata_image_path", defaults={"value": str(tmp_path)}
        )

        # Save metadata with rating
        metadata = {
            "id": "125",
            "rating": 75,
            "rating_source": "screenscraper",
            "description": "Cached game",
        }
        save_metadata_cache(game, metadata)

        # Load from cache
        cached = get_cached_metadata(game)

        assert cached is not None
        assert cached["rating"] == 75
        assert cached["rating_source"] == "screenscraper"

    @patch("library.metadata.screenscraper.Setting.get", return_value=None)
    @patch.dict(
        os.environ,
        {
            "SCREENSCRAPER_USER": "testuser",
            "SCREENSCRAPER_PASSWORD": "testpass",
        },
    )
    @patch("library.metadata.screenscraper.get_pause_until", return_value=None)
    @patch("library.metadata.screenscraper.requests.Session.get")
    @patch("library.metadata.screenscraper.time.sleep")
    def test_get_game_info_extracts_rating(
        self, mock_sleep, mock_get, mock_pause, mock_setting_get
    ):
        """Test that get_game_info extracts and converts rating."""
        # Mock API response with rating
        mock_response = Mock(spec=Response)
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "response": {
                "jeu": {
                    "id": "12345",
                    "noms": [{"text": "Advance Wars", "langue": "en"}],
                    "note": {"text": "16"},  # 16/20 = 80/100
                    "synopsis": [],
                    "dates": [],
                    "developpeur": {},
                    "editeur": {},
                    "joueurs": {},
                    "genres": [],
                    "medias": [],
                }
            }
        }
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        client = ScreenScraperClient()
        info = client.get_game_info(12345)

        assert info["rating"] == 80
        assert info["rating_source"] == "screenscraper"

    @patch("library.metadata.screenscraper.Setting.get", return_value=None)
    @patch.dict(
        os.environ,
        {
            "SCREENSCRAPER_USER": "testuser",
            "SCREENSCRAPER_PASSWORD": "testpass",
        },
    )
    @patch("library.metadata.screenscraper.get_pause_until", return_value=None)
    @patch("library.metadata.screenscraper.requests.Session.get")
    @patch("library.metadata.screenscraper.time.sleep")
    def test_get_game_info_handles_missing_rating(
        self, mock_sleep, mock_get, mock_pause, mock_setting_get
    ):
        """Test that get_game_info handles missing rating gracefully."""
        # Mock API response without rating
        mock_response = Mock(spec=Response)
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "response": {
                "jeu": {
                    "id": "12346",
                    "noms": [{"text": "Test Game No Rating", "langue": "en"}],
                    "synopsis": [],
                    "dates": [],
                    "developpeur": {},
                    "editeur": {},
                    "joueurs": {},
                    "genres": [],
                    "medias": [],
                }
            }
        }
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        client = ScreenScraperClient()
        info = client.get_game_info(12346)

        assert info["rating"] is None
        assert info["rating_source"] is None


class TestSearchNameNormalization:
    """Tests for search name normalization and variant generation."""

    def test_normalize_name_unicode_accents(self):
        """Test that normalize_name converts accented chars to ASCII."""
        from library.lookup.screenscraper import normalize_name

        # Accented characters should be normalized
        assert normalize_name("Pokémon") == "pokemon"
        assert normalize_name("Café Runner") == "cafe runner"
        assert normalize_name("Château") == "chateau"
        assert normalize_name("naïve") == "naive"

    def test_normalize_name_pokemon_matching(self):
        """Test that Pokemon and Pokémon normalize to the same value."""
        from library.lookup.screenscraper import normalize_name

        # Both should normalize identically
        assert normalize_name("Pokemon FireRed") == normalize_name("Pokémon FireRed")
        assert normalize_name("pokemon") == normalize_name("pokémon")

    def test_calculate_match_score_with_accents(self):
        """Test that match scoring works with accented characters."""
        from library.lookup.screenscraper import calculate_match_score

        # Pokemon vs Pokémon should now match well
        score = calculate_match_score("Pokemon FireRed", "Pokémon FireRed Version")
        assert score >= 0.8, f"Expected score >= 0.8, got {score}"

        # Exact match after normalization
        score = calculate_match_score("Pokemon", "Pokémon")
        assert score == 1.0, f"Expected exact match, got {score}"

    def test_normalize_search_name_removes_leading_the(self):
        """Test search name normalization removes leading 'The'."""
        from library.metadata.screenscraper import _normalize_search_name

        assert _normalize_search_name("The Legend of Zelda") == "Legend of Zelda"
        assert _normalize_search_name("the legend of zelda") == "legend of zelda"
        assert _normalize_search_name("THE GAME") == "GAME"

    def test_normalize_search_name_preserves_non_the_names(self):
        """Test that names not starting with 'The' are preserved."""
        from library.metadata.screenscraper import _normalize_search_name

        assert _normalize_search_name("Legend of Zelda") == "Legend of Zelda"
        assert _normalize_search_name("Super Mario World") == "Super Mario World"
        assert _normalize_search_name("Metroid") == "Metroid"

    def test_normalize_search_name_strips_whitespace(self):
        """Test that whitespace is stripped."""
        from library.metadata.screenscraper import _normalize_search_name

        assert _normalize_search_name("The Game  ") == "Game"
        assert _normalize_search_name("  Game  ") == "Game"

    def test_get_search_variants_basic(self):
        """Test basic variant generation (just removes The)."""
        from library.metadata.screenscraper import _get_search_variants

        variants = _get_search_variants("The Legend of Zelda")
        assert variants[0] == "Legend of Zelda"

    def test_get_search_variants_with_ampersand(self):
        """Test variant generation with ampersand."""
        from library.metadata.screenscraper import _get_search_variants

        variants = _get_search_variants("Chip & Dale")
        assert "Chip & Dale" in variants
        assert "Chip and Dale" in variants

    def test_get_search_variants_with_dash(self):
        """Test variant generation with dash."""
        from library.metadata.screenscraper import _get_search_variants

        variants = _get_search_variants("Metroid - Mission Zero")
        assert "Metroid - Mission Zero" in variants
        assert "Metroid Mission Zero" in variants
        assert "Mission Zero" in variants  # subtitle extraction

    def test_get_search_variants_combined(self):
        """Test variant generation with multiple special characters."""
        from library.metadata.screenscraper import _get_search_variants

        variants = _get_search_variants("The Game & Stuff - Remastered")
        assert "Game & Stuff - Remastered" in variants  # base (The removed)
        assert "Game and Stuff - Remastered" in variants  # & -> and
        assert "Game & Stuff Remastered" in variants  # dash removed
        assert "Remastered" in variants  # subtitle extraction

    def test_get_search_variants_no_duplicates(self):
        """Test that duplicate variants are not generated."""
        from library.metadata.screenscraper import _get_search_variants

        # A name with a dash - the dash gets replaced with space
        variants = _get_search_variants("Game-Name")
        # Should have base, dash-removed variant, and subtitle
        assert "Game-Name" in variants
        assert "Game Name" in variants  # dash replaced with space
        assert "Name" in variants  # subtitle extraction
        # Ensure no duplicates
        assert len(variants) == len(set(variants))

    def test_roman_to_western_converts_standalone_numerals(self):
        """Test that standalone Roman numerals are converted to Western numbers."""
        from library.metadata.screenscraper import _roman_to_western

        assert _roman_to_western("Final Fantasy V") == "Final Fantasy 5"
        assert _roman_to_western("Street Fighter II") == "Street Fighter 2"
        assert _roman_to_western("Mega Man X") == "Mega Man 10"
        assert _roman_to_western("Resident Evil VII") == "Resident Evil 7"
        assert _roman_to_western("King's Quest IV") == "King's Quest 4"
        # Multiple Roman numerals in one name
        assert _roman_to_western("Game II Part III") == "Game 2 Part 3"

    def test_roman_to_western_ignores_lowercase(self):
        """Test that lowercase Roman numerals are not converted."""
        from library.metadata.screenscraper import _roman_to_western

        assert _roman_to_western("More x vision") is None
        assert _roman_to_western("game v two") is None
        assert _roman_to_western("the ii game") is None

    def test_roman_to_western_ignores_embedded_letters(self):
        """Test that letters within words are not converted."""
        from library.metadata.screenscraper import _roman_to_western

        assert _roman_to_western("Vega") is None
        assert _roman_to_western("Civilization") is None
        assert _roman_to_western("Divinity") is None
        assert _roman_to_western("VVVVVV") is None
        assert _roman_to_western("Xena") is None

    def test_roman_to_western_returns_none_when_no_change(self):
        """Test that None is returned when no conversion is made."""
        from library.metadata.screenscraper import _roman_to_western

        assert _roman_to_western("Super Mario World") is None
        assert _roman_to_western("The Legend of Zelda") is None

    def test_get_search_variants_with_roman_numerals(self):
        """Test variant generation with Roman numerals."""
        from library.metadata.screenscraper import _get_search_variants

        variants = _get_search_variants("Final Fantasy V")
        assert "Final Fantasy V" in variants
        assert "Final Fantasy 5" in variants

        variants = _get_search_variants("Street Fighter II")
        assert "Street Fighter II" in variants
        assert "Street Fighter 2" in variants

    def test_pokemon_accent_converts_pokemon(self):
        """Test that pokemon is converted to pokémon (case-insensitive match)."""
        from library.metadata.screenscraper import _pokemon_accent

        assert _pokemon_accent("Pokemon Red") == "pokémon Red"
        assert _pokemon_accent("pokemon blue") == "pokémon blue"
        assert _pokemon_accent("POKEMON Yellow") == "pokémon Yellow"
        assert _pokemon_accent("New Pokemon Snap") == "New pokémon Snap"

    def test_pokemon_accent_returns_none_when_no_match(self):
        """Test that None is returned when no pokemon found."""
        from library.metadata.screenscraper import _pokemon_accent

        assert _pokemon_accent("Super Mario World") is None
        assert _pokemon_accent("Zelda") is None

    def test_get_search_variants_with_pokemon(self):
        """Test variant generation with pokemon."""
        from library.metadata.screenscraper import _get_search_variants

        variants = _get_search_variants("Pokemon Red")
        assert "Pokemon Red" in variants
        assert "pokémon Red" in variants

        variants = _get_search_variants("New Pokemon Snap")
        assert "New Pokemon Snap" in variants
        assert "New pokémon Snap" in variants


def _make_game_with_roms(slug: str, name: str, rom_specs: list[dict]):
    """Create a system, game, and ROMs for matcher tests."""
    from library.models import Game, ROM, ROMSet, System

    system, _ = System.objects.update_or_create(
        slug=slug,
        defaults={
            "name": f"Test System {slug}",
            "extensions": [".sms"],
            "folder_names": [slug],
            "screenscraper_ids": [12],
        },
    )
    game, _ = Game.objects.update_or_create(name=name, system=system)
    rom_set = ROMSet.objects.create(game=game, source_path="/roms/x")
    for spec in rom_specs:
        ROM.objects.create(
            rom_set=rom_set,
            file_path=spec["file_path"],
            file_name=spec["file_path"].rsplit("/", 1)[-1],
            file_size=1,
            crc32=spec.get("crc32", ""),
        )
    return game


@pytest.mark.django_db
class TestMultiRomLookup:
    """P0-C: the lookup chain must try every ROM, CRC-bearing ones first."""

    @patch("library.metadata.matcher.ScreenScraperClient")
    @patch("library.lookup.screenscraper.ScreenScraperLookupService._get_client")
    def test_second_rom_used_when_first_crc_is_cached_no_match(
        self, mock_get_client, mock_client_class, tmp_path
    ):
        """First ROM's CRC is a cached no-match; the second ROM's CRC hits."""
        from library.models import Setting
        from library.lookup.screenscraper import _save_to_cache
        from library.metadata.matcher import (
            apply_metadata_to_game,
            fetch_metadata_for_game,
        )

        Setting.objects.update_or_create(
            key="metadata_image_path", defaults={"value": str(tmp_path)}
        )
        game = _make_game_with_roms(
            "test_multirom",
            "Dash Rascal",
            [
                {"file_path": "/roms/x/Dash Rascal (Disk 1).sms", "crc32": "aaaaaaaa"},
                {"file_path": "/roms/x/Dash Rascal (Disk 2).sms", "crc32": "bbbbbbbb"},
            ],
        )
        _save_to_cache("crc", "aaaaaaaa", 12, None)

        mock_client = Mock()
        mock_client.has_credentials.return_value = True

        def crc_side_effect(crc, system_id):
            if crc == "bbbbbbbb":
                return {"id": 77, "name": "Dash Rascal", "system_id": 12}
            return None

        mock_client.search_by_crc.side_effect = crc_side_effect
        mock_client.search_by_romnom.return_value = None
        mock_client.search_game.return_value = []
        mock_client.get_game_info.return_value = {"id": "77", "name": "Dash Rascal"}
        mock_get_client.return_value = mock_client
        mock_client_class.return_value = mock_client

        metadata = fetch_metadata_for_game(game)

        assert metadata is not None
        assert metadata.get("id") == "77"
        assert metadata.get("_match_type") == "crc32"
        assert apply_metadata_to_game(game, metadata)
        game.refresh_from_db()
        assert game.screenscraper_id == 77

    @patch("library.metadata.matcher.ScreenScraperClient")
    @patch("library.lookup.lookup_rom")
    def test_exact_second_rom_beats_first_rom_name_match(
        self, mock_lookup, mock_client_class
    ):
        """Every ROM's exact evidence is exhausted before fuzzy name matching."""
        from library.lookup.base import LookupResult
        from library.metadata.matcher import fetch_metadata_for_game

        game = _make_game_with_roms(
            "test_multirom_precedence",
            "Target Game",
            [
                {"file_path": "/roms/x/Target Game (Disk 1).sms", "crc32": "aaaaaaaa"},
                {"file_path": "/roms/x/Target Game (Disk 2).sms", "crc32": "bbbbbbbb"},
            ],
        )
        fuzzy = LookupResult(
            name="Target Game Deluxe",
            region="",
            revision="",
            tags=[],
            source="screenscraper",
            confidence=0.85,
            raw_name="Target Game Deluxe",
            screenscraper_id=111,
            match_type="name",
            matched_system_id=12,
        )
        exact = LookupResult(
            name="Target Game",
            region="",
            revision="",
            tags=[],
            source="screenscraper",
            confidence=1.0,
            raw_name="Target Game",
            screenscraper_id=222,
            match_type="crc32",
            matched_system_id=12,
        )

        def lookup_side_effect(**kwargs):
            if kwargs["crc32"] == "bbbbbbbb":
                return exact
            if kwargs.get("game_name"):
                return fuzzy
            return None

        mock_lookup.side_effect = lookup_side_effect
        mock_client_class.return_value.get_game_info.return_value = {
            "id": "222",
            "name": "Target Game",
        }

        with (
            patch("library.metadata.matcher.get_cached_metadata", return_value=None),
            patch("library.metadata.matcher.save_metadata_cache"),
        ):
            metadata = fetch_metadata_for_game(game)

        assert metadata is not None
        assert metadata["id"] == "222"
        assert [call.kwargs["crc32"] for call in mock_lookup.call_args_list[:2]] == [
            "aaaaaaaa",
            "bbbbbbbb",
        ]


@pytest.mark.django_db
class TestRomlessNameSearch:
    """P4: ROM-less games get one unconstrained exact-title pass."""

    def _romless_game(self, slug, name):
        return _make_game_with_roms(slug, name, [])

    @patch("library.metadata.matcher.ScreenScraperClient")
    @patch("library.lookup.screenscraper.ScreenScraperLookupService._get_client")
    def test_romless_game_matches_cross_system_exact_title(
        self, mock_get_client, mock_client_class, tmp_path
    ):
        from library.models import Setting
        from library.metadata.matcher import (
            apply_metadata_to_game,
            fetch_metadata_for_game,
        )

        Setting.objects.update_or_create(
            key="metadata_image_path", defaults={"value": str(tmp_path)}
        )
        game = self._romless_game("test_romless", "Halo: Reach")

        mock_client = Mock()
        mock_client.has_credentials.return_value = True

        def search_side_effect(name, system_id=None):
            if system_id is None:
                return [
                    {
                        "id": 40816,
                        "name": "Halo: Reach",
                        "all_names": ["Halo: Reach (wor)"],
                        "system_id": 33,
                    }
                ]
            return []

        mock_client.search_game.side_effect = search_side_effect
        mock_client.get_game_info.return_value = {"id": "40816", "name": "Halo: Reach"}
        mock_get_client.return_value = mock_client
        mock_client_class.return_value = mock_client

        metadata = fetch_metadata_for_game(game)

        assert metadata is not None
        assert apply_metadata_to_game(game, metadata)
        game.refresh_from_db()
        assert game.screenscraper_id == 40816

    def test_romless_title_matches_ignoring_punctuation_boundaries(self):
        from library.metadata.matcher import _lookup_romless_by_name

        game = self._romless_game(
            "test_romless_punctuation",
            "Crayon Shin-chan: Arashi wo Yobu Enji",
        )
        client = Mock()
        client.search_game.return_value = [
            {
                "id": 12345,
                "name": "Crayon Shinchan - Arashi wo Yobu Enji",
                "all_names": [],
                "system_id": 12,
            }
        ]

        result = _lookup_romless_by_name(client, game)

        assert result is not None
        assert result.screenscraper_id == 12345

    def test_romless_tries_exact_query_variants(self):
        from library.metadata.matcher import _lookup_romless_by_name

        game = self._romless_game(
            "test_romless_query_variant",
            "1941: Counter Attack",
        )
        client = Mock()
        client.search_game.side_effect = lambda query: (
            [
                {
                    "id": 39873,
                    "name": "1941 - Counter Attack",
                    "all_names": [],
                    "system_id": 31,
                }
            ]
            if query == "1941 - Counter Attack"
            else []
        )

        result = _lookup_romless_by_name(client, game)

        assert result is not None
        assert result.screenscraper_id == 39873

    @patch("library.metadata.matcher.ScreenScraperClient")
    @patch("library.lookup.screenscraper.ScreenScraperLookupService._get_client")
    def test_rom_backed_game_never_issues_unconstrained_call(
        self, mock_get_client, mock_client_class
    ):
        """The unconstrained probe is reserved for games with zero ROMs."""
        from library.lookup.screenscraper import _save_to_cache
        from library.metadata.matcher import fetch_metadata_for_game

        game = _make_game_with_roms(
            "test_rombacked",
            "Some Game",
            [{"file_path": "/roms/x/Some Game.sms", "crc32": "cccccccc"}],
        )
        _save_to_cache("crc", "cccccccc", 12, None)

        mock_client = Mock()
        mock_client.has_credentials.return_value = True

        def search_side_effect(name, system_id=None):
            assert system_id is not None, "unconstrained call for ROM-backed game"
            return []

        mock_client.search_game.side_effect = search_side_effect
        mock_client.search_by_crc.return_value = None
        mock_client.search_by_romnom.return_value = None
        mock_get_client.return_value = mock_client
        mock_client_class.return_value = mock_client
        assert fetch_metadata_for_game(game) is None

    @patch("library.metadata.matcher.ScreenScraperClient")
    @patch("library.lookup.screenscraper.ScreenScraperLookupService._get_client")
    def test_romless_near_title_rejected(
        self, mock_get_client, mock_client_class, tmp_path
    ):
        """Only normalized-title equality accepts; near titles stay unmatched."""
        from library.models import Setting
        from library.metadata.matcher import fetch_metadata_for_game

        Setting.objects.update_or_create(
            key="metadata_image_path", defaults={"value": str(tmp_path)}
        )
        game = self._romless_game("test_romless2", "Halo: Reach")

        mock_client = Mock()
        mock_client.has_credentials.return_value = True

        def search_side_effect(name, system_id=None):
            if system_id is None:
                return [
                    {
                        "id": 40817,
                        "name": "Halo: Reachfire",
                        "all_names": [],
                        "system_id": 33,
                    }
                ]
            return []

        mock_client.search_game.side_effect = search_side_effect
        mock_get_client.return_value = mock_client
        mock_client_class.return_value = mock_client

        assert fetch_metadata_for_game(game) is None


@pytest.mark.django_db
class TestIdentityFromRomStem:
    """P5: the name-search identity comes from the parsed ROM filename."""

    @patch("library.metadata.matcher.ScreenScraperClient")
    @patch("library.lookup.screenscraper.ScreenScraperLookupService._get_client")
    def test_identity_built_from_rom_stem_not_poisoned_game_name(
        self, mock_get_client, mock_client_class, tmp_path
    ):
        from library.models import Setting
        from library.lookup.screenscraper import _save_to_cache
        from library.metadata.matcher import fetch_metadata_for_game

        Setting.objects.update_or_create(
            key="metadata_image_path", defaults={"value": str(tmp_path)}
        )
        game = _make_game_with_roms(
            "test_stem_identity",
            "091 Some Junk Suffix",
            [
                {
                    "file_path": "/roms/snes/Wonder Project J (Japan).sfc",
                    "crc32": "dddddddd",
                }
            ],
        )
        _save_to_cache("crc", "dddddddd", 12, None)

        mock_client = Mock()
        mock_client.has_credentials.return_value = True
        queries = []

        def search_side_effect(name, system_id=None):
            queries.append(name)
            if name == "Wonder Project J":
                return [
                    {
                        "id": 31234,
                        "name": "Wonder Project J",
                        "all_names": [],
                        "system_id": 12,
                    }
                ]
            return []

        mock_client.search_game.side_effect = search_side_effect
        mock_client.search_by_crc.return_value = None
        mock_client.search_by_romnom.return_value = None
        mock_client.get_game_info.return_value = {
            "id": "31234",
            "name": "Wonder Project J",
        }
        mock_get_client.return_value = mock_client
        mock_client_class.return_value = mock_client

        metadata = fetch_metadata_for_game(game)

        assert metadata is not None
        assert game.name not in queries
        assert "Wonder Project J" in queries


@pytest.mark.django_db
class TestStage3AMetadataRegressions:
    """Test-first regressions for Stage 3A metadata, client, throttling & path fixes."""

    def test_apply_metadata_does_not_resurrect_deleted_game(self, tmp_path):
        """apply_metadata_to_game returns False instead of resurrecting a deleted game."""
        from library.metadata.matcher import apply_metadata_to_game
        from library.models import Game, Setting, System

        Setting.set("metadata_image_path", str(tmp_path))
        system = System.objects.create(
            name="Resurrect Test", slug="resurrect-test", extensions=[".rom"], folder_names=[]
        )
        game = Game.objects.create(name="Vanished Game", system=system)
        stale_pk = game.pk
        Game.objects.filter(pk=stale_pk).delete()

        result = apply_metadata_to_game(game, {"id": 999, "description": "Ghost"})

        assert result is False
        assert not Game.objects.filter(pk=stale_pk).exists()

    def test_apply_metadata_truncates_oversized_fields_and_coerces_none(self, tmp_path):
        """Oversized strings are safely truncated and None descriptions coerced to ''."""
        from library.metadata.matcher import apply_metadata_to_game
        from library.models import Game, Setting, System

        Setting.set("metadata_image_path", str(tmp_path))
        system = System.objects.create(
            name="Trunc Test", slug="trunc-test", extensions=[".rom"], folder_names=[]
        )
        game = Game.objects.create(name="Short Name", system=system)

        ok = apply_metadata_to_game(
            game,
            {
                "id": 777,
                "description": None,
                "developer": "D" * 300,
                "publisher": "P" * 300,
                "players": "1-99 " + "X" * 80,
                "_match_type": "crc32",
                "_screenscraper_name": "N" * 300,
            },
        )
        assert ok is True
        game.refresh_from_db()
        assert game.description == ""
        assert len(game.developer) == 200
        assert len(game.publisher) == 200
        assert len(game.players) == 50
        assert len(game.name) == 255

    def test_apply_metadata_propagates_unexpected_db_errors(self, tmp_path):
        """Unexpected DatabaseError must propagate rather than silently returning False."""
        from django.db import DatabaseError

        from library.metadata.matcher import apply_metadata_to_game
        from library.models import Game, Setting, System

        Setting.set("metadata_image_path", str(tmp_path))
        system = System.objects.create(
            name="DBErr Test", slug="dberr-test", extensions=[".rom"], folder_names=[]
        )
        game = Game.objects.create(name="DB Err Game", system=system)

        with patch.object(Game, "save", side_effect=DatabaseError("connection lost")):
            with pytest.raises(DatabaseError):
                apply_metadata_to_game(game, {"id": 888, "description": "Hello"})

    def test_fetch_does_not_save_early_and_apply_caches_under_new_name(self, tmp_path):
        """fetch_metadata_for_game does not write screenscraper_id/cache early;
        apply_metadata_to_game writes metadata.json under the post-rename name."""
        from library.lookup.base import LookupResult
        from library.metadata.matcher import (
            apply_metadata_to_game,
            fetch_metadata_for_game,
        )
        from library.models import Game, Setting, System

        Setting.set("metadata_image_path", str(tmp_path))
        system = System.objects.create(
            name="Rename Cache Test",
            slug="rename-cache-test",
            extensions=[".nes"],
            folder_names=[],
            screenscraper_ids=[3],
        )
        game = Game.objects.create(name="Old Hack Name", system=system)
        identified = LookupResult(
            name="Canonical Name",
            region="",
            revision="",
            tags=[],
            source="screenscraper",
            confidence=1.0,
            raw_name="Canonical Name (USA)",
            screenscraper_id=5555,
            match_type="crc32",
            matched_system_id=3,
        )
        mock_client = Mock()
        mock_client.get_game_info.return_value = {
            "id": "5555",
            "name": "Canonical Name",
            "description": "Great game",
        }
        with (
            patch("library.metadata.matcher.ScreenScraperClient", return_value=mock_client),
            patch("library.metadata.matcher._identify_game", return_value=identified),
        ):
            metadata = fetch_metadata_for_game(game)

        assert metadata is not None
        game.refresh_from_db()
        assert game.screenscraper_id is None
        assert not (tmp_path / "rename-cache-test" / "Old Hack Name" / "metadata.json").exists()

        assert apply_metadata_to_game(game, metadata) is True
        game.refresh_from_db()
        assert game.name == "Canonical Name"
        assert game.screenscraper_id == 5555
        assert not (tmp_path / "rename-cache-test" / "Old Hack Name" / "metadata.json").exists()
        assert (tmp_path / "rename-cache-test" / "Canonical Name" / "metadata.json").exists()

    def test_parse_screenscraper_name_preserves_slashes(self):
        """Titles with '/' must not be truncated by Path().name."""
        from library.metadata.matcher import parse_screenscraper_name

        assert parse_screenscraper_name("Pokemon Red/Blue")["name"] == "Pokemon Red/Blue"
        assert parse_screenscraper_name("Fate/stay night (Japan)")["name"] == "Fate/stay night"
        assert parse_screenscraper_name(".hack//Infection (USA)")["name"] == ".hack//Infection"
        assert parse_screenscraper_name("R/C Stunt Copter (USA)")["name"] == "R/C Stunt Copter"

    def test_rom_lookup_identity_preserves_manual_and_hasheous_names(self):
        """Manual and Hasheous-named games keep game.name instead of cryptic ROM stem."""
        from library.metadata.matcher import _rom_lookup_identity
        from library.models import Game, ROM, ROMSet, System

        system = System.objects.create(
            name="Identity Pref", slug="identity-pref", extensions=[".nes"], folder_names=[]
        )
        for source in (Game.SOURCE_MANUAL, "NoIntros", "Redump", Game.SOURCE_HASHEOUS):
            game = Game.objects.create(
                name=f"Chrono Trigger {source}", system=system, name_source=source
            )
            rs = ROMSet.objects.create(game=game)
            rom = ROM.objects.create(
                rom_set=rs,
                file_path="/roms/0042_cryptic.nes",
                file_name="0042_cryptic.nes",
                file_size=1,
            )
            assert _rom_lookup_identity(game, [rom]) == f"Chrono Trigger {source}"

    def test_rom_lookup_identity_passes_arcade_flag(self):
        """Arcade systems pass arcade=True so 2C0x prefix produces Vs. title."""
        from library.metadata.matcher import _rom_lookup_identity
        from library.models import Game, ROM, ROMSet, System

        arcade = System.objects.create(
            name="Arcade ID",
            slug="arcade-id",
            extensions=[".zip"],
            folder_names=[],
            archive_as_rom=True,
        )
        game = Game.objects.create(name="Gradius", system=arcade)
        rs = ROMSet.objects.create(game=game)
        rom = ROM.objects.create(
            rom_set=rs,
            file_path="/roms/arcade/2C04-01 Gradius.zip!gradius.rom",
            file_name="gradius.rom",
            archive_path="/roms/arcade/2C04-01 Gradius.zip",
            file_size=1,
        )
        assert _rom_lookup_identity(game, [rom]) == "Vs. Gradius"

    def test_search_by_romnom_includes_all_names_and_prefers_clean_region(self):
        """search_by_romnom includes all_names and picks clean preferred region name."""
        client = object.__new__(ScreenScraperClient)
        payload = {
            "response": {
                "jeu": {
                    "id": "100",
                    "systeme": {"id": "3"},
                    "noms": [
                        {"region": "wor", "text": "ZZZ(notgame):Snatcher"},
                        {"region": "jp", "text": "Snatcher JP"},
                        {"region": "us", "text": "Snatcher"},
                    ],
                }
            }
        }
        with patch.object(client, "_make_request", return_value=payload):
            result = client.search_by_romnom("snatcher.zip", 3)

        assert result is not None
        assert result["name"] == "Snatcher"
        assert "Snatcher" in result["all_names"]
        assert "Snatcher JP" in result["all_names"]

    def test_get_game_info_uses_region_priority_for_noms_and_dates(self):
        """noms and dates honor region priority (us/wor/eu over jp)."""
        client = object.__new__(ScreenScraperClient)
        payload = {
            "response": {
                "jeu": {
                    "id": "200",
                    "noms": [
                        {"region": "jp", "text": "Rockman"},
                        {"region": "eu", "text": "Mega Man EU"},
                        {"region": "us", "text": "Mega Man"},
                    ],
                    "dates": [
                        {"region": "jp", "text": "1987-12-17"},
                        {"region": "us", "text": "1987-12-01"},
                    ],
                    "synopsis": [
                        {"langue": "fr", "text": "Description FR"},
                        {"langue": "en", "text": "Description EN"},
                    ],
                    "developpeur": {"text": "Capcom"},
                    "editeur": {"text": "Capcom"},
                    "joueurs": {"text": "1"},
                    "genres": [],
                    "medias": [],
                }
            }
        }
        with patch.object(client, "_make_request", return_value=payload):
            info = client.get_game_info(200)

        assert info["name"] == "Mega Man"
        assert info["release_date"] == "1987-12-01"
        assert info["description"] == "Description EN"

    def test_get_game_info_handles_json_null_fields(self):
        """JSON null values for nested ScreenScraper fields must not crash."""
        client = object.__new__(ScreenScraperClient)
        payload = {
            "response": {
                "jeu": {
                    "id": "300",
                    "systeme": None,
                    "noms": [{"region": "us", "text": "Null Fields"}],
                    "synopsis": None,
                    "dates": None,
                    "developpeur": None,
                    "editeur": None,
                    "joueurs": None,
                    "genres": None,
                    "medias": None,
                    "note": None,
                }
            }
        }
        with patch.object(client, "_make_request", return_value=payload):
            info = client.get_game_info(300)

        assert info["id"] == "300"
        assert info["name"] == "Null Fields"
        assert info["developer"] == ""
        assert info["publisher"] == ""
        assert info["players"] == ""
        assert info["genres"] == []
        assert info["media"] == []
        assert info["rating"] is None

    def test_make_request_redacts_credentials_from_chained_traceback(self):
        """Chained urllib3 errors must not leak devpassword/sspassword in tracebacks."""
        import traceback
        import requests as req

        env = {
            "SCREENSCRAPER_USER": "leakuser",
            "SCREENSCRAPER_PASSWORD": "super-secret-sspass",
        }
        with (
            patch.dict(os.environ, env),
            patch("library.metadata.screenscraper.get_pause_until", return_value=None),
            patch("library.metadata.screenscraper.Setting.get", return_value=None),
        ):
            client = ScreenScraperClient()

        def raise_chained(*args, **kwargs):
            try:
                raise RuntimeError(
                    f"MaxRetryError url=/api2/jeuInfos.php?devpassword={client.devpassword}"
                    "&ssid=leakuser&sspassword=super-secret-sspass"
                )
            except RuntimeError as inner:
                raise req.exceptions.ConnectionError(
                    f"Connection failed: ?devpassword={client.devpassword}"
                    "&sspassword=super-secret-sspass"
                ) from inner

        with (
            patch("library.metadata.screenscraper.get_pause_until", return_value=None),
            patch.object(client, "_get", side_effect=raise_chained),
        ):
            with pytest.raises(req.exceptions.ConnectionError) as exc_info:
                client._make_request("jeuInfos", {"gameid": "1"})

        formatted = "".join(
            traceback.format_exception(
                type(exc_info.value), exc_info.value, exc_info.value.__traceback__
            )
        )
        assert "super-secret-sspass" not in formatted
        assert client.devpassword not in formatted
        assert "[REDACTED]" in formatted

    def test_set_pause_never_downgrades_longer_active_pause(self):
        """A shorter rate_limit pause must never downgrade an active daily_quota pause."""
        from library.metadata.screenscraper import get_pause, set_pause

        quota_until = set_pause("daily_quota")
        returned_until = set_pause("rate_limit")

        assert returned_until == quota_until
        pause = get_pause()
        assert pause is not None
        assert pause.reason == "daily_quota"
        assert pause.until == quota_until

    def test_validate_credentials_403_and_rate_limited(self):
        """HTTP 403 returns (False, 'Invalid credentials'); rate limit returns (None, msg)."""
        import requests as req

        from library.metadata.screenscraper import (
            ScreenScraperRateLimited,
            validate_credentials,
        )
        from django.utils import timezone

        env = {"SCREENSCRAPER_USER": "u", "SCREENSCRAPER_PASSWORD": "p"}
        with patch.dict(os.environ, env):
            with patch.object(
                ScreenScraperClient,
                "_make_request",
                side_effect=req.exceptions.HTTPError("403 Client Error: Forbidden"),
            ):
                is_valid, err = validate_credentials()
            assert is_valid is False
            assert err == "Invalid credentials"

            with patch.object(
                ScreenScraperClient,
                "_make_request",
                side_effect=ScreenScraperRateLimited(timezone.now()),
            ):
                is_valid, err = validate_credentials()
            assert is_valid is None
            assert err is not None

    def test_get_game_cache_path_blocks_dot_traversal(self, tmp_path):
        """Game names '.' and '..' must never escape the system cache directory."""
        from library.metadata.matcher import _get_game_cache_path
        from library.models import Game, System

        system = System.objects.create(
            name="Traversal", slug="traversal", extensions=[".rom"], folder_names=[]
        )
        system_dir = (tmp_path / "traversal").resolve()
        for bad_name in (".", "..", "../escape"):
            game = Game(name=bad_name, system=system)
            cache_path = _get_game_cache_path(game, str(tmp_path))
            assert cache_path.parent.resolve().is_relative_to(system_dir)
            assert cache_path.parent.resolve() != system_dir

    def test_download_system_icon_ignores_icon_tmp_and_tracks_new_downloads(self, tmp_path):
        """_download_system_icon ignores icon.tmp and icons_downloaded counts only new files."""
        from library.metadata.matcher import fetch_system_metadata_for_job
        from library.models import Game, Setting, System

        Setting.set("metadata_image_path", str(tmp_path))
        system = System.objects.create(
            name="Icon Test",
            slug="icon-test",
            extensions=[".ico"],
            folder_names=[],
            screenscraper_ids=[9876],
        )
        Game.objects.create(name="Icon Game", system=system)

        sys_dir = tmp_path / "systems" / "icon-test"
        sys_dir.mkdir(parents=True)
        (sys_dir / "icon.tmp").write_bytes(b"stale partial")

        mock_client = Mock()
        mock_client.get_systems_list.return_value = [
            {
                "id": 9876,
                "name": "Icon Test",
                "release_year": "1999",
                "icon_url": "https://example.invalid/icon.png",
            }
        ]

        def fake_download(url, save_path):
            with open(save_path, "wb") as f:
                f.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
            return ".png"

        mock_client.download_image.side_effect = fake_download

        with patch("library.metadata.matcher.ScreenScraperClient", return_value=mock_client):
            first = fetch_system_metadata_for_job()
            second = fetch_system_metadata_for_job()

        assert first["icons_downloaded"] == 1
        assert (sys_dir / "icon.png").exists()
        assert second["icons_downloaded"] == 0

    def test_create_wheel_mini_clamps_narrow_width_to_at_least_1(self, tmp_path):
        """Very tall/narrow images must clamp new_width >= 1 instead of failing resize."""
        from PIL import Image

        from library.metadata.matcher import create_wheel_mini

        tall = tmp_path / "wheel.png"
        Image.new("RGBA", (1, 500), color="red").save(tall)

        mini = create_wheel_mini(tall, target_height=48)
        assert mini is not None
        with Image.open(mini) as img:
            assert img.width == 1
            assert img.height == 48


@pytest.mark.django_db
class TestStage3AMetadataFollowups:
    """Stage 3A behaviour without a reproducing test from the audit."""

    def test_stored_files_get_normal_permissions(self, tmp_path):
        """Atomic saves leave 0o666 & ~umask files, readable by NAS shares and the hub."""
        from PIL import Image

        from library.metadata.matcher import (
            create_wheel_mini,
            download_images_for_game,
            fetch_system_metadata_for_job,
            save_metadata_cache,
        )
        from library.models import Game, Setting, System

        old_umask = os.umask(0o022)
        try:
            Setting.set("metadata_image_path", str(tmp_path))
            system = System.objects.create(
                name="Perm", slug="perm", extensions=[".rom"], folder_names=[],
                screenscraper_ids=[4321],
            )
            game = Game.objects.create(name="Perm Game", system=system)
            save_metadata_cache(game, {"id": 1})

            def fake_download(url, save_path):
                Image.new("RGB", (40, 20)).save(save_path, format="PNG")
                return ".png"

            client = Mock()
            client.download_image.side_effect = fake_download
            client.get_systems_list.return_value = [
                {"id": 4321, "release_year": "", "icon_url": "https://x.invalid/i"}
            ]
            with patch("library.metadata.matcher.ScreenScraperClient", return_value=client):
                download_images_for_game(game, [{"type": "wheel", "url": "https://x.invalid/w"}])
                fetch_system_metadata_for_job()
            wheel = tmp_path / "perm" / "Perm Game" / "wheel.png"
            create_wheel_mini(wheel)
        finally:
            os.umask(old_umask)

        stored = [
            tmp_path / "perm" / "Perm Game" / "metadata.json",
            wheel,
            tmp_path / "perm" / "Perm Game" / "wheel-mini.png",
            tmp_path / "systems" / "perm" / "icon.png",
        ]
        for path in stored:
            assert path.stat().st_mode & 0o777 == 0o644, path
        assert not list(tmp_path.rglob("*.tmp"))

    def test_apply_metadata_refreshes_instance_and_caches_merge_target(self, tmp_path):
        """A merge sends the metadata and metadata.json to the game holding the ID."""
        from library.metadata.matcher import apply_metadata_to_game
        from library.models import Game, Setting, System

        Setting.set("metadata_image_path", str(tmp_path))
        system = System.objects.create(
            name="Merge Apply", slug="merge-apply", extensions=[".rom"], folder_names=[]
        )
        target = Game.objects.create(name="Holder", system=system, screenscraper_id=42)
        dup = Game.objects.create(name="Duplicate", system=system)

        assert apply_metadata_to_game(dup, {"id": "42", "developer": "Dev", "rating": "x"})

        assert not Game.objects.filter(pk=dup.pk).exists()
        target.refresh_from_db()
        assert target.developer == "Dev"
        assert target.rating is None
        assert (tmp_path / "merge-apply" / "Holder" / "metadata.json").exists()
        assert not (tmp_path / "merge-apply" / "Duplicate").exists()

    def test_apply_metadata_rename_is_visible_on_the_passed_instance(self, tmp_path):
        """Callers holding the game see the saved name (rematch reuses it)."""
        from library.metadata.matcher import apply_metadata_to_game
        from library.models import Game, Setting, System

        Setting.set("metadata_image_path", str(tmp_path))
        system = System.objects.create(
            name="Rename Inst", slug="rename-inst", extensions=[".rom"], folder_names=[]
        )
        game = Game.objects.create(name="old name", system=system)
        metadata = {
            "id": 5,
            "_match_type": "romnom",
            "_screenscraper_name": "New Name (USA)",
            "release_date": "1991-11",
            "genres": ["Action / Platform"],
        }

        assert apply_metadata_to_game(game, metadata)
        assert game.name == "New Name"
        assert game.name_source == Game.SOURCE_SCREENSCRAPER
        assert str(game.release_date) == "1991-11-01"
        assert [g.name for g in game.genres.all()] == ["Action / Platform"]

    def test_validate_credentials_unreachable_is_unknown_not_invalid(self):
        """Network failures and odd answers must not mark credentials invalid."""
        import requests as req

        from library.metadata.screenscraper import validate_credentials

        env = {"SCREENSCRAPER_USER": "u", "SCREENSCRAPER_PASSWORD": "p"}
        with patch.dict(os.environ, env):
            with patch.object(
                ScreenScraperClient,
                "_make_request",
                side_effect=req.exceptions.ConnectionError("timed out"),
            ):
                assert validate_credentials()[0] is None
            with patch.object(
                ScreenScraperClient, "_make_request", return_value={"response": {}}
            ):
                assert validate_credentials()[0] is None
            with patch.object(
                ScreenScraperClient,
                "_make_request",
                return_value={"response": {"ssuser": {"id": "u"}}},
            ):
                assert validate_credentials() == (True, None)

    def test_set_pause_upgrades_to_a_longer_pause(self):
        """A quota pause replaces a shorter rate-limit pause."""
        from library.metadata.screenscraper import get_pause, set_pause

        short = set_pause("rate_limit")
        long = set_pause("daily_quota")

        assert long > short
        pause = get_pause()
        assert pause is not None and pause.reason == "daily_quota"

    def test_urllib3_request_logs_are_redacted(self, all_logs):
        """urllib3 logs whole request URLs at DEBUG; credentials must not reach logs."""
        import logging

        import library.metadata.screenscraper  # noqa: F401  (installs the filter)

        logging.getLogger("urllib3.connectionpool").debug(
            '%s://%s:%s "%s %s %s" %s %s',
            "https", "api.screenscraper.fr", 443, "GET",
            "/api2/jeuInfos.php?devid=d&devpassword=dev-secret&ssid=u&sspassword=user-secret",
            "HTTP/1.1", 200, None,
        )

        assert "dev-secret" not in all_logs.text
        assert "user-secret" not in all_logs.text
        assert "[REDACTED]" in all_logs.text


class TestHttpSession:
    """The pooled session is per thread and is replaced after idling."""

    def test_each_thread_gets_its_own_session(self):
        import threading

        from library.lookup.session import http_session

        sessions = []
        threads = [
            threading.Thread(target=lambda: sessions.append(http_session()))
            for _ in range(2)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert http_session() is http_session()
        assert len({id(s) for s in sessions} | {id(http_session())}) == 3

    def test_idle_session_is_replaced_and_keeps_no_cookies(self, monkeypatch):
        import requests as req
        from requests.cookies import MockRequest, create_cookie

        from library.lookup import session as session_mod

        first = session_mod.http_session()
        request = req.Request("GET", "https://api.screenscraper.fr/api2/x.php").prepare()
        cookie = create_cookie("PHPSESSID", "abc", domain="api.screenscraper.fr")
        assert not first.cookies.get_policy().set_ok(cookie, MockRequest(request))
        monkeypatch.setattr(session_mod, "MAX_IDLE_SECONDS", -1)

        assert session_mod.http_session() is not first


class TestGameNameRegion:
    """Names: ScreenScraper's own title ("ss") first; dates: region ranking."""

    @staticmethod
    def client() -> ScreenScraperClient:
        return object.__new__(ScreenScraperClient)

    def test_screenscraper_title_beats_region_names(self):
        """Real cached entries: the wor/eu spelling is not ScreenScraper's title."""
        arduventure = [
            {"region": "ss", "text": "Arduventure - Trial of the Blade"},
            {"region": "wor", "text": "Arudventure - Trail of the Blade"},
        ]
        gauntlet = [
            {"region": "eu", "text": "Gauntlet"},
            {"region": "ss", "text": "Gauntlet (U.S. Gold)"},
        ]
        client = self.client()
        with patch.object(
            ScreenScraperClient,
            "_make_request",
            return_value={"response": {"jeu": {"id": "5", "noms": arduventure}}},
        ):
            assert client.search_by_crc("deadbeef", 263)["name"] == (
                "Arduventure - Trial of the Blade"
            )
        with patch.object(
            ScreenScraperClient,
            "_make_request",
            return_value={"response": {"jeux": [{"id": "6", "noms": gauntlet}]}},
        ):
            assert client.search_game("Gauntlet", 1)[0]["name"] == "Gauntlet (U.S. Gold)"

    def test_placeholder_screenscraper_title_yields_to_a_clean_name(self):
        noms = [
            {"region": "ss", "text": "ZZZ(notgame):Snatcher"},
            {"region": "jp", "text": "Snatcher JP"},
            {"region": "us", "text": "Snatcher"},
        ]
        with patch.object(
            ScreenScraperClient,
            "_make_request",
            return_value={"response": {"jeu": {"id": "7", "noms": noms}}},
        ):
            assert self.client().search_by_romnom("snatcher.zip", 3)["name"] == "Snatcher"

    def test_game_info_name_uses_ss_but_dates_use_regions(self):
        payload = {
            "response": {
                "jeu": {
                    "id": "8",
                    "noms": [
                        {"region": "wor", "text": "Rockman World"},
                        {"region": "ss", "text": "Mega Man"},
                    ],
                    "dates": [
                        {"region": "ss", "text": "1987-12-17"},
                        {"region": "us", "text": "1987-12-01"},
                    ],
                    "medias": [],
                }
            }
        }
        with patch.object(ScreenScraperClient, "_make_request", return_value=payload):
            info = self.client().get_game_info(8)

        assert info["name"] == "Mega Man"
        assert info["release_date"] == "1987-12-01"


@pytest.mark.django_db(transaction=True)
def test_concurrent_jobs_merging_the_same_pair_do_not_deadlock(tmp_path):
    """Two metadata jobs, one per duplicate game, both find the other game.

    Each job used to lock its own row, then merge_games locked the pair in
    pk order: the job of the higher pk waited for the lower row while the
    other job held it and waited for the higher one (deadlock). Both rows
    are now locked in pk order before deciding.
    """
    import threading

    from django.db import connection

    from library.metadata import matcher
    from library.models import Game, Setting, System

    Setting.set("metadata_image_path", str(tmp_path))
    system = System.objects.create(
        name="Deadlock Test", slug="deadlock-test", extensions=[".rom"], folder_names=[]
    )
    low = Game.objects.create(name="Duplicate A", system=system, screenscraper_id=4321)
    high = Game.objects.create(name="Duplicate B", system=system, screenscraper_id=4321)

    both_deciding = threading.Barrier(2, timeout=2)
    real_merge = matcher.merge_games

    def merge_when_both_decided(canonical, duplicate):
        try:
            both_deciding.wait()
        except threading.BrokenBarrierError:
            pass  # the other job waits for our locks: nothing to line up with
        return real_merge(canonical, duplicate)

    errors: list[Exception] = []

    def job(pk: int) -> None:
        try:
            matcher.apply_metadata_to_game(
                Game.objects.get(pk=pk), {"id": 4321, "description": "Merged"}
            )
        except Exception as exc:  # noqa: BLE001 - the test reports it
            errors.append(exc)
        finally:
            connection.close()

    with patch.object(matcher, "merge_games", side_effect=merge_when_both_decided):
        threads = [threading.Thread(target=job, args=(pk,)) for pk in (high.pk, low.pk)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

    assert errors == []
    survivors = Game.objects.filter(screenscraper_id=4321)
    assert survivors.count() == 1
    assert survivors.get().description == "Merged"


@pytest.mark.parametrize(
    "error, message",
    [
        ("Timeout", "ScreenScraper could not be reached"),
        ("ConnectionError", "ScreenScraper could not be reached"),
        ("HTTPError", "ScreenScraper could not check the credentials (HTTP 503)"),
    ],
)
def test_validate_credentials_unanswered_messages_quote_no_request(error, message):
    """The request URL carries the credentials: messages never quote it."""
    import requests as req

    from library.metadata.screenscraper import validate_credentials

    exc = getattr(req.exceptions, error)(
        "503 Server Error: for url: https://api.screenscraper.fr/api2/"
        "ssuserInfos.php?ssid=[REDACTED]&sspassword=[REDACTED]"
    )
    env = {"SCREENSCRAPER_USER": "u", "SCREENSCRAPER_PASSWORD": "p"}
    with (
        patch.dict(os.environ, env),
        patch("library.metadata.screenscraper.Setting.get", return_value=None),
        patch.object(ScreenScraperClient, "_make_request", side_effect=exc),
    ):
        assert validate_credentials() == (None, message)
