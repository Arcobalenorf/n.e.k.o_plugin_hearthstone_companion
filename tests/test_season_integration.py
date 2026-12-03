from __future__ import annotations

import asyncio
import json
import threading
import time
import types
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from hearthstone_companion_under_test import season as season_module
from hearthstone_companion_under_test.config import CompanionConfig
from hearthstone_companion_under_test.models import BattlegroundsCardSnapshot, GameEvent, GameSnapshot, RuntimeStatus
from hearthstone_companion_under_test.season import load_current_battlegrounds_season
from hearthstone_companion_under_test.stats import BattlegroundsStats
from test_sdk_entry import _load_sdk_entry, _make_lifecycle_test_plugin, _recruit_snapshot

pytestmark = pytest.mark.usefixtures("bundled_s14")


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        current = date(2026, 11, 30)

        @classmethod
        def now(cls, _tz=None):
            return datetime.combine(cls.current, datetime.min.time(), tzinfo=timezone.utc)

    monkeypatch.setattr(season_module, "datetime", Clock)
    return Clock


def _load_entry(monkeypatch, clock):
    entry = _load_sdk_entry(monkeypatch)
    # spec_from_file_location treats the SDK entry as a package, so its season
    # module is distinct from the normal package imported by the unit tests.
    monkeypatch.setitem(entry.resolve_battlegrounds_season.__globals__, "datetime", clock)
    return entry


def _recording_plugin():
    submissions = []
    warnings = []

    def submit(value, **_kwargs):
        submissions.append(value)
        return True

    plugin = types.SimpleNamespace(
        cfg=CompanionConfig(llm_data_consent=False),
        _season=load_current_battlegrounds_season(today=date(2026, 11, 30)),
        _stats=BattlegroundsStats(),
        _stats_loaded=True,
        _stats_store_error_code="",
        _stats_submission_lock=threading.RLock(),
        _store_writer=types.SimpleNamespace(submit=submit),
        _confirm_stats_recovery=lambda _generation: None,
        logger=types.SimpleNamespace(warning=lambda *args: warnings.append(args)),
    )
    return plugin, submissions, warnings


def _result_event():
    return GameEvent(
        "battlegrounds_game_ended", 10, "ended", 100.0,
        {"placement": 3, "variant": "solo", "hero_card_id": "BG_TEST_HERO"},
    )


def test_midnight_expiry_stops_writing_to_previous_season(monkeypatch, clock):
    entry = _load_entry(monkeypatch, clock)
    plugin, submissions, warnings = _recording_plugin()
    entry.HearthstoneCompanionPlugin._record_battlegrounds_result(plugin, _result_event(), GameSnapshot())
    assert len(submissions) == 1
    clock.current = date(2026, 12, 1)
    entry.HearthstoneCompanionPlugin._record_battlegrounds_result(plugin, _result_event(), GameSnapshot())
    assert len(submissions) == 1
    assert plugin._stats.to_public_dict()["seasons"]["S14-36.2"]["solo"]["games"] == 1
    assert warnings


def test_local_aggregate_recording_still_works_with_model_sharing_disabled(monkeypatch, clock):
    entry = _load_entry(monkeypatch, clock)
    plugin, submissions, _warnings = _recording_plugin()
    assert plugin.cfg.llm_data_consent is False
    entry.HearthstoneCompanionPlugin._record_battlegrounds_result(plugin, _result_event(), GameSnapshot())
    assert len(submissions) == 1
    serialized = str(submissions[0])
    assert "BG_TEST_HERO" in serialized
    assert "Power.log" not in serialized


def test_configuration_transition_does_not_record_or_touch_catalog(monkeypatch, clock):
    entry = _load_entry(monkeypatch, clock)
    plugin, submissions, _warnings = _recording_plugin()
    plugin._settings_transition = True

    def unexpected_status():
        pytest.fail("configuration transition must stop before catalog lookup")

    plugin._catalog = types.SimpleNamespace(status=unexpected_status)
    entry.HearthstoneCompanionPlugin._record_battlegrounds_result(plugin, _result_event(), GameSnapshot())
    assert submissions == []


def test_unverified_catalog_announcement_does_not_change_statistics_identity(monkeypatch, clock):
    entry = _load_entry(monkeypatch, clock)
    plugin, submissions, _warnings = _recording_plugin()
    plugin._catalog = types.SimpleNamespace(status=lambda: {
        "dataset": {"patch_verified": False, "patch": "unknown", "latest_patch_notes": "37.2"},
    })
    entry.HearthstoneCompanionPlugin._record_battlegrounds_result(plugin, _result_event(), GameSnapshot())
    assert len(submissions) == 1
    assert "S14-36.2" in plugin._stats.to_public_dict()["seasons"]


def test_verified_catalog_season_mismatch_prevents_wrong_season_recording(monkeypatch, clock):
    entry = _load_entry(monkeypatch, clock)
    plugin, submissions, _warnings = _recording_plugin()
    plugin._catalog = types.SimpleNamespace(status=lambda: {
        "dataset": {"patch_verified": True, "patch": "37.2", "season": "Season 15"},
    })
    entry.HearthstoneCompanionPlugin._record_battlegrounds_result(plugin, _result_event(), GameSnapshot())
    assert submissions == []
    assert plugin._stats.to_public_dict()["seasons"] == {}


