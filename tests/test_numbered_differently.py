"""An episode the catalogue files under another season number is found by its title.

Futurama, 2026-12-09: Sonarr numbers the 2026 season 11. The catalogue's "Season 11" is the 2023 season, so its file for S11E07 is "Rage Against the Vaccine", and the 2026 season sits in "Season 14 (2014)", the entry added last, with its year mistyped. The number's pack was downloaded and its recording refused every week, and the right pack was never opened.
"""

import zipfile
from datetime import datetime

import pytest

import describarr.workflow as workflow
from describarr.aligner import EngineFailure
from describarr.audiovault import DailyLimitReached
from describarr.config import Config
from describarr.workflow import process_episode

TITLE = "The Numberland Gap"

# The catalogue's own names and ids for the show's later seasons.
SEASON_11 = (25250, "Futurama - Season 11 (2023) [TTS]")
SEASON_13 = (25314, "futurama - Season 13 (2025) [TTS]")
SEASON_14 = (27852, "Futurama - Season 14 (2014)")

PACKS = {
    SEASON_11: ["[S11.E06] I Know What You Did Next Xmas.mp3", "[S11.E07] Rage Against the Vaccine.mp3"],
    SEASON_13: ["[S13.E07] Murderoni.mp3"],
    SEASON_14: ["[S14.E06] Another One.mp3", f"[S14.E07] {TITLE}.mp3"],
}


class Measured(str):
    def __new__(cls, detail, score):
        measured = super().__new__(cls, detail)
        measured.score = score
        return measured


class Catalogue:
    """A catalogue of season packs, a library file for Sonarr's S11E07, and a gate that answers by recording name."""

    def __init__(self, monkeypatch, tmp_path, packs=None):
        self.config = Config(email="e", password="p", cache_dir=tmp_path / "cache")
        self.video = tmp_path / "Futurama" / "Season 11" / "Futurama.S11E07.mkv"
        self.video.parent.mkdir(parents=True)
        self.video.write_bytes(b"picture")
        self.packs = dict(PACKS if packs is None else packs)
        self.zips = {}
        for (entry_id, name), files in self.packs.items():
            zip_path = tmp_path / f"{entry_id}.zip"
            with zipfile.ZipFile(zip_path, "w") as archive:
                for file_name in files:
                    archive.writestr(f"{name}/{file_name}", file_name.encode())
            self.zips[f"https://audiovault.net/download/{entry_id}"] = zip_path
        self.accepts = set()
        self.aligned = []
        self.opened = []
        self.done = []
        self.limit_after = None
        catalogue = self

        class Client:
            def search_shows(self, query):
                return [{"name": name, "url": f"https://audiovault.net/download/{entry_id}"}
                        for entry_id, name in catalogue.packs]

        self.client = Client()

        def get_cached(client, url, cache_dir, limiter=None):
            if catalogue.limit_after is not None and len(catalogue.opened) >= catalogue.limit_after:
                raise DailyLimitReached("limit")
            catalogue.opened.append(int(url.rsplit("/", 1)[-1]))
            return catalogue.zips[url]

        def gate(config, video_path, audio_path, label=None, **_):
            catalogue.aligned.append(audio_path.name)
            if audio_path.name in catalogue.accepts:
                return True, None
            return False, Measured("similarity 2.2% — no trusted sync signal", 2.2)

        monkeypatch.setattr(workflow, "source_has_ad_track", lambda path: False)
        monkeypatch.setattr(workflow, "foreign_only_audio", lambda path: None)
        monkeypatch.setattr(workflow, "_get_cached", get_cached)
        monkeypatch.setattr(workflow, "_mark_episode_done",
                            lambda cache, season, episode, *rest: catalogue.done.append((season, episode)))
        monkeypatch.setattr(workflow, "load_extra_sources", lambda: [])
        monkeypatch.setattr(workflow, "_align_and_keep", gate)
        # "Lately" is measured from today; these tests' air dates are fixed, so today is too.
        monkeypatch.setattr(workflow, "_aired", lambda air_date: (int(air_date[:4]), True) if air_date else (None, False))

    def run(self, **how):
        how.setdefault("episode_title", TITLE)
        how.setdefault("air_date", "2026-11-23")
        return process_episode(self.client, self.config, self.video, "Futurama", 11, 7,
                               series_year="1999", **how)


@pytest.fixture
def catalogue(monkeypatch, tmp_path):
    return Catalogue(monkeypatch, tmp_path)


def test_the_episode_is_found_in_the_pack_that_titles_it(catalogue):
    catalogue.accepts.add(f"[S14.E07] {TITLE}.mp3")
    described, reason = catalogue.run()
    assert described and reason is None
    # The number's pick is still tried first: a catalogue's own title can be wrong.
    assert catalogue.aligned == ["[S11.E07] Rage Against the Vaccine.mp3", f"[S14.E07] {TITLE}.mp3"]
    # And the episode is recorded under the library's numbers, not the catalogue's.
    assert catalogue.done == [(11, 7)]


def test_the_pack_added_last_is_opened_first(catalogue):
    catalogue.accepts.add(f"[S14.E07] {TITLE}.mp3")
    catalogue.run()
    assert catalogue.opened == [SEASON_11[0], SEASON_14[0]]


def test_a_recording_found_that_way_is_judged_by_the_same_gate(catalogue):
    described, reason = catalogue.run()
    assert not described
    assert f"[S14.E07] {TITLE}.mp3" in catalogue.aligned
    assert reason.sources == ("AudioVault", "AudioVault")


