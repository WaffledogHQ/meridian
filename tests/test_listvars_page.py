"""
Tests for the ListVars pages (/<client>/listvars, issue #102).

API 2.0 /dimensions gives each list variable's live name, description and
enabled flag, but none of its settings. The pages combine those with the
archived API 1.4 rows (allocation, expiration, delimiter, max values), matched
by number: variables/listvariableN <-> archive id N.

Uses a bare Flask app with the main blueprint, one fake client backed by a
real CacheService in tmp_path, and a MagicMock API 2.0 service.
"""
import re

import pytest
from flask import Flask
from unittest.mock import MagicMock

import app as app_package
from app.routes.main import main_bp
from app.services.cache import CacheService
from app.services.legacy_archive import LegacyArchiveService

RSID = "testsuite"


def _archived(number: int, **overrides) -> dict:
    """One list variable in the shape API 1.4 returned (the archive)."""
    row = {
        "id": number,
        "name": f"Old Name [l{number}]",
        "allocation_type": "full",
        "enabled": True,
        "value_delimiter": "|",
        "max_values": "0",
        "description": "old description",
        "expiration_custom_days": "1",
        "expiration_type": "page_view",
    }
    row.update(overrides)
    return row


def _dimension(number: int, **overrides) -> dict:
    """One top-level list variable dimension as API 2.0 returns it."""
    dim = {
        "id": f"variables/listvariable{number}",
        "name": f"Promos [l{number}]",
        "description": "live description",
        "allowedForReporting": True,
        "attributionModel": {"func": "allocation-instance"},
        "multiValued": True,
    }
    dim.update(overrides)
    return dim


# Dimensions that look like list variables but are not the variables themselves.
NOT_LISTVARS = [
    {"id": "variables/listvariable1.promo-category", "name": "Promo Category"},
    {"id": "variables/entrylistvariable1", "name": "Entry Promos [l1]"},
    {"id": "variables/exitlistvariable1", "name": "Exit Promos [l1]"},
    {"id": "variables/evar1", "name": "Some eVar"},
]


@pytest.fixture
def cache(tmp_path):
    return CacheService(cache_dir=str(tmp_path))


@pytest.fixture
def api_v2():
    api = MagicMock()
    api.get_dimensions.return_value = []
    api.get_top_items.return_value = []
    api.get_dimension_trend.return_value = {}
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


def _archive(cache, rows):
    LegacyArchiveService(cache, RSID).save_snapshot("listvars", rows, source="manual")


