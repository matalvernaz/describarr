"""The server's side of the watch list: the daily pass, the looks it queues, asking Sonarr for described copies, and what the notices say.

2026-12-09: an import that found no description was told of as "No audio description found." and never looked at again. A miss now says it will be looked for again, the daily pass looks, and only a change is told of: a description, or a recording that turned up and was refused.
"""

import types
from datetime import date, datetime, timedelta

import pytest

import describarr.server as srv
from conftest import fake_config
from describarr.aligner import EngineFailure
from describarr.audiovault import DailyLimitReached
from describarr.config import Config
from describarr.held_notifications import entry as held_entry, show_group
from describarr.outcome_log import OutcomeLog
from describarr.watch_list import WATCH_FILENAME, WatchList
from describarr.workflow import ALREADY_DESCRIBED, DamagedSource, Refusal

SHOW = "Heartland (2007) (CA)"
LABEL = f"{SHOW} S20E08"
WAITING = "No audio description yet. describarr will keep looking and will say when one turns up."


class Pending:
    """The worker's queue, as far as these handlers use it."""

    def __init__(self, items=()):
        self.items = list(items)
        self.pushed = []

    def push(self, item):
        self.pushed.append(item)

    def load(self):
        return list(self.items)

    def inflight(self):
        return []

    def size(self):
        return len(self.items)


class Catalogue:
    """An AudioVault client that only answers what it has added, and records what it was asked."""

    def __init__(self, added=(), down=False):
        self.added = [{"name": name, "url": f"https://audiovault.net/download/{index}"}
                      for index, name in enumerate(added)]
        self.down = down
        self.asked = []

    def added_since(self, kind, since):
        self.asked.append((kind, since))
        if self.down:
            raise ConnectionError("AudioVault is down")
        return list(self.added)


class Told:
    """Every notice sent, by who it went to."""

    def __init__(self, monkeypatch):
        self.operator = []
        self.hub = []
        self.jellyfin = []
        monkeypatch.setattr(srv.notify, "send", lambda title, message: self.operator.append((title, message)) or True)
        monkeypatch.setattr(srv.notify, "send_hub",
                            lambda category, title, message, click=None: self.hub.append(message) or True)
        monkeypatch.setattr(srv.notify, "send_jellyfin_described",
                            lambda paths, summary: self.jellyfin.append((list(paths), summary)) or True)
        monkeypatch.setattr(srv, "_log_terminal_decision", lambda *a, **k: None)


@pytest.fixture
def config(tmp_path):
    return fake_config(tmp_path)


@pytest.fixture
def told(monkeypatch):
    return Told(monkeypatch)


@pytest.fixture(autouse=True)
def _no_pause_left_over(monkeypatch):
    monkeypatch.setattr(srv, "_recheck_paused_until", 0.0)


def _video(tmp_path, name="Heartland.S20E08.mkv", show=SHOW, season="Season 20"):
    folder = tmp_path / "tv" / show / season
    folder.mkdir(parents=True, exist_ok=True)
    video = folder / name
    video.write_bytes(b"picture")
    return video


def _watch(config):
    return WatchList.in_cache(config.cache_dir, config.watch_days)


def _wait(config, video, title=SHOW, season=20, episodes=(8,), **more):
    """Put a file on the watch list, as a miss does."""
    more.setdefault("air_date", date.today().isoformat())
    _watch(config).add(video, title, "2007", season, list(episodes), **more)
    return video


def _refusal():
    return Refusal("similarity 2.2% — no trusted sync signal", sources=("AudioVault",))


# ── what Sonarr's hook hands over ────────────────────────────────────────────

def _hooked(monkeypatch, tmp_path, config, **env):
    """Run Sonarr's hook for one import; what the lookup was called with, and the hook's result."""
    video = _video(tmp_path)
    seen = {}

    def lookup(client, config, video_path, title, season, episode, **how):
        seen.update(how)
        return False, None

    monkeypatch.setattr(srv, "process_episode", lookup)
    monkeypatch.setattr(srv, "_get_client", lambda config: object())
    result = srv._sonarr(config, {
        "sonarr_series_title": SHOW, "sonarr_episodefile_seasonnumber": "20",
        "sonarr_episodefile_episodenumbers": "8", "sonarr_episodefile_path": str(video), **env,
    })
    return seen, result


def test_the_hooks_air_date_reaches_the_lookup(monkeypatch, tmp_path, config):
    seen, _ = _hooked(monkeypatch, tmp_path, config, sonarr_episodefile_episodeairdates="2026-12-06")
    assert seen.get("air_date") == "2026-12-06"


def test_a_double_episodes_first_air_date_is_the_one_used(monkeypatch, tmp_path, config):
    seen, _ = _hooked(monkeypatch, tmp_path, config,
                      sonarr_episodefile_episodeairdates="2026-12-06,2026-12-13")
    assert seen.get("air_date") == "2026-12-06"


