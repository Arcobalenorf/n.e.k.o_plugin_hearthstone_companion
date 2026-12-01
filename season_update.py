"""Refresh maintainer-reviewed season JSON; never infer rules from news or execute code."""
from __future__ import annotations

import copy
import json
import math
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .season import SeasonSnapshot, load_current_battlegrounds_season, resolve_battlegrounds_season

SEASON_METADATA_URL = (
    "https://raw.githubusercontent.com/Arcobalenorf/"
    "n.e.k.o_plugin_hearthstone_companion/main/data/battlegrounds-season.json"
)
_MAX_BYTES = 1024 * 1024
_SOCKET_TIMEOUT = 5.0
_TOTAL_TIMEOUT = 15.0
_RETRY_BASE = 60.0
_RETRY_MAX = 3600.0
_METADATA_FIELDS = frozenset({
    "key", "season", "patch", "name", "starts_at", "patch_starts_at", "verified_at",
    "valid_until", "source_url", "patch_source_url", "source_urls", "mechanics",
})


class SeasonUpdateError(ValueError):
    pass


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


def _refresh_hours(value: float) -> float:
    hours = float(value)
    if not math.isfinite(hours):
        raise ValueError("season refresh interval must be finite")
    return min(168.0, max(6.0, hours))


def _version(value: Mapping[str, Any]) -> tuple[int, int, int, int]:
    patch = str(value.get("patch") or "")
    if len(patch) > 40:
        raise SeasonUpdateError("metadata_invalid")
    try:
        parts = tuple(int(part) for part in patch.split("."))
        if len(parts) not in {2, 3}:
            raise ValueError
        return (int(value["season"]), *parts, *((0,) if len(parts) == 2 else ()))
    except (ValueError, TypeError, KeyError) as exc:
        raise SeasonUpdateError("metadata_invalid") from exc


@dataclass
class _Attempt:
    done: threading.Event = field(default_factory=threading.Event)
    cancel: threading.Event = field(default_factory=threading.Event)
    payload: Any = None
    error: str = ""


