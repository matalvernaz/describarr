"""A search reads every page of its answer, and the catalogue can be asked what is new.

AudioVault answers 100 entries a page, in name order. Only the first page was read, so a show whose name is a common word never reached its own entries: "You" has 181, and "You - Season 1 (2018)" is on page two (2026-12-09). The page links below are the site's own markup, copied that day.
"""

from datetime import date

import pytest

import describarr.audiovault as audiovault
from describarr.audiovault import AudioVaultClient, _next_page

FIRST_OF_TWO = (
    '<li class="page-item active" aria-current="page"><span class="page-link">1</span></li>'
    '<li class="page-item"><a class="page-link" href="https://audiovault.net/shows?search=House&amp;page=2">2</a></li>'
    '<li class="page-item"> <a class="page-link" href="https://audiovault.net/shows?search=House&amp;page=2" '
    'rel="next" aria-label="Next &raquo;">&rsaquo;</a> </li>'
)
LAST_OF_TWO = (
    '<li class="page-item"><a class="page-link" href="https://audiovault.net/shows?search=House&amp;page=1" '
    'rel="prev" aria-label="&laquo; Previous">&lsaquo;</a></li>'
    '<li class="page-item"><a class="page-link" href="https://audiovault.net/shows?search=House&amp;page=1">1</a></li>'
    '<li class="page-item active" aria-current="page"><span class="page-link">2</span></li>'
)


def _client(monkeypatch, pages):
    """A client that skipped login, whose pages come from *pages* (page number to markup) and whose entries are whatever the markup lists after "entries:"."""
    client = AudioVaultClient.__new__(AudioVaultClient)
    asked = []

    def fake_page(path, query, page):
        asked.append((query, page))
        return pages[page]

    def fake_parse(html):
        listed = html.split("entries:", 1)[1].split("|")[0]
        return [{"name": name, "url": f"https://audiovault.net/download/{name}"}
                for name in listed.split(",") if name]

    monkeypatch.setattr(client, "_search_page", fake_page)
    monkeypatch.setattr(audiovault, "_parse_results_table", fake_parse)
    return client, asked


def test_the_pager_names_the_next_page():
    assert _next_page(FIRST_OF_TWO) == 2


def test_the_last_page_has_no_next():
    assert _next_page(LAST_OF_TWO) is None
    assert _next_page("<table></table>") is None
    assert _next_page("") is None


def test_the_next_link_is_read_whichever_way_round_its_attributes_come():
    assert _next_page("<a rel='next' class=\"page-link\" href=\"/shows?page=7&amp;search=You\">") == 7


def test_a_search_reads_the_second_page(monkeypatch):
    """The live case: the show's own seasons are past the first hundred names."""
    client, asked = _client(monkeypatch, {
        1: "entries:Are You My First - Season 1 (2025),The Secrets of Your Food (2017)|" + FIRST_OF_TWO,
        2: "entries:You - Season 1 (2018),Your Honor - Season 2 (2023)|" + LAST_OF_TWO,
    })

    names = [entry["name"] for entry in client._search_once("/shows", "You")]

    assert names == [
        "Are You My First - Season 1 (2025)", "The Secrets of Your Food (2017)",
        "You - Season 1 (2018)", "Your Honor - Season 2 (2023)",
    ]
    assert asked == [("You", 1), ("You", 2)]


def test_a_single_page_is_asked_for_once(monkeypatch):
    client, asked = _client(monkeypatch, {1: "entries:Up (2009)|" + "<table></table>"})

    assert [entry["name"] for entry in client._search_once("/movies", "Up")] == ["Up (2009)"]
    assert asked == [("Up", 1)]


def test_a_pager_that_points_back_at_itself_ends_the_search(monkeypatch):
    """A next link that does not move forward must not be followed for ever."""
    stuck = "entries:One|" + FIRST_OF_TWO.replace("page=2", "page=1")
    client, asked = _client(monkeypatch, {1: stuck})

    assert [entry["name"] for entry in client._search_once("/shows", "One")] == ["One"]
    assert asked == [("One", 1)]


