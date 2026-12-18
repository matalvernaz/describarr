"""A season entry from another production of the same name is not offered, and a season the catalogue numbers differently is found by the episode's title.

Three live cases, all 2026-12-09.

All Creatures Great and Small: the library's is the 1978 series and the catalogue holds only the 2020 remake. Nothing separated them, so 24 episodes each downloaded and aligned the remake's recording (the gate refused them all).

Futurama: Sonarr numbers the 2026 season 11. The catalogue's "Season 11" is the 2023 season, and its 2026 season is "Season 14", filed with the year mistyped as 2014. The number's pick was the wrong season's pack every week, and the right pack was never opened.

Family Guy: the catalogue files season 4, which aired in 2005 and 2006, as 2002. It is the right pack, so a date alone must never drop an entry.
"""

import zipfile

from describarr.matcher import (
    _extra_title_words,
    find_season,
    find_season_elsewhere,
    names_this_show,
    number_names_another,
    titled_recording,
)


def _results(*names):
    return [{"name": name, "url": f"https://audiovault.net/download/{index}"}
            for index, name in enumerate(names)]


def _names(found):
    return [entry["name"] for entry in found]


REMAKE_ONLY = _results(
    "All Creatures Great and Small - Season 1 (2020)",
    "All Creatures Great and Small - Season 2 (2021)",
    "All Creatures Great and Small - Season 3 (2022)",
    "All Creatures Great and Small - Season 4 (2023)",
    "All Creatures Great and Small - Season 5 (2024)",
    "All Creatures Great and Small - Season 6 (2025)",
)

# ── the catalogue's only season 1 belongs to a later production ──────────────

def test_a_remakes_first_season_is_not_the_originals():
    assert find_season(REMAKE_ONLY, "All Creatures Great and Small", 1, series_year="1978") == []


def test_a_remakes_later_seasons_are_not_the_originals_either():
    """Season 3 of the 1978 series aired in 1980; the entry dated 2022 is the remake's third."""
    assert find_season(REMAKE_ONLY, "All Creatures Great and Small", 3, series_year="1978") == []


def test_the_remake_itself_is_still_found():
    found = find_season(REMAKE_ONLY, "All Creatures Great and Small", 3, series_year="2020")
    assert _names(found) == ["All Creatures Great and Small - Season 3 (2022)"]


def test_a_remake_filed_whole_under_its_year_is_recognised_too():
    """A show the catalogue has not split into seasons is one entry dated for the production."""
    results = _results("Shogun (2024)")
    assert find_season(results, "Shogun", 1, series_year="1980") == []


def test_the_originals_own_seasons_survive_beside_a_remake():
    """Only what is dated from the remake's start on goes: the original's season 5 is still its own."""
    results = _results(
        "Some Show - Season 5 (1982)",
        "Some Show - Season 1 (2020)",
        "Some Show - Season 5 (2024)",
    )
    found = find_season(results, "Some Show", 5, series_year="1978")
    assert _names(found) == ["Some Show - Season 5 (1982)"]


def test_a_first_season_dated_a_year_or_two_off_is_the_same_production():
    """A catalogue dates a season by air year or by upload year; that wobble is not a remake."""
    results = _results("Some Show - Season 1 (2009)", "Some Show - Season 4 (2012)")
    found = find_season(results, "Some Show", 4, series_year="2007")
    assert _names(found) == ["Some Show - Season 4 (2012)"]


def test_a_show_that_has_its_own_first_season_keeps_every_later_entry():
    """With the series' own season 1 in the catalogue there is no sign of a mix-up, so nothing is
    dropped for a second "Season 1" dated later (a newer narration of the same season)."""
    results = _results(
        "Some Show - Season 1 (2019)",
        "Some Show - Season 1 (2024) [New Description]",
        "Some Show - Season 6 (2024)",
    )
    found = find_season(results, "Some Show", 6, series_year="2019")
    assert _names(found) == ["Some Show - Season 6 (2024)"]


def test_a_revival_with_no_first_season_in_the_catalogue_is_kept():
    """No season 1 to judge by means no evidence of another production."""
    results = _results("Futurama - Season 11 (2023)")
    found = find_season(results, "Futurama", 11, series_year="1999")
    assert _names(found) == ["Futurama - Season 11 (2023)"]


