import json

from flask import abort, current_app, flash, redirect, render_template, request, url_for

from ...validation import clean_venue
from ...auth import current_user, login_required
from ...constants import REGIONS, SOCIETY_SECTIONS
from ...db import get_db
from ...search import escape_like
from ...uploads import save_poster
from . import bp
from ._shared import URL_RE, back_to
from .auth import _generate_invite_code, admin_required

# The historical-regions form's third answer, alongside a real region and
# leaving it on skip. Can't collide with a region name or with the empty string
# that means skip.
NO_REGION = "__none__"

PROFILE_URL_FIELDS = (
    ("Website", "website_url"), ("Facebook", "facebook_url"),
    ("Instagram", "instagram_url"), ("TikTok", "tiktok_url"),
    ("Other link", "other_url"),
)


@bp.route("/societies")
@login_required
def societies_list():
    q = request.args.get("q", "").strip()
    query = "SELECT * FROM societies WHERE 1=1"
    params = []
    if q:
        query += " AND name LIKE ? ESCAPE '\\'"
        escaped = escape_like(q)
        params.append(f"%{escaped}%")
    query += " ORDER BY name"
    societies = get_db().execute(query, params).fetchall()
    return render_template("admin/societies_list.html", societies=societies, q=q)


@bp.route("/societies/new", methods=("GET", "POST"))
@login_required
def new_society():
    db = get_db()

    if request.method == "POST":
        errors = []
        name = request.form.get("name", "").strip()
        region = request.form.get("region", "")
        section = request.form.get("section", "")
        section_as_of = request.form.get("section_as_of", "").strip() or None
        notes = request.form.get("notes", "").strip() or None
        default_venue = clean_venue(request.form.get("default_venue", ""))

        if not name:
            errors.append("Name is required.")
        elif db.execute("SELECT id FROM societies WHERE name = ?", (name,)).fetchone():
            errors.append("A society with that exact name already exists.")
        if region not in REGIONS:
            errors.append("Choose a valid region.")
        if section not in SOCIETY_SECTIONS:
            errors.append("Choose a valid tier.")

        if errors:
            for e in errors:
                flash(e, "error")
            return render_template(
                "admin/new_society.html", regions=REGIONS, sections=SOCIETY_SECTIONS, form=request.form
            )

        # societies.id is the stable id from the AIMS CSV export, not an
        # autoincrement column (see schema.sql) - keep manually-added societies
        # in their own id range so a future CSV re-import can never collide.
        max_id = db.execute("SELECT MAX(id) FROM societies").fetchone()[0] or 0
        new_id = max(10000, max_id + 1)

        db.execute(
            """
            INSERT INTO societies (id, name, region, section, section_as_of, notes, default_venue)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (new_id, name, region, section, section_as_of, notes, default_venue),
        )
        db.commit()
        flash(f'"{name}" added.', "success")
        return redirect(url_for("admin.edit_society", society_id=new_id))

    return render_template("admin/new_society.html", regions=REGIONS, sections=SOCIETY_SECTIONS, form={})


@bp.route("/societies/<int:society_id>/edit", methods=("GET", "POST"))
@login_required
def edit_society(society_id):
    db = get_db()
    society = db.execute("SELECT * FROM societies WHERE id = ?", (society_id,)).fetchone()
    if society is None:
        abort(404)

    if request.method == "POST":
        errors = []
        name = request.form.get("name", "").strip()
        region = request.form.get("region", "")
        section = request.form.get("section", "")
        section_as_of = request.form.get("section_as_of", "").strip() or None
        section_history = request.form.get("section_history", "").strip() or None
        notes = request.form.get("notes", "").strip() or None
        default_venue = clean_venue(request.form.get("default_venue", ""))
        hidden = 1 if request.form.get("hidden") else 0
        founded_year_raw = request.form.get("founded_year", "").strip()
        profile_fields = {
            "about": request.form.get("about", "").strip() or None,
            "website_url": request.form.get("website_url", "").strip() or None,
            "facebook_url": request.form.get("facebook_url", "").strip() or None,
            "instagram_url": request.form.get("instagram_url", "").strip() or None,
            "tiktok_url": request.form.get("tiktok_url", "").strip() or None,
            "other_url": request.form.get("other_url", "").strip() or None,
            "other_label": request.form.get("other_label", "").strip() or None,
        }

        logo_filename = society["logo_filename"]
        logo_file = request.files.get("logo")
        if logo_file and logo_file.filename:
            try:
                logo_filename = save_poster(logo_file, current_app.config["UPLOAD_DIR"])
            except ValueError as e:
                errors.append(str(e))
        elif request.form.get("remove_logo"):
            logo_filename = None

        if not name:
            errors.append("Name is required.")
        elif db.execute(
            "SELECT id FROM societies WHERE name = ? AND id != ?", (name, society_id)
        ).fetchone():
            errors.append("Another society already has that exact name.")
        if region not in REGIONS:
            errors.append("Choose a valid region.")
        if section not in SOCIETY_SECTIONS:
            errors.append("Choose a valid tier.")
        errors += [
            f"{label} must start with http:// or https://"
            for label, key in PROFILE_URL_FIELDS
            if profile_fields[key] and not URL_RE.match(profile_fields[key])
        ]

        founded_year = None
        if founded_year_raw:
            try:
                founded_year = int(founded_year_raw)
            except ValueError:
                errors.append("Founded year must be a number.")

        if errors:
            for e in errors:
                flash(e, "error")
            return render_template(
                "admin/edit_society.html", society=society, regions=REGIONS, sections=SOCIETY_SECTIONS
            )

        db.execute(
            """
            UPDATE societies SET name = ?, region = ?, section = ?,
                section_as_of = ?, section_history = ?, notes = ?, default_venue = ?, logo_filename = ?,
                about = ?, website_url = ?, facebook_url = ?, instagram_url = ?,
                tiktok_url = ?, other_url = ?, other_label = ?, hidden = ?, founded_year = ?
            WHERE id = ?
            """,
            (
                name, region, section, section_as_of, section_history, notes, default_venue, logo_filename,
                profile_fields["about"], profile_fields["website_url"], profile_fields["facebook_url"],
                profile_fields["instagram_url"], profile_fields["tiktok_url"], profile_fields["other_url"],
                profile_fields["other_label"], hidden, founded_year, society_id,
            ),
        )

        # shows.section is a deliberate snapshot (schema.sql), not a live
        # mirror - so this cascade is scoped tightly to the one season this
        # edit actually claims to speak for (section_as_of), and only to
        # shows that haven't happened yet. A show that's already run keeps
        # the section it actually ran under; a re-tiering discovered after
        # the fact (this one: 23 shows across 23 societies, all season
        # 26/27, all still to come) shouldn't rewrite settled history.
        if section != society["section"] and section_as_of:
            updated = db.execute(
                """
                UPDATE shows SET section = ?
                 WHERE society_id = ? AND season = ? AND section IS NOT NULL AND section != ?
                   AND (opening_date IS NULL OR opening_date >= date('now'))
                """,
                (section, society_id, section_as_of, section),
            ).rowcount
            if updated:
                flash(f"Also updated {updated} not-yet-run show{'s' if updated != 1 else ''} "
                      f"for {section_as_of} to match.", "success")

        db.commit()
        flash("Society updated.", "success")
        return redirect(url_for("admin.societies_list"))

    return render_template(
        "admin/edit_society.html", society=society, regions=REGIONS, sections=SOCIETY_SECTIONS
    )


@bp.route("/societies/<int:society_id>/generate-code", methods=("POST",))
@admin_required
def generate_society_code(society_id):
    db = get_db()
    society = db.execute("SELECT id FROM societies WHERE id = ?", (society_id,)).fetchone()
    if society is None:
        abort(404)
    code = _generate_invite_code(db)
    db.execute(
        "INSERT INTO invite_codes (code, society_id, created_by) VALUES (?, ?, ?)",
        (code, society_id, current_user()["username"]),
    )
    db.commit()
    flash(f'Login code for this society: "{code}" - share it with them.', "success")
    # Back to wherever this was triggered from - generating a code while
    # working down the missing-poster chasing list should not dump you on one
    # society's public page and lose your place in the list.
    return redirect(back_to(url_for("public.society_detail", society_id=society_id)))


@bp.route("/historical-societies")
@login_required
def historical_societies():
    db = get_db()
    rows = db.execute(
        """
        SELECT hsr.society_name, hsr.suggested_region, hsr.note,
               COUNT(hr.id) AS record_count
        FROM historical_society_regions hsr
        LEFT JOIN historical_results hr ON hr.society_name = hsr.society_name
        WHERE hsr.confirmed_region IS NULL AND hsr.no_region = 0
        GROUP BY hsr.society_name
        ORDER BY record_count DESC, hsr.society_name
        """
    ).fetchall()
    confirmed_count = db.execute(
        "SELECT COUNT(*) FROM historical_society_regions WHERE confirmed_region IS NOT NULL"
    ).fetchone()[0]
    no_region_count = db.execute(
        "SELECT COUNT(*) FROM historical_society_regions WHERE no_region = 1"
    ).fetchone()[0]
    return render_template(
        "admin/historical_societies.html", rows=rows, regions=REGIONS,
        confirmed_count=confirmed_count, no_region_count=no_region_count,
        no_region_value=NO_REGION,
    )


@bp.route("/historical-societies/bulk", methods=("POST",))
@login_required
def bulk_historical_societies():
    db = get_db()
    confirmed = 0
    marked_none = 0
    i = 0
    while f"name_{i}" in request.form:
        name = request.form.get(f"name_{i}", "").strip()
        region = request.form.get(f"region_{i}", "").strip()
        if name and region == NO_REGION:
            # Not a region, and not a skip: a settled answer of "there isn't
            # one". Leaves confirmed_region NULL so nothing downstream starts
            # treating it as a region - see schema.sql.
            db.execute(
                "UPDATE historical_society_regions SET no_region = 1, updated_at = datetime('now') "
                "WHERE society_name = ?",
                (name,),
            )
            marked_none += 1
        elif name and region in REGIONS:
            db.execute(
                "UPDATE historical_society_regions SET confirmed_region = ?, updated_at = datetime('now') "
                "WHERE society_name = ?",
                (region, name),
            )
            confirmed += 1
        i += 1
    db.commit()
    parts = []
    if confirmed:
        parts.append(f"confirmed a region for {confirmed} society name(s)")
    if marked_none:
        parts.append(f"marked {marked_none} as having no region")
    if parts:
        flash(f"Done - {', '.join(parts)}.", "success")
    else:
        flash("No changes selected.", "warning")
    return redirect(url_for("admin.historical_societies"))


def _match_society_exact(db, society_raw):
    """Same exact-match convention as load_historical_reviews.py's
    match_society - the raw name as printed, then the part before a comma
    (some issues append a location that isn't part of the society's actual
    name on record)."""
    for candidate in (society_raw, society_raw.split(",")[0].strip()):
        row = db.execute("SELECT id FROM societies WHERE name = ?", (candidate,)).fetchone()
        if row:
            return row["id"]
    return None


@bp.route("/society-corrections")
@login_required
def society_corrections():
    """One-time review queue for society_gate_suggestions.json - proposed
    historical_reviews.society_raw corrections from the extractor-society-
    gate branch's fix (see ROADMAP.md's "Near-identical-society audit").
    Generated offline (needs PyMuPDF and the PDF archive, neither available
    here), not recomputed live - this page only cross-references it against
    the real database and lets a moderator approve or reject each one.
    Nothing is applied automatically."""
    db = get_db()
    with open(current_app.config["SOCIETY_CORRECTIONS_PATH"], encoding="utf-8") as f:
        all_suggestions = json.load(f)

    dismissed = {
        (r["source_issue"], r["show_raw"], r["adjudicator"])
        for r in db.execute(
            "SELECT source_issue, show_raw, adjudicator FROM dismissed_society_corrections"
        ).fetchall()
    }

    actionable = []
    dismissed_count = 0
    stale_count = 0
    for s in all_suggestions:
        key = (s["source_issue"], s["show_raw"], s["adjudicator"])
        if key in dismissed:
            dismissed_count += 1
            continue
        row = db.execute(
            """
            SELECT historical_reviews.id AS review_id, historical_reviews.moderation_status
            FROM historical_reviews
            JOIN adjudicators ON adjudicators.id = historical_reviews.adjudicator_id
            WHERE historical_reviews.source_issue = ? AND historical_reviews.show_raw = ?
              AND adjudicators.name = ? AND historical_reviews.society_raw = ?
            """,
            (s["source_issue"], s["show_raw"], s["adjudicator"], s["old_society_raw"]),
        ).fetchone()
        # No matching row left with the *old* value means this one's already
        # been handled some other way (or was never loaded into this
        # database) - nothing actionable here, not an error.
        if row is None:
            stale_count += 1
            continue
        entry = dict(s)
        entry["review_id"] = row["review_id"]
        entry["already_approved"] = row["moderation_status"] == "approved"
        actionable.append(entry)

    return render_template(
        "admin/society_corrections.html", suggestions=actionable,
        total_suggested=len(all_suggestions), dismissed_count=dismissed_count, stale_count=stale_count,
    )


@bp.route("/society-corrections/apply", methods=("POST",))
@login_required
def apply_society_corrections():
    db = get_db()
    applied = 0
    dismissed = 0
    i = 0
    while f"review_id_{i}" in request.form:
        review_id = request.form.get(f"review_id_{i}", "")
        new_value = request.form.get(f"new_value_{i}", "").strip()
        source_issue = request.form.get(f"source_issue_{i}", "")
        show_raw = request.form.get(f"show_raw_{i}", "")
        adjudicator = request.form.get(f"adjudicator_{i}", "")
        decision = request.form.get(f"decision_{i}", "skip")

        if decision == "approve" and review_id and new_value:
            # society_raw/society_id are internal citation fields, never
            # rendered publicly - an approved review's public society comes
            # from historical_reviews.show_id -> shows.society_id instead
            # (set once, at moderation time), which this never touches. Safe
            # to correct regardless of moderation_status - unlike review_text
            # (load_historical_reviews.py's caution), there's no moderator-
            # authored content here to accidentally clobber.
            society_id = _match_society_exact(db, new_value)
            db.execute(
                "UPDATE historical_reviews SET society_raw = ?, society_id = ? WHERE id = ?",
                (new_value, society_id, review_id),
            )
            applied += 1
        elif decision == "dismiss" and source_issue and show_raw and adjudicator:
            db.execute(
                "INSERT OR IGNORE INTO dismissed_society_corrections (source_issue, show_raw, adjudicator) "
                "VALUES (?, ?, ?)",
                (source_issue, show_raw, adjudicator),
            )
            dismissed += 1
        i += 1

    db.commit()
    parts = []
    if applied:
        parts.append(f"corrected {applied}")
    if dismissed:
        parts.append(f"dismissed {dismissed}")
    flash(", ".join(parts).capitalize() + "." if parts else "No changes selected.", "success" if parts else "warning")
    return redirect(url_for("admin.society_corrections"))


# Fields the coverage grid tracks. Each is either present on the society row,
# or a gap a moderator can either fill or mark "checked, nothing to get".
# Order is the column order in society_checklist.html.
CHECKLIST_FIELDS = ("about", "venue", "social", "web", "logo", "founded")

LIFECYCLE_STATUSES = ("Active", "Dormant", "Closed", "Out of scope", "Unverified")

# Statuses that mean "not worth chasing". Sorted to the bottom of the grid and
# excluded from the dashboard counter - a wound-up society is a settled answer,
# not an outstanding job, the same distinction MISSING_DATES_WHERE draws.
LIFECYCLE_DONE = ("Closed", "Out of scope")


def _is_chaseable(row):
    """Whether this society's gaps are worth counting as outstanding work.

    An explicit lifecycle_status is the answer where one has been given;
    otherwise section == 'Inactive' stands in, so the counter is not dominated
    by defunct societies nobody intends to chase."""
    status = row["society"]["lifecycle_status"]
    if status:
        return status not in LIFECYCLE_DONE
    return row["society"]["section"] != "Inactive"


def _society_coverage(db):
    """One row per society with its gaps worked out, most-chaseable first.

    Every column is derived from data already on the row or countable from
    shows - nothing here is a new field to maintain. The counts come from two
    grouped queries rather than per-society lookups: this page renders every
    society on the site, and a per-row query here is the shape that took the
    site down once already (ROADMAP, 19 Aug).
    """
    societies = db.execute("SELECT * FROM societies ORDER BY name").fetchall()

    show_counts = {
        r["society_id"]: r
        for r in db.execute(
            """
            SELECT society_id,
                   COUNT(*) AS shows,
                   SUM(CASE WHEN opening_date >= date('now') THEN 1 ELSE 0 END) AS upcoming,
                   SUM(CASE WHEN opening_date >= date('now') AND poster_filename IS NOT NULL
                            THEN 1 ELSE 0 END) AS upcoming_posters
              FROM shows
             WHERE moderation_status = 'approved' AND show IS NOT NULL
             GROUP BY society_id
            """
        )
    }

    checked = {}
    for r in db.execute("SELECT society_id, field FROM society_field_checked"):
        checked.setdefault(r["society_id"], set()).add(r["field"])

    rows = []
    for s in societies:
        counts = show_counts.get(s["id"])
        seen = checked.get(s["id"], set())

        present = {
            "about": bool(s["about"]),
            "venue": bool(s["default_venue"]),
            "social": bool(s["facebook_url"] or s["instagram_url"] or s["tiktok_url"]),
            "web": bool(s["website_url"] or s["other_url"]),
            "logo": bool(s["logo_filename"]),
            "founded": s["founded_year"] is not None,
        }
        # A gap is only a gap while nobody has looked. "Checked, nothing to
        # get" is an answer, so it stops counting - otherwise a society with
        # genuinely no website keeps this grid permanently unfinished.
        gaps = [f for f in CHECKLIST_FIELDS if not present[f] and f not in seen]

        rows.append({
            "society": s,
            "shows": (counts["shows"] if counts else 0),
            "upcoming": (counts["upcoming"] if counts else 0) or 0,
            "upcoming_posters": (counts["upcoming_posters"] if counts else 0) or 0,
            "present": present,
            "checked": seen,
            "gaps": gaps,
            "gap_count": len(gaps),
        })

    # Active societies with the most to fix first; settled ones last. Within a
    # group, more gaps before fewer, then by name so the order is stable.
    #
    # section == 'Inactive' counts as settled while no lifecycle_status has
    # been set. Without that the whole top of the grid is defunct panto
    # companies with six gaps and no shows - they sort first precisely
    # because nobody will ever fill them in, which is the opposite of what
    # this page is for. An explicit lifecycle_status always wins over the
    # fallback, so marking one Active pulls it back up.
    def sort_key(r):
        status = r["society"]["lifecycle_status"]
        if status:
            settled = status in LIFECYCLE_DONE
        else:
            settled = r["society"]["section"] == "Inactive"
        return (
            1 if settled else 0,
            -r["gap_count"],
            r["society"]["name"],
        )

    rows.sort(key=sort_key)
    return rows


# Human labels for the filter dropdown, so it reads "Founding year" rather
# than "founded". Keys match CHECKLIST_FIELDS.
CHECKLIST_FIELD_LABELS = {
    "about": "About text", "venue": "Default venue", "social": "Social link",
    "web": "Website", "logo": "Logo", "founded": "Founding year",
}

# Column headings. Deliberately not derived from the labels above - the first
# word of "Default venue" is "Default", which reads as nothing at all.
CHECKLIST_FIELD_HEADS = {
    "about": "About", "venue": "Venue", "social": "Social",
    "web": "Web", "logo": "Logo", "founded": "Founded",
}


def _filter_checklist(rows, args):
    """Narrow the grid. Every filter here exists to let a moderator work one
    kind of gap at a time - the way this job is actually done is "let me fill
    in founding years for an hour", not "let me fix one society completely".
    """
    region = args.get("region", "")
    status = args.get("status", "")
    section = args.get("section", "")
    missing = args.get("missing", "")
    outstanding = args.get("outstanding", "")
    upcoming = args.get("upcoming", "")
    q = args.get("q", "").strip()

    if region in REGIONS:
        rows = [r for r in rows if r["society"]["region"] == region]
    if status:
        rows = [r for r in rows if (r["society"]["lifecycle_status"] or "Unverified") == status]
    if section in SOCIETY_SECTIONS:
        rows = [r for r in rows if r["society"]["section"] == section]
    if missing in CHECKLIST_FIELDS:
        # Still an open gap on that field specifically - not merely absent,
        # since "checked, nothing to get" is an answer.
        rows = [r for r in rows if missing in r["gaps"]]
    if outstanding == "1":
        rows = [r for r in rows if r["gap_count"] and _is_chaseable(r)]
    elif outstanding == "0":
        rows = [r for r in rows if not r["gap_count"]]
    if upcoming == "1":
        rows = [r for r in rows if r["upcoming"]]
    if q:
        needle = q.lower()
        rows = [r for r in rows if needle in r["society"]["name"].lower()]
    return rows


@bp.route("/society-checklist")
@login_required
def society_checklist():
    db = get_db()
    rows = _filter_checklist(_society_coverage(db), request.args)

    open_rows = [r for r in rows if r["gap_count"] and _is_chaseable(r)]
    return render_template(
        "admin/society_checklist.html",
        rows=rows,
        fields=CHECKLIST_FIELDS,
        field_labels=CHECKLIST_FIELD_LABELS,
        field_heads=CHECKLIST_FIELD_HEADS,
        statuses=LIFECYCLE_STATUSES,
        regions=REGIONS,
        sections=SOCIETY_SECTIONS,
        selected=request.args,
        any_filter=any(request.args.get(k) for k in
                       ("region", "status", "section", "missing", "outstanding", "upcoming", "q")),
        open_count=len(open_rows),
        total_gaps=sum(r["gap_count"] for r in open_rows),
    )


@bp.route("/society-checklist/save", methods=("POST",))
@login_required
def save_society_checklist():
    """Apply every change made on the grid in one go.

    This replaced a form per cell - a select that submitted on change, and a
    button per gap dot - each of which round-tripped and re-rendered all 195
    rows. Working down a column meant a full page load per click, and the grid
    re-sorts as gaps close, so the row you were about to click had moved by the
    time the page came back. Darragh, 2026-09-02: make several changes and save
    at the end.

    Only the rows and cells the page actually rendered are reconciled. That is
    what `rows` and `editable` carry, and it is the whole correctness question
    here: an unchecked checkbox is indistinguishable from one that was never on
    the page, so without them, saving while filtered to one region would clear
    every "checked, nothing to get" on every society not shown.
    """
    db = get_db()
    user = current_user()
    username = user["username"] if user else None

    rendered_ids = set()
    for raw in request.form.getlist("rows"):
        try:
            rendered_ids.add(int(raw))
        except ValueError:
            abort(400)

    if not rendered_ids:
        flash("Nothing to save.", "warning")
        return redirect(back_to(url_for("admin.society_checklist")))

    known = {
        r["id"]: r["lifecycle_status"]
        for r in db.execute(
            "SELECT id, lifecycle_status FROM societies WHERE id IN "
            f"({','.join('?' * len(rendered_ids))})",
            tuple(rendered_ids),
        )
    }
    if set(known) != rendered_ids:
        abort(404)

    # --- lifecycle status -------------------------------------------------
    status_changes = 0
    for society_id in rendered_ids:
        submitted = request.form.get(f"status-{society_id}", "").strip()
        if submitted and submitted not in LIFECYCLE_STATUSES:
            abort(400)
        if (submitted or None) != known[society_id]:
            db.execute(
                "UPDATE societies SET lifecycle_status = ? WHERE id = ?",
                (submitted or None, society_id),
            )
            status_changes += 1

    # --- "checked, nothing to get" ---------------------------------------
    # `editable` is one "<id>:<field>" per gap cell that was rendered. A cell
    # for a field already on record is not editable and never appears here, so
    # its state cannot be disturbed.
    editable = set()
    for raw in request.form.getlist("editable"):
        society_raw, _, field = raw.partition(":")
        if field not in CHECKLIST_FIELDS:
            abort(400)
        try:
            society_id = int(society_raw)
        except ValueError:
            abort(400)
        if society_id not in rendered_ids:
            abort(400)
        editable.add((society_id, field))

    already = {
        (r["society_id"], r["field"])
        for r in db.execute("SELECT society_id, field FROM society_field_checked")
    }
    wanted = {
        pair for pair in editable
        if request.form.get(f"checked-{pair[0]}-{pair[1]}")
    }

    to_add = wanted - already
    to_remove = (editable & already) - wanted

    for society_id, field in to_add:
        db.execute(
            "INSERT OR IGNORE INTO society_field_checked (society_id, field, checked_by) "
            "VALUES (?, ?, ?)",
            (society_id, field, username),
        )
    for society_id, field in to_remove:
        db.execute(
            "DELETE FROM society_field_checked WHERE society_id = ? AND field = ?",
            (society_id, field),
        )

    db.commit()

    parts = []
    if status_changes:
        parts.append(f"{status_changes} status{'' if status_changes == 1 else 'es'} updated")
    if to_add:
        parts.append(f"{len(to_add)} marked checked")
    if to_remove:
        parts.append(f"{len(to_remove)} unmarked")
    flash(", ".join(parts).capitalize() + "." if parts else "No changes to save.",
          "success" if parts else "warning")
    return redirect(back_to(url_for("admin.society_checklist")))
