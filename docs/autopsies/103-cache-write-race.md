# 103 — Concurrent Cache Writes Wiping the Cache File

**Date:** 2026-11-29
**Branch:** `fix/103-cache-write-race`
**Status:** Complete (MR !117)

---

## Problem

`CacheService.set()` read the whole cache file, changed one key and wrote it back in place, with no lock. When the cache warmer and page requests wrote the same file at once, a reader could catch the file part-written, get invalid JSON, start again from `{}` and write that back. Every other key was lost, including archived data that API 1.4 can no longer provide.

---

## Solution

- Cache and metadata files are written atomically: a temp file in the same folder, then `os.replace()`. The temp file takes the old file's mode (or `0644`), because `mkstemp()` creates files as `0600`.
- A process-wide `RLock` per cache file is held around `set()`, `clear_key()`, `clear()` and `clear_all()`.
- A cache or metadata file that isn't a valid JSON object is renamed to `<name>.json.corrupt-<time>` instead of being overwritten.
- If the cache file can't be read, `set()` doesn't write over it and returns `False`. Archive imports (`import_snapshot`, `import_admin_page`) check this and report the failure instead of confirming the import.
- `clear_key()` no longer rewrites the file when the key isn't there.

Clear All Cache still deletes the `archive_*` snapshots with the rest of the file. That is intended: after a full clear, the archives must be re-imported fresh. Both Clear Cache buttons now ask for confirmation, and the Cache page shows a re-import notice afterwards. `/cache/clear` is now POST-only, so a crawler or browser prefetch following a link can't wipe the archives.

The lock only covers threads in one process. Docker runs a single process; several gunicorn workers would also need `fcntl.flock`.

---

## Files Changed

- `app/services/cache.py`
- `app/services/legacy_archive.py`
- `tests/test_cache.py`
- `tests/test_legacy_archive.py`
- `docs/testing.md`
- `docs/autopsies/103-cache-write-race.md`

---

## Validation

- Full suite: `uv run pytest` → **310 passed**
- The two concurrency tests failed on every run against the old code.
