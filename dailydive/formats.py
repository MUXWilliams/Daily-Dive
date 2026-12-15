"""Identify the format readers will open, independently of the story's subject."""
import re
from urllib.parse import urlsplit

from .models import Item


def content_type(item: Item) -> str:
    url = urlsplit(item.url)
    host = (url.hostname or "").removeprefix("www.")
    path = url.path.lower()

    def on(domain: str) -> bool:
        return host == domain or host.endswith("." + domain)

    if any(on(domain) for domain in ("bsky.app", "reddit.com", "reef2reef.com", "humble.fish")):
        return "Discussion"
    if (on("doi.org") or on("pubmed.ncbi.nlm.nih.gov")
            or item.source_id.startswith("openalex-")
            or (on("frontiersin.org") and "/articles/" in path)
            or re.search(r"/doi/(?:abs/|full/|pdf/)?10\.\d{4,9}/", path)):
        return "Research"
    video = (item.extra.get("video_id") or on("youtu.be") or on("vimeo.com")
             or (on("youtube.com") and (path == "/watch" or path.startswith(("/live/", "/shorts/", "/embed/")))))
    if (item.source_id == "yt-reefbeef" or on("podcasts.apple.com")
            or (on("open.spotify.com") and path.startswith(("/episode/", "/show/")))
            or "/podcasts/" in path or "/podcast/" in path
            or (video and re.search(r"\bpodcast\b", item.title, re.I))):
        return "Podcast"
    if video:
        return "Video"
    if (re.search(r"/(?:guides?|resources?|tutorials?)/", path)
            or re.match(r"(?:how to |(?:a |the )?(?:beginner.s |complete )?guide to )", item.title, re.I)):
        return "Guide"
    return "Article"
