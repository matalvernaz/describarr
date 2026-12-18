"""Configuration loaded from a .env file or environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

# Search for .env in the current directory, then ~/.config/describarr/.env
_CONFIG_PATHS = [
    Path.cwd() / ".env",
    Path.home() / ".config" / "describarr" / ".env",
]

for _path in _CONFIG_PATHS:
    if _path.exists():
        load_dotenv(_path)
        break


_TRUE_VALUES = frozenset({"1", "true", "yes", "y", "on", "t"})
_FALSE_VALUES = frozenset({"0", "false", "no", "n", "off", "f", ""})


def _parse_bool(name: str, default: bool) -> bool:
    """Parse a boolean env var with the same vocabulary in both directions.

    Previously each boolean had its own ad-hoc parsing rule
    (``DESCRIBARR_STRETCH_AUDIO`` treated anything but literal ``"false"`` as
    True, but ``DESCRIBARR_ALLOW_VIDEO_RETIME`` required literal ``"true"``).
    A Docker-Compose user setting ``DESCRIBARR_STRETCH_AUDIO: "0"`` got the
    opposite of what they asked for. One helper, one vocabulary, predictable
    behaviour either way.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    raise ValueError(
        f"{name} must be a boolean (1/0, true/false, yes/no, on/off); got {raw!r}"
    )


def cache_dir_from_env() -> Path:
    """Where describarr keeps its state: ``DESCRIBARR_CACHE_DIR``, else
    ``~/.cache/describarr``. Needs no credentials, so the log file can be set
    up before (or without) a loadable :class:`Config`; both read it here."""
    raw_cache = os.environ.get("DESCRIBARR_CACHE_DIR", "")
    return Path(raw_cache).expanduser() if raw_cache else Path.home() / ".cache" / "describarr"


def _parse_minutes(name: str, default: int) -> int:
    raw = os.environ.get(name, str(default)).strip()
    try:
        minutes = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be a whole number of minutes; got {raw!r}")
    if minutes < 0:
        raise ValueError(f"{name} must be ≥ 0.")
    return minutes


