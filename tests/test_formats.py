from datetime import UTC, datetime
from pathlib import Path

import pytest

from dailydive import brand, render
from dailydive.formats import content_type
from dailydive.models import Category, Issue, Item


def story(url, title="Reef news", source="feed", **extra):
    return Item(source_id=source, source_name="Outlet", url=url, title=title,
                category_hint=Category.COMMUNITY, published_at=datetime.now(UTC), extra=extra)


@pytest.mark.parametrize(("item", "label"), [
    (story("https://reefs.com/news", "A study about podcasts"), "Article"),
    (story("https://youtube.com/watch?v=abc", "How to clean a tank"), "Video"),
    (story("https://youtu.be/abc", "Reef Beef Podcast"), "Podcast"),
    (story("https://youtu.be/abc", source="yt-reefbeef"), "Podcast"),
    (story("https://podcasts.apple.com/show"), "Podcast"),
    (story("https://doi.org/10.1111/test", source="reef-bsky"), "Research"),
    (story("https://www.frontiersin.org/articles/10.3389/test"), "Research"),
    (story("https://journal.org/paper", source="openalex-coral"), "Research"),
    (story("https://bsky.app/profile/reef/post/abc"), "Discussion"),
    (story("https://www.reef2reef.com/threads/topic"), "Discussion"),
    (story("https://reef.org/resources/sump"), "Guide"),
    (story("https://reef.org/news", "How to choose a sump"), "Guide"),
    (story("https://news.org/story", source="reef-bsky", discovered_via="https://bsky.app/post"), "Article"),
    (story("https://notyoutube.com/watch?v=test"), "Article"),
])
def test_destination_format(item, label):
    assert content_type(item) == label


def test_formats_render_once_including_resource():
    items = [
        story("https://youtu.be/test", video_id="test", duration_s="240"),
        story("https://reef.org/story"),
        story("https://reef.org/podcast/1"),
        story("https://doi.org/10.1111/test"),
        story("https://bsky.app/profile/reef/post/abc"),
        story("https://reef.org/guide/1"),
    ]
    issue = Issue(date=items[0].published_at, items=items)
    web, mail = render.render_issue(issue), render.render_email(issue)
    assert web.count('class="format"') == len(items)
    assert mail.split("Let’s dive")[1].count('/assets/formats/') == len(items)
    assert mail.split("Let’s dive")[0].count('/assets/formats/') == 3
    assert "<svg" not in mail
    assert "4 min" in web and "4 min" in mail
    icons = set()
    for item in items:
        label = content_type(item)
        assert f"</svg>{label}</span>" in web
        assert f"&nbsp;{label}</span>" in mail
        path = f"assets/formats/{label.lower()}.png"
        assert f'src="{brand.SITE_URL}/{path}" width="16" height="16" alt=""' in mail
        icon = Path(__file__).resolve().parents[1] / "site" / path
        assert render._png_size(icon) == (48, 48)
        icons.add(icon.read_bytes())
    assert len(icons) == len(items)
