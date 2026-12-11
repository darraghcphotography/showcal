# Review feed test fixtures

Stand-ins for the aims.ie blog feed and review post pages, used by
`tests/test_review_feed_*.py` and `tests/test_sync_review_feed.py`.

**These are reconstructed, not saved copies.** On 2026-12-10 aims.ie could
not be fetched from the container that wrote them (proxy), so they were built
from the live feed and pages as read through a text reader that day: the item
structure, titles, descriptions, categories and the "Adjudicator date of
attendance" line are real; the surrounding markup is a minimal guess.

Replace them with real saved copies (`curl -A "ShowCal review-link check"`
from the NAS) before automatic writing is switched on - that is the open item
in `docs/spikes.md` ("aims.ie post pages carry the date line in their raw
HTML"). The tests must still pass against the real copies.

`post_with_data_blob.html` covers the case where the review text is only in
embedded page data (escaped JSON in a script tag), not in the visible markup.
