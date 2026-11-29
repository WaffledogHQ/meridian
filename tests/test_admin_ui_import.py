"""
Tests for importing rules from pages saved in the Adobe admin UI (issue #100).

- app/services/admin_ui_import.py: page detection and both parsers, which
  must produce the same row shapes Meridian archived from API 1.4
- LegacyArchiveService.import_admin_page: the checks that protect the
  existing snapshot (wrong page, wrong report suite, no rules)
- pick_admin_page: choosing the rules page from a "Save As" upload (outer
  page plus folder)
- the archive import route: file upload, and the imported rows showing up
  on the listing pages

The fixtures in tests/fixtures/admin_ui/ are synthetic: they copy the
structure of real saved pages, but every rule and ID is made up and no
session tokens are included.
"""
import io
import re
from pathlib import Path

import pytest
from flask import Flask
from unittest.mock import MagicMock

import app as app_package
from app.routes.main import main_bp
from app.services.admin_ui_import import (
    AdminPageError,
    detect_page,
    page_rsid,
    parse_admin_page,
    pick_admin_page,
    saved_frame_path,
    parse_channel_rules,
    parse_processing_rules,
)
from app.services.cache import CacheService
from app.services.legacy_archive import LegacyArchiveService

RSID = "testsuite"
FIXTURES = Path(__file__).parent / "fixtures" / "admin_ui"

EXISTING_RULES = [
    {"ruleNum": 1, "title": "Existing rule", "rules": "if x", "matchOn": "",
     "actions": "set eVar1", "comment": ""},
]


def _page(name: str) -> str:
    return (FIXTURES / f"{name}.html").read_text()


# The outer page "Save As > Webpage, Complete" writes beside its _files folder.
SAVED_WRAPPER = (
    '<html><body><iframe id="exc-app-sandbox" name="Main Content" '
    'src="./rules%20page_files/saved_resource.html" title="Main Content">'
    '</iframe></body></html>'
)


def _without_processing_rules(page: str) -> str:
    """The processing rules page as served for a suite with no rules."""
    start, end = page.index("<rules>"), page.index("</rules>") + len("</rules>")
    return page[:start] + "<rules/>" + page[end:]


@pytest.fixture
def proc_page():
    return _page("processing_rules")


@pytest.fixture
def channel_page():
    return _page("channel_rules")


@pytest.fixture
def cache(tmp_path):
    return CacheService(cache_dir=str(tmp_path))


@pytest.fixture
def archive(cache):
    return LegacyArchiveService(cache, RSID)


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
    return flask_app.test_client()


class TestDetectPage:
    def test_processing_rules_page(self, proc_page):
        # This page also calls createRuleSetsFromUI; the XML decides.
        assert detect_page(proc_page) == "processing_rules"

    def test_channel_rules_page(self, channel_page):
        assert detect_page(channel_page) == "channel_rules"

    def test_unrelated_page(self):
        assert detect_page("<html><body>Report Suite Manager</body></html>") is None

    def test_empty_processing_rules_page(self, proc_page):
        # A suite without processing rules: an empty <rules/>, and the page's
        # createRuleSetsFromUI call must not make it look like channel rules.
        empty = _without_processing_rules(proc_page)
        assert detect_page(empty) == "processing_rules"

    def test_processing_rules_page_without_xml_is_not_channel_rules(self, proc_page):
        no_xml = proc_page.split("<!--<textarea")[0]
        assert detect_page(no_xml) is None

    def test_page_rsid(self, proc_page, channel_page):
        assert page_rsid(proc_page) == RSID
        assert page_rsid(channel_page) == RSID

    def test_page_rsid_missing(self):
        assert page_rsid("<html></html>") is None


