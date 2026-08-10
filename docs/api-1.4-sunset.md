# Adobe Analytics API 1.4 Sunset — Migration Guide

Adobe retires the Analytics **API 1.4** (WSSE-authenticated) in **August 2026**.
Meridian used it for five feature areas. This guide documents what was
migrated, what is archived, and what admins need to know.

Implemented for work item [#72](https://gitlab.maxisdev.com/mc/meridian/-/work_items/72)
across MRs !98–!102.

## Disposition per feature area

| Feature area | Route | Cache key | Outcome |
|---|---|---|---|
| eVar detailed config | `/<client>/evars/<id>` | `dimensions`, `evar_config_<id>` | **Migrated to API 2.0** — dimensions expansion fields |
| Marketing Channels | `/<client>/marketing-channels` | `marketing_channels` | **Migrated to API 2.0** — `POST /marketingchannels` |
| Processing Rules | `/<client>/processing-rules` | `processing_rules` | **Archived** — no 2.0 equivalent |
| Marketing Channel Rules | `/<client>/channel-rules` | `channel_rules` | **Archived** — 2.0 returns channels only, not rules |
| ListVars | `/<client>/listvars` | `listvars` | **Archived** — delimiter/max values not in 2.0 |

## What changed for the migrated areas

### eVar configuration (API 2.0)

Adobe's 2026 update to the 2.0 `/dimensions` endpoint added expansion fields
`allocationType`, `expirationType`, `expirationCustomDays`, `bindingEvents`,
`merchandisingSyntax`, and `dataType`. Live comparison against
`ReportSuite.GetEvars` (1.4) confirmed the values are identical, so
`AdobeAnalyticsV2Service.extract_evar_config()` is a plain rename. A
description-text fallback (`parse_description_metadata`) covers cached
payloads that predate the expansion.

**Caveat**: the `enabled` flag is not exposed by API 2.0. The eVar detail page
backfills it from API 1.4 while that still works; after the sunset the flag
simply stops displaying for uncached eVars (dimensions listed by 2.0 are
enabled in practice).

### Marketing Channels (API 2.0)

`AdobeAnalyticsV2Service.get_marketing_channels()` calls
`POST /{companyId}/marketingchannels` with `{"rsidList": [rsid]}` and
transforms the response to the same snake_case shape as the 1.4 method
(`channel_id`, `name`, `enabled`, `override_last_touch_channel`, …).
No template changes were needed. Clients configured for `API_VERSION` 1.4
keep using the 1.4 method — both services share the signature and shape.
No additional OAuth scopes were required.

## How the archive works

For the three areas with no 2.0 replacement, `LegacyArchiveService`
(`app/services/legacy_archive.py`) keeps a long-lived snapshot:

- Every successful API 1.4 fetch (page view, 24h cache warmer, or manual
  refresh) also writes an `archive_<area>` cache key with a ~20-year TTL and
  provenance metadata (`captured_at`, `source`).
- Page fallback order: fresh cache → live 1.4 fetch → stale cache → archive
  snapshot → empty listing with a notice. Never an error page.
- Banners on listing pages show the state: a blue "frozen as of `<date>`"
  banner when serving the archive, a red banner with an import link when
  nothing exists.
- The Overview page shows per-area freshness badges
  (Fresh / Stale / Frozen / Unavailable).

## Admin: manual refresh (while 1.4 still works)

Visit `/<client>/archive` (also linked from the Cache page) and use
**Refresh from API** next to a feature area, or the per-key refresh buttons on
`/<client>/cache`. Both re-fetch from API 1.4 and refresh the archive
snapshot.

## Admin: manual import (after the sunset)

If an archive snapshot is missing or outdated after the sunset:

1. Obtain the data as a JSON **list of row objects** — the same shape stored
   under the area's key in a cache file (`cache/<client>/<rsid>.json`), e.g.
   copied from another Meridian instance or a saved export.
2. Open `/<client>/archive`, pick the feature area, paste the JSON, and
   submit. Validation checks the shape and required fields per row:
   - Processing Rules: `title`, `rules`, `actions`
   - Marketing Channel Rules: `channel_id`
   - ListVars: `name`
3. The page confirms the import; listing pages then show the frozen banner
   with "manual import" as the source.

## Configuration after the sunset

- `AW_USERNAME` / `AW_SECRET` (WSSE credentials) are only used by the 1.4
  client. Once Adobe shuts the API down they serve no purpose, but leaving
  them in the client config is harmless — failed 1.4 calls fall back to the
  archive automatically.
- No config changes are required for the migrated areas; existing OAuth
  credentials cover the new 2.0 endpoints.

## Developer notes

- `app/services/adobe_analytics.py` (the 1.4 client) is deprecated — see its
  module docstring for per-method status. Do not add new callers.
- Anything that must read 1.4-only data goes through
  `LegacyArchiveService` / the `get_legacy_data()` route helper, never a bare
  `get_api_service_v14()` call.
- Tests: `tests/test_legacy_archive.py`, `tests/test_cache_warmer.py`, and
  the expansion/marketing-channel cases in `tests/test_adobe_analytics_v2.py`.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Red "no archived snapshot exists" banner | 1.4 unreachable and no snapshot was ever captured | Import manually via `/<client>/archive` |
| Frozen banner with old date | Serving archive; data hasn't refreshed since `captured_at` | While 1.4 lives: Refresh from API. After: manual import |
| eVar detail missing `enabled` | API 1.4 gone and no cached `evar_config_<id>` | Expected post-sunset; field is cosmetic |
| Import rejected | JSON not a list of row dicts, or rows missing required fields | Copy the exact array from a cache file's area key |
