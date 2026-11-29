"""
Main routes for the Meridian application.

This module defines every URL route served under the /<client>/ prefix.
Each route follows the same pattern:

    1. Read the report suite ID and API service from Flask's request-scoped
       ``g`` object (populated by ``_load_client_context``).
    2. Fetch data via ``get_cached_data()``, which wraps the cache service
       and only calls the Adobe API on a cache miss.
    3. Pass the data to a Jinja2 template via ``render_template`` or the
       ``render_listing`` helper.

Multi-client routing
--------------------
Every route URL starts with ``/<client>/``.  The ``_extract_client``
preprocessor strips this segment into ``g.client_slug``, and
``_load_client_context`` validates it and loads the matching service bundle
(API clients, cache, config) onto ``g``.  This means route functions never
need to reference the client slug directly — they always read from ``g``.

Error handling
--------------
Unhandled ``requests`` exceptions (e.g. timeouts or connection errors from
any outbound HTTP call — API 2.0, Reactor/Launch, or Adobe IMS sign-in) are
caught by ``handle_api_error`` and rendered as a friendly error page that names
the service that failed.  Debug mode
includes a full Python traceback; production omits it.
"""
import csv
import io
import json
import logging
import os
import re
import traceback as _traceback
from typing import Any
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from flask import Blueprint, render_template, current_app, Response, request, jsonify, redirect, abort, make_response, g, url_for

import requests
from markupsafe import Markup, escape
from werkzeug.exceptions import RequestEntityTooLarge

from app.services.admin_ui_import import ADMIN_PAGE_LABELS, pick_admin_page
from app.services.adobe_analytics_v2 import AdobeAnalyticsV2Service
from app.services.cache import CONFIG_TTL_HOURS
from app.services.legacy_archive import ARCHIVED_AREAS, LegacyArchiveService
from app.services import notes as notes_service


logger = logging.getLogger(__name__)

main_bp = Blueprint('main', __name__)


# ── Client routing hooks ───────────────────────────────────────────────────────

@main_bp.url_value_preprocessor
def _extract_client(endpoint, values):
    """Pop 'client' from URL values into g so route functions don't need it."""
    if values is None:
        g.client_slug = None
        return
    g.client_slug = values.pop('client', None)


@main_bp.url_defaults
def _inject_client(endpoint, values):
    """Re-inject the client slug for url_for() calls that need it."""
    if 'client' not in values and g.get('client_slug'):
        values['client'] = g.client_slug


@main_bp.before_request
def _load_client_context():
    """Validate the client slug and attach per-client services to g."""
    slug = g.get('client_slug')
    if not slug:
        abort(404)
    ctx = current_app.meridian_clients.get(slug)
    if ctx is None:
        abort(404)
    g.client_config = ctx['config']
    g.api           = ctx['api_v2']
    g.launch        = ctx.get('launch')
    g.cache         = ctx['cache']


# Outbound hosts → the service name shown on the error page.
_API_ERROR_LABELS = {
    'analytics.adobe.io': 'Adobe Analytics API 2.0',
    'reactor.adobe.io':   'Adobe Launch (Reactor) API',
    'adobelogin.com':     'Adobe IMS sign-in',
}


def _failed_service_label(exc: Exception) -> str:
    """Name the Adobe service whose request raised ``exc``.

    ``requests`` exceptions carry the request that failed (``exc.request``),
    so the label comes from its URL host. Anything unrecognised gets the
    generic "Adobe API".
    """
    url = getattr(getattr(exc, 'request', None), 'url', None) or ''
    host = urlparse(url).hostname or ''
    for suffix, label in _API_ERROR_LABELS.items():
        if host == suffix or host.endswith('.' + suffix):
            return label
    return 'Adobe API'


def _render_api_error(exc: Exception, status: int = 503):
    """Render the API error page.

    Full Python traceback is included only when the app is running in debug
    mode, so it is never exposed in production or client deployments.

    Args:
        exc:    The exception that caused the failure.
        status: HTTP status code to return (default 503 Service Unavailable).
    """
    tb_text = _traceback.format_exc() if current_app.debug else None
    return render_template(
        '_api_error.html',
        title='API Unavailable',
        rsid=(g.get('client_config') or {}).get('AW_REPORTSUITE_ID', ''),
        cache_info=None,
        active_tab=None,
        dimension_id=None,
        api_label=_failed_service_label(exc),
        error_type=type(exc).__name__,
        error_message=str(exc),
        traceback_text=tb_text,
    ), status


@main_bp.app_errorhandler(requests.exceptions.RequestException)
def handle_api_error(exc: requests.exceptions.RequestException):
    """Catch any unhandled requests error and show a friendly error page.

    This covers ReadTimeout, ConnectionError, HTTPError, etc. that bubble up
    from Adobe API calls in route functions.  Errors already caught inside
    ThreadPoolExecutor loops (evar_detail) don't reach here.
    """
    logger.warning("Adobe API request failed — returning error page: %s", exc)
    return _render_api_error(exc)


@main_bp.app_context_processor
def inject_globals():
    """Inject global values into all templates."""
    # Outside a client request (e.g. error pages before routing), g may not have
    # client_config — return safe defaults so templates don't crash.
    client_config = g.get('client_config') or {}
    client_slug   = g.get('client_slug', '')

    rsid       = client_config.get('AW_REPORTSUITE_ID', '')
    app_title  = client_config.get('APP_TITLE', 'Meridian')

    # Resolve suite name once per client and cache it on the client bundle.
    ctx = current_app.meridian_clients.get(client_slug, {})
    suite_name = ctx.get('resolved_suite_name')

    if suite_name is None:
        suite_name = client_config.get('REPORTSUITE_NAME')
        api_service = g.get('api')
        if not suite_name and api_service is not None:
            try:
                suite_name = api_service.get_report_suite_name(rsid)
            except Exception:
                logger.warning("Could not resolve suite name for %s; falling back to RSID", rsid)
                suite_name = rsid
        suite_name = suite_name or rsid
        if ctx:
            ctx['resolved_suite_name'] = suite_name

    return {
        'git_branch':  current_app.config.get('GIT_BRANCH'),
        'git_commit':  current_app.config.get('GIT_COMMIT'),
        'suite_name':  suite_name,
        'app_title':   app_title,
        'client_slug':          client_slug,
        'all_clients':          list(current_app.meridian_clients.keys()),
        'config':               client_config,
        'stale_cache_notices':  getattr(g, 'stale_cache_notices', []),
    }


def get_api_service():
    """Get the primary Adobe Analytics service for the current client."""
    return g.api


def get_rsid() -> str:
    """Get the report suite ID for the current client."""
    return g.client_config['AW_REPORTSUITE_ID']


def format_stale_age(age: timedelta) -> str:
    """Return a human-readable description of how old stale cache data is."""
    total_seconds = int(age.total_seconds())
    minutes = total_seconds // 60
    hours = minutes // 60
    days = hours // 24

    if minutes < 1:
        return "Data is less than a minute old"
    if hours < 1:
        return f"Data is {minutes} minute{'s' if minutes != 1 else ''} old"
    if hours < 48:
        return f"Data is {hours} hour{'s' if hours != 1 else ''} old"
    if days < 7:
        return f"Data was last retrieved {days} day{'s' if days != 1 else ''} ago"
    weeks, rem_days = divmod(days, 7)
    if days < 30:
        if rem_days:
            return f"Data is {weeks} week{'s' if weeks != 1 else ''} and {rem_days} day{'s' if rem_days != 1 else ''} old"
        return f"Data is {weeks} week{'s' if weeks != 1 else ''} old"
    months, rem_days = divmod(days, 30)
    if rem_days:
        return f"Data is {months} month{'s' if months != 1 else ''} and {rem_days} day{'s' if rem_days != 1 else ''} old"
    return f"Data is {months} month{'s' if months != 1 else ''} old"


def get_cached_data(key: str, fetch_func, ttl_hours: float = None, fallback_stale: bool = False):
    """Get data from cache or fetch from API.

    Args:
        key: Cache key name
        fetch_func: Callable that fetches fresh data on cache miss
        ttl_hours: Optional TTL override (default uses CacheService default)
        fallback_stale: If True, serve expired cached data when the API call
                        fails, and record a stale notice on g.stale_cache_notices.
                        Each notice is a complete sentence ready to display.
    """
    kwargs = {}
    if ttl_hours is not None:
        kwargs['ttl_hours'] = ttl_hours

    if not fallback_stale:
        return g.cache.get_or_set(get_rsid(), key, fetch_func, **kwargs)

    try:
        return g.cache.get_or_set(get_rsid(), key, fetch_func, **kwargs)
    except requests.exceptions.RequestException as exc:
        logger.warning("API call for cache key '%s' failed (%s); attempting stale fallback", key, exc)
        stale_value, age = g.cache.get_stale(get_rsid(), key)
        if stale_value is not None:
            notice = format_stale_age(age) if age is not None else "Data may be out of date"
            notice += ". The API was unavailable — showing the last cached data."
            if not hasattr(g, 'stale_cache_notices'):
                g.stale_cache_notices = []
            g.stale_cache_notices.append(notice)
            return stale_value
        raise


def get_legacy_data(area: str) -> tuple[list, dict]:
    """Get archived data for areas API 2.0 doesn't cover (processing rules,
    channel rules, listvars). Adobe has retired API 1.4, their only source.

    Thin wrapper around ``LegacyArchiveService.get_with_archive`` — all the
    fallback logic lives in the service. This helper only builds the
    per-request service instance and surfaces stale notices the same way
    ``get_cached_data`` does.

    Args:
        area: One of the LegacyArchiveService areas
              ('processing_rules', 'channel_rules', 'listvars').

    Returns:
        (data, status) — status carries state/as_of/source for the
        freshness banner on listing pages.
    """
    archive = LegacyArchiveService(g.cache, get_rsid())
    data, status = archive.get_with_archive(area)

    if status['state'] == 'stale':
        age = status.get('age')
        notice = format_stale_age(age) if age is not None else "Data may be out of date"
        notice += (". Adobe has retired Analytics API 1.4, the only source for this "
                   "data, so this is the last copy Meridian captured.")
        if not hasattr(g, 'stale_cache_notices'):
            g.stale_cache_notices = []
        g.stale_cache_notices.append(notice)

    return data, status


def get_cache_info() -> dict:
    """Get cache information for the current client."""
    return g.cache.get_info(get_rsid())


def render_listing(title, data, columns, active_tab, monospace_columns=None, column_styles=None, dt_order=None, column_badges=None, preformatted_columns=None, dt_column_widths=None, **kwargs):
    """Render listing.html with common context variables injected automatically.

    This helper centralises the boilerplate of passing ``rsid``, ``cache_info``,
    and ``active_tab`` to every listing page so route functions stay concise.

    Args:
        title:               Page title shown in the browser tab and heading.
        data:                List of row dicts to display in the DataTable.
        columns:             Ordered list of column header strings matching keys
                             in each row dict.
        active_tab:          Nav-tab identifier used to highlight the current
                             section in the sidebar (e.g. ``'props'``).
        monospace_columns:   Column names whose cells should be rendered in a
                             monospace font (useful for IDs and code values).
        column_styles:       Dict mapping column names to inline CSS style strings
                             applied to that column's ``<td>`` elements.
        dt_order:            DataTables ``order`` config — list of ``[colIndex, dir]``
                             pairs that set the default sort order.
        column_badges:       Dict mapping column names to badge configs used by
                             the listing template to render coloured label chips.
        preformatted_columns: Column names whose content should be wrapped in
                             ``<pre>`` tags to preserve whitespace and newlines
                             (used for processing rule actions/conditions).
        dt_column_widths:    List of CSS width strings (one per column, or ``None``
                             to skip a column).  Passed to DataTables as
                             ``columnDefs`` width entries so columns don't reflow
                             on sort.
        **kwargs:            Extra variables forwarded directly to the template
                             (e.g. ``cache_key``, ``export_url``).
    """
    return render_template(
        'listing.html',
        title=title,
        data=data,
        columns=columns,
        rsid=get_rsid(),
        cache_info=get_cache_info(),
        active_tab=active_tab,
        monospace_columns=monospace_columns or [],
        column_styles=column_styles or {},
        dt_order=dt_order or [],
        column_badges=column_badges or {},
        preformatted_columns=preformatted_columns or [],
        dt_column_defs=[
            {'width': w, 'targets': i}
            for i, w in enumerate(dt_column_widths or [])
            if w is not None
        ],
        **kwargs
    )


def safe_extract_dimension_number(dim_id: str, prefix: str) -> int:
    """
    Safely extract numeric suffix from a dimension ID.

    Args:
        dim_id: Dimension ID (e.g., 'prop1', 'evar42', 'event10')
        prefix: Expected prefix to remove (e.g., 'prop', 'evar', 'event')

    Returns:
        Numeric suffix as integer, or 999 if parsing fails

    Examples:
        >>> safe_extract_dimension_number('prop1', 'prop')
        1
        >>> safe_extract_dimension_number('evar42', 'evar')
        42
        >>> safe_extract_dimension_number('invalid', 'prop')
        999
    """
    try:
        cleaned = dim_id.replace(prefix, '')
        return int(cleaned) if cleaned else 999
    except (ValueError, AttributeError):
        return 999


def format_conditions(text: str) -> str:
    """Split a conditions string on ' AND ' so each clause is on its own line."""
    if not text:
        return text
    return text.replace(' AND ', '\nAND ')


