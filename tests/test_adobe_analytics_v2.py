"""
Tests for AdobeAnalyticsV2Service (app/services/adobe_analytics_v2.py).

Covers pure logic that doesn't require network access:
- _extract_tag_names: typical tags, empty/missing tags, entries without names
- get_dimensions: request params include the expansion list (tags + eVar config)
- get_metrics: request params include expansion=tags
- extract_evar_config: expansion fields preferred, description-text fallback
- get_marketing_channels: POST body, rsid selection, camelCase transform
"""
import pytest
from unittest.mock import MagicMock, patch

from app.services.adobe_analytics_v2 import AdobeAnalyticsV2Service


@pytest.fixture
def service():
    """Return a service instance with mocked auth and stubbed company ID."""
    auth = MagicMock()
    auth.get_access_token.return_value = "test-token"
    svc = AdobeAnalyticsV2Service(
        auth_service=auth,
        client_id="test-client-id",
        org_id="TEST_ORG@AdobeOrg",
    )
    # Pre-set company ID so _get_global_company_id() never hits the network
    svc._global_company_id = "testco"
    return svc


def _get_passed_params(mock_call):
    """Extract the 'params' dict from a mock call regardless of how it was passed."""
    args, kwargs = mock_call
    return kwargs.get("params") or (args[1] if len(args) > 1 else {})


# ---------------------------------------------------------------------------
# _extract_tag_names
# ---------------------------------------------------------------------------

class TestExtractTagNames:
    def test_returns_comma_separated_names(self):
        obj = {"tags": [{"name": "Alpha"}, {"name": "Beta"}]}
        result = AdobeAnalyticsV2Service._extract_tag_names(obj)
        assert result == "Alpha, Beta"

    def test_returns_single_tag_name(self):
        obj = {"tags": [{"name": "Only"}]}
        result = AdobeAnalyticsV2Service._extract_tag_names(obj)
        assert result == "Only"

    def test_returns_empty_string_when_tags_absent(self):
        obj = {"id": "variables/prop1"}
        result = AdobeAnalyticsV2Service._extract_tag_names(obj)
        assert result == ""

    def test_returns_empty_string_when_tags_is_none(self):
        obj = {"tags": None}
        result = AdobeAnalyticsV2Service._extract_tag_names(obj)
        assert result == ""

    def test_returns_empty_string_when_tags_is_empty_list(self):
        obj = {"tags": []}
        result = AdobeAnalyticsV2Service._extract_tag_names(obj)
        assert result == ""

    def test_skips_entries_without_name_key(self):
        obj = {"tags": [{"id": 1}, {"name": "Valid"}, {}]}
        result = AdobeAnalyticsV2Service._extract_tag_names(obj)
        assert result == "Valid"

    def test_skips_entries_with_empty_name(self):
        obj = {"tags": [{"name": ""}, {"name": "Real"}]}
        result = AdobeAnalyticsV2Service._extract_tag_names(obj)
        assert result == "Real"


# ---------------------------------------------------------------------------
# get_dimensions — expansion=tags in request params
# ---------------------------------------------------------------------------

class TestGetDimensions:
    def test_request_includes_expansion_fields(self, service):
        """get_dimensions must request tags plus the eVar config expansions."""
        fake_dims = [{"id": "variables/prop1", "name": "Page"}]
        with patch.object(service, "_make_request", return_value=fake_dims) as mock_req:
            service.get_dimensions("myrsid")

        mock_req.assert_called_once()
        params = _get_passed_params(mock_req.call_args)
        expansion = params.get("expansion", "")
        for field in (
            "tags",
            "allocationType",
            "expirationType",
            "expirationCustomDays",
            "bindingEvents",
            "merchandisingSyntax",
            "dataType",
            "attributionModel",
            "allowedForReporting",
            "multiValued",
        ):
            assert field in expansion.split(",")

    def test_request_includes_rsid(self, service):
        """get_dimensions must pass the rsid query parameter."""
        with patch.object(service, "_make_request", return_value=[]) as mock_req:
            service.get_dimensions("suite123")

        params = _get_passed_params(mock_req.call_args)
        assert params.get("rsid") == "suite123"

    def test_returns_list_from_api(self, service):
        fake_dims = [{"id": "variables/evar1"}, {"id": "variables/prop1"}]
        with patch.object(service, "_make_request", return_value=fake_dims):
            result = service.get_dimensions("rsid")
        assert result == fake_dims

    def test_returns_empty_list_when_api_returns_dict(self, service):
        with patch.object(service, "_make_request", return_value={"error": "oops"}):
            result = service.get_dimensions("rsid")
        assert result == []


