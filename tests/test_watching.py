"""An episode nothing could describe goes on the watch list, and the list's own look does not repeat what it already knows.

2026-12-09: an import that found no description was never looked at again. 56 recent episodes of shows still airing sat undescribed, 33 of them with a recording available by then. And a second look that aligned the same refused recording against the same file would cost five to ten minutes an episode, every day, for the same answer.
"""

import shutil
import zipfile

import pytest

import describarr.workflow as workflow
from describarr.aligner import EngineFailure
from describarr.audiovault import DailyLimitReached
from describarr.config import Config
from describarr.watch_list import WatchList
from describarr.workflow import ALREADY_DESCRIBED, NoEnglishAudio, process_episode

SHOW = "Heartland (2007) (CA)"
ENTRY = "Heartland - Season 20 (2026)"


class Measured(str):
    """What the gate hands back for a refusal it measured: the detail, and the score."""

    def __new__(cls, detail, score):
        measured = super().__new__(cls, detail)
        measured.score = score
        return measured


class Look:
    """One library file, one catalogue pack, and a gate that answers by recording name."""

    def __init__(self, monkeypatch, tmp_path, pack=("[S20.E08] Steady Grip.mp3",), entries=True):
        self.config = Config(email="e", password="p", cache_dir=tmp_path / "cache")
        self.video = tmp_path / SHOW / "Season 20" / "Heartland.S20E08.mkv"
        self.video.parent.mkdir(parents=True)
        self.video.write_bytes(b"picture")
        self.zip_path = tmp_path / "pack.zip"
        self.pack(pack)
        self.accepts = set()
        self.verdict = Measured("similarity 3.1% — no trusted sync signal", 3.1)
        self.aligned = []
        self.already_described = False
        self.foreign = None
        look = self

        class Client:
            def search_shows(self, query):
                return [{"name": ENTRY, "url": "https://audiovault.net/download/9"}] if entries else []

        self.client = Client()

        def gate(config, video_path, audio_path, label=None, **_):
            look.aligned.append(audio_path.name)
            if audio_path.name in look.accepts:
                return True, None
            return False, look.verdict

        monkeypatch.setattr(workflow, "source_has_ad_track", lambda path: look.already_described)
        monkeypatch.setattr(workflow, "foreign_only_audio", lambda path: look.foreign)
        monkeypatch.setattr(workflow, "_get_cached", lambda *a, **k: look.zip_path)
        monkeypatch.setattr(workflow, "_mark_episode_done", lambda *a, **k: None)
        monkeypatch.setattr(workflow, "load_extra_sources", lambda: [])
        monkeypatch.setattr(workflow, "_align_and_keep", gate)

    def pack(self, names):
        """Replace the catalogue's pack: the recordings it holds are named *names*, each with its own content."""
        with zipfile.ZipFile(self.zip_path, "w") as archive:
            for name in names:
                archive.writestr(f"{ENTRY}/{name}", name.encode())
        # A pack is kept unpacked; a changed one is unpacked afresh, as a new download would be.
        shutil.rmtree(self.config.cache_dir / "shows", ignore_errors=True)

    def run(self, **how):
        self.aligned.clear()
        how.setdefault("episode_title", "Steady Grip")
        how.setdefault("air_date", "2026-11-22")
        return process_episode(self.client, self.config, self.video, SHOW, 20, 8,
                               series_year="2007", **how)

    @property
    def watch(self):
        return WatchList.in_cache(self.config.cache_dir, self.config.watch_days)

    def listed(self):
        return self.watch.get(self.video)


@pytest.fixture
def look(monkeypatch, tmp_path):
    return Look(monkeypatch, tmp_path)


# ── joining ──────────────────────────────────────────────────────────────────

