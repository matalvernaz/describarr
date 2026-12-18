"""The episodes that had no audio description when they arrived, kept so describarr can look for one again.

A description often arrives after the episode does: a catalogue adds a season once it has finished airing, and a provider posts each episode some days after it airs. An import that found nothing used to be the end of it. Nothing recorded the miss, so nothing looked again unless somebody asked for a retry by hand. On 2026-12-09 that had left 56 recent episodes of shows still airing undescribed, 33 of them with a recording available by then.

Each entry is one library file: what it is (show, season, episodes, title, the day it aired), when it joined and was last looked at, which recordings were refused for it, and what Sonarr has been asked for on its behalf. It leaves the list when the file is described, when the file is gone, or after ``keep_days``.

The refused recordings are remembered by content, with the gate they were judged by, so a daily look does not align the same recording against the same file again. A different file at the same path, a new engine or a changed gate starts afresh.

Kept as one JSON file in the cache directory, written whole and atomically. Every method takes the module's lock, since the worker, the described-copies loop and the status page all use the list.

A list that is there but cannot be used is never written over, since the entries are a year of misses that nothing else records. One that cannot be read at all (the disk, not the content) reads as empty for that one call and is left as it is. One whose content cannot be understood is moved aside, to ``watch_list.json.unreadable``, and a new list is started.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, Optional

logger = logging.getLogger(__name__)

#: Beside the outcome log in the cache directory.
WATCH_FILENAME = "watch_list.json"

#: Where a list whose content could not be understood is kept, beside the new one.
SET_ASIDE_SUFFIX = ".unreadable"

# Marks what `_load` hands back when the file is there but could not be read; `_save` never writes it.
_NOT_READ = "not_read"

#: A file whose folder is missing too may only be behind a mount that is down, so it is kept this long before the show is taken to be gone.
MISSING_FOLDER_DAYS = 30

_SECONDS_A_DAY = 86400

# Folders that sit between a show's folder and its files, and never name the show.
_SEASON_FOLDER_RE = re.compile(r"^(season\s*\d+|specials|extras|featurettes)$", re.IGNORECASE)

_LOCK = threading.Lock()


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(content)
    with open(temporary, "rb") as handle:
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _file_identity(video_path: Path) -> Optional[list[int]]:
    """The size and modification time of the file, which change when another copy takes its place; None when it cannot be read."""
    try:
        status = video_path.stat()
    except OSError:
        return None
    return [status.st_size, status.st_mtime_ns]


def _show_folder(video_path: str) -> str:
    """The folder of the show a library file belongs to, whatever season folder it sits in."""
    for folder in Path(video_path).parents:
        if not _SEASON_FOLDER_RE.match(folder.name):
            return str(folder).casefold()
    return ""


def _same_episode(one: dict, other: dict) -> bool:
    """Whether two entries are copies of one episode: the same show, season and first episode."""
    if one.get("season") != other.get("season"):
        return False
    if (one.get("episodes") or [None])[0] != (other.get("episodes") or [None])[0]:
        return False
    same_title = str(one.get("title", "")).casefold() == str(other.get("title", "")).casefold()
    same_folder = _show_folder(one.get("path", "")) == _show_folder(other.get("path", ""))
    return same_title or same_folder


class WatchList:
    """The files still waiting for a description, and what has been tried for each."""

    def __init__(self, path: Path, keep_days: int = 365,
                 clock: Callable[[], float] = time.time) -> None:
        self._path = path
        self._keep_days = keep_days
        self._clock = clock

    @classmethod
    def in_cache(cls, cache_dir: Path, keep_days: int = 365) -> "WatchList":
        return cls(Path(cache_dir) / WATCH_FILENAME, keep_days)

    @property
    def enabled(self) -> bool:
        """False when the list is switched off (``keep_days`` of 0): nothing joins it."""
        return self._keep_days > 0

    # -- the file -------------------------------------------------------------

    def _load(self) -> dict:
        empty = {"catalogue_checked": "", "episodes": {}}
        if not self._path.exists():
            return empty
        try:
            content = self._path.read_bytes()
        except OSError:
            # Not the same as empty: the list is still there, and saving after this would wipe it.
            logger.warning("Could not read the watch list at %s; leaving it as it is.",
                           self._path, exc_info=True)
            return {**empty, _NOT_READ: True}
        try:
            state = json.loads(content)
        except ValueError:
            state = None
        if not isinstance(state, dict) or not isinstance(state.get("episodes"), dict):
            self._set_aside()
            return empty
        # Only entries of the right shape are kept, so one bad entry cannot stop a pass.
        state["episodes"] = {
            key: entry for key, entry in state["episodes"].items()
            if isinstance(entry, dict) and isinstance(entry.get("path"), str)
        }
        if not isinstance(state.get("catalogue_checked"), str):
            state["catalogue_checked"] = ""
        return state

    def _set_aside(self) -> None:
        """Move a list whose content cannot be understood out of the way, so the new one is not written over it."""
        aside = self._path.with_name(self._path.name + SET_ASIDE_SUFFIX)
        try:
            os.replace(self._path, aside)
        except OSError:
            logger.warning("The watch list at %s could not be understood, nor moved aside; "
                           "starting afresh.", self._path, exc_info=True)
            return
        logger.warning("The watch list at %s could not be understood. It was moved to %s and a "
                       "new list started.", self._path, aside.name)

    def _save(self, state: dict) -> None:
        if state.get(_NOT_READ):
            logger.warning("Not writing the watch list at %s: it could not be read just now, "
                           "and what it holds is not known.", self._path)
            return
        try:
            _atomic_write_text(self._path, json.dumps(state, indent=1))
        except Exception:
            logger.warning("Could not write the watch list at %s.", self._path, exc_info=True)

    # -- joining and leaving --------------------------------------------------

    def add(self, video_path: str | Path, title: str, series_year: str, season: int,
            episodes: Iterable[int], episode_title: str = "", air_date: str = "") -> Optional[dict]:
        """Put a file on the list, or bring its entry up to date; the entry, or None when the list is off.

        A file already listed keeps when it joined and what has been asked of Sonarr for it. Its refused recordings are forgotten when the file itself has changed. A new file takes over what was asked of Sonarr for an earlier copy of the same episode that is gone, so one episode is never asked for more often because its file was replaced.
        """
        if not self.enabled:
            return None
        key = str(video_path)
        now = self._clock()
        identity = _file_identity(Path(key))
        with _LOCK:
            state = self._load()
            listed = state["episodes"]
            entry = listed.get(key)
            if entry is None:
                entry = {"path": key, "added": now, "last_look": 0.0, "looks": 0,
                         "file": identity, "refused": {}, "copies": {}}
            elif entry.get("file") != identity:
                entry["file"] = identity
                entry["refused"] = {}
            entry.update({"title": title, "series_year": series_year or "", "season": int(season),
                          "episodes": [int(number) for number in episodes]})
            # What the caller could not say this time is kept from the last.
            if episode_title:
                entry["episode_title"] = episode_title
            if air_date:
                entry["air_date"] = air_date
            entry.setdefault("episode_title", "")
            entry.setdefault("air_date", "")
            # An earlier copy of this episode that is gone hands over what Sonarr was asked.
            for other_key, other in list(listed.items()):
                if other_key == key or not _same_episode(entry, other):
                    continue
                if Path(other_key).exists():
                    continue
                if other.get("copies") and not entry.get("copies"):
                    entry["copies"] = other["copies"]
                del listed[other_key]
            listed[key] = entry
            self._save(state)
            return dict(entry)

    def remove(self, video_path: str | Path) -> bool:
        """Take a file off the list; whether it was on it."""
        with _LOCK:
            state = self._load()
            if state["episodes"].pop(str(video_path), None) is None:
                return False
            self._save(state)
            return True

    def get(self, video_path: str | Path) -> Optional[dict]:
        """The file's entry, or None when it is not on the list."""
        with _LOCK:
            entry = self._load()["episodes"].get(str(video_path))
        return dict(entry) if entry is not None else None

    def entries(self) -> list[dict]:
        """Every entry, the longest waiting first."""
        with _LOCK:
            listed = list(self._load()["episodes"].values())
        return sorted((dict(entry) for entry in listed), key=lambda entry: entry.get("added", 0.0))

    def prune(self) -> int:
        """Drop the entries whose file is gone or which have waited ``keep_days``; how many went.

        A file that is missing while its folder is there has been replaced or deleted. One whose folder is missing too may only be behind a mount that is down, so it stays until it has been missing ``MISSING_FOLDER_DAYS``. A list that is switched off drops nothing: with no days to keep an entry, every one would count as too old, and switching the list off for a day would empty it.
        """
        if not self.enabled:
            return 0
        now = self._clock()
        dropped = 0
        with _LOCK:
            state = self._load()
            listed = state["episodes"]
            changed = False
            for key, entry in list(listed.items()):
                video_path = Path(key)
                too_old = now - float(entry.get("added", now)) > self._keep_days * _SECONDS_A_DAY
                if video_path.exists():
                    if entry.pop("missing_since", None) is not None:
                        changed = True
                    gone = False
                elif video_path.parent.exists():
                    gone = True
                else:
                    missing_since = entry.setdefault("missing_since", now)
                    changed = True
                    gone = now - float(missing_since) > MISSING_FOLDER_DAYS * _SECONDS_A_DAY
                if gone or too_old:
                    del listed[key]
                    dropped += 1
                    changed = True
            if changed:
                self._save(state)
        return dropped

    # -- looks and refusals ---------------------------------------------------

    def looked(self, video_path: str | Path) -> None:
        """Record that the sources have just been asked about this file."""
        now = self._clock()
        with _LOCK:
            state = self._load()
            entry = state["episodes"].get(str(video_path))
            if entry is None:
                return
            entry["last_look"] = now
            entry["looks"] = int(entry.get("looks", 0)) + 1
            self._save(state)

    def refused(self, video_path: str | Path, gate: str) -> frozenset[str]:
        """The recordings (by content) already refused for this very file under the gate named *gate*."""
        key = str(video_path)
        with _LOCK:
            entry = self._load()["episodes"].get(key)
        if entry is None or entry.get("file") != _file_identity(Path(key)):
            return frozenset()
        refused = entry.get("refused")
        if not isinstance(refused, dict):
            return frozenset()
        return frozenset(digest for digest, judged_by in refused.items() if judged_by == gate)

    def remember_refusals(self, video_path: str | Path, digests: Iterable[str], gate: str) -> None:
        """Record recordings just refused for this file, with the gate that judged them."""
        key = str(video_path)
        digests = list(digests)
        if not digests:
            return
        identity = _file_identity(Path(key))
        with _LOCK:
            state = self._load()
            entry = state["episodes"].get(key)
            if entry is None:
                return
            # Refusals of another copy at this path say nothing about this one.
            if entry.get("file") != identity or not isinstance(entry.get("refused"), dict):
                entry["file"] = identity
                entry["refused"] = {}
            for digest in digests:
                entry["refused"][digest] = gate
            self._save(state)

    # -- what Sonarr was asked, and the catalogue's date ----------------------

    def set_copies(self, video_path: str | Path, copies: dict) -> None:
        """Replace what is recorded about the described copies asked of Sonarr for this file."""
        with _LOCK:
            state = self._load()
            entry = state["episodes"].get(str(video_path))
            if entry is None:
                return
            entry["copies"] = dict(copies)
            self._save(state)

    def catalogue_checked(self) -> str:
        """The day ("YYYY-MM-DD") the catalogue was last asked what it had added, or ""."""
        with _LOCK:
            return self._load()["catalogue_checked"]

    def set_catalogue_checked(self, day: str) -> None:
        with _LOCK:
            state = self._load()
            state["catalogue_checked"] = day
            self._save(state)