def test_another_shows_first_season_says_nothing_about_this_show():
    """"Heartland: Hudson - Season 1 (2019)" is a spin-off, not Heartland's first season."""
    results = _results("Heartland: Hudson - Season 1 (2019)", "Heartland - Season 12 (2018)")
    found = find_season(results, "Heartland", 12, series_year="2007")
    assert _names(found) == ["Heartland - Season 12 (2018)"]


def test_a_spin_off_is_told_from_a_show_sonarr_names_with_its_country():
    """Sonarr's "Heartland (2007) (CA)" is the catalogue's "Heartland"; the country is not a title word
    a spin-off would have to repeat to be recognised as one."""
    results = _results("Murder in the Heartland - Season 2 (2019) [TTS]", "Heartland: Hudson - Season 2 (2019)")
    assert find_season(results, "Heartland (2007) (CA)", 2, series_year="2007") == []


def test_a_show_named_with_its_country_still_finds_its_own_entry():
    results = _results("Heartland - Season 2 (2008)", "The Office UK - Season 2 (2002)")
    found = find_season(results, "Heartland (2007) (CA)", 2, series_year="2007")
    assert _names(found) == ["Heartland - Season 2 (2008)"]
    found = find_season(results, "The Office (UK)", 2, series_year="2001")
    assert _names(found) == ["The Office UK - Season 2 (2002)"]


def test_a_title_that_is_only_a_country_word_keeps_it():
    """ "Us" is the whole title there, not a qualifier to set aside. """
    assert _extra_title_words("us", "them") == set()
    assert _extra_title_words("us", "us and them") == {"them"}


def test_a_series_year_that_is_no_year_judges_nothing():
    """A hand-typed 0 is not a year a remake could be told from."""
    found = find_season(REMAKE_ONLY, "All Creatures Great and Small", 3, "0")
    assert _names(found) == ["All Creatures Great and Small - Season 3 (2022)"]


def test_without_a_series_year_nothing_is_judged():
    found = find_season(REMAKE_ONLY, "All Creatures Great and Small", 3)
    assert _names(found) == ["All Creatures Great and Small - Season 3 (2022)"]


# ── the year the episode aired ───────────────────────────────────────────────

def test_the_air_year_picks_between_two_numberings_of_one_season():
    """The catalogue's own entries: season 8 of one numbering is 2011's, of the other 2023's, and
    Sonarr's season 8 aired in 2023. The series year alone guessed 2006 and took the 2011 one."""
    results = _results("Futurama - Season 08 (2011) [TTS]", "Futurama - Season 8 (2023)")
    found = find_season(results, "Futurama", 8, series_year="1999", air_year=2023)
    assert _names(found) == ["Futurama - Season 8 (2023)"]


def test_without_an_air_year_the_series_year_guesses_as_before():
    results = _results("Futurama - Season 08 (2011) [TTS]", "Futurama - Season 8 (2023)")
    found = find_season(results, "Futurama", 8, series_year="1999")
    assert _names(found) == ["Futurama - Season 08 (2011) [TTS]"]


def test_a_pack_dated_years_from_the_air_date_is_still_offered():
    """Family Guy's season 4 aired in 2005 and is filed as 2002: the right pack, with a wrong year."""
    results = _results("Family Guy - Season 04 (2002)", "Family Guy - Season 06 (2005)")
    found = find_season(results, "Family Guy", 4, series_year="1999", air_year=2005)
    assert _names(found) == ["Family Guy - Season 04 (2002)"]


def test_the_air_year_alone_is_enough_to_pick():
    """A manual retry can carry no series year; the year the episode aired still separates them."""
    results = _results("Futurama - Season 11 (2023) [TTS]", "Futurama - Season 11 (2026)")
    found = find_season(results, "Futurama", 11, air_year=2026)
    assert _names(found) == ["Futurama - Season 11 (2026)"]


def test_an_entry_with_no_year_is_kept_whatever_the_air_year():
    results = _results("Some Show - Season 4")
    found = find_season(results, "Some Show", 4, series_year="2022", air_year=2026)
    assert _names(found) == ["Some Show - Season 4"]


# ── the season the catalogue numbers differently ─────────────────────────────

def _entries(*numbered_names):
    """Catalogue entries with the ids given: the catalogue numbers entries as they are added."""
    return [{"name": name, "url": f"https://audiovault.net/download/{entry_id}"}
            for entry_id, name in numbered_names]


