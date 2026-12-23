"""Settings page, ScreenScraper credentials and per-game metadata actions."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from library.models import (
    Game,
    ImageMigrationJob,
    MetadataBatch,
    MetadataJob,
    Setting,
    System,
    SystemMetadataJob,
)

pytestmark = pytest.mark.django_db

HTMX = {"HTTP_HX_REQUEST": "true"}


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, settings, monkeypatch):
    settings.IMAGE_STORAGE_PATH = str(tmp_path / "metadata")
    monkeypatch.delenv("SCREENSCRAPER_USER", raising=False)
    monkeypatch.delenv("SCREENSCRAPER_PASSWORD", raising=False)


@pytest.fixture
def system() -> System:
    return make_system("metadata-test")


@pytest.fixture
def game(system) -> Game:
    return Game.objects.create(name="Test Game", system=system)


def make_system(slug: str) -> System:
    return System.objects.create(
        name=slug, slug=slug, extensions=[], folder_names=[], screenscraper_ids=[1]
    )


def flashed(response) -> list[tuple[str, str]]:
    """The (level, text) messages a response leaves for the next page."""
    return [
        (message.level_tag, str(message))
        for message in get_messages(response.wsgi_request)
    ]


def procrastinate_priority(task_id: str) -> int:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT priority FROM procrastinate_jobs WHERE id = %s", [task_id]
        )
        return cursor.fetchone()[0]


class TestCredentials:
    """Validation answers yes, no, or 'could not be checked'."""

    def save(self, client, username: str, password: str, verdict=(True, None)):
        with patch("library.views.metadata.validate_credentials", return_value=verdict):
            return client.post(
                reverse("library:metadata"),
                {
                    "save_screenscraper_credentials": "1",
                    "screenscraper_username": username,
                    "screenscraper_password": password,
                },
            )

    @pytest.mark.parametrize(
        "verdict, stored, level",
        [
            ((True, None), True, "success"),
            ((False, "Invalid credentials"), False, "error"),
            ((None, "ScreenScraper is paused"), None, "warning"),
        ],
    )
    def test_save_stores_the_verdict(self, client, verdict, stored, level):
        """A paused ScreenScraper must not pass for a verified login."""
        Setting.set("screenscraper_credentials_valid", True)  # Of the old login

        response = self.save(client, "new", "secret", verdict)

        assert Setting.get("screenscraper_username") == "new"
        assert Setting.get("screenscraper_credentials_valid") is stored
        [(flashed_level, text)] = flashed(response)
        assert flashed_level == level
        assert (verdict[1] or "") in text

    def test_blank_password_keeps_the_saved_one(self, client):
        """The form says "Leave blank to keep current"."""
        self.save(client, "old", "secret")
        self.save(client, "new", "")

        assert Setting.get("screenscraper_username") == "new"
        assert Setting.get("screenscraper_password") == "secret"

    @pytest.mark.parametrize("username, password", [("user", ""), ("", "secret")])
    def test_incomplete_login_is_refused(self, client, username, password):
        response = self.save(client, username, password)

        assert Setting.get("screenscraper_username") is None
        assert Setting.get("screenscraper_password") is None
        assert flashed(response)[0][0] == "error"

    def test_blank_form_clears_the_login(self, client):
        self.save(client, "user", "secret")
        self.save(client, "", "")

        assert not Setting.objects.filter(key__startswith="screenscraper_").exists()

    @pytest.mark.parametrize("previous", [True, False, None])
    def test_revalidate_while_paused_changes_nothing(self, client, previous):
        self.save(client, "user", "secret", (previous, "before"))

        with patch(
            "library.views.metadata.validate_credentials",
            return_value=(None, "ScreenScraper is paused"),
        ):
            response = client.post(reverse("library:revalidate_screenscraper"))

        assert Setting.get("screenscraper_credentials_valid") is previous
        assert "paused" in flashed(response)[-1][1]


class TestMetadataPage:
    def test_batch_lists(self, client):
        """Queuing batches are active; failed ones show among the recent."""
        batches = {
            status: MetadataBatch.objects.create(status=status)
            for status, _ in MetadataBatch.STATUS_CHOICES
        }
        active = {batches[status] for status in ("queuing", "pending", "running")}
        recent = {batches[status] for status in ("completed", "failed", "cancelled")}

        page = client.get(reverse("library:metadata")).context
        url = reverse("library:metadata_status")
        polled_active = client.get(url, {"type": "active"}).context
        polled_recent = client.get(url, {"type": "recent"}).context

        for context in (page, polled_active):
            assert set(context["active_batches"]) == active
        for context in (page, polled_recent):
            assert set(context["recent_batches"]) == recent

    def test_system_with_queuing_batch_is_busy(self, client, game):
        MetadataBatch.objects.create(
            system_slug=game.system.slug, status=MetadataBatch.STATUS_QUEUING
        )

        [stats] = client.get(reverse("library:metadata")).context["systems_with_stats"]

        assert stats["has_active_batch"] is True

    def test_coverage_numbers(self, client):
        """Per-system and total coverage, incomplete systems first."""
        done, partial = make_system("a-done"), make_system("b-partial")
        make_system("c-empty")
        now = timezone.now()
        for system, name, updated, failed in [
            (done, "One", now, False),
            (partial, "Two", now, False),
            (partial, "Three", None, True),
            (partial, "Four", None, False),
            # Matched again after an earlier failure: counts as matched only
            (partial, "Five", now, True),
        ]:
            Game.objects.create(
                name=name,
                system=system,
                metadata_updated_at=updated,
                metadata_match_failed=failed,
            )

        context = client.get(reverse("library:metadata")).context

        stats = [
            (
                item["system"].slug,
                item["total"],
                item["with_metadata"],
                item["match_failed"],
                item["not_tried"],
                item["percentage"],
                item["failed_percentage"],
                item["is_complete"],
            )
            for item in context["systems_with_stats"]
        ]
        assert stats == [
            ("b-partial", 4, 2, 1, 1, 50, 25, False),
            ("a-done", 1, 1, 0, 0, 100, 0, True),
        ]
        assert context["total_games"] == 5
        assert context["games_with_metadata"] == 3
        assert context["games_match_failed"] == 1
        assert context["games_not_tried"] == 1

    def test_query_count_does_not_grow_with_systems(self, client):
        def page_queries() -> int:
            with CaptureQueriesContext(connection) as queries:
                assert client.get(reverse("library:metadata")).status_code == 200
            return len(queries)

        for i in range(2):
            Game.objects.create(name="Game", system=make_system(f"few-{i}"))
        few = page_queries()
        for i in range(10):
            Game.objects.create(name="Game", system=make_system(f"many-{i}"))

        assert page_queries() == few

    def test_migration_modal_keeps_the_rest_of_the_page(self, client, game, tmp_path):
        """The modal is the same page, not a copy that lost some sections."""
        stored = tmp_path / "metadata" / "cover.png"
        stored.parent.mkdir()
        stored.write_bytes(b"png")
        page = client.get(reverse("library:metadata"))

        modal = client.post(
            reverse("library:metadata"),
            {"save_image_settings": "1", "image_path": str(tmp_path / "new")},
        )

        assert modal.status_code == 200
        assert modal.context["show_migration_modal"] is True
        assert modal.context["image_path"] == str(tmp_path / "new")
        assert modal.context["region_order"] == page.context["region_order"] != []
        assert modal.context["systems_with_stats"]

    def test_relative_library_root_is_refused(self, client):
        response = client.post(
            reverse("library:metadata"),
            {"save_library_settings": "1", "library_root": "my/roms"},
        )

        assert flashed(response) == [
            ("error", "Library Root Path must be an absolute path.")
        ]
        assert Setting.get("library_root") is None


class TestJobsAreQueuedWhole:
    """A job row without its task would look active forever."""

    def test_batch_stores_its_task_id(self, client):
        client.post(reverse("library:start_metadata_job"), {"system_slug": "snes"})

        batch = MetadataBatch.objects.get()
        assert batch.system_slug == "snes"
        assert procrastinate_priority(batch.task_id) == 75

    @pytest.mark.parametrize(
        "model, url_name, data",
        [
            (MetadataBatch, "start_metadata_job", {}),
            (SystemMetadataJob, "fetch_system_metadata", {}),
            (
                ImageMigrationJob,
                "metadata",
                {"save_image_settings": "1", "image_action": "move"},
            ),
        ],
    )
    def test_failed_enqueue_leaves_no_trace(
        self, client, tmp_path, model, url_name, data
    ):
        stored = tmp_path / "metadata" / "cover.png"
        stored.parent.mkdir()
        stored.write_bytes(b"png")

        with (
            patch(
                "library.views.metadata.enqueue_job", side_effect=RuntimeError("down")
            ),
            pytest.raises(RuntimeError),
        ):
            client.post(
                reverse(f"library:{url_name}"),
                {"image_path": str(tmp_path / "new"), **data},
            )

        assert not model.objects.exists()
        assert Setting.get("metadata_image_path") is None


class TestSetScreenScraperId:
    def post(self, client, game, value, headers=HTMX, **data):
        return client.post(
            reverse("library:set_screenscraper_id", args=[game.pk]),
            {"screenscraper_id": value, **data},
            **headers,
        )

    @pytest.mark.parametrize("value", ["abc", "-5", "0", str(2**31), "1.5"])
    @pytest.mark.parametrize("inline", ["1", ""])
    def test_invalid_id_is_shown_in_place(self, client, game, value, inline):
        """HTMX drops 4xx responses, so the error comes with a 200."""
        response = self.post(client, game, value, inline=inline, fetch_metadata="1")

        assert response.status_code == 200
        assert "library/_screenscraper_id_input.html" in [
            template.name for template in response.templates
        ]
        assert response.context["error"]
        assert response.context["inline"] is bool(inline)
        assert not response.context["saved"]
        game.refresh_from_db()
        assert game.screenscraper_id is None
        assert not MetadataJob.objects.exists()

    def test_invalid_id_without_htmx(self, client, game):
        response = self.post(client, game, "abc", headers={})

        assert response.status_code == 302
        assert flashed(response)[0][0] == "error"

    @pytest.mark.parametrize("inline", ["1", ""])
    def test_saves_and_fetches(self, client, game, inline):
        response = self.post(client, game, " 42 ", inline=inline, fetch_metadata="1")

        assert response.status_code == 200
        assert response.context["inline"] is bool(inline)
        assert response.context["saved"] is True
        assert response.context["fetch_triggered"] is True
        assert not response.context["error"]
        game.refresh_from_db()
        assert game.screenscraper_id == 42
        assert MetadataJob.objects.get().game == game

    def test_blank_id_clears_without_fetching(self, client, game):
        Game.objects.filter(pk=game.pk).update(screenscraper_id=42)

        self.post(client, game, "", fetch_metadata="1")

        game.refresh_from_db()
        assert game.screenscraper_id is None
        assert not MetadataJob.objects.exists()


class TestOneActiveJobPerGame:
    """Every way to fetch one game's metadata shares the active job."""

    def fetch(self, client, game, how: str) -> None:
        if how == "fetch button":
            url, data = "fetch_game_metadata", {}
        elif how == "set ID":
            url = "set_screenscraper_id"
            data = {"screenscraper_id": "42", "fetch_metadata": "1"}
        else:
            url = "edit_game"
            data = {
                "name": game.name,
                "screenscraper_id": "42",
                "fetch_metadata_on_save": "1",
            }
        response = client.post(reverse(f"library:{url}", args=[game.pk]), data, **HTMX)
        assert response.status_code == 200

    @pytest.mark.parametrize("how", ["fetch button", "set ID", "edit form"])
    def test_waiting_job_is_reused_and_raised(self, client, game, how):
        from library.queues import PRIORITY_BULK, enqueue_job
        from library.tasks import run_metadata_job_for_game

        job = MetadataJob.objects.create(game=game)
        enqueue_job(
            job,
            run_metadata_job_for_game.configure(priority=PRIORITY_BULK),
            metadata_job_id=job.pk,
        )

        self.fetch(client, game, how)

        assert MetadataJob.objects.get() == job
        assert procrastinate_priority(job.task_id) == 75

    @pytest.mark.parametrize("how", ["fetch button", "set ID", "edit form"])
    def test_finished_job_does_not_count(self, client, game, how):
        MetadataJob.objects.create(
            game=game,
            status=MetadataJob.STATUS_COMPLETED,
            completed_at=timezone.now() - timedelta(days=1),
        )

        self.fetch(client, game, how)

        assert MetadataJob.objects.filter(status=MetadataJob.STATUS_PENDING).count() == 1


def test_hash_lookup_requires_post(client, game):
    """A link preview or prefetch must not queue lookups."""
    with patch("library.tasks.run_hash_lookup") as task:
        url = reverse("library:hash_lookup", args=[game.pk])
        assert client.get(url).status_code == 405
        task.configure.assert_not_called()
        assert client.post(url).status_code == 302
        task.configure.return_value.defer.assert_called_once_with(game_id=game.pk)