def test_a_search_stops_at_the_page_limit(monkeypatch):
    def page(number):
        return f"entries:Entry {number}|" + FIRST_OF_TWO.replace("page=2", f"page={number + 1}")

    pages = {number: page(number) for number in range(1, audiovault._MAX_SEARCH_PAGES + 5)}
    client, asked = _client(monkeypatch, pages)

    found = client._search_once("/shows", "The")

    assert len(found) == audiovault._MAX_SEARCH_PAGES
    assert [number for _, number in asked] == list(range(1, audiovault._MAX_SEARCH_PAGES + 1))


def test_a_session_that_cannot_be_renewed_ends_the_search_with_what_it_has(monkeypatch):
    """`_search_page` answers None when signing in again failed; the pages already read are kept."""
    client, asked = _client(monkeypatch, {1: "entries:One|" + FIRST_OF_TWO, 2: None})

    assert [entry["name"] for entry in client._search_once("/shows", "One")] == ["One"]


class _Reply:
    def __init__(self, text="", url="https://audiovault.net/shows"):
        self.text = text
        self.url = url

    def raise_for_status(self):
        pass


class _Session:
    """A session that records what it was asked and answers from a list, in order."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.gets = []
        self.posts = []

    def get(self, url, params=None, timeout=None):
        self.gets.append((url, dict(params or {})))
        return self.replies.pop(0)

    def post(self, url, data=None, timeout=None):
        self.posts.append((url, dict(data or {})))
        return self.replies.pop(0)


def _signed_in(replies):
    client = AudioVaultClient.__new__(AudioVaultClient)
    client._session = _Session(replies)
    return client


def test_the_first_page_is_asked_for_plainly_and_later_ones_by_number():
    """The site's own first-page address carries no page, and a later page asked without one is the first again."""
    client = _signed_in([_Reply("one"), _Reply("two")])

    assert client._search_page("/shows", "You", 1) == "one"
    assert client._search_page("/shows", "You", 2) == "two"

    assert client._session.gets == [
        ("https://audiovault.net/shows", {"search": "You"}),
        ("https://audiovault.net/shows", {"search": "You", "page": "2"}),
    ]


# ── the same question asked again ────────────────────────────────────────────

def test_the_same_search_is_not_sent_twice_in_a_row(monkeypatch):
    """Looking up a season's episodes one after another asked the site the same question for each."""
    client = AudioVaultClient.__new__(AudioVaultClient)
    now = [1000.0]
    client._clock = lambda: now[0]
    sent = []

    def fake_search_once(path, query):
        sent.append(query)
        return [{"name": "Heartland - Season 19 (2025)", "url": "u"}]

    monkeypatch.setattr(client, "_search_once", fake_search_once)

    first = client._search("/shows", "Heartland")
    second = client._search("/shows", "Heartland")

    assert first == second == [{"name": "Heartland - Season 19 (2025)", "url": "u"}]
    assert sent == ["Heartland"]


def test_a_search_is_sent_again_once_its_answer_is_old(monkeypatch):
    client = AudioVaultClient.__new__(AudioVaultClient)
    now = [1000.0]
    client._clock = lambda: now[0]
    sent = []
    monkeypatch.setattr(client, "_search_once", lambda path, query: sent.append(query) or [])

    client._search("/shows", "Heartland")
    now[0] += audiovault._SEARCH_MEMO_SECONDS + 1
    client._search("/shows", "Heartland")

    assert sent == ["Heartland", "Heartland"]


def test_a_remembered_answer_cannot_be_changed_by_its_caller(monkeypatch):
    client = AudioVaultClient.__new__(AudioVaultClient)
    client._clock = lambda: 1000.0
    monkeypatch.setattr(client, "_search_once",
                        lambda path, query: [{"name": "Heartland - Season 19 (2025)", "url": "u"}])

    client._search("/shows", "Heartland").clear()
    # The second answer is the remembered one; neither the list nor an entry in it is the memory's own.
    remembered = client._search("/shows", "Heartland")
    remembered[0]["name"] = "changed"
    remembered.clear()

    assert client._search("/shows", "Heartland") == [{"name": "Heartland - Season 19 (2025)", "url": "u"}]


