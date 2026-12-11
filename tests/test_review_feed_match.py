"""Matching an aims.ie review post to exactly one show (app/review_feed.py).

The rule that matters most is the one that never fires: a review must not land
on the wrong show. That is how the Anything Goes review ended up on Shrek
(show 456) in the 12 November backfill, whose loader checked society and
season but never the title."""
import json
import sqlite3
from collections import Counter
from pathlib import Path

import pytest

from app import review_feed as rf
from conftest import seed_society


def _show(db, society_id, title, season="26/27", section="Sullivan", opening=None, closing=None,
          status="approved", source="import", review_url=None):
    cur = db.execute(
        "INSERT INTO shows (society_id, season, region, section, show, opening_date, closing_date, "
        "moderation_status, source, review_url) VALUES (?, ?, 'Northern', ?, ?, ?, ?, ?, ?, ?)",
        (society_id, season, section, title, opening, closing, status, source, review_url),
    )
    db.commit()
    return cur.lastrowid


@pytest.mark.parametrize("a, b, agree", [
    ("Shrek The Musical", "Shrek", True),
    ("Gypsy The Musical", "Gypsy", True),
    ("The Band", "The Band - The Take That Musical", True),
    ("Beauty & the Beast", "Beauty and the Beast", True),
    ("The Phantom of the Opera", "Phantom of the Opera", True),
    ("Anything Goes", "Shrek The Musical", False),
    ("Frozen", "Frozen Jr.", True),  # agree - which is why a single answer is demanded
    ("Annie", "Annie Get Your Gun", True),
    ("Bat", "Bat Out of Hell", False),  # too short to allow a subtitle
    ("", "Shrek", False),
])
def test_titles_agree(a, b, agree):
    assert rf.titles_agree(a, b) is agree


def test_society_with_two_shows_in_a_season_is_told_apart_by_title(db):
    soc = seed_society(db, name="St. Patrick's Choral Society, Downpatrick")
    anything_goes = _show(db, soc, "Anything Goes")
    _show(db, soc, "Shrek The Musical")
    got, reason = rf.find_show(db, "Review: Anything Goes - St. Patrick's Choral Society, Downpatrick", "26/27", None)
    assert (got, reason) == (anything_goes, None)


def test_same_title_at_three_societies_is_told_apart_by_society(db):
    ids = {}
    for i, name in enumerate(("Clara Musical Society", "Bravo Theatre Group", "Newry Youth Performing Arts"), 1):
        ids[name] = _show(db, seed_society(db, id=i, name=name), "Dear Evan Hansen")
    got, _ = rf.find_show(db, "Review: Dear Evan Hansen - Bravo Theatre Group", "26/27", None)
    assert got == ids["Bravo Theatre Group"]


def test_two_shows_that_both_fit_wait_for_a_person(db):
    soc = seed_society(db, name="Youth Theatre Society")
    _show(db, soc, "Frozen")
    _show(db, soc, "Frozen Jr.")
    got, reason = rf.find_show(db, "Review: Frozen - Youth Theatre Society", "26/27", None)
    assert got is None and reason.startswith("2 shows fit")


def test_subtitle_in_the_show_name_splits_correctly(db):
    soc = seed_society(db, name="Thunderstruck Productions")
    band = _show(db, soc, "The Band - The Take That Musical")
    got, _ = rf.find_show(db, "Review: The Band - Thunderstruck Productions", "26/27", None)
    assert got == band


def test_wrong_season_does_not_match(db):
    soc = seed_society(db, name="Tullyvin Musical Society")
    _show(db, soc, "Shrek The Musical", season="25/26")
    _show(db, soc, "Oliver!", season="26/27")
    got, reason = rf.find_show(db, "Review: Shrek The Musical - Tullyvin Musical Society", "26/27", None)
    assert got is None and "no show fits" in reason


def test_post_without_a_season_uses_shows_that_ended_before_it_was_published(db):
    soc = seed_society(db, name="MUSE")
    rent = _show(db, soc, "Rent", season="25/26", opening="2025-11-20", closing="2025-11-23")
    _show(db, soc, "Rent", season="23/24", opening="2023-11-20", closing="2023-11-23")
    _show(db, soc, "Rent", season="26/27", opening="2026-11-20", closing="2026-11-23")  # after the post
    got, _ = rf.find_show(db, "Rent as presented by MUSE", None, "2025-12-12T10:00:00")
    assert got == rent


