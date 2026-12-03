from __future__ import annotations

import copy
import io
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest
from hearthstone_companion_under_test import season as season_module
from hearthstone_companion_under_test import season_update as updates
from hearthstone_companion_under_test.season import SeasonSnapshot, resolve_battlegrounds_season
from hearthstone_companion_under_test.season_update import SeasonMetadataUpdater, SeasonUpdateError

pytestmark = pytest.mark.usefixtures("bundled_s14")


def _timestamp(day: str) -> float:
    return datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp()


def _reviewed(**changes):
    value = json.loads(season_module._DATA_PATH.read_text(encoding="utf-8"))
    value.update(verified_at="2026-11-26", valid_until="2026-12-10")
    value.update(changes)
    return value


def _service(tmp_path, *, day="2026-11-26", network_enabled=True, **options):
    return SeasonMetadataUpdater(
        tmp_path / "season.json", network_enabled=network_enabled,
        now=lambda: _timestamp(day), **options,
    )


def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    assert predicate()


def _cache(path: Path, metadata, *, fetched_at=None, source=None):
    path.write_text(json.dumps({
        "schema_version": 1,
        "source": source or updates.SEASON_METADATA_URL,
        "fetched_at": fetched_at or _timestamp("2026-11-26"),
        "metadata": metadata,
    }), encoding="utf-8")


def test_background_update_persists_reviewed_json_and_copies_snapshots(tmp_path, monkeypatch):
    service = _service(tmp_path)
    reviewed = _reviewed()
    reviewed["ignored_remote_field"] = "not model context or cache"
    reviewed["mechanics"][0]["ignored_remote_field"] = {"nested": "not trusted schema"}
    monkeypatch.setattr(service, "_download", lambda _cancel: reviewed)
    try:
        assert service.start() is True
        assert service.start() is False
        _wait_for(lambda: service.status()["fetched_at"] > 0)
        snapshot = service.snapshot()
        assert isinstance(snapshot, SeasonSnapshot)
        assert snapshot["rules_current"] is True
        assert snapshot["verified_at"] == "2026-11-26"
        assert "ignored_remote_field" not in snapshot
        assert "ignored_remote_field" not in snapshot["mechanics"][0]
        snapshot["mechanics"][0]["summary"] = "client mutation"
        assert service.snapshot()["mechanics"][0]["summary"] != "client mutation"
        cached = json.loads(service.cache_path.read_text(encoding="utf-8"))
        assert cached["source"] == updates.SEASON_METADATA_URL
        assert cached["metadata"]["verified_at"] == "2026-11-26"
        assert "_reviewed" not in json.dumps(snapshot)
        if os.name != "nt":
            assert service.cache_path.stat().st_mode & 0o077 == 0
    finally:
        assert service.stop()


@pytest.mark.parametrize("changes,reason", [
    ({"verified_at": "2026-11-27"}, "metadata_not_yet_effective"),
    ({"valid_until": "2026-11-26"}, "metadata_invalid"),
    ({"verified_at": "2026-11-24"}, "metadata_rollback_rejected"),
    ({"patch": "37.0.2"}, "metadata_rollback_rejected"),
    ({"key": "S14-37.0"}, "metadata_season_identity_changed"),
    ({"patch_starts_at": "2026-11-18"}, "metadata_release_identity_changed"),
    ({"source_urls": []}, "metadata_invalid"),
])
def test_rejected_download_keeps_current_snapshot_and_existing_cache(tmp_path, monkeypatch, changes, reason):
    service = _service(tmp_path)
    baseline = _reviewed()
    with service._lock:
        service._install(baseline)
    old_cache = service.cache_path.read_bytes()
    candidate = copy.deepcopy(baseline)
    candidate.update(changes)
    monkeypatch.setattr(service, "_download", lambda _cancel: candidate)
    try:
        service.start()
        service.request_refresh()
        _wait_for(lambda: service.status()["last_error_code"] == reason)
        assert service.snapshot()["patch"] == baseline["patch"]
        assert service.snapshot()["verified_at"] == baseline["verified_at"]
        assert service.cache_path.read_bytes() == old_cache
        assert service._seconds_until_refresh() == updates._RETRY_BASE
    finally:
        service.stop()


def test_download_does_not_renew_review_or_allow_unreviewed_expiry_extension(tmp_path):
    service = _service(tmp_path)
    baseline = _reviewed(verified_at="2026-11-25", valid_until="2026-12-01")
    with service._lock:
        service._install(baseline)
        with pytest.raises(SeasonUpdateError, match="metadata_unreviewed_extension"):
            service._install({**baseline, "valid_until": "2026-12-08"})
        service._install({**baseline, "verified_at": "2026-11-26", "valid_until": "2026-12-08"})
    assert service.snapshot()["verified_at"] == "2026-11-26"
    assert service.snapshot()["valid_until"] == "2026-12-08"


