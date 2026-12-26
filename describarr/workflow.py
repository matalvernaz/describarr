"""
High-level processing workflows for episodes and movies.

Each function:
  1. Searches AudioVault for the matching audio description.
  2. Downloads and caches the file.
  3. Runs describealaign.
  4. Keeps or discards the combined output based on the alignment score.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Optional

import requests

from . import interleave, notify
from .aligner import (
    engine_replaces_rate,
    _read_metrics,
    OUTPUT_VALIDATION_FAILED,
    AlignResult,
    EngineFailure,
    described_seconds,
    run as align,
    store_description_beside_picture,
    parse_score,
    content_score,
    slope_stability,
    sync_quality,
    segment_extent,
    uncovered_ends,
    undescribed_seconds,
    undescribed_spans,
    source_has_ad_track,
    piecewise_rate_fraction,
    primary_audio_is_english,
    foreign_only_audio,
    reference_audio_stream,
    LANGUAGE_NAMES,
    engine_version,
    sync_check,
)
from .audiovault import AudioVaultClient, DailyLimitReached, DownloadLimiter
from .config import Config
from .decision_log import DecisionLog
from .host_memory import (
    MAX_WAIT_SECONDS,
    engine_need_mb,
    oom_kills,
    stopped_from_outside,
    wait_for_room,
)
from .log_files import history_dir
from .outcome_log import OutcomeLog
from .matcher import (
    _title_less_part,
    episode_donor_options,
    extract_episode,
    find_movie,
    find_season,
    find_season_elsewhere,
    names_whole_title,
    neighbour_donors,
    number_names_another,
    search_segments,
    titled_recording,
    whole_recording_stem,
)
from .retry_queue import RetryQueue
from .sonarr import episode_air_date as sonarr_episode_air_date
from .sonarr import episode_title as sonarr_episode_title
from .sources import episode_candidates_from, load_extra_sources
from .titles import (
    donor_names_episode,
    donor_names_movie,
    donor_says_undescribed,
    says_undescribed,
    donor_title_readings,
    episode_title_from_filename,
    episode_title_from_nfo,
)
from .watch_list import WatchList

# Errors we treat as transient (re-queue and retry on next drain).
# AudioVault occasional 5xx, a flaky Cloudflare edge, or a stalled CDN
# read should not silently lose the queued item.
_TRANSIENT_ERRORS = (
    requests.ConnectionError,
    requests.Timeout,
    ConnectionError,
    TimeoutError,
)

# After this many failed drain attempts the item is dropped — protects against
# truly bad URLs that would otherwise loop forever.
_MAX_DRAIN_ATTEMPTS = 5

# A queued item that keeps deferring (its season never gets a download slot,
# or it has no obtainable AD) is abandoned after this many drain passes —
# roughly this many days at one drain/day — so the retry queue can't
# accumulate permanent residents that will never succeed.
_MAX_DRAIN_PASSES = 30

# One movie must never walk enough of its candidate list to burn the whole
# AudioVault daily download budget (25 = roughly one drain's worth of items).
# After ranking, the genuine variants of the right film sit at the top, so
# anything past the first few is a wrong film that alignment would reject at
# the cost of a download slot each.
_MAX_MOVIE_CANDIDATES = 3


class AlignmentResourceKill(Exception):
    """The alignment subprocess was killed by a signal and will not be run again.

    Either the container's memory limit killed it (the memcg OOM SIGKILL on an
    oversized decode, a property of the video file's footprint rather than of
    the AD candidate), or something outside the container kept stopping it for
    memory and the machine never freed enough (see :func:`_align_with_room`).
    Every further candidate for the same file would meet the same end, each
    attempt costing a download slot, so candidate loops abort instead of
    iterating."""


# How many times one recording is aligned again after something outside the
# container, not its own memory limit, stopped the run for memory. Each try
# waits first until the machine has the memory back (host_memory.wait_for_room).
_HOST_KILL_RETRIES = 2


class SourceVanished(Exception):
    """The source video disappeared while the alignment was running — an arr
    upgrade replacing the file mid-run, which takes minutes.

    Like AlignmentResourceKill this is a property of the file rather than of
    the AD candidate, so the candidate walk aborts rather than spending a
    download slot and another alignment on a file that is no longer there.
    The replacement import fires its own webhook, which is what actually
    describes the new file."""


class SourceTruncated(Exception):
    """The video's sound stops well before the length its container states:
    an incomplete download. Family Guy S23E06 (2026-10-01) stops at 8:38 of
    21:38 ("File ended prematurely"), so a perfect alignment still produced a
    combined file far too short and was refused.

    A property of the file, so the walk aborts: every other recording would
    fail the same way. The message is the listener's: what is wrong and that
    a fresh download fixes it."""


class DamagedSource(str):
    """A reason meaning the library file itself is broken, not that a recording
    was refused or the engine failed. Like :class:`EngineFailure` it is just the
    message; the type only lets the notification say so instead of "did not
    line up"."""


class NoEnglishAudio(DamagedSource):
    """The copy has no English audio, so no English description can line up
    with it. Said at once instead of after trying every recording: a whole
    season of a Portuguese-only copy cost 5-10 minutes an episode before
    (Friends, 2026-10-04)."""


def _no_english_reason(languages: list[str]) -> NoEnglishAudio:
    names = list(dict.fromkeys(LANGUAGE_NAMES.get(code, code) for code in languages))
    spoken = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    return NoEnglishAudio(f"this copy has no English audio, only {spoken}")


class _Scored(str):
    """A refusal the gate measured, carrying the similarity it measured.

    Only a recording that was aligned and judged on its content has one; a
    refusal from the engine itself (a mismatch, a duration far from the
    video's) and every error carry none. The candidate walk reads it straight
    off the returned reason (see `_WalkReasons`), so a score is evidence that
    this episode's own recording matched.
    """

    score: float

    def __new__(cls, detail: str, score: float) -> "_Scored":
        scored = super().__new__(cls, detail)
        scored.score = score
        return scored


class Refusal(str):
    """A refusal's reason, carrying where every refused recording came from.

    The notification used to say "Found an audio description, but it did not
    line up" when two catalogues' recordings had both been aligned and refused,
    so it read as if the extra source had never been asked (Family Guy,
    2026-10-01). *sources* names the source of each recording refused, *same*
    each source whose copy was skipped as identical to one already refused, and
    *nearby* counts the recordings filed near the episode that were tried as a
    last resort. In every other respect it is just the message.
    """

    sources: tuple[str, ...] = ()
    same: tuple[str, ...] = ()
    nearby: int = 0

    def __new__(cls, reason: str, sources=(), same=(), nearby: int = 0) -> "Refusal":
        refusal = super().__new__(cls, reason)
        refusal.sources = tuple(sources)
        refusal.same = tuple(same)
        refusal.nearby = nearby
        return refusal


# Names a notification gives the sources a recording came from. An extra
# source may carry its own ``label``; one without is "another source".
_AUDIOVAULT_LABEL = "AudioVault"
_UNLABELLED_SOURCE = "another source"


def _source_label(source) -> str:
    """How messages name an extra source: its ``label``, else a neutral phrase."""
    label = getattr(source, "label", "")
    return label if isinstance(label, str) and label.strip() else _UNLABELLED_SOURCE


class _WalkReasons:
    """The reason a candidate walk reports: the first refused in rank order,
    else the last reason seen.

    Candidates come best first (the recording named for the episode, then the
    number's pick, then extra sources), so the first refusal is the one about
    the recording that matters; it is first in rank, not best in score. A later
    long shot's verdict used to replace it: Phineas and Ferb S01E07 reported
    "AD audio is 2.33x the video duration" from a 21-minute double tried by
    number, when its own recording had been refused for running 10.3 % off
    (2026-10-16). An engine failure is kept only when nothing was refused, so a
    walk that failed throughout is still an error, and one whose recording was
    refused is not made an error by a long shot that crashed.
    """

    def __init__(self) -> None:
        self.first_refused = None
        self.last = None
        # The best similarity any of the episode's own recordings scored, and
        # which recording: the neighbour search is for recordings that held
        # something else, not for one that matched (see process_episode).
        self.best_score = None
        self.best_donor = ""

    def add(self, reason, donor: str = "") -> None:
        score = getattr(reason, "score", None)
        if isinstance(score, (int, float)) and (self.best_score is None or score > self.best_score):
            self.best_score, self.best_donor = score, donor
        self.last = reason
        if self.first_refused is None and reason is not None and not isinstance(reason, EngineFailure):
            self.first_refused = reason

    @property
    def reported(self):
        return self.first_refused if self.first_refused is not None else self.last


def _as_refusal(reason, sources: list[str], same: list[str], nearby: int = 0):
    """*reason* as a :class:`Refusal` (see its fields); an engine failure, a
    damaged source or no reason at all is passed through untouched, since the
    outcome each maps to is decided by its type."""
    if reason is None or isinstance(reason, (EngineFailure, DamagedSource, Refusal)):
        return reason
    return Refusal(reason, sources, same, nearby)


def _should_abandon_stale(item: dict) -> bool:
    """Increment *item*'s deferral counter; return True once it has been
    deferred too many times and should be dropped instead of re-queued."""
    passes = int(item.get("drain_passes", 0)) + 1
    item["drain_passes"] = passes
    return passes > _MAX_DRAIN_PASSES

# Sonarr disambiguates a series with trailing "(YYYY)" and "(CC)" country
# qualifiers, alone or together ("Archer (2009)", "Heartland (2007) (CA)").
# AudioVault's search matches none of them, so they are stripped from the
# query; the matcher still sees the full title. Callers usually pass the title
# and year separately, but the /retry endpoint and some Sonarr/Radarr setups
# pass a qualified title through verbatim.
_TITLE_QUALIFIERS_RE = re.compile(r"(?:\s*\((?:\d{4}|[A-Z]{2})\))+\s*$")
_QUALIFIER_YEAR_RE = re.compile(r"\((\d{4})\)")


def _strip_title_qualifiers(title: str) -> str:
  """Return *title* without its trailing ``(YYYY)`` / ``(CC)`` qualifiers."""
  return _TITLE_QUALIFIERS_RE.sub("", title).strip() or title


def _year_suffix(title: str) -> str:
  """The ``(YYYY)`` year among *title*'s trailing qualifiers, or "" if none.

  Sonarr names some series with the disambiguating year already attached, so
  this recovers a series year even where the webhook carries no explicit one.
  """
  match = _TITLE_QUALIFIERS_RE.search(title)
  year = _QUALIFIER_YEAR_RE.search(match.group(0)) if match else None
  return year.group(1) if year else ""

logger = logging.getLogger(__name__)


# Returned as the *reason* alongside described=True when the file already
# carried an AD track and nothing was done to it. Callers notify and log this
# distinctly: reporting it as "described" claims a publish that never happened,
# which is exactly how a rescan of a finished show produced a Pushover per
# episode saying work had been done (2026-09-22).
ALREADY_DESCRIBED = "already-described"


# Raised by one whenever the rules that accept or refuse a recording change, so
# what the watch list remembers as refused is not held against the new rules.
_GATE_REVISION = 1

# An episode that aired within this many days is recent: its recording may sit
# in whatever entry the catalogue added last (see matcher.find_season_elsewhere).
_RECENT_AIR_DAYS = 400


def _gate_stamp(config) -> str:
    """What a refusal was judged by: the engine, the pass mark and the rules' revision."""
    return f"{engine_version() or '?'}|{getattr(config, 'min_score', '')}|{_GATE_REVISION}"


def _watch_list(config) -> Optional[WatchList]:
    """The list of files still waiting for a description, or None when it is
    switched off (or the configuration is a test's stand-in without one)."""
    cache_dir = getattr(config, "cache_dir", None)
    keep_days = getattr(config, "watch_days", 0)
    if cache_dir is None or not isinstance(keep_days, int) or keep_days <= 0:
        return None
    return WatchList.in_cache(cache_dir, keep_days)


def _aired(air_date: str) -> tuple[Optional[int], bool]:
    """The year in an "YYYY-MM-DD" air date, and whether that day is recent; ``(None, False)`` for no date."""
    try:
        day = datetime.strptime((air_date or "")[:10], "%Y-%m-%d").date()
    except ValueError:
        return None, False
    age = (datetime.now().date() - day).days
    return day.year, age <= _RECENT_AIR_DAYS


def _refused_before(audio_path: Path, refused_before: frozenset, label: str) -> bool:
    """True, and logged, when an earlier look tried this very recording for this very file and did not keep it.

    Only the watch list's own look is given such a memory: the recording, the
    file, the engine and the gate are all the same, so the answer would be too,
    at five to ten minutes an alignment. That holds for a recording the gate
    refused and for one the engine failed on (see :func:`_note_refusal`). An
    unreadable file is never skipped.
    """
    if not refused_before:
        return False
    try:
        digest = _donor_digest(audio_path)
    except OSError:
        return False
    if digest not in refused_before:
        return False
    logger.info("%s: %s was tried for this file before and nothing has changed; not "
                "aligning it again.", label, audio_path.name)
    return True


def _note_refusal(audio_path: Path, refused_now: Optional[list]) -> None:
    """Add a recording that has just been tried and not kept to *refused_now*, by content.

    The gate refusing it and the engine failing on it are remembered alike. A
    failure is told of once, as an error, and the engine fails the same way on
    the same two files, so the list's own look gives such a recording the one
    try an import gives it: a waiting episode would otherwise be aligned, and
    told of as an error, at every look (South Park S29E02, whose combined file
    came out twice the picture's length, 2026-12-09). An engine stopped for
    memory never reaches here, so that recording is tried again; and a retry
    by hand, a new engine or another copy of the file tries everything.
    """
    if refused_now is None:
        return
    try:
        refused_now.append(_donor_digest(audio_path))
    except OSError:
        pass


def _keep_watch(
    watching: WatchList, video_path: Path, described: bool, reason, *, series_title: str,
    series_year: str, season: int, episodes: list[int], found: dict, watch: bool,
    refused_now: list, gate: str,
) -> None:
    """Bring the watch list up to date with how a look for one episode ended.

    Described, by this look or before it: the file leaves the list. Nothing
    found, what was found refused, or the engine failing on it: it joins (or
    stays), with the recordings just tried. The episode still has no
    description, and another recording or a described copy can still turn up.
    A copy nothing can line up with (damaged, no English sound) leaves. Any
    other ending (the file replaced in mid-look) changes nothing.
    """
    if described:
        watching.remove(video_path)
        return
    if isinstance(reason, DamagedSource):
        watching.remove(video_path)
        return
    if not (reason is None or isinstance(reason, (Refusal, EngineFailure))):
        return
    if not watch and watching.get(video_path) is None:
        return
    watching.add(
        video_path, series_title, series_year, season, episodes,
        episode_title=found.get("episode_title", ""), air_date=found.get("air_date", ""),
    )
    watching.looked(video_path)
    watching.remember_refusals(video_path, refused_now, gate)