def test_no_consent_query_does_not_read_season_or_catalog(monkeypatch, clock):
    entry = _load_entry(monkeypatch, clock)
    plugin = types.SimpleNamespace(cfg=CompanionConfig(llm_data_consent=False))
    result = asyncio.run(entry.HearthstoneCompanionPlugin.hearthstone_battlegrounds_advice(
        plugin, topic="season_meta",
    ))
    assert result["available"] is False
    assert result["reason"] == "llm_data_sharing_not_authorized"
    assert "season_rules" not in result


def test_dashboard_uses_same_catalog_binding_as_queries(monkeypatch, clock):
    entry = _load_entry(monkeypatch, clock)
    catalog = {"dataset": {"patch_verified": True, "patch": "37.2", "season": "Season 15"}}
    snapshot, status = GameSnapshot(), RuntimeStatus()
    plugin = types.SimpleNamespace(
        cfg=CompanionConfig(),
        _season=load_current_battlegrounds_season(today=date(2026, 11, 30)),
        _stats=BattlegroundsStats(),
        _stats_store_error_code="",
        _store_writer=types.SimpleNamespace(last_error_code=lambda: ""),
        _ensure_monitor=lambda: types.SimpleNamespace(capture=lambda: (snapshot, status, 1)),
        _diagnostic_health=lambda *_args, **_kwargs: {},
        _overlay=types.SimpleNamespace(status=lambda: {}),
        _catalog_status=lambda: catalog,
    )
    dashboard = entry.HearthstoneCompanionPlugin._dashboard_state(plugin)
    assert dashboard["battlegrounds_season"]["status"] == "season_mismatch"
    assert dashboard["battlegrounds_season"]["stats_available"] is False
    assert dashboard["battlegrounds_season"]["mechanics"] == []


@pytest.mark.parametrize("dataset,reason", [
    ({"patch_verified": False, "stale": False}, "card_catalog_patch_unverified"),
    ({"patch_verified": True, "stale": True}, "card_catalog_stale"),
])
def test_unverified_rules_do_not_disable_observed_cost_facts(monkeypatch, clock, dataset, reason):
    entry = _load_entry(monkeypatch, clock)
    now = time.time()
    snapshot = GameSnapshot(
        mode="battlegrounds", phase="recruit", game_number=2,
        battlegrounds=_recruit_snapshot(
            round=3, observed_at=now, gold=7, upgrade_cost=6,
            shop=(BattlegroundsCardSnapshot(
                card_id="BG_TEST_MINION", name="Test Minion", card_type="MINION",
                current_cost=3, position=1, premium=False,
            ),),
        ),
    )
    facts = {
        "available": True,
        "dataset": dataset,
        "observed_card_facts": {"BG_TEST_MINION": {"name": "Test Minion", "rules_text": "Reference"}},
    }
    plugin = types.SimpleNamespace(
        cfg=CompanionConfig(llm_data_consent=True),
        _season=load_current_battlegrounds_season(today=date(2026, 11, 30)),
        _stats=BattlegroundsStats(),
        _catalog=types.SimpleNamespace(status=lambda: facts, facts_for=lambda _value: facts),
        _ensure_monitor=lambda: types.SimpleNamespace(
            snapshot=lambda: snapshot,
            status=lambda: types.SimpleNamespace(
                monitor_running=True, source_state="watching", last_line_at=now, last_state_at=now,
            ),
        ),
    )
    result = asyncio.run(entry.HearthstoneCompanionPlugin.hearthstone_battlegrounds_advice(plugin))
    for capability in ("purchase_affordability", "upgrade_affordability"):
        assert result["capabilities"][capability]["available"] is True
        assert reason not in result["capabilities"][capability]["missing_evidence"]
    for capability in ("shop_card_priority_advice", "specific_purchase_advice", "refresh_advice"):
        assert result["capabilities"][capability]["available"] is False
        assert reason in result["capabilities"][capability]["missing_evidence"]
    assert result["current_public_state"]["gold"] == 7
    assert result["current_public_state"]["shop"][0]["current_cost"] == 3


