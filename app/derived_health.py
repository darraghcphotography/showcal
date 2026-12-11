"""Keep the site serving when a derived-table rebuild fails.

productions and venues are rebuilt from shows/historical_results/
historical_reviews whenever their sources move, and each rebuild ends in a
verification that raises on any mismatch. Before this module, that exception
escaped the before_request hook, so one unverifiable row - a venue typed as
"?", a season typed as "2026/27", the same show twice with different
punctuation - returned 500 on every page, /admin/login included, and stopped
the app starting. The healthcheck stayed green because /robots.txt skips the
hook (code review, 10 Dec 2026, section A).

Now a failed rebuild is rolled back (the last good tables stay in place, so
pages keep working on counts that may be a little stale), recorded per app
in app.extensions, logged, shown to moderators as a banner, reported by
/healthz, and emailed once. It is retried when its source data changes, and
at least once a minute regardless, so a row corrected by hand over SQL - which
may not move the fingerprint - is still picked up without a restart.
"""

import logging
import sqlite3
import threading
import time

from . import notify

log = logging.getLogger(__name__)

RETRY_SECONDS = 60
_EXTENSION = "derived_health"


def _state(app):
    return app.extensions.setdefault(_EXTENSION, {"lock": threading.Lock(), "failures": {}})


def failures(app):
    """The open failures, oldest first: a list of dicts with name, message,
    first_seen and last_seen (epoch seconds)."""
    state = _state(app)
    with state["lock"]:
        return sorted((dict(f, name=n) for n, f in state["failures"].items()), key=lambda f: f["first_seen"])


def _record(app, name, exc, fingerprint):
    now = time.time()
    message = str(exc) or type(exc).__name__
    state = _state(app)
    with state["lock"]:
        failure = state["failures"].get(name)
        first = failure is None
        if first:
            failure = state["failures"][name] = {"first_seen": now, "emailed": False}
        failure.update(message=message, last_seen=now, last_try=now, fingerprint=fingerprint)
        send_email = not failure["emailed"] and not isinstance(exc, sqlite3.OperationalError)
        if send_email:
            failure["emailed"] = True
    if first:
        log.error("%s rebuild failed; serving the last good tables:\n%s", name, message)
    if send_email and not app.testing:
        # A thread, so a slow mail server never holds up the request that
        # happened to trip the failure.
        threading.Thread(
            target=notify.send,
            args=(
                f"ShowCal: {name} rebuild failed - site still up on the last good data",
                "A derived-table rebuild failed verification, so ShowCal is serving the last good "
                "copy of that table. Pages work, but new or edited shows may not appear in counts "
                "and lists until the offending row is corrected.\n\n"
                f"{message}\n\n"
                "The recovery steps and a read-only diagnosis script are in the code review "
                "(section A, 'If the outage happens before the fix ships').\n",
            ),
            daemon=True,
        ).start()


def _clear(app, name):
    state = _state(app)
    with state["lock"]:
        cleared = state["failures"].pop(name, None)
    if cleared is not None:
        log.warning("%s rebuild recovered", name)


def _should_try(app, name, module, db):
    """Whether to attempt a rebuild now. Free when nothing is failing - the
    fingerprint is only read while a failure is open, so a healthy request
    costs exactly what it did before this module existed."""
    state = _state(app)
    with state["lock"]:
        failure = state["failures"].get(name)
    if failure is None:
        return True
    if time.time() - failure["last_try"] >= RETRY_SECONDS:
        return True
    return _fingerprint(module, db) != failure["fingerprint"]


def _fingerprint(module, db):
    try:
        return module.fingerprint(db)
    except sqlite3.Error:
        return None


def run(app, db, name, module, *, force=False):
    """Bring one derived table up to date without ever letting a failed
    rebuild escape. `force` rebuilds unconditionally (app start); otherwise
    module.ensure_current() decides. Returns True if the table is current."""
    if not force and not _should_try(app, name, module, db):
        return False
    try:
        if force:
            module.build(db)
            db.commit()
        else:
            module.ensure_current(db)
    except Exception as exc:  # noqa: BLE001 - any failure here must not take the site down
        db.rollback()
        _record(app, name, exc, _fingerprint(module, db))
        return False
    _clear(app, name)
    return True
