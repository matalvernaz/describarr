"""The watch list: which files are still waiting for a description, and what has been tried for each."""

import json

from pathlib import Path

import pytest

from describarr.watch_list import MISSING_FOLDER_DAYS, SET_ASIDE_SUFFIX, WATCH_FILENAME, WatchList

DAY = 86400


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def _library_file(tmp_path, name="Show.S20E08.mkv", content=b"picture"):
    season = tmp_path / "Show" / "Season 20"
    season.mkdir(parents=True, exist_ok=True)
    video = season / name
    video.write_bytes(content)
    return video


def _watch(tmp_path, keep_days=365, clock=None):
    return WatchList(tmp_path / "cache" / WATCH_FILENAME, keep_days, clock or Clock())


def _add(watch, video, episodes=(8,), **more):
    return watch.add(video, "Show", "2007", 20, list(episodes), **more)


# ── joining and leaving ──────────────────────────────────────────────────────

def test_a_file_joins_with_what_it_is(tmp_path):
    video = _library_file(tmp_path)
    watch = _watch(tmp_path)
    _add(watch, video, episode_title="Steady Grip", air_date="2026-11-22")
    entry = watch.get(video)
    assert (entry["title"], entry["series_year"], entry["season"], entry["episodes"]) == ("Show", "2007", 20, [8])
    assert (entry["episode_title"], entry["air_date"]) == ("Steady Grip", "2026-11-22")
    assert [listed["path"] for listed in watch.entries()] == [str(video)]


def test_a_second_miss_keeps_when_the_file_joined_and_what_was_asked_for_it(tmp_path):
    video = _library_file(tmp_path)
    clock = Clock()
    watch = _watch(tmp_path, clock=clock)
    _add(watch, video, episode_title="Steady Grip", air_date="2026-11-22")
    watch.looked(video)
    watch.set_copies(video, {"searches": 2})
    joined = watch.get(video)["added"]
    clock.now += 3 * DAY
    # A retry by hand carries neither the title nor the air date; what was known stays.
    _add(watch, video)
    entry = watch.get(video)
    assert entry["added"] == joined
    assert entry["looks"] == 1
    assert entry["copies"] == {"searches": 2}
    assert (entry["episode_title"], entry["air_date"]) == ("Steady Grip", "2026-11-22")


def test_a_list_that_is_switched_off_takes_nothing(tmp_path):
    video = _library_file(tmp_path)
    watch = _watch(tmp_path, keep_days=0)
    assert _add(watch, video) is None
    assert watch.entries() == []
    assert not (tmp_path / "cache" / WATCH_FILENAME).exists()


def test_a_file_leaves_when_asked(tmp_path):
    video = _library_file(tmp_path)
    watch = _watch(tmp_path)
    _add(watch, video)
    assert watch.remove(video) is True
    assert watch.get(video) is None
    assert watch.remove(video) is False


def test_the_longest_waiting_comes_first(tmp_path):
    clock = Clock()
    watch = _watch(tmp_path, clock=clock)
    later = _library_file(tmp_path, "Show.S20E09.mkv")
    earlier = _library_file(tmp_path, "Show.S20E08.mkv")
    _add(watch, earlier, episodes=(8,))
    clock.now += DAY
    _add(watch, later, episodes=(9,))
    assert [entry["path"] for entry in watch.entries()] == [str(earlier), str(later)]


# ── looks and refusals ───────────────────────────────────────────────────────

def test_a_look_is_counted_and_timed(tmp_path):
    video = _library_file(tmp_path)
    clock = Clock()
    watch = _watch(tmp_path, clock=clock)
    _add(watch, video)
    clock.now += DAY
    watch.looked(video)
    watch.looked(video)
    entry = watch.get(video)
    assert (entry["looks"], entry["last_look"]) == (2, clock.now)


def test_a_refused_recording_is_remembered_for_the_gate_that_judged_it(tmp_path):
    video = _library_file(tmp_path)
    watch = _watch(tmp_path)
    _add(watch, video)
    watch.remember_refusals(video, ["aaa", "bbb"], gate="2.3.0|60.0|1")
    assert watch.refused(video, "2.3.0|60.0|1") == {"aaa", "bbb"}


def test_another_gate_has_refused_nothing(tmp_path):
    """A new engine or a changed pass mark may accept what the old one refused."""
    video = _library_file(tmp_path)
    watch = _watch(tmp_path)
    _add(watch, video)
    watch.remember_refusals(video, ["aaa"], gate="2.3.0|60.0|1")
    assert watch.refused(video, "2.4.0|60.0|1") == frozenset()


def test_another_copy_at_the_same_path_has_refused_nothing(tmp_path):
    """The refusal was of the recording against that file; a replacement may line up."""
    video = _library_file(tmp_path)
    watch = _watch(tmp_path)
    _add(watch, video)
    watch.remember_refusals(video, ["aaa"], gate="g")
    video.write_bytes(b"a different copy of the picture")
    assert watch.refused(video, "g") == frozenset()
    # And a refusal recorded for the new copy does not bring the old one's back.
    watch.remember_refusals(video, ["ccc"], gate="g")
    assert watch.refused(video, "g") == {"ccc"}


