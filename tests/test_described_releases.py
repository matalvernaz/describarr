"""Asking Sonarr for a described copy of a waiting episode: when, which release, and what is never fetched.

The shapes are Sonarr's own (read from a live Sonarr 5, 2026-12-09): a quality profile lists its qualities worst first and gathers the WEB ones into groups, and a release Sonarr turned down only because the library has a file says so in words that begin "Existing file".
"""

import pytest

from describarr import described_releases as described
from describarr.sonarr import EpisodeRecord, SonarrError
from describarr.watch_list import WATCH_FILENAME, WatchList

HOUR = 3600
DAY = 86400
# Noon on 2026-12-09, UTC.
NOW = 1_796_846_400.0 - (1_796_846_400.0 % DAY) + 12 * HOUR

FORMAT = "Audio Description"

HDTV_1080, WEBRIP_1080, WEBDL_1080, BLURAY_1080, WEBDL_2160 = 9, 15, 3, 7, 18

# The middle of the live "HD - 720p/1080p" profile.
PROFILE = {"id": 6, "name": "HD - 720p/1080p", "upgradeAllowed": False, "items": [
    {"quality": {"id": 0, "name": "Unknown"}, "items": [], "allowed": False},
    {"quality": {"id": HDTV_1080, "name": "HDTV-1080p"}, "items": [], "allowed": True},
    {"id": 1002, "name": "WEB 1080p", "allowed": True, "items": [
        {"quality": {"id": WEBRIP_1080, "name": "WEBRip-1080p"}, "items": [], "allowed": True},
        {"quality": {"id": WEBDL_1080, "name": "WEBDL-1080p"}, "items": [], "allowed": True},
    ]},
    {"quality": {"id": BLURAY_1080, "name": "Bluray-1080p"}, "items": [], "allowed": True},
]}
RANKS = described.quality_ranks(PROFILE)

EXISTING = ["Existing file meets cutoff: HDTV-720p",
            "Existing file and the Quality profile does not allow upgrades"]


def _quality(quality_id, version=1, real=0):
    return {"quality": {"id": quality_id, "name": str(quality_id)},
            "revision": {"version": version, "real": real, "isRepack": version > 1}}


def _release(guid="described-1", quality=WEBDL_1080, formats=(FORMAT,), score=100, **changes):
    release = {
        "guid": guid, "indexerId": 4,
        "title": "Heartland.2007.CA.S20E08.A.Ride.or.Die.with.Audio.Description.1080p.CBC.WEB-DL.AAC2.0.H.264-Kitsune",
        "quality": _quality(quality), "fullSeason": False,
        "mappedSeriesId": 96, "mappedSeasonNumber": 20, "mappedEpisodeNumbers": [8],
        "episodeRequested": True, "downloadAllowed": True,
        "rejected": True, "temporarilyRejected": False, "rejections": list(EXISTING),
        "languages": [{"id": 1, "name": "English"}],
        "customFormats": [{"id": 10, "name": name} for name in formats], "customFormatScore": score,
    }
    release.update(changes)
    return release


def _library_file(quality=WEBDL_1080, version=1, score=0):
    return {"id": 16210, "quality": _quality(quality, version), "customFormats": [],
            "customFormatScore": score}


def _objection(release, library_file=None, asked=()):
    return described.objection(
        release, series_id=96, season=20, episodes=[8],
        library_file=library_file or _library_file(), ranks=RANKS, already_asked=set(asked))


def _why_not(release, library_file=None, asked=()):
    """The objection in words, or "" when there is none, for tests that look for a word in it."""
    return _objection(release, library_file, asked) or ""


# ── where a quality stands ───────────────────────────────────────────────────

def test_a_profile_ranks_its_qualities_worst_first_and_a_group_as_one():
    assert RANKS[HDTV_1080] < RANKS[WEBDL_1080] < RANKS[BLURAY_1080]
    # The two WEB qualities are one quality to Sonarr's import.
    assert RANKS[WEBRIP_1080] == RANKS[WEBDL_1080]
    assert 0 in RANKS and WEBDL_2160 not in RANKS


# ── which release ────────────────────────────────────────────────────────────

def test_a_described_copy_of_the_same_quality_is_taken():
    assert _objection(_release()) is None


def test_a_described_copy_of_a_better_quality_is_taken():
    assert _objection(_release(quality=BLURAY_1080)) is None


def test_a_release_without_the_format_is_not_a_described_copy():
    assert described.carries_format(_release(formats=("Dual Audio",)), FORMAT) is False
    assert described.carries_format(_release(formats=("audio description",)), FORMAT) is True


