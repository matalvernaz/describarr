"""
Webhook server for describarr.

Listens for POST /hook requests from Sonarr/Radarr shell wrappers.
Request body is application/x-www-form-urlencoded (curl --data-urlencode).
"""

from __future__ import annotations

import hmac
import html
import json
import logging
import os
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

from . import described_releases, host_memory, notify, recheck
from .audiovault import AudioVaultClient, DailyLimitReached, DownloadLimiter, LoginError
from .config import Config
from .decision_log import DecisionLog
from .log_files import attach_file_log, history_dir, log_settings, prune_decision_history
from .held_notifications import FILMS, Due, HeldNotifications, entry, group_name, show_group
from .nomatch_cache import NoMatchCache
from .outcome_log import OutcomeLog, key as outcome_key
from .pending_queue import PendingQueue
from .retry_queue import RetryQueue
from .sonarr import shared_client as sonarr_client
from .watch_list import WatchList
from .workflow import ALREADY_DESCRIBED, DamagedSource, Refusal, drain_retry_queue, process_episode, process_movie, prune_alignment_artifacts, prune_completed_seasons, prune_output_scratch, prune_registered_backups, _safe_dirname, _atomic_write_json, _MAX_DRAIN_PASSES
from .aligner import EngineFailure, engine_version, source_has_ad_track

logger = logging.getLogger(__name__)

# Shared AudioVault session — created once and reused across all requests.
_client: Optional[AudioVaultClient] = None
_client_lock = threading.Lock()

# Shared retry queue (items deferred by AudioVault's daily download cap).
_retry_queue: Optional[RetryQueue] = None
_retry_queue_lock = threading.Lock()

# Persistent pending queue: every incoming webhook / /retry / /drain request
# is appended here before responding 202, then drained by a single worker
# thread. This is what makes container restarts (Watchtower at 04:00, manual
# `docker compose up -d`, OOM kills) non-destructive — work in flight survives.
_pending_queue: Optional[PendingQueue] = None
_pending_queue_lock = threading.Lock()

# Current job being processed (set by the worker as it pops each item).
_current_job: Optional[dict] = None


@contextmanager
def _set_current_job(info: dict):
    global _current_job
    _current_job = {"started_at": datetime.now().isoformat(), **info}
    try:
        yield
    finally:
        _current_job = None


def _elapsed(iso_start: str) -> str:
    """Human-readable elapsed time from an ISO datetime string."""
    try:
        delta = datetime.now() - datetime.fromisoformat(iso_start)
        secs = int(delta.total_seconds())
    except Exception:
        return "unknown"
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m {secs % 60}s"
    h, rem = divmod(secs, 3600)
    return f"{h}h {rem // 60}m"


def _get_client(config: Config) -> AudioVaultClient:
    global _client
    with _client_lock:
        if _client is None:
            _client = AudioVaultClient(config.email, config.password)
    return _client


def _get_retry_queue(config: Config) -> RetryQueue:
    global _retry_queue
    with _retry_queue_lock:
        if _retry_queue is None:
            _retry_queue = RetryQueue(config.cache_dir / "retry_queue.json")
    return _retry_queue


def _get_pending_queue(config: Config) -> PendingQueue:
    global _pending_queue
    with _pending_queue_lock:
        if _pending_queue is None:
            _pending_queue = PendingQueue(config.cache_dir / "pending.json")
    return _pending_queue


# Cap on per-item retries before the worker drops a stuck pending item, to
# stop a truly broken Sonarr/Radarr payload from looping forever.
_MAX_WORKER_ATTEMPTS = 5
# The first retry waits out a source's five-minute cooldown. Further outages
# back off exponentially; the schedule lives in the persisted pending item.
_WORKER_RETRY_BASE_SECONDS = 300
_WORKER_RETRY_MAX_SECONDS = 3600

_VIDEO_EXTENSIONS = {".mkv", ".mp4", ".m4v", ".avi", ".ts"}
_EPISODE_RE = re.compile(r"[Ss](\d+)[Ee](\d+)")
# The "17x06" a scene release writes instead ("greys.anatomy.17x06.ita-eng…",
# skipped by every scan as "Could not parse SxxExx" until 2026-10-10). A
# resolution has more digits before its x than a season has ("1920x1080"), and
# a codec has none ("x264").
_EPISODE_X_RE = re.compile(r"(?<![\dA-Za-z])(\d{1,2})x(\d{2,3})(?![\dA-Za-z])")
# What may follow the first SxxEyy of a multi-episode name, in every style
# Sonarr writes: E02 (Repeat), -E02 (Scene, Prefixed Range), -02 (Extend, Range).
_EPISODE_CONTINUATION_RE = re.compile(r"-?[Ee](\d+)|-(\d+)")
# A continuation further than this from the first episode is not an episode
# number at all ("S01E01-1080p").
_MAX_EPISODE_SPAN = 10
_SEASON_DIR_RE = re.compile(r"^Season\s+\d+$", re.IGNORECASE)
_YEAR_SUFFIX_RE = re.compile(r"^(.+?)\s*\((\d{4})\)\s*$")
# Sonarr's default episode name is "{Series TitleYear} - S01E01 - <title>", so
# the premiere year sits in parentheses directly before the episode marker.
# Anchoring on the marker keeps a year inside the EPISODE title out of it.
_FILENAME_SERIES_YEAR_RE = re.compile(r"\((\d{4})\)\s*-\s*[Ss]\d+[Ee]\d+")
# Kodi/Jellyfin series metadata: <year>2005</year>, or failing that the
# premiere date. A regex rather than an XML parser: these files carry BOMs and
# CDATA, and a four-digit year is all that is wanted from them.
_SERIES_NFO_NAME = "tvshow.nfo"
_NFO_YEAR_RE = re.compile(
    r"<year>\s*(\d{4})\s*</year>|<premiered>\s*(\d{4})-", re.IGNORECASE
)


def _split_title_year(name: str) -> tuple[str, str | None]:
    """Split 'Inception (2010)' into ('Inception', '2010'); pass through unchanged otherwise."""
    m = _YEAR_SUFFIX_RE.match(name)
    if m:
        return m.group(1).strip(), m.group(2)
    return name, None


def _parse_episode_marker(name: str) -> Optional[tuple[int, list[int]]]:
    """``(season, [episodes])`` named by *name*, or None without an SxxEyy.

    A multi-episode file comes in every style Sonarr can write — ``S01E01E02``,
    ``S01E01-E02``, ``S01E01-02``, ``S01E01-02-03``, ``S01E01.S01E02`` — and
    every episode it covers is returned, because describing it with the first
    episode's AD alone leaves the rest of the picture silent. A single
    hyphen-joined pair is an inclusive range: ``S03E18-E21`` is four episodes.
    A name without an SxxEyy may carry the ``17x06`` form instead.
    """
    m = _EPISODE_RE.search(name) or _EPISODE_X_RE.search(name)
    if not m:
        return None
    season = int(m.group(1))
    first = int(m.group(2))
    episodes = [first]
    listed: list[int] = []
    pos = m.end()
    while True:
        # A repeated marker ("3x01-3x02") is for the pass below: read here, its
        # season would pass for a continuation and E03 would be invented.
        if name[pos:pos + 1] in "-." and m.re.match(name, pos + 1):
            break
        c = _EPISODE_CONTINUATION_RE.match(name, pos)
        if not c:
            break
        number = int(c.group(1) or c.group(2))
        if not first < number <= first + _MAX_EPISODE_SPAN:
            break
        listed.append(number)
        pos = c.end()
    if len(listed) == 1:
        episodes.extend(range(first + 1, listed[0] + 1))
    else:
        episodes.extend(n for n in listed if n not in episodes)
    # Duplicate style repeats the season for every episode: "S01E01.S01E02",
    # "1x01-1x02" — in whichever form the first marker took.
    for again in m.re.finditer(name, pos):
        number = int(again.group(2))
        if int(again.group(1)) == season and first < number <= first + _MAX_EPISODE_SPAN \
                and number not in episodes:
            episodes.append(number)
    return season, episodes


def _series_year_from_filename(name: str) -> str:
    """The ``(YYYY)`` Sonarr writes before ``SxxExx`` in an episode filename, or ""."""
    m = _FILENAME_SERIES_YEAR_RE.search(name)
    return m.group(1) if m else ""


def _series_year_from_nfo(series_dir: Path) -> str:
    """The premiere year recorded in the series folder's ``tvshow.nfo``, or ""."""
    try:
        text = (series_dir / _SERIES_NFO_NAME).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    m = _NFO_YEAR_RE.search(text)
    return (m.group(1) or m.group(2)) if m else ""


def _infer_series_year(series_dir: Path, video_name: str = "") -> str:
    """Best available premiere year for the series at *series_dir*, or "".

    A manual ``/retry`` carries no ``sonarr_series_year``, and without one
    ``find_season`` cannot tell a show from a same-titled reboot: "Season 1
    (2005)" and "Season 1 (2024)" both score 1.00 and catalogue order picks
    the winner. The year is usually on disk somewhere — the folder suffix
    (``Archer (2009)``), the episode filename (``Avatar The Last Airbender
    (2005) - S01E01``) or the ``tvshow.nfo`` a media server wrote — so look
    in that order.
    """
    _, folder_year = _split_title_year(series_dir.name)
    return (
        (folder_year or "")
        or _series_year_from_filename(video_name)
        or _series_year_from_nfo(series_dir)
    )


def _series_dir_of(video_path: Path) -> Path:
    """The series folder an episode file belongs to: the parent of its
    ``Season N`` folder, or its own parent when there is no season layer."""
    parent = video_path.parent
    return parent.parent if _SEASON_DIR_RE.match(parent.name) else parent


def _infer_retry_params(path_str: str, dir_str: str) -> dict:
    """Infer title, year, season, episode from a Sonarr/Radarr-style path layout.

    Sonarr lays out TV as ``<root>/<Series Folder>/Season N/<file>``.
    Radarr lays out movies as ``<root>/<Title (Year)>/<file>``.
    The series/movie folder name (with optional ``(YYYY)`` suffix) is the
    AudioVault search title; ``SxxExx`` in the filename gives season/episode.

    Returned dict only contains keys it could infer.
    """
    target = Path(path_str or dir_str)
    is_file = bool(path_str)
    out: dict = {}

    if is_file:
        marker = _parse_episode_marker(target.name)
        if marker:
            season_number, episodes = marker
            out["season"] = str(season_number)
            out["episode"] = str(episodes[0])
            if len(episodes) > 1:
                out["extra_episodes"] = episodes[1:]

    season_dir_idx = next(
        (i for i, p in enumerate(target.parts) if _SEASON_DIR_RE.match(p)),
        None,
    )

    if season_dir_idx is not None:
        # TV layout: parent of "Season N" is the series folder.
        series_folder = target.parts[season_dir_idx - 1] if season_dir_idx > 0 else ""
        title, _ = _split_title_year(series_folder)
        if title:
            out["title"] = title
        if season_dir_idx > 0:
            year = _infer_series_year(
                Path(*target.parts[:season_dir_idx]), target.name if is_file else ""
            )
            if year:
                out.setdefault("year", year)
        return out

    if "season" in out:
        # Filename has SxxExx but no "Season N" parent — assume parent dir is the series folder.
        series_dir = target.parent if is_file else target
        title, _ = _split_title_year(series_dir.name)
        if title:
            out["title"] = title
        year = _infer_series_year(series_dir, target.name if is_file else "")
        if year:
            out.setdefault("year", year)
        return out

    # Otherwise treat as movie: the immediate folder name is "Title (Year)".
    movie_folder = target.parent.name if is_file else target.name
    title, year = _split_title_year(movie_folder)
    if title:
        out["title"] = title
    if year:
        out["year"] = year
    return out


