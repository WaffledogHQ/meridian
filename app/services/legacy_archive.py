"""
Legacy archive service for API-1.4-derived configuration data.

Adobe has decommissioned Analytics API 1.4. Three feature areas have no
API 2.0 replacement: Processing Rules, Marketing Channel Rules, and ListVars.

This service keeps those pages alive:

- Data captured while API 1.4 still worked lives in a long-lived "archive
  snapshot" (under a distinct ``archive_<area>`` cache key that effectively
  never expires).
- Pages fall back progressively:
  fresh cache -> stale cache -> archive snapshot -> empty with a clear notice.
- Admins can import a snapshot manually (paste JSON, or upload a page saved
  from the Adobe admin UI for processing rules and channel rules) if
  automatic capture never happened or the data needs updating.
- ``get_with_archive`` still accepts an optional ``fetch_live`` callable, so a
  future API 2.0 endpoint for one of these areas can plug straight in.

All decision logic lives here in the service layer; routes render whatever
comes back.
"""
import json
import logging
from datetime import datetime

import requests

from app.services.admin_ui_import import (
    ADMIN_PAGE_LABELS,
    AdminPageError,
    detect_page,
    page_rsid,
    parse_admin_page,
)
from app.services.cache import CacheService, CONFIG_TTL_HOURS

logger = logging.getLogger(__name__)

# Effectively "never expires" — 20 years, expressed in hours.
ARCHIVE_TTL_HOURS = 24 * 365 * 20

# The feature areas that depend on API 1.4 with no 2.0 replacement.
# ``required_keys`` are the fields every imported row must contain — a
# lightweight sanity check that pasted JSON is the right shape for the area.
ARCHIVED_AREAS = {
    'processing_rules': {
        'label': 'Processing Rules',
        'required_keys': ['title', 'rules', 'actions'],
    },
    'channel_rules': {
        'label': 'Marketing Channel Rules',
        'required_keys': ['channel_id'],
    },
    'listvars': {
        'label': 'ListVars',
        'required_keys': ['name'],
    },
}


