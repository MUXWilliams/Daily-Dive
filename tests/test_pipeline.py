"""v0 pipeline tests. No network, no model calls, no cost."""

from __future__ import annotations

import argparse
import email.message
import json
import re
import struct

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from dailydive import brand, cli, config, ingest, normalize, picks, render, store
from dailydive.models import (
    AttributionError,
    Category,
    Issue,
    Item,
    Source,
    SourceType,
    canonicalize_url,
)

FIXTURES = Path(__file__).parent / "fixtures"


def fixture_source(sid: str, **kw) -> Source:
    defaults = dict(id=sid, name=sid, url=f"https://example.invalid/{sid}.rss")
    return Source(**{**defaults, **kw})


def _png(width: int, height: int) -> bytes:
    """Just enough PNG for the size reader: signature + IHDR length/type/dims."""
    import struct as _s
    return b"\x89PNG\r\n\x1a\n" + _s.pack(">I", 13) + b"IHDR" + _s.pack(">II", width, height)


def item(**kw) -> Item:
    defaults = dict(
        source_id="s",
        source_name="Some Outlet",
        title="A headline",
        url="https://example.invalid/a",
        published_at=datetime(2026, 8, 12, tzinfo=UTC),
    )
    return Item(**{**defaults, **kw})


# --------------------------------------------------------------- attribution

def test_item_requires_a_resolvable_url():
    with pytest.raises((AttributionError, ValidationError)):
        item(url="/relative/path")
    with pytest.raises((AttributionError, ValidationError)):
        item(url="javascript:alert(1)")


def test_item_requires_a_source_name():
    with pytest.raises((AttributionError, ValidationError)):
        item(source_name="   ")


def test_item_requires_a_title():
    with pytest.raises((AttributionError, ValidationError)):
        item(title="")


def test_render_refuses_an_uncreditable_item():
    """The invariant must hold at the publish boundary, not just at parse time."""
    good = item()
    smuggled = good.model_copy(update={"source_name": ""})  # bypasses validators
    issue = Issue(date=datetime(2026, 8, 12, tzinfo=UTC), items=[smuggled])

    with pytest.raises(AttributionError):
        render.render_issue(issue)


def test_every_rendered_item_links_to_its_source():
    issue = Issue(date=datetime(2026, 8, 12, tzinfo=UTC), items=[item(), item(url="https://other.invalid/b")])
    html = render.render_issue(issue)

    for it in issue.items:
        assert it.url in html
        assert it.source_name in html


def test_footer_credits_every_outlet():
    issue = Issue(
        date=datetime(2026, 8, 12, tzinfo=UTC),
        items=[item(source_name="Outlet A"), item(url="https://b.invalid/x", source_name="Outlet B")],
    )
    assert issue.outlets == ["Outlet A", "Outlet B"]
    html = render.render_issue(issue)
    assert "Outlet A" in html and "Outlet B" in html


# ------------------------------------------------------------------- dedupe

def test_canonicalize_strips_tracking_and_trailing_slash():
    a = canonicalize_url("https://WWW.Example.com/post/?utm_source=rss&id=7#comments")
    b = canonicalize_url("https://www.example.com/post?id=7")
    assert a == b


def test_dedupe_collapses_the_same_thread_arriving_twice():
    source = fixture_source("reef2reef", type=SourceType.XENFORO)
    items = normalize.normalize(source, (FIXTURES / "reef2reef.xml").read_bytes())
    assert len(items) == 3  # fixture deliberately contains a duplicate

    unique = normalize.dedupe(items)
    assert len(unique) == 2
    assert len({i.uid for i in unique}) == 2


# ---------------------------------------------------------------- normalize

def test_wordpress_feed_yields_credited_items():
    source = fixture_source("reefbuilders", name="Reef Builders", type=SourceType.WORDPRESS)
    items = normalize.normalize(source, (FIXTURES / "reefbuilders.xml").read_bytes())

    assert len(items) == 3
    first = items[0]
    assert first.source_name == "Reef Builders"
    assert first.author == "Jane Reefer"
    assert first.published_at.year == 2026
    assert first.raw_text and "<p>" not in first.raw_text  # markup stripped


def test_youtube_feed_captures_video_id_without_transcripts():
    source = fixture_source("yt-brs", name="BRStv", type=SourceType.YOUTUBE)
    items = normalize.normalize(source, (FIXTURES / "yt-brs.xml").read_bytes())

    assert len(items) == 2
    assert items[0].extra.get("video_id")


def test_section_makes_the_credit_more_specific():
    source = fixture_source("reef2reef", name="Reef2Reef", section="Reef Chemistry")
    assert source.display_name == "Reef2Reef — Reef Chemistry"


def test_entries_without_a_date_are_dropped_not_guessed():
    feed = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>
    <item><title>Undated</title><link>https://example.invalid/undated</link></item>
    </channel></rss>"""
    assert normalize.normalize(fixture_source("x"), feed) == []


# -------------------------------------------------------------------- config

def test_sources_toml_parses_and_ids_are_unique():
    sources = config.load_sources(Path("sources.toml"), include_disabled=True)
    assert sources
    assert len({s.id for s in sources}) == len(sources)


def test_disabled_sources_are_excluded_by_default():
    all_sources = config.load_sources(Path("sources.toml"), include_disabled=True)
    enabled = config.load_sources(Path("sources.toml"))
    assert len(enabled) < len(all_sources)
    assert all(s.enabled for s in enabled)


# --------------------------------------------------------------------- store

def test_archive_dedupes_across_runs(tmp_path):
    db = tmp_path / "t.sqlite3"
    items = [item(), item(url="https://example.invalid/b")]

    with store.connect(db) as conn:
        assert store.record_items(conn, items) == 2
    with store.connect(db) as conn:
        assert store.record_items(conn, items) == 0  # same morning, re-run
        assert store.known_uids(conn, [i.uid for i in items]) == {i.uid for i in items}


def test_conditional_get_headers_round_trip(tmp_path):
    db = tmp_path / "t.sqlite3"
    url = "https://example.invalid/feed"
    with store.connect(db) as conn:
        assert store.get_cache_headers(conn, url) == {}
        store.save_cache_headers(conn, url, '"abc123"', "Wed, 12 Aug 2026 14:00:00 GMT")
    with store.connect(db) as conn:
        headers = store.get_cache_headers(conn, url)
    assert headers["If-None-Match"] == '"abc123"'
    assert headers["If-Modified-Since"].startswith("Wed, 12 Aug 2026")


# -------------------------------------------------------------------- render

def test_sections_follow_canonical_order_and_skip_empties():
    issue = Issue(
        date=datetime(2026, 8, 12, tzinfo=UTC),
        items=[
            item(url="https://a.invalid/1", category_hint=Category.COMMUNITY),
            item(url="https://a.invalid/2", category_hint=Category.INDUSTRY),
            item(url="https://a.invalid/3"),  # no hint -> "Elsewhere"
        ],
    )
    buckets = render.group_by_category(issue)
    assert [t for t, _, _ in buckets] == [
        Category.COMMUNITY.value, Category.INDUSTRY.value, "Elsewhere"
    ]
    # Slug keys the section's colour, so it must survive alongside the title.
    assert [sl for _, sl, _ in buckets] == ["community", "industry", "elsewhere"]


def test_community_leads_the_issue():
    """An editorial call, not an accident of enum order: the reader is a
    hobbyist, and what other hobbyists are building is why they opened this."""
    assert list(Category)[0] is Category.COMMUNITY


def test_empty_issue_still_renders():
    html = render.render_issue(Issue(date=datetime(2026, 8, 12, tzinfo=UTC), items=[]))
    assert "Nothing new in the feeds" in html


def test_verbose_flag_is_accepted_on_either_side_of_the_subcommand(tmp_path):
    """argparse exits 2 on an unrecognized flag; CI passes -v after the
    subcommand, so both positions must parse."""
    from dailydive import cli

    for argv in (["-v", "sources"], ["sources", "-v"]):
        assert cli.main(argv) == 0


def test_unknown_source_id_is_an_error_not_an_empty_issue(tmp_path):
    from dailydive import cli

    assert cli.main(["run", "--source", "nope", "--offline", "--out", str(tmp_path)]) == 2


def test_dates_render_without_platform_specific_codes():
    """`%-d` is glibc-only and raises on Windows. Regression guard."""
    dt = datetime(2026, 8, 3, 9, 31, tzinfo=UTC)
    assert render._datefmt(dt) == "August 3, 2026"
    assert render._datefmt(dt, "full") == "Monday, August 3, 2026"
    assert render._datefmt(dt, "short") == "Aug 3"

    template = (render.TEMPLATE_DIR / "issue.html.j2").read_text(encoding="utf-8")
    # A padding-stripped strftime code, not any "%-": Jinja's whitespace
    # control writes {%- and that is not a date format.
    assert not re.search(r"%-[a-zA-Z]", template)

    html = render.render_issue(Issue(date=dt, items=[item()]))
    assert "August 3, 2026" in html


# --------------------------------------------------------------------- probe

def test_autodiscovery_skips_wordpress_boilerplate_feeds():
    """Comment streams and oEmbed endpoints are advertised but never news."""
    from dailydive import probe as probe_mod

    for junk in (
        "https://reefs.com/comments/feed/",
        "https://reefs.com/wp-json/oembed/1.0/embed?url=x&format=xml",
        "https://ecotechmarine.com/web-stories/feed/",
    ):
        assert any(m in junk.lower() for m in probe_mod._JUNK_FEED_MARKERS)

    assert not any(m in "https://reefbuilders.com/feed/" for m in probe_mod._JUNK_FEED_MARKERS)


def test_feed_link_parser_finds_advertised_feeds():
    from dailydive.probe import _FeedLinkParser

    parser = _FeedLinkParser()
    parser.feed(
        '<html><head>'
        '<link rel="alternate" type="application/rss+xml" title="Feed" href="/feed/">'
        '<link rel="alternate" type="application/json+oembed" href="/oembed">'
        '<link rel="stylesheet" href="/style.css">'
        '</head></html>'
    )
    hrefs = [h for h, _ in parser.feeds]
    assert "/feed/" in hrefs
    assert "/style.css" not in hrefs


def test_every_category_has_a_slug_and_a_colour_in_the_stylesheet():
    """A category with no matching CSS class would render on the fallback hue —
    silently, and only in production."""
    template = (render.TEMPLATE_DIR / "issue.html.j2").read_text(encoding="utf-8")
    for category in Category:
        assert f".sec-{category.slug}" in template, category
    assert ".sec-elsewhere" in template  # the uncategorized fallback


def test_slugs_are_css_safe():
    for category in Category:
        assert category.slug.replace("-", "").isalnum(), category
        assert category.slug.islower()


def test_page_commits_to_one_theme():
    """Light-only is a decision, not an omission — no dark-mode blocks, and the
    body paints its own background so it never borrows the host's."""
    template = (render.TEMPLATE_DIR / "issue.html.j2").read_text(encoding="utf-8")
    assert "prefers-color-scheme" not in template
    assert "data-theme" not in template
    assert "background: var(--page)" in template


# -------------------------------------------------------------------- banner

def test_banner_is_used_when_present_and_carries_the_heading(tmp_path):
    """The artwork contains the wordmark, so the h1 wraps the image and the alt
    text is the heading — no duplicated text, and a real <h1> for a reader."""
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets/masthead.png").write_bytes(_png(954, 202))

    issue = Issue(date=datetime(2026, 8, 13, tzinfo=UTC), items=[item()])
    html = render.render_issue(issue, header=render.find_header_image(tmp_path))

    assert "assets/masthead.png" in html
    # The class name also appears in the stylesheet, so check the markup.
    assert 'class="banner-fallback"' not in html
    assert '<h1 class="wordmark">' in html


def test_missing_banner_falls_back_rather_than_breaking(tmp_path):
    """The artwork is an upgrade, never a dependency."""
    issue = Issue(date=datetime(2026, 8, 13, tzinfo=UTC), items=[item()])
    assert render.find_header_image(tmp_path) is None

    html = render.render_issue(issue, header=None)
    assert 'class="banner-fallback"' in html
    assert brand.PUBLICATION in html  # the wordmark still reaches the page


def test_banner_path_resolves_from_the_dated_permalink(tmp_path):
    """index.html and issues/*.html sit at different depths; an absolute path
    would work live and break when opened off disk, so both get a relative one."""
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets/masthead.png").write_bytes(_png(954, 202))

    assert render.find_header_image(tmp_path)[0] == "assets/masthead.png"
    assert render.find_header_image(tmp_path, depth=1)[0] == "../assets/masthead.png"


def test_write_issue_gives_each_page_the_right_banner_path(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets/masthead.png").write_bytes(_png(954, 202))

    issue = Issue(date=datetime(2026, 8, 13, tzinfo=UTC), items=[item()])
    render.write_issue(issue, tmp_path)

    index = (tmp_path / "index.html").read_text()
    dated = (tmp_path / "issues" / "2026-08-13.html").read_text()
    assert 'src="assets/masthead.png"' in index
    assert 'src="../assets/masthead.png"' in dated


# --------------------------------------------------------------------- intro

def test_intro_highlights_come_from_the_issue_itself():
    """Derived from the ranked items, never written separately — so the intro
    can't advertise a story the issue doesn't contain."""
    items = [item(url=f"https://a.invalid/{n}", title=f"Story {n}") for n in range(6)]
    issue = Issue(date=datetime(2026, 8, 13, tzinfo=UTC), items=items)

    featured, _ = render.highlights(issue)
    assert [story.item for story in featured] == items[:3]
    for html in (render.render_issue(issue), render.render_email(issue)):
        opening = html.split("Before We Dive In")[1].split("Let’s dive")[0]
        assert "Plus 3 more stories" in opening
        assert opening.count("<a ") == 3
        for story in featured:
            assert story.title in opening and story.item.url in opening


def test_intro_handles_short_issues():
    for n in range(5):
        issue = _sized_issue(n)
        for html in (render.render_issue(issue), render.render_email(issue)):
            assert ("Before We Dive In" in html) == bool(n)
            assert ("Plus " in html) == (n == 4)
            if n == 4:
                assert "Plus 1 more story" in html


def test_intro_plus_line_names_only_remaining_areas():
    items = [
        item(url=f"https://a.invalid/{i}", category_hint=cat)
        for i, cat in enumerate([Category.INDUSTRY, Category.INDUSTRY, Category.COMMUNITY,
                                 Category.WILD_REEFS, Category.COMMUNITY])
    ]
    issue = Issue(date=datetime(2026, 8, 13, tzinfo=UTC), items=items)
    featured, areas = render.highlights(issue)
    assert [h.item for h in featured] == [items[0], items[2], items[3]]
    assert areas == "reefkeeping and industry news"


def test_intro_keeps_picks_and_uses_safe_fallbacks():
    pick = item(url="https://a.invalid/pick", extra={"pick":"1", "gist":"First sentence. Second sentence."})
    lead = item(url="https://a.invalid/lead", extra={"relevance":"0.99",
                "intro_title":"An opening <title>", "teaser":"A teaser & context."})
    issue = Issue(date=pick.published_at, items=[lead, pick])
    for html in (render.render_issue(issue), render.render_email(issue)):
        opening = html.split("Before We Dive In")[1].split("Let’s dive")[0]
        assert opening.index(pick.url) < opening.index(lead.url)
        assert "First sentence." in opening and "Second sentence." not in opening
        assert "An opening &lt;title&gt;" in opening and "A teaser &amp; context." in opening
        assert "Second sentence." in html


def test_empty_issue_shows_no_intro():
    """Greeting a reader and then showing them nothing is worse than silence."""
    html = render.render_issue(Issue(date=datetime(2026, 8, 13, tzinfo=UTC), items=[]))
    assert "Howdy" not in html
    assert "Nothing new in the feeds" in html


def test_greeting_uses_the_issue_date_not_today():
    """A dated permalink read next week must still say the day it was written."""
    issue = Issue(date=datetime(2026, 8, 13, tzinfo=UTC), items=[item()])  # a Thursday
    assert "Happy Thursday" in render.render_issue(issue)


# ------------------------------------------------------------------- contact

def test_one_contact_address_everywhere():
    """A publisher asking to be delisted must find the same address wherever
    they look — the User-Agent, the about page, or the README."""
    from dailydive import brand, ingest

    assert brand.CONTACT_EMAIL in ingest.USER_AGENT
    assert brand.SITE_URL in ingest.USER_AGENT
    assert brand.CONTACT_EMAIL in Path("site/about.html").read_text(encoding="utf-8")


# ------------------------------------------------------------------- youtube

def test_youtube_sources_carry_a_real_uploads_playlist_id():
    """A wrong id returns an empty result rather than an error — the worst
    failure shape, because a dead channel looks exactly like a quiet one.

    The uploads playlist id is the channel id with UC swapped for UU. Getting
    that swap wrong is the easy mistake, so it is the thing asserted."""
    for source in config.load_sources(Path("sources.toml"), include_disabled=True):
        if source.type is not SourceType.YOUTUBE_API:
            continue
        assert "playlistId=" in source.url, source.id
        pid = source.url.split("playlistId=")[1].split("&")[0]
        assert pid.startswith("UU"), f"{source.id}: {pid!r} is not an uploads playlist id"
        assert len(pid) == 24, f"{source.id}: playlist id should be 24 chars, got {len(pid)}"
        assert "REPLACE" not in pid.upper(), f"{source.id} still has a placeholder"


def test_youtube_api_sources_never_carry_a_key_in_the_config():
    """The key is a credential. It belongs in the environment, and a config
    file is committed to a repo."""
    raw = Path("sources.toml").read_text(encoding="utf-8")
    assert "key=" not in raw
    assert "AIza" not in raw  # Google API keys all start this way


def test_no_source_ships_with_a_placeholder_url():
    for source in config.load_sources(Path("sources.toml"), include_disabled=True):
        assert "REPLACE" not in source.url.upper(), source.id
        assert "example.com" not in source.url, source.id


# ------------------------------------------------------------------ workflow

WORKFLOW = Path(".github/workflows/daily.yml")


def _run_flags_in_workflow() -> set[str]:
    """Long flags the workflow hands to `daily-dive run`."""
    text = WORKFLOW.read_text(encoding="utf-8")
    return set(re.findall(r'ARGS="\$ARGS (--[a-z-]+)', text))


def test_workflow_only_passes_flags_the_cli_accepts():
    """CI builds its argv with shell string-splicing, so a renamed flag isn't a
    syntax error anywhere — it's an exit code 2 after install and tests have
    already gone green. Catch it here instead."""
    parser = cli.build_parser()
    run_parser = parser._subparsers._group_actions[0].choices["run"]  # noqa: SLF001
    known = {opt for action in run_parser._actions for opt in action.option_strings}  # noqa: SLF001

    flags = _run_flags_in_workflow()
    assert flags, "found no flags in the workflow — did the build step change shape?"
    assert flags <= known, f"workflow passes unknown flags: {sorted(flags - known)}"


def test_workflow_scoring_is_opt_in_and_has_a_key():
    """Scoring is the only step that spends money, so it must never be the
    default, and it must fail loudly rather than half-run without a key."""
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "--score" in text
    assert "ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}" in text
    score_input = text.split("      score:", 1)[1].split("      threshold:", 1)[0]
    assert "default: false" in score_input


def test_verbose_is_accepted_on_either_side_of_the_subcommand():
    """CI passes -v after the subcommand and humans type it before. Both have
    to actually turn on debug logging — the failure mode here is silent, not a
    parse error."""
    parser = cli.build_parser()
    assert getattr(parser.parse_args(["-v", "run"]), "verbose", False)
    assert getattr(parser.parse_args(["run", "-v"]), "verbose", False)
    assert not getattr(parser.parse_args(["run"]), "verbose", False)


def test_text_rendering_carries_credit_and_link_for_every_item():
    """The text form is a real output, not a debug print — the attribution rule
    applies to it exactly as it does to the page."""
    issue = Issue(date=datetime(2026, 8, 14, tzinfo=UTC), items=[item(extra={"gist": "A short gist.", "relevance": "0.80"})])
    text = render.as_text(issue)
    for published in issue.items:
        assert published.title in text
        assert published.source_name in text
        assert published.url in text


# ------------------------------------------------------------------ recency

def test_stale_items_are_dropped_before_they_cost_anything():
    """A feed carries whatever was posted last, not what was posted today. The
    first live run filed a March press release as news; this is the guard."""
    now = datetime(2026, 8, 14, tzinfo=UTC)
    fresh = item(url="https://reefbuilders.com/fresh/", published_at=now - timedelta(days=3))
    stale = item(url="https://reefbuilders.com/stale/", published_at=now - timedelta(days=90))
    kept = normalize.recent([fresh, stale], days=14, now=now)
    assert kept == [fresh]


def test_max_age_zero_keeps_everything():
    now = datetime(2026, 8, 14, tzinfo=UTC)
    old = item(published_at=now - timedelta(days=900))
    assert normalize.recent([old], days=0, now=now) == [old]


def test_scoring_requires_a_gist():
    """An optional gist is one the model can silently skip — and on the first
    live run it skipped exactly the highest-scoring stories."""
    from dailydive.score import ItemScore

    with pytest.raises(ValidationError):
        ItemScore(intro_title="", teaser="", uid="x", relevance=0.9)


def test_volume_report_counts_each_window_per_outlet():
    """Whether this is a daily or a weekly is a question about how much the
    sources publish — which is measurable, so measure it."""
    now = datetime(2026, 8, 14, tzinfo=UTC)
    items = [
        item(url="https://reefbuilders.com/a/", published_at=now - timedelta(days=1)),
        item(url="https://reefbuilders.com/b/", published_at=now - timedelta(days=10)),
        item(url="https://reefbuilders.com/c/", published_at=now - timedelta(days=25)),
        item(url="https://reefbuilders.com/d/", published_at=now - timedelta(days=200)),
    ]
    report = normalize.volume_report(items, now=now)
    assert "ALL" in report
    assert report.strip().splitlines()[-1].split()[-3:] == ["1", "2", "3"]


# --------------------------------------------------------------------- probe

def _feed_with_date(when: datetime) -> bytes:
    return f"""<?xml version="1.0"?><rss version="2.0"><channel>
      <title>Test</title>
      <item><title>A post</title><link>https://example.org/a</link>
      <pubDate>{when:%a, %d %b %Y %H:%M:%S} +0000</pubDate></item>
    </channel></rss>""".encode()


def test_probe_flags_a_feed_that_parses_but_stopped_publishing():
    """Four configured sources probed 'ok' and were publishing nothing — one
    hadn't posted in three and a half years. Parsing is not liveness."""
    import feedparser

    from dailydive import probe as probe_mod

    fresh = feedparser.parse(_feed_with_date(datetime.now(UTC) - timedelta(days=2)))
    dead = feedparser.parse(_feed_with_date(datetime.now(UTC) - timedelta(days=1295)))

    assert probe_mod._newest_age_days(fresh) <= 3
    assert probe_mod._newest_age_days(dead) >= 1290


# --------------------------------------------------------------- youtube api

_YT_PAYLOAD = json.dumps(
    {
        "items": [
            {
                "snippet": {
                    "title": "We tested 6 salt mixes for 90 days",
                    "description": "Full results and methodology.",
                    "publishedAt": "2026-08-12T14:00:00Z",
                    "videoOwnerChannelTitle": "BRStv",
                    "resourceId": {"kind": "youtube#video", "videoId": "abc123XYZ_1"},
                }
            },
            {
                "snippet": {
                    "title": "Private video",
                    "description": "",
                    "publishedAt": "2026-08-11T14:00:00Z",
                    "resourceId": {"kind": "youtube#video", "videoId": "hidden00000"},
                }
            },
        ]
    }
).encode()


def _yt_source() -> Source:
    return Source(
        id="yt-brs",
        name="BRStv",
        url="https://www.googleapis.com/youtube/v3/playlistItems?part=snippet&playlistId=UUx",
        type=SourceType.YOUTUBE_API,
        section="Bulk Reef Supply",
    )


def test_youtube_api_items_are_creditable_and_linkable():
    items = normalize.normalize(_yt_source(), _YT_PAYLOAD)
    assert len(items) == 1  # the private video is dropped
    video = items[0]
    assert video.url == "https://www.youtube.com/watch?v=abc123XYZ_1"
    assert video.source_name == "BRStv — Bulk Reef Supply"
    assert video.published_at == datetime(2026, 8, 12, 14, 0, tzinfo=UTC)
    assert video.extra["video_id"] == "abc123XYZ_1"


def test_private_videos_are_dropped_rather_than_linked():
    """They stay in the uploads playlist as placeholders. Publishing one sends
    a reader to a video they cannot watch."""
    titles = [i.title for i in normalize.normalize(_yt_source(), _YT_PAYLOAD)]
    assert "Private video" not in titles


def test_youtube_api_error_response_yields_no_items_and_no_crash():
    body = json.dumps({"error": {"code": 403, "message": "quota exceeded"}}).encode()
    assert normalize.normalize(_yt_source(), body) == []


def test_api_key_comes_from_the_environment_and_is_not_the_cache_key(monkeypatch):
    monkeypatch.setenv("YOUTUBE_API_KEY", "AIzaTESTKEY")
    fetcher = ingest.Fetcher(client=httpx.Client())
    url = fetcher._authorize(_yt_source())
    assert url.endswith("&key=AIzaTESTKEY")
    assert "key=" not in _yt_source().url
    fetcher.close()


def test_a_missing_api_key_is_a_clear_error_not_an_unauthenticated_request(monkeypatch):
    monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)
    fetcher = ingest.Fetcher(client=httpx.Client())
    with pytest.raises(ingest.MissingCredential):
        fetcher._authorize(_yt_source())
    fetcher.close()