class TestParseProcessingRules:
    @pytest.fixture
    def rows(self, proc_page):
        return {row["title"]: row for row in parse_processing_rules(proc_page)}

    def test_template_rules_are_skipped(self, proc_page, rows):
        assert "Video Reporting Processing Rule" not in rows
        numbers = [row["ruleNum"] for row in parse_processing_rules(proc_page)]
        assert numbers == list(range(1, 9))

    def test_top_level_not_isset(self, rows):
        row = rows["Set pageName in eVar20"]
        assert row["rules"] == "if evar20 isnotset"
        assert row["matchOn"] == ""
        assert row["actions"] == "overwrite value of evar20 with pagename"

    def test_query_string_operands_and_match_all(self, rows):
        row = rows["Campaign from query string"]
        assert row["rules"] == "if page_url_query 'cid' isset\nif page_url_query 'bid' isset"
        assert row["matchOn"] == "All"
        assert row["actions"] == (
            "overwrite value of campaign with page_url_query 'cid'\n"
            "overwrite value of page_url with page_url_query 'bid'"
        )
        assert row["comment"] == "Copies cid & bid"

    def test_values_match_any_and_custom_values(self, rows):
        row = rows["Quote pages"]
        assert row["rules"] == "if page_url contains 'solar/quote'\nif prop1 equals any of (a, b)"
        assert row["matchOn"] == "Any"
        assert row["actions"] == (
            "set event5 to custom value '1'\n"
            "overwrite value of evar7 with custom value 'quote'"
        )

    def test_delete_value(self, rows):
        row = rows["Delete unknown login state"]
        assert row["rules"] == "if evar38 equals 'unknown'"
        assert row["actions"] == "delete value of evar38"

    def test_set_action_ifs(self, rows):
        row = rows["Mobile context data"]
        assert row["rules"] == ""
        assert row["actions"].splitlines() == [
            "if contextdata.app.buttoncta isset, then overwrite value of evar29 with contextdata.app.buttoncta",
            "if contextdata.app.loginsuccess isset, then set event22 to contextdata.app.loginsuccess",
            "if contextdata.app.reviewtrigger isset, then overwrite value of evar80 with "
            "concatenate('App Review', contextdata.app.reviewtrigger) delimited by ':'",
        ]

    def test_not_equals(self, rows):
        assert rows["Not a test page"]["actions"] == (
            "if prop2 notequals any of (test), then overwrite value of prop3 "
            "with url_part.page_url.path"
        )

    def test_negated_operators_keep_the_not(self, rows):
        row = rows["Not checkout"]
        assert row["rules"].splitlines() == [
            "if pagename notstartswith 'checkout'",
            "if page_url notcontains any of (preview, staging)",
        ]
        assert row["matchOn"] == "All"

    def test_empty_custom_count(self, proc_page):
        page = proc_page.replace("<count>1</count>", "<count/>")
        row = {r["title"]: r for r in parse_processing_rules(page)}["Quote pages"]
        assert row["actions"].splitlines()[0] == "set event5 to custom value ''"

    def test_unconditional_action(self, rows):
        row = rows["Capture User Agent"]
        assert row["rules"] == ""
        assert row["actions"] == "overwrite value of evar96 with user_agent"

    def test_no_xml_raises(self):
        with pytest.raises(AdminPageError, match="No processing rules XML"):
            parse_processing_rules("<html></html>")


class TestParseChannelRules:
    @pytest.fixture
    def rows(self, channel_page):
        return parse_channel_rules(channel_page)

    def test_preset_templates_are_ignored(self, rows):
        assert [row["ruleset_id"] for row in rows] == [1001, 1002]

    def test_ruleset_shape(self, rows):
        assert rows[0] == {
            "ruleset_id": 1001,
            "channel_id": 1,
            "junction": "any",
            "channel_value": {"type": "evar", "id": "26", "query_string_parameter": ""},
            "rules": [
                {"rule_id": 2001,
                 "hit_attribute": {"type": "is_paid_search", "id": "0", "query_string_parameter": ""},
                 "operator": "equals", "matches": []},
                {"rule_id": 2002,
                 "hit_attribute": {"type": "page_qs_param", "id": "0", "query_string_parameter": "s_kwcid"},
                 "operator": "starts_with", "matches": ["AL!"]},
            ],
        }

    def test_referrer_hit_attributes_use_api_14_names(self, rows):
        types = [rule["hit_attribute"]["type"] for rule in rows[1]["rules"]]
        assert types == [
            "external_referring_root_domain",
            "external_referring_domain",
            "is_first_page_of_visit",
            "external_referring_url",
            "referring_url",
        ]
        # Channel values keep the plain name.
        assert rows[1]["channel_value"]["type"] == "referring_domain"

    def test_null_query_string_becomes_empty(self, rows):
        assert rows[1]["channel_value"]["query_string_parameter"] == ""
        assert rows[1]["rules"][1]["hit_attribute"]["query_string_parameter"] == ""

    def test_null_junction_becomes_empty(self, channel_page):
        page = channel_page.replace('"junction":"Any"', '"junction":null', 1)
        assert parse_channel_rules(page)[0]["junction"] == ""

    def test_no_marker_raises(self):
        with pytest.raises(AdminPageError, match="No marketing channel rules"):
            parse_channel_rules("<html></html>")