class LegacyArchiveService:
    """Snapshot-and-fallback wrapper around the cache for API 1.4 data.

    One instance serves one report suite (the cache namespace)::

        archive = LegacyArchiveService(cache, rsid)
        data, status = archive.get_with_archive('processing_rules')

    ``status`` describes where the data came from so templates can show the
    right freshness banner:

    - ``fresh``       — live cache or a successful API call just now
    - ``stale``       — the API failed; serving expired cache
    - ``archived``    — no cache at all; serving the long-lived snapshot
    - ``unavailable`` — nothing anywhere; caller gets an empty list
    """

    def __init__(self, cache: CacheService, rsid: str):
        self.cache = cache
        self.rsid = rsid

    # -- snapshots ----------------------------------------------------------

    @staticmethod
    def _archive_key(area: str) -> str:
        return f"archive_{area}"

    def save_snapshot(self, area: str, data: list, source: str = 'api',
                      captured_at: str = None) -> bool:
        """Save an archive snapshot of ``data`` for a feature area.

        Args:
            area:        One of the keys in ``ARCHIVED_AREAS``.
            data:        The formatted row list (same shape as the live cache key).
            source:      'api' for automatic capture, 'manual' for JSON imports,
                         'admin-ui' for saved admin UI pages.
            captured_at: ISO timestamp of when the data was *fetched* (not when
                         it was copied). Defaults to now.

        Returns:
            True if the snapshot was written. False if the cache file couldn't
            be read, so nothing was saved (``CacheService.set`` logs why).
        """
        envelope = {
            'data': data,
            'captured_at': captured_at or datetime.now().isoformat(),
            'source': source,
        }
        saved = self.cache.set(self.rsid, self._archive_key(area), envelope,
                               ttl_hours=ARCHIVE_TTL_HOURS)
        if saved is False:
            return False
        logger.info("Archived %s rows for '%s' (%s, source=%s)",
                    len(data), area, self.rsid, source)
        return True

    def get_snapshot(self, area: str) -> dict | None:
        """Return the archive envelope ({'data', 'captured_at', 'source'}) or None."""
        snapshot, _age = self.cache.get_stale(self.rsid, self._archive_key(area))
        if isinstance(snapshot, dict) and 'data' in snapshot:
            return snapshot
        return None

    def _live_key_created(self, area: str) -> str | None:
        """ISO timestamp of when the live cache key was last written, if known."""
        info = self.cache.get_info(self.rsid)
        key_info = info.get('cache_keys', {}).get(area)
        if key_info:
            return key_info.get('created')
        return None

    def _refresh_snapshot_from_live(self, area: str, data: list) -> None:
        """Copy fresh live-cache data into the archive, skipping no-op writes.

        The archive's ``captured_at`` is taken from the live key's own created
        timestamp, so provenance reflects when the data was fetched. If the
        archive already holds a snapshot from that same fetch, nothing is
        written (avoids rewriting the cache file on every page view).
        """
        live_created = self._live_key_created(area)
        existing = self.get_snapshot(area)
        if existing and live_created and existing.get('captured_at') == live_created:
            return
        self.save_snapshot(area, data, source='api', captured_at=live_created)

    # -- the main entry point ------------------------------------------------

    def get_with_archive(self, area: str, fetch_live=None) -> tuple[list, dict]:
        """Get data for a feature area, falling back through cache and archive.

        Args:
            area:       One of the keys in ``ARCHIVED_AREAS``.
            fetch_live: Optional callable that fetches fresh data. ``None``
                        (the default now that API 1.4 is gone) skips the
                        live attempt and goes straight to the fallbacks.

        Returns:
            (data, status) where status has keys ``state``
            ('fresh' | 'stale' | 'archived' | 'unavailable'), ``as_of``
            (ISO timestamp or None) and ``source`` ('api' | 'manual' | 'admin-ui' | None).
        """
        # 1. Unexpired live cache — also keep the archive up to date.
        live = self.cache.get(self.rsid, area)
        if live is not None:
            self._refresh_snapshot_from_live(area, live)
            return live, {
                'state': 'fresh',
                'as_of': self._live_key_created(area),
                'source': 'api',
            }

        if fetch_live is None:
            return self._fallback(area)

        # 2. Cache miss — try the live API. An empty list is a valid result
        #    (a report suite can legitimately have zero listvars).
        try:
            data = fetch_live()
        except requests.exceptions.RequestException as exc:
            logger.warning("Live fetch for '%s' (%s) failed: %s", area, self.rsid, exc)
            return self._fallback(area)

        self.cache.set(self.rsid, area, data, ttl_hours=CONFIG_TTL_HOURS)
        self.save_snapshot(area, data, source='api')
        return data, {
            'state': 'fresh',
            'as_of': self._live_key_created(area),
            'source': 'api',
        }

    @staticmethod
    def _stale_wins(stale_created: str | None, snapshot: dict | None) -> bool:
        """True if an expired live copy should be served instead of the archive.

        Only when it is strictly newer (#105): API 1.4 is gone, so a newer
        snapshot can only come from an import, and that must not be hidden
        by a leftover copy from before the sunset. A copy with no timestamp
        loses to a snapshot.
        """
        if snapshot is None:
            return True
        try:
            return (datetime.fromisoformat(stale_created)
                    > datetime.fromisoformat(snapshot.get('captured_at')))
        except (TypeError, ValueError):
            return False

    def _fallback(self, area: str) -> tuple[list, dict]:
        """Serve the newer of stale cache and the archive, else an empty list."""
        snapshot = self.get_snapshot(area)

        # 3. Expired-but-present cache, unless the archive is newer.
        stale_value, age = self.cache.get_stale(self.rsid, area)
        stale_created = self._live_key_created(area)
        if stale_value is not None and self._stale_wins(stale_created, snapshot):
            return stale_value, {
                'state': 'stale',
                'as_of': stale_created,
                'source': 'api',
                'age': age,
            }

        # 4. Long-lived archive snapshot.
        if snapshot is not None:
            return snapshot['data'], {
                'state': 'archived',
                'as_of': snapshot.get('captured_at'),
                'source': snapshot.get('source'),
            }

        # 5. Nothing anywhere. Return empty rather than raise: after the API
        #    sunset an error page is a dead end, while an empty listing with a
        #    clear notice points the admin at the manual import.
        return [], {'state': 'unavailable', 'as_of': None, 'source': None}

    # -- manual import & status ----------------------------------------------

    def import_snapshot(self, area: str, raw_json: str) -> tuple[bool, str]:
        """Validate and store a manually supplied snapshot.

        Accepts the formatted row shape — the same list of dicts stored under
        the live cache key (copyable from ``cache/<client>/<rsid>.json`` or a
        colleague's export), not the raw API 1.4 response envelope.

        Returns:
            (ok, message) — message is human-readable either way.
        """
        if area not in ARCHIVED_AREAS:
            return False, f"Unknown area '{area}'."

        try:
            rows = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            return False, f"Invalid JSON: {exc}"

        if not isinstance(rows, list):
            return False, "Expected a JSON list of row objects (e.g. [{...}, {...}])."

        problem = self._row_problem(area, rows)
        if problem:
            return False, problem

        label = ARCHIVED_AREAS[area]['label']
        if not self.save_snapshot(area, rows, source='manual'):
            return False, (f"Couldn't save the {label} archive: the cache file "
                           "can't be read. Nothing was changed; see the log.")
        self._drop_live_copy(area)
        return True, f"Imported {self._count(area, rows)} into the {label} archive."

    def import_admin_page(self, area: str, html: str) -> tuple[bool, str]:
        """Validate and store rules parsed from a saved admin UI page (#100).

        The page must be the right one for ``area`` and, when it names its
        report suite, the one this client is configured for — importing the
        dev suite's rules into prod by mistake would be easy otherwise. Any
        problem leaves the existing snapshot untouched.

        Returns:
            (ok, message) — message is human-readable either way.
        """
        if area not in ADMIN_PAGE_LABELS:
            label = ARCHIVED_AREAS.get(area, {}).get('label', area)
            return False, f"{label} can't be imported from an admin UI page."

        page_area = detect_page(html)
        if page_area is None:
            return False, (
                "This doesn't look like an Adobe Analytics admin page: no "
                "processing rules or marketing channel rules were found in it."
            )
        if page_area != area:
            return False, (
                f"This is the {ADMIN_PAGE_LABELS[page_area]} page, but "
                f"{ARCHIVED_AREAS[area]['label']} was selected."
            )

        rsid = page_rsid(html)
        if rsid and rsid != self.rsid:
            return False, (
                f"This page is for report suite '{rsid}', but this client "
                f"uses '{self.rsid}'."
            )

        try:
            rows = parse_admin_page(area, html)
        except AdminPageError as exc:
            return False, str(exc)

        problem = self._row_problem(area, rows)
        if problem:
            return False, problem

        label = ARCHIVED_AREAS[area]['label']
        if not self.save_snapshot(area, rows, source='admin-ui'):
            return False, (f"Couldn't save the {label} archive: the cache file "
                           "can't be read. Nothing was changed; see the log.")
        self._drop_live_copy(area)
        return True, (f"Imported {self._count(area, rows)} into the {label} archive "
                      "from the admin UI page.")

    def _drop_live_copy(self, area: str) -> None:
        """Delete the live cache key after an import (#105).

        The import is now the newest data for the area. A leftover copy from
        API 1.4 would otherwise compete with it, and nothing can refresh it.
        """
        self.cache.clear_key(self.rsid, area)

    @staticmethod
    def _count(area: str, rows: list) -> str:
        """'19 rule sets' / '1 row': channel rules are stored one row per
        rule set, but the Channel Rules page lists one row per condition, so
        "rows" would disagree with what that page shows."""
        noun = 'rule set' if area == 'channel_rules' else 'row'
        return f"{len(rows)} {noun}{'' if len(rows) == 1 else 's'}"

    @staticmethod
    def _row_problem(area: str, rows: list) -> str | None:
        """Return why ``rows`` can't be archived for ``area``, or None if they can."""
        if len(rows) == 0:
            return "The list is empty — nothing to import."

        required = ARCHIVED_AREAS[area]['required_keys']
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                return f"Row {index + 1} is not an object."
            missing = [key for key in required if key not in row]
            if missing:
                return (
                    f"Row {index + 1} is missing required field(s): "
                    f"{', '.join(missing)}. Expected the same shape as the "
                    f"'{area}' entry in a cache file."
                )
        return None

    def get_status(self, area: str) -> dict:
        """Report data freshness for a feature area without any API calls.

        Safe to call from the overview page: only reads cache files.

        Returns:
            Dict with ``state`` ('fresh' | 'stale' | 'archived' | 'unavailable'),
            ``as_of`` and ``source`` — same vocabulary as ``get_with_archive``.
        """
        info = self.cache.get_info(self.rsid)
        key_info = info.get('cache_keys', {}).get(area)

        if key_info and not key_info.get('expired'):
            return {
                'state': 'fresh',
                'as_of': key_info.get('created'),
                'source': 'api',
            }

        snapshot = self.get_snapshot(area)
        if key_info and self._stale_wins(key_info.get('created'), snapshot):
            # Live key exists but has expired — pages still serve it via the
            # stale fallback while it is newer than the archive.
            return {
                'state': 'stale',
                'as_of': key_info.get('created'),
                'source': 'api',
            }

        if snapshot is not None:
            return {
                'state': 'archived',
                'as_of': snapshot.get('captured_at'),
                'source': snapshot.get('source'),
            }

        return {'state': 'unavailable', 'as_of': None, 'source': None}
