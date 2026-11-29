"""
Cache service for Adobe Analytics API responses
Implements file-based caching using JSON files with per-key TTL support
"""
import json
import logging
import os
import tempfile
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

DEFAULT_TTL_HOURS = 1
CONFIG_TTL_HOURS = 24  # for dimension/event configs that rarely change

# One lock per cache file, shared by every CacheService instance in the
# process. set() and clear_key() read the whole file, change one key and write
# it back; without the lock, two writers at once drop each other's keys (#103).
_file_locks: dict[str, threading.RLock] = {}
_file_locks_guard = threading.Lock()


def _lock_for(path: Path) -> threading.RLock:
    """Return the process-wide lock for one cache file."""
    key = str(path.resolve())
    with _file_locks_guard:
        if key not in _file_locks:
            _file_locks[key] = threading.RLock()
        return _file_locks[key]


def _write_json_atomic(path: Path, data: Any, **dump_kwargs) -> None:
    """Write JSON to a temp file beside ``path``, then swap it in.

    os.replace() is atomic, so a reader sees either the old file or the new
    one, never a half-written file. Writing in place with open(path, 'w')
    empties the file first, and a reader in that window got invalid JSON (#103).
    """
    # mkstemp() creates the file as 0600. Keep the mode of the file being
    # replaced (or the 0644 that open(path, 'w') gave under the usual umask),
    # so other users, e.g. on the host side of the Docker bind mount, can
    # still read the cache.
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = 0o644
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix='.tmp')
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f, **dump_kwargs)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class _UnreadableCacheFile(Exception):
    """The cache file exists but could not be read, so it must not be rewritten."""


