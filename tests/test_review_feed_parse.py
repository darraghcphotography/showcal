"""Reading the aims.ie blog feed and review post pages (app/review_feed.py).

The fixtures are reconstructions, not saved copies - see
tests/fixtures/review_feed/README.md."""
from pathlib import Path

import pytest

from app import review_feed as rf

FIXTURES = Path(__file__).parent / "fixtures" / "review_feed"


def _fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_feed_items_parse_with_categories_and_utc_publish_time():
    items = rf.parse_feed(_fixture("feed.xml"))
    assert len(items) == 4
    shrek = items[1]
    assert shrek["title"] == "Review: Shrek The Musical - Tullyvin Musical Society"
    assert shrek["link"] == "https://www.aims.ie/post/review-shrek-the-musical-tullyvin-musical-society"
    assert shrek["categories"] == ["Reviews", "2026-2027", "Sullivan", "Northern"]
    assert shrek["published_at"] == "2026-11-27T19:00:07"


def test_feed_titles_are_unescaped_and_folded():
    items = rf.parse_feed(_fixture("feed.xml"))
    assert items[0]["title"] == "NEWS: This Week at AIMS - New Reviews (27 Nov)"
    assert items[3]["title"] == "Review: Anything Goes - St. Patrick's Choral Society, Downpatrick"
    # The feed double-escapes: '&#38;#39;' must come out as a plain apostrophe.
    assert "St. Patrick's Choral Society's" in items[3]["description"]


def test_news_items_are_not_reviews():
    items = rf.parse_feed(_fixture("feed.xml"))
    assert [rf._is_review_item(i) for i in items] == [False, True, True, True]


@pytest.mark.parametrize("xml", [
    '<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY x "boom">]><rss><channel><item><title>&x;</title></item></channel></rss>',
    '<!ENTITY x SYSTEM "file:///etc/passwd"><rss/>',
])
def test_a_feed_declaring_entities_is_refused(xml):
    with pytest.raises(ValueError):
        rf.parse_feed(xml)


def test_title_offers_every_split_on_spaced_hyphens():
    assert rf.parse_title("Review: The Band - The Take That Musical - Thunderstruck Productions") == [
        ("The Band", "The Take That Musical - Thunderstruck Productions"),
        ("The Band - The Take That Musical", "Thunderstruck Productions"),
    ]


def test_older_title_style_and_unknown_styles():
    assert rf.parse_title("Gypsy as presented by UCD Musical Society") == [("Gypsy", "UCD Musical Society")]
    assert rf.parse_title("NEWS: This Week at AIMS - New Reviews") == []
    assert rf.parse_title("Review: no separator here") == []


def test_description_gives_reviewer_section_and_season():
    got = rf.parse_description(
        "Justin Parkes reviews Tullyvin Musical Society's Shrek The Musical in Co. Cavan. "
        "Sullivan section, Northern Region, 2026/27."
    )
    assert got == {"reviewer": "Justin Parkes", "section": "Sullivan", "season": "26/27"}
    assert rf.parse_description("Pat McElwain reviews X. Gilbert section.")["reviewer"] == "Pat McElwain"


def test_categories_win_for_season_and_description_without_a_name_gives_none():
    got = rf.parse_description("The adjudicator's review of MUSE's Rent.", ["Reviews", "2025-2026", "Gilbert"])
    assert got == {"reviewer": None, "section": "Gilbert", "season": "25/26"}


@pytest.mark.parametrize("label, season", [
    ("2026/27", "26/27"), ("2026-2027", "26/27"), ("26/27", "26/27"), ("1999/00", "99/00"),
    ("2026/28", None), ("no season", None),
])
def test_season_labels(label, season):
    assert rf.season_from_label(label) == season


@pytest.mark.parametrize("text, iso", [
    ("7th October 2026", "2026-10-07"),
    ("16th of May 2026", "2026-05-16"),
    ("5th of September 2026", "2026-09-05"),
    ("1 March, 2025", "2025-03-01"),
    ("31st February 2026", None),
    ("7th Octobr 2026", None),
    ("October 7th 2026", None),
    ("", None),
])
def test_date_attended(text, iso):
    assert rf.parse_attended(text) == iso


def test_post_page_gives_title_description_published_and_date():
    page = rf.parse_post_page(_fixture("post_shrek.html"))
    assert page == {
        "title": "Review: Shrek The Musical - Tullyvin Musical Society",
        "description": "Justin Parkes reviews Tullyvin Musical Society's Shrek The Musical in Co. Cavan. "
                       "Sullivan section, Northern Region, 2026/27.",
        "published_at": "2026-11-27T19:00:07",
        "attended_raw": "7th October 2026",
        "attended_date": "2026-10-07",
    }


def test_post_page_with_of_and_a_timezone_offset():
    page = rf.parse_post_page(_fixture("post_gilbert_of.html"))
    assert page["attended_date"] == "2026-09-05"
    assert page["published_at"] == "2026-10-02T17:00:00"


def test_date_found_in_embedded_page_data():
    page = rf.parse_post_page(_fixture("post_with_data_blob.html"))
    assert page["attended_raw"] == "16th of May 2026"
    assert page["attended_date"] == "2026-05-16"


def test_older_post_without_a_date_line():
    page = rf.parse_post_page(_fixture("post_old_style.html"))
    assert page["title"] == "Rent as presented by MUSE"
    assert page["attended_raw"] is None and page["attended_date"] is None


@pytest.mark.parametrize("url, canonical", [
    ("https://www.aims.ie/post/review-x", "https://www.aims.ie/post/review-x"),
    ("https://aims.ie/post/review-x", "https://www.aims.ie/post/review-x"),
    ("https://www.aims.ie/post/review-x/?utm=1#top", "https://www.aims.ie/post/review-x"),
    ("http://www.aims.ie/post/review-x", None),
    ("https://www.aims.ie.evil.example/post/x", None),
    ("https://www.aims.ie/blog", None),
    ("https://www.aims.ie/post/", None),
    ("", None),
    (None, None),
])
def test_post_addresses_normalise(url, canonical):
    assert rf.normalize_post_url(url) == canonical


def test_fetch_page_refuses_other_hosts_without_a_request(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("no request may be made")

    monkeypatch.setattr(rf.urllib.request, "build_opener", boom)
    with pytest.raises(ValueError):
        rf.fetch_page("https://example.com/post/x")
    with pytest.raises(ValueError):
        rf.fetch_page("http://www.aims.ie/post/x")


def test_redirects_off_aims_ie_are_not_followed():
    handler = rf._AimsOnlyRedirect()
    assert handler.redirect_request(None, None, 301, "Moved", {}, "https://evil.example/post/x") is None


def test_live_problem_accepts_either_fetch_shape():
    url = "https://www.aims.ie/post/x"
    assert rf.live_problem(url, lambda u: (200, u)) is None
    assert rf.live_problem(url, lambda u: (200, u, "<html>")) is None
    assert "HTTP 404" in rf.live_problem(url, lambda u: (404, u, ""))
    assert "redirected" in rf.live_problem(url, lambda u: (200, "https://www.aims.ie/blog", ""))
