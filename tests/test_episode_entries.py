"""A catalogue entry that holds one episode alone is used for that episode.

AudioVault, 2026-12-25: the new Harry Potter series came in as one entry per episode, "Harry Potter S01E01 The Boy WhoLived" and "Harry Potter S01E02 The Sorting Hat", where every other show comes as a season pack. The matcher read the episode's code and title as a spin-off's extra words and refused both, so neither episode was described, and the daily look again would have refused them for a year.
"""

import logging

import pytest

import describarr.workflow as workflow
from describarr.config import Config
from describarr.matcher import find_season, names_this_show
from describarr.workflow import process_episode

SHOW = "Harry Potter"
SERIES_YEAR = "2026"
AIRED = "2026-12-25"

# AudioVault's answer to a search for "Harry Potter" on 2026-12-26, word for word.
FIRST = {"name": "Harry Potter S01E01 The Boy WhoLived", "url": "https://audiovault.net/download/28193"}
SECOND = {"name": "Harry Potter S01E02 The Sorting Hat", "url": "https://audiovault.net/download/28194"}
CATALOGUE = [
    FIRST,
    SECOND,
    {"name": "Harry Potter_ Wizards of Baking - Season 1 (2024)", "url": "https://audiovault.net/download/23064"},
    {"name": "Harry Potter: Hogwarts Tournament of Houses (2021)", "url": "https://audiovault.net/download/14559"},
    {"name": "Harry Potter: Wizards of Baking - Season 2 (2025)", "url": "https://audiovault.net/download/25963"},
    {"name": "Icons Unearthed: Harry Potter (2024) [TTS]", "url": "https://audiovault.net/download/25811"},
]


def test_an_episodes_own_entry_is_offered_for_it():
    assert find_season(CATALOGUE, SHOW, 1, SERIES_YEAR, 2026, episode=1) == [FIRST]
    assert find_season(CATALOGUE, SHOW, 1, SERIES_YEAR, 2026, episode=2) == [SECOND]


def test_without_a_series_year_too():
    assert find_season(CATALOGUE, SHOW, 1, episode=2) == [SECOND]


def test_an_episode_with_no_entry_of_its_own_is_offered_none():
    # Another episode's recording holds nothing for it, and each would be a download.
    assert find_season(CATALOGUE, SHOW, 1, SERIES_YEAR, 2026, episode=3) == []


def test_another_seasons_episode_is_offered_none():
    assert find_season(CATALOGUE, SHOW, 2, SERIES_YEAR, 2027, episode=1) == []


def test_no_episode_entry_without_an_episode():
    # A double episode asks with no episode: one half's recording cannot describe it,
    # and an episode's entry must not slip in as a show filed under its year alone.
    assert find_season(CATALOGUE, SHOW, 1, SERIES_YEAR, 2026) == []


def test_a_spin_offs_episode_entry_is_still_refused():
    spin_off = {"name": "Harry Potter Wizards of Baking S01E01 Bake Off", "url": "https://audiovault.net/download/1"}
    assert find_season([spin_off], SHOW, 1, SERIES_YEAR, 2026, episode=1) == []


def test_season_packs_are_offered_as_before_beside_an_episode_entry():
    pack = {"name": "Harry Potter - Season 1 (2026)", "url": "https://audiovault.net/download/2"}
    found = find_season([FIRST, SECOND, pack], SHOW, 1, SERIES_YEAR, 2026, episode=1)
    assert sorted(entry["url"] for entry in found) == sorted([FIRST["url"], pack["url"]])


def test_a_new_episode_entry_counts_as_news_of_the_show():
    # The daily look starts on the show's waiting episodes the day such an entry is added.
    assert names_this_show(SHOW, "Harry Potter S01E03 The Mirror of Erised", SERIES_YEAR)
    assert not names_this_show(SHOW, "Harry Potter Wizards of Baking S01E01 Bake Off", SERIES_YEAR)


class Library:
    """Sonarr's files of the show, a catalogue answering with today's entries, and a gate that takes any recording."""

    def __init__(self, monkeypatch, tmp_path):
        self.config = Config(email="e", password="p", cache_dir=tmp_path / "cache")
        self.season_dir = tmp_path / "TV shows" / SHOW / "Season 1"
        self.season_dir.mkdir(parents=True)
        self.downloads = []
        self.aligned = []
        library = self

        class Client:
            def search_shows(self, query):
                return list(CATALOGUE)

        self.client = Client()

        def get_cached(client, url, cache_dir, limiter=None):
            # An entry of one episode downloads as the bare recording, named as the entry.
            library.downloads.append(url)
            entry = next(entry for entry in CATALOGUE if entry["url"] == url)
            recording = cache_dir / f"{entry['name']}.mp3"
            recording.parent.mkdir(parents=True, exist_ok=True)
            recording.write_bytes(b"description")
            return recording

        def gate(config, video_path, audio_path, label=None, **_):
            library.aligned.append(audio_path.name)
            return True, None

        monkeypatch.setattr(workflow, "source_has_ad_track", lambda path: False)
        monkeypatch.setattr(workflow, "foreign_only_audio", lambda path: None)
        monkeypatch.setattr(workflow, "_get_cached", get_cached)
        monkeypatch.setattr(workflow, "load_extra_sources", lambda: [])
        monkeypatch.setattr(workflow, "_align_and_keep", gate)
        monkeypatch.setattr(workflow, "_aired", lambda air_date: (int(air_date[:4]), True))

    def video(self, code):
        video = self.season_dir / f"Harry.Potter.{code}.1080p.AMZN.WEB-DL.DDP5.1.Atmos.H.264-FLUX.mkv"
        video.write_bytes(b"picture")
        return video

    def run(self, episode, episode_title, **how):
        video = self.video(f"S01E{episode:02d}")
        return process_episode(self.client, self.config, video, SHOW, 1, episode,
                               series_year=SERIES_YEAR, episode_title=episode_title,
                               air_date=AIRED, **how)


@pytest.fixture
def library(monkeypatch, tmp_path):
    return Library(monkeypatch, tmp_path)


def test_the_episode_is_described_from_its_own_entry(library, caplog):
    caplog.set_level(logging.WARNING)
    described, reason = library.run(2, "The Sorting Hat")
    assert described and reason is None
    assert library.downloads == [SECOND["url"]]
    assert library.aligned == ["Harry Potter S01E02 The Sorting Hat.mp3"]
    # The recording is no zip, and recording the episode as done does not try to read it as one.
    assert "Could not read zip" not in caplog.text


def test_a_double_episode_downloads_neither_half(library):
    video = library.video("S01E01E02")
    described, _ = process_episode(library.client, library.config, video, SHOW, 1, 1,
                                   extra_episodes=[2], series_year=SERIES_YEAR, air_date=AIRED)
    assert not described
    assert library.downloads == []