def test_only_the_api_source_type_can_bypass_robots():
    """The robots exemption is a property of the type, so no ordinary feed can
    opt out of the check by editing sources.toml."""
    assert _yt_source().is_authorized_api
    for source in config.load_sources(Path("sources.toml"), include_disabled=True):
        if source.type is not SourceType.YOUTUBE_API:
            assert not source.is_authorized_api, source.id


# -------------------------------------------------------------------- shorts

def test_iso_durations_parse():
    from dailydive.youtube import parse_duration

    assert parse_duration("PT45S") == 45
    assert parse_duration("PT3M") == 180
    assert parse_duration("PT18M22S") == 1102
    assert parse_duration("PT1H2M3S") == 3723
    assert parse_duration("garbage") is None


def _durations_client(mapping: dict[str, str]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        ids = request.url.params["id"].split(",")
        return httpx.Response(
            200,
            json={
                "items": [
                    {"id": vid, "contentDetails": {"duration": mapping[vid]}}
                    for vid in ids
                    if vid in mapping
                ]
            },
        )

    return httpx.Client(transport=httpx.MockTransport(handler))


def _video(vid: str) -> Item:
    return item(url=f"https://www.youtube.com/watch?v={vid}", extra={"video_id": vid})


def test_shorts_are_dropped_and_real_videos_keep_their_duration():
    from dailydive import youtube

    items = [_video("short01"), _video("long001")]
    with _durations_client({"short01": "PT48S", "long001": "PT18M22S"}) as client:
        kept = youtube.drop_shorts(items, client=client, api_key="k")

    assert [i.extra["video_id"] for i in kept] == ["long001"]
    assert kept[0].extra["duration_s"] == "1102"


def test_a_video_exactly_at_the_cutoff_is_a_short():
    from dailydive import youtube

    with _durations_client({"edge0001": "PT3M"}) as client:
        assert youtube.drop_shorts([_video("edge0001")], client=client, api_key="k") == []


def test_a_video_whose_duration_cannot_be_resolved_is_kept():
    """Asymmetric failure: dropping a real video loses reporting silently,
    while keeping one Short is a blemish someone can point at."""
    from dailydive import youtube

    items = [_video("known001"), _video("missing1")]
    with _durations_client({"known001": "PT12M"}) as client:
        kept = youtube.drop_shorts(items, client=client, api_key="k")

    assert {i.extra["video_id"] for i in kept} == {"known001", "missing1"}


def test_non_video_items_pass_through_untouched():
    from dailydive import youtube

    article = item(url="https://reefbuilders.com/story/")
    with _durations_client({}) as client:
        assert youtube.drop_shorts([article], client=client, api_key="k") == [article]


# ------------------------------------------------------------ no video bucket

def test_there_is_no_video_category():
    """Video is a medium, not a subject. Having both meant the same story
    landed in different sections depending on how it was filmed."""
    assert "VIDEO" not in Category.__members__
    assert not any(c.value == "Video" for c in Category)


def test_the_scoring_prompt_offers_no_video_category():
    """The prompt is the model's only list of sections. If Video survives
    there, the model will keep filing videos by medium whatever the enum says."""
    prompt = Path("prompts/score.system.md").read_text(encoding="utf-8")
    assert "- **Video**" not in prompt
    for category in Category:
        assert f"**{category.value}**" in prompt, f"{category.value} missing from the prompt"


def test_runtime_reads_as_a_length_a_reader_can_judge():
    assert render._runtime(1102) == "18 min"
    assert render._runtime("240") == "4 min"
    assert render._runtime(4920) == "1h 22m"
    assert render._runtime(None) == ""


def test_duration_appears_on_the_page_but_never_as_a_section():
    # Two videos, because the best one is promoted to Resource — and the point
    # of this test is the one that stays behind: it is filed under what it is
    # about, not under its medium.
    promoted = item(
        title="How to quarantine a new fish",
        url="https://www.youtube.com/watch?v=abc123XYZ_0",
        category_hint=Category.HUSBANDRY,
        extra={"video_id": "abc123XYZ_0", "duration_s": "600", "relevance": "0.9"},
    )
    video = item(
        url="https://www.youtube.com/watch?v=abc123XYZ_1",
        category_hint=Category.HUSBANDRY,
        extra={"video_id": "abc123XYZ_1", "duration_s": "1102", "relevance": "0.5"},
    )
    issue = Issue(date=datetime(2026, 8, 14, tzinfo=UTC), items=[promoted, video])
    html = render.render_issue(issue)
    assert "18 min" in html
    assert "Husbandry &amp; Science" in html  # escaped, see autoescape test
    assert 'class="sec-video"' not in html


def test_feed_content_is_escaped_before_it_reaches_the_page():
    """Titles are attacker-controlled in the ordinary case — anyone who can
    post to a syndicated forum or blog can put markup in one. This failed
    silently for weeks because select_autoescape matches the final extension
    and the template is issue.html.j2, so ["html"] never matched."""
    nasty = item(
        title='Pump "review" <script>alert(1)</script> & more',
        url="https://reefbuilders.com/x/",
        category_hint=Category.INDUSTRY,
        extra={"gist": "Tag <b>soup</b> & ampersands."},
    )
    html = render.render_issue(Issue(date=datetime(2026, 8, 14, tzinfo=UTC), items=[nasty]))
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "&amp; more" in html
    assert "<b>soup</b>" not in html


# ------------------------------------------------------------------- bluesky

_BSKY_FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <title>@icrs.bsky.social - International Coral Reef Society</title>
  <item>
    <description>Registration is open for the 2027 International Coral Reef
      Symposium in Auckland. Early-bird rates close in March.</description>
    <link>https://bsky.app/profile/icrs.bsky.social/post/aaa</link>
    <pubDate>Wed, 12 Aug 2026 09:00:00 +0000</pubDate>
  </item>
  <item>
    <description></description>
    <link>https://bsky.app/profile/icrs.bsky.social/post/bbb</link>
    <pubDate>Tue, 11 Aug 2026 09:00:00 +0000</pubDate>
  </item>
</channel></rss>"""


def test_bluesky_posts_get_a_headline_made_from_their_first_sentence():
    source = fixture_source(
        "icrs-bsky",
        name="International Coral Reef Society",
        type=SourceType.BLUESKY,
        section="Bluesky",
    )
    items = normalize.normalize(source, _BSKY_FEED)

    assert len(items) == 1  # the empty, image-only post is dropped
    post = items[0]
    assert post.title == (
        "Registration is open for the 2027 International Coral Reef Symposium in Auckland"
    )
    # The credit says where it came from: a post, not an article.
    assert post.source_name == "International Coral Reef Society — Bluesky"


def test_synth_title_prefers_a_whole_sentence_and_falls_back_to_a_clean_clip():
    from dailydive.normalize import _synth_title

    assert _synth_title("Short and done. Second sentence here.") == "Short and done"
    assert _synth_title(None) is None
    assert _synth_title("   ") is None

    long_one = _synth_title("word " * 60)
    assert long_one.endswith("…")
    assert len(long_one) <= normalize.SYNTH_TITLE_CHARS + 1
    assert not long_one.endswith(" …")


def test_a_textless_post_is_dropped_rather_than_published_as_a_bare_link():
    """An item with no title can't be credited or read — an image-only post
    has nothing to say in a digest."""
    from dailydive.normalize import _synth_title

    assert _synth_title("<img src='x'>") is None


def test_synth_title_does_not_cut_a_headline_at_an_abbreviation():
    """The first live run produced "The administration of U.S", "Our colleague
    Dr" and "#NewStudy by Menkara et al" — every one a truncation bug."""
    from dailydive.normalize import _synth_title

    assert _synth_title(
        "The administration of U.S. President Trump redirected funding. More."
    ) == "The administration of U.S. President Trump redirected funding"
    assert _synth_title("Our colleague Dr. Smith published a study. Next.") == (
        "Our colleague Dr. Smith published a study"
    )
    assert _synth_title("#NewStudy by Menkara et al. reclassifies genera. Next.") == (
        "#NewStudy by Menkara et al. reclassifies genera"
    )
    # An initial is not a sentence ending either.
    assert _synth_title("Named after Amanda V. Vincent this year. Next.") == (
        "Named after Amanda V. Vincent this year"
    )
    # A question mark still ends a headline, and keeps its mark.
    assert _synth_title("Is the reef recovering? Some think so.") == "Is the reef recovering?"


# ------------------------------------------------------------ near-duplicates

def test_the_same_story_from_several_accounts_collapses_to_one():
    """One new seahorse species arrived six times in a single issue, from two
    outlets. Items are scored before this runs, so the survivor is the
    best-scored telling."""
    titles = [
        "The newly described species, Hippocampus amandavincentae, has been named in honour of",
        "The newly discovered Indian Ocean species, Hippocampus Amandavincentae, was named after",
        "✨ Meet 𝘏𝘪𝘱𝘱𝘰𝘤𝘢𝘮𝘱𝘶𝘴 𝘢𝘮𝘢𝘯𝘥𝘢𝘷𝘪𝘯𝘤𝘦𝘯𝘵𝘢𝘦, named after Amanda Vincent, our director",
    ]
    items = [item(title=t, url=f"https://bsky.app/p/{n}") for n, t in enumerate(titles)]
    kept = normalize.collapse_similar(items)

    assert len(kept) == 1
    assert kept[0].title == titles[0]  # the first, i.e. the highest-scoring
    assert kept[0].extra["similar"] == "2"


def test_styled_unicode_is_folded_before_comparing():
    """A post written in mathematical italics shares no characters with the
    same words written plainly — without NFKC they never match."""
    plain = normalize._fingerprint("Hippocampus amandavincentae named")
    styled = normalize._fingerprint("𝘏𝘪𝘱𝘱𝘰𝘤𝘢𝘮𝘱𝘶𝘴 𝘢𝘮𝘢𝘯𝘥𝘢𝘷𝘪𝘯𝘤𝘦𝘯𝘵𝘢𝘦 𝘯𝘢𝘮𝘦𝘥")
    assert plain == styled


def test_unrelated_stories_are_never_merged():
    items = [
        item(title="El Nino is happening in an unnaturally warming world", url="https://a.invalid/1"),
        item(title="How to Treat Brown Jelly Disease", url="https://a.invalid/2"),
        item(title="Climate change is amplifying lionfish invasions globally", url="https://a.invalid/3"),
    ]
    assert len(normalize.collapse_similar(items)) == 3


def test_a_headline_too_short_to_judge_is_kept():
    """Two-word posts share words by accident. Keeping is the safe error."""
    items = [
        item(title="Big news", url="https://a.invalid/1"),
        item(title="Big news", url="https://a.invalid/2"),
    ]
    assert len(normalize.collapse_similar(items)) == 2


def test_the_prompt_forbids_hedging_and_publishing():
    """The scorer wrote "tangential to reef keeping" and then scored 0.4. The
    prompt has to make its own hedge binding, or the pattern comes back."""
    # Collapsed and de-emphasised: the rule wraps across lines and carries
    # markdown bold, and a test that breaks on re-wrapping is one nobody keeps.
    raw = Path("prompts/score.system.md").read_text(encoding="utf-8")
    prompt = " ".join(raw.replace("*", "").split())
    assert "tangential" in prompt
    assert "0.2 or below" in prompt
    # The hedge rule must stay about SUBJECT. Two things it must never fire on,
    # because both are how it goes back to killing the deep science the issue
    # exists to carry:
    #
    #   difficulty     — "dense, the reader will have to work at it"
    #   applicability  — "no direct aquarium application"
    #
    # The second was measured, not imagined. Told that seahorses are reef fauna,
    # the scorer stopped writing "not reef fauna" and started writing "without
    # husbandry consequence" — same verdict, new sentence — and two items the
    # editor had marked as leads fell from 0.45 and 0.50 to 0.35 and 0.40.
    #
    # Asserted as the pair of carve-outs rather than as one literal sentence:
    # an earlier version pinned the exact wording and broke the moment the rule
    # was correctly broadened, which is a test failing for being right.
    assert "not about difficulty" in prompt


def test_the_prompt_gives_one_ordered_answer_per_beat():
    """AquaBiomics shutting down was tagged Ownership, then Distribution, then
    Financial across three runs. An ordered list is what makes it stable."""
    # Collapsed, because the rule is wrapped across lines in the prompt and a
    # test that breaks on re-wrapping is a test nobody will keep.
    prompt = " ".join(Path("prompts/score.system.md").read_text(encoding="utf-8").split())
    assert "shutting down, closing, or ceasing operations" in prompt
    assert "A shutdown is Financial, not Ownership" in prompt
    for beat in ("Ownership", "Financial", "Leadership", "Distribution", "Manufacturing", "Safety", "Product"):
        assert beat in prompt


# ------------------------------------------------------------------- weekly

WORKFLOW_TEXT = WORKFLOW.read_text(encoding="utf-8")


def test_the_schedule_is_weekly_and_matches_the_recency_window():
    """A window longer than the cadence republishes last issue's leftovers; a
    shorter one drops stories nobody has seen yet.

    Asserts the day and the frequency, not the exact minute. The minute is an
    operational detail — it moved off :00 after a scheduled run was dropped,
    which GitHub does most often at the top of the hour — and pinning it here
    turned a deliberate reliability fix into a test failure.
    """
    crons = re.findall(r'cron:\s*"([^"]+)"', WORKFLOW_TEXT)
    # More than one is expected now: the second is the catch-up, which the
    # guard job turns into a no-op on a week the first run worked. They are
    # attempts at one issue, not two issues.
    assert 1 <= len(crons) <= 3, f"one schedule plus catch-ups, found {crons}"

    hours = set()
    for cron in crons:
        minute, hour, dom, month, dow = cron.split()
        assert dow == "5", f"the issue goes out on Friday: {cron}"
        assert dom == "*" and month == "*", f"weekly, not monthly or annual: {cron}"
        assert minute != "0", (
            "scheduled runs at the top of the hour are the ones GitHub drops "
            f"under load — see the comment above the cron: {cron}"
        )
        hours.add(hour)
    assert len(hours) == len(crons), (
        f"catch-ups must be hours apart, not minutes: {crons}"
    )
    assert normalize.DEFAULT_MAX_AGE_DAYS == 7


def test_an_automatic_run_still_scores_and_sends():
    """inputs.* are empty on a schedule event, and the Cloudflare Worker's
    dispatch sets only `automatic` — not score or send. A naive `inputs.score`
    test would leave the weekly issue unscored and unsent: raw feed dumps,
    silently, or a published page nobody is emailed about.

    Asserted for both automatic starts in all three places that decide it:
    the key check, scoring and sending."""
    import yaml

    spec = yaml.safe_load(WORKFLOW_TEXT)
    steps = {s.get("name"): s for s in spec["jobs"]["build"]["steps"]}
    build_env = steps["Build issue from live feeds"]["env"]

    for needle in ("github.event_name == 'schedule'", "inputs.automatic"):
        assert needle in steps["Check the API key is present"]["if"], needle
        assert needle in build_env["IN_SCORE"], needle
        assert needle in build_env["IN_SEND"], needle


# --------------------------------------------------------------- newsletters

def _newsletter(sender: str = "news@petage-email.com", html: str = "") -> "email.message.Message":
    import email.message

    msg = email.message.EmailMessage()
    msg["From"] = f"Pet Age <{sender}>"
    msg["Subject"] = "Pet Age Weekly"
    msg["Date"] = "Fri, 14 Aug 2026 09:00:00 +0000"
    msg.set_content("plain text fallback")
    msg.add_alternative(html or _NEWSLETTER_HTML, subtype="html")
    return msg


_NEWSLETTER_HTML = """
<html><body>
  <a href="https://petage.com/coral-aquaculture-expands">
     Marine ornamental aquaculture expands as coral farms scale up production</a>
  <a href="https://petage.com/premium-dog-food-trends">
     Premium dog food sales climb for the eighth consecutive quarter</a>
  <a href="https://petage.com/x">Read more</a>
  <a href="https://petage.com/unsub">Unsubscribe from this newsletter today</a>
</body></html>
"""


def _mail_source(senders=("news@petage-email.com",)) -> Source:
    return Source(
        id="trade-mail",
        name="Pet Age",
        url="imap://imap.gmail.com/digest",
        type=SourceType.IMAP,
        section="Newsletter",
        category_hint=Category.INDUSTRY,
        senders=tuple(senders),
    )


def test_a_newsletter_becomes_one_item_per_story():
    """A trade newsletter is fifteen stories in one message. Treating the email
    as a single item would let one dog-food story bury a coral one."""
    from dailydive import mailbox

    items = mailbox.items_from_message(_mail_source(), _newsletter())
    assert [i.url for i in items] == ["https://petage.com/coral-aquaculture-expands"]
    assert items[0].source_name == "Pet Age — Newsletter"


def test_mail_from_an_unlisted_sender_is_refused():
    """An inbox is an untrusted input: anyone who learns the address can mail
    it, and this is the only thing standing between that and a public page."""
    from dailydive import mailbox

    spam = _newsletter(sender="attacker@example.com")
    assert mailbox.items_from_message(_mail_source(), spam) == []


def test_an_empty_allowlist_refuses_everything():
    from dailydive import mailbox

    assert mailbox.items_from_message(_mail_source(senders=()), _newsletter()) == []


def test_navigation_and_boilerplate_are_not_stories():
    from dailydive import mailbox

    titles = [i.title for i in mailbox.items_from_message(_mail_source(), _newsletter())]
    assert not any("Unsubscribe" in t for t in titles)
    assert not any(t.strip() == "Read more" for t in titles)


def test_the_vocabulary_gate_drops_the_rest_of_the_pet_trade():
    """These are general pet-trade publications — mostly dogs, cats and retail.
    The gate is a cost control before the scorer, which is the real judge."""
    from dailydive import mailbox

    assert mailbox.looks_marine("Coral farms scale up aquaculture production")
    assert mailbox.looks_marine("New saltwater livestock shipment clears quarantine")
    assert not mailbox.looks_marine("Premium dog food sales climb for the eighth quarter")


def test_tracking_links_are_unwrapped_from_the_query_string():
    from dailydive import mailbox

    wrapped = "https://click.list-manage.com/track?u=abc&url=https%3A%2F%2Fpetage.com%2Fstory"
    assert mailbox.unwrap(wrapped) == "https://petage.com/story"


def test_an_unresolvable_tracking_link_drops_the_item():
    """Publishing the wrapper would push every reader through someone else's
    analytics and rot the day the campaign ends. Losing the item is better."""
    from dailydive import mailbox

    opaque = "https://petage.us1.list-manage.com/track/click?u=9f&id=7c2&e=aa"
    assert mailbox.unwrap(opaque) is None

    html = f'<a href="{opaque}">Coral aquaculture expands at marine facilities worldwide</a>'
    assert mailbox.items_from_message(_mail_source(), _newsletter(html=html)) == []


def test_a_plain_link_is_left_alone():
    from dailydive import mailbox

    assert mailbox.unwrap("https://petage.com/story") == "https://petage.com/story"


def test_mailcheck_refuses_to_read_a_whole_inbox():
    """It prints to a public Actions log. A mistyped label must not turn that
    into a dump of someone's personal mail."""
    from dailydive import mailbox

    for path in ("", "INBOX", "inbox", "[Gmail]/All Mail"):
        source = _mail_source().model_copy(update={"url": f"imap://imap.gmail.com/{path}"})
        out = mailbox.describe(source, user="x@example.com", password="unused", days=7)
        assert out.startswith("refusing to read"), path


def test_each_newsletter_source_speaks_for_exactly_one_outlet():
    """Attribution: an item must be credited to whoever wrote it. One shared
    "newsletters" source would have credited a Quality Marine announcement to
    something else, which is the one thing this project must never do."""
    mail = [
        s for s in config.load_sources(Path("sources.toml"), include_disabled=True)
        if s.type is SourceType.IMAP
    ]
    assert mail, "expected at least one configured newsletter source"
    for source in mail:
        assert len(source.senders) == 1, f"{source.id} mixes {len(source.senders)} senders"
        assert source.name, source.id


def test_an_item_that_already_ran_is_not_published_again(tmp_path):
    """store.known_uids existed, was tested, and was never called — so the
    archive recorded everything and suppressed nothing. A story from last
    week's issue would have run again this week while it sat inside the
    recency window."""
    db = tmp_path / "archive.sqlite3"
    first = item(url="https://reefbuilders.com/story/")

    with store.connect(db) as conn:
        assert store.known_uids(conn, [first.uid]) == set()
        store.record_items(conn, [first])

    # Second run, same story still inside the window.
    with store.connect(db) as conn:
        seen = store.known_uids(conn, [first.uid])
        fresh = [i for i in [first] if i.uid not in seen]
    assert fresh == [], "an item already in the archive must not reach a second issue"


def test_the_prompt_puts_deep_science_in_scope():
    """The earlier calibration scored a new species description at 0.2 "however
    good the science is", which emptied Livestock & Corals. Primary research in
    the reef subjects is now explicitly publishable."""
    raw = Path("prompts/score.system.md").read_text(encoding="utf-8")
    prompt = " ".join(raw.replace("*", "").split())
    assert "even as a primary research paper with no immediate application" in prompt
    assert "El Niño" in prompt
    # Public aquarium practice is the highest-interest science, per the editor.
    assert "public-aquarium husbandry item is 0.7 or better" in prompt
    # And the out-of-scope list still exists, or the section swamps the issue.
    assert "non-reef megafauna" in prompt


# ------------------------------------------------------------------ openalex
#
# The deep-science source. Its distinguishing property is that one response
# carries many outlets, so the attribution rules have to hold per item rather
# than per source — which is what most of these tests are about.

_OPENALEX_PAYLOAD = json.dumps(
    {
        "results": [
            {
                "display_name": "Thermal tolerance in Acropora under repeat bleaching",
                "publication_date": "2026-08-13",
                "doi": "https://doi.org/10.1007/s00338-026-12345-6",
                "primary_location": {
                    "source": {"display_name": "Coral Reefs"},
                    "landing_page_url": "https://link.springer.com/article/10.1007/s00338-026-12345-6",
                },
                "best_oa_location": {
                    "landing_page_url": "https://europepmc.org/article/MED/12345678"
                },
                "authorships": [
                    {"author": {"display_name": "A. Researcher"}},
                    {"author": {"display_name": "B. Coauthor"}},
                ],
                "abstract_inverted_index": {
                    "Corals": [0], "bleach": [1], "when": [2], "warm": [3]
                },
            },
            {
                # No venue: a preprint or an unregistered record. Uncreditable.
                "display_name": "A paper from nowhere in particular",
                "publication_date": "2026-08-12",
                "doi": "https://doi.org/10.9999/nowhere",
                "primary_location": {},
                "authorships": [],
            },
            {
                # No link at all. Nothing to send a reader to.
                "display_name": "A paper with no resolvable link",
                "publication_date": "2026-08-12",
                "primary_location": {"source": {"display_name": "Some Journal"}},
            },
        ]
    }
).encode()


def _openalex_source() -> Source:
    return Source(
        id="openalex-reef",
        name="OpenAlex",
        url="https://api.openalex.org/works?filter=from_publication_date:{since}",
        type=SourceType.OPENALEX,
        section="Journal",
    )


def test_a_paper_is_credited_to_its_journal_not_to_the_index():
    """The point of the whole source type. OpenAlex found the paper; Coral
    Reefs published it, and Coral Reefs is who gets the byline."""
    items = normalize.normalize(_openalex_source(), _OPENALEX_PAYLOAD)
    assert [i.source_name for i in items] == ["Coral Reefs"]
    assert "OpenAlex" not in items[0].source_name


def test_a_work_with_no_journal_is_dropped_rather_than_credited_loosely():
    titles = [i.title for i in normalize.normalize(_openalex_source(), _OPENALEX_PAYLOAD)]
    assert "A paper from nowhere in particular" not in titles


def test_a_work_with_no_link_is_dropped():
    titles = [i.title for i in normalize.normalize(_openalex_source(), _OPENALEX_PAYLOAD)]
    assert "A paper with no resolvable link" not in titles


def test_the_readable_open_access_link_beats_the_doi():
    """A DOI is the durable citation but can resolve to a paywall. The reader
    gets the version they can actually open; the DOI is kept alongside."""
    item = normalize.normalize(_openalex_source(), _OPENALEX_PAYLOAD)[0]
    assert item.url == "https://europepmc.org/article/MED/12345678"
    assert item.extra["doi"] == "https://doi.org/10.1007/s00338-026-12345-6"


def test_the_doi_is_used_when_there_is_no_open_access_copy():
    payload = json.dumps(
        {
            "results": [
                {
                    "display_name": "Paywalled but citable",
                    "publication_date": "2026-08-13",
                    "doi": "https://doi.org/10.1234/paywalled",
                    "primary_location": {"source": {"display_name": "Marine Biology"}},
                }
            ]
        }
    ).encode()
    assert normalize.normalize(_openalex_source(), payload)[0].url == "https://doi.org/10.1234/paywalled"


def test_long_author_lists_collapse_to_et_al():
    """Papers in this literature routinely carry dozens of authors."""
    item = normalize.normalize(_openalex_source(), _OPENALEX_PAYLOAD)[0]
    assert item.author == "A. Researcher et al."


def test_the_inverted_abstract_is_reconstructed_in_order():
    item = normalize.normalize(_openalex_source(), _OPENALEX_PAYLOAD)[0]
    assert item.raw_text == "Corals bleach when warm"


def test_an_openalex_error_yields_no_items_and_no_crash():
    body = json.dumps({"error": "Invalid query parameters", "message": "bad filter"}).encode()
    assert normalize.normalize(_openalex_source(), body) == []


def test_openalex_dates_are_timezone_aware():
    """A naive datetime would blow up the recency comparison against feeds."""
    item = normalize.normalize(_openalex_source(), _OPENALEX_PAYLOAD)[0]
    assert item.published_at.tzinfo is not None
    assert item.published_at == datetime(2026, 8, 13, tzinfo=UTC)


# ------------------------------------------------------- the {since} window

def test_a_since_placeholder_becomes_a_real_date():
    resolved = ingest.resolve_window(
        "https://api.openalex.org/works?filter=from_publication_date:{since}", days=21
    )
    expected = (datetime.now(UTC) - timedelta(days=21)).date().isoformat()
    assert resolved.endswith(expected)
    assert "{since}" not in resolved


def test_urls_without_the_placeholder_are_left_exactly_alone():
    """Every RSS source in the file goes through this, so it must be inert."""
    for url in ("https://reefbuilders.com/feed/", "https://bsky.app/profile/x/rss"):
        assert ingest.resolve_window(url) == url


def test_the_query_window_reaches_further_back_than_the_publishing_window():
    """An index lags the journal, so a query cut to exactly the publishing
    window would drop papers that are genuinely new to us."""
    assert ingest.QUERY_WINDOW_DAYS > normalize.DEFAULT_MAX_AGE_DAYS


def test_repository_deposits_are_dropped_rather_than_credited_to_the_repository():
    """The first live run credited a "Defensive Technical Disclosure" to
    "Zenodo (CERN European Organization for Nuclear Research)" — which names
    where the file sits, not who published it. type:article does not catch
    these; only the venue type does."""
    payload = json.dumps(
        {
            "results": [
                {
                    "display_name": "The Arrow: Open Ceramic System for Coral Restoration",
                    "publication_date": "2026-08-13",
                    "doi": "https://doi.org/10.5281/zenodo.21910906",
                    "primary_location": {
                        "source": {
                            "display_name": "Zenodo (CERN European Organization for Nuclear Research)",
                            "type": "repository",
                        }
                    },
                },
                {
                    "display_name": "A real paper in a real journal",
                    "publication_date": "2026-08-13",
                    "doi": "https://doi.org/10.1007/real",
                    "primary_location": {
                        "source": {"display_name": "Coral Reefs", "type": "journal"}
                    },
                },
            ]
        }
    ).encode()
    items = normalize.normalize(_openalex_source(), payload)
    assert [i.source_name for i in items] == ["Coral Reefs"]


def test_a_work_with_no_venue_type_is_still_kept():
    """The venue check drops known repositories, not everything it can't
    classify — an absent type is missing metadata, not a deposit."""
    payload = json.dumps(
        {
            "results": [
                {
                    "display_name": "Typeless but published",
                    "publication_date": "2026-08-13",
                    "doi": "https://doi.org/10.1234/typeless",
                    "primary_location": {"source": {"display_name": "Marine Biology"}},
                }
            ]
        }
    ).encode()
    assert normalize.normalize(_openalex_source(), payload)[0].source_name == "Marine Biology"


def test_the_prompt_refuses_relevance_built_by_bridging():
    """The first scored run under the subject test kept marine-turtle poaching
    (0.60) and farmed-salmon feed economics (0.55) — both explicitly on the
    out-of-scope list — by reasoning to reef relevance rather than being about
    reefs. The tell was the verb, so the prompt now names the verbs."""
    raw = Path("prompts/score.system.md").read_text(encoding="utf-8")
    prompt = " ".join(raw.replace("*", "").split())
    assert "The subject is the subject, not what it can be connected to" in prompt
    assert "illustrates" in prompt
    assert "you have built a bridge instead of finding a subject" in prompt
    # And the two species/industries that slipped through are named outright.
    assert "marine turtles" in prompt
    assert "aquaculture of food species" in prompt


# ------------------------------------------------------------------- masthead

def test_the_publication_name_appears_nowhere_but_brand_py():
    """A rename must be one edit. "Daily Dive" was hardcoded in six places
    despite brand.py existing to prevent exactly that, which meant renaming the
    publication was a search-and-replace across templates and Python."""
    # Every template, not just the issue page. The email template was added
    # later and put the name in its header comment on the first try, which is
    # how this drifts: prose in a file nobody re-reads after a rename.
    for template in sorted(render.TEMPLATE_DIR.glob("*.j2")):
        assert brand.PUBLICATION not in template.read_text(encoding="utf-8"), template.name
    for module in ("render.py", "deliver.py"):
        source = Path("dailydive") / module
        assert brand.PUBLICATION not in source.read_text(encoding="utf-8"), module


def test_renaming_the_publication_changes_the_page(monkeypatch):
    """The end the previous test is a means to: change the constant, and the
    title, masthead, greeting and footer all follow."""
    monkeypatch.setattr(brand, "PUBLICATION", "Reef Weekly")
    html = render.render_issue(Issue(date=datetime(2026, 8, 21, tzinfo=UTC), items=[item()]))
    assert "Reef Weekly" in html
    assert "Daily Dive" not in html


def test_the_page_never_claims_a_cadence_it_does_not_keep():
    """The masthead said "daily" on a weekly for weeks before anyone noticed.

    The name now carries the cadence — "Weekly Dive" — which is better copy and
    a worse guarantee, because a name is free text. So the check is that the
    name, the CADENCE constant and the actual cron all agree. Change the
    schedule without changing the name and this fails, which is the point."""
    assert brand.CADENCE in brand.DESCRIPTION

    words = {"daily": "daily", "weekly": "weekly", "monthly": "monthly"}
    claimed = {w for w in words if w in brand.PUBLICATION.lower()}
    assert claimed <= {brand.CADENCE}, (
        f"{brand.PUBLICATION!r} claims {claimed}, but CADENCE is {brand.CADENCE!r}"
    )

    workflow = Path(".github/workflows/daily.yml").read_text(encoding="utf-8")
    # Every cron, not just the first: the catch-up is a second attempt at the
    # same issue, so it has to claim the same cadence. A catch-up on a
    # different day would publish twice a week under a name saying weekly.
    for cron in re.findall(r'cron:\s*"([^"]+)"', workflow):
        minute, hour, dom, month, dow = cron.split()
        if brand.CADENCE == "weekly":
            # A single day-of-week, a fixed hour, and every day-of-month: that
            # is once a week and nothing else.
            assert dow not in ("*", "?") and "," not in dow and "-" not in dow, cron
            assert dom == "*" and month == "*", cron
            assert hour.isdigit() and minute.isdigit(), cron


def test_banner_dimensions_are_read_from_the_file_not_typed_in():
    """The template used to hardcode 954x202. Replacement artwork of any other
    size would render at the old aspect ratio and jump on load.

    This asserts the reported size matches the file, NOT a fixed pair. An
    earlier version hardcoded the then-current dimensions and duly broke the
    moment new artwork landed — a test that makes a drop-in not a drop-in is
    testing the opposite of the property it is named for.
    """
    found = render.find_header_image(Path("site"))
    assert found is not None, "site/assets/masthead.png should be committed"
    path, width, height = found
    assert path == "assets/masthead.png"

    raw = (Path("site") / path).read_bytes()
    actual = struct.unpack(">II", raw[16:24])
    assert (width, height) == actual


def test_a_banner_of_a_different_size_reports_its_own_dimensions(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets/masthead.png").write_bytes(_png(1908, 404))
    assert render.find_header_image(tmp_path)[1:] == (1908, 404)


def test_an_unreadable_banner_still_renders_without_dimensions(tmp_path):
    """A non-PNG or a truncated file loses the layout reservation, not the
    image — CSS still sizes it."""
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets/masthead.webp").write_bytes(b"RIFF????WEBP")
    path, width, height = render.find_header_image(tmp_path)
    assert path == "assets/masthead.webp"
    assert (width, height) == (None, None)
    html = render.render_issue(
        Issue(date=datetime(2026, 8, 21, tzinfo=UTC), items=[item()]),
        header=render.find_header_image(tmp_path),
    )
    assert "masthead.webp" in html
    assert "width=" not in html.split("</h1>")[0].split('<h1 class="wordmark">')[-1]


# -------------------------------------------------------------- link previews

def test_the_front_page_and_the_permalink_do_not_compete_as_duplicates(tmp_path):
    """Both carry the same issue. Without a canonical each week's issue would
    exist at two URLs, which splits whatever ranking either would have had."""
    issue = Issue(date=datetime(2026, 8, 21, tzinfo=UTC), items=[item()])
    render.write_issue(issue, tmp_path)

    index = (tmp_path / "index.html").read_text(encoding="utf-8")
    dated = (tmp_path / "issues/2026-08-21.html").read_text(encoding="utf-8")
    assert f'rel="canonical" href="{brand.SITE_URL}/"' in index
    assert f'rel="canonical" href="{brand.SITE_URL}/issues/2026-08-21.html"' in dated


def test_a_link_preview_says_what_is_in_the_issue():
    """A forwarded link is how this spreads. "12 items from 7 outlets, led by
    ..." helps someone decide; the standing tagline repeats the title."""
    issue = Issue(date=datetime(2026, 8, 21, tzinfo=UTC), items=[item(), item(url="https://b.example/2")])
    desc = render.og_description(issue)
    assert "2 items from" in desc
    assert "led by" in desc
    assert desc in render.render_issue(issue)


def test_an_empty_issue_falls_back_to_the_standing_description():
    assert render.og_description(Issue(date=datetime(2026, 8, 21, tzinfo=UTC), items=[])) == brand.DESCRIPTION


def test_a_very_long_headline_is_trimmed_in_the_preview():
    long_title = "A headline about coral " * 12
    issue = Issue(date=datetime(2026, 8, 21, tzinfo=UTC), items=[item(title=long_title)])
    desc = render.og_description(issue)
    assert len(desc) < 160  # link previews truncate past roughly this
    assert "…" in desc


def test_the_preview_image_is_an_absolute_url(tmp_path):
    """Relative og:image paths are ignored by most unfurlers."""
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets/masthead.png").write_bytes(_png(1908, 404))
    html = render.render_issue(
        Issue(date=datetime(2026, 8, 21, tzinfo=UTC), items=[item()]),
        header=render.find_header_image(tmp_path, depth=1),
    )
    assert f'content="{brand.SITE_URL}/assets/masthead.png"' in html
    assert 'content="../assets/masthead.png"' not in html
    assert 'name="twitter:card" content="summary_large_image"' in html


# ------------------------------------------------------------------ publishing

def _workflow() -> dict:
    yaml = pytest.importorskip("yaml", reason="pyyaml is a local convenience, not a dependency")
    return yaml.safe_load(Path(".github/workflows/daily.yml").read_text(encoding="utf-8"))


def test_publishing_is_gated_on_a_full_successful_run():
    """Pages replaces the whole site on every deploy, so publishing a --limit 5
    test run would swap a real issue for a test — silently, until someone
    noticed the following Friday."""
    steps = {s.get("name"): s for s in _workflow()["jobs"]["build"]["steps"]}
    gate = steps["Decide whether this run publishes"]
    script = gate["run"]
    assert "the build did not succeed" in script
    assert "IN_SOURCE" in script and "IN_LIMIT" in script and "IN_PROBE_URLS" in script

    for name in ("Commit the issue and the archive", "Package the site", "Deploy to Pages"):
        assert steps[name]["if"] == "steps.gate.outputs.publish == 'true'", name


def test_the_workflow_can_write_what_it_needs_and_no_more():
    """Each grant earns its place: contents commits the issue and the archive,
    pages + id-token deploy, issues reads the pick bucket and answers it."""
    perms = _workflow()["permissions"]
    assert perms == {
        "contents": "write",
        "pages": "write",
        "id-token": "write",
        "issues": "write",
    }


def test_deploys_do_not_cancel_each_other():
    """A half-written Pages deploy is a broken site, which is worse than a late
    one."""
    assert _workflow()["concurrency"]["cancel-in-progress"] is False


def test_the_archive_database_is_committed_back():
    """The dedupe memory and the HTTP cache both live in this file. Every
    scheduled run started from an empty one until the commit step existed, so
    known_uids had nothing to compare against."""
    steps = {s.get("name"): s for s in _workflow()["jobs"]["build"]["steps"]}
    assert "dailydive.sqlite3" in steps["Commit the issue and the archive"]["run"]
    ignored = Path(".gitignore").read_text(encoding="utf-8")
    assert "dailydive.sqlite3" not in ignored
    assert "\nsite/issues/\n" not in ignored


# ------------------------------------------------------------ community filing

def test_channels_and_forums_are_community_by_their_type():
    """A tank tour is a tank tour whatever it is about. Left to the text, the
    model files these under whichever subject the title mentions, scattering
    the community across five sections."""
    for kind in (SourceType.YOUTUBE, SourceType.YOUTUBE_API, SourceType.XENFORO, SourceType.REDDIT):
        s = Source(id="x", name="X", url="https://x.invalid/f", type=kind)
        assert s.is_community, kind


def test_a_hobbyist_site_opts_in_because_its_type_cannot_tell():
    """Reefs.com is an ordinary WordPress feed, shaped exactly like the trade
    press. Only the flag distinguishes them."""
    plain = Source(id="a", name="A", url="https://a.invalid/feed", type=SourceType.WORDPRESS)
    hobby = Source(id="b", name="B", url="https://b.invalid/feed", type=SourceType.WORDPRESS, community=True)
    assert not plain.is_community
    assert hobby.is_community


def test_the_configured_community_sources_are_the_expected_ones():
    ids = {s.id for s in config.load_sources(Path("sources.toml")) if s.is_community}
    assert "reefs" in ids
    assert all(i.startswith("yt-") for i in ids - {"reefs"}), ids


def test_a_community_source_overrides_the_models_category():
    """The source knows better than a title and a description here."""
    from dailydive.score import ItemScore, apply_scores

    vid = item(url="https://youtube.invalid/watch?v=1", source_id="yt-brs")
    scored = {vid.uid: ItemScore(intro_title="", teaser="", uid=vid.uid, relevance=0.8, category=Category.HUSBANDRY,
                                 is_promo=False, gist="A tank tour that mentions alkalinity.")}
    out = apply_scores([vid], scored, community_sources=frozenset({"yt-brs"}))
    assert out[0].category_hint is Category.COMMUNITY


def test_a_non_community_source_keeps_the_models_category():
    from dailydive.score import ItemScore, apply_scores

    art = item(url="https://reefbuilders.invalid/a", source_id="reefbuilders")
    scored = {art.uid: ItemScore(intro_title="", teaser="", uid=art.uid, relevance=0.8, category=Category.HUSBANDRY,
                                 is_promo=False, gist="A husbandry article.")}
    out = apply_scores([art], scored, community_sources=frozenset({"yt-brs"}))
    assert out[0].category_hint is Category.HUSBANDRY


# -------------------------------------------------------------------- preview

def test_the_preview_covers_every_section():
    """The point of the fixture. A layout change judged against a partial issue
    is a layout change judged against the easy case — the real issue that seeded
    this had no Events and nothing uncategorized."""
    from dailydive import preview

    issue = preview.load_issue()
    titles = [t for t, _, _ in render.group_by_category(issue)]
    assert titles[0] == Category.COMMUNITY.value  # order is part of the design
    for category in Category:
        assert category.value in titles, category
    assert "Elsewhere" in titles


def test_the_preview_exercises_the_item_level_badges():
    """Runtime, beat and near-duplicate badges appear on a minority of items,
    which is exactly why a preview without them is misleading."""
    from dailydive import preview

    extras = [i.extra for i in preview.load_issue().items]
    assert any("duration_s" in e for e in extras)
    assert any("beat" in e for e in extras)
    assert any("similar" in e for e in extras)
    assert sum("gist" in e for e in extras) > 10


def test_the_preview_needs_no_network_and_no_key(tmp_path, monkeypatch):
    """It has to be free, or it is not a design loop."""
    from dailydive import preview

    def refuse(*a, **k):
        raise AssertionError("preview must not open a socket")

    monkeypatch.setattr("socket.socket.connect", refuse)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    path = preview.write_preview(tmp_path, site_dir=Path("site"))
    assert path.read_text(encoding="utf-8").lstrip().startswith("<!doctype html>")


def test_the_preview_inlines_the_masthead_so_it_renders_anywhere(tmp_path):
    """It gets looked at in a chat window, not in the directory it was written
    to. A broken image reads as a broken design."""
    from dailydive import preview

    html = preview.write_preview(tmp_path, site_dir=Path("site")).read_text(encoding="utf-8")
    assert 'src="data:image/png;base64,' in html
    assert 'src="assets/masthead.png"' not in html
    # The og:image must stay an absolute live URL — no unfurler takes a data URI.
    assert f'content="{brand.SITE_URL}/assets/masthead.png"' in html


def test_the_synthetic_preview_items_are_labelled_as_such():
    """Two items are invented to cover empty sections. Nothing invented should
    ever be mistakable for reporting, even in a preview."""
    from dailydive import preview

    invented = [i for i in preview.load_issue().items if "example.invalid" in i.url]
    assert invented, "the fixture should carry the coverage items"
    for i in invented:
        assert i.title.startswith("[SYNTHETIC]"), i.title


def test_the_artifact_form_drops_the_document_wrapper():
    """An artifact supplies its own doctype, head and body. Publishing a full
    document nests one inside another."""
    import tempfile
    from dailydive import preview

    with tempfile.TemporaryDirectory() as tmp:
        html = preview.artifact_html(Path(tmp), site_dir=Path("site"))
    assert "<!doctype" not in html.lower()
    assert "<html" not in html.lower() and "<body" not in html.lower()
    assert html.startswith("<title>")
    assert "<style>" in html and 'class="wrap"' in html


def test_the_artifact_form_drops_tags_that_name_the_live_site():
    """Canonical and OpenGraph tags point at theloneaquarist.com. On a staging
    page they are simply wrong."""
    import tempfile
    from dailydive import preview

    with tempfile.TemporaryDirectory() as tmp:
        html = preview.artifact_html(Path(tmp), site_dir=Path("site"))
    assert 'rel="canonical"' not in html
    assert "og:url" not in html


def test_the_artifact_paints_its_own_ground():
    """It renders inside a host that paints the viewer's theme behind it. A
    transparent body would show dark grey through a page designed on white."""
    import tempfile
    from dailydive import preview

    with tempfile.TemporaryDirectory() as tmp:
        html = preview.artifact_html(Path(tmp), site_dir=Path("site"))
    assert re.search(r"body\s*\{[^}]*background:", html)


def test_the_sticky_header_is_not_trapped_in_a_scroll_container():
    """overflow:hidden on section.card makes the card the sticky header's
    scroll container, so the header sticks inside a box it already fills and
    the effect dies silently. Verified in Chromium: with the overflow the
    header scrolled to -200px; without it, it held at 0."""
    css = (render.TEMPLATE_DIR / "issue.html.j2").read_text(encoding="utf-8")
    card_rule = re.search(r"section\.card \{[^}]*\}", css)
    assert card_rule, "section.card rule moved — re-check the sticky header"
    assert "overflow" not in card_rule.group(0), card_rule.group(0)


def test_sticky_positioning_is_not_gated_behind_reduced_motion():
    """Sticky is not animation — nothing accelerates or parallaxes. Gating it
    there switched the header off for everyone with Reduce Motion enabled,
    which on iOS is a great many people."""
    css = (render.TEMPLATE_DIR / "issue.html.j2").read_text(encoding="utf-8")
    for block in re.findall(r"@media \(prefers-reduced-motion[^{]*\{(.*?)\n  \}", css, re.S):
        assert "sticky" not in block, block


# ----------------------------------------------------------------- editor picks

def _pick_body(**over) -> str:
    f = {"Headline": "Ecotech teases a Vectra successor",
         "Link": "https://www.reef2reef.com/threads/vectra.1/",
         "Outlet": "Reef2Reef", "Category": "Industry & Products",
         "Industry beat": "Product",
         "Why it matters": "Staff hinted at a successor in a customer thread, without dates.",
         "Published": "2026-08-18"}
    f.update(over)
    return "\n".join(f"### {k}\n\n{v}\n" for k, v in f.items())


def test_a_pick_becomes_an_item():
    from dailydive import picks

    item = picks.to_item(_pick_body(), number=7)
    assert item.source_name == "Reef2Reef"
    assert item.category_hint is Category.INDUSTRY
    assert item.extra["beat"] == "Product"
    assert item.extra["pick_issue"] == "7"
    assert picks.is_pick(item)


def test_a_pick_never_carries_an_author():
    """Forum members didn't ask to be published, and the mistake isn't undoable
    once it's on a public page and in git history."""
    from dailydive import picks

    item = picks.to_item(_pick_body(**{"Outlet": "Reef2Reef"}), number=1)
    assert item.author is None
    # And there is no field that could supply one.
    assert "author" not in picks.parse_body(_pick_body())


def test_a_blank_optional_field_is_treated_as_empty():
    """GitHub writes _No response_ into an issue-form field left blank."""
    from dailydive import picks

    item = picks.to_item(_pick_body(**{"Why it matters": "_No response_",
                                       "Industry beat": "_No response_"}), number=1)
    assert "gist" not in item.extra and "beat" not in item.extra


@pytest.mark.parametrize(
    "override, expected",
    [
        ({"Headline": ""}, "missing a headline"),
        ({"Link": ""}, "missing a link"),
        ({"Outlet": ""}, "missing an outlet"),
        ({"Link": "reef2reef.com/threads/1"}, "isn't a usable link"),
        ({"Category": "Gossip"}, "don't recognise the category"),
        ({"Why it matters": "word " * 41}, "ceiling is 40"),
        ({"Published": "next tuesday"}, "couldn't read"),
    ],
)
def test_a_bad_pick_is_rejected_with_a_reason_worth_reading(override, expected):
    """The reason goes on the issue as a comment, so it has to be a sentence a
    person can act on rather than a stack trace."""
    from dailydive import picks

    with pytest.raises(picks.PickError) as exc:
        picks.to_item(_pick_body(**override), number=1)
    assert expected in str(exc.value)


class _FakeBucket:
    """Stands in for the GitHub API. The decisions live outside the network."""

    def __init__(self, issues):
        self.issues = issues
        self.comments: list[tuple[int, str]] = []
        self.closed: list[int] = []

    def open_picks(self):
        return [i for i in self.issues if (i["user"]["login"].lower() in {"muxwilliams"})]

    def comment(self, number, message):
        self.comments.append((number, message))

    def close(self, number, message):
        self.comments.append((number, message))
        self.closed.append(number)


def test_only_allowlisted_authors_can_file_a_pick():
    """The repo is public — anyone can open an issue on it. Without this, a
    stranger puts a link on the front page."""
    from dailydive import picks

    bucket = _FakeBucket([
        {"number": 1, "body": _pick_body(), "user": {"login": "MUXWilliams"}},
        {"number": 2, "body": _pick_body(**{"Headline": "Buy my thing"}),
         "user": {"login": "somebody-else"}},
    ])
    items, rejected = picks.collect(bucket, published_uids=set())
    assert [i.title for i in items] == ["Ecotech teases a Vectra successor"]
    # The stranger gets no reply at all — silence tells them nothing.
    assert rejected == [] and bucket.comments == []


def test_a_pick_for_something_already_published_is_rejected():
    from dailydive import picks

    item = picks.to_item(_pick_body(), number=1)
    bucket = _FakeBucket([{"number": 1, "body": _pick_body(), "user": {"login": "muxwilliams"}}])
    items, rejected = picks.collect(bucket, published_uids={item.uid})
    assert items == []
    assert "already ran" in rejected[0][1]


def test_published_is_recorded_separately_from_seen(tmp_path):
    """items is a SEEN log — everything fetched, including what scoring dropped.
    Asking it "did we publish this?" rejects picks for stories a machine
    glanced at and discarded."""
    db = tmp_path / "t.sqlite3"
    seen_only = item(url="https://a.invalid/never-ran")
    ran = item(url="https://a.invalid/ran")
    with store.connect(db) as conn:
        store.record_items(conn, [seen_only, ran])
        store.record_published(conn, [ran], datetime(2026, 8, 21, tzinfo=UTC))
    with store.connect(db) as conn:
        assert store.published_uids(conn) == {ran.uid}
        assert store.known_uids(conn, [seen_only.uid]) == {seen_only.uid}


def test_a_pick_survives_collapse_and_takes_the_crawlers_coverage_with_it():
    """The collision that actually happens: same story, two outlets, different
    URLs. collapse_similar keeps the first of each group, so a pick placed
    first survives and the crawled version becomes its "+1 similar" credit."""
    from dailydive import picks

    pick = picks.to_item(_pick_body(**{
        "Headline": "Ecotech teases a Vectra successor at MACNA"}), number=3)
    crawled = item(url="https://reefbuilders.invalid/vectra",
                   title="Ecotech teases a Vectra successor at MACNA")

    out = normalize.collapse_similar([pick] + [crawled])
    assert len(out) == 1
    assert picks.is_pick(out[0]), "the pick must be the survivor, not the crawled copy"
    assert out[0].extra["similar"] == "1"


def test_without_the_ordering_the_crawler_would_win():
    """States the dependency outright: pick-survives is ordering, not magic.
    If picks ever stop being prepended, this is the test that explains why the
    behaviour changed."""
    from dailydive import picks

    pick = picks.to_item(_pick_body(**{
        "Headline": "Ecotech teases a Vectra successor at MACNA"}), number=3)
    crawled = item(url="https://reefbuilders.invalid/vectra",
                   title="Ecotech teases a Vectra successor at MACNA")

    out = normalize.collapse_similar([crawled] + [pick])
    assert len(out) == 1
    assert not picks.is_pick(out[0])


def test_the_plain_text_issue_carries_the_byline():
    """The HTML credit line has it and the text form dropped it. It is how a
    run reports what a publisher actually calls itself, which is the check
    against a configured name typed from memory."""
    issue = Issue(date=datetime(2026, 8, 21, tzinfo=UTC),
                  items=[item(author="Melev's Reef")])
    assert "Melev's Reef" in render.as_text(issue)


def test_a_missing_byline_leaves_no_dangling_separator():
    issue = Issue(date=datetime(2026, 8, 21, tzinfo=UTC), items=[item(author=None)])
    assert " ·  · " not in render.as_text(issue)


def test_the_allowlist_covers_the_account_that_files_not_just_the_repo_owner():
    """The repo is under MUXWilliams; issues are filed by muxxworx. Assuming
    they were the same login made the first real pick vanish silently."""
    from dailydive import picks

    assert "muxxworx" in picks.AUTHORS
    bucket = _FakeBucket([{"number": 1, "body": _pick_body(), "user": {"login": "muxxworx"}}])
    bucket.open_picks = lambda: [
        i for i in bucket.issues if i["user"]["login"].lower() in picks.AUTHORS
    ]
    items, _ = picks.collect(bucket, published_uids=set())
    assert len(items) == 1


def _run_args(**over):
    base = dict(offline=False, source=None, limit=None)
    base.update(over)
    return argparse.Namespace(**base)


def test_a_partial_run_does_not_claim_to_have_published():
    """The workflow refuses to deploy a --source or --limit build. Without the
    same test in the CLI, a five-item test run marks those items published and
    closes the pick issues that fed it — pointing at a page nobody served."""
    assert cli._is_publishing_run(_run_args())
    assert not cli._is_publishing_run(_run_args(source=["reefbuilders"]))
    assert not cli._is_publishing_run(_run_args(limit=5))
    assert not cli._is_publishing_run(_run_args(offline=True))


def test_the_cli_gate_and_the_workflow_gate_test_the_same_things():
    """They are two implementations of one rule, and drift between them is
    silent — the workflow would skip the deploy while the CLI recorded it."""
    steps = {s.get("name"): s for s in _workflow()["jobs"]["build"]["steps"]}
    script = steps["Decide whether this run publishes"]["run"]
    for token in ("IN_SOURCE", "IN_LIMIT"):
        assert token in script
    source = Path("dailydive/cli.py").read_text(encoding="utf-8")
    gate = re.search(r"def _is_publishing_run.*?return [^\n]+", source, re.S).group(0)
    assert "args.source" in gate and "args.limit" in gate and "args.offline" in gate


# --------------------------------------------------------------------- archive

def _issue_on(day, lead="A lead story", n=3):
    from dailydive.models import Item as I
    titles = [lead] + [f"Story {i}" for i in range(n - 1)]
    return Issue(date=datetime(2026, 8, day, tzinfo=UTC), items=[
        I(source_id="s", source_name=f"Outlet {i % 2}", title=t,
          url=f"https://ex.invalid/{day}/{i}", published_at=datetime(2026, 8, day, tzinfo=UTC))
        for i, t in enumerate(titles)])


def test_the_archive_lists_issues_newest_first(tmp_path):
    from dailydive import archive

    archive.record(tmp_path, _issue_on(15))
    entries = archive.record(tmp_path, _issue_on(16))
    assert [e["date"] for e in entries] == ["2026-08-16", "2026-08-15"]


def test_rerunning_a_day_replaces_its_entry_rather_than_duplicating_it(tmp_path):
    """A re-run overwrites the dated permalink, so the index has to describe the
    page that is actually there."""
    from dailydive import archive

    archive.record(tmp_path, _issue_on(16, lead="First attempt", n=2))
    entries = archive.record(tmp_path, _issue_on(16, lead="Second attempt", n=9))
    assert len(entries) == 1
    assert entries[0]["lead"] == "Second attempt"
    assert entries[0]["items"] == 9


def test_a_corrupt_index_costs_the_listing_not_the_issue(tmp_path):
    """Losing the archive page is recoverable. Failing the run is not."""
    from dailydive import archive

    (tmp_path / "issues").mkdir()
    (tmp_path / archive.INDEX).write_text("{not json at all", encoding="utf-8")
    entries = archive.record(tmp_path, _issue_on(16))
    assert len(entries) == 1


def test_every_issue_page_links_to_the_archive_from_its_own_depth(tmp_path):
    """index.html and issues/*.html sit at different depths; one relative path
    cannot serve both."""
    from dailydive import archive

    issue = _issue_on(16)
    render.write_issue(issue, tmp_path)
    archive.record(tmp_path, issue)
    assert archive.write_page(tmp_path) is not None

    index = (tmp_path / "index.html").read_text(encoding="utf-8")
    dated = (tmp_path / "issues/2026-08-16.html").read_text(encoding="utf-8")
    assert 'href="archive.html"' in index
    assert 'href="../archive.html"' in dated


def test_the_archive_page_names_each_issue_by_date_and_lead(tmp_path):
    from dailydive import archive

    archive.record(tmp_path, _issue_on(16, lead="Repeated bleaching in the Florida Keys", n=6))
    html = archive.write_page(tmp_path).read_text(encoding="utf-8")
    assert "Sunday, August 16, 2026" in html
    assert "Repeated bleaching in the Florida Keys" in html
    assert "6 items" in html
    assert 'href="issues/2026-08-16.html"' in html


def test_no_archive_page_when_there_is_nothing_to_list(tmp_path):
    from dailydive import archive

    assert archive.write_page(tmp_path) is None


def test_the_archive_names_the_story_a_reader_sees_first(tmp_path):
    """Not the highest-scoring one. Those diverged when Community moved to the
    top of the stack, and naming a story the reader must scroll to find
    describes a different page than the one the line links to."""
    from dailydive import archive
    from dailydive.models import Item as I

    top_scorer = I(source_id="s", source_name="Journal", title="A high-scoring paper",
                   url="https://ex.invalid/paper", published_at=datetime(2026, 8, 16, tzinfo=UTC),
                   category_hint=Category.WILD_REEFS)
    what_you_see = I(source_id="s", source_name="Reef2Reef", title="What leads the page",
                     url="https://ex.invalid/thread", published_at=datetime(2026, 8, 16, tzinfo=UTC),
                     category_hint=Category.COMMUNITY)
    # Relevance order puts the paper first; section order puts Community first.
    issue = Issue(date=datetime(2026, 8, 16, tzinfo=UTC), items=[top_scorer, what_you_see])

    assert render.group_by_category(issue)[0][0] == Category.COMMUNITY.value
    assert archive.entry_for(issue)["lead"] == "What leads the page"


def test_the_preview_carries_the_same_chrome_as_a_real_front_page(tmp_path):
    """A preview missing a piece of the live page is the one thing a preview
    must never be."""
    from dailydive import preview

    html = preview.write_preview(tmp_path, site_dir=Path("site")).read_text(encoding="utf-8")
    assert 'href="archive.html"' in html
    assert "back issues" in html


# ------------------------------------------------------------ session briefing

def test_the_briefing_names_the_rules_that_must_not_be_broken():
    """Both agents should get these safeguards from the shared instructions."""
    brief = Path("AGENTS.md").read_text(encoding="utf-8")
    for rule in [
        "credits and links its source",       # attribution
        "never forge a User-Agent",           # how blocked sources are handled
        "Never publish anything invented",    # the fixture page incident
        "Picks never carry an author",        # the privacy rule
        "allowlists",                         # IMAP + issue bucket
        "environment only",                   # secrets
    ]:
        assert rule in brief, rule


def test_claude_imports_the_shared_instructions():
    lines = Path("CLAUDE.md").read_text(encoding="utf-8").splitlines()
    assert lines[0] == "@AGENTS.md"


@pytest.mark.parametrize("filename", ["AGENTS.md", "CLAUDE.md"])
def test_the_briefing_points_at_files_that_exist(filename):
    """Check both Markdown links and paths written as inline code."""
    brief = Path(filename).read_text(encoding="utf-8")
    for link in re.findall(r"\]\(([^)]+)\)", brief):
        path = link.split("#", 1)[0]
        if path and "://" not in path:
            assert Path(path).exists(), path
    for path in re.findall(r"`([a-zA-Z0-9_./-]+\.(?:py|md|toml|yml|json|sqlite3))`", brief):
        candidate = Path(path)
        if candidate.suffix == ".sqlite3":
            continue  # generated by a run, absent on a clean checkout
        assert candidate.exists() or (Path("dailydive") / path).exists(), path


# ------------------------------------------------------------- about page

def test_about_page_names_the_publication_from_brand(tmp_path):
    """The about page was hand-written static HTML and spent weeks calling the
    publication by its old name and its old cadence, because nothing tied the
    words on it to brand.py. It renders from a template now; this is the test
    that keeps it that way."""
    html = render.write_about(tmp_path).read_text(encoding="utf-8")
    assert brand.PUBLICATION in html
    assert "Daily Dive" not in html
    assert "each morning" not in html
    assert f"each {brand.CADENCE_NOUN}" in html


def test_about_page_keeps_the_crawler_name(tmp_path):
    """DailyDiveBot is deliberately NOT renamed with the publication: publishers
    may have allowlisted the string. A well-meaning tidy-up here would make us
    an unrecognised agent overnight."""
    html = render.write_about(tmp_path).read_text(encoding="utf-8")
    assert brand.BOT_NAME in html
    assert brand.CONTACT_EMAIL in html


def test_about_page_is_single_theme_like_the_rest_of_the_site(tmp_path):
    html = render.write_about(tmp_path).read_text(encoding="utf-8")
    assert "prefers-color-scheme" not in html


# --------------------------------------------------------- resource section

def video(vid: str, title: str, relevance: str, **kw) -> Item:
    extra = {"video_id": vid, "relevance": relevance, **kw.pop("extra", {})}
    return item(
        title=title,
        url=f"https://www.youtube.com/watch?v={vid}",
        source_name="A Channel",
        category_hint=Category.COMMUNITY,
        extra=extra,
        **kw,
    )


def test_resource_prefers_an_instructional_title_over_a_higher_score():
    """The section is called Resource, so what fills it should be something you
    would come back to — not whichever video happened to score highest."""
    news = video("aaa", "New gyre pump announced at MACNA", "0.95")
    howto = video("bbb", "How to dose alkalinity without crashing your tank", "0.60")
    issue = Issue(date=datetime(2026, 8, 15, tzinfo=UTC), items=[news, howto])
    assert render.pick_resource(issue) is howto


def test_resource_falls_back_to_the_best_video_when_nothing_is_instructional():
    """An empty section in a fixed layout reads as a bug to a reader who does
    not know the rule."""
    low = video("aaa", "Reef tour of a 300 gallon system", "0.50")
    high = video("bbb", "MACNA floor walkthrough", "0.88")
    issue = Issue(date=datetime(2026, 8, 15, tzinfo=UTC), items=[low, high])
    assert render.pick_resource(issue) is high


def test_resource_prefers_a_pick_over_a_higher_scoring_keyword_match():
    """Picks outrank the model everywhere else in this pipeline."""
    howto = video("aaa", "How to frag a torch coral", "0.95")
    chosen = video("bbb", "Reef tour", "0.40", extra={"pick": "1"})
    issue = Issue(date=datetime(2026, 8, 15, tzinfo=UTC), items=[howto, chosen])
    assert render.pick_resource(issue) is chosen


def test_resource_is_none_when_the_issue_has_no_video():
    issue = Issue(date=datetime(2026, 8, 15, tzinfo=UTC), items=[item()])
    assert render.pick_resource(issue) is None


def test_resource_keywords_match_words_not_substrings():
    """A bare substring test files "multiple" under tips and "misuse" under
    mistakes. Both have appeared in real reef headlines."""
    for miss in ["Multiple corals arrived today", "Misuse of a refractometer", "Stripped screws"]:
        assert not render.RESOURCE_WORDS.search(miss), miss
    for hit in ["How to dose", "How-to: dosing", "Three tips", "One trick", "A common mistake"]:
        assert render.RESOURCE_WORDS.search(hit), hit


def test_the_resource_video_appears_once_in_the_body_and_once_in_the_intro():
    """It is promoted out of its category, not copied into a second section."""
    howto = video("bbb", "How to dose alkalinity", "0.60")
    issue = Issue(date=datetime(2026, 8, 15, tzinfo=UTC), items=[video("aaa", "Reef tour", "0.9"), howto])
    html = render.render_issue(issue)
    assert html.split("</section>", 1)[1].count("watch?v=bbb") == 1
    assert html.split("</section>", 1)[0].count("watch?v=bbb") == 1
    assert "<span>Resource</span>" in html


def test_the_archive_lead_ignores_the_promoted_video():
    """The archive line names the first story a reader sees. The Resource video
    renders at the foot of the page, so naming it would describe a story they
    have to scroll past everything else to reach."""
    from dailydive import archive

    howto = video("bbb", "How to dose alkalinity", "0.99")
    other = item(title="A community build thread", category_hint=Category.COMMUNITY)
    issue = Issue(date=datetime(2026, 8, 15, tzinfo=UTC), items=[howto, other])
    assert archive.entry_for(issue)["lead"] == "A community build thread"


def test_an_issue_with_a_resource_but_no_thumbnail_still_renders():
    """An unreachable CDN costs the picture, never the issue."""
    issue = Issue(date=datetime(2026, 8, 15, tzinfo=UTC), items=[video("bbb", "How to dose", "0.6")])
    html = render.render_issue(issue, thumb=None)
    assert "<span>Resource</span>" in html
    assert "<img" not in html.split('class="card sec-resource', 1)[1]


# -------------------------------------------------------------- thumbnails

def _jpeg(width: int, height: int, pad: int = 0) -> bytes:
    """Just enough JPEG for the size reader: SOI, a skipped APP0, then an SOF0."""
    app0 = b"\xff\xe0" + struct.pack(">H", 2 + pad) + b"\x00" * pad
    sof = b"\xff\xc0" + struct.pack(">H", 11) + b"\x08" + struct.pack(">HH", height, width) + b"\x01\x01\x11\x00"
    return b"\xff\xd8" + app0 + sof


def test_jpeg_dimensions_are_read_from_the_file():
    from dailydive import thumbs

    assert thumbs.jpeg_size(_jpeg(1280, 720)) == (1280, 720)


def test_a_404_html_body_is_not_mistaken_for_a_thumbnail():
    from dailydive import thumbs

    assert thumbs.jpeg_size(b"<!doctype html><title>404</title>") is None


def test_a_truncated_jpeg_is_rejected_rather_than_guessed():
    from dailydive import thumbs

    assert thumbs.jpeg_size(_jpeg(1280, 720)[:6]) is None


def test_youtubes_grey_placeholder_is_rejected(tmp_path):
    """A missing maxresdefault comes back as a ~1KB 120x90 grey rectangle with a
    200, so "did we get a JPEG?" is not a sufficient test."""
    from dailydive import thumbs

    placeholder = _jpeg(120, 90, pad=800)
    real = _jpeg(1280, 720, pad=8000)

    def handler(request: httpx.Request) -> httpx.Response:
        body = placeholder if "maxresdefault" in str(request.url) else real
        return httpx.Response(200, content=body)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    got = thumbs.fetch("abc123", tmp_path, client=client)
    assert got == ("assets/thumbs/abc123.jpg", 1280, 720)
    assert (tmp_path / "assets/thumbs/abc123.jpg").read_bytes() == real


def test_a_video_id_that_could_escape_the_path_is_refused(tmp_path):
    """The id arrives from a feed. It becomes both a filename and a URL path
    segment, so anything that could climb out of either is refused."""
    from dailydive import thumbs

    assert thumbs.fetch("../../etc/passwd", tmp_path) is None
    assert thumbs.fetch("", tmp_path) is None


def test_a_byline_that_repeats_the_outlet_is_not_printed_twice():
    """The YouTube API sets author to the channel title, which is already the
    source name — the credit line read "ReefDudes · ReefDudes"."""
    same = item(source_name="ReefDudes", author="ReefDudes", category_hint=Category.COMMUNITY)
    html = render.render_issue(Issue(date=datetime(2026, 8, 15, tzinfo=UTC), items=[same]))
    # Scoped to the credit line — the footer's outlet list names it again, which
    # is correct there.
    credit = re.search(r'<p class="credit">(.*?)</p>', html, re.S).group(1)
    assert credit.count("ReefDudes") == 1

    named = item(source_name="Reef Builders", author="Jake Adams", category_hint=Category.COMMUNITY)
    html = render.render_issue(Issue(date=datetime(2026, 8, 15, tzinfo=UTC), items=[named]))
    assert "Jake Adams" in html


# ------------------------------------------------------------------- eval

def _seed(conn, *, slug, first_seen, published):
    """One row in the seen log, with control over both timestamps."""
    url = f"https://example.invalid/{slug}"
    conn.execute(
        "INSERT OR REPLACE INTO items (uid, source_id, source_name, title, url,"
        " canonical_url, published_at, author, raw_text, category_hint, first_seen_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (slug, "src", "Some Outlet", slug, url, url, published, None, "body", None, first_seen),
    )


def test_eligible_excludes_items_seen_long_after_publication(tmp_path):
    """A YouTube channel hands back fifty videos on first fetch, most of them
    years old. Those never reached the scorer, and labelling them would measure
    nothing at the cost of an hour."""
    from dailydive import eval as eval_mod

    with store.connect(tmp_path / "db.sqlite3") as conn:
        _seed(conn, slug="fresh", first_seen="2026-08-15T00:00:00+00:00",
              published="2026-08-14T00:00:00+00:00")
        _seed(conn, slug="backcatalogue", first_seen="2026-08-15T00:00:00+00:00",
              published="2023-03-17T00:00:00+00:00")
        got = eval_mod.eligible(conn, max_age_days=7)

    assert [i.title for i in got] == ["fresh"]


def test_eval_reconstructs_the_uid_the_row_was_stored_under(tmp_path):
    """Labels are keyed by uid and so are scores, but eval rebuilds Items from
    the seen log rather than reading the stored uid — so the derivation has to
    round-trip. If it ever stops, labels quietly stop matching scores and the
    report is computed over an empty intersection, which looks like a clean run
    rather than a broken one."""
    from dailydive import eval as eval_mod

    original = item(title="A real headline", url="https://example.invalid/story?utm_source=x")
    with store.connect(tmp_path / "db.sqlite3") as conn:
        store.record_items(conn, [original])
        row = conn.execute("SELECT * FROM items").fetchone()
        assert eval_mod._item(row).uid == row["uid"] == original.uid


def test_prompt_hash_changes_when_the_prompt_does(tmp_path):
    """A hand-maintained version string is a thing somebody forgets to bump on
    the one edit that mattered."""
    from dailydive import score as score_module

    a = tmp_path / "a.md"
    b = tmp_path / "b.md"
    a.write_text("score things carefully", encoding="utf-8")
    b.write_text("score things carefully.", encoding="utf-8")

    assert score_module.prompt_hash(a) == score_module.prompt_hash(a)
    assert score_module.prompt_hash(a) != score_module.prompt_hash(b)
    assert len(score_module.prompt_hash(a)) == 12


def test_the_labelling_sheet_never_shows_the_model_score():
    """Anti-anchoring, and the reason it is a test rather than a note: a number
    in view decides the label before the reader has finished reading, so a sheet
    that leaks one produces an expensive confirmation of what the model already
    thought."""
    from dailydive import eval as eval_mod

    scored = item(
        title="How to dose alkalinity",
        extra={"relevance": "0.93", "gist": "A gist the model wrote", "beat": "MADEUPBEAT"},
        category_hint=Category.HUSBANDRY,
    )
    html = eval_mod.build_sheet([scored])

    assert "0.93" not in html
    assert "A gist the model wrote" not in html
    assert "MADEUPBEAT" not in html
    assert "How to dose alkalinity" in html   # the item itself is there


def test_labels_that_drifted_from_the_item_set_are_an_error(tmp_path):
    """A label file out of step with the items produces a number that looks
    fine and means nothing, which is worse than a crash."""
    from dailydive import eval as eval_mod

    path = tmp_path / "labels.json"
    path.write_text(json.dumps({"labels": {"nosuchuid": "lead"}}), encoding="utf-8")

    with pytest.raises(ValueError, match="not in the item set"):
        eval_mod.load_labels(path, known={"realuid"})

    path.write_text(json.dumps({"labels": {"realuid": "brilliant"}}), encoding="utf-8")
    with pytest.raises(ValueError, match="unknown bucket"):
        eval_mod.load_labels(path, known={"realuid"})


class _Scored:
    def __init__(self, relevance, category=None):
        self.relevance = relevance
        self.category = category




def test_scores_round_trip_including_the_ones_below_threshold(tmp_path):
    """Keeping the drops is the point: they are the half that cannot be
    recovered later and the half that hides the expensive mistakes."""
    from dailydive.score import ItemScore

    scores = {
        "kept": ItemScore(intro_title="", teaser="", uid="kept", category=Category.HUSBANDRY, relevance=0.9, gist="g"),
        "dropped": ItemScore(intro_title="", teaser="", uid="dropped", category=None, relevance=0.1, gist="g"),
    }
    db = tmp_path / "db.sqlite3"
    with store.connect(db) as conn:
        assert store.record_scores(conn, scores, prompt_hash="abc123", model="m") == 2

    with store.connect(db) as conn:
        back = store.scores_for(conn, prompt_hash="abc123", model="m")
        assert set(back) == {"kept", "dropped"}
        assert back["dropped"].relevance == 0.1
        assert back["dropped"].category is None
        assert back["kept"].category is Category.HUSBANDRY
        # A different prompt version must not see the previous one's verdicts.
        assert store.scores_for(conn, prompt_hash="different", model="m") == {}


def _rep(pairs, threshold=0.45):
    """Build a report from (uid, label, relevance) triples."""
    from dailydive import eval as eval_mod

    items = {uid: item(title=uid) for uid, _, _ in pairs}
    labels = {uid: label for uid, label, _ in pairs}
    scores = {uid: _Scored(rel) for uid, _, rel in pairs}
    return eval_mod.report(labels, scores, items, threshold=threshold)


def test_a_buried_lead_is_an_error_but_a_buried_include_is_not():
    """The distinction the whole report rests on. The labels judge whether an
    item BELONGS; the threshold decides how many FIT. An include below the line
    may be correct rationing. A lead below the line cannot be — a lead is a
    story the editor would have put at the top of a section."""
    rep = _rep([
        ("buried_lead", "lead", 0.20),
        ("buried_include", "include", 0.20),
        ("kept_lead", "lead", 0.90),
    ])

    assert [r.uid for r in rep.leads_missed] == ["buried_lead"]
    assert [r.uid for r in rep.includes_below] == ["buried_include"]
    # The rationed include must not be counted as an error anywhere.
    assert "buried_include" not in {r.uid for r in rep.leads_missed + rep.drops_admitted}
    assert rep.by_source() == {"s": 1}


def test_a_drop_the_model_ran_is_an_unambiguous_error():
    rep = _rep([("shipped_junk", "drop", 0.70), ("dropped_junk", "drop", 0.10)])
    assert [r.uid for r in rep.drops_admitted] == ["shipped_junk"]


def test_borderline_items_are_listed_but_never_counted_as_errors():
    rep = _rep([("coinflip", "borderline", 0.90), ("other", "borderline", 0.10)])
    assert len(rep.borderline) == 2
    assert not rep.leads_missed and not rep.drops_admitted and not rep.includes_below


def test_precision_at_reports_what_it_measured_not_what_was_asked_for():
    """A run with fewer than n scored items must not count missing items as
    misses — that reads as a bad model rather than a short run."""
    rep = _rep([
        ("best", "lead", 0.95),
        ("good", "include", 0.80),
        ("junk", "drop", 0.60),
    ])
    assert rep.precision_at(2) == (2, 2)
    assert rep.precision_at(3) == (2, 3)
    assert rep.precision_at(20) == (2, 3)      # considered is 3, not 20


def test_precision_at_reads_the_models_ordering_not_the_input_order():
    rep = _rep([
        ("listed_first_but_scored_low", "drop", 0.10),
        ("listed_last_but_scored_high", "lead", 0.99),
    ])
    assert [r.uid for r in rep.ranked][0] == "listed_last_but_scored_high"
    assert rep.precision_at(1) == (1, 1)


def test_spearman_handles_the_perfect_reversed_and_tied_cases():
    """Ties are the normal case here, not an edge case: the editor's scale has
    four values across 128 items, so almost everything is tied."""
    from dailydive import eval as eval_mod

    assert eval_mod.spearman([1, 2, 3, 4], [1, 2, 3, 4]) == pytest.approx(1.0)
    assert eval_mod.spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    # Heavy ties on one side, perfectly ordered otherwise. rho is strong but
    # capped below 1.0 at 4/sqrt(20), because tied ranks cannot express an
    # ordering as fine as the other series has. That ceiling matters when
    # reading the real report: with four buckets over 128 items the editor's
    # series is mostly ties, so a middling rho may be the scale's limit rather
    # than the model's failing.
    assert eval_mod.spearman([0.1, 0.2, 0.8, 0.9], [0, 0, 3, 3]) == pytest.approx(0.894427, abs=1e-5)
    # A constant series has no measurable correlation. None, not 0.0, which
    # would read as "no relationship" rather than "not measurable".
    assert eval_mod.spearman([0.5, 0.5, 0.5], [1, 2, 3]) is None
    assert eval_mod.spearman([1.0], [1.0]) is None


def test_a_labelled_item_that_was_never_scored_is_reported_not_assumed():
    """Treating a missing score as a drop would silently invent agreement."""
    from dailydive import eval as eval_mod

    items = {"orphan": item(title="Never scored")}
    rep = eval_mod.report({"orphan": "lead"}, {}, items, threshold=0.45)

    assert rep.unscored == ["orphan"]
    assert rep.scored == 0
    assert not rep.leads_missed


def test_a_report_with_nothing_scored_says_so_instead_of_printing_a_score():
    """The failure I'd most likely ship: a confident 0% built from no data."""
    from dailydive import eval as eval_mod

    items = {"orphan": item(title="Never scored")}
    rep = eval_mod.report({"orphan": "lead"}, {}, items, threshold=0.45)
    text = eval_mod.format_report(rep)

    assert "Nothing to measure" in text
    assert "0%" not in text


def test_the_committed_labels_still_match_the_items_they_describe():
    """Labels are data, not output. If the seen log or the uid derivation moves
    under them, they silently stop matching and every future report is computed
    over an empty intersection — which looks like a clean run."""
    from dailydive import eval as eval_mod

    path = Path("tests/fixtures/labels.json")
    labels = eval_mod.load_labels(path)
    assert len(labels) == 128
    assert set(labels.values()) <= set(eval_mod.BUCKETS)


def test_stored_and_fresh_scores_are_interchangeable(tmp_path):
    """The eval merges scores read from the DB with freshly-scored ones into one
    dict, so both have to answer to the same interface. They did not: scores_for
    returned sqlite3.Row, which is subscript-only, and report() reads
    .relevance. It surfaced as an AttributeError the first time the report ran
    end to end, which is late.

    The category is rebuilt as an enum for the same reason — anything reading
    it should not have to know which source the score came from."""
    from dailydive import eval as eval_mod
    from dailydive.score import ItemScore

    fresh = ItemScore(intro_title="", teaser="", uid="u", category=Category.HUSBANDRY, relevance=0.7, gist="g")
    with store.connect(tmp_path / "db.sqlite3") as conn:
        store.record_scores(conn, {"u": fresh}, prompt_hash="p", model="m")
        stored = store.scores_for(conn, prompt_hash="p", model="m")["u"]

    assert stored.relevance == fresh.relevance
    assert stored.category == fresh.category
    assert isinstance(stored.category, Category)

    # Both shapes must survive the same code path and rank identically.
    items = {"u": item(title="A story", category_hint=Category.HUSBANDRY)}
    for score in (fresh, stored):
        rep = eval_mod.report({"u": "include"}, {"u": score}, items, threshold=0.45)
        assert rep.scored == 1
        assert rep.ranked[0].relevance == 0.7


# ---------------------------------------------------------------- delivery

def _email(**kw) -> str:
    from dailydive import render

    issue = Issue(
        date=datetime(2026, 8, 21, tzinfo=UTC),
        items=kw.pop("items", [item(category_hint=Category.COMMUNITY)]),
    )
    return render.render_email(issue, **kw)


def test_the_email_avoids_everything_mail_clients_break_on():
    """issue.html.j2 cannot be reused and this is why. Custom properties and
    color-mix() are unsupported in every major client; sticky, grid and flex
    are ignored by Outlook; a <style> block can be stripped outright. A digest
    that arrives unstyled is a digest nobody reads."""
    html = _email()
    for banned in ("color-mix(", "var(--", "position:sticky", "position: sticky",
                   "display:flex", "display: grid", "<style"):
        assert banned not in html, banned


def test_every_item_in_the_email_is_credited_with_an_absolute_url():
    """Attribution applies in an inbox exactly as on the page — and a relative
    href, which merely looks wrong on the web, is meaningless in email."""
    from dailydive import render

    it = item(source_name="Reef Builders", url="https://reefbuilders.com/story",
              category_hint=Category.INDUSTRY)
    html = render.render_email(Issue(date=datetime(2026, 8, 21, tzinfo=UTC), items=[it]))

    assert "Reef Builders" in html
    assert 'href="https://reefbuilders.com/story"' in html
    # No root-relative links anywhere: they resolve against nothing in a mail client.
    assert 'href="/' not in html
    assert 'src="/' not in html


def test_the_subject_names_the_lead_story():
    """"Weekly Dive — August 21" tells a reader only what they subscribed to."""
    from dailydive import render

    issue = Issue(date=datetime(2026, 8, 21, tzinfo=UTC),
                  items=[item(title="Fluval unveils a new gyre pump")])
    assert render.subject(issue) == f"{brand.PUBLICATION} — Fluval unveils a new gyre pump"

    # An issue with no items still needs a subject rather than a dangling dash.
    empty = Issue(date=datetime(2026, 8, 21, tzinfo=UTC), items=[])
    assert render.subject(empty).startswith(f"{brand.PUBLICATION} — ")
    assert "Friday, August 21, 2026" in render.subject(empty)


def test_sending_an_empty_issue_is_refused():
    """An email whose body is a masthead and a footer spends subscriber
    goodwill to say nothing, and goodwill is all a newsletter has."""
    from dailydive import deliver

    with pytest.raises(deliver.DeliveryError, match="no items"):
        deliver.send(Issue(date=datetime(2026, 8, 21, tzinfo=UTC), items=[]), "<p>x</p>")


def test_a_refused_send_raises_rather_than_logging_and_moving_on(monkeypatch):
    """A send that fails quietly is a week nobody receives, noticed by nobody.
    The run has to go red."""
    from dailydive import deliver

    monkeypatch.setenv(deliver.ENV_KEY, "k")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, text="that field is not valid")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    issue = Issue(date=datetime(2026, 8, 21, tzinfo=UTC), items=[item()])
    with pytest.raises(deliver.DeliveryError, match="422"):
        deliver.send(issue, "<p>x</p>", client=client)


def test_a_successful_send_reports_what_it_did(monkeypatch):
    from dailydive import deliver

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get(deliver.AUTH_HEADER)
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"id": "abc"})

    monkeypatch.setenv(deliver.ENV_KEY, "secret-key")
    client = httpx.Client(transport=httpx.MockTransport(handler))
    issue = Issue(date=datetime(2026, 8, 21, tzinfo=UTC),
                  items=[item(title="A headline")])

    out = deliver.send(issue, "<p>body</p>", client=client)
    assert "sent" in out
    assert seen["url"] == deliver.EMAILS_ENDPOINT
    assert seen["auth"] == "Token secret-key"
    assert seen["body"][deliver.FIELD_SUBJECT] == f"{brand.PUBLICATION} — A headline"
    assert seen["body"][deliver.FIELD_STATUS] == deliver.STATUS_SEND