def test_at_most_two_other_packs_are_opened(monkeypatch, tmp_path):
    """Each is a download from a daily allowance."""
    packs = dict(PACKS)
    packs[(27000, "Futurama - Season 12 (2026) [TTS]")] = ["[S12.E01] Something Else.mp3"]
    packs[(27001, "Futurama - Season 15 (2027)")] = ["[S15.E01] Something Else Again.mp3"]
    del packs[SEASON_14]
    catalogue = Catalogue(monkeypatch, tmp_path, packs)
    catalogue.run()
    assert len(catalogue.opened) == 3


def test_no_other_pack_is_opened_when_the_number_holds_this_episode(monkeypatch, tmp_path):
    """The usual miss: the right recording was found and refused. Nothing says the numbering differs."""
    packs = dict(PACKS)
    packs[SEASON_11] = [f"[S11.E07] {TITLE}.mp3"]
    catalogue = Catalogue(monkeypatch, tmp_path, packs)
    described, _ = catalogue.run()
    assert not described and catalogue.opened == [SEASON_11[0]]


def test_no_other_pack_is_opened_when_the_packs_files_carry_no_titles(monkeypatch, tmp_path):
    packs = dict(PACKS)
    packs[SEASON_11] = ["S11E06.mp3", "S11E07.mp3"]
    catalogue = Catalogue(monkeypatch, tmp_path, packs)
    catalogue.run()
    assert catalogue.opened == [SEASON_11[0]]


def test_no_other_pack_is_opened_when_the_season_has_no_pack_at_all(monkeypatch, tmp_path):
    """A season that has simply not been added yet: every weekly show, most weeks."""
    packs = dict(PACKS)
    del packs[SEASON_11]
    catalogue = Catalogue(monkeypatch, tmp_path, packs)
    described, reason = catalogue.run()
    assert (described, reason) == (False, None)
    assert catalogue.opened == []


def test_no_other_pack_is_opened_without_an_air_date(catalogue):
    """Nothing bounds the search then, and every pack opened is a download."""
    catalogue.run(air_date="")
    assert catalogue.opened == [SEASON_11[0]]


def test_no_other_pack_is_opened_without_a_title(catalogue):
    catalogue.run(episode_title="")
    assert catalogue.opened == [SEASON_11[0]]


def test_a_near_spelling_in_another_pack_is_not_taken(monkeypatch, tmp_path):
    packs = dict(PACKS)
    packs[SEASON_14] = ["[S14.E07] The Numberland Gaps.mp3"]
    catalogue = Catalogue(monkeypatch, tmp_path, packs)
    catalogue.run()
    assert "[S14.E07] The Numberland Gaps.mp3" not in catalogue.aligned
    assert SEASON_14[0] in catalogue.opened


def test_a_double_episode_is_not_searched_for_elsewhere(catalogue):
    catalogue.run(extra_episodes=[8])
    assert catalogue.opened == [SEASON_11[0]]


def test_running_out_of_downloads_on_the_way_queues_the_episode(catalogue):
    """The other pack could not be fetched today; the retry queue's drain fetches it tomorrow."""
    catalogue.limit_after = 1
    with pytest.raises(DailyLimitReached):
        catalogue.run()


def test_the_numbers_own_pack_does_not_take_one_of_the_two_places(monkeypatch, tmp_path):
    """It was opened first and is dated the year the episode aired; the two places go to packs not yet opened."""
    own = (27000, "Futurama - Season 11 (2026) [TTS]")
    year_before = (25300, "Futurama - Season 12 (2025)")
    year_after = (25301, "Futurama - Season 13 (2027)")
    catalogue = Catalogue(monkeypatch, tmp_path, {
        own: ["[S11.E07] Rage Against the Vaccine.mp3"],
        year_before: ["[S12.E01] Something Else.mp3"],
        year_after: [f"[S13.E07] {TITLE}.mp3"],
    })
    catalogue.accepts.add(f"[S13.E07] {TITLE}.mp3")
    described, _ = catalogue.run()
    assert catalogue.opened == [own[0], year_before[0], year_after[0]]
    assert described


def test_the_lists_own_look_does_not_align_another_packs_recording_twice(catalogue):
    """What was refused from the pack opened by date is remembered like any other refusal."""
    catalogue.run()
    first_look = list(catalogue.aligned)
    assert f"[S14.E07] {TITLE}.mp3" in first_look
    described, reason = catalogue.run(recheck=True)
    assert catalogue.aligned == first_look
    assert (described, reason) == (False, None)


def test_another_packs_recording_that_the_engine_failed_on_gets_one_try(monkeypatch, catalogue):
    """The engine fails the same way on the same two files; the failure was told of once."""
    refuse = workflow._align_and_keep

    def gate(config, video_path, audio_path, **how):
        if audio_path.name != f"[S14.E07] {TITLE}.mp3":
            return refuse(config, video_path, audio_path, **how)
        catalogue.aligned.append(audio_path.name)
        return False, EngineFailure("alignment output failed validation")

    monkeypatch.setattr(workflow, "_align_and_keep", gate)
    catalogue.run()
    first_look = list(catalogue.aligned)
    assert f"[S14.E07] {TITLE}.mp3" in first_look
    catalogue.run(recheck=True)
    assert catalogue.aligned == first_look


# ── whether an episode aired lately ──────────────────────────────────────────

class _NinthOfDecember(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 9, 12, 0, 0)


def test_an_air_date_gives_its_year_and_whether_it_is_recent(monkeypatch):
    monkeypatch.setattr(workflow, "datetime", _NinthOfDecember)
    assert workflow._aired("2026-11-23") == (2026, True)
    assert workflow._aired("2025-11-04") == (2025, True)
    assert workflow._aired("2025-11-03") == (2025, False)
    assert workflow._aired("2013-09-04") == (2013, False)


def test_no_air_date_is_no_year_and_not_recent():
    assert workflow._aired("") == (None, False)
    assert workflow._aired("soon") == (None, False)
