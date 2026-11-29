"""
Tests for showing marketing channel rules (app/routes/main.py).

Channel rules are stored nested — one ruleset with a list of conditions, as
API 1.4 returned them and as the admin UI import (#100) produces them. The
listing, CSV export and related-rules card need one flat row per condition;
``flatten_channel_rules`` does that conversion.

Uses a bare Flask app with the main blueprint and one fake client backed by
a real CacheService in tmp_path.
"""
import pytest
from flask import Flask
from unittest.mock import MagicMock

import app as app_package
from app.routes.main import flatten_channel_rules, main_bp
from app.services.cache import CacheService
from app.services.legacy_archive import LegacyArchiveService

RSID = "testsuite"

RULESETS = [
    {"ruleset_id": 1001, "channel_id": 1, "junction": "any",
     "channel_value": {"type": "evar", "id": "26", "query_string_parameter": ""},
     "rules": [
         {"rule_id": 2001,
          "hit_attribute": {"type": "page_qs_param", "query_string_parameter": "s_kwcid"},
          "operator": "starts_with", "matches": ["AL!", "XY!"]},
         {"rule_id": 2002,
          "hit_attribute": {"type": "evar", "id": "10", "query_string_parameter": ""},
          "operator": "exists", "matches": []},
     ]},
    {"ruleset_id": 1002, "channel_id": 4, "junction": "all",
     "channel_value": {"type": "referring_domain", "id": "0", "query_string_parameter": ""},
     "rules": []},
]


@pytest.fixture
def cache(tmp_path):
    return CacheService(cache_dir=str(tmp_path))


@pytest.fixture
def client(cache):
    flask_app = Flask(app_package.__name__)
    flask_app.secret_key = "test"
    flask_app.meridian_clients = {
        "acme": {
            "config": {"AW_REPORTSUITE_ID": RSID, "APP_TITLE": "Acme"},
            "api_v2": MagicMock(),
            "launch": None,
            "cache": cache,
        }
    }
    flask_app.config["MERIDIAN_CLIENT_SLUGS"] = {"acme"}
    flask_app.register_blueprint(main_bp)
    LegacyArchiveService(cache, RSID).save_snapshot("channel_rules", RULESETS, source="admin-ui")
    return flask_app.test_client()


class TestFlattenChannelRules:
    def test_one_row_per_condition(self):
        rows = flatten_channel_rules(RULESETS)

        assert rows[0] == {
            "ruleset": 1001, "channel_id": 1, "junction": "any",
            "type": "evar", "id": "26", "query_string": "",
            "rule_id": 2001, "hit_attribute": "page_qs_param",
            "hit_query_param": "s_kwcid", "operator": "starts_with",
            "matches": "AL!, XY!",
        }
        assert len(rows) == 3

    def test_evar_hit_attribute_includes_its_number(self):
        assert flatten_channel_rules(RULESETS)[1]["hit_attribute"] == "evar10"

    def test_ruleset_without_conditions_keeps_a_row(self):
        row = flatten_channel_rules(RULESETS)[2]
        assert row["ruleset"] == 1002
        assert row["hit_attribute"] == ""

    def test_flat_rows_pass_through(self):
        flat = [{"ruleset": "Paid Search", "hit_attribute": "evar5"}]
        assert flatten_channel_rules(flat) == flat

    def test_empty(self):
        assert flatten_channel_rules([]) == []


class TestChannelRulesPage:
    def test_listing_shows_condition_fields(self, client):
        body = client.get("/acme/channel-rules").get_data(as_text=True)

        assert "page_qs_param" in body
        assert "s_kwcid" in body
        assert "starts_with" in body
        assert "AL!, XY!" in body

    def test_export_has_condition_fields(self, client):
        csv_text = client.get("/acme/channel-rules/export").get_data(as_text=True)

        assert "2001" in csv_text
        assert "page_qs_param" in csv_text

    def test_related_rules_match_an_evar_condition(self, client):
        body = client.get("/acme/api/related-channel-rules/evar/evar10").get_data(as_text=True)
        text = " ".join(body.split())  # the template wraps this sentence across lines

        assert "1 channel rule condition references this dimension" in text
        assert "evar10" in body

    def test_related_rules_do_not_match_other_evars(self, client):
        body = client.get("/acme/api/related-channel-rules/evar/evar1").get_data(as_text=True)

        assert "No marketing channel rules reference this dimension" in body