class TestParseAdminPage:
    def test_unsupported_area(self, proc_page):
        with pytest.raises(AdminPageError, match="isn't supported"):
            parse_admin_page("listvars", proc_page)

    def test_changed_layout_is_reported(self, proc_page):
        # The processing rules page's createRuleSetsFromUI JSON isn't channel data.
        with pytest.raises(AdminPageError, match="layout wasn't recognised"):
            parse_admin_page("channel_rules", proc_page)

    def test_broken_xml_is_reported(self):
        html = '<!--<?xml version="1.0"?>\n<rules><rule><title>x</rules>-->'
        with pytest.raises(AdminPageError, match="layout wasn't recognised"):
            parse_admin_page("processing_rules", html)

    def test_page_without_rules(self):
        html = '<!--<?xml version="1.0"?>\n<rules></rules>-->'
        with pytest.raises(AdminPageError, match="contains no rules"):
            parse_admin_page("processing_rules", html)


class TestPickAdminPage:
    def test_saved_frame_path_reads_the_iframe(self):
        assert saved_frame_path(SAVED_WRAPPER) == "rules page_files/saved_resource.html"

    def test_saved_frame_path_ignores_other_pages(self, proc_page):
        assert saved_frame_path(proc_page) is None

    def test_picks_the_rules_page_from_a_save_as_upload(self, proc_page):
        pages = [("rules page.html", SAVED_WRAPPER),
                 ("rules page_files/other.html", "<html></html>"),
                 ("rules page_files/saved_resource.html", proc_page)]

        assert pick_admin_page("processing_rules", pages) == (proc_page, None)

    def test_picks_the_selected_area_when_both_pages_are_uploaded(self, proc_page, channel_page):
        pages = [("proc.html", proc_page), ("channel.html", channel_page)]

        assert pick_admin_page("channel_rules", pages) == (channel_page, None)

    def test_two_pages_for_the_same_area_are_refused(self, proc_page):
        html, message = pick_admin_page("processing_rules", [("a.html", proc_page),
                                                             ("b.html", proc_page)])

        assert html is None
        assert "2 Processing Rules pages" in message
        assert "a.html, b.html" in message

    def test_other_area_page_is_passed_on_for_its_message(self, channel_page):
        assert pick_admin_page("processing_rules", [("c.html", channel_page)]) == (channel_page, None)

    def test_outer_save_as_page_names_the_file_to_upload(self):
        html, message = pick_admin_page("processing_rules", [("rules page.html", SAVED_WRAPPER)])

        assert html is None
        assert "'rules page.html' is the outer page" in message
        assert "'rules page_files/saved_resource.html'" in message

    def test_unrecognised_page_is_passed_on_for_the_generic_message(self):
        assert pick_admin_page("processing_rules", [("x.html", "<p>hi</p>")]) == ("<p>hi</p>", None)

    def test_nothing_uploaded(self):
        html, message = pick_admin_page("processing_rules", [])

        assert html is None
        assert "No HTML page was uploaded" in message


