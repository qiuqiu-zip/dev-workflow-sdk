from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

import scripts.desktop_a07_active_sse_stability as probe
from scripts.desktop_a07_active_sse_stability import (
    cpu_summary,
    derived_cpu_percent,
    run_burst,
    write_event,
)


def test_cpu_delta_is_derived_from_process_cpu_time() -> None:
    samples = [
        {"phase": "active", "monotonic": 0.0, "cpu_seconds_sum": 1.0},
        {"phase": "active", "monotonic": 2.0, "cpu_seconds_sum": 1.2},
        {"phase": "idle_recovery", "monotonic": 4.0, "cpu_seconds_sum": 1.25},
    ]
    assert derived_cpu_percent(samples, "active") == pytest.approx([10.0])
    assert cpu_summary([1.0, 2.0, 3.0])["p95"] == 2.0


def test_burst_writes_6000_events_with_window_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"value": 0.0}
    monkeypatch.setattr(probe.time, "monotonic", lambda: clock["value"])
    monkeypatch.setattr(probe.time, "sleep", lambda _: clock.update(value=60.0))
    counter = {"value": 0}

    def allocate() -> int:
        counter["value"] += 1
        return counter["value"]

    result: dict[str, object] = {}
    run_burst(tmp_path, "task", "hour-1", allocate, threading.Event(), result)
    assert result["emitted"] == 6000
    rows = (tmp_path / "task" / "events" / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(rows) == 6000
    assert json.loads(rows[0])["metadata"]["burst_window"] == "hour-1"


def test_write_event_keeps_non_burst_events_out_of_burst_ledger(tmp_path: Path) -> None:
    write_event(tmp_path, "task", 1, burst=False)
    event = json.loads((tmp_path / "task" / "events" / "events.jsonl").read_text(encoding="utf-8"))
    assert event["metadata"]["burst"] is False
    assert event["metadata"]["burst_window"] == ""
