"""What applying an aims.ie review writes to a show, and what it holds back
(app/review_feed.py plan_fields / apply_post / undo_post / evaluate)."""
import json

from app import review_feed as rf
from conftest import seed_society

URL = "https://www.aims.ie/post/review-shrek-the-musical-tullyvin-musical-society"
TITLE = "Review: Shrek The Musical - Tullyvin Musical Society"


def _show(db, society_id, **cols):
    row = {"society_id": society_id, "season": "26/27", "region": "Northern", "section": "Sullivan",
           "show": "Shrek The Musical", "opening_date": "2026-10-05", "closing_date": "2026-10-10",
           "moderation_status": "approved", "review_status": "None"}
    row.update(cols)
    cur = db.execute(f"INSERT INTO shows ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
                     tuple(row.values()))
    db.commit()
    return cur.lastrowid


def _assign(db, name="Justin Parkes", season="26/27", section="Sullivan"):
    db.execute("INSERT OR IGNORE INTO adjudicators (name) VALUES (?)", (name,))
    adj = db.execute("SELECT id FROM adjudicators WHERE name = ?", (name,)).fetchone()["id"]
    db.execute("INSERT INTO adjudicator_assignments (season, section, adjudicator_id) VALUES (?, ?, ?)",
               (season, section, adj))
    db.commit()


def _post(db, url=URL, title=TITLE, reviewer="Justin Parkes", attended="2026-10-07", **cols):
    row = {"post_url": url, "found_via": "feed", "title_raw": title, "season": "26/27", "section": "Sullivan",
           "reviewer_raw": reviewer, "attended_raw": "7th October 2026" if attended else None,
           "attended_date": attended, "published_at": "2026-11-27T19:00:07", "status": "new",
           "first_seen_at": "2026-12-10T00:00:00"}
    row.update(cols)
    cur = db.execute(f"INSERT INTO aims_review_posts ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
                     tuple(row.values()))
    db.commit()
    return cur.lastrowid


def _show_row(db, show_id):
    return db.execute("SELECT * FROM shows WHERE id = ?", (show_id,)).fetchone()


def _post_row(db, post_id):
    return db.execute("SELECT * FROM aims_review_posts WHERE id = ?", (post_id,)).fetchone()


def _apply(db, post_id, by="tester", force=False):
    written = rf.apply_post(db, post_id, by, force=force)
    db.commit()
    return written


def test_clean_match_fills_link_status_and_date_but_not_the_assigned_adjudicator(db):
    soc = seed_society(db, name="Tullyvin Musical Society")
    show = _show(db, soc)
    _assign(db)
    post = _post(db)
    assert rf.reevaluate(db, post)["status"] == "ready"
    written = _apply(db, post)
    assert written == {"review_url": [None, URL], "review_status": ["None", "Published"],
                       "adjudication_date": [None, "2026-10-07"]}
    s = _show_row(db, show)
    assert (s["review_url"], s["review_status"], s["adjudication_date"], s["review_author"]) == (
        URL, "Published", "2026-10-07", None)
    p = _post_row(db, post)
    assert p["status"] == "done" and p["show_id"] == show and p["matched_by"] == "rule"
    assert json.loads(p["applied_fields"]) == written and p["applied_by"] == "tester"


def test_a_reviewer_who_is_not_the_assigned_adjudicator_gets_a_byline(db):
    soc = seed_society(db, name="Tullyvin Musical Society")
    show = _show(db, soc)
    _assign(db)
    post = _post(db, reviewer="Peter Kennedy")
    _apply(db, post)
    assert _show_row(db, show)["review_author"] == "Peter Kennedy"


def test_no_assignment_on_record_means_the_byline_is_written(db):
    soc = seed_society(db, name="Tullyvin Musical Society")
    show = _show(db, soc)
    _apply(db, _post(db))
    assert _show_row(db, show)["review_author"] == "Justin Parkes"


def test_an_existing_byline_is_kept(db):
    soc = seed_society(db, name="Tullyvin Musical Society")
    show = _show(db, soc, review_author="Someone Else")
    _apply(db, _post(db, reviewer="Peter Kennedy"))
    assert _show_row(db, show)["review_author"] == "Someone Else"


def test_a_different_link_is_never_overwritten(db):
    soc = seed_society(db, name="Tullyvin Musical Society")
    show = _show(db, soc, review_url="https://www.aims.ie/post/something-else", review_status="Published")
    post = _post(db)
    p = rf.reevaluate(db, post)
    assert p["status"] == "needs_look" and "already links to" in p["note"]
    assert _apply(db, post) == {}
    assert _show_row(db, show)["review_url"] == "https://www.aims.ie/post/something-else"
    assert _show_row(db, show)["adjudication_date"] is None


def test_not_adjudicated_is_never_flipped(db):
    soc = seed_society(db, name="Tullyvin Musical Society")
    show = _show(db, soc, review_status="Not adjudicated")
    post = _post(db)
    assert rf.reevaluate(db, post)["status"] == "needs_look"
    assert _apply(db, post) == {}
    assert _show_row(db, show)["review_status"] == "Not adjudicated"


def test_same_link_already_there_only_the_date_is_filled(db):
    soc = seed_society(db, name="Tullyvin Musical Society")
    show = _show(db, soc, review_url=URL.replace("www.", ""), review_status="Published")
    _assign(db)
    post = _post(db)
    p = rf.reevaluate(db, post)
    assert p["matched_by"] == "existing link"
    assert _apply(db, post) == {"adjudication_date": [None, "2026-10-07"]}
    assert _show_row(db, show)["review_url"] == URL.replace("www.", "")