# Matches Adobe Analytics variable names so they can be bolded in rendered rule text.
# The word-boundary anchors (\b) prevent partial matches like "evar1" inside "evar10".
_VAR_RE = re.compile(r'\b(evar\d+|prop\d+|event\d+|listvar\d+|list\d+)\b', re.IGNORECASE)


def _expand_bracket_list(text: str) -> str:
    """Put each item in a bracketed list onto its own line when there are >3 items."""
    def _replace(m):
        items = [item.strip() for item in m.group(1).split(',')]
        if len(items) <= 3:
            return m.group(0)
        return '(\n' + ',\n'.join('    ' + item for item in items) + '\n)'
    return re.sub(r'\(([^)]+)\)', _replace, text)


def format_rule_html(text: str) -> Markup:
    """Format a processing rule conditions or actions string as safe HTML.

    - Splits ' AND ' onto separate lines (conditions)
    - Expands parenthesised lists with >3 items onto separate indented lines
    - Bolds variable references (evarN, propN, eventN, listN, listvarN)
    - Styles the --- ELSE --- separator
    - HTML-escapes all other content
    """
    if not text:
        return Markup('')

    # Split on AND first (conditions pass-through for actions is a no-op)
    text = format_conditions(text)

    output: list[str] = []
    for raw_line in text.split('\n'):
        # Style the ELSE separator
        if raw_line.strip() == '--- ELSE ---':
            output.append('<span class="text-muted fst-italic">\u2014 else \u2014</span>')
            continue
        # Expand long bracket lists
        expanded = _expand_bracket_list(raw_line)
        for sub_line in expanded.split('\n'):
            escaped = str(escape(sub_line))
            bolded = _VAR_RE.sub(r'<strong>\1</strong>', escaped)
            output.append(bolded)

    return Markup('\n'.join(output))



def find_related_processing_rules(rules: list[dict], *terms: str) -> list[dict]:
    """Return processing rules whose conditions or actions reference any of the
    given dimension terms.

    Uses whole-word, case-insensitive matching so that e.g. ``prop1`` does not
    accidentally match ``prop10`` or ``prop100``.

    Args:
        rules: Cached list of processing rule dicts from ``get_processing_rules()``.
        *terms: One or more dimension identifiers to search for
                (e.g. ``'evar5'``, or ``'list1', 'listvar1'``).

    Returns:
        Subset of ``rules`` that reference at least one of the given terms.
    """
    if not rules or not terms:
        return []
    safe_terms = [t for t in terms if t]
    if not safe_terms:
        return []
    pattern = re.compile(
        r'\b(' + '|'.join(re.escape(t) for t in safe_terms) + r')\b',
        re.IGNORECASE,
    )
    return [
        rule for rule in rules
        if pattern.search(rule.get('rules', '') or '')
        or pattern.search(rule.get('actions', '') or '')
    ]


def flatten_channel_rules(rulesets: list[dict]) -> list[dict]:
    """Flatten nested marketing channel rulesets into one row per condition.

    API 1.4 and the admin UI import both store rulesets nested
    (``{'ruleset_id', 'channel_value': {...}, 'rules': [{...}]}``), while the
    listing, CSV export and related-rules card show one flat row per
    condition, keyed as in ``MKTRULES_COLUMNS``. Rows that are already flat
    (no ``rules`` list, e.g. an old manual import) pass through unchanged.

    An ``evar`` hit attribute with an ID becomes ``'evar10'`` so that
    ``find_related_channel_rules`` can match it.
    """
    rows = []
    for ruleset in rulesets or []:
        if not isinstance(ruleset.get('rules'), list):
            rows.append(ruleset)
            continue
        value = ruleset.get('channel_value') or {}
        base = {
            'ruleset': ruleset.get('ruleset_id', ''),
            'channel_id': ruleset.get('channel_id', ''),
            'junction': ruleset.get('junction', ''),
            'type': value.get('type', ''),
            'id': value.get('id', ''),
            'query_string': value.get('query_string_parameter', ''),
        }
        # A ruleset without conditions still gets a row so it stays visible.
        for rule in ruleset['rules'] or [{}]:
            attribute = rule.get('hit_attribute') or {}
            attribute_type = attribute.get('type', '')
            attribute_id = attribute.get('id')
            if attribute_type == 'evar' and attribute_id not in (None, '', '0'):
                attribute_type = f"evar{attribute_id}"
            rows.append({
                **base,
                'rule_id': rule.get('rule_id', ''),
                'hit_attribute': attribute_type,
                'hit_query_param': attribute.get('query_string_parameter', ''),
                'operator': rule.get('operator', ''),
                'matches': ', '.join(str(m) for m in rule.get('matches') or []),
            })
    return rows


def find_related_channel_rules(rules: list[dict], *terms: str) -> list[dict]:
    """Return marketing channel rule rows whose hit_attribute references any of
    the given dimension terms.

    Each row in the channel rules list represents a single condition within a
    channel rule.  The ``hit_attribute`` field holds the custom variable name
    (e.g. ``'evar5'``, ``'prop3'``) when the condition type is ``'hit_attr'``.

    Args:
        rules: Flat condition rows from ``flatten_channel_rules()``.
        *terms: One or more dimension identifiers to search for
                (e.g. ``'evar5'``, or ``'list1', 'listvar1'``).

    Returns:
        Subset of ``rules`` that reference at least one of the given terms.
    """
    if not rules or not terms:
        return []
    safe_terms = [t for t in terms if t]
    if not safe_terms:
        return []
    pattern = re.compile(
        r'\b(' + '|'.join(re.escape(t) for t in safe_terms) + r')\b',
        re.IGNORECASE,
    )
    return [
        rule for rule in rules
        if pattern.search(rule.get('hit_attribute', '') or '')
    ]


def _parse_segment_schema(schema: list[str]) -> dict:
    """Convert the flat compatibility schema list into readable grouped labels.

    Schema entries look like:
        'attribute_variables/evar22'  → eVar22 (attribute)
        'event_metrics/event21'       → event21 (event)
        'container_hits'              → hits (container scope)

    Returns a dict with keys 'container', 'variables', and 'events'.
    """
    container = ''
    variables = []
    events = []

    for entry in schema:
        if entry.startswith('container_'):
            container = entry.replace('container_', '')
        elif '_variables/' in entry:
            # e.g. 'attribute_variables/evar22' → 'evar22'
            var_id = entry.split('/')[-1]
            variables.append(var_id)
        elif '_metrics/' in entry:
            # e.g. 'event_metrics/event21' → 'event21'
            metric_id = entry.split('/')[-1]
            events.append(metric_id)

    return {'container': container, 'variables': variables, 'events': events}


# -- Segment definition → human-readable breakdown ---------------------------
#
# The Adobe Analytics API 2.0 returns segment definitions as nested JSON trees
# using internal ``func`` keys (e.g. ``"streq"``, ``"container"``, ``"and"``).
# The three lookup tables below map those internal keys to plain-English labels
# for display in the segment detail page.

# Maps predicate function names (comparison operators) to readable labels.
# Keys come from the ``pred.func`` field of a segment definition node.
_PRED_LABELS: dict[str, str] = {
    'streq': 'equals', 'not-streq': 'does not equal',
    'contains': 'contains', 'not-contains': 'does not contain',
    'starts-with': 'starts with', 'ends-with': 'ends with',
    'not-starts-with': 'does not start with', 'not-ends-with': 'does not end with',
    'matches': 'matches', 'not-matches': 'does not match',
    'streq-in': 'equals any of', 'not-streq-in': 'does not equal any of',
    'contains-any-of': 'contains any of', 'contains-all-of': 'contains all of',
    'not-contains-any-of': 'does not contain any of',
    'not-contains-all-of': 'does not contain all of',
    'exists': 'exists', 'not-exists': 'does not exist',
    'event-exists': 'exists', 'not-event-exists': 'does not exist',
    'eq': '=', 'not-eq': '≠', 'gt': '>', 'lt': '<', 'ge': '≥', 'le': '≤',
    'eq-any-of': 'equals any of', 'not-eq-any-of': 'does not equal any of',
}

# Maps container context values to readable scope labels (hit / visit / visitor).
_CONTEXT_LABELS: dict[str, str] = {
    'hits': 'Hit', 'visits': 'Visit', 'visitors': 'Visitor',
}

# Maps boolean/sequence function names to the connector word shown between
# sibling conditions (AND, OR, NOT, THEN, etc.).
_LOGIC_LABELS: dict[str, str] = {
    'and': 'AND', 'or': 'OR', 'without': 'NOT',
    'sequence': 'THEN', 'sequence-prefix': 'THEN (prefix)',
    'sequence-suffix': 'THEN (suffix)',
    'sequence-and': 'AND (unordered)', 'sequence-or': 'OR (unordered)',
}


def _attr_name(val: Any) -> str:
    """Extract a readable attribute name from a val/evt node."""
    if not isinstance(val, dict):
        return str(val)
    func = val.get('func', '')
    if func == 'attr':
        raw = val.get('name', '')
        # 'variables/evar22' → 'evar22', 'variables/page' → 'page'
        return raw.split('/')[-1] if '/' in raw else raw
    if func == 'event':
        return val.get('name', '').split('/')[-1]
    if func == 'total':
        evt = val.get('evt', {})
        return f"total({_attr_name(evt)})"
    return val.get('description') or val.get('name', '?')


def _pred_value(node: dict) -> str:
    """Extract the comparison value(s) from a predicate node."""
    if 'str' in node:
        return f'"{node["str"]}"'
    if 'num' in node:
        return str(node['num'])
    if 'list' in node:
        items = node['list']
        if len(items) <= 5:
            return ', '.join(f'"{v}"' if isinstance(v, str) else str(v) for v in items)
        return ', '.join(f'"{v}"' if isinstance(v, str) else str(v) for v in items[:5]) + f' … (+{len(items) - 5} more)'
    if 'glob' in node:
        return f'"{node["glob"]}"'
    return ''


def _walk_segment_definition(node: Any, depth: int = 0) -> list[dict]:
    """Recursively walk a segment definition and produce a flat list of display rows.

    Each row is a dict: {'depth': int, 'text': str, 'kind': str}
    where kind is 'container', 'operator', 'rule', or 'time'.
    """
    if not isinstance(node, dict):
        return []
    func = node.get('func', '')
    rows: list[dict] = []

    # Top-level segment wrapper — just descend into its container
    if func == 'segment':
        container = node.get('container')
        if container:
            rows.extend(_walk_segment_definition(container, depth))
        return rows

    # Container: show scope label, then recurse into pred
    if func == 'container':
        ctx = node.get('context', '')
        label = _CONTEXT_LABELS.get(ctx, ctx.title() if ctx else 'Container')
        rows.append({'depth': depth, 'text': f'{label} container', 'kind': 'container'})
        pred = node.get('pred')
        if pred:
            rows.extend(_walk_segment_definition(pred, depth + 1))
        return rows

    # Boolean logic: and / or / without
    if func in ('and', 'or'):
        children = node.get('preds', [])
        label = _LOGIC_LABELS.get(func, func.upper())
        for i, child in enumerate(children):
            rows.extend(_walk_segment_definition(child, depth))
            if i < len(children) - 1:
                rows.append({'depth': depth, 'text': label, 'kind': 'operator'})
        return rows

    if func == 'without':
        rows.append({'depth': depth, 'text': 'NOT', 'kind': 'operator'})
        pred = node.get('pred')
        if pred:
            rows.extend(_walk_segment_definition(pred, depth + 1))
        return rows

    # Sequences: stream / checkpoints
    if func in ('sequence', 'sequence-prefix', 'sequence-suffix',
                'sequence-and', 'sequence-or'):
        items = node.get('stream') or node.get('checkpoints', [])
        label = _LOGIC_LABELS.get(func, 'THEN')
        for i, child in enumerate(items):
            rows.extend(_walk_segment_definition(child, depth))
            if i < len(items) - 1:
                rows.append({'depth': depth, 'text': label, 'kind': 'operator'})
        return rows

    # Time / container / dimension restrictions
    if func == 'time-restriction':
        limit = node.get('limit', '')
        count = node.get('count', '')
        unit = node.get('unit', '')
        rows.append({'depth': depth, 'text': f'{limit} {count} {unit}'.strip(), 'kind': 'time'})
        return rows

    if func in ('container-restriction', 'dimension-restriction'):
        limit = node.get('limit', '')
        count = node.get('count', '')
        rows.append({'depth': depth, 'text': f'{func}: {limit} {count}'.strip(), 'kind': 'time'})
        return rows

    if func == 'exclude-next-checkpoint':
        rows.append({'depth': depth, 'text': 'exclude next checkpoint', 'kind': 'time'})
        return rows

    # Leaf predicates: comparison / existence
    label = _PRED_LABELS.get(func, func)
    attr = _attr_name(node.get('val') or node.get('evt') or {})
    value = _pred_value(node)
    desc = node.get('description', '')

    if func in ('exists', 'not-exists', 'event-exists', 'not-event-exists'):
        text = f'{desc or attr} {label}'
    elif value:
        text = f'{desc or attr} {label} {value}'
    else:
        text = f'{desc or attr} {label}'

    rows.append({'depth': depth, 'text': text, 'kind': 'rule'})
    return rows


def _parse_segment_breakdown(definition: dict) -> list[dict]:
    """Public entry point: parse a segment definition into display rows."""
    return _walk_segment_definition(definition)


