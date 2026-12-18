"""AudioVault client: login, search, and download audio description files."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import date
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

BASE_URL = "https://audiovault.net"


# Punctuation collapsed to spaces when a literal search returns nothing.
# AudioVault's search is a literal substring match, so a hyphenation or
# colon difference between the request title and the catalog spelling
# ("The 40 Year-Old Virgin" vs "The 40 Year Old Virgin") yields zero rows.
_SEARCH_FALLBACK_PUNCT_RE = re.compile(r"[-–—:]")


def _normalize_search_query(query: str) -> str:
    """Collapse dashes/colons to spaces and squeeze runs of whitespace."""
    return " ".join(_SEARCH_FALLBACK_PUNCT_RE.sub(" ", query).split())


# "&" and "and" are two spellings of one title, and the literal search knows
# only the catalogue's: Sonarr's "Law & Order: Special Victims Unit" is
# AudioVault's "Law and Order: Special Victims Unit", and 595 episodes were
# recorded as having no source (2026-10-10).
_AMPERSAND_RE = re.compile(r"\s*&\s*")
_AND_WORD_RE = re.compile(r"\band\b", re.IGNORECASE)


def _swap_ampersand(query: str) -> str:
    """*query* with its "&" written "and", or its "and" written "&"."""
    if "&" in query:
        return _AMPERSAND_RE.sub(" and ", query).strip()
    return _AND_WORD_RE.sub("&", query)


def _search_queries(query: str) -> list[str]:
    """The spellings of *query* searched: as given, with "&" and "and"
    swapped, then each with its punctuation collapsed."""
    spellings = (query, _swap_ampersand(query))
    queries: list[str] = []
    for variant in spellings + tuple(_normalize_search_query(s) for s in spellings):
        if variant and variant not in queries:
            queries.append(variant)
    return queries


# A search answers 100 entries a page, in name order, with a link to the next.
# Only the first page was ever read, so a show whose name is a common word was
# cut off before its own entries: "You" has 181, and "You - Season 1 (2018)"
# is on page two (2026-12-09). Ten pages is far past any real title.
_MAX_SEARCH_PAGES = 10
# The pager's link to the following page:
# <a class="page-link" href="https://audiovault.net/shows?search=You&amp;page=2" rel="next" ...>
_NEXT_PAGE_LINK_RE = re.compile(r"<a\b[^>]*\brel=[\"']next[\"'][^>]*>", re.IGNORECASE)
_PAGE_NUMBER_RE = re.compile(r"[?&;]page=(\d+)")

# How long a search's answer is reused. Looking up a season's episodes one
# after another asked the same question of the site for each of them.
_SEARCH_MEMO_SECONDS = 600


def _next_page(html: str) -> Optional[int]:
    """The number of the page after this one, or None on the last page."""
    link = _NEXT_PAGE_LINK_RE.search(html or "")
    if not link:
        return None
    number = _PAGE_NUMBER_RE.search(link.group(0))
    return int(number.group(1)) if number else None


def _is_login_url(url: str) -> bool:
    """True iff *url* is the AudioVault login endpoint, with or without
    query string. ``url.endswith("/login")`` alone misses ``/login?next=…``
    and silently caches the login page as media."""
    try:
        path = urlparse(url).path
    except ValueError:
        return False
    return path.rstrip("/").endswith("/login")


# Content-Type values AudioVault legitimately serves for downloads.
# Anything else (most importantly ``text/html``) is rejected so a login
# / error / quota page can never be cached as media.
_ACCEPTABLE_MEDIA_PREFIXES = ("audio/", "video/")
_ACCEPTABLE_MEDIA_TYPES = frozenset({
    "application/zip",
    "application/x-zip-compressed",
    "application/octet-stream",
})


def _is_acceptable_media_type(content_type: str) -> bool:
    if not content_type:
        return True  # absent header → trust Content-Disposition / extension
    if any(content_type.startswith(p) for p in _ACCEPTABLE_MEDIA_PREFIXES):
        return True
    return content_type in _ACCEPTABLE_MEDIA_TYPES


# Leading bytes of the container formats AudioVault serves. Checked when the
# Content-Type header is not one we accept: the CDN has been observed labelling
# a perfectly good MP3 ``application/x-font-gdos``, and rejecting on the header
# alone stranded that title on every retry.
_MEDIA_MAGIC = (
    b"ID3",          # MP3 with an ID3v2 tag
    b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xe3",  # bare MPEG frame sync
    b"PK\x03\x04",   # zip (season bundles)
    b"RIFF",         # wav
    b"OggS",
    b"fLaC",
)


def _looks_like_media(head: bytes) -> bool:
    """True if *head* (the first bytes of a response body) begins with a known
    media container signature.

    The point is to tell a mislabelled media body from the login / error page
    the Content-Type guard exists to catch, so markup is rejected outright
    rather than falling through to the magic-number check.
    """
    if not head:
        return False
    if head.lstrip()[:1] == b"<":
        return False  # markup — a login, quota or error page
    if head.startswith(_MEDIA_MAGIC):
        return True
    return head[4:8] == b"ftyp"  # ISO-BMFF: mp4 / m4a / m4b

# Mimic a real Firefox request so the server doesn't reject us outright.
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:124.0) "
        "Gecko/20100101 Firefox/124.0"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-CA,en;q=0.5",
}


# What the by-date form can be asked for, in the form's own words.
_DATED_KINDS = frozenset({"show", "movie"})


class LoginError(RuntimeError):
    """Raised when AudioVault login fails."""


class DailyLimitReached(RuntimeError):
    """Raised when the AudioVault 25-downloads-per-day limit would be exceeded."""


class DownloadLimiter:
    """
    Tracks AudioVault downloads against the 25-per-day limit.

    State is persisted to *state_path* as a small JSON file so the count
    survives process restarts.  The date resets automatically at midnight.
    """

    DAILY_LIMIT = 25

    def __init__(self, state_path: Path) -> None:
        self._path = state_path

    def check_and_increment(self) -> None:
        """Increment the counter or raise DailyLimitReached."""
        today = date.today().isoformat()
        state = self._load()
        if state.get("date") != today:
            state = {"date": today, "count": 0}
        if state["count"] >= self.DAILY_LIMIT:
            raise DailyLimitReached(
                f"AudioVault daily download limit ({self.DAILY_LIMIT}) reached. "
                "The counter resets at midnight."
            )
        state["count"] += 1
        self._save(state)
        logger.info(
            "AudioVault downloads today: %d/%d", state["count"], self.DAILY_LIMIT
        )

    def would_exceed(self) -> bool:
        """Return True iff a fresh increment right now would hit the cap.

        Used by callers that want to pre-flight a slot without consuming it,
        so a transient network error during the actual download doesn't
        burn one of the 25 daily AudioVault slots.
        """
        today = date.today().isoformat()
        state = self._load()
        if state.get("date") != today:
            return False
        return int(state.get("count", 0)) >= self.DAILY_LIMIT

    def _load(self) -> dict:
        if self._path.exists():
            try:
                return json.loads(self._path.read_text())
            except (json.JSONDecodeError, ValueError):
                pass
        return {}

    def _save(self, state: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # Atomic write so a crash mid-write can't reset count back to 0 and
        # let us double-spend the AudioVault daily quota.
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(json.dumps(state))
        os.replace(tmp, self._path)


class AudioVaultClient:
    """Authenticated session for AudioVault."""

    def __init__(self, email: str, password: str) -> None:
        self._email = email
        self._password = password
        self._session = requests.Session()
        self._session.headers.update(_HEADERS)
        self._login()

    # ------------------------------------------------------------------
    # Auth
    # ------------------------------------------------------------------

    def _login(self) -> None:
        # Fetch the login page to collect the Laravel CSRF token.
        resp = self._session.get(f"{BASE_URL}/login", timeout=30)
        resp.raise_for_status()

        soup = BeautifulSoup(resp.text, "html.parser")
        token_input = soup.find("input", {"name": "_token"})
        if not token_input:
            raise LoginError("Could not find CSRF token on login page.")

        payload = {
            "_token": token_input["value"],
            "email": self._email,
            "password": self._password,
            "remember": "on",
        }

        resp = self._session.post(
            f"{BASE_URL}/login",
            data=payload,
            timeout=30,
            allow_redirects=True,
        )
        resp.raise_for_status()

        # A successful login redirects away from /login.
        if _is_login_url(resp.url):
            raise LoginError(
                "Login failed — check your AUDIOVAULT_EMAIL and AUDIOVAULT_PASSWORD."
            )

        logger.info("Logged in to AudioVault successfully.")

    def _relogin(self) -> None:
        """Re-create the session and log in again after a session expiry."""
        logger.info("Session expired — re-logging in to AudioVault.")
        self._session = requests.Session()
        self._session.headers.update(_HEADERS)
        self._login()

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------

    def search_shows(self, title: str) -> list[dict]:
        """Return a list of {'name': ..., 'url': ...} for matching TV seasons."""
        return self._search("/shows", title)

    def search_movies(self, title: str) -> list[dict]:
        """Return a list of {'name': ..., 'url': ...} for matching movies."""
        return self._search("/movies", title)

    def _search(self, path: str, query: str) -> list[dict]:
        """Every entry any spelling of *query* finds, each once, as-given first.

        One spelling's hit must not end the search: "Tom & Jerry: The Movie
        (2021)" answers the swapped spelling and the film asked for, "Tom and
        Jerry The Movie (1992)", answers only the collapsed one. The matcher
        chooses between them (by year, by title words), so it sees them all.

        An answer is reused for `_SEARCH_MEMO_SECONDS`: a season's episodes
        looked up one after another all ask for the same show.
        """
        # Tests build a client without running __init__, so neither attribute is taken for granted.
        clock: Callable[[], float] = getattr(self, "_clock", None) or time.monotonic
        memo: dict = self.__dict__.setdefault("_search_memo", {})
        now = clock()
        remembered = memo.get((path, query))
        if remembered is not None and now - remembered[0] < _SEARCH_MEMO_SECONDS:
            return [dict(entry) for entry in remembered[1]]
        results: list[dict] = []
        seen: set[str] = set()
        for spelling in _search_queries(query):
            if spelling != query:
                logger.info("Searching %r as %r as well.", query, spelling)
            for entry in self._search_once(path, spelling):
                if entry["url"] not in seen:
                    seen.add(entry["url"])
                    results.append(entry)
        # Old answers go before a new one is kept, so the memo never outgrows the shows in play.
        for key in [key for key, (kept_at, _) in memo.items() if now - kept_at >= _SEARCH_MEMO_SECONDS]:
            del memo[key]
        memo[(path, query)] = (now, [dict(entry) for entry in results])
        return results

    def _search_once(self, path: str, query: str) -> list[dict]:
        """Every entry one spelling finds, over all the pages of its answer."""
        entries: list[dict] = []
        page = 1
        for _ in range(_MAX_SEARCH_PAGES):
            html = self._search_page(path, query, page)
            if html is None:
                return entries
            entries.extend(_parse_results_table(html))
            following = _next_page(html)
            # A pager that does not move forward is not followed: it would never end.
            if following is None or following <= page:
                return entries
            page = following
        logger.warning(
            "AudioVault's answer for %r runs past %d pages; the rest was not read.",
            query, _MAX_SEARCH_PAGES,
        )
        return entries

    def _search_page(self, path: str, query: str, page: int) -> Optional[str]:
        """One page of a search's answer, or None when the session could not be renewed."""
        params = {"search": query}
        if page > 1:
            params["page"] = str(page)
        resp = self._session.get(f"{BASE_URL}{path}", params=params, timeout=30)
        resp.raise_for_status()
        if _is_login_url(resp.url):
            self._relogin()
            resp = self._session.get(f"{BASE_URL}{path}", params=params, timeout=30)
            resp.raise_for_status()
            if _is_login_url(resp.url):
                logger.error(
                    "AudioVault search failed after re-login — credentials may be invalid."
                )
                return None
        return resp.text

    # ------------------------------------------------------------------
    # What the catalogue has added
    # ------------------------------------------------------------------

    def added_since(self, kind: str, since: date) -> list[dict]:
        """Every entry of *kind* ("show" or "movie") added on or after *since*.

        This is the site's own "Search By Date" form. One request covers the
        whole catalogue, which is what makes looking again every day cheap:
        the alternative is a search per show. Entries come back as a search's
        do, ``{"name", "url"}``. Raises what the request raised, so a caller
        can tell "nothing new" from "could not ask".
        """
        if kind not in _DATED_KINDS:
            raise ValueError(f"kind must be one of {sorted(_DATED_KINDS)}, not {kind!r}")
        token = self._form_token()
        entries: list[dict] = []
        page = 1
        for _ in range(_MAX_SEARCH_PAGES):
            html = self._added_page(kind, since, token, page)
            entries.extend(_parse_results_table(html))
            following = _next_page(html)
            if following is None or following <= page:
                return entries
            page = following
        logger.warning(
            "AudioVault lists more than %d pages of %ss added since %s; the rest was not read.",
            _MAX_SEARCH_PAGES, kind, since.isoformat(),
        )
        return entries

    def _form_token(self) -> str:
        """The token the site's forms must carry, read from a page that has one."""
        resp = self._get_with_relogin(f"{BASE_URL}/shows", timeout=30)
        resp.raise_for_status()
        token_input = BeautifulSoup(resp.text, "html.parser").find("input", {"name": "_token"})
        if not token_input:
            raise LoginError("Could not find the form token on AudioVault's shows page.")
        return token_input["value"]

    def _added_page(self, kind: str, since: date, token: str, page: int) -> str:
        """One page of the by-date answer. Its later pages are the same form sent to ?page=N; asking for them any other way is refused (2026-12-09)."""
        url = f"{BASE_URL}/search" if page <= 1 else f"{BASE_URL}/search?page={page}"
        form = {"_token": token, "date": since.isoformat(), "type": kind}
        resp = self._session.post(url, data=form, timeout=30)
        resp.raise_for_status()
        if _is_login_url(resp.url):
            raise LoginError("AudioVault asked for a sign-in in answer to the by-date search.")
        return resp.text

    # ------------------------------------------------------------------
    # Download
    # ------------------------------------------------------------------

    def download(self, url: str, dest_dir: Path) -> Path:
        """
        Download *url* into *dest_dir* and return the saved file path.

        The filename is taken from the Content-Disposition header when
        present, falling back to the last URL path segment.

        Writes to a sibling ``<name>.part`` and ``os.replace``s into place
        on success, so a SIGKILL or crash mid-download never leaves a
        truncated file masquerading as a valid cache entry.
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        resp = self._get_with_relogin(url, stream=True, timeout=120)

        with resp:
            resp.raise_for_status()

            # Reject HTML responses (200 OK login/error pages from AudioVault)
            # so they never get cached as ``.mp3``/``.zip``. The CDN
            # occasionally serves text/plain JSON-ish error pages too, so
            # we positively require audio/* or application/{zip,octet-stream}.
            # One iterator for both the sniff and the write: the response is
            # streamed, so bytes read here are gone from the download unless
            # they're carried over into the first write.
            chunks = resp.iter_content(chunk_size=65_536)
            head = b""
            content_type = resp.headers.get("Content-Type", "").lower().split(";", 1)[0].strip()
            if content_type and not _is_acceptable_media_type(content_type):
                head = next(chunks, b"")
                if not _looks_like_media(head):
                    snippet = head[:256].decode("utf-8", errors="replace")
                    raise RuntimeError(
                        f"AudioVault returned unexpected content-type {content_type!r} for {url}"
                        + (f" — preview: {snippet[:120]!r}" if snippet else "")
                    )
                logger.warning(
                    "AudioVault sent content-type %r for %s but the body is media; continuing.",
                    content_type, url,
                )

            content_disp = resp.headers.get("Content-Disposition", "")
            match = re.search(r'filename\*?=["\']?(?:UTF-8\'\')?([^"\';\r\n]+)', content_disp)
            if match:
                filename = match.group(1).strip()
            else:
                filename = url.rstrip("/").split("/")[-1]

            # Defeat path traversal: `Path(...).name` drops every parent
            # component, so a malicious Content-Disposition like
            # `filename=../../etc/passwd` becomes `passwd`. Doing this BEFORE
            # the character sanitiser also strips Windows drive prefixes.
            filename = Path(filename).name
            # Sanitise the filename so it is safe for all filesystems.
            filename = re.sub(r'[\\/:*?"<>|]', "_", filename)
            if not filename:
                filename = "audiovault_download.bin"
            dest = dest_dir / filename
            tmp = dest.with_suffix(dest.suffix + ".part")

            try:
                with tmp.open("wb") as fh:
                    if head:
                        fh.write(head)
                    for chunk in chunks:
                        fh.write(chunk)
                os.replace(tmp, dest)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise

        logger.info("Downloaded: %s", dest)
        return dest

    def _get_with_relogin(self, url: str, **kwargs) -> requests.Response:
        """GET *url* with one transparent re-login if the session has expired.

        AudioVault redirects expired sessions to ``/login``; without this,
        ``download`` would silently stream the login page HTML into the
        cache file. If the second GET *also* lands on ``/login`` (e.g.
        permanent auth failure) we raise rather than returning that
        response, so the caller never writes the login page to disk
        thinking it's audio.
        """
        resp = self._session.get(url, **kwargs)
        if _is_login_url(resp.url):
            resp.close()
            self._relogin()
            resp = self._session.get(url, **kwargs)
            if _is_login_url(resp.url):
                resp.close()
                raise LoginError(
                    f"AudioVault still redirecting to /login after relogin for {url}"
                )
        return resp


# ------------------------------------------------------------------
# HTML parsing helpers
# ------------------------------------------------------------------

def _parse_results_table(html: str) -> list[dict]:
    """
    Parse the search-results table (ID | Name | Download) from a shows/movies page.
    Returns a list of dicts with 'name' and 'url' keys.
    """
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table")
    if not table:
        return []

    results: list[dict] = []
    for row in table.find_all("tr")[1:]:  # skip the header row
        cells = row.find_all("td")
        if len(cells) < 3:
            continue

        name = cells[1].get_text(strip=True)
        link = cells[2].find("a", href=True)
        if not link:
            continue

        href: str = link["href"]
        if not href.startswith("http"):
            href = BASE_URL + href

        results.append({"name": name, "url": href})

    return results