def test_snapshot_rechecks_expiry_without_network_or_replacing_download_timestamp(tmp_path):
    clock = [_timestamp("2026-11-26")]
    service = SeasonMetadataUpdater(tmp_path / "season.json", network_enabled=False, now=lambda: clock[0])
    with service._lock:
        service._install(_reviewed(valid_until="2026-12-01"))
    fresh = service.snapshot()
    clock[0] = _timestamp("2026-12-01")
    stale = service.snapshot()
    assert stale["status"] == "stale"
    assert stale["mechanics"] == []
    assert stale["stats_available"] is False
    assert fresh["rules_current"] is True
    assert service.status()["fetched_at"] == _timestamp("2026-11-26")
    assert resolve_battlegrounds_season(stale, today=datetime(2026, 11, 26).date())["rules_current"] is True


@pytest.mark.parametrize("changes", [
    {"verified_at": "2026-11-24"},
    {"verified_at": "2026-11-25", "valid_until": "2026-12-08"},
    {"key": "S14-37.0"},
    {"patch_starts_at": "2026-11-18"},
    {"patch": "37.0.2"},
])
def test_cache_cannot_regress_bundled_review_or_extend_it_without_new_review(tmp_path, changes):
    original = json.loads(season_module._DATA_PATH.read_text(encoding="utf-8"))
    candidate = copy.deepcopy(original)
    candidate.update(changes)
    _cache(tmp_path / "season.json", candidate)
    service = _service(tmp_path)
    assert service.status()["last_error_code"] == "cache_read_invalid"
    assert service.status()["metadata_source"] == "bundled"
    assert service.snapshot()["verified_at"] == original["verified_at"]


def test_stale_cache_is_preserved_but_recent_fetch_does_not_defer_first_check(tmp_path):
    metadata = _reviewed(valid_until="2026-12-01")
    _cache(tmp_path / "season.json", metadata, fetched_at=_timestamp("2026-12-02"))
    service = _service(tmp_path, day="2026-12-02")
    assert service.status()["metadata_source"] == "private_cache"
    assert service.snapshot()["status"] == "stale"
    assert service.status()["fetched_at"] == _timestamp("2026-12-02")
    assert service._seconds_until_refresh() == 0


def test_offline_loads_current_cache_without_network_start(tmp_path, monkeypatch):
    _cache(tmp_path / "season.json", _reviewed())
    service = _service(tmp_path, network_enabled=False)
    monkeypatch.setattr(service, "_download", lambda _cancel: pytest.fail("network disabled"))
    assert service.start() is False
    assert service.snapshot()["rules_current"] is True
    assert service.status()["metadata_source"] == "private_cache"
    assert service.stop()


@pytest.mark.parametrize("content", [b"{invalid", b"[" * 2000 + b"]" * 2000, b"x" * (1024 * 1024 + 1)],
                         ids=["malformed", "deep", "oversize"])
def test_corrupt_or_deep_cache_does_not_crash_construction(tmp_path, content):
    (tmp_path / "season.json").write_bytes(content)
    service = _service(tmp_path)
    assert service.status()["last_error_code"] == "cache_read_invalid"
    assert service.status()["metadata_source"] == "bundled"


def test_cache_from_another_source_is_not_used(tmp_path):
    _cache(tmp_path / "season.json", _reviewed(), source="https://example.invalid/season.json")
    assert _service(tmp_path).status()["last_error_code"] == "cache_read_invalid"


@pytest.mark.parametrize("action", ["stop", "disable"])
def test_stopped_or_disabled_generation_never_commits_late_download(tmp_path, monkeypatch, action):
    service = _service(tmp_path)
    entered, release = threading.Event(), threading.Event()
    original = service.snapshot()

    def blocked_download(_cancel):
        entered.set()
        release.wait(2)
        return _reviewed()

    monkeypatch.setattr(service, "_download", blocked_download)
    try:
        service.start()
        assert entered.wait(1)
        if action == "stop":
            assert service.stop()
        else:
            service.configure(network_enabled=False, refresh_hours=24)
        release.set()
        service._fetch_thread.join(1)
        assert not service.is_running()
        assert not service.cache_path.exists()
        assert service.snapshot() == original
    finally:
        release.set()
        service.stop()


