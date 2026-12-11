"""Record live aims.ie review links on their shows.

The aims.ie review publisher (Darragh's separate 26/27 review workflow, kept
in Google Drive, not this repo) posts each adjudicator review to the Wix blog
and then writes review_links.json: one entry per review that is **live on
aims.ie**, naming the ShowCal show it belongs to. This script applies that
file. It is the write-back half of the publisher <-> ShowCal sync (the read
half is the id/society_id/poster_url columns on /export/shows.csv).

    {"links": [
      {"show_id": 3103, "expect_society": "Fusion Theatre Group",
       "expect_season": "26/27", "review_url": "https://www.aims.ie/post/...",
       "adjudicator": "Justin Parkes"}
    ]}

Standing rule (Darragh, 2026-11-19): a review syncs to ShowCal only AFTER it
is live on aims.ie, never before. So before writing anything, each link is
fetched and must come back 200 from an aims.ie /post/ URL; a draft, scheduled
or deleted post (Wix answers those with a 404 or a redirect elsewhere) is
reported and skipped. There is no flag to bypass that check.

Each entry is applied conservatively, the same way load_aims_ie_backfill.py
treats its links:
  - skipped if the show no longer matches (gone, or a different society/season)
  - a show with no review link gets this one, review_status 'Published', and
    review_author from the adjudicator if that is blank
  - a show already holding this exact link is left alone (safe to re-run)
  - a show holding a DIFFERENT link is never overwritten - it is reported for
    a person to check (that is how two wrong links were caught on 2026-11-12)

Usage (in the container - always pass --db, see CLAUDE.md):
    python apply_review_links.py --db /data/aims.db --json /data/review_links.json --dry-run
    python apply_review_links.py --db /data/aims.db --json /data/review_links.json
"""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

# The liveness rule lives in app/review_feed.py now, shared with the review
# inbox and sync_review_feed.py, so all three agree on what "live" means.
# Re-exported under the old names for this script's own callers and tests.
from app.review_feed import AIMS_HOSTS, USER_AGENT, fetch_live, is_aims_post_url, live_problem  # noqa: E402,F401


def apply_links(db, links, fetch, report):
    """Decide every link first, writing nothing, then write them all at once.

    Two passes on purpose. Every public page view writes to this database and
    waits at most five seconds for the lock; the first version of this loop
    wrote as it went, so its transaction held the lock across every later
    link's network fetch (dry run included), and visitors got errors for as
    long as the fetches took (code review, 2026-12-10)."""
    to_write = []
    for item in links:
        label = f"show {item.get('show_id')} ({item.get('expect_society')}, {item.get('expect_season')})"
        url = (item.get("review_url") or "").strip()

        show = db.execute(
            """
            SELECT shows.id, shows.season, shows.review_url, shows.review_author, societies.name AS society_name
            FROM shows JOIN societies ON societies.id = shows.society_id
            WHERE shows.id = ?
            """,
            (item.get("show_id"),),
        ).fetchone()
        if show is None or show["society_name"] != item.get("expect_society") or show["season"] != item.get("expect_season"):
            report["skipped_no_match"].append(f"{label}: show no longer matches")
            continue

        if show["review_url"] == url:
            report["already_applied"] += 1
            continue

        problem = live_problem(url, fetch)
        if problem:
            report["skipped_not_live"].append(f"{label}: {url} - {problem}")
            continue

        if show["review_url"]:
            report["conflicts"].append(f"{label}: has {show['review_url']}, file says {url} - left as is")
            continue

        author = show["review_author"] or (item.get("adjudicator") or "").strip() or None
        to_write.append((url, author, show["id"], label))

    for url, author, show_id, label in to_write:
        db.execute(
            "UPDATE shows SET review_url = ?, review_status = 'Published', review_author = ?, "
            "updated_at = datetime('now') WHERE id = ? AND (review_url IS NULL OR review_url = '')",
            (url, author, show_id),
        )
        report["applied"].append(f"{label}: {url}")


def main(argv=None, fetch=fetch_live):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", default=str(ROOT / "review_links.json"))
    parser.add_argument("--db", default=str(ROOT / "aims.db"))
    parser.add_argument("--dry-run", action="store_true", help="report what would change, then roll back")
    args = parser.parse_args(argv)

    links = json.loads(Path(args.json).read_text(encoding="utf-8"))["links"]
    db = sqlite3.connect(args.db)
    db.row_factory = sqlite3.Row

    report = {"applied": [], "already_applied": 0, "skipped_no_match": [], "skipped_not_live": [], "conflicts": []}
    apply_links(db, links, fetch, report)

    if args.dry_run:
        db.rollback()
    else:
        db.commit()
    db.close()

    print(("DRY RUN - nothing written. " if args.dry_run else "") + f"Database: {args.db}")
    print(f"Review links: {len(report['applied'])} applied, {report['already_applied']} already applied")
    for key in ("applied", "skipped_not_live", "conflicts", "skipped_no_match"):
        if report[key]:
            print(f"\n{key.replace('_', ' ').capitalize()} ({len(report[key])}):")
            for line in report[key]:
                print(f"  - {line}")
    return report


if __name__ == "__main__":
    main()