def _walk_formula(node: Any, metrics: set, segments: set) -> None:
    """Recursively walk a calculated metric formula tree collecting references.

    Extracted items:
    - metrics:  set of (metric_id, description) tuples  e.g. ('metrics/visits', 'Visits')
    - segments: set of (segment_id, description) tuples e.g. ('s200000529_abc', 'My segment')
    """
    if not isinstance(node, dict):
        return
    func = node.get("func", "")
    if func == "metric":
        name = node.get("name", "")
        desc = node.get("description", "")
        if name:
            metrics.add((name, desc))
    elif func == "segment-ref":
        seg_id = node.get("id", "")
        desc = node.get("description", "")
        if seg_id:
            segments.add((seg_id, desc))
    else:
        for value in node.values():
            if isinstance(value, dict):
                _walk_formula(value, metrics, segments)
            elif isinstance(value, list):
                for item in value:
                    _walk_formula(item, metrics, segments)


def _parse_calc_metric_formula(definition: dict) -> dict:
    """Return sorted lists of referenced metrics and segments from a formula.

    Returns:
        {'metrics': [(id, desc), ...], 'segments': [(id, desc), ...]}
    """
    metrics: set = set()
    segments: set = set()
    _walk_formula(definition, metrics, segments)
    return {
        "metrics": sorted(metrics, key=lambda x: x[0]),
        "segments": sorted(segments, key=lambda x: x[1].lower()),
    }


# Column mappings matching server.R transformations
PROPS_COLUMNS = {
    'id': 'Prop',
    'name': 'Label',
    'pathing_enabled': 'Pathing',
    'list_enabled': 'List Support',
    'list_delimiter': 'Delimiter',
    'tags': 'Tags',
    'description': 'Description'
}

EVARS_COLUMNS = {
    'id': 'eVar',
    'name': 'Label',
    'type': 'Type',
    'expiration_type': 'Expiration',
    'allocation_type': 'Allocation',
    'tags': 'Tags',
    'description': 'Description'
}

EVENTS_COLUMNS = {
    'id': 'Event',
    'name': 'Label',
    'type': 'Type',
    'serialization': 'Serialisation',
    'tags': 'Tags',
    'description': 'Description'
}

LISTVARS_COLUMNS = {
    'name': 'ListVar',
    'allocation_type': 'Allocation',
    'enabled': 'Enabled',
    'value_delimiter': 'Delimiter',
    'max_values': 'Max',
    'id': 'ID',
    'expiration_custom_days': 'Expiry Days',
    'expiration_type': 'Expiry Type',
    'description': 'Description'
}

CORE_COLUMNS = {
    'id': 'Dimension',
    'name': 'Label',
    'type': 'Type',
    'description': 'Description'
}

PROCRULES_COLUMNS = {
    'ruleNum': 'Rule',
    'title': 'Section',
    'rules': 'Conditions',
    'matchOn': 'Match Type',
    'actions': 'Actions',
    'comment': 'Comments'
}

MKTCHANNELS_COLUMNS = {
    'name': 'Marketing Channel Name',
    'channel_id': 'Channel ID',
    'type': 'Type',
    'enabled': 'Enabled',
    'override_last_touch_channel': 'Override Last Touch Channel',
    'channel_breakdown': 'Channel Breakdown',
    'color': 'Color',
}

# Adobe returns channel colours as six hex digits without the leading '#'.
_HEX_COLOR_RE = re.compile(r'[0-9A-Fa-f]{6}')

MKTRULES_COLUMNS = {
    'ruleset': 'Ruleset',
    'channel_id': 'Channel ID',
    'junction': 'Junction',
    'type': 'Type',
    'id': 'ID',
    'query_string': 'Query String',
    'rule_id': 'Rule ID',
    'hit_attribute': 'Hit Attribute',
    'hit_query_param': 'Hit Query Param',
    'operator': 'Operator',
    'matches': 'Matches'
}

SEGMENTS_COLUMNS = {
    'name': 'Name',
    'owner': 'Owner',
    'modified': 'Modified',
    'tags': 'Tags',
    'description': 'Description',
}

CALC_METRICS_COLUMNS = {
    'name': 'Name',
    'type': 'Type',
    'owner': 'Owner',
    'modified': 'Modified',
    'tags': 'Tags',
    'description': 'Description',
}


def transform_data(raw_data: list, column_mapping: dict) -> list[dict]:
    """Transform raw API data to display format with renamed columns"""
    transformed = []
    for item in raw_data:
        row = {}
        for api_key, display_name in column_mapping.items():
            row[display_name] = item.get(api_key, '')
        transformed.append(row)
    return transformed


def generate_csv(data: list[dict], filename: str) -> Response:
    """Generate CSV download response"""
    if not data:
        return Response("No data available", mimetype='text/plain')

    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=data[0].keys())
    writer.writeheader()
    writer.writerows(data)

    response = Response(
        output.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename={filename}'}
    )
    return response


# Define core dimension IDs (out-of-the-box dimensions)
CORE_DIMENSION_IDS = [
    'variables/page',
    'variables/pageurl',
    'variables/sitesection',
    'variables/server',
    'variables/channel',
    'variables/customlink',
    'variables/downloadlink',
    'variables/exitlink',
    'variables/product',
    'variables/referrer',
    'variables/campaign',
    'variables/searchengine'
]


# =============================================================================
# Overview Route
# =============================================================================

