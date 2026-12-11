"""Review links and adjudication dates from aims.ie, without the spreadsheet.

The retired season spreadsheet used to carry each show's review link and the
date the adjudicator attended. Both now come from the review itself: every
review published on aims.ie names its show and society in the title
("Review: Shrek The Musical - Tullyvin Musical Society"), its adjudicator,
section and season in the description, and opens with "Adjudicator date of
attendance: 7th October 2026".

One pipeline, three ways in:

    blog feed (sync)  ─┐
    pasted post link  ─┼─> read the LIVE post page -> match to exactly one show
    publisher's file  ─┘        -> fill blank fields only -> record what was written

Standing rule (Darragh, 2026-11-19): a review reaches ShowCal only after it is
live on aims.ie, never before. Every route ends at the live post page, which
must answer 200 from an aims.ie /post/ address - the same check
apply_review_links.py has always made - so a draft or scheduled post cannot be
written. The feed itself only ever lists published posts.

Matching (find_show) needs season, society and title to agree, and exactly one
show to fit. Tested 2026-12-10 against the 302 old aims.ie posts in
aims_ie_backfill.json: it never chose a wrong show (see
tests/test_review_feed_match.py, which keeps that as a standing check).

Writing (plan_fields / apply_post) never overwrites: a show that already has a
different link, or is marked "Not adjudicated", waits for a person. A date the
review gives outside the show's run is held back, never written.

Two things about the live database shape how this module writes:
  * every public page view writes to the database, and a writer waits at most
    five seconds for the lock (app/__init__.py track_pageview, app/db.py), so
    all network reads happen BEFORE a write transaction opens, and the
    transaction itself is milliseconds long;
  * this module is used both by the web app and by sync_review_feed.py, which
    runs in its own container without the app, so nothing here touches Flask.
"""
import email.utils
import html
import json
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import urlparse

from .clock import utcnow_iso
from .similarity import normalize_title
from .society_names import is_same_society

FEED_URL = "https://www.aims.ie/blog-feed.xml"
AIMS_HOSTS = {"aims.ie", "www.aims.ie"}
USER_AGENT = "ShowCal review-link check"
TIMEOUT = 15
MAX_BYTES = 2 * 1024 * 1024

# Wix serves at most this many posts in the feed, news included, and it can't
# be raised. If none of the feed is older than the last good check, posts may
# have scrolled off in between (22 reviews went out on 20 August 2026).
FEED_LIMIT = 20

# A post that names no season is matched against shows whose run ended in this
# many days before it was published. The slowest of 300 older reviews took
# 196 days from visit to post.
NO_SEASON_WINDOW_DAYS = 400

# Pages read per run. Anything left over is picked up by the next run.
DEFAULT_MAX_PAGES = 25

STATUSES = ("new", "not_live", "needs_show", "needs_look", "ready", "done", "ignored")
WRITABLE_FIELDS = ("review_url", "review_status", "review_author", "adjudication_date")


# ---------------------------------------------------------------- addresses

def is_aims_url(url):
    parsed = urlparse(url or "")
    return parsed.scheme == "https" and (parsed.hostname or "").lower() in AIMS_HOSTS


def is_aims_post_url(url):
    return is_aims_url(url) and urlparse(url).path.startswith("/post/")


def normalize_post_url(url):
    """The one canonical form of an aims.ie post address, or None. aims.ie and
    www.aims.ie are the same site (one live link lacks the www), and a query
    string or trailing slash doesn't make it a different post."""
    url = (url or "").strip()
    if not is_aims_post_url(url):
        return None
    path = urlparse(url).path.rstrip("/")
    if path == "/post":
        return None
    return "https://www.aims.ie" + path


# ---------------------------------------------------------------- fetching