def test_a_hook_script_that_sends_no_air_date_leaves_it_to_the_lookup(monkeypatch, tmp_path, config):
    seen, _ = _hooked(monkeypatch, tmp_path, config)
    assert seen.get("air_date") == ""


def test_an_import_is_marked_as_having_just_arrived(monkeypatch, tmp_path, config):
    _, result = _hooked(monkeypatch, tmp_path, config)
    assert result.get("arrived") is True
    passed = []
    monkeypatch.setattr(srv, "_dispatch", lambda env: result)
    monkeypatch.setattr(srv, "_notify_outcome", lambda *a, **k: passed.append(k.get("arrived")))
    srv._worker_handle_hook({"env": {}}, config, None)
    assert passed == [True]


def test_a_film_import_is_not_marked(monkeypatch, tmp_path, config):
    film = tmp_path / "Heat.1995.mkv"
    film.write_bytes(b"picture")
    monkeypatch.setattr(srv, "process_movie", lambda *a, **k: (True, ALREADY_DESCRIBED))
    monkeypatch.setattr(srv, "_get_client", lambda config: object())
    result = srv._radarr(config, {"radarr_movie_title": "Heat", "radarr_movie_year": "1995",
                                  "radarr_moviefile_path": str(film)})
    assert not result.get("arrived")


# ── a folder scan's episodes ─────────────────────────────────────────────────

def test_a_folder_scans_episodes_say_where_they_came_from(monkeypatch, tmp_path, config):
    video = _video(tmp_path)
    monkeypatch.setattr(srv, "source_has_ad_track", lambda path: False)
    pending = Pending()
    srv._worker_handle_retry_dir({"title": SHOW, "dir": str(video.parent.parent)}, config, pending)
    assert [(item["type"], item.get("from_scan")) for item in pending.pushed] == [("retry_episode", True)]


def _retried(monkeypatch, config, video, **item):
    seen = {}

    def lookup(client, config, video_path, title, season, episode, **how):
        seen.update(how)
        return False, None

    monkeypatch.setattr(srv, "process_episode", lookup)
    monkeypatch.setattr(srv, "_get_client", lambda config: object())
    monkeypatch.setattr(srv, "_notify_outcome", lambda *a, **k: None)
    srv._worker_handle_retry_episode(
        {"title": SHOW, "path": str(video), "season": 20, "episode": 8, **item}, config, None)
    return seen


def test_a_folder_scans_miss_is_not_put_on_the_watch_list(monkeypatch, tmp_path, config):
    """A library's old undescribed seasons would bury the new episodes."""
    assert _retried(monkeypatch, config, _video(tmp_path), from_scan=True).get("watch") is False


def test_a_retry_of_one_file_is_put_on_the_watch_list(monkeypatch, tmp_path, config):
    assert _retried(monkeypatch, config, _video(tmp_path)).get("watch") is True


# ── the daily pass ───────────────────────────────────────────────────────────

def _pass(monkeypatch, config, catalogue=None, pending=None):
    catalogue = catalogue or Catalogue()
    pending = pending or Pending()
    monkeypatch.setattr(srv, "_get_client", lambda config: catalogue)
    srv._worker_handle_recheck({"type": "recheck"}, config, pending)
    return catalogue, pending


def test_the_pass_queues_a_look_for_each_waiting_episode_that_is_due(monkeypatch, tmp_path, config):
    first = _wait(config, _video(tmp_path, "Heartland.S20E08.mkv"))
    second = _wait(config, _video(tmp_path, "Heartland.S20E09.mkv"), episodes=(9,))
    _, pending = _pass(monkeypatch, config)
    assert pending.pushed == [
        {"type": "recheck_episode", "path": str(first)},
        {"type": "recheck_episode", "path": str(second)},
    ]


def test_an_episode_looked_at_today_is_not_queued_again(monkeypatch, tmp_path, config):
    video = _wait(config, _video(tmp_path))
    _watch(config).looked(video)
    _, pending = _pass(monkeypatch, config)
    assert pending.pushed == []


def test_the_pass_asks_the_catalogue_what_it_added_since_the_last_pass(monkeypatch, tmp_path, config):
    _wait(config, _video(tmp_path))
    last_pass = date.today() - timedelta(days=4)
    _watch(config).set_catalogue_checked(last_pass.isoformat())
    catalogue, _ = _pass(monkeypatch, config)
    # A day of overlap, so an entry added late on the day of the last pass is not missed.
    assert catalogue.asked == [("show", last_pass - timedelta(days=1))]
    assert _watch(config).catalogue_checked() == date.today().isoformat()


