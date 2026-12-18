"""Asking Sonarr for a copy of a waiting episode that carries its own audio description.

Some releases arrive already described ("... with Audio Description ..."): one sound track, the described mix. Told by a custom format which releases those are, Sonarr prefers one when it first fetches an episode. A described copy posted after the plain one is another matter. Sonarr fetches it only if the quality profile allows upgrades, and with upgrades on it would replace files for every other reason too, including files describarr has already described: Sonarr judges a file by its name and cannot see the track describarr added.

So describarr asks instead, and only on behalf of a file it knows has no description: each recently aired episode on the watch list. Sonarr does the searching, with its own indexers, parsing and custom formats. describarr takes the best release Sonarr marks with the described format and has Sonarr fetch it, but only when Sonarr's import will accept it over the file in the library: one episode and the right one, no objection from Sonarr except that a file exists, the quality not lower, and at the same quality neither the revision nor the custom format score lower. When the copy arrives Sonarr's import calls describarr's hook as for any file, and the hook finds the description already there.

Nothing here touches the library or the download client. Sonarr fetches, imports and replaces, by its own rules.
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from .sonarr import SonarrError, SonarrTitles

logger = logging.getLogger(__name__)

#: An episode is asked for only while it aired within this many days: described releases are posted beside the plain ones or soon after.
RECENT_DAYS = 60

#: When Sonarr is asked, in hours from when the file joined the watch list: after half an hour, 3 hours and 12 hours, daily for a week, then on days 10, 14, 21 and 28.
SEARCH_AT_HOURS = (0.5, 3, 12, 24, 48, 72, 96, 120, 144, 168, 240, 336, 504, 672)

#: The same for a file that joined more than ``LATE_JOIN_DAYS`` after its episode aired. Whatever described copy exists was posted long ago and the first search finds it, so the indexers are asked again only after a week and after four.
LATE_SEARCH_AT_HOURS = (0.5, 168, 672)
LATE_JOIN_DAYS = 7

#: The least time between two searches for one episode, whatever the schedule owes it.
MIN_SEARCH_GAP_SECONDS = 1800

#: At most this many copies are asked for one episode: a second in case the first never arrives, or arrives without a description.
MAX_ASKED = 2

#: How long a copy that was asked for is waited on before the operator is told and another may be asked for.
OVERDUE_HOURS = 24

#: The most episodes Sonarr is asked about in one round. Each is a search of every indexer, so a long list is spread over several rounds.
MAX_SEARCHES_A_ROUND = 3

#: How long Sonarr is given to search its indexers for one episode.
SEARCH_TIMEOUT_SECONDS = 180

#: Every objection Sonarr raises to a release only because the library already holds a file begins this way. Each is about the standing of that file against the release, which `objection` judges again by the rules Sonarr's import applies.
_EXISTING_FILE_OBJECTION = "Existing file"

_SECONDS_AN_HOUR = 3600
_ENGLISH_LANGUAGE_ID = 1


# -- when to ask --------------------------------------------------------------

def _aired_days_ago(air_date: str, now: float) -> Optional[int]:
    """How many days ago an "YYYY-MM-DD" date was, or None when it is no date."""
    try:
        aired = datetime.strptime((air_date or "")[:10], "%Y-%m-%d").date()
    except ValueError:
        return None
    return (datetime.fromtimestamp(now).date() - aired).days


def search_hours(entry: dict) -> tuple:
    """The schedule an episode is on: the full one, or the sparse one when its file joined long after it aired."""
    joined = float(entry.get("added") or 0)
    aired_before_joining = _aired_days_ago(entry.get("air_date", ""), joined) if joined else None
    if aired_before_joining is not None and aired_before_joining > LATE_JOIN_DAYS:
        return LATE_SEARCH_AT_HOURS
    return SEARCH_AT_HOURS


def is_due(entry: dict, now: float) -> bool:
    """Whether it is time to ask Sonarr about a waiting episode.

    Not once it is closed (too old to be worth asking, or asked for as often as allowed), not while a copy that was asked for is still awaited, not within half an hour of the last search, and otherwise when the next hour on the schedule has come. An episode whose air date is unknown is due, so that Sonarr can be asked for the date.
    """
    copies = entry.get("copies") or {}
    if copies.get("closed"):
        return False
    age_days = _aired_days_ago(entry.get("air_date", ""), now)
    if age_days is not None and age_days > RECENT_DAYS:
        return False
    asked = copies.get("asked") or []
    if len(asked) >= MAX_ASKED:
        return False
    if asked and now - float(asked[-1].get("at", 0)) < OVERDUE_HOURS * _SECONDS_AN_HOUR:
        return False
    if now - float(copies.get("last_search", 0)) < MIN_SEARCH_GAP_SECONDS:
        return False
    searches = int(copies.get("searches", 0))
    hours = search_hours(entry)
    if searches >= len(hours):
        return False
    return now >= float(entry.get("added", now)) + hours[searches] * _SECONDS_AN_HOUR


def overdue(entry: dict, now: float) -> Optional[dict]:
    """The copy that was asked for a day ago and has not arrived, when nobody has been told yet; else None."""
    copies = entry.get("copies") or {}
    asked = copies.get("asked") or []
    if not asked or copies.get("told_overdue") == len(asked):
        return None
    last = asked[-1]
    if now - float(last.get("at", 0)) < OVERDUE_HOURS * _SECONDS_AN_HOUR:
        return None
    return last


# -- which release ------------------------------------------------------------

def quality_ranks(profile: dict) -> dict[int, int]:
    """Where each quality stands in a Sonarr quality profile: ``{quality id: place}``, higher is better.

    A profile lists its qualities worst first, and may gather several into a group. Sonarr's import treats a group as one quality (WEBRip and WEB-DL at one resolution, in a stock profile), so every quality in a group has the group's place.
    """
    ranks: dict[int, int] = {}
    for place, item in enumerate(profile.get("items") or []):
        members = item.get("items") or [item]
        for member in members:
            quality = member.get("quality") or {}
            if isinstance(quality.get("id"), int):
                ranks[quality["id"]] = place
    return ranks


def _quality_id(model: Optional[dict]) -> Optional[int]:
    quality = ((model or {}).get("quality") or {}).get("id")
    return quality if isinstance(quality, int) else None


def _revision(model: Optional[dict]) -> tuple[int, int]:
    """A quality's revision as Sonarr orders it: how many times it was marked REAL, then its version (a PROPER or REPACK is 2)."""
    revision = (model or {}).get("revision") or {}
    return int(revision.get("real") or 0), int(revision.get("version") or 1)


