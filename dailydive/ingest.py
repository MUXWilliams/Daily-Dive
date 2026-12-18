"""Fetching, politely.

Every request honors robots.txt, identifies itself with a contact address,
rate-limits to one request per second per host, and sends conditional-GET
headers so a normal morning re-fetches almost nothing. These are the terms on
which an aggregator gets to keep existing.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from . import brand, store
from .models import Source, SourceType

log = logging.getLogger(__name__)

# A crawler that can't be contacted is a crawler that gets blocked instead of
# emailed. The address lives in brand.py so the User-Agent, the about page, and
# the removal policy can never drift apart.
CONTACT = brand.CONTACT_EMAIL
USER_AGENT = f"{brand.BOT_NAME}/{brand.BOT_VERSION} (+{brand.SITE_URL}; {CONTACT})"

MIN_INTERVAL_PER_HOST = 1.0
TIMEOUT = httpx.Timeout(20.0, connect=10.0)


class RobotsDisallowed(RuntimeError):
    """The site's robots.txt says not to fetch this. Respect it."""


class MissingCredential(RuntimeError):
    """A source needs an API key that isn't in the environment."""


def _retry_wait(resp: httpx.Response) -> float | None:
    """Seconds to wait before one retry, or None if this answer is final."""
    if resp.status_code not in RETRY_STATUSES:
        return None
    header = resp.headers.get("Retry-After", "").strip()
    if not header:
        return RETRY_DEFAULT_WAIT
    try:
        wait = float(header)
    except ValueError:
        # An HTTP-date. Rare from APIs, and parsing it buys little: wait the
        # default once rather than guessing at a clock we do not share.
        return RETRY_DEFAULT_WAIT
    return wait if 0 <= wait <= RETRY_MAX_WAIT else None


def _redacted_status_error(
    resp: httpx.Response, shown_url: str
) -> httpx.HTTPStatusError:
    """The usual status error, naming the un-keyed URL.

    httpx's own message quotes the request URL, and the request URL carries
    the API key. That message is logged, tee'd into run.log, uploaded as an
    artifact and now written into a GitHub issue; Actions masks secrets in the
    console but not inside a file the run wrote.
    """
    kind = "Client" if resp.status_code < 500 else "Server"
    message = f"{kind} error '{resp.status_code} {resp.reason_phrase}' for url '{shown_url}'"
    return httpx.HTTPStatusError(message, request=resp.request, response=resp)


# env var -> the source types that need it. Keys are read at request time and
# never written to sources.toml, the database, or a log line.
API_KEY_ENV = {SourceType.YOUTUBE_API: "YOUTUBE_API_KEY"}

# Keys that raise a quota rather than unlock the API. OpenAlex has required a
# key since 2026-02-13 and answers keyless callers from a small shared budget.
# On 2026-12-11 both OpenAlex queries got 429 Too Many Requests, the run stayed
# green, and the issue went out with no papers in it. Optional, unlike
# YouTube's, so a missing secret degrades to the old keyless request instead of
# costing the Research section outright.
#
# env var, query parameter. Sent only on the outbound request, like the
# YouTube key: never in sources.toml, the cache table, or a log line.
OPTIONAL_API_KEY_ENV = {SourceType.OPENALEX: ("OPENALEX_API_KEY", "api_key")}

# One polite second attempt when a host says "slow down". A 429 or 503 that
# names a short wait is a rate limit, not an outage, and waiting as asked is
# what respecting the limit means. A longer wait than this is a quota that a
# few seconds will not fix, so the source fails and the alert says so.
RETRY_STATUSES = frozenset({429, 503})
RETRY_DEFAULT_WAIT = 10.0
RETRY_MAX_WAIT = 60.0

# The mailbox account. The address is not a secret — it is the one printed on
# the about page — but the app password is, and it only ever comes from here.
IMAP_USER_ENV = "IMAP_USER"
IMAP_PASSWORD_ENV = "IMAP_PASSWORD"


# How far back a {since} query reaches. Wider than the 7-day publishing
# window on purpose: a journal's "publication date" is often the online-first
# date and can land days before the record reaches an index, so a query cut to
# exactly seven days would miss papers that are genuinely new to us.
# normalize.recent still does the real windowing afterwards.
QUERY_WINDOW_DAYS = 21

# The token a query URL uses to mean "recently". See resolve_window.
SINCE_TOKEN = "{since}"


def resolve_window(url: str, *, days: int = QUERY_WINDOW_DAYS) -> str:
    """Fill in the date placeholder in a query URL.

    A feed is a standing list and carries no dates. An API query is a
    question, and "what came out recently" only means something relative to
    when it is asked — so a source URL may contain {since}, which becomes an
    ISO date this many days back.

    Left alone when the token is absent, which is every RSS source in the
    file, so this costs nothing for the common case.
    """
    if SINCE_TOKEN not in url:
        return url
    since = (datetime.now(UTC) - timedelta(days=days)).date().isoformat()
    return url.replace(SINCE_TOKEN, since)


@dataclass
class FetchResult:
    source: Source
    body: bytes | None  # None means 304 Not Modified — nothing changed
    status: int
    from_cache: bool = False