def test_a_show_the_catalogue_has_added_to_is_looked_at_out_of_turn(monkeypatch, tmp_path, config):
    heartland = _wait(config, _video(tmp_path))
    other = _wait(config, _video(tmp_path, "South.Park.S29E02.mkv", show="South Park", season="Season 29"),
                  title="South Park", season=29, episodes=(2,))
    _watch(config).looked(heartland)
    _watch(config).looked(other)
    catalogue = Catalogue(added=["Heartland - Season 20 (2026)", "Murder in the Heartland (2025)"])
    _, pending = _pass(monkeypatch, config, catalogue)
    assert pending.pushed == [{"type": "recheck_episode", "path": str(heartland)}]


def test_a_catalogue_that_cannot_be_asked_does_not_stop_the_pass(monkeypatch, tmp_path, config):
    video = _wait(config, _video(tmp_path))
    _watch(config).set_catalogue_checked("2026-12-05")
    try:
        _, pending = _pass(monkeypatch, config, Catalogue(down=True))
    except ConnectionError:
        pytest.fail("a catalogue that could not be asked stopped the pass")
    assert pending.pushed == [{"type": "recheck_episode", "path": str(video)}]
    # The same days are asked about the next time.
    assert _watch(config).catalogue_checked() == "2026-12-05"


def test_a_look_that_is_already_queued_is_not_queued_twice(monkeypatch, tmp_path, config):
    first = _wait(config, _video(tmp_path, "Heartland.S20E08.mkv"))
    second = _wait(config, _video(tmp_path, "Heartland.S20E09.mkv"), episodes=(9,))
    pending = Pending([{"type": "recheck_episode", "path": str(first)},
                       {"type": "retry_episode", "path": str(second)}])
    _pass(monkeypatch, config, pending=pending)
    assert pending.pushed == [{"type": "recheck_episode", "path": str(second)}]


def test_the_pass_drops_a_file_that_is_gone(monkeypatch, tmp_path, config):
    gone = _wait(config, _video(tmp_path, "Heartland.S20E08.mkv"))
    kept = _wait(config, _video(tmp_path, "Heartland.S20E09.mkv"), episodes=(9,))
    gone.unlink()
    _, pending = _pass(monkeypatch, config)
    assert pending.pushed == [{"type": "recheck_episode", "path": str(kept)}]
    assert _watch(config).get(gone) is None


def test_an_empty_list_asks_nothing_of_anyone(monkeypatch, config):
    catalogue, pending = _pass(monkeypatch, config)
    assert catalogue.asked == [] and pending.pushed == []


def test_a_list_that_is_switched_off_is_not_looked_over(monkeypatch, tmp_path, config):
    video = _wait(config, _video(tmp_path))
    config.watch_days = 0
    catalogue, pending = _pass(monkeypatch, config)
    assert catalogue.asked == [] and pending.pushed == []
    # And is still there when it is switched on again.
    assert WatchList.in_cache(config.cache_dir, 365).get(video) is not None


def test_the_worker_knows_both_new_kinds_of_item(monkeypatch, config):
    handled = []
    monkeypatch.setattr(srv, "_worker_handle_recheck", lambda item, config, pending: handled.append("pass"))
    monkeypatch.setattr(srv, "_worker_handle_recheck_episode", lambda item, config, pending: handled.append("look"))
    acked = []
    pending = types.SimpleNamespace(ack=acked.append)
    srv._process_item({"type": "recheck"}, config, pending)
    srv._process_item({"type": "recheck_episode", "path": "/tv/x.mkv"}, config, pending)
    assert handled == ["pass", "look"] and len(acked) == 2


class _EndOfTest(Exception):
    pass


def _one_midnight(monkeypatch, config):
    """Run the midnight loop through one night; what it queued."""
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) > 1:
            raise _EndOfTest()

    pending = Pending()
    monkeypatch.setattr(srv.time, "sleep", sleep)
    monkeypatch.setattr(srv, "Config", types.SimpleNamespace(from_env=lambda: config))
    for prune in ("prune_decision_history", "prune_alignment_artifacts", "prune_output_scratch",
                  "prune_registered_backups", "prune_completed_seasons"):
        monkeypatch.setattr(srv, prune, lambda *a, **k: None)
    monkeypatch.setattr(srv, "_get_retry_queue", lambda config: types.SimpleNamespace(load=lambda: [{"queued": 1}]))
    monkeypatch.setattr(srv, "_get_pending_queue", lambda config: pending)
    with pytest.raises(_EndOfTest):
        srv._midnight_drain_loop()
    return [item["type"] for item in pending.pushed]


def test_midnight_queues_the_pass_after_the_drain(monkeypatch, config):
    """The drain has first call on the new day's downloads."""
    assert _one_midnight(monkeypatch, config) == ["drain", "recheck"]


def test_midnight_queues_no_pass_when_the_list_is_off(monkeypatch, config):
    config.watch_days = 0
    assert _one_midnight(monkeypatch, config) == ["drain"]


# ── one look of the pass ─────────────────────────────────────────────────────