def process_episode(
    client: AudioVaultClient,
    config: Config,
    video_path: Path,
    series_title: str,
    season: int,
    episode: int,
    extra_episodes: Optional[list[int]] = None,
    series_year: str = "",
    episode_title: str = "",
    air_date: str = "",
    watch: bool = True,
    recheck: bool = False,
) -> tuple[bool, Optional[str]]:
    """
    Find and align the audio description for a single TV episode, and keep the
    watch list in step with how that ended (see :func:`_keep_watch`).

    *watch* is whether an episode nothing could describe goes on the watch
    list to be looked for again; a scan of a whole folder passes False, so a
    library's old undescribed seasons do not all join it. *recheck* marks the
    watch list's own look, which skips the recordings already refused for this
    very file. The rest is :func:`_look_for_episode`'s.
    """
    all_episodes = [episode] + list(extra_episodes or [])
    watching = _watch_list(config)
    gate = _gate_stamp(config)
    refused_before: frozenset = frozenset()
    if recheck and watching is not None:
        refused_before = watching.refused(video_path, gate)
    refused_now: list[str] = []
    found: dict = {}
    described, reason = _look_for_episode(
        client, config, video_path, series_title, season, episode,
        extra_episodes=extra_episodes, series_year=series_year, episode_title=episode_title,
        air_date=air_date, refused_before=refused_before, refused_now=refused_now, found=found,
    )
    if watching is not None:
        try:
            _keep_watch(
                watching, video_path, described, reason, series_title=series_title,
                series_year=series_year, season=season, episodes=all_episodes, found=found,
                watch=watch, refused_now=refused_now, gate=gate,
            )
        except Exception:
            # The list is a convenience; it must never be why a look fails.
            logger.warning("Could not bring the watch list up to date for %s.",
                           video_path.name, exc_info=True)
    return described, reason


def _look_for_episode(
    client: AudioVaultClient,
    config: Config,
    video_path: Path,
    series_title: str,
    season: int,
    episode: int,
    extra_episodes: Optional[list[int]] = None,
    series_year: str = "",
    episode_title: str = "",
    air_date: str = "",
    refused_before: frozenset = frozenset(),
    refused_now: Optional[list] = None,
    found: Optional[dict] = None,
) -> tuple[bool, Optional[str]]:
    """
    Find and align the audio description for a single TV episode.

    *episode_title* is Sonarr's title for the episode when the hook sent one;
    otherwise it is read from the release filename, and it may stay empty. It
    is evidence only: it lets a low-scoring donor that names this episode be
    accepted, and stops the positional fallback handing over a file that names
    a different one.

    *series_year* is the year the series began (Sonarr's ``sonarr_series_year``).
    It disambiguates a reboot that shares its parent's title and season
    numbering; absent, matching behaves exactly as it did before.

    *air_date* is the day the episode aired ("YYYY-MM-DD"), from Sonarr's hook
    or, failing that, asked of Sonarr. Its year ranks a season's entries, and
    it bounds the search for a season the catalogue numbers differently.

    *refused_before* holds the recordings (by content) an earlier look refused
    for this very file; they are passed over. Every recording this look
    refuses is added to *refused_now*, and the title and air date it settled
    on are left in *found*, all for the watch list.

    *extra_episodes* covers Sonarr's multi-episode files (S01E01E02 etc.):
    one alignment runs against the primary *episode*'s AD audio, but every
    episode in ``[episode] + extra_episodes`` is recorded in the season's
    ``.done_sNN.json`` so the AudioVault zip-cleanup logic doesn't wait
    forever for episodes that share a file.

    Returns ``(described, reason)``: *described* is True if a combined file was
    produced with an acceptable score; *reason* is a human-readable failure
    cause when it wasn't (for the operator notification). On success it is
    None, or a note worth passing on — currently only that the AD source is
    a different cut and part of the picture has no description.
    """
    all_episodes = [episode] + list(extra_episodes or [])
    label = f"{series_title} S{season:02d}" + "".join(f"E{e:02d}" for e in all_episodes)
    # Idempotency guard: never re-align a file that already has an AD track,
    # or we stack a second one (duplicate webhook / mid-drain restart).
    if source_has_ad_track(video_path):
        logger.info("%s already has an audio-description track — skipping.", video_path.name)
        return True, ALREADY_DESCRIBED
    foreign = foreign_only_audio(video_path)
    if foreign:
        reason = _no_english_reason(foreign)
        logger.info("%s: %s; not searching.", label, reason)
        return False, reason
    if len(all_episodes) == 1:
        logger.info("Looking up: %s S%02dE%02d", series_title, season, episode)
    else:
        ep_label = "".join(f"E{e:02d}" for e in all_episodes)
        logger.info("Looking up: %s S%02d%s (multi-episode)", series_title, season, ep_label)

    # Sonarr's title first: handed in by its hook, or for a retry, asked of
    # Sonarr (see `sonarr`; it answers only when sure). Then the media server's
    # .nfo (a release named "Family Guy S12E14 1080p WEB-DL AAC2.0 AVC-TrollHD"
    # carries none), then the release name's. A multi-episode file's .nfo holds
    # several titles, so it is not read.
    title, title_from = episode_title, "Sonarr"
    if not title:
        title, title_from = sonarr_episode_title(video_path, season, episode), "Sonarr's records"
    if not title and len(all_episodes) == 1:
        title, title_from = episode_title_from_nfo(video_path, season, episode), "its .nfo"
    if not title:
        title, title_from = episode_title_from_filename(video_path.name), "its file name"
    if title:
        logger.info("Episode title for %s: %r (from %s).", label, title, title_from)
    if not air_date:
        air_date = sonarr_episode_air_date(video_path, season, episode)
    air_year, aired_lately = _aired(air_date)
    if found is not None:
        found["episode_title"], found["air_date"] = title, air_date if air_year else ""
    tried: set[str] = set()

    year = series_year or _year_suffix(series_title)
    candidates, results = _season_candidates(client, series_title, season, all_episodes, year, air_year)

    # Season zips are cached by download URL so we only fetch each season once.
    # Each candidate gets its own extract subdirectory so different zips don't
    # overwrite each other's extracted contents.
    zip_cache_dir = config.cache_dir / "shows" / _safe_dirname(series_title)
    limiter = DownloadLimiter(config.cache_dir / "daily_limit.json")

    reasons = _WalkReasons()
    # For the notification: the source of every recording refused, and of every
    # one skipped as identical to a recording already refused.
    refused_from: list[str] = []
    same_from: list[str] = []
    # Packs already on disk, for the last-resort neighbour search below.
    visited_packs: list[tuple[Path, Path]] = []
    nearby_refused = 0
    # Whether a pack found by the season's number files this episode's number
    # under another episode's title: the sign of a different numbering.
    numbered_differently = False
    try:
        for candidate in candidates:
            try:
                zip_path = _get_cached(client, candidate["url"], zip_cache_dir, limiter)
            except DailyLimitReached:
                raise
            extract_dir = zip_cache_dir / f"season_{season:02d}" / _safe_dirname(candidate["name"])
            visited_packs.append((zip_path, extract_dir))
            donors = _episode_donors(
                zip_path, extract_dir, all_episodes, label, episode_title=title,
                series_title=series_title, video_path=video_path,
            )
            if len(all_episodes) == 1 and not numbered_differently:
                try:
                    numbered_differently = number_names_another(
                        zip_path, extract_dir, episode, title, series_title)
                except (OSError, zipfile.BadZipFile) as exc:
                    # Only a sign to look further afield; never why a walk ends.
                    logger.warning("%s: could not read %s for its episode titles: %s",
                                   label, zip_path.name, exc)
            if not donors:
                logger.warning(
                    "%r cannot cover %s — trying next candidate.", candidate["name"], label
                )
                continue
            for audio_path in donors:
                if _says_undescribed(audio_path, label):
                    continue
                if _refused_before(audio_path, refused_before, label):
                    continue
                if _already_tried(audio_path, tried, label):
                    same_from.append(_AUDIOVAULT_LABEL)
                    continue
                # A double episode's lone first-number recording comes from
                # inside the extract dir; a join of its parts lives beside it.
                whole_double = len(all_episodes) > 1 and extract_dir in audio_path.parents
                published, reason = _align_and_keep(
                    config, video_path, audio_path, label=label, episode_title=title,
                    series_title=series_title, source=_AUDIOVAULT_LABEL,
                    **({"max_undescribed_fraction": _WHOLE_DOUBLE_MAX_UNDESCRIBED}
                       if whole_double else {}),
                )
                if published:
                    for ep in all_episodes:
                        _mark_episode_done(zip_cache_dir, season, ep, extract_dir, zip_path)
                    return True, reason
                reasons.add(reason, audio_path.name)
                _note_refusal(audio_path, refused_now)
                if not isinstance(reason, EngineFailure):
                    refused_from.append(_AUDIOVAULT_LABEL)
            logger.info("Candidate %r below threshold — trying next.", candidate["name"])

        # Extra (privately-supplied) sources, tried after AudioVault. Each yields
        # candidate AD audio files; align in order, first acceptable wins.
        for source in load_extra_sources():
            try:
                if len(all_episodes) > 1:
                    # A source yields one episode at a time, so a
                    # multi-episode video takes each covered episode's best
                    # candidate and joins them — the same whole-picture rule
                    # the AudioVault walk follows.
                    joined = _extra_source_multi_donor(
                        source, config.cache_dir, series_title, season, all_episodes, label
                    )
                    source_candidates = [joined] if joined else []
                else:
                    # Sonarr's title lets a source vouch for a file it would
                    # otherwise pass over (a folder named for how the title
                    # begins); an older source is asked without it.
                    source_candidates = episode_candidates_from(
                        source, config.cache_dir, series_title, season, episode,
                        episode_title=title,
                    )
                for audio_path in source_candidates:
                    if _says_undescribed(audio_path, label):
                        continue
                    if _refused_before(audio_path, refused_before, label):
                        continue
                    if _already_tried(audio_path, tried, label):
                        same_from.append(_source_label(source))
                        continue
                    published, reason = _align_and_keep(
                        config, video_path, audio_path, label=label, episode_title=title,
                        series_title=series_title, source=_source_label(source),
                    )
                    if published:
                        # An extra source may deliver a bare per-episode file with
                        # no season zip; still record every covered episode in the
                        # ledger so zip-cleanup accounting and the /retry skip logic
                        # stay correct. No zip/extract_dir ⇒ cleanup is a no-op.
                        for ep in all_episodes:
                            _mark_episode_done(zip_cache_dir, season, ep)
                        return True, reason
                    reasons.add(reason, audio_path.name)
                    _note_refusal(audio_path, refused_now)
                    if not isinstance(reason, EngineFailure):
                        refused_from.append(_source_label(source))
            finally:
                source.close()

        # The catalogue files this episode's number under another episode's
        # title, so it numbers the show's seasons differently from the library
        # (Futurama's 2026 season is Sonarr's 11 and the catalogue's 14,
        # 2026-12-09). A few of the show's other packs are opened, and only a
        # recording titled exactly as this episode is taken from them. The
        # same gate judges it; the title only decides what is tried.
        if numbered_differently:
            elsewhere = find_season_elsewhere(
                results, series_title, season, air_year, year,
                already=candidates, recent=aired_lately,
            )
            for candidate in elsewhere:
                zip_path = _get_cached(client, candidate["url"], zip_cache_dir, limiter)
                extract_dir = zip_cache_dir / f"season_{season:02d}" / _safe_dirname(candidate["name"])
                audio_path = titled_recording(zip_path, extract_dir, title, series_title)
                if audio_path is None:
                    logger.info("%s: nothing in %r is titled %r.", label, candidate["name"], title)
                    continue
                if (_says_undescribed(audio_path, label)
                        or _refused_before(audio_path, refused_before, label)
                        or _already_tried(audio_path, tried, label)):
                    continue
                logger.info("%s: %s in %r is titled as this episode; the catalogue numbers "
                            "the season differently.", label, audio_path.name, candidate["name"])
                published, reason = _align_and_keep(
                    config, video_path, audio_path, label=label, episode_title=title,
                    series_title=series_title, source=_AUDIOVAULT_LABEL,
                )
                if published:
                    _mark_episode_done(zip_cache_dir, season, episode, extract_dir, zip_path)
                    return True, reason
                reasons.add(reason, audio_path.name)
                _note_refusal(audio_path, refused_now)
                if not isinstance(reason, EngineFailure):
                    refused_from.append(_AUDIOVAULT_LABEL)

        # Last resort: a recording filed for this episode was aligned and held
        # something else, so the catalogue may have filed this episode's under
        # a neighbouring number, with a title that names another episode too.
        # Only a single-episode file, only packs already on disk, nearest
        # numbers first, and the same gate for each.
        own_matched = (reasons.best_score is not None
                       and reasons.best_score >= _NEIGHBOUR_MAX_OWN_SCORE)
        if len(all_episodes) == 1 and refused_from and own_matched:
            logger.info("%s: its own recording %s matched at %.1f%%; not trying recordings filed "
                        "near it.", label, reasons.best_donor, reasons.best_score)
        elif len(all_episodes) == 1 and refused_from:
            for zip_path, extract_dir in visited_packs:
                try:
                    nearby = neighbour_donors(zip_path, extract_dir, episode)
                except (OSError, zipfile.BadZipFile) as exc:
                    # A last resort must never end the walk badly.
                    logger.warning("%s: could not read %s for nearby recordings: %s",
                                   label, zip_path.name, exc)
                    continue
                for audio_path in nearby:
                    if (_says_undescribed(audio_path, label)
                            or _refused_before(audio_path, refused_before, label)
                            or _already_tried(audio_path, tried, label)):
                        continue
                    logger.info(
                        "%s: the recordings filed for this episode did not match; trying "
                        "%s, filed near it.", label, audio_path.name,
                    )
                    # A neighbour holds another episode, so it should score as
                    # one: a few per cent. The danger is a clip show (Family Guy
                    # S06E12's file is the 100th Episode Special), whose clips
                    # can line up in places; the undescribed-time refusal in
                    # _align_and_keep is what stops a partial match publishing.
                    published, reason = _align_and_keep(
                        config, video_path, audio_path, label=label, episode_title=title,
                        series_title=series_title, source=_AUDIOVAULT_LABEL,
                    )
                    if published:
                        _mark_episode_done(zip_cache_dir, season, episode, extract_dir, zip_path)
                        note = (f"matched the recording filed as {audio_path.stem!r}, so the "
                                "catalogue, or this file, names a different episode")
                        return True, f"{reason}; {note}" if reason else note
                    # The episode's own refusal stays the reported one: a
                    # neighbour's low score says nothing about this episode.
                    _note_refusal(audio_path, refused_now)
                    if not isinstance(reason, EngineFailure):
                        nearby_refused += 1
    except (AlignmentResourceKill, SourceVanished, SourceTruncated) as exc:
        logger.error("Aborting candidate walk for %s: %s", video_path.name, exc)
        if isinstance(exc, AlignmentResourceKill):
            return False, EngineFailure(str(exc))
        if isinstance(exc, SourceTruncated):
            return False, DamagedSource(str(exc))
        return False, str(exc)

    return False, _as_refusal(reasons.reported, refused_from, same_from, nearby_refused)


