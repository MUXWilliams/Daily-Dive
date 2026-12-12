"""Resolve Bluesky discoveries before scoring. Never GET a post-supplied URL."""
import html
import logging
import re
import time
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import httpx

from .ingest import Fetcher, USER_AGENT
from .models import Item, canonicalize_url

log = logging.getLogger(__name__)
API = "https://public.api.bsky.app/xrpc/app.bsky."
SHORT = {"ow.ly", "bit.ly", "t.co", "tinyurl.com"}
POST = re.compile(r"https://bsky\.app/profile/([\w.-]+|did:plc:[a-z2-7]+)/post/([\w-]+)")
DOI = re.compile(r"/(?:doi/(?:abs/|full/|pdf/)?)?(10\.\d{4,9}/[\w.()/-]+)", re.I)
TRACKERS = {"cookieset", "sfmc_id", "id_mc", "refid", "fbclid", "gclid"}


def destination(value: str) -> str | None:
    """Only public-looking web destinations. No credentials, IPs or custom ports."""
    if not isinstance(value, str) or len(value) > 2048 or re.search(r'[\s\\<>"]', value):
        return None
    try:
        p = urlsplit(value)
    except ValueError:
        return None
    host = p.hostname or ""
    if p.scheme not in {"https", "http"} or p.netloc.lower() != host:
        return None
    if not re.fullmatch(r"(?:[a-z0-9][a-z0-9-]*\.)+[a-z]{2,}", host):
        return None
    if host.endswith((".local", ".internal", ".localhost", ".bsky.app", ".bsky.social")):
        return None
    if host.removeprefix("www.") in {"bsky.app", "bsky.social", "x.com", "twitter.com", "instagram.com",
                "facebook.com", "www.facebook.com", "www.instagram.com"}:
        return None
    if not p.path.strip("/") or ".." in p.path.split("/"):
        return None
    query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in TRACKERS]
    return urlunsplit((p.scheme, host, p.path, urlencode(query), ""))


def plain(text: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", text)).split())


class Resolver:
    def __init__(self, fetcher: Fetcher):
        self.fetcher = fetcher
        self.until = time.monotonic() + 60
        self.blocked = set()

    def request(self, url, *, head=False, params=None):
        host = urlsplit(url).netloc
        if host in self.blocked or time.monotonic() >= self.until:
            return None
        try:
            if not self.fetcher.allowed(url):
                return None
            self.fetcher._throttle(host)
            response = self.fetcher._client.request(
                "HEAD" if head else "GET", url, params=params,
                timeout=5, follow_redirects=False,
            )
            if response.status_code == 429:
                self.blocked.add(host)
            if head:
                return response.headers.get("location") if response.is_redirect else None
            return response.json() if response.status_code == 200 else None
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            self.blocked.add(host)
            return None

    def posts(self, items):
        """Batch post lookups by AT URI. Bind replies by URI, never by position."""
        handles = {}
        urls = {}
        for item in items:
            match = POST.fullmatch(item.url)
            if not match:
                continue
            handle, key = match.groups()
            if handle not in handles:
                profile = {} if handle.startswith("did:") else self.request(
                    API + "actor.getProfile", params={"actor": handle})
                handles[handle] = handle if handle.startswith("did:") else (
                    profile.get("did") if isinstance(profile, dict) else None)
            did = handles[handle]
            if isinstance(did, str) and did.startswith("did:"):
                urls[f"at://{did}/app.bsky.feed.post/{key}"] = item.url
        uris = list(urls)
        for start in range(0, len(uris), 25):
            batch = uris[start:start + 25]
            data = self.request(API + "feed.getPosts", params={"uris": batch})
            if not isinstance(data, dict) or not isinstance(data.get("posts"), list):
                continue
            for post in data["posts"]:
                if isinstance(post, dict) and post.get("uri") in batch:
                    yield urls[post["uri"]], post.get("record")

    def expand(self, url):
        for _ in range(3):
            if not url or urlsplit(url).hostname not in SHORT:
                return url
            if not url.startswith("https://"):
                return None
            url = destination(self.request(url, head=True))
        return url if url and urlsplit(url).hostname not in SHORT else None

    def resolve(self, item, record):
        card = ((record.get("embed") or {}).get("external") or {})
        links = {f["uri"] for facet in record.get("facets") or []
                 for f in facet["features"] if f.get("uri")}
        if card.get("uri"):
            links.add(card["uri"])
        if not links or len(links) > 3:
            return item
        targets = {}
        for link in sorted(links):
            url = self.expand(destination(link))
            if not url:
                return item
            targets[canonicalize_url(url)] = url
        if len(targets) != 1:
            return item
        url = next(iter(targets.values()))
        parts = urlsplit(url)
        source = parts.hostname.removeprefix("www.")
        title = plain(card.get("title") or "")
        text = plain(card.get("description") or "")
        evidence = "link preview" if title or text else "post only"
        match = DOI.fullmatch(parts.path)
        if match and (source == "doi.org" or parts.path.startswith("/doi/")):
            doi = match[1].rstrip("/")
            result = self.request("https://api.crossref.org/works/" + quote(doi, safe="/"))
            work = (result or {}).get("message") or {}
            if work.get("DOI", "").lower() == doi.lower() and work.get("title"):
                url = "https://doi.org/" + doi.lower()
                source = plain((work.get("container-title") or [source])[0]) or source
                title = plain(work["title"][0])
                text = plain(work.get("abstract") or "")
                evidence = "Crossref"
        if len(title) > 300 or re.search(r"https?://|[<>]", title):
            title = ""
        extra = {**item.extra, "discovered_via": item.url, "discovery_source": item.source_name,
                 "evidence": evidence}
        extra.pop("section", None)
        context = re.sub(r"https?://\S+", "", item.raw_text or "").strip()
        return Item(**{**item.model_dump(), "url": url, "source_name": source,
                       "title": title or item.title, "author": None, "extra": extra,
                       "raw_text": (text[:1600] + "\n" if text else "") + "Post: " + context})

    def run(self, items):
        records = dict(self.posts(items))
        log.info("Retrieved %d Bluesky records for link evaluation", len(records))
        resolved = []
        for item in items:
            record = records.get(item.url)
            if record:
                try:
                    item = self.resolve(item, record)
                except (AttributeError, IndexError, KeyError, TypeError, ValueError, httpx.HTTPError):
                    log.warning("Invalid discovery metadata for %s, keeping post", item.uid)
            resolved.append(item)
        return resolved


def enrich(items: list[Item]) -> list[Item]:
    if not any(POST.fullmatch(i.url) for i in items):
        return items
    with Fetcher(httpx.Client(timeout=5, headers={"User-Agent": USER_AGENT},
                              follow_redirects=False)) as fetcher:
        return Resolver(fetcher).run(items)
