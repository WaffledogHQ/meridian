"""
Tests for the Channel Setup page (/<client>/marketing-channels, issue #99).

The page shows every field the Marketing Channels API returns, and draws a
colour swatch only for valid hex colours, because the colour is written into
an inline style attribute.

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

RSID = "testsuite"


def _channel(**overrides) -> dict:
    """One channel in the shape AdobeAnalyticsV2Service.get_marketing_channels returns."""
    channel = {
        "channel_id": 1,
        "name": "Paid Search",
        "enabled": True,
        "type": "online",
        "color": "0F59A9",
        "channel_breakdown": 0,
        "override_last_touch_channel": False,
    }
    channel.update(overrides)
    return channel


@pytest.fixture
def api_v2():
    return MagicMock()


@pytest.fixture
def client(tmp_path, api_v2):
    flask_app = Flask(app_package.__name__)
    flask_app.secret_key = "test"
    flask_app.meridian_clients = {
        "acme": {
            "config": {"AW_REPORTSUITE_ID": RSID, "APP_TITLE": "Acme"},
            "api_v2": api_v2,
            "launch": None,
            "cache": CacheService(cache_dir=str(tmp_path)),
        }
    }
    flask_app.config["MERIDIAN_CLIENT_SLUGS"] = {"acme"}
    flask_app.register_blueprint(main_bp)
    return flask_app.test_client()


class TestChannelSetupPage:
    def test_shows_every_api_field(self, client, api_v2):
        api_v2.get_marketing_channels.return_value = [_channel()]

        body = client.get("/acme/marketing-channels").get_data(as_text=True)

        assert re.findall(r"<th>(.*?)</th>", body) == [
            "Marketing Channel Name", "Channel ID", "Type", "Enabled",
            "Override Last Touch Channel", "Channel Breakdown", "Color",
        ]
        assert "online" in body
        assert "0F59A9" in body

    def test_valid_hex_colour_gets_a_swatch(self, client, api_v2):
        api_v2.get_marketing_channels.return_value = [_channel(color="E07804")]

        body = client.get("/acme/marketing-channels").get_data(as_text=True)

        assert 'style="background-color: #E07804"' in body

    def test_invalid_colour_is_shown_as_text_without_a_swatch(self, client, api_v2):
        api_v2.get_marketing_channels.return_value = [_channel(color='red;"><b>x')]

        body = client.get("/acme/marketing-channels").get_data(as_text=True)

        assert "background-color: #red" not in body
        assert '"><b>x' not in body
        assert "red;&#34;&gt;&lt;b&gt;x" in body

    def test_csv_export_includes_new_columns(self, client, api_v2):
        api_v2.get_marketing_channels.return_value = [_channel()]

        csv_text = client.get("/acme/marketing-channels/export").get_data(as_text=True)

        header = csv_text.splitlines()[0]
        assert header == ("Marketing Channel Name,Channel ID,Type,Enabled,"
                          "Override Last Touch Channel,Channel Breakdown,Color")
        assert "online" in csv_text and "0F59A9" in csv_text
