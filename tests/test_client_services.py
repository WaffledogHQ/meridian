"""
Tests for _build_client_services (app/__init__.py).

API 2.0 is the only supported API:
- every client gets an API 2.0 service, whatever API_VERSION says
- a client missing OAuth keys fails at startup with a clear message
- leftover API 1.4 keys (AW_USERNAME, AW_SECRET, API_V14_TIMEOUT) are ignored

No network: building the services makes no API calls.
"""
import pytest

from app import _build_client_services
from app.services.adobe_analytics_v2 import AdobeAnalyticsV2Service

OAUTH_CONFIG = {
    "AW_REPORTSUITE_ID": "myrsid",
    "CLIENT_ID": "id",
    "CLIENT_SECRET": "secret",
    "ORGANIZATION_ID": "org@AdobeOrg",
}


@pytest.fixture(autouse=True)
def cache_root(monkeypatch, tmp_path):
    monkeypatch.setenv("MERIDIAN_CACHE_DIR", str(tmp_path))


def test_builds_api_v2_service():
    ctx = _build_client_services("client", dict(OAUTH_CONFIG))
    assert isinstance(ctx["api_v2"], AdobeAnalyticsV2Service)


def test_api_version_1_4_still_gets_api_v2():
    ctx = _build_client_services("client", {**OAUTH_CONFIG, "API_VERSION": "1.4"})
    assert isinstance(ctx["api_v2"], AdobeAnalyticsV2Service)


def test_leftover_1_4_keys_are_ignored():
    config = {**OAUTH_CONFIG, "AW_USERNAME": "u", "AW_SECRET": "s", "API_V14_TIMEOUT": 5}
    ctx = _build_client_services("client", config)
    assert isinstance(ctx["api_v2"], AdobeAnalyticsV2Service)


@pytest.mark.parametrize("missing", ["CLIENT_ID", "CLIENT_SECRET", "ORGANIZATION_ID"])
def test_missing_oauth_key_raises(missing):
    config = {k: v for k, v in OAUTH_CONFIG.items() if k != missing}
    with pytest.raises(RuntimeError, match=missing):
        _build_client_services("client", config)