class TestImportAdminPage:
    def test_imports_processing_rules(self, archive, proc_page):
        ok, message = archive.import_admin_page("processing_rules", proc_page)

        assert ok is True, message
        assert "8 rows" in message
        snapshot = archive.get_snapshot("processing_rules")
        assert snapshot["source"] == "admin-ui"
        assert snapshot["data"][0]["title"] == "Set pageName in eVar20"

    def test_imports_channel_rules(self, archive, channel_page):
        ok, message = archive.import_admin_page("channel_rules", channel_page)

        assert ok is True, message
        assert len(archive.get_snapshot("channel_rules")["data"]) == 2

    def test_page_for_the_other_area_is_rejected(self, archive, channel_page):
        archive.save_snapshot("processing_rules", EXISTING_RULES, source="manual")

        ok, message = archive.import_admin_page("processing_rules", channel_page)

        assert ok is False
        assert "Marketing Channel Processing Rules page" in message
        assert archive.get_snapshot("processing_rules")["data"] == EXISTING_RULES

    def test_other_report_suite_is_rejected(self, archive, proc_page):
        archive.save_snapshot("processing_rules", EXISTING_RULES, source="manual")
        other = proc_page.replace('value="testsuite"', 'value="othersuite"')

        ok, message = archive.import_admin_page("processing_rules", other)

        assert ok is False
        assert "'othersuite'" in message
        assert archive.get_snapshot("processing_rules")["data"] == EXISTING_RULES

    def test_page_without_rsid_is_accepted(self, archive, proc_page):
        no_rsid = proc_page.replace('id="selected_rsid"', 'id="something_else"')

        ok, message = archive.import_admin_page("processing_rules", no_rsid)

        assert ok is True, message

    def test_unrelated_page_is_rejected(self, archive):
        ok, message = archive.import_admin_page("processing_rules", "<html>Login</html>")

        assert ok is False
        assert "doesn't look like an Adobe Analytics admin page" in message
        assert archive.get_snapshot("processing_rules") is None

    def test_empty_rules_page_keeps_existing_snapshot(self, archive):
        archive.save_snapshot("processing_rules", EXISTING_RULES, source="manual")
        html = '<!--<?xml version="1.0"?>\n<rules></rules>-->'

        ok, message = archive.import_admin_page("processing_rules", html)

        assert ok is False
        assert "no rules" in message
        assert archive.get_snapshot("processing_rules")["data"] == EXISTING_RULES

    def test_empty_processing_rules_page_says_no_rules(self, archive, proc_page):
        archive.save_snapshot("processing_rules", EXISTING_RULES, source="manual")

        ok, message = archive.import_admin_page(
            "processing_rules", _without_processing_rules(proc_page))

        assert ok is False
        assert "contains no rules" in message
        assert archive.get_snapshot("processing_rules")["data"] == EXISTING_RULES

    def test_empty_processing_rules_page_is_not_taken_for_channel_rules(self, archive, proc_page):
        ok, message = archive.import_admin_page(
            "channel_rules", _without_processing_rules(proc_page))

        assert ok is False
        assert "This is the Processing Rules page" in message
        assert archive.get_snapshot("channel_rules") is None

    def test_listvars_cannot_be_imported_from_a_page(self, archive, proc_page):
        ok, message = archive.import_admin_page("listvars", proc_page)

        assert ok is False
        assert "can't be imported from an admin UI page" in message


class TestArchiveImportRoute:
    def _upload(self, client, area, html, filename="page.html"):
        return client.post(
            "/acme/archive/import",
            data={"area": area, "page_file": (io.BytesIO(html.encode()), filename)},
            content_type="multipart/form-data",
        )

    def test_archive_page_offers_the_upload(self, client):
        body = client.get("/acme/archive").get_data(as_text=True)

        assert 'enctype="multipart/form-data"' in body
        assert 'name="page_file"' in body

    def test_upload_imports_and_shows_on_processing_rules_page(self, client, proc_page):
        resp = self._upload(client, "processing_rules", proc_page)

        assert resp.status_code == 200
        body = resp.get_data(as_text=True)
        assert "Imported 8 rows" in body
        assert "Admin UI page" in body

        listing = client.get("/acme/processing-rules").get_data(as_text=True)
        assert "Set pageName in eVar20" in listing
        assert "(admin UI import)" in listing

    def test_upload_imports_channel_rules(self, client, channel_page):
        resp = self._upload(client, "channel_rules", channel_page)

        assert "Imported 2 rule sets" in resp.get_data(as_text=True)
        listing = client.get("/acme/channel-rules").get_data(as_text=True)
        assert "external_referring_root_domain" in listing
        assert "example.org" in listing

    def test_oversized_upload_is_refused_with_a_message(self, client, proc_page):
        client.application.config["MAX_CONTENT_LENGTH"] = 1024

        resp = self._upload(client, "processing_rules", proc_page)

        body = resp.get_data(as_text=True)
        assert resp.status_code == 200
        assert "alert-danger" in body
        assert "too large" in body
        assert client.get("/acme/processing-rules").get_data(as_text=True).count("Set pageName in eVar20") == 0

    def test_rejected_upload_shows_the_reason(self, client, channel_page):
        body = self._upload(client, "processing_rules", channel_page).get_data(as_text=True)

        assert "alert-danger" in body
        assert "Marketing Channel Processing Rules page" in body

    def test_json_import_still_works_without_a_file(self, client):
        resp = client.post("/acme/archive/import", data={
            "area": "listvars",
            "payload": '[{"name": "List One"}]',
        })

        assert "Imported 1 row into" in resp.get_data(as_text=True)

    def test_save_as_folder_upload_imports_the_rules_page(self, client, proc_page):
        resp = client.post(
            "/acme/archive/import",
            data={"area": "processing_rules", "page_file": [
                (io.BytesIO(SAVED_WRAPPER.encode()), "rules page.html"),
                (io.BytesIO(b"var x = 1;"), "rules page_files/app.js"),
                (io.BytesIO(proc_page.encode()), "rules page_files/saved_resource.html"),
            ]},
            content_type="multipart/form-data",
        )

        assert "Imported 8 rows" in resp.get_data(as_text=True)

    def test_outer_save_as_page_alone_explains_what_to_upload(self, client):
        body = self._upload(client, "processing_rules", SAVED_WRAPPER,
                            filename="rules page.html").get_data(as_text=True)

        assert "alert-danger" in body
        assert "is the outer page that Save As creates" in body
        assert "saved_resource.html" in body

    def test_only_non_html_files_are_refused(self, client):
        body = self._upload(client, "processing_rules", "var x = 1;",
                            filename="app.js").get_data(as_text=True)

        assert "No HTML page was uploaded" in body

    def test_archive_page_offers_a_folder_drop(self, client):
        body = client.get("/acme/archive").get_data(as_text=True)

        assert 'id="page-drop"' in body
        assert "webkitdirectory" in body
        assert 'name="page_file"' in body and "multiple" in body