class Fetcher:
    """Stateful across a run so rate limits and robots rules are per-host."""

    def __init__(self, client: httpx.Client | None = None, *, respect_robots: bool = True) -> None:
        self._client = client or httpx.Client(
            timeout=TIMEOUT,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        )
        self._respect_robots = respect_robots
        self._robots: dict[str, RobotFileParser | None] = {}
        self._last_hit: dict[str, float] = {}
        # (url, etag, last_modified) for every 200 this fetcher received, held
        # until the caller decides the run is worth remembering. Public because
        # the flush belongs to whoever knows whether the run succeeded, and
        # that is never the fetcher.
        self.pending_cache: list[tuple[str, str | None, str | None]] = []

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Fetcher:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _throttle(self, host: str) -> None:
        elapsed = time.monotonic() - self._last_hit.get(host, 0.0)
        if elapsed < MIN_INTERVAL_PER_HOST:
            time.sleep(MIN_INTERVAL_PER_HOST - elapsed)
        self._last_hit[host] = time.monotonic()

    def _robots_for(self, url: str) -> RobotFileParser | None:
        """Fetch and cache a host's robots.txt.

        A host that fails to serve robots.txt is treated as permissive, which
        matches the standard: absence of a policy is not a prohibition.
        """
        parts = urlsplit(url)
        host = parts.netloc
        if host in self._robots:
            return self._robots[host]

        robots_url = f"{parts.scheme}://{host}/robots.txt"
        parser: RobotFileParser | None = None
        try:
            self._throttle(host)
            resp = self._client.get(robots_url)
            if resp.status_code == 200:
                parser = RobotFileParser()
                parser.parse(resp.text.splitlines())
        except httpx.HTTPError as exc:
            log.warning("could not read %s (%s) — treating as permissive", robots_url, exc)

        self._robots[host] = parser
        return parser

    def allowed(self, url: str) -> bool:
        if not self._respect_robots:
            return True
        parser = self._robots_for(url)
        return True if parser is None else parser.can_fetch(USER_AGENT, url)

    def _authorize(self, source: Source, url: str | None = None) -> str:
        """The URL to actually request, with any API key appended.

        Kept separate from source.url so the key never touches the config
        file, the cache table, or a log message — only the outbound request.
        """
        url = source.url if url is None else url
        joiner = "&" if "?" in url else "?"
        if source.type in OPTIONAL_API_KEY_ENV:
            env_var, param = OPTIONAL_API_KEY_ENV[source.type]
            key = os.environ.get(env_var, "").strip()
            if not key:
                log.warning("%s: no %s — asking keylessly, which may be refused", source.id, env_var)
                return url
            return f"{url}{joiner}{param}={key}"
        env_var = API_KEY_ENV.get(source.type)
        if env_var is None:
            return url
        key = os.environ.get(env_var, "").strip()
        if not key:
            raise MissingCredential(f"{source.id} needs {env_var} in the environment")
        return f"{url}{joiner}key={key}"

    def fetch(self, source: Source, conn: sqlite3.Connection) -> FetchResult:
        """GET a feed, conditionally. Raises RobotsDisallowed if off-limits."""
        resolved = resolve_window(source.url)
        if not source.is_authorized_api and not self.allowed(resolved):
            raise RobotsDisallowed(f"robots.txt disallows {source.url}")

        # The cache key is the resolved but un-keyed URL. The API key is a
        # credential rather than part of the resource's identity, so it must
        # not be written to the database alongside ETags — but the date window
        # IS part of the identity, since yesterday's query asked a different
        # question and its ETag must not suppress today's answer.
        headers = store.get_cache_headers(conn, resolved)
        request_url = self._authorize(source, resolved)
        self._throttle(urlsplit(resolved).netloc)
        resp = self._client.get(request_url, headers=headers)
        wait = _retry_wait(resp)
        if wait is not None:
            log.warning(
                "%s answered %d — waiting %.0fs and asking once more",
                source.id, resp.status_code, wait,
            )
            time.sleep(wait)
            self._throttle(urlsplit(resolved).netloc)
            resp = self._client.get(request_url, headers=headers)

        if resp.status_code == 304:
            log.info("%s unchanged (304)", source.id)
            return FetchResult(source=source, body=None, status=304, from_cache=True)

        if not resp.is_success:
            raise _redacted_status_error(resp, resolved)
        # Buffered, not written. An ETag saved here means "we have already seen
        # this version", and a run that fetches and then fails has not seen it
        # in any sense that matters — the next run would be answered 304 with
        # an empty body and build an issue out of nothing.
        #
        # That is not hypothetical: on 2026-09-04 a failed run left 35 fresh
        # ETags behind, and recovering the week meant restoring the database
        # from git. It also disarms the catch-up cron, whose whole job is to
        # retry a few hours later, while those ETags are still current.
        #
        # `pending_cache` is flushed by the caller once the run has produced a
        # page. See cli._remember.
        self.pending_cache.append(
            (resolved, resp.headers.get("ETag"), resp.headers.get("Last-Modified"))
        )
        return FetchResult(source=source, body=resp.content, status=resp.status_code)