def _season_candidates(
    client: AudioVaultClient, series_title: str, season: int,
    episodes: list[int], year: str, air_year: Optional[int],
) -> tuple[list[dict], list[dict]]:
    """The catalogue entries to walk for *episodes* of *season*, best first,
    and the search results they were found among.

    An entry of one episode alone ("Harry Potter S01E01 The Boy WhoLived",
    2026-12-25) is offered only for a file of that one episode: a double
    episode needs both halves.

    Nothing found here is not the end of the search: extra sources are tried
    after, and a show AudioVault has never heard of is exactly the case a
    private provider exists to cover.
    """
    lone_episode = episodes[0] if len(episodes) == 1 else None
    search_title = _strip_title_qualifiers(series_title)
    results = client.search_shows(search_title)
    candidates: list[dict] = []
    if not results:
        stripped_note = f" (searched as {search_title!r})" if search_title != series_title else ""
        logger.warning("AudioVault has no results for show: %r%s", series_title, stripped_note)
    else:
        candidates = find_season(results, series_title, season, year, air_year, lone_episode)
        if not candidates:
            logger.warning("No season %d entry found for %r.", season, series_title)
    if not candidates:
        candidates, segment_results = _season_by_title_segments(
            client, series_title, season, year, air_year, lone_episode,
        )
        if candidates:
            results = segment_results
    return candidates, results


def _season_by_title_segments(
    client: AudioVaultClient, series_title: str, season: int, year: str,
    air_year: Optional[int] = None, episode: Optional[int] = None,
) -> tuple[list[dict], list[dict]]:
    """The season's catalogue entries found by searching the title's own parts,
    and the search results they were found among (the show's other entries,
    for a season the catalogue numbers differently).

    AudioVault's search is a literal substring match, so a catalogue entry
    punctuated differently from the title is invisible to it: "Star Trek: Deep
    Space Nine" found five seasons and not "Star Trek - Deep Space Nine -
    Season 5 (1997)", and the directory retry's "Law & Order - Special Victims
    Unit" found nothing at all (2026-10-10). Each segment of the title is
    searched in turn, longest first, and only an entry that carries the whole
    title goes to the matcher (see :func:`matcher.names_whole_title`). Tried
    only once the title's own search has found no entry for the season, so a
    show the search answers costs no further request.
    """
    search_title = _strip_title_qualifiers(series_title)
    for segment in search_segments(search_title):
        results = [r for r in client.search_shows(segment) if names_whole_title(search_title, r["name"])]
        if not results:
            continue
        candidates = find_season(results, series_title, season, year, air_year, episode)
        if candidates:
            logger.info("Season %d of %r found by searching %r.", season, series_title, segment)
            return candidates, results
    return [], []


def process_movie(
    client: AudioVaultClient,
    config: Config,
    video_path: Path,
    movie_title: str,
    movie_year: str,
) -> tuple[bool, Optional[str]]:
    """
    Find and align the audio description for a movie.

    Returns ``(described, reason)`` — see :func:`process_episode`.
    """
    label = f"{movie_title} ({movie_year})" if movie_year else movie_title
    if source_has_ad_track(video_path):
        logger.info("%s already has an audio-description track — skipping.", video_path.name)
        return True, ALREADY_DESCRIBED
    foreign = foreign_only_audio(video_path)
    if foreign:
        reason = _no_english_reason(foreign)
        logger.info("%s: %s; not searching.", label, reason)
        return False, reason
    logger.info("Looking up movie: %s (%s)", movie_title, movie_year)

    search_title = _strip_title_qualifiers(movie_title)
    stripped_note = f" (searched as {search_title!r})" if search_title != movie_title else ""
    # As in process_episode: no AudioVault match means fall through to the
    # extra sources, not give up.
    results = client.search_movies(search_title)
    candidates: list[dict] = []
    if not results:
        logger.warning(
            "AudioVault has no results for movie: %r%s", movie_title, stripped_note
        )
    else:
        candidates = find_movie(results, movie_title, movie_year)
        if not candidates:
            logger.warning("No suitable movie match found for %r.", movie_title)

    movie_cache_dir = config.cache_dir / "movies"
    limiter = DownloadLimiter(config.cache_dir / "daily_limit.json")

    if len(candidates) > _MAX_MOVIE_CANDIDATES:
        logger.info(
            "Trying the top %d of %d ranked candidates.",
            _MAX_MOVIE_CANDIDATES, len(candidates),
        )

    reasons = _WalkReasons()
    tried: set[str] = set()
    refused_from: list[str] = []
    same_from: list[str] = []
    try:
        for candidate in candidates[:_MAX_MOVIE_CANDIDATES]:
            try:
                audio_path = _get_cached(client, candidate["url"], movie_cache_dir, limiter)
            except DailyLimitReached:
                raise
            if _says_undescribed(audio_path, label):
                continue
            if _already_tried(audio_path, tried, label):
                same_from.append(_AUDIOVAULT_LABEL)
                continue
            published, reason = _align_and_keep(config, video_path, audio_path, label=label,
                                                source=_AUDIOVAULT_LABEL,
                                                movie_title=movie_title, movie_year=movie_year)
            if published:
                return True, reason
            reasons.add(reason, audio_path.name)
            if not isinstance(reason, EngineFailure):
                refused_from.append(_AUDIOVAULT_LABEL)
            logger.info("Candidate %r below threshold — trying next.", candidate["name"])

        # Extra (privately-supplied) sources, tried after AudioVault.
        for source in load_extra_sources():
            try:
                for audio_path in source.movie_candidates(
                    config.cache_dir, movie_title, movie_year
                ):
                    if _says_undescribed(audio_path, label):
                        continue
                    if _already_tried(audio_path, tried, label):
                        same_from.append(_source_label(source))
                        continue
                    published, reason = _align_and_keep(config, video_path, audio_path, label=label,
                                                        source=_source_label(source),
                                                        movie_title=movie_title, movie_year=movie_year)
                    if published:
                        return True, reason
                    reasons.add(reason, audio_path.name)
                    if not isinstance(reason, EngineFailure):
                        refused_from.append(_source_label(source))
            finally:
                source.close()
    except (AlignmentResourceKill, SourceVanished, SourceTruncated) as exc:
        logger.error("Aborting candidate walk for %s: %s", video_path.name, exc)
        if isinstance(exc, AlignmentResourceKill):
            return False, EngineFailure(str(exc))
        if isinstance(exc, SourceTruncated):
            return False, DamagedSource(str(exc))
        return False, str(exc)

    return False, _as_refusal(reasons.reported, refused_from, same_from)


# ------------------------------------------------------------------
# Internal helpers
# ------------------------------------------------------------------

# Acceptance gate tuning. similarity (describealaign's match-confidence
# metric) is the sync signal and is the only thing trusted on its own. The
# rescue path exists for sources whose similarity is depressed by a *known*
# cause while the time-mapping stays clean, and is bounded so a "stably wrong"
# alignment can't slip through:
_RESCUE_MIN_SCORE = 30.0          # describealaign warns < 20% = mismatched; stay clear of it
_RESCUE_MIN_STABLE_FRACTION = 90.0
_RESCUE_MIN_RUNTIME_SEC = 300.0
_NATIVE_RATE_TOLERANCE = 0.5      # |median_rate| ≤ this ⇒ native-rate (commercial-seam) rescue
_DRIFT_RATE_MIN = 2.0             # PAL/NTSC rate conversion is ~4.27%
_DRIFT_RATE_MAX = 6.0             # anything past this is not a standard rate shift → reject
# Steep-drift rescue: a recording that runs past any standard rate conversion,
# 7-9 % on a Phineas and Ferb pack (2026-10-15), on one straight line. Its band
# runs from _DRIFT_RATE_MAX to describealaign's own replace limit (see
# aligner.engine_replaces_rate: -9.09 % to +11.11 % in a report's rate), past
# which the engine never replaces a segment, so a steeper recording could only
# leave the picture undescribed. The line proves the timing; the content is
# proved as the corroborated rescue proves it, by the donor naming this
# episode on an English track.


def _steep_band(rate_pct: float) -> bool:
    """A uniform rate past PAL/NTSC's band that the engine still replaces: the
    steep-drift rescue's band. The gate and the probe for its content checks
    both ask this one function."""
    return abs(rate_pct) > _DRIFT_RATE_MAX and engine_replaces_rate(rate_pct)

# Mixed-rate rescue: per-act broadcast time compression (see
# aligner.piecewise_rate_fraction). Same score and runtime floors as the drift
# rescue; the uniform-trunk requirement is replaced by "nearly all of the
# runtime is long straight segments within the compression band".
_MIXED_RATE_MIN_FRACTION = 90.0
# No seam-sized holes beyond the ordinary: every mixed-rate episode on the
# 2026-09-26 replay (20 of them) had >= 99.6 % coverage.
_MIXED_RATE_MIN_COVERAGE = 99.0

# Corroborated rescue: similarity below the rescue floor over one native-rate
# line, accepted only with two checks the score cannot give — the donor's own
# filename names this episode, and the aligned (first) audio track is English.
# 20 % is describealaign's own "mismatched" line; nothing below it is rescued.
_CORROBORATED_MIN_SCORE = 20.0
# An own recording that scores at least this matched the episode, so the
# neighbour search (for a catalogue that filed the episode under another
# number) is not run. Like the line above it mirrors describealign's own
# "likely mismatched" 20 %, but it is a separate decision and tuned apart:
# measured 2026-10-16, other episodes' recordings scored at most 8.6 % (or the
# engine refused the pair outright), an episode's own at least 19.7 %.
_NEIGHBOUR_MAX_OWN_SCORE = 20.0
# One title-card seam is not a broken line: SVU's LivingAudio recordings run
# straight at 0.00 % but for a 31 s stretch at +3-5 % where the opening titles
# differ, 98.7-98.8 % of a 43-minute episode (2026-10-10). Two per cent is one
# such seam on a 21-minute one; the Family Guy data this was set on had none.
_CORROBORATED_MIN_STABLE_FRACTION = 98.0
_CORROBORATED_MIN_COVERAGE = 99.0

# Measured-sync rescue: the engine (describealign 2.3.0, pass 3) measures,
# every quarter second along the map it renders, where the recording matches
# the video best, bends the map where the recording's speed changes inside one
# of pass 2's lines, and reports how well the result holds. Broadcast recordings
# whose time compression varies by act fail every shape test above (Law & Order:
# SVU's AudioVault pack, 2026-10-13 to 16: trunk 13-64 %, sync_ok False) while
# their narration lands right; this path judges them by that measurement
# instead. Calibrated 2026-10-16 after pass 3: recordings named for their
# episode (Phineas and Ferb, SVU) measured 92.3-99.4 % of anchors within 40 ms,
# 0.02-1.81 % over 120 ms, and confirmed 39-77 % of the whole video; other
# episodes' recordings sharing only the opening theme confirmed 7.7-8.0 %.
_MEASURED_MIN_CONFIRMED_PCT = 30.0
_MEASURED_MIN_WITHIN_PCT = 90.0
_MEASURED_MAX_OVER_PCT = 2.0


def _measured_sync_holds(measured: Optional[dict]) -> bool:
    """Whether the engine's measurement clears the measured-sync rescue's timing
    bar. Its content checks (the donor names this episode, the aligned track is
    English) are separate. The probe for them and the gate both ask this one
    function, so they cannot disagree about when the path applies."""
    return (
        measured is not None
        and measured["confirmed_pct"] >= _MEASURED_MIN_CONFIRMED_PCT
        and measured["within_pct"] >= _MEASURED_MIN_WITHIN_PCT
        and measured["over_pct"] <= _MEASURED_MAX_OVER_PCT
    )


def _acceptance_decision(
    *,
    score: float,
    content_coverage: float,
    stable_fraction: float,
    median_rate: float,
    total_runtime: float,
    sync_ok: bool,
    min_score: float,
    piecewise_fraction: float = 0.0,
    title_corroborated: bool = False,
    primary_audio_english: bool = False,
    measured_sync: Optional[dict] = None,
    movie_corroborated: bool = False,
) -> tuple[bool, str, str]:
    """Decide whether an alignment is good enough to overwrite the original.

    Pure function (no I/O) so the acceptance matrix can be unit-tested
    directly. Returns ``(accepted, path, detail)`` where *path* is
    ``"similarity"`` / ``"drift-rescue"`` / ``"reject"`` and *detail* is a
    human-readable reason for the log.

    similarity is the sync gate: it measures how much of the AD release's
    embedded program audio matched the video, i.e. how confidently the
    description was placed in time. The rescue path NEVER accepts on
    structure alone — it requires a minimum of real matched anchors
    (*score* ≥ ``_RESCUE_MIN_SCORE``), a tight low-variance time-mapping
    (``stable_fraction`` high AND ``sync_ok``), and a rate that is either
    native (commercial-break-seam case) or a *bounded* known drift
    (PAL/NTSC). content_coverage is informational only — "few seam
    artifacts" says nothing about whether the narration lands on time.

    Two narrower paths follow, each for one measured cause:

    * ``mixed-rate-rescue`` — per-act broadcast time compression: the same
      score and runtime floors, with nearly all of the runtime in long
      straight segments within 2 % of native (*piecewise_fraction*), where a
      uniform trunk is not possible because the acts run at two speeds.
    * ``corroborated-rescue`` — similarity between describealaign's own 20 %
      mismatch line and the rescue floor over an almost perfect native-rate
      line, only when the donor names this episode (*title_corroborated*) and
      the aligned first audio track is English (*primary_audio_english*). A
      straight line proves the timing is uniform, not that the content is
      right; those two independent checks are what make it right.
    * ``steep-drift-rescue`` — the drift rescue's floors over a uniform rate
      past PAL/NTSC's band and within the engine's replace limit (more than
      6 % either way, up to +11.11 % or down to -9.09 %), with the corroborated
      rescue's two content checks and its coverage floor.
    * ``measured-sync`` — whatever the map's shape, the engine's own
      measurement (*measured_sync*, from :func:`aligner.sync_check`) clears
      :func:`_measured_sync_holds`, over the rescues' runtime floor and the
      corroborated rescue's coverage floor and two content checks. None (an
      engine before 2.3.0, or a measurement that cannot be read) never takes
      this path. For a film, *movie_corroborated* (the recording is named
      exactly for the film and its year) stands in for the episode title,
      on this path only: an episode's title is evidence the matcher never
      used, since it matched on numbers, but a film's title and year are
      what its recording was chosen by, so here the engine's measurement is
      the evidence and the exact name only rules out a sequel, a remake or
      a near name (Other Mommy, 2026-11-25: 29.6 % over one native-rate
      line, 39 % of the film confirmed, every anchor within 40 ms).
    """
    if score >= min_score:
        return True, "similarity", f"similarity {score:.1f}% ≥ {min_score:.0f}% (sync confident)"

    rate_ok = (
        abs(median_rate) <= _NATIVE_RATE_TOLERANCE
        or _DRIFT_RATE_MIN <= abs(median_rate) <= _DRIFT_RATE_MAX
    )
    rescue_ok = (
        sync_ok
        and stable_fraction >= _RESCUE_MIN_STABLE_FRACTION
        and score >= _RESCUE_MIN_SCORE
        and total_runtime >= _RESCUE_MIN_RUNTIME_SEC
        and rate_ok
    )
    if rescue_ok:
        return True, "drift-rescue", (
            f"similarity {score:.1f}% below {min_score:.0f}% but stable trunk "
            f"{stable_fraction:.1f}% at median rate {median_rate:.2f}% with a passing "
            f"sync-quality check — accepting consistent-drift alignment"
        )
    if (
        score >= _RESCUE_MIN_SCORE
        and sync_ok
        and stable_fraction >= _RESCUE_MIN_STABLE_FRACTION
        and total_runtime >= _RESCUE_MIN_RUNTIME_SEC
        and content_coverage >= _CORROBORATED_MIN_COVERAGE
        and _steep_band(median_rate)
        and title_corroborated
        and primary_audio_english
    ):
        return True, "steep-drift-rescue", (
            f"similarity {score:.1f}% below {min_score:.0f}% but stable trunk "
            f"{stable_fraction:.1f}% runs at a uniform {median_rate:.2f}%, past PAL/NTSC's "
            f"{_DRIFT_RATE_MIN:.0f}-{_DRIFT_RATE_MAX:.0f}% and within the engine's replace "
            f"limit; the donor names this episode and the aligned track is English — accepting"
        )
    if (
        score >= _RESCUE_MIN_SCORE
        and total_runtime >= _RESCUE_MIN_RUNTIME_SEC
        and piecewise_fraction >= _MIXED_RATE_MIN_FRACTION
        and content_coverage >= _MIXED_RATE_MIN_COVERAGE
    ):
        return True, "mixed-rate-rescue", (
            f"similarity {score:.1f}% below {min_score:.0f}% and the rate differs between "
            f"acts, but {piecewise_fraction:.1f}% of the runtime is long straight segments "
            f"within 2% of native — accepting per-act broadcast time compression"
        )
    if (
        score >= _CORROBORATED_MIN_SCORE
        and sync_ok
        and stable_fraction >= _CORROBORATED_MIN_STABLE_FRACTION
        and abs(median_rate) <= _NATIVE_RATE_TOLERANCE
        and content_coverage >= _CORROBORATED_MIN_COVERAGE
        and total_runtime >= _RESCUE_MIN_RUNTIME_SEC
        and title_corroborated
        and primary_audio_english
    ):
        return True, "corroborated-rescue", (
            f"similarity {score:.1f}% below {_RESCUE_MIN_SCORE:.0f}% but "
            f"{stable_fraction:.1f}% of the runtime is one native-rate line, the donor "
            f"names this episode and the aligned track is English — accepting"
        )
    if (
        _measured_sync_holds(measured_sync)
        and total_runtime >= _RESCUE_MIN_RUNTIME_SEC
        and content_coverage >= _CORROBORATED_MIN_COVERAGE
        and (title_corroborated or movie_corroborated)
        and primary_audio_english
    ):
        named = ("the donor names this episode" if title_corroborated
                 else "the recording is named for this film and year")
        return True, "measured-sync", (
            f"similarity {score:.1f}% below {min_score:.0f}%, but the engine measured "
            f"{measured_sync['confirmed_pct']:.0f}% of the video in sync "
            f"({measured_sync['within_pct']:.1f}% of its anchors within 40 ms, "
            f"{measured_sync['over_pct']:.2f}% over 120 ms); {named} "
            f"and the aligned track is English — accepting"
        )
    return False, "reject", (
        f"similarity {score:.1f}% (coverage {content_coverage:.1f}%, stable trunk "
        f"{stable_fraction:.1f}%, median rate {median_rate:.2f}%, sync_ok={sync_ok}) "
        f"— no trusted sync signal"
    )