class CacheService:
    """File-based cache for API responses with per-key expiration"""

    def __init__(self, cache_dir: str = None):
        if cache_dir is None:
            cache_dir = os.path.join(
                os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
                'cache'
            )

        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(exist_ok=True)

    def _get_cache_path(self, cache_name: str) -> Path:
        """Get the path for a cache file"""
        return self.cache_dir / f"{cache_name}.json"

    def _get_metadata_path(self, cache_name: str) -> Path:
        """Get the path for cache metadata file"""
        return self.cache_dir / f"{cache_name}_meta.json"

    def _load_metadata(self, cache_name: str) -> dict:
        """Load metadata dict from file, returning empty dict on failure"""
        meta_path = self._get_metadata_path(cache_name)
        if not meta_path.exists():
            return {}
        try:
            with open(meta_path, 'r') as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            return {}

    def _save_metadata(self, cache_name: str, metadata: dict) -> None:
        """Persist metadata dict to file"""
        _write_json_atomic(self._get_metadata_path(cache_name), metadata, indent=2)

    def _load_for_update(self, cache_path: Path) -> dict:
        """Load a cache file that is about to be changed and written back.

        Call with the file's lock held. Used for both the cache file and its
        ``_meta.json``. A missing file is an empty cache.

        A file that isn't a valid JSON object is renamed to ``<name>.json.corrupt-<time>``
        and treated as empty, so the cache keeps working and the old contents
        can still be recovered by hand. Before #103 it was overwritten, which
        lost every other key, including archived data API 1.4 can no longer
        provide.

        Raises:
            _UnreadableCacheFile: The file exists but can't be read (an OS
                error), so nothing should be written over it.
        """
        if not cache_path.exists():
            return {}
        try:
            with open(cache_path, 'r') as f:
                data = json.load(f)
        except (json.JSONDecodeError, UnicodeDecodeError):
            data = None
        except OSError as exc:
            raise _UnreadableCacheFile(str(exc)) from exc

        if isinstance(data, dict):
            return data

        # Not valid JSON, or valid JSON that isn't an object (e.g. ``null``).
        # Microseconds keep a second bad file in the same second from
        # replacing the first backup.
        stamp = datetime.now().strftime('%Y%m%dT%H%M%S%f')
        backup = cache_path.with_name(f"{cache_path.name}.corrupt-{stamp}")
        os.replace(cache_path, backup)
        logger.error(
            "Cache file '%s' is not a valid JSON object; moved it to '%s' and "
            "started an empty file", cache_path, backup.name,
        )
        return {}

    def get(self, cache_name: str, key: str) -> Any | None:
        """
        Get a value from the cache.

        Returns cached value or None if not found/expired.
        """
        cache_path = self._get_cache_path(cache_name)

        if not cache_path.exists():
            return None

        if self._is_key_expired(cache_name, key):
            return None

        try:
            with open(cache_path, 'r') as f:
                cache_data = json.load(f)
                return cache_data.get(key)
        except (json.JSONDecodeError, IOError):
            return None

    def set(self, cache_name: str, key: str, value: Any, ttl_hours: float = DEFAULT_TTL_HOURS) -> bool:
        """
        Set a value in the cache with a per-key TTL.

        Returns:
            True if the value was written. False if the cache file exists but
            can't be read, so the value was not cached (see the log). Callers
            that must not lose the value, such as archive imports, check this.
        """
        cache_path = self._get_cache_path(cache_name)

        with _lock_for(cache_path):
            try:
                cache_data = self._load_for_update(cache_path)
            except _UnreadableCacheFile as exc:
                # Not caching this value is better than writing over a file
                # that may hold data nobody can fetch again.
                logger.error("Not caching '%s': can't read '%s' (%s)", key, cache_path, exc)
                return False

            cache_data[key] = value
            _write_json_atomic(cache_path, cache_data, indent=2, default=str)

            # Update per-key metadata. A corrupt metadata file is kept aside
            # rather than silently replaced, as for the cache file.
            meta_path = self._get_metadata_path(cache_name)
            try:
                metadata = self._load_for_update(meta_path)
            except _UnreadableCacheFile as exc:
                logger.error("Not updating metadata for '%s': can't read '%s' (%s)",
                             key, meta_path, exc)
                return True
            metadata['cache_name'] = cache_name
            if 'keys' not in metadata:
                metadata['keys'] = {}
            metadata['keys'][key] = {
                'created': datetime.now().isoformat(),
                'ttl_hours': ttl_hours,
            }
            # Keep a top-level 'created' for backwards compatibility (most recent write)
            metadata['created'] = datetime.now().isoformat()
            self._save_metadata(cache_name, metadata)
            return True

    def _is_key_expired(self, cache_name: str, key: str) -> bool:
        """Check if a specific cache key is expired based on its per-key TTL"""
        metadata = self._load_metadata(cache_name)
        key_meta = metadata.get('keys', {}).get(key)

        if not key_meta:
            # Legacy metadata format — fall back to the global timestamp check,
            # reusing the already-loaded metadata to avoid a second file read.
            return self._is_expired(cache_name, metadata=metadata)

        try:
            created = datetime.fromisoformat(key_meta['created'])
            ttl_seconds = key_meta.get('ttl_hours', DEFAULT_TTL_HOURS) * 3600
            return (datetime.now() - created).total_seconds() > ttl_seconds
        except (ValueError, TypeError, KeyError):
            return True

    def _is_expired(self, cache_name: str, metadata: dict | None = None) -> bool:
        """Check if the whole cache is expired (legacy compat — checks global timestamp).

        Pass an already-loaded ``metadata`` dict to avoid a second filesystem read
        when called from ``_is_key_expired``.
        """
        if metadata is None:
            metadata = self._load_metadata(cache_name)
        created_str = metadata.get('created')
        if not created_str:
            return True
        try:
            created = datetime.fromisoformat(created_str)
            return (datetime.now() - created).total_seconds() > 3600
        except (ValueError, TypeError):
            return True

    def get_info(self, cache_name: str) -> dict:
        """Get cache information"""
        meta_path = self._get_metadata_path(cache_name)
        cache_path = self._get_cache_path(cache_name)

        info = {
            'cache_name': cache_name,
            'exists': cache_path.exists(),
            'created': None,
            'age_mins': None,
            'expired': True,
            'size_bytes': 0,
            'cache_keys': {},
        }

        metadata = self._load_metadata(cache_name)
        if not metadata:
            return info

        # Top-level info (most recent write)
        created_str = metadata.get('created')
        if created_str:
            try:
                created = datetime.fromisoformat(created_str)
                age_seconds = (datetime.now() - created).total_seconds()
                info['created'] = created_str
                info['age_mins'] = round(age_seconds / 60, 1)
                info['expired'] = age_seconds > 3600
            except (ValueError, TypeError):
                # If the stored timestamp is invalid, fall back to default
                # values (treat as expired) rather than failing the call.
                pass

        if cache_path.exists():
            info['size_bytes'] = cache_path.stat().st_size

        # Per-key info
        for key, key_meta in metadata.get('keys', {}).items():
            try:
                key_created = datetime.fromisoformat(key_meta['created'])
                ttl_hours = key_meta.get('ttl_hours', DEFAULT_TTL_HOURS)
                age_seconds = (datetime.now() - key_created).total_seconds()
                info['cache_keys'][key] = {
                    'created': key_meta['created'],
                    'age_mins': round(age_seconds / 60, 1),
                    'ttl_hours': ttl_hours,
                    'expired': age_seconds > (ttl_hours * 3600),
                }
            except (ValueError, TypeError, KeyError):
                # Skip keys with invalid or incomplete metadata; they will
                # simply not appear in the reported per-key cache info.
                pass

        return info

    def get_stale(self, cache_name: str, key: str) -> tuple[Any, timedelta | None]:
        """Return (value, age) for a cache key, ignoring TTL expiry.

        Used as a fallback when the API is unavailable — serves previously
        cached data rather than an error page, even if the TTL has passed.

        Returns:
            (value, age) if the key exists in the cache file, (None, None) otherwise.
        """
        cache_path = self._get_cache_path(cache_name)
        if not cache_path.exists():
            return None, None

        try:
            with open(cache_path, 'r') as f:
                cache_data = json.load(f)
            value = cache_data.get(key)
            if value is None:
                return None, None

            metadata = self._load_metadata(cache_name)
            key_meta = metadata.get('keys', {}).get(key)
            created_str = (
                key_meta.get('created')
                if key_meta
                else metadata.get('created')
            )
            age = None
            if created_str:
                try:
                    created = datetime.fromisoformat(created_str)
                    age = datetime.now() - created
                except (ValueError, TypeError):
                    logger.debug(
                        "Invalid cache metadata timestamp for cache '%s', key '%s'; returning stale value without age",
                        cache_name,
                        key,
                        exc_info=True,
                    )

            return value, age
        except (json.JSONDecodeError, IOError):
            return None, None

    def clear(self, cache_name: str) -> None:
        """Clear a specific cache"""
        cache_path = self._get_cache_path(cache_name)
        meta_path = self._get_metadata_path(cache_name)

        with _lock_for(cache_path):
            cache_path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)

    def clear_key(self, cache_name: str, key: str) -> None:
        """Clear a single key from the cache"""
        cache_path = self._get_cache_path(cache_name)

        with _lock_for(cache_path):
            # Remove the key from cache data
            if cache_path.exists():
                try:
                    cache_data = self._load_for_update(cache_path)
                    if key in cache_data:
                        del cache_data[key]
                        _write_json_atomic(cache_path, cache_data, indent=2, default=str)
                except (_UnreadableCacheFile, OSError):
                    # Best-effort cleanup: log and ignore cache file issues during key removal
                    logger.warning(
                        "Failed to remove key '%s' from cache file '%s'",
                        key,
                        cache_path,
                        exc_info=True,
                    )

            # Remove the key from metadata
            try:
                metadata = self._load_for_update(self._get_metadata_path(cache_name))
            except _UnreadableCacheFile:
                logger.warning("Failed to remove key '%s' from metadata for '%s'",
                               key, cache_name, exc_info=True)
                return
            keys_meta = metadata.get('keys', {})
            if key in keys_meta:
                del keys_meta[key]
                self._save_metadata(cache_name, metadata)

    def clear_all(self) -> None:
        """Clear all caches"""
        # Go through clear(), which takes the same per-file lock as set(), so a
        # write in progress can't put cleared keys back.
        cache_names = set()
        for file in self.cache_dir.glob('*.json'):
            cache_names.add(file.stem.removesuffix('_meta'))
        for cache_name in cache_names:
            self.clear(cache_name)

    def get_or_set(self, cache_name: str, key: str, fetch_func: Callable,
                   ttl_hours: float = DEFAULT_TTL_HOURS) -> Any:
        """
        Get from cache or fetch and cache.

        Args:
            cache_name: Name of the cache (e.g., report suite ID)
            key: Key within the cache
            fetch_func: Function to call if cache miss
            ttl_hours: How long to keep this key (default: 1 hour)
        """
        cached = self.get(cache_name, key)
        if cached is not None:
            return cached

        value = fetch_func()
        self.set(cache_name, key, value, ttl_hours=ttl_hours)
        return value