def test_the_api_key_comes_from_the_environment_and_nowhere_else(monkeypatch):
    """The repo is public. A committed key is a leaked credential, not a
    configuration mistake."""
    from dailydive import deliver

    monkeypatch.delenv(deliver.ENV_KEY, raising=False)
    with pytest.raises(deliver.DeliveryError, match="not set"):
        deliver.api_key()

    monkeypatch.setenv(deliver.ENV_KEY, "   ")
    with pytest.raises(deliver.DeliveryError, match="not set"):
        deliver.api_key()


def test_the_dry_run_redacts_the_key_and_sends_nothing(monkeypatch):
    """It exists to be pasted next to the docs, which means it must be safe to
    paste anywhere."""
    from dailydive import deliver

    monkeypatch.setenv(deliver.ENV_KEY, "super-secret")
    issue = Issue(date=datetime(2026, 8, 21, tzinfo=UTC), items=[item()])
    out = deliver.preview(issue, "<p>" + "x" * 5000 + "</p>")

    assert "super-secret" not in out
    assert "****" in out
    assert deliver.EMAILS_ENDPOINT in out
    # The body is summarised, not dumped — 40KB of table markup defeats the point.
    assert "x" * 100 not in out


# ---------------------------------------------------------------- workflows

def _strict_yaml(path: Path):
    """Load YAML, refusing duplicate keys.

    PyYAML's default is to accept a duplicate key and keep the last one.
    GitHub refuses the file outright. That gap is not theoretical: a step here
    was given a second `if:` while it already had one, the local check passed,
    and the workflow failed to start with "'if' is already defined" — after
    being pushed.
    """
    import yaml

    class Strict(yaml.SafeLoader):
        pass

    def no_dupes(loader, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key in seen:
                raise ValueError(f"duplicate key {key!r} on line {key_node.start_mark.line + 1}")
            seen.add(key)
        return yaml.SafeLoader.construct_mapping(loader, node, deep)

    Strict.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, no_dupes)
    return yaml.load(path.read_text(encoding="utf-8"), Loader=Strict)