# ---------------------------------------------------------------------------
# get_metrics — expansion=tags in request params
# ---------------------------------------------------------------------------

class TestGetMetrics:
    def test_request_includes_expansion_tags(self, service):
        """get_metrics must pass expansion=tags to the API."""
        with patch.object(service, "_make_request", return_value=[]) as mock_req:
            service.get_metrics("myrsid")

        mock_req.assert_called_once()
        params = _get_passed_params(mock_req.call_args)
        assert params.get("expansion") == "tags"

    def test_request_includes_rsid(self, service):
        """get_metrics must pass the rsid query parameter."""
        with patch.object(service, "_make_request", return_value=[]) as mock_req:
            service.get_metrics("suite456")

        params = _get_passed_params(mock_req.call_args)
        assert params.get("rsid") == "suite456"

    def test_returns_list_from_api(self, service):
        fake_metrics = [{"id": "metrics/event1"}, {"id": "metrics/event2"}]
        with patch.object(service, "_make_request", return_value=fake_metrics):
            result = service.get_metrics("rsid")
        assert result == fake_metrics

    def test_returns_empty_list_when_api_returns_dict(self, service):
        with patch.object(service, "_make_request", return_value={"error": "oops"}):
            result = service.get_metrics("rsid")
        assert result == []


# ---------------------------------------------------------------------------
# Integration: tags flow through transform methods
# ---------------------------------------------------------------------------

class TestTagsInTransforms:
    def test_prop_transform_includes_tag_names(self, service):
        """Tags from the API object reach the transformed prop dict."""
        dim = {
            "id": "variables/prop1",
            "name": "Page",
            "tags": [{"name": "Squad A"}, {"name": "Core"}],
        }
        prop = service._transform_dimension_to_prop(dim)
        assert prop["tags"] == "Squad A, Core"

    def test_prop_transform_empty_tags(self, service):
        dim = {"id": "variables/prop1", "name": "Page", "tags": []}
        prop = service._transform_dimension_to_prop(dim)
        assert prop["tags"] == ""

    def test_evar_transform_includes_tag_names(self, service):
        dim = {
            "id": "variables/evar1",
            "name": "Channel",
            "tags": [{"name": "Marketing"}],
        }
        evar = service._transform_dimension_to_evar(dim)
        assert evar["tags"] == "Marketing"

    def test_evar_transform_no_tags_field(self, service):
        dim = {"id": "variables/evar1", "name": "Channel"}
        evar = service._transform_dimension_to_evar(dim)
        assert evar["tags"] == ""

    def test_event_transform_includes_tag_names(self, service):
        metric = {
            "id": "metrics/event1",
            "name": "Purchase",
            "tags": [{"name": "Revenue"}, {"name": "Checkout"}],
        }
        event = service._transform_metric_to_event(metric)
        assert event["tags"] == "Revenue, Checkout"

    def test_event_transform_no_tags_field(self, service):
        metric = {"id": "metrics/event1", "name": "Purchase"}
        event = service._transform_metric_to_event(metric)
        assert event["tags"] == ""


# ---------------------------------------------------------------------------
# extract_evar_config — expansion fields preferred, description fallback
# ---------------------------------------------------------------------------