def test_a_whole_season_is_never_fetched():
    assert "season" in _why_not(_release(fullSeason=True))


@pytest.mark.parametrize("wrong", [
    {"mappedSeriesId": 12}, {"mappedSeasonNumber": 19}, {"mappedEpisodeNumbers": [9]},
    {"mappedEpisodeNumbers": [8, 9]}, {"mappedEpisodeNumbers": []}, {"mappedSeriesId": None},
])
def test_a_release_sonarr_maps_to_anything_else_is_never_fetched(wrong):
    assert _objection(_release(**wrong)) is not None


@pytest.mark.parametrize("said", [
    "Release is blocklisted", "Not enough seeders: 0. Minimum seeders: 1",
    "WEBDL-2160p is not wanted in profile", "Release in queue is of equal or higher preference: WEBDL-1080p v1",
    "Unable to determine release group for the existing file",
])
def test_any_other_objection_of_sonarrs_stands(said):
    why_not = _objection(_release(rejections=EXISTING + [said]))
    assert why_not is not None and said in why_not


def test_a_release_sonarr_is_holding_back_or_forbids_is_left():
    assert _objection(_release(temporarilyRejected=True)) is not None
    assert _objection(_release(downloadAllowed=False)) is not None
    assert _objection(_release(episodeRequested=False)) is not None


def test_a_lower_quality_is_never_fetched():
    """Sonarr's import would refuse it, and the download would sit in its queue."""
    assert "lower" in _why_not(_release(quality=HDTV_1080))


def test_a_described_webrip_replaces_a_plain_web_dl_of_the_same_group():
    """One quality to Sonarr's import, which is what decides whether the copy is kept."""
    assert _objection(_release(quality=WEBRIP_1080), _library_file(quality=WEBDL_1080)) is None


@pytest.mark.parametrize("offered, held", [(WEBDL_1080, WEBRIP_1080), (WEBRIP_1080, WEBDL_1080)])
def test_inside_a_group_the_tie_breaks_still_decide(offered, held):
    assert "revision" in _why_not(_release(quality=offered), _library_file(quality=held, version=2))
    assert "custom formats" in _why_not(_release(quality=offered, score=100), _library_file(quality=held, score=500))


def test_a_better_quality_owes_nothing_to_the_tie_breaks():
    """Sonarr's import applies them only between files of one quality."""
    assert _objection(_release(quality=BLURAY_1080, score=0), _library_file(version=2, score=500)) is None


def test_the_librarys_repack_is_not_replaced_by_an_earlier_revision():
    assert "revision" in _why_not(_release(), _library_file(version=2))
    repack = _release()
    repack["quality"] = _quality(WEBDL_1080, version=2)
    assert _objection(repack, _library_file(version=2)) is None


def test_a_copy_that_scores_lower_on_sonarrs_formats_is_not_fetched():
    assert "custom formats" in _why_not(_release(score=100), _library_file(score=1000))
    assert _objection(_release(score=1000), _library_file(score=1000)) is None


def test_a_copy_that_is_not_english_is_not_fetched():
    assert "English" in _why_not(_release(languages=[{"id": 2, "name": "French"}]))
    assert "English" in _why_not(_release(languages=[]))


def test_a_copy_asked_for_before_is_not_asked_for_again():
    assert "before" in _why_not(_release(guid="described-1"), asked=["described-1"])


def test_a_quality_the_profile_does_not_list_is_left():
    assert _objection(_release(quality=WEBDL_2160)) is not None
    assert _objection(_release(), _library_file(quality=WEBDL_2160)) is not None


def test_the_first_acceptable_described_release_in_sonarrs_order_is_chosen():
    plain = _release(guid="plain", formats=())
    season = _release(guid="season", fullSeason=True)
    first = _release(guid="first")
    second = _release(guid="second")
    release, passed_over = described.choose(
        [plain, season, first, second], FORMAT, series_id=96, season=20, episodes=[8],
        library_file=_library_file(), ranks=RANKS, already_asked=set())
    assert release["guid"] == "first"
    assert len(passed_over) == 1 and "whole season" in passed_over[0]


# ── when to ask ──────────────────────────────────────────────────────────────

def _entry(added_hours_ago=1.0, air_date="2026-12-06", **copies):
    return {"path": "/tv/x.mkv", "title": "Heartland (2007) (CA)", "season": 20, "episodes": [8],
            "air_date": air_date, "added": NOW - added_hours_ago * HOUR, "copies": dict(copies)}


