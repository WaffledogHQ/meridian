"""
Background cache warmer for Adobe Analytics configuration data.

Warms the cache at startup and on a 24-hour schedule so users never
hit a cold cache for slow-changing configuration data.

For multisite: iterates all configured clients and warms each independently.
"""
import logging
import os
import threading

from apscheduler.schedulers.background import BackgroundScheduler

from app.services.cache import CacheService, CONFIG_TTL_HOURS
from app.services.legacy_archive import ARCHIVED_AREAS, LegacyArchiveService

logger = logging.getLogger(__name__)

# Cache keys that hold slow-changing configuration data (24h TTL).
# These are the keys pre-warmed at startup and refreshed every 24 hours so
# users never wait for a cold-cache API call when navigating listing pages.
# Keys not listed here (e.g. detail pages and trend charts) are populated
# lazily on first visit and expire after the default 1-hour TTL.
CONFIG_CACHE_KEYS = {
    'dimensions',
    'events',
    'processing_rules',
    'channel_rules',
    'marketing_channels',
    'listvars',
    'segments',
    'calculated_metrics',
}


def warm_cache_key(client_slug: str, rsid: str, cache: CacheService, api_v2, cache_key: str):
    """Fetch and cache a single configuration key for one client.

    Only API 2.0 keys are fetched: dimensions, events, segments, calculated
    metrics and marketing channels. Clients without API 2.0 (``api_v2`` is
    ``None``) are skipped.

    Processing rules, marketing channel rules and list variables (the
    ``ARCHIVED_AREAS``) came from API 1.4, which Adobe has decommissioned.
    There is nothing to fetch for them; warming only copies any data still in
    the live cache into the long-lived archive snapshot.

    If the key is already fresh in cache, ``get_or_set`` returns the cached
    value immediately without making an API call.

    Args:
        client_slug: Client identifier used only for log messages.
        rsid:        Report suite ID used as the cache namespace.
        cache:       The client's ``CacheService`` instance.
        api_v2:      ``AdobeAnalyticsV2Service`` instance, or ``None``.
        cache_key:   One of the keys listed in ``CONFIG_CACHE_KEYS``.
    """
    if cache_key in ARCHIVED_AREAS:
        _data, status = LegacyArchiveService(cache, rsid).get_with_archive(cache_key)
        logger.info("[%s] Checked archived key '%s' (state=%s)",
                    client_slug, cache_key, status['state'])
        return

    if api_v2 is None:
        return
    fetch_map = {
        'dimensions':         lambda: api_v2.get_dimensions(rsid),
        'events':             lambda: api_v2.get_success_events(rsid),
        'segments':           lambda: api_v2.get_segments(rsid),
        'calculated_metrics': lambda: api_v2.get_calculated_metrics(rsid),
        'marketing_channels': lambda: api_v2.get_marketing_channels(rsid),
    }

    fetch_func = fetch_map.get(cache_key)
    if not fetch_func:
        return

    try:
        cache.get_or_set(rsid, cache_key, fetch_func, ttl_hours=CONFIG_TTL_HOURS)
        logger.info("[%s] Warmed cache key '%s'", client_slug, cache_key)
    except Exception:
        logger.exception("[%s] Failed to warm cache key '%s'", client_slug, cache_key)


def warm_client(app, client_slug: str):
    """Warm all slow-changing cache keys for a single client."""
    with app.app_context():
        ctx = app.meridian_clients.get(client_slug)
        if ctx is None:
            logger.warning("warm_client called for unknown client '%s'", client_slug)
            return

        rsid    = ctx['config']['AW_REPORTSUITE_ID']
        api_v2  = ctx['api_v2']
        cache   = ctx['cache']

        logger.info("[%s] Starting cache warm (rsid: %s)", client_slug, rsid)
        for key in CONFIG_CACHE_KEYS:
            warm_cache_key(client_slug, rsid, cache, api_v2, key)
        logger.info("[%s] Cache warm complete", client_slug)


def warm_all_clients(app):
    """Warm caches for all configured clients."""
    for client_slug in app.meridian_clients:
        warm_client(app, client_slug)


def start_scheduler(app):
    """
    Start the background scheduler that warms all client caches every 24 hours.

    Guards against double-start in Flask's dev reloader by only running
    in the child worker process (where WERKZEUG_RUN_MAIN == 'true').
    In production (no reloader), starts unconditionally.
    """
    if app.debug and os.environ.get('WERKZEUG_RUN_MAIN') != 'true':
        return None

    scheduler = BackgroundScheduler()
    scheduler.add_job(
        lambda: warm_all_clients(app),
        'interval',
        hours=24,
        id='cache_warmer',
    )
    scheduler.start()

    # Warm immediately in the background so the app is available right away.
    threading.Thread(target=warm_all_clients, args=(app,), daemon=True).start()

    logger.info("Cache warmer scheduler started (24h interval, %d client(s))", len(app.meridian_clients))
    return scheduler