def carries_format(release: dict, format_name: str) -> bool:
    """Whether Sonarr marked *release* with the custom format named *format_name*."""
    wanted = format_name.strip().casefold()
    return any(str(custom.get("name", "")).strip().casefold() == wanted
               for custom in release.get("customFormats") or [])


def objection(release: dict, *, series_id: int, season: int, episodes: list[int],
              library_file: dict, ranks: dict[int, int],
              already_asked: set[str]) -> Optional[str]:
    """Why a described release is not to be fetched in place of the library's file; None when it is.

    Every test is one Sonarr applies itself, either when it grabs or when it imports over a file that exists. A release Sonarr would refuse to import would be downloaded and then left stuck in its queue, so anything doubtful is an objection.
    """
    if release.get("guid") in already_asked:
        return "it was asked for before"
    if not release.get("guid") or not isinstance(release.get("indexerId"), int):
        return "Sonarr gave no way to ask for it"
    if release.get("fullSeason"):
        return "it is a whole season"
    if release.get("mappedSeriesId") != series_id or release.get("mappedSeasonNumber") != season:
        return "Sonarr maps it to another show or season"
    if sorted(release.get("mappedEpisodeNumbers") or []) != sorted(episodes):
        return "Sonarr maps it to other episodes"
    if release.get("episodeRequested") is False or release.get("downloadAllowed") is False:
        return "Sonarr does not allow it to be fetched"
    if release.get("temporarilyRejected"):
        return "Sonarr is holding it back for now"
    others = [str(said) for said in release.get("rejections") or []
              if not str(said).startswith(_EXISTING_FILE_OBJECTION)]
    if others:
        return f"Sonarr objects: {others[0]}"
    languages = release.get("languages") or []
    if not any(language.get("id") == _ENGLISH_LANGUAGE_ID or language.get("name") == "English"
               for language in languages):
        return "it is not marked as English"
    offered = ranks.get(_quality_id(release.get("quality")))
    held = ranks.get(_quality_id(library_file.get("quality")))
    if offered is None or held is None:
        return "its quality, or the library file's, is not in the show's quality profile"
    if offered < held:
        return "its quality is lower than the library file's"
    if offered == held:
        # The same quality as far as Sonarr's import is concerned, so its two tie-breaks apply.
        if _revision(release.get("quality")) < _revision(library_file.get("quality")):
            return "the library file is a later revision (a proper or repack)"
        if int(release.get("customFormatScore") or 0) < int(library_file.get("customFormatScore") or 0):
            return "the library file scores higher on Sonarr's custom formats"
    return None


def choose(releases: list[dict], format_name: str, **against) -> tuple[Optional[dict], list[str]]:
    """The first release, in Sonarr's own order of preference, that is described and can replace the library's file.

    Also returns a line for each described release passed over, saying why.
    """
    passed_over = []
    for release in releases:
        if not carries_format(release, format_name):
            continue
        why_not = objection(release, **against)
        if why_not is None:
            return release, passed_over
        passed_over.append(f"{release.get('title', '?')}: {why_not}")
    return None, passed_over


# -- asking -------------------------------------------------------------------