def test_the_first_search_comes_half_an_hour_after_the_miss():
    """The described copy is usually posted beside the plain one, a little behind."""
    assert described.is_due(_entry(added_hours_ago=0.25), NOW) is False
    assert described.is_due(_entry(added_hours_ago=0.6), NOW) is True


def test_each_later_search_waits_for_its_hour():
    assert described.is_due(_entry(added_hours_ago=2, searches=1, last_search=NOW - HOUR), NOW) is False
    assert described.is_due(_entry(added_hours_ago=3.5, searches=1, last_search=NOW - HOUR), NOW) is True
    assert described.is_due(_entry(added_hours_ago=30, searches=4, last_search=NOW - HOUR), NOW) is False
    assert described.is_due(_entry(added_hours_ago=49, searches=4, last_search=NOW - HOUR), NOW) is True


def test_the_schedule_ends():
    every = len(described.SEARCH_AT_HOURS)
    assert described.is_due(_entry(added_hours_ago=9999, air_date="", searches=every - 1), NOW) is True
    assert described.is_due(_entry(added_hours_ago=9999, air_date="", searches=every), NOW) is False


def test_a_file_that_joined_long_after_airing_is_searched_for_sparsely():
    """Its described copy, if there is one, was posted long ago: the first search finds it."""
    late = dict(air_date="2026-11-20")
    assert described.search_hours(_entry(**late)) == described.LATE_SEARCH_AT_HOURS
    assert described.is_due(_entry(added_hours_ago=0.6, **late), NOW) is True
    assert described.is_due(_entry(added_hours_ago=100, searches=1, last_search=NOW - 99 * HOUR, **late), NOW) is False
    assert described.is_due(_entry(added_hours_ago=169, searches=1, last_search=NOW - 99 * HOUR, **late), NOW) is True
    # Joined on 10 November, three weeks after it aired: the third search was the last.
    ended = _entry(added_hours_ago=700, air_date="2026-10-20", searches=3, last_search=NOW - 99 * HOUR)
    assert described.is_due(ended, NOW) is False
    ended["copies"]["searches"] = 2
    assert described.is_due(ended, NOW) is True


def test_a_file_that_joined_within_a_week_of_airing_gets_the_full_schedule():
    assert described.search_hours(_entry(air_date="2026-12-03")) == described.SEARCH_AT_HOURS
    assert described.search_hours(_entry(air_date="")) == described.SEARCH_AT_HOURS


def test_two_searches_are_never_closer_than_half_an_hour():
    """A list seeded with old misses owes every search at once."""
    entry = _entry(added_hours_ago=500, searches=2, last_search=NOW - 600)
    assert described.is_due(entry, NOW) is False
    entry["copies"]["last_search"] = NOW - 1900
    assert described.is_due(entry, NOW) is True


def test_an_episode_that_aired_long_ago_is_not_asked_about():
    assert described.is_due(_entry(air_date="2026-09-01"), NOW) is False
    assert described.is_due(_entry(air_date="2014-03-04"), NOW) is False


def test_an_episode_with_no_air_date_is_asked_about_so_sonarr_can_say():
    assert described.is_due(_entry(air_date=""), NOW) is True


def test_a_copy_that_was_asked_for_is_waited_on_for_a_day():
    asked = [{"guid": "described-1", "title": "x", "at": NOW - 5 * HOUR}]
    assert described.is_due(_entry(added_hours_ago=100, searches=2, asked=asked), NOW) is False
    asked[0]["at"] = NOW - 25 * HOUR
    assert described.is_due(_entry(added_hours_ago=100, searches=2, asked=asked), NOW) is True


def test_no_more_than_two_copies_are_ever_asked_for():
    asked = [{"guid": "one", "at": NOW - 99 * HOUR}, {"guid": "two", "at": NOW - 50 * HOUR}]
    assert described.is_due(_entry(added_hours_ago=200, searches=3, asked=asked), NOW) is False


def test_a_closed_episode_is_never_asked_about():
    assert described.is_due(_entry(closed="aired too long ago"), NOW) is False


def test_a_copy_is_overdue_after_a_day_and_said_so_once():
    asked = [{"guid": "described-1", "title": "the copy", "at": NOW - 23 * HOUR}]
    assert described.overdue(_entry(asked=asked), NOW) is None
    asked[0]["at"] = NOW - 25 * HOUR
    assert described.overdue(_entry(asked=asked), NOW)["title"] == "the copy"
    assert described.overdue(_entry(asked=asked, told_overdue=1), NOW) is None
    # A second copy that is late too is said once more.
    asked.append({"guid": "described-2", "title": "another", "at": NOW - 30 * HOUR})
    assert described.overdue(_entry(asked=asked, told_overdue=1), NOW)["title"] == "another"