def test_an_episode_nothing_was_found_for_joins_the_list(monkeypatch, tmp_path):
    look = Look(monkeypatch, tmp_path, entries=False)
    described, reason = look.run()
    assert (described, reason) == (False, None)
    entry = look.listed()
    assert (entry["title"], entry["season"], entry["episodes"]) == (SHOW, 20, [8])
    assert (entry["series_year"], entry["episode_title"], entry["air_date"]) == ("2007", "Steady Grip", "2026-11-22")
    assert entry["looks"] == 1


def test_an_air_date_that_is_no_date_is_not_kept(monkeypatch, tmp_path):
    look = Look(monkeypatch, tmp_path, entries=False)
    look.run(air_date="soon")
    assert look.listed()["air_date"] == ""


def test_an_episode_whose_recording_was_refused_joins_with_that_recording_remembered(look):
    described, _ = look.run()
    assert not described and look.aligned == ["[S20.E08] Steady Grip.mp3"]
    refused = look.watch.refused(look.video, workflow._gate_stamp(look.config))
    assert len(refused) == 1


def test_a_double_episode_joins_with_both_its_numbers(monkeypatch, tmp_path):
    look = Look(monkeypatch, tmp_path, entries=False)
    look.run(extra_episodes=[9])
    assert look.listed()["episodes"] == [8, 9]


def test_a_folder_scans_miss_does_not_join(look):
    """A scan of a whole show would put every old undescribed season on the list."""
    look.run(watch=False)
    assert look.listed() is None


def test_a_folder_scans_miss_keeps_an_episode_that_is_already_listed(look):
    look.run()
    look.run(watch=False)
    assert look.listed()["looks"] == 2


def test_nothing_joins_a_list_that_is_switched_off(look):
    look.config.watch_days = 0
    look.run()
    assert WatchList.in_cache(look.config.cache_dir, 365).entries() == []


def test_an_episode_the_engine_failed_on_joins_the_list(look):
    """It still has no description, and another recording or a described copy can turn up."""
    look.verdict = EngineFailure("alignment failed (describealaign exit 1)")
    described, reason = look.run()
    assert not described and isinstance(reason, EngineFailure)
    assert (look.listed() or {}).get("looks") == 1
    assert len((look.listed() or {}).get("refused") or {}) == 1


def test_a_folder_scans_engine_failure_does_not_join(look):
    look.verdict = EngineFailure("alignment failed (describealaign exit 1)")
    look.run(watch=False)
    assert look.listed() is None


def test_a_file_replaced_during_the_look_changes_nothing(monkeypatch, look):
    """The replacement's own import is looked at afresh; this look says nothing about it."""
    def replaced(*a, **k):
        raise workflow.SourceVanished("source video was replaced while the alignment was running")
    monkeypatch.setattr(workflow, "_align_and_keep", replaced)
    described, reason = look.run()
    assert not described and "replaced" in str(reason)
    assert look.listed() is None


def test_a_copy_with_no_english_sound_does_not_join(look):
    look.foreign = ["por"]
    described, reason = look.run()
    assert not described and isinstance(reason, NoEnglishAudio)
    assert look.listed() is None


def test_running_out_of_downloads_leaves_the_list_alone(monkeypatch, look):
    def no_more(*a, **k):
        raise DailyLimitReached("limit")

    monkeypatch.setattr(workflow, "_get_cached", no_more)
    with pytest.raises(DailyLimitReached):
        look.run()
    assert look.listed() is None


