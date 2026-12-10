"""One ordinary form entry must never take the whole site down (code review,
10 Dec 2026, section A).

Before these guards, any row the derived-table rebuild could not verify - a
venue typed as "?", a season typed as "2026/27", the same show twice with
different punctuation - returned 500 on every page, /admin/login included,
stopped the app starting, and left the healthcheck green. Covered here:

  A1  a failed rebuild is rolled back and the site keeps serving
  A2  a venue with no letter or digit is stored as no venue
  A3  a second row for the same production is refused on every write path
  A4  only a real 'yy/yy' season is accepted
  A5  /healthz proves the database answers and reports a failing rebuild
  C7  the season dropdown reaches the oldest season on record
"""
import time

import pytest

from app import create_app, derived_health
from app.season import parse_season, season_range
from app.validation import clean_venue, find_existing_show
from conftest import seed_invite_code, seed_society, seed_user


def login(client, user_id):
    with client.session_transaction() as sess:
        sess["user_id"] = user_id


def society_login(client, code_id):
    with client.session_transaction() as sess:
        sess["society_code_id"] = code_id


def insert_show(db, show, season="26/27", venue=None, status="approved", society_id=1):
    db.execute(
        "INSERT INTO shows (society_id, season, region, show, venue, moderation_status, source, updated_at) "
        "VALUES (?, ?, 'Eastern', ?, ?, ?, 'submission', datetime('now', '+' || "
        "(SELECT COUNT(*) FROM shows) || ' seconds'))",
        (society_id, season, show, venue, status),
    )
    db.commit()


def site_up(client):
    return [client.get(path).status_code for path in ("/", "/societies", "/admin/login")] == [200, 200, 200]


def expire_retry_window(app):
    for failure in app.extensions["derived_health"]["failures"].values():
        failure["last_try"] -= derived_health.RETRY_SECONDS + 1


# ------------------------------------------------------------------ A1, A5

def test_a_row_the_rebuild_cannot_verify_leaves_the_site_up(app, client, db):
    seed_society(db)
    # Written straight to the table, bypassing every form check - the way a
    # bad row would still arrive today (an old script, a hand edit).
    insert_show(db, "Carousel", season="2026/27")

    assert site_up(client)
    assert client.get("/healthz").get_json() == {"status": "degraded", "failing_rebuilds": ["productions"]}

    user_id = seed_user(db, role="admin")
    login(client, user_id)
    assert "could not be rebuilt" in client.get("/admin/").get_data(as_text=True)


def test_the_banner_is_for_moderators_only(app, client, db):
    seed_society(db)
    insert_show(db, "Carousel", season="2026/27")
    assert "could not be rebuilt" not in client.get("/").get_data(as_text=True)


def test_the_site_recovers_once_the_row_is_corrected(app, client, db):
    seed_society(db)
    insert_show(db, "Carousel", season="2026/27")
    client.get("/")
    assert derived_health.failures(app)

    db.execute("UPDATE shows SET season = '26/27' WHERE season = '2026/27'")
    db.commit()
    expire_retry_window(app)

    assert site_up(client)
    assert client.get("/healthz").get_json()["status"] == "ok"
    assert derived_health.failures(app) == []


def test_a_failing_rebuild_is_not_retried_on_every_request(app, client, db, monkeypatch):
    seed_society(db)
    insert_show(db, "Carousel", season="2026/27")
    client.get("/")

    from app import productions_build
    calls = []
    real = productions_build.ensure_current
    monkeypatch.setattr(productions_build, "ensure_current", lambda d: calls.append(1) or real(d))
    for _ in range(5):
        client.get("/")
    assert calls == []


