"""
Tests for warm_cache_key (app/services/cache_warmer.py).

API 1.4 is decommissioned, so:
- archived areas (processing_rules, channel_rules, listvars) are never
  fetched; warming only copies live-cache data into the archive snapshot
- an existing archive snapshot is left intact
- API 2.0 keys keep using plain get_or_set with no snapshot
- clients without API 2.0 are skipped

Uses a real CacheService against tmp_path and MagicMock API services —
no Flask context, no network.
"""
import pytest
from unittest.mock import MagicMock

from app.services.cache import CacheService
from app.services.cache_warmer import warm_cache_key
from app.services.legacy_archive import LegacyArchiveService

RSID = "testsuite"

SAMPLE_RULES = [
    {"ruleNum": 1, "title": "Section A", "rules": "if x", "matchOn": "all",
     "actions": "set eVar1", "comment": ""},
]


@pytest.fixture
def cache(tmp_path):
    return CacheService(cache_dir=str(tmp_path))


class TestArchivedAreaWarming:
    def test_live_cache_is_copied_into_snapshot(self, cache):
        cache.set(RSID, 'processing_rules', SAMPLE_RULES)

        warm_cache_key("client", RSID, cache, MagicMock(), 'processing_rules')

        snapshot = LegacyArchiveService(cache, RSID).get_snapshot('processing_rules')
        assert snapshot['data'] == SAMPLE_RULES

    def test_existing_snapshot_is_kept(self, cache):
        archive = LegacyArchiveService(cache, RSID)
        archive.save_snapshot('processing_rules', SAMPLE_RULES, source='api')

        warm_cache_key("client", RSID, cache, MagicMock(), 'processing_rules')

        assert archive.get_snapshot('processing_rules')['data'] == SAMPLE_RULES

    def test_archived_key_never_calls_an_api(self, cache):
        api_v2 = MagicMock()

        warm_cache_key("client", RSID, cache, api_v2, 'listvars')

        assert api_v2.method_calls == []
        assert cache.get(RSID, 'listvars') is None


class TestApiV2Keys:
    def test_dimensions_uses_plain_cache_without_snapshot(self, cache):
        api_v2 = MagicMock()
        api_v2.get_dimensions.return_value = [{"id": "variables/evar1"}]

        warm_cache_key("client", RSID, cache, api_v2, 'dimensions')

        assert cache.get(RSID, 'dimensions') == [{"id": "variables/evar1"}]
        stale_value, _age = cache.get_stale(RSID, 'archive_dimensions')
        assert stale_value is None

    def test_client_without_api_v2_is_skipped(self, cache):
        warm_cache_key("client", RSID, cache, None, 'dimensions')
        assert cache.get(RSID, 'dimensions') is None

    def test_unknown_key_is_ignored(self, cache):
        warm_cache_key("client", RSID, cache, MagicMock(), 'nonsense_key')
        assert cache.get(RSID, 'nonsense_key') is None