def _relative_time(iso_str):
    """Convert an ISO timestamp string to a human-readable relative time."""
    if not iso_str:
        return ''
    try:
        dt = datetime.fromisoformat(iso_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = datetime.now(timezone.utc) - dt
        seconds = int(delta.total_seconds())
        if seconds < 60:
            return 'just now'
        if seconds < 3600:
            return f"{seconds // 60}m ago"
        if seconds < 86400:
            return f"{seconds // 3600}h ago"
        return f"{seconds // 86400}d ago"
    except (ValueError, TypeError):
        return ''


def _legacy_rows(archive, area):
    """(rows, status) for an archived area, with rows None when nothing exists."""
    rows, status = archive.get_with_archive(area)
    return (None if status['state'] == 'unavailable' else rows), status


@main_bp.route('/<client>/')
@main_bp.route('/<client>/overview')
def overview():
    """Report suite summary overview page"""
    rsid = get_rsid()

    # Read from cache only — do not trigger API calls on the overview page
    # Keep raw values (None = not yet cached) to track per-stat availability
    _dimensions_raw        = g.cache.get(rsid, 'dimensions')
    _events_raw            = g.cache.get(rsid, 'events')
    # Processing rules and listvars can only come from the archive or an
    # older cached copy now (#104); None = neither exists.
    archive = LegacyArchiveService(g.cache, rsid)
    _listvars_raw, _ = _legacy_rows(archive, 'listvars')
    _processing_rules_raw, _ = _legacy_rows(archive, 'processing_rules')
    _marketing_channels_raw = g.cache.get(rsid, 'marketing_channels')
    _segments_raw          = g.cache.get(rsid, 'segments')
    _calc_metrics_raw      = g.cache.get(rsid, 'calculated_metrics')

    dimensions         = _dimensions_raw or []
    raw_events         = _events_raw or []
    processing_rules   = _processing_rules_raw or []
    marketing_channels = _marketing_channels_raw or []
    listvars           = _listvars_raw or []
    segments           = _segments_raw or []
    calc_metrics       = _calc_metrics_raw or []

    # Without an archive, count the list variables API 2.0 reports.
    if _listvars_raw is None and _dimensions_raw is not None:
        _listvars_raw = [d for d in _dimensions_raw if _LISTVAR_DIM_RE.match(d.get('id', ''))]
        listvars = _listvars_raw

    # Count configured eVars and props (exclude classifications which have a dot in the id)
    evars = [
        d for d in dimensions
        if d.get('id', '').startswith('variables/evar')
        and '.' not in d.get('id', '').replace('variables/', '')
    ]
    props = [
        d for d in dimensions
        if d.get('id', '').startswith('variables/prop')
        and '.' not in d.get('id', '').replace('variables/', '')
    ]

    stats = {
        'props':    {'count': len(props),            'total': 75,   'available': _dimensions_raw is not None},
        'evars':    {'count': len(evars),             'total': 250,  'available': _dimensions_raw is not None},
        'events':   {'count': len(raw_events),        'total': 1000, 'available': _events_raw is not None},
        'listvars': {'count': len(listvars),          'total': 3,    'available': _listvars_raw is not None},
        'segments':        {'count': len(segments),      'available': _segments_raw is not None},
        'calc_metrics':    {'count': len(calc_metrics),  'available': _calc_metrics_raw is not None},
        'processing_rules':   {'count': len(processing_rules),   'available': _processing_rules_raw is not None},
        'marketing_channels': {'count': len(marketing_channels), 'available': _marketing_channels_raw is not None},
        'cache_populated': _dimensions_raw is not None,
    }

    # Recent notes activity — scan notes dir for files belonging to this rsid
    recent_notes = []
    notes_dir = notes_service.NOTES_DIR
    safe_rsid = rsid.replace('/', '_').replace('\\', '_')
    type_to_route = {'prop': 'props', 'evar': 'evars', 'event': 'events', 'listvar': 'listvars'}

    if os.path.exists(notes_dir):
        candidates = []
        for filename in os.listdir(notes_dir):
            if not filename.startswith(safe_rsid + '_') or not filename.endswith('.json'):
                continue
            filepath = os.path.join(notes_dir, filename)
            try:
                with open(filepath, 'r', encoding='utf-8') as f:
                    note = json.load(f)
                updated_at = note.get('updated_at', '')
                if not updated_at:
                    continue
                # Parse "rsid_type_id.json" → type and id
                remainder = filename[len(safe_rsid) + 1:-5]  # strip prefix and .json
                parts = remainder.split('_', 1)
                dim_type = parts[0] if parts else ''
                dim_id = parts[1] if len(parts) > 1 else remainder
                candidates.append({
                    'type': dim_type,
                    'id': dim_id,
                    'route': type_to_route.get(dim_type, dim_type + 's'),
                    'updated_at': updated_at,
                    'relative_time': _relative_time(updated_at),
                    'description': note.get('plain_description', ''),
                })
            except (json.JSONDecodeError, IOError):
                continue
        recent_notes = sorted(candidates, key=lambda x: x['updated_at'], reverse=True)[:5]

    # Freshness of API-1.4-derived data (processing rules, channel rules,
    # listvars). get_status only reads cache files, preserving this page's
    # no-API-calls contract.
    legacy_status = {}
    for area, area_config in ARCHIVED_AREAS.items():
        status = archive.get_status(area)
        status['label'] = area_config['label']
        legacy_status[area] = status

    response = make_response(render_template(
        'overview.html',
        title='Overview',
        rsid=rsid,
        stats=stats,
        recent_notes=recent_notes,
        legacy_status=legacy_status,
        cache_info=get_cache_info(),
        active_tab='overview',
    ))
    response.headers['Cache-Control'] = 'no-store'
    return response


def _core_sort_key(item):
    """Sort key for core-dimension rows: preserves the CORE_DIMENSION_IDS order."""
    try:
        return CORE_DIMENSION_IDS.index(f"variables/{item['id']}")
    except ValueError:
        return 999


def _get_core_data(api, rsid: str) -> list[dict]:
    """Return transformed core-dimension rows, sorted by CORE_DIMENSION_IDS order.

    Shared by the ``core`` listing route and the ``core_export`` CSV route so
    the filtering, transformation, and sort logic only lives in one place.
    """
    raw_dimensions = get_cached_data(
        'dimensions', lambda: api.get_dimensions(rsid), ttl_hours=CONFIG_TTL_HOURS
    )
    raw_core = [
        {
            'id': dim.get("id", "").replace("variables/", ""),
            'name': dim.get("name") or dim.get("title", ""),
            'type': dim.get("type", ""),
            'description': dim.get("description", ""),
        }
        for dim in raw_dimensions
        if dim.get("id", "") in CORE_DIMENSION_IDS
    ]
    raw_core.sort(key=_core_sort_key)
    return transform_data(raw_core, CORE_COLUMNS)


@main_bp.route('/<client>/core')
def core():
    """Display core/out-of-the-box dimensions"""
    data = _get_core_data(get_api_service(), get_rsid())
    return render_listing('Core', data, list(CORE_COLUMNS.values()), 'core', cache_key='dimensions')


@main_bp.route('/<client>/core/export')
def core_export():
    """Export core dimensions as CSV"""
    data = _get_core_data(get_api_service(), get_rsid())
    return generate_csv(data, f'{get_rsid()}_core.csv')


@main_bp.route('/<client>/core/<dimension_id>')
def core_detail(dimension_id: str):
    """Display detail page for a specific core dimension"""
    api = get_api_service()
    rsid = get_rsid()

    # Normalize dimension_id to API format
    full_dimension_id = f"variables/{dimension_id}" if not dimension_id.startswith("variables/") else dimension_id
    display_id = dimension_id.replace("variables/", "")

    # Quick Win #1: Try to get dimension from already-cached dimensions list
    cached_dimensions = g.cache.get(rsid, 'dimensions')

    def fetch_dimension():
        if cached_dimensions:
            for dim in cached_dimensions:
                if dim.get("id") == full_dimension_id:
                    return dim
        return api.get_dimension(rsid, full_dimension_id)

    def fetch_top_items():
        return api.get_top_items(rsid, full_dimension_id, metric="occurrences", limit=10, days=30)

    def fetch_trend():
        return api.get_dimension_trend(rsid, full_dimension_id, metric="occurrences", days=30)

    # Quick Win #2: Check cache first, then parallelize needed API calls
    dimension = g.cache.get(rsid, f'core_detail_{display_id}')
    top_items = g.cache.get(rsid, f'core_top_{display_id}')
    trend_data = g.cache.get(rsid, f'core_trend_{display_id}')

    tasks = {}
    if dimension is None:
        tasks['dimension'] = fetch_dimension
    if top_items is None:
        tasks['top_items'] = fetch_top_items
    if trend_data is None:
        tasks['trend_data'] = fetch_trend

    # Execute needed fetches in parallel
    if tasks:
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = {executor.submit(func): key for key, func in tasks.items()}
            for future in as_completed(futures):
                key = futures[future]
                value = future.result()
                if key == 'dimension':
                    g.cache.set(rsid, f'core_detail_{display_id}', value)
                    dimension = value
                elif key == 'top_items':
                    g.cache.set(rsid, f'core_top_{display_id}', value)
                    top_items = value
                elif key == 'trend_data':
                    g.cache.set(rsid, f'core_trend_{display_id}', value)
                    trend_data = value

    # Core dimensions such as campaign carry allocation and expiry only in
    # the attributionModel expansion; extract_evar_config reads it.
    dimension = dimension.copy() if dimension else {}
    dimension.update(AdobeAnalyticsV2Service.extract_evar_config(dimension))

    # Find classifications for this dimension (dimensions with parent = this dimension's ID)
    classifications = []
    if cached_dimensions:
        for dim in cached_dimensions:
            if dim.get("parent") == full_dimension_id:
                classifications.append({
                    'id': dim.get("id", "").replace("variables/", ""),
                    'name': dim.get("name") or dim.get("title", ""),
                    'description': dim.get("description", "")
                })
        # Sort classifications alphabetically by name
        classifications.sort(key=lambda x: x.get("name", "").lower())

    return render_template(
        'detail.html',
        title=f'{display_id}: {dimension.get("name", "")}',
        dimension=dimension,
        dimension_id=display_id,
        dimension_type='core',
        dimension_type_label='Core Dimension',
        top_items=top_items,
        trend_data=trend_data,
        classifications=classifications,
        rsid=rsid,
        cache_info=get_cache_info(),
        active_tab='core',
        back_url=url_for('main.core'),
        back_label='Back to Core Listing',
        cache_key='dimensions'
    )


def _get_props_data(api, rsid: str) -> list[dict]:
    """Return transformed prop rows, sorted numerically.

    Shared by the ``props`` listing route and the ``props_export`` CSV route.
    Classifications (dimension IDs containing a dot, e.g. ``prop12.screen-height``)
    are excluded because they are child dimensions, not base props.
    """
    raw_dimensions = get_cached_data(
        'dimensions', lambda: api.get_dimensions(rsid), ttl_hours=CONFIG_TTL_HOURS
    )
    raw_props = [
        api._transform_dimension_to_prop(dim)
        for dim in raw_dimensions
        if dim.get("id", "").startswith("variables/prop")
        and "." not in dim.get("id", "").replace("variables/", "")
    ]
    raw_props.sort(key=lambda x: api._extract_number(x.get("id", "")))
    return transform_data(raw_props, PROPS_COLUMNS)


@main_bp.route('/<client>/props')
def props():
    """Display traffic variables (props)"""
    data = _get_props_data(get_api_service(), get_rsid())
    return render_listing('Props', data, list(PROPS_COLUMNS.values()), 'props', cache_key='dimensions')


@main_bp.route('/<client>/props/export')
def props_export():
    """Export props as CSV"""
    data = _get_props_data(get_api_service(), get_rsid())
    return generate_csv(data, f'{get_rsid()}_props.csv')


@main_bp.route('/<client>/props/<prop_id>')
def prop_detail(prop_id: str):
    """Display detail page for a specific prop"""
    api = get_api_service()
    rsid = get_rsid()

    # Normalize prop_id to API format (e.g., 'prop1' -> 'variables/prop1')
    dimension_id = f"variables/{prop_id}" if not prop_id.startswith("variables/") else prop_id
    display_id = prop_id.replace("variables/", "")

    # Quick Win #1: Try to get dimension from already-cached dimensions list
    cached_dimensions = g.cache.get(rsid, 'dimensions')
    
    def fetch_dimension():
        if cached_dimensions:
            for dim in cached_dimensions:
                if dim.get("id") == dimension_id:
                    return dim
        return api.get_dimension(rsid, dimension_id)

    def fetch_top_items():
        return api.get_top_items(rsid, dimension_id, metric="occurrences", limit=10, days=30)

    def fetch_trend():
        return api.get_dimension_trend(rsid, dimension_id, metric="occurrences", days=30)

    # Quick Win #2: Check cache first, then parallelize needed API calls
    dimension = g.cache.get(rsid, f'prop_detail_{display_id}')
    top_items = g.cache.get(rsid, f'prop_top_{display_id}')
    trend_data = g.cache.get(rsid, f'prop_trend_{display_id}')

    tasks = {}
    if dimension is None:
        tasks['dimension'] = fetch_dimension
    if top_items is None:
        tasks['top_items'] = fetch_top_items
    if trend_data is None:
        tasks['trend_data'] = fetch_trend

    # Execute needed fetches in parallel
    if tasks:
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = {executor.submit(func): key for key, func in tasks.items()}
            for future in as_completed(futures):
                key = futures[future]
                value = future.result()
                if key == 'dimension':
                    g.cache.set(rsid, f'prop_detail_{display_id}', value)
                    dimension = value
                elif key == 'top_items':
                    g.cache.set(rsid, f'prop_top_{display_id}', value)
                    top_items = value
                elif key == 'trend_data':
                    g.cache.set(rsid, f'prop_trend_{display_id}', value)
                    trend_data = value

    # Find classifications for this prop (dimensions with parent = this dimension's ID)
    classifications = []
    if cached_dimensions:
        for dim in cached_dimensions:
            if dim.get("parent") == dimension_id:
                classifications.append({
                    'id': dim.get("id", "").replace("variables/", ""),
                    'name': dim.get("name") or dim.get("title", ""),
                    'description': dim.get("description", "")
                })
        # Sort classifications alphabetically by name
        classifications.sort(key=lambda x: x.get("name", "").lower())

    return render_template(
        'detail.html',
        title=f'{display_id}: {dimension.get("name", "")}',
        dimension=dimension,
        dimension_id=display_id,
        dimension_type='prop',
        dimension_type_label='Traffic Variable (Prop)',
        top_items=top_items,
        trend_data=trend_data,
        classifications=classifications,
        rsid=rsid,
        cache_info=get_cache_info(),
        active_tab='props',
        back_url=url_for('main.props'),
        back_label='Back to Props Listing',
        cache_key='dimensions'
    )


def _get_evars_data(api, rsid: str) -> list[dict]:
    """Return transformed eVar rows, sorted numerically.

    Shared by the ``evars`` listing route and the ``evars_export`` CSV route.
    Classifications (dimension IDs containing a dot, e.g. ``evar101.catalogue-name``)
    are excluded. Note: allocation/expiration fields are empty in the listing
    because API 2.0 dimensions omit them — full config is available on detail pages.
    """
    raw_dimensions = get_cached_data(
        'dimensions', lambda: api.get_dimensions(rsid), ttl_hours=CONFIG_TTL_HOURS
    )
    raw_evars = [
        api._transform_dimension_to_evar(dim)
        for dim in raw_dimensions
        if dim.get("id", "").startswith("variables/evar")
        and "." not in dim.get("id", "").replace("variables/", "")
    ]
    raw_evars.sort(key=lambda x: api._extract_number(x.get("id", "")))
    return transform_data(raw_evars, EVARS_COLUMNS)


@main_bp.route('/<client>/evars')
def evars():
    """Display conversion variables (eVars)"""
    data = _get_evars_data(get_api_service(), get_rsid())
    return render_listing('eVars', data, list(EVARS_COLUMNS.values()), 'evars', cache_key='dimensions')


@main_bp.route('/<client>/evars/export')
def evars_export():
    """Export eVars as CSV"""
    data = _get_evars_data(get_api_service(), get_rsid())
    return generate_csv(data, f'{get_rsid()}_evars.csv')


@main_bp.route('/<client>/evars/<evar_id>')
def evar_detail(evar_id: str):
    """Display detail page for a specific eVar"""
    api = get_api_service()
    rsid = get_rsid()

    # Normalize evar_id to API format
    dimension_id = f"variables/{evar_id}" if not evar_id.startswith("variables/") else evar_id
    display_id = evar_id.replace("variables/", "")

    # Quick Win #1: Try to get dimension from already-cached dimensions list
    cached_dimensions = g.cache.get(rsid, 'dimensions')
    
    def fetch_dimension():
        if cached_dimensions:
            for dim in cached_dimensions:
                if dim.get("id") == dimension_id:
                    return dim
        return api.get_dimension(rsid, dimension_id)

    def fetch_top_items():
        # Rank by the eVar's own instances metric, which only counts hits that
        # set the eVar. 'occurrences' counts every hit, so it puts
        # "Unspecified" at the top of the list.
        var_name = dimension_id.split('/')[-1]  # e.g. "evar3"
        return api.get_top_items(rsid, dimension_id, metric=f"{var_name}instances", limit=10, days=30)

    def fetch_trend():
        return api.get_dimension_trend(rsid, dimension_id, metric="occurrences", days=30)

    # Quick Win #2: Check cache first, then parallelize needed API calls
    # (The top-items key is 'evar_top_instances_' so entries cached under the
    # old 'evar_top_' key, ranked by occurrences, are never served again.)
    dimension = g.cache.get(rsid, f'evar_detail_{display_id}')
    top_items = g.cache.get(rsid, f'evar_top_instances_{display_id}')
    trend_data = g.cache.get(rsid, f'evar_trend_{display_id}')

    tasks = {}
    if dimension is None:
        tasks['dimension'] = fetch_dimension
    if top_items is None:
        tasks['top_items'] = fetch_top_items
    if trend_data is None:
        tasks['trend_data'] = fetch_trend

    if tasks:
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = {executor.submit(func): key for key, func in tasks.items()}
            for future in as_completed(futures):
                key = futures[future]
                try:
                    value = future.result()
                except Exception as exc:
                    logger.warning(
                        "evar_detail: failed to fetch '%s' for %s — %s",
                        key, display_id, exc,
                    )
                    value = None
                # Only cache successful results; a None value means the API
                # was unavailable and we want to retry on the next request.
                if value is None:
                    continue
                if key == 'dimension':
                    g.cache.set(rsid, f'evar_detail_{display_id}', value)
                    dimension = value
                elif key == 'top_items':
                    g.cache.set(rsid, f'evar_top_instances_{display_id}', value)
                    top_items = value
                elif key == 'trend_data':
                    g.cache.set(rsid, f'evar_trend_{display_id}', value)
                    trend_data = value

    # eVar configuration (allocation, expiration, merchandising, binding
    # events) comes from the API 2.0 expansion fields, then attributionModel,
    # then a description-text fallback for cached payloads that predate them.
    dimension = dimension.copy() if dimension else {}
    dimension.update(AdobeAnalyticsV2Service.extract_evar_config(dimension))

    # API 2.0 has no "enabled" flag. /dimensions lists only enabled eVars,
    # so an eVar we found there counts as enabled.
    if dimension.get('id'):
        dimension['enabled'] = True

    # Find classifications for this eVar (dimensions with parent = this dimension's ID)
    classifications = []
    if cached_dimensions:
        for dim in cached_dimensions:
            if dim.get("parent") == dimension_id:
                classifications.append({
                    'id': dim.get("id", "").replace("variables/", ""),
                    'name': dim.get("name") or dim.get("title", ""),
                    'description': dim.get("description", "")
                })
        # Sort classifications alphabetically by name
        classifications.sort(key=lambda x: x.get("name", "").lower())

    return render_template(
        'detail.html',
        title=f'{display_id}: {dimension.get("name", "")}',
        dimension=dimension,
        dimension_id=display_id,
        dimension_type='evar',
        dimension_type_label='Conversion Variable (eVar)',
        top_items=top_items,
        trend_data=trend_data,
        classifications=classifications,
        rsid=rsid,
        cache_info=get_cache_info(),
        active_tab='evars',
        back_url=url_for('main.evars'),
        back_label='Back to eVars Listing',
        cache_key='dimensions'
    )


@main_bp.route('/<client>/events')
def events():
    """Display success events"""
    api = get_api_service()
    rsid = get_rsid()

    raw_data = get_cached_data('events', lambda: api.get_success_events(rsid), ttl_hours=CONFIG_TTL_HOURS)
    data = transform_data(raw_data, EVENTS_COLUMNS)

    return render_listing('Events', data, list(EVENTS_COLUMNS.values()), 'events', cache_key='events')


@main_bp.route('/<client>/events/export')
def events_export():
    """Export events as CSV"""
    api = get_api_service()
    rsid = get_rsid()

    raw_data = get_cached_data('events', lambda: api.get_success_events(rsid), ttl_hours=CONFIG_TTL_HOURS)
    data = transform_data(raw_data, EVENTS_COLUMNS)

    return generate_csv(data, f'{rsid}_events.csv')


@main_bp.route('/<client>/events/<event_id>')
def event_detail(event_id: str):
    """Display detail page for a specific event"""
    api = get_api_service()
    rsid = get_rsid()

    # Normalize event_id to API format (e.g., 'event1' -> 'metrics/event1')
    metric_id = f"metrics/{event_id}" if not event_id.startswith("metrics/") else event_id
    display_id = event_id.replace("metrics/", "")

    # Try to get metric from already-cached metrics list
    cached_metrics = g.cache.get(rsid, 'metrics')

    def fetch_metric():
        if cached_metrics:
            for metric in cached_metrics:
                if metric.get("id") == metric_id:
                    return metric
        return api.get_metric(rsid, metric_id)

    def fetch_trend():
        return api.get_event_trend(rsid, metric_id, days=30)

    # Check cache first, then parallelize needed API calls
    metric = g.cache.get(rsid, f'event_detail_{display_id}')
    trend_data = g.cache.get(rsid, f'event_trend_{display_id}')

    tasks = {}
    if metric is None:
        tasks['metric'] = fetch_metric
    if trend_data is None:
        tasks['trend_data'] = fetch_trend

    # Execute needed fetches in parallel
    if tasks:
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = {executor.submit(func): key for key, func in tasks.items()}
            for future in as_completed(futures):
                key = futures[future]
                value = future.result()
                if key == 'metric':
                    g.cache.set(rsid, f'event_detail_{display_id}', value)
                    metric = value
                elif key == 'trend_data':
                    g.cache.set(rsid, f'event_trend_{display_id}', value)
                    trend_data = value

    return render_template(
        'event_detail.html',
        title=f'{display_id}: {metric.get("name", "")}',
        metric=metric,
        event_id=display_id,
        trend_data=trend_data,
        rsid=rsid,
        cache_info=get_cache_info(),
        active_tab='events',
        back_url=url_for('main.events'),
        back_label='Back to Events Listing',
        cache_key='events'
    )


# Top-level list variable dimensions. Their children (``listvariable1.<x>``)
# are classifications, and ``entrylistvariableN`` / ``exitlistvariableN`` are
# Adobe's entry and exit views of the same variable, so neither is matched.
_LISTVAR_DIM_RE = re.compile(r'^variables/listvariable(\d+)$')

# Accepted in /listvars/<ref>: "listvariable1" (listing links), "listvar1" and
# "list1" (other spellings in use), and "1" (links from saved notes).
_LISTVAR_REF_RE = re.compile(r'^(?:listvariable|listvar|list)?(\d+)$', re.IGNORECASE)


def _get_listvars_rows(api, rsid: str) -> tuple[list[dict], dict, bool]:
    """Return list variable rows that combine API 2.0 with the archive (#102).

    API 2.0 ``/dimensions`` gives the live name, description and enabled flag
    (``allowedForReporting``) of each list variable, but none of its settings.
    Allocation, expiration, delimiter and max values only exist in the API 1.4
    archive, so they are taken from the archive row with the same number
    (``variables/listvariableN`` ↔ archive ``id`` N). Where both have a name,
    description or enabled flag, the live value wins.

    A list variable that is only in the archive keeps its archived row, and
    one that is only live gets blank settings.

    Returns:
        (rows, archive_status, has_live) — rows in the archive's field names,
        sorted by number; ``has_live`` is False when the dimensions could not
        be loaded, so the rows are archive-only.
    """
    archived, archive_status = get_legacy_data('listvars')

    try:
        dimensions = get_cached_data(
            'dimensions', lambda: api.get_dimensions(rsid),
            ttl_hours=CONFIG_TTL_HOURS, fallback_stale=True,
        ) or []
    except Exception as exc:
        # The archive still has something to show, so don't fail the page.
        logger.warning("listvars: dimensions unavailable for %s — %s", rsid, exc)
        dimensions = []

    live = {}
    for dim in dimensions:
        match = _LISTVAR_DIM_RE.match(dim.get('id', ''))
        if match:
            live[int(match.group(1))] = dim

    by_number = {}
    for row in archived or []:
        try:
            by_number[int(row.get('id'))] = dict(row)
        except (TypeError, ValueError):
            continue

    rows = []
    for number in sorted(set(by_number) | set(live)):
        row = by_number.get(number, {})
        row['id'] = number
        dim = live.get(number)
        if dim is not None:
            row['name'] = dim.get('name', '')
            row['description'] = dim.get('description', '')
            # Dimensions cached before Meridian requested allowedForReporting
            # don't have it; keep the archived flag rather than blank it.
            if 'allowedForReporting' in dim:
                row['enabled'] = dim['allowedForReporting']
        rows.append(row)

    return rows, archive_status, bool(live)


@main_bp.route('/<client>/listvars')
def listvars():
    """Display list variables: live names from API 2.0, settings from the archive"""
    rows, archive_status, has_live = _get_listvars_rows(get_api_service(), get_rsid())
    data = transform_data(rows, LISTVARS_COLUMNS)

    # listvar_id is not in LISTVARS_COLUMNS so it never renders as a column.
    for i, row in enumerate(data):
        row['listvar_id'] = f"listvariable{rows[i]['id']}"

    page_note = None
    if has_live:
        page_note = ("ListVar, Enabled and Description are live from API 2.0. "
                     "API 2.0 has no list variable settings, so Allocation, Delimiter, "
                     "Max and Expiry come from the archived API 1.4 snapshot.")

    return render_listing('ListVars', data, list(LISTVARS_COLUMNS.values()), 'listvars',
                          cache_key='dimensions', archive_status=archive_status,
                          page_note=page_note)


@main_bp.route('/<client>/listvars/export')
def listvars_export():
    """Export list variables as CSV"""
    rsid = get_rsid()

    rows, _archive_status, _has_live = _get_listvars_rows(get_api_service(), rsid)
    data = transform_data(rows, LISTVARS_COLUMNS)

    return generate_csv(data, f'{rsid}_listvars.csv')


@main_bp.route('/<client>/listvars/<listvar_ref>')
def listvar_detail(listvar_ref: str):
    """Display detail page for a specific list variable.

    ``listvar_ref`` is normally ``listvariableN``. A bare number (links from
    saved notes) and, for old bookmarks, the list variable's name also work.
    """
    api_v2 = get_api_service()
    rsid = get_rsid()

    rows, _archive_status, has_live = _get_listvars_rows(api_v2, rsid)

    match = _LISTVAR_REF_RE.match(listvar_ref)
    if match:
        listvar = next((r for r in rows if r['id'] == int(match.group(1))), None)
    else:
        listvar = next((r for r in rows if r.get('name') == listvar_ref), None)
    if listvar is None:
        abort(404)

    listvar_num = str(listvar['id'])
    dimension_id = f"variables/listvariable{listvar_num}"

    def fetch_top_items():
        return api_v2.get_top_items(rsid, dimension_id, metric="occurrences", limit=10, days=30)

    def fetch_trend():
        return api_v2.get_dimension_trend(rsid, dimension_id, metric="occurrences", days=30)

    # These keys replace 'listvar_top_N' and 'listvar_trend_N', which were
    # filled from the wrong dimension ID (variables/listvarN) and so hold
    # empty results.
    top_items = g.cache.get(rsid, f'listvariable_top_{listvar_num}')
    trend_data = g.cache.get(rsid, f'listvariable_trend_{listvar_num}')

    tasks = {}
    if top_items is None:
        tasks['top_items'] = fetch_top_items
    if trend_data is None:
        tasks['trend_data'] = fetch_trend

    # Execute needed fetches in parallel
    if tasks:
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = {executor.submit(func): key for key, func in tasks.items()}
            for future in as_completed(futures):
                key = futures[future]
                try:
                    value = future.result()
                except Exception as exc:
                    logger.warning(
                        "listvar_detail: failed to fetch '%s' for %s — %s",
                        key, dimension_id, exc,
                    )
                    # Not cached, so the next request tries again.
                    continue
                if key == 'top_items':
                    g.cache.set(rsid, f'listvariable_top_{listvar_num}', value)
                    top_items = value
                elif key == 'trend_data':
                    g.cache.set(rsid, f'listvariable_trend_{listvar_num}', value)
                    trend_data = value

    listvar_name = listvar.get('name') or f'List Var {listvar_num}'
    return render_template(
        'listvar_detail.html',
        title=f'{listvar_name}',
        listvar=listvar,
        listvar_name=listvar_name,
        listvar_num=listvar_num,
        has_live=has_live,
        top_items=top_items or [],
        trend_data=trend_data or {},
        rsid=rsid,
        cache_info=get_cache_info(),
        active_tab='listvars',
        back_url=url_for('main.listvars'),
        back_label='Back to ListVars Listing',
        cache_key='dimensions'
    )


@main_bp.route('/<client>/processing-rules')
def processing_rules():
    """Display processing rules (archived — no API 2.0 source)"""
    # Processing rules are NOT available in API 2.0, and API 1.4 is retired,
    # so this page serves the last cached copy or the archive snapshot.
    rsid = get_rsid()

    raw_data, archive_status = get_legacy_data('processing_rules')
    data = transform_data(raw_data, PROCRULES_COLUMNS)
    for row in data:
        row['Conditions'] = format_rule_html(row.get('Conditions', ''))
        row['Actions'] = format_rule_html(row.get('Actions', ''))

    return render_listing(
        'Proc Rules', data, list(PROCRULES_COLUMNS.values()), 'processing-rules',
        preformatted_columns=['Conditions', 'Actions'],
        #                Rule, Section, Conditions, Match Type, Actions, Comments
        dt_column_widths=['3%', '20%', '25%',       '5%',       '27%',   '20%'],
        cache_key='processing_rules',
        archive_status=archive_status
    )


@main_bp.route('/<client>/processing-rules/export')
def processing_rules_export():
    """Export processing rules as CSV (archived — no API 2.0 source)"""
    rsid = get_rsid()

    raw_data, _archive_status = get_legacy_data('processing_rules')
    data = transform_data(raw_data, PROCRULES_COLUMNS)

    return generate_csv(data, f'{rsid}_processing_rules.csv')


@main_bp.route('/<client>/marketing-channels')
def marketing_channels():
    """Display marketing channels (API 2.0)"""
    api = get_api_service()
    rsid = get_rsid()

    raw_data = get_cached_data('marketing_channels', lambda: api.get_marketing_channels(rsid), ttl_hours=CONFIG_TTL_HOURS, fallback_stale=True)
    data = transform_data(raw_data, MKTCHANNELS_COLUMNS)

    # The template draws a swatch from 'swatch_color'. Only a valid hex value
    # gets one, because it is written into an inline style attribute.
    for row in data:
        color = str(row['Color'] or '')
        if _HEX_COLOR_RE.fullmatch(color):
            row['swatch_color'] = color

    return render_listing('Marketing Channels', data, list(MKTCHANNELS_COLUMNS.values()), 'marketing-channels', cache_key='marketing_channels', monospace_columns=['Color'])


@main_bp.route('/<client>/marketing-channels/export')
def marketing_channels_export():
    """Export marketing channels as CSV (API 2.0)"""
    api = get_api_service()
    rsid = get_rsid()

    raw_data = get_cached_data('marketing_channels', lambda: api.get_marketing_channels(rsid), ttl_hours=CONFIG_TTL_HOURS, fallback_stale=True)
    data = transform_data(raw_data, MKTCHANNELS_COLUMNS)

    return generate_csv(data, f'{rsid}_marketing_channels.csv')


@main_bp.route('/<client>/channel-rules')
def channel_rules():
    """Display marketing channel rules (archived — no API 2.0 source)"""
    # Channel rules are NOT available in API 2.0, and API 1.4 is retired,
    # so this page serves the last cached copy or the archive snapshot.
    rsid = get_rsid()

    raw_data, archive_status = get_legacy_data('channel_rules')
    data = transform_data(flatten_channel_rules(raw_data), MKTRULES_COLUMNS)

    return render_listing(
        'Channel Rules', data, list(MKTRULES_COLUMNS.values()), 'channel-rules',
        monospace_columns=['Query String', 'Hit Attribute', 'Hit Query Param', 'Matches'],
        cache_key='channel_rules',
        archive_status=archive_status
    )


@main_bp.route('/<client>/channel-rules/export')
def channel_rules_export():
    """Export channel rules as CSV (archived — no API 2.0 source)"""
    rsid = get_rsid()

    raw_data, _archive_status = get_legacy_data('channel_rules')
    data = transform_data(flatten_channel_rules(raw_data), MKTRULES_COLUMNS)

    return generate_csv(data, f'{rsid}_channel_rules.csv')


# =============================================================================
# Calculated Metrics Routes (API 2.0)
# =============================================================================

@main_bp.route('/<client>/calculated-metrics')
def calculated_metrics():
    """Display all calculated metrics for the configured report suite (API 2.0)."""
    api = get_api_service()
    rsid = get_rsid()

    raw_data = get_cached_data(
        'calculated_metrics', lambda: api.get_calculated_metrics(rsid),
        ttl_hours=CONFIG_TTL_HOURS,
    )
    data = transform_data(raw_data, CALC_METRICS_COLUMNS)

    for i, row in enumerate(data):
        row['cm_id'] = raw_data[i]['id']

    return render_listing(
        'Calculated Metrics', data, list(CALC_METRICS_COLUMNS.values()),
        'calculated-metrics',
        cache_key='calculated_metrics',
        column_styles={'Name': 'max-width:320px; white-space:normal; word-break:break-word;'},
        dt_order=[[3, 'desc']],
        column_badges={
            'Type': {
                'decimal':  '<span class="badge bg-info text-dark">0.0</span>',
                'percent':  '<span class="badge bg-success">%</span>',
                'currency': '<span class="badge bg-warning text-dark">$</span>',
                'time':     '<span class="badge bg-secondary">0:00</span>',
            }
        },
    )


@main_bp.route('/<client>/calculated-metrics/export')
def calculated_metrics_export():
    """Export calculated metrics as CSV (API 2.0)."""
    api = get_api_service()
    rsid = get_rsid()

    raw_data = get_cached_data(
        'calculated_metrics', lambda: api.get_calculated_metrics(rsid),
        ttl_hours=CONFIG_TTL_HOURS,
    )
    data = transform_data(raw_data, CALC_METRICS_COLUMNS)
    return generate_csv(data, f'{rsid}_calculated_metrics.csv')


@main_bp.route('/<client>/calculated-metrics/<cm_id>')
def calculated_metric_detail(cm_id: str):
    """Display detail page for a single calculated metric (API 2.0)."""
    api = get_api_service()
    rsid = get_rsid()

    cm = g.cache.get_or_set(
        rsid, f'cm_detail_{cm_id}',
        lambda: api.get_calculated_metric(cm_id),
        ttl_hours=CONFIG_TTL_HOURS,
    )

    if not cm:
        abort(404)

    refs = _parse_calc_metric_formula(cm.get('definition') or {})

    trend_data = g.cache.get_or_set(
        rsid, f'cm_trend_{cm_id}',
        lambda: api.get_metric_trend(rsid, cm_id),
        ttl_hours=1,
    )

    ec_url = None
    try:
        org_alias = g.client_config.get('EXPERIENCE_CLOUD_ORG') or None
        ec_url = api.get_experience_cloud_url('calculatedMetrics', cm_id, org_alias=org_alias)
    except Exception:
        pass

    return render_template(
        'calc_metric_detail.html',
        title=cm.get('name', cm_id),
        cm=cm,
        cm_id=cm_id,
        refs=refs,
        rsid=rsid,
        cache_info=get_cache_info(),
        active_tab='calculated-metrics',
        back_url=url_for('main.calculated_metrics'),
        back_label='Back to Calculated Metrics',
        definition_json=json.dumps(cm.get('definition') or {}, indent=2),
        trend_data=trend_data,
        experience_cloud_url=ec_url,
    )


# =============================================================================
# Segments Routes (API 2.0)
# =============================================================================

@main_bp.route('/<client>/segments')
def segments():
    """Display segments for the configured report suite (API 2.0)."""
    api = get_api_service()
    rsid = get_rsid()

    raw_data = get_cached_data('segments', lambda: api.get_segments(rsid), ttl_hours=CONFIG_TTL_HOURS)
    data = transform_data(raw_data, SEGMENTS_COLUMNS)

    # Attach the segment ID to each row so the template can build detail links.
    # segment_id is not in SEGMENTS_COLUMNS so it never renders as a column.
    for i, row in enumerate(data):
        row['segment_id'] = raw_data[i]['id']

    return render_listing(
        'Segments', data, list(SEGMENTS_COLUMNS.values()), 'segments',
        cache_key='segments',
        column_styles={'Name': 'max-width:320px; white-space:normal; word-break:break-word;'},
    )


@main_bp.route('/<client>/segments/export')
def segments_export():
    """Export segments as CSV (API 2.0)."""
    api = get_api_service()
    rsid = get_rsid()

    raw_data = get_cached_data('segments', lambda: api.get_segments(rsid), ttl_hours=CONFIG_TTL_HOURS)
    data = transform_data(raw_data, SEGMENTS_COLUMNS)

    return generate_csv(data, f'{rsid}_segments.csv')


@main_bp.route('/<client>/segments/<segment_id>')
def segment_detail(segment_id: str):
    """Display detail page for a single segment (API 2.0)."""
    api = get_api_service()
    rsid = get_rsid()

    segment = g.cache.get_or_set(
        rsid, f'segment_detail_{segment_id}',
        lambda: api.get_segment(segment_id),
        ttl_hours=CONFIG_TTL_HOURS,
    )

    if not segment:
        abort(404)

    # Build a readable summary of what variables/events the segment references.
    schema = (segment.get('compatibility') or {}).get('schema', [])
    referenced = _parse_segment_schema(schema)

    # Parse the definition into a human-readable breakdown.
    definition = segment.get('definition') or {}
    breakdown = _parse_segment_breakdown(definition)

    ec_url = None
    try:
        org_alias = g.client_config.get('EXPERIENCE_CLOUD_ORG') or None
        ec_url = api.get_experience_cloud_url('segments', segment_id, org_alias=org_alias)
    except Exception:
        pass

    return render_template(
        'segment_detail.html',
        title=segment.get('name', segment_id),
        segment=segment,
        segment_id=segment_id,
        referenced=referenced,
        rsid=rsid,
        cache_info=get_cache_info(),
        active_tab='segments',
        back_url=url_for('main.segments'),
        back_label='Back to Segments',
        definition_json=json.dumps(definition, indent=2),
        breakdown=breakdown,
        experience_cloud_url=ec_url,
    )


REPORT_SUITES_COLUMNS = {
    'rsid':     'Report Suite ID',
    'name':     'Name',
    'type':     'Type',
    'currency': 'Currency',
    'timezone': 'Timezone',
}

@main_bp.route('/<client>/report-suites')
def report_suites():
    """Display all report suites accessible to this service account (API 2.0)."""
    api = get_api_service()
    current_rsid = get_rsid()

    raw_data = get_cached_data(
        'report_suites', lambda: api.get_report_suites(), ttl_hours=CONFIG_TTL_HOURS
    )
    data = transform_data(raw_data, REPORT_SUITES_COLUMNS)

    # Find the configured suite's name for the page note
    configured_name = next(
        (row['Name'] for row in data if row.get('Report Suite ID') == current_rsid),
        current_rsid,
    )

    return render_listing(
        'Report Suites',
        data,
        list(REPORT_SUITES_COLUMNS.values()),
        'report-suites',
        cache_key='report_suites',
        monospace_columns=['Report Suite ID'],
        page_note=f'Currently configured report suite: {configured_name} ({current_rsid})',
    )


@main_bp.route('/<client>/report-suites/export')
def report_suites_export():
    """Export report suites as CSV (API 2.0)."""
    api = get_api_service()

    raw_data = get_cached_data(
        'report_suites', lambda: api.get_report_suites(), ttl_hours=CONFIG_TTL_HOURS
    )
    data = transform_data(raw_data, REPORT_SUITES_COLUMNS)
    return generate_csv(data, 'report_suites.csv')


@main_bp.route('/<client>/cache')
def cache_view():
    """Display cache information"""
    rsid = get_rsid()
    cache_info = get_cache_info()

    # Build Launch section data when the feature is enabled
    launch_info = None
    if g.client_config.get('LAUNCH_ENABLED'):
        # cache_info['cache_keys'] is expected to be a mapping:
        #   { cache_key: { ...metadata..., "expired": bool, ... }, ... }
        all_cache_entries = cache_info.get('cache_keys', {}) or {}
        search_cache_count = sum(
            1
            for key, meta in all_cache_entries.items()
            if key.startswith('launch_search_') and not meta.get('expired', False)
        )
        launch_info = {
            'property_id':        g.client_config.get('LAUNCH_PROPERTY_ID', ''),
            'launchpad_url':      g.client_config.get('LAUNCHPAD_URL', ''),
            'search_cache_count': search_cache_count,
        }

    return render_template(
        'cache.html',
        title='Cache',
        cache_info=cache_info,
        rsid=rsid,
        active_tab='cache',
        launch_info=launch_info,
        archived_keys=ARCHIVED_AREAS,
    )


@main_bp.route('/<client>/cache/clear', methods=['POST'])
def cache_clear():
    """Clear the whole cache for this report suite and show the cache page.

    POST-only, like cache_refresh: a GET link could be followed by a crawler
    or a browser prefetch, and this also deletes the API 1.4 archive
    snapshots, which can only be re-imported by hand.
    """
    rsid = get_rsid()
    g.cache.clear(rsid)

    return render_template(
        'cache.html',
        title='Cache',
        cache_info=get_cache_info(),
        rsid=rsid,
        active_tab='cache',
        archived_keys=ARCHIVED_AREAS,
        message='Cache cleared successfully',
        # Clearing deletes the archive_* snapshots with the rest of the file.
        # That is intended: they must be re-imported fresh (see !117).
        archives_cleared=True,
    )


@main_bp.route('/<client>/cache/refresh/<cache_key>', methods=['POST'])
def cache_refresh(cache_key):
    """Clear a specific cache key and conditionally re-warm it.

    This endpoint is POST-only to prevent CSRF attacks and unintended cache
    eviction by web crawlers or prefetch requests that follow GET links.

    The key is always evicted from the cache.  Re-warming is only performed
    when the key is a known configuration key (i.e. it appears in
    CONFIG_CACHE_KEYS); ad-hoc keys (e.g. cm_detail_*, top-values) are simply
    cleared so they will be fetched fresh on the next page load.
    """
    from app.services.cache_warmer import CONFIG_CACHE_KEYS, warm_cache_key

    rsid = get_rsid()
    if cache_key in ARCHIVED_AREAS:
        # API 1.4 is gone, so a cleared key can't be re-fetched. Copy it into
        # the archive snapshot first so clearing never loses data.
        LegacyArchiveService(g.cache, rsid).get_with_archive(cache_key)
    g.cache.clear_key(rsid, cache_key)

    if cache_key in CONFIG_CACHE_KEYS:
        app = current_app._get_current_object()
        ctx = app.meridian_clients.get(g.client_slug)
        warm_cache_key(g.client_slug, rsid, ctx['cache'], ctx['api_v2'], cache_key)

    return redirect(request.referrer or url_for('main.cache_view', client=g.client_slug))


# =============================================================================
# API 1.4 Archive Routes
# =============================================================================

def _render_archive_page(message=None, message_ok=True):
    """Build the archive admin page context and render it.

    Shared by the GET view and the import POST so the latter can re-render
    the page with a success or error message (same pattern as cache_clear).
    """
    archive = LegacyArchiveService(g.cache, get_rsid())

    areas = []
    for area, config in ARCHIVED_AREAS.items():
        snapshot = archive.get_snapshot(area)
        areas.append({
            'area': area,
            'label': config['label'],
            'required_keys': config['required_keys'],
            'status': archive.get_status(area),
            'row_count': len(snapshot['data']) if snapshot else None,
            'admin_page': ADMIN_PAGE_LABELS.get(area),
        })

    return render_template(
        'archive.html',
        title='API 1.4 Archive',
        areas=areas,
        rsid=get_rsid(),
        cache_info=get_cache_info(),
        active_tab='archive',
        message=message,
        message_ok=message_ok,
    )


@main_bp.route('/<client>/archive')
def archive_view():
    """Display archive status for API-1.4-derived data and the import form.

    Adobe has retired API 1.4, the only source for these areas. This page shows, per feature area,
    whether the data is fresh, stale, served from the archive snapshot, or
    unavailable — and lets an admin import a snapshot manually.
    """
    return _render_archive_page()


@main_bp.route('/<client>/archive/import', methods=['POST'])
def archive_import():
    """Import a manually supplied archive snapshot.

    Accepts either pages saved from the Adobe admin UI (``page_file``,
    processing rules and channel rules only; several files may be sent, and
    the one holding the rules is used) or pasted JSON rows (``payload``). An
    upload wins when both are given.

    POST-only for the same CSRF reasons as cache_refresh. Validation lives
    in LegacyArchiveService; this route only passes the form fields through
    and re-renders the page with the outcome message.
    """
    try:
        area = request.form.get('area', '')
        page_files = [f for f in request.files.getlist('page_file') if f.filename]
    except RequestEntityTooLarge:
        # Raised while parsing the body when it exceeds MAX_CONTENT_LENGTH.
        limit_mb = current_app.config['MAX_CONTENT_LENGTH'] // (1024 * 1024)
        return _render_archive_page(
            message=f"That upload is too large. The limit is {limit_mb} MB; "
                    "a saved admin UI page is normally under 10 MB.",
            message_ok=False,
        )

    archive = LegacyArchiveService(g.cache, get_rsid())
    if page_files:
        # Only HTML can hold the rules; skip the scripts, styles and images a
        # whole "Save As" folder brings along. errors='replace' keeps a stray
        # non-UTF-8 byte from rejecting the whole page.
        pages = [(f.filename, f.read().decode('utf-8', errors='replace'))
                 for f in page_files
                 if f.filename.lower().endswith(('.html', '.htm'))]
        html, message = pick_admin_page(area, pages)
        if html is None:
            ok = False
        else:
            ok, message = archive.import_admin_page(area, html)
    else:
        ok, message = archive.import_snapshot(area, request.form.get('payload', ''))

    return _render_archive_page(message=message, message_ok=ok)


# =============================================================================
# Components Fragment API
# =============================================================================

def _find_components(rsid: str, variable_id: str) -> dict:
    """Find segments and calculated metrics whose definitions reference a variable.

    Searches the cached listing data (which includes ``definition`` fields).
    Exact matching uses the quoted form ``'"<variable_id>"'`` to prevent false
    substring matches (e.g. ``prop1`` matching ``prop10``).

    Calculated metrics can reference a prop or eVar **transitively** — the CM
    formula never references the variable directly; instead it references a
    segment (via a ``segment-ref`` node) whose own definition references the
    variable.  A two-pass approach handles both cases:

    1. Find every segment whose definition contains the variable_id.
    2. Find every CM whose definition either:
       (a) directly contains the variable_id (works for events/metrics), or
       (b) references the ID of any segment found in step 1 (works for
           props/evars that are embedded inside segment filters).

    Args:
        rsid:        Report suite ID (used to key the cache lookup).
        variable_id: Fully-qualified variable identifier, e.g. ``variables/prop1``
                     or ``metrics/event3``.

    Returns:
        Dict with ``segments`` and ``calc_metrics`` keys, each a list of
        ``{id, name}`` dicts for matched items.
    """
    segments_raw = g.cache.get(rsid, 'segments') or []
    calc_metrics_raw = g.cache.get(rsid, 'calculated_metrics') or []
    needle = f'"{variable_id}"'

    # Pass 1: segments that directly reference this variable
    matching_segments = []
    matched_segment_ids: set[str] = set()
    for seg in segments_raw:
        definition = seg.get('definition')
        if definition and needle in json.dumps(definition):
            matching_segments.append({'id': seg['id'], 'name': seg.get('name', seg['id'])})
            matched_segment_ids.add(seg['id'])

    # Pass 2: calculated metrics that reference the variable directly OR
    # via one of the matched segments (transitive look-through)
    matching_metrics = []
    for cm in calc_metrics_raw:
        definition = cm.get('definition')
        if not definition:
            continue
        definition_str = json.dumps(definition)
        direct = needle in definition_str
        transitive = any(f'"{seg_id}"' in definition_str for seg_id in matched_segment_ids)
        if direct or transitive:
            matching_metrics.append({'id': cm['id'], 'name': cm.get('name', cm['id'])})

    return {'segments': matching_segments, 'calc_metrics': matching_metrics}


@main_bp.route('/<client>/api/components/<dimension_type>/<dimension_id>')
def api_components(dimension_type: str, dimension_id: str):
    """Return the "Components" card as an HTML fragment.

    Called asynchronously by detail pages after initial render so that a cold
    segments/calculated-metrics cache doesn't block page load.

    Args:
        dimension_type: ``prop``, ``evar``, ``event``, or ``listvar``
        dimension_id:   Display ID (e.g. ``prop3``, ``evar5``, ``event2``)
                        or listvar number (e.g. ``1``).
    """
    rsid = get_rsid()

    variable_id_map = {
        'prop':    f'variables/{dimension_id}',
        'evar':    f'variables/{dimension_id}',
        'event':   f'metrics/{dimension_id}',
        'listvar': f'variables/listvariable{dimension_id}',
    }
    variable_id = variable_id_map.get(dimension_type, f'variables/{dimension_id}')

    components = _find_components(rsid, variable_id)
    segments_cached = g.cache.get(rsid, 'segments') is not None
    calc_metrics_cached = g.cache.get(rsid, 'calculated_metrics') is not None

    return render_template(
        '_fragment_components.html',
        components=components,
        segments_cached=segments_cached,
        calc_metrics_cached=calc_metrics_cached,
    )


# =============================================================================
# Processing Rules Fragment API
# =============================================================================

@main_bp.route('/<client>/api/related-rules/<dimension_type>/<dimension_id>')
def api_related_rules(dimension_type: str, dimension_id: str):
    """Return the "Related Processing Rules" card as an HTML fragment.

    Called asynchronously by detail pages after initial render so that a cold
    or unavailable processing-rules cache doesn't block page load.

    Returns 204 for classified dimensions (e.g. 'evar8.suburb') because
    processing rules cannot target sub-classifications.

    Args:
        dimension_type: 'prop', 'evar', 'event', or 'listvar'
        dimension_id:   The dimension's display ID (e.g. 'prop3', 'evar5',
                        'event2') or listvar number (e.g. '1').
    """
    if '.' in dimension_id:
        return '', 204

    _cached_rules_raw, _status = LegacyArchiveService(g.cache, get_rsid()).get_with_archive('processing_rules')
    processing_rules_cached = _status['state'] != 'unavailable'

    if dimension_type == 'listvar':
        # Search for both 'list1' (Adobe internal) and 'listvar1' (API 2.0 ID)
        related_rules = find_related_processing_rules(
            _cached_rules_raw or [],
            f'list{dimension_id}',
            f'listvar{dimension_id}',
        )
    else:
        related_rules = find_related_processing_rules(
            _cached_rules_raw or [], dimension_id
        )

    formatted_rules = [
        {**rule,
         'rules': format_rule_html(rule.get('rules', '')),
         'actions': format_rule_html(rule.get('actions', ''))}
        for rule in related_rules
    ]
    return render_template(
        '_fragment_related_rules.html',
        related_rules=formatted_rules,
        processing_rules_cached=processing_rules_cached,
    )


@main_bp.route('/<client>/api/related-launch-rules/<dimension_type>/<dimension_id>')
def api_related_launch_rules(dimension_type: str, dimension_id: str):
    """Return the 'Adobe Launch Rules' card as an HTML fragment.

    Called asynchronously from detail pages after initial render.
    Returns 204 No Content when Launch is not enabled, or when the dimension
    is a classification (e.g. 'evar8.suburb'), since Launch rules cannot
    target sub-classifications directly.

    Args:
        dimension_type: 'prop', 'evar', 'event', or 'listvar'
        dimension_id:   Full dimension ID (e.g. 'evar5') or listvar number ('1').
    """
    if '.' in dimension_id:
        return '', 204

    if not g.client_config.get('LAUNCH_ENABLED'):
        return '', 204

    launch_service = g.launch
    property_id = g.client_config.get('LAUNCH_PROPERTY_ID', '')
    if not launch_service or not property_id:
        return '', 204

    # Build the canonical dimension value string expected by the Reactor search API
    num_str = re.sub(r'^[a-zA-Z]+', '', str(dimension_id))
    if not num_str.isdigit():
        # dimension_id must end with a numeric suffix (e.g. 'evar5', '1').
        # Reject non-numeric or empty suffixes to prevent broad, polluting searches.
        return '', 400
    dimension_value = {
        'evar':    f'eVar{num_str}',
        'prop':    f'prop{num_str}',
        'event':   f'event{num_str}',
        'listvar': f'list{num_str}',
    }.get(dimension_type)
    if not dimension_value:
        return '', 400

    rsid = get_rsid()
    cache_key = f'launch_search_{dimension_value}'

    try:
        related_rules = g.cache.get_or_set(
            rsid,
            cache_key,
            lambda: launch_service.search_and_resolve(dimension_value, property_id),
            ttl_hours=1,
        )
        launch_available = True
    except Exception:
        logger.exception("Launch search failed for %s", dimension_value)
        related_rules = []
        launch_available = False

    # Build Adobe Tags base URL via the Launch service (includes Reactor company ID)
    adobe_tags_base = None
    try:
        org_alias = g.client_config.get('EXPERIENCE_CLOUD_ORG') or None
        if launch_service and org_alias:
            adobe_tags_base = launch_service.get_tags_base_url(org_alias)
    except Exception:
        pass

    return render_template(
        '_fragment_related_launch_rules.html',
        related_rules=related_rules,
        launch_available=launch_available,
        launchpad_url=g.client_config.get('LAUNCHPAD_URL', ''),
        property_id=property_id,
        adobe_tags_base=adobe_tags_base,
    )


@main_bp.route('/<client>/api/related-channel-rules/<dimension_type>/<dimension_id>')
def api_related_channel_rules(dimension_type: str, dimension_id: str):
    """Return the "Related Channel Rules" card as an HTML fragment.

    Called asynchronously by detail pages after initial render so that a cold
    or unavailable channel-rules cache doesn't block page load.

    Returns 204 for classified dimensions (e.g. 'evar8.suburb') because
    channel rules cannot target sub-classifications.

    Args:
        dimension_type: 'prop', 'evar', 'event', or 'listvar'
        dimension_id:   The dimension's display ID (e.g. 'prop3', 'evar5',
                        'event2') or listvar number (e.g. '1').
    """
    if '.' in dimension_id:
        return '', 204

    _cached_rules_raw, _status = LegacyArchiveService(g.cache, get_rsid()).get_with_archive('channel_rules')
    channel_rules_cached = _status['state'] != 'unavailable'
    condition_rows = flatten_channel_rules(_cached_rules_raw)

    if dimension_type == 'listvar':
        related_rules = find_related_channel_rules(
            condition_rows,
            f'list{dimension_id}',
            f'listvar{dimension_id}',
        )
    else:
        related_rules = find_related_channel_rules(condition_rows, dimension_id)

    return render_template(
        '_fragment_related_channel_rules.html',
        related_rules=related_rules,
        channel_rules_cached=channel_rules_cached,
    )


# =============================================================================
# Tags API Routes  (/api/tags)
# =============================================================================

@main_bp.route('/<client>/api/tags', methods=['GET'])
def list_tags() -> Response:
    """Return the ordered list of available tag names.

    Returns:
        JSON array of strings, e.g. ``["Shop", "Checkout", ...]``.
    """
    return jsonify(notes_service.get_tags())


@main_bp.route('/<client>/api/tags', methods=['POST'])
def create_tag() -> Response:
    """Add a new tag to the tag library.

    Request body:
        JSON object with a ``name`` field, e.g. ``{"name": "Analytics"}``.

    Returns:
        ``{"tags": [...]}`` with the updated tag list on success.
        ``{"error": "..."}`` with HTTP 400/409 on invalid input or duplicate.
    """
    data = request.get_json() or {}
    name: str = (data.get('name') or '').strip()
    if not name:
        return jsonify({'error': 'Tag name is required'}), 400
    try:
        return jsonify({'tags': notes_service.add_tag(name)})
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 409


@main_bp.route('/<client>/api/tags/<tag_name>', methods=['DELETE'])
def remove_tag(tag_name: str) -> Response:
    """Remove a tag from the tag library.

    Existing notes that reference the deleted tag are **not** modified; their
    stored ``squad_owners`` arrays retain the value.

    Args:
        tag_name: URL-encoded tag label to remove.

    Returns:
        ``{"tags": [...]}`` with the updated tag list on success.
        ``{"error": "..."}`` with HTTP 404 if the tag does not exist.
    """
    try:
        return jsonify({'tags': notes_service.delete_tag(tag_name)})
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 404


# =============================================================================
# Notes API Routes
# =============================================================================

@main_bp.route('/<client>/api/notes/<dimension_type>/<dimension_id>', methods=['GET'])
def get_note(dimension_type: str, dimension_id: str):
    """
    Get a note for a specific dimension.
    
    Args:
        dimension_type: Type of dimension (prop, evar, event, listvar)
        dimension_id: The dimension identifier (e.g., 'prop1', 'evar5', 'event10')
    
    Returns:
        JSON with all note fields
    """
    rsid = get_rsid()
    note = notes_service.get(rsid, dimension_type, dimension_id)
    return jsonify(note)


@main_bp.route('/<client>/api/notes/<dimension_type>/<dimension_id>', methods=['POST'])
def save_note(dimension_type: str, dimension_id: str):
    """
    Save a note for a specific dimension.
    
    Args:
        dimension_type: Type of dimension (prop, evar, event, listvar)
        dimension_id: The dimension identifier (e.g., 'prop1', 'evar5', 'event10')
    
    Request body:
        JSON with note fields
    
    Returns:
        JSON with saved note data including updated_at
    """
    rsid = get_rsid()
    data = request.get_json()
    
    if not data:
        return jsonify({'error': 'Missing request body'}), 400
    
    note = notes_service.set(rsid, dimension_type, dimension_id, data)
    return jsonify(note)


@main_bp.route('/<client>/api/notes/<dimension_type>/<dimension_id>', methods=['DELETE'])
def delete_note(dimension_type: str, dimension_id: str):
    """
    Delete a note for a specific dimension.
    
    Args:
        dimension_type: Type of dimension (prop, evar, event, listvar)
        dimension_id: The dimension identifier (e.g., 'prop1', 'evar5', 'event10')
    
    Returns:
        JSON with success status
    """
    rsid = get_rsid()
    deleted = notes_service.delete(rsid, dimension_type, dimension_id)
    return jsonify({'deleted': deleted})


# =============================================================================
# API Debug Page
# =============================================================================

_ASSETS_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    'assets',
)