# An accepted alignment whose unreplaced (no-narration) video adds up to at
# least this many seconds gets a note in the success notification. Below it
# the gaps are ordinary seams; above it the source is almost certainly a
# different cut and the listener should expect undescribed stretches.
_UNDESCRIBED_NOTE_MIN_SEC = 20.0
# Above this share of the runtime the picture is not "a different cut" — most
# of it simply has no description (a double episode aligned against one
# episode's AD, or the wrong episode). Such an alignment is REFUSED rather
# than published: the listener would get a file that goes silent for most of
# its length, which is worse than no description at all. Real different-cut
# sources sit far below it — the widest measured here is an unrated film
# against a theatrical recording at ~8%.
_UNDESCRIBED_MAJOR_FRACTION = 0.4
# The same refusal, tighter, for a double episode described from a recording
# filed under its first number only (see _one_recording_for_all): its length
# can pass with one part's description and padding, and leave the other part
# silent under 40% of the whole.
_WHOLE_DOUBLE_MAX_UNDESCRIBED = 0.2
# A rescue (an accept below the similarity floor) is judged where the
# description lands, so the picture it leaves alone gets two checks of its own.
# More than this share uncovered, and the donor must be corroborated (its name
# agrees with the episode's title, the aligned track is English): a straight
# line in the covered part proves a uniform mapping, not the right episode, and
# that much silence is what a wrong recording's partial match looks like too.
# A tenth is what the whole-map trunk used to allow (2026-10-11).
_RESCUE_UNCORROBORATED_MAX_UNCOVERED = 0.10
# And no single uncovered stretch may run longer than this share of the
# picture: an extra scene in a longer cut is minutes, never a tenth of the film,
# while a block of narration placed after such a gap could be that far off
# (roundtable thread 349, 2026-10-11). The two real joins: 4.3 % and 5.4 %.
_RESCUE_MAX_UNCOVERED_STRETCH = 0.10
# How many undescribed spans the note names before collapsing the rest.
_UNDESCRIBED_SPANS_SHOWN = 3


def _uncovered_stretches(report, runtime: float) -> list[tuple[float, float]]:
    """The stretches of a *runtime*-second picture no replaced segment covers.

    The complement of the replaced intervals (segments at a rate the engine
    replaces, :func:`aligner.engine_replaces_rate`), so a hole the
    engine left between two segments counts as much as an unreplaced segment
    or an uncovered end (roundtable thread 349, 2026-10-11); adjacent pieces
    merge into one stretch. ``(start, end)`` pairs in picture order.
    """
    metrics = _read_metrics(report) or {}
    covered = sorted(
        (float(seg["video_start_sec"]), float(seg["video_end_sec"]))
        for seg in metrics.get("segments", [])
        if engine_replaces_rate(seg.get("rate_pct", 0.0))
        and seg["video_end_sec"] > seg["video_start_sec"]
    )
    stretches: list[tuple[float, float]] = []
    cursor = 0.0
    for start, end in covered:
        if start > cursor + 1.0:
            stretches.append((cursor, start))
        cursor = max(cursor, end)
    if runtime > cursor + 1.0:
        stretches.append((cursor, runtime))
    return stretches


def _fmt_clock(seconds: float) -> str:
    """A position in the picture as ``m:ss``, or ``h:mm:ss`` past an hour."""
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _fmt_duration(seconds: float) -> str:
    """Whole seconds below two minutes, whole minutes above: "44 s", "23 min"."""
    if seconds < 120:
        return f"{seconds:.0f} s"
    return f"{seconds / 60:.0f} min"


def _fmt_spans(spans) -> str:
    """" at 0:50–1:34, 24:12–46:38": the longest few spans, in playback order."""
    spans = [s for s in spans if s[1] > s[0]]
    if not spans:
        return ""
    longest = sorted(spans, key=lambda s: s[1] - s[0], reverse=True)[:_UNDESCRIBED_SPANS_SHOWN]
    shown = ", ".join(f"{_fmt_clock(a)}–{_fmt_clock(b)}" for a, b in sorted(longest))
    more = len(spans) - len(longest)
    return f" at {shown}" + (f" and {more} shorter" if more else "")


def _undescribed_note(
    undescribed: float, dropped: float, spans=(), runtime: float = 0.0,
) -> Optional[str]:
    """Human-readable success note for picture left without narration, or None.

    Below the threshold the gaps are ordinary seams. Above it the note says
    how much and WHERE, so a listener can tell a recap the AD source omits
    ("44 s at 0:50–1:34") from a real hole. When most of the runtime is
    undescribed the wording changes: that is not a different cut, that is a
    description covering only part of the picture.
    """
    if undescribed < _UNDESCRIBED_NOTE_MIN_SEC:
        return None
    where = _fmt_spans(spans)
    if runtime > 0 and undescribed >= _UNDESCRIBED_MAJOR_FRACTION * runtime:
        note = (f"description covers only part of the picture: "
                f"{_fmt_duration(undescribed)} of {_fmt_duration(runtime)} "
                f"has no description{where}")
    else:
        note = (f"AD source is a different cut: {_fmt_duration(undescribed)} of the "
                f"picture has no description{where}")
    if dropped >= 2.0:
        note += f", {dropped:.0f} s of narration could not be placed"
    return note


# A joined multi-episode donor must come within this of the summed part
# durations, or the join is treated as failed.
_CONCAT_DURATION_TOLERANCE_SEC = 2.0


def _audio_duration(path: Path) -> float:
    """Container duration of *path* in seconds via ffprobe; 0.0 when unreadable."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=60, check=False,
        ).stdout.strip()
        return float(out) if out else 0.0
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0.0


# A video counts as cut short when its sound stops this much before the length
# its container states: whichever is larger, an absolute floor or a share of
# the runtime. Ordinary files differ from their stated length by a frame or two.
_TRUNCATION_MIN_SEC = 30.0
_TRUNCATION_FRACTION = 0.02
# Decoding a long film's sound to the end over NFS takes a minute or two.
_TRUNCATION_PROBE_TIMEOUT_SEC = 900


def _decoded_audio_seconds(path: Path) -> float:
    """How far *path*'s audio actually decodes, in seconds; 0.0 when unknown.

    The stream measured is the one aligned against (see
    ``reference_audio_stream``): on a dub-first copy, the English one.

    The container's stated duration can promise more than the file holds: an
    incomplete download keeps its header, so ffprobe reports the full length
    while the data stops early. Only decoding finds where it really ends.
    """
    try:
        proc = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "quiet", "-progress", "pipe:1",
             "-i", str(path), "-map", f"0:a:{reference_audio_stream(path) or 0}", "-f", "null", "-"],
            capture_output=True, text=True, timeout=_TRUNCATION_PROBE_TIMEOUT_SEC, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0.0
    reached = 0.0
    for line in proc.stdout.splitlines():
        key, _, value = line.partition("=")
        # ffmpeg's out_time_us and its misnamed out_time_ms both count microseconds.
        if key in ("out_time_us", "out_time_ms") and value.strip().isdigit():
            reached = max(reached, int(value) / 1_000_000)
    return reached


def _truncation(video_path: Path) -> Optional[str]:
    """Where *video_path*'s sound stops, when that is well short of its stated length.

    ``"its sound stops at 8:38 of 21:38"`` for Family Guy S23E06 (2026-10-01),
    an incomplete download; None for a whole file, or when either length
    cannot be read.
    """
    stated = _audio_duration(video_path)
    heard = _decoded_audio_seconds(video_path)
    if stated <= 0 or heard <= 0:
        return None
    if stated - heard <= max(_TRUNCATION_MIN_SEC, stated * _TRUNCATION_FRACTION):
        return None
    return f"its sound stops at {_fmt_clock(heard)} of {_fmt_clock(stated)}"


def _concat_audio(parts: list[Path], out: Path) -> Optional[Path]:
    """Join *parts* end to end into *out* with ffmpeg; None on failure.

    Stream-copies when the parts share a codec (lossless, instant) and falls
    back to a re-encode when they don't. Either result is checked against the
    summed part durations, so a silently truncated join cannot reach the
    aligner. An existing *out* of the right length is reused.
    """
    expected = sum(_audio_duration(p) for p in parts)
    if out.exists() and abs(_audio_duration(out) - expected) <= _CONCAT_DURATION_TOLERANCE_SEC:
        logger.info("Reusing %s, joined from %s.", out.name, " + ".join(str(p) for p in parts))
        return out
    out.parent.mkdir(parents=True, exist_ok=True)
    list_file = out.with_name(out.name + ".list")
    # ffmpeg's concat demuxer quotes with single quotes; a quote inside a
    # path ("The Serpent's Pass") is written as '\''.
    list_file.write_text(
        "".join("file '" + str(p).replace("'", "'\\''") + "'\n" for p in parts)
    )
    # Keep the audio extension on the temp name: ffmpeg picks the muxer from it.
    tmp = out.with_name(f".{out.stem}.part{out.suffix}")
    try:
        for codec_args in (["-c", "copy"], ["-c:a", "libmp3lame", "-q:a", "2"]):
            tmp.unlink(missing_ok=True)
            cmd = ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0",
                   "-i", str(list_file), *codec_args, str(tmp)]
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800, check=False)
            except (OSError, subprocess.TimeoutExpired) as exc:
                logger.error("ffmpeg could not join %s: %s", out.name, exc)
                return None
            got = _audio_duration(tmp) if tmp.exists() else 0.0
            if proc.returncode == 0 and abs(got - expected) <= _CONCAT_DURATION_TOLERANCE_SEC:
                tmp.replace(out)
                logger.info("Joined %d AD files into %s (%.0f s): %s.", len(parts), out.name,
                            expected, " + ".join(str(p) for p in parts))
                return out
            logger.warning(
                "Joining %s with %s gave %.0f s for an expected %.0f s%s",
                out.name, " ".join(codec_args), got, expected,
                f": {proc.stderr.strip()[-300:]}" if proc.stderr.strip() else "",
            )
        return None
    finally:
        tmp.unlink(missing_ok=True)
        list_file.unlink(missing_ok=True)


def _extra_source_multi_donor(
    source, cache_dir: Path, series_title: str, season: int,
    episodes: list[int], label: str,
) -> Optional[Path]:
    """One extra source's AD for a multi-episode video, joined, or None.

    Only each episode's FIRST candidate is taken: a join of one source's
    second choices is not obviously better than the next source's first, and
    every extra candidate costs a download. None when the source is missing
    any part — half a double episode is what this exists to prevent.
    """
    parts: list[Path] = []
    for ep in episodes:
        part = next(
            iter(source.episode_candidates(cache_dir, series_title, season, ep)), None
        )
        if part is None:
            logger.info(
                "Extra source has no E%02d — it cannot cover %s.", ep, label
            )
            return None
        parts.append(part)
    joined = cache_dir / "extra_multi" / _safe_dirname(series_title) / (
        f"s{season:02d}" + "".join(f"E{e:02d}" for e in episodes) + ".mp3"
    )
    return _concat_audio(parts, joined)


def _donor_digest(path: Path) -> str:
    """SHA-256 of a donor file's bytes."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _says_undescribed(audio_path: Path, label: str) -> bool:
    """True, and logged, when a recording's name says it has no description.

    Such a file is the plain soundtrack filling a gap in a pack; with nothing
    narrated it lines up almost perfectly (98 %, Family Guy S06E09 and S07E11,
    2026-10-01) and would be published as a description. It is skipped, not
    refused: it says nothing about whether the catalogue mislabelled the episode.
    """
    # The pack can say it instead of the file ("Season 9 not described/09 - 18
    # ... It's a Trap.mp3"), so the folders it was unpacked into count as well.
    if not (donor_says_undescribed(audio_path.name)
            or says_undescribed(audio_path.parent.name)
            or says_undescribed(audio_path.parent.parent.name)):
        return False
    logger.warning("%s: %s says it is not described — not using it.", label, audio_path)
    return True


def _already_tried(audio_path: Path, tried: set[str], label: str) -> bool:
    """True when *audio_path* is byte-identical to a donor already aligned for this video.

    The providers mirror one master: an extra source's This Is Us and Heartland
    files are the same bytes as AudioVault's, so after AudioVault's donor was
    refused the walk aligned the identical file again — the same verdict, and
    five to ten more minutes per refused episode (2026-09-26). An unreadable
    file is never skipped; the alignment reports that problem itself.
    """
    try:
        digest = _donor_digest(audio_path)
    except OSError:
        return False
    if digest in tried:
        logger.info(
            "%s: %s is identical to a donor already tried for this file — skipping.",
            label, audio_path.name,
        )
        return True
    tried.add(digest)
    return False