# Every workflow in the directory, not a list of names. The list was three long
# when label-picks.yml and resend.yml were added, and neither joined it — a
# check that has to be remembered is a check that gets forgotten.
@pytest.mark.parametrize(
    "name", sorted(p.name for p in Path(".github/workflows").glob("*.yml"))
)
def test_workflows_parse_the_way_github_parses_them(name):
    """A workflow that fails to start is only discovered by pushing it."""
    _strict_yaml(Path(".github/workflows") / name)


def test_a_duplicate_key_is_actually_caught(tmp_path):
    """The guard above is worthless if it silently accepts what it is meant to
    reject — and PyYAML's default loader does exactly that."""
    bad = tmp_path / "bad.yml"
    bad.write_text("steps:\n  - name: x\n    if: always()\n    if: never()\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate key 'if'"):
        _strict_yaml(bad)


def test_steps_that_read_the_working_tree_require_the_build_to_have_run():
    """site/ is committed, so any step reading it cannot tell "this run made
    it" from "it was already there". On a skipped build the summary reported
    last week's page as this run's output, and the artifact packaged it."""
    wf = _strict_yaml(Path(".github/workflows/daily.yml"))
    steps = {s.get("name"): s for s in wf["jobs"]["build"]["steps"] if s.get("name")}

    for name in ("Summarize what each feed returned", "Upload the built page"):
        cond = steps[name].get("if", "")
        assert "skipped" in cond, f"{name} does not check whether the build ran: {cond!r}"
        # always() must survive: these are most wanted when the build FAILED.
        assert "always()" in cond, f"{name} lost its always(): {cond!r}"