def test_the_app_starts_with_a_bad_row_already_present(tmp_path):
    config = {"TESTING": True, "DATABASE": str(tmp_path / "t.db"), "SECRET_KEY": "x",
              "WTF_CSRF_ENABLED": False, "UPLOAD_DIR": str(tmp_path / "up")}
    first = create_app(config)
    with first.app_context():
        from app.db import get_db
        db = get_db()
        seed_society(db)
        insert_show(db, "Mamma Mia!", status="pending")
        insert_show(db, "Mamma Mia", status="pending")

    second = create_app(config)  # used to raise VerificationError here
    assert [f["name"] for f in derived_health.failures(second)] == ["productions"]
    assert site_up(second.test_client())


def test_healthz_reports_ok_and_is_not_counted_as_a_page_view(client, db):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "ok", "failing_rebuilds": []}
    assert db.execute("SELECT COUNT(*) FROM page_views WHERE path = '/healthz'").fetchone()[0] == 0


def test_the_container_healthcheck_polls_healthz():
    from pathlib import Path
    compose = (Path(__file__).resolve().parent.parent / "docker-compose.yml").read_text()
    assert "localhost:8000/healthz" in compose


# ------------------------------------------------------------------ A2

@pytest.mark.parametrize("raw", ["?", "-", "—", "…", "  ", ""])
def test_a_venue_with_no_letter_or_digit_is_no_venue(raw):
    assert clean_venue(raw) is None


@pytest.mark.parametrize("raw", ["TBC", "Town Hall, Navan", "glór", "1"])
def test_a_real_venue_is_kept(raw):
    assert clean_venue(raw) == raw


def test_an_old_punctuation_venue_no_longer_fails_the_rebuild(client, db):
    seed_society(db)
    insert_show(db, "Oklahoma", venue="?")
    assert site_up(client)
    assert client.get("/healthz").get_json()["status"] == "ok"


def test_society_form_stores_a_question_mark_venue_as_blank(client, db):
    society_id = seed_society(db)
    society_login(client, seed_invite_code(db, code="brave-otter-12", society_id=society_id))
    resp = client.post("/society/shows/new", data={
        "season": "26/27", "show": "Oklahoma", "venue": "?", "confirm_new_title": "1"})
    assert resp.status_code == 302
    assert db.execute("SELECT venue FROM shows").fetchone()["venue"] is None


def test_a_question_mark_default_venue_is_never_saved_or_copied(client, db):
    society_id = seed_society(db)
    login(client, seed_user(db, role="admin"))
    client.post(f"/admin/societies/{society_id}/edit", data={
        "name": "Test Society", "region": "Eastern", "section": "Gilbert", "default_venue": "?"})
    assert db.execute("SELECT default_venue FROM societies").fetchone()[0] is None

    client.post("/admin/venues/save", data={"society_id": str(society_id), "venue": "-"})
    assert db.execute("SELECT default_venue FROM societies").fetchone()[0] is None

    # A default saved before this fix is still not copied onto a new show.
    db.execute("UPDATE societies SET default_venue = '?'")
    db.commit()
    society = client.application.test_client()
    society_login(society, seed_invite_code(db, code="brave-otter-13", society_id=society_id))
    society.post("/society/shows/new", data={"season": "26/27", "show": "Annie", "confirm_new_title": "1"})
    assert db.execute("SELECT venue FROM shows WHERE show = 'Annie'").fetchone()["venue"] is None
    assert site_up(client)


# ------------------------------------------------------------------ A3

def test_find_existing_show_ignores_case_and_punctuation(db):
    seed_society(db)
    insert_show(db, "Mamma Mia!", status="pending")
    assert find_existing_show(db, 1, "26/27", "MAMMA MIA")["show"] == "Mamma Mia!"
    assert find_existing_show(db, 1, "25/26", "Mamma Mia") is None
    assert find_existing_show(db, 2, "26/27", "Mamma Mia") is None


def test_a_rejected_row_does_not_block_a_later_real_one(client, db):
    society_id = seed_society(db)
    insert_show(db, "Mamma Mia!", status="rejected")
    assert find_existing_show(db, society_id, "26/27", "Mamma Mia") is None

    society_login(client, seed_invite_code(db, code="brave-otter-12", society_id=society_id))
    resp = client.post("/society/shows/new", data={"season": "26/27", "show": "Mamma Mia", "confirm_new_title": "1"})
    assert resp.status_code == 302
    assert site_up(client)
    assert client.get("/healthz").get_json()["status"] == "ok"