def test_a_list_that_cannot_be_written_never_fails_the_look(monkeypatch, look):
    def broken(self, *a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(WatchList, "add", broken)
    try:
        described, reason = look.run()
    except OSError as exc:
        pytest.fail(f"the look failed because the list could not be written: {exc}")
    assert not described and str(reason).startswith("similarity 3.1%")


# ── leaving ──────────────────────────────────────────────────────────────────

def test_an_episode_that_gets_described_leaves_the_list(look):
    look.run()
    look.accepts.add("[S20.E08] Steady Grip.mp3")
    described, _ = look.run()
    assert described and look.listed() is None


def test_an_episode_that_arrives_described_leaves_the_list(look):
    look.run()
    look.already_described = True
    assert look.run() == (True, ALREADY_DESCRIBED)
    assert look.listed() is None


def test_a_copy_that_turns_out_damaged_leaves_the_list(look):
    look.run()
    look.foreign = ["por"]
    look.run()
    assert look.listed() is None


# ── the list's own look ──────────────────────────────────────────────────────

def test_the_lists_own_look_does_not_align_a_recording_it_refused_before(look):
    look.run()
    described, reason = look.run(recheck=True)
    assert look.aligned == []
    assert (described, reason) == (False, None)
    assert look.listed()["looks"] == 2


def test_a_recording_that_is_new_is_aligned_on_the_lists_own_look(look):
    look.run()
    look.pack(["[S20.E08] Steady Grip.mp3", "[S20.E08] Steady Grip [New Description].mp3"])
    look.accepts.add("[S20.E08] Steady Grip [New Description].mp3")
    described, _ = look.run(recheck=True)
    assert described
    assert look.aligned == ["[S20.E08] Steady Grip [New Description].mp3"]


def test_a_retry_by_hand_aligns_everything_again(look):
    """Whoever asks by hand wants the answer afresh, not the list's memory of it."""
    look.run()
    look.run()
    assert look.aligned == ["[S20.E08] Steady Grip.mp3"]


def test_another_copy_of_the_file_is_tried_against_everything_again(look):
    look.run()
    look.video.write_bytes(b"a different copy of the picture")
    look.run(recheck=True)
    assert look.aligned == ["[S20.E08] Steady Grip.mp3"]


def test_changed_rules_try_everything_again(monkeypatch, look):
    look.run()
    monkeypatch.setattr(workflow, "_GATE_REVISION", workflow._GATE_REVISION + 1)
    look.run(recheck=True)
    assert look.aligned == ["[S20.E08] Steady Grip.mp3"]


def test_a_new_engine_tries_everything_again(monkeypatch, look):
    monkeypatch.setattr(workflow, "engine_version", lambda: "2.3.1")
    look.run()
    look.run(recheck=True)
    assert look.aligned == []
    monkeypatch.setattr(workflow, "engine_version", lambda: "2.4.0")
    look.run(recheck=True)
    assert look.aligned == ["[S20.E08] Steady Grip.mp3"]


def test_a_changed_pass_mark_tries_everything_again(look):
    look.run()
    look.config.min_score = look.config.min_score - 5
    look.run(recheck=True)
    assert look.aligned == ["[S20.E08] Steady Grip.mp3"]


def test_the_lists_own_look_gives_a_recording_the_engine_failed_on_one_try(look):
    """The engine fails the same way on the same two files, and each failure is told of as an error."""
    look.run()
    look.pack(["[S20.E08] Steady Grip.mp3", "[S20.E08] Steady Grip [New Description].mp3"])
    look.verdict = EngineFailure("alignment failed (describealaign exit 1)")
    described, reason = look.run(recheck=True)
    assert look.aligned == ["[S20.E08] Steady Grip [New Description].mp3"]
    assert not described and isinstance(reason, EngineFailure)
    described, reason = look.run(recheck=True)
    assert look.aligned == []
    assert (described, reason) == (False, None)
    # Each of the three counted as a look, so the next one waits its turn.
    assert look.listed()["looks"] == 3


def test_a_retry_by_hand_tries_a_recording_the_engine_failed_on_again(look):
    look.verdict = EngineFailure("alignment failed (describealaign exit 1)")
    look.run()
    look.run()
    assert look.aligned == ["[S20.E08] Steady Grip.mp3"]


def test_an_engine_stopped_for_memory_is_tried_again_at_the_next_look(monkeypatch, look):
    """Nothing was learned about the recording; the look is counted, so the next waits its turn."""
    look.run()
    look.pack(["[S20.E08] Steady Grip.mp3", "[S20.E08] Steady Grip [New Description].mp3"])
    gate = workflow._align_and_keep

    def stopped(config, video_path, audio_path, **how):
        look.aligned.append(audio_path.name)
        raise workflow.AlignmentResourceKill("stopped to keep the host in memory")
    monkeypatch.setattr(workflow, "_align_and_keep", stopped)
    described, reason = look.run(recheck=True)
    assert not described and isinstance(reason, EngineFailure)
    assert look.listed()["looks"] == 2
    monkeypatch.setattr(workflow, "_align_and_keep", gate)
    look.run(recheck=True)
    assert look.aligned == ["[S20.E08] Steady Grip [New Description].mp3"]


# ── the memory holds wherever a recording comes from ─────────────────────────

class Shelf:
    """A second source: it hands over the recordings named, each with its own content."""

    label = "the shelf"

    def __init__(self, folder, names):
        self.folder = folder
        self.names = list(names)
        self.folder.mkdir(parents=True, exist_ok=True)

    def is_configured(self):
        return True

    def episode_candidates(self, cache_dir, series_title, season, episode, episode_title=""):
        for name in self.names:
            recording = self.folder / name
            recording.write_bytes(name.encode())
            yield recording

    def movie_candidates(self, cache_dir, movie_title, movie_year):
        return []

    def close(self):
        pass


def test_the_lists_own_look_does_not_align_a_second_sources_recording_twice(monkeypatch, tmp_path):
    look = Look(monkeypatch, tmp_path, entries=False)
    shelf = Shelf(tmp_path / "shelf", ["20.08 Steady Grip.mp3"])
    monkeypatch.setattr(workflow, "load_extra_sources", lambda: [shelf])
    look.run()
    assert look.aligned == ["20.08 Steady Grip.mp3"]
    look.run(recheck=True)
    assert look.aligned == []
    # Another recording on the same shelf is new, and is tried.
    shelf.names.append("20.08 Steady Grip (new narration).mp3")
    look.run(recheck=True)
    assert look.aligned == ["20.08 Steady Grip (new narration).mp3"]


def test_a_second_sources_recording_the_engine_failed_on_gets_one_try(monkeypatch, tmp_path):
    look = Look(monkeypatch, tmp_path, entries=False)
    monkeypatch.setattr(workflow, "load_extra_sources",
                        lambda: [Shelf(tmp_path / "shelf", ["20.08 Steady Grip.mp3"])])
    look.verdict = EngineFailure("alignment output failed validation")
    look.run()
    assert look.aligned == ["20.08 Steady Grip.mp3"]
    look.run(recheck=True)
    assert look.aligned == []


NEAR = ("[S20.E08] Steady Grip.mp3", "[S20.E07] Wild Horses.mp3", "[S20.E09] The Long Way.mp3")
NEWER = "[S20.E08] Steady Grip [New Description].mp3"


def test_the_lists_own_look_does_not_align_a_neighbour_twice(monkeypatch, tmp_path):
    look = Look(monkeypatch, tmp_path, pack=NEAR)
    look.run()
    assert look.aligned == list(NEAR)
    # A new recording for the episode is refused too; the neighbours were heard already.
    look.pack(NEAR + (NEWER,))
    look.run(recheck=True)
    assert look.aligned == [NEWER]


def test_a_neighbour_the_engine_failed_on_gets_one_try(monkeypatch, tmp_path):
    look = Look(monkeypatch, tmp_path, pack=NEAR)
    refused = look.verdict

    def gate(config, video_path, audio_path, **how):
        look.aligned.append(audio_path.name)
        own = audio_path.name in (NEAR[0], NEWER)
        return False, refused if own else EngineFailure("alignment failed (describealaign exit 1)")
    monkeypatch.setattr(workflow, "_align_and_keep", gate)
    look.run()
    assert look.aligned == list(NEAR)
    look.pack(NEAR + (NEWER,))
    look.run(recheck=True)
    assert look.aligned == [NEWER]
