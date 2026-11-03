"""
Tests for warm_cache_key (app/services/cache_warmer.py).

Covers the archive-aware warming added for the API 1.4 sunset:
- archived areas (processing_rules, channel_rules, listvars) are warmed
  through LegacyArchiveService, so a successful warm also writes the
  long-lived archive snapshot
- a failed warm logs instead of raising and leaves the archive intact
- non-archived keys keep using plain get_or_set with no snapshot

Uses a real CacheService against tmp_path and MagicMock API services —
no Flask context, no network.
"""
import pytest
import requests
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
    def test_successful_warm_writes_live_key_and_snapshot(self, cache):
        api_v14 = MagicMock()
        api_v14.get_processing_rules.return_value = SAMPLE_RULES

        warm_cache_key("client", RSID, cache, None, api_v14, 'processing_rules')

        assert cache.get(RSID, 'processing_rules') == SAMPLE_RULES
        archive = LegacyArchiveService(cache, RSID)
        snapshot = archive.get_snapshot('processing_rules')
        assert snapshot['data'] == SAMPLE_RULES
        assert snapshot['source'] == 'api'

    def test_failed_warm_does_not_raise_and_keeps_archive(self, cache):
        archive = LegacyArchiveService(cache, RSID)
        archive.save_snapshot('processing_rules', SAMPLE_RULES, source='api')

        api_v14 = MagicMock()
        api_v14.get_processing_rules.side_effect = (
            requests.exceptions.ConnectionError("API 1.4 is gone")
        )

        warm_cache_key("client", RSID, cache, None, api_v14, 'processing_rules')

        assert archive.get_snapshot('processing_rules')['data'] == SAMPLE_RULES

    def test_fresh_cache_skips_api_call(self, cache):
        cache.set(RSID, 'listvars', [{"name": "List Var 1"}])
        api_v14 = MagicMock()

        warm_cache_key("client", RSID, cache, None, api_v14, 'listvars')

        api_v14.get_list_variables.assert_not_called()


class TestNonArchivedKeys:
    def test_dimensions_uses_plain_cache_without_snapshot(self, cache):
        api_v2 = MagicMock()
        api_v2.get_dimensions.return_value = [{"id": "variables/evar1"}]

        warm_cache_key("client", RSID, cache, api_v2, MagicMock(), 'dimensions')

        assert cache.get(RSID, 'dimensions') == [{"id": "variables/evar1"}]
        stale_value, _age = cache.get_stale(RSID, 'archive_dimensions')
        assert stale_value is None

    def test_unknown_key_is_ignored(self, cache):
        warm_cache_key("client", RSID, cache, None, MagicMock(), 'nonsense_key')
        assert cache.get(RSID, 'nonsense_key') is None