def _load_debug_endpoints() -> list[dict]:
    """Parse the API 2.0 Swagger spec and return a flat list of endpoint descriptors.

    Results are cached in a module-level variable since the specs are static
    files that never change at runtime.
    """
    # Use a function-level cache attribute instead of a separate global.
    if hasattr(_load_debug_endpoints, "_cache"):
        return _load_debug_endpoints._cache  # type: ignore[attr-defined]

    endpoints: list[dict] = []

    # ── API 2.0 ──────────────────────────────────────────────────────────────
    path20 = os.path.join(_ASSETS_DIR, 'swagger', 'adobe_analytics_api_2.0_swagger.json')
    if os.path.exists(path20):
        with open(path20) as fh:
            spec20 = json.load(fh)
        for path, methods in spec20.get('paths', {}).items():
            display_path = path.replace('/{globalCompanyId}', '')
            for http_m, ep_spec in methods.items():
                params = [
                    {
                        'name': p['name'],
                        'in': p.get('in', 'query'),
                        'type': p.get('type', p.get('schema', {}).get('type', 'string')),
                        'required': bool(p.get('required', False)),
                        'description': p.get('description', ''),
                    }
                    for p in ep_spec.get('parameters', [])
                    if p.get('name') and p.get('name') != 'globalCompanyId'
                ]
                endpoints.append({
                    'api': '2.0',
                    'tag': ep_spec.get('tags', ['Other'])[0],
                    'http_method': http_m.upper(),
                    'path': display_path,
                    'summary': ep_spec.get('summary', ''),
                    'params': params,
                })

    _load_debug_endpoints._cache = endpoints  # type: ignore[attr-defined]
    return endpoints


