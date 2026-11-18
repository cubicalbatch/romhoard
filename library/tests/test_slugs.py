"""Tests for slugs derived from user-typed names."""

import pytest

from devices.models import Device
from library.slugs import fit_slug, reserved_words, unique_slug
from romcollections.models import Collection


class TestFitSlug:
    def test_ascii_slugify(self):
        assert fit_slug("Super Mario Bros. 3", 50) == "super-mario-bros-3"

    def test_truncates_without_trailing_separator(self):
        assert fit_slug("abc def", 4) == "abc"

    def test_accents_transliterate_and_other_scripts_drop(self):
        assert fit_slug("Pokémon ポケモン", 50) == "pokemon"

    @pytest.mark.parametrize("text", ["", "ファミコン", "★★★", "---"])
    def test_nothing_usable_is_empty(self, text):
        assert fit_slug(text, 50) == ""


class TestReservedWords:
    def test_devices_reserve_routes_that_continue_past_first_segment(self):
        # presets/<slug>/ and import/preview/<token>/; "new/", "picker/" etc. end there.
        assert reserved_words("devices.urls") == {"import", "presets"}

    def test_collections_reserve_creator_shadowing_routes(self):
        # u/<creator>/, import/preview/<token>/, favorites/toggle/<pk>/
        assert reserved_words("romcollections.urls") == {"import", "favorites", "u"}


@pytest.mark.django_db
class TestUniqueSlug:
    def test_free_slug_used_as_is(self):
        assert unique_slug(Device, "Miyoo Mini", "device") == "miyoo-mini"

    def test_empty_name_uses_fallback(self):
        assert unique_slug(Device, "ファミコン", "device") == "device"

    def test_counter_on_collision(self):
        Device.objects.create(name="Miyoo Mini", slug="miyoo-mini")
        Device.objects.create(name="Miyoo Mini", slug="miyoo-mini-1")
        assert unique_slug(Device, "Miyoo Mini", "device") == "miyoo-mini-2"

    def test_counter_fits_field_length(self):
        max_length = Device._meta.get_field("slug").max_length
        Device.objects.create(name="Existing", slug="a" * max_length)
        slug = unique_slug(Device, "a" * 80, "device")
        assert slug == "a" * (max_length - 2) + "-1"

    def test_shortened_base_drops_trailing_separator(self):
        # "aaa...a-b" fits 50 chars; with "-1" the base cut lands on the hyphen.
        Device.objects.create(name="Existing", slug="a" * 47 + "-bc")
        assert unique_slug(Device, "a" * 47 + " bc", "device") == "a" * 47 + "-1"

    def test_reserved_slug_gets_counter(self):
        assert unique_slug(Device, "Presets", "device", reserved={"presets"}) == (
            "presets-1"
        )

    def test_scope_limits_uniqueness(self):
        Collection.objects.create(creator="alice", slug="picks", name="Picks")
        assert unique_slug(Collection, "Picks", "collection", creator="bob") == "picks"
        assert (
            unique_slug(Collection, "Picks", "collection", creator="alice") == "picks-1"
        )
