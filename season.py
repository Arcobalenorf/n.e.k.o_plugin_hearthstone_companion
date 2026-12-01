from __future__ import annotations

import copy
import json
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

_DATA_PATH = Path(__file__).with_name("data") / "battlegrounds-season.json"
_MAX_VERIFICATION_AGE_DAYS = 14


class SeasonSnapshot(dict[str, Any]):
    """Public metadata with review inputs kept out of JSON/model context."""

    def __init__(self, public: dict[str, Any], reviewed: Mapping[str, Any]) -> None:
        super().__init__(public)
        self._reviewed = copy.deepcopy(dict(reviewed))


def _official_source(value: Any) -> bool:
    if not isinstance(value, str) or len(value) > 500:
        return False
    try:
        parsed = urlsplit(value)
        return bool(
            parsed.scheme == "https"
            and not parsed.username
            and not parsed.password
            and parsed.port in {None, 443}
            and (
                (parsed.hostname == "hearthstone.blizzard.com" and "/news/" in parsed.path)
                or (
                    parsed.hostname == "us.forums.blizzard.com"
                    and parsed.path.startswith("/en/hearthstone/t/")
                )
            )
        )
    except ValueError:
        return False


def _fallback(reason: str = "unavailable") -> dict[str, Any]:
    return {
        "key": "local-unversioned",
        "season": None,
        "patch": "unknown",
        "name": "Unknown",
        "verified_at": "",
        "valid_until": "",
        "source_url": "",
        "patch_source_url": "",
        "source_urls": [],
        "mechanics": [],
        "status": reason,
        "rules_current": False,
        "stats_available": False,
        "is_win_rate_data": False,
    }


def resolve_battlegrounds_season(
    value: Mapping[str, Any],
    *,
    today: date | None = None,
    catalog_patch: str = "",
    catalog_season: str = "",
) -> dict[str, Any]:
    """Recheck the reviewed snapshot before use, even in a long-lived process.

    Dates are UTC calendar dates; valid_until is an exclusive deadline.
    A catalog can invalidate reviewed rules; it cannot promote future rules.
    Unknown season statistics must not be saved under the previous season.
    """
    if isinstance(value, SeasonSnapshot):
        value = value._reviewed
    if not isinstance(value, Mapping):
        return _fallback("invalid_metadata")
    current_date = today or datetime.now(timezone.utc).date()
    try:
        starts_at = date.fromisoformat(value["starts_at"])
        patch_starts_at = date.fromisoformat(value["patch_starts_at"])
        verified_at = date.fromisoformat(value["verified_at"])
        valid_until = date.fromisoformat(value["valid_until"])
    except (KeyError, TypeError, ValueError):
        return _fallback("invalid_metadata")
    season, key, patch, name = (value.get(field) for field in ("season", "key", "patch", "name"))
    sources, mechanics = value.get("source_urls"), value.get("mechanics")
    if (
        type(season) is not int
        or not 1 <= season <= 1000
        or not isinstance(key, str)
        or re.fullmatch(rf"S{season}-\d+\.\d+", key) is None
        or not isinstance(patch, str)
        or re.fullmatch(r"\d+\.\d+(?:\.\d+)?", patch) is None
        or not isinstance(name, str)
        or not 1 <= len(name) <= 120
        or not starts_at <= patch_starts_at <= verified_at < valid_until
        or not isinstance(sources, list)
        or not 1 <= len(sources) <= 8
        or not all(_official_source(source) for source in sources)
        or not _official_source(value.get("source_url"))
        or not _official_source(value.get("patch_source_url"))
        or value.get("source_url") not in sources
        or value.get("patch_source_url") not in sources
        or not isinstance(mechanics, list)
        or not 1 <= len(mechanics) <= 20
        or any(
            not isinstance(item, dict)
            or any(not isinstance(item.get(field), str) or not item[field] for field in ("id", "title", "summary"))
            or len(item["id"]) > 64
            or len(item["title"]) > 120
            or len(item["summary"]) > 800
            or item.get("source_url") not in sources
            for item in mechanics
        )
    ):
        return _fallback("invalid_metadata")
    allowed = {
        "key", "season", "patch", "name", "starts_at", "patch_starts_at",
        "verified_at", "valid_until", "source_url", "patch_source_url", "source_urls", "mechanics",
    }
    public = {field: copy.deepcopy(item) for field, item in value.items() if field in allowed}
    public.update(status="bundled_static", rules_current=True, stats_available=True, is_win_rate_data=False)
    reason = ""
    if current_date < patch_starts_at or current_date < verified_at:
        reason = "not_yet_effective"
    elif current_date >= valid_until or (current_date - verified_at).days > _MAX_VERIFICATION_AGE_DAYS:
        reason = "stale"
    elif catalog_season and catalog_season not in {str(season), f"Season {season}"}:
        reason = "season_mismatch"
    elif catalog_patch and catalog_patch != patch:
        reason = "patch_mismatch"
    if reason:
        public.update(status=reason, rules_current=False, mechanics=[])
        if reason != "patch_mismatch":
            public.update(key="local-unversioned", season=None, stats_available=False)
    return SeasonSnapshot(public, value)


def load_current_battlegrounds_season(*, today: date | None = None) -> dict[str, Any]:
    try:
        value = json.loads(_DATA_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return _fallback()
    return resolve_battlegrounds_season(value, today=today)


__all__ = ["SeasonSnapshot", "load_current_battlegrounds_season", "resolve_battlegrounds_season"]