class _ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


def serve(port: int = 8686) -> None:
    # The container's own log goes with the container; keep a copy beside the
    # rest of describarr's state before anything is worth logging.
    settings = log_settings()
    if attach_file_log(settings) is not None:
        logger.info(
            "describarr starting with describealaign %s; log kept in %s for %d days.",
            engine_version() or "(version unknown)", settings.log_dir, settings.retention_days,
        )
    server = _ThreadingHTTPServer(("0.0.0.0", port), _HookHandler)
    logger.info("describarr webhook server listening on port %d", port)
    threading.Thread(target=_midnight_drain_loop, daemon=True).start()
    threading.Thread(target=_worker_loop, daemon=True).start()
    threading.Thread(target=_held_notifications_loop, daemon=True).start()
    threading.Thread(target=_described_copies_loop, daemon=True).start()
    server.serve_forever()


# How often held notifications are checked for being due.
_HELD_CHECK_SECONDS = 30


def _held_notifications_loop() -> None:
    """Background thread: send each show's held notifications once they are due.

    Not the worker's job: a retry-queue drain is one item that can run for
    hours, and a summary would wait behind it."""
    while True:
        time.sleep(_HELD_CHECK_SECONDS)
        try:
            config = Config.from_env()
        except ValueError:
            continue  # the worker says why, once a minute
        try:
            _send_held_notifications(config)
        except Exception:
            logger.exception("Sending held notifications failed; trying again shortly.")


# How often Sonarr is asked for described copies of waiting episodes. A round
# asks about a few episodes at most (see `described_releases`), so this is also
# what spreads a long list's searches out.
_DESCRIBED_COPIES_SECONDS = 600


def _described_copies_loop() -> None:
    """Background thread: ask Sonarr for a copy that carries its own description
    of each recently aired episode still waiting for one.

    Not the worker's job: a round is a few requests to Sonarr and must not wait
    behind an alignment, and it never runs the engine."""
    while True:
        time.sleep(_DESCRIBED_COPIES_SECONDS)
        try:
            config = Config.from_env()
        except ValueError:
            continue  # the worker says why, once a minute
        try:
            _ask_for_described_copies(config)
        except Exception:
            logger.exception("Asking Sonarr for described copies failed; trying again later.")


def _ask_for_described_copies(config: Config, now: Optional[float] = None) -> int:
    """One round of asking Sonarr; how many episodes it was asked about.

    Nothing is asked unless the custom format that marks described releases is
    named (DESCRIBARR_DESCRIBED_FORMAT), the watch list is on and Sonarr is set up."""
    if not config.described_format or config.watch_days <= 0:
        return 0
    client = sonarr_client()
    if client is None:
        return 0
    return described_releases.round_of_asking(
        _watch_list(config), client, config.described_format, source_has_ad_track,
        _tell_copy_overdue, time.time() if now is None else now,
    )


def _tell_copy_overdue(waiting: dict, copy: dict) -> None:
    """Tell the operator that a described copy Sonarr was asked for has not arrived."""
    label = _waiting_label(waiting)
    logger.warning("%s: the described copy asked of Sonarr has not replaced the file: %s",
                   label, copy.get("title", ""))
    notify.send(
        f"describarr: {label}",
        "Sonarr was asked a day ago for a copy with its own audio description, and the "
        f"file in the library is still the plain one. The copy is {copy.get('title') or 'unnamed'}. "
        "It may be stuck in Sonarr's queue.",
    )


def _watch_list(config: Config) -> WatchList:
    """The files still waiting for a description (see `watch_list`)."""
    return WatchList.in_cache(config.cache_dir, config.watch_days)


def _waiting_label(waiting: dict) -> str:
    """ "Heartland S20E08" for a watch list entry."""
    episodes = "".join(f"E{int(number):02d}" for number in waiting.get("episodes") or [])
    return f"{waiting.get('title', '?')} S{int(waiting.get('season') or 0):02d}{episodes}"


