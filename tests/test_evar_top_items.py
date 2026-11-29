"""
Tests for the "Top 10 Recorded Values" card on the eVar detail page.

The card must rank values by the eVar's own instances metric
(``metrics/evar<n>instances``). Ranking by ``occurrences`` counts every hit,
including hits that never set the eVar, so "Unspecified" tops the list.

Uses a bare Flask app with the main blueprint, one fake client backed by a
real CacheService in tmp_path, and a MagicMock API 2.0 service.
"""
import pytest
from flask import Flask
from unittest.mock import MagicMock

import app as app_package
from app.routes.main import main_bp
from app.services.cache import CacheService

RSID = "testsuite"

TOP_ITEMS = [
    {"value": "1:1", "count": 92795939, "percentage": 50.0},
    {"value": "3:1", "count": 73887840, "percentage": 40.0},
]


@pytest.fixture
def cache(tmp_path):
    return CacheService(cache_dir=str(tmp_path))


@pytest.fixture
def api_v2():
    api = MagicMock()
    api.get_dimensions.return_value = [{"id": "variables/evar3", "name": "Tile Location"}]
    api.get_dimension.return_value = {"id": "variables/evar3", "name": "Tile Location"}
    api.get_top_items.return_value = TOP_ITEMS
    # The trend chart isn't under test; a failed fetch is caught by the route.
    api.get_dimension_trend.side_effect = RuntimeError("not under test")
    return api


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


class TestEvarTopItems:
    def test_ranks_by_the_evars_instances_metric(self, client, api_v2):
        resp = client.get("/acme/evars/evar3")

        assert resp.status_code == 200
        _args, kwargs = api_v2.get_top_items.call_args
        assert kwargs["metric"] == "evar3instances"

    def test_top_items_are_rendered(self, client):
        body = client.get("/acme/evars/evar3").get_data(as_text=True)

        assert "1:1" in body
        assert "3:1" in body

    def test_old_occurrences_cache_entry_is_not_served(self, client, cache, api_v2):
        # An entry cached by the old code, ranked by occurrences.
        cache.set(RSID, "evar_top_evar3", [
            {"value": "Unspecified", "count": 1251011478, "percentage": 72.9},
        ])

        body = client.get("/acme/evars/evar3").get_data(as_text=True)

        assert "Unspecified" not in body
        api_v2.get_top_items.assert_called_once()

    def test_result_is_cached_under_the_instances_key(self, client, cache, api_v2):
        client.get("/acme/evars/evar3")
        client.get("/acme/evars/evar3")

        assert cache.get(RSID, "evar_top_instances_evar3") == TOP_ITEMS
        api_v2.get_top_items.assert_called_once()