class Lookup:
    """Stands in for the lookup: answers what it is told to, and records how it was asked."""

    def __init__(self, monkeypatch, answer=(False, None)):
        self.answer = answer
        self.calls = []
        monkeypatch.setattr(srv, "process_episode", self)
        monkeypatch.setattr(srv, "_get_client", lambda config: object())

    def __call__(self, client, config, video_path, title, season, episode, **how):
        self.calls.append({"video": video_path, "title": title, "season": season, "episode": episode, **how})
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _look(config, video):
    srv._worker_handle_recheck_episode({"type": "recheck_episode", "path": str(video)}, config, Pending())


def test_a_look_that_still_finds_nothing_says_nothing(monkeypatch, tmp_path, config, told):
    video = _wait(config, _video(tmp_path))
    lookup = Lookup(monkeypatch)
    _look(config, video)
    assert len(lookup.calls) == 1
    assert told.operator == [] and told.hub == []
    assert OutcomeLog.in_cache(config.cache_dir).get(video) is None


def test_a_description_that_turned_up_is_told_to_everyone(monkeypatch, tmp_path, config, told):
    video = _wait(config, _video(tmp_path))
    Lookup(monkeypatch, (True, None))
    _look(config, video)
    assert told.operator == [(f"describarr: {LABEL}", "Described.")]
    assert told.hub == [LABEL]
    assert told.jellyfin == [([str(video)], LABEL)]
    assert OutcomeLog.in_cache(config.cache_dir).get(video)["outcome"] == "described"


def test_a_recording_that_turned_up_and_was_refused_is_told_with_the_file_still_waiting(
        monkeypatch, tmp_path, config, told):
    video = _wait(config, _video(tmp_path))
    Lookup(monkeypatch, (False, _refusal()))
    _look(config, video)
    assert told.operator == [(f"describarr: {LABEL}", (
        "Found an audio description on AudioVault, but it did not line up with this copy, so the "
        "file was left alone. describarr will keep looking for another. (match score 2%)"))]
    assert told.hub == []
    recorded = OutcomeLog.in_cache(config.cache_dir).get(video)
    assert (recorded["outcome"], recorded["detail"]) == ("no_match", "similarity 2.2% — no trusted sync signal")


def test_an_engine_failure_on_a_look_is_still_an_error_to_hear_of(monkeypatch, tmp_path, config, told):
    video = _wait(config, _video(tmp_path))
    Lookup(monkeypatch, (False, EngineFailure("alignment failed (describealaign exit 1)")))
    _look(config, video)
    assert [title for title, _ in told.operator] == [f"describarr: {LABEL}"]
    assert "error" in told.operator[0][1]


def _miss_recorded(config, video):
    """Whether the show's record of misses holds this episode: what lets a scan of its folder pass it by."""
    record = srv.NoMatchCache(
        config.cache_dir / "shows" / srv._safe_dirname(SHOW) / srv._NOMATCH_FILENAME, config.nomatch_ttl_days)
    return record.is_fresh_miss(srv.NoMatchCache.key(20, 8), video)


def test_a_look_keeps_the_shows_record_of_misses_in_step(monkeypatch, tmp_path, config, told):
    """A folder scan passes by an episode no source had; a description found since must end that."""
    video = _wait(config, _video(tmp_path))
    lookup = Lookup(monkeypatch)
    _look(config, video)
    assert _miss_recorded(config, video)
    lookup.answer = (True, None)
    _look(config, video)
    assert not _miss_recorded(config, video)


def test_the_look_is_the_lists_own_and_asks_sonarr_afresh(monkeypatch, tmp_path, config, told):
    """It skips what it refused before, and takes the title and air date from Sonarr again, not from the list."""
    video = _wait(config, _video(tmp_path, "Heartland.S20E08E09.mkv"), episodes=(8, 9),
                  episode_title="Steady Grip", air_date="2026-11-22")
    lookup = Lookup(monkeypatch)
    _look(config, video)
    call = lookup.calls[0]
    assert (call.get("title"), call.get("season"), call.get("episode")) == (SHOW, 20, 8)
    assert call.get("recheck") is True
    assert call.get("extra_episodes") == [9] and call.get("series_year") == "2007"
    assert not call.get("episode_title") and not call.get("air_date")


def test_an_episode_that_left_the_list_is_not_looked_at(monkeypatch, tmp_path, config, told):
    lookup = Lookup(monkeypatch)
    _look(config, _video(tmp_path))
    assert lookup.calls == []


def test_a_file_that_is_gone_is_not_looked_at(monkeypatch, tmp_path, config, told):
    video = _wait(config, _video(tmp_path))
    video.unlink()
    lookup = Lookup(monkeypatch)
    _look(config, video)
    assert lookup.calls == []