class TestDashboardTiles:
    """Processing Rules and ListVars tiles count archived data (#104)."""

    @staticmethod
    def _tile(body, label):
        """The visible words of the dashboard tile titled ``label``."""
        for card in body.split('<a href=')[1:]:
            words = re.sub(r'<[^>]+>', ' ', card.split('>', 1)[1].split('</a>', 1)[0]).split()
            if label.split()[0] in words[:8]:
                return words
        raise AssertionError(f'no {label} tile')

    def test_archived_areas_are_counted_not_pending(self, client, cache):
        archive = LegacyArchiveService(cache, RSID)
        archive.save_snapshot('processing_rules', [
            {'title': f'S{i}', 'rules': 'r', 'actions': 'a'} for i in range(5)])
        archive.save_snapshot('listvars', [{'id': 1, 'name': 'Promos'}, {'id': 2, 'name': 'Tags'}])

        body = client.get('/acme/overview').get_data(as_text=True)

        assert self._tile(body, 'Processing Rules') == [
            '5', 'Processing', 'Rules', 'active', 'rule', 'sections']
        assert self._tile(body, 'ListVars')[:4] == ['ListVars', '66.7%', '2', '/']

    def test_nothing_archived_is_pending(self, client):
        body = client.get('/acme/overview').get_data(as_text=True)

        assert 'Pending' in self._tile(body, 'Processing Rules')
        assert 'Pending' in self._tile(body, 'ListVars')

    def test_listvars_fall_back_to_api_2_dimensions(self, client, cache):
        cache.set(RSID, 'dimensions', [
            {'id': 'variables/listvariable1'}, {'id': 'variables/listvariable1.class'},
            {'id': 'variables/evar1'}])

        tile = self._tile(client.get('/acme/overview').get_data(as_text=True), 'ListVars')

        assert tile[:4] == ['ListVars', '33.3%', '1', '/']


class TestArchiveNote:
    """The archive date is a small note in the table toolbar, not a banner."""

    def test_archived_listing_has_toolbar_note_and_no_banner(self, client, cache):
        LegacyArchiveService(cache, RSID).save_snapshot(
            'processing_rules', [{'title': 'S', 'rules': 'r', 'actions': 'a'}],
            source='admin-ui', captured_at='2026-11-29T11:48:00')

        body = client.get('/acme/processing-rules').get_data(as_text=True)

        assert 'id="archive-note"' in body
        assert 'Archived 2026-11-29 11:48' in body
        assert '(admin UI import)' in body
        assert '<a href="/acme/archive">Archive</a>' in body
        assert 'dt-archive-slot' in body
        assert 'Showing an archived snapshot' not in body

    def test_missing_archive_keeps_the_red_banner(self, client):
        body = client.get('/acme/processing-rules').get_data(as_text=True)

        assert 'no\n        archived snapshot exists yet' in body
        assert 'id="archive-note"' not in body

    def test_cog_menu_links_to_archive(self, client):
        body = client.get('/acme/processing-rules').get_data(as_text=True)
        menu = body.split('id="gearMenu"', 1)[1].split('</div>', 1)[0]

        assert 'href="/acme/archive">Archive</a>' in menu
