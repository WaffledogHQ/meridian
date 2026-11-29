"""
Tests for LegacyArchiveService (app/services/legacy_archive.py).

Covers the snapshot-and-fallback behaviour that keeps API-1.4-derived pages
(processing rules, channel rules, listvars) alive past the August 2026 sunset:

- save_snapshot / get_snapshot roundtrip and envelope shape
- get_with_archive: fresh cache, successful fetch, stale fallback,
  archive fallback, unavailable
- import_snapshot: validation of manually pasted JSON
- get_status: freshness classification without API calls

Uses a real CacheService against tmp_path — no Flask context, no network.
"""
import json

import pytest
import requests

from app.services.cache import CacheService
from app.services.legacy_archive import (
    ARCHIVE_TTL_HOURS,
    ARCHIVED_AREAS,
    LegacyArchiveService,
)

RSID = "testsuite"
AREA = "processing_rules"

SAMPLE_ROWS = [
    {"ruleNum": 1, "title": "Section A", "rules": "if x", "matchOn": "all",
     "actions": "set eVar1", "comment": "note"},
]


@pytest.fixture
def cache(tmp_path):
    return CacheService(cache_dir=str(tmp_path))


@pytest.fixture
def archive(cache):
    return LegacyArchiveService(cache, RSID)


def _expire_key(cache, key):
    """Rewrite a key's metadata so it is already expired."""
    metadata = cache._load_metadata(RSID)
    metadata['keys'][key]['ttl_hours'] = -1
    cache._save_metadata(RSID, metadata)


class TestSnapshots:
    def test_save_and_get_roundtrip(self, archive):
        archive.save_snapshot(AREA, SAMPLE_ROWS, source='api')

        snapshot = archive.get_snapshot(AREA)
        assert snapshot['data'] == SAMPLE_ROWS
        assert snapshot['source'] == 'api'
        assert snapshot['captured_at']  # ISO timestamp string

    def test_snapshot_uses_archive_ttl(self, archive, cache):
        archive.save_snapshot(AREA, SAMPLE_ROWS)

        info = cache.get_info(RSID)
        key_info = info['cache_keys'][f'archive_{AREA}']
        assert key_info['ttl_hours'] == ARCHIVE_TTL_HOURS

    def test_get_snapshot_returns_none_when_absent(self, archive):
        assert archive.get_snapshot(AREA) is None

    def test_explicit_captured_at_is_stored(self, archive):
        archive.save_snapshot(AREA, SAMPLE_ROWS, captured_at='2026-01-01T00:00:00')
        assert archive.get_snapshot(AREA)['captured_at'] == '2026-01-01T00:00:00'