# ── asking ───────────────────────────────────────────────────────────────────

class FakeSonarr:
    """The few answers asking needs, and a record of what was asked."""

    def __init__(self):
        self.record = EpisodeRecord(series_id=96, file_id=16210, episode_ids=(35442,), season=20,
                                    episode=8, title="A Ride or Die", air_date="2026-12-06")
        self.releases = [_release()]
        self.library_file = _library_file()
        self.queue = []
        self.asked = []
        self.posted = []
        self.down = False

    def episode_record(self, video_path, season, episode):
        return self.record

    def get(self, path, params=None, timeout=None):
        self.asked.append(path)
        if self.down:
            raise SonarrError("ConnectionError")
        if path == "series/96":
            return {"id": 96, "qualityProfileId": 6}
        if path == "qualityprofile/6":
            return PROFILE
        if path == "episodefile/16210":
            return self.library_file
        if path == "queue/details":
            assert params == {"seriesId": 96}
            return self.queue
        if path == "release":
            assert params == {"episodeId": 35442}
            return self.releases
        raise AssertionError(f"unexpected request: {path}")

    def post(self, path, body, timeout=None):
        self.posted.append((path, body))
        return body


@pytest.fixture
def sonarr():
    return FakeSonarr()


def _video(tmp_path, name="Heartland.2007.CA.S20E08.A.Ride.or.Die.1080p.mkv"):
    video = tmp_path / "Heartland (2007) (CA)" / "Season 20" / name
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"picture")
    return video


def _ask(sonarr, tmp_path, has_description=lambda path: False, **entry_changes):
    entry = _entry(**entry_changes)
    entry["path"] = str(_video(tmp_path))
    return described.ask_for(sonarr, entry, FORMAT, has_description, NOW)


def test_sonarr_is_asked_to_fetch_the_described_copy(sonarr, tmp_path):
    copies = _ask(sonarr, tmp_path)
    assert sonarr.posted == [("release", {"guid": "described-1", "indexerId": 4})]
    assert [(copy["guid"], copy["at"]) for copy in copies.get("asked") or []] == [("described-1", NOW)]
    assert copies.get("searches") == 1 and copies.get("last_search") == NOW


def test_nothing_is_fetched_when_sonarr_finds_no_described_copy(sonarr, tmp_path):
    sonarr.releases = [_release(formats=())]
    copies = _ask(sonarr, tmp_path)
    assert sonarr.posted == []
    assert copies.get("searches") == 1 and not copies.get("asked")


def test_nothing_is_fetched_when_the_only_described_copy_is_unsuitable(sonarr, tmp_path):
    sonarr.releases = [_release(quality=HDTV_1080)]
    assert _ask(sonarr, tmp_path).get("asked") is None
    assert sonarr.posted == []


def test_nothing_is_searched_or_fetched_while_sonarr_is_already_fetching_the_episode(sonarr, tmp_path):
    sonarr.queue = [{"id": 1, "episodeId": 35442, "title": "some copy"}]
    copies = _ask(sonarr, tmp_path)
    assert "release" not in sonarr.asked and sonarr.posted == []
    assert copies.get("searches") == 1


def test_another_episodes_download_in_the_queue_is_no_reason_to_wait(sonarr, tmp_path):
    sonarr.queue = [{"id": 1, "episodeId": 35443, "title": "next week's"}]
    _ask(sonarr, tmp_path)
    assert len(sonarr.posted) == 1


def test_a_file_sonarr_does_not_know_is_closed_without_a_search(sonarr, tmp_path):
    sonarr.record = None
    copies = _ask(sonarr, tmp_path)
    assert copies.get("closed") and sonarr.asked == [] and sonarr.posted == []


@pytest.mark.parametrize("ids", [(), (0,), (0, 35443)])
def test_a_record_without_sonarrs_id_for_the_episode_is_closed_without_a_search(sonarr, tmp_path, ids):
    """The search is asked by that id; without one Sonarr would only answer with an error, every round."""
    sonarr.record = EpisodeRecord(96, 16210, ids, 20, 8, "A Ride or Die", "2026-12-06")
    copies = _ask(sonarr, tmp_path)
    assert copies.get("closed") and sonarr.asked == [] and sonarr.posted == []


def test_sonarrs_air_date_closes_an_old_episode_the_list_had_no_date_for(sonarr, tmp_path):
    sonarr.record = EpisodeRecord(96, 16210, (35442,), 20, 8, "A Ride or Die", "2014-03-04")
    copies = _ask(sonarr, tmp_path, air_date="")
    assert copies.get("closed") and sonarr.asked == [] and sonarr.posted == []