class _AimsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only within aims.ie. Returning None makes urllib raise
    HTTPError with the 3xx status, which reads as "not live"."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_aims_url(newurl):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_page(url, timeout=TIMEOUT):
    """(status, final_url, text) for a GET of an aims.ie address. Refuses any
    other host before making a request, never follows a redirect off aims.ie,
    and reads at most MAX_BYTES. Network errors raise; callers treat them as
    "not live"."""
    if not is_aims_url(url):
        raise ValueError(f"not an https aims.ie address: {url!r}")
    opener = urllib.request.build_opener(_AimsOnlyRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                raise ValueError(f"{url} is larger than {MAX_BYTES} bytes")
            charset = resp.headers.get_content_charset() or "utf-8"
            return resp.status, resp.geturl(), body.decode(charset, "replace")
    except urllib.error.HTTPError as e:
        return e.code, url, ""


def fetch_live(url, timeout=20):
    """(status, final_url) for a GET of url, following redirects. Kept with this
    exact shape for apply_review_links.py and its tests."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.geturl()
    except urllib.error.HTTPError as e:
        return e.code, url


def _not_live_reason(status, final_url):
    if status != 200:
        return f"not live on aims.ie (HTTP {status})"
    if not is_aims_post_url(final_url):
        return f"not live on aims.ie (redirected to {final_url})"
    return None


def live_problem(url, fetch):
    """None if url is a live aims.ie post, else a short reason it isn't.
    `fetch` returns (status, final_url[, text]) - both fetchers above fit."""
    if not is_aims_post_url(url):
        return "not an https aims.ie /post/ URL"
    try:
        status, final_url = fetch(url)[:2]
    except Exception as e:  # network error, timeout, DNS
        return f"could not be fetched ({e.__class__.__name__})"
    return _not_live_reason(status, final_url)


# ---------------------------------------------------------------- parsing

_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"',
                         "–": "-", "—": "-", "\xa0": " "})


def _fold(text):
    """Unescape (twice: the feed double-escapes '&' as '&#38;') and fold curly
    quotes, dashes and non-breaking spaces to plain ASCII."""
    text = html.unescape(html.unescape(text or ""))
    return " ".join(text.translate(_QUOTES).split())


def _rfc822_to_iso(value):
    try:
        dt = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.isoformat()


def _iso_to_naive_utc(value):
    try:
        dt = datetime.fromisoformat((value or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.isoformat()


def parse_feed(xml_text):
    """Every item in the blog feed, news included, as dicts. The feed is
    published by aims.ie, but it is still outside input: a document that
    declares a DTD or entities is refused rather than expanded."""
    if re.search(r"<!(DOCTYPE|ENTITY)", xml_text or "", re.I):
        raise ValueError("feed declares a DTD or entities")
    root = ET.fromstring(xml_text)
    if root.tag.lower() != "rss" or root.find("channel") is None:
        raise ValueError(f"not an RSS feed (root element {root.tag!r})")
    items = []
    for item in root.iter("item"):
        items.append({
            "title": _fold(item.findtext("title")),
            "link": (item.findtext("link") or "").strip(),
            "description": _fold(item.findtext("description")),
            "categories": [_fold(c.text) for c in item.findall("category") if c.text],
            "published_at": _rfc822_to_iso((item.findtext("pubDate") or "").strip()),
        })
    return items


def parse_title(title):
    """Every way the post title can be read as (show, society).

    "Review: <Show> - <Society>" is the publisher's style since 2026. A show or
    society can itself contain " - " ("The Band - The Take That Musical"), so
    each split is offered and find_show keeps whichever fits exactly one show.
    The older "<Show> as presented by <Society>" style has one reading."""
    t = _fold(title)
    m = re.match(r"(?i)^review\s*:\s*(.+)$", t)
    if m:
        body = m.group(1)
        parts = body.split(" - ")
        return [(" - ".join(parts[:i]).strip(), " - ".join(parts[i:]).strip())
                for i in range(1, len(parts))]
    m = re.match(r"(?i)^(.+?)\s+as presented by\s+(.+)$", t)
    if m:
        return [(m.group(1).strip(), m.group(2).strip())]
    return []


def season_from_label(text):
    """'2026/27', '2026-2027' or '26/27' -> '26/27', or None."""
    text = text or ""
    for pattern in (r"\b(?:19|20)(\d{2})\s*[/-]\s*(?:19|20)?(\d{2})\b", r"\b(\d{2})/(\d{2})\b"):
        for a, b in re.findall(pattern, text):
            if (int(a) + 1) % 100 == int(b):
                return f"{a}/{b}"
    return None


def parse_description(description, categories=()):
    """Reviewer, section and season from the post description ("Justin Parkes
    reviews Tullyvin Musical Society's Shrek The Musical at ... Sullivan
    section, Northern Region, 2026/27.") and the feed categories."""
    d = _fold(description)
    reviewer = None
    m = re.match(r"^([A-Z][\w'.-]*(?:\s+[A-Z][\w'.-]*){0,3})\s+reviews\s", d)
    if m:
        reviewer = m.group(1)
    section = None
    for source in [d, *categories]:
        m = re.search(r"\b(Gilbert|Sullivan)\b", source or "")
        if m:
            section = m.group(1)
            break
    season = season_from_label(" ".join(categories)) or season_from_label(d)
    return {"reviewer": reviewer, "section": section, "season": season}


_MONTHS = {name: i for i, name in enumerate(
    ("january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"), start=1)}
_ATTENDED_RE = re.compile(
    r"(?i)date\s+of\s+attendance(?:\W|\\n|\\u00a0){0,12}?"
    r"(\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?[A-Za-z]+,?\s+\d{4})"
)


def parse_attended(text):
    """'7th October 2026' / '16th of May 2026' -> '2026-10-07'. Anything that
    isn't a real calendar date in that shape returns None."""
    m = re.match(r"^\s*(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([A-Za-z]+),?\s+(\d{4})\s*$", text or "")
    if not m or m.group(2).lower() not in _MONTHS:
        return None
    try:
        return date(int(m.group(3)), _MONTHS[m.group(2).lower()], int(m.group(1))).isoformat()
    except ValueError:
        return None


class _MetaParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = {}
        self.title = None
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            a = dict(attrs)
            key = (a.get("property") or a.get("name") or "").lower()
            if key and "content" in a and key not in self.meta:
                self.meta[key] = a["content"] or ""
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title and self.title is None:
            self.title = data


def parse_post_page(page_html):
    """Title, description, publish time and the date attended from a post page.

    The date is searched for in the whole document with tags removed - visible
    text and embedded page data alike - so it does not depend on how Wix lays
    the page out, only on the review's own labelled line."""
    parser = _MetaParser()
    try:
        parser.feed(page_html or "")
    except Exception:  # malformed markup: keep whatever was read
        pass
    meta = parser.meta
    text = html.unescape(re.sub(r"<[^>]+>", " ", page_html or ""))
    m = _ATTENDED_RE.search(text.translate(_QUOTES))
    attended_raw = " ".join(m.group(1).split()) if m else None
    return {
        "title": _fold(meta.get("og:title") or parser.title or ""),
        "description": _fold(meta.get("og:description") or meta.get("description") or ""),
        "published_at": _iso_to_naive_utc(meta.get("article:published_time")),
        "attended_raw": attended_raw,
        "attended_date": parse_attended(attended_raw) if attended_raw else None,
    }


# ---------------------------------------------------------------- matching

def title_key(title):
    """Looser than normalize_title, on purpose and only here: drops "The
    Musical", a leading "The", and reads "&" as "and". Safe because it is only
    ever compared within one society and one season, and find_show still
    demands a single answer (normalize_title stays exact - see its docstring)."""
    t = _fold(title)
    t = re.sub(r"(?i)\bthe musical\b", " ", t)
    t = t.replace("&", " and ")
    key = normalize_title(t)
    return re.sub(r"^the ", "", key)


def titles_agree(a, b):
    """Same show title, or one is the other plus a subtitle ("The Band" vs
    "The Band - The Take That Musical")."""
    a, b = title_key(a), title_key(b)
    if not a or not b:
        return False
    if a == b:
        return True
    shorter, longer = sorted((a, b), key=len)
    return len(shorter) >= 4 and longer.startswith(shorter + " ")


_CANDIDATE_SQL = """
    SELECT shows.id, shows.show, shows.season, shows.section, shows.opening_date, shows.closing_date,
           societies.name AS society_name
    FROM shows JOIN societies ON societies.id = shows.society_id
    WHERE shows.moderation_status = 'approved'
      AND shows.show IS NOT NULL AND trim(shows.show) != ''
      AND shows.source != 'historical'
"""


def _candidates(db, season, published_at):
    if season:
        return db.execute(_CANDIDATE_SQL + " AND shows.season = ?", (season,)).fetchall()
    if not published_at:
        return []
    published = date.fromisoformat(published_at[:10])
    earliest = (published - timedelta(days=NO_SEASON_WINDOW_DAYS)).isoformat()
    return db.execute(
        _CANDIDATE_SQL + " AND COALESCE(shows.closing_date, shows.opening_date) BETWEEN ? AND ?",
        (earliest, published.isoformat()),
    ).fetchall()


def find_show(db, title, season, published_at):
    """(show_id, None) when exactly one show fits the post, else (None, reason)."""
    readings = parse_title(title)
    if not readings:
        return None, "the title isn't in a recognised review style"
    pool = _candidates(db, season, published_at)
    if not pool:
        return None, "no shows to compare against" + ("" if season else " (the post names no season)")
    found = {}
    for show_raw, society_raw in readings:
        for s in pool:
            if titles_agree(show_raw, s["show"]) and is_same_society(society_raw, s["society_name"]):
                found[s["id"]] = s
    if len(found) == 1:
        return next(iter(found)), None
    if not found:
        return None, "no show fits the society, title and season"
    names = ", ".join(f"{s['show']} (show {sid})" for sid, s in sorted(found.items()))
    return None, f"{len(found)} shows fit: {names}"


def shows_with_link(db, post_url):
    """Ids of shows whose review_url is this post, in any spelling."""
    slug = urlparse(post_url).path
    rows = db.execute(
        "SELECT id, review_url FROM shows WHERE review_url LIKE ?", ("%" + slug + "%",)
    ).fetchall()
    return [r["id"] for r in rows if normalize_post_url(r["review_url"]) == post_url]


def assigned_adjudicators(db, season, section):
    return [r["name"] for r in db.execute(
        """
        SELECT adjudicators.name FROM adjudicator_assignments
        JOIN adjudicators ON adjudicators.id = adjudicator_assignments.adjudicator_id
        WHERE adjudicator_assignments.season = ? AND adjudicator_assignments.section = ?
        """,
        (season, section),
    )]


def plan_fields(db, show, post):
    """What applying this post to this show would write, given the show as it
    stands now: (writes, notes, blocker). writes maps field -> new value;
    notes are things held back for a person; a blocker means nothing may be
    written at all and the post needs a look."""
    current_url = normalize_post_url(show["review_url"]) if show["review_url"] else None
    if show["review_url"] and current_url != post["post_url"]:
        return {}, [], f"show {show['id']} already links to {show['review_url']}"
    if show["review_status"] == "Not adjudicated":
        return {}, [], f"show {show['id']} is marked Not adjudicated"

    writes, notes = {}, []
    if not show["review_url"]:
        writes["review_url"] = post["post_url"]
        if show["review_status"] != "Published":
            writes["review_status"] = "Published"

    reviewer = (post["reviewer_raw"] or "").strip()
    if reviewer and not (show["review_author"] or "").strip():
        assigned = assigned_adjudicators(db, show["season"], show["section"])
        # The show page already credits the one assigned adjudicator, with a
        # link to their page, while review_author is blank; typing the same
        # name would replace that link with plain text.
        if not (len(assigned) == 1 and assigned[0].casefold() == reviewer.casefold()):
            writes["review_author"] = reviewer

    attended = post["attended_date"]
    if attended:
        opening, closing = show["opening_date"], show["closing_date"] or show["opening_date"]
        if show["adjudication_date"]:
            if show["adjudication_date"] != attended:
                notes.append(f"review says attended {attended}; show has {show['adjudication_date']}")
        elif opening and not (opening <= attended <= closing):
            notes.append(f"review says attended {attended}, outside the run {opening} to {closing}")
        else:
            writes["adjudication_date"] = attended
    elif post["attended_raw"]:
        notes.append(f"date attended {post['attended_raw']!r} could not be read")
    return writes, notes, None


_SHOW_SQL = """
    SELECT id, show, season, section, opening_date, closing_date, review_url, review_status,
           review_author, adjudication_date
    FROM shows WHERE id = ?
"""


def evaluate(db, post, force=False):
    """Match and plan one post. Returns the columns to update on
    aims_review_posts; writes nothing to shows.

    A locked post (a person matched it, or undid it) is left exactly as it is
    unless force=True, which is how a person's own action re-plans it - so an
    undone apply can never be re-applied by the hourly check. The one
    exception is a locked post whose show has been deleted: it is released
    back to the matcher."""
    if post["status"] in ("ignored", "not_live"):
        return {}
    show_id, matched_by = post["show_id"], post["matched_by"]
    show = db.execute(_SHOW_SQL, (show_id,)).fetchone() if show_id else None

    if post["match_locked"] and not force:
        if show_id and show is None:
            return {"show_id": None, "matched_by": None, "match_locked": 0, "status": "needs_show",
                    "note": f"show {show_id} no longer exists"}
        return {}

    if not post["match_locked"] or show is None:
        linked = shows_with_link(db, post["post_url"])
        rule_id, reason = find_show(db, post["title_raw"], post["season"], post["published_at"])
        if len(linked) > 1:
            return {"show_id": None, "matched_by": None, "status": "needs_look",
                    "note": f"this link is on {len(linked)} shows: {', '.join(map(str, linked))}"}
        if linked:
            if rule_id is not None and rule_id != linked[0]:
                return {"show_id": linked[0], "matched_by": "existing link", "status": "needs_look",
                        "note": f"the link is on show {linked[0]} but the review reads as show {rule_id}"}
            show_id, matched_by = linked[0], "existing link"
        elif rule_id is not None:
            show_id, matched_by = rule_id, "rule"
        else:
            hint = f"; the publisher's file suggests show {post['hint_show_id']}" if post["hint_show_id"] else ""
            return {"show_id": None, "matched_by": None, "status": "needs_show", "note": reason + hint}
        show = db.execute(_SHOW_SQL, (show_id,)).fetchone()

    writes, notes, blocker = plan_fields(db, show, post)
    if blocker:
        return {"show_id": show_id, "matched_by": matched_by, "status": "needs_look", "note": blocker}
    status = "ready" if writes else "done"
    return {"show_id": show_id, "matched_by": matched_by, "status": status, "note": "; ".join(notes) or None}


def _update_post(db, post_id, cols):
    if not cols:
        return
    assignments = ", ".join(f"{k} = ?" for k in cols)
    db.execute(f"UPDATE aims_review_posts SET {assignments} WHERE id = ?", (*cols.values(), post_id))


def _post(db, post_id):
    return db.execute("SELECT * FROM aims_review_posts WHERE id = ?", (post_id,)).fetchone()


def reevaluate(db, post_id, force=False):
    post = _post(db, post_id)
    cols = evaluate(db, post, force=force)
    _update_post(db, post_id, cols)
    return _post(db, post_id)


# ---------------------------------------------------------------- writing

def apply_post(db, post_id, by, force=False):
    """Write a ready post's fields to its show. Re-plans against the show as it
    is now, and each UPDATE is conditional on the field still being blank, so
    an edit made since the plan is never overwritten. Returns the fields
    written ({} if none). Caller commits."""
    post = reevaluate(db, post_id, force=force)
    if post["status"] != "ready":
        return {}
    show = db.execute(_SHOW_SQL, (post["show_id"],)).fetchone()
    writes, _, blocker = plan_fields(db, show, post)
    if blocker or not writes:
        return {}
    written = {}
    now = utcnow_iso()
    for field in WRITABLE_FIELDS:
        if field not in writes:
            continue
        if field == "review_status" and "review_url" in writes and "review_url" not in written:
            continue  # the link didn't go in after all, so neither does Published
        value = writes[field]
        guard = ("(review_status IS NULL OR review_status != 'Not adjudicated')" if field == "review_status"
                 else f"({field} IS NULL OR trim({field}) = '')")
        cur = db.execute(
            f"UPDATE shows SET {field} = ?, updated_at = ? WHERE id = ? AND {guard}",
            (value, now, show["id"]),
        )
        if cur.rowcount:
            written[field] = [show[field], value]
    _update_post(db, post_id, {
        "status": "done", "applied_fields": json.dumps(written), "applied_at": now, "applied_by": by,
    })
    return written


def undo_post(db, post_id, by):
    """Take back what apply_post wrote: each field returns to its old value only
    while the show still holds the value written. Locks the post so the
    automatic matcher can't re-apply it. Returns the fields restored. Caller
    commits."""
    post = _post(db, post_id)
    if post is None or not post["applied_fields"]:
        return {}
    applied = json.loads(post["applied_fields"])
    restored = {}
    now = utcnow_iso()
    for field, (old, new) in applied.items():
        if field not in WRITABLE_FIELDS:
            continue
        cur = db.execute(
            f"UPDATE shows SET {field} = ?, updated_at = ? WHERE id = ? AND {field} IS ?",
            (old, now, post["show_id"], new),
        )
        if cur.rowcount:
            restored[field] = old
    _update_post(db, post_id, {
        "status": "needs_look", "match_locked": 1, "applied_fields": None, "applied_at": None,
        "applied_by": None, "note": f"undone by {by}",
    })
    return restored


# ---------------------------------------------------------------- recording

def _known(db):
    return {r["post_url"]: r for r in db.execute("SELECT * FROM aims_review_posts")}


def _record(db, url, via, info, now, hint_show_id=None):
    """Insert or refresh one post from what was just read. `info` may be None
    (page not live). Never changes a post a person set aside."""
    existing = db.execute("SELECT * FROM aims_review_posts WHERE post_url = ?", (url,)).fetchone()
    if existing is None:
        db.execute(
            "INSERT INTO aims_review_posts (post_url, found_via, first_seen_at, hint_show_id) VALUES (?, ?, ?, ?)",
            (url, via, now, hint_show_id),
        )
        existing = db.execute("SELECT * FROM aims_review_posts WHERE post_url = ?", (url,)).fetchone()
    elif hint_show_id and not existing["hint_show_id"]:
        db.execute("UPDATE aims_review_posts SET hint_show_id = ? WHERE id = ?", (hint_show_id, existing["id"]))
    if existing["status"] == "ignored":
        return existing["id"]
    if info is None:
        _update_post(db, existing["id"], {
            "status": "not_live", "fetch_failures": existing["fetch_failures"] + 1,
        })
        return existing["id"]
    if info.get("problem"):
        _update_post(db, existing["id"], {
            "status": "not_live", "note": info["problem"], "fetch_failures": existing["fetch_failures"] + 1,
        })
        return existing["id"]
    desc = parse_description(info.get("description"), info.get("categories") or ())
    cols = {
        "title_raw": info.get("title") or existing["title_raw"],
        "description_raw": info.get("description") or existing["description_raw"],
        "categories": ", ".join(info.get("categories") or ()) or existing["categories"],
        "season": desc["season"] or existing["season"],
        "section": desc["section"] or existing["section"],
        "reviewer_raw": desc["reviewer"] or existing["reviewer_raw"],
        "attended_raw": info.get("attended_raw") or existing["attended_raw"],
        "attended_date": info.get("attended_date") or existing["attended_date"],
        "published_at": info.get("published_at") or existing["published_at"],
        "last_checked_at": now,
        "fetch_failures": 0,
    }
    if existing["status"] in ("new", "not_live"):
        cols["status"] = "new"
        cols["note"] = None
    _update_post(db, existing["id"], cols)
    return existing["id"]


def read_post(url, fetch, feed_item=None):
    """Everything known about one post, from its live page (plus the feed item
    when there is one). Network only - no database. Returns a dict, with
    'problem' set when the page is not live."""
    if not is_aims_post_url(url):
        return {"problem": "not an https aims.ie /post/ URL"}
    try:
        status, final_url, text = fetch(url)
    except Exception as e:  # network error, timeout, DNS, oversized page
        return {"problem": f"could not be fetched ({e.__class__.__name__})"}
    problem = _not_live_reason(status, final_url)
    if problem:
        return {"problem": problem}
    page = parse_post_page(text)
    item = feed_item or {}
    return {
        "title": item.get("title") or page["title"],
        "description": item.get("description") or page["description"],
        "categories": item.get("categories") or [],
        "published_at": item.get("published_at") or page["published_at"],
        "attended_raw": page["attended_raw"],
        "attended_date": page["attended_date"],
    }


def _is_review_item(item):
    return bool(parse_title(item["title"])) or any(c.lower() == "reviews" for c in item["categories"])


def sync(db, fetch=fetch_page, extra_urls=(), file_links=(), apply=None, by="auto",
         read_feed=True, max_pages=DEFAULT_MAX_PAGES):
    """One whole check. Network first, then one short write transaction.

    extra_urls: pasted post addresses. file_links: entries from the review
    publisher's review_links.json ({"review_url", "show_id", ...}); their show
    ids are hints only. apply: write ready posts in this run (None = follow
    the stored automatic-writing switch). Returns a report dict; the caller
    commits or rolls back."""
    now = utcnow_iso()
    report = {"feed_ok": None, "feed_error": None, "overflow": False, "recorded": 0, "not_live": [],
              "applied": [], "needs_show": [], "needs_look": [], "ready": [], "held": [], "skipped_pages": 0}

    # --- 1. read (no write transaction is open during any of this) ---
    known = _known(db)
    state = db.execute("SELECT * FROM review_feed_state WHERE id = 1").fetchone()
    to_read = {}  # url -> (via, feed_item)

    if read_feed:
        try:
            status, _, text = fetch(FEED_URL)
            if status != 200:
                raise ValueError(f"HTTP {status}")
            items = parse_feed(text)
            report["feed_ok"] = True
        except Exception as e:
            items = []
            report["feed_ok"] = False
            report["feed_error"] = f"the aims.ie feed could not be read ({e.__class__.__name__}: {e})"
        if items and state is not None and state["last_ok_at"] and len(items) >= FEED_LIMIT:
            oldest = min((i["published_at"] for i in items if i["published_at"]), default=None)
            if oldest and oldest > state["last_ok_at"]:
                report["overflow"] = True
        for item in items:
            url = normalize_post_url(item["link"])
            if url and _is_review_item(item) and url not in known:
                to_read[url] = ("feed", item)

    hints = {}
    for raw in extra_urls:
        url = normalize_post_url(raw)
        if url is None:
            report["not_live"].append(f"{raw}: not an https aims.ie /post/ address")
        elif url not in known or known[url]["status"] == "not_live":
            to_read.setdefault(url, ("link", None))
    for entry in file_links:
        url = normalize_post_url(entry.get("review_url"))
        if url is None:
            continue
        if entry.get("show_id"):
            hints[url] = entry["show_id"]
        if url not in known or known[url]["status"] == "not_live":
            to_read.setdefault(url, ("file", None))
    for url, row in known.items():
        if row["status"] == "not_live":
            to_read.setdefault(url, (row["found_via"], None))
    # Shows that already carry a link but have no adjudication date: read the
    # review once to fill the date in.
    for row in db.execute(
        """
        SELECT review_url FROM shows
        WHERE review_url LIKE '%aims.ie/post/%'
          AND (adjudication_date IS NULL OR adjudication_date = '')
          AND moderation_status = 'approved' AND source != 'historical'
        ORDER BY id DESC
        """
    ):
        url = normalize_post_url(row["review_url"])
        if url and url not in known:
            to_read.setdefault(url, ("show", None))

    pages = {}
    for url, (via, item) in to_read.items():
        if len(pages) >= max_pages:
            report["skipped_pages"] += 1
            continue
        pages[url] = (via, read_post(url, fetch, item))

    # --- 2. write: one short transaction ---
    db.execute("BEGIN IMMEDIATE")
    if db.execute("SELECT 1 FROM review_feed_state WHERE id = 1").fetchone() is None:
        db.execute("INSERT INTO review_feed_state (id) VALUES (1)")
    touched = set()
    for url, (via, info) in pages.items():
        post_id = _record(db, url, via, info, now, hint_show_id=hints.get(url))
        touched.add(post_id)
        report["recorded"] += 1
        if info.get("problem"):
            report["not_live"].append(f"{url}: {info['problem']}")
    for url, show_id in hints.items():
        if url not in pages:
            db.execute("UPDATE aims_review_posts SET hint_show_id = ? WHERE post_url = ? AND hint_show_id IS NULL",
                       (show_id, url))

    auto = db.execute("SELECT auto_apply FROM review_feed_state WHERE id = 1").fetchone()["auto_apply"]
    do_apply = bool(auto) if apply is None else apply
    for post in db.execute(
        "SELECT * FROM aims_review_posts WHERE status NOT IN ('ignored', 'not_live') ORDER BY id"
    ).fetchall():
        if post["status"] == "done" and post["id"] not in touched and post["show_id"] is not None and \
                db.execute("SELECT 1 FROM shows WHERE id = ?", (post["show_id"],)).fetchone():
            continue  # settled; nothing new to say about it
        post = reevaluate(db, post["id"])
        label = f"{post['title_raw'] or post['post_url']}"
        if post["status"] == "ready" and do_apply:
            written = apply_post(db, post["id"], by)
            if written:
                report["applied"].append(f"{label} -> show {post['show_id']}: " + ", ".join(
                    f"{k} = {v[1]}" for k, v in written.items()))
            post = _post(db, post["id"])
        if post["status"] in ("needs_show", "needs_look", "ready"):
            report[post["status"]].append(f"{label}: {post['note'] or 'ready to apply'}")
        if post["note"] and post["status"] == "done" and post["id"] in touched:
            report["held"].append(f"{label} (show {post['show_id']}): {post['note']}")

    summary = (f"{len(report['applied'])} applied, {len(report['ready'])} ready, "
               f"{len(report['needs_show'])} need a show, {len(report['needs_look'])} need a look, "
               f"{len(report['not_live'])} not live")
    state_cols = {"last_checked_at": now, "last_summary": summary,
                  "last_error": report["feed_error"]}
    if report["feed_ok"]:
        state_cols["last_ok_at"] = now
    db.execute(
        "UPDATE review_feed_state SET " + ", ".join(f"{k} = ?" for k in state_cols) + " WHERE id = 1",
        tuple(state_cols.values()),
    )
    report["summary"] = summary
    return report


def tables_exist(db):
    names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    return {"aims_review_posts", "review_feed_state"} <= names
