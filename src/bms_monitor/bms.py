"""BookMyShow client and response parsers.

Two sources, both what the BookMyShow website itself loads:

- the movie page for a city, whose "Book tickets" button lists every
  language/format version (each has its own event code) once booking is open;
- the showtimes API for one event code, which returns the bookable dates and
  every show (cinema, time, screen, seat categories) for one date.

Parsers are pure functions so they can be tested against saved responses.
Anything that doesn't look like a known response raises BmsError: a check
that can't be understood must never be read as "not open yet".
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from curl_cffi import requests

log = logging.getLogger(__name__)

BASE = "https://in.bookmyshow.com"
SHOWTIMES_API = BASE + "/api/movies-data/v4/showtimes-by-event/primary-dynamic"
NO_SHOWS_ERROR = "1a.1b.2001"  # "There are no shows available in this region."

AVAILABILITY = {"0": "sold out", "1": "almost full", "2": "filling fast", "3": "available"}


class BmsError(Exception):
    """A request failed or returned something we don't recognise."""


class PageNotReady(BmsError):
    """The movie page came back without its movie details loaded (a rare BMS hiccup)."""


class Blocked(BmsError):
    """BookMyShow (Cloudflare) refused the request: 403, 429 or 503."""


class ProxyDown(Exception):
    """The backup route couldn't be reached."""


@dataclass(frozen=True)
class Variant:
    language: str
    format: str
    code: str

    @property
    def label(self) -> str:
        return " ".join(p for p in (self.language, self.format) if p)


@dataclass
class MoviePage:
    code: str
    title: str
    region: str
    open: bool
    variants: list[Variant] = field(default_factory=list)


@dataclass(frozen=True)
class Category:
    name: str
    price: str
    status: str


@dataclass(frozen=True)
class Show:
    event_code: str
    venue_code: str
    venue_name: str
    session_id: str
    date_code: str
    time: str
    time_code: str
    screen_attr: str
    status: str
    categories: tuple[Category, ...] = ()

    @property
    def key(self) -> str:
        return f"{self.event_code}|{self.venue_code}|{self.date_code}|{self.session_id}"

    @property
    def available(self) -> bool:
        if self.categories:
            return any(c.status not in ("0", "") for c in self.categories)
        return self.status not in ("0", "")


@dataclass
class Showtimes:
    event_code: str
    open: bool  # bookable dates or shows are listed
    date_code: str = ""
    dates: list[str] = field(default_factory=list)
    label: str = ""
    shows: list[Show] = field(default_factory=list)
    activated: bool = False  # BMS no longer says "no shows in this region", even if nothing is listed


@dataclass(frozen=True)
class MovieRef:
    city: str
    slug: str
    code: str

    @property
    def page_url(self) -> str:
        return f"{BASE}/{self.city}/movies/{self.slug}/{self.code}"

    def booking_url(self, code: str, date_code: str) -> str:
        return f"{BASE}/movies/{self.city}/{self.slug}/buytickets/{code}/{date_code}"


def parse_movie_url(url: str) -> MovieRef:
    """Accept the movie URLs BookMyShow uses, e.g.

    https://in.bookmyshow.com/hyderabad/movies/ramayana/ET00451914
    https://in.bookmyshow.com/movies/hyderabad/ramayana/ET00451914
    https://in.bookmyshow.com/movies/hyderabad/ramayana/buytickets/ET00451914/20261112
    """
    parts = [p for p in urlparse(url).path.split("/") if p]
    code = next((p for p in parts if re.fullmatch(r"ET\d{8}", p)), None)
    if not code or "movies" not in parts:
        raise ValueError(f"not a BookMyShow movie URL: {url}")
    i = parts.index("movies")
    if i == 0 and len(parts) > 2:
        city, slug = parts[1], parts[2]
    elif i == 1:
        city, slug = parts[0], parts[2]
    else:
        raise ValueError(f"can't find the city in: {url}")
    if slug == code or slug == "buytickets":
        raise ValueError(f"can't find the movie name in: {url}")
    return MovieRef(city=city, slug=slug, code=code)


