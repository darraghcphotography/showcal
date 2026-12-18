"""sitemap.xml must be valid XML and must not point at pages the public can't see.

Live on 10 Dec 2026 the whole file failed to parse: title URLs keep a raw "&"
("Guys & Dolls"), and one bare "&" makes every search engine reject the lot.
The two hidden societies were also listed, though their pages 404.
"""
import xml.etree.ElementTree as ET

from conftest import seed_society

NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"


def _locs(client):
    resp = client.get("/sitemap.xml")
    assert resp.status_code == 200
    root = ET.fromstring(resp.get_data())  # raises on invalid XML
    return [el.text for el in root.iter(f"{NS}loc")]


def _add_award(db, show, society_id=1, society_name="Test Society"):
    db.execute(
        "INSERT INTO historical_results (year, tier, category_name, result, show, society_name, society_id, source) "
        "VALUES (2019, 'Gilbert', 'Best Overall Show', 'Nominee', ?, ?, ?, 'manual')",
        (show, society_name, society_id),
    )


def test_a_title_with_an_ampersand_keeps_the_sitemap_valid_xml(client, db):
    seed_society(db)
    _add_award(db, "Guys & Dolls")
    db.commit()

    locs = _locs(client)
    # Parsed back, the escaped "&amp;" is the real "&" again - the URL itself
    # is unchanged, only its spelling inside the XML.
    assert any("Guys" in loc and "&" in loc for loc in locs)


def test_a_hidden_society_is_not_in_the_sitemap(client, db):
    seed_society(db, id=1, name="Visible Society")
    seed_society(db, id=2, name="Hidden Society")
    db.execute("UPDATE societies SET hidden = 1 WHERE id = 2")
    db.commit()

    locs = _locs(client)
    assert any(loc.endswith("/societies/1") for loc in locs)
    assert not any(loc.endswith("/societies/2") for loc in locs)
    # Its page really is a 404 for the public, which is why it can't be listed.
    assert client.get("/societies/2").status_code == 404


def _add_show(db, show, society_id):
    db.execute(
        "INSERT INTO shows (society_id, season, region, show, source, moderation_status) "
        "VALUES (?, '25/26', 'Eastern', ?, 'import', 'approved')",
        (society_id, show),
    )
    return db.execute("SELECT last_insert_rowid()").fetchone()[0]


def test_a_hidden_societys_shows_and_own_titles_are_not_in_the_sitemap(client, db):
    seed_society(db, id=1, name="Visible Society")
    seed_society(db, id=2, name="Hidden Society")
    db.execute("UPDATE societies SET hidden = 1 WHERE id = 2")
    visible_show = _add_show(db, "Chess", 1)
    hidden_show = _add_show(db, "Hidden Only Musical", 2)
    shared_hidden_show = _add_show(db, "Chess", 2)
    db.commit()

    locs = _locs(client)
    assert any(loc.endswith(f"/shows/{visible_show}") for loc in locs)
    assert not any(loc.endswith(f"/shows/{hidden_show}") for loc in locs)
    assert not any(loc.endswith(f"/shows/{shared_hidden_show}") for loc in locs)
    # A title another society has staged keeps its page in the sitemap; one
    # only the hidden society staged does not.
    assert any(loc.endswith("/titles/Chess") for loc in locs)
    assert not any("Hidden%20Only" in loc or "Hidden Only" in loc for loc in locs)
