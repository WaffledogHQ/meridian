"""
Adobe Analytics API 2.0 Service
Uses OAuth2 authentication via adobe_auth module
"""
import logging
import re
import statistics
from datetime import datetime, timedelta
from typing import Any, Optional

import requests

from app.services.adobe_auth import OAuth2Auth

logger = logging.getLogger(__name__)


class AdobeAnalyticsV2Service:
    """Service for interacting with Adobe Analytics API 2.0"""

    API_BASE = "https://analytics.adobe.io/api"

    # Discovery endpoint to get company ID (globalCompanyId)
    DISCOVERY_URL = "https://analytics.adobe.io/discovery/me"

    def __init__(self, auth_service: OAuth2Auth, client_id: str, org_id: str):
        """
        Initialize the Adobe Analytics 2.0 service

        Args:
            auth_service: OAuth2Auth instance for token management
            client_id: API client ID (x-api-key header)
            org_id: Organization ID (format: XXXXX@AdobeOrg)
        """
        self.auth_service = auth_service
        self.client_id = client_id
        self.org_id = org_id
        self._global_company_id: Optional[str] = None
        self._discovery_data: Optional[dict] = None
        self._suite_names: dict[str, str] = {}

    def _get_headers(self) -> dict:
        """Get headers required for API requests"""
        return {
            "Authorization": f"Bearer {self.auth_service.get_access_token()}",
            "x-api-key": self.client_id,
            "x-gw-ims-org-id": self.org_id,
            "Content-Type": "application/json",
            "Accept": "application/json"
        }

    def _get_discovery_data(self) -> dict:
        """
        Fetch and cache the discovery endpoint response.

        Result is stored in ``_discovery_data`` so subsequent calls
        (including ``_get_global_company_id`` and ``get_report_suites``)
        share the same in-memory copy without making duplicate HTTP requests.
        """
        if self._discovery_data is not None:
            return self._discovery_data

        logger.info("Fetching discovery data from %s", self.DISCOVERY_URL)
        response = requests.get(
            self.DISCOVERY_URL,
            headers=self._get_headers()
        )

        if not response.ok:
            logger.error(
                "Discovery failed: %s %s - %s",
                response.status_code,
                response.reason,
                response.text
            )
            response.raise_for_status()

        self._discovery_data = response.json()
        return self._discovery_data

    def _get_global_company_id(self) -> str:
        """
        Get the global company ID via discovery endpoint

        The globalCompanyId is required for all API 2.0 requests.
        This is cached after first retrieval.
        """
        if self._global_company_id:
            return self._global_company_id

        data = self._get_discovery_data()
        # Response contains imsOrgs array, each with companies array
        # Find the company matching our org_id
        for ims_org in data.get("imsOrgs", []):
            if ims_org.get("imsOrgId") == self.org_id:
                companies = ims_org.get("companies", [])
                if companies:
                    self._global_company_id = companies[0].get("globalCompanyId")
                    logger.info("Global company ID: %s", self._global_company_id)
                    return self._global_company_id

        # Fallback: try first company from first org
        if data.get("imsOrgs"):
            companies = data["imsOrgs"][0].get("companies", [])
            if companies:
                self._global_company_id = companies[0].get("globalCompanyId")
                logger.warning(
                    "Using fallback global company ID: %s",
                    self._global_company_id
                )
                return self._global_company_id

        raise ValueError("Could not determine globalCompanyId from discovery endpoint")

    def get_experience_cloud_url(
        self, component_type: str, component_id: str, org_alias: Optional[str] = None
    ) -> Optional[str]:
        """
        Build a deep-link URL to the Adobe Experience Cloud Analytics UI.

        Args:
            component_type: ``"segments"`` or ``"calculatedMetrics"``.
            component_id:   The segment or calculated metric ID.
            org_alias:      The company alias that appears after ``@`` in
                            Experience Cloud URLs (e.g. ``"originenergy"``).
                            Comes from the ``EXPERIENCE_CLOUD_ORG`` config key.
                            If absent no URL is returned.

        Returns:
            A full URL string, or ``None`` when either identifier is missing.
        """
        if not org_alias:
            return None

        try:
            global_company_id = self._get_global_company_id()
        except ValueError as exc:
            # If the global company ID cannot be resolved, we return None
            # to match the documented behavior of this helper.
            logger.warning(
                "Unable to resolve global company ID for Experience Cloud URL: %s",
                exc,
            )
            return None

        base = (
            f"https://experience.adobe.com/#/@{org_alias}"
            f"/so:{global_company_id}/analytics/spa"
        )
        return f"{base}/#/components/{component_type}/edit/{component_id}"

    def _make_request(
        self,
        endpoint: str,
        method: str = "GET",
        params: dict = None,
        json_data: dict = None
    ) -> Any:
        """
        Make a request to the Adobe Analytics 2.0 API

        Args:
            endpoint: API endpoint path (without base URL)
            method: HTTP method (GET, POST, etc.)
            params: Query parameters
            json_data: JSON body for POST requests

        Returns:
            JSON response from the API
        """
        global_company_id = self._get_global_company_id()
        url = f"{self.API_BASE}/{global_company_id}/{endpoint.lstrip('/')}"

        logger.debug(
            "Adobe API 2.0 request %s %s params=%s",
            method,
            endpoint,
            list(params.keys()) if params else []
        )

        response = requests.request(
            method=method,
            url=url,
            headers=self._get_headers(),
            params=params,
            json=json_data
        )

        if not response.ok:
            logger.error(
                "Adobe API 2.0 error: %s %s - %s",
                response.status_code,
                response.reason,
                response.text
            )
            response.raise_for_status()

        logger.debug(
            "Adobe API 2.0 response %s status=%s length=%s",
            endpoint,
            response.status_code,
            response.headers.get('Content-Length', 'unknown')
        )

        return response.json()

    def get_report_suites(self) -> list[dict]:
        """
        Get all report suites accessible to this service account.

        Uses the ``reportsuites/collections/suites`` API 2.0 endpoint, which
        returns both base and virtual report suites.  Results are sorted
        alphabetically by name.

        Returns:
            List of dicts with rsid, name, type, currency, and timezone fields.
        """
        results: list[dict] = []
        page = 0
        page_size = 100

        while True:
            data = self._make_request(
                "reportsuites/collections/suites",
                params={
                    "limit": page_size,
                    "page": page,
                },
            )
            content = data.get("content", [])
            if not isinstance(content, list):
                break

            for rs in content:
                results.append({
                    "rsid": rs.get("rsid", ""),
                    "name": rs.get("name", ""),
                    "type": rs.get("type", "base").capitalize(),
                    "currency": rs.get("currency", ""),
                    "timezone": rs.get("timezoneZoneInfo", ""),
                })

            total = data.get("totalElements", 0)
            if len(results) >= total or not content:
                break
            page += 1

        logger.debug("Found %s report suites", len(results))
        return sorted(results, key=lambda x: x.get("name", "").lower())

    def get_report_suite_name(self, rsid: str) -> str:
        """
        Get the friendly name of a report suite.

        Fetches one segment tied to the rsid with expansion=reportSuiteName,
        which is the cheapest API 2.0 call that returns this field.
        Result is cached per rsid on the service instance.

        Args:
            rsid: Report suite ID

        Returns:
            Friendly report suite name, or rsid if not found
        """
        if rsid in self._suite_names:
            return self._suite_names[rsid]

        try:
            result = self._make_request(
                "reportsuites/collections/suites",
                params={"rsids": rsid}
            )
            content = result.get("content", [])
            if content:
                name = content[0].get("name", rsid)
                self._suite_names[rsid] = name
                logger.info("Report suite name for %s: %s", rsid, name)
                return name
        except Exception:
            logger.warning("Could not fetch report suite name for %s", rsid)

        self._suite_names[rsid] = rsid
        return rsid

    # Always request the same complete expansion list. Adobe remembers the
    # expansion set of the first /dimensions call for a report suite, and a
    # later call asking for a subset can come back without those fields.
    DIMENSION_EXPANSION = (
        "tags,allocationType,expirationType,expirationCustomDays,"
        "bindingEvents,merchandisingSyntax,dataType,"
        "attributionModel,allowedForReporting,multiValued"
    )

    # attributionModel "func" → the allocation_type vocabulary API 1.4 used.
    _ATTRIBUTION_ALLOCATION = {
        "allocation-lastTouch_dim": "most_recent_last",
        "allocation-firstTouch_dim": "original_value_first",
        "allocation-linear_dim": "linear",
        "allocation-instance": "instance",
    }

    # attributionModel container contexts → expiration_type.
    _ATTRIBUTION_CONTAINER_EXPIRY = {
        "hits": "hit",
        "sessions": "visit",
    }

    def get_dimensions(self, rsid: str) -> list[dict]:
        """
        Get all dimensions for a report suite

        This returns both props (traffic variables) and eVars (conversion variables)
        mixed together. Use filter methods to separate them.

        Args:
            rsid: Report suite ID

        Returns:
            List of dimension objects, each with a ``tags`` array when the API
            returns tag data (requires the ``expansion=tags`` request parameter).
            The extra expansion values add eVar configuration fields
            (``allocationType``, ``expirationType``, ``expirationCustomDays``,
            ``bindingEvents``, ``merchandisingSyntax``, ``dataType``) that Adobe
            added to API 2.0 ahead of the API 1.4 sunset (August 2026), plus
            ``attributionModel``, ``allowedForReporting`` and ``multiValued``.
        """
        result = self._make_request(
            "dimensions",
            params={"rsid": rsid, "expansion": self.DIMENSION_EXPANSION},
        )

        # API returns array directly
        if isinstance(result, list):
            return result
        return []

    def get_props(self, rsid: str) -> list[dict]:
        """
        Get traffic variables (props) for a report suite

        Props in the 2.0 API are dimensions with id starting with "variables/prop"

        Args:
            rsid: Report suite ID

        Returns:
            List of prop configurations transformed to match 1.4 API format
        """
        dimensions = self.get_dimensions(rsid)

        props = []
        for dim in dimensions:
            dim_id = dim.get("id", "")
            # Props have IDs like "variables/prop1", "variables/prop2", etc.
            if dim_id.startswith("variables/prop"):
                props.append(self._transform_dimension_to_prop(dim))

        # Sort by prop number
        props.sort(key=lambda x: self._extract_number(x.get("id", "")))
        logger.debug("Found %s props for %s", len(props), rsid)
        return props

    def get_evars(self, rsid: str) -> list[dict]:
        """
        Get conversion variables (eVars) for a report suite

        eVars in the 2.0 API are dimensions with id starting with "variables/evar"

        Args:
            rsid: Report suite ID

        Returns:
            List of eVar configurations transformed to match 1.4 API format
        """
        dimensions = self.get_dimensions(rsid)

        evars = []
        for dim in dimensions:
            dim_id = dim.get("id", "")
            # eVars have IDs like "variables/evar1", "variables/evar2", etc.
            if dim_id.startswith("variables/evar"):
                evars.append(self._transform_dimension_to_evar(dim))

        # Sort by evar number
        evars.sort(key=lambda x: self._extract_number(x.get("id", "")))
        logger.debug("Found %s eVars for %s", len(evars), rsid)
        return evars

    def get_metrics(self, rsid: str) -> list[dict]:
        """
        Get all metrics for a report suite

        Args:
            rsid: Report suite ID

        Returns:
            List of metric objects, each with a ``tags`` array when the API
            returns tag data (requires the ``expansion=tags`` request parameter).
        """
        result = self._make_request(
            "metrics",
            params={"rsid": rsid, "expansion": "tags"}
        )

        if isinstance(result, list):
            return result
        return []

    def get_success_events(self, rsid: str) -> list[dict]:
        """
        Get success events for a report suite

        Events in the 2.0 API are metrics with id starting with "metrics/event"

        Args:
            rsid: Report suite ID

        Returns:
            List of event configurations transformed to match 1.4 API format
        """
        metrics = self.get_metrics(rsid)

        events = []
        for metric in metrics:
            metric_id = metric.get("id", "")
            # Events have IDs like "metrics/event1", "metrics/event2", etc.
            if metric_id.startswith("metrics/event"):
                events.append(self._transform_metric_to_event(metric))

        # Sort by event number
        events.sort(key=lambda x: self._extract_number(x.get("id", "")))
        logger.debug("Found %s success events for %s", len(events), rsid)
        return events

    def get_marketing_channels(self, rsid: str) -> list[dict]:
        """
        Get marketing channel configuration for a report suite

        Uses the API 2.0 ``POST /marketingchannels`` endpoint, which takes a
        list of report suite IDs in the request body and returns the channel
        configuration for each.  (POST is used so multiple suites can be
        requested at once — it does not create or modify anything.)

        The output is transformed to the same snake_case shape as the API 1.4
        ``get_marketing_channels`` method so routes and templates work with
        either service.

        Args:
            rsid: Report suite ID

        Returns:
            List of marketing channel configurations
        """
        result = self._make_request(
            "marketingchannels",
            method="POST",
            json_data={"rsidList": [rsid]},
        )

        # Response is a list with one entry per requested report suite:
        # [{"rsid": "...", "marketingChannels": [...]}]
        channels = []
        if isinstance(result, list):
            for suite in result:
                if suite.get("rsid") == rsid:
                    channels = suite.get("marketingChannels") or []
                    break

        transformed = []
        for channel in channels:
            transformed.append(self._transform_marketing_channel(channel))
        logger.debug("Found %s marketing channels for %s", len(transformed), rsid)
        return transformed

    # -------------------------------------------------------------------------
    # Transform methods to convert 2.0 API responses to 1.4 format
    # -------------------------------------------------------------------------

    @staticmethod
    def _extract_tag_names(obj: dict) -> str:
        """Return a comma-separated string of tag names from an API object.

        The Analytics API 2.0 ``expansion=tags`` parameter adds a ``tags``
        array to dimension and metric objects.  Each element is a dict with at
        least a ``name`` key.  If the field is absent (e.g. old cached data
        that predates the expansion parameter) an empty string is returned.

        Args:
            obj: A raw dimension or metric dict from the API.

        Returns:
            Tag names joined with ``", "``, or ``""`` when there are none.
        """
        tags = obj.get("tags") or []
        names = [t["name"] for t in tags if t.get("name")]
        return ", ".join(names)

    def _transform_dimension_to_prop(self, dim: dict) -> dict:
        """Transform a 2.0 dimension to 1.4 prop format"""
        dim_id = dim.get("id", "")
        # Extract prop number from "variables/prop1" -> "prop1"
        prop_id = dim_id.replace("variables/", "")

        # Extract status from reportable list (e.g., ['oberon'] -> 'oberon')
        reportable = dim.get("reportable", [])
        status = ", ".join(reportable) if reportable else ""

        return {
            "id": prop_id,
            "name": dim.get("name", ""),
            "status": status,
            "pathing_enabled": dim.get("pathingEnabled", False),
            "list_enabled": dim.get("listEnabled", False),
            "list_delimiter": dim.get("listDelimiter", ""),
            "tags": self._extract_tag_names(dim),
            "description": dim.get("description", "")
        }

    @staticmethod
    def parse_description_metadata(description: str) -> dict:
        """Parse expiration and allocation from an API 2.0 description field.

        The API 2.0 embeds configuration metadata as structured text at the
        end of the description, e.g.:

            Expiration: Purchase.
            Allocation: Merchandising (Last)

        Returns a dict with keys ``expiration_type``, ``expiration_custom_days``
        and ``allocation_type`` (any may be empty strings).
        """
        result = {
            'expiration_type': '',
            'expiration_custom_days': '',
            'allocation_type': '',
        }
        if not description:
            return result

        # Match "Expiration: <value>." — value may include digits + text
        exp_match = re.search(r'Expiration:\s*(.+?)\.', description)
        if exp_match:
            raw = exp_match.group(1).strip()
            # Check for custom-day format, e.g. "30 Days"
            days_match = re.match(r'^(\d+)\s*[Dd]ays?$', raw)
            if days_match:
                result['expiration_custom_days'] = days_match.group(1)
                result['expiration_type'] = 'custom'
            else:
                # Map common labels to the canonical keys the template expects
                label_map = {
                    'hit': 'hit',
                    'visit': 'visit',
                    'day': 'day',
                    'week': 'week',
                    'month': 'month',
                    'quarter': 'quarter',
                    'year': 'year',
                    'purchase': 'purchase_event',
                    'purchase event': 'purchase_event',
                    'product view': 'product_view',
                    'never': 'never',
                }
                result['expiration_type'] = label_map.get(raw.lower(), raw)

        # Match "Allocation: <value>" (may or may not end with period)
        alloc_match = re.search(r'Allocation:\s*(.+?)\.?\s*$', description, re.MULTILINE)
        if alloc_match:
            result['allocation_type'] = alloc_match.group(1).strip()

        return result

    @classmethod
    def parse_attribution_model(cls, model: dict | None) -> dict:
        """Turn an ``attributionModel`` expansion value into allocation/expiry.

        Examples from a live report suite::

            {"func": "allocation-lastTouch_dim",
             "expiration": {"func": "allocation-container", "context": "sessions"}}
            → allocation ``most_recent_last``, expiration ``visit``

            {"func": "allocation-lastTouch_dim",
             "expiration": {"func": "allocation-inactivity",
                            "granularity": "week", "numPeriods": 1}}
            → allocation ``most_recent_last``, expiration ``week``

            {"func": "allocation-instance"}
            → allocation ``instance`` (no expiration)

        Unknown ``func`` values are returned as-is so the page still shows
        something rather than nothing.

        Returns:
            Dict with any of ``allocation_type``, ``expiration_type`` and
            ``expiration_custom_days``.
        """
        if not isinstance(model, dict) or not model.get("func"):
            return {}

        func = model["func"]
        config = {"allocation_type": cls._ATTRIBUTION_ALLOCATION.get(func, func)}

        expiration = model.get("expiration")
        if not isinstance(expiration, dict):
            return config

        exp_func = expiration.get("func")
        if exp_func == "allocation-container":
            context = expiration.get("context")
            if context:
                config["expiration_type"] = cls._ATTRIBUTION_CONTAINER_EXPIRY.get(context, context)
        elif exp_func == "allocation-inactivity":
            granularity = expiration.get("granularity")
            periods = expiration.get("numPeriods") or 1
            if granularity == "day":
                if periods == 1:
                    config["expiration_type"] = "day"
                else:
                    config["expiration_type"] = "custom"
                    config["expiration_custom_days"] = periods
            elif granularity:
                config["expiration_type"] = (
                    granularity if periods == 1 else f"{periods} {granularity}s"
                )
        elif exp_func:
            config["expiration_type"] = exp_func

        return config

    @staticmethod
    def extract_evar_config(dim: dict) -> dict:
        """Extract eVar configuration fields from a raw 2.0 dimension.

        Prefers the real configuration fields that the
        ``expansion=allocationType,expirationType,...`` request parameter adds
        to each dimension.  Live comparison shows these values are identical to
        what API 1.4 ``ReportSuite.GetEvars`` returns (e.g. allocation
        ``merchandising_last``, expiration ``day`` with ``expirationCustomDays``
        30), so the mapping is a plain camelCase → snake_case rename.

        Then falls back to the ``attributionModel`` expansion (which also
        covers core dimensions such as ``campaign``, where the eVar fields are
        null), and finally to :meth:`parse_description_metadata` (structured
        text in the description field) for older cached payloads.

        Args:
            dim: A raw dimension dict from the API (or cache).

        Returns:
            Dict with any of ``allocation_type``, ``expiration_type``,
            ``expiration_custom_days``, ``merchandising_syntax`` and
            ``binding_events`` that could be determined.  Keys with no
            available value are omitted.
        """
        config = {}

        if dim.get("allocationType"):
            config["allocation_type"] = dim.get("allocationType")
        if dim.get("expirationType"):
            config["expiration_type"] = dim.get("expirationType")
            config["expiration_custom_days"] = dim.get("expirationCustomDays")
        if dim.get("merchandisingSyntax"):
            config["merchandising_syntax"] = dim.get("merchandisingSyntax")
        if dim.get("bindingEvents"):
            config["binding_events"] = dim.get("bindingEvents")

        # attributionModel fills the gaps (campaign, product and other core
        # dimensions return null eVar fields but do carry a model).
        if "allocation_type" not in config or "expiration_type" not in config:
            modelled = AdobeAnalyticsV2Service.parse_attribution_model(
                dim.get("attributionModel")
            )
            if "allocation_type" not in config and modelled.get("allocation_type"):
                config["allocation_type"] = modelled["allocation_type"]
            if "expiration_type" not in config and modelled.get("expiration_type"):
                config["expiration_type"] = modelled["expiration_type"]
                if modelled.get("expiration_custom_days"):
                    config["expiration_custom_days"] = modelled["expiration_custom_days"]

        # Fallback for cached payloads that predate the expansion fields.
        if "allocation_type" not in config or "expiration_type" not in config:
            parsed = AdobeAnalyticsV2Service.parse_description_metadata(
                dim.get("description", "")
            )
            if "expiration_type" not in config and parsed["expiration_type"]:
                config["expiration_type"] = parsed["expiration_type"]
                config["expiration_custom_days"] = parsed["expiration_custom_days"]
            if "allocation_type" not in config and parsed["allocation_type"]:
                config["allocation_type"] = parsed["allocation_type"]

        return config

    def _transform_dimension_to_evar(self, dim: dict) -> dict:
        """Transform a 2.0 dimension to 1.4 eVar format"""
        dim_id = dim.get("id", "")
        # Extract evar number from "variables/evar1" -> "evar1"
        evar_id = dim_id.replace("variables/", "")

        # Extract status from reportable list (e.g., ['oberon'] -> 'oberon')
        reportable = dim.get("reportable", [])
        status = ", ".join(reportable) if reportable else ""

        # Configuration comes from the expansion fields when present, with a
        # description-text fallback for older cached payloads.
        config = self.extract_evar_config(dim)

        return {
            "id": evar_id,
            "name": dim.get("name", ""),
            "status": status,
            "type": dim.get("type", "text string"),
            "expiration_type": config.get("expiration_type", ""),
            "expiration_custom_days": config.get("expiration_custom_days", ""),
            "allocation_type": config.get("allocation_type", ""),
            "tags": self._extract_tag_names(dim),
            "description": dim.get("description", "")
        }

    @staticmethod
    def _transform_marketing_channel(channel: dict) -> dict:
        """Transform a 2.0 marketing channel to the 1.4 snake_case format"""
        return {
            "channel_id": channel.get("channelId"),
            "name": channel.get("name", ""),
            "enabled": channel.get("enabled", False),
            "type": channel.get("type", ""),
            "color": channel.get("color", ""),
            "channel_breakdown": channel.get("channelBreakdown"),
            "override_last_touch_channel": channel.get("overrideLastTouchChannel", False),
        }

    def _transform_metric_to_event(self, metric: dict) -> dict:
        """Transform a 2.0 metric to 1.4 event format"""
        metric_id = metric.get("id", "")
        # Extract event number from "metrics/event1" -> "event1"
        event_id = metric_id.replace("metrics/", "")

        return {
            "id": event_id,
            "name": metric.get("name", ""),
            "type": metric.get("type", ""),
            "serialization": metric.get("serialization", ""),
            "tags": self._extract_tag_names(metric),
            "description": metric.get("description", "")
        }

    # -------------------------------------------------------------------------
    # Dimension Detail Methods
    # -------------------------------------------------------------------------

    def get_dimension(self, rsid: str, dimension_id: str) -> dict:
        """
        Get details for a single dimension

        Args:
            rsid: Report suite ID
            dimension_id: Dimension ID (e.g., 'variables/prop1' or 'prop1')

        Returns:
            Dimension configuration details
        """
        # Ensure dimension_id has 'variables/' prefix for matching
        if not dimension_id.startswith("variables/"):
            dimension_id = f"variables/{dimension_id}"

        # Get all dimensions and filter for the specific one
        # This is more reliable than the single dimension endpoint
        dimensions = self.get_dimensions(rsid)

        for dim in dimensions:
            if dim.get("id") == dimension_id:
                return dim

        # Not found
        return {}

    def get_metric(self, rsid: str, metric_id: str) -> dict:
        """
        Get details for a single metric/event

        Args:
            rsid: Report suite ID
            metric_id: Metric ID (e.g., 'metrics/event1' or 'event1')

        Returns:
            Metric configuration details
        """
        # Ensure metric_id has 'metrics/' prefix for matching
        if not metric_id.startswith("metrics/"):
            metric_id = f"metrics/{metric_id}"

        # Get all metrics and filter for the specific one
        metrics = self.get_metrics(rsid)

        for metric in metrics:
            if metric.get("id") == metric_id:
                return metric

        # Not found
        return {}

    def _fetch_trend_data(self, rsid: str, metric_id: str, days: int) -> dict:
        """Fetch daily trend data for a single metric ID.

        Shared implementation used by ``get_event_trend`` and
        ``get_metric_trend``.  The caller is responsible for normalising
        ``metric_id`` to the correct format before calling this method.

        Args:
            rsid:      Report suite ID.
            metric_id: Fully-qualified metric ID as it should appear in the
                       request body (e.g. ``'metrics/event1'`` or
                       ``'cm200000529_abc'``).
            days:      Number of days to look back from today.

        Returns:
            Dict with ``'dates'``, ``'values'``, and ``'stats'``
            (avg, median, max, min).
        """
        end_date = datetime.now()
        start_date = end_date - timedelta(days=days)

        request_body = {
            "rsid": rsid,
            "globalFilters": [
                {
                    "type": "dateRange",
                    "dateRange": (
                        f"{start_date.strftime('%Y-%m-%dT00:00:00')}/"
                        f"{end_date.strftime('%Y-%m-%dT23:59:59')}"
                    ),
                }
            ],
            "metricContainer": {"metrics": [{"id": metric_id}]},
            "dimension": "variables/daterangeday",
            "settings": {"dimensionSort": "asc", "limit": days + 1},
        }

        result = self._make_request("reports", method="POST", json_data=request_body)

        dates = []
        values = []
        for row in result.get("rows", []):
            # daterangeday returns dates like "Jan 1, 2024"
            dates.append(row.get("value", ""))
            row_data = row.get("data", [0])
            raw = row_data[0] if row_data else 0
            # The API can return strings ("N/A") for some metrics; coerce to float.
            values.append(raw if isinstance(raw, (int, float)) else 0)

        stats = {}
        if values:
            stats = {
                "avg": round(sum(values) / len(values), 1),
                "median": round(statistics.median(values), 1),
                "max": max(values),
                "min": min(values),
            }

        return {"dates": dates, "values": values, "stats": stats}

    def get_event_trend(self, rsid: str, event_id: str, days: int = 30) -> dict:
        """
        Get daily trend data for an event (total occurrences per day).

        Args:
            rsid:     Report suite ID
            event_id: Event ID (e.g., ``'metrics/event1'`` or ``'event1'``)
            days:     Number of days to look back

        Returns:
            Dict with ``'dates'``, ``'values'``, and ``'stats'``
            (avg, median, max, min)
        """
        if not event_id.startswith("metrics/"):
            event_id = f"metrics/{event_id}"
        return self._fetch_trend_data(rsid, event_id, days)

    def get_metric_trend(self, rsid: str, metric_id: str, days: int = 30) -> dict:
        """
        Get daily trend data for a calculated metric.

        Args:
            rsid:      Report suite ID
            metric_id: Calculated metric ID (e.g., ``'cm200000529_abc'``) —
                       used as-is, no ``'metrics/'`` prefix added
            days:      Number of days to look back

        Returns:
            Dict with ``'dates'``, ``'values'``, and ``'stats'``
            (avg, median, max, min)
        """
        return self._fetch_trend_data(rsid, metric_id, days)

    def get_top_items(
        self,
        rsid: str,
        dimension: str,
        metric: str = "occurrences",
        limit: int = 10,
        days: int = 30
    ) -> list[dict]:
        """
        Get top items for a dimension

        Args:
            rsid: Report suite ID
            dimension: Dimension ID (e.g., 'variables/prop1')
            metric: Metric to rank by ('occurrences' or 'instances')
            limit: Number of items to return
            days: Number of days to look back

        Returns:
            List of top items with value, count, and percentage
        """
        end_date = datetime.now()
        start_date = end_date - timedelta(days=days)

        # Use POST /reports endpoint (more reliable permissions than GET /topItems)
        request_body = {
            "rsid": rsid,
            "globalFilters": [
                {
                    "type": "dateRange",
                    "dateRange": f"{start_date.strftime('%Y-%m-%dT00:00:00')}/{end_date.strftime('%Y-%m-%dT23:59:59')}"
                }
            ],
            "metricContainer": {
                "metrics": [{"id": f"metrics/{metric}"}]
            },
            "dimension": dimension,
            "settings": {
                "limit": limit,
                "page": 0
            }
        }

        result = self._make_request("reports", method="POST", json_data=request_body)

        # Transform response to simpler format with percentages
        items = []
        rows = result.get("rows", [])
        total = sum(row.get("data", [0])[0] for row in rows if row.get("data"))

        for row in rows:
            value = row.get("value", "")
            count = row.get("data", [0])[0] if row.get("data") else 0
            percentage = (count / total * 100) if total > 0 else 0
            items.append({
                "value": value,
                "count": count,
                "percentage": round(percentage, 1)
            })

        return items

    @staticmethod
    def _dimension_exists_filter(dimension: str) -> dict:
        """Build an inline segment globalFilter that restricts a report to hits
        where *dimension* has a value (i.e. is not Unspecified / not set).

        Args:
            dimension: Full dimension ID, e.g. 'variables/prop1' or 'variables/event3'.

        Returns:
            A ``ReportFilter`` dict with ``type: "segment"`` and an inline
            ``segmentDefinition`` using the Adobe Analytics API 2.0 predicate
            grammar (``exists`` for props/evars/listvars, ``event-exists`` for
            events).
        """
        is_event = dimension.startswith('variables/event')
        pred_func = 'event-exists' if is_event else 'exists'
        val_func = 'event' if is_event else 'attr'
        return {
            "type": "segment",
            "segmentDefinition": {
                "container": {
                    "func": "container",
                    "context": "hits",
                    "pred": {
                        "func": pred_func,
                        "val": {
                            "func": val_func,
                            "name": dimension,
                        },
                    },
                }
            },
        }

    @staticmethod
    def _resolve_trend_metric(dimension: str, default_metric: str) -> dict:
        """Return the metricContainer and optional globalFilter for a trend query.

        Each variable type requires a different strategy to count only hits where
        that variable was actually set:

        * **eVars** — built-in ``evar<n>instances`` metric; no filter needed.
        * **Props** — ``occurrences`` scoped via an inline segment attached to the
          metric through ``metricFilters`` (matches the Adobe Analysis Workspace
          approach for hit-level dimensions).
        * **Events** — ``occurrences`` filtered via an inline ``event-exists``
          segment in ``globalFilters`` (confirmed working in production).
        * **listVars** — treated the same as props until confirmed otherwise.

        Args:
            dimension: Full dimension ID, e.g. ``'variables/prop1'``.
            default_metric: Base metric name (without ``metrics/`` prefix) used
                for non-eVar dimensions.

        Returns:
            Dict with keys:
            ``metric_container`` — full ``metricContainer`` dict for the request body.
            ``global_filter``    — extra entry for ``globalFilters``, or ``None``.
        """
        var_name = dimension.split('/')[-1]  # e.g. "evar1", "prop3", "event5"

        if var_name.startswith('evar'):
            # Built-in instances metric — no filter required.
            return {
                "metric_container": {"metrics": [{"id": f"metrics/{var_name}instances"}]},
                "global_filter": None,
            }

        if var_name.startswith('prop') or var_name.startswith('list'):
            # Props / listVars: hit-level dimensions.  Workspace attaches the
            # "dimension exists" segment directly to the metric via metricFilters.
            return {
                "metric_container": {
                    "metrics": [{"id": f"metrics/{default_metric}", "filters": ["0"]}],
                    "metricFilters": [{
                        "id": "0",
                        "type": "segment",
                        "segmentDefinition": {
                            "func": "segment",
                            "version": [1, 0, 0],
                            "container": {
                                "func": "container",
                                "context": "hits",
                                "pred": {
                                    "func": "exists",
                                    "val": {"func": "attr", "name": dimension},
                                },
                            },
                        },
                    }],
                },
                "global_filter": None,
            }

        # Events: globalFilters segment with event-exists predicate.
        return {
            "metric_container": {"metrics": [{"id": f"metrics/{default_metric}"}]},
            "global_filter": AdobeAnalyticsV2Service._dimension_exists_filter(dimension),
        }

    def get_dimension_trend(
        self,
        rsid: str,
        dimension: str,
        metric: str = "occurrences",
        days: int = 30
    ) -> dict:
        """
        Get daily trend data for a dimension, scoped to hits where that
        dimension has a value.

        Strategy per variable type (see ``_resolve_trend_metric``):
        * eVars   — ``metrics/evar<n>instances``
        * Props   — ``metrics/occurrences`` + inline ``exists`` segment via metricFilters
        * Events  — ``metrics/occurrences`` + ``event-exists`` segment via globalFilters
        * listVars — same as props

        Args:
            rsid: Report suite ID
            dimension: Dimension ID (e.g., 'variables/prop1', 'variables/evar1')
            metric: Base metric name used as fallback for non-eVar dimensions
            days: Number of days to look back

        Returns:
            Dict with 'dates', 'values', and 'stats' (avg, median, max, min)
        """
        end_date = datetime.now()
        start_date = end_date - timedelta(days=days)

        resolved = self._resolve_trend_metric(dimension, metric)

        global_filters: list[dict] = [
            {
                "type": "dateRange",
                "dateRange": f"{start_date.strftime('%Y-%m-%dT00:00:00')}/{end_date.strftime('%Y-%m-%dT23:59:59')}"
            }
        ]
        if resolved["global_filter"] is not None:
            global_filters.append(resolved["global_filter"])

        request_body = {
            "rsid": rsid,
            "globalFilters": global_filters,
            "metricContainer": resolved["metric_container"],
            "dimension": "variables/daterangeday",
            "settings": {
                "countRepeatInstances": True,
                "nonesBehavior": "return-nones",
                "dimensionSort": "asc",
                "limit": days + 5,
            }
        }

        result = self._make_request("reports", method="POST", json_data=request_body)

        # Extract dates and values from response
        dates = []
        values = []

        for row in result.get("rows", []):
            # daterangeday returns dates like "Jan 1, 2024"
            date_str = row.get("value", "")
            dates.append(date_str)

            # Get the metric value (first metric in our request)
            row_data = row.get("data", [0])
            value = row_data[0] if row_data else 0
            values.append(value)

        # Calculate statistics
        stats = {}
        if values:
            numeric_values = [v for v in values if isinstance(v, (int, float))]
            if numeric_values:
                stats = {
                    "avg": round(sum(numeric_values) / len(numeric_values), 1),
                    "median": round(statistics.median(numeric_values), 1),
                    "max": max(numeric_values),
                    "min": min(numeric_values)
                }

        return {"dates": dates, "values": values, "stats": stats}

    def get_segment(self, segment_id: str) -> dict:
        """
        Get full detail for a single segment.

        Args:
            segment_id: Segment ID (e.g. 's200000529_615bafc93a56e92d9dd2eaa0')

        Returns:
            Segment dict with all expanded fields, or empty dict if not found.
        """
        try:
            return self._make_request(
                f"segments/{segment_id}",
                params={"expansion": "ownerFullName,modified,tags,definition,compatibility"},
            )
        except Exception:
            logger.warning("Could not fetch segment %s", segment_id)
            return {}

    def get_calculated_metric(self, cm_id: str) -> dict:
        """
        Get full detail for a single calculated metric.

        Args:
            cm_id: Calculated metric ID (e.g. 'cm200000529_...')

        Returns:
            Calculated metric dict with all expanded fields, or empty dict.
        """
        try:
            return self._make_request(
                f"calculatedmetrics/{cm_id}",
                params={"expansion": "ownerFullName,modified,tags,definition"},
            )
        except Exception:
            logger.warning("Could not fetch calculated metric %s", cm_id)
            return {}

    def get_calculated_metrics(self, rsid: str) -> list[dict]:
        """
        Get all calculated metrics for a report suite (all pages).

        Uses includeType=all so company-level calculated metrics (which have no
        owner RSID binding) are included alongside RSID-specific ones.

        Args:
            rsid: Report suite ID

        Returns:
            List of calculated metric dicts with id, name, description, type,
            polarity, precision, owner, modified, and tags fields.
        """
        results: list[dict] = []
        page = 0
        page_size = 1000

        while True:
            data = self._make_request(
                "calculatedmetrics",
                params={
                    "rsids": rsid,
                    "includeType": "all",
                    "expansion": "ownerFullName,modified,tags,definition",
                    "limit": page_size,
                    "page": page,
                    "sortProperty": "name",
                    "sortDirection": "ASC",
                },
            )

            content = data.get("content", [])
            if not isinstance(content, list):
                break

            for cm in content:
                owner_obj = cm.get("owner") or {}
                tags_list = cm.get("tags") or []
                tag_names = ", ".join(
                    t.get("name", "") for t in tags_list if t.get("name")
                )
                results.append({
                    "id": cm.get("id", ""),
                    "name": cm.get("name", ""),
                    "description": cm.get("description", ""),
                    "type": cm.get("type", ""),
                    "polarity": cm.get("polarity", ""),
                    "precision": cm.get("precision", ""),
                    "owner": owner_obj.get("name") or owner_obj.get("login", ""),
                    "modified": (cm.get("modified") or "")[:10],
                    "tags": tag_names,
                    "definition": cm.get("definition"),
                })

            total = data.get("totalElements", 0)
            if len(results) >= total or not content:
                break
            page += 1

        logger.debug("Found %s calculated metrics for %s", len(results), rsid)
        return results

    def get_segments(self, rsid: str) -> list[dict]:
        """
        Get all segments for a report suite (all pages).

        Fetches segments tied to ``rsid``, paging through the API until all
        results are collected.  Each segment is normalised to a flat dict so
        the route layer can use it directly without further processing.

        Args:
            rsid: Report suite ID

        Returns:
            List of segment dicts with id, name, description, owner,
            modified, and tags fields.
        """
        segments: list[dict] = []
        page = 0
        page_size = 1000  # maximum allowed by the API

        while True:
            result = self._make_request(
                "segments",
                params={
                    "rsids": rsid,
                    "includeType": "all",
                    "expansion": "ownerFullName,modified,tags,definition",
                    "limit": page_size,
                    "page": page,
                    "sortProperty": "name",
                    "sortDirection": "ASC",
                },
            )

            # Response is a paginated envelope: {"content": [...], "totalElements": N, ...}
            content = result.get("content", [])
            if not isinstance(content, list):
                break

            for seg in content:
                owner_obj = seg.get("owner") or {}
                tags_list = seg.get("tags") or []
                tag_names = ", ".join(
                    t.get("name", "") for t in tags_list if t.get("name")
                )
                segments.append({
                    "id": seg.get("id", ""),
                    "name": seg.get("name", ""),
                    "description": seg.get("description", ""),
                    "owner": owner_obj.get("name") or owner_obj.get("login", ""),
                    "modified": (seg.get("modified") or "")[:10],  # keep date only
                    "tags": tag_names,
                    "definition": seg.get("definition"),
                })

            total = result.get("totalElements", 0)
            if len(segments) >= total or not content:
                break
            page += 1

        logger.debug("Found %s segments for %s", len(segments), rsid)
        return segments

    @staticmethod
    def _extract_number(s: str) -> int:
        """Extract numeric suffix from a string like 'prop1' -> 1"""
        match = re.search(r'(\d+)$', s)
        return int(match.group(1)) if match else 0