@main_bp.route('/<client>/debug')
def api_debug():
    """Interactive debug page for exploring Adobe Analytics API 2.0 endpoints."""
    endpoints = _load_debug_endpoints()
    rsid = get_rsid()
    return render_template(
        'api_debug.html',
        title='API Debug',
        active_tab='debug',
        rsid=rsid,
        cache_info=get_cache_info(),
        endpoints_json=json.dumps(endpoints),
    )


@main_bp.route('/<client>/debug/call', methods=['POST'])
def api_debug_call():
    """Proxy a raw API call from the debug page and return the JSON response."""
    payload = request.json or {}

    try:
        http_method = payload.get('http_method', 'GET')
        path_template = payload.get('path', '')
        # POST is allowed only for known read-only endpoints.
        # All other non-GET methods (PUT, DELETE, PATCH) and unknown POSTs are blocked.
        _ALLOWED_POST_PATHS = {
            '/reports',                                    # Run a report (read-only by design)
            '/reports/realtime',                           # Run a realtime report (read-only)
            '/calculatedmetrics/validate',                 # Validate a metric definition (no write)
            '/segments/validate',                          # Validate a segment definition (no write)
            '/projects/validate',                          # Validate a project definition (no write)
            '/componentmetadata/shares/component/search',  # Search shares (read-only)
            '/componentmetadata/tags/component/search',    # Search tags (read-only)
        }
        if http_method == 'POST' and path_template not in _ALLOWED_POST_PATHS:
            return jsonify({'success': False, 'error': 'POST is only enabled for read-only endpoints (/reports, /reports/realtime, /*/validate, /*/search). Write operations are not permitted.'})
        if http_method not in ('GET', 'POST'):
            return jsonify({'success': False, 'error': f'{http_method} requests are disabled in the API debug page'})
        svc = get_api_service()
        body = dict(payload.get('body') or {})

        # Substitute {paramName} placeholders from the body into the path,
        # so path params don't end up URL-encoded in the query string.
        resolved_path = path_template
        for param_name in re.findall(r'\{(\w+)\}', path_template):
            if param_name in body:
                resolved_path = resolved_path.replace(f'{{{param_name}}}', str(body.pop(param_name)))

        if http_method == 'GET':
            result = svc._make_request(resolved_path, 'GET', params=body or None)
        else:
            result = svc._make_request(resolved_path, http_method, json_data=body or None)

        return jsonify({'success': True, 'data': result})

    except Exception as exc:
        logger.warning("API debug call failed: %s", exc)
        return jsonify({'success': False, 'error': str(exc), 'error_type': type(exc).__name__})


