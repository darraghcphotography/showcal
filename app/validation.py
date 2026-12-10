"""Input rules shared by every form that writes a show.

Each form used to carry its own checks, and they differed: the society form
checked a season's shape, the admin edit form not at all; no form checked that
a venue had any letters in it; and five places looked an existing show up by
exact title. Every way the derived-table rebuild could be made to fail came
from one form lacking a check another had (code review, 10 Dec 2026, T1 and
section A). The rules live here once, so a new form can't miss one.
"""

from .season import parse_season  # noqa: F401 - re-exported: the one season rule
from .similarity import normalize_title
from .venues import normalize_venue


def clean_venue(text):
    """A venue worth storing, or None. Text with no letter or digit at all
    ('?', '-', an em dash, an ellipsis) normalises to an empty identity, which
    the venue rebuild can never link to a venue - so it is stored as no venue,
    the same as leaving the box blank."""
    if text is None:
        return None
    text = text.strip()
    if not text or not normalize_venue(text):
        return None
    return text


def find_existing_show(db, society_id, season, title, exclude_id=None):
    """The society's own show already on record for this season under the same
    title once case and punctuation are set aside ("Mamma Mia!" and "Mamma
    Mia"), or None. That pair is one production to the productions rebuild,
    which allows one shows row per production - so a second row must never be
    written, whatever the first one's moderation status, bar rejected (a
    rejected row is left out of the production key; see productions_build).

    Returns the row (id, show, moderation_status), or None. `exclude_id` is
    the row being edited, which never conflicts with itself."""
    key = normalize_title(title or "")
    if not key or society_id is None or not season:
        return None
    rows = db.execute(
        """
        SELECT id, show, moderation_status FROM shows
         WHERE society_id = ? AND season = ? AND show IS NOT NULL
           AND moderation_status != 'rejected' AND id IS NOT ?
         ORDER BY CASE moderation_status WHEN 'approved' THEN 0 ELSE 1 END, id
        """,
        (society_id, season, exclude_id),
    ).fetchall()
    for row in rows:
        if normalize_title(row["show"]) == key:
            return row
    return None


def duplicate_message(existing):
    """What a form says when find_existing_show() found a row."""
    if existing["moderation_status"] == "pending":
        return (f'"{existing["show"]}" is already waiting for approval for this society and season, '
                "so it can't be added again.")
    return (f'This society already has "{existing["show"]}" in this season. '
            "Edit that show instead of adding it again.")
