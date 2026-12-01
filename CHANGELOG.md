# Changelog

Notable changes to Meridian. GitHub release notes are generated from this file
by `scripts/create-github-releases.sh`: each `## [X.Y]` section becomes the
notes for tag `vX.Y`.

## [3.1] - 2026-12-01

API 1.4 is gone. Adobe shuts it down in August 2026, so Meridian no longer
calls it: everything runs on Analytics API 2.0, and the data only 1.4 ever
provided is kept in archive snapshots.

### Added
- **Legacy archive** for processing rules, marketing channel rules and listvar
  settings: pages show the newest archived copy with a freshness banner, and an
  Archive admin page (also in the cog menu) shows what is stored.
- **Import from the Adobe admin UI**: upload a saved Processing Rules or
  Marketing Channel Processing Rules page (or a whole "Save As" folder) to
  refresh the archive without API 1.4.
- **eVar configuration and Marketing Channels from API 2.0**, including
  allocation, expiry, binding events, merchandising syntax and all Marketing
  Channels API fields on Channel Setup.
- **ListVars** show their live name, description and enabled state from API 2.0.
- **`MERIDIAN_DEMO_CLIENT`** setting for the brochure's "Open Preview" and
  "Live Demo" links; the links are hidden when it is unset.

### Changed
- API 2.0 is the only supported API. `API_VERSION` and the 1.4 keys
  (`AW_USERNAME`, `AW_SECRET`, `API_V14_TIMEOUT`) are ignored; existing configs
  keep working.
- Clear Cache warns that it deletes the 1.4 archives, and is now POST-only.
- Dependencies upgraded; `requirements.txt` removed in favour of `uv.lock`.

### Fixed
- Newer archives win over older cached copies, and the dashboard counts them.
- Concurrent cache writes no longer wipe the cache file.
- eVar top items are ranked by `evar<n>instances`, not occurrences.
- Nested channel rulesets are flattened correctly on the Channel Rules page.
- Admin UI import keeps negations and external referrer names, and handles
  empty pages and missing values.

### Upgrading
- Set `MERIDIAN_DEMO_CLIENT` (Docker: in `.env`) if your brochure page should
  link to a demo client.
- You can delete `AW_USERNAME`, `AW_SECRET`, `API_V14_TIMEOUT` and
  `API_VERSION` from client configs.
- Don't clear the cache without first exporting archives you want to keep:
  1.4-only data can no longer be re-fetched, only re-imported.
