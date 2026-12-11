"""sync_review_feed.py and review_feed.sync end to end, with aims.ie faked.

No test here touches the network: every fetch goes through a fake that serves
the fixtures in tests/fixtures/review_feed/."""
import sqlite3
from pathlib import Path

import apply_review_links as arl
import sync_review_feed
from app import review_feed as rf
from conftest import seed_society

FIXTURES = Path(__file__).parent / "fixtures" / "review_feed"
SHREK = "https://www.aims.ie/post/review-shrek-the-musical-tullyvin-musical-society"
BAND = "https://www.aims.ie/post/review-the-band-thunderstruck-productions"
ANYTHING = "https://www.aims.ie/post/review-anything-goes-st-patrick-s-choral-society-downpatrick"


def _page(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


class FakeAims:
    """Serves the feed and post pages; anything else is a 404. Records each
    request, and can check that no write lock is held while it is asked."""

    def __init__(self, db_path=None, pages=None, feed=None):
        self.db_path = db_path
        self.requests = []
        self.lock_seen = []
        self.feed = _page("feed.xml") if feed is None else feed
        self.pages = {
            SHREK: _page("post_shrek.html"),
            BAND: _page("post_shrek.html").replace("Shrek The Musical", "The Band").replace(
                "Tullyvin Musical Society", "Thunderstruck Productions").replace("7th October", "12th September"),
            ANYTHING: _page("post_shrek.html").replace("Shrek The Musical", "Anything Goes").replace(
                "Tullyvin Musical Society", "St. Patrick's Choral Society, Downpatrick").replace(
                "7th October", "16th of May"),
        } if pages is None else pages

    def __call__(self, url):
        self.requests.append(url)
        if self.db_path:
            probe = sqlite3.connect(self.db_path, timeout=0)
            try:
                probe.execute("BEGIN IMMEDIATE")
                probe.rollback()
                self.lock_seen.append(False)
            except sqlite3.OperationalError:
                self.lock_seen.append(True)
            finally:
                probe.close()
        if url == rf.FEED_URL:
            return 200, url, self.feed
        if url in self.pages:
            return 200, url, self.pages[url]
        return 404, url, ""


def _show(db, society_id, title, opening, closing, **cols):
    row = {"society_id": society_id, "season": "26/27", "region": "Northern", "section": "Sullivan",
           "show": title, "opening_date": opening, "closing_date": closing, "moderation_status": "approved"}
    row.update(cols)
    cur = db.execute(f"INSERT INTO shows ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
                     tuple(row.values()))
    db.commit()
    return cur.lastrowid


def _season(db):
    tully = seed_society(db, id=1, name="Tullyvin Musical Society")
    thunder = seed_society(db, id=2, name="Thunderstruck Productions")
    downpatrick = seed_society(db, id=3, name="St. Patrick's Choral Society, Downpatrick")
    db.execute("INSERT INTO adjudicators (name) VALUES ('Justin Parkes')")
    db.execute("INSERT INTO adjudicator_assignments (season, section, adjudicator_id) VALUES ('26/27', 'Sullivan', 1)")
    db.commit()
    return {
        "shrek": _show(db, tully, "Shrek The Musical", "2026-10-05", "2026-10-10"),
        "band": _show(db, thunder, "The Band - The Take That Musical", "2026-09-10", "2026-09-13"),
        "anything": _show(db, downpatrick, "Anything Goes", "2026-05-12", "2026-05-16",
                          review_url=ANYTHING, review_status="Published"),
        "dp_shrek": _show(db, downpatrick, "Shrek The Musical", "2026-12-02", "2026-12-05"),
    }


def _row(db, show_id):
    return db.execute("SELECT * FROM shows WHERE id = ?", (show_id,)).fetchone()


def _run(app, *args, fetch):
    return sync_review_feed.main(["--db", app.config["DATABASE"], *args], fetch=fetch)


def test_a_check_without_apply_records_and_matches_but_writes_no_show(app, db):
    shows = _season(db)
    report = _run(app, fetch=FakeAims())
    assert report["feed_ok"] is True
    assert report["applied"] == [] and len(report["ready"]) == 3
    assert _row(db, shows["shrek"])["review_url"] is None
    posts = {r["post_url"]: r for r in db.execute("SELECT * FROM aims_review_posts")}
    assert set(posts) == {SHREK, BAND, ANYTHING}  # the news item is not recorded
    assert (posts[SHREK]["status"], posts[SHREK]["show_id"]) == ("ready", shows["shrek"])
    assert (posts[BAND]["status"], posts[BAND]["show_id"]) == ("ready", shows["band"])
    # Anything Goes already has its link; only the date was missing.
    assert (posts[ANYTHING]["status"], posts[ANYTHING]["matched_by"]) == ("ready", "existing link")
    state = db.execute("SELECT * FROM review_feed_state").fetchone()
    assert state["auto_apply"] == 0 and state["last_ok_at"] and state["last_error"] is None


def test_apply_writes_links_and_dates_and_never_touches_the_wrong_shrek(app, db):
    shows = _season(db)
    report = _run(app, "--apply", fetch=FakeAims())
    assert len(report["applied"]) == 3
    shrek = _row(db, shows["shrek"])
    assert (shrek["review_url"], shrek["review_status"], shrek["adjudication_date"], shrek["review_author"]) == (
        SHREK, "Published", "2026-10-07", None)
    assert _row(db, shows["band"])["adjudication_date"] == "2026-09-12"
    assert _row(db, shows["anything"])["adjudication_date"] == "2026-05-16"
    dp_shrek = _row(db, shows["dp_shrek"])
    assert (dp_shrek["review_url"], dp_shrek["adjudication_date"]) == (None, None)


def test_dry_run_writes_nothing_at_all(app, db):
    shows = _season(db)
    report = _run(app, "--dry-run", "--apply", fetch=FakeAims())
    assert len(report["applied"]) == 3
    assert _row(db, shows["shrek"])["review_url"] is None
    assert db.execute("SELECT COUNT(*) FROM aims_review_posts").fetchone()[0] == 0


def test_second_run_reads_only_the_feed_and_changes_nothing(app, db):
    _season(db)
    _run(app, "--apply", fetch=FakeAims())
    fake = FakeAims()
    report = _run(app, "--apply", fetch=fake)
    assert fake.requests == [rf.FEED_URL]
    assert report["applied"] == [] and report["recorded"] == 0


def test_the_automatic_switch_decides_when_apply_is_not_given(app, db):
    shows = _season(db)
    db.execute("INSERT INTO review_feed_state (id, auto_apply) VALUES (1, 1)")
    db.commit()
    report = _run(app, fetch=FakeAims())
    assert len(report["applied"]) == 3
    assert _row(db, shows["shrek"])["review_url"] == SHREK


def test_no_write_lock_is_held_while_aims_ie_is_being_read(app, db):
    _season(db)
    fake = FakeAims(db_path=app.config["DATABASE"])
    _run(app, "--apply", fetch=fake)
    assert len(fake.requests) == 4 and not any(fake.lock_seen)


def test_a_post_that_is_not_live_is_recorded_and_retried(app, db):
    shows = _season(db)
    fake = FakeAims()
    del fake.pages[SHREK]
    report = _run(app, "--apply", fetch=fake)
    assert any("HTTP 404" in line for line in report["not_live"])
    post = db.execute("SELECT * FROM aims_review_posts WHERE post_url = ?", (SHREK,)).fetchone()
    assert post["status"] == "not_live" and post["fetch_failures"] == 1
    assert _row(db, shows["shrek"])["review_url"] is None

    report = _run(app, "--apply", fetch=FakeAims())  # now it's live
    assert _row(db, shows["shrek"])["review_url"] == SHREK


def test_the_feed_failing_is_reported_and_nothing_else_breaks(app, db):
    _season(db)
    fake = FakeAims(feed="<html>maintenance</html>")
    report = _run(app, fetch=fake)
    assert report["feed_ok"] is False and "could not be read" in report["feed_error"]
    state = db.execute("SELECT * FROM review_feed_state").fetchone()
    assert state["last_ok_at"] is None and state["last_error"]


def test_overflow_is_reported_when_the_whole_feed_is_newer_than_the_last_check(app, db):
    _season(db)
    db.execute("INSERT INTO review_feed_state (id, last_ok_at) VALUES (1, '2026-01-01T00:00:00')")
    db.commit()
    item = ("<item><title>Review: Show {n} - Some Society</title><link>https://www.aims.ie/post/r{n}</link>"
            "<pubDate>Fri, 27 Nov 2026 19:00:07 GMT</pubDate></item>")
    feed = "<rss><channel>" + "".join(item.format(n=n) for n in range(20)) + "</channel></rss>"
    report = _run(app, "--max-pages", "0", fetch=FakeAims(feed=feed))
    assert report["overflow"] is True


def test_pasted_link_and_publisher_file_reach_the_same_path(app, db, tmp_path):
    shows = _season(db)
    links = tmp_path / "review_links.json"
    links.write_text('{"links": [{"show_id": %d, "review_url": "%s"}]}' % (shows["band"], BAND), encoding="utf-8")
    report = _run(app, "--no-feed", "--apply", "--url", SHREK.replace("www.", ""), "--json", str(links),
                  fetch=FakeAims())
    assert len(report["applied"]) == 3
    vias = dict(db.execute("SELECT post_url, found_via FROM aims_review_posts").fetchall())
    # Anything Goes comes in by the fourth route: its show had the link but no date.
    assert vias == {SHREK: "link", BAND: "file", ANYTHING: "show"}
    assert db.execute("SELECT hint_show_id FROM aims_review_posts WHERE post_url = ?", (BAND,)).fetchone()[0] == shows["band"]


def test_a_pasted_non_aims_address_is_refused_without_a_request(app, db):
    _season(db)
    fake = FakeAims()
    report = _run(app, "--no-feed", "--url", "https://example.com/post/x", fetch=fake)
    assert not any("example.com" in u for u in fake.requests)
    assert "not an https aims.ie" in report["not_live"][0]


def test_a_show_whose_link_was_typed_in_gets_its_date(app, db):
    shows = _season(db)
    db.execute("UPDATE shows SET review_url = ?, review_status = 'Published' WHERE id = ?", (SHREK, shows["shrek"]))
    db.commit()
    _run(app, "--no-feed", "--apply", fetch=FakeAims())
    assert _row(db, shows["shrek"])["adjudication_date"] == "2026-10-07"


def test_missing_tables_mean_try_later(tmp_path):
    path = tmp_path / "old.db"
    sqlite3.connect(path).close()
    assert sync_review_feed.main(["--db", str(path)], fetch=FakeAims()) == 0


def test_a_missing_database_is_refused_not_created(tmp_path):
    path = tmp_path / "nope.db"
    assert sync_review_feed.main(["--db", str(path)], fetch=FakeAims()) == 2
    assert not path.exists()


def test_apply_review_links_no_longer_holds_the_lock_while_fetching(app, db, tmp_path):
    """The existing script's first version wrote as it went, so its transaction
    held the write lock during every later fetch, and page views failed."""
    shows = _season(db)
    links = tmp_path / "review_links.json"
    entries = [
        {"show_id": shows["shrek"], "expect_society": "Tullyvin Musical Society", "expect_season": "26/27",
         "review_url": SHREK, "adjudicator": "Justin Parkes"},
        {"show_id": shows["band"], "expect_society": "Thunderstruck Productions", "expect_season": "26/27",
         "review_url": BAND, "adjudicator": "Justin Parkes"},
    ]
    import json
    links.write_text(json.dumps({"links": entries}), encoding="utf-8")
    fake = FakeAims(db_path=app.config["DATABASE"])
    report = arl.main(["--db", app.config["DATABASE"], "--json", str(links)], fetch=fake)
    assert len(report["applied"]) == 2
    assert fake.lock_seen == [False, False]
