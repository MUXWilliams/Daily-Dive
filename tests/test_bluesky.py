"""Network-free tests for Bluesky link selection, credits and replay safety."""
from datetime import UTC, datetime

import httpx
import pytest

from dailydive import bluesky, cli, render, score, store
from dailydive.ingest import Fetcher
from dailydive.models import Category, Issue, Item

POST = "https://bsky.app/profile/reef.bsky.social/post/abc"
ARTICLE = "https://news.example.org/reef-study"
ITEM = Item(source_id="reef", source_name="Reef — Bluesky", title="It's out!",
            published_at=datetime.now(UTC), url=POST, raw_text="Coral survey results")
CARD = {"embed": {"external": {"uri": ARTICLE + "?utm_source=blue#more",
                               "title": "New coral survey results", "description": "Survey data"}}}


def links(*urls):
    return {"facets": [{"features": [{"uri": url} for url in urls]}]}


def resolve(record, *, extra=None):
    def respond(req):
        if req.url.path.endswith("getProfile"):
            return httpx.Response(200, json={"did": "did:plc:abc"})
        if req.url.path.endswith("getPosts"):
            return httpx.Response(200, json={"posts": [
                {"uri": "wrong", "record": CARD},
                {"uri": "at://did:plc:abc/app.bsky.feed.post/abc", "record": record},
            ]})
        assert extra, f"unexpected outbound request {req.url}"
        return extra(req)

    with Fetcher(httpx.Client(transport=httpx.MockTransport(respond)), respect_robots=False) as f:
        f._throttle = lambda host: None
        return bluesky.Resolver(f).run([ITEM])[0]


def test_card_becomes_primary_in_web_and_email():
    article = resolve(CARD)
    assert article.url == ARTICLE and article.source_name == "news.example.org"
    assert article.extra["discovered_via"] == POST and article.author is None
    assert article.raw_text.startswith("Survey data")
    assert "discovery_date" in score._item_payload(article)
    issue = Issue(date=ITEM.published_at, items=[article])
    for page in (render.render_issue(issue), render.render_email(issue)):
        assert ARTICLE in page and POST not in page and "Shared " in page
        assert "New coral survey results" in page


def test_doi_uses_journal_and_abstract():
    def crossref(req):
        assert req.url.host == "api.crossref.org"
        return httpx.Response(200, json={"message": {
            "DOI": "10.1234/ABC", "title": ["Testing coral probiotics"],
            "container-title": ["Marine Journal"], "abstract": "<p>Lab study</p>"}})

    item = resolve(links("https://publisher.org/doi/10.1234/abc"), extra=crossref)
    assert item.url == "https://doi.org/10.1234/abc"
    assert item.source_name == "Marine Journal" and item.raw_text.startswith("Lab study")


@pytest.mark.parametrize("target", [ARTICLE, "http://127.0.0.1/admin", "javascript:bad"])
def test_shorteners_never_follow_untrusted_locations(target):
    def redirect(req):
        assert req.method == "HEAD" and req.url.host == "ow.ly"
        return httpx.Response(301, headers={"Location": target})

    item = resolve(links("https://ow.ly/abc"), extra=redirect)
    assert item.url == (ARTICLE if target == ARTICLE else POST)


@pytest.mark.parametrize("record", [
    {}, links(ARTICLE, "https://other.org/unrelated"), links(POST),
    links("https://user@host.org/page"), links("https://host.org:8000/page"),
    links("https://news.org/"), {"embed": "malformed"}, {"facets": [{}]},
])
def test_no_safe_unambiguous_target_keeps_post(record):
    assert resolve(record) == ITEM


def test_discovery_outage_keeps_post():
    def fail(req):
        raise httpx.ReadTimeout("unavailable")
    with Fetcher(httpx.Client(transport=httpx.MockTransport(fail)), respect_robots=False) as f:
        assert bluesky.Resolver(f).run([ITEM]) == [ITEM]


def test_deduplication_and_delayed_archive(tmp_path, monkeypatch):
    article = resolve(CARD)
    direct = ITEM.model_copy(update={"url": ARTICLE, "title": "Publisher coverage"})
    monkeypatch.setattr(bluesky, "enrich", lambda items: [article, article, *items[1:]])
    db = tmp_path / "test.sqlite3"
    assert cli._resolve_discoveries([ITEM, direct], [], db) == [direct]
    fetched = [ITEM]
    assert cli._resolve_discoveries([ITEM], fetched, db) == [article]
    with store.connect(db) as conn:
        assert not store.known_uids(conn, [ITEM.uid, article.uid])
    cli._remember(db, fetched, [])
    with store.connect(db) as conn:
        assert store.known_uids(conn, [ITEM.uid, article.uid]) == {ITEM.uid, article.uid}
    assert not cli._resolve_discoveries([ITEM], [], db)


def test_scoring_can_repair_a_fragment_without_changing_credit():
    title = "Researchers release coral survey results"
    verdict = score.ItemScore(intro_title="", teaser="", uid=ITEM.uid, category=Category.HUSBANDRY,
                              relevance=.8, gist="A survey.", headline=title)
    item, = score.apply_scores([ITEM], {ITEM.uid: verdict})
    assert item.title == title and item.url == POST and item.source_name == ITEM.source_name
    for bad in [None, "Buy now!", title + "…", title + " #reef", title + " 99%"]:
        assert score.editorial_title(ITEM, bad) == ITEM.title