def test_date_outside_the_run_is_held_back(db):
    soc = seed_society(db, name="Tullyvin Musical Society")
    show = _show(db, soc, opening_date="2026-04-06", closing_date="2026-04-11")
    post = _post(db, attended="2026-05-08")
    p = rf.reevaluate(db, post)
    assert p["status"] == "ready" and "outside the run" in p["note"]
    written = _apply(db, post)
    assert "adjudication_date" not in written
    assert _show_row(db, show)["adjudication_date"] is None


def test_date_on_a_show_without_run_dates_is_written(db):
    soc = seed_society(db, name="Tullyvin Musical Society")
    show = _show(db, soc, opening_date=None, closing_date=None)
    _apply(db, _post(db))
    assert _show_row(db, show)["adjudication_date"] == "2026-10-07"


def test_a_different_date_already_held_is_kept_and_noted(db):
    soc = seed_society(db, name="Tullyvin Musical Society")
    show = _show(db, soc, adjudication_date="2026-10-08")
    post = _post(db)
    p = rf.reevaluate(db, post)
    assert "show has 2026-10-08" in p["note"]
    _apply(db, post)
    assert _show_row(db, show)["adjudication_date"] == "2026-10-08"


def test_nothing_to_write_is_done_without_writing(db):
    soc = seed_society(db, name="Tullyvin Musical Society")
    _assign(db)
    _show(db, soc, review_url=URL, review_status="Published", adjudication_date="2026-10-07")
    post = _post(db)
    assert rf.reevaluate(db, post)["status"] == "done"
    assert _apply(db, post) == {}


def test_a_field_filled_since_the_plan_is_not_overwritten(db, monkeypatch):
    """apply re-plans, and each UPDATE is conditional on the field still
    being blank - so a moderator's edit that lands between plan and write wins."""
    soc = seed_society(db, name="Tullyvin Musical Society")
    show = _show(db, soc)
    post = _post(db)
    real_plan = rf.plan_fields

    def plan_then_someone_edits(db_, show_, post_):
        result = real_plan(db_, show_, post_)
        db_.execute("UPDATE shows SET adjudication_date = '2026-10-09' WHERE id = ?", (show,))
        return result

    monkeypatch.setattr(rf, "plan_fields", plan_then_someone_edits)
    written = _apply(db, post)
    assert "adjudication_date" not in written
    assert _show_row(db, show)["adjudication_date"] == "2026-10-09"


def test_undo_restores_only_untouched_fields_and_locks_the_post(db):
    soc = seed_society(db, name="Tullyvin Musical Society")
    show = _show(db, soc)
    _assign(db)
    post = _post(db)
    _apply(db, post)
    db.execute("UPDATE shows SET adjudication_date = '2026-10-06' WHERE id = ?", (show,))  # a person's fix
    db.commit()
    restored = rf.undo_post(db, post, "tester")
    db.commit()
    assert restored == {"review_url": None, "review_status": "None"}
    s = _show_row(db, show)
    assert (s["review_url"], s["review_status"], s["adjudication_date"]) == (None, "None", "2026-10-06")
    p = _post_row(db, post)
    assert p["match_locked"] == 1 and p["status"] == "needs_look" and p["applied_fields"] is None


def test_an_undone_post_is_not_reapplied_by_the_automatic_check(db):
    soc = seed_society(db, name="Tullyvin Musical Society")
    show = _show(db, soc)
    post = _post(db)
    _apply(db, post)
    rf.undo_post(db, post, "tester")
    db.commit()
    assert rf.reevaluate(db, post)["status"] == "needs_look"
    assert _apply(db, post, by="auto") == {}
    assert _show_row(db, show)["review_url"] is None
    # A person can still choose to apply it.
    assert "review_url" in _apply(db, post, by="tester", force=True)


def test_a_locked_post_whose_show_was_deleted_is_released(db):
    soc = seed_society(db, name="Tullyvin Musical Society")
    show = _show(db, soc)
    post = _post(db, show_id=show, match_locked=1, matched_by="tester", status="ready")
    db.execute("DELETE FROM shows WHERE id = ?", (show,))
    db.commit()
    p = rf.reevaluate(db, post)
    assert (p["status"], p["show_id"], p["match_locked"]) == ("needs_show", None, 0)


def test_a_link_already_on_another_show_is_flagged_not_trusted(db):
    """The 456 case, the other way round: the link sits on one show but the
    review reads as a different one. Nothing is written."""
    soc = seed_society(db, name="St. Patrick's Choral Society, Downpatrick")
    url = "https://www.aims.ie/post/review-anything-goes-st-patrick-s-choral-society-downpatrick"
    anything_goes = _show(db, soc, show="Anything Goes", opening_date="2026-05-12", closing_date="2026-05-16")
    shrek = _show(db, soc, show="Shrek The Musical", review_url=url, review_status="Published",
                  opening_date="2026-12-02", closing_date="2026-12-05")
    post = _post(db, url=url, title="Review: Anything Goes - St. Patrick's Choral Society, Downpatrick",
                 attended="2026-05-16")
    p = rf.reevaluate(db, post)
    assert p["status"] == "needs_look"
    assert f"on show {shrek}" in p["note"] and f"as show {anything_goes}" in p["note"]
    assert _apply(db, post) == {}


def test_a_link_on_two_shows_is_flagged(db):
    soc = seed_society(db, name="Tullyvin Musical Society")
    _show(db, soc, review_url=URL)
    _show(db, soc, show="Oliver!", review_url=URL)
    p = rf.reevaluate(db, _post(db))
    assert p["status"] == "needs_look" and "on 2 shows" in p["note"]


def test_no_match_mentions_the_publishers_suggestion(db):
    seed_society(db, name="Tullyvin Musical Society")
    p = rf.reevaluate(db, _post(db, title="Review: Shrek - TMS", hint_show_id=3104))
    assert p["status"] == "needs_show" and "suggests show 3104" in p["note"]
