# API 1.4 Removal Plan

> **Status: complete.** All four phases have shipped (see "Outcome" at the
> end). Meridian no longer contains any API 1.4 code.

Adobe has fully decommissioned Analytics API 1.4: `api*.omniture.com` no longer
responds. Meridian still builds a 1.4 client for every Adobe client and calls it
from several pages. Each call now waits until it times out. This plan removes
1.4 completely and lists the API 2.0 data that can replace what 1.4 used to
provide.

Builds on: [#72](https://gitlab.maxisdev.com/mc/meridian/-/work_items/72)
(closed, the 1.4 deprecation strategy), `docs/api-1.4-sunset.md`, and
!104 (a 15-minute cooldown after 1.4 fails, so pages stop waiting on it).

!104 is a stop-gap. Merge it now. Phase 1 below makes it unnecessary, and
Phase 3 deletes it along with the 1.4 client.

## Where 1.4 is still used

| Area | Location | What it does today |
|---|---|---|
| Client construction | `app/__init__.py:44`, `:69-74`, `:110` | Builds `api_v14` for each client and puts it in the client context |
| Startup discovery | `app/__init__.py` (`discover_endpoint()` for each client) | About 10 s per client, so about 90 s before `/health` responds |
| Clients that use only 1.4 | `app/routes/main.py:84` | `g.api = api_v2 if … else api_v14` |
| Getting the 1.4 service | `app/routes/main.py:85`, `:177-179` | `g.api_v14` and `get_api_service_v14()` |
| eVar detail | `app/routes/main.py` `evar_detail` (about lines 1281-1395) | `api_v14.get_evar` fills in `enabled` and the other config fields when 2.0 doesn't return them |
| List variables | `app/routes/main.py:1512`, `:1525`, `:1537`, `:1564` | Live 1.4 call, then archive fallback |
| Processing rules | `app/routes/main.py:1618`, `:1640` | Live 1.4 call, then archive fallback |
| Marketing channel rules | `app/routes/main.py:1680`, `:1697` | Live 1.4 call, then archive fallback |
| Cache warming | `app/services/cache_warmer.py:70-73`, `app/routes/main.py:2006` | Pre-loads `processing_rules`, `channel_rules`, `listvars` and `marketing_channels` from 1.4 |
| API debug | `app/routes/main.py:2565`, `api_debug.html` | Has a "1.4" option that sends raw `_make_request` calls |
| Setup check | `verify_setup.py:55-57` | Requires `AW_USERNAME` and `AW_SECRET` |
| Config | `config.dist.json` | `API_V14_TIMEOUT`; `API_VERSION` can be set to `"1.4"` |
| User-facing text | `_api_error.html`, `_macros.html:786`, `:1009`, `overview.html:227`, `cache.html:50`, `listing.html:28`, `:42`, `brochure.html:384`, `settings.html` | Says 1.4 is "temporarily unreachable" or "not responding right now" |
| Client code and tests | `app/services/adobe_analytics.py`, `tests/test_adobe_analytics.py` | The WSSE client and its tests |
| Docs | `docs/api-1.4-sunset.md`, `api-migration.md`, `quick-start*.md`, `adobe-api-knowledge-transfer.md` | Still describe 1.4 as available, or as an option to configure |

## Phases

Each phase is meant to be one MR, and `uv run pytest` must pass before each one
is merged.

### Phase 1: Stop calling 1.4 at runtime

Pages load faster, and campaign (Tracking Code) shows its allocation and
expiry for the first time.

1. Remove the startup call to `discover_endpoint()`. Startup no longer waits about 90 s.
2. Processing rules, channel rules and list variables: read from
   `LegacyArchiveService` only, using the snapshot and stale cache, and skip the
   live attempt. Keep the current "archived" banners.
3. eVar detail: remove the 1.4 backfill. Every config field except `enabled`
   already comes from the 2.0 `/dimensions` expansion. Show every eVar that
   2.0 lists as enabled (see "Replacing the `enabled` flag" below).
4. Add `attributionModel`, `allowedForReporting` and `multiValued` to the
   `get_dimensions` expansion, and parse `attributionModel` into readable
   allocation and expiry labels. Use it for campaign and as a fallback when
   `allocationType` or `expirationType` is missing (see "`attributionModel`
   expansion" below).
5. Cache warmer: remove the 1.4 `fetch_map` entries. The 2.0 map already
   includes `marketing_channels`.
6. Tests: cover the cache warmer and archive without 1.4. (Correction: this
   step originally said to change "the route tests that mock `api_v14`", but
   no route tests existed. Phase 1 rewrote `tests/test_cache_warmer.py` and
   added no-fetch cases to `tests/test_legacy_archive.py` instead.)

### Phase 2: Remove support for clients that use only 1.4

1. `app/__init__.py`: make 2.0 the only option and treat `API_VERSION` as
   obsolete. If a client config still says `"1.4"`, log a warning and use 2.0.
   The existing missing-OAuth-keys `RuntimeError` still applies, so a client
   with no 2.0 credentials fails at startup with a clear message.
2. `routes/main.py:84`: make `g.api` always the 2.0 client. #77 confirms that
   2.0 already provides `get_report_suites`.
3. Remove `AW_USERNAME`, `AW_SECRET` and `API_V14_TIMEOUT` from
   `config.dist.json` and `verify_setup.py`. Existing configs may still contain
   these keys, so ignore them instead of rejecting them.
4. Check `secrets/*.json` for any client that has no 2.0 credentials before
   merging this phase.

### Phase 3: Delete the 1.4 code

1. Delete `app/services/adobe_analytics.py` and its tests, including the !104 cooldown.
2. Remove the 1.4 option from API debug, both the route branch and `api_debug.html`.
3. Remove `api_v14` from the client context and from `g`.
4. Keep `LegacyArchiveService` and its snapshots. They are now the only source
   for processing rules, channel rules and list variable settings.

### Phase 4: Text and docs

1. Rewrite the user-facing text so it says the data is archived, not that a
   service is temporarily down. This closes #86.
2. Update `docs/api-1.4-sunset.md` to say 1.4 has been removed, and point it to
   this plan. Remove the 1.4 setup steps from the quick-start docs and
   `api-migration.md`.

## Replacing the `enabled` flag

API 2.0 has no direct equivalent of the 1.4 `enabled` flag. A live check on
2026-11-29 (maxis suite, 20 eVars) found:

- `/dimensions` lists 20 eVars, not all of the suite's eVar slots, so 2.0
  appears to leave out disabled eVars. The local cache holds no 1.4
  `evar_config_*` entries to compare against, so this is not confirmed.
- The `allowedForReporting` expansion returned `true` for all 20. Brian Au's
  aa-health-duckdb uses this field. It may reflect the user's permissions
  rather than the Admin setting, so it doesn't prove the eVar is enabled.

Decision: an eVar listed by 2.0 is enabled. Display `allowedForReporting` as
its own field ("Reportable"), not as "Enabled".

## Extra 2.0 data for eVar and event settings

Both repos were reviewed for endpoints that return eVar expiry, allocation,
merchandising syntax or processing rules:

- [brian-a-au/aa-health-duckdb](https://github.com/brian-a-au/aa-health-duckdb), last commit 2026-11-28
- [pitchmuc/adobe-analytics-api-2.0](https://github.com/pitchmuc/adobe-analytics-api-2.0) (aanalytics2 v0.5.7), last commit 2026-11-25

Live checks against the maxis suite confirmed the findings below.

### `attributionModel` expansion on `/dimensions` (recommended)

Brian Au's repo uses this expansion. It returns allocation and expiry in a
structured form, and covers dimensions that `allocationType` and
`expirationType` leave as `null`:

| Dimension | `allocationType` / `expirationType` | `attributionModel` |
|---|---|---|
| `evar1` | `most_recent_last` / `visit` | `{"func":"allocation-lastTouch_dim","expiration":{"func":"allocation-container","context":"sessions"}}` |
| `campaign` | `null` / `null` | `{"func":"allocation-lastTouch_dim","expiration":{"func":"allocation-inactivity","granularity":"week","numPeriods":1}}` |
| `product` | `null` / `null` | `{"func":"allocation-instance"}` |

- Add `attributionModel` to the `get_dimensions` expansion list.
- Use it to show allocation and expiry for **campaign (Tracking Code)**, which
  currently shows nothing.
- Use it as a fallback when `allocationType` or `expirationType` is missing.
- Parse the `func` values into readable labels:
  - `lastTouch_dim` → "Most recent"
  - `container` + `sessions` → "Visit"
  - `inactivity` + `week` × 1 → "1 week of inactivity"
- Also add `allowedForReporting` and `multiValued` in the same change.
  `multiValued` may help with list variables.

**Expansion quirk:** Brian Au's CHANGELOG and `tests/fakes.py` say Adobe
remembers the expansion set from the first `/dimensions` request for a report
suite. A later request asking for `allowedForReporting` alone gets no such field
unless the expansion also includes `attributionModel`. Meridian always sends its
full expansion list, so it isn't exposed to this today. Keep that true: always
send one fixed, complete expansion string from one place, and add a test that
checks it.

### `/metrics` expansions (small win)

`get_metrics` currently requests only `tags`. Requesting
`tags,allowedForReporting,polarity,categories` adds the following for custom
events:

- `polarity` (positive/negative)
- `allowedForReporting`
- `allocation` (a boolean, `true` on every event checked; its meaning is unconfirmed)

`type` (`int` or `decimal`) and `precision` are already returned. This partly
restores the event type information that 1.4 provided. Serialization and
participation settings are still not exposed.

### Processing rules, channel rules and list variable settings: no 2.0 source

- Neither repo has an endpoint for processing rules or marketing channel rules.
- aanalytics2's only unofficial endpoint is the Scheduler
  (`https://analytics.{dpc}.appsvc.an.adobe.com/analytics/1.0/scheduler`, where
  `dpc` comes from `/discovery/me`). It isn't relevant here.
- aanalytics2 also ships `aanalytics14.py`, which is a 1.4 wrapper and is dead
  for the same reason as Meridian's.
- The maxis suite has no list variables, so `multiValued` couldn't be checked
  against list variable delimiter or maximum-values settings.

These three areas stay archive-only. Ask Julien Piccini whether the upcoming
endpoints include processing rules or marketing channel rules. If they do,
add them through `LegacyArchiveService`'s live-fetch slot, which already exists.

## Related GitLab issues

| Issue | How it relates |
|---|---|
| [#86](https://gitlab.maxisdev.com/mc/meridian/-/issues/86) Fix misleading API error message | Closed by Phase 4. `_api_error.html` hard-codes "API 1.4 Unavailable" |
| [#80](https://gitlab.maxisdev.com/mc/meridian/-/issues/80) Configuration Change Detection | Watches eVar allocation, expiry, type and enabled, plus processing rules. After removal, it can only compare the archived processing rules against themselves. It needs the `enabled` decision and `attributionModel` (for campaign) |
| [#77](https://gitlab.maxisdev.com/mc/meridian/-/issues/77) | Confirms 2.0 `get_report_suites`, which unblocks Phase 2 step 2 |
| [#91](https://gitlab.maxisdev.com/mc/meridian/-/issues/91) Split `main.py` into blueprints | Touches the same routes, so the two will conflict. Do Phases 1-3 first, since they remove code, then split |
| [#75](https://gitlab.maxisdev.com/mc/meridian/-/issues/75) Unit & integration tests | Its test count (129) is out of date. Update it after Phase 3 removes the 1.4 tests |
| [#73](https://gitlab.maxisdev.com/mc/meridian/-/issues/73) Tech debt (parent) | Link the Phase MRs here |
| [#72](https://gitlab.maxisdev.com/mc/meridian/-/work_items/72) 1.4 deprecation strategy (closed) | Predecessor. This plan finishes its "after the sunset" work |

## Decisions (2026-11-29)

1. A client config that still says `API_VERSION: "1.4"`: warn and use 2.0.
2. `enabled`: an eVar listed by 2.0 is enabled.
3. `attributionModel` parsing (including campaign expiry) ships in Phase 1.

## Outcome

| Phase | MR | What shipped |
|---|---|---|
| Plan | !105 | This document |
| 1 | !106 | No runtime 1.4 calls; `attributionModel`, `allowedForReporting` and `multiValued` parsed from `/dimensions`; startup went from about 90 s to about 1 s |
| 2 | !107 | API 2.0 is the only option; `API_VERSION` other than 2.0 logs a warning; missing OAuth keys fail at startup |
| 3 | !108 | 1.4 client, its tests and its Swagger spec deleted; API Debug lists 2.0 only |
| 4 | !109 | User-facing text says the data is archived, not that a service is down; the error page names the service that failed (#86); related-rules panels fall back to the archive; docs updated |

Phase 4 also found that #86 had been closed without the fix: `_api_error.html`
still said "API 1.4 Unavailable" for every failure. The error page now takes
its label from the failed request's host (Analytics 2.0, Launch/Reactor, or
IMS sign-in).