# The catalogue's own entries and ids for the show's later seasons.
FUTURAMA = _entries(
    (25236, "Futurama - Season 10 (2013) [TTS]"),
    (25250, "Futurama - Season 11 (2023) [TTS]"),
    (25265, "Futurama - Season 12 (2024) [TTS]"),
    (25314, "futurama - Season 13 (2025) [TTS]"),
    (27852, "Futurama - Season 14 (2014)"),
    (20034, "Futurama - Season 8 (2023)"),
    (22498, "Futurama - Season 9 (2024)"),
)


def test_the_newest_entry_is_opened_for_an_episode_that_aired_lately():
    """Sonarr's S11E07 aired in 2026. Its pack is the one added last, whatever its year says."""
    found = find_season_elsewhere(FUTURAMA, "Futurama", 11, 2026, series_year="1999", recent=True)
    assert _names(found)[0] == "Futurama - Season 14 (2014)"


def test_only_two_packs_are_offered_and_the_newest_comes_before_the_year_before():
    """Each pack opened is a download from a daily allowance, so the list is short and best first."""
    found = find_season_elsewhere(FUTURAMA, "Futurama", 11, 2026, series_year="1999", recent=True)
    assert _names(found) == ["Futurama - Season 14 (2014)", "futurama - Season 13 (2025) [TTS]"]


def test_the_newest_entry_says_nothing_about_an_old_episode():
    """An episode that aired in 2010 is not in whatever the catalogue added last week."""
    assert find_season_elsewhere(FUTURAMA, "Futurama", 6, 2010, series_year="1999") == []


def test_a_pack_dated_the_year_the_episode_aired_comes_first():
    results = FUTURAMA + _entries((28200, "Futurama - Season 15 (2027)"), (28100, "Futurama - Season 14 (2026)"))
    found = find_season_elsewhere(results, "Futurama", 11, 2026, series_year="1999", recent=True)
    assert _names(found) == ["Futurama - Season 14 (2026)", "Futurama - Season 15 (2027)"]


def test_the_year_before_comes_ahead_of_the_year_after():
    """A season is dated by the year it began more often than by the year it was added."""
    results = _entries(
        (1, "Some Show - Season 13 (2027)"),
        (2, "Some Show - Season 12 (2025)"),
        (3, "Some Show - Season 11 (2020)"),
    )
    found = find_season_elsewhere(results, "Some Show", 11, 2026)
    assert _names(found) == ["Some Show - Season 12 (2025)", "Some Show - Season 13 (2027)"]


def test_what_the_number_already_offers_is_not_offered_again():
    """The newest entry is the number's own here, so there is no newer one to open instead."""
    results = _entries((25314, "Some Show - Season 13 (2025)"), (27852, "Some Show - Season 11 (2026)"))
    found = find_season_elsewhere(results, "Some Show", 11, 2026, series_year="1999", recent=True)
    assert _names(found) == ["Some Show - Season 13 (2025)"]


def test_a_human_narration_comes_before_a_synthetic_one_of_the_same_year():
    results = _entries((1, "Some Show - Season 14 (2026) [TTS]"), (2, "Some Show - Season 11 (2026)"))
    found = find_season_elsewhere(results, "Some Show", 9, 2026)
    assert _names(found) == ["Some Show - Season 11 (2026)", "Some Show - Season 14 (2026) [TTS]"]


def test_other_shows_and_unusable_entries_are_never_offered():
    """Each of the others is newer and dated for the year: only the show's own usable entry comes back."""
    results = _entries(
        (1, "Futurama - Season 12 (2023) [TTS]"),
        (2, "Futurama: Worlds of Tomorrow - Season 1 (2026)"),
        (3, "Disenchantment - Season 5 (2026)"),
        (4, "Futurama - Season 14 (2026) [Persian Description]"),
        (5, "Futurama - Season 14 not described (2026)"),
    )
    found = find_season_elsewhere(results, "Futurama", 11, 2026, series_year="1999", recent=True)
    assert _names(found) == ["Futurama - Season 12 (2023) [TTS]"]


def test_an_entry_marked_undescribed_in_a_tag_is_not_this_shows():
    """A tag is set aside when names are compared, so the marker has to be looked for by itself."""
    assert names_this_show("Futurama", "Futurama - Season 14 (2026) [Not Described]") is False
    assert names_this_show("Futurama", "Futurama - Season 14 (2026)") is True


