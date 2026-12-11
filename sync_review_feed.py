"""Pick up review links and adjudication dates from reviews live on aims.ie.

The command half of app/review_feed.py (see that module for the rules). One
run reads the aims.ie blog feed, reads each review post it hasn't seen,
matches every post to exactly one show and records the result in
aims_review_posts. It writes to a show only when told to:

  * --apply writes every clean match in this run;
  * without it, clean matches are written only if automatic writing has been
    switched on (review_feed_state.auto_apply, off until a person turns it on).

Fields already filled on a show are never overwritten, and a review is never
recorded until its page is live on aims.ie (Darragh's standing rule,
2026-11-19).

--db is required, unlike the older scripts: a forgotten --db there silently
creates and reports success against an empty database inside the container.

Usage (in the container):
    python sync_review_feed.py --db /data/aims.db --dry-run --apply   # rehearse
    python sync_review_feed.py --db /data/aims.db                     # record and match only
    python sync_review_feed.py --db /data/aims.db --apply             # and write clean matches
    python sync_review_feed.py --db /data/aims.db --url https://www.aims.ie/post/...
    python sync_review_feed.py --db /data/aims.db --json /data/review_links.json
"""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app import review_feed  # noqa: E402


def main(argv=None, fetch=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", required=True, help="path to aims.db (in the container: /data/aims.db)")
    parser.add_argument("--dry-run", action="store_true", help="do everything, then roll back")
    parser.add_argument("--apply", action="store_true", help="write clean matches in this run")
    parser.add_argument("--url", action="append", default=[], help="a review post address to read (repeatable)")
    parser.add_argument("--json", help="the review publisher's review_links.json")
    parser.add_argument("--no-feed", action="store_true", help="skip the blog feed (only --url/--json)")
    parser.add_argument("--max-pages", type=int, default=review_feed.DEFAULT_MAX_PAGES)
    args = parser.parse_args(argv)

    if not Path(args.db).is_file():
        print(f"No database at {args.db} - nothing done.")
        return 2

    file_links = []
    if args.json:
        file_links = json.loads(Path(args.json).read_text(encoding="utf-8")).get("links", [])

    db = sqlite3.connect(args.db, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout = 5000")
    try:
        if not review_feed.tables_exist(db):
            # First run after a deploy can beat the web app's schema update.
            print("The review tables aren't in this database yet (the web app adds them on startup). "
                  "Nothing done; try again later.")
            return 0
        report = review_feed.sync(
            db,
            fetch=fetch or review_feed.fetch_page,
            extra_urls=args.url,
            file_links=file_links,
            apply=True if args.apply else None,
            by="sync_review_feed.py",
            read_feed=not args.no_feed,
            max_pages=args.max_pages,
        )
        if args.dry_run:
            db.rollback()
        else:
            db.commit()
    finally:
        db.close()

    print(("DRY RUN - nothing written. " if args.dry_run else "") + f"Database: {args.db}")
    if report["feed_error"]:
        print(f"WARNING: {report['feed_error']}")
    if report["overflow"]:
        print("WARNING: every post in the feed is newer than the last good check, so some reviews may have "
              "been missed. Paste their links or load the publisher's review_links.json.")
    print(f"Pages read: {report['recorded']}" + (f" ({report['skipped_pages']} left for the next run)"
                                                  if report["skipped_pages"] else ""))
    print(f"Summary: {report['summary']}")
    for key, heading in (("applied", "Written"), ("ready", "Ready to apply"), ("needs_show", "Need a show"),
                         ("needs_look", "Need a look"), ("held", "Held back for a person"),
                         ("not_live", "Not live")):
        if report[key]:
            print(f"\n{heading} ({len(report[key])}):")
            for line in report[key]:
                print(f"  - {line}")
    return report


if __name__ == "__main__":
    result = main()
    sys.exit(result if isinstance(result, int) else 0)