def _midnight_drain_loop() -> None:
    """Background thread: at 00:05 each day prune old artifacts, enqueue a
    retry-queue drain for the worker, and then the watch list's daily pass."""
    while True:
        now = datetime.now()
        next_run = (now + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
        sleep_secs = (next_run - now).total_seconds()
        logger.info("Retry queue drain scheduled in %.0f seconds.", sleep_secs)
        time.sleep(sleep_secs)
        # Before the configuration loads: the history needs none, and a
        # configuration error must not keep old months forever.
        try:
            prune_decision_history()
        except Exception:
            logger.exception("prune_decision_history failed; continuing.")
        try:
            config = Config.from_env()
        except ValueError as exc:
            logger.error("Cannot drain retry queue: %s", exc)
            continue
        # Pruning is read-only relative to the worker (touches a different
        # subtree) so it's safe to run here without blocking the queue.
        prune_alignment_artifacts(config.cache_dir / "alignments")
        # Sweep orphaned alignment scratch (run-* dirs / stray outputs left by
        # a crash mid-alignment). Age-gated at 2h so it can't touch a live run.
        try:
            prune_output_scratch(config.cache_dir)
        except Exception:
            logger.exception("prune_output_scratch failed; continuing.")
        # Expire aged backups in every folder we've ever backed up into, so a
        # finished show's .describarr_backup dir doesn't linger past retention.
        try:
            prune_registered_backups(config.cache_dir, config.backup_retention_days)
        except Exception:
            logger.exception("prune_registered_backups failed; continuing.")
        # Reclaim zips for long-completed seasons whose .done file pre-dates
        # the dict-format/cleanup logic. Operates only on seasons whose
        # done-set already covers the zip's audio count, so it can't race
        # an in-flight alignment.
        try:
            prune_completed_seasons(config.cache_dir)
        except Exception:
            logger.exception("prune_completed_seasons failed; continuing.")

        if _get_retry_queue(config).load():
            _get_pending_queue(config).push({"type": "drain"})
        # After the drain, which has first call on the new day's downloads.
        if config.watch_days > 0:
            _get_pending_queue(config).push({"type": "recheck"})


def _worker_loop() -> None:
    """Single-threaded background worker.

    Uses :meth:`PendingQueue.claim_first` so an unexpected crash between
    claim and completion can't lose the item — startup recovery pushes any
    leftover in-flight items back to the front of the queue. Being the
    only consumer also enforces the "one describealaign run at a time"
    invariant that used to be guarded by an in-memory ``threading.Lock``.
    """
    while True:
        try:
            config = Config.from_env()
        except ValueError as exc:
            logger.error("Worker cannot load config (%s) — pausing 60s.", exc)
            time.sleep(60)
            continue

        pending = _get_pending_queue(config)
        item = pending.claim_first()
        if item is None:
            pending.wait_for_item(timeout=10.0)
            continue

        try:
            _process_item(item, config, pending)
        except Exception:
            # Unknown failure mode — log + drop the claim so we don't loop
            # forever on a poison item. The in-flight marker is cleared
            # so the recovery path doesn't replay it on next start either.
            logger.error("Worker: unhandled error on item %r — dropping.", item, exc_info=True)
            pending.ack(item)


def _process_item(item: dict, config: Config, pending: PendingQueue) -> None:
    """Dispatch one pending item to its handler.

    The item arrives already claimed (sitting in the in-flight file). On
    successful return, transient retry, or terminal drop we explicitly
    release the claim — ack on success/drop, requeue on transient retry.
    """
    item_type = item.get("type")
    handlers = {
        "hook": _worker_handle_hook,
        "retry_episode": _worker_handle_retry_episode,
        "retry_movie": _worker_handle_retry_movie,
        "retry_dir": _worker_handle_retry_dir,
        "drain": _worker_handle_drain,
        "recheck": _worker_handle_recheck,
        "recheck_episode": _worker_handle_recheck_episode,
    }
    handler = handlers.get(item_type)
    if handler is None:
        logger.warning("Unknown pending item type %r — dropping: %r", item_type, item)
        pending.ack(item)
        return
    try:
        handler(item, config, pending)
    except Exception as exc:
        if not _is_transient(exc):
            raise
        attempts = int(item.get("attempts", 0)) + 1
        if attempts >= _MAX_WORKER_ATTEMPTS:
            logger.error(
                "Dropping pending item after %d attempts (%s): %r",
                attempts, exc, item,
            )
            _record_worker_failure(config, item, str(exc))
            pending.ack(item)
            return
        # Build the requeued payload BEFORE acking: PendingQueue.ack matches
        # the in-flight entry by dict equality, so mutating `item` first would
        # make the ack a silent no-op and leak the in-flight entry — which
        # `_recover_inflight_locked` would then re-prepend on every restart,
        # quietly stacking duplicate alignments on the same source.
        requeued = dict(item)
        requeued["attempts"] = attempts
        delay = min(_WORKER_RETRY_MAX_SECONDS,
                    _WORKER_RETRY_BASE_SECONDS * 2 ** (attempts - 1))
        requeued["retry_at"] = time.time() + delay
        # Push to the BACK so other items get a fair chance to make progress
        # while this one waits out whatever transient condition tripped it.
        pending.defer(item, requeued)
        logger.warning(
            "Transient error processing %s (attempt %d/%d), retry in %ds: %s",
            item_type, attempts, _MAX_WORKER_ATTEMPTS, delay, exc,
        )
    else:
        pending.ack(item)


def _record_worker_failure(config: Config, item: dict, reason: str) -> None:
    """Give an exhausted request an explicit terminal outcome for the client."""
    path = _queued_path(item)
    label = item.get("title") or _label_from_env(item.get("env") or {}) or "Description request"
    detail = f"Description failed after {_MAX_WORKER_ATTEMPTS} attempts: {reason}"
    if path:
        OutcomeLog.in_cache(config.cache_dir).record(path, "error", detail, label)
    _log_terminal_decision(config, label, "error", detail, path=path)


# Errors that should re-queue the pending item rather than drop it. Anything
# else is treated as a terminal/programming bug and dropped after logging.
import requests as _requests  # local alias to keep the public import surface clean
_TRANSIENT_WORKER_ERRORS = (
    _requests.RequestException,
    ConnectionError,
    TimeoutError,
)


def _is_transient(exc: BaseException) -> bool:
    """True if the exception is a transient network condition that should
    re-queue the pending item rather than drop it.

    AudioVault 5xx (Cloudflare 502/503 etc.) and 429 throttling are
    classified as transient in `workflow.drain_retry_queue`; mirroring that
    here so the *initial* webhook attempt isn't terminally dropped on a
    flaky upstream — the previous tuple-only check let HTTPError fall
    through to the generic Exception handler in `_worker_handle_hook`,
    which fired a Pushover "errored" message and ack'd the work.

    The net is deliberately cast over the whole ``RequestException`` tree
    rather than an enumerated tuple. A connection dropped mid-body raises
    ``ChunkedEncodingError``, which descends from ``RequestException`` and
    ``OSError`` but from none of the connection/timeout classes — the most
    transient failure there is was being treated as a programming bug and the
    episode abandoned. The two error costs are lopsided: a misjudged
    "transient" burns at most ``_MAX_WORKER_ATTEMPTS`` cheap retries before
    the item drops anyway, while a misjudged "terminal" silently loses work
    that only a manual re-trigger recovers.
    """
    # HTTPError is itself a RequestException, so it has to be classified by
    # status before the broad check below sweeps a 404 in as retryable.
    if isinstance(exc, _requests.HTTPError):
        status = getattr(exc.response, "status_code", 0) or 0
        return status >= 500 or status == 429
    return isinstance(exc, _TRANSIENT_WORKER_ERRORS)


class _HookHandler(BaseHTTPRequestHandler):
    close_connection = True

    def _authorized(self) -> bool:
        """Gate mutating endpoints on an optional shared secret.

        Open by default (relying on docker-network isolation, the historical
        behaviour); when DESCRIBARR_API_KEY is set, mutating requests must
        carry a matching ``X-Api-Key`` header. Read-only /status and /queue GET
        stay open regardless. On mismatch responds 401 and returns False.
        """
        key = os.environ.get("DESCRIBARR_API_KEY", "").strip()
        if not key:
            return True
        provided = self.headers.get("X-Api-Key", "")
        if hmac.compare_digest(provided, key):
            return True
        self._respond(401, "Unauthorized.")
        return False

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        params = {k: v[0] for k, v in parse_qs(parsed.query).items()}

        if path in ("/", ""):
            self.send_response(302)
            self.send_header("Location", "/status")
            self.end_headers()
        elif path == "/status":
            self._handle_status()
        elif path == "/queue":
            self._handle_queue_get()
        elif path == "/pending":
            self._handle_pending_get()
        elif path == "/outcome":
            self._handle_outcome(params)
        elif path == "/watching":
            self._handle_watching()
        elif path == "/retry":
            if not self._authorized():
                return
            self._handle_retry(params)
        else:
            self._respond(404, "Not found.")

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/hook":
            if not self._authorized():
                return
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            env = {k: v[0] for k, v in parse_qs(body.decode()).items()}

            # "Test" events are synchronous so Sonarr/Radarr show their green
            # tick when you click "Test" in the UI.
            sonarr_event = env.get("sonarr_eventtype", "").lower()
            radarr_event = env.get("radarr_eventtype", "").lower()
            if sonarr_event == "test" or radarr_event == "test":
                logger.info("Test event received — configuration looks good.")
                self._respond(200, "OK")
                return

            # Persist the payload BEFORE responding 202. If we crashed/restarted
            # after responding but before processing, Sonarr would already have
            # treated the hook as delivered and never retry — the persistent
            # queue is what saves the work across container lifecycles.
            try:
                config = Config.from_env()
            except ValueError as exc:
                self._respond(500, str(exc))
                return
            _get_pending_queue(config).push({"type": "hook", "env": env})
            self._respond(202, "Accepted — queued for background processing.")
        elif parsed.path == "/drain":
            if not self._authorized():
                return
            self._handle_drain()
        elif parsed.path == "/recheck":
            if not self._authorized():
                return
            self._handle_recheck()
        else:
            self._respond(404, "Not found.")

    def do_DELETE(self):
        parsed = urlparse(self.path)
        if parsed.path == "/queue":
            if not self._authorized():
                return
            self._handle_queue_delete()
        elif parsed.path == "/pending":
            if not self._authorized():
                return
            self._handle_pending_delete()
        else:
            self._respond(404, "Not found.")

    # ------------------------------------------------------------------
    # Endpoint handlers
    # ------------------------------------------------------------------

    def _handle_status(self) -> None:
        try:
            config = Config.from_env()
        except ValueError as exc:
            self._respond(500, str(exc))
            return

        limiter_state = DownloadLimiter(config.cache_dir / "daily_limit.json")._load()
        today = datetime.now().strftime("%Y-%m-%d")
        if limiter_state.get("date") == today:
            count = limiter_state.get("count", 0)
        else:
            count = 0
        limit = DownloadLimiter.DAILY_LIMIT
        queue = _get_retry_queue(config)
        queued = len(queue.load())
        pending = _get_pending_queue(config).size()
        now = datetime.now()
        next_drain = (now + timedelta(days=1)).replace(
            hour=0, minute=5, second=0, microsecond=0
        )
        recent = DecisionLog(
            config.cache_dir / "decisions.json", config.history_size
        ).recent(limit=20)
        data = {
            "date": today,
            "downloads_today": count,
            "limit": limit,
            "remaining": max(0, limit - count),
            "retry_queue": queued,
            "pending_queue": pending,
            # Files that had no description when they arrived and are looked for again.
            "watching": len(_watch_list(config).entries()),
            "next_drain": next_drain.strftime("%Y-%m-%dT%H:%M:%S"),
            "current_job": _current_job,
            # Set while the current job waits for the server to free memory
            # before running an alignment again (see host_memory).
            "waiting_for_memory": host_memory.current_wait(),
            "recent_decisions": recent,
        }

        accept = self.headers.get("Accept", "")
        parsed = urlparse(self.path)
        fmt = parse_qs(parsed.query).get("format", [None])[0]
        if fmt == "json" or ("text/html" not in accept and fmt != "html"):
            self._respond_json(200, data)
        else:
            self._respond_html(200, _render_status_html(data))

    def _handle_outcome(self, params: dict) -> None:
        """What became of one file. Read-only, like /status and /queue."""
        path_str = params.get("path", "").strip()
        if not outcome_key(path_str):
            self._respond(400, "path is required.")
            return
        try:
            config = Config.from_env()
        except ValueError as exc:
            self._respond(500, str(exc))
            return
        self._respond_json(200, _outcome_for(config, path_str))

    def _handle_watching(self) -> None:
        """The files still waiting for a description. Read-only, like /status."""
        try:
            config = Config.from_env()
        except ValueError as exc:
            self._respond(500, str(exc))
            return
        self._respond_json(200, [_waiting_as_read(waiting) for waiting in _watch_list(config).entries()])

    def _handle_recheck(self) -> None:
        """Run the watch list's daily pass now instead of at 00:05."""
        try:
            config = Config.from_env()
        except ValueError as exc:
            self._respond(500, str(exc))
            return
        if config.watch_days <= 0:
            self._respond(200, "The watch list is switched off (DESCRIBARR_WATCH_DAYS=0).")
            return
        _get_pending_queue(config).push({"type": "recheck"})
        self._respond(202, "Accepted. The background worker will look over the watch list.")

    def _handle_queue_get(self) -> None:
        try:
            config = Config.from_env()
        except ValueError as exc:
            self._respond(500, str(exc))
            return
        items = _get_retry_queue(config).load()
        self._respond_json(200, items)

    def _handle_queue_delete(self) -> None:
        try:
            config = Config.from_env()
        except ValueError as exc:
            self._respond(500, str(exc))
            return
        queue = _get_retry_queue(config)
        n = len(queue.load())
        queue.clear()
        self._respond(200, f"Cleared {n} item(s) from retry queue.")

    def _handle_pending_get(self) -> None:
        """The work waiting for the worker, in order, then what it has claimed."""
        try:
            config = Config.from_env()
        except ValueError as exc:
            self._respond(500, str(exc))
            return
        pending = _get_pending_queue(config)
        self._respond_json(200, {"pending": pending.load(), "inflight": pending.inflight()})

    def _handle_pending_delete(self) -> None:
        """Stop a run: drop everything waiting; the current job finishes.

        ``DELETE /queue`` empties only the daily-limit retry queue, which is
        not where a directory retry's hundreds of episodes wait (2026-10-10).
        """
        try:
            config = Config.from_env()
        except ValueError as exc:
            self._respond(500, str(exc))
            return
        n = _get_pending_queue(config).clear()
        self._respond(200, f"Cleared {n} pending item(s); the current job will finish.")

    def _handle_drain(self) -> None:
        try:
            config = Config.from_env()
        except ValueError as exc:
            self._respond(500, str(exc))
            return
        queue = _get_retry_queue(config)
        if not queue.load():
            self._respond(200, "Retry queue is empty — nothing to drain.")
            return
        _get_pending_queue(config).push({"type": "drain"})
        self._respond(202, "Accepted — drain queued for the background worker.")

    def _handle_retry(self, params: dict) -> None:
        title = params.get("title", "").strip()
        path_str = params.get("path", "").strip()
        dir_str = params.get("dir", "").strip()
        season_str = params.get("season", "").strip()
        episode_str = params.get("episode", "").strip()
        year_str = params.get("year", "").strip()
        # force=1 re-searches even episodes remembered as having no source.
        # The single-file path= form is already an explicit "try this again"
        # and bypasses that memory unconditionally.
        force = params.get("force", "").strip().lower() in {"1", "true", "yes", "on"}

        if not (path_str or dir_str):
            self._respond(400, "Provide path= (single file) or dir= (season or show directory)")
            return

        inferred = _infer_retry_params(path_str, dir_str)
        episode_str_given = bool(episode_str)
        title = title or inferred.get("title", "")
        year_str = year_str or inferred.get("year", "")
        season_str = season_str or inferred.get("season", "")
        episode_str = episode_str or inferred.get("episode", "")

        if not title:
            self._respond(
                400,
                "Could not infer title from path. Pass title= explicitly, or use a "
                "Sonarr-style /tv/<series>/Season N/<file> or Radarr-style "
                "/movies/<title (year)>/<file> layout.",
            )
            return

        try:
            config = Config.from_env()
        except ValueError as exc:
            self._respond(500, str(exc))
            return
        pending = _get_pending_queue(config)

        # Single-file retry (one episode or one movie).
        if path_str:
            if season_str and episode_str:
                try:
                    s, e = int(season_str), int(episode_str)
                except ValueError:
                    self._respond(400, "season and episode must be integers")
                    return
                item = {
                    "type": "retry_episode",
                    "title": title,
                    "path": path_str,
                    "season": s,
                    "episode": e,
                }
                if year_str:
                    item["series_year"] = year_str
                # A multi-episode file is described with every covered
                # episode's AD; an explicit episode= means just that one.
                if not episode_str_given and inferred.get("extra_episodes"):
                    item["extra_episodes"] = inferred["extra_episodes"]
                pending.push(item)
                label = f"S{s:02d}E{e:02d} of {title!r}"
            else:
                # A title that carries its own year, as a film's label does
                # ("Forrest Gump (1994)", sent so by the host monitor on
                # 2026-11-01), was searched as "Forrest Gump (1994) (1994)" once
                # the folder's year was added. The year moves to where it
                # belongs; a title whose year disagrees with year= is kept whole.
                bare_title, title_year = _split_title_year(title)
                if title_year and year_str in ("", title_year):
                    title = bare_title
                    year_str = title_year
                pending.push({
                    "type": "retry_movie",
                    "title": title,
                    "path": path_str,
                    "year": year_str,
                })
                year_label = f" ({year_str})" if year_str else ""
                label = f"movie {title!r}{year_label}"
            self._respond(202, f"Accepted — queued {label}, check container logs for progress")
            return

        # Directory retry (whole season or whole show).
        if dir_str:
            scan_dir = Path(dir_str)
            if not scan_dir.is_dir():
                self._respond(400, f"Directory does not exist: {dir_str}")
                return
            season_filter: Optional[int] = None
            if season_str:
                try:
                    season_filter = int(season_str)
                except ValueError:
                    self._respond(400, "season must be an integer")
                    return
            item = {
                "type": "retry_dir",
                "title": title,
                "dir": str(scan_dir),
                "season": season_filter,
            }
            if year_str:
                # An explicit year= (or a folder suffix) outranks whatever the
                # worker can read off each file.
                item["year"] = year_str
            if force:
                item["force"] = True
            pending.push(item)
            label = f"season {season_filter} of {title!r}" if season_filter else f"all seasons of {title!r}"
            self._respond(202, f"Accepted — queued {label}, check container logs for progress")
            return

        self._respond(400, "Provide path= (single file) or dir= (season or show directory)")

    # ------------------------------------------------------------------
    # Response helpers
    # ------------------------------------------------------------------

    def _respond(self, code: int, message: str) -> None:
        body = message.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _respond_json(self, code: int, data) -> None:
        body = json.dumps(data, indent=2).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _respond_html(self, code: int, html: str) -> None:
        body = html.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _caller(self) -> str:
        """Best-known origin of this request.

        Through Traefik ``client_address`` is always the proxy's container IP,
        which identifies nothing; the forwarded header carries the real client.
        Requests from inside the container (cron helpers hitting localhost)
        have no forwarded header and report 127.0.0.1, which is exactly the
        distinction worth logging — without it a mystery /retry cannot be
        attributed at all (2026-09-22)."""
        headers = getattr(self, "headers", None)
        forwarded = headers.get("X-Forwarded-For", "") if headers else ""
        if forwarded:
            return forwarded.split(",")[0].strip()
        address = getattr(self, "client_address", None)
        return address[0] if address else "-"

    def log_message(self, fmt, *args):
        logger.info("%s " + fmt, self._caller(), *args)


def _render_decisions_rows(decisions: list[dict]) -> str:
    """Render the recent-decisions table rows, escaping every metadata-derived
    field (titles/details originate from Sonarr/Radarr, i.e. TheTVDB/TMDB)."""
    if not decisions:
        return '      <tr><td colspan="5">No decisions recorded yet.</td></tr>'
    rows = []
    for d in decisions:
        score = d.get("score")
        score_str = f"{score:.0f}%" if isinstance(score, (int, float)) else "—"
        rows.append(
            "      <tr>"
            f"<td>{html.escape(str(d.get('ts', '')))}</td>"
            f"<td>{html.escape(str(d.get('title', '')))}</td>"
            f"<td>{html.escape(str(d.get('outcome', '')))}</td>"
            f"<td>{score_str}</td>"
            f"<td>{html.escape(str(d.get('detail', '') or ''))}</td>"
            "</tr>"
        )
    return "\n".join(rows)


def _render_status_html(data: dict) -> str:
    """Render a semantic, screen-reader-friendly status page: heading
    hierarchy for jump-by-heading, real tables with row/column headers, and no
    full-page auto-refresh (which would reset a screen reader to the top every
    tick). Poll ``/status?format=json`` for live data."""
    job = data["current_job"]
    if job:
        jtype = job.get("type", "")
        if jtype == "movie":
            year = f" ({job['year']})" if job.get("year") else ""
            job_label = f"{job['title']}{year}"
        elif jtype == "episode":
            job_label = f"{job['title']} S{job['season']:02d}E{job['episode']:02d}"
        else:
            job_label = job.get("title", "unknown")
        # Titles come from Sonarr/Radarr metadata (TheTVDB, TMDB) we don't
        # control; escape before interpolating so a crafted title can't inject
        # markup into an admin's browser.
        current = (
            f"{html.escape(job_label)} — running for "
            f"{html.escape(_elapsed(job['started_at']))}"
        )
        waiting = data.get("waiting_for_memory")
        if waiting:
            current += (
                f", waiting for the server to free {int(waiting['need_mb'])} MB "
                "of memory before it tries again"
            )
    else:
        current = "Idle"

    next_drain_dt = datetime.fromisoformat(data["next_drain"])
    next_drain_str = next_drain_dt.strftime("%b %-d at %-I:%M %p")
    decisions = data.get("recent_decisions", [])
    decisions_rows = _render_decisions_rows(decisions)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>describarr status</title>
  <style>
    body {{ font-family: system-ui, sans-serif; max-width: 900px; margin: 2rem auto; padding: 0 1rem; color: #111; }}
    h1 {{ margin-bottom: 0.25rem; }}
    .subtitle {{ color: #666; margin-top: 0; }}
    table {{ border-collapse: collapse; width: 100%; margin: 0.4rem 0 1.6rem; }}
    th, td {{ text-align: left; padding: 0.4rem 0.6rem; border-bottom: 1px solid #ddd; vertical-align: top; }}
    caption {{ text-align: left; font-weight: 600; margin-bottom: 0.3rem; }}
    .footer {{ color: #888; font-size: 0.85rem; margin-top: 1.5rem; }}
  </style>
</head>
<body>
  <h1>describarr</h1>
  <p class="subtitle">Audio description sync &mdash; {html.escape(data['date'])}</p>

  <h2>Currently converting</h2>
  <p role="status" aria-live="polite">{current}</p>

  <h2>Queues &amp; downloads</h2>
  <table>
    <caption>Current queue and download-cap state</caption>
    <tbody>
      <tr><th scope="row">Downloads today</th><td>{data['downloads_today']} of {data['limit']} ({data['remaining']} remaining)</td></tr>
      <tr><th scope="row">Pending queue</th><td>{data['pending_queue']} (webhooks &amp; retries waiting)</td></tr>
      <tr><th scope="row">Retry queue</th><td>{data['retry_queue']} (next drain {html.escape(next_drain_str)})</td></tr>
    </tbody>
  </table>

  <h2>Recent decisions</h2>
  <table>
    <caption>Last {len(decisions)} accept / reject / skip decisions, newest first</caption>
    <thead>
      <tr><th scope="col">Time</th><th scope="col">Title</th><th scope="col">Outcome</th><th scope="col">Score</th><th scope="col">Detail</th></tr>
    </thead>
    <tbody>
{decisions_rows}
    </tbody>
  </table>

  <p class="footer">Reload to refresh &middot; <a href="/status?format=json">JSON</a></p>
</body>
</html>"""


def _dispatch(env: dict[str, str]) -> dict | None:
    """Run the requested job. Returns an outcome dict for notification,
    or None for events that should not trigger a notification (test / unknown)."""
    sonarr_event = env.get("sonarr_eventtype", "").lower()
    radarr_event = env.get("radarr_eventtype", "").lower()

    if sonarr_event == "test" or radarr_event == "test":
        logger.info("Test event received — configuration looks good.")
        return None

    try:
        config = Config.from_env()
    except ValueError as exc:
        logger.error("%s", exc)
        return None

    if sonarr_event == "download":
        return _sonarr(config, env)
    if radarr_event == "download":
        return _radarr(config, env)

    logger.error(
        "No recognised event type. Got sonarr_eventtype=%r radarr_eventtype=%r",
        sonarr_event, radarr_event,
    )
    return None


def _sonarr(config: Config, env: dict[str, str]) -> dict | None:
    series_title = env.get("sonarr_series_title", "").strip()
    series_year = env.get("sonarr_series_year", "").strip()
    season_str = env.get("sonarr_episodefile_seasonnumber", "0").strip()
    episode_str = env.get("sonarr_episodefile_episodenumbers", "1").strip()
    file_path_str = env.get("sonarr_episodefile_path", "").strip()
    # Sonarr joins a multi-episode file's titles with "|"; the first belongs
    # to the primary episode, the one whose donor is aligned.
    episode_title = env.get("sonarr_episodefile_episodetitles", "").split("|")[0].strip()
    # And its air dates with ","; an older hook script sends none, and the
    # lookup then asks Sonarr.
    air_date = re.split(r"[,|]", env.get("sonarr_episodefile_episodeairdates", ""))[0].strip()

    if not series_title or not file_path_str:
        logger.error("Missing required Sonarr fields.")
        return None

    video_path = Path(file_path_str)
    if not video_path.is_file():
        logger.error("Video file does not exist: %s", video_path)
        return None

    try:
        season = int(season_str)
    except ValueError:
        logger.error("Could not parse season: %r", season_str)
        return None

    # Sonarr sends a comma-separated list when one file holds multiple episodes
    # (e.g. an S01E01E02 double-length). We need to mark every covered episode
    # as described/queued, not just the first one.
    try:
        episodes = [int(part.strip()) for part in episode_str.split(",") if part.strip()]
    except ValueError:
        logger.error("Could not parse episode list: %r", episode_str)
        return None
    if not episodes:
        logger.error("No episode numbers in Sonarr payload: %r", episode_str)
        return None

    primary_episode = episodes[0]
    extra_episodes = episodes[1:]
    if not extra_episodes:
        label = f"{series_title} S{season:02d}E{primary_episode:02d}"
    else:
        ep_label = "".join(f"E{e:02d}" for e in episodes)
        label = f"{series_title} S{season:02d}{ep_label}"

    client = _get_client(config)
    try:
        with _set_current_job({"type": "episode", "title": series_title, "season": season, "episode": primary_episode, "path": str(video_path)}):
            described, reason = process_episode(
                client, config, video_path,
                series_title, season, primary_episode,
                extra_episodes=extra_episodes,
                series_year=series_year,
                episode_title=episode_title,
                air_date=air_date,
            )
    except DailyLimitReached:
        # ONE retry item carries the full episode list so the drain runs ONE
        # alignment and marks every covered episode done. Queueing per-episode
        # entries under the same video_path used to (a) silently lose E02..N
        # to the video_path-only dedup, and (b) — if dedup were ever loosened
        # — destructively re-align the merged file once per episode.
        _get_retry_queue(config).add_episodes(
            series_title, season, episodes, str(video_path), series_year=series_year,
            episode_title=episode_title,
        )
        return {"label": label, "outcome": "queued", "path": str(video_path),
                "group": show_group(series_title)}
    return {
        "label": label,
        "outcome": _episode_outcome(described, reason),
        "reason": reason,
        "path": str(video_path),
        "group": show_group(series_title),
        # An import is a file nobody has heard about yet: one that carries its
        # own description is news to everyone, as a description added here is.
        "arrived": True,
    }


def _radarr(config: Config, env: dict[str, str]) -> dict | None:
    movie_title = env.get("radarr_movie_title", "").strip()
    movie_year = env.get("radarr_movie_year", "").strip()
    file_path_str = env.get("radarr_moviefile_path", "").strip()

    if not movie_title or not file_path_str:
        logger.error("Missing required Radarr fields.")
        return None

    video_path = Path(file_path_str)
    if not video_path.is_file():
        logger.error("Video file does not exist: %s", video_path)
        return None

    label = f"{movie_title} ({movie_year})" if movie_year else movie_title
    client = _get_client(config)
    try:
        with _set_current_job({"type": "movie", "title": movie_title, "year": movie_year, "path": str(video_path)}):
            described, reason = process_movie(client, config, video_path, movie_title, movie_year)
    except DailyLimitReached:
        _get_retry_queue(config).add_movie(movie_title, movie_year, str(video_path))
        return {"label": label, "outcome": "queued", "path": str(video_path), "group": FILMS}
    return {
        "label": label,
        "outcome": _episode_outcome(described, reason),
        "reason": reason,
        "path": str(video_path),
        "group": FILMS,
    }


def _episode_outcome(described: bool, reason: Optional[str]) -> str:
    """Map a (described, reason) pair onto a notification/decision outcome.

    ``described=True`` with the ALREADY_DESCRIBED sentinel means the guard in
    process_episode/process_movie found an existing AD track and returned
    without doing anything. Reporting that as "described" claims a publish that
    never happened. An EngineFailure reason is an error, not a rejection.
    """
    if not described:
        return "error" if isinstance(reason, EngineFailure) else "no_match"
    return "already_described" if reason == ALREADY_DESCRIBED else "described"


def _queued_path(item: dict) -> str:
    """The file a pending item is for, whichever way it was queued."""
    if item.get("type") in ("retry_movie", "retry_episode", "recheck_episode"):
        return item.get("path", "")
    env = item.get("env") or {}
    return env.get("radarr_moviefile_path") or env.get("sonarr_episodefile_path") or ""


def _outcome_for(config: Config, path_str: str) -> dict:
    """The state of one file, as a client reads it.

    Being worked on, then waiting its turn, then how it last ended, in that
    order: a file asked for again after a miss is waiting, not missed. A
    ``no_match`` with a reason is a candidate that was found and refused, which
    a client says differently from finding nothing at all. See `outcome_log`.
    """
    wanted = outcome_key(path_str)
    job = _current_job
    if job and outcome_key(job.get("path", "")) == wanted:
        return {"state": "working", "detail": "", "at": job.get("started_at", "")}
    pending = _get_pending_queue(config)
    # Claimed but not yet the current job: logging in, or searching, before
    # the work that sets it has begun.
    if any(outcome_key(_queued_path(item)) == wanted for item in pending.inflight()):
        return {"state": "working", "detail": "", "at": ""}
    for item in pending.load():
        if outcome_key(_queued_path(item)) == wanted:
            retry_at = PendingQueue.ready_at(item)
            detail = "The description source is unavailable; waiting to retry." if retry_at else ""
            return {"state": "queued", "detail": detail, "at": "", "retryAt": retry_at or None}
    if any(outcome_key(item.get("video_path", "")) == wanted
           for item in _get_retry_queue(config).load()):
        return {"state": "queued",
                "detail": "Waiting for the next day's download allowance.", "at": ""}
    entry = OutcomeLog.in_cache(config.cache_dir).get(path_str)
    if entry is None:
        return {"state": "unknown", "detail": "", "at": ""}
    outcome = entry.get("outcome", "")
    detail = entry.get("detail", "")
    state = "rejected" if outcome == "no_match" and detail else outcome
    return {"state": state, "detail": detail, "at": entry.get("at", "")}


# Per-show record of episodes no source could cover, beside that show's
# .done ledger in the cache. Dot-prefixed to match .done_sNN.json so a cache
# listing stays readable.
_NOMATCH_FILENAME = ".nomatch.json"


# ------------------------------------------------------------------
# Worker handlers — called one at a time by _worker_loop, never concurrently.
# ------------------------------------------------------------------

_OUTCOME_MESSAGES = {
    "described": "Described.",
    "already_described": "Already had an audio description — left alone.",
    "no_match": "No audio description found.",
    "queued": "Description queued (AudioVault daily limit reached).",
    "error": "describarr hit an error — check its logs.",
    # A miss whose file is on the watch list. Not an outcome that is recorded
    # (the logs keep "no_match"); only what the notice says. "Found" read as
    # final, and the operator could not tell a miss that is looked for again
    # from one that is not (2026-12-09).
    "waiting": "No audio description yet. describarr will keep looking and will say when one turns up.",
}

# What a refusal adds when its file is on the watch list.
_KEEP_LOOKING = "describarr will keep looking for another."

# A file Sonarr has just imported that carries its own description: a release
# posted with one. Said as a description, to everyone who hears of those.
_ARRIVED_MESSAGE = "Arrived with its own audio description."

# A no_match that carries a reason is a donor that was found and refused. It
# used to read "Added — no audio description available", which is false (one
# was found) and sent a listener looking for a description that exists; and
# "Added" was wrong for every retry (2026-09-26).
_REFUSED_MESSAGE = (
    "Found an audio description, but it did not line up with this copy, "
    "so the file was left alone."
)


def _plain_reason(reason: str) -> str:
    """A refusal's detail in words: the gate's metric dump becomes its match score."""
    m = re.match(r"similarity (\d+(?:\.\d+)?)%", reason)
    if m:
        return f"match score {float(m.group(1)):.0f}%"
    if reason.startswith("No obvious cause from energy analysis"):
        return "the sound did not match"
    return reason


def _joined(names) -> str:
    """"A", "A and B", "A, B and C"."""
    names = list(names)
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _refusal_message(reason: Refusal, keep_looking: bool = False) -> str:
    """A refusal in words, saying how many recordings were tried and from where.

    "Tried 3 audio descriptions (2 from AudioVault, 1 from <a source's label>);
    none lined up with this copy, so the file was left alone. (match score 2%)": the
    old one-description wording read as if the second catalogue was never asked.
    *keep_looking* adds that the file is looked for again, ahead of the cause,
    which stays last (a summary reads the cause from the end).
    """
    counts: dict[str, int] = {}
    for source in reason.sources:
        counts[source] = counts.get(source, 0) + 1
    total = len(reason.sources)
    if total <= 1 and not reason.nearby:
        where = f" on {reason.sources[0]}" if total == 1 else ""
        head = (f"Found an audio description{where}, but it did not line up with this "
                "copy, so the file was left alone.")
    else:
        breakdown = ", ".join(f"{n} from {source}" for source, n in counts.items())
        nearby = (f" and {reason.nearby} more filed near this episode, in case the "
                  "catalogue mislabelled it") if reason.nearby else ""
        head = (f"Tried {total} audio description{'s' if total != 1 else ''} ({breakdown})"
                f"{nearby}; none lined up with this copy, so the file was left alone.")
    same = [source for source in dict.fromkeys(reason.same)]
    if same:
        head += f" {_joined(same)} had the same recording."
    if keep_looking:
        head += f" {_KEEP_LOOKING}"
    return f"{head} ({_plain_reason(reason)})"


def _notify_message(outcome: str, reason: Optional[str]) -> str:
    """The Pushover body for an outcome."""
    if isinstance(reason, DamagedSource):
        return f"The file was left alone: {reason}."
    if outcome == "waiting":
        if isinstance(reason, Refusal):
            return _refusal_message(reason, keep_looking=True)
        return _OUTCOME_MESSAGES["waiting"]
    if outcome == "no_match" and isinstance(reason, Refusal):
        return _refusal_message(reason)
    if outcome == "no_match" and reason:
        return f"{_REFUSED_MESSAGE} ({_plain_reason(reason)})"
    base = _OUTCOME_MESSAGES.get(outcome, outcome)
    return f"{base} ({reason})" if reason else base


def _log_terminal_decision(config: Config, label: str, outcome: str, reason: Optional[str],
                           path: str | Path | None = None) -> None:
    """Record a terminal outcome that had no alignment attempt of its own.

    ``_align_and_keep`` already logs described/rejected/failed with scores, so
    logging here would double-count them; we only add queued / error / a
    genuine no-candidate no_match (reason is None ⇒ nothing to align was
    found; a set reason means a rejection was already logged)."""
    if outcome == "described":
        return
    if outcome == "no_match" and reason:
        return
    if isinstance(reason, EngineFailure):
        return  # the failed attempt is already logged
    try:
        DecisionLog(
            config.cache_dir / "decisions.json", config.history_size,
            history_dir=history_dir(config.cache_dir),
        ).append({
            "title": label, "outcome": outcome, "detail": reason or "",
            "video": str(path) if path else None,
        })
    except Exception:
        logger.debug("Terminal decision-log write failed.", exc_info=True)


def _said_outcome(config: Config, outcome: str, reason: Optional[str],
                  path: str | Path | None, arrived: bool) -> str:
    """The outcome a notice is worded and counted as, which the logs do not record.

    A miss whose file is on the watch list is "waiting": it will be looked for
    again. An import that carries its own description is "described" to those
    who hear of descriptions; any other file found already described stays
    the operator's "already_described".
    """
    if outcome == "already_described" and arrived:
        return "described"
    if outcome == "no_match" and path and (reason is None or isinstance(reason, Refusal)):
        try:
            if _watch_list(config).get(path) is not None:
                return "waiting"
        except Exception:
            logger.debug("Could not read the watch list for a notice.", exc_info=True)
    return outcome


def _notify_outcome(
    config: Config, label: str, outcome: str, reason: Optional[str] = None,
    path: str | Path | None = None, group: Optional[str] = None, arrived: bool = False,
) -> None:
    """Send the Pushover for an outcome (with the specific cause appended when
    known), or hold it for its show's summary; record the terminal decision
    for the /status audit trail, and, where the file is known, keep it as that
    file's latest for /outcome. Only the notification waits.

    *group* is the show (`show_group`) or `FILMS`; read from the label when
    not given. See `held_notifications`. *arrived* marks a file Sonarr has
    just imported (see `_said_outcome`)."""
    if reason == ALREADY_DESCRIBED:
        # The sentinel is a signal to this function, not prose for the operator.
        reason = None
    # What is recorded stays `outcome`; `said` is only how the notice puts it.
    said = _said_outcome(config, outcome, reason, path, arrived)
    message = _ARRIVED_MESSAGE if said != outcome and said == "described" else _notify_message(said, reason)
    held = _held_notifications(config)
    group = group or _notify_group(label)
    now = time.time()
    described_file = str(path) if path and said == "described" else None
    if held.offer(group, label, said, message, now, path=described_file):
        unsent = Due(group, last=now)
        if not notify.send(f"describarr: {label}", message):
            unsent.operator, unsent.operator_since = [entry(label, said, message)], now
        # Everyone who asked to hear about new descriptions, through the homelab hub.
        if said == "described" and not notify.send_hub(
                "described", "Audio description added", label):
            unsent.everyone, unsent.everyone_since = [label], now
        # And Jellyfin, which tells its own users who asked, finding the file by its path.
        if described_file and not notify.send_jellyfin_described([described_file], label):
            unsent.jellyfin, unsent.jellyfin_since = [{"label": label, "path": described_file}], now
        if unsent.operator or unsent.everyone or unsent.jellyfin:
            held.put_back(unsent)
    _log_terminal_decision(config, label, outcome, reason, path=path)
    if path:
        OutcomeLog.in_cache(config.cache_dir).record(
            path, outcome, detail=reason or "", label=label)


def _held_notifications(config: Config) -> HeldNotifications:
    return HeldNotifications.in_cache(
        config.cache_dir, config.notify_quiet_minutes, config.notify_max_wait_minutes)


# An episode's label, "Friends S04E10" or "Friends S02E12E13": the show and the code.
_EPISODE_LABEL_RE = re.compile(r"^(.+?) (S\d+(?:E\d+)+)$")
_EPISODE_CODE_RE = re.compile(r"^S(\d+)((?:E\d+)+)$")


def _notify_group(label: str) -> str:
    """The group an outcome is held in, read from its label."""
    m = _EPISODE_LABEL_RE.match(label)
    return show_group(m.group(1)) if m else FILMS


def _send_held_notifications(config: Config, now: Optional[float] = None) -> None:
    """Send every held summary that is due: the operator's by Pushover, and
    what was described to everyone through the hub. What could not be sent
    is put back for the next check."""
    held = _held_notifications(config)
    for due in held.due(time.time() if now is None else now):
        name = group_name(due.group)
        if due.operator:
            title, body = _held_summary(due.group, due.operator)
            if notify.send(title, body):
                logger.info("Sent the held notifications for %s: %s",
                            name, _held_counts(due.operator))
                due.operator = []
        if due.everyone:
            if notify.send_hub("described", "Audio description added",
                               _everyone_summary(due.group, due.everyone)):
                logger.info("Told the hub about %d described for %s.",
                            len(set(due.everyone)), name)
                due.everyone = []
        if due.jellyfin:
            if _tell_jellyfin(due.group, due.jellyfin):
                due.jellyfin = []
        if due.operator or due.everyone or due.jellyfin:
            held.put_back(due)


def _tell_jellyfin(group: str, items: list[dict]) -> bool:
    """One group's described files, to Jellyfin, in the sentence the hub gets.
    False when it is worth trying again."""
    summary = _everyone_summary(group, [item["label"] for item in items])
    if not notify.send_jellyfin_described([item["path"] for item in items], summary):
        return False
    logger.info("Told Jellyfin about %d described for %s.",
                len({item["path"] for item in items}), group_name(group))
    return True


# A summary lists problems first, so one cut to Pushover's length keeps them;
# its count line leads with what was described.
_HELD_LINE_ORDER = ("error", "no_match", "waiting", "queued", "described", "already_described")
_HELD_COUNT_WORDS = {
    "described": "described",
    "already_described": "already described",
    "no_match": "no match",
    "waiting": "still waiting",
    "queued": "queued",
    "error": "failed",
}


def _held_counts(entries: list[dict]) -> str:
    """ "36 described, 1 no match." """
    counts: dict[str, int] = {}
    for entry in entries:
        counts[entry["outcome"]] = counts.get(entry["outcome"], 0) + 1
    order = [*_HELD_COUNT_WORDS, *(o for o in counts if o not in _HELD_COUNT_WORDS)]
    return ", ".join(
        f"{counts[o]} {_HELD_COUNT_WORDS.get(o, o)}" for o in order if o in counts) + "."


def _held_summary(group: str, entries: list[dict]) -> tuple[str, str]:
    """The operator's Pushover for a group's held outcomes.

    One outcome reads exactly as it would have alone. More are counted, then
    listed a line per distinct message, the episodes that share it run
    together: "S04E11 to E24, S05E01 to E22: Described."
    """
    if len(entries) == 1:
        return f"describarr: {entries[0]['label']}", entries[0]["message"]
    if group == FILMS:
        title = f"describarr: {len(entries)} more films"
    else:
        title = f"describarr: {group_name(group)}, {len(entries)} more"
    # A note several episodes share collapses into one line; one episode's
    # keeps its detail. Call the Midwife's summaries listed every episode's
    # "different cut" spans on a line of its own, and Pushover's limit cut
    # them off before the line saying two files held other episodes
    # (2026-11-04).
    shared = {kind for kind, pattern in _SHARED_NOTES.items()
              if sum(1 for entry in entries if _only_note(entry["message"], pattern)) >= 2}
    lines: dict[tuple[str, str], list[str]] = {}
    for entry in entries:
        message = _summary_message(entry, shared)
        lines.setdefault((entry["outcome"], message), []).append(entry["label"])
    rank = {outcome: i for i, outcome in enumerate(_HELD_LINE_ORDER)}
    ordered = sorted(lines.items(), key=lambda line: (rank.get(line[0][0], -1), _line_weight(line[0][1])))
    body = "\n".join([_held_counts(entries)] + [
        f"{_held_names(group, labels)}: {message}" for (_, message), labels in ordered])
    return title, _cut(body, notify.MESSAGE_LIMIT)


# A described file that matched the recording filed under another episode
# carries workflow.py's note naming that recording. Listed a line each, one
# release numbered one episode behind told the operator the same thing 60
# times (Friends Seasons 6, 9 and 10, 2026-10-04); in a summary they share a
# line that says what the files have in common.
_FILED_AS_RE = re.compile(
    r"(?:^Described\. \(|; )matched the recording filed as (['\"])(?P<name>.+)\1, so the "
    r"catalogue, or this file, names a different episode\)$")
_FILED_AS_NOTE = ("Described. (matched the recording filed as {quote}{name}{quote}, so the "
                  "catalogue, or this file, names a different episode)")
# Notes whose wording differs per file only in where the gaps fall, and the
# line several episodes share instead.
_SHARED_NOTES = {
    "different_cut": re.compile(r"^Described\. \(AD source is a different cut: "),
    "partial": re.compile(r"^Described\. \(description covers only part of the picture: "),
}
_SHARED_LINES = {
    "different_cut": ("Described, but each recording comes from a different cut, so a few "
                      "minutes of each picture have no description."),
    "partial": "Described, but each description covers only part of the picture.",
}
# "S06E01" or "S01 E03", or the "6.01 Title" numbering some catalogues use
# (a two-digit episode with nothing before the season but a separator, so
# Mr. Robot's "eps1.1_..." is not read as a code).
_RECORDING_CODE_RE = re.compile(
    r"S(\d+)[\s._-]*E(\d+)|(?<![\w.])(\d{1,2})\.(\d{2})(?![\d.])", re.IGNORECASE)
# A refusal's own words count the recordings tried, which differ from file to
# file; in a summary refusals share a line per cause instead.
_REFUSAL_CAUSE_RE = re.compile(
    r"^(?:Found an audio description|Tried \d+ audio description).*\((?P<cause>[^()]*)\)$")


def _only_note(message: str, pattern: re.Pattern) -> bool:
    """Whether *message* carries *pattern*'s note and no wrong-episode note."""
    return bool(pattern.match(message)) and not _FILED_AS_RE.search(message)


def _line_weight(message: str) -> int:
    """Where a line goes among its outcome's: a file that may hold another
    episode first, then gaps in the description, then the rest."""
    if "names a different episode" in message or "may hold the episode" in message:
        return 0
    if message == _SHARED_LINES["partial"] or _SHARED_NOTES["partial"].match(message):
        return 1
    if message == _SHARED_LINES["different_cut"] or _SHARED_NOTES["different_cut"].match(message):
        return 2
    return 3


def _summary_message(entry: dict, shared: frozenset | set = frozenset()) -> str:
    """What a held outcome is listed under in a summary: its own message,
    unless it is one of the kinds whose wording differs per file only in detail.

    *shared* names the kinds of note (see _SHARED_NOTES) that several of the
    summary's episodes carry, and so share a line."""
    message = entry["message"]
    for kind in shared:
        if _only_note(message, _SHARED_NOTES[kind]):
            return _SHARED_LINES[kind]
    filed = _FILED_AS_RE.search(message)
    if filed:
        # A note ahead of it (a different cut, say) is dropped: which episode
        # the file holds is what the operator has to act on.
        message = _FILED_AS_NOTE.format(quote=filed.group(1), name=filed.group("name"))
        mine = _EPISODE_LABEL_RE.match(entry["label"])
        theirs = _RECORDING_CODE_RE.search(filed.group("name"))
        code = _EPISODE_CODE_RE.match(mine.group(2)) if mine else None
        episodes = [int(e) for e in re.findall(r"\d+", code.group(2))] if code else []
        # A double episode can rightly match the recording of either half.
        if theirs and len(episodes) == 1:
            filed_season = int(theirs.group(1) or theirs.group(3))
            filed_episode = int(theirs.group(2) or theirs.group(4))
            if filed_season == int(code.group(1)) and filed_episode != episodes[0]:
                return _shift_message(filed_episode - episodes[0])
        return message
    cause = _REFUSAL_CAUSE_RE.match(message)
    if cause:
        why = cause.group("cause")
        if re.fullmatch(r"match score \d+%", why):
            why = "match score too low"
        line = f"No recording lined up with this copy, so the file was left alone ({why})."
        return f"{line} {_KEEP_LOOKING}" if entry.get("outcome") == "waiting" else line
    return message


def _shift_message(delta: int) -> str:
    """ "Described, each with the recording filed one episode earlier: each
    file may hold the episode before the one its name says." Said without
    "ahead" or "behind", which two reviewers read opposite ways."""
    n = abs(delta)
    count = "one episode" if n == 1 else f"{n} episodes"
    way = "earlier" if delta < 0 else "later"
    holds = ("the episode " + ("" if n == 1 else f"{n} ")
             + ("before" if delta < 0 else "after") + " the one its name says")
    return f"Described, each with the recording filed {count} {way}: each file may hold {holds}."


def _everyone_summary(group: str, labels: list[str]) -> str:
    """What the hub tells everyone: what was described, without the workings."""
    labels = list(dict.fromkeys(labels))
    if len(labels) == 1:
        return labels[0]
    if group == FILMS:
        return _cut(", ".join(labels), notify.MESSAGE_LIMIT)
    return _cut(f"{group_name(group)}: {len(labels)} episodes, {_held_names(group, labels)}",
                notify.MESSAGE_LIMIT)


def _held_names(group: str, labels: list[str]) -> str:
    """The files a line is about: a show's as runs of episodes, films by name."""
    if group == FILMS:
        return ", ".join(dict.fromkeys(labels))
    prefix = group_name(group) + " "
    return _episode_runs([label.removeprefix(prefix) for label in labels])


def _episode_runs(codes: list[str]) -> str:
    """ "S04E11 to E24, S05E01" for episode codes. A double episode counts as
    both its episodes; anything that is not a code is named as it is."""
    episodes: set[tuple[int, int]] = set()
    others: list[str] = []
    for code in codes:
        m = _EPISODE_CODE_RE.match(code)
        if not m:
            others.append(code)
            continue
        season = int(m.group(1))
        episodes.update((season, int(e)) for e in re.findall(r"\d+", m.group(2)))
    runs: list[list[int]] = []  # [season, first, last]
    for season, episode in sorted(episodes):
        if runs and runs[-1][0] == season and runs[-1][2] == episode - 1:
            runs[-1][2] = episode
        else:
            runs.append([season, episode, episode])
    parts = [f"S{s:02d}E{a:02d}" if a == b else f"S{s:02d}E{a:02d} to E{b:02d}"
             for s, a, b in runs]
    return ", ".join(parts + list(dict.fromkeys(others)))


def _cut(text: str, limit: int) -> str:
    """*text* cut to *limit*, ending in an ellipsis when it was."""
    if len(text) <= limit:
        return text
    return text[: limit - 2].rstrip() + " …"


def _worker_handle_hook(item: dict, config: Config, pending: PendingQueue) -> None:
    env = item.get("env", {})
    result: dict | None = None
    errored = False
    try:
        result = _dispatch(env)
    except Exception as exc:
        if _is_transient(exc):
            raise  # bubble to _process_item so it re-queues
        logger.error("Unhandled error processing hook.", exc_info=True)
        errored = True

    if errored:
        label = _label_from_env(env)
        if label:
            _notify_outcome(config, label, "error", "unhandled error — check logs")
        return

    if not result:
        return

    _notify_outcome(
        config, result["label"], result["outcome"], result.get("reason"),
        path=result.get("path"), group=result.get("group"), arrived=bool(result.get("arrived")))


def _worker_handle_retry_episode(item: dict, config: Config, pending: PendingQueue) -> None:
    title = item["title"]
    path_str = item["path"]
    try:
        season = int(item["season"])
        episode = int(item["episode"])
        extra_episodes = [int(e) for e in item.get("extra_episodes") or []]
    except (KeyError, ValueError, TypeError):
        logger.error("retry_episode item malformed: %r", item)
        return

    video_path = Path(path_str)
    if not video_path.is_file():
        logger.error("Retry episode: file not found, dropping: %s", video_path)
        return
    # Items queued before the year travelled with them carry no series_year;
    # the disk layout still knows it.
    series_year = item.get("series_year") or _infer_series_year(
        _series_dir_of(video_path), video_path.name
    )

    client = _get_client(config)
    label = f"{title} S{season:02d}" + "".join(f"E{e:02d}" for e in [episode, *extra_episodes])
    try:
        with _set_current_job({"type": "episode", "title": title, "season": season, "episode": episode, "path": str(video_path)}):
            described, reason = process_episode(
                client, config, video_path, title, season, episode,
                extra_episodes=extra_episodes, series_year=series_year,
                # A whole folder's misses do not join the watch list: a
                # library's old undescribed seasons would bury the new episodes.
                watch=not item.get("from_scan"),
            )
    except DailyLimitReached:
        _get_retry_queue(config).add_episodes(
            title, season, [episode, *extra_episodes], str(video_path), series_year=series_year,
        )
        _notify_outcome(config, label, "queued", path=video_path, group=show_group(title))
        return
    _remember_in_nomatch_cache(config, title, season, [episode, *extra_episodes], video_path,
                               described, reason)

    _notify_outcome(config, label, _episode_outcome(described, reason), reason, path=video_path,
                    group=show_group(title))


def _remember_in_nomatch_cache(config: Config, title: str, season: int, episodes: list[int],
                               video_path: Path, described: bool, reason) -> None:
    """Keep the show's record of episodes no source could cover in step with a look."""
    nomatch = NoMatchCache(
        config.cache_dir / "shows" / _safe_dirname(title) / _NOMATCH_FILENAME,
        config.nomatch_ttl_days,
    )
    keys = [NoMatchCache.key(season, e) for e in episodes]
    if described:
        # Whatever we believed about this episode is now out of date either way.
        for key in keys:
            nomatch.forget(key)
    elif reason is None:
        # reason is None ⇒ no candidate was found at all, as opposed to a
        # candidate that aligned badly and was rejected. Only the former is a
        # "nothing out there" result worth not re-asking; a rejection may well
        # succeed next time with a better donor.
        for key in keys:
            nomatch.record_miss(key, video_path)


# After a source failed one of the daily pass's looks, the rest of the pass is
# let go for this long: a source that is down would otherwise be asked, and
# time out, once for every waiting episode, with imports queued behind them.
_RECHECK_PAUSE_SECONDS = 3600
_recheck_paused_until = 0.0


def _worker_handle_recheck(item: dict, config: Config, pending: PendingQueue) -> None:
    """The watch list's daily pass: queue a look for each waiting episode whose turn it is.

    The catalogue is asked what it has added since the last pass, in one
    request, and a show it has added an entry for has its waiting episodes
    looked at whatever their turn. A catalogue that cannot be asked costs
    nothing but that: the pass goes by the schedule, and asks from the same
    day the next time. See `recheck` for the choosing.
    """
    watching = _watch_list(config)
    if not watching.enabled:
        return
    dropped = watching.prune()
    waiting = watching.entries()
    if not waiting:
        return
    today = datetime.now().date()
    with_news: set[str] = set()
    since = recheck.ask_since(watching.catalogue_checked(), today)
    try:
        added = _get_client(config).added_since("show", since)
    except Exception as exc:
        logger.warning("Could not ask AudioVault what it has added since %s (%s: %s); "
                       "looking by the schedule alone.", since.isoformat(), type(exc).__name__, exc)
    else:
        with_news = recheck.shows_with_news(waiting, added)
        watching.set_catalogue_checked(today.isoformat())
    # A look already queued (a pass asked for twice, or one still being worked through) is not queued again.
    queued = {queued_item.get("path") for queued_item in pending.load()
              if queued_item.get("type") == "recheck_episode"}
    chosen = [one for one in recheck.choose(waiting, today, with_news) if one["path"] not in queued]
    for one in chosen:
        pending.push({"type": "recheck_episode", "path": one["path"]})
    logger.info(
        "Watch list: %d waiting (%d dropped as gone or too old), %d to look at again%s.",
        len(waiting), dropped, len(chosen),
        f"; the catalogue has news of {_joined(sorted(with_news))}" if with_news else "",
    )


def _worker_handle_recheck_episode(item: dict, config: Config, pending: PendingQueue) -> None:
    """One waiting episode, looked for again. Says nothing when there is still nothing.

    The episode was told of as waiting when it was missed, so a look that
    finds nothing new is not news. A description is, and so is a recording
    that has turned up and been refused. A source that cannot be reached, or
    a day's downloads used up, leaves the episode for the next pass.
    """
    global _recheck_paused_until
    watching = _watch_list(config)
    waiting = watching.get(item.get("path", ""))
    if waiting is None:
        return  # described, replaced or dropped since the pass chose it
    video_path = Path(waiting["path"])
    if not video_path.is_file() or time.time() < _recheck_paused_until:
        return
    try:
        title = str(waiting["title"])
        season = int(waiting["season"])
        episodes = [int(number) for number in waiting["episodes"]]
        episode = episodes[0]
    except (KeyError, ValueError, TypeError, IndexError):
        logger.error("Watch list entry malformed, not looked at: %r", waiting)
        return
    label = _waiting_label(waiting)
    try:
        client = _get_client(config)
        with _set_current_job({"type": "episode", "title": title, "season": season,
                               "episode": episode, "path": str(video_path)}):
            # The title and the air date are asked of Sonarr afresh, so a
            # correction there reaches the list; the list keeps what it had
            # when Sonarr cannot say.
            described, reason = process_episode(
                client, config, video_path, title, season, episode,
                extra_episodes=episodes[1:], series_year=waiting.get("series_year", ""),
                recheck=True,
            )
    except DailyLimitReached:
        logger.info("%s: today's downloads are used up; it stays on the watch list.", label)
        return
    except Exception as exc:
        if not _is_transient(exc):
            raise
        _recheck_paused_until = time.time() + _RECHECK_PAUSE_SECONDS
        logger.warning("%s: a source could not be reached (%s); the rest of this pass is let "
                       "go, and the watch list is looked over again tomorrow.",
                       label, type(exc).__name__)
        return
    _remember_in_nomatch_cache(config, title, season, episodes, video_path, described, reason)
    if not described and reason is None:
        return
    _notify_outcome(config, label, _episode_outcome(described, reason), reason, path=video_path,
                    group=show_group(title))


def _waiting_as_read(waiting: dict) -> dict:
    """A watch list entry as /watching shows it: times as dates, the recordings tried and not kept counted."""
    def when(seconds) -> str:
        if not isinstance(seconds, (int, float)) or seconds <= 0:
            return ""
        return datetime.fromtimestamp(seconds).strftime("%Y-%m-%dT%H:%M:%S")

    copies = waiting.get("copies") or {}
    return {
        "path": waiting.get("path", ""),
        "title": waiting.get("title", ""),
        "season": waiting.get("season"),
        "episodes": waiting.get("episodes") or [],
        "episode_title": waiting.get("episode_title", ""),
        "air_date": waiting.get("air_date", ""),
        "waiting_since": when(waiting.get("added")),
        "last_look": when(waiting.get("last_look")),
        "looks": waiting.get("looks", 0),
        "recordings_tried": len(waiting.get("refused") or {}),
        "sonarr_searches": copies.get("searches", 0),
        "sonarr_last_search": when(copies.get("last_search")),
        "copies_asked_of_sonarr": [
            {"title": copy.get("title", ""), "at": when(copy.get("at"))}
            for copy in copies.get("asked") or []
        ],
        "sonarr_closed": copies.get("closed", ""),
    }


def _worker_handle_retry_movie(item: dict, config: Config, pending: PendingQueue) -> None:
    title = item["title"]
    path_str = item["path"]
    year_str = item.get("year", "") or ""

    video_path = Path(path_str)
    if not video_path.is_file():
        logger.error("Retry movie: file not found, dropping: %s", video_path)
        return

    client = _get_client(config)
    label = f"{title} ({year_str})" if year_str else title
    try:
        with _set_current_job({"type": "movie", "title": title, "year": year_str, "path": str(video_path)}):
            described, reason = process_movie(client, config, video_path, title, year_str)
    except DailyLimitReached:
        _get_retry_queue(config).add_movie(title, year_str, str(video_path))
        _notify_outcome(config, label, "queued", path=video_path, group=FILMS)
        return
    _notify_outcome(config, label, _episode_outcome(described, reason), reason, path=video_path,
                    group=FILMS)


def _merge_done_entries(show_cache_dir: Path, season: int, episodes: set) -> int:
    """Add *episodes* to the season's .done ledger, returning how many were new.

    Used when the files themselves prove an episode is described but the ledger
    never recorded it. ``total`` is preserved when present (and left at 0 for a
    legacy list-format file, which the next _mark_episode_done recomputes from
    the zip) so this cannot make a season look complete before it is.
    """
    done_path = show_cache_dir / f".done_s{season:02d}.json"
    total = 0
    existing: set = set()
    if done_path.exists():
        try:
            raw = json.loads(done_path.read_text())
        except (json.JSONDecodeError, ValueError, OSError):
            return 0
        if isinstance(raw, list):
            existing = set(raw)
        else:
            existing = set(raw.get("done", []))
            total = int(raw.get("total", 0))
    added = set(episodes) - existing
    if not added:
        return 0
    try:
        # A show whose episodes were all described elsewhere may have no cache
        # dir yet; _atomic_write_json writes a sibling .tmp and does not create
        # parents.
        done_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(done_path, {"total": total, "done": sorted(existing | added)})
    except OSError:
        logger.warning("Could not update done ledger %s", done_path, exc_info=True)
        return 0
    return len(added)


def _worker_handle_retry_dir(item: dict, config: Config, pending: PendingQueue) -> None:
    """Expand a directory retry into per-episode pending items.

    Doing the scan from the worker (rather than at request time) keeps the
    /retry?dir= response fast and means a restart mid-expansion just re-runs
    the (idempotent) scan once we resume."""
    title = item["title"]
    scan_dir = Path(item["dir"])
    season_filter = item.get("season")
    if season_filter is not None:
        try:
            season_filter = int(season_filter)
        except (TypeError, ValueError):
            logger.error("retry_dir item has non-int season: %r", item)
            return

    if not scan_dir.is_dir():
        logger.error("Retry dir: directory not found, dropping: %s", scan_dir)
        return

    video_files = sorted(
        f for f in scan_dir.rglob("*")
        if f.is_file() and f.suffix.lower() in _VIDEO_EXTENSIONS
    )
    if not video_files:
        logger.warning("No video files found in %s", scan_dir)
        return

    show_cache_dir = config.cache_dir / "shows" / _safe_dirname(title)
    requested_year = item.get("year") or ""
    years_seen: set[str] = set()
    queued = 0
    skipped = 0
    no_source = 0
    # season -> episodes whose .done entry is stale (file lost its AD track) and
    # must be cleared so the season's completion is re-evaluated honestly.
    stale_done: dict[int, set] = {}
    # season -> episodes the files prove are described but the ledger never
    # recorded; written back so the ledger stops disagreeing with the library.
    healed_done: dict[int, set] = {}
    force = bool(item.get("force"))
    nomatch = NoMatchCache(
        show_cache_dir / _NOMATCH_FILENAME, config.nomatch_ttl_days
    )
    for video_path in video_files:
        marker = _parse_episode_marker(video_path.name)
        if not marker:
            logger.warning("Could not parse SxxExx from %s — skipping", video_path.name)
            continue
        season, episodes = marker
        episode = episodes[0]
        if season_filter is not None and season != season_filter:
            continue

        done_path = show_cache_dir / f".done_s{season:02d}.json"
        done: set = set()
        if done_path.exists():
            try:
                raw = json.loads(done_path.read_text())
                done = set(raw) if isinstance(raw, list) else set(raw.get("done", []))
            except (json.JSONDecodeError, ValueError):
                done = set()

        # The file itself is the authority on whether the work is done; the
        # ledger is only a record of it. Probing unconditionally (rather than
        # only for episodes the ledger already claims) is the difference
        # between skipping described work and re-queueing it: the ledger goes
        # stale whenever an episode is described by a route that doesn't write
        # it — a per-episode /retry?path= filed under a different source season
        # left Futurama S11 with six described episodes and one ledger entry
        # (2026-09-22).
        if source_has_ad_track(video_path):
            skipped += 1
            if episode not in done:
                # Self-heal. The probe stays unconditional on every scan — the
                # ledger can be wrong in both directions, so it is never a
                # fast path — but recording this keeps season completion, and
                # with it the cached-zip cleanup accounting, honest.
                healed_done.setdefault(season, set()).update(episodes)
            continue

        if episode in done:
            # In the ledger but the AD track is gone — a Sonarr re-grab/upgrade
            # replaced the merged file. Clear the entry below so the zip-cleanup
            # transition fires once at the true end of the batch, not after
            # every re-described episode.
            stale_done.setdefault(season, set()).update(e for e in episodes if e in done)

        # Nothing has an audio description for this file, it hasn't changed
        # since we last looked, and the miss is recent: searching again would
        # ask the same catalogues the same question for the same answer.
        nomatch_key = NoMatchCache.key(season, episode)
        if not force and nomatch.is_fresh_miss(nomatch_key, video_path):
            no_source += 1
            continue

        series_year = requested_year or _infer_series_year(
            _series_dir_of(video_path), video_path.name
        )
        entry = {
            "type": "retry_episode",
            "title": title,
            "path": str(video_path),
            "season": season,
            "episode": episode,
            "from_scan": True,
        }
        if series_year:
            entry["series_year"] = series_year
            years_seen.add(series_year)
        if len(episodes) > 1:
            entry["extra_episodes"] = episodes[1:]
        pending.push(entry)
        queued += 1

    # One write per affected season so the re-described episodes rejoin .done
    # cleanly. total is preserved (recomputed from the zip on next mark if the
    # file was legacy list-format).
    healed = 0
    for season, episodes in healed_done.items():
        healed += _merge_done_entries(show_cache_dir, season, episodes)

    cleared = 0
    for season, episodes in stale_done.items():
        done_path = show_cache_dir / f".done_s{season:02d}.json"
        try:
            raw = json.loads(done_path.read_text())
        except (json.JSONDecodeError, ValueError, OSError):
            continue
        if isinstance(raw, list):
            remaining, total = sorted(set(raw) - episodes), 0
        else:
            remaining = sorted(set(raw.get("done", [])) - episodes)
            total = int(raw.get("total", 0))
        _atomic_write_json(done_path, {"total": total, "done": remaining})
        cleared += len(episodes)

    logger.info(
        "Retry dir %s: queued %d episode(s), skipped %d already-described, "
        "skipped %d with no known source, cleared %d stale done-entrie(s), "
        "recorded %d missing done-entrie(s).",
        scan_dir, queued, skipped, no_source, cleared, healed,
    )
    if queued and not years_seen:
        logger.warning(
            "Retry dir %s: no series year in the folder name, filenames or "
            "tvshow.nfo — a same-titled reboot in the catalogue cannot be told "
            "apart. Pass year= to pin it.",
            scan_dir,
        )
    elif years_seen:
        logger.info("Retry dir %s: series year %s.", scan_dir, ", ".join(sorted(years_seen)))


def _worker_handle_drain(item: dict, config: Config, pending: PendingQueue) -> None:
    queue = _get_retry_queue(config)
    if not queue.load():
        return
    client = _get_client(config)
    with _set_current_job({"type": "drain", "title": "retry queue drain"}):
        summary = drain_retry_queue(queue, client, config)
    _notify_drain_summary(summary)
    _tell_everyone_drained(config, summary)


def _tell_everyone_drained(config: Config, summary: dict | None) -> None:
    """The drain's descriptions, to everyone through the hub: a message a show.

    A description that waited for the daily download allowance used to reach
    only the operator's drain summary, never the people who asked to hear
    about new ones. What the hub does not take is held and tried again."""
    labels = (summary or {}).get("described_labels") or []
    by_group: dict[str, list[str]] = {}
    for label in labels:
        by_group.setdefault(_notify_group(label), []).append(label)
    now = time.time()
    for group, group_labels in by_group.items():
        if notify.send_hub("described", "Audio description added",
                           _everyone_summary(group, group_labels)):
            logger.info("Told the hub about %d drained for %s.", len(group_labels), group_name(group))
        else:
            _held_notifications(config).put_back(
                Due(group, everyone=group_labels, last=now, everyone_since=now))
    # Jellyfin too, by each file's path, a message a show as for the hub.
    items = (summary or {}).get("described_items") or []
    by_group_items: dict[str, list[dict]] = {}
    for item in items:
        by_group_items.setdefault(_notify_group(item["label"]), []).append(item)
    for group, group_items in by_group_items.items():
        if not _tell_jellyfin(group, group_items):
            _held_notifications(config).put_back(
                Due(group, jellyfin=group_items, last=now, jellyfin_since=now))


# How many described titles to name in the drain notification before
# collapsing the rest into a "+N more" tail, so a big drain stays readable.
_DRAIN_NOTIFY_LABEL_CAP = 8


def _notify_drain_summary(summary: dict | None) -> None:
    """Fire one Pushover summary after a drain — only when something actually
    changed (a queued title got described, or an item was abandoned). A drain
    that only deferred under the download cap stays silent to avoid noise."""
    if not summary:
        return
    described = summary.get("described", 0)
    abandoned = summary.get("abandoned", 0)
    if not described and not abandoned:
        return

    if described:
        labels = summary.get("described_labels", [])
        shown = ", ".join(labels[:_DRAIN_NOTIFY_LABEL_CAP])
        extra = len(labels) - _DRAIN_NOTIFY_LABEL_CAP
        if extra > 0:
            shown += f", +{extra} more"
        title = f"describarr: described {described} queued title(s)"
        body = shown or f"{described} title(s)"
    else:
        title = "describarr: drain complete"
        body = ""

    remaining = summary.get("remaining", 0)
    tail = []
    if abandoned:
        tail.append(f"{abandoned} abandoned (no AD after {_MAX_DRAIN_PASSES} tries)")
    if remaining:
        tail.append(f"{remaining} still queued")
    if tail:
        body = f"{body}\n{'; '.join(tail)}" if body else "; ".join(tail)

    notify.send(title, body)


def _label_from_env(env: dict[str, str]) -> str | None:
    """Best-effort label for a failed hook (used only when _dispatch raised)."""
    if env.get("sonarr_eventtype", "").lower() == "download":
        title = env.get("sonarr_series_title", "").strip()
        season = env.get("sonarr_episodefile_seasonnumber", "").strip()
        ep = env.get("sonarr_episodefile_episodenumbers", "").strip().split(",")[0].strip()
        if title and season and ep:
            try:
                return f"{title} S{int(season):02d}E{int(ep):02d}"
            except ValueError:
                return title
        return title or None
    if env.get("radarr_eventtype", "").lower() == "download":
        title = env.get("radarr_movie_title", "").strip()
        year = env.get("radarr_movie_year", "").strip()
        if title and year:
            return f"{title} ({year})"
        return title or None
    return None