def _rows(body: str) -> list[list[str]]:
    """The listing table's body cells, with tags stripped."""
    tbody = body.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
    return [
        [re.sub(r"<[^>]+>", "", cell).strip() for cell in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        for tr in re.findall(r"<tr>(.*?)</tr>", tbody, re.S)
    ]


class TestListing:
    def test_live_fields_replace_archived_ones(self, client, cache, api_v2):
        _archive(cache, [_archived(1)])
        api_v2.get_dimensions.return_value = [_dimension(1, allowedForReporting=False)]

        body = client.get("/acme/listvars").get_data(as_text=True)

        # ListVar, Allocation, Enabled, Delimiter, Max, ID, Expiry Days, Expiry Type, Description
        assert _rows(body) == [[
            "Promos [l1]", "full", "False", "|", "0", "1", "1", "page_view", "live description",
        ]]
        assert "Old Name" not in body
        assert "live from API 2.0" in body

    def test_only_top_level_listvariable_dimensions_are_used(self, client, cache, api_v2):
        _archive(cache, [_archived(1)])
        api_v2.get_dimensions.return_value = NOT_LISTVARS + [_dimension(1)]

        rows = _rows(client.get("/acme/listvars").get_data(as_text=True))

        assert [r[0] for r in rows] == ["Promos [l1]"]

    def test_rows_on_one_side_only_are_kept_and_sorted_by_number(self, client, cache, api_v2):
        _archive(cache, [_archived(3), _archived(1)])
        api_v2.get_dimensions.return_value = [_dimension(2), _dimension(1)]

        rows = _rows(client.get("/acme/listvars").get_data(as_text=True))

        assert [(r[0], r[5]) for r in rows] == [
            ("Promos [l1]", "1"), ("Promos [l2]", "2"), ("Old Name [l3]", "3"),
        ]
        # Live only: no archived settings.
        assert rows[1][1:5] == ["", "True", "", ""]

    def test_archived_enabled_is_kept_when_dimensions_lack_the_flag(self, client, cache, api_v2):
        _archive(cache, [_archived(1, enabled=False)])
        dim = _dimension(1)
        del dim["allowedForReporting"]
        api_v2.get_dimensions.return_value = [dim]

        rows = _rows(client.get("/acme/listvars").get_data(as_text=True))

        assert rows[0][2] == "False"

    def test_without_an_archive_live_fields_still_show(self, client, api_v2):
        api_v2.get_dimensions.return_value = [_dimension(1)]

        body = client.get("/acme/listvars").get_data(as_text=True)

        assert [r[0] for r in _rows(body)] == ["Promos [l1]"]

    def test_archive_only_when_dimensions_fail(self, client, cache, api_v2):
        _archive(cache, [_archived(1)])
        api_v2.get_dimensions.side_effect = RuntimeError("API down")

        body = client.get("/acme/listvars").get_data(as_text=True)

        assert [r[0] for r in _rows(body)] == ["Old Name [l1]"]
        assert "live from API 2.0" not in body

    def test_names_link_to_detail_by_dimension_id(self, client, cache, api_v2):
        api_v2.get_dimensions.return_value = [_dimension(2)]

        body = client.get("/acme/listvars").get_data(as_text=True)

        assert '<a href="/acme/listvars/listvariable2">Promos [l2]</a>' in body

    def test_csv_export_has_merged_rows_and_no_link_column(self, client, cache, api_v2):
        _archive(cache, [_archived(1)])
        api_v2.get_dimensions.return_value = [_dimension(1)]

        lines = client.get("/acme/listvars/export").get_data(as_text=True).splitlines()

        assert lines[0] == ("ListVar,Allocation,Enabled,Delimiter,Max,ID,"
                            "Expiry Days,Expiry Type,Description")
        assert lines[1].startswith("Promos [l1],full,True,|,0,1,")


class TestDetail:
    @pytest.mark.parametrize("ref", ["listvariable2", "listvar2", "list2", "2", "Promos [l2]"])
    def test_every_reference_form_finds_the_variable(self, client, cache, api_v2, ref):
        _archive(cache, [_archived(1), _archived(2)])
        api_v2.get_dimensions.return_value = [_dimension(1), _dimension(2)]

        response = client.get(f"/acme/listvars/{ref}")

        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert "<code>listvariable2</code>" in body
        assert "Promos [l2]" in body

    def test_unknown_reference_is_404(self, client, api_v2):
        api_v2.get_dimensions.return_value = [_dimension(1)]

        assert client.get("/acme/listvars/listvariable9").status_code == 404
        assert client.get("/acme/listvars/No Such Name").status_code == 404

    def test_reports_use_the_real_dimension_id(self, client, api_v2):
        api_v2.get_dimensions.return_value = [_dimension(3)]

        client.get("/acme/listvars/listvariable3")

        assert api_v2.get_top_items.call_args.args[1] == "variables/listvariable3"
        assert api_v2.get_dimension_trend.call_args.args[1] == "variables/listvariable3"

    def test_failed_report_is_not_cached(self, client, cache, api_v2):
        api_v2.get_dimensions.return_value = [_dimension(1)]
        api_v2.get_top_items.side_effect = RuntimeError("API down")

        client.get("/acme/listvars/listvariable1")

        assert cache.get(RSID, "listvariable_top_1") is None

    def test_archived_settings_are_labelled(self, client, cache, api_v2):
        _archive(cache, [_archived(1)])
        api_v2.get_dimensions.return_value = [_dimension(1)]

        body = client.get("/acme/listvars/listvariable1").get_data(as_text=True)

        assert body.count("(archived)") == 4
        assert "<code>|</code>" in body