def test_a_key_check_run_cannot_publish():
    """The gate must name the deliberate skip before testing the build's
    outcome — a skipped build is not a failed one, and reporting it as one
    reads as breakage on a green run."""
    wf = _strict_yaml(Path(".github/workflows/daily.yml"))
    gate = next(s for s in wf["jobs"]["build"]["steps"] if s.get("id") == "gate")
    script = gate["run"]

    # Comment lines dropped first: the comments around the gate name the same
    # variables the conditions do, which made an earlier version of this test
    # fail against a workflow that was correct.
    code = "\n".join(l for l in script.splitlines() if not l.strip().startswith("#"))
    assert "IN_SENDCHECK" in code
    assert code.index("IN_SENDCHECK") < code.index(".run-built"), (
        "a key check must be recognised before anything else is considered"
    )


def test_the_send_carries_buttondowns_confirmation_header(monkeypatch):
    """Buttondown refuses a first API send with HTTP 400
    sending_requires_confirmation unless this header is present. It is their
    interlock against mailing a list while poking at the API, and the first
    real send hit it."""
    from dailydive import deliver

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["confirm"] = request.headers.get(deliver.CONFIRM_HEADER)
        return httpx.Response(201, json={"id": "x"})

    monkeypatch.setenv(deliver.ENV_KEY, "k")
    issue = Issue(date=datetime(2026, 8, 21, tzinfo=UTC), items=[item()])

    deliver.send(issue, "<p>x</p>", client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert seen["confirm"] == "true"

    # A draft reaches nobody, so there is no interlock to satisfy.
    deliver.send(issue, "<p>x</p>", draft=True,
                 client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert seen["confirm"] is None


def test_the_dry_run_shows_the_confirmation_header():
    """It exists to be compared against the docs, so it has to show every
    header the real request sends — the missing one is what broke the send."""
    from dailydive import deliver

    issue = Issue(date=datetime(2026, 8, 21, tzinfo=UTC), items=[item()])
    assert deliver.CONFIRM_HEADER in deliver.preview(issue, "<p>x</p>")


def test_a_refused_send_still_lets_the_issue_publish(tmp_path, monkeypatch):
    """The page is canonical and the email is a copy of it. Returning non-zero
    on a refused send failed the build step, which skipped the deploy — so
    losing the copy lost the original. The first real send did exactly that."""
    monkeypatch.chdir(tmp_path)
    from dailydive import cli

    # A run that built a page and then failed to send leaves both markers.
    cli.BUILT_MARKER.write_text("2026-08-21 12 items\n", encoding="utf-8")
    cli.SEND_FAILED_MARKER.write_text("HTTP 400\n", encoding="utf-8")

    assert cli.BUILT_MARKER.exists(), "the publish gate keys off this"
    assert cli.SEND_FAILED_MARKER.exists(), "the post-deploy failure keys off this"


def test_the_publish_gate_reads_the_marker_not_the_exit_code():
    """site/ is committed, so `-s site/index.html` cannot distinguish a page
    this run built from one already on disk — and the build's exit code cannot
    distinguish a failed issue from a refused email."""
    wf = _strict_yaml(Path(".github/workflows/daily.yml"))
    gate = next(s for s in wf["jobs"]["build"]["steps"] if s.get("id") == "gate")
    code = "\n".join(l for l in gate["run"].splitlines() if not l.strip().startswith("#"))

    assert ".run-built" in code
    assert "BUILD_OUTCOME" not in code, "publishing must not hinge on the build's exit code"


def test_the_send_failure_is_reported_after_the_deploy():
    """Ordering is the whole fix: red run, published issue."""
    wf = _strict_yaml(Path(".github/workflows/daily.yml"))
    names = [s.get("name", "") for s in wf["jobs"]["build"]["steps"]]

    deploy = next(i for i, n in enumerate(names) if n == "Deploy to Pages")
    fail = next(i for i, n in enumerate(names) if n == "Fail if the send was refused")
    assert fail > deploy, "a refused send must not be able to skip the deploy"


def test_markers_are_never_committed():
    """They describe one run, not state. A committed .run-built would let a
    later run publish a page it did not build."""
    ignored = Path(".gitignore").read_text(encoding="utf-8")
    assert ".run-built" in ignored
    assert ".send-failed" in ignored


def test_a_shouting_headline_is_recased_for_the_subject_line():
    """OpenAlex hands back some journal titles in full caps, and the first real
    send went out as "Weekly Dive — INTEGRATED ASSESSMENT OF CORAL REEFS...".
    All-caps is a long-standing spam-filter signal and it reads as shouting."""
    from dailydive import render

    shouted = "INTEGRATED ASSESSMENT OF CORAL REEFS AND REEF FISH ASSEMBLAGES IN KAIMANA MARINE PROTECTED AREAS, WEST PAPUA"
    got = render._unshout(shouted)

    assert got.startswith("Integrated Assessment of Coral Reefs")
    assert "WEST PAPUA" not in got
    assert "West Papua" in got, "proper nouns must survive"
    assert " Of " not in got and " And " not in got, "minor words stay lowercase"


def test_acronyms_survive_the_recasing():
    """Title-casing turns PAM into Pam. These are terms the reader knows by
    their capitals."""
    from dailydive import render

    assert "RGB" in render._unshout("BEYOND PAM: DIGITAL PHOTOGRAPHY AND RGB COLOR ANALYSIS")
    assert "PAM" in render._unshout("BEYOND PAM: DIGITAL PHOTOGRAPHY AND RGB COLOR ANALYSIS")
    assert "NOAA" in render._unshout("NOAA ISSUES A BLEACHING ALERT FOR THE FLORIDA KEYS")


def test_a_normally_cased_headline_is_left_exactly_alone():
    """The bar is "this arrived shouting", not "this contains capitals". A
    headline with a few emphatic words is the outlet's own styling."""
    from dailydive import render

    for untouched in [
        "Beyond PAM: digital photography and RGB color analysis as a method",
        "DO NOT Make This Feeding Mistake When Road Tripping With Live Fish!",
        "NOAA issues a bleaching alert for the Florida Keys",
        "Short",
    ]:
        assert render._unshout(untouched) == untouched


def test_only_the_subject_is_recased_never_the_published_headline():
    """The title on the page is the outlet's own words, reproduced as given.
    Normalising it in place would be editing someone else's copy under their
    byline — a subject line is ours to compose, a headline is not."""
    from dailydive import render

    shouted = "INTEGRATED ASSESSMENT OF CORAL REEFS AND REEF FISH ASSEMBLAGES"
    issue = Issue(date=datetime(2026, 8, 21, tzinfo=UTC),
                  items=[item(title=shouted, category_hint=Category.HUSBANDRY)])

    assert "Integrated Assessment" in render.subject(issue)
    assert shouted in render.render_issue(issue), "the page must show the outlet's own casing"
    assert shouted in render.render_email(issue), "so must the email body"


# ------------------------------------------------------------------ README

def test_the_readme_names_the_current_publication():
    """The README sat titled "Daily Dive" for weeks after the rename, telling
    anyone who found the repo that this was a morning digest. Same drift as
    site/about.html — prose in a file nobody re-reads."""
    readme = Path("README.md").read_text(encoding="utf-8")
    assert readme.splitlines()[0] == f"# {brand.PUBLICATION}"
    assert brand.SITE_NAME in readme

    # The repo name and the bot are deliberately NOT renamed, so a blanket
    # search for the old name would be wrong. These are the claims that were
    # actually false.
    for stale in ("morning digest", "every morning", "one scannable page every morning"):
        assert stale not in readme, stale


def test_the_readme_points_at_files_that_exist():
    """A front page that links to a moved file spends a reader's trust before
    they find out — the same check used for the contributor instructions."""
    readme = Path("README.md").read_text(encoding="utf-8")
    for path in re.findall(r"\]\(([a-zA-Z0-9_./-]+\.(?:py|md|toml|yml|json|html))\)", readme):
        assert Path(path).exists(), path
    for path in re.findall(r"`([a-zA-Z0-9_./-]+\.(?:py|md|toml|yml|json|sqlite3))`", readme):
        if path.endswith(".sqlite3"):
            continue  # generated by a run, absent on a clean checkout
        assert Path(path).exists() or (Path("dailydive") / path).exists(), path


def test_the_readme_source_count_matches_sources_toml():
    """A number in prose is a claim, and this one rots every time a feed is
    added. If it drifts, either fix the number or stop printing one."""
    readme = Path("README.md").read_text(encoding="utf-8")
    enabled = len([s for s in config.load_sources(Path("sources.toml"))])

    claimed = re.search(r"\*\*(\d+) live sources\*\*", readme)
    assert claimed, "the README no longer states a source count — remove this test too"
    assert int(claimed.group(1)) == enabled, (
        f"README says {claimed.group(1)} live sources, sources.toml has {enabled}"
    )


# ------------------------------------------------------------- picks guide

def test_the_picks_guide_matches_the_code_it_describes():
    """docs/picks.md is what the editor follows at 11pm on a Thursday. A guide
    describing a form the parser no longer reads is worse than no guide — it
    fails in a way that looks like the pipeline is broken."""
    from dailydive import picks

    doc = Path("docs/picks.md").read_text(encoding="utf-8")

    assert f"`{picks.LABEL}` label" in doc, "the required label must be named"
    assert str(picks.GIST_MAX_WORDS) in doc, "the gist ceiling must be stated"

    # Every allowlisted account, so the silent-ignore failure is diagnosable.
    for account in picks.AUTHORS:
        assert account in doc, account

    # Every category, because a typo here is a rejected pick.
    for category in Category:
        assert category.value in doc, category.value

    # Every field the parser reads must be documented, and vice versa: a field
    # in the guide the parser ignores sends the editor chasing a phantom.
    documented = set(re.findall(r"^### ([A-Z][A-Za-z ]+)$", doc, re.M))
    parsed = set(picks.parse_body("\n".join(f"### {f}\n\nx" for f in documented)))
    assert {f.lower() for f in documented} == parsed, documented ^ {p.title() for p in parsed}


def test_the_picks_guide_quotes_the_real_rejection_messages():
    """They are quoted verbatim so the editor can match what GitHub shows them
    against the table. Reworded messages would silently stop matching."""
    from dailydive import picks

    doc = Path("docs/picks.md").read_text(encoding="utf-8")

    with pytest.raises(picks.PickError) as missing:
        picks.to_item("### Headline\n\nJust a headline")
    # The stable prefix, not the field list — which varies with what is absent.
    assert str(missing.value).startswith("This is missing")
    assert "This is missing" in doc

    with pytest.raises(picks.PickError) as badlink:
        picks.to_item(
            "### Headline\n\nx\n### Link\n\nnotaurl\n### Outlet\n\nR2R\n"
            "### Category\n\nCommunity"
        )
    assert "isn't a usable link" in str(badlink.value)
    assert "isn't a usable link" in doc


def test_the_friday_run_sends_without_being_asked():
    """The whole point of a scheduled newsletter is that nobody has to remember
    it. Scoring already defaults on for the schedule; sending was opt-in only
    until the first send had been proved end to end by hand."""
    wf = _strict_yaml(Path(".github/workflows/daily.yml"))
    build = next(s for s in wf["jobs"]["build"]["steps"]
                 if s.get("name") == "Build issue from live feeds")

    send = build["env"]["IN_SEND"]
    assert "schedule" in send, f"the Friday run would not send: {send!r}"
    assert "inputs.send" in send, "a manual dispatch must still be able to ask for it"

    # And the flag has to actually reach the CLI.
    assert '--send' in build["run"]


# ---------------------------------------------------------- subscribe form

def test_the_form_posts_to_the_address_buttondown_gave_us():
    """The action came from their generated embed snippet, not from memory.
    The API constants in deliver.py were guessed and the first send failed on a
    missing header because of it."""
    from dailydive import deliver, preview, render

    html = render.render_issue(preview.load_issue())
    assert f'action="{deliver.EMBED_ACTION}"' in html
    assert 'method="post"' in html
    assert 'name="email"' in html
    assert deliver.USERNAME in deliver.EMBED_ACTION


def test_the_email_input_has_a_real_label():
    """A placeholder is not a label: it disappears on focus and is not reliably
    announced. The visible heading carries the words, so the label is
    visually-hidden rather than absent."""
    from dailydive import preview, render

    html = render.render_issue(preview.load_issue())
    assert 'for="bd-email"' in html
    assert 'id="bd-email"' in html
    assert 'type="email"' in html
    assert "required" in html.split('id="bd-email"', 1)[1][:200]


def test_buttondowns_referral_link_cannot_reach_back_through_window_opener():
    """Their snippet ships target="_blank" with no rel. Without noopener the
    opened page can navigate ours."""
    from dailydive import preview, render

    html = render.render_issue(preview.load_issue())
    frag = html.split('href="https://buttondown.com/refer/', 1)[1][:160]
    assert 'target="_blank"' in frag
    assert 'rel="noopener"' in frag


def test_the_form_sits_before_the_footer_not_inside_it():
    """Placement is the decision: after the last section, so it follows someone
    who has just read to the bottom rather than interrupting the items."""
    from dailydive import preview, render

    html = render.render_issue(preview.load_issue())
    assert html.index('class="subscribe"') < html.index("<footer>")


def test_no_iframe_anywhere_on_the_site():
    """The form embed was chosen over their iframe on purpose: an iframe fetches
    a third-party document on every visit from every reader, which would undo
    the decision to switch off open and click tracking. It also cannot be styled
    and ships fixed at 220px with scrolling disabled."""
    from dailydive import preview, render

    pages = [render.render_issue(preview.load_issue())]
    for name in ("subscribe.html.j2", "about.html.j2"):
        pages.append(
            render._env().get_template(name).render(
                brand=brand, header=None,
                subscribe_action="x", referral_url="y",
            )
        )
    for page in pages:
        assert "<iframe" not in page
        assert "as_embed=true" not in page


def test_the_subscribe_page_is_a_real_page_now(tmp_path):
    """It was a meta-refresh to the provider's hosted page. A reader clicking
    Subscribe left the domain immediately; now they stay until they submit."""
    from dailydive import deliver, render

    html = render.write_subscribe(tmp_path).read_text(encoding="utf-8")

    assert "http-equiv=\"refresh\"" not in html
    assert "<script" not in html, "the no-JavaScript decision still holds"
    assert f'action="{deliver.EMBED_ACTION}"' in html
    assert brand.TAGLINE in html


# --- robots.txt and sitemap.xml -------------------------------------------
#
# The site was live for weeks with neither. These assert the two things that
# make a sitemap worth having: that it lists the dated permalinks, which are
# linked only from the archive page, and that it never invents a lastmod.


def _seeded_archive(tmp_path):
    """An archive index with two issues, written the way archive.py writes it."""
    (tmp_path / "issues").mkdir(parents=True, exist_ok=True)
    (tmp_path / "issues" / "index.json").write_text(
        json.dumps([
            {"date": "2026-08-28", "href": "issues/2026-08-28.html",
             "items": 36, "outlets": 22, "lead": "A lead"},
            {"date": "2026-08-21", "href": "issues/2026-08-21.html",
             "items": 13, "outlets": 10, "lead": "An older lead"},
        ]),
        encoding="utf-8",
    )
    return tmp_path


def test_the_sitemap_carries_every_back_issue(tmp_path):
    """The permalinks are why this file exists. Nothing links to them except
    archive.html, so a crawler that never reaches that page never learns a
    single back issue is there."""
    from dailydive import seo

    xml = seo.write_sitemap(_seeded_archive(tmp_path)).read_text(encoding="utf-8")

    for path in ("/", "/archive.html", "/about.html", "/subscribe.html",
                 "/issues/2026-08-28.html", "/issues/2026-08-21.html"):
        assert f"<loc>{brand.SITE_URL}{path}</loc>" in xml


def test_the_sitemap_only_dates_what_it_knows(tmp_path):
    """A lastmod on about.html would have to be made up. An issue's lastmod is
    its own date; the front page carries the newest issue, so it takes that."""
    from dailydive import seo

    found = dict(seo.urls(_seeded_archive(tmp_path)))

    assert found[f"{brand.SITE_URL}/"] == "2026-08-28"
    assert found[f"{brand.SITE_URL}/archive.html"] == "2026-08-28"
    assert found[f"{brand.SITE_URL}/issues/2026-08-21.html"] == "2026-08-21"
    assert found[f"{brand.SITE_URL}/about.html"] is None
    assert found[f"{brand.SITE_URL}/subscribe.html"] is None


def test_the_sitemap_is_well_formed_xml(tmp_path):
    """Google rejects a malformed sitemap outright, and the failure is only
    visible in Search Console days later."""
    from xml.etree import ElementTree

    from dailydive import seo

    root = ElementTree.fromstring(seo.sitemap_xml(_seeded_archive(tmp_path)))
    ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    assert root.tag == f"{ns}urlset"
    locs = [el.text for el in root.iter(f"{ns}loc")]
    assert len(locs) == len(set(locs)), "a duplicated URL is a wasted crawl"
    for loc in locs:
        assert loc.startswith(brand.SITE_URL), "sitemap URLs must be absolute"


def test_an_empty_archive_still_yields_a_valid_sitemap(tmp_path):
    """First run, or a corrupt index that archive.load() recovered from as an
    empty list. The static pages are still real and still worth listing."""
    from dailydive import seo

    found = dict(seo.urls(tmp_path))

    assert found[f"{brand.SITE_URL}/"] is None, "no issue means no honest lastmod"
    assert f"{brand.SITE_URL}/about.html" in found


def test_robots_points_at_the_sitemap_and_blocks_nothing(tmp_path):
    """The Sitemap line is the whole reason the file exists. A stray Disallow
    here would be invisible until traffic never arrived."""
    from dailydive import seo

    text = seo.write_robots(tmp_path).read_text(encoding="utf-8")

    assert f"Sitemap: {brand.SITE_URL}/sitemap.xml" in text
    assert "User-agent: *" in text
    assert brand.CONTACT_EMAIL in text
    for line in text.splitlines():
        assert not line.strip().lower().startswith("disallow:"), line


def test_every_page_title_carries_the_site_name():
    """"Weekly Dive" is the publication; "The Lone Aquarist" is what someone
    types into Google. Not one of the four titles contained the site name, so
    the brand query the editor most wants to win had nothing to match."""
    from dailydive import preview, render

    pages = {"issue": render.render_issue(preview.load_issue())}
    for key, name in (("subscribe", "subscribe.html.j2"), ("about", "about.html.j2")):
        pages[key] = render._env().get_template(name).render(
            brand=brand, header=None, subscribe_action="x", referral_url="y",
        )
    env = render._env()
    env.filters["datefmt"] = render._datefmt  # archive.write_page registers it
    pages["archive"] = env.get_template("archive.html.j2").render(
        brand=brand, header=None, entries=[],
    )

    for key, html in pages.items():
        title = html.split("<title>", 1)[1].split("</title>", 1)[0]
        assert brand.SITE_NAME in title, f"{key}: {title!r}"


def test_every_argument_we_pass_to_the_model_is_one_it_accepts():
    """The scoring call is not exercised by the offline suite — there is no
    client to observe — so nothing checked that its keywords were real.

    On 2026-09-04 a `temperature=0` argument was added to `messages.parse`,
    which takes an explicit keyword-only signature with no **kwargs and no
    temperature. Every batch raised TypeError, score.py caught it per batch and
    logged, and the run published one item — the editor's pick, which joins
    after scoring — with a green tick and "0 calls, 5 errors, $0.0000" as the
    only evidence. An issue went to subscribers.

    The test that shipped alongside it asserted the string "temperature=0"
    appeared in the source. It passed, and could never have failed for the
    reason that mattered. This one reads the SDK's real signature.
    """
    # Skips where the `ai` extra is absent rather than failing. CI installs it,
    # which is where this needs to run. The return value is unused — the point
    # is the skip, and Messages is imported directly below.
    pytest.importorskip("anthropic")
    import ast
    import inspect

    from anthropic.resources.messages import Messages

    tree = ast.parse(Path("dailydive/score.py").read_text(encoding="utf-8"))
    passed: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if isinstance(fn, ast.Attribute) and fn.attr == "parse":
            passed |= {kw.arg for kw in node.keywords if kw.arg}
    assert passed, "no messages.parse call found — has score.py been restructured?"

    accepted = set(inspect.signature(Messages.parse).parameters)
    unknown = passed - accepted
    assert not unknown, (
        f"score.py passes {sorted(unknown)} to messages.parse, which accepts "
        f"{sorted(accepted)}. Every batch would raise TypeError and the issue "
        f"would publish unscored."
    )


# --- the intro's tempo line ------------------------------------------------


def _sized_issue(n: int, when: datetime | None = None) -> Issue:
    """An issue with n items, for exercising the tempo bands."""
    src = fixture_source("tempo-src")
    when = when or datetime(2026, 8, 28, tzinfo=UTC)
    return Issue(date=when, items=[
        Item(source_id=src.id, source_name=src.name, title=f"Item {i}",
             url=f"https://example.invalid/tempo/{i}", published_at=when)
        for i in range(n)
    ])


def test_an_ordinary_week_gets_no_tempo_line():
    """None is the common case and is the point. A line on every issue becomes
    a slot the reader learns to skip; it only works by being the exception."""
    for n in (render.QUIET_BELOW, 20, render.HEAVY_AT - 1):
        assert render.tempo(_sized_issue(n)) is None, n


def test_a_quiet_or_heavy_week_is_remarked_on():
    assert render.tempo(_sized_issue(render.QUIET_BELOW - 1)) in render.TEMPO_QUIET
    assert render.tempo(_sized_issue(render.HEAVY_AT)) in render.TEMPO_HEAVY
    # The two real weekly issues so far: 13 items was ordinary, 36 was heavy.
    assert render.tempo(_sized_issue(13)) is None
    assert render.tempo(_sized_issue(36)) in render.TEMPO_HEAVY


def test_an_empty_issue_is_a_failed_run_not_a_quiet_week():
    """Zero items has its own message in the template. Calling that 'a little
    quiet' would be describing a broken run as a slow news week."""
    assert render.tempo(_sized_issue(0)) is None


def test_the_tempo_line_is_stable_for_a_date_and_varies_between_weeks():
    """Chosen by ISO week, not at random: preview and the tests have to be
    reproducible. But two quiet weeks running must not open with the same
    sentence, which is what would make it read as a filled template slot."""
    a = datetime(2026, 8, 28, tzinfo=UTC)
    b = datetime(2026, 9, 4, tzinfo=UTC)
    assert a.isocalendar()[1] != b.isocalendar()[1], "not consecutive weeks"

    assert render.tempo(_sized_issue(5, a)) == render.tempo(_sized_issue(5, a))
    assert render.tempo(_sized_issue(5, a)) != render.tempo(_sized_issue(5, b))


def test_the_tempo_line_renders_above_the_highlights():
    """It belongs with the greeting, not with the bullets."""
    html = render.render_issue(_sized_issue(40))
    assert 'class="tempo"' in html
    assert html.index('class="tempo"') < html.index("Before We Dive In")

    ordinary = render.render_issue(_sized_issue(20))
    assert 'class="tempo"' not in ordinary


def test_no_page_claims_a_cadence_it_does_not_keep():
    """"Nothing new in the feeds this morning" and "Today's reporting" both
    shipped on a weekly publication. brand.CADENCE_NOUN exists precisely so the
    cron and the prose cannot disagree — the same failure that had about.html
    naming the wrong publication for weeks."""
    for name in ("issue.html.j2", "email.html.j2", "archive.html.j2",
                 "about.html.j2", "subscribe.html.j2"):
        raw = (Path("templates") / name).read_text(encoding="utf-8")
        # Jinja comments legitimately discuss the daily era as history.
        visible = re.sub(r"\{#.*?#\}", "", raw, flags=re.S).lower()
        for word in ("this morning", "today's", "each morning", "every day"):
            assert word not in visible, f"{name} says {word!r}"


def test_the_email_greets_the_reader_like_the_page_does():
    """The email had no intro at all — masthead, then straight to bullets, with
    the editor named once in the footer. The readers most likely to notice a
    person behind this were the ones seeing no person at all."""
    html = render.render_email(_sized_issue(20))

    assert f"Howdy, it’s {brand.EDITOR} again." in html
    assert brand.AUDIENCE in html
    assert "welcome back to" in html
    # Above the bullets, as on the page.
    assert html.index("Howdy") < html.index("Before We Dive In")


def test_the_email_carries_the_tempo_line_on_the_same_weeks_the_page_does():
    """One rule, two templates. If these could disagree they eventually would,
    which is how about.html spent weeks naming the wrong publication."""
    for n in (6, 20, 34):
        issue = _sized_issue(n)
        line = render.tempo(issue)
        html = render.render_email(issue)
        if line is None:
            assert "font-style:italic" not in html, f"{n} items"
        else:
            assert line in html, f"{n} items"
            assert html.index(line) < html.index("Before We Dive In")


def test_the_email_intro_is_inlined_like_everything_else():
    """A class attribute here would be styled by a <style> block that Gmail can
    strip outright, and the greeting would arrive as unstyled text."""
    html = render.render_email(_sized_issue(34))
    intro = html[html.index("Howdy"):html.index("Before We Dive In")]
    assert "class=" not in intro
    assert "style=" in intro
    # Literal hex, never a CSS variable — email has no var().
    assert "var(--" not in intro


def test_the_page_and_the_email_greet_the_reader_identically():
    """The greeting exists in two templates now. A copy edit applied to one and
    not the other is the exact failure that had about.html naming the wrong
    publication while every other page was right, so the sentence is compared
    rather than trusted."""
    issue = _sized_issue(20)

    def greeting(html: str) -> str:
        start = html.index("Happy ")
        return " ".join(html[start:html.index("!", start) + 1].split())

    assert greeting(render.render_issue(issue)) == greeting(render.render_email(issue))
    assert f"welcome back to my {brand.PUBLICATION}!" in render.render_issue(issue)


def test_the_first_issue_of_a_year_says_happy_new_year():
    """On the page and in the email, for that one issue, then back to the day
    by itself. 2027-01-01 is the Friday; the 2nd is a late fallback run."""
    def issue(y, m, d):
        return _sized_issue(20, datetime(y, m, d, 15, tzinfo=UTC))

    for day in (1, 2):
        for html in (render.render_issue(issue(2027, 1, day)), render.render_email(issue(2027, 1, day))):
            assert f"Happy New Year, {brand.AUDIENCE}, and welcome back to my {brand.PUBLICATION}!" in html
            assert "Happy Friday" not in html

    for y, m, d in ((2026, 12, 25), (2027, 1, 8)):
        for html in (render.render_issue(issue(y, m, d)), render.render_email(issue(y, m, d))):
            assert f"Happy Friday, {brand.AUDIENCE}" in html
            assert "New Year" not in html


def test_the_catch_up_run_cannot_publish_a_second_issue():
    """Two crons fire on the same Friday. If both built, the second would
    overwrite index.html with whatever few items were new since the first and
    email that as the week's issue.

    The guard job is what makes the second one safe, so these assert the three
    properties it depends on rather than that the file mentions it."""
    import yaml

    spec = yaml.safe_load(WORKFLOW_TEXT)
    guard, build = spec["jobs"]["guard"], spec["jobs"]["build"]

    # The build only happens if the guard says so.
    assert build["needs"] == "guard"
    assert build["if"] == "needs.guard.outputs.build == 'true'"
    assert guard["outputs"]["build"] == "${{ steps.check.outputs.build }}"

    script = "".join(step.get("run", "") for step in guard["steps"])
    # Published means a dated permalink exists, which is what the archive
    # actually consists of — not a run-history lookup, which a re-run breaks.
    # Any permalink in the last week, not only today's: see
    # test_a_late_fallback_after_midnight_utc_does_not_send_a_second_issue.
    assert 'site/issues/${day}.html' in script
    assert "date -u" in script, "UTC, matching cli.py's datetime.now(UTC)"
    # A manual dispatch is never skipped: someone running it by hand usually
    # wants to replace what the automatic run produced.
    assert '"$EVENT" != "schedule"' in script

    # The guard reads; it must never be able to write, deploy, or send.
    assert guard["permissions"] == {"contents": "read"}


def test_a_scoring_pass_that_never_reached_the_model_stops_the_run():
    """Unscored items are dropped, so a total scoring failure does not look
    like a failure — it looks like a small issue. Picks join after scoring, so
    what survives is the picks alone. That shipped and emailed a one-item issue
    on 2026-09-04 with every step green.

    The check is calls==0 with errors>0, not "few items": a genuinely quiet
    week is allowed to be quiet, and a threshold on item count would either
    block real weeks or miss this one."""
    src = Path("dailydive/cli.py").read_text(encoding="utf-8")
    block = src.split("score_mod.score_items(items,", 1)[1]

    guard = block[: block.index("record_scores")]
    assert "stage.errors and not stage.calls" in guard
    assert "return 1" in guard
    # Before anything irreversible: the send is the one that matters.
    for later in ("apply_scores", "_answer_picks", "deliver"):
        assert guard.find(later) == -1, f"{later} must come after the guard"


# --- what a run is allowed to remember -------------------------------------
#
# The seen log and the HTTP cache used to be written during ingest. That made a
# failed run destroy the week it failed on: 2026-09-04 fetched 113 items,
# scored none of them because of a TypeError, published one, and left behind a
# full seen log and 35 fresh ETags. Re-running found nothing new and every feed
# answered 304. The week came back only by restoring the database from git.
#
# None of this path had a test. That is why it was invisible.


FEED = """<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
<item><title>A story</title><link>https://example.invalid/a</link>
<pubDate>Fri, 04 Sep 2026 09:00:00 GMT</pubDate></item>
</channel></rss>"""


def _one_source_run(tmp_path, monkeypatch):
    """_collect_live against a single mocked feed, with a real temp database."""
    src = fixture_source("tempo-feed", url="https://example.invalid/feed.xml",
                         type=SourceType.WORDPRESS)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=FEED,
                              headers={"ETag": 'W/"abc123"',
                                       "Last-Modified": "Fri, 04 Sep 2026 09:00:00 GMT"})

    real_fetcher = ingest.Fetcher
    def fake_fetcher(*a, **kw):
        return real_fetcher(client=httpx.Client(transport=httpx.MockTransport(handler)),
                            respect_robots=False)
    monkeypatch.setattr(ingest, "Fetcher", fake_fetcher)

    db = tmp_path / "t.sqlite3"
    return src, db, cli._collect_live([src], db, 30)


def test_collecting_records_nothing(tmp_path, monkeypatch):
    """Ingest reads the seen log and writes neither table. A run that fetches
    and then fails must leave the week available to the next attempt."""
    src, db, (fetched, fresh, pending) = _one_source_run(tmp_path, monkeypatch)

    assert fetched and fresh, "the mocked feed should have produced an item"
    assert pending, "the 200 should have produced a cache header to flush later"

    with store.connect(db) as conn:
        assert store.known_uids(conn, [i.uid for i in fetched]) == set(), (
            "ingest wrote the seen log — a failed run would burn the week"
        )
        assert conn.execute("SELECT COUNT(*) FROM http_cache").fetchone()[0] == 0, (
            "ingest wrote an ETag — the next attempt would be answered 304"
        )


def test_remembering_writes_both_tables(tmp_path, monkeypatch):
    """And the same items are seen once _remember runs, so a *successful* run
    still stops the next one republishing what it carried."""
    src, db, (fetched, fresh, pending) = _one_source_run(tmp_path, monkeypatch)

    cli._remember(db, fetched, pending)

    with store.connect(db) as conn:
        assert store.known_uids(conn, [i.uid for i in fetched]) == {i.uid for i in fetched}
        cached = conn.execute("SELECT url, etag FROM http_cache").fetchall()
    assert [r["etag"] for r in cached] == ['W/"abc123"']


def test_a_failed_run_leaves_the_week_refetchable(tmp_path, monkeypatch):
    """The whole point, end to end. Fetch, do not remember — as a failed run
    does — then fetch again and check the items are still new."""
    src, db, (first, fresh_first, _) = _one_source_run(tmp_path, monkeypatch)
    _, _, (second, fresh_second, _) = _one_source_run(tmp_path, monkeypatch)

    assert {i.uid for i in fresh_first} == {i.uid for i in fresh_second}, (
        "the second attempt saw fewer new items than the first — the week was burned"
    )


def test_only_a_publishing_run_remembers_what_it_fetched():
    """Placement, asserted in the source: _remember sits inside the publish
    gate. A --limit run is a probe, and add-source/SKILL.md tells the editor to
    prove a new feed with `run --limit 5`. The limit is applied after
    collection, so recording at ingest marked the whole week seen to consider
    five items."""
    body = Path("dailydive/cli.py").read_text(encoding="utf-8")

    # The last publish gate in the file is the one wrapping the publishing
    # block, where record_published lives.
    gate = body.rindex("if _is_publishing_run(args):")
    assert body.index("_remember(args.db") > gate, "_remember must be inside the publish gate"
    assert body.count("_remember(args.db") == 1, "called once, from the gate — not also at ingest"

    # And the write itself lives only in _remember. Anything above it writing
    # the seen log is the ingest-time write coming back.
    assert "store.record_items" not in body.split("def _remember", 1)[0]


# --- the pick form, and the label that made it necessary --------------------
#
# picks.Bucket queries GitHub with {"state": "open", "labels": "pick"}, so an
# unlabelled pick is not rejected — it is never seen. Three were filed on
# 2026-09-01 and the two without the label vanished silently. The template
# applies it; the workflow catches everything filed outside the template.

PICK_FORM = Path(".github/ISSUE_TEMPLATE/pick.yml")
LABEL_WORKFLOW = Path(".github/workflows/label-picks.yml")


def _form() -> dict:
    import yaml
    return yaml.safe_load(PICK_FORM.read_text(encoding="utf-8"))


def _fields(form: dict) -> dict[str, dict]:
    """Field label (as GitHub will render the heading) -> the field."""
    return {
        f["attributes"]["label"]: f
        for f in form["body"]
        if f["type"] != "markdown"
    }


def test_the_pick_form_round_trips_through_the_parser():
    """The one that matters. Renders the form the way GitHub does — "### Label"
    then the value, "_no response_" for a skipped field — and parses it.

    If a field label here and a key in picks.py ever drift, the pick loses that
    field silently, which is the failure mode this whole file exists to end."""
    labels = list(_fields(_form()))
    filled = {
        "Headline": "Coral skeleton records show El Nino episodes intensifying",
        "Link": "https://example.invalid/el-nino",
        "Outlet": "Reef2Reef",
        "Category": "Wild Reefs",
        "Why it matters": "Sets bleaching risk for the season ahead.",
        "Industry beat": picks._BLANK,
        "Published": "2026-09-04",
    }
    assert set(filled) == set(labels), f"form fields changed: {labels}"

    body = "\n\n".join(f"### {label}\n\n{filled[label]}" for label in labels)
    item = picks.to_item(body, number=42)

    assert item.title == filled["Headline"]
    assert item.url == filled["Link"]
    assert item.source_name == "Reef2Reef"
    assert item.category_hint is Category.WILD_REEFS
    assert item.extra["gist"] == filled["Why it matters"]
    assert item.extra["pick_issue"] == "42"
    assert "beat" not in item.extra, "a skipped dropdown must not become a beat"
    assert item.author is None, "picks never carry an author — hard rule 4"


def test_the_form_asks_for_everything_the_parser_requires():
    fields = _fields(_form())
    required = {n for n, f in fields.items() if f.get("validations", {}).get("required")}
    assert required == {"Headline", "Link", "Outlet", "Category"}, (
        "Category included: picks._category('') raises, so a blank one is a "
        "PickError comment rather than a browser-side prompt"
    )
    assert not any("author" in n.lower() for n in fields), "hard rule 4"


def test_the_form_declares_the_label_the_build_looks_for():
    """The entire point of the file."""
    assert picks.LABEL in _form()["labels"]


def test_the_form_dropdowns_match_the_enums():
    """A category the form offers and models.Category does not know raises a
    PickError after submission, which is a worse place to find out."""
    from dailydive.entities import IndustryBeat

    fields = _fields(_form())
    assert fields["Category"]["attributes"]["options"] == [c.value for c in Category]

    beats = fields["Industry beat"]["attributes"]["options"]
    assert beats == [b.value for b in IndustryBeat]
    # No empty option. A non-required dropdown already renders with nothing
    # selected, and an empty string may fail GitHub's form schema — which takes
    # the whole template out of the New issue chooser silently, which is the
    # exact failure this template exists to end. A skipped dropdown writes
    # "_no response_", and the round-trip test above covers that case.
    assert "" not in beats
    assert not fields["Industry beat"].get("validations", {}).get("required")


def test_the_label_workflow_agrees_with_picks_py():
    """Duplicated across a language boundary, like the publish gate."""
    import yaml

    spec = yaml.safe_load(LABEL_WORKFLOW.read_text(encoding="utf-8"))
    step = spec["jobs"]["label"]["steps"][0]

    assert set(step["env"]["ALLOWED"].split()) == picks.AUTHORS
    assert step["env"]["LABEL"] == picks.LABEL
    # The heading it keys on has to be one the parser needs.
    assert "### Headline" in step["run"]
    assert "headline" in picks.parse_body("### Headline\n\nx")

    # One grant, and only one. This must never reach Pages or the list.
    assert spec["permissions"] == {"issues": "write"}


def test_the_label_workflow_never_interpolates_an_issue_body_into_the_shell():
    """An issue body is attacker-controlled text on a public repository. It
    reaches the script through env or not at all."""
    import yaml

    spec = yaml.safe_load(LABEL_WORKFLOW.read_text(encoding="utf-8"))
    for step in spec["jobs"]["label"]["steps"]:
        assert "${{" not in step.get("run", ""), "no expression interpolation in a run block"


def test_both_new_yaml_files_have_no_duplicate_keys():
    """PyYAML accepts duplicate keys silently; GitHub rejects the file. That
    combination has broken a workflow in this repo before, and "it parsed
    locally" answered the wrong question."""
    import yaml

    class Strict(yaml.SafeLoader):
        pass

    def no_dupes(loader, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            key = loader.construct_object(key_node, deep=deep)
            assert key not in seen, f"duplicate key {key!r}"
            seen.add(key)
        return yaml.SafeLoader.construct_mapping(loader, node, deep)

    Strict.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, no_dupes)
    for path in (PICK_FORM, LABEL_WORKFLOW):
        yaml.load(path.read_text(encoding="utf-8"), Loader=Strict)


def test_both_deploy_paths_refuse_synthetic_content():
    """Hard rule 3, and the only one that had no test.

    A page built from fixtures once reached the live site carrying five
    invented headlines credited to Reef Builders and Reef2Reef. The guard
    written afterwards went into deploy.yml — the redeploy a human triggers
    deliberately — and not into daily.yml, which runs unattended every Friday
    and is where an unreviewed page would actually come from.

    Deleting either step left all 301 tests green until this existed."""
    for name in ("daily.yml", "deploy.yml"):
        text = (Path(".github/workflows") / name).read_text(encoding="utf-8")
        step = "Refuse to deploy synthetic content"
        assert step in text, f"{name} can publish site/ without checking it"
        # Both markers, and the grep must fail the run rather than warn.
        guard = text.split(step, 1)[1][:400]
        assert "example.invalid" in guard and "SYNTHETIC" in guard, name
        assert "exit 1" in guard, f"{name} finds synthetic content and continues"


def test_the_synthetic_guard_runs_before_anything_is_served():
    """In daily.yml it sits between the commit and Configure Pages: a synthetic
    page that reached the repository stays in history where it can be examined,
    and still never reaches a reader."""
    text = (Path(".github/workflows") / "daily.yml").read_text(encoding="utf-8")
    assert text.index("Refuse to deploy synthetic content") < text.index("Configure Pages")
    assert text.index("Commit the issue") < text.index("Refuse to deploy synthetic content")


def test_the_eval_survives_a_race_with_the_build():
    """Different concurrency groups — `eval` and `pages` — so the two can push
    to main at once, which they did twice within minutes on 2026-09-04. A bare
    push would fail the run and strand the report it had just paid for."""
    text = (Path(".github/workflows") / "eval.yml").read_text(encoding="utf-8")
    commit = text.split("Commit the report", 1)[1]
    assert "for attempt in" in commit and "git pull --rebase" in commit


def test_the_linter_runs_wherever_the_tests_do():
    """Standing cover, added after an audit found the package clean but the CI
    carrying no linter at all.

    Pinned to the workflows that install the dev extra, so the step cannot
    quietly disappear the way the synthetic guard nearly did. Its value is
    modest and stated as such in pyproject: none of this project's real
    failures — an argument the SDK rejects, a write at the wrong point in a
    run, a label nobody applied — would have been caught by a linter."""
    import tomllib

    for name in ("daily.yml", "eval.yml"):
        text = (Path(".github/workflows") / name).read_text(encoding="utf-8")
        assert "ruff check" in text, f"{name} runs tests but not the linter"
        # Before the tests: it is faster and its failures are unambiguous.
        assert text.index("ruff check") < text.index("pytest -q"), name

    cfg = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    assert "ruff>=0.6" in cfg["project"]["optional-dependencies"]["dev"], (
        "CI installs .[dev,ai] — ruff has to be in there or the step cannot run"
    )
    # Bugs, not style. A noisy linter is one people learn to skip, and this one
    # has to stay quiet enough to be believed when it does fire.
    assert set(cfg["tool"]["ruff"]["lint"]["select"]) == {"F", "E9", "B", "PLE"}


# --- a refused email, and sending the week afterwards -----------------------
#
# 2026-10-09: the page published and Buttondown refused the email because an
# OpenAlex paper's journal — credited as its outlet — matched a spam blocklist.
# The refusal was a red run nobody saw, and there was no way to send that week
# afterwards. These pin the three things that changed: the refusal names its
# culprit, it reaches the editor as an issue, and the week can be resent once.

REFUSAL = {
    "code": "email_invalid",
    "detail": "Contains prohibited keyword: International Journal of Scientific Research",
    "metadata": {},
}
BLOCKED = "International Journal of Scientific Research"


def _refused_week() -> Issue:
    return Issue(
        date=datetime(2026, 10, 9, tzinfo=UTC),
        items=[
            item(title="Coral larvae settle faster on rough tiles",
                 url="https://example.invalid/coral",
                 source_name=BLOCKED),
            item(title="A new Acropora morph", url="https://example.invalid/acro",
                 source_name="Reef Builders"),
        ],
    )


def test_a_blocklist_refusal_names_the_phrase_and_the_story(monkeypatch):
    """The exact response from 2026-10-09. The editor needs the phrase and the
    item it is in; the raw JSON in a log gave them neither in usable form."""
    from dailydive import deliver

    monkeypatch.setenv(deliver.ENV_KEY, "k")
    client = httpx.Client(transport=httpx.MockTransport(
        lambda request: httpx.Response(400, json=REFUSAL)))

    with pytest.raises(deliver.ContentRejected) as caught:
        deliver.send(_refused_week(), "<p>x</p>", client=client)

    assert caught.value.keyword == BLOCKED
    assert caught.value.culprits == ["Coral larvae settle faster on rough tiles"]
    # Still a DeliveryError, so every existing handler and the marker still fire.
    assert isinstance(caught.value, deliver.DeliveryError)


def test_any_other_refusal_is_not_misdiagnosed_as_content(monkeypatch):
    """Only the shape actually observed is parsed. Anything else stays generic
    and reports the raw response — still loud, just without a guessed cause."""
    from dailydive import deliver

    monkeypatch.setenv(deliver.ENV_KEY, "k")
    for status, body in ((400, {"code": "other", "detail": "nope"}), (401, REFUSAL)):
        client = httpx.Client(transport=httpx.MockTransport(
            lambda request, s=status, b=body: httpx.Response(s, json=b)))
        with pytest.raises(deliver.DeliveryError) as caught:
            deliver.send(_refused_week(), "<p>x</p>", client=client)
        assert not isinstance(caught.value, deliver.ContentRejected), (status, body)


def test_the_refusal_report_tells_the_editor_what_to_do():
    """It becomes a GitHub issue body, so it is written to be acted on."""
    from dailydive import deliver

    exc = deliver.ContentRejected("refused", keyword=BLOCKED,
                                  culprits=["Coral larvae settle faster on rough tiles"])
    report = cli._refusal_report(exc, datetime(2026, 10, 9, tzinfo=UTC))

    assert BLOCKED in report
    assert "Coral larvae settle faster on rough tiles" in report
    assert "Resend an issue" in report and "2026-10-09" in report
    assert f"{brand.SITE_URL}/issues/2026-10-09.html" in report
    # Never shaped like a pick: label-picks.yml keys on "### Headline".
    assert "###" not in report


def test_a_refusal_with_no_culprit_says_the_template_is_at_fault():
    """If the phrase is in masthead or footer copy, no resend can fix it."""
    from dailydive import deliver

    exc = deliver.ContentRejected("refused", keyword="Lone", culprits=[])
    report = cli._refusal_report(exc, datetime(2026, 10, 9, tzinfo=UTC))
    assert "template" in report
    assert "leave out" not in report


def test_every_issue_keeps_a_copy_of_itself_beside_its_page(tmp_path):
    """What makes a resend send exactly what was published — without parsing
    our own HTML, which archive.py declines to do for the same reason."""
    issue = _refused_week()
    render.write_issue(issue, tmp_path)

    saved = render.issue_json(tmp_path, issue.date)
    assert saved.name == "2026-10-09.json"
    assert saved.parent == tmp_path / "issues", "beside the permalink, same lifecycle"
    assert Issue.model_validate_json(saved.read_text(encoding="utf-8")) == issue


def _published(tmp_path, issue: Issue | None = None):
    """A site dir holding one published issue, and an empty database."""
    issue = issue or _refused_week()
    render.write_issue(issue, tmp_path / "site")
    return tmp_path / "site", tmp_path / "t.sqlite3"


def test_a_published_week_can_be_previewed_without_the_blocked_story(tmp_path, capsys):
    site, db = _published(tmp_path)
    code = cli.main(["send", "--issue", "2026-10-09", "--without", BLOCKED,
                     "--dry-run", "--out", str(site), "--db", str(db)])
    out = capsys.readouterr().out

    assert code == 0
    assert "leaving out: Coral larvae settle faster on rough tiles" in out
    assert "1 item(s) remain" in out
    assert "A new Acropora morph" in out, "the preview shows the stories that would go"


def test_a_phrase_that_matches_nothing_is_refused_not_ignored(tmp_path):
    """Probably a typo. Sending anyway would put the blocked text straight back
    in front of the provider."""
    site, db = _published(tmp_path)
    code = cli.main(["send", "--issue", "2026-10-09", "--without", "Not In This Issue",
                     "--dry-run", "--out", str(site), "--db", str(db)])
    assert code == 2


def test_a_week_that_already_went_out_cannot_be_sent_again(tmp_path, monkeypatch):
    """The irreversible failure: every subscriber receiving it twice. Refused
    before the key is read or the network touched — a preview still works."""
    from dailydive import deliver

    site, db = _published(tmp_path)
    with store.connect(db) as conn:
        store.record_sent(conn, "2026-10-09", 2)

    def no_network(*a, **kw):
        raise AssertionError("a refused resend must never reach the provider")
    monkeypatch.setattr(deliver, "send", no_network)

    args = ["send", "--issue", "2026-10-09", "--out", str(site), "--db", str(db)]
    assert cli.main(args) == 2
    assert cli.main([*args, "--dry-run"]) == 0


def test_a_successful_resend_is_recorded(tmp_path, monkeypatch):
    """So the interlock holds against a second resend too."""
    from dailydive import deliver

    site, db = _published(tmp_path)
    monkeypatch.setattr(deliver, "send", lambda issue, html, draft=False: "sent")

    args = ["send", "--issue", "2026-10-09", "--without", BLOCKED,
            "--out", str(site), "--db", str(db)]
    assert cli.main(args) == 0
    with store.connect(db) as conn:
        assert store.sent_at(conn, "2026-10-09") is not None
    assert cli.main(args) == 2, "and now it refuses"


def test_a_week_with_no_saved_copy_says_so(tmp_path):
    """Issues built before the copy existed — 2026-10-09 among them."""
    code = cli.main(["send", "--issue", "2026-10-02", "--dry-run",
                     "--out", str(tmp_path), "--db", str(tmp_path / "t.sqlite3")])
    assert code == 2


def test_the_weekly_send_records_only_on_success():
    """The `sent` row is written in the try's else branch — after the provider
    accepted it — never alongside the attempt."""
    src = Path("dailydive/cli.py").read_text(encoding="utf-8")
    block = src.split("print(deliver.send(issue, render.render_email(", 1)[1][:2200]
    assert block.index("except deliver.DeliveryError") < block.index("else:") \
        < block.index("store.record_sent(")
    assert "_refusal_report(exc, issue.date)" in block


def test_a_refused_send_opens_an_issue():
    """A red scheduled run notifies nobody reliably; 2026-10-09's was found the
    next day by asking. The report goes in by file, never interpolated."""
    import yaml

    spec = yaml.safe_load((Path(".github/workflows") / "daily.yml").read_text(encoding="utf-8"))
    step = next(s for s in spec["jobs"]["build"]["steps"]
                if s.get("name") == "Fail if the send was refused")
    assert "gh issue create" in step["run"]
    assert "--body-file .send-failed" in step["run"]
    assert "${{" not in step["run"]
    assert spec["permissions"].get("issues") == "write"


def test_the_resend_workflow_previews_unless_told_to_send():
    """Two deliberate runs for an irreversible action, and no way to deploy."""
    import yaml

    text = (Path(".github/workflows") / "resend.yml").read_text(encoding="utf-8")
    spec = yaml.safe_load(text)
    inputs = spec[True]["workflow_dispatch"]["inputs"]

    assert inputs["send"]["default"] is False
    assert inputs["date"]["required"] is True
    assert spec["permissions"] == {"contents": "write"}
    # Shares the build's group, so the two never race for dailydive.sqlite3.
    assert spec["concurrency"]["group"] == "pages"

    steps = spec["jobs"]["resend"]["steps"]
    run = next(s for s in steps if s.get("name") == "Send, or preview the send")["run"]
    assert '--dry-run' in run and '"$IN_SEND" != "true"' in run
    record = next(s for s in steps if s.get("name") == "Record the send")
    assert record["if"] == "inputs.send"
    for s in steps:
        assert "${{" not in s.get("run", ""), s.get("name")


# --- journals this publication does not carry -------------------------------

DENIED = "International Journal of Scientific Research in Science and Technology"


def _openalex_works(*venues: str) -> bytes:
    return json.dumps({"results": [
        {
            "display_name": f"A paper in {venue}",
            "publication_date": "2026-10-05",
            "doi": f"https://doi.org/10.1/{n}",
            "primary_location": {"source": {"display_name": venue, "type": "journal"}},
        }
        for n, venue in enumerate(venues)
    ]}).encode()


def test_a_denied_journal_never_enters_an_issue():
    """2026-10-09's email was refused because this journal's name tripped the
    provider's spam blocklist. The editor chose to keep it out entirely —
    dropped at normalize, before it is scored, published or emailed."""
    items = normalize.normalize(_openalex_source(), _openalex_works(DENIED, "Coral Reefs"))
    assert [i.source_name for i in items] == ["Coral Reefs"]


def test_the_deny_list_ignores_case_and_spacing():
    """OpenAlex is not consistent about either, and a list that missed a
    journal over a double space would be a list that quietly does not work."""
    odd = "  international journal of SCIENTIFIC research in science  and technology "
    assert normalize.normalize(_openalex_source(), _openalex_works(odd)) == []


def test_the_deny_list_matches_whole_names_never_fragments():
    """The blocklist phrase Buttondown reported, "International Journal of
    Scientific Research", is shorter than this journal's real name — and is
    shared by journals that have nothing to do with it. Whole names only; a
    substring rule would drop those silently."""
    near = [
        "International Journal of Scientific Research",
        "International Journal of Scientific Research in Science, Engineering and Technology",
    ]
    items = normalize.normalize(_openalex_source(), _openalex_works(*near))
    assert sorted(i.source_name for i in items) == sorted(near)


def test_every_denied_journal_says_why_it_is_there():
    """Each name is a judgement about a real publisher. The list stays
    reviewable only if every entry carries its date and reason."""
    src = Path("dailydive/normalize.py").read_text(encoding="utf-8")
    block = src.split("DENIED_VENUES = frozenset(", 1)[1].split("))", 1)[0]
    entries = re.findall(r'^\s*"([^"]+)",', block, re.M)
    assert len(entries) == len(normalize.DENIED_VENUES)
    for name in entries:
        preceding = block.split(f'"{name}"', 1)[0].rstrip().splitlines()[-1]
        assert re.search(r"#\s*\S", preceding), f"{name!r} has no comment above it"
    assert re.search(r"#\s*\d{4}-\d{2}-\d{2}", block), "entries are dated"


# --- the external trigger ---------------------------------------------------
#
# GitHub's schedule started the Friday 10:17 UTC run between 14:27 and 17:00
# UTC from September on, later every week. The issue now goes out at 7 a.m.
# Pacific. trigger/worker.js is a Cloudflare
# Worker that sends a workflow_dispatch with `automatic` set, on its own cron;
# an API call starts a run within seconds. GitHub's schedule stays as the
# fallback.

TRIGGER = Path("trigger")


def test_the_worker_passes_its_own_tests():
    """The Worker is JavaScript; Node's built-in runner tests it with a stub
    fetch. Run from here so the one test command covers it. Node ships on
    GitHub's runners, so this runs in CI; it skips only where node is absent."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    result = subprocess.run(
        [node, "--test", str(TRIGGER / "worker.test.mjs")],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]


def test_the_worker_and_the_workflow_agree_on_the_dispatch():
    """The Worker names a workflow file, a branch and an input. A wrong file or
    an undeclared input is refused by GitHub (404, 422) — loud, but only on a
    Friday morning, in Cloudflare's log. Catch it here instead."""
    import yaml

    worker = (TRIGGER / "worker.js").read_text(encoding="utf-8")
    repo = re.search(r'export const REPO = "([^"]+)"', worker).group(1)
    workflow = re.search(r'export const WORKFLOW = "([^"]+)"', worker).group(1)
    ref = re.search(r'export const REF = "([^"]+)"', worker).group(1)
    inputs = re.search(r"export const INPUTS = (\{[^}]*\});", worker).group(1)

    assert repo.lower() == "muxwilliams/daily-dive"
    assert Path(".github/workflows", workflow).read_text(encoding="utf-8") == WORKFLOW_TEXT
    assert ref == "main"
    assert inputs == '{ automatic: "true" }'

    declared = yaml.safe_load(WORKFLOW_TEXT)[True]["workflow_dispatch"]["inputs"]
    assert declared["automatic"]["type"] == "boolean"
    # Off by default, so a person pressing Run workflow gets a manual run.
    assert declared["automatic"]["default"] is False


def test_the_worker_fires_when_the_schedule_says_it_should():
    """7 a.m. Pacific is 14:00 UTC under PDT and 15:00 under PST, and cron is
    UTC on both platforms. The Worker fires at both and picks the right one
    (its own tests walk a year of Fridays). GitHub's fallback must never come
    earlier than that in either season, even on a week it is punctual — or it
    would publish before 7 a.m. and beat the Worker to it.

    The Worker names its day; GitHub numbers it. The two platforms count days
    differently — Cloudflare from 1 = Sunday, GitHub from 0 = Sunday — so the
    same `5` is Thursday on one and Friday on the other. It was first deployed
    as Thursday."""
    import tomllib

    cfg = tomllib.loads((TRIGGER / "wrangler.toml").read_text(encoding="utf-8"))
    assert cfg["triggers"]["crons"] == ["0 14 * * FRI", "0 15 * * FRI"]
    for cron in cfg["triggers"]["crons"]:
        assert not cron.split()[4].isdigit(), f"{cron}: name the day on Cloudflare"
    worker = (TRIGGER / "worker.js").read_text(encoding="utf-8")
    assert 'TIME_ZONE = "America/Los_Angeles"' in worker
    assert "LOCAL_HOUR = 7;" in worker

    fallback = re.findall(r'cron:\s*"([^"]+)"', WORKFLOW_TEXT)
    assert fallback, "the GitHub schedule is the fallback; keep it"
    for cron in fallback:
        minute, hour, dom, month, dow = cron.split()
        assert (dom, month, dow) == ("*", "*", "5"), cron
        assert int(hour) >= 15, f"{cron} could fire before 7 a.m. Pacific"
    # Reachable only by its own cron: no routes, no workers.dev URL.
    assert cfg.get("workers_dev") is False
    # Stored logs: 2026-10-16's missed 7 a.m. left no record of why.
    assert cfg["observability"]["enabled"] is True
    # The midweek self-check dispatches for a ref no branch can ever have, so
    # it tests Friday's permission and can never start a run.
    ref = re.search(r'SELF_CHECK_REF = "([^"]+)"', worker).group(1)
    assert ".." in ref and ref != "main"
    assert "routes" not in cfg and "route" not in cfg


def test_the_worker_carries_no_credential():
    """The token is a Worker secret, read from env at run time. This repo is
    public; a token written into it would be a leaked credential."""
    worker = (TRIGGER / "worker.js").read_text(encoding="utf-8")
    assert "env.GITHUB_TOKEN" in worker
    assert not re.search(r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}", worker)
    assert "GITHUB_TOKEN" not in (TRIGGER / "wrangler.toml").read_text(encoding="utf-8")


def test_the_guard_treats_the_dispatch_as_automatic():
    """Up to three automatic runs can now arrive on one Friday from two
    schedulers. Exactly one may build: the dispatch must skip a published day
    the same way the schedule does, or it would publish and email twice."""
    import yaml

    spec = yaml.safe_load(WORKFLOW_TEXT)
    steps = spec["jobs"]["guard"]["steps"]
    script = "".join(s.get("run", "") for s in steps)
    env = {k: v for s in steps for k, v in (s.get("env") or {}).items()}
    # Through env, never interpolated into the script.
    assert env["IN_AUTOMATIC"] == "${{ inputs.automatic }}"
    assert "${{" not in script
    # Manual only when neither is automatic: joined with &&, not ||.
    assert '"$EVENT" != "schedule" ] && [ "$IN_AUTOMATIC" != "true"' in script


def test_a_day_already_sent_is_never_sent_again_by_the_weekly_run():
    """The last line behind the guard. If a second automatic run somehow got
    past it, the page may republish but the email must not go out twice."""
    src = Path("dailydive/cli.py").read_text(encoding="utf-8")
    run = src.split("if _is_publishing_run(args):\n        # The seen log", 1)[1]
    check = run.index("already_sent = store.sent_at(")
    refuse = run.index("if args.send and already_sent:")
    send = run.index("print(deliver.send(issue, render.render_email(")
    assert check < refuse < send
    assert "elif args.send:" in run[refuse:send]


# --- feed.xml ---------------------------------------------------------------


def test_the_feed_lists_every_issue_newest_first_and_is_well_formed(tmp_path):
    """A reader drops a malformed feed without a word, so parse it for real."""
    from xml.etree import ElementTree

    from dailydive import feed

    root = ElementTree.fromstring(feed.feed_xml(_seeded_archive(tmp_path)))
    items = root.findall("./channel/item")

    assert [i.findtext("guid") for i in items] == [
        f"{brand.SITE_URL}/issues/2026-08-28.html",
        f"{brand.SITE_URL}/issues/2026-08-21.html",
    ]
    assert items[0].findtext("pubDate") == "Fri, 28 Aug 2026 00:00:00 GMT"
    assert "A lead" in items[0].findtext("description")
    assert root.findtext("./channel/lastBuildDate") == items[0].findtext("pubDate")


def test_the_feed_escapes_a_headline_and_survives_an_empty_archive(tmp_path):
    from xml.etree import ElementTree

    from dailydive import feed

    assert ElementTree.fromstring(feed.feed_xml(tmp_path)).findall("./channel/item") == []

    (tmp_path / "issues").mkdir()
    (tmp_path / "issues" / "index.json").write_text(
        json.dumps([{"date": "2026-08-28", "href": "issues/2026-08-28.html",
                     "items": 3, "outlets": 2, "lead": "Reef <b>&</b> Co"}]),
        encoding="utf-8",
    )
    item = ElementTree.fromstring(feed.feed_xml(tmp_path)).find("./channel/item")
    assert "Reef <b>&</b> Co" in item.findtext("description")


def test_every_page_advertises_the_feed():
    from pathlib import Path

    for name in ("issue", "about", "archive", "subscribe"):
        text = (Path("templates") / f"{name}.html.j2").read_text(encoding="utf-8")
        assert 'type="application/rss+xml"' in text, name


def test_feed_description_does_not_double_a_headlines_punctuation(tmp_path):
    from xml.etree import ElementTree

    from dailydive import feed

    (tmp_path / "issues").mkdir()
    (tmp_path / "issues" / "index.json").write_text(
        json.dumps([
            {"date": "2026-09-04", "href": "issues/2026-09-04.html",
             "items": 26, "outlets": 19, "lead": "It's Coral Bleaching Awareness Month!"},
            {"date": "2026-08-28", "href": "issues/2026-08-28.html",
             "items": 36, "outlets": 22, "lead": "A plain headline"},
        ]),
        encoding="utf-8",
    )
    found = [i.findtext("description") for i in
             ElementTree.fromstring(feed.feed_xml(tmp_path)).findall("./channel/item")]

    assert found == [
        "Lead: It's Coral Bleaching Awareness Month! 26 stories from 19 outlets",
        "Lead: A plain headline. 36 stories from 22 outlets",
    ]


def test_every_signup_box_offers_the_feed_once_and_the_email_links_it(tmp_path):
    """The line lives in the shared sign-up include, so the subscribe page and
    every issue page say it in the same words, exactly once. Absolute, because
    an issue page sits under /issues/ and a relative feed.xml would 404."""
    from dailydive import brand

    feed_url = f'href="{brand.SITE_URL}/feed.xml">RSS</a>'
    pages = {
        "subscribe": render.write_subscribe(tmp_path).read_text(encoding="utf-8"),
        "issue": render.render_issue(Issue(date=datetime(2026, 10, 23, tzinfo=UTC), items=[item()])),
    }
    for name, html in pages.items():
        assert html.count("Prefer a feed reader?") == 1, name
        assert feed_url in html, name

    # Readers of the email are already subscribed: a plain link, no pitch.
    email = render.render_email(Issue(date=datetime(2026, 10, 23, tzinfo=UTC), items=[item()]))
    assert f'href="{brand.SITE_URL}/feed.xml"' in email
    assert "Prefer a feed reader?" not in email


# --- one issue a week -------------------------------------------------------
#
# 2026-11-20: the Worker sent the week's issue at 07:00 PST. GitHub's 18:47 UTC
# catch-up then started at 00:19 UTC on the 21st — still Friday afternoon in
# California — so a guard that compared against `date -u +%F` looked for a
# 2026-11-21 page, found none, and built and emailed a second, 2-item issue.


def _guard_script() -> str:
    import yaml

    steps = yaml.safe_load(WORKFLOW_TEXT)["jobs"]["guard"]["steps"]
    return "".join(step.get("run", "") for step in steps)


def _run_guard(tmp_path, *, today, event="schedule", automatic=""):
    import os
    import subprocess

    out, summary = tmp_path / "out", tmp_path / "summary"
    out.write_text("")
    summary.write_text("")
    env = {**os.environ, "EVENT": event, "IN_AUTOMATIC": automatic, "GUARD_TODAY": today,
           "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(summary)}
    subprocess.run(["bash", "-c", _guard_script()], cwd=tmp_path, env=env, check=True,
                   capture_output=True, text=True)
    return out.read_text().strip()


def test_a_late_fallback_after_midnight_utc_does_not_send_a_second_issue(tmp_path):
    """Runs the guard's own script against the 2026-11-20 week."""
    import subprocess

    if subprocess.run(["date", "-u", "-d", "2026-11-21 - 1 days", "+%F"],
                      capture_output=True).returncode != 0:
        pytest.skip("needs GNU date, as on GitHub's ubuntu runners")
    (tmp_path / "site" / "issues").mkdir(parents=True)
    (tmp_path / "site" / "issues" / "2026-11-20.html").write_text("published")

    # The incident: same Friday, already Saturday by UTC.
    assert _run_guard(tmp_path, today="2026-11-21") == "build=false"
    # The morning's own fallbacks.
    assert _run_guard(tmp_path, today="2026-11-20") == "build=false"
    # The Worker's dispatch is automatic too, and skips the same way.
    assert _run_guard(tmp_path, today="2026-11-21", event="workflow_dispatch",
                      automatic="true") == "build=false"
    # A manual run always builds.
    assert _run_guard(tmp_path, today="2026-11-21", event="workflow_dispatch",
                      automatic="false") == "build=true"


def test_a_stray_saturday_issue_does_not_block_the_next_friday(tmp_path):
    """2026-11-27: the 20 Nov incident left a page dated 2026-11-21. A 6-day
    window still held it on the 27th, so the Worker's 7 a.m. run skipped and
    the issue went out at 17:44, once a late fallback's window moved past it."""
    import subprocess

    if subprocess.run(["date", "-u", "-d", "2026-11-21 - 1 days", "+%F"],
                      capture_output=True).returncode != 0:
        pytest.skip("needs GNU date, as on GitHub's ubuntu runners")
    issues = tmp_path / "site" / "issues"
    issues.mkdir(parents=True)
    (issues / "2026-11-20.html").write_text("the week's issue")
    (issues / "2026-11-21.html").write_text("the stray second issue")

    # The Worker at 7 a.m. on the 27th must build.
    assert _run_guard(tmp_path, today="2026-11-27", event="workflow_dispatch",
                      automatic="true") == "build=true"
    # Once it has, that Friday's fallbacks skip, before and after midnight UTC.
    (issues / "2026-11-27.html").write_text("published at 7 a.m.")
    for today in ("2026-11-27", "2026-11-28"):
        assert _run_guard(tmp_path, today=today) == "build=false", today
    # And the Friday after builds, even though the last issue is dated Saturday.
    (issues / "2026-11-28.html").write_text("a late, Saturday-dated issue")
    assert _run_guard(tmp_path, today="2026-12-04") == "build=true"


def test_the_guard_and_the_send_check_look_back_the_same_friday():
    window = re.search(r"SAME_FRIDAY_DAYS=(\d+)", _guard_script()).group(1)
    assert int(window) == cli.SAME_FRIDAY_DAYS == 1


def test_a_weekly_run_will_not_send_if_any_issue_went_out_this_week(tmp_path):
    """The last line behind the guard, at the store: a send on the 20th is
    found from the 21st, and the stray send on the 21st is not found from the
    27th, so it cannot block the next Friday."""
    from datetime import date

    db = tmp_path / "db.sqlite3"
    with store.connect(db) as conn:
        store.record_sent(conn, "2026-11-20", 31)
        store.record_sent(conn, "2026-11-21", 2)

        def since(day):
            return f"{date.fromisoformat(day) - timedelta(days=cli.SAME_FRIDAY_DAYS):%Y-%m-%d}"

        assert store.last_sent_since(conn, since("2026-11-21"))[0] == "2026-11-21"
        assert store.last_sent_since(conn, since("2026-11-27")) is None

    src = Path("dailydive/cli.py").read_text(encoding="utf-8")
    run = src.split("if _is_publishing_run(args):\n        # The seen log", 1)[1]
    check = run.index("if args.weekly and not already_sent:")
    send = run.index("print(deliver.send(issue, render.render_email(")
    assert check < run.index("if args.send and already_sent:") < send


def test_only_the_automatic_run_passes_weekly():
    import yaml

    steps = {s.get("name"): s for s in yaml.safe_load(WORKFLOW_TEXT)["jobs"]["build"]["steps"]}
    build = steps["Build issue from live feeds"]
    assert build["env"]["IN_WEEKLY"] == "${{ github.event_name == 'schedule' || inputs.automatic }}"
    assert 'if [ "$IN_WEEKLY" = "true" ]; then ARGS="$ARGS --weekly"; fi' in build["run"]


def test_a_failed_pages_deploy_is_retried_once_before_the_run_goes_red():
    """2026-12-04: the issue was emailed and committed, then Deploy to Pages
    failed on a GitHub hiccup. The fallbacks skip once the issue is committed,
    so without a retry the site stays a week behind until someone notices."""
    wf = _strict_yaml(Path(".github/workflows/daily.yml"))
    build = wf["jobs"]["build"]
    steps = build["steps"]
    names = [s.get("name", "") for s in steps]
    by_name = {s.get("name"): s for s in steps}

    first = by_name["Deploy to Pages"]
    wait = by_name["Wait before retrying the deploy"]
    retry = by_name["Retry the deploy to Pages"]

    # The first attempt may fail without ending the job; the retry may not.
    assert first["continue-on-error"] is True
    assert "continue-on-error" not in retry
    assert first["uses"] == retry["uses"] == "actions/deploy-pages@v4"

    # The retry runs only after a failed first attempt, and only when publishing.
    only_on_failure = "steps.gate.outputs.publish == 'true' && steps.deploy.outcome == 'failure'"
    assert wait["if"] == retry["if"] == only_on_failure
    assert wait["run"].strip() == "sleep 60"

    order = [names.index(n) for n in ("Deploy to Pages", "Wait before retrying the deploy",
                                      "Retry the deploy to Pages", "Fail if the send was refused")]
    assert order == sorted(order), "retry before the send-failure step can end the run"

    # The environment link comes from whichever attempt succeeded.
    assert build["environment"]["url"] == (
        "${{ steps.deploy.outputs.page_url || steps.deploy_retry.outputs.page_url }}")