class TestGetWithArchive:
    def test_fresh_cache_hit(self, archive, cache):
        cache.set(RSID, AREA, SAMPLE_ROWS)

        def fetch_live():
            raise AssertionError("must not fetch when cache is fresh")

        data, status = archive.get_with_archive(AREA, fetch_live)
        assert data == SAMPLE_ROWS
        assert status['state'] == 'fresh'
        assert status['as_of'] is not None

    def test_fresh_cache_hit_refreshes_archive(self, archive, cache):
        cache.set(RSID, AREA, SAMPLE_ROWS)

        archive.get_with_archive(AREA, lambda: [])

        snapshot = archive.get_snapshot(AREA)
        assert snapshot['data'] == SAMPLE_ROWS
        assert snapshot['source'] == 'api'

    def test_repeat_hits_do_not_rewrite_archive(self, archive, cache, monkeypatch):
        cache.set(RSID, AREA, SAMPLE_ROWS)
        archive.get_with_archive(AREA, lambda: [])

        calls = []
        monkeypatch.setattr(
            archive, 'save_snapshot',
            lambda *a, **kw: calls.append(a),
        )
        archive.get_with_archive(AREA, lambda: [])
        assert calls == []

    def test_cache_miss_fetches_and_snapshots(self, archive, cache):
        data, status = archive.get_with_archive(AREA, lambda: SAMPLE_ROWS)

        assert data == SAMPLE_ROWS
        assert status['state'] == 'fresh'
        # Both the live key and the archive were written.
        assert cache.get(RSID, AREA) == SAMPLE_ROWS
        assert archive.get_snapshot(AREA)['data'] == SAMPLE_ROWS

    def test_empty_list_is_a_valid_fetch_result(self, archive, cache):
        data, status = archive.get_with_archive(AREA, lambda: [])

        assert data == []
        assert status['state'] == 'fresh'
        assert archive.get_snapshot(AREA)['data'] == []

    def test_api_failure_serves_stale_cache(self, archive, cache):
        cache.set(RSID, AREA, SAMPLE_ROWS)
        _expire_key(cache, AREA)

        def fetch_live():
            raise requests.exceptions.ConnectionError("API 1.4 is gone")

        data, status = archive.get_with_archive(AREA, fetch_live)
        assert data == SAMPLE_ROWS
        assert status['state'] == 'stale'

    def test_api_failure_serves_archive(self, archive):
        archive.save_snapshot(AREA, SAMPLE_ROWS, source='manual',
                              captured_at='2026-07-01T12:00:00')

        def fetch_live():
            raise requests.exceptions.ConnectionError("API 1.4 is gone")

        data, status = archive.get_with_archive(AREA, fetch_live)
        assert data == SAMPLE_ROWS
        assert status['state'] == 'archived'
        assert status['as_of'] == '2026-07-01T12:00:00'
        assert status['source'] == 'manual'

    def test_nothing_anywhere_returns_empty_unavailable(self, archive):
        def fetch_live():
            raise requests.exceptions.ConnectionError("API 1.4 is gone")

        data, status = archive.get_with_archive(AREA, fetch_live)
        assert data == []
        assert status['state'] == 'unavailable'

    def test_no_fetch_skips_live_and_serves_archive(self, archive):
        """With API 1.4 gone, routes pass no fetch function at all."""
        archive.save_snapshot(AREA, SAMPLE_ROWS, source='api')

        data, status = archive.get_with_archive(AREA)
        assert data == SAMPLE_ROWS
        assert status['state'] == 'archived'

    def test_no_fetch_serves_stale_cache(self, archive, cache):
        cache.set(RSID, AREA, SAMPLE_ROWS)
        _expire_key(cache, AREA)

        data, status = archive.get_with_archive(AREA)
        assert data == SAMPLE_ROWS
        assert status['state'] == 'stale'

    def test_no_fetch_and_no_data_is_unavailable(self, archive):
        data, status = archive.get_with_archive(AREA)
        assert data == []
        assert status['state'] == 'unavailable'

    def test_non_request_errors_propagate(self, archive):
        """Only API/network failures trigger the fallback chain — code bugs raise."""
        def fetch_live():
            raise ValueError("a bug, not an outage")

        with pytest.raises(ValueError):
            archive.get_with_archive(AREA, fetch_live)



class TestNewerDataWins:
    """An expired live copy and the archive: the newer one is served (#105)."""

    OLD_ROWS = [dict(SAMPLE_ROWS[0], title="From API 1.4")]

    def _stale_copy(self, cache, created):
        cache.set(RSID, AREA, self.OLD_ROWS)
        metadata = cache._load_metadata(RSID)
        metadata['keys'][AREA].update(created=created, ttl_hours=24)
        cache._save_metadata(RSID, metadata)

    def test_newer_archive_beats_older_stale_copy(self, archive, cache):
        self._stale_copy(cache, '2026-08-12T17:21:45')
        archive.save_snapshot(AREA, SAMPLE_ROWS, source='admin-ui',
                              captured_at='2026-11-29T23:10:49')

        data, status = archive.get_with_archive(AREA)

        assert data == SAMPLE_ROWS
        assert status['state'] == 'archived'
        assert status['source'] == 'admin-ui'
        assert archive.get_status(AREA)['state'] == 'archived'

    def test_newer_stale_copy_beats_older_archive(self, archive, cache):
        archive.save_snapshot(AREA, SAMPLE_ROWS, source='manual',
                              captured_at='2026-07-01T12:00:00')
        self._stale_copy(cache, '2026-08-12T17:21:45')

        data, status = archive.get_with_archive(AREA)

        assert data == self.OLD_ROWS
        assert status['state'] == 'stale'
        assert archive.get_status(AREA)['state'] == 'stale'

    def test_same_fetch_is_served_from_the_archive(self, archive, cache):
        """Before the sunset every fetch was archived with its own timestamp."""
        self._stale_copy(cache, '2026-08-12T17:21:45')
        archive.save_snapshot(AREA, SAMPLE_ROWS, captured_at='2026-08-12T17:21:45')

        assert archive.get_with_archive(AREA)[1]['state'] == 'archived'

    def test_import_deletes_the_live_copy(self, archive, cache):
        self._stale_copy(cache, '2026-08-12T17:21:45')

        ok, _ = archive.import_snapshot(AREA, json.dumps(SAMPLE_ROWS))

        assert ok
        assert cache.get_stale(RSID, AREA)[0] is None
        assert archive.get_with_archive(AREA)[0] == SAMPLE_ROWS
        assert archive.get_status(AREA)['source'] == 'manual'

    def test_rejected_import_keeps_the_live_copy(self, archive, cache):
        self._stale_copy(cache, '2026-08-12T17:21:45')

        ok, _ = archive.import_snapshot(AREA, '[]')

        assert not ok
        assert cache.get_stale(RSID, AREA)[0] == self.OLD_ROWS