def test_a_day_without_downloads_leaves_the_episode_for_the_next_pass(monkeypatch, tmp_path, config, told):
    video = _wait(config, _video(tmp_path))
    Lookup(monkeypatch, DailyLimitReached("limit"))
    queued = []
    monkeypatch.setattr(srv, "_get_retry_queue", lambda config: types.SimpleNamespace(
        add_episodes=lambda *a, **k: queued.append(a)))
    try:
        _look(config, video)
    except DailyLimitReached:
        pytest.fail("a day without downloads was raised as a fault")
    # Not the retry queue's job: the list looks again by itself.
    assert queued == [] and told.operator == []
    assert _watch(config).get(video) is not None


def test_a_source_that_is_down_lets_the_rest_of_the_pass_go(monkeypatch, tmp_path, config, told):
    """It would otherwise time out once for every waiting episode, with imports queued behind them."""
    first = _wait(config, _video(tmp_path, "Heartland.S20E08.mkv"))
    second = _wait(config, _video(tmp_path, "Heartland.S20E09.mkv"), episodes=(9,))
    lookup = Lookup(monkeypatch, ConnectionError("down"))
    try:
        _look(config, first)
    except ConnectionError:
        pytest.fail("an outage on a look of the pass must not be raised to the worker, which would retry it")
    _look(config, second)
    assert [call["video"] for call in lookup.calls] == [first]
    assert told.operator == []
    assert 3500 < srv._recheck_paused_until - srv.time.time() <= srv._RECHECK_PAUSE_SECONDS


def test_the_looks_go_again_once_the_pause_is_over(monkeypatch, tmp_path, config, told):
    video = _wait(config, _video(tmp_path))
    monkeypatch.setattr(srv, "_recheck_paused_until", srv.time.time() - 1)
    lookup = Lookup(monkeypatch)
    _look(config, video)
    assert len(lookup.calls) == 1


def test_a_fault_that_is_no_outage_is_not_hidden(monkeypatch, tmp_path, config, told):
    video = _wait(config, _video(tmp_path))
    Lookup(monkeypatch, RuntimeError("a bug"))
    with pytest.raises(RuntimeError):
        _look(config, video)
    assert srv._recheck_paused_until == 0.0


def test_a_look_being_waited_for_reads_as_queued(monkeypatch, tmp_path, config):
    video = _video(tmp_path)
    pending = Pending([{"type": "recheck_episode", "path": str(video)}])
    monkeypatch.setattr(srv, "_get_pending_queue", lambda config: pending)
    monkeypatch.setattr(srv, "_get_retry_queue", lambda config: Pending())
    monkeypatch.setattr(srv, "_current_job", None)
    assert srv._outcome_for(config, str(video))["state"] == "queued"


# ── what a miss says ─────────────────────────────────────────────────────────

def test_a_miss_that_will_be_looked_for_again_says_so(tmp_path, config, told):
    video = _wait(config, _video(tmp_path))
    srv._notify_outcome(config, LABEL, "no_match", None, path=video, group=show_group(SHOW))
    assert told.operator == [(f"describarr: {LABEL}", WAITING)]
    # What is recorded is still a miss: only the notice is worded differently.
    assert OutcomeLog.in_cache(config.cache_dir).get(video)["outcome"] == "no_match"


def test_a_miss_that_is_not_on_the_list_reads_as_it_did(tmp_path, config, told):
    video = _video(tmp_path)
    srv._notify_outcome(config, LABEL, "no_match", None, path=video, group=show_group(SHOW))
    assert told.operator == [(f"describarr: {LABEL}", "No audio description found.")]


def test_a_watch_list_that_cannot_be_read_never_loses_a_notice(monkeypatch, tmp_path, config, told):
    video = _wait(config, _video(tmp_path))

    def unreadable(config):
        raise OSError("the cache is not there")

    monkeypatch.setattr(srv, "_watch_list", unreadable)
    try:
        srv._notify_outcome(config, LABEL, "no_match", None, path=video, group=show_group(SHOW))
    except OSError:
        pytest.fail("the notice was lost to the watch list")
    # Whether the file is waiting could not be read, so the miss reads as it always did.
    assert told.operator == [(f"describarr: {LABEL}", "No audio description found.")]


def test_a_refusal_that_will_be_looked_for_again_says_so_ahead_of_its_cause(tmp_path, config, told):
    video = _wait(config, _video(tmp_path))
    srv._notify_outcome(config, LABEL, "no_match", _refusal(), path=video, group=show_group(SHOW))
    message = told.operator[0][1]
    assert message.endswith("describarr will keep looking for another. (match score 2%)")
    # The cause stays last, which is where a summary reads it from.
    assert srv._REFUSAL_CAUSE_RE.match(message).group("cause") == "match score 2%"


def test_a_refusal_that_is_not_on_the_list_reads_as_it_did(tmp_path, config, told):
    srv._notify_outcome(config, LABEL, "no_match", _refusal(), path=_video(tmp_path), group=show_group(SHOW))
    assert told.operator[0][1] == ("Found an audio description on AudioVault, but it did not line up "
                                   "with this copy, so the file was left alone. (match score 2%)")


