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
| ListVars | `/<client>/listvars` | `dimensions`, `listvars` | **Partly migrated** — name, description and enabled from 2.0 `/dimensions`; allocation, expiration, delimiter and max values archived (#102) |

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

### ListVars (partly API 2.0)

API 2.0 `/dimensions` returns each list variable as `variables/listvariableN`
with its name, description and `allowedForReporting`, but none of its
settings. Its `attributionModel` is always `allocation-instance`, so it says
nothing about the real allocation. `_get_listvars_rows()` in
`app/routes/main.py` takes the live fields from the cached dimensions and the
settings from the archive row with the same number (archive `id` N):

- Live name, description and enabled replace the archived ones. Enabled is
  kept from the archive when the cached dimensions predate the
  `allowedForReporting` field.
- A list variable only in the archive keeps its archived row; one only in
  API 2.0 gets blank settings.
- If the dimensions can't be loaded, the page shows the archive alone.
- Only the three top-level dimensions count. `listvariableN.<x>`
  (classifications) and `entrylistvariableN` / `exitlistvariableN` are not
  list variables.

Detail pages are at `/<client>/listvars/listvariableN`. `listvarN`, `listN`,
a bare number (links from saved notes) and the name (old bookmarks) also
work. The detail page used to ask for top items and trend from
`variables/listvarN`, which doesn't exist, so they were always empty; they
now use the real ID and are cached under `listvariable_top_N` /
`listvariable_trend_N`.

## How the archive works

For the three areas with no 2.0 replacement, `LegacyArchiveService`
(`app/services/legacy_archive.py`) keeps a long-lived snapshot:

- While API 1.4 worked, every successful fetch also wrote an `archive_<area>`
  cache key with a ~20-year TTL and provenance metadata (`captured_at`,
  `source`). Meridian no longer fetches these areas.
- The cache warmer, and clearing one of these keys from the Cache page, copy
  any remaining cached copy into the snapshot, so data is never lost.
- **Clear All Cache deletes the snapshots too.** This is intended: after a
  full clear, every archive must be re-imported fresh via `/<client>/archive`.
  Both Clear Cache buttons ask for confirmation first, and the Cache page
  then shows a re-import notice.
- Page fallback order: fresh cache → the newer of stale cache and archive
  snapshot → empty listing with a notice. Never an error page. Old cached
  copies from API 1.4 can't hide a newer import (#105), and a successful
  import deletes the area's live cache key.
- Listing pages show the state. When serving the archive, a small note in
  the table toolbar, between the buttons and the filter, gives the archive
  date and source ("Archived 2026-11-29 11:48 (admin UI import)") and links
  to the Archive page. When nothing exists, a red banner links to the import.
  The Archive page is also in the cog menu.
- The Overview page shows per-area freshness badges
  (Fresh / Stale / Frozen / Unavailable).
- The Overview page's Processing Rules and ListVars tiles count the same
  data the pages show, and say Pending only when there is none (#104).
  Without a ListVars archive, the tile counts the list variables in the
  cached API 2.0 dimensions.

## Admin: import from the Adobe admin UI

Processing Rules and Marketing Channel Processing Rules can be refreshed from
the Adobe Analytics admin UI (#100): each page carries the full rule set in
its HTML — an XML `<rules>` document in a comment, and a JSON array passed to
`RuleSetController.createRuleSetsFromUI(...)` respectively.

1. In Adobe Analytics, open *Admin → Report Suites*, select the client's
   report suite and open the page under *Edit Settings*.
2. Save the page (*File → Save Page As*, format *Webpage, Complete*). This
   writes `<name>.html` and a `<name>_files/` folder; the rules are in the one
   HTML file inside the folder (`index.html` or `saved_resource.html`,
   depending on the page).
3. Open `/<client>/archive`, pick the feature area under *Import from the
   Adobe Admin UI*, drop the folder (or the folder and the `.html` file) on the
   drop box or use *Choose folder*, and submit. The page uploads only the
   folder's HTML files, not its scripts and images.

Alternatively, right-click inside the rules list, choose *View Frame Source*,
save that page and upload it as a single file.

When several files arrive, `pick_admin_page()` imports the one holding rules
for the selected area. If only the outer `<name>.html` is uploaded, the
message names the file inside the folder to upload instead, read from its
`<iframe src>`. Uploads are capped at 32 MB (`MAX_CONTENT_LENGTH`); a saved
frame is under 10 MB.

`app/services/admin_ui_import.py` converts the page into the same rows API 1.4
returned, and `LegacyArchiveService.import_admin_page` saves them with source
`admin-ui`. The import is rejected, leaving the current snapshot untouched,
when the page is for the other area, names a different report suite, or holds
no readable rules. ListVars have no admin UI import.

Channel rules are stored nested (one ruleset with its conditions);
`flatten_channel_rules()` in `app/routes/main.py` turns them into the one row
per condition that the listing, CSV export and related-rules card show.

## Admin: manual import (JSON)

These areas can no longer be refreshed from Adobe. If an archive snapshot is
missing or outdated, and no admin UI page is available:

1. Obtain the data as a JSON **list of row objects** — the same shape stored
   under the area's key in a cache file (`cache/<client>/<rsid>.json`), e.g.
   copied from another Meridian instance or a saved export.
2. Open `/<client>/archive`, pick the feature area, paste the JSON, and
   submit. Validation checks the shape and required fields per row:
   - Processing Rules: `title`, `rules`, `actions`
   - Marketing Channel Rules: `channel_id`
   - ListVars: `name`
3. The page confirms the import; listing pages then show the archive note
   with "manual import" as the source ("admin UI import" for a page upload).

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
- Admin UI import: `tests/test_admin_ui_import.py`, with synthetic pages in
  `tests/fixtures/admin_ui/` (real saved pages hold client rules and session
  tokens, so they never go in the repo). Channel rule display:
  `tests/test_channel_rules_page.py`.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Red "no archived snapshot exists" banner | No snapshot was captured before 1.4 was retired, or Clear All Cache deleted it | Import manually via `/<client>/archive` |
| Archive note with an old date | Serving the archive; data can't be refreshed from Adobe | Manual import, if a newer export exists |
| Import rejected | JSON not a list of row dicts, or rows missing required fields | Copy the exact array from a cache file's area key |
| Admin page import rejected | Wrong page for the area, another report suite's page, or Adobe changed the page layout | Save the right page for this report suite and upload its `_files` folder; if the layout changed, update `admin_ui_import.py` |
| "…is the outer page that Save As creates" | Only `<name>.html` was uploaded; the rules are in the `_files` folder | Drop or choose the folder instead, as the message says |
