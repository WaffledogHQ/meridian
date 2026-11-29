"""
Tests for the user-facing text now that API 1.4 is gone (removal phase 4).

- the API error page names the service that actually failed (#86)
- stale archived areas say the data can't be re-fetched, not that the API
  is temporarily down
- related-rules fragments fall back to the archive instead of reporting
  "not available" once the cache expires

Uses a bare Flask app with the main blueprint, one fake client backed by a
real CacheService in tmp_path, and a MagicMock API 2.0 service.
"""
import pytest
import requests
from flask import Flask
from unittest.mock import MagicMock

import app as app_package
from app.routes.main import main_bp, _failed_service_label
from app.services.cache import CacheService
from app.services.legacy_archive import LegacyArchiveService

RSID = "testsuite"

SAMPLE_RULES = [
    {"ruleNum": 1, "title": "Set campaign", "rules": "if x", "matchOn": "all",
     "actions": "Overwrite value of eVar5 with x", "comment": ""},
]


def _request_error(url: str) -> requests.exceptions.ConnectionError:
    """A ConnectionError carrying the request that failed, like requests raises."""
    prepared = requests.Request("GET", url).prepare()
    return requests.exceptions.ConnectionError("boom", request=prepared)


def _expire_key(cache: CacheService, key: str) -> None:
    """Rewrite a key's metadata so it is already expired (stale)."""
    metadata = cache._load_metadata(RSID)
    metadata['keys'][key]['ttl_hours'] = -1
    cache._save_metadata(RSID, metadata)


@pytest.fixture
def cache(tmp_path):
    return CacheService(cache_dir=str(tmp_path))


@pytest.fixture
def api_v2():
    return MagicMock()


@pytest.fixture
def client(cache, api_v2):
    flask_app = Flask(app_package.__name__)
    flask_app.secret_key = "test"
    flask_app.meridian_clients = {
        "acme": {
            "config": {"AW_REPORTSUITE_ID": RSID, "APP_TITLE": "Acme"},
            "api_v2": api_v2,
            "launch": None,
            "cache": cache,
        }
    }
    flask_app.config["MERIDIAN_CLIENT_SLUGS"] = {"acme"}
    flask_app.register_blueprint(main_bp)
    return flask_app.test_client()


class TestFailedServiceLabel:
    @pytest.mark.parametrize("url, label", [
        ("https://analytics.adobe.io/api/x/dimensions", "Adobe Analytics API 2.0"),
        ("https://reactor.adobe.io/properties/PR1/rules", "Adobe Launch (Reactor) API"),
        ("https://ims-na1.adobelogin.com/ims/token/v3", "Adobe IMS sign-in"),
        ("https://example.com/", "Adobe API"),
    ])
    def test_label_comes_from_the_failed_host(self, url, label):
        assert _failed_service_label(_request_error(url)) == label

    def test_exception_without_request_gets_generic_label(self):
        assert _failed_service_label(requests.exceptions.Timeout("slow")) == "Adobe API"

    def test_lookalike_host_is_not_matched(self):
        exc = _request_error("https://notanalytics.adobe.io.evil.test/")
        assert _failed_service_label(exc) == "Adobe API"


class TestApiErrorPage:
    def test_api_v2_failure_names_api_v2(self, client, api_v2):
        api_v2.get_dimensions.side_effect = _request_error(
            "https://analytics.adobe.io/api/x/dimensions")

        resp = client.get("/acme/evars")

        assert resp.status_code == 503
        body = resp.get_data(as_text=True)
        assert "Adobe Analytics API 2.0 Unavailable" in body
        assert "API 1.4" not in body
        assert "omniture" not in body


class TestArchivedAreaText:
    def test_stale_processing_rules_say_data_is_retired(self, client, cache):
        cache.set(RSID, "processing_rules", SAMPLE_RULES)
        _expire_key(cache, "processing_rules")

        body = client.get("/acme/processing-rules").get_data(as_text=True)

        assert "Adobe has retired Analytics API 1.4" in body
        assert "The API was unavailable" not in body

    def test_related_rules_fall_back_to_stale_cache(self, client, cache):
        cache.set(RSID, "processing_rules", SAMPLE_RULES)
        _expire_key(cache, "processing_rules")

        body = client.get("/acme/api/related-rules/evar/evar5").get_data(as_text=True)

        assert "Set campaign" in body
        assert "not available" not in body

    def test_related_rules_fall_back_to_archive_snapshot(self, client, cache):
        LegacyArchiveService(cache, RSID).save_snapshot("processing_rules", SAMPLE_RULES, source="manual")

        body = client.get("/acme/api/related-rules/evar/evar5").get_data(as_text=True)

        assert "Set campaign" in body

    def test_related_rules_without_any_copy_point_to_archive(self, client):
        body = client.get("/acme/api/related-rules/evar/evar5").get_data(as_text=True)

        assert "Processing rules data is not available" in body
        assert "temporarily unreachable" not in body
        assert "/acme/archive" in body


class TestClearCacheWarnsAboutArchives:
    """Clear All Cache deletes the archive snapshots too (intended, see !117),
    so the page warns before and after."""

    def test_clear_button_asks_for_confirmation(self, client):
        body = client.get("/acme/cache").get_data(as_text=True)

        assert 'method="POST" action="/acme/cache/clear"' in body
        assert "return confirm(" in body
        assert "must be re-imported on the Archive page" in body

    def test_clear_is_post_only(self, client, cache):
        archive = LegacyArchiveService(cache, RSID)
        archive.save_snapshot("processing_rules", SAMPLE_RULES, source="manual")

        response = client.get("/acme/cache/clear")

        # A crawler or prefetch following a GET link must not wipe the archives.
        assert response.status_code == 405
        assert archive.get_snapshot("processing_rules") is not None

    def test_clear_deletes_archives_and_says_so(self, client, cache):
        archive = LegacyArchiveService(cache, RSID)
        archive.save_snapshot("processing_rules", SAMPLE_RULES, source="manual")

        body = client.post("/acme/cache/clear").get_data(as_text=True)

        assert archive.get_snapshot("processing_rules") is None
        assert "were deleted with the cache" in body
        assert 'href="/acme/archive"' in body
