"""The ROM set download picker modal (library/_romset_download_picker.html)."""

import re

import pytest
from django.urls import reverse

from library.models import ROM, Game, ROMSet, System

# Tailwind's CDN build cannot apply an opacity modifier to a CSS variable
# colour: `bg-[var(--color-primary)]/10` generates no rule at all.
VAR_WITH_OPACITY = re.compile(r"\[var\(--[\w-]+\)\]/\d+")


@pytest.fixture
def multi_disc_set(db) -> ROMSet:
    system = System.objects.create(
        slug="psx-picker", name="PlayStation", extensions=[".bin"], folder_names=[]
    )
    game = Game.objects.create(name="Final Fantasy VII", system=system)
    rom_set = ROMSet.objects.create(game=game, region="USA")
    for disc in (1, 2):
        ROM.objects.create(
            rom_set=rom_set,
            file_path=f"/roms/ff7-disc{disc}.bin",
            file_name=f"ff7-disc{disc}.bin",
            file_size=1024,
            disc=disc,
        )
    return rom_set


def render_picker(client, rom_set: ROMSet) -> str:
    response = client.get(reverse("library:romset_download_picker", args=[rom_set.pk]))
    assert response.status_code == 200
    return response.content.decode()


def test_disc_badges_use_defined_styles(client, multi_disc_set):
    html = render_picker(client, multi_disc_set)
    classes = " ".join(re.findall(r'class="([^"]*)"', html))
    assert not VAR_WITH_OPACITY.search(classes)
    assert re.search(r'<span class="retro-badge[^"]*">\s*Disc 1</span>', html)


def test_zip_button_starts_the_picked_set(client, multi_disc_set):
    """romsetPicker.start() takes no arguments: the set is the one it opened."""
    html = render_picker(client, multi_disc_set)
    assert '@click="$store.romsetPicker.start()"' in html


def test_game_page_offers_every_multi_file_version(client, multi_disc_set):
    """A non-default version of several files can be downloaded too, through
    the one picker modal the page includes."""
    game = multi_disc_set.game
    default_set = ROMSet.objects.create(game=game, region="Japan")
    ROM.objects.create(
        rom_set=default_set,
        file_path="/roms/ff7-japan.bin",
        file_name="ff7-japan.bin",
        file_size=1024,
    )
    game.default_rom_set = default_set
    game.save()

    response = client.get(reverse("library:game_detail", args=[game.pk]))
    html = response.content.decode()

    # Desktop table and mobile cards; never for the single-file default set,
    # whose own row downloads it
    assert html.count(f"$store.romsetPicker.open({multi_disc_set.pk})") == 2
    assert f"$store.romsetPicker.open({default_set.pk})" not in html
    assert "Download this version (2 files)" in html
    assert html.count('id="romset-download-modal-content"') == 1