class TestExtractEvarConfig:
    def test_expansion_fields_are_used(self):
        """Real expansion fields map straight through to snake_case keys."""
        dim = {
            "id": "variables/evar20",
            "allocationType": "merchandising_last",
            "expirationType": "purchase",
            "expirationCustomDays": 1,
            "merchandisingSyntax": "product",
        }
        config = AdobeAnalyticsV2Service.extract_evar_config(dim)
        assert config["allocation_type"] == "merchandising_last"
        assert config["expiration_type"] == "purchase"
        assert config["expiration_custom_days"] == 1
        assert config["merchandising_syntax"] == "product"

    def test_binding_events_included_when_present(self):
        dim = {
            "allocationType": "merchandising_last",
            "expirationType": "purchase",
            "bindingEvents": ["metrics/event5"],
        }
        config = AdobeAnalyticsV2Service.extract_evar_config(dim)
        assert config["binding_events"] == ["metrics/event5"]

    def test_binding_events_omitted_when_null(self):
        dim = {
            "allocationType": "most_recent_last",
            "expirationType": "visit",
            "bindingEvents": None,
        }
        config = AdobeAnalyticsV2Service.extract_evar_config(dim)
        assert "binding_events" not in config

    def test_expansion_fields_win_over_description(self):
        """When both sources exist, the expansion fields take priority."""
        dim = {
            "allocationType": "linear",
            "expirationType": "day",
            "expirationCustomDays": 30,
            "description": "My eVar. Expiration: Visit. Allocation: Most Recent (Last)",
        }
        config = AdobeAnalyticsV2Service.extract_evar_config(dim)
        assert config["allocation_type"] == "linear"
        assert config["expiration_type"] == "day"
        assert config["expiration_custom_days"] == 30

    def test_falls_back_to_description_parsing(self):
        """Old cached payloads without expansion fields use the description."""
        dim = {"description": "My eVar. Expiration: Purchase. Allocation: Linear"}
        config = AdobeAnalyticsV2Service.extract_evar_config(dim)
        assert config["expiration_type"] == "purchase_event"
        assert config["allocation_type"] == "Linear"

    def test_attribution_model_fills_missing_fields(self):
        """campaign returns null eVar fields but carries an attributionModel."""
        dim = {
            "id": "variables/campaign",
            "allocationType": None,
            "expirationType": None,
            "attributionModel": {
                "func": "allocation-lastTouch_dim",
                "expiration": {"func": "allocation-inactivity",
                               "granularity": "week", "numPeriods": 1},
            },
        }
        config = AdobeAnalyticsV2Service.extract_evar_config(dim)
        assert config["allocation_type"] == "most_recent_last"
        assert config["expiration_type"] == "week"

    def test_expansion_fields_win_over_attribution_model(self):
        dim = {
            "allocationType": "linear",
            "expirationType": "day",
            "attributionModel": {
                "func": "allocation-lastTouch_dim",
                "expiration": {"func": "allocation-container", "context": "sessions"},
            },
        }
        config = AdobeAnalyticsV2Service.extract_evar_config(dim)
        assert config["allocation_type"] == "linear"
        assert config["expiration_type"] == "day"

    def test_empty_dimension_returns_empty_config(self):
        config = AdobeAnalyticsV2Service.extract_evar_config({})
        assert config == {}

    def test_evar_transform_uses_expansion_fields(self, service):
        """_transform_dimension_to_evar surfaces the expansion values."""
        dim = {
            "id": "variables/evar123",
            "name": "Campaign",
            "allocationType": "most_recent_last",
            "expirationType": "day",
            "expirationCustomDays": 30,
        }
        evar = service._transform_dimension_to_evar(dim)
        assert evar["allocation_type"] == "most_recent_last"
        assert evar["expiration_type"] == "day"
        assert evar["expiration_custom_days"] == 30

    def test_evar_transform_defaults_to_empty_strings(self, service):
        """No expansion fields and no description metadata yields '' values."""
        dim = {"id": "variables/evar1", "name": "Plain"}
        evar = service._transform_dimension_to_evar(dim)
        assert evar["allocation_type"] == ""
        assert evar["expiration_type"] == ""
        assert evar["expiration_custom_days"] == ""


# ---------------------------------------------------------------------------
# get_marketing_channels — POST body, rsid selection, transform
# ---------------------------------------------------------------------------