def test_live_season_queries_follow_shared_updater_without_network(monkeypatch, clock):
    entry = _load_entry(monkeypatch, clock)
    old = load_current_battlegrounds_season(today=date(2026, 11, 30))
    reviewed = dict(old)
    # Hypothetical verified future metadata; this is not a live-release claim.
    reviewed.update(
        key="S15-37.2", season=15, patch="37.2", starts_at="2026-11-30",
        patch_starts_at="2026-11-30", verified_at="2026-11-30", valid_until="2026-12-08",
    )
    current = [old]
    reads = []

    def snapshot():
        reads.append("local_snapshot")
        return current[0]

    plugin = types.SimpleNamespace(_season=None, _season_updater=types.SimpleNamespace(snapshot=snapshot))
    assert entry.HearthstoneCompanionPlugin._current_season(plugin)["patch"] == "37.0.3"
    current[0] = entry.resolve_battlegrounds_season(reviewed)
    assert entry.HearthstoneCompanionPlugin._current_season(plugin)["patch"] == "37.2"
    # The same accessor is passed to the catalog; no query triggers refresh I/O.
    assert entry.HearthstoneCompanionPlugin._season_metadata_snapshot(plugin)["season"] == 15
    plugin._season = old
    assert entry.HearthstoneCompanionPlugin._current_season(plugin)["patch"] == "37.0.3"
    assert reads == ["local_snapshot"] * 3


def test_season_worker_shares_startup_configuration_and_shutdown(monkeypatch, clock):
    entry = _load_entry(monkeypatch, clock)

    async def load_stats():
        return None

    plugin, _workers, _calls = _make_lifecycle_test_plugin(entry, load_stats=load_stats)
    events = []

    class Updater:
        def configure(self, **kwargs):
            events.append(("configure", kwargs))

        def start(self):
            events.append(("start", None))
            return False

        def stop(self, **kwargs):
            events.append(("stop", kwargs))
            return True

    plugin._season_updater = Updater()

    async def exercise():
        started = await plugin.startup()
        assert started["status"] == "ready"
        assert started["season_metadata_started"] is False
        stopped = await plugin.shutdown()
        assert stopped["status"] == "stopped"
        assert stopped["season_metadata_stopped"] is True

    asyncio.run(exercise())
    assert [event for event, _ in events] == ["configure", "start", "stop"]
    assert events[0][1] == {
        "network_enabled": False, "refresh_hours": plugin.cfg.card_catalog_refresh_hours,
    }


def test_season_configuration_failure_does_not_skip_other_workers(monkeypatch, clock):
    entry = _load_entry(monkeypatch, clock)

    async def load_stats():
        return None

    plugin, _workers, calls = _make_lifecycle_test_plugin(entry, load_stats=load_stats)

    def failed_configure(**_kwargs):
        raise RuntimeError("not included in outward error")

    plugin._season_updater = types.SimpleNamespace(configure=failed_configure)
    with pytest.raises(RuntimeError, match="season_metadata:RuntimeError"):
        plugin._configure_startup_runtime(plugin.cfg, expected_config_revision=0)
    assert "season_metadata:RuntimeError" in plugin._config_runtime_error_codes
    assert "catalog.configure" in calls
    assert "overlay.configure" in calls


def test_runtime_configuration_reuses_catalog_network_setting_for_season_worker(monkeypatch, clock):
    entry = _load_entry(monkeypatch, clock)

    async def load_stats():
        return None

    plugin, _workers, calls = _make_lifecycle_test_plugin(entry, load_stats=load_stats)
    settings = []
    plugin._overlay.status = lambda: {"running": False}
    plugin._season_updater = types.SimpleNamespace(configure=lambda **kwargs: settings.append(kwargs))
    updated = CompanionConfig(card_catalog_network_enabled=True, card_catalog_refresh_hours=12.0)
    errors, restored = asyncio.run(plugin._apply_runtime_config_best_effort(
        plugin.cfg, updated, restore_required=False,
    ))
    assert errors == []
    assert restored is True
    assert settings == [{"network_enabled": True, "refresh_hours": 12.0}]
    assert "catalog.configure" in calls
    assert "overlay.configure" in calls


def test_live_metadata_records_new_season_without_rewriting_s14(monkeypatch, clock, tmp_path):
    from hearthstone_companion_under_test.season_update import SeasonMetadataUpdater

    entry = _load_entry(monkeypatch, clock)
    plugin, submissions, _warnings = _recording_plugin()
    recorder = entry.HearthstoneCompanionPlugin._record_battlegrounds_result
    recorder(plugin, _result_event(), GameSnapshot())
    old_stats = plugin._stats.to_public_dict()["seasons"]["S14-36.2"]

    source = Path(__file__).resolve().parents[1] / "data" / "battlegrounds-season.json"
    candidate = json.loads(source.read_text(encoding="utf-8"))
    clock.current = date.fromisoformat(candidate["verified_at"])
    recorder(plugin, _result_event(), GameSnapshot())
    assert len(submissions) == 1

    updater = SeasonMetadataUpdater(
        tmp_path / "season.json",
        network_enabled=False,
        now=lambda: datetime.combine(clock.current, datetime.min.time(), tzinfo=timezone.utc).timestamp(),
    )
    with updater._lock:
        updater._install(candidate)
    plugin._season = updater.snapshot()
    assert plugin._season["stats_available"] is True
    assert plugin._season["key"] != "S14-36.2"

    recorder(plugin, _result_event(), GameSnapshot())
    seasons = plugin._stats.to_public_dict()["seasons"]
    assert len(submissions) == 2
    assert seasons["S14-36.2"] == old_stats
    assert seasons[candidate["key"]]["solo"]["games"] == 1
