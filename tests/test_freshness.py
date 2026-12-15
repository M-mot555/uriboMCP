"""Freshness fields of ``get_source_health`` (design D12, F-4).

Every row inserted below is synthetic.  Freshness is derived from the local
``scrape_log`` only; no sync function is called.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from uribo_mcp.config import DEFAULT_FRESHNESS_HOURS, load_settings
from uribo_mcp.db import database
from uribo_mcp.errors import ConfigurationError
from uribo_mcp.legacy import webdata
from uribo_mcp.server import build_server

NOW = datetime(2026, 12, 16, 3, 0, tzinfo=UTC)

LEGACY_KEYS = {"source", "status", "new_items", "error_message", "run_at"}
FRESHNESS_KEYS = {"last_ok_at", "age_hours", "stale", "stale_after_hours", "enabled"}


def _iso(hours_ago: float) -> str:
    return (NOW - timedelta(hours=hours_ago)).isoformat()


def _seed(settings, rows: list[tuple[str, str, str, int, str | None]]) -> None:
    with database(settings.paths.db_path) as conn:
        for source, status, run_at, new_items, error in rows:
            conn.execute(
                "INSERT INTO scrape_log(source,status,new_items,error_message,run_at) "
                "VALUES (?,?,?,?,?)",
                (source, status, new_items, error, run_at),
            )
        conn.commit()


def _health(settings, **kwargs) -> list[dict]:
    with database(settings.paths.db_path, readonly=True) as conn:
        return webdata.get_source_health(conn, **kwargs)


def _by_source(entries: list[dict]) -> dict[str, dict]:
    return {entry["source"]: entry for entry in entries}


def _call_tool(settings, name: str = "get_source_health") -> dict:
    server = build_server(settings)
    response = asyncio.run(server.call_tool(name, {}))
    return response[1]


def test_last_ok_at_survives_a_later_error_row(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed(
        settings,
        [
            ("beef", "ok", _iso(12), 3, None),
            ("beef", "error", _iso(1), 0, "timeout"),
        ],
    )
    entries = _health(settings, now=NOW, enabled_sources=["beef"])
    assert len(entries) == 1
    entry = entries[0]
    assert LEGACY_KEYS | FRESHNESS_KEYS <= set(entry)
    # the newest row still drives status / run_at / error_message
    assert entry["status"] == "error"
    assert entry["run_at"] == _iso(1)
    assert entry["error_message"] == "timeout"
    # ...but freshness comes from the previous ok row
    assert entry["last_ok_at"] == _iso(12)
    assert entry["age_hours"] == 12.0
    assert entry["stale"] is True
    assert entry["stale_after_hours"] == 10.0
    assert entry["enabled"] is True


def test_never_succeeded_has_null_age_and_is_stale(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed(settings, [("venture", "error", _iso(2), 0, "HTTP 500")])
    entry = _by_source(_health(settings, now=NOW, enabled_sources=["venture"]))["venture"]
    assert entry["status"] == "error"
    assert entry["last_ok_at"] is None
    assert entry["age_hours"] is None
    assert entry["stale"] is True
    assert entry["stale_after_hours"] == 26.0


@pytest.mark.parametrize(
    ("source", "hours_ago", "threshold", "expected_stale"),
    [
        ("beef", 9, 10.0, False),
        ("beef", 10, 10.0, False),
        ("beef", 11, 10.0, True),
        ("moodle", 9, 10.0, False),
        ("moodle", 11, 10.0, True),
        ("uribo", 25, 26.0, False),
        ("uribo", 27, 26.0, True),
    ],
)
def test_threshold_boundaries(
    tmp_path: Path,
    source: str,
    hours_ago: float,
    threshold: float,
    expected_stale: bool,
) -> None:
    settings = load_settings(root=tmp_path)
    _seed(settings, [(source, "ok", _iso(hours_ago), 1, None)])
    entry = _by_source(_health(settings, now=NOW, enabled_sources=[source]))[source]
    assert entry["stale"] is expected_stale
    assert entry["stale_after_hours"] == threshold
    assert entry["age_hours"] == float(hours_ago)


def test_config_override_changes_the_threshold(tmp_path: Path) -> None:
    (tmp_path / "config.local.toml").write_text(
        "[sync.freshness_hours]\nbeef = 2\ndefault = 4\n", encoding="utf-8"
    )
    settings = load_settings(root=tmp_path)
    # overrides are merged over the D12 defaults, unlisted sources keep theirs
    assert settings.sync.freshness_hours == {
        "beef": 2.0,
        "moodle": 10.0,
        "default": 4.0,
    }
    _seed(
        settings,
        [
            ("beef", "ok", _iso(3), 1, None),
            ("moodle", "ok", _iso(3), 1, None),
            ("uribo", "ok", _iso(5), 1, None),
        ],
    )
    entries = _by_source(
        _health(
            settings,
            now=NOW,
            freshness_hours=settings.sync.freshness_hours,
            enabled_sources=["beef", "moodle", "uribo"],
        )
    )
    assert entries["beef"]["stale_after_hours"] == 2.0
    assert entries["beef"]["stale"] is True  # 3h > 2h
    assert entries["moodle"]["stale_after_hours"] == 10.0
    assert entries["moodle"]["stale"] is False  # 3h < 10h
    assert entries["uribo"]["stale_after_hours"] == 4.0
    assert entries["uribo"]["stale"] is True  # 5h > 4h


def test_defaults_are_used_without_overrides(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    assert settings.sync.freshness_hours == DEFAULT_FRESHNESS_HOURS
    assert DEFAULT_FRESHNESS_HOURS == {"beef": 10.0, "moodle": 10.0, "default": 26.0}


@pytest.mark.parametrize("value", ["0", "-1", '"6"', "true"])
def test_invalid_freshness_setting_is_rejected(tmp_path: Path, value: str) -> None:
    (tmp_path / "config.local.toml").write_text(
        f"[sync.freshness_hours]\nbeef = {value}\n", encoding="utf-8"
    )
    with pytest.raises(ConfigurationError):
        load_settings(root=tmp_path)


def test_disabled_source_is_listed_but_not_counted_as_stale(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed(
        settings,
        [
            ("beef", "ok", _iso(1), 2, None),
            ("venture", "error", _iso(2), 0, "HTTP 500"),
        ],
    )
    entries = _health(settings, now=NOW, enabled_sources=["beef", "csi"])
    by_source = _by_source(entries)

    # a disabled source with an old record stays visible, flagged enabled=false
    assert by_source["venture"]["enabled"] is False
    assert by_source["venture"]["stale"] is True
    assert by_source["venture"]["status"] == "error"

    # an enabled source without any record is listed as stale
    assert by_source["csi"]["enabled"] is True
    assert by_source["csi"]["stale"] is True
    assert by_source["csi"]["status"] is None
    assert by_source["csi"]["run_at"] is None
    assert by_source["csi"]["last_ok_at"] is None
    assert by_source["csi"]["age_hours"] is None

    assert webdata.health_summary(entries) == {
        "ok": 1,
        "error": 1,
        "total": 3,
        "stale": 1,  # csi only: beef is fresh and venture is disabled
    }


def test_enabled_sources_default_to_every_recorded_source(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed(settings, [("beef", "ok", _iso(1), 1, None), ("uribo", "ok", _iso(30), 1, None)])
    entries = _by_source(_health(settings, now=NOW))
    assert set(entries) == {"beef", "uribo"}
    assert all(entry["enabled"] is True for entry in entries.values())
    assert entries["uribo"]["stale"] is True
    assert webdata.health_summary(list(entries.values()))["stale"] == 1


def test_tool_returns_freshness_without_running_a_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = load_settings(root=tmp_path)
    # the tool uses the real clock, so the row is 12 hours before it
    run_at = (datetime.now(UTC) - timedelta(hours=12)).replace(microsecond=0).isoformat()
    _seed(settings, [("beef", "ok", run_at, 2, None)])

    calls: list[object] = []

    def forbidden(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("get_source_health must not synchronize")

    monkeypatch.setattr("uribo_mcp.sync.synchronize", forbidden)
    monkeypatch.setattr("uribo_mcp.sync.start_refresh", forbidden)

    payload = _call_tool(settings)

    assert calls == []
    beef = _by_source(payload["sources"])["beef"]
    assert LEGACY_KEYS | FRESHNESS_KEYS <= set(beef)
    assert beef["age_hours"] is not None
    assert 11.5 < beef["age_hours"] < 12.5
    assert beef["stale"] is True
    assert payload["summary"]["stale"] >= 1
    assert payload["summary"]["total"] == len(payload["sources"])
    assert set(payload) >= {"as_of_utc", "sources", "summary", "refresh_active"}


def test_refresh_active_reports_a_queued_or_running_job(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    with database(settings.paths.db_path) as conn:
        conn.execute(
            "INSERT INTO sync_jobs(id,scope,status,started_at,requested_at) "
            "VALUES ('job-done','all','done','2026-12-15T20:00:00+00:00',"
            "'2026-12-15T20:00:00+00:00')"
        )
        conn.commit()
    assert _call_tool(settings)["refresh_active"] is None

    with database(settings.paths.db_path) as conn:
        conn.execute(
            "INSERT INTO sync_jobs(id,scope,status,started_at,requested_at) "
            "VALUES ('job-run','beef','running','2026-12-15T22:00:00+00:00',"
            "'2026-12-15T22:00:00+00:00')"
        )
        conn.commit()
    assert _call_tool(settings)["refresh_active"] == {
        "job_id": "job-run",
        "scope": "beef",
        "started_at": "2026-12-15T22:00:00+00:00",
    }
