"""
Tests for the brochure page's demo links (app/__init__.py root route).

The demo client is set per deployment with MERIDIAN_DEMO_CLIENT, so no client
name lives in the (public) repo. The links show only when it names a
configured client.

No network: the background cache warmer is replaced with a stub.
"""
import json

import pytest

import app.services.cache_warmer as cache_warmer
from app import create_app

OAUTH_CONFIG = {
    "APP_TITLE": "Example",
    "AW_REPORTSUITE_ID": "examplersid",
    "CLIENT_ID": "id",
    "CLIENT_SECRET": "secret",
    "ORGANIZATION_ID": "org@AdobeOrg",
    "SESSION_SECRET": "test",
}


@pytest.fixture
def make_client(monkeypatch, tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "example.json").write_text(json.dumps(OAUTH_CONFIG))
    monkeypatch.setenv("MERIDIAN_SECRETS_DIR", str(secrets))
    monkeypatch.setenv("MERIDIAN_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(cache_warmer, "start_scheduler", lambda app: None)

    def _make(demo_client=None):
        if demo_client is None:
            monkeypatch.delenv("MERIDIAN_DEMO_CLIENT", raising=False)
        else:
            monkeypatch.setenv("MERIDIAN_DEMO_CLIENT", demo_client)
        return create_app().test_client()

    return _make


def test_demo_links_point_at_configured_demo_client(make_client):
    html = make_client("example").get("/").get_data(as_text=True)
    assert 'href="/example/"' in html
    assert "Live Demo" in html


def test_demo_links_hidden_when_unset(make_client):
    html = make_client().get("/").get_data(as_text=True)
    assert "Open Preview" not in html
    assert "Live Demo" not in html


def test_demo_links_hidden_for_unknown_client(make_client):
    html = make_client("nosuchclient").get("/").get_data(as_text=True)
    assert 'href="/nosuchclient/"' not in html
    assert "Live Demo" not in html
