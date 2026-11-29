# Adobe Analytics API 1.4 Sunset — Migration Guide

Adobe has retired the Analytics **API 1.4** (WSSE-authenticated), and Meridian
no longer contains any 1.4 code. Meridian used it for five feature areas. This
guide documents what was migrated, what is archived, and what admins need to
know.

- Migration: work item [#72](https://gitlab.maxisdev.com/mc/meridian/-/work_items/72), MRs !98–!102.
- Removal of the 1.4 client: [api-1.4-removal-plan.md](api-1.4-removal-plan.md), MRs !105–!109.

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

The expansion also requests `attributionModel`, which gives campaign (Tracking
Code) its allocation and expiry, plus `allowedForReporting` and `multiValued`.

**`enabled` flag**: API 2.0 doesn't expose it. Every eVar that 2.0 lists is
treated as enabled.

### Marketing Channels (API 2.0)

`AdobeAnalyticsV2Service.get_marketing_channels()` calls
`POST /{companyId}/marketingchannels` with `{"rsidList": [rsid]}` and
transforms the response to the same snake_case shape as the 1.4 method
(`channel_id`, `name`, `enabled`, `override_last_touch_channel`, …).
No template changes were needed, and no additional OAuth scopes were required.

## How the archive works

For the three areas with no 2.0 replacement, `LegacyArchiveService`
(`app/services/legacy_archive.py`) keeps a long-lived snapshot:

- While API 1.4 worked, every successful fetch also wrote an `archive_<area>`
  cache key with a ~20-year TTL and provenance metadata (`captured_at`,
  `source`). Meridian no longer fetches these areas.
- The cache warmer, and clearing one of these keys from the Cache page, copy
  any remaining cached copy into the snapshot, so data is never lost.
- Page fallback order: fresh cache → stale cache → archive snapshot → empty
  listing with a notice. Never an error page.
- Banners on listing pages show the state: a blue "frozen as of `<date>`"
  banner when serving the archive, a red banner with an import link when
  nothing exists.
- The Overview page shows per-area freshness badges
  (Fresh / Stale / Frozen / Unavailable).

## Admin: manual import

These areas can no longer be refreshed from Adobe. If an archive snapshot is
missing or outdated:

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

## Configuration

- API 2.0 OAuth credentials (`CLIENT_ID`, `CLIENT_SECRET`, `ORGANIZATION_ID`)
  are required; a client without them fails at startup with a clear error.
- `AW_USERNAME`, `AW_SECRET` and `API_V14_TIMEOUT` are ignored and can be
  deleted from client configs.
- `API_VERSION` is obsolete. Meridian always uses 2.0 and logs a warning if a
  config sets any other value.

## Developer notes

- The 1.4 client (`app/services/adobe_analytics.py`) and its Swagger spec
  have been deleted, and the API Debug page lists 2.0 endpoints only.
- Anything that reads the archived areas goes through
  `LegacyArchiveService` / the `get_legacy_data()` route helper.
- Tests: `tests/test_legacy_archive.py`, `tests/test_cache_warmer.py`, and
  the expansion/marketing-channel cases in `tests/test_adobe_analytics_v2.py`,
  and the page text in `tests/test_api14_retired_text.py`.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Red "no archived snapshot exists" banner | No snapshot was captured before 1.4 was retired | Import manually via `/<client>/archive` |
| Frozen banner with old date | Serving the archive; data can't be refreshed from Adobe | Manual import, if a newer export exists |
| Import rejected | JSON not a list of row dicts, or rows missing required fields | Copy the exact array from a cache file's area key |