def test_a_damaged_copy_is_never_said_to_be_waiting(tmp_path, config, told):
    video = _wait(config, _video(tmp_path))
    srv._notify_outcome(config, LABEL, "no_match", DamagedSource("the file ends early"),
                        path=video, group=show_group(SHOW))
    assert told.operator[0][1] == "The file was left alone: the file ends early."


def test_only_a_miss_or_a_refusal_is_counted_as_waiting(tmp_path, config):
    """What a notice says and what a show's summary counts it as are the same word."""
    video = _wait(config, _video(tmp_path))
    assert srv._said_outcome(config, "no_match", None, video, False) == "waiting"
    assert srv._said_outcome(config, "no_match", _refusal(), video, False) == "waiting"
    assert srv._said_outcome(config, "no_match", DamagedSource("the file ends early"), video, False) == "no_match"
    assert srv._said_outcome(config, "no_match", "source video was replaced", video, False) == "no_match"
    assert srv._said_outcome(config, "error", EngineFailure("alignment failed"), video, False) == "error"
    assert srv._said_outcome(config, "no_match", None, None, False) == "no_match"


def test_an_error_is_never_said_to_be_waiting(tmp_path, config, told):
    video = _wait(config, _video(tmp_path))
    srv._notify_outcome(config, LABEL, "error", EngineFailure("alignment failed"), path=video,
                        group=show_group(SHOW))
    assert "keep looking" not in told.operator[0][1]


def test_a_shows_summary_counts_and_groups_the_waiting(config):
    refused = srv._refusal_message(_refusal(), keep_looking=True)
    held = [
        held_entry(f"{SHOW} S20E01", "described", "Described."),
        held_entry(f"{SHOW} S20E08", "waiting", WAITING),
        held_entry(f"{SHOW} S20E09", "waiting", WAITING),
        held_entry(f"{SHOW} S20E10", "waiting", refused),
        held_entry(f"{SHOW} S20E11", "no_match", "No audio description found."),
    ]
    title, body = srv._held_summary(show_group(SHOW), held)
    assert body.splitlines() == [
        "1 described, 1 no match, 3 still waiting.",
        "S20E11: No audio description found.",
        f"S20E08 to E09: {WAITING}",
        "S20E10: No recording lined up with this copy, so the file was left alone (match score too low). "
        "describarr will keep looking for another.",
        "S20E01: Described.",
    ]


def test_a_refusal_that_is_final_keeps_its_summary_line(config):
    held = [
        held_entry(f"{SHOW} S20E10", "no_match", srv._refusal_message(_refusal())),
        held_entry(f"{SHOW} S20E11", "no_match", srv._refusal_message(_refusal())),
    ]
    _, body = srv._held_summary(show_group(SHOW), held)
    assert body.splitlines()[1] == ("S20E10 to E11: No recording lined up with this copy, so the file "
                                    "was left alone (match score too low).")


# ── a file that arrives with its own description ─────────────────────────────

def test_an_import_that_carries_its_own_description_is_told_to_everyone(tmp_path, config, told):
    video = _video(tmp_path)
    srv._notify_outcome(config, LABEL, "already_described", ALREADY_DESCRIBED, path=video,
                        group=show_group(SHOW), arrived=True)
    assert told.operator == [(f"describarr: {LABEL}", "Arrived with its own audio description.")]
    assert told.hub == [LABEL]
    assert told.jellyfin == [([str(video)], LABEL)]
    # The record keeps what happened: describarr added nothing.
    assert OutcomeLog.in_cache(config.cache_dir).get(video)["outcome"] == "already_described"


def test_a_file_found_already_described_by_a_retry_is_the_operators_news_alone(tmp_path, config, told):
    srv._notify_outcome(config, LABEL, "already_described", ALREADY_DESCRIBED, path=_video(tmp_path),
                        group=show_group(SHOW))
    assert told.operator == [(f"describarr: {LABEL}", "Already had an audio description — left alone.")]
    assert told.hub == [] and told.jellyfin == []


def test_an_arrival_that_is_held_still_reaches_everyone(tmp_path, config, told):
    """The second outcome for a show inside its quiet time is held for the show's summary."""
    first = _video(tmp_path, "Heartland.S20E08.mkv")
    second = _video(tmp_path, "Heartland.S20E09.mkv")
    srv._notify_outcome(config, f"{SHOW} S20E08", "already_described", ALREADY_DESCRIBED, path=first,
                        group=show_group(SHOW), arrived=True)
    srv._notify_outcome(config, f"{SHOW} S20E09", "already_described", ALREADY_DESCRIBED, path=second,
                        group=show_group(SHOW), arrived=True)
    assert told.hub == [f"{SHOW} S20E08"]
    srv._send_held_notifications(config, now=srv.time.time() + 24 * 3600)
    assert told.hub == [f"{SHOW} S20E08", f"{SHOW} S20E09"]
    assert told.jellyfin[-1] == ([str(second)], f"{SHOW} S20E09")
    assert told.operator[-1] == (f"describarr: {SHOW} S20E09", "Arrived with its own audio description.")


