"""Which waiting episodes the daily pass looks at again, and what the catalogue has added since the last pass.

The watch list holds every file that had no description when it arrived (see ``watch_list``). Looking at all of them every day would ask every source about hundreds of old episodes for nothing, so each is looked at as often as its age makes a new recording likely: daily while the episode is new, weekly for a while after, then monthly. A show's waiting episodes are also looked at the day the catalogue adds an entry for that show, however long they have waited: a season pack usually arrives months after the season aired.

Nothing here aligns anything. The pass only chooses; the worker then looks each chosen episode up the usual way, through the same gate, and the list's memory of refused recordings keeps a look that finds nothing new down to a few requests.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Iterable, Optional

from .matcher import names_this_show

logger = logging.getLogger(__name__)

#: An episode this many days old or younger is looked for every day; a recording for a new episode usually arrives within days.
DAILY_UNTIL_DAYS = 14
#: Up to this age it is looked for weekly, and monthly after that.
WEEKLY_UNTIL_DAYS = 60
WEEKLY_DAYS = 7
MONTHLY_DAYS = 30

#: The most episodes one pass looks at. Each look is a few requests to every source; the rest wait for the next pass, the longest unlooked-at first.
MAX_LOOKS_A_PASS = 60

#: How far back the catalogue is asked on the first pass, and how many days of overlap every later pass keeps, so an entry added late on the day of the last pass is not missed.
FIRST_PASS_DAYS = 3
OVERLAP_DAYS = 1


def _day(text: str) -> Optional[date]:
    """The date in a "YYYY-MM-DD" string, or None."""
    try:
        return datetime.strptime((text or "")[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _day_of(timestamp) -> Optional[date]:
    """The local date of a time in seconds, or None for none (zero or unreadable)."""
    if not isinstance(timestamp, (int, float)) or timestamp <= 0:
        return None
    return datetime.fromtimestamp(timestamp).date()


def look_interval_days(entry: dict, today: date) -> int:
    """How many days to leave between looks for a waiting episode.

    Judged by how long ago the episode aired, since that is what makes a new recording likely; an episode whose air date is unknown is judged by how long it has waited. An old season imported today is therefore looked for monthly from the start.
    """
    since = _day(entry.get("air_date", "")) or _day_of(entry.get("added")) or today
    age = (today - since).days
    if age <= DAILY_UNTIL_DAYS:
        return 1
    if age <= WEEKLY_UNTIL_DAYS:
        return WEEKLY_DAYS
    return MONTHLY_DAYS


def is_due(entry: dict, today: date) -> bool:
    """Whether a waiting episode's next look has come round."""
    last = _day_of(entry.get("last_look"))
    if last is None:
        return True
    return (today - last).days >= look_interval_days(entry, today)


def ask_since(last_checked: str, today: date) -> date:
    """The day to ask the catalogue from: the last pass's day less the overlap, or a few days back the first time."""
    last = _day(last_checked)
    if last is None or last > today:
        return today - timedelta(days=FIRST_PASS_DAYS)
    return last - timedelta(days=OVERLAP_DAYS)


def shows_with_news(entries: Iterable[dict], added: Iterable[dict]) -> set[str]:
    """The titles, among the waiting episodes', that a newly added catalogue entry names."""
    names = [str(new.get("name", "")) for new in added]
    titles = {(entry.get("title", ""), entry.get("series_year", "")) for entry in entries}
    found = set()
    for title, series_year in titles:
        if not title:
            continue
        for name in names:
            if names_this_show(title, name, series_year):
                logger.info("The catalogue has added %r; looking again at %s's waiting episodes.",
                            name, title)
                found.add(title)
                break
    return found


def choose(entries: list[dict], today: date, with_news: Iterable[str] = (),
           limit: int = MAX_LOOKS_A_PASS) -> list[dict]:
    """The waiting episodes to look at in this pass, in the order to look at them.

    Those whose show the catalogue has just added an entry for come first, due or not. Then those whose turn has come round, the longest unlooked-at first. At most *limit* in all; the rest keep their place for the next pass.
    """
    with_news = set(with_news)
    newsworthy = [entry for entry in entries if entry.get("title") in with_news]
    due = [entry for entry in entries if entry.get("title") not in with_news and is_due(entry, today)]
    due.sort(key=lambda entry: (entry.get("last_look") or 0.0, entry.get("added") or 0.0))
    chosen = (newsworthy + due)[:max(0, limit)]
    left = len(newsworthy) + len(due) - len(chosen)
    if left:
        logger.info("%d waiting episode(s) are left for the next pass.", left)
    return chosen
