"""Tests for the normalize_genres management command."""

from io import StringIO

import pytest
from django.core.management import call_command

from library.models import Game, Genre, System

pytestmark = pytest.mark.django_db


@pytest.fixture
def make_game():
    """Return a factory creating games tagged with the given genres."""
    system = System.objects.create(
        name="Test System", slug="test", extensions=[".bin"], folder_names=["test"]
    )

    def _make(name: str, *genres: Genre) -> Game:
        game = Game.objects.create(name=name, system=system)
        game.genres.set(genres)
        return game

    return _make


def normalize(*args: str) -> str:
    """Run the command and return its output."""
    out = StringIO()
    call_command("normalize_genres", *args, stdout=out)
    return out.getvalue()


def genre_names(game: Game) -> set[str]:
    """Return the names of a game's genres."""
    return set(game.genres.values_list("name", flat=True))


def test_rename_with_same_slug_keeps_the_genre_on_its_games(make_game):
    """'Board game' -> 'Board Game' only changes case; both slugs are equal."""
    genre = Genre.objects.create(name="Board game", slug="board-game")
    action = Genre.objects.create(name="Action", slug="action")
    games = [make_game("Chess", genre, action), make_game("Othello", genre)]

    out = normalize()

    genre.refresh_from_db()
    assert genre.name == "Board Game"
    assert genre_names(games[0]) == {"Board Game", "Action"}
    assert genre_names(games[1]) == {"Board Game"}
    assert "Normalized 1 genres, deleted 0 old genres" in out


def test_rename_with_same_slug_keeps_parent_and_children(make_game):
    """A spelling fix must not disturb the genre's place in the hierarchy."""
    parent = Genre.objects.create(name="Tabletop", slug="tabletop")
    genre = Genre.objects.create(name="Board game", slug="board-game", parent=parent)
    child = Genre.objects.create(
        name="Board game / Chess", slug="board-game-chess", parent=genre
    )
    game = make_game("Battle Chess", child)

    normalize()

    genre.refresh_from_db()
    child.refresh_from_db()
    assert (genre.name, genre.parent) == ("Board Game", parent)
    assert child.parent == genre
    assert genre_names(game) == {"Board game / Chess"}


def test_old_genre_is_merged_into_existing_canonical_genre(make_game):
    """Games move to the canonical genre without losing their other genres."""
    old = Genre.objects.create(name="Role Playing Game", slug="role-playing-game")
    rpg = Genre.objects.create(name="RPG", slug="rpg")
    action = Genre.objects.create(name="Action", slug="action")
    only_old = make_game("Phantasy Star", old)
    both = make_game("Ys", old, rpg, action)

    normalize()

    assert not Genre.objects.filter(pk=old.pk).exists()
    assert genre_names(only_old) == {"RPG"}
    assert genre_names(both) == {"RPG", "Action"}


def test_canonical_genre_is_created_when_missing(make_game):
    """A subgenre that becomes a standalone genre gets no parent."""
    shooter = Genre.objects.create(name="Shooter", slug="shooter")
    fpv = Genre.objects.create(name="Shooter / FPV", slug="shooter-fpv", parent=shooter)
    game = make_game("Doom", shooter, fpv)

    normalize()

    fps = Genre.objects.get(name="FPS")
    assert (fps.slug, fps.parent) == ("fps", None)
    assert genre_names(game) == {"Shooter", "FPS"}
    assert Genre.objects.filter(pk=shooter.pk).exists()


def test_children_move_to_the_canonical_genre(make_game):
    """Deleting the old parent must not orphan its subgenres."""
    old = Genre.objects.create(name="Racing, Driving", slug="racing-driving")
    child = Genre.objects.create(
        name="Racing, Driving / Plane", slug="racing-driving-plane", parent=old
    )
    parent_game = make_game("Outrun", old)
    child_game = make_game("Pilotwings", old, child)

    normalize()

    racing = Genre.objects.get(name="Racing")
    child.refresh_from_db()
    assert child.parent == racing
    assert genre_names(parent_game) == {"Racing"}
    assert genre_names(child_game) == {"Racing", "Racing, Driving / Plane"}
    # The hierarchy still hides the parent when the subgenre is present.
    assert child_game.display_genres() == [child]


def test_gameless_parent_hands_its_children_over(make_game):
    """A parent no game uses directly still defines a hierarchy."""
    old = Genre.objects.create(name="Racing, Driving", slug="racing-driving")
    child = Genre.objects.create(
        name="Racing, Driving / Plane", slug="racing-driving-plane", parent=old
    )
    make_game("Pilotwings", child)

    normalize()

    child.refresh_from_db()
    assert child.parent is not None
    assert child.parent.name == "Racing"
    assert not Genre.objects.filter(pk=old.pk).exists()


def test_parent_and_child_both_merging_into_one_genre(make_game):
    """'Various' and 'Various / Utilities' both become 'Misc'."""
    various = Genre.objects.create(name="Various", slug="various")
    utilities = Genre.objects.create(
        name="Various / Utilities", slug="various-utilities", parent=various
    )
    game = make_game("Basic", various, utilities)

    normalize()

    misc = Genre.objects.get(name="Misc")
    assert misc.parent is None
    assert genre_names(game) == {"Misc"}


def test_canonical_child_of_the_old_genre_does_not_become_its_own_parent(make_game):
    """Reparenting the old genre's children must not create a cycle."""
    old = Genre.objects.create(name="Music and Dancing", slug="music-and-dancing")
    rhythm = Genre.objects.create(name="Rhythm", slug="rhythm", parent=old)
    game = make_game("Parappa", old)

    normalize()

    rhythm.refresh_from_db()
    assert rhythm.parent is None
    assert genre_names(game) == {"Rhythm"}


def test_unused_old_genre_is_deleted():
    """An old genre with neither games nor subgenres just goes away."""
    Genre.objects.create(name="Fishing", slug="fishing")

    out = normalize()

    assert not Genre.objects.exists()
    assert "deleted 1 old genres" in out


def test_second_run_changes_nothing(make_game):
    """The command is safe to repeat."""
    board = Genre.objects.create(name="Board game", slug="board-game")
    asiatic = Genre.objects.create(name="Asiatic board game", slug="asiatic-board-game")
    games = [make_game("Chess", board), make_game("Shogi", asiatic)]

    normalize()
    out = normalize()

    assert "Normalized 0 genres, deleted 0 old genres" in out
    assert [genre_names(game) for game in games] == [{"Board Game"}, {"Board Game"}]


def test_dry_run_changes_nothing(make_game):
    """--dry-run reports the same totals but leaves every row alone."""
    board = Genre.objects.create(name="Board game", slug="board-game")
    old = Genre.objects.create(name="Racing, Driving", slug="racing-driving")
    child = Genre.objects.create(
        name="Racing, Driving / Plane", slug="racing-driving-plane", parent=old
    )
    game = make_game("Mixed", board, old)
    before = list(Genre.objects.order_by("pk").values())

    out = normalize("--dry-run")

    assert list(Genre.objects.order_by("pk").values()) == before
    assert genre_names(game) == {"Board game", "Racing, Driving"}
    child.refresh_from_db()
    assert child.parent == old
    assert "[DRY RUN] Normalized 2 genres, deleted 1 old genres" in out