def test_public_submit_refuses_a_second_copy_waiting_for_approval(client, db):
    seed_society(db)
    insert_show(db, "Mamma Mia!", status="pending")
    with client.session_transaction() as sess:
        sess["invite_code_id"] = seed_invite_code(db, code="AIMS-GEN01")
    resp = client.post("/submit/new", data={
        "society": "Test Society", "season": "26/27", "show": "Mamma Mia", "adjudicated": "no",
        "confirm_new_title": "1"})
    assert resp.status_code == 200
    assert "already waiting for approval" in resp.get_data(as_text=True)
    assert db.execute("SELECT COUNT(*) FROM shows").fetchone()[0] == 1
    assert site_up(client)


def test_society_add_edit_and_bulk_refuse_the_same_production(client, db):
    society_id = seed_society(db)
    insert_show(db, "Oliver!")
    insert_show(db, "Annie")
    society_login(client, seed_invite_code(db, code="brave-otter-12", society_id=society_id))

    resp = client.post("/society/shows/new", data={
        "season": "26/27", "show": "Oliver", "confirm_new_title": "1", "confirm_double_count": "1"})
    assert resp.status_code == 200

    annie = db.execute("SELECT id FROM shows WHERE show = 'Annie'").fetchone()["id"]
    resp = client.post(f"/society/shows/{annie}/edit", data={"season": "26/27", "show": "OLIVER"})
    assert resp.status_code == 200
    assert db.execute("SELECT show FROM shows WHERE id = ?", (annie,)).fetchone()["show"] == "Annie"

    resp = client.post("/society/shows/bulk", data={
        "season_0": "25/26", "show_0": "Cats", "season_1": "25/26", "show_1": "Cats!",
        "confirm_0": "1", "confirm_1": "1"})
    assert resp.status_code == 200
    assert db.execute("SELECT COUNT(*) FROM shows WHERE show LIKE 'Cats%'").fetchone()[0] == 0
    assert site_up(client)


def test_a_show_can_still_be_saved_under_its_own_title(client, db):
    society_id = seed_society(db)
    insert_show(db, "Oliver!")
    show_id = db.execute("SELECT id FROM shows").fetchone()["id"]
    society_login(client, seed_invite_code(db, code="brave-otter-12", society_id=society_id))
    resp = client.post(f"/society/shows/{show_id}/edit", data={"season": "26/27", "show": "Oliver!", "venue": "Gaiety"})
    assert resp.status_code == 302


def test_admin_add_and_edit_refuse_the_same_production(client, db):
    society_id = seed_society(db)
    insert_show(db, "Oliver!")
    insert_show(db, "Annie")
    login(client, seed_user(db, role="admin"))
    resp = client.post(f"/admin/societies/{society_id}/shows/new", data={
        "season": "26/27", "region": "Eastern", "show": "Oliver", "review_status": "None"})
    assert resp.status_code == 200
    annie = db.execute("SELECT id FROM shows WHERE show = 'Annie'").fetchone()["id"]
    resp = client.post(f"/admin/shows/{annie}/edit", data={
        "season": "26/27", "region": "Eastern", "show": "oliver", "review_status": "None"})
    assert resp.status_code == 200
    assert db.execute("SELECT COUNT(*) FROM shows").fetchone()[0] == 2
    assert site_up(client)