def _load_reactor_endpoints() -> list[dict]:
    """Parse the Reactor API YAML swagger and return a flat list of endpoint descriptors.

    Results are cached at function level since the spec is a static file.
    Headers managed by the proxy (Authorization, x-api-key, etc.) are omitted
    from the parameter list so users only see the fields they actually need to fill.
    """
    if hasattr(_load_reactor_endpoints, "_cache"):
        return _load_reactor_endpoints._cache  # type: ignore[attr-defined]

    endpoints: list[dict] = []

    path_yaml = os.path.join(_ASSETS_DIR, 'swagger', 'adobe_reactor_api_swagger.yaml')
    if not os.path.exists(path_yaml):
        logger.warning("Reactor swagger not found at %s — Reactor debug page will be empty", path_yaml)
        _load_reactor_endpoints._cache = []  # type: ignore[attr-defined]
        return []

    try:
        import yaml  # pyyaml — optional dep only needed here
    except ImportError:
        logger.error("pyyaml is not installed; install it with 'uv add pyyaml'. Reactor debug page will be empty.")
        _load_reactor_endpoints._cache = []  # type: ignore[attr-defined]
        return []

    try:
        with open(path_yaml) as fh:
            spec = yaml.safe_load(fh)
    except OSError as exc:
        logger.error("Failed to read Reactor swagger at %s: %s. Reactor debug page will be empty", path_yaml, exc)
        _load_reactor_endpoints._cache = []  # type: ignore[attr-defined]
        return []
    except yaml.YAMLError as exc:
        logger.error("Failed to parse Reactor swagger YAML at %s: %s. Reactor debug page will be empty", path_yaml, exc)
        _load_reactor_endpoints._cache = []  # type: ignore[attr-defined]
        return []

    if not isinstance(spec, dict):
        logger.error(
            "Unexpected Reactor swagger structure in %s (expected mapping, got %s). Reactor debug page will be empty",
            path_yaml,
            type(spec).__name__,
        )
        _load_reactor_endpoints._cache = []  # type: ignore[attr-defined]
        return []
    comp_params = spec.get('components', {}).get('parameters', {})

    # These are injected by the proxy — skip them from user-facing display
    _SKIP_HEADERS = {'authorization', 'x-api-key', 'x-gw-ims-org-id', 'accept', 'content-type'}

    for path, path_item in spec.get('paths', {}).items():
        if not isinstance(path_item, dict):
            continue
        path_level_params = path_item.get('parameters', [])

        for http_m, ep_spec in path_item.items():
            if http_m in ('parameters', 'summary', 'description', 'servers'):
                continue
            if not isinstance(ep_spec, dict):
                continue

            raw_params = path_level_params + ep_spec.get('parameters', [])
            params: list[dict] = []
            for p in raw_params:
                if '$ref' in p:
                    ref_name = p['$ref'].split('/')[-1]
                    p = comp_params.get(ref_name, p)
                param_name = p.get('name', '')
                if not param_name:
                    continue
                if p.get('in') == 'header' and param_name.lower() in _SKIP_HEADERS:
                    continue
                schema = p.get('schema', {})
                params.append({
                    'name': param_name,
                    'in': p.get('in', 'query'),
                    'type': schema.get('type', 'string'),
                    'required': bool(p.get('required', False)),
                    'description': (p.get('description') or '').replace('\n', ' ')[:200],
                    'default': schema.get('default'),
                    'example': schema.get('example') or p.get('example'),
                })

            endpoints.append({
                'api': 'reactor',
                'tag': ep_spec.get('tags', ['Other'])[0] if ep_spec.get('tags') else 'Other',
                'http_method': http_m.upper(),
                'path': path,
                'summary': ep_spec.get('summary', ''),
                'params': params,
            })

    logger.info("Loaded %d Reactor API endpoints from swagger", len(endpoints))
    _load_reactor_endpoints._cache = endpoints  # type: ignore[attr-defined]
    return endpoints


