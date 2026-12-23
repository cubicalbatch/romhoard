"""Test-first regression suite for Stage 3C romcollections fixes and improvements."""

import io
import json
import os
import time
import zipfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from PIL import Image

from devices.models import Device
from library.models import DownloadJob, Game, GameImage, Genre, MetadataJob, ROM, ROMSet, SendJob, Setting, System
from romcollections.cover_utils import (
    _add_drop_shadow,
    atomic_write_bytes,
    get_collection_cover_path,
    get_sample_game_images,
    resize_cover_image,
)
from romcollections.models import Collection, CollectionEntry, CoverJob, ExportJob
from romcollections.serializers import (
    ImportError as SerializerImportError,
    _apply_metadata_to_game,
    import_collection,
    import_collection_with_images,
    validate_collection_zip,
    validate_import_data,
)
from romcollections.tasks import (
    cleanup_old_cover_jobs,
    create_collection_export,
    generate_collection_cover,
    maybe_generate_cover,
    process_cover_upload,
)
from romcollections.views import _is_collection_zip_url


def _make_png_bytes(width: int = 8, height: int = 8, color=(255, 0, 0, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _make_image_bytes(image_format: str) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (0, 128, 255)).save(buf, format=image_format)
    return buf.getvalue()


def _bad_checksum_png() -> bytes:
    """A PNG whose pixel data no longer matches its checksum."""
    data = bytearray(_make_png_bytes())
    data[data.index(b"IDAT") + 6] ^= 0xFF
    return bytes(data)


def _base_payload(slug="test-col", name="Test Col", creator="alice", entries=None, **extra):
    col = {"slug": slug, "name": name, "creator": creator}
    col.update(extra)
    return {
        "romhoard_collection": {"version": "1.0"},
        "collection": col,
        "entries": entries if entries is not None else [],
    }


def _make_system(slug="snes", name="Super Nintendo", ss_ids=None):
    system, _ = System.objects.get_or_create(
        slug=slug,
        defaults={
            "name": name,
            "extensions": [".sfc"],
            "folder_names": [slug.upper(), slug],
            "screenscraper_ids": ss_ids if ss_ids is not None else [4],
        },
    )
    if ss_ids is not None and system.screenscraper_ids != ss_ids:
        system.screenscraper_ids = ss_ids
        system.save(update_fields=["screenscraper_ids"])
    return system


def _make_playable_game(system, name, tmp_path=None, rating=None):
    game = Game.objects.create(name=name, system=system, rating=rating)
    romset = ROMSet.objects.create(game=game, region="USA")
    game.default_rom_set = romset
    game.save(update_fields=["default_rom_set"])
    if tmp_path is not None:
        rom_file = tmp_path / f"{name}.sfc"
        rom_file.write_bytes(b"ROMDATA")
        ROM.objects.create(
            rom_set=romset,
            file_path=str(rom_file),
            file_name=rom_file.name,
            file_size=7,
        )
    return game


# ---------------------------------------------------------------------------
# 1. manage.py import_collection --with-images & absolute globs
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestImportCollectionCommand:
    def test_with_images_imports_zip_without_crash(self, tmp_path, settings):
        settings.IMAGE_STORAGE_PATH = str(tmp_path / "imgs")
        system = _make_system()
        game = Game.objects.create(name="Chrono Trigger", system=system)

        zip_path = tmp_path / "chrono.zip"
        payload = _base_payload(
            slug="chrono-cmd",
            name="Chrono Cmd",
            entries=[{"game_name": "Chrono Trigger", "system_slug": "snes", "position": 0}],
        )
        with zipfile.ZipFile(zip_path, "w") as zipf:
            zipf.writestr("collection.json", json.dumps(payload))
            zipf.writestr("images/Chrono Trigger_snes/cover.png", _make_png_bytes())

        stdout = io.StringIO()
        stderr = io.StringIO()
        call_command("import_collection", str(zip_path), "--with-images", stdout=stdout, stderr=stderr)

        assert stderr.getvalue() == "", f"Command reported errors: {stderr.getvalue()}"
        assert Collection.objects.filter(creator="alice", slug="chrono-cmd").exists()
        assert GameImage.objects.filter(game=game, image_type="cover").exists()

    def test_with_images_blocks_zip_traversal(self, tmp_path, settings):
        settings.IMAGE_STORAGE_PATH = str(tmp_path / "imgs")
        zip_path = tmp_path / "evil.zip"
        payload = _base_payload(slug="evil-cmd", name="Evil Cmd")
        with zipfile.ZipFile(zip_path, "w") as zipf:
            zipf.writestr("collection.json", json.dumps(payload))
            zipf.writestr("../escaped.txt", "pwned")

        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.object(zipfile.ZipFile, "extractall", side_effect=AssertionError("extractall must not be called")):
            call_command("import_collection", str(zip_path), "--with-images", stdout=stdout, stderr=stderr)

        assert not Collection.objects.filter(slug="evil-cmd").exists()
        assert "suspicious" in stderr.getvalue().lower()

    def test_absolute_glob_pattern_works(self, tmp_path):
        p1 = tmp_path / "a.json"
        p1.write_text(json.dumps(_base_payload(slug="glob-a", name="Glob A")), encoding="utf-8")
        p2 = tmp_path / "b.json"
        p2.write_text(json.dumps(_base_payload(slug="glob-b", name="Glob B")), encoding="utf-8")

        call_command("import_collection", str(tmp_path / "*.json"), stdout=io.StringIO())

        assert Collection.objects.filter(slug="glob-a").exists()
        assert Collection.objects.filter(slug="glob-b").exists()


# ---------------------------------------------------------------------------
# 2. Download Selected & Send Selected on collection detail
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestDownloadAndSendSelectedEntries:
    def test_download_collection_scopes_to_entry_ids(self, client, tmp_path):
        system = _make_system()
        g1 = _make_playable_game(system, "Game One", tmp_path)
        g2 = _make_playable_game(system, "Game Two", tmp_path)
        _make_playable_game(system, "Game Three", tmp_path)

        col = Collection.objects.create(creator="alice", slug="sel-dl", name="Sel DL")
        e1 = CollectionEntry.objects.create(collection=col, game_name="Game One", system_slug="snes", position=0)
        e2 = CollectionEntry.objects.create(collection=col, game_name="Game Two", system_slug="snes", position=1)
        CollectionEntry.objects.create(collection=col, game_name="Game Three", system_slug="snes", position=2)

        url = reverse("romcollections:download_collection", args=["alice", "sel-dl"])

        # Two selected entries -> bundle job with ONLY those 2 games
        with patch("romcollections.views.create_download_bundle.configure") as mock_cfg:
            mock_cfg.return_value.defer.return_value = 101
            resp = client.post(url, json.dumps({"entry_ids": [e1.pk, e2.pk]}), content_type="application/json")
        assert resp.status_code == 200
        job = DownloadJob.objects.get(pk=resp.json()["job_id"])
        assert sorted(job.game_ids) == sorted([g1.pk, g2.pk])

        # Single selected entry -> redirect_url for just g1
        resp_single = client.post(url, json.dumps({"entry_ids": [e1.pk]}), content_type="application/json")
        assert resp_single.status_code == 200
        assert resp_single.json()["redirect_url"] == reverse("library:download_game", args=[g1.pk])

        # Invalid entry_ids -> 400 JSON
        resp_bad = client.post(url, json.dumps({"entry_ids": ["nope"]}), content_type="application/json")
        assert resp_bad.status_code == 400
        assert "error" in resp_bad.json()

    def test_send_collection_scopes_to_entry_ids(self, client, tmp_path):
        system = _make_system()
        g1 = _make_playable_game(system, "Send One", tmp_path)
        _make_playable_game(system, "Send Two", tmp_path)

        col = Collection.objects.create(creator="alice", slug="sel-send", name="Sel Send")
        e1 = CollectionEntry.objects.create(collection=col, game_name="Send One", system_slug="snes", position=0)
        CollectionEntry.objects.create(collection=col, game_name="Send Two", system_slug="snes", position=1)

        device = Device.objects.create(
            name="Deck",
            slug="deck",
            has_wifi=True,
            transfer_type="ftp",
            transfer_host="127.0.0.1",
            transfer_port=21,
            transfer_user="u",
            transfer_password="p",
            root_path="/roms",
        )

        url = reverse("romcollections:send_collection", args=["alice", "sel-send"])
        with patch("romcollections.views.run_send_upload.configure") as mock_cfg:
            mock_cfg.return_value.defer.return_value = 202
            resp = client.post(
                url,
                json.dumps({"device_id": device.pk, "entry_ids": [e1.pk]}),
                content_type="application/json",
            )
        assert resp.status_code == 200
        job = SendJob.objects.get(pk=resp.json()["job_id"])
        assert job.game_ids == [g1.pk]

        resp_bad = client.post(
            url,
            json.dumps({"device_id": device.pk, "entry_ids": "bad"}),
            content_type="application/json",
        )
        assert resp_bad.status_code == 400
        assert "error" in resp_bad.json()


# ---------------------------------------------------------------------------
# 3. IMAGE_STORAGE_PATH & metadata_image_path single source of truth
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestImageStorageSingleSourceOfTruth:
    def test_serializers_and_cover_utils_respect_db_and_env_storage_path(self, tmp_path, settings):
        system = _make_system()
        game = Game.objects.create(name="Path Test Game", system=system)

        env_dir = tmp_path / "env_images"
        db_dir = tmp_path / "db_images"
        settings.IMAGE_STORAGE_PATH = str(env_dir)
        settings.ROM_LIBRARY_ROOT = ""
        settings.MEDIA_ROOT = ""

        # First verify IMAGE_STORAGE_PATH is used when DB setting absent
        cover_path_env = get_collection_cover_path("env-col", collection_id=1)
        assert str(cover_path_env).startswith(str(env_dir))

        # Now set DB Setting metadata_image_path (highest precedence)
        Setting.set("metadata_image_path", str(db_dir))
        cover_path_db = get_collection_cover_path("db-col", collection_id=2)
        assert str(cover_path_db).startswith(str(db_dir))

        # And ZIP import stores game images under metadata_image_path
        zip_path = tmp_path / "path_test.zip"
        payload = _base_payload(
            slug="path-col",
            name="Path Col",
            entries=[{"game_name": "Path Test Game", "system_slug": "snes", "position": 0}],
        )
        with zipfile.ZipFile(zip_path, "w") as zipf:
            zipf.writestr("collection.json", json.dumps(payload))
            zipf.writestr("images/Path Test Game_snes/cover.png", _make_png_bytes())

        import_collection_with_images(str(zip_path))
        img = GameImage.objects.get(game=game)
        assert Path(img.file_path).is_absolute()
        assert str(img.file_path).startswith(str(db_dir))


# ---------------------------------------------------------------------------
# 4. ZIP image import security, atomicity, long filename & metadata validation
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestZipSecurityAndValidation:
    @pytest.mark.parametrize("member,content", [
        ("images/XSS Game_snes/cover.svg", b"<svg onload=alert(1)></svg>"),
        ("images/XSS Game_snes/cover.html", b"<script>alert(1)</script>"),
        ("images/XSS Game_snes/cover.png", b"<html>not really a png</html>"),
        ("images/XSS Game_snes/cover.png", _bad_checksum_png()),
        ("cover.svg", b"<svg onload=alert(1)></svg>"),
        ("cover.png", b"corrupt not-a-png"),
    ])
    def test_bad_image_is_skipped_and_the_rest_imported(
        self, tmp_path, settings, member, content
    ):
        """One bad image costs that image, never the whole collection."""
        settings.IMAGE_STORAGE_PATH = str(tmp_path / "imgs")
        system = _make_system()
        game = Game.objects.create(name="XSS Game", system=system)

        zip_path = tmp_path / "xss.zip"
        payload = _base_payload(
            slug="xss-col",
            name="XSS Col",
            entries=[{"game_name": "XSS Game", "system_slug": "snes", "position": 0}],
        )
        with zipfile.ZipFile(zip_path, "w") as zipf:
            zipf.writestr("collection.json", json.dumps(payload))
            zipf.writestr(member, content)
            zipf.writestr("images/XSS Game_snes/screenshot.png", _make_png_bytes())

        assert validate_collection_zip(str(zip_path)).is_valid is True

        result = import_collection_with_images(str(zip_path))
        assert result["entries_imported"] == 1
        assert result["cover_imported"] is False
        assert [image.image_type for image in game.images.all()] == ["screenshot"]
        assert len(result["warnings"]) == 1
        assert member in result["warnings"][0]
        stored = [p.name for p in (tmp_path / "imgs").rglob("*") if p.is_file()]
        assert stored == ["XSS Game_screenshot.png"]

    def test_damaged_zip_member_is_skipped(self, tmp_path, settings):
        """A member whose ZIP checksum fails does not abort the import halfway."""
        settings.IMAGE_STORAGE_PATH = str(tmp_path / "imgs")
        game = Game.objects.create(name="Bit Rot", system=_make_system())
        payload = _base_payload(
            slug="bit-rot",
            entries=[{"game_name": "Bit Rot", "system_slug": "snes", "position": 0}],
        )
        png = _make_png_bytes()
        zip_path = tmp_path / "damaged.zip"
        with zipfile.ZipFile(zip_path, "w") as zipf:
            zipf.writestr("collection.json", json.dumps(payload))
            zipf.writestr("images/Bit Rot_snes/cover.png", png)
            zipf.writestr("games/Bit Rot_snes.json", '{"developer": "Intact"}')
        raw = zip_path.read_bytes()
        assert raw.count(png) == raw.count(b"Intact") == 1
        zip_path.write_bytes(
            raw.replace(png, _bad_checksum_png()).replace(b"Intact", b"Broken")
        )

        result = import_collection_with_images(str(zip_path))

        game.refresh_from_db()
        assert game.developer == ""
        assert result["images_imported"] == 0
        assert "images/Bit Rot_snes/cover.png" in result["warnings"][0]
        assert not game.images.exists()

    def test_oversized_image_is_skipped(self, tmp_path, settings):
        """Images are read into memory, so one member cannot be huge."""
        settings.IMAGE_STORAGE_PATH = str(tmp_path / "imgs")
        Game.objects.create(name="Huge", system=_make_system())
        payload = _base_payload(
            slug="huge",
            entries=[{"game_name": "Huge", "system_slug": "snes", "position": 0}],
        )
        zip_path = tmp_path / "huge.zip"
        with zipfile.ZipFile(zip_path, "w") as zipf:
            zipf.writestr("collection.json", json.dumps(payload))
            zipf.writestr("images/Huge_snes/cover.png", _make_png_bytes())

        with patch("romcollections.serializers.MAX_IMPORT_IMAGE_BYTES", 10):
            result = import_collection_with_images(str(zip_path))

        assert result["images_imported"] == 0
        assert "too large" in result["warnings"][0]

    def test_many_bad_images_give_one_warning(self, tmp_path, settings):
        settings.IMAGE_STORAGE_PATH = str(tmp_path / "imgs")
        Game.objects.create(name="Noisy", system=_make_system())
        payload = _base_payload(
            slug="noisy",
            entries=[{"game_name": "Noisy", "system_slug": "snes", "position": 0}],
        )
        zip_path = tmp_path / "noisy.zip"
        with zipfile.ZipFile(zip_path, "w") as zipf:
            zipf.writestr("collection.json", json.dumps(payload))
            for i in range(1, 9):
                zipf.writestr(f"images/Noisy_snes/screenshot_{i}.png", b"junk")

        result = import_collection_with_images(str(zip_path))

        assert len(result["warnings"]) == 1
        assert result["warnings"][0].startswith("Skipped 8 unusable image(s)")
        assert "and 5 more" in result["warnings"][0]

    @pytest.mark.parametrize("source", ["upload", "url"])
    def test_import_page_reports_skipped_images(
        self, client, tmp_path, settings, source
    ):
        settings.IMAGE_STORAGE_PATH = str(tmp_path / "imgs")
        Game.objects.create(name="Web Game", system=_make_system())
        payload = _base_payload(
            slug="web-col",
            name="Web Col",
            entries=[{"game_name": "Web Game", "system_slug": "snes", "position": 0}],
        )
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as zipf:
            zipf.writestr("collection.json", json.dumps(payload))
            zipf.writestr("images/Web Game_snes/cover.png", b"not an image")
            zipf.writestr("images/Web Game_snes/mix.svg", b"<svg/>")
        url = reverse("romcollections:import_collection")

        if source == "upload":
            uploaded = io.BytesIO(buffer.getvalue())
            uploaded.name = "web.zip"
            response = client.post(url, {"file": uploaded})
        else:
            with patch(
                "romhoard.url_fetch.fetch_zip_from_url",
                side_effect=lambda _url, dest: Path(dest).write_bytes(
                    buffer.getvalue()
                ),
            ):
                response = client.post(url, {"url": "https://example.com/web.zip"})

        assert response.status_code == 302
        assert Collection.objects.filter(creator="alice", slug="web-col").exists()
        shown = [
            (message.level_tag, str(message))
            for message in get_messages(response.wsgi_request)
        ]
        assert [tag for tag, _ in shown] == ["warning", "success"]
        assert shown[0][1].startswith("Skipped 2 unusable image(s)")
        assert "Web Col" in shown[1][1]

    @pytest.mark.parametrize("image_format", ["WEBP", "GIF", "BMP", "JPEG"])
    def test_every_library_image_format_imports(
        self, tmp_path, settings, image_format
    ):
        """Exports carry whatever the library holds, so all of it must re-import."""
        member = f"images/WebP Game_snes/cover.{image_format.lower()}"
        settings.IMAGE_STORAGE_PATH = str(tmp_path / "imgs")
        system = _make_system()
        game = Game.objects.create(name="WebP Game", system=system)

        zip_path = tmp_path / "webp.zip"
        payload = _base_payload(
            slug="webp-col",
            name="WebP Col",
            entries=[{"game_name": "WebP Game", "system_slug": "snes", "position": 0}],
        )
        with zipfile.ZipFile(zip_path, "w") as zipf:
            zipf.writestr("collection.json", json.dumps(payload))
            zipf.writestr(member, _make_image_bytes(image_format))

        validation = validate_collection_zip(str(zip_path))
        assert validation.is_valid is True
        assert validation.image_count == 1

        result = import_collection_with_images(str(zip_path))
        assert result["images_imported"] == 1
        assert GameImage.objects.filter(game=game, image_type="cover").exists()

    def test_decompression_bomb_skipped(self, tmp_path, settings):
        settings.IMAGE_STORAGE_PATH = str(tmp_path / "imgs")
        _make_system()
        zip_path = tmp_path / "bomb_img.zip"
        payload = _base_payload(
            slug="bomb-img",
            name="Bomb Img",
            entries=[{"game_name": "Bomb Game", "system_slug": "snes", "position": 0}],
        )
        with zipfile.ZipFile(zip_path, "w") as zipf:
            zipf.writestr("collection.json", json.dumps(payload))
            zipf.writestr("images/Bomb Game_snes/cover.png", _make_png_bytes())

        with patch("PIL.Image.open", side_effect=Image.DecompressionBombError("too big")):
            result = import_collection_with_images(str(zip_path))

        assert result["images_imported"] == 0
        assert "Bomb Game_snes/cover.png" in result["warnings"][0]

    def test_backslash_traversal_blocked_in_validate_and_import(self, tmp_path):
        zip_path = tmp_path / "bs_traversal.zip"
        payload = _base_payload(slug="bs-col", name="BS Col")
        with zipfile.ZipFile(zip_path, "w") as zipf:
            zipf.writestr("collection.json", json.dumps(payload))
            zipf.writestr("images\\..\\..\\evil.png", _make_png_bytes())

        validation = validate_collection_zip(str(zip_path))
        assert validation.is_valid is False

        with pytest.raises(SerializerImportError):
            import_collection_with_images(str(zip_path))

    def test_long_game_name_truncates_filename_within_255(self, tmp_path, settings):
        settings.IMAGE_STORAGE_PATH = str(tmp_path / "imgs")
        system = _make_system()
        long_name = "A" * 250
        game = Game.objects.create(name=long_name, system=system)

        zip_path = tmp_path / "long_name.zip"
        payload = _base_payload(
            slug="long-col",
            name="Long Col",
            entries=[{"game_name": long_name, "system_slug": "snes", "position": 0}],
        )
        with zipfile.ZipFile(zip_path, "w") as zipf:
            zipf.writestr("collection.json", json.dumps(payload))
            zipf.writestr(f"images/{long_name}_snes/screenshot_title.png", _make_png_bytes())

        result = import_collection_with_images(str(zip_path))
        assert result["images_imported"] == 1
        img = GameImage.objects.get(game=game)
        assert len(img.file_name) <= 255

    def test_apply_metadata_validates_types_and_truncates(self):
        system = _make_system()
        game = Game.objects.create(name="Meta Game", system=system)

        _apply_metadata_to_game(
            game,
            {
                "description": "Nice game",
                "genres": "NotAList",  # must be ignored, not iterated by char!
                "developer": "D" * 300,
                "publisher": "P" * 300,
                "players": "1" * 100,
                "rating": 88,
                "rating_source": None,  # must fall back to "imported", not crash NOT NULL
                "screenscraper_id": "not-an-int",
            },
        )
        game.refresh_from_db()
        assert game.genres.count() == 0
        assert len(game.developer) == 200
        assert len(game.publisher) == 200
        assert len(game.players) == 50
        assert game.rating == 88
        assert game.rating_source == "imported"
        assert game.screenscraper_id is None

        # Non-int/bool rating must be ignored
        game2 = Game.objects.create(name="Meta Game 2", system=system)
        _apply_metadata_to_game(game2, {"rating": True, "rating_source": "x" * 100})
        game2.refresh_from_db()
        assert game2.rating is None

    @pytest.mark.parametrize("bad_value", ["invalid_value_too_long_maybe", ["list"], None])
    def test_import_zip_validates_cover_source_and_generation_type(
        self, tmp_path, settings, bad_value
    ):
        settings.IMAGE_STORAGE_PATH = str(tmp_path / "imgs")
        zip_path = tmp_path / "bad_cover_meta.zip"
        payload = _base_payload(
            slug="bad-cover-meta",
            name="Bad Cover Meta",
            cover_source=bad_value,
            cover_generation_type=bad_value,
        )
        with zipfile.ZipFile(zip_path, "w") as zipf:
            zipf.writestr("collection.json", json.dumps(payload))
            zipf.writestr("cover.png", _make_png_bytes(50, 50))

        result = import_collection_with_images(str(zip_path))
        col = result["collection"]
        assert col.cover_source == Collection.COVER_SOURCE_UPLOADED
        assert col.cover_generation_type == Collection.COVER_TYPE_COVER


# ---------------------------------------------------------------------------
# 5. ROM-less placeholders excluded & JSON 400
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestRomlessPlaceholdersExcludedAndJsonErrors:
    def test_download_collection_excludes_romless_and_returns_json_400(self, client):
        system = _make_system()
        Game.objects.create(name="Placeholder Only", system=system)  # NO ROMSet!
        col = Collection.objects.create(creator="alice", slug="romless", name="Romless")
        CollectionEntry.objects.create(collection=col, game_name="Placeholder Only", system_slug="snes", position=0)

        url = reverse("romcollections:download_collection", args=["alice", "romless"])
        resp = client.post(url)
        assert resp.status_code == 400
        assert resp["Content-Type"].startswith("application/json")
        assert "error" in resp.json()

        # Adding 1 playable game should redirect directly to it (ignoring placeholder)
        playable = _make_playable_game(system, "Playable Game")
        CollectionEntry.objects.create(collection=col, game_name="Playable Game", system_slug="snes", position=1)
        resp2 = client.post(url)
        assert resp2.status_code == 200
        assert resp2.json()["redirect_url"] == reverse("library:download_game", args=[playable.pk])

    def test_download_multi_excludes_romless_and_returns_json_400(self, client):
        system = _make_system()
        Game.objects.create(name="Placeholder Multi", system=system)  # NO ROMSet!
        col = Collection.objects.create(creator="alice", slug="romless-m", name="Romless M")
        CollectionEntry.objects.create(collection=col, game_name="Placeholder Multi", system_slug="snes", position=0)

        url = reverse("romcollections:download_multi_collections")
        resp = client.post(url, json.dumps({"collection_ids": [col.pk]}), content_type="application/json")
        assert resp.status_code == 400
        assert resp["Content-Type"].startswith("application/json")
        assert "error" in resp.json()

        resp_bad = client.post(url, "not-json", content_type="application/json")
        assert resp_bad.status_code == 400
        assert resp_bad["Content-Type"].startswith("application/json")
        assert "error" in resp_bad.json()

    def test_send_collection_excludes_romless_placeholder(self, client, tmp_path):
        system = _make_system()
        playable = _make_playable_game(system, "Playable Send", tmp_path)
        Game.objects.create(name="Placeholder Send", system=system)  # NO ROMSet!

        col = Collection.objects.create(creator="alice", slug="send-romless", name="Send Romless")
        CollectionEntry.objects.create(collection=col, game_name="Playable Send", system_slug="snes", position=0)
        CollectionEntry.objects.create(collection=col, game_name="Placeholder Send", system_slug="snes", position=1)

        device = Device.objects.create(
            name="Deck2",
            slug="deck2",
            has_wifi=True,
            transfer_type="ftp",
            transfer_host="127.0.0.1",
            transfer_port=21,
            transfer_user="u",
            transfer_password="p",
            root_path="/roms",
        )
        url = reverse("romcollections:send_collection", args=["alice", "send-romless"])
        with patch("romcollections.views.run_send_upload.configure") as mock_cfg:
            mock_cfg.return_value.defer.return_value = 203
            resp = client.post(url, json.dumps({"device_id": device.pk}), content_type="application/json")
        assert resp.status_code == 200
        job = SendJob.objects.get(pk=resp.json()["job_id"])
        assert job.game_ids == [playable.pk]


# ---------------------------------------------------------------------------
# 6. collection_picker slug collision across creators
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestCollectionPickerSlugCollision:
    def test_same_slug_different_creators_uses_ids(self, client):
        alice_col = Collection.objects.create(creator="alice", slug="shared-slug", name="Alice Picks")
        bob_col = Collection.objects.create(creator="bob", slug="shared-slug", name="Bob Picks")
        CollectionEntry.objects.create(collection=alice_col, game_name="Super Metroid", system_slug="snes", position=0)

        resp = client.get(
            reverse("romcollections:collection_picker"),
            {"game_name": "Super Metroid", "system_slug": "snes"},
        )
        assert resp.status_code == 200
        assert resp.context["existing_collection_ids"] == {alice_col.pk}
        assert bob_col.pk not in resp.context["existing_collection_ids"]
        html = resp.content.decode()
        # Only one "Already added" badge, not two!
        assert html.count("Already added") == 1

    def test_bulk_mode_no_slug_collision_and_constant_queries(self, client):
        alice_col = Collection.objects.create(creator="alice", slug="bulk-slug", name="Alice Bulk")
        bob_col = Collection.objects.create(creator="bob", slug="bulk-slug", name="Bob Bulk")
        games_payload = []
        for i in range(10):
            CollectionEntry.objects.create(
                collection=alice_col, game_name=f"Game {i}", system_slug="snes", position=i
            )
            games_payload.append({"game_name": f"Game {i}", "system_slug": "snes"})
        # Bob only has the first game, NOT all 10
        CollectionEntry.objects.create(
            collection=bob_col, game_name="Game 0", system_slug="snes", position=0
        )

        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(
                reverse("romcollections:collection_picker"),
                {"games": json.dumps(games_payload)},
            )
        assert resp.status_code == 200
        assert resp.context["existing_collection_ids"] == {alice_col.pk}
        assert bob_col.pk not in resp.context["existing_collection_ids"]
        assert len(ctx) < 8, f"collection_picker ran {len(ctx)} queries"


# ---------------------------------------------------------------------------
# 7. reorder_entries on page 2+
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestReorderEntriesPage2:
    def test_page_2_reorder_retains_slot_range(self, client):
        col = Collection.objects.create(creator="alice", slug="paged", name="Paged")
        entries = [
            CollectionEntry.objects.create(
                collection=col, game_name=f"Game {i:02d}", system_slug="snes", position=i
            )
            for i in range(30)
        ]

        # Reorder page 2 (entries 25..29) in reverse
        page2 = entries[25:30]
        new_order = [e.pk for e in reversed(page2)]
        resp = client.post(
            reverse("romcollections:reorder_entries", args=["alice", "paged"]),
            json.dumps({"order": new_order}),
            content_type="application/json",
        )
        assert resp.status_code == 200

        # Page 1 entries untouched (0..24)
        for i in range(25):
            entries[i].refresh_from_db()
            assert entries[i].position == i

        # Page 2 entries keep slots 25..29 in new order
        for idx, entry in enumerate(reversed(page2)):
            entry.refresh_from_db()
            assert entry.position == 25 + idx

    def test_reorder_deduplicates_and_resolves_ties(self, client):
        col = Collection.objects.create(creator="alice", slug="tied", name="Tied")
        e1 = CollectionEntry.objects.create(collection=col, game_name="A", system_slug="snes", position=0)
        e2 = CollectionEntry.objects.create(collection=col, game_name="B", system_slug="snes", position=0)
        e3 = CollectionEntry.objects.create(collection=col, game_name="C", system_slug="snes", position=0)

        resp = client.post(
            reverse("romcollections:reorder_entries", args=["alice", "tied"]),
            json.dumps({"order": [e3.pk, e1.pk, e3.pk, e2.pk]}),
            content_type="application/json",
        )
        assert resp.status_code == 200

        ordered = list(col.entries.order_by("position").values_list("pk", "position"))
        assert ordered == [(e3.pk, 0), (e1.pk, 1), (e2.pk, 2)]


# ---------------------------------------------------------------------------
# 8. CoverJob cancellation race, atomic writes, temp files, ExportJob.DoesNotExist
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestCoverJobResilienceAndExportMissingJob:
    def test_cancelled_cover_job_exits_without_overwriting(self, tmp_path, settings):
        settings.IMAGE_STORAGE_PATH = str(tmp_path / "imgs")
        col = Collection.objects.create(creator="alice", slug="race-col", name="Race Col")
        src = tmp_path / "old.png"
        src.write_bytes(_make_png_bytes(20, 20, color=(255, 0, 0, 255)))

        job = CoverJob.objects.create(
            collection=col,
            job_type=CoverJob.JOB_TYPE_UPLOAD,
            status=CoverJob.STATUS_FAILED,
            error="Cancelled by new upload",
            upload_path=str(src),
        )
        result = process_cover_upload(job.pk)
        assert result.get("skipped") is True
        col.refresh_from_db()
        assert col.has_cover is False

        gen_job = CoverJob.objects.create(
            collection=col,
            job_type=CoverJob.JOB_TYPE_GENERATE,
            status=CoverJob.STATUS_FAILED,
            error="Cancelled",
        )
        gen_result = generate_collection_cover(gen_job.pk)
        assert gen_result.get("skipped") is True

    def test_superseded_cover_job_does_not_overwrite_newer_cover(self, tmp_path, settings):
        settings.IMAGE_STORAGE_PATH = str(tmp_path / "imgs")
        col = Collection.objects.create(creator="alice", slug="superseded", name="Superseded")

        old_src = tmp_path / "red.png"
        old_src.write_bytes(_make_png_bytes(20, 20, color=(255, 0, 0, 255)))
        new_src = tmp_path / "blue.png"
        new_src.write_bytes(_make_png_bytes(20, 20, color=(0, 0, 255, 255)))

        old_job = CoverJob.objects.create(
            collection=col, job_type=CoverJob.JOB_TYPE_UPLOAD, upload_path=str(old_src)
        )
        new_job = CoverJob.objects.create(
            collection=col, job_type=CoverJob.JOB_TYPE_UPLOAD, upload_path=str(new_src)
        )

        # Complete newer job first (writes blue cover)
        process_cover_upload(new_job.pk)
        col.refresh_from_db()
        with Image.open(col.cover_image_path) as im:
            assert im.convert("RGB").getpixel((0, 0)) == (0, 0, 255)

        # Now stale older job runs (still PENDING) -> must NOT overwrite blue with red!
        process_cover_upload(old_job.pk)
        col.refresh_from_db()
        with Image.open(col.cover_image_path) as im:
            assert im.convert("RGB").getpixel((0, 0)) == (0, 0, 255)

    def test_upload_cover_slash_in_filename_and_named_temp_dir(self, client):
        col = Collection.objects.create(creator="alice", slug="slash-up", name="Slash Up")
        uploaded = io.BytesIO(_make_png_bytes(40, 40))
        uploaded.name = "bad.dir/mycover.png"

        with patch("romcollections.tasks.process_cover_upload.configure") as mock_cfg:
            mock_cfg.return_value.defer.return_value = 303
            resp = client.post(
                reverse("romcollections:upload_cover", args=["alice", "slash-up"]),
                {"cover_image": uploaded},
            )
        assert resp.status_code == 200
        job = CoverJob.objects.get(pk=resp.json()["job_id"])
        assert job.collection == col
        upload_path = Path(job.upload_path)
        try:
            assert upload_path.exists()
            assert upload_path.parent.name == "romhoard_cover_uploads"
            assert upload_path.name == f"{job.pk}.png"
        finally:
            upload_path.unlink(missing_ok=True)

    def test_enqueue_failure_rolls_back_cover_job(self, client, tmp_path):
        system = _make_system()
        game = Game.objects.create(name="Rollback Game", system=system)
        img_path = tmp_path / "rb.png"
        img_path.write_bytes(_make_png_bytes(40, 40))
        GameImage.objects.create(
            game=game, file_path=str(img_path), file_name="rb.png", image_type="cover"
        )
        col = Collection.objects.create(creator="alice", slug="rb-col", name="RB Col")
        CollectionEntry.objects.create(collection=col, game_name="Rollback Game", system_slug="snes", position=0)

        # maybe_generate_cover rolls back CoverJob on enqueue failure
        with patch("romcollections.tasks.enqueue_job", side_effect=RuntimeError("queue down")):
            with pytest.raises(RuntimeError, match="queue down"):
                maybe_generate_cover(col)
        assert CoverJob.objects.filter(collection=col).count() == 0

        # generate_cover rolls back CoverJob on enqueue failure
        with patch("romcollections.views.enqueue_job", side_effect=RuntimeError("queue down")):
            with pytest.raises(RuntimeError, match="queue down"):
                client.post(reverse("romcollections:generate_cover", args=["alice", "rb-col"]))
        assert CoverJob.objects.filter(collection=col).count() == 0

        # upload_cover rolls back CoverJob AND cleans temp file on enqueue failure
        uploaded = io.BytesIO(_make_png_bytes(40, 40))
        uploaded.name = "cover.png"
        with patch("romcollections.views.enqueue_job", side_effect=RuntimeError("queue down")):
            with pytest.raises(RuntimeError, match="queue down"):
                client.post(
                    reverse("romcollections:upload_cover", args=["alice", "rb-col"]),
                    {"cover_image": uploaded},
                )
        assert CoverJob.objects.filter(collection=col).count() == 0

    def test_cleanup_old_cover_jobs_sweeps_orphan_upload_files(self):
        from romcollections.tasks import get_cover_upload_dir

        col = Collection.objects.create(creator="alice", slug="sweep-col", name="Sweep Col")
        active_job = CoverJob.objects.create(
            collection=col,
            job_type=CoverJob.JOB_TYPE_UPLOAD,
            status=CoverJob.STATUS_PENDING,
        )
        failed_job = CoverJob.objects.create(
            collection=col,
            job_type=CoverJob.JOB_TYPE_UPLOAD,
            status=CoverJob.STATUS_FAILED,
        )

        upload_dir = get_cover_upload_dir()
        active_file = upload_dir / f"{active_job.pk}.png"
        failed_file = upload_dir / f"{failed_job.pk}.png"
        orphan_file = upload_dir / "99999999.png"
        # Just uploaded: its CoverJob is not committed yet, so no job is visible.
        fresh_file = upload_dir / "99999998.png"
        files = [active_file, failed_file, orphan_file, fresh_file]
        for job, path in [(active_job, active_file), (failed_job, failed_file)]:
            job.upload_path = str(path)
            job.save(update_fields=["upload_path"])
        try:
            for path in files:
                path.write_bytes(b"data")
            two_hours_ago = time.time() - 7200
            for path in (active_file, failed_file, orphan_file):
                os.utime(path, (two_hours_ago, two_hours_ago))

            cleanup_old_cover_jobs.func(0)

            assert active_file.exists()
            assert fresh_file.exists()
            assert not failed_file.exists()
            assert not orphan_file.exists()
        finally:
            for path in files:
                path.unlink(missing_ok=True)

    @pytest.mark.parametrize("filename", ["anim.gif", "photo.jfif", "noextension"])
    def test_upload_cover_accepts_any_image_the_browser_offers(self, client, filename):
        """The cover is re-encoded as PNG, so its original extension is irrelevant."""
        Collection.objects.create(creator="alice", slug="any-img", name="Any Img")
        uploaded = SimpleUploadedFile(
            filename, _make_image_bytes("GIF"), content_type="image/gif"
        )

        with patch("romcollections.tasks.process_cover_upload.configure") as mock_cfg:
            mock_cfg.return_value.defer.return_value = 304
            resp = client.post(
                reverse("romcollections:upload_cover", args=["alice", "any-img"]),
                {"cover_image": uploaded},
            )

        assert resp.status_code == 200, resp.content
        job = CoverJob.objects.get(pk=resp.json()["job_id"])
        upload_path = Path(job.upload_path)
        try:
            assert upload_path.stem == str(job.pk)
            assert upload_path.read_bytes() == _make_image_bytes("GIF")
        finally:
            upload_path.unlink(missing_ok=True)

    def test_atomic_write_keeps_normal_file_permissions(self, tmp_path):
        """Covers and CLI exports stay readable by other users, e.g. on a NAS."""
        reference = tmp_path / "reference"
        reference.write_bytes(b"x")
        written = tmp_path / "new" / "cover.png"

        atomic_write_bytes(written, b"data")

        assert written.read_bytes() == b"data"
        assert written.stat().st_mode == reference.stat().st_mode
        assert list(written.parent.iterdir()) == [written]

    def test_cli_export_keeps_normal_file_permissions(self, tmp_path, settings):
        settings.IMAGE_STORAGE_PATH = str(tmp_path / "imgs")
        Collection.objects.create(creator="alice", slug="perm", name="Perm")
        reference = tmp_path / "reference"
        reference.write_bytes(b"x")
        out_dir = tmp_path / "out"

        call_command("export_collections", str(out_dir), "--creator=alice", stdout=io.StringIO())

        exported = out_dir / "alice_perm.zip"
        assert exported.stat().st_mode == reference.stat().st_mode
        assert list(out_dir.iterdir()) == [exported]

    def test_create_collection_export_handles_missing_job(self):
        result = create_collection_export(99999999)
        assert result == {"error": "Job not found"}


# ---------------------------------------------------------------------------
# 9. trigger_export_on_save transitions & export dir cleanup on delete
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSignalsExportTriggerAndCleanup:
    def test_editing_public_collection_does_not_queue_export(self):
        col = Collection.objects.create(creator="alice", slug="pub-edit", name="Pub Edit", is_public=True)
        CollectionEntry.objects.create(collection=col, game_name="Mario", system_slug="snes", position=0)
        assert ExportJob.objects.filter(collection=col).count() == 0

        # Editing name on already-public collection must NOT trigger export
        col.name = "Pub Edit Renamed"
        col.save()
        assert ExportJob.objects.filter(collection=col).count() == 0

    def test_private_to_public_queues_once_and_skips_if_active(self):
        col = Collection.objects.create(creator="alice", slug="priv-pub", name="Priv Pub", is_public=False)
        CollectionEntry.objects.create(collection=col, game_name="Mario", system_slug="snes", position=0)
        assert ExportJob.objects.filter(collection=col).count() == 0

        with patch("romcollections.signals.create_collection_export.configure") as mock_cfg:
            mock_cfg.return_value.defer.return_value = 505
            col.is_public = True
            col.save()
        assert ExportJob.objects.filter(collection=col).count() == 1

        # Flipping False -> True again while existing job is PENDING must not duplicate
        col.is_public = False
        col.save()
        with patch("romcollections.signals.create_collection_export.configure") as mock_cfg:
            mock_cfg.return_value.defer.return_value = 506
            col.is_public = True
            col.save()
        assert ExportJob.objects.filter(collection=col).count() == 1

    def test_unsaved_is_public_does_not_queue_export(self):
        """Saving other fields does not publish, so nothing must be exported."""
        col = Collection.objects.create(creator="alice", slug="part", name="Part", is_public=False)
        CollectionEntry.objects.create(collection=col, game_name="Mario", system_slug="snes", position=0)

        col.is_public = True
        col.name = "Renamed"
        col.save(update_fields=["name"])

        assert not ExportJob.objects.filter(collection=col).exists()

    def test_collection_delete_cleans_up_export_dir_on_commit(
        self, tmp_path, settings, django_capture_on_commit_callbacks
    ):
        settings.IMAGE_STORAGE_PATH = str(tmp_path)
        col = Collection.objects.create(creator="alice", slug="del-exp", name="Del Exp")
        export_dir = tmp_path / "exports" / str(col.pk)
        export_dir.mkdir(parents=True)
        (export_dir / "export-1.zip").write_bytes(b"zipdata")

        with django_capture_on_commit_callbacks(execute=True):
            col.delete()

        assert not export_dir.exists()


# ---------------------------------------------------------------------------
# 10. import_collection_with_images queues metadata ONLY AFTER applying ZIP data
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestImportZipMetadataQueueOrdering:
    def test_skips_screenscraper_for_games_with_zip_metadata(self, tmp_path, settings):
        settings.IMAGE_STORAGE_PATH = str(tmp_path / "imgs")
        _make_system("snes", "Super Nintendo", ss_ids=[4])

        zip_path = tmp_path / "meta_order.zip"
        payload = _base_payload(
            slug="meta-order",
            name="Meta Order",
            entries=[
                {"game_name": "Has Zip Meta", "system_slug": "snes", "position": 0},
                {"game_name": "Needs SS Lookup", "system_slug": "snes", "position": 1},
            ],
        )
        with zipfile.ZipFile(zip_path, "w") as zipf:
            zipf.writestr("collection.json", json.dumps(payload))
            zipf.writestr(
                "games/Has Zip Meta_snes.json",
                json.dumps({"name": "Has Zip Meta", "system_slug": "snes", "screenscraper_id": 777, "description": "From ZIP"}),
            )

        with (
            patch("romcollections.serializers.ScreenScraperClient.has_credentials", return_value=True),
            patch("romcollections.serializers.run_metadata_job_for_game.defer", return_value=909),
        ):
            result = import_collection_with_images(str(zip_path))

        assert result["metadata_jobs_queued"] == 1
        queued_game_names = list(MetadataJob.objects.values_list("game__name", flat=True))
        assert queued_game_names == ["Needs SS Lookup"]


# ---------------------------------------------------------------------------
# 11. Medium / Low Bugs
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestMediumAndLowBugs:
    def test_set_cover_and_delete_cover_bump_updated_at(self, tmp_path):
        col = Collection.objects.create(creator="alice", slug="ts-col", name="TS Col")
        old_ts = timezone.now() - timedelta(hours=1)
        Collection.objects.filter(pk=col.pk).update(updated_at=old_ts)
        col.refresh_from_db()

        cover = tmp_path / "cover.png"
        cover.write_bytes(_make_png_bytes())
        col.set_cover(str(cover), Collection.COVER_SOURCE_UPLOADED)
        col.refresh_from_db()
        assert col.updated_at > old_ts

        mid_ts = col.updated_at
        time.sleep(0.01)
        col.delete_cover()
        col.refresh_from_db()
        assert col.updated_at > mid_ts

    def test_sync_preserves_adopted_personal_status(self, client):
        col = Collection.objects.create(
            creator="alice",
            slug="adopted-sync",
            name="Adopted Sync",
            is_community=False,
            source_url="https://example.com/adopted.json",
        )
        incoming = _base_payload(
            slug="adopted-sync", name="Adopted Sync Updated", creator="alice", is_community=True
        )
        with patch("romhoard.url_fetch.fetch_json_from_url", return_value=incoming):
            resp = client.post(reverse("romcollections:sync_collection", args=["alice", "adopted-sync"]))
        assert resp.status_code == 302
        col.refresh_from_db()
        assert col.is_community is False

    def test_favorites_protected_from_unadopt_and_import_overwrite(self, client):
        favorites = Collection.objects.get(is_favorites=True)
        resp = client.post(
            reverse("romcollections:unadopt_collection", args=[favorites.creator, favorites.slug])
        )
        assert resp.status_code == 400
        favorites.refresh_from_db()
        assert favorites.is_community is False

        payload = _base_payload(slug=favorites.slug, name="Hijacked", creator=favorites.creator)
        with pytest.raises(SerializerImportError, match="Favorites"):
            import_collection(payload, overwrite=True)

    def test_collection_search_matches_by_genre(self, client):
        system = _make_system()
        genre = Genre.objects.create(name="Tactical RPG", slug="tactical-rpg")
        game = Game.objects.create(name="Final Fantasy Tactics", system=system)
        game.genres.add(genre)

        col = Collection.objects.create(creator="alice", slug="tactics", name="My List", is_community=False)
        CollectionEntry.objects.create(collection=col, game_name="Final Fantasy Tactics", system_slug="snes", position=0)

        resp = client.get(reverse("romcollections:collection_search"), {"q": "Tactical RPG"})
        assert resp.status_code == 200
        assert b"My List" in resp.content

    def test_is_collection_zip_url_returns_false_for_json_under_download(self):
        assert _is_collection_zip_url("https://example.com/download/collection.json") is False
        assert _is_collection_zip_url("https://example.com/download/collection.json?v=1") is False
        assert _is_collection_zip_url("https://example.com/collections/1/download/") is True
        assert _is_collection_zip_url("https://example.com/list.zip?v=1") is True

    def test_rating_and_position_sorting(self, client):
        system = _make_system()
        _make_playable_game(system, "Zero Rated", rating=0)
        _make_playable_game(system, "Mid Rated", rating=50)
        _make_playable_game(system, "High Rated", rating=95)
        _make_playable_game(system, "Unrated", rating=None)

        col = Collection.objects.create(creator="alice", slug="sort-test", name="Sort Test")
        CollectionEntry.objects.create(collection=col, game_name="Unrated", system_slug="snes", position=0)
        CollectionEntry.objects.create(collection=col, game_name="High Rated", system_slug="snes", position=1)
        CollectionEntry.objects.create(collection=col, game_name="Zero Rated", system_slug="snes", position=2)
        CollectionEntry.objects.create(collection=col, game_name="Mid Rated", system_slug="snes", position=3)

        for url_name in ("romcollections:collection_detail", "romcollections:collection_entry_search"):
            url = reverse(url_name, args=["alice", "sort-test"])

            # rating asc: 0, 50, 95, Unrated (unrated LAST!)
            r_asc = client.get(url, {"sort": "rating", "order": "asc"})
            names_asc = [e["entry"].game_name for e in r_asc.context["entries"]]
            assert names_asc == ["Zero Rated", "Mid Rated", "High Rated", "Unrated"]

            # rating desc: 95, 50, 0, Unrated (unrated LAST!)
            r_desc = client.get(url, {"sort": "rating", "order": "desc"})
            names_desc = [e["entry"].game_name for e in r_desc.context["entries"]]
            assert names_desc == ["High Rated", "Mid Rated", "Zero Rated", "Unrated"]

            # position desc: reversed positions 3, 2, 1, 0
            r_pos_desc = client.get(url, {"sort": "position", "order": "desc"})
            names_pos_desc = [e["entry"].game_name for e in r_pos_desc.context["entries"]]
            assert names_pos_desc == ["Mid Rated", "Zero Rated", "High Rated", "Unrated"]

    def test_export_disambiguates_duplicate_image_types(self, tmp_path, settings):
        settings.IMAGE_STORAGE_PATH = str(tmp_path)
        system = _make_system()
        game = Game.objects.create(name="Multi Shot", system=system)
        p1 = tmp_path / "shot1.png"
        p2 = tmp_path / "shot2.png"
        p1.write_bytes(_make_png_bytes(10, 10, (255, 0, 0, 255)))
        p2.write_bytes(_make_png_bytes(10, 10, (0, 255, 0, 255)))
        GameImage.objects.create(game=game, file_path=str(p1), file_name="shot1.png", image_type="screenshot")
        GameImage.objects.create(game=game, file_path=str(p2), file_name="shot2.png", image_type="screenshot")

        col = Collection.objects.create(creator="alice", slug="dup-img", name="Dup Img")
        CollectionEntry.objects.create(collection=col, game_name="Multi Shot", system_slug="snes", position=0)

        job = ExportJob.objects.create(collection=col)
        create_collection_export(job.pk)
        job.refresh_from_db()

        with zipfile.ZipFile(job.file_path) as zipf:
            names = zipf.namelist()
            assert len(names) == len(set(names))
            assert "images/Multi Shot_snes/screenshot.png" in names
            assert "images/Multi Shot_snes/screenshot_2.png" in names

        # Also verify export_collections management command produces same disambiguated ZIP
        out_dir = tmp_path / "cli_exports"
        call_command("export_collections", str(out_dir), "--creator=alice", "--with-images", stdout=io.StringIO())
        cli_zip = out_dir / "alice_dup-img_with_images.zip"
        with zipfile.ZipFile(cli_zip) as zipf:
            names = zipf.namelist()
            assert len(names) == len(set(names))
            assert "images/Multi Shot_snes/screenshot.png" in names
            assert "images/Multi Shot_snes/screenshot_2.png" in names

    def test_case_insensitive_duplicate_entries_and_nul_in_tags(self):
        dup_payload = _base_payload(
            entries=[
                {"game_name": "Super Mario World", "system_slug": "snes"},
                {"game_name": "super mario world", "system_slug": "snes"},
            ]
        )
        with pytest.raises(SerializerImportError, match="duplicate entry"):
            validate_import_data(dup_payload)

        nul_tag_payload = _base_payload(tags=["good", "bad\x00tag"])
        with pytest.raises(SerializerImportError, match="tags"):
            validate_import_data(nul_tag_payload)

    def test_collection_game_detail_case_insensitive_entries(self, client):
        system = _make_system()
        game = Game.objects.create(name="Super Mario World", system=system)
        col = Collection.objects.create(creator="alice", slug="case-col", name="Case Col")
        CollectionEntry.objects.create(collection=col, game_name="super mario world", system_slug="snes", position=0)

        resp = client.get(
            reverse("romcollections:collection_game_detail", args=["alice", "case-col", game.pk])
        )
        assert resp.status_code == 200
        assert len(resp.context["collection_entries"]) == 1

    def test_drop_shadow_alpha_and_extreme_aspect_ratio_resize(self, tmp_path):
        # Drop shadow should scale alpha by shadow_color[3] (100/255), NOT full 255
        img = Image.new("RGBA", (20, 20), (255, 0, 0, 255))
        shadowed = _add_drop_shadow(img, offset=(8, 8), blur=0, shadow_color=(0, 0, 0, 100))
        # Pixel in the shadow-only region (bottom-right outside original image)
        # shadow_size = 0 + 8 = 8; img placed at (4, 4) -> occupies [4..24), shadow at (12, 12) -> [12..32)
        shadow_pixel = shadowed.getpixel((26, 26))
        assert shadow_pixel[3] == 100

        # Extreme aspect ratio 5000x1 resized to max 800x300 must not crash with height=0
        extreme_path = tmp_path / "extreme.png"
        Image.new("RGB", (5000, 1), (0, 255, 0)).save(extreme_path, format="PNG")
        resized_bytes = resize_cover_image(extreme_path)
        with Image.open(io.BytesIO(resized_bytes)) as out_im:
            assert out_im.width >= 1
            assert out_im.height >= 1

    def test_generate_covers_checks_real_images_and_skips_active_jobs(self, tmp_path):
        system = _make_system()
        g_missing = Game.objects.create(name="Missing File Game", system=system)
        GameImage.objects.create(
            game=g_missing,
            file_path=str(tmp_path / "does_not_exist.png"),
            file_name="does_not_exist.png",
            image_type="cover",
        )
        col_missing = Collection.objects.create(creator="alice", slug="missing-img", name="Missing Img")
        CollectionEntry.objects.create(collection=col_missing, game_name="Missing File Game", system_slug="snes", position=0)

        g_real = Game.objects.create(name="Real Image Game", system=system)
        real_path = tmp_path / "real.png"
        real_path.write_bytes(_make_png_bytes())
        GameImage.objects.create(
            game=g_real, file_path=str(real_path), file_name="real.png", image_type="cover"
        )
        col_active = Collection.objects.create(creator="alice", slug="active-job", name="Active Job")
        CollectionEntry.objects.create(collection=col_active, game_name="Real Image Game", system_slug="snes", position=0)
        CoverJob.objects.create(
            collection=col_active, job_type=CoverJob.JOB_TYPE_GENERATE, status=CoverJob.STATUS_PENDING
        )

        call_command("generate_covers", stdout=io.StringIO())

        # Missing file on disk -> skipped (no CoverJob)
        assert CoverJob.objects.filter(collection=col_missing).count() == 0
        # Active pending CoverJob -> skipped (still only 1 CoverJob)
        assert CoverJob.objects.filter(collection=col_active).count() == 1

    def test_input_validation_bounds_and_malformed_json_and_job_ids(self, client):
        col = Collection.objects.create(creator="alice", slug="val-col", name="Val Col")

        # 1. Name > 255 chars on create & edit returns 200 form error (not 500)
        resp_create = client.post(
            reverse("romcollections:collection_create"),
            {"name": "X" * 256, "creator": "alice"},
        )
        assert resp_create.status_code == 200
        assert "255" in resp_create.content.decode()

        resp_edit = client.post(
            reverse("romcollections:collection_edit", args=["alice", "val-col"]),
            {"name": "X" * 256},
        )
        assert resp_edit.status_code == 200
        assert "255" in resp_edit.content.decode()

        assert list(Collection.objects.filter(creator="alice")) == [col]
        col.refresh_from_db()
        assert col.name == "Val Col"

        # 2. JSON upload capped at MAX_JSON_SIZE_BYTES
        from romhoard.url_fetch import MAX_JSON_SIZE_BYTES

        big_json = io.BytesIO(b" " * (MAX_JSON_SIZE_BYTES + 100))
        big_json.name = "huge.json"
        resp_big = client.post(reverse("romcollections:import_collection"), {"file": big_json})
        assert resp_big.status_code == 200
        assert "too large" in resp_big.content.decode().lower()

        # 3. JSON list instead of dict to JSON POST endpoints -> 400 (not 500)
        json_post_urls = [
            reverse("romcollections:bulk_remove_entries", args=["alice", "val-col"]),
            reverse("romcollections:reorder_entries", args=["alice", "val-col"]),
            reverse("romcollections:bulk_add_entries", args=["alice", "val-col"]),
            reverse("romcollections:download_collection", args=["alice", "val-col"]),
            reverse("romcollections:send_collection", args=["alice", "val-col"]),
            reverse("romcollections:download_multi_collections"),
            reverse("romcollections:send_multi_collections"),
            reverse("romcollections:selection_size"),
            reverse("romcollections:generate_cover", args=["alice", "val-col"]),
        ]
        for url in json_post_urls:
            resp = client.post(url, json.dumps([1, 2, 3]), content_type="application/json")
            assert resp.status_code == 400, f"{url} returned {resp.status_code} for JSON array"

        # 4. Non-int IDs in ID-list views -> 400 (not 500)
        assert client.post(
            reverse("romcollections:bulk_remove_entries", args=["alice", "val-col"]),
            json.dumps({"entry_ids": ["abc"]}),
            content_type="application/json",
        ).status_code == 400
        assert client.post(
            reverse("romcollections:reorder_entries", args=["alice", "val-col"]),
            json.dumps({"order": ["abc"]}),
            content_type="application/json",
        ).status_code == 400
        assert client.post(
            reverse("romcollections:selection_size"),
            json.dumps({"ids": ["abc"], "item_type": "collection"}),
            content_type="application/json",
        ).status_code == 400

        # 5. Non-int job_id in status views -> 400 (not 500)
        assert client.get(
            reverse("romcollections:export_status", args=["alice", "val-col"]),
            {"job_id": "not-an-int"},
        ).status_code == 400
        assert client.get(
            reverse("romcollections:cover_status", args=["alice", "val-col"]),
            {"job_id": "not-an-int"},
        ).status_code == 400


@pytest.mark.django_db
class TestRequestBodyHandling:
    """Form posts and stale IDs answer with JSON, never a 500."""

    TOKEN = "a" * 32

    @pytest.fixture
    def form_client(self):
        """Client with CSRF checks on, so request.POST is read before the view."""
        client = Client(enforce_csrf_checks=True)
        client.cookies["csrftoken"] = self.TOKEN
        return client

    def test_generate_cover_reads_form_image_type(self, form_client):
        col = Collection.objects.create(creator="alice", slug="form-gen", name="Form Gen")

        with patch("romcollections.views.generate_collection_cover") as task:
            task.configure.return_value.defer.return_value = 401
            resp = form_client.post(
                reverse("romcollections:generate_cover", args=["alice", "form-gen"]),
                {"csrfmiddlewaretoken": self.TOKEN, "image_type": "screenshot"},
            )

        assert resp.status_code == 200, resp.content
        job = CoverJob.objects.get(pk=resp.json()["job_id"])
        assert (job.collection, job.image_type) == (col, "screenshot")

    @pytest.mark.parametrize("url_name,args", [
        ("bulk_remove_entries", ["alice", "form-col"]),
        ("reorder_entries", ["alice", "form-col"]),
        ("bulk_add_entries", ["alice", "form-col"]),
        ("send_collection", ["alice", "form-col"]),
        ("download_multi_collections", []),
        ("send_multi_collections", []),
        ("selection_size", []),
    ])
    def test_json_endpoints_refuse_form_posts(self, form_client, url_name, args):
        Collection.objects.create(creator="alice", slug="form-col", name="Form Col")

        resp = form_client.post(
            reverse(f"romcollections:{url_name}", args=args),
            {"csrfmiddlewaretoken": self.TOKEN},
        )

        assert resp.status_code == 400
        assert resp.json() == {"error": "Invalid JSON"}

    def test_form_post_downloads_the_whole_collection(self, form_client):
        col = Collection.objects.create(creator="alice", slug="form-dl", name="Form DL")
        game = _make_playable_game(_make_system(), "Form Game")
        CollectionEntry.objects.create(collection=col, game_name="Form Game", system_slug="snes")

        resp = form_client.post(
            reverse("romcollections:download_collection", args=["alice", "form-dl"]),
            {"csrfmiddlewaretoken": self.TOKEN},
        )

        assert resp.status_code == 200, resp.content
        assert resp.json() == {
            "redirect_url": reverse("library:download_game", args=[game.pk])
        }

    def test_download_with_deleted_device_is_refused(self, client):
        """The browser may still remember a device that no longer exists."""
        system = _make_system()
        col = Collection.objects.create(creator="alice", slug="stale-dev", name="Stale Dev")
        for position, name in enumerate(["Stale A", "Stale B"]):
            _make_playable_game(system, name)
            CollectionEntry.objects.create(
                collection=col, game_name=name, system_slug="snes", position=position
            )

        for url, body in [
            (reverse("romcollections:download_collection", args=["alice", "stale-dev"]), {}),
            (reverse("romcollections:download_multi_collections"), {"collection_ids": [col.pk]}),
        ]:
            resp = client.post(
                url, json.dumps({**body, "device_id": 99999999}), content_type="application/json"
            )
            assert resp.status_code == 400
            assert resp.json() == {"error": "Device not found"}
        assert not DownloadJob.objects.exists()

    def test_add_entry_errors_are_json(self, client):
        Collection.objects.create(creator="alice", slug="add-err", name="Add Err")
        url = reverse("romcollections:add_entry", args=["alice", "add-err"])
        entry = {"game_name": "Mario", "system_slug": "snes"}

        assert client.post(url, {}).json() == {"error": "Game name and system are required"}
        assert client.post(url, entry).status_code == 200
        duplicate = client.post(url, entry)
        assert duplicate.status_code == 400
        assert duplicate.json() == {"error": "Entry already exists in collection"}


# ---------------------------------------------------------------------------
# 12. Query efficiency (N+1 elimination) & dead code removal
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestQueryEfficiencyAndDeadCode:
    def test_hot_paths_do_not_n_plus_1(self, client, tmp_path, settings):
        settings.IMAGE_STORAGE_PATH = str(tmp_path)
        system = _make_system()
        genre = Genre.objects.create(name="Action", slug="action")
        col = Collection.objects.create(creator="alice", slug="nplus1", name="N+1 Test")

        for i in range(15):
            game = _make_playable_game(system, f"Bulk Game {i:02d}")
            game.genres.add(genre)
            img_path = tmp_path / f"cover_{i}.png"
            img_path.write_bytes(_make_png_bytes())
            GameImage.objects.create(
                game=game, file_path=str(img_path), file_name=img_path.name, image_type="cover"
            )
            CollectionEntry.objects.create(
                collection=col, game_name=game.name, system_slug="snes", position=i
            )

        with CaptureQueriesContext(connection) as detail_ctx:
            resp = client.get(reverse("romcollections:collection_detail", args=["alice", "nplus1"]))
        assert resp.status_code == 200
        assert len(detail_ctx) < 15, f"collection_detail ran {len(detail_ctx)} queries"

        with CaptureQueriesContext(connection) as search_ctx:
            resp = client.get(reverse("romcollections:collection_entry_search", args=["alice", "nplus1"]))
        assert resp.status_code == 200
        assert len(search_ctx) < 15, f"collection_entry_search ran {len(search_ctx)} queries"

        with CaptureQueriesContext(connection) as genres_ctx:
            resp = client.get(reverse("romcollections:collection_filter_genres", args=["alice", "nplus1"]))
        assert resp.status_code == 200
        assert len(genres_ctx) < 10, f"collection_filter_genres ran {len(genres_ctx)} queries"

        with CaptureQueriesContext(connection) as sample_ctx:
            imgs = get_sample_game_images(col, image_type="cover", limit=5)
        assert len(imgs) == 5
        assert len(sample_ctx) < 8, f"get_sample_game_images ran {len(sample_ctx)} queries"

        job = ExportJob.objects.create(collection=col)
        with CaptureQueriesContext(connection) as export_ctx:
            create_collection_export(job.pk)
        # Progress updates run per entry/image, but game/image/genre fetches must not N+1
        select_queries = [q["sql"] for q in export_ctx if q["sql"].lstrip().upper().startswith("SELECT")]
        assert len(select_queries) < 15, f"create_collection_export ran {len(select_queries)} SELECT queries"

    def test_dead_download_status_url_removed(self):
        with pytest.raises(NoReverseMatch):
            reverse("romcollections:download_status", args=["alice", "test"])