def test_network_failure_retries_with_backoff_and_keeps_last_review(tmp_path, monkeypatch):
    clock = [_timestamp("2026-11-26")]
    service = SeasonMetadataUpdater(tmp_path / "season.json", now=lambda: clock[0])
    calls = []

    def download(_cancel):
        calls.append(1)
        if len(calls) == 1:
            raise SeasonUpdateError("metadata_network_error")
        return _reviewed()

    monkeypatch.setattr(service, "_download", download)
    try:
        service.start()
        _wait_for(lambda: service.status()["last_error_code"] == "metadata_network_error")
        assert service._seconds_until_refresh() == 60
        assert len(calls) == 1
        clock[0] += 60
        service.configure(network_enabled=True, refresh_hours=24)
        _wait_for(lambda: service.status()["fetched_at"] > 0)
        assert len(calls) == 2
        assert service.status()["last_error_code"] == ""
    finally:
        service.stop()


def test_atomic_cache_failure_preserves_old_file_but_current_review_remains_usable(tmp_path, monkeypatch):
    service = _service(tmp_path)
    original = b"previous cache bytes"
    service.cache_path.write_bytes(original)
    monkeypatch.setattr(updates.os, "replace", lambda *_: (_ for _ in ()).throw(PermissionError()))
    with service._lock:
        service._install(_reviewed())
    assert service.snapshot()["rules_current"] is True
    assert service.status()["last_error_code"] == "cache_write_failed"
    assert service.cache_path.read_bytes() == original
    assert not list(tmp_path.glob("*.tmp"))


class _Response(io.BytesIO):
    def __init__(self, content, *, url=None, headers=None):
        super().__init__(content)
        self.headers = headers or {}
        self.url = url or updates.SEASON_METADATA_URL

    def geturl(self):
        return self.url


def test_download_uses_exact_fixed_source_and_bounded_timeout(tmp_path, monkeypatch):
    service = _service(tmp_path)
    requests = []

    def open_request(request, *, timeout):
        requests.append((request.full_url, request.get_method(), timeout))
        return _Response(json.dumps(_reviewed()).encode())

    monkeypatch.setattr(updates, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    assert service._download(threading.Event())["verified_at"] == "2026-11-26"
    assert requests == [(updates.SEASON_METADATA_URL, "GET", updates._SOCKET_TIMEOUT)]


@pytest.mark.parametrize("content,url,headers,reason", [
    (b"x" * (1024 * 1024 + 1), None, {}, "metadata_response_too_large"),
    (b"{}", None, {"Content-Length": str(1024 * 1024 + 1)}, "metadata_response_too_large"),
    (b"{}", "https://example.invalid/redirect", {}, "metadata_redirect_rejected"),
    (b"{invalid", None, {}, "metadata_invalid_json"),
    (b"[" * 2000 + b"]" * 2000, None, {}, "metadata_invalid_json"),
    (b"[]", None, {}, "metadata_invalid"),
], ids=["oversize", "content-length", "redirect", "malformed", "deep", "non-object"])
def test_bounded_download_rejects_oversize_redirected_or_bad_json(tmp_path, monkeypatch, content, url, headers, reason):
    service = _service(tmp_path)
    monkeypatch.setattr(updates, "build_opener", lambda *_: SimpleNamespace(
        open=lambda *_args, **_kwargs: _Response(content, url=url, headers=headers),
    ))
    with pytest.raises(SeasonUpdateError, match=f"^{reason}$"):
        service._download(threading.Event())


def test_redirect_handler_never_follows_redirect_to_another_host():
    handler = updates._NoRedirects()
    assert handler.redirect_request(None, None, 302, "", {}, "https://example.invalid/") is None


def test_http_redirect_response_is_a_stable_error(tmp_path, monkeypatch):
    service = _service(tmp_path)

    def redirect(*_args, **_kwargs):
        raise HTTPError(updates.SEASON_METADATA_URL, 302, "", {}, None)

    monkeypatch.setattr(updates, "build_opener", lambda *_: SimpleNamespace(open=redirect))
    with pytest.raises(SeasonUpdateError, match="^metadata_redirect_rejected$"):
        service._download(threading.Event())


def test_remote_legacy_json_cannot_be_promoted_by_download_time(tmp_path):
    service = _service(tmp_path, day="2026-12-01")
    old_schema = {"season": 14, "patch": "36.2.2", "verified_at": "2026-08-19"}
    with pytest.raises(SeasonUpdateError, match="^metadata_invalid$"):
        service._validate_candidate(old_schema)
    assert service.snapshot()["rules_current"] is False


def test_refresh_interval_uses_same_bounds_as_card_catalog(tmp_path):
    service = _service(tmp_path, refresh_hours=0)
    assert service.status()["refresh_hours"] == 6
    service.configure(network_enabled=False, refresh_hours=1000)
    assert service.status()["refresh_hours"] == 168
    with pytest.raises(ValueError):
        service.configure(network_enabled=False, refresh_hours=float("nan"))
