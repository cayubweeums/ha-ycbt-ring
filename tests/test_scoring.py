"""Unit tests for sleep score, averages, and recovery (no HA deps)."""

from __future__ import annotations

import importlib.util
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

_COMP_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "ycbt_ring"


def _load_scoring():
    pkg_name = "_test_ycbt_ring_scoring"
    if pkg_name not in sys.modules:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(_COMP_DIR)]
        sys.modules[pkg_name] = pkg
    full = f"{pkg_name}.scoring"
    if full in sys.modules:
        return sys.modules[full]
    spec = importlib.util.spec_from_file_location(full, _COMP_DIR / "scoring.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[full] = mod
    spec.loader.exec_module(mod)
    return mod


scoring = _load_scoring()
ZONE = timezone(timedelta(hours=-6))


def _session(start: datetime, hours: float, stages: list[tuple[str, int]]) -> dict:
    end = start + timedelta(hours=hours)
    segs = []
    t = start
    for stage, minutes in stages:
        segs.append(
            {
                "stage": stage,
                "start": t.isoformat(),
                "duration_sec": minutes * 60,
            }
        )
        t += timedelta(minutes=minutes)
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "in_progress_flag": False,
        "segment_count": len(segs),
        "segments": segs,
    }


def test_short_efficient_night_scores_below_full_night() -> None:
    start = datetime(2026, 12, 19, 21, 58, tzinfo=ZONE)
    short = scoring.night_from_session(
        _session(start, 1.49, [("DEEP", 13), ("LIGHT", 61), ("REM", 10)])
    )
    full = scoring.night_from_session(
        _session(
            datetime(2026, 12, 13, 20, 42, tzinfo=ZONE),
            8.5,
            [("DEEP", 148), ("LIGHT", 278), ("REM", 65), ("AWAKE", 2)],
        )
    )
    assert short and full
    short_score = scoring.sleep_score(short)["sleep_score"]
    full_score = scoring.sleep_score(full)["sleep_score"]
    assert short["efficiency_pct"] >= 85
    assert short_score < 55
    assert full_score > short_score
    assert full_score >= 70


def test_waso_and_efficiency_follow_nsf_bands() -> None:
    assert scoring.efficiency_score(90) >= 88
    assert scoring.efficiency_score(70) < 55
    assert scoring.waso_score(15) == 100
    assert scoring.waso_score(45) < 60
    assert scoring.duration_score(8.0) == 100
    assert scoring.duration_score(4.1) < 45


def test_overnight_rhr_uses_lowest_rolling_window() -> None:
    start = datetime(2026, 12, 14, 2, 0, tzinfo=timezone.utc)
    samples = []
    for i, bpm in enumerate([70, 62, 54, 52, 53, 58, 80]):
        samples.append(
            {
                "t": (start + timedelta(minutes=10 * i)).isoformat(),
                "value": bpm,
                "valid": True,
            }
        )
    night = {
        "start": start.isoformat(),
        "end": (start + timedelta(hours=2)).isoformat(),
    }
    attached = scoring.attach_overnight_vitals(night, heart_samples=samples)
    assert attached["overnight_rhr"] is not None
    assert attached["overnight_rhr"] <= 55


def test_recovery_calibrates_until_seven_valid_nights() -> None:
    nights = []
    start = datetime(2026, 12, 1, 22, 0, tzinfo=ZONE)
    for i in range(3):
        night = scoring.night_from_session(
            _session(start + timedelta(days=i), 8.0, [("DEEP", 90), ("LIGHT", 300), ("REM", 90)])
        )
        night["overnight_rhr"] = 55
        night["overnight_hrv"] = 40
        nights.append(night)
    out = scoring.recovery_score(nights[-1], nights[:-1], sleep_score_value=88)
    assert out["recovery_calibrating"] is True
    assert out["recovery_score"] == 88


def test_recovery_penalizes_elevated_rhr_after_baseline() -> None:
    prior = []
    start = datetime(2026, 11, 1, 22, 0, tzinfo=ZONE)
    for i in range(10):
        night = scoring.night_from_session(
            _session(start + timedelta(days=i), 8.0, [("DEEP", 90), ("LIGHT", 300), ("REM", 90)])
        )
        night["overnight_rhr"] = 54 + (i % 2)
        night["overnight_hrv"] = 40
        prior.append(night)
    tonight = scoring.night_from_session(
        _session(start + timedelta(days=10), 8.0, [("DEEP", 90), ("LIGHT", 300), ("REM", 90)])
    )
    tonight["overnight_rhr"] = 62
    tonight["overnight_hrv"] = 28
    good = dict(tonight)
    good["overnight_rhr"] = 54
    good["overnight_hrv"] = 42
    bad = scoring.recovery_score(tonight, prior, sleep_score_value=90)
    ok = scoring.recovery_score(good, prior, sleep_score_value=90)
    assert bad["recovery_calibrating"] is False
    assert ok["recovery_score"] > bad["recovery_score"]
    assert bad["recovery_score"] <= 54


def test_score_nights_builds_seven_day_average() -> None:
    sessions = []
    start = datetime(2026, 12, 1, 22, 0, tzinfo=ZONE)
    hours = [8.0, 7.5, 6.0, 8.2, 7.0, 5.5, 8.1]
    for i, h in enumerate(hours):
        sessions.append(
            _session(start + timedelta(days=i), h, [("DEEP", 80), ("LIGHT", 280), ("REM", 80)])
        )
    out = scoring.score_nights(sessions)
    assert out["sleep_avg_7d"] == round(sum(hours) / 7, 2)
    assert out["sleep_score"] is not None
    assert out["score_extra"]["nights_used"] == 7