class TestImportSnapshot:
    def test_valid_import(self, archive):
        ok, message = archive.import_snapshot(AREA, json.dumps(SAMPLE_ROWS))

        assert ok is True
        assert "Imported 1 row into" in message
        snapshot = archive.get_snapshot(AREA)
        assert snapshot['data'] == SAMPLE_ROWS
        assert snapshot['source'] == 'manual'

    def test_unknown_area_rejected(self, archive):
        ok, message = archive.import_snapshot('segments', '[]')
        assert ok is False
        assert 'Unknown area' in message

    def test_invalid_json_rejected(self, archive):
        ok, message = archive.import_snapshot(AREA, '{not json')
        assert ok is False
        assert 'Invalid JSON' in message

    def test_non_list_rejected(self, archive):
        ok, message = archive.import_snapshot(AREA, '{"rows": []}')
        assert ok is False
        assert 'list' in message

    def test_empty_list_rejected(self, archive):
        ok, message = archive.import_snapshot(AREA, '[]')
        assert ok is False
        assert 'empty' in message

    def test_non_dict_row_rejected(self, archive):
        ok, message = archive.import_snapshot(AREA, '[1, 2]')
        assert ok is False
        assert 'Row 1' in message

    def test_missing_required_keys_rejected(self, archive):
        rows = [{"title": "Only a title"}]
        ok, message = archive.import_snapshot(AREA, json.dumps(rows))
        assert ok is False
        assert 'missing required field' in message
        assert archive.get_snapshot(AREA) is None

    def test_unreadable_cache_file_reports_failure(self, archive, cache, monkeypatch):
        """If the cache file can't be read, the import must not claim success."""
        monkeypatch.setattr(cache, "set", lambda *a, **kw: False)

        ok, message = archive.import_snapshot(AREA, json.dumps(SAMPLE_ROWS))

        assert ok is False
        assert "Couldn't save" in message

    def test_required_keys_match_each_area(self, archive):
        """Every configured area accepts a row built from its own required keys."""
        for area, config in ARCHIVED_AREAS.items():
            row = {key: "value" for key in config['required_keys']}
            ok, message = archive.import_snapshot(area, json.dumps([row]))
            assert ok is True, f"{area}: {message}"


class TestGetStatus:
    def test_fresh(self, archive, cache):
        cache.set(RSID, AREA, SAMPLE_ROWS)
        status = archive.get_status(AREA)
        assert status['state'] == 'fresh'
        assert status['as_of'] is not None

    def test_stale(self, archive, cache):
        cache.set(RSID, AREA, SAMPLE_ROWS)
        _expire_key(cache, AREA)
        status = archive.get_status(AREA)
        assert status['state'] == 'stale'

    def test_archived(self, archive):
        archive.save_snapshot(AREA, SAMPLE_ROWS, source='manual')
        status = archive.get_status(AREA)
        assert status['state'] == 'archived'
        assert status['source'] == 'manual'

    def test_unavailable(self, archive):
        status = archive.get_status(AREA)
        assert status['state'] == 'unavailable'
        assert status['as_of'] is None