def test_approving_a_review_attaches_it_to_the_show_whatever_the_punctuation(client, db):
    society_id = seed_society(db)
    insert_show(db, "Oliver!", season="19/20")
    show_id = db.execute("SELECT id FROM shows").fetchone()["id"]
    db.execute(
        "INSERT INTO historical_reviews (season, tier, show_raw, society_raw, review_text, society_id, flag) "
        "VALUES ('19/20', 'Gilbert', 'OLIVER', 'Test Society', 'Lovely.', ?, 'no_show_match')",
        (society_id,),
    )
    db.commit()
    review_id = db.execute("SELECT id FROM historical_reviews").fetchone()["id"]
    login(client, seed_user(db, role="admin"))
    resp = client.post(f"/admin/historical-reviews/{review_id}/approve")
    assert resp.status_code == 302
    assert db.execute("SELECT show_id FROM historical_reviews").fetchone()["show_id"] == show_id
    assert db.execute("SELECT COUNT(*) FROM shows").fetchone()[0] == 1
    assert site_up(client)


# ------------------------------------------------------------------ A4

@pytest.mark.parametrize("raw", ["2026/27", "26-27", "26/7", "26/28", "TBC", "", None])
def test_only_a_real_season_parses(raw):
    assert parse_season(raw) is None


def test_admin_edit_refuses_a_malformed_season(client, db):
    seed_society(db)
    insert_show(db, "Annie")
    show_id = db.execute("SELECT id FROM shows").fetchone()["id"]
    login(client, seed_user(db, role="admin"))
    for bad in ("2026/27", "26-27", "26/7", "TBC"):
        resp = client.post(f"/admin/shows/{show_id}/edit", data={
            "season": bad, "region": "Eastern", "show": "Annie", "review_status": "None"})
        assert resp.status_code == 200
        assert "Season must be in the form YY/YY" in resp.get_data(as_text=True)
    assert db.execute("SELECT season FROM shows").fetchone()["season"] == "26/27"
    assert site_up(client)


def test_society_form_refuses_26_28(client, db):
    society_id = seed_society(db)
    society_login(client, seed_invite_code(db, code="brave-otter-12", society_id=society_id))
    resp = client.post("/society/shows/new", data={"season": "26/28", "show": "Annie", "confirm_new_title": "1"})
    assert resp.status_code == 200
    assert db.execute("SELECT COUNT(*) FROM shows").fetchone()[0] == 0


def test_the_season_fixer_refuses_a_malformed_season(client, db):
    seed_society(db)
    insert_show(db, "Annie")
    show_id = db.execute("SELECT id FROM shows").fetchone()["id"]
    login(client, seed_user(db, role="admin"))
    client.post("/admin/shows/date-anomalies", data={"action": "fix_season", "show_id": show_id, "target_season": "2026/27"})
    assert db.execute("SELECT season FROM shows").fetchone()["season"] == "26/27"


# ------------------------------------------------------------------ C7

def test_season_range_reaches_the_oldest_show(db):
    seed_society(db)
    insert_show(db, "Annie", season="26/27")
    insert_show(db, "Brigadoon", season="85/86")
    seasons = season_range(db)
    assert seasons[0] == "27/28"
    assert seasons[-1] == "85/86"
    assert "99/00" in seasons and "10/11" in seasons
    assert len(seasons) == len(set(seasons))


def test_season_range_never_goes_before_1950_and_never_hangs(db):
    seed_society(db)
    db.execute("INSERT INTO historical_results (year, show, source) VALUES (1912, 'The Mikado', 'manual')")
    insert_show(db, "TBC show", season="TBC")  # malformed: sorts after every real season as text
    started = time.time()
    seasons = season_range(db)
    assert time.time() - started < 1
    assert seasons[-1] == "50/51"
    assert len(seasons) == len(set(seasons))


def test_the_society_edit_form_keeps_an_old_season_selected(client, db):
    society_id = seed_society(db)
    insert_show(db, "Annie", season="26/27")
    insert_show(db, "Brigadoon", season="85/86")
    show_id = db.execute("SELECT id FROM shows WHERE show = 'Brigadoon'").fetchone()["id"]
    society_login(client, seed_invite_code(db, code="brave-otter-12", society_id=society_id))
    body = client.get(f"/society/shows/{show_id}/edit").get_data(as_text=True)
    assert 'value="85/86" selected' in body
