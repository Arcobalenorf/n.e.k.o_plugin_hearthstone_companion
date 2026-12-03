from __future__ import annotations

import copy
import json
from datetime import date

import pytest
from hearthstone_companion_under_test import season as season_module
from hearthstone_companion_under_test.season import (
    load_current_battlegrounds_season,
    resolve_battlegrounds_season,
)

pytestmark = pytest.mark.usefixtures("bundled_s14")


_REVIEW_DATE = date(2026, 11, 26)


def _reviewed_metadata():
    return json.loads(season_module._DATA_PATH.read_text(encoding="utf-8"))


def test_bundled_battlegrounds_season_is_versioned_and_not_win_rate_data() -> None:
    season = load_current_battlegrounds_season(today=_REVIEW_DATE)

    assert season["key"] == "S14-36.2"
    assert season["season"] == 14
    assert season["patch"] == "37.0.3"
    assert season["status"] == "bundled_static"
    assert season["is_win_rate_data"] is False
    assert season["source_url"].startswith("https://hearthstone.blizzard.com/")
    assert season["patch_source_url"].endswith("/3703-hotfix-patch/168317")
    assert len(season["source_urls"]) == 4
    assert len(season["mechanics"]) >= 5
    assert season["rules_current"] is True
    assert season["stats_available"] is True
    assert "next_season_announcement" not in season


@pytest.mark.parametrize("today", [date(2026, 12, 1), date(2027, 1, 1)])
def test_review_expiry_removes_old_rules_and_season_statistics_identity(today) -> None:
    season = load_current_battlegrounds_season(today=today)
    assert season["status"] == "stale"
    assert season["rules_current"] is False
    assert season["stats_available"] is False
    assert season["mechanics"] == []
    assert season["season"] is None
    assert season["key"] == "local-unversioned"


def test_rechecking_a_long_running_process_expires_its_cached_season() -> None:
    cached = load_current_battlegrounds_season(today=_REVIEW_DATE)
    result = resolve_battlegrounds_season(cached, today=date(2026, 12, 1))
    again = resolve_battlegrounds_season(result, today=date(2026, 12, 1))
    assert result["status"] == again["status"] == "stale"
    assert result["stats_available"] is False
    assert cached["status"] == "bundled_static"
    assert "_reviewed" not in json.dumps(result)
    assert "Dark Gifts" not in json.dumps(result["mechanics"])


def test_catalog_mismatch_can_recover_without_losing_reviewed_rules() -> None:
    cached = load_current_battlegrounds_season(today=_REVIEW_DATE)
    mismatched = resolve_battlegrounds_season(cached, today=_REVIEW_DATE, catalog_patch="37.0.4")
    restored = resolve_battlegrounds_season(mismatched, today=_REVIEW_DATE, catalog_patch="37.0.3")
    assert mismatched["status"] == "patch_mismatch"
    assert restored["status"] == "bundled_static"
    assert restored["mechanics"] == cached["mechanics"]


def test_future_review_is_not_current() -> None:
    result = load_current_battlegrounds_season(today=date(2026, 11, 24))
    assert result["status"] == "not_yet_effective"
    assert result["mechanics"] == []
    assert result["stats_available"] is False


def test_review_utc_date_is_already_effective_during_next_day_in_china() -> None:
    result = load_current_battlegrounds_season(today=date(2026, 11, 25))
    assert result["status"] == "bundled_static"
    assert result["rules_current"] is True


def test_review_age_bounds_metadata_with_an_incorrectly_distant_expiry() -> None:
    metadata = _reviewed_metadata()
    metadata["valid_until"] = "2027-12-01"
    result = resolve_battlegrounds_season(metadata, today=date(2026, 12, 11))
    assert result["status"] == "stale"
    assert result["mechanics"] == []


def test_new_patch_in_same_season_disables_rules_but_keeps_statistics_identity() -> None:
    result = resolve_battlegrounds_season(
        _reviewed_metadata(), today=_REVIEW_DATE,
        catalog_patch="37.0.4", catalog_season="Season 14",
    )
    assert result["status"] == "patch_mismatch"
    assert result["mechanics"] == []
    assert result["rules_current"] is False
    assert result["key"] == "S14-36.2"
    assert result["stats_available"] is True


def test_new_catalog_season_never_records_games_under_old_season() -> None:
    result = resolve_battlegrounds_season(
        _reviewed_metadata(), today=_REVIEW_DATE,
        catalog_patch="37.2", catalog_season="Season 15",
    )
    assert result["status"] == "season_mismatch"
    assert result["mechanics"] == []
    assert result["stats_available"] is False
    assert result["season"] is None


@pytest.mark.parametrize("field,value", [
    ("verified_at", "not-a-date"),
    ("valid_until", "2026-11-20"),
    ("season", True),
    ("key", "S15-37.2"),
    ("patch", "next"),
    ("source_url", "https://hearthstone.blizzard.com.attacker.example/news/1"),
    ("patch_source_url", "https://us.forums.blizzard.com@attacker.example/en/hearthstone/t/1"),
    ("source_urls", []),
    ("mechanics", [{"id": "bad", "title": "bad", "summary": "unattributed"}]),
])
def test_malformed_or_unattributed_metadata_fails_closed(field, value) -> None:
    metadata = _reviewed_metadata()
    metadata[field] = value
    result = resolve_battlegrounds_season(metadata, today=_REVIEW_DATE)
    assert result["status"] == "invalid_metadata"
    assert result["mechanics"] == []
    assert result["stats_available"] is False


def test_resolver_does_not_mutate_reviewed_metadata() -> None:
    metadata = _reviewed_metadata()
    original = copy.deepcopy(metadata)
    resolve_battlegrounds_season(metadata, today=date(2026, 12, 1))
    assert metadata == original


def test_missing_file_degrades_without_throwing(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(season_module, "_DATA_PATH", tmp_path / "missing.json")
    result = load_current_battlegrounds_season(today=_REVIEW_DATE)
    assert result["status"] == "unavailable"
    assert result["stats_available"] is False