def test_a_file_that_is_not_listed_remembers_nothing(tmp_path):
    video = _library_file(tmp_path)
    watch = _watch(tmp_path)
    watch.remember_refusals(video, ["aaa"], gate="g")
    watch.looked(video)
    assert watch.refused(video, "g") == frozenset()
    assert watch.entries() == []


# ── an earlier copy of the same episode ──────────────────────────────────────

def test_a_replacement_takes_over_what_sonarr_was_asked_for_the_copy_it_replaced(tmp_path):
    old = _library_file(tmp_path, "Show.S20E08.720p.mkv")
    watch = _watch(tmp_path)
    _add(watch, old)
    watch.set_copies(old, {"asked": [{"guid": "abc"}]})
    old.unlink()
    new = _library_file(tmp_path, "Show.S20E08.1080p.mkv")
    _add(watch, new)
    assert watch.get(new)["copies"] == {"asked": [{"guid": "abc"}]}
    assert watch.get(old) is None


def test_two_copies_that_both_exist_are_two_entries(tmp_path):
    first = _library_file(tmp_path, "Show.S20E08.720p.mkv")
    second = _library_file(tmp_path, "Show.S20E08.1080p.mkv")
    watch = _watch(tmp_path)
    _add(watch, first)
    watch.set_copies(first, {"asked": [{"guid": "abc"}]})
    _add(watch, second)
    assert watch.get(second)["copies"] == {}
    assert watch.get(first) is not None


def test_another_episode_hands_nothing_over(tmp_path):
    old = _library_file(tmp_path, "Show.S20E07.mkv")
    watch = _watch(tmp_path)
    _add(watch, old, episodes=(7,))
    watch.set_copies(old, {"asked": [{"guid": "abc"}]})
    old.unlink()
    new = _library_file(tmp_path, "Show.S20E08.mkv")
    _add(watch, new, episodes=(8,))
    assert watch.get(new)["copies"] == {}
    assert watch.get(old) is not None


def test_another_seasons_episode_of_the_same_number_hands_nothing_over(tmp_path):
    old = _library_file(tmp_path, "Show.S19E08.mkv")
    watch = _watch(tmp_path)
    watch.add(old, "Show", "2007", 19, [8])
    watch.set_copies(old, {"asked": [{"guid": "abc"}]})
    old.unlink()
    new = _library_file(tmp_path, "Show.S20E08.mkv")
    _add(watch, new)
    assert watch.get(new)["copies"] == {}
    assert watch.get(old) is not None


def test_another_shows_episode_hands_nothing_over(tmp_path):
    """The same season and number in another show's folder, under another title, is another episode."""
    other_season = tmp_path / "Another Show" / "Season 20"
    other_season.mkdir(parents=True)
    old = other_season / "Another.Show.S20E08.mkv"
    old.write_bytes(b"picture")
    watch = _watch(tmp_path)
    watch.add(old, "Another Show", "2011", 20, [8])
    watch.set_copies(old, {"asked": [{"guid": "abc"}]})
    old.unlink()
    new = _library_file(tmp_path, "Show.S20E08.mkv")
    _add(watch, new)
    assert watch.get(new)["copies"] == {}
    assert watch.get(old) is not None


def test_a_copy_under_another_spelling_of_the_title_is_known_by_its_folder(tmp_path):
    """A retry by hand names the show as its folder does; Sonarr's hook may name it otherwise."""
    old = _library_file(tmp_path, "Show.S20E08.720p.mkv")
    watch = _watch(tmp_path)
    watch.add(old, "Show (2007)", "2007", 20, [8])
    watch.set_copies(old, {"asked": [{"guid": "abc"}]})
    old.unlink()
    new = _library_file(tmp_path, "Show.S20E08.1080p.mkv")
    _add(watch, new)
    assert watch.get(new)["copies"] == {"asked": [{"guid": "abc"}]}
    assert watch.get(old) is None


def test_a_new_copy_at_the_same_path_is_recorded_as_the_file_it_now_is(tmp_path):
    video = _library_file(tmp_path)
    watch = _watch(tmp_path)
    _add(watch, video)
    watch.remember_refusals(video, ["aaa"], "gate-1")
    video.write_bytes(b"a longer, different copy of the picture")
    _add(watch, video)
    entry = watch.get(video)
    assert entry["refused"] == {}
    assert entry["file"] == [video.stat().st_size, video.stat().st_mtime_ns]


# ── pruning ──────────────────────────────────────────────────────────────────

def test_a_file_that_is_gone_from_its_folder_leaves_the_list(tmp_path):
    video = _library_file(tmp_path)
    kept = _library_file(tmp_path, "Show.S20E09.mkv")
    watch = _watch(tmp_path)
    _add(watch, video)
    _add(watch, kept, episodes=(9,))
    video.unlink()
    assert watch.prune() == 1
    assert [entry["path"] for entry in watch.entries()] == [str(kept)]