class TestGetMarketingChannels:
    FAKE_RESPONSE = [
        {
            "rsid": "myrsid",
            "marketingChannels": [
                {
                    "channelId": 5,
                    "name": "Direct",
                    "enabled": True,
                    "type": "online",
                    "color": "813AA7",
                    "channelBreakdown": 0,
                    "overrideLastTouchChannel": True,
                },
            ],
        },
        {
            "rsid": "otherrsid",
            "marketingChannels": [
                {"channelId": 1, "name": "Wrong Suite", "enabled": True},
            ],
        },
    ]

    def test_posts_rsid_list_body(self, service):
        with patch.object(service, "_make_request", return_value=[]) as mock_req:
            service.get_marketing_channels("myrsid")

        mock_req.assert_called_once()
        args, kwargs = mock_req.call_args
        assert args[0] == "marketingchannels"
        assert kwargs.get("method") == "POST"
        assert kwargs.get("json_data") == {"rsidList": ["myrsid"]}

    def test_selects_matching_rsid_entry(self, service):
        with patch.object(service, "_make_request", return_value=self.FAKE_RESPONSE):
            channels = service.get_marketing_channels("myrsid")

        assert len(channels) == 1
        assert channels[0]["name"] == "Direct"

    def test_transforms_to_snake_case(self, service):
        with patch.object(service, "_make_request", return_value=self.FAKE_RESPONSE):
            channels = service.get_marketing_channels("myrsid")

        channel = channels[0]
        assert channel["channel_id"] == 5
        assert channel["enabled"] is True
        assert channel["override_last_touch_channel"] is True
        assert channel["channel_breakdown"] == 0
        assert channel["type"] == "online"
        assert channel["color"] == "813AA7"

    def test_returns_empty_list_when_rsid_missing(self, service):
        with patch.object(service, "_make_request", return_value=self.FAKE_RESPONSE):
            channels = service.get_marketing_channels("unknownrsid")
        assert channels == []

    def test_returns_empty_list_when_api_returns_dict(self, service):
        with patch.object(service, "_make_request", return_value={"error": "oops"}):
            channels = service.get_marketing_channels("myrsid")
        assert channels == []

    def test_handles_null_channel_list(self, service):
        response = [{"rsid": "myrsid", "marketingChannels": None}]
        with patch.object(service, "_make_request", return_value=response):
            channels = service.get_marketing_channels("myrsid")
        assert channels == []


# ---------------------------------------------------------------------------
# parse_attribution_model — attributionModel expansion → allocation/expiry
# ---------------------------------------------------------------------------

class TestParseAttributionModel:
    parse = staticmethod(AdobeAnalyticsV2Service.parse_attribution_model)

    def test_visit_expiry(self):
        config = self.parse({
            "func": "allocation-lastTouch_dim",
            "expiration": {"func": "allocation-container", "context": "sessions"},
        })
        assert config == {"allocation_type": "most_recent_last", "expiration_type": "visit"}

    def test_hit_expiry(self):
        config = self.parse({
            "func": "allocation-firstTouch_dim",
            "expiration": {"func": "allocation-container", "context": "hits"},
        })
        assert config == {"allocation_type": "original_value_first", "expiration_type": "hit"}

    def test_one_period_inactivity(self):
        config = self.parse({
            "func": "allocation-lastTouch_dim",
            "expiration": {"func": "allocation-inactivity", "granularity": "week", "numPeriods": 1},
        })
        assert config["expiration_type"] == "week"

    def test_multi_day_inactivity_is_custom_days(self):
        config = self.parse({
            "func": "allocation-lastTouch_dim",
            "expiration": {"func": "allocation-inactivity", "granularity": "day", "numPeriods": 30},
        })
        assert config["expiration_type"] == "custom"
        assert config["expiration_custom_days"] == 30

    def test_multi_week_inactivity(self):
        config = self.parse({
            "func": "allocation-lastTouch_dim",
            "expiration": {"func": "allocation-inactivity", "granularity": "week", "numPeriods": 2},
        })
        assert config["expiration_type"] == "2 weeks"

    def test_instance_has_no_expiry(self):
        assert self.parse({"func": "allocation-instance"}) == {"allocation_type": "instance"}

    def test_unknown_func_is_passed_through(self):
        config = self.parse({"func": "allocation-somethingNew"})
        assert config == {"allocation_type": "allocation-somethingNew"}

    @pytest.mark.parametrize("model", [None, {}, "text", {"expiration": {}}])
    def test_missing_or_malformed_model(self, model):
        assert self.parse(model) == {}