def test_an_entry_dated_before_the_series_began_is_never_offered():
    results = _entries((1, "Some Show - Season 2 (2019)"))
    assert find_season_elsewhere(results, "Some Show", 1, 2020, series_year="2020", recent=True) == []


def test_a_remakes_packs_are_not_offered_under_another_number_either():
    found = find_season_elsewhere(
        REMAKE_ONLY, "All Creatures Great and Small", 3, 2020, series_year="1978", recent=True,
    )
    assert found == []


def test_no_air_year_offers_nothing():
    assert find_season_elsewhere(FUTURAMA, "Futurama", 11, None, series_year="1999", recent=True) == []


# ── what a pack's own files say ──────────────────────────────────────────────

def _pack(tmp_path, names):
    zip_path = tmp_path / "pack.zip"
    with zipfile.ZipFile(zip_path, "w") as archive:
        for name in names:
            archive.writestr(f"Futurama - Season 11/{name}", name.encode())
    return zip_path


SEASON_OF_2023 = [
    "[S11.E06] I Know What You Did Next Xmas.mp3",
    "[S11.E07] Rage Against the Vaccine.mp3",
    "[S11.E08] Zapp Gets Canceled.mp3",
]


def test_a_number_filed_under_another_episodes_title_is_the_sign(tmp_path):
    pack = _pack(tmp_path, SEASON_OF_2023)
    assert number_names_another(pack, tmp_path / "x", 7, "The Numberland Gap", "Futurama") is True


def test_a_number_filed_under_the_episodes_own_title_is_no_sign(tmp_path):
    pack = _pack(tmp_path, SEASON_OF_2023)
    assert number_names_another(pack, tmp_path / "x", 7, "Rage Against the Vaccine", "Futurama") is False


def test_one_file_under_the_number_that_is_this_episode_is_no_sign(tmp_path):
    """Two recordings carry the number and one is titled as the episode: the numbering agrees."""
    pack = _pack(tmp_path, ["[S11.E07] Rage Against the Vaccine.mp3", "[S11.E07] The Numberland Gap.mp3"])
    assert number_names_another(pack, tmp_path / "x", 7, "The Numberland Gap", "Futurama") is False


def test_a_near_spelling_of_the_title_is_no_sign(tmp_path):
    pack = _pack(tmp_path, SEASON_OF_2023)
    assert number_names_another(pack, tmp_path / "x", 8, "Zapp Gets Cancelled", "Futurama") is False


def test_files_that_carry_no_title_are_no_sign(tmp_path):
    pack = _pack(tmp_path, ["S11E06.mp3", "S11E07.mp3"])
    assert number_names_another(pack, tmp_path / "x", 7, "The Numberland Gap", "Futurama") is False


def test_a_number_the_pack_does_not_have_is_no_sign(tmp_path):
    pack = _pack(tmp_path, SEASON_OF_2023)
    assert number_names_another(pack, tmp_path / "x", 9, "The Numberland Gap", "Futurama") is False


def test_an_episode_titled_only_by_its_number_is_no_sign(tmp_path):
    """Every season has an "Episode 7": a library title like that says nothing about numbering."""
    pack = _pack(tmp_path, SEASON_OF_2023)
    assert number_names_another(pack, tmp_path / "x", 7, "Episode 7", "Futurama") is False
    assert number_names_another(pack, tmp_path / "x", 7, "", "Futurama") is False


def test_the_file_titled_as_the_episode_is_found_whatever_its_number(tmp_path):
    pack = _pack(tmp_path, ["[S14.E06] Another One.mp3", "[S14.E07] The Numberland Gap.mp3"])
    found = titled_recording(pack, tmp_path / "x", "The Numberland Gap", "Futurama")
    assert found is not None and found.name == "[S14.E07] The Numberland Gap.mp3"


def test_a_near_spelling_is_not_taken_from_a_pack_opened_on_a_date(tmp_path):
    """Only the title says this file is the episode, so it has to say so exactly."""
    pack = _pack(tmp_path, ["[S14.E07] The Numberland Gaps.mp3"])
    assert titled_recording(pack, tmp_path / "x", "The Numberland Gap", "Futurama") is None


def test_a_pack_with_no_such_title_gives_nothing(tmp_path):
    pack = _pack(tmp_path, SEASON_OF_2023)
    assert titled_recording(pack, tmp_path / "x", "The Numberland Gap", "Futurama") is None
    assert titled_recording(pack, tmp_path / "x", "Episode 7", "Futurama") is None