def test_a_miss_is_never_made_an_arrival(tmp_path, config, told):
    srv._notify_outcome(config, LABEL, "no_match", None, path=_video(tmp_path), group=show_group(SHOW),
                        arrived=True)
    assert told.hub == [] and told.operator[0][1] == "No audio description found."


# ── asking Sonarr for described copies ───────────────────────────────────────

def _round(monkeypatch, config, sonarr="a client"):
    asked = []

    def round_of_asking(watch, client, format_name, has_description, tell_overdue, now):
        asked.append((watch, client, format_name, has_description, tell_overdue, now))
        return 2

    monkeypatch.setattr(srv.described_releases, "round_of_asking", round_of_asking)
    monkeypatch.setattr(srv, "sonarr_client", lambda: sonarr)
    return asked, srv._ask_for_described_copies(config, now=1000.0)


def test_sonarr_is_asked_with_the_format_the_list_and_the_files_own_probe(monkeypatch, tmp_path, config):
    config.described_format = "Audio Description"
    video = _wait(config, _video(tmp_path))
    asked, searched = _round(monkeypatch, config)
    assert searched == 2
    watch, client, format_name, has_description, tell_overdue, now = asked[0]
    assert [waiting["path"] for waiting in watch.entries()] == [str(video)]
    assert (client, format_name, now) == ("a client", "Audio Description", 1000.0)
    assert has_description is srv.source_has_ad_track and tell_overdue is srv._tell_copy_overdue


def test_sonarr_is_not_asked_until_the_format_is_named(monkeypatch, config):
    asked, searched = _round(monkeypatch, config)
    assert asked == [] and searched == 0


def test_sonarr_is_not_asked_when_the_list_is_off(monkeypatch, config):
    config.described_format = "Audio Description"
    config.watch_days = 0
    asked, searched = _round(monkeypatch, config)
    assert asked == [] and searched == 0


def test_sonarr_is_not_asked_when_it_is_not_set_up(monkeypatch, config):
    config.described_format = "Audio Description"
    asked, searched = _round(monkeypatch, config, sonarr=None)
    assert asked == [] and searched == 0


def test_a_copy_that_never_arrived_is_the_operators_to_hear(told):
    waiting = {"title": SHOW, "season": 20, "episodes": [8]}
    srv._tell_copy_overdue(waiting, {"title": "Heartland.S20E08.with.Audio.Description.1080p-Kitsune"})
    assert [title for title, _ in told.operator] == [f"describarr: {LABEL}"]
    assert "Heartland.S20E08.with.Audio.Description.1080p-Kitsune" in told.operator[0][1]
    assert told.hub == []


def test_the_server_starts_the_loop_that_asks_sonarr(monkeypatch):
    """Nothing else runs it: left out of `serve`, described copies are never asked for."""
    started = []
    monkeypatch.setattr(srv, "log_settings", lambda: None)
    monkeypatch.setattr(srv, "attach_file_log", lambda settings: None)
    monkeypatch.setattr(srv, "_ThreadingHTTPServer",
                        lambda address, handler: types.SimpleNamespace(serve_forever=lambda: None))
    monkeypatch.setattr(srv.threading, "Thread",
                        lambda target, daemon: types.SimpleNamespace(start=lambda: started.append(target)))
    srv.serve(8686)
    assert srv._described_copies_loop in started


# ── what the list shows ──────────────────────────────────────────────────────

def _handler(monkeypatch, config, pending=None):
    monkeypatch.setattr(srv, "Config", types.SimpleNamespace(from_env=lambda: config))
    monkeypatch.setattr(srv, "_get_retry_queue", lambda config: Pending())
    monkeypatch.setattr(srv, "_get_pending_queue", lambda config: pending or Pending())
    handler = srv._HookHandler.__new__(srv._HookHandler)
    handler.headers = {"Accept": "application/json"}
    handler.path = "/status?format=json"
    sent = []
    handler._respond_json = lambda code, data: sent.append((code, data))
    handler._respond = lambda code, message: sent.append((code, message))
    return handler, sent


def test_the_status_counts_the_waiting(monkeypatch, tmp_path, config):
    _wait(config, _video(tmp_path, "Heartland.S20E08.mkv"))
    _wait(config, _video(tmp_path, "Heartland.S20E09.mkv"), episodes=(9,))
    handler, sent = _handler(monkeypatch, config)
    handler._handle_status()
    assert sent[0][1].get("watching") == 2