def _episode_donors(
    zip_path: Path, extract_dir: Path, episodes: list[int], label: str,
    episode_title: str = "", series_title: str = "", video_path: Optional[Path] = None,
) -> list[Path]:
    """The AD audio files one catalogue entry offers for *episodes*, best first.

    One episode: every option :func:`episode_donor_options` finds — a file
    titled as this episode ahead of the one its number picks, and a recording
    split into parts joined (see :func:`_whole_recording`). The caller aligns
    them in turn and the acceptance gate judges each.

    A multi-episode video (Sonarr's ``S02E12-E13``): every covered episode's
    file joined in order, so the whole picture is described. Nothing when any
    part is missing — publishing half a double episode is the failure this
    exists to prevent (Avatar S02E12-E13, 2026-09-16: E12's description alone
    left 23 minutes silent). A multi-episode file's parts have their own
    titles, so *episode_title* plays no part there.

    Joined files live beside the extract dir, not inside it: the ledger
    snaps a season's episode count from the extract dir's audio files, and
    an extra file there would keep the season from ever completing.
    """
    if len(episodes) == 1:
        donors: list[Path] = []
        for option in episode_donor_options(
            zip_path, extract_dir, episodes[0],
            episode_title=episode_title, series_title=series_title,
        ):
            donor = option[0] if len(option) == 1 else _whole_recording(
                option, extract_dir, video_path, label,
            )
            if donor is not None:
                donors.append(donor)
        if not donors:
            logger.warning(
                "E%02d not found in %s — cannot describe %s from this entry.",
                episodes[0], zip_path.name, label,
            )
        return donors
    parts: list[Path] = []
    for ep in episodes:
        part = extract_episode(zip_path, extract_dir, ep)
        if not part:
            whole = _one_recording_for_all(zip_path, extract_dir, episodes, video_path, label)
            if whole is not None:
                return [whole]
            logger.warning(
                "E%02d not found in %s — cannot describe %s from this entry.",
                ep, zip_path.name, label,
            )
            return []
        parts.append(part)
    joined = extract_dir.with_name(extract_dir.name + "_multi") / (
        "".join(f"E{e:02d}" for e in episodes) + ".mp3"
    )
    joined = _concat_audio(parts, joined)
    return [joined] if joined else []


# How much of a double-episode video's length a recording filed under its
# first number alone must run to stand for the whole of it.
_WHOLE_DOUBLE_MIN_RATIO = 0.85


def _one_recording_for_all(
    zip_path: Path, extract_dir: Path, episodes: list[int], video_path: Optional[Path],
    label: str,
) -> Optional[Path]:
    """The first episode's recording, when it alone runs the length of the
    whole double-episode video.

    A catalogue can file a one-hour finale once, under its first number, with
    nothing under the second (Friends S09E23 "The One in Barbados" and S10E17
    "The Last One", US New Description, 2026-10-05). That entry was passed
    over as unable to cover the episode, and another catalogue's halves, from
    a different cut, were refused. Offered only when the recording is near the
    video's length, so half a double episode still never stands for the whole
    (Avatar S02E12-E13); the acceptance and coverage gates judge it as any other.
    """
    first = extract_episode(zip_path, extract_dir, episodes[0])
    if first is None or video_path is None:
        return None
    video = _audio_duration(video_path)
    recording = _audio_duration(first)
    if video <= 0 or recording < _WHOLE_DOUBLE_MIN_RATIO * video:
        return None
    logger.info(
        "%s: %s runs %.0f s against the video's %.0f s, the whole double episode; "
        "offered alone.", label, first.name, recording, video,
    )
    return first


def _whole_recording(
    parts: tuple[Path, ...], extract_dir: Path, video_path: Optional[Path], label: str,
) -> Optional[Path]:
    """One recording's numbered parts joined, when the video is the whole of it.

    A double-length episode can be catalogued as its halves under one number:
    Family Guy S13E01 "The Simpsons Guy" (2026-10-01) is "… part 1" and "…
    part 2", and either half alone left 22 of its 44 minutes undescribed and
    was refused. A library that splits such an episode in two holds one half
    per file instead, so the join is used only when its length is nearer the
    video's than any single part's is; otherwise, or when a length cannot be
    read, the first part is offered alone.

    The joined file keeps the parts' shared name without the part number, so
    the title checks downstream still read the episode it describes.
    """
    # ffprobe's container duration reads a video as readily as an audio file.
    video = _audio_duration(video_path) if video_path is not None else 0.0
    durations = [_audio_duration(p) for p in parts]
    if video <= 0 or not all(d > 0 for d in durations):
        logger.info("%s: could not measure %s against its parts; trying the first part alone.",
                    label, video_path.name if video_path else "the video")
        return parts[0]
    whole = sum(durations)
    if abs(whole - video) >= min(abs(d - video) for d in durations):
        logger.info(
            "%s: the video (%.0f s) is the length of one part, not of all %d (%.0f s); "
            "trying %s alone.", label, video, len(parts), whole, parts[0].name,
        )
        return parts[0]
    joined = extract_dir.with_name(extract_dir.name + "_parts") / (
        whole_recording_stem(parts) + ".mp3"
    )
    return _concat_audio(list(parts), joined)


_BACKUP_SUBDIR = ".describarr_backup"


# Mode for the sibling backup directory and lock file describarr creates inside a
# library folder: owner+group writable, setgid so new entries inherit the media group.
_LIBRARY_DIR_MODE = 0o2775
_LIBRARY_FILE_MODE = 0o664


def _match_ownership(path: Path, reference: os.stat_result, mode: Optional[int] = None) -> None:
    """Give *path* the owner/group of *reference* and *mode* (default: the
    reference's permission bits). Best-effort: describarr runs as root in its
    container, so every file it published used to come out root-owned, and a
    root-owned 755 folder or file later blocks the arr apps (uid 1000) from
    replacing it on an upgrade ("Failed to import movie", 2026-09-15). When
    not running as root the chown may be refused; that is logged and ignored
    because the file is then already owned by the right user."""
    try:
        os.chmod(path, mode if mode is not None else stat.S_IMODE(reference.st_mode))
    except OSError as exc:
        logger.debug("chmod %s failed: %s", path, exc)
    try:
        os.chown(path, reference.st_uid, reference.st_gid)
    except OSError as exc:
        logger.debug("chown %s to %d:%d failed: %s", path, reference.st_uid, reference.st_gid, exc)


def _prune_old_backups(backup_dir: Path, retention_days: int) -> None:
    """Delete ``*.bak`` files in *backup_dir* older than *retention_days*.

    Age is read from the ``<name>.<epoch>.bak`` timestamp embedded in the
    filename, NOT from ``st_mtime``. A backup is a hardlink, so it shares the
    *original* file's mtime — which for a library file is usually far older
    than the retention window. Pruning by mtime would therefore delete every
    backup the instant it was created. Names without a parseable timestamp are
    left untouched. retention_days ≤ 0 keeps backups indefinitely.
    """
    if retention_days <= 0 or not backup_dir.is_dir():
        return
    cutoff = time.time() - retention_days * 86400
    for p in backup_dir.glob("*.bak"):
        try:
            ts = int(p.name.rsplit(".", 2)[-2])
        except (ValueError, IndexError):
            continue  # unparseable name — don't touch it
        if ts < cutoff:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                continue


def _backup_original(
    video_path: Path, backup_dir: Optional[Path], retention_days: int,
    registry_path: Optional[Path] = None,
) -> Optional[Path]:
    """Hardlink *video_path* aside before it's overwritten, returning the
    backup path (or None if no backup could be made).

    A hardlink is instant and consumes no extra space until the original
    content has no other links, so this is cheap insurance against a
    mis-accepted alignment clobbering a good file. The backup is best-effort:
    a failure logs and returns None rather than blocking the core
    align-and-publish flow.

    backup_dir=None ⇒ a sibling ``.describarr_backup`` dir, always on the
    same filesystem as the video so the hardlink can't fail EXDEV. A
    configured backup_dir collects every backup in one place but must be on
    the same filesystem as the media; if it isn't, we fall back to the
    sibling dir.
    """
    ts = int(time.time())
    if backup_dir is not None:
        # Short hash of the full source path so two identically-named files
        # from different folders can't collide in the shared backup dir.
        digest = hashlib.md5(str(video_path).encode()).hexdigest()[:8]
        target_dir = backup_dir
        backup_name = f"{digest}.{video_path.name}.{ts}.bak"
    else:
        target_dir = video_path.parent / _BACKUP_SUBDIR
        backup_name = f"{video_path.name}.{ts}.bak"

    def _link_into(d: Path, name: str) -> Path:
        d.mkdir(parents=True, exist_ok=True)
        _match_ownership(d, video_path.parent.stat(), mode=_LIBRARY_DIR_MODE)
        dst = d / name
        os.link(video_path, dst)
        return dst

    try:
        backup_path = _link_into(target_dir, backup_name)
    except OSError as exc:
        # Most likely EXDEV: configured backup_dir is on a different
        # filesystem than the media. Fall back to the sibling dir, which is
        # guaranteed same-fs.
        if backup_dir is None:
            logger.error("Could not back up %s before overwrite: %s", video_path, exc)
            return None
        logger.warning(
            "Backup hardlink into %s failed (%s); falling back to a sibling dir.",
            target_dir, exc,
        )
        target_dir = video_path.parent / _BACKUP_SUBDIR
        backup_name = f"{video_path.name}.{ts}.bak"
        try:
            backup_path = _link_into(target_dir, backup_name)
        except OSError as exc2:
            logger.error("Could not back up %s before overwrite: %s", video_path, exc2)
            return None

    if registry_path is not None:
        _register_backup_dir(registry_path, target_dir)
    _prune_old_backups(target_dir, retention_days)
    return backup_path


def _register_backup_dir(registry_path: Path, backup_dir: Path) -> None:
    """Record *backup_dir* in a JSON registry so the nightly sweep can prune
    backups in folders no future publish will revisit (sibling
    ``.describarr_backup`` dirs are scattered across the library). Best-effort:
    never blocks a publish."""
    try:
        dirs: list = []
        if registry_path.exists():
            loaded = json.loads(registry_path.read_text())
            if isinstance(loaded, list):
                dirs = loaded
        s = str(backup_dir)
        if s not in dirs:
            dirs.append(s)
            _atomic_write_json(registry_path, dirs)
    except (OSError, json.JSONDecodeError):
        pass


def prune_registered_backups(cache_dir: Path, retention_days: int) -> None:
    """Prune aged backups in every registered backup dir, then drop dead
    entries from the registry.

    Run from the midnight loop so backups in a finished show's folder expire
    on schedule even though no later publish revisits that folder. Without
    this, sibling ``.describarr_backup`` dirs only get pruned when the same
    folder gets another publish — so a wrapped-up season's backups would
    linger past the retention window forever.
    """
    registry_path = cache_dir / "backup_dirs.json"
    if not registry_path.exists():
        return
    try:
        dirs = json.loads(registry_path.read_text())
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(dirs, list):
        return
    live: list[str] = []
    for d in dirs:
        p = Path(d)
        if not p.is_dir():
            continue  # folder gone — drop the registry entry
        _prune_old_backups(p, retention_days)
        if any(p.glob("*.bak")):
            live.append(d)  # keep only entries that still hold backups
    if live != dirs:
        _atomic_write_json(registry_path, live)


# Orphaned alignment scratch older than this has no live run behind it: the
# worker aligns one file at a time and the subprocess hard-times-out at 1h, so
# 2h is a safe floor that can never race an in-progress run.
_SCRATCH_ORPHAN_AGE_SEC = 7200


def prune_output_scratch(cache_dir: Path) -> None:
    """Delete orphaned alignment scratch under ``<cache>/output``: ``run-*``
    dirs and stray ``ad_*`` / ``.tmp.*`` files left behind when an alignment
    died mid-flight (e.g. a container restart at Watchtower's 04:00 pull).

    The happy path cleans its own run dir on completion; this sweeps what
    crashes leave. Called from the midnight loop.
    """
    output_dir = cache_dir / "output"
    if not output_dir.is_dir():
        return
    cutoff = time.time() - _SCRATCH_ORPHAN_AGE_SEC
    removed = 0
    for p in output_dir.iterdir():
        try:
            if p.stat().st_mtime >= cutoff:
                continue
        except OSError:
            continue
        if p.is_dir() and p.name.startswith("run-"):
            shutil.rmtree(p, ignore_errors=True)
            removed += 1
        elif p.is_file() and (p.name.startswith("ad_") or p.name.startswith(".tmp.")):
            p.unlink(missing_ok=True)
            removed += 1
    if removed:
        logger.info("Pruned %d orphaned output-scratch item(s).", removed)


def _log_decision(
    config: Config,
    title: str,
    outcome: str,
    detail: str,
    *,
    score: Optional[float] = None,
    coverage: Optional[float] = None,
    stable_fraction: Optional[float] = None,
    median_rate: Optional[float] = None,
    runtime: Optional[float] = None,
    path: Optional[str] = None,
    undescribed: Optional[float] = None,
    dropped: Optional[float] = None,
    described_trunk: Optional[float] = None,
    described_rate: Optional[float] = None,
    context: Optional[dict] = None,
) -> None:
    """Record one decision in the audit log. Best-effort: a logging failure
    must never break the alignment path.

    ``stable_fraction`` and ``median_rate`` are the whole map's;
    ``described_trunk`` and ``described_rate`` are the replaced segments', the
    figures the rescue gate judged, so an audit can see which measure decided.
    *context* adds what was tried and what the gate read (see
    ``_align_and_keep``); the ring keeps it too, the history keeps it for good.
    """
    try:
        DecisionLog(
            config.cache_dir / "decisions.json", config.history_size,
            history_dir=history_dir(config.cache_dir),
        ).append({
            "title": title,
            "outcome": outcome,
            "detail": detail,
            "score": score,
            "coverage": coverage,
            "stable_fraction": stable_fraction,
            "median_rate": median_rate,
            "runtime": runtime,
            "path": path,
            "undescribed": undescribed,
            "dropped": dropped,
            "described_trunk": described_trunk,
            "described_rate": described_rate,
            **(context or {}),
        })
    except Exception:
        logger.debug("Decision-log write failed.", exc_info=True)


def _corroboration_probed(score: float, needed: bool) -> bool:
    """Whether :func:`_corroboration` looks at all: in the corroborated
    rescue's score band, or when a rescue leaving much uncovered needs it."""
    return needed or _CORROBORATED_MIN_SCORE <= score < _RESCUE_MIN_SCORE


def _cache_relative(path: Path, cache_dir: Path) -> str:
    """*path* as the history names a recording: inside the cache, relative to
    it, which shows the source's own folder and the file; otherwise whole."""
    try:
        return str(Path(path).relative_to(cache_dir))
    except ValueError:
        return str(path)


