"""The daily pass: which waiting episodes are looked at again, and when."""

from datetime import date, datetime

from describarr.recheck import (
    MAX_LOOKS_A_PASS,
    ask_since,
    choose,
    is_due,
    look_interval_days,
    shows_with_news,
)

TODAY = date(2026, 12, 9)


def _at(day: str) -> float:
    """Noon on *day*, as the watch list stores a time."""
    return datetime.strptime(day + " 12:00", "%Y-%m-%d %H:%M").timestamp()


def _entry(title="Heartland (2007) (CA)", air_date="2026-12-06", added="2026-12-07",
           last_look="2026-12-08", year="2007", path=None):
    return {"path": path or f"/tv/{title}/{air_date}-{added}-{last_look}.mkv", "title": title,
            "series_year": year, "air_date": air_date, "added": _at(added),
            "last_look": _at(last_look) if last_look else 0.0}


# ── how often ────────────────────────────────────────────────────────────────

def test_a_new_episode_is_looked_for_every_day():
    assert look_interval_days(_entry(air_date="2026-12-06"), TODAY) == 1
    assert look_interval_days(_entry(air_date="2026-11-25"), TODAY) == 1


def test_after_a_fortnight_it_is_looked_for_weekly():
    assert look_interval_days(_entry(air_date="2026-11-24"), TODAY) == 7
    assert look_interval_days(_entry(air_date="2026-10-10"), TODAY) == 7


def test_after_two_months_it_is_looked_for_monthly():
    assert look_interval_days(_entry(air_date="2026-10-09"), TODAY) == 30


def test_an_old_season_imported_today_is_monthly_from_the_start():
    """It aired years ago; a recording for it is no likelier tomorrow than any other day."""
    assert look_interval_days(_entry(air_date="2014-03-04", added="2026-12-09"), TODAY) == 30


def test_an_episode_with_no_air_date_is_judged_by_how_long_it_has_waited():
    assert look_interval_days(_entry(air_date="", added="2026-12-01"), TODAY) == 1
    assert look_interval_days(_entry(air_date="", added="2026-11-01"), TODAY) == 7
    assert look_interval_days(_entry(air_date="", added="2026-06-01"), TODAY) == 30


def test_an_episode_is_due_when_its_days_have_passed():
    assert is_due(_entry(air_date="2026-12-06", last_look="2026-12-08"), TODAY) is True
    assert is_due(_entry(air_date="2026-12-06", last_look="2026-12-09"), TODAY) is False
    assert is_due(_entry(air_date="2026-11-01", last_look="2026-12-03"), TODAY) is False
    assert is_due(_entry(air_date="2026-11-01", last_look="2026-12-02"), TODAY) is True
    assert is_due(_entry(air_date="2026-06-01", last_look="2026-11-10"), TODAY) is False
    assert is_due(_entry(air_date="2026-06-01", last_look="2026-11-09"), TODAY) is True


def test_an_episode_never_looked_at_is_due():
    assert is_due(_entry(air_date="2014-03-04", last_look=None), TODAY) is True


# ── what the catalogue added ─────────────────────────────────────────────────

def test_the_catalogue_is_asked_from_the_day_before_the_last_pass():
    assert ask_since("2026-12-08", TODAY) == date(2026, 12, 7)


def test_the_first_pass_asks_a_few_days_back():
    assert ask_since("", TODAY) == date(2026, 12, 6)
    assert ask_since("not a date", TODAY) == date(2026, 12, 6)


def test_a_last_pass_dated_in_the_future_is_not_believed():
    """A clock that was wrong once must not stop the catalogue being asked until that day comes."""
    assert ask_since("2027-06-01", TODAY) == date(2026, 12, 6)


def test_a_new_entry_for_a_waiting_show_is_news():
    waiting = [_entry(), _entry(title="Futurama", year="1999")]
    added = [{"name": "Heartland - Season 20 (2026)"}, {"name": "The Ark - Season 3 (2026)"}]
    assert shows_with_news(waiting, added) == {"Heartland (2007) (CA)"}


def test_a_new_entry_under_any_season_number_is_news():
    """The catalogue may number the season differently; the look works that out."""
    waiting = [_entry(title="Futurama", year="1999")]
    assert shows_with_news(waiting, [{"name": "Futurama - Season 14 (2014)"}]) == {"Futurama"}


def test_a_spin_off_or_another_show_is_not_news():
    waiting = [_entry()]
    added = [{"name": "Murder in the Heartland - Season 2 (2019) [TTS]"},
             {"name": "Heartland - Season 3 (2005)"}]
    assert shows_with_news(waiting, added) == set()


# ── the pass ─────────────────────────────────────────────────────────────────

def test_a_show_with_news_is_looked_at_whether_due_or_not():
    old = _entry(air_date="2026-06-01", last_look="2026-12-08")
    assert choose([old], TODAY) == []
    assert choose([old], TODAY, with_news={"Heartland (2007) (CA)"}) == [old]


def test_news_comes_first_then_the_longest_unlooked_at():
    newsworthy = _entry(title="Futurama", year="1999", air_date="2026-06-01", last_look="2026-12-08")
    stale = _entry(air_date="2026-12-01", last_look="2026-12-05")
    staler = _entry(air_date="2026-12-02", last_look="2026-12-03")
    fresh = _entry(air_date="2026-12-06", last_look="2026-12-09")
    chosen = choose([stale, fresh, newsworthy, staler], TODAY, with_news={"Futurama"})
    assert chosen == [newsworthy, staler, stale]


def test_a_pass_looks_at_no_more_than_its_limit_and_leaves_the_rest_their_turn():
    waiting = [_entry(air_date="2026-12-06", last_look=f"2026-11-{day:02d}", path=f"/tv/{day}.mkv")
               for day in range(1, 29)]
    chosen = choose(waiting, TODAY, limit=5)
    assert [entry["path"] for entry in chosen] == [f"/tv/{day}.mkv" for day in range(1, 6)]
    assert MAX_LOOKS_A_PASS >= 20