def test_an_episode_nobody_can_date_is_closed(sonarr, tmp_path):
    sonarr.record = EpisodeRecord(96, 16210, (35442,), 20, 8, "A Ride or Die", "")
    assert _ask(sonarr, tmp_path, air_date="").get("closed")
    assert sonarr.posted == []


def test_a_file_described_while_sonarr_searched_is_left_alone(sonarr, tmp_path):
    copies = _ask(sonarr, tmp_path, has_description=lambda path: True)
    assert sonarr.posted == [] and not copies.get("asked")


def test_a_copy_already_asked_for_is_not_asked_for_twice(sonarr, tmp_path):
    asked = [{"guid": "described-1", "title": "x", "at": NOW - 30 * HOUR}]
    copies = _ask(sonarr, tmp_path, asked=asked, searches=3)
    assert sonarr.posted == [] and len(copies.get("asked") or []) == 1


def test_a_sonarr_that_cannot_be_asked_raises_and_uses_up_no_search(sonarr, tmp_path):
    sonarr.down = True
    with pytest.raises(SonarrError):
        _ask(sonarr, tmp_path)
    assert sonarr.posted == []


# ── a round ──────────────────────────────────────────────────────────────────

def _watch(tmp_path, clock):
    return WatchList(tmp_path / "cache" / WATCH_FILENAME, 365, clock)


def _round(watch, sonarr, told=None, has_description=lambda path: False):
    return described.round_of_asking(
        watch, sonarr, FORMAT, has_description,
        (lambda entry, copy: told.append((entry["path"], copy["title"]))) if told is not None else (lambda entry, copy: None),
        NOW)


def test_a_round_asks_about_the_episodes_whose_turn_it_is_and_records_it(sonarr, tmp_path):
    watch = _watch(tmp_path, lambda: NOW - HOUR)
    video = _video(tmp_path)
    watch.add(video, "Heartland (2007) (CA)", "2007", 20, [8], air_date="2026-12-06")
    assert _round(watch, sonarr) == 1
    copies = watch.get(video)["copies"]
    assert [copy["guid"] for copy in copies.get("asked") or []] == ["described-1"]
    # And not again in the next round: the copy is awaited.
    assert _round(watch, sonarr) == 0
    assert len(sonarr.posted) == 1


def test_a_round_asks_about_only_a_few(sonarr, tmp_path):
    watch = _watch(tmp_path, lambda: NOW - HOUR)
    for number in range(1, 7):
        video = _video(tmp_path, f"Heartland.S20E{number:02d}.mkv")
        watch.add(video, "Heartland (2007) (CA)", "2007", 20, [number], air_date="2026-12-06")
    sonarr.releases = []
    assert _round(watch, sonarr) == described.MAX_SEARCHES_A_ROUND


def test_a_round_never_asks_on_behalf_of_a_file_that_is_gone(sonarr, tmp_path):
    watch = _watch(tmp_path, lambda: NOW - HOUR)
    video = _video(tmp_path)
    watch.add(video, "Heartland (2007) (CA)", "2007", 20, [8], air_date="2026-12-06")
    video.unlink()
    assert _round(watch, sonarr) == 0 and sonarr.posted == []


def test_a_sonarr_that_is_down_ends_the_round_and_uses_up_no_search(sonarr, tmp_path):
    watch = _watch(tmp_path, lambda: NOW - HOUR)
    videos = []
    for number in (1, 2):
        video = _video(tmp_path, f"Heartland.S20E{number:02d}.mkv")
        watch.add(video, "Heartland (2007) (CA)", "2007", 20, [number], air_date="2026-12-06")
        videos.append(video)
    sonarr.down = True
    assert _round(watch, sonarr) == 1
    first = watch.get(videos[0])["copies"]
    assert first.get("searches", 0) == 0 and first.get("last_search") == NOW
    assert watch.get(videos[1])["copies"] == {}


def test_a_copy_that_never_arrived_is_told_of_once(sonarr, tmp_path):
    watch = _watch(tmp_path, lambda: NOW - 100 * HOUR)
    video = _video(tmp_path)
    watch.add(video, "Heartland (2007) (CA)", "2007", 20, [8], air_date="2026-12-06")
    watch.set_copies(video, {"searches": 4, "last_search": NOW - 26 * HOUR,
                             "asked": [{"guid": "described-1", "title": "the copy", "at": NOW - 26 * HOUR}]})
    sonarr.releases = []
    told = []
    _round(watch, sonarr, told)
    _round(watch, sonarr, told)
    assert told == [(str(video), "the copy")]