def test_a_list_that_is_switched_off_drops_nothing(tmp_path):
    """With no days to keep an entry every one would be too old, and a day switched off would empty the list."""
    video = _library_file(tmp_path)
    clock = Clock()
    _add(_watch(tmp_path, clock=clock), video)
    clock.now += DAY
    assert _watch(tmp_path, keep_days=0, clock=clock).prune() == 0
    assert _watch(tmp_path, clock=clock).get(video) is not None


def test_a_file_whose_folder_is_missing_too_is_kept_for_a_month(tmp_path):
    """A library that is not mounted looks exactly like one that has been emptied."""
    video = _library_file(tmp_path)
    clock = Clock()
    watch = _watch(tmp_path, clock=clock)
    _add(watch, video)
    video.unlink()
    video.parent.rmdir()
    assert watch.prune() == 0
    clock.now += (MISSING_FOLDER_DAYS - 1) * DAY
    assert watch.prune() == 0
    assert watch.get(video) is not None
    clock.now += 2 * DAY
    assert watch.prune() == 1


def test_a_folder_that_comes_back_starts_the_month_again(tmp_path):
    video = _library_file(tmp_path)
    clock = Clock()
    watch = _watch(tmp_path, clock=clock)
    _add(watch, video)
    content = video.read_bytes()
    video.unlink()
    video.parent.rmdir()
    watch.prune()
    clock.now += (MISSING_FOLDER_DAYS - 1) * DAY
    # The mount is back.
    video.parent.mkdir()
    video.write_bytes(content)
    assert watch.prune() == 0
    video.unlink()
    video.parent.rmdir()
    clock.now += 5 * DAY
    assert watch.prune() == 0


def test_an_entry_is_given_up_after_the_days_it_is_kept(tmp_path):
    video = _library_file(tmp_path)
    clock = Clock()
    watch = _watch(tmp_path, keep_days=10, clock=clock)
    _add(watch, video)
    clock.now += 9 * DAY
    assert watch.prune() == 0
    clock.now += 2 * DAY
    assert watch.prune() == 1


# ── the file itself ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("content", [b"{ not json", b"\xff\xfe not text", b"[1, 2]", b'{"episodes": []}'])
def test_a_list_that_cannot_be_understood_is_set_aside_and_a_new_one_started(tmp_path, content):
    """It must not stop the worker, and what it held is a year of misses nothing else records."""
    video = _library_file(tmp_path)
    watch = _watch(tmp_path)
    (tmp_path / "cache").mkdir()
    list_file = tmp_path / "cache" / WATCH_FILENAME
    list_file.write_bytes(content)
    try:
        listed = watch.entries()
    except (ValueError, TypeError, AttributeError) as exc:
        listed = f"the list could not be read: {exc!r}"
    assert listed == []
    _add(watch, video)
    assert watch.get(video) is not None
    aside = tmp_path / "cache" / (WATCH_FILENAME + SET_ASIDE_SUFFIX)
    assert aside.exists() and aside.read_bytes() == content


def test_a_list_that_cannot_be_read_just_now_is_never_written_over(monkeypatch, tmp_path):
    """A read that fails is not an empty list: saving after it would wipe every entry."""
    video = _library_file(tmp_path)
    later = _library_file(tmp_path, "Show.S20E09.mkv")
    watch = _watch(tmp_path)
    _add(watch, video)
    list_file = tmp_path / "cache" / WATCH_FILENAME
    before = list_file.read_bytes()
    read_bytes = Path.read_bytes

    def failing(path):
        if path == list_file:
            raise OSError(5, "Input/output error")
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", failing)
    try:
        assert watch.entries() == []
        assert _add(watch, later, episodes=(9,)) is not None
        watch.looked(video)
        watch.prune()
    except OSError:
        pytest.fail("a list that could not be read stopped its caller")
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    assert list_file.read_bytes() == before
    assert not (tmp_path / "cache" / (WATCH_FILENAME + SET_ASIDE_SUFFIX)).exists()
    assert [entry.get("path") for entry in watch.entries()] == [str(video)]


def test_an_entry_of_the_wrong_shape_is_left_out_and_the_rest_are_kept(tmp_path):
    """One bad entry must not stop the nightly pass."""
    video = _library_file(tmp_path)
    watch = _watch(tmp_path)
    _add(watch, video)
    list_file = tmp_path / "cache" / WATCH_FILENAME
    state = json.loads(list_file.read_text())
    state["episodes"]["/tv/junk.mkv"] = "not an entry"
    state["episodes"]["/tv/pathless.mkv"] = {"title": "Show"}
    list_file.write_text(json.dumps(state))
    try:
        listed = [entry["path"] for entry in watch.entries()]
    except (TypeError, ValueError, AttributeError) as exc:
        listed = f"the list could not be read: {exc!r}"
    assert listed == [str(video)]


def test_the_day_the_catalogue_was_asked_is_kept(tmp_path):
    video = _library_file(tmp_path)
    watch = _watch(tmp_path)
    assert watch.catalogue_checked() == ""
    watch.set_catalogue_checked("2026-12-09")
    _add(watch, video)
    assert watch.catalogue_checked() == "2026-12-09"
    assert watch.get(video) is not None
