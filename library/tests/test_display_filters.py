"""Tests for the region_flag and format_duration template filters."""

from datetime import timedelta

import pytest
from django.conf import settings as django_settings
from django.template import Context, Template

from library.templatetags.duration import format_duration
from library.templatetags.retro_components import REGION_TO_FLAG, region_flag


@pytest.fixture
def plain_static(settings):
    """Serve static files from a known prefix, without a hashed-name manifest."""
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    }
    settings.STATIC_URL = "/assets/"


class TestRegionFlag:
    """Tests for region_flag."""

    def test_image_url_comes_from_the_static_storage(self, plain_static):
        """Hashed file names and a custom STATIC_URL must both apply."""
        assert region_flag("USA") == (
            '<img src="/assets/img/flags/us.png" alt="USA" '
            'class="inline-block h-4 w-auto" title="USA">'
        )

    def test_region_text_is_escaped(self, plain_static):
        """Regions come from filenames and collection imports."""
        html = Template("{% load retro_components %}{{ region|region_flag }}").render(
            Context({"region": '"><script>alert(1)</script>'})
        )
        assert "<script>" not in html
        assert html.count('"') == 8  # four attributes, none of them broken open
        assert "&quot;&gt;&lt;script&gt;" in html

    @pytest.mark.parametrize("value", ["", None])
    def test_missing_region(self, plain_static, value):
        html = region_flag(value)
        assert "/img/flags/un.png" in html
        assert 'alt="Unknown"' in html

    def test_unmapped_region_keeps_its_name(self, plain_static):
        html = region_flag("Atlantis")
        assert "/img/flags/un.png" in html
        assert 'title="Atlantis"' in html

    def test_every_flag_file_exists(self):
        """A missing file breaks the page under the manifest storage."""
        flags = django_settings.BASE_DIR / "static" / "img" / "flags"
        for code in {*REGION_TO_FLAG.values(), "un"}:
            assert (flags / f"{code}.png").is_file(), code


class TestFormatDuration:
    """Tests for format_duration."""

    @pytest.mark.parametrize(
        ("duration", "expected"),
        [
            (timedelta(0), "0s"),
            (timedelta(seconds=59, milliseconds=900), "59s"),
            (timedelta(minutes=2), "2m"),
            (timedelta(minutes=2, seconds=15), "2m 15s"),
            (timedelta(hours=1), "1h"),
            (timedelta(hours=1, minutes=5, seconds=30), "1h 5m"),
            (timedelta(days=1, hours=1), "25h"),
        ],
    )
    def test_formats_timedeltas(self, duration, expected):
        assert format_duration(duration) == expected

    @pytest.mark.parametrize(
        "duration", [timedelta(milliseconds=-1), timedelta(minutes=-5)]
    )
    def test_clock_skew_never_shows_a_negative_duration(self, duration):
        """Worker and web clocks can differ, so a start can lie in the future."""
        assert format_duration(duration) == "0s"

    @pytest.mark.parametrize("duration", [None, ""])
    def test_missing_duration(self, duration):
        assert format_duration(duration) == "0s"

    def test_text_passes_through(self):
        """Some jobs expose running_duration already formatted."""
        assert format_duration("3m 2s") == "3m 2s"