class SeasonMetadataUpdater:
    """Private cache of review records from this plugin's fixed maintainer source.

    Download/checked timestamps never replace the maintainer's verified_at or
    valid_until. Each snapshot is resolved again against UTC date. The source
    must be maintained separately; downloading cannot establish that an update
    matches the live game, nor provide global win rates or an authenticity proof.
    """

    def __init__(
        self, cache_path: Path, logger: Any = None, *, network_enabled: bool = True,
        refresh_hours: float = 24.0, now: Callable[[], float] = time.time,
    ) -> None:
        self.cache_path = Path(cache_path)
        self.cache_file = self.cache_path
        self.logger = logger
        self._now = now
        self._network_enabled = bool(network_enabled)
        self._refresh_hours = _refresh_hours(refresh_hours)
        self._lock = threading.RLock()
        self._lifecycle_lock = threading.RLock()
        self._generation = 0
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._fetch_thread: threading.Thread | None = None
        self._force = False
        self._checked_at = 0.0
        self._fetched_at = 0.0
        self._failures = 0
        self._retry = 0.0
        self._last_error_code = ""
        self._origin = "bundled"
        initial = load_current_battlegrounds_season(today=self._today())
        self._fallback = dict(initial)
        reviewed = getattr(initial, "_reviewed", None)
        self._metadata = self._clean(reviewed) if isinstance(reviewed, Mapping) else None
        self._load_cache()

    @staticmethod
    def _clean(value: Mapping[str, Any]) -> dict[str, Any]:
        selected = {key: value[key] for key in _METADATA_FIELDS if key in value}
        mechanics = selected.get("mechanics")
        if isinstance(mechanics, list):
            selected["mechanics"] = [
                {key: item[key] for key in ("id", "title", "summary", "source_url") if key in item}
                if isinstance(item, dict) else item
                for item in mechanics
            ]
        result = copy.deepcopy(selected)
        for key in ("starts_at", "patch_starts_at", "verified_at", "valid_until"):
            if isinstance(result.get(key), str):
                try:
                    result[key] = date.fromisoformat(result[key]).isoformat()
                except ValueError:
                    pass  # The shared resolver rejects malformed dates below.
        return result

    def _today(self):
        return datetime.fromtimestamp(self._now(), timezone.utc).date()

    def snapshot(self, *, catalog_patch: str = "", catalog_season: str = "") -> SeasonSnapshot:
        with self._lock:
            metadata = copy.deepcopy(self._metadata)
            fallback = copy.deepcopy(self._fallback)
        if metadata is None:
            return SeasonSnapshot(fallback, {})
        resolved = resolve_battlegrounds_season(
            metadata, today=self._today(), catalog_patch=catalog_patch, catalog_season=catalog_season,
        )
        return SeasonSnapshot(dict(resolved), metadata)

    def is_running(self) -> bool:
        with self._lock:
            return bool(self._thread and self._thread.is_alive() and not self._stop.is_set())

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "provider": "plugin_maintainer_review", "source_url": SEASON_METADATA_URL,
                "network_enabled": self._network_enabled, "refresh_hours": self._refresh_hours,
                "checked_at": self._checked_at, "fetched_at": self._fetched_at,
                "last_error_code": self._last_error_code, "metadata_source": self._origin,
                "running": self.is_running(),
            }

    def configure(self, *, network_enabled: bool, refresh_hours: float) -> None:
        interval = _refresh_hours(refresh_hours)
        with self._lifecycle_lock:
            with self._lock:
                was_enabled = self._network_enabled
                self._network_enabled = bool(network_enabled)
                self._refresh_hours = interval
                self._wake.set()
            if not network_enabled:
                self.stop()
            elif not was_enabled:
                self.start()

    def start(self) -> bool:
        with self._lifecycle_lock:
            with self._lock:
                if not self._network_enabled or self.is_running():
                    return False
                self._generation += 1
                generation = self._generation
                stop, wake = threading.Event(), threading.Event()
                self._stop, self._wake = stop, wake
                thread = threading.Thread(
                    target=self._run, args=(generation, stop, wake),
                    name="hearthstone-season-metadata", daemon=True,
                )
                self._thread = thread
                thread.start()
                return True

    def stop(self, timeout: float = 0.4) -> bool:
        with self._lifecycle_lock:
            with self._lock:
                self._generation += 1
                self._stop.set()
                self._wake.set()
                thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(max(0.0, timeout))
        return thread is None or not thread.is_alive()

    def request_refresh(self) -> None:
        with self._lock:
            self._force = True
            self._wake.set()

    def _active(self, generation: int, stop: threading.Event) -> bool:
        return self._network_enabled and generation == self._generation and not stop.is_set()

    def _seconds_until_refresh(self) -> float:
        with self._lock:
            if self._force or not self._checked_at:
                return 0.0
            if not self._last_error_code and not self.snapshot().get("rules_current"):
                return 0.0
            interval = self._retry if self._last_error_code else self._refresh_hours * 3600
            return max(0.0, interval - (self._now() - self._checked_at))

    def _failure(self, code: str) -> None:
        self._checked_at = self._now()
        self._last_error_code = code
        self._failures += 1
        self._retry = min(_RETRY_MAX, _RETRY_BASE * 2 ** min(self._failures - 1, 8))

    def _start_attempt(self) -> _Attempt | None:
        # A timed-out/retired request cannot grow an unbounded collection of
        # helper threads. Helpers only download; they never write cache/state.
        with self._lock:
            if self._fetch_thread is not None and self._fetch_thread.is_alive():
                return None
            attempt = _Attempt()

            def download() -> None:
                try:
                    attempt.payload = self._download(attempt.cancel)
                except SeasonUpdateError as exc:
                    attempt.error = str(exc)
                except Exception:
                    attempt.error = "metadata_network_error"
                finally:
                    attempt.done.set()

            thread = threading.Thread(target=download, name="hearthstone-season-fetch", daemon=True)
            self._fetch_thread = thread
            thread.start()
            return attempt

    def _run(self, generation: int, stop: threading.Event, wake: threading.Event) -> None:
        owner = threading.current_thread()
        try:
            while not stop.is_set():
                with self._lock:
                    if not self._active(generation, stop):
                        return
                if self._seconds_until_refresh() <= 0:
                    with self._lock:
                        if not self._active(generation, stop):
                            return
                        self._force = False
                        attempt = self._start_attempt()
                        if attempt is None:
                            self._failure("metadata_fetch_in_flight")
                    if attempt is not None:
                        deadline = time.monotonic() + _TOTAL_TIMEOUT
                        while not attempt.done.wait(0.05):
                            with self._lock:
                                if not self._active(generation, stop):
                                    attempt.cancel.set()
                                    return
                            if time.monotonic() >= deadline:
                                attempt.cancel.set()
                                attempt.error = "metadata_request_timeout"
                                break
                        with self._lock:
                            if not self._active(generation, stop):
                                attempt.cancel.set()
                                return
                            if attempt.error:
                                self._failure(attempt.error)
                            else:
                                try:
                                    self._install(attempt.payload)
                                except SeasonUpdateError as exc:
                                    self._failure(str(exc))
                    wait = min(3600.0, max(0.05, self._seconds_until_refresh()))
                else:
                    wait = min(3600.0, max(0.05, self._seconds_until_refresh()))
                wake.wait(wait)
                wake.clear()
        finally:
            with self._lock:
                if self._thread is owner:
                    self._thread = None

    def _download(self, cancel: threading.Event) -> dict[str, Any]:
        request = Request(
            SEASON_METADATA_URL, method="GET",
            headers={"Accept": "application/json", "User-Agent": "NEKO-Hearthstone-Companion/season-metadata"},
        )
        deadline = time.monotonic() + _TOTAL_TIMEOUT
        try:
            with build_opener(_NoRedirects()).open(request, timeout=_SOCKET_TIMEOUT) as response:
                if response.geturl() != SEASON_METADATA_URL:
                    raise SeasonUpdateError("metadata_redirect_rejected")
                length = response.headers.get("Content-Length")
                if length and int(length) > _MAX_BYTES:
                    raise SeasonUpdateError("metadata_response_too_large")
                chunks: list[bytes] = []
                total = 0
                reader = getattr(response, "read1", response.read)
                while True:
                    if cancel.is_set() or time.monotonic() >= deadline:
                        raise SeasonUpdateError("metadata_request_timeout")
                    chunk = reader(min(64 * 1024, _MAX_BYTES + 1 - total))
                    total += len(chunk)
                    if total > _MAX_BYTES:
                        raise SeasonUpdateError("metadata_response_too_large")
                    if not chunk:
                        break
                    chunks.append(chunk)
                payload = json.loads(b"".join(chunks).decode("utf-8"))
        except HTTPError as exc:
            if 300 <= exc.code < 400:
                raise SeasonUpdateError("metadata_redirect_rejected") from exc
            raise SeasonUpdateError(f"metadata_http_{exc.code}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise SeasonUpdateError("metadata_network_error") from exc
        except (UnicodeError, ValueError, RecursionError) as exc:
            if isinstance(exc, SeasonUpdateError):
                raise
            raise SeasonUpdateError("metadata_invalid_json") from exc
        if not isinstance(payload, dict):
            raise SeasonUpdateError("metadata_invalid")
        return payload

    def _validate_candidate(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise SeasonUpdateError("metadata_invalid")
        try:
            candidate = self._clean(payload)
            resolved = resolve_battlegrounds_season(candidate, today=self._today())
        except (RecursionError, TypeError, ValueError) as exc:
            raise SeasonUpdateError("metadata_invalid") from exc
        if resolved.get("rules_current") is not True:
            reason = resolved.get("status")
            if reason not in {"stale", "not_yet_effective"}:
                reason = "invalid"
            raise SeasonUpdateError(f"metadata_{reason}")
        self._check_candidate_order(candidate)
        return candidate

    def _check_candidate_order(self, candidate: Mapping[str, Any]) -> None:
        rank = _version(candidate)
        previous = self._metadata
        if previous is not None:
            old_rank = _version(previous)
            if rank < old_rank or candidate["verified_at"] < previous["verified_at"]:
                raise SeasonUpdateError("metadata_rollback_rejected")
            if candidate["season"] == previous["season"] and candidate["key"] != previous["key"]:
                raise SeasonUpdateError("metadata_season_identity_changed")
            if rank == old_rank:
                if any(candidate[key] != previous[key] for key in ("starts_at", "patch_starts_at")):
                    raise SeasonUpdateError("metadata_release_identity_changed")
                if candidate["verified_at"] == previous["verified_at"] and candidate["valid_until"] > previous["valid_until"]:
                    raise SeasonUpdateError("metadata_unreviewed_extension")

    def _write_cache(self, metadata: Mapping[str, Any], fetched_at: float) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = {"schema_version": 1, "source": SEASON_METADATA_URL, "fetched_at": fetched_at, "metadata": metadata}
        fd, name = tempfile.mkstemp(dir=self.cache_path.parent, prefix=f".{self.cache_path.name}.", suffix=".tmp")
        staged = Path(name)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8"))
                output.flush()
                os.fsync(output.fileno())
            os.replace(staged, self.cache_path)
        finally:
            staged.unlink(missing_ok=True)

    def _install(self, payload: Any) -> None:
        candidate = self._validate_candidate(payload)
        checked_at = self._now()
        cache_error = ""
        try:
            self._write_cache(candidate, checked_at)
        except OSError:
            cache_error = "cache_write_failed"
        self._metadata = candidate
        self._origin = "maintainer_download"
        self._checked_at = self._fetched_at = checked_at
        self._failures, self._retry, self._last_error_code = 0, 0.0, ""
        if cache_error:
            self._failure(cache_error)

    def _load_cache(self) -> None:
        if not self.cache_path.exists():
            return
        try:
            if self.cache_path.is_symlink():
                raise ValueError
            with self.cache_path.open("rb") as source:
                raw = source.read(_MAX_BYTES + 1)
            if len(raw) > _MAX_BYTES:
                raise ValueError
            cache = json.loads(raw.decode("utf-8"))
            if not isinstance(cache, dict) or cache.get("schema_version") != 1 or cache.get("source") != SEASON_METADATA_URL:
                raise ValueError
            value = cache["metadata"]
            if not isinstance(value, Mapping):
                raise ValueError
            resolved = resolve_battlegrounds_season(value, today=self._today())
            if resolved.get("status") not in {"bundled_static", "stale"}:
                raise ValueError
            candidate = self._clean(value)
            self._check_candidate_order(candidate)
            self._metadata = candidate
            self._origin = "private_cache"
            fetched_at = cache.get("fetched_at")
            if type(fetched_at) in {int, float} and math.isfinite(fetched_at) and 0 <= fetched_at <= self._now():
                self._fetched_at = float(fetched_at)
                # An old review is stale even if these bytes were downloaded
                # moments ago. Do not defer the first update for a full day.
                self._checked_at = float(fetched_at) if resolved.get("rules_current") is True else 0.0
        except (OSError, UnicodeError, ValueError, KeyError, TypeError, RecursionError):
            self._last_error_code = "cache_read_invalid"


__all__ = ["SeasonMetadataUpdater", "SeasonUpdateError", "SEASON_METADATA_URL"]