def _corroboration(
    video_path: Path, audio_path: Path, episode_title: str, score: float,
    series_title: str = "", aligned_english: Optional[bool] = None,
    needed: bool = False, movie_title: str = "", movie_year: str = "",
) -> tuple[bool, bool]:
    """Title and language evidence for the corroborated rescue.

    Returns ``(title_corroborated, primary_audio_english)``. Probed only when
    the score falls in the band that rescue covers, or when *needed* (a rescue
    that leaves more than a tenth of the picture uncovered, a line past
    PAL/NTSC's band that only the steep-drift rescue can take, or a recording
    the engine measured in sync that only the measured-sync rescue can take),
    so ordinary alignments pay for no extra ffprobe; logged so the decision can
    be audited.
    The donor's name must give the episode's title EXACTLY; *series_title*
    only lets a name that repeats the show's own ("Family Guy - Baking Bad")
    be read by the rest. Sonarr titles a two-parter's episodes "(1)" and "(2)",
    and a recording joined from its halves is named as the whole, so a part-1
    title also agrees with the title less its marker.
    For a film (*movie_title*), the first answer is instead whether the
    donor is named exactly for the film and its year (:func:`donor_names_movie`).
    """
    if not _corroboration_probed(score, needed):
        return False, False
    if movie_title:
        agree = donor_names_movie(movie_title, movie_year, audio_path.name)
        what = f"film {movie_title!r} ({movie_year})"
        readings = [audio_path.name]
    else:
        readings = donor_title_readings(audio_path.name, series_title)
        agree = donor_names_episode(episode_title, audio_path.name, series_title=series_title)
        if agree is not True:
            whole, part = _title_less_part(episode_title)
            if part == 1:
                agree = donor_names_episode(whole, audio_path.name, series_title=series_title)
        what = f"episode title {episode_title!r}"
    # The run's own answer when there is one: a second probe could disagree
    # with the one that chose the track (an NFS blip), and grant the rescue to
    # an alignment made against a dub.
    if not agree:
        english = False
    elif aligned_english is not None:
        english = aligned_english
    else:
        english = primary_audio_is_english(video_path)
    logger.info(
        "Corroboration for %s: %s vs donor read as %s → %s; "
        "first audio track English: %s",
        video_path.name, what, " / ".join(repr(r) for r in readings) or "''",
        agree, english,
    )
    return agree is True, english


def _align_with_room(
    config: Config,
    video_path: Path,
    audio_path: Path,
    tmp_output_dir: Path,
    alignment_dir: Path,
    *,
    entry_title: str,
    context: dict,
) -> tuple[Optional[AlignResult], Optional[str]]:
    """Align *audio_path* to *video_path*, and again if the machine stops the run for memory.

    A run killed by a signal that the container's own OOM-kill count did not
    count was stopped from outside the container. Forrest Gump (2026-11-01)
    was killed twice that way by the host's memory watchdog
    while a build loop on the same host held 2-4 GB, and each kill was
    reported as the film failing. Such a kill says nothing about the file or
    the recording, so the same recording is aligned again, up to
    ``_HOST_KILL_RETRIES`` times, each time once the machine has kept enough
    memory free for a while (:func:`host_memory.wait_for_room`). The
    candidate walk keeps its place: recordings it already refused are not run
    a second time.

    Returns ``(result, stopped_for_memory)``: the last run's result, and None
    unless that run was stopped from outside too, when it is the phrase the
    failure reason carries.
    """
    retries = 0
    while True:
        oom_before = oom_kills()
        result = align(video_path, audio_path, tmp_output_dir, alignment_dir, config.stretch_audio,
                       ad_default=config.ad_default)
        if result is not None and result.output is not None:
            return result, None
        returncode = result.returncode if result is not None else None
        if not stopped_from_outside(returncode, oom_before, oom_kills()):
            return result, None
        if retries >= _HOST_KILL_RETRIES:
            return result, (
                f"the server stopped it {retries + 1} times for lack of memory; "
                "ask for it again when the server is quieter"
            )

        # Wait for the memory to come back, then run the same recording again.
        retries += 1
        runtime = _audio_duration(video_path)
        need = config.memory_reserve_mb + engine_need_mb(runtime)
        detail = (
            f"stopped from outside the container while the server was short of memory "
            f"(describealaign exit {returncode}; the container's own memory limit was "
            f"not reached); this recording runs again once {need} MB is free "
            f"({retries} of {_HOST_KILL_RETRIES})"
        )
        logger.warning("%s: %s", video_path.name, detail)
        _log_decision(config, entry_title, "interrupted", detail, context=context)
        if not wait_for_room(need, label=video_path.name):
            return result, (
                f"the server stopped it for lack of memory and did not free {need} MB "
                f"within {round(MAX_WAIT_SECONDS / 3600)} hours; ask for it again later"
            )


def _align_and_keep(
    config: Config,
    video_path: Path,
    audio_path: Path,
    label: Optional[str] = None,
    episode_title: str = "",
    series_title: str = "",
    max_undescribed_fraction: float = _UNDESCRIBED_MAJOR_FRACTION,
    source: str = "",
    movie_title: str = "",
    movie_year: str = "",
) -> tuple[bool, Optional[str]]:
    """Run alignment and either keep or discard the combined output.

    *episode_title* (episodes only) is compared with the title in the donor's
    filename for the corroborated rescue; empty means no title evidence.
    *series_title* lets that comparison read past the show's own name in front
    of the donor's title. *movie_title* and *movie_year* (films only) are
    compared with the donor's name the same way, for the measured-sync rescue.

    Returns ``(published, reason)``. On success *reason* is None or an
    informational note (see :func:`_undescribed_note` and
    :func:`interleave.late_note`); on failure it is a
    human-readable cause (the engine's mismatch diagnosis or the rescue-gate
    rejection detail) for the operator notification. Every attempt is
    recorded in the decision log so the accept/reject judgment is auditable.
    """
    alignment_dir = config.cache_dir / "alignments"
    tmp_output_dir = config.cache_dir / "output"
    entry_title = label or video_path.name
    # What every decision below records about this attempt, so the history can
    # say which recording was tried on which file, from where, without the log.
    context = {
        "video": str(video_path),
        "donor": _cache_relative(audio_path, config.cache_dir),
        "source": source or None,
        "engine": engine_version(),
        "episode_title": episode_title or None,
        "min_score": config.min_score,
    }

    # Refuse the stretch-video path (config.stretch_audio is False) for an
    # in-place library replacement unless Matt has explicitly opted into the
    # "I know this can break hardware playback" mode. The setts bitstream
    # filter rewrites PTS/DTS on a stream-copied video, which is structurally
    # valid but breaks HRD assumptions in some hardware decoders (Apple TV,
    # webOS, etc.). Stretching the audio is the safe path.
    if not config.stretch_audio and not config.allow_video_retime:
        logger.error(
            "Refusing to use the stretch-video setts path for in-place "
            "replacement of %s. Set DESCRIBARR_STRETCH_AUDIO=true (recommended) "
            "or DESCRIBARR_ALLOW_VIDEO_RETIME=true to override.",
            video_path,
        )
        reason = ("stretch-video path disabled; set DESCRIBARR_STRETCH_AUDIO=true "
                  "or DESCRIBARR_ALLOW_VIDEO_RETIME=true")
        _log_decision(config, entry_title, "error", reason, context=context)
        return False, reason

    # Snapshot the source fingerprint BEFORE alignment, not after. Alignment
    # commonly runs 1–30 minutes; if Sonarr/Radarr upgrades the file during
    # that window, the previous check (captured inside _publish_in_place,
    # which is reached after align() returns) saw the already-upgraded file
    # and silently overwrote it with our stale-source alignment.
    try:
        pre_fp = _file_fingerprint(video_path)
    except FileNotFoundError:
        logger.error("Source video vanished before alignment could start: %s", video_path)
        _log_decision(config, entry_title, "error", "source file vanished before alignment",
                      context=context)
        return False, "source file vanished before alignment"

    result, stopped_for_memory = _align_with_room(
        config, video_path, audio_path, tmp_output_dir, alignment_dir,
        entry_title=entry_title, context=context,
    )
    if result is None or result.output is None:
        reason = (result.failure_reason if result is not None else None) \
            or EngineFailure("alignment produced no validated output")
        if stopped_for_memory:
            reason = EngineFailure(f"{reason}: {stopped_for_memory}")
        logger.error("Alignment produced no validated output file: %s", reason)
        _log_decision(config, entry_title, "failed", reason, context={
            **context, "diagnostic": getattr(result, "diagnostic", None),
        })
        if stopped_for_memory:
            raise AlignmentResourceKill(
                f"{reason}; further recordings for this file would wait the same way"
            )
        if result is not None and result.returncode is not None and result.returncode < 0:
            raise AlignmentResourceKill(
                f"{reason} — killed by signal, likely the container memory cap; "
                "further candidates for this file would die the same way"
            )
        # Checked after the failure rather than before, because an alignment
        # takes minutes and an arr upgrade can replace the file inside that
        # window — the pre-flight fingerprint above cannot see it.
        if not video_path.exists():
            raise SourceVanished(
                "source video was replaced while the alignment was running "
                "(likely a Sonarr/Radarr upgrade); the replacement's own "
                "import will trigger a fresh run"
            )
        # A combined file that fails validation can be the video's fault: one
        # whose sound stops early yields an output that short, whatever the
        # recording. Measured only after such a failure, so a file that aligns
        # cleanly pays nothing for the check.
        if reason == OUTPUT_VALIDATION_FAILED:
            cut = _truncation(video_path)
            if cut:
                raise SourceTruncated(
                    f"this copy is cut short ({cut}), so no description can line up "
                    "with it; a fresh download should fix it"
                )
        return False, reason

    combined = result.output
    report = result.report
    score = parse_score(report)
    cscore = content_score(report)
    median_rate, stable_fraction, total_runtime = slope_stability(report)
    # The gate judges uniformity where the description lands: the picture the
    # recording never covers keeps its own soundtrack and is weighed below, by
    # the undescribed gate. The whole-map figures stay in the log and the
    # decision record so an audit can see both.
    described_rate, described_trunk, described_runtime = slope_stability(
        report, described_only=True,
    )
    piecewise = piecewise_rate_fraction(report)

    # Always log every metric so acceptance decisions are auditable.
    logger.info(
        "Metrics for %s: similarity=%.1f%% coverage=%.1f%% "
        "slope_stability=%.1f%% median_rate=%.2f%% runtime=%.0fs piecewise=%.1f%% "
        "described_trunk=%.1f%% at %.2f%% over %.0fs",
        video_path.name, score, cscore, stable_fraction, median_rate, total_runtime, piecewise,
        described_trunk, described_rate, described_runtime,
    )
    # Coverage is a separate question from sync. similarity says the narration
    # lands at the right TIME; it says nothing about how much of the picture
    # carries narration at all, because it is measured only over the part the
    # donor covers. Avatar S02E12-E13 (2026-09-16) scored 72% — the half it
    # described was perfect — while the other 23 minutes played silent. Any
    # cause of that shape (a donor covering one episode of two, half a film,
    # a truncated recording) is caught here, after the sync gate.
    undescribed, dropped = undescribed_seconds(report)
    spans = undescribed_spans(report)
    # The segments alone hide a recording that runs out early: the rest of the
    # picture lies outside every one of them, where nothing above counts it
    # (Family Guy S09E01 and S09E07, Gossip Girl S06E10: half the episode
    # undescribed and published, 2026-10-01). With the video's real length the
    # refusal below weighs everything no placed recording covers; it can only
    # ever be stricter than the segment count. Without it, as before.
    picture = _audio_duration(video_path)
    if picture > 0:
        picture = max(picture, total_runtime)
        ends = uncovered_ends(report, picture)
        undescribed += sum(end - start for start, end in ends)
        spans = sorted(spans + ends)
        unreached = max(undescribed, picture - described_seconds(report))
        runtime = picture
    else:
        # The length could not be read; the map's own extent says the picture
        # is at least that long, and a hole between segments counts in it.
        runtime = max(total_runtime, segment_extent(report))
        unreached = max(undescribed, runtime - described_seconds(report))
    note = _undescribed_note(undescribed, dropped, spans, runtime)

    # The guard below caps any one uncovered stretch at a tenth of the picture
    # and, past a tenth uncovered in all, wants the donor's name and language to
    # vouch for a rescue; the probe runs only where it could matter.
    stretches = _uncovered_stretches(report, runtime)
    longest = max(stretches, key=lambda span: span[1] - span[0], default=None)
    stretch_too_long = (
        longest is not None and longest[1] - longest[0] > _RESCUE_MAX_UNCOVERED_STRETCH * runtime
    )
    corroboration_needed = (
        score < config.min_score and runtime > 0 and not stretch_too_long
        and unreached > _RESCUE_UNCORROBORATED_MAX_UNCOVERED * runtime
    )
    # A line past PAL/NTSC's band is rescued only on the donor's name and
    # language (see _acceptance_decision), so they are read for it whatever
    # the score; kept apart from the flag above, which a long stretch clears.
    steep_band = score < config.min_score and _steep_band(described_rate)
    # The engine's own sync measurement (describealign >= 2.3.0); a recording it
    # measures in sync is rescued only on the donor's name and language, so they
    # are read for it too.
    measured = sync_check(report)
    measured_band = score < config.min_score and _measured_sync_holds(measured)
    names_item, primary_english = _corroboration(
        video_path, audio_path, episode_title, score, series_title,
        aligned_english=result.aligned_english,
        needed=corroboration_needed or steep_band or measured_band,
        movie_title=movie_title, movie_year=movie_year,
    )
    # An episode's title opens every rescue that asks for it and vouches for a
    # recording that leaves more than a tenth uncovered; a film's exact name opens
    # the measured-sync rescue only, and never the uncovered allowance below: in a
    # film that much undescribed is a different cut (Big, 2026-10-25: the extended
    # cut against the theatrical recording, 31 of 130 minutes with no narration).
    title_corroborated = names_item and not movie_title
    movie_corroborated = names_item and bool(movie_title)

    # similarity is describealaign's match-confidence metric: the fraction of
    # the AD release's embedded program audio that aligned against the video.
    # High similarity means the description lands at the right time, so it is
    # the sync gate and is the only signal trusted on its own. The rescue path
    # (see _acceptance_decision) only covers similarity depressed by a *known*
    # cause — commercial-break seams on a native-rate source, or the pitch
    # shift on a PAL/NTSC rate-converted source — and demands a tight,
    # low-variance, bounded-rate time-mapping. Bare content-coverage acceptance
    # was removed: "few seam artifacts" says nothing about whether the
    # narration is on time, which is the entire point of the alignment.
    sync_ok, sync_reason = sync_quality(report)
    described_sync_ok, _ = sync_quality(report, described_only=True)
    accepted, accept_path, decision_detail = _acceptance_decision(
        score=score,
        content_coverage=cscore,
        stable_fraction=described_trunk,
        median_rate=described_rate,
        total_runtime=described_runtime,
        sync_ok=described_sync_ok,
        min_score=config.min_score,
        piecewise_fraction=piecewise,
        title_corroborated=title_corroborated,
        primary_audio_english=primary_english,
        measured_sync=measured,
        movie_corroborated=movie_corroborated,
    )
    # What the gate read, for the history. None where it never asked: the
    # corroboration probe runs only in its score band, when a rescue needs it,
    # or for a steep-rate line, and the track's language is looked at only once
    # the title agrees.
    probed = _corroboration_probed(score, corroboration_needed or steep_band or measured_band)
    gate = {
        "piecewise": piecewise,
        "sync_ok": described_sync_ok,
        "described_runtime": described_runtime,
        "title_corroborated": title_corroborated if probed and not movie_title else None,
        "movie_corroborated": movie_corroborated if probed and movie_title else None,
        "english_track": primary_english if probed and names_item else None,
        "uncovered": unreached,
        "longest_gap": (longest[1] - longest[0]) if longest is not None else 0.0,
        # The engine's measurement of the map it rendered (None before 2.3.0, or
        # unreadable); "passthrough" says it was the recording muxed untouched.
        "sync_confirmed": measured["confirmed_pct"] if measured else None,
        "sync_within": measured["within_pct"] if measured else None,
        "sync_over": measured["over_pct"] if measured else None,
        "sync_anchored": measured["anchored_pct"] if measured else None,
        "passthrough": measured["passthrough"] if measured else None,
        "refined_bent": measured["bent"] if measured else None,
        "refined_max_ms": measured["max_correction_ms"] if measured else None,
        # Seconds the description track is stored behind the picture in the
        # published file (see interleave.py). A fraction of a second is in
        # step; more means the rebuild could not be done and a streaming
        # player may stall. None when it was not measured: an MP4, or a
        # recording that was refused, whose file is never read for it.
        "description_lag": None,
    }
    # With the length unread the picture is at least the map's extent, so the
    # line is drawn there too (a note is not required: holes make none).
    if accepted and runtime > 0 and unreached >= max_undescribed_fraction * runtime:
        accepted, decision_detail = False, (
            _undescribed_note(unreached, dropped, stretches, runtime)
            or f"{_fmt_duration(unreached)} of {_fmt_duration(runtime)} has no description"
        )
    # A rescue is judged where the description lands; the picture it leaves
    # alone is bounded here (see _RESCUE_MAX_UNCOVERED_STRETCH and
    # _RESCUE_UNCORROBORATED_MAX_UNCOVERED). The similarity path is as before.
    if accepted and accept_path != "similarity" and runtime > 0:
        if stretch_too_long:
            accepted, decision_detail = False, (
                f"{_fmt_duration(longest[1] - longest[0])} of the picture at "
                f"{_fmt_clock(longest[0])}–{_fmt_clock(longest[1])} has no recording, more than "
                f"a tenth of it; the recording may be placed that far off after such a gap"
            )
        elif unreached > _RESCUE_UNCORROBORATED_MAX_UNCOVERED * runtime and movie_title:
            accepted, decision_detail = False, (
                f"{_fmt_duration(unreached)} of {_fmt_duration(runtime)} has no description, "
                f"more than a tenth of the film; that much usually means the recording is of "
                f"another cut"
            )
        elif unreached > _RESCUE_UNCORROBORATED_MAX_UNCOVERED * runtime \
                and not (title_corroborated and primary_english):
            accepted, decision_detail = False, (
                f"{_fmt_duration(unreached)} of {_fmt_duration(runtime)} has no description and "
                f"the donor is not corroborated (names the episode: {title_corroborated}, "
                f"English track: {primary_english})"
            )
    if not accepted:
        logger.warning("Discarding %s — %s", video_path.name, decision_detail)
        _cleanup_combined(combined)
        _log_decision(
            config, entry_title, "rejected", decision_detail,
            score=score, coverage=cscore, stable_fraction=stable_fraction,
            median_rate=median_rate, runtime=total_runtime, path=accept_path,
            described_trunk=described_trunk, described_rate=described_rate,
            context={**context, **gate},
        )
        return False, _Scored(decision_detail, score)
    logger.info("Accepting %s via %s path — %s", video_path.name, accept_path, decision_detail)
    # Only now, for a file that is going to be published: the read is a pass
    # over the whole file, and the rebuild writes a second copy of it.
    description_lag = store_description_beside_picture(result)
    gate["description_lag"] = None if description_lag is None else round(description_lag, 2)
    stored_late = interleave.late_note(description_lag)
    if stored_late:
        note = f"{note}; {stored_late}" if note else stored_late
    if note:
        logger.warning("%s: %s", video_path.name, note)
    else:
        logger.info(
            "Unreplaced spans for %s: %.1fs of video without narration, %.1fs of narration unplaced",
            video_path.name, undescribed, dropped,
        )

    try:
        _publish_in_place(
            combined, video_path, expected_fp=pre_fp,
            backup_originals=config.backup_originals,
            backup_dir=config.backup_dir,
            backup_retention_days=config.backup_retention_days,
            backup_registry=config.cache_dir / "backup_dirs.json",
        )
    finally:
        # Whether publish succeeded or failed, the run dir is no longer needed.
        # Cleaning it here keeps the per-run isolation tidy and prevents a
        # ~1-2 GB orphan sitting in the cache forever.
        _cleanup_combined(combined)

    # Jellyfin cannot see this write for itself; tell it now, not at its next scan.
    notify.tell_jellyfin_file_changed(str(video_path))

    # The rescue path already required sync_ok, so this only fires on the
    # high-similarity path — where a wobbly rate is unusual but worth flagging.
    if accept_path == "similarity" and not sync_ok:
        logger.warning(
            "SYNC QUALITY WARNING for %s — high similarity but %s",
            video_path, sync_reason,
        )

    logger.info(
        "Success: replaced %s (similarity=%.1f%%, stable trunk=%.1f%%)",
        video_path, score, stable_fraction,
    )
    _log_decision(
        config, entry_title, "described", decision_detail,
        score=score, coverage=cscore, stable_fraction=stable_fraction,
        undescribed=undescribed, dropped=dropped,
        median_rate=median_rate, runtime=total_runtime, path=accept_path,
            described_trunk=described_trunk, described_rate=described_rate,
            context={**context, **gate},
    )
    return True, note