@main_bp.route('/<client>/debug/reactor')
def reactor_debug():
    """Interactive debug page for exploring Adobe Launch Reactor API endpoints.

    Requires LAUNCH_ENABLED to be configured; returns 403 otherwise (FR1).
    """
    if not g.client_config.get('LAUNCH_ENABLED') or not g.launch:
        abort(403)

    endpoints = _load_reactor_endpoints()
    property_id = g.client_config.get('LAUNCH_PROPERTY_ID', '')
    return render_template(
        'reactor_debug.html',
        title='Reactor Debug',
        active_tab='reactor-debug',
        endpoints_json=json.dumps(endpoints),
        endpoint_count=len(endpoints),
        default_property_id=property_id,
        cache_info=get_cache_info(),
    )


@main_bp.route('/<client>/debug/reactor/call', methods=['POST'])
def reactor_debug_call():
    """Proxy a raw Reactor API call from the debug page and return the JSON response.

    GET requests are always allowed. POST is whitelisted for /search only — it is a
    read-only search operation that requires POST by the Reactor API's design.
    """
    if not g.client_config.get('LAUNCH_ENABLED'):
        return jsonify({'success': False, 'error': 'Reactor API is not configured for this Meridian instance'})
    launch_svc = g.launch
    if not launch_svc:
        return jsonify({'success': False, 'error': 'Reactor API service is not available'})

    payload = request.json or {}
    http_method = payload.get('http_method', 'GET')
    path_template = payload.get('path', '')
    raw_body = payload.get('body')
    if raw_body is None:
        body = {}
    elif isinstance(raw_body, dict):
        # copy into a new dict so we can safely mutate (e.g., .pop during path substitution)
        body = dict(raw_body)
    else:
        return jsonify({
            'success': False,
            'error': 'Request body must be a JSON object for Reactor debug calls'
        })

    # POST is only allowed for /search — a read-only endpoint that requires POST by design
    _ALLOWED_POST_PATHS = {'/search'}
    if http_method == 'POST' and path_template not in _ALLOWED_POST_PATHS:
        return jsonify({'success': False, 'error': f'POST is only enabled for /search. Other write methods are disabled.'})
    if http_method not in ('GET', 'POST'):
        return jsonify({'success': False, 'error': f'{http_method} requests are disabled in the Reactor debug page'})

    # Substitute {PARAM_NAME} placeholders from the body dict into the path (GET routes only)
    resolved_path = path_template
    for param_name in re.findall(r'\{(\w+)\}', path_template):
        if param_name in body:
            resolved_path = resolved_path.replace(f'{{{param_name}}}', str(body.pop(param_name)))

    try:
        if http_method == 'POST':
            result = launch_svc.post_raw(resolved_path, json_body=body or None)
        else:
            result = launch_svc.get_raw(resolved_path, params=body or None)
        return jsonify({'success': True, 'data': result})
    except Exception as exc:
        logger.warning("Reactor debug call failed: %s", exc)
        return jsonify({'success': False, 'error': str(exc), 'error_type': type(exc).__name__})


@main_bp.route('/<client>/api/notes/options/<dimension_type>')
def get_dimension_options(dimension_type: str):
    """
    Get list of dimensions for Web/App Equivalent dropdowns.
    
    Args:
        dimension_type: Type of dimension (prop, evar, event, listvar)
    
    Returns:
        JSON array of {id, name} objects for the specified dimension type
    """
    rsid = get_rsid()
    api = get_api_service()
    
    # Get cached dimensions (used for props, evars, listvars)
    cached_dimensions = get_cached_data('dimensions', lambda: api.get_dimensions(rsid), ttl_hours=CONFIG_TTL_HOURS)
    
    options = [
        {"id": "", "name": "Not Set"},
        {"id": "none", "name": "None"}
    ]
    
    if dimension_type == 'prop' and cached_dimensions:
        for dim in cached_dimensions:
            dim_id = dim.get('id', '')
            # Match variables/prop1, variables/prop2, etc. (exclude classifications with dots)
            if dim_id.startswith('variables/prop') and '.' not in dim_id.replace('variables/', ''):
                short_id = dim_id.replace('variables/', '')
                name = dim.get('name') or dim.get('title') or ''
                if name and name != short_id:  # Only include named dimensions
                    options.append({"id": short_id, "name": f"{short_id}: {name}"})
        # Sort by prop number
        options[2:] = sorted(options[2:], key=lambda x: safe_extract_dimension_number(x['id'], 'prop'))
    
    elif dimension_type == 'evar' and cached_dimensions:
        for dim in cached_dimensions:
            dim_id = dim.get('id', '')
            # Match variables/evar1, variables/evar2, etc. (exclude classifications with dots)
            if dim_id.startswith('variables/evar') and '.' not in dim_id.replace('variables/', ''):
                short_id = dim_id.replace('variables/', '')
                name = dim.get('name') or dim.get('title') or ''
                if name and name != short_id:  # Only include named dimensions
                    options.append({"id": short_id, "name": f"{short_id}: {name}"})
        # Sort by evar number
        options[2:] = sorted(options[2:], key=lambda x: safe_extract_dimension_number(x['id'], 'evar'))
    
    elif dimension_type == 'event':
        # Events are fetched via get_success_events, cached under 'events' key
        cached_events = get_cached_data('events', lambda: api.get_success_events(rsid), ttl_hours=CONFIG_TTL_HOURS)
        if cached_events:
            for event in cached_events:
                event_id = event.get('id', '')
                name = event.get('name') or ''
                if name and name != event_id:  # Only include named events
                    options.append({"id": event_id, "name": f"{event_id}: {name}"})
            # Sort by event number
            options[2:] = sorted(options[2:], key=lambda x: safe_extract_dimension_number(x['id'], 'event'))
    
    elif dimension_type == 'listvar' and cached_dimensions:
        for dim in cached_dimensions:
            dim_id = dim.get('id', '')
            if dim_id.startswith('variables/listvar'):
                short_id = dim_id.replace('variables/', '')
                name = dim.get('name') or dim.get('title') or ''
                if name and name != short_id:
                    options.append({"id": short_id, "name": f"{short_id}: {name}"})
        # Sort by listvar number
        options[2:] = sorted(options[2:], key=lambda x: safe_extract_dimension_number(x['id'], 'listvar'))
    
    return jsonify(options)


@main_bp.route('/<client>/settings')
def settings():
    """User settings page (theme selection, future preferences)."""
    return render_template(
        'settings.html',
        title='Settings',
        rsid=get_rsid(),
        cache_info=get_cache_info(),
        active_tab='settings',
    )