def test_post_without_season_or_date_waits(db):
    soc = seed_society(db, name="MUSE")
    _show(db, soc, "Rent")
    got, reason = rf.find_show(db, "Rent as presented by MUSE", None, None)
    assert got is None and "names no season" in reason


@pytest.mark.parametrize("kwargs", [
    {"status": "pending"},
    {"status": "rejected"},
    {"source": "historical"},
])
def test_shows_that_are_never_candidates(db, kwargs):
    soc = seed_society(db, name="Tullyvin Musical Society")
    _show(db, soc, "Shrek The Musical", **kwargs)
    got, _ = rf.find_show(db, "Review: Shrek The Musical - Tullyvin Musical Society", "26/27", None)
    assert got is None


def test_untitled_placeholder_is_never_a_candidate(db):
    """The 456 fault: an untitled placeholder row for the society's season was
    the backfill's target. With the title required it can't be matched."""
    soc = seed_society(db, name="St. Patrick's Choral Society, Downpatrick")
    db.execute("INSERT INTO shows (society_id, season, region, section, show, moderation_status) "
               "VALUES (?, '26/27', 'Northern', 'Sullivan', NULL, 'approved')", (soc,))
    db.commit()
    got, _ = rf.find_show(db, "Review: Anything Goes - St. Patrick's Choral Society, Downpatrick", "26/27", None)
    assert got is None


def test_link_on_two_shows_is_found_in_any_spelling(db):
    soc = seed_society(db, name="St. Patrick's Choral Society, Downpatrick")
    url = "https://www.aims.ie/post/review-anything-goes-st-patrick-s-choral-society-downpatrick"
    a = _show(db, soc, "Anything Goes", review_url=url)
    b = _show(db, soc, "Shrek The Musical", review_url=url.replace("www.", "") + "/")
    _show(db, soc, "Oliver!", review_url=url + "-two")
    assert sorted(rf.shows_with_link(db, url)) == [a, b]


def _corpus_db():
    """Every show named by the 302 old aims.ie posts in aims_ie_backfill.json,
    under the society and title ShowCal held on 12 November."""
    data = json.loads((Path(__file__).resolve().parents[1] / "aims_ie_backfill.json").read_text(encoding="utf-8"))
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(
        "CREATE TABLE societies (id INTEGER PRIMARY KEY, name TEXT);"
        "CREATE TABLE shows (id INTEGER PRIMARY KEY, society_id INTEGER, season TEXT, section TEXT, show TEXT,"
        " opening_date TEXT, closing_date TEXT, moderation_status TEXT DEFAULT 'approved',"
        " source TEXT DEFAULT 'import');"
    )
    societies = {}
    for r in data["reviews"]:
        name = r["expect_society"]
        if name not in societies:
            societies[name] = len(societies) + 1
            db.execute("INSERT INTO societies VALUES (?, ?)", (societies[name], name))
        db.execute("INSERT OR IGNORE INTO shows (id, society_id, season, show) VALUES (?, ?, ?, ?)",
                   (r["show_id"], societies[name], r["expect_season"], r["expect_title"]))
    return db, data["reviews"]


def test_the_302_old_aims_ie_reviews_never_match_a_wrong_show():
    """A standing guard, measured 2026-12-10: 257 matched to the right show, 45
    left for a person (society abbreviations, older title styles), none wrong.
    If a change to the rule makes any match wrong, this fails; if it makes
    fewer right, that is a regression too."""
    db, reviews = _corpus_db()
    outcome, wrong = Counter(), []
    for r in reviews:
        got, _ = rf.find_show(db, r["wix_title"], r["season"], r["published"] + "T00:00:00")
        if got is None:
            outcome["left"] += 1
        elif got == r["show_id"]:
            outcome["right"] += 1
        else:
            wrong.append((r["wix_title"], got, r["show_id"]))
    assert wrong == []
    assert outcome["right"] >= 257