def _cleanup_combined(combined: Path) -> None:
    """Delete the combined output AND its per-run scratch dir (if any).

    `aligner.run` writes into ``<cache>/output/run-<uuid>/ad_<stem><ext>``.
    Removing just the file leaves an empty ``run-<uuid>`` dir behind on
    every run — over time that's noise the prune job doesn't touch.
    """
    if not combined.exists():
        return
    parent = combined.parent
    combined.unlink(missing_ok=True)
    if parent.name.startswith("run-"):
        shutil.rmtree(parent, ignore_errors=True)


def _file_fingerprint(path: Path) -> tuple[int, int, int]:
    """Stable identity tuple for *path* before/after an alignment.

    ``(st_ino, st_size, st_mtime_ns)`` rejects "Sonarr replaced the file
    while we were aligning" without depending on hashing megabytes of data.
    A normal in-place upgrade by Sonarr/Radarr breaks at least one of the
    three; our own atomic replace breaks all three deliberately.
    """
    st = path.stat()
    return (st.st_ino, st.st_size, st.st_mtime_ns)


def _publish_in_place(
    combined: Path,
    video_path: Path,
    expected_fp: Optional[tuple[int, int, int]] = None,
    *,
    backup_originals: bool = False,
    backup_dir: Optional[Path] = None,
    backup_retention_days: int = 14,
    backup_registry: Optional[Path] = None,
) -> None:
    """
    Atomically replace *video_path* with the contents of *combined*.

    *expected_fp* is the fingerprint captured BEFORE alignment started
    (in `_align_and_keep`). It's compared under the lock against the
    current on-disk fingerprint; mismatch means Sonarr/Radarr replaced
    the file during the alignment window and we must refuse to publish.
    If the caller didn't provide one (legacy/test code), we fall back to
    a fingerprint taken at entry — but that only catches changes within
    the publish lock window, not changes during the (much longer)
    alignment subprocess.

    Hardening:
      * fcntl.LOCK_EX on a sibling ``.<name>.admerge.lock`` serialises
        replacements of the same target across processes.
      * Unique tmp filename (``.<name>.admerge.<uuid>.tmp``).
      * Source-fingerprint check under lock aborts if another tool
        (Sonarr file upgrade, manual rsync, etc.) replaced the original
        while alignment ran. We never overwrite a *newer* version of the
        file with our stale alignment.
      * Size-equality check after ``shutil.copy2`` catches disk-full /
        truncated copies; combined with the ffprobe validation that
        ``aligner._validate_media_output`` already performed, that's
        end-to-end coverage without re-probing megabytes.
      * fsync of the tmp file before the rename, then fsync of the parent
        directory after the rename, so a host crash after we return cannot
        leave a torn rename behind.
    """
    pre_fp = expected_fp if expected_fp is not None else _file_fingerprint(video_path)
    expected_size = combined.stat().st_size

    parent = video_path.parent
    lock_path = parent / f".{video_path.name}.admerge.lock"
    tmp_dest = parent / f".{video_path.name}.admerge.{uuid.uuid4().hex}.tmp"

    parent.mkdir(parents=True, exist_ok=True)
    lock_file = lock_path.open("a+")
    _match_ownership(lock_path, parent.stat(), mode=_LIBRARY_FILE_MODE)
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            # Re-check the source under lock: another publisher may have run
            # in the gap between our pre-fingerprint and acquiring the lock.
            current_fp = _file_fingerprint(video_path)
            if current_fp != pre_fp:
                raise RuntimeError(
                    f"Source video changed during alignment (fp {pre_fp!r} → {current_fp!r}); "
                    f"refusing to overwrite {video_path}."
                )

            original_stat = video_path.stat()
            shutil.copy2(combined, tmp_dest)
            # The replacement must look like the file it replaces: same owner,
            # group and permission bits, not root:root 644 from the container.
            _match_ownership(tmp_dest, original_stat)
            actual_size = tmp_dest.stat().st_size
            if actual_size != expected_size:
                raise RuntimeError(
                    f"Copied output size mismatch (expected {expected_size}, got {actual_size}); "
                    f"refusing to publish."
                )

            # fsync the data before the rename so a crash here doesn't
            # leave a metadata-renamed-but-data-empty file.
            with tmp_dest.open("rb") as fh:
                os.fsync(fh.fileno())

            # shutil.copy2 above can run for a minute on a multi-GB output.
            # The check at the top of the lock only covers the alignment
            # window; re-check here so a Sonarr/Radarr upgrade that landed
            # during the copy isn't silently clobbered.
            final_fp = _file_fingerprint(video_path)
            if final_fp != pre_fp:
                raise RuntimeError(
                    f"Source video changed during publish copy window "
                    f"(fp {pre_fp!r} → {final_fp!r}); refusing to overwrite {video_path}."
                )

            # Insurance: hardlink the original aside before replacing it so a
            # mis-accepted alignment can always be rolled back. Best-effort —
            # a backup failure logs but does not block the replacement.
            if backup_originals:
                backup_path = _backup_original(
                    video_path, backup_dir, backup_retention_days,
                    registry_path=backup_registry,
                )
                if backup_path is not None:
                    logger.info("Backed up original → %s", backup_path)

            os.replace(tmp_dest, video_path)

            # fsync the directory so the rename itself is durable.
            try:
                dir_fd = os.open(parent, os.O_DIRECTORY)
            except OSError:
                dir_fd = None
            if dir_fd is not None:
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
        except Exception:
            tmp_dest.unlink(missing_ok=True)
            raise
        finally:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        lock_file.close()
        # Lock file itself stays — it's harmless, and removing it racy.


def _get_cached(
    client: AudioVaultClient,
    url: str,
    cache_dir: Path,
    limiter: Optional[DownloadLimiter] = None,
) -> Path:
    """
    Return a locally cached copy of *url*, downloading if necessary.

    A JSON manifest (manifest.json) in *cache_dir* maps URL → local path so
    that subsequent calls skip the network entirely.

    If *limiter* is provided it is checked (and incremented) before any actual
    HTTP download so we never exceed AudioVault's 25-downloads-per-day cap.
    Cache hits bypass the limiter entirely.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = cache_dir / "manifest.json"

    manifest: dict[str, str] = {}
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text())
        except json.JSONDecodeError:
            logger.warning("Corrupt cache manifest at %s — ignoring.", manifest_path)

    if url in manifest:
        cached = Path(manifest[url])
        if cached.exists():
            logger.info("Cache hit: %s", cached.name)
            return cached
        # Stale entry — file was deleted; fall through to re-download.
        logger.warning("Cached file missing, re-downloading: %s", url)

    if limiter is not None:
        # Pre-flight check (without incrementing) — if we're already at the
        # cap, fail fast before opening a connection.
        if limiter.would_exceed():
            logger.error(
                "Skipping download of %s — AudioVault daily limit reached.", url
            )
            raise DailyLimitReached(
                f"AudioVault daily download limit ({DownloadLimiter.DAILY_LIMIT}) reached."
            )

    file_path = client.download(url, cache_dir)

    # Only spend a daily-quota slot once we know the download actually
    # produced a file. A transient 5xx / Cloudflare blip used to waste a
    # slot here.
    if limiter is not None:
        try:
            limiter.check_and_increment()
        except DailyLimitReached:
            # Genuinely shouldn't happen since we pre-checked, but if a
            # different process raced us across midnight we don't want to
            # silently double-spend. Surface it like before.
            logger.error("AudioVault daily limit reached between pre-check and increment.")
            raise

    manifest[url] = str(file_path)
    _atomic_write_json(manifest_path, manifest)

    return file_path


def _atomic_write_json(path: Path, obj) -> None:
    """Write JSON via .tmp + os.replace so a crash mid-write can't corrupt
    the destination. Used for manifests, done-lists, and similar state."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2))
    os.replace(tmp, path)


def _record_drained(config, video_path: Path, described: bool,
                    reason: Optional[str], label: str) -> None:
    """Keep a drained item's outcome as its file's latest. See `outcome_log`.

    Quietly skipped without a cache directory, which only a test's stand-in
    config lacks; the record must never be why a drain fails.
    """
    cache_dir = getattr(config, "cache_dir", None)
    if cache_dir is None:
        return
    if described:
        outcome = "already_described" if reason == ALREADY_DESCRIBED else "described"
    else:
        outcome = "error" if isinstance(reason, EngineFailure) else "no_match"
    OutcomeLog.in_cache(cache_dir).record(
        video_path, outcome, detail="" if described else (reason or ""), label=label)