def ask_for(client: SonarrTitles, entry: dict, format_name: str,
            has_description: Callable[[Path], bool], now: float) -> dict:
    """Ask Sonarr about one waiting episode, and for a described copy when it finds one; what to record for the episode.

    Returns the entry's new ``copies``: the searches made, the copies asked for, and ``closed`` once there is no point asking again. Raises :class:`SonarrError` when Sonarr could not be asked, with nothing recorded but the time, so the search is made again later instead of being used up.
    """
    copies = dict(entry.get("copies") or {})
    copies["last_search"] = now
    video_path = Path(entry["path"])
    label = f"{entry.get('title', '?')} S{int(entry.get('season', 0)):02d}" + "".join(
        f"E{int(number):02d}" for number in entry.get("episodes") or [])

    # Which episode Sonarr says the file is, and when it aired.
    episodes = [int(number) for number in entry.get("episodes") or []]
    record = client.episode_record(video_path, int(entry.get("season", 0)), episodes[0]) if episodes else None
    # A record whose episode has no id of Sonarr's is no use either: the search is asked by that id.
    if record is None or not record.episode_ids or not record.episode_ids[0]:
        logger.info("%s: Sonarr does not know this file as that episode; not asking it for a described copy.", label)
        copies["closed"] = "Sonarr does not know the file"
        return copies
    age_days = _aired_days_ago(entry.get("air_date") or record.air_date, now)
    if age_days is None or age_days > RECENT_DAYS:
        copies["closed"] = "aired too long ago" if age_days is not None else "no air date"
        return copies

    # What the library holds and how the show's profile ranks it.
    series = client.get(f"series/{record.series_id}")
    profile = client.get(f"qualityprofile/{series['qualityProfileId']}")
    library_file = client.get(f"episodefile/{record.file_id}")
    queue = client.get("queue/details", {"seriesId": record.series_id})
    if any(item.get("episodeId") in record.episode_ids for item in queue or []):
        logger.info("%s: Sonarr is already fetching a copy; not asking for another.", label)
        copies["searches"] = int(copies.get("searches", 0)) + 1
        return copies

    # Sonarr's own search, best first.
    releases = client.get("release", {"episodeId": record.episode_ids[0]}, timeout=SEARCH_TIMEOUT_SECONDS)
    copies["searches"] = int(copies.get("searches", 0)) + 1
    asked = list(copies.get("asked") or [])
    release, passed_over = choose(
        releases or [], format_name, series_id=record.series_id, season=record.season,
        episodes=episodes, library_file=library_file, ranks=quality_ranks(profile),
        already_asked={str(copy.get("guid")) for copy in asked},
    )
    for line in passed_over:
        logger.info("%s: a described release was passed over. %s", label, line)
    if release is None:
        logger.info("%s: Sonarr found no described copy to fetch (search %d of %d).",
                    label, copies["searches"], len(search_hours(entry)))
        return copies

    # The file may have been described, or replaced, while Sonarr searched.
    if not video_path.is_file() or has_description(video_path):
        logger.info("%s: the file changed while Sonarr searched; not asking for a copy.", label)
        return copies
    client.post("release", {"guid": release["guid"], "indexerId": release["indexerId"]})
    logger.info("%s: asked Sonarr to fetch the described copy %r.", label, release.get("title"))
    asked.append({"guid": str(release["guid"]), "title": str(release.get("title", "")), "at": now})
    copies["asked"] = asked
    return copies


def round_of_asking(watch, client: SonarrTitles, format_name: str,
                    has_description: Callable[[Path], bool],
                    tell_overdue: Callable[[dict, dict], None], now: float) -> int:
    """One round: tell of copies that never arrived, then ask Sonarr about the waiting episodes whose turn it is; how many were asked about.

    The longest waiting go first, at most ``MAX_SEARCHES_A_ROUND``. A Sonarr that cannot be asked ends the round, so its failure costs one request and not one per episode.
    """
    searched = 0
    for entry in watch.entries():
        video_path = Path(entry["path"])
        # Never on behalf of a file that has gone: the copy asked for may be what replaced it.
        if not video_path.is_file():
            continue
        late = overdue(entry, now)
        if late is not None:
            copies = dict(entry.get("copies") or {})
            copies["told_overdue"] = len(copies.get("asked") or [])
            watch.set_copies(video_path, copies)
            entry["copies"] = copies
            tell_overdue(entry, late)
        if searched >= MAX_SEARCHES_A_ROUND or not is_due(entry, now):
            continue
        searched += 1
        try:
            copies = ask_for(client, entry, format_name, has_description, now)
        except SonarrError as exc:
            logger.warning("Sonarr could not be asked for described copies (%s); trying again later.", exc)
            failed = dict(entry.get("copies") or {})
            failed["last_search"] = now
            watch.set_copies(video_path, failed)
            break
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            # An answer of a shape this does not expect: leave the episode alone until its next turn.
            logger.warning("Sonarr's answer about %s could not be read (%s).",
                           video_path.name, type(exc).__name__)
            unread = dict(entry.get("copies") or {})
            unread["last_search"] = now
            unread["searches"] = int(unread.get("searches", 0)) + 1
            watch.set_copies(video_path, unread)
            continue
        watch.set_copies(video_path, copies)
    return searched