def test_old_answers_are_dropped_when_a_new_one_is_kept(monkeypatch):
    """The memory holds the shows in play, not every show ever asked about."""
    client = AudioVaultClient.__new__(AudioVaultClient)
    now = [1000.0]
    client._clock = lambda: now[0]
    monkeypatch.setattr(client, "_search_once", lambda path, query: [])

    client._search("/shows", "Heartland")
    client._search("/shows", "Futurama")
    now[0] += audiovault._SEARCH_MEMO_SECONDS + 1
    client._search("/shows", "South Park")

    assert list(client._search_memo) == [("/shows", "South Park")]


def test_shows_and_films_are_remembered_apart(monkeypatch):
    client = AudioVaultClient.__new__(AudioVaultClient)
    client._clock = lambda: 1000.0
    sent = []
    monkeypatch.setattr(client, "_search_once", lambda path, query: sent.append(path) or [])

    client._search("/shows", "Heat")
    client._search("/movies", "Heat")

    assert sent == ["/shows", "/movies"]


# ── what the catalogue has added ─────────────────────────────────────────────

def _dated_client(monkeypatch, pages):
    client = AudioVaultClient.__new__(AudioVaultClient)
    asked = []

    def fake_page(kind, since, token, page):
        asked.append((kind, since, token, page))
        return pages[page]

    def fake_parse(html):
        listed = html.split("entries:", 1)[1].split("|")[0]
        return [{"name": name, "url": f"https://audiovault.net/download/{index}"}
                for index, name in enumerate(listed.split(",")) if name]

    monkeypatch.setattr(client, "_form_token", lambda: "token-1")
    monkeypatch.setattr(client, "_added_page", fake_page)
    monkeypatch.setattr(audiovault, "_parse_results_table", fake_parse)
    return client, asked


def test_new_entries_are_asked_for_by_date(monkeypatch):
    client, asked = _dated_client(monkeypatch, {
        1: "entries:The Ark - Season 3 (2026),The Chosen - Season 6 (2026)|<table></table>"})

    found = client.added_since("show", date(2026, 12, 7))

    assert [entry["name"] for entry in found] == ["The Ark - Season 3 (2026)", "The Chosen - Season 6 (2026)"]
    assert asked == [("show", date(2026, 12, 7), "token-1", 1)]


def test_a_long_list_of_new_entries_is_read_to_its_end(monkeypatch):
    """The by-date answer is paged the same way; its later pages are the same form sent to ?page=N."""
    by_date_pager = FIRST_OF_TWO.replace("shows?search=House&amp;page=2", "search?page=2")
    client, asked = _dated_client(monkeypatch, {
        1: "entries:Danny Go! - Season 3 (2026)|" + by_date_pager,
        2: "entries:Dark Matter - Season 2 (2026)|<table></table>",
    })

    found = client.added_since("show", date(2026, 6, 1))

    assert [entry["name"] for entry in found] == ["Danny Go! - Season 3 (2026)", "Dark Matter - Season 2 (2026)"]
    assert [page for *_, page in asked] == [1, 2]


def test_only_shows_and_films_can_be_asked_for(monkeypatch):
    client, _ = _dated_client(monkeypatch, {1: "entries:|"})

    with pytest.raises(ValueError):
        client.added_since("everything", date(2026, 12, 7))


def test_the_by_date_form_carries_the_token_the_day_and_the_kind():
    client = _signed_in([_Reply("answer", url="https://audiovault.net/search")])

    assert client._added_page("movie", date(2026, 12, 7), "token-1", 1) == "answer"

    assert client._session.posts == [
        ("https://audiovault.net/search", {"_token": "token-1", "date": "2026-12-07", "type": "movie"}),
    ]


def test_a_later_page_of_the_by_date_answer_is_the_same_form_sent_to_that_page():
    client = _signed_in([_Reply("more", url="https://audiovault.net/search?page=3")])

    client._added_page("show", date(2026, 6, 1), "token-1", 3)

    assert client._session.posts == [
        ("https://audiovault.net/search?page=3", {"_token": "token-1", "date": "2026-06-01", "type": "show"}),
    ]


def test_a_sign_in_page_is_not_taken_for_nothing_new():
    """A session that has lapsed answers with the sign-in page, which lists no entries: that must not read as an empty day."""
    client = _signed_in([_Reply("<form>sign in</form>", url="https://audiovault.net/login")])

    with pytest.raises(audiovault.LoginError):
        client._added_page("show", date(2026, 12, 7), "token-1", 1)