def _strip_tags(s: str) -> str:
    return re.sub(r"<[^>]+>", "", s or "").strip()


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def parse_movie_page(html: str, code: str) -> MoviePage:
    m = re.search(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*;?\s*</script>", html, re.S)
    if not m:
        raise BmsError("movie page has no page state (blocked or changed?)")
    try:
        state = json.loads(m.group(1))
        queries = state["synopsisMoviesApi"]["queries"]
    except (ValueError, KeyError, TypeError) as e:
        raise BmsError(f"movie page state not understood: {e!r}") from e

    key = next((k for k in queries if k.startswith("fetchSynopsisInitDynamic") and code in k), None)
    if key is None:
        raise BmsError("movie page has no movie details")
    query = queries[key]
    data = query.get("data")
    if query.get("status") != "fulfilled" or not isinstance(data, dict):
        raise PageNotReady(f"movie details not loaded (status {query.get('status')})")

    region = re.search(r"-rgn-([A-Z0-9]+)-", key)
    banner = data.get("bannerWidget") or {}
    title = banner.get("heading") or (data.get("eventState") or {}).get("eventName") or code
    ctas = banner.get("pageCta")
    if not isinstance(ctas, list):
        raise BmsError("movie page has no booking button data")

    variants: list[Variant] = []
    book_button = False
    for cta in ctas:
        if "book" in _strip_tags(cta.get("text", "")).lower():
            book_button = True
        for opt in (cta.get("meta") or {}).get("options") or []:
            for fmt in opt.get("formats") or []:
                vcode = fmt.get("eventCode", "")
                if re.fullmatch(r"ET\d{8}", vcode):
                    v = Variant(_clean(opt.get("language", "")), _clean(fmt.get("dimension", "")), vcode)
                    if v not in variants:
                        variants.append(v)

    is_open = bool(variants) or book_button
    if is_open and not variants:
        variants = [Variant("", "", code)]
    return MoviePage(code=code, title=_clean(title), region=region.group(1) if region else "",
                     open=is_open, variants=variants)


def parse_showtimes(payload: dict, code: str) -> Showtimes:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        raise BmsError("showtimes response not understood")
    error = (payload.get("metadata") or {}).get("error")
    if error:
        if error.get("errorCode") == NO_SHOWS_ERROR:
            return Showtimes(event_code=code, open=False)
        raise BmsError(f"showtimes error {error.get('errorCode')}: {error.get('message')}")

    data = payload["data"]
    sticky = data.get("topStickyWidgets")
    widgets = data.get("showtimeWidgets")
    if not isinstance(sticky, list) or not isinstance(widgets, list):
        raise BmsError("showtimes response has no shows section")

    dates: list[str] = []
    label = ""
    for w in sticky:
        if w.get("type") == "horizontal-block-list":
            for item in w.get("data") or []:
                d = str(item.get("id", ""))
                if re.fullmatch(r"\d{8}", d) and item.get("styleId") != "date-disabled":
                    dates.append(d)
        elif w.get("type") == "horizontal-text-list":
            for item in w.get("data") or []:
                for row in (item.get("leftText") or {}).get("data") or []:
                    for c in row.get("components") or []:
                        if c.get("text"):
                            label = _clean(c["text"])

    shows: list[Show] = []
    for w in widgets:
        if w.get("type") != "groupList":
            continue
        for group in w.get("data") or []:
            for card in group.get("data") or []:
                if card.get("type") != "venue-card":
                    continue
                venue = card.get("additionalData") or {}
                for st in card.get("showtimes") or []:
                    sa = st.get("additionalData") or {}
                    cats = tuple(
                        Category(_clean(c.get("priceDesc", "")), str(c.get("curPrice", "")),
                                 str(c.get("availStatus", "")))
                        for c in sa.get("categories") or []
                    )
                    shows.append(Show(
                        event_code=code,
                        venue_code=str(venue.get("venueCode", "")),
                        venue_name=_clean(venue.get("venueName", "")),
                        session_id=str(sa.get("sessionId", "")),
                        date_code=str(sa.get("showDateCode", "")),
                        time=_clean(st.get("title") or sa.get("showTime", "")),
                        time_code=str(sa.get("showTimeCode", "")),
                        screen_attr=_clean(st.get("screenAttr") or sa.get("attributes", "")),
                        status=str(sa.get("availStatus", "")),
                        categories=cats,
                    ))

    date_code = str((data.get("additionalData") or {}).get("dateCode", ""))
    # When a movie goes live, BMS first returns this layout with no dates and no shows,
    # about a couple of minutes before the shows appear: activated, but not open yet.
    return Showtimes(event_code=code, open=bool(dates or shows), date_code=date_code, dates=dates,
                     label=label, shows=shows, activated=True)


def parse_proxies(value: str | None) -> list[tuple[str, str]]:
    """BMS_PROXY: backup routes in the order they're tried, each optionally named:
    'warp=socks5h://127.0.0.1:1056, phone=socks5h://127.0.0.1:1055'. A bare URL is
    called "proxy" (then "proxy2", ...)."""
    out: list[tuple[str, str]] = []
    for entry in (value or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        name, sep, url = entry.partition("=")
        if not sep or "://" in name:
            name, url = "", entry
        name = name.strip() or ("proxy" if not any(n.startswith("proxy") for n, _ in out) else f"proxy{len(out) + 1}")
        if name == "direct" or any(n == name for n, _ in out):
            raise ValueError(f"BMS_PROXY: route name {name!r} is used twice or reserved")
        out.append((name, url.strip()))
    return out


class BmsClient:
    """Fetches like one browser would: one cookie session, Chrome's fingerprint, Indian English.

    Cookies are kept like a browser keeps them: across errors, and (with cookie_dir) across
    restarts, one set per route.

    The direct connection is the main route, so its cookies stay fresh. Proxies (e.g. WARP,
    a home or phone connection) are only backups, tried in order: when Cloudflare blocks the
    direct route, the same request is retried through the first backup that works, and the
    backups stay in front until direct is retried BLOCKED_FOR seconds later. A backup that
    is blocked too is skipped for BLOCKED_FOR seconds, one that can't be reached for
    PROXY_RETRY_AFTER seconds. With every backup out, direct is tried anyway.
    """

    PROXY_RETRY_AFTER = 300
    BLOCKED_FOR = DIRECT_RETRY_AFTER = 1800
    BLOCK_STATUSES = (403, 429, 503)
    PROBE_URL = "https://www.cloudflare.com/cdn-cgi/trace"  # tiny, not BookMyShow

    def __init__(self, proxy: str | None = None, timeout: float = 20, cookie_dir: Path | None = None):
        self.backups = dict(parse_proxies(proxy))
        self.timeout = timeout
        self.cookie_dir = cookie_dir
        self._sessions: dict[str, requests.Session] = {}
        self._down_until: dict[str, float] = {}
        self._blocked_until: dict[str, float] = {}
        self.last_route = "direct"

    @property
    def proxy(self) -> str | None:
        return next(iter(self.backups.values()), None)

    @property
    def direct_blocked(self) -> bool:
        """True while the direct route is blocked and requests go through a backup."""
        return time.monotonic() < self._blocked_until.get("direct", 0)

    def _cookie_file(self, route: str) -> Path | None:
        if self.cookie_dir is None:
            return None
        return self.cookie_dir / f"cookies-{route}.json"

    def _session(self, route: str) -> requests.Session:
        if route not in self._sessions:
            session = requests.Session(
                impersonate="chrome", proxy=self.backups.get(route),
                headers={"Accept-Language": "en-IN,en-GB;q=0.9,en-US;q=0.8,en;q=0.7"})
            load_cookies(session, self._cookie_file(route))
            self._sessions[route] = session
        return self._sessions[route]

    def _usable(self, route: str, now: float) -> bool:
        return now >= self._blocked_until.get(route, 0) and now >= self._down_until.get(route, 0)

    def _get(self, url: str, **kw):
        now = time.monotonic()
        backups = [b for b in self.backups if self._usable(b, now)]
        order = (["direct"] if self._usable("direct", now) or not backups else []) + backups
        if "direct" not in order:
            order.append("direct")  # every backup is out: blocked direct may have recovered
        failed = []
        for route in order:
            try:
                return self._fetch(route, url, **kw)
            except Blocked as e:
                if not self.backups:
                    raise
                if self._usable(route, now):
                    log.warning("%s route blocked (%s), %s for %d s", route, e,
                                "using the backups" if route == "direct" else "skipping it", self.BLOCKED_FOR)
                self._blocked_until[route] = now + self.BLOCKED_FOR
                failed.append(f"{route} blocked")
            except ProxyDown as e:
                log.warning("%s route unreachable (%s), skipping it for %d s", route, e, self.PROXY_RETRY_AFTER)
                self._down_until[route] = now + self.PROXY_RETRY_AFTER
                failed.append(f"{route} unreachable")
        raise BmsError("no route works: " + ", ".join(failed))

    def _fetch(self, route: str, url: str, **kw):
        session = self._session(route)
        proxied = route != "direct"
        try:
            resp = session.get(url, timeout=self.timeout, **kw)
        except requests.RequestsError as e:
            if proxied:
                raise ProxyDown(e.__class__.__name__) from e
            raise BmsError(f"request failed: {e}") from e
        save_cookies(session, self._cookie_file(route))
        if resp.status_code != 200:
            mitigated = resp.headers.get("cf-mitigated")
            msg = (f"HTTP {resp.status_code} from {urlparse(url).path} ({route}"
                   f"{', cloudflare ' + mitigated if mitigated else ''})")
            raise Blocked(msg) if resp.status_code in self.BLOCK_STATUSES else BmsError(msg)
        self.last_route = route
        return resp

    def probe_backups(self) -> dict[str, str | None]:
        """Can each backup route reach the internet at all? None = yes, else the error.
        A small non-BookMyShow page in a throwaway session, so it costs BMS nothing; a dead
        backup is also skipped by real requests for PROXY_RETRY_AFTER seconds."""
        out: dict[str, str | None] = {}
        for route, proxy in self.backups.items():
            try:
                with requests.Session(impersonate="chrome", proxy=proxy) as s:
                    s.get(self.PROBE_URL, timeout=self.timeout)
                out[route] = None
            except requests.RequestsError as e:
                out[route] = e.__class__.__name__
                self._down_until[route] = time.monotonic() + self.PROXY_RETRY_AFTER
        return out

    def close(self) -> None:
        for session in self._sessions.values():
            session.close()
        self._sessions.clear()

    def movie_page(self, ref: MovieRef) -> MoviePage:
        try:
            return parse_movie_page(self._get(ref.page_url).text, ref.code)
        except PageNotReady:
            time.sleep(3)  # one quick retry instead of losing a whole check
            return parse_movie_page(self._get(ref.page_url).text, ref.code)

    def showtimes(self, region: str, code: str, date_code: str = "", referer: str = "") -> Showtimes:
        params = {"eventCode": code, "dateCode": date_code, "isDesktop": "true",
                  "regionCode": region, "xLocationShared": "false",
                  "memberId": "", "lsId": "", "subCode": ""}
        headers = {"x-app-code": "WEB", "x-region-code": region}
        if referer:
            headers["Referer"] = referer
        resp = self._get(SHOWTIMES_API, params=params, headers=headers)
        try:
            payload = resp.json()
        except ValueError as e:
            raise BmsError("showtimes response is not JSON (blocked?)") from e
        return parse_showtimes(payload, code)


def save_cookies(session: requests.Session, path: Path | None) -> None:
    if path is None:
        return
    cookies = [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path,
                "expires": c.expires, "secure": c.secure} for c in session.cookies.jar]
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cookies))
    tmp.replace(path)


def load_cookies(session: requests.Session, path: Path | None) -> None:
    if path is None or not path.exists():
        return
    try:
        cookies = json.loads(path.read_text())
    except ValueError:
        return
    now = time.time()
    for c in cookies:
        if c.get("expires") and c["expires"] < now:
            continue
        session.cookies.set(c["name"], c["value"], domain=c.get("domain") or "", path=c.get("path") or "/",
                            secure=bool(c.get("secure")))