@dataclass
class Config:
    email: str
    password: str
    min_score: float = 65.0
    cache_dir: Path = field(
        default_factory=lambda: Path.home() / ".cache" / "describarr"
    )
    stretch_audio: bool = True
    # Which audio track a published file plays first. True: the description,
    # so a player that goes by the default flag starts with it. False: the
    # programme's own sound stays the default and the description is an extra
    # track, still titled AD and flagged for the visually impaired, for a
    # library shared with sighted viewers (issue #37). Jellyfin ignores the
    # visually impaired flag, so the default flag is what decides there.
    ad_default: bool = True
    # When stretch_audio is False, describealaign rewrites video PTS/DTS via
    # an ffmpeg setts bitstream filter. The output is structurally valid but
    # can break HRD buffering on hardware decoders (Apple TV, webOS, …).
    # Describarr refuses to run that path for an in-place library mutation
    # unless this flag is explicitly opted in.
    allow_video_retime: bool = False
    # In-place replacement is destructive. Before overwriting the original we
    # hardlink it into a backup location so a mis-accepted alignment is always
    # recoverable. A hardlink is instant and costs no extra space until the
    # original content has no other links. backup_dir=None ⇒ a
    # ".describarr_backup" dir beside each file (guaranteed same filesystem,
    # so the hardlink can't fail cross-device). Set DESCRIBARR_BACKUP_DIR to
    # collect every backup in one place — it must be on the same filesystem as
    # the media or the code falls back to the per-file sibling dir.
    backup_originals: bool = True
    backup_dir: Optional[Path] = None
    backup_retention_days: int = 14
    # Optional shared secret. When set, mutating HTTP endpoints (/hook, /retry,
    # /drain, DELETE /queue) require a matching X-Api-Key header. Unset ⇒ open,
    # relying on docker-network isolation (the historical behaviour).
    api_key: Optional[str] = None
    # How many recent accept/reject/skip decisions to retain for /status. The
    # log is a screen-reader-friendly audit trail replacing container-log
    # grepping; it is capped so it can't grow without bound.
    history_size: int = 50
    # How long a "no source has audio description for this" result stays
    # believed. Without a memory of misses, every /retry?dir= re-runs the full
    # search for every episode no catalogue carries — 60 lookups a pass on a
    # show that will never match. Catalogues do gain titles, so the memory
    # expires rather than being permanent. 0 disables it (always re-search).
    nomatch_ttl_days: int = 30
    # Adding a show sends its episodes through one after another. The first
    # outcome for a show is notified at once; the rest are held and sent as one
    # summary when the show has had no outcome for this many minutes, or after
    # notify_max_wait_minutes while a long run is still going (0: no limit).
    # Measured 2026-10-04: a bulk run's gaps between outcomes stayed under 15
    # minutes but for two pauses in 18 hours. 0 notifies every outcome at once.
    notify_quiet_minutes: int = 30
    notify_max_wait_minutes: int = 120
    # When something outside the container stops an alignment for memory (a
    # host watchdog), the same recording is tried again once the machine has
    # this much free on top of what the alignment itself needs (see
    # host_memory). Matt's host kills an alignment under 1500 MB free; the
    # default leaves 500 MB beyond that.
    memory_reserve_mb: int = 2000
    # An episode no source could describe when it arrived goes on a list and is
    # looked for again: daily at first, then weekly, then monthly, and at once
    # when AudioVault adds an entry for its show (see watch_list and recheck).
    # After this many days it is given up. 0 switches the list off: nothing
    # joins it or is looked for, and what it holds is kept.
    watch_days: int = 365
    # The name of the Sonarr custom format that marks a release as carrying an
    # audio description of its own. With it set (and SONARR_URL and
    # SONARR_API_KEY), describarr asks Sonarr for such a copy of each recently
    # aired episode on the list and has Sonarr fetch it (see
    # described_releases). Empty: Sonarr is never asked to fetch anything.
    described_format: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        email = os.environ.get("AUDIOVAULT_EMAIL", "").strip()
        password = os.environ.get("AUDIOVAULT_PASSWORD", "").strip()

        if not email or not password:
            raise ValueError(
                "AUDIOVAULT_EMAIL and AUDIOVAULT_PASSWORD must be set. "
                "Copy .env.example to ~/.config/describarr/.env and fill in your credentials."
            )

        min_score = float(os.environ.get("DESCRIBARR_MIN_SCORE", "65"))
        if not 0.0 <= min_score <= 100.0:
            raise ValueError(
                f"DESCRIBARR_MIN_SCORE must be between 0 and 100, got {min_score!r}"
            )

        cache_dir = cache_dir_from_env()

        stretch_audio = _parse_bool("DESCRIBARR_STRETCH_AUDIO", default=True)
        ad_default = _parse_bool("DESCRIBARR_AD_DEFAULT", default=True)
        allow_video_retime = _parse_bool("DESCRIBARR_ALLOW_VIDEO_RETIME", default=False)

        backup_originals = _parse_bool("DESCRIBARR_BACKUP_ORIGINALS", default=True)
        raw_backup_dir = os.environ.get("DESCRIBARR_BACKUP_DIR", "").strip()
        backup_dir = Path(raw_backup_dir).expanduser() if raw_backup_dir else None
        raw_retention = os.environ.get("DESCRIBARR_BACKUP_RETENTION_DAYS", "14").strip()
        try:
            backup_retention_days = int(raw_retention)
        except ValueError:
            raise ValueError(
                f"DESCRIBARR_BACKUP_RETENTION_DAYS must be an integer; got {raw_retention!r}"
            )
        if backup_retention_days < 0:
            raise ValueError("DESCRIBARR_BACKUP_RETENTION_DAYS must be ≥ 0.")

        api_key = os.environ.get("DESCRIBARR_API_KEY", "").strip() or None

        raw_history = os.environ.get("DESCRIBARR_HISTORY_SIZE", "50").strip()
        try:
            history_size = int(raw_history)
        except ValueError:
            raise ValueError(
                f"DESCRIBARR_HISTORY_SIZE must be an integer; got {raw_history!r}"
            )
        if history_size < 0:
            raise ValueError("DESCRIBARR_HISTORY_SIZE must be ≥ 0.")

        raw_nomatch_ttl = os.environ.get("DESCRIBARR_NOMATCH_TTL_DAYS", "30").strip()
        try:
            nomatch_ttl_days = int(raw_nomatch_ttl)
        except ValueError:
            raise ValueError(
                f"DESCRIBARR_NOMATCH_TTL_DAYS must be an integer; got {raw_nomatch_ttl!r}"
            )
        if nomatch_ttl_days < 0:
            raise ValueError("DESCRIBARR_NOMATCH_TTL_DAYS must be ≥ 0.")

        notify_quiet_minutes = _parse_minutes("DESCRIBARR_NOTIFY_QUIET_MINUTES", 30)
        notify_max_wait_minutes = _parse_minutes("DESCRIBARR_NOTIFY_MAX_WAIT_MINUTES", 120)

        raw_reserve = os.environ.get("DESCRIBARR_MEMORY_RESERVE_MB", "2000").strip()
        try:
            memory_reserve_mb = int(raw_reserve)
        except ValueError:
            raise ValueError(
                f"DESCRIBARR_MEMORY_RESERVE_MB must be a whole number of megabytes; got {raw_reserve!r}"
            )
        if memory_reserve_mb < 0:
            raise ValueError("DESCRIBARR_MEMORY_RESERVE_MB must be ≥ 0.")

        raw_watch_days = os.environ.get("DESCRIBARR_WATCH_DAYS", "365").strip()
        try:
            watch_days = int(raw_watch_days)
        except ValueError:
            raise ValueError(
                f"DESCRIBARR_WATCH_DAYS must be a whole number of days; got {raw_watch_days!r}"
            )
        if watch_days < 0:
            raise ValueError("DESCRIBARR_WATCH_DAYS must be ≥ 0.")

        described_format = os.environ.get("DESCRIBARR_DESCRIBED_FORMAT", "").strip()

        return cls(
            email=email,
            password=password,
            min_score=min_score,
            cache_dir=cache_dir,
            stretch_audio=stretch_audio,
            ad_default=ad_default,
            allow_video_retime=allow_video_retime,
            backup_originals=backup_originals,
            backup_dir=backup_dir,
            backup_retention_days=backup_retention_days,
            api_key=api_key,
            history_size=history_size,
            nomatch_ttl_days=nomatch_ttl_days,
            notify_quiet_minutes=notify_quiet_minutes,
            notify_max_wait_minutes=notify_max_wait_minutes,
            memory_reserve_mb=memory_reserve_mb,
            watch_days=watch_days,
            described_format=described_format,
        )