def drain_retry_queue(queue: RetryQueue, client: AudioVaultClient, config: Config) -> None:
    """
    Process items that were previously skipped due to the daily download limit.

    Once AudioVault's daily download cap is hit, only items that would need a
    *new* download are deferred — items whose season zip is already cached
    keep processing, because a cache hit never charges the limiter. (One
    AudioVault download is a whole season zip, so a single download clears
    every queued episode of that season.) A season that hits the cap is
    remembered for the rest of this drain so its other episodes skip straight
    to the deferred pile instead of re-searching AudioVault for a download
    that can't happen yet.

    Transient network errors re-queue the item with an attempt counter so a
    flaky AudioVault response can't silently drop a Sonarr-queued episode;
    items that hit `_MAX_DRAIN_ATTEMPTS` consecutive failures are dropped.

    Returns a summary dict (described / described_labels / described_items /
    no_match / abandoned / deferred / remaining) for the caller to notify on,
    or None if the queue was empty. described_items pairs each described
    label with its file's path.
    """
    items = queue.load()
    if not items:
        return None
    logger.info("Draining %d queued item(s).", len(items))
    remaining: list[dict] = []
    # (type, title, season/year) keys that needed a download we couldn't make
    # under the cap; their siblings are deferred without a wasted search.
    capped_keys: set[tuple] = set()
    deferred = 0
    # Outcome tallies returned to the caller so it can fire a single
    # drain-summary notification (the per-item live-webhook path notifies
    # elsewhere; the bulk drain stays notify-agnostic itself).
    described_labels: list[str] = []
    # Each described title with its file, for whoever finds things by path (Jellyfin).
    described_items: list[dict] = []
    no_match = 0
    abandoned = 0
    for item in items:
        video_path = Path(item["video_path"])
        if not video_path.is_file():
            logger.warning("Queued file no longer exists, dropping: %s", video_path)
            continue

        if item.get("type") == "episode":
            cap_key = ("episode", item.get("series_title"), item.get("season"))
        elif item.get("type") == "movie":
            cap_key = ("movie", item.get("movie_title"), item.get("movie_year", ""))
        else:
            cap_key = None
        if cap_key is not None and cap_key in capped_keys:
            if _should_abandon_stale(item):
                abandoned += 1
                logger.error(
                    "Abandoning %s after %d drain passes — never serviceable.",
                    item.get("video_path"), item.get("drain_passes"),
                )
            else:
                remaining.append(item)
                deferred += 1
            continue

        try:
            if item["type"] == "episode":
                # ``extra_episodes`` carries the rest of a Sonarr multi-episode
                # file (S01E01E02 → primary=1, extras=[2]). One alignment runs
                # against the primary episode's audio; the helper marks every
                # covered episode done in the same call.
                extra_episodes = list(item.get("extra_episodes") or [])
                described, _reason = process_episode(
                    client, config, video_path,
                    item["series_title"], item["season"], item["episode"],
                    series_year=item.get("series_year", ""),
                    extra_episodes=extra_episodes,
                    episode_title=item.get("episode_title", ""),
                )
            elif item["type"] == "movie":
                described, _reason = process_movie(
                    client, config, video_path,
                    item["movie_title"], item.get("movie_year", ""),
                )
            else:
                # Unknown type — keep the item rather than silently dropping it
                # in case a future schema bump lands in a stored queue.
                logger.error(
                    "Unknown retry item type %r — keeping queued: %r",
                    item.get("type"), item,
                )
                remaining.append(item)
                continue
            # Reached only on a non-exception episode/movie pass. The item
            # leaves the queue either way; we only tally which it was.
            if described:
                described_labels.append(_queue_item_label(item))
                described_items.append({"label": _queue_item_label(item), "path": str(video_path)})
            else:
                no_match += 1
            # And keep it as the file's latest, so whoever asked can be told:
            # the drain is where a request that hit the daily cap ends.
            _record_drained(config, video_path, described, _reason, _queue_item_label(item))
        except DailyLimitReached:
            if cap_key is not None:
                capped_keys.add(cap_key)
            if _should_abandon_stale(item):
                abandoned += 1
                logger.error(
                    "Abandoning %s after %d drain passes — never serviceable.",
                    item["video_path"], item.get("drain_passes"),
                )
            else:
                remaining.append(item)
                deferred += 1
                logger.info(
                    "Download cap reached for %s — deferring it (and its season's "
                    "other episodes) to the next drain; cache-served items continue.",
                    item["video_path"],
                )
        except _TRANSIENT_ERRORS as exc:
            attempts = int(item.get("drain_attempts", 0)) + 1
            if attempts >= _MAX_DRAIN_ATTEMPTS:
                logger.error(
                    "Queued item %s failed %d consecutive drain attempts — dropping. Last error: %s",
                    item["video_path"], attempts, exc,
                )
            else:
                item["drain_attempts"] = attempts
                remaining.append(item)
                logger.warning(
                    "Transient error draining %s (attempt %d/%d), re-queueing: %s",
                    item["video_path"], attempts, _MAX_DRAIN_ATTEMPTS, exc,
                )
        except requests.HTTPError as exc:
            # 5xx is transient (AudioVault overloaded / Cloudflare 502); 4xx is
            # terminal (auth/permission/not-found) and not worth retrying.
            status = getattr(exc.response, "status_code", 0) or 0
            if 500 <= status < 600:
                attempts = int(item.get("drain_attempts", 0)) + 1
                if attempts >= _MAX_DRAIN_ATTEMPTS:
                    logger.error(
                        "Queued item %s got HTTP %d for %d attempts — dropping.",
                        item["video_path"], status, attempts,
                    )
                else:
                    item["drain_attempts"] = attempts
                    remaining.append(item)
                    logger.warning(
                        "HTTP %d on drain of %s (attempt %d/%d), re-queueing.",
                        status, item["video_path"], attempts, _MAX_DRAIN_ATTEMPTS,
                    )
            else:
                logger.error(
                    "Terminal HTTP %d for queued item %s — dropping.",
                    status, item["video_path"],
                )
        except (KeyError, ValueError, TypeError) as exc:
            # Malformed item in the persisted retry queue — log and drop. A
            # KeyError specifically means an old schema we don't understand
            # anymore. Better to lose one entry than to loop on it forever.
            logger.error(
                "Malformed queued item dropped (%s): %r", exc, item,
            )
        except Exception:
            # Unknown error — keep the item so the next drain can retry, and
            # surface enough context for debugging. Previously this was a
            # silent drop; subtle bugs (e.g. an AudioVault layout change)
            # would erase the entire queue on the next midnight tick.
            logger.error(
                "Unexpected error processing queued item %s — re-queueing.",
                item["video_path"], exc_info=True,
            )
            remaining.append(item)
    if deferred:
        logger.info("%d item(s) deferred to the next drain (download cap).", deferred)
    if remaining:
        queue.save(remaining)
    else:
        queue.clear()
        logger.info("Retry queue drained successfully.")

    return {
        "described": len(described_labels),
        "described_labels": described_labels,
        "described_items": described_items,
        "no_match": no_match,
        "abandoned": abandoned,
        "deferred": deferred,
        "remaining": len(remaining),
    }


def _queue_item_label(item: dict) -> str:
    """Human label for a retry-queue item, for logs and notifications."""
    if item.get("type") == "movie":
        year = item.get("movie_year", "")
        title = item.get("movie_title", "?")
        return f"{title} ({year})" if year else title
    try:
        return f"{item.get('series_title', '?')} S{int(item['season']):02d}E{int(item['episode']):02d}"
    except (KeyError, ValueError, TypeError):
        return str(item.get("video_path", "?"))


def _safe_dirname(name: str) -> str:
    """Convert an arbitrary string to a safe directory name."""
    name = re.sub(r"[^\w\s-]", "", name).strip()
    return re.sub(r"\s+", "_", name).lower()


def prune_alignment_artifacts(alignment_dir: Path, max_age_days: int = 30) -> None:
    """
    Delete alignment report files (.txt, .json, .png) older than *max_age_days*.

    The alignment directory accumulates one set of files per run and is never
    automatically trimmed. At ~5 files per episode it can grow to thousands of
    entries, which slows _find_report()'s glob and increases the risk of picking
    the wrong report if the mtime filter has any imprecision.

    Called once per day from the midnight drain loop; safe to call at any time
    since no alignment run can overlap (protected by _lock in server.py).
    """
    if not alignment_dir.exists():
        return
    cutoff = time.time() - max_age_days * 86400
    removed = 0
    for p in alignment_dir.iterdir():
        if p.is_file() and p.suffix.lower() in {".txt", ".json", ".png"} and p.stat().st_mtime < cutoff:
            p.unlink(missing_ok=True)
            removed += 1
    if removed:
        logger.info("Pruned %d alignment artifact(s) older than %d days.", removed, max_age_days)


_AUDIO_EXTS = {".mp3", ".m4a", ".opus", ".wav", ".aac", ".flac", ".ac3", ".mka"}


def _mark_episode_done(
    zip_cache_dir: Path,
    season: int,
    episode: int,
    extract_dir: Optional[Path] = None,
    zip_path: Optional[Path] = None,
) -> None:
    """
    Record *episode* as successfully processed for this season.

    When the set of done episodes equals the number of audio files in the
    extracted zip, the zip and its extracted directory are deleted — they're
    no longer needed and just waste disk space.

    *extract_dir*/*zip_path* are None for an extra (per-episode, no-zip)
    source: there is no season zip to reclaim, so the episode is recorded in
    the ledger and the zip-cleanup branch is skipped.

    The done-episodes file lives at the show level (not inside the season dir)
    so that the zip cache cleanup doesn't erase it.

    Progress is stored as {"total": N, "done": [...]} where *total* is snapped
    on first write from the live filesystem and reused thereafter, so a partially-
    cleaned extract_dir on a later call can't cause premature zip deletion.
    """
    season_dir = zip_cache_dir / f"season_{season:02d}"
    progress_path = zip_cache_dir / f".done_s{season:02d}.json"

    done: set[int] = set()
    stored_total: int = 0

    if progress_path.exists():
        try:
            raw = json.loads(progress_path.read_text())
            if isinstance(raw, list):
                # Migrate legacy format (plain list) to dict on next write.
                done = set(raw)
            else:
                done = set(raw.get("done", []))
                stored_total = int(raw.get("total", 0))
        except (json.JSONDecodeError, ValueError, TypeError):
            pass

    # Determine the canonical episode count. Prefer the in-file `total` when
    # available so a partially-cleaned extract_dir on a later call doesn't
    # trigger premature zip deletion. When the file is legacy list-format
    # (`stored_total == 0`), fall back to counting audio entries inside the
    # zip itself — that lets a long-completed season whose .done file pre-
    # dates the cleanup logic still trigger cleanup on the next alignment,
    # rather than stranding the zip on disk forever (~36 GB of leak observed
    # before this fallback existed).
    stored_total = _resolve_audio_total(stored_total, extract_dir, zip_path)

    # Capture saturation *before* adding this episode. Cleanup must fire only
    # on the transition into "season complete", never on every call once the
    # done-set is already full. Otherwise reprocessing an already-complete
    # season — e.g. Sonarr re-grabs/upgrades episodes that were merged on a
    # prior drain — deletes the freshly-downloaded season zip after *every*
    # episode, turning one season into one AudioVault download per episode and
    # burning the daily download cap on a single show. A season that stays
    # complete is reclaimed by the midnight `prune_completed_seasons` sweep, so
    # skipping the lazy delete here cannot leak disk.
    was_complete = stored_total > 0 and len(done) >= stored_total
    done.add(episode)

    season_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(progress_path, {"total": stored_total, "done": sorted(done)})

    if zip_path is not None and stored_total > 0 and len(done) >= stored_total and not was_complete:
        _cleanup_completed_season(zip_cache_dir, season_dir, zip_path, season, stored_total)


def _resolve_audio_total(
    stored_total: int,
    extract_dir: Path,
    zip_path: Path,
    *,
    trust_extract_dir: bool = True,
) -> int:
    """Decide the canonical audio-entry count for a season's cleanup gate.

    Returns *stored_total* unchanged if it's already set; otherwise tries
    the live extract_dir first (cheap, no zip open), then the zip namelist
    as a fallback so legacy-format .done files can still trigger cleanup
    after the extract_dir has been cleaned.

    *trust_extract_dir* must be False when called from a background sweep
    (e.g. `prune_completed_seasons`) that runs concurrently with the
    worker: mid-extraction, `extract_dir.rglob` returns a partial count
    that can racily satisfy `len(done) >= total` and trigger premature
    deletion of an actively-extracting zip. The zip namelist is the
    only stable source of truth in that path.
    """
    if stored_total > 0:
        return stored_total
    if trust_extract_dir and extract_dir is not None and extract_dir.exists():
        live = sum(
            1 for f in extract_dir.rglob("*")
            if f.is_file() and f.suffix.lower() in _AUDIO_EXTS
        )
        if live > 0:
            return live
    # An entry of one episode downloads as the recording itself, not a zip:
    # there is no season to count, and reading it as a zip only warned.
    if zip_path is not None and zip_path.suffix.lower() not in _AUDIO_EXTS and zip_path.exists():
        try:
            with zipfile.ZipFile(zip_path) as zf:
                return sum(
                    1 for n in zf.namelist()
                    if Path(n).suffix.lower() in _AUDIO_EXTS
                )
        except (zipfile.BadZipFile, OSError) as exc:
            logger.warning("Could not read zip %s for total count: %s", zip_path, exc)
    return 0


def _cleanup_completed_season(
    zip_cache_dir: Path,
    season_dir: Path,
    zip_path: Path,
    season: int,
    total: int,
) -> None:
    """Delete the zip + extract dir for a fully-processed season and prune
    the download manifest entry. Called from `_mark_episode_done` and from
    the midnight `prune_completed_seasons` sweep."""
    logger.info(
        "All %d episode(s) of season %d done — clearing zip cache.", total, season
    )
    zip_path.unlink(missing_ok=True)
    manifest_path = zip_cache_dir / "manifest.json"
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text())
            manifest = {k: v for k, v in manifest.items() if Path(v) != zip_path}
            _atomic_write_json(manifest_path, manifest)
        except (json.JSONDecodeError, KeyError):
            pass
    shutil.rmtree(season_dir, ignore_errors=True)


def prune_completed_seasons(cache_dir: Path) -> None:
    """Scan every show's `.done_sNN.json` and reclaim zip+extract for any
    season whose done-set already covers the zip's audio entries.

    Designed for the midnight drain: completed seasons whose .done files
    pre-date the dict-format / cleanup logic never get a new alignment
    that would trigger the lazy cleanup path. Without this, their zips
    sit on disk indefinitely. Safe to run alongside the worker because
    the only seasons it touches are those whose done-set is already
    saturated (no in-flight work can race a finished season).
    """
    shows_root = cache_dir / "shows"
    if not shows_root.is_dir():
        return
    reclaimed = 0
    for show_dir in shows_root.iterdir():
        if not show_dir.is_dir():
            continue
        for done_path in show_dir.glob(".done_s*.json"):
            m = re.match(r"\.done_s(\d+)\.json$", done_path.name)
            if not m:
                continue
            season = int(m.group(1))
            try:
                raw = json.loads(done_path.read_text())
            except (json.JSONDecodeError, OSError):
                continue
            if isinstance(raw, list):
                done = set(raw)
                stored_total = 0
            else:
                done = set(raw.get("done", []))
                stored_total = int(raw.get("total", 0))
            if not done:
                continue
            season_dir = show_dir / f"season_{season:02d}"
            # Find any zip in the show dir whose name names this season. The
            # manifest maps URLs → local paths; we don't have the URL here,
            # but the zip filename embeds the season number.
            zip_candidates = [
                z for z in show_dir.glob("*.zip")
                if re.search(rf"\bseason\s*0?{season}\b", z.name, re.IGNORECASE)
            ]
            for zip_path in zip_candidates:
                # trust_extract_dir=False so a worker that's mid-extracting
                # this zip can't have its partial extract dir falsely
                # satisfy the cleanup gate from underneath it.
                total = _resolve_audio_total(
                    stored_total, season_dir, zip_path, trust_extract_dir=False
                )
                if total > 0 and len(done) >= total:
                    _cleanup_completed_season(
                        show_dir, season_dir, zip_path, season, total
                    )
                    # Re-write the .done file in dict format so the next pass
                    # doesn't re-evaluate this season.
                    _atomic_write_json(
                        done_path, {"total": total, "done": sorted(done)}
                    )
                    reclaimed += 1
    if reclaimed:
        logger.info("prune_completed_seasons: reclaimed %d zip(s).", reclaimed)