def test_the_waiting_can_be_listed(monkeypatch, tmp_path, config):
    video = _wait(config, _video(tmp_path), episode_title="Steady Grip", air_date="2026-12-06")
    watch = _watch(config)
    watch.looked(video)
    watch.remember_refusals(video, ["0f0f"], "gate")
    watch.set_copies(video, {"searches": 2, "last_search": datetime(2026, 12, 9, 13, 0).timestamp(),
                             "asked": [{"guid": "g", "title": "The described copy",
                                        "at": datetime(2026, 12, 9, 13, 0).timestamp()}]})
    handler, sent = _handler(monkeypatch, config)
    handler._handle_watching()
    code, listed = sent[0]
    assert code == 200 and len(listed) == 1
    shown = listed[0]
    assert (shown.get("path"), shown.get("title"), shown.get("season"), shown.get("episodes")) == (str(video), SHOW, 20, [8])
    assert (shown.get("episode_title"), shown.get("air_date"), shown.get("looks")) == ("Steady Grip", "2026-12-06", 1)
    assert str(shown.get("waiting_since"))[:10] == date.today().isoformat() and shown.get("last_look")
    assert shown.get("recordings_tried") == 1 and "refused" not in shown
    assert shown.get("sonarr_searches") == 2 and shown.get("sonarr_last_search") == "2026-12-09T13:00:00"
    assert shown.get("copies_asked_of_sonarr") == [{"title": "The described copy", "at": "2026-12-09T13:00:00"}]


def test_an_entry_never_looked_at_shows_no_times(monkeypatch, tmp_path, config):
    """Not the first of January 1970."""
    _wait(config, _video(tmp_path))
    handler, sent = _handler(monkeypatch, config)
    handler._handle_watching()
    shown = sent[0][1][0]
    assert (shown.get("last_look"), shown.get("sonarr_last_search")) == ("", "")
    assert shown.get("copies_asked_of_sonarr") == [] and shown.get("recordings_tried") == 0


def test_the_list_is_served_at_its_own_address(monkeypatch, tmp_path, config):
    video = _wait(config, _video(tmp_path))
    handler, sent = _handler(monkeypatch, config)
    handler.path = "/watching"
    handler.do_GET()
    assert [code for code, _ in sent] == [200]
    assert [shown.get("path") for shown in sent[0][1]] == [str(video)]


def test_the_pass_is_asked_for_at_its_own_address_with_the_key(monkeypatch, config):
    monkeypatch.setenv("DESCRIBARR_API_KEY", "the-key")
    pending = Pending()
    handler, sent = _handler(monkeypatch, config, pending)
    handler.path = "/recheck"
    # Without the key nothing is queued.
    handler.do_POST()
    assert [code for code, _ in sent] == [401] and pending.pushed == []
    handler.headers = {"X-Api-Key": "the-key"}
    handler.do_POST()
    assert [code for code, _ in sent] == [401, 202] and pending.pushed == [{"type": "recheck"}]


def test_the_pass_can_be_asked_for_by_hand(monkeypatch, config):
    pending = Pending()
    handler, sent = _handler(monkeypatch, config, pending)
    handler._handle_recheck()
    assert pending.pushed == [{"type": "recheck"}] and sent[0][0] == 202


def test_asking_for_the_pass_with_the_list_off_says_so(monkeypatch, config):
    config.watch_days = 0
    pending = Pending()
    handler, sent = _handler(monkeypatch, config, pending)
    handler._handle_recheck()
    assert pending.pushed == [] and sent[0][0] == 200


# ── the settings ─────────────────────────────────────────────────────────────

def _settings(monkeypatch, **env):
    monkeypatch.setenv("AUDIOVAULT_EMAIL", "a@b.c")
    monkeypatch.setenv("AUDIOVAULT_PASSWORD", "pw")
    for name in ("DESCRIBARR_WATCH_DAYS", "DESCRIBARR_DESCRIBED_FORMAT"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return Config.from_env()


def test_the_list_is_kept_a_year_and_sonarr_is_not_asked_unless_told_to(monkeypatch):
    settings = _settings(monkeypatch)
    assert (settings.watch_days, settings.described_format) == (365, "")


def test_both_settings_are_read_from_the_environment(monkeypatch):
    settings = _settings(monkeypatch, DESCRIBARR_WATCH_DAYS=" 90 ",
                         DESCRIBARR_DESCRIBED_FORMAT="  Audio Description ")
    assert (settings.watch_days, settings.described_format) == (90, "Audio Description")


def test_no_days_at_all_switches_the_list_off(monkeypatch):
    try:
        settings = _settings(monkeypatch, DESCRIBARR_WATCH_DAYS="0")
    except ValueError:
        pytest.fail("no days at all was refused")
    assert settings.watch_days == 0


@pytest.mark.parametrize("bad", ["-1", "a year", "1.5"])
def test_days_that_are_not_a_whole_number_from_nothing_up_are_refused(monkeypatch, bad):
    with pytest.raises(ValueError):
        _settings(monkeypatch, DESCRIBARR_WATCH_DAYS=bad)
