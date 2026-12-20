"""Sleep score, historic averages, and overnight recovery from ring history.

Sleep continuity uses NSF quality bands (efficiency, WASO, awakenings) and
adult duration targets. Stage weights stay light: wearables classify stages
poorly versus polysomnography. Recovery uses personal rolling median+MAD,
ln(HRV index), and an SWC dead-zone. Skin temperature is not on this ring.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from statistics import median
from typing import Any

ADULT_SLEEP_MIN_H = 7.0
ADULT_SLEEP_MAX_H = 9.0
BASELINE_MIN_NIGHTS = 7
BASELINE_MAX_NIGHTS = 60
VALID_NIGHT_MIN_H = 3.0
SWC = 0.5
RHR_FLOOR = 2.0
LN_HRV_FLOOR = 0.05


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not value or not isinstance(value, str) or value.startswith("0 "):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _clamp(value: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, value))


def _mad(values: list[float], center: float) -> float:
    if not values:
        return 0.0
    return float(median([abs(v - center) for v in values]))


def _lerp(x: float, x0: float, x1: float, y0: float, y1: float) -> float:
    if x1 == x0:
        return y0
    t = (x - x0) / (x1 - x0)
    return y0 + t * (y1 - y0)


def stage_minutes(segments: list[dict[str, Any]] | None) -> dict[str, int]:
    keys = {
        "DEEP": "deep_minutes",
        "LIGHT": "light_minutes",
        "REM": "rem_minutes",
        "AWAKE": "awake_minutes",
    }
    out = {"deep_minutes": 0, "light_minutes": 0, "rem_minutes": 0, "awake_minutes": 0}
    for seg in segments or []:
        key = keys.get(seg.get("stage"))
        if key:
            out[key] += int(seg.get("duration_sec") or 0) // 60
    return out


def awakenings_over_5min(segments: list[dict[str, Any]] | None) -> int:
    return sum(
        1
        for seg in segments or []
        if seg.get("stage") == "AWAKE" and int(seg.get("duration_sec") or 0) > 300
    )


def night_from_session(session: dict[str, Any]) -> dict[str, Any] | None:
    """Compact one completed SLEEP session into scoring fields."""
    if session.get("in_progress_flag"):
        return None
    start = _parse_ts(session.get("start"))
    end = _parse_ts(session.get("end"))
    if start is None or end is None or end <= start:
        return None
    segs = session.get("segments") or []
    stages = stage_minutes(segs)
    duration_h = (end - start).total_seconds() / 3600.0
    tst_min = stages["deep_minutes"] + stages["light_minutes"] + stages["rem_minutes"]
    tib_min = duration_h * 60.0
    efficiency = (100.0 * tst_min / tib_min) if tib_min else None
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "duration_hours": round(duration_h, 2),
        "deep_minutes": stages["deep_minutes"],
        "light_minutes": stages["light_minutes"],
        "rem_minutes": stages["rem_minutes"],
        "awake_minutes": stages["awake_minutes"],
        "tst_minutes": tst_min,
        "efficiency_pct": None if efficiency is None else round(efficiency, 1),
        "awakenings": awakenings_over_5min(segs),
        "segment_count": session.get("segment_count", len(segs)),
        "overnight_rhr": None,
        "overnight_hrv": None,
        "hr_nadir_remaining_h": None,
        "sleep_score": None,
    }


def _in_window(ts: datetime, start: datetime, end: datetime) -> bool:
    if ts.tzinfo is None and start.tzinfo is not None:
        ts = ts.replace(tzinfo=start.tzinfo)
    elif ts.tzinfo is not None and start.tzinfo is None:
        start = start.replace(tzinfo=ts.tzinfo)
        end = end.replace(tzinfo=ts.tzinfo)
    return start <= ts <= end


def samples_in_window(
    samples: list[dict[str, Any]] | None,
    start: datetime,
    end: datetime,
    *,
    value_key: str,
    valid_key: str | None = "valid",
) -> list[tuple[datetime, float]]:
    out: list[tuple[datetime, float]] = []
    for row in samples or []:
        ts = _parse_ts(row.get("t"))
        if ts is None or not _in_window(ts, start, end):
            continue
        if valid_key and row.get(valid_key) is False:
            continue
        raw = row.get(value_key)
        if raw is None:
            continue
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        out.append((ts, val))
    out.sort(key=lambda item: item[0])
    return out


def overnight_rhr(points: list[tuple[datetime, float]]) -> float | None:
    """Lowest 30-min rolling average; fall back to overnight median."""
    if not points:
        return None
    best: float | None = None
    for i, (t0, _) in enumerate(points):
        window = [v for t, v in points[i:] if (t - t0) <= timedelta(minutes=30)]
        if len(window) >= 2:
            avg = sum(window) / len(window)
            best = avg if best is None else min(best, avg)
    if best is None:
        best = float(median([v for _, v in points]))
    return round(best, 1)


def overnight_hrv(points: list[tuple[datetime, float]]) -> float | None:
    if not points:
        return None
    return round(float(median([v for _, v in points])), 1)


def hr_nadir_remaining_h(points: list[tuple[datetime, float]], end: datetime) -> float | None:
    """Hours of sleep left after HR first sits within 3 bpm of the nightly min."""
    if len(points) < 3:
        return None
    night_min = min(v for _, v in points)
    nadir_at = None
    for ts, val in points:
        if val <= night_min + 3.0:
            nadir_at = ts
            break
    if nadir_at is None:
        return None
    end_cmp = end if end.tzinfo or nadir_at.tzinfo is None else end.replace(tzinfo=nadir_at.tzinfo)
    hours = (end_cmp - nadir_at).total_seconds() / 3600.0
    return round(max(0.0, hours), 2)


def attach_overnight_vitals(
    night: dict[str, Any],
    *,
    heart_samples: list[dict[str, Any]] | None = None,
    body_samples: list[dict[str, Any]] | None = None,
    all_samples: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    start = _parse_ts(night.get("start"))
    end = _parse_ts(night.get("end"))
    if start is None or end is None:
        return night
    heart = samples_in_window(heart_samples, start, end, value_key="value")
    if not heart:
        heart = samples_in_window(
            all_samples, start, end, value_key="hr", valid_key=None
        )
        heart = [(t, v) for t, v in heart if 30 <= v <= 220]
    body = samples_in_window(body_samples, start, end, value_key="hrv")
    if not body:
        body = samples_in_window(
            all_samples, start, end, value_key="hrv", valid_key=None
        )
        body = [(t, v) for t, v in body if 1 <= v <= 250]
    night = dict(night)
    night["overnight_rhr"] = overnight_rhr(heart)
    night["overnight_hrv"] = overnight_hrv(body)
    night["hr_nadir_remaining_h"] = hr_nadir_remaining_h(heart, end)
    return night


def duration_score(hours: float) -> float:
    if ADULT_SLEEP_MIN_H <= hours <= ADULT_SLEEP_MAX_H:
        return 100.0
    if 6.0 <= hours < ADULT_SLEEP_MIN_H:
        return _lerp(hours, 6.0, 7.0, 70.0, 100.0)
    if 5.0 <= hours < 6.0:
        return _lerp(hours, 5.0, 6.0, 45.0, 70.0)
    if hours < 5.0:
        return _clamp(_lerp(hours, 0.0, 5.0, 5.0, 45.0))
    if hours <= 10.0:
        return _lerp(hours, 9.0, 10.0, 100.0, 85.0)
    return _clamp(_lerp(hours, 10.0, 12.0, 85.0, 60.0))


def efficiency_score(pct: float | None) -> float | None:
    if pct is None:
        return None
    if pct >= 95.0:
        return 100.0
    if pct >= 85.0:
        return _lerp(pct, 85.0, 95.0, 88.0, 100.0)
    if pct >= 75.0:
        return _lerp(pct, 75.0, 85.0, 55.0, 88.0)
    return _clamp(_lerp(pct, 50.0, 75.0, 15.0, 55.0))


def waso_score(minutes: float) -> float:
    if minutes <= 20.0:
        return 100.0
    if minutes <= 40.0:
        return _lerp(minutes, 20.0, 40.0, 100.0, 60.0)
    if minutes <= 50.0:
        return _lerp(minutes, 40.0, 50.0, 60.0, 40.0)
    return _clamp(_lerp(minutes, 50.0, 90.0, 40.0, 15.0))


def awakenings_score(count: int) -> float:
    if count <= 1:
        return 100.0
    if count <= 3:
        return 70.0
    return 35.0


def stage_score(night: dict[str, Any]) -> float | None:
    tst = float(night.get("tst_minutes") or 0)
    if tst <= 0:
        return None
    rem_pct = 100.0 * float(night.get("rem_minutes") or 0) / tst
    deep_pct = 100.0 * float(night.get("deep_minutes") or 0) / tst

    def band(pct: float, good_lo: float, good_hi: float, bad_lo: float, bad_hi: float) -> float:
        if good_lo <= pct <= good_hi:
            return 100.0
        if pct < good_lo:
            return _clamp(_lerp(pct, bad_lo, good_lo, 40.0, 100.0))
        return _clamp(_lerp(pct, good_hi, bad_hi, 100.0, 40.0))

    rem = band(rem_pct, 21.0, 30.0, 10.0, 41.0)
    deep = band(deep_pct, 16.0, 20.0, 5.0, 35.0)
    return round((rem + deep) / 2.0, 1)


def timing_score(night: dict[str, Any], prior: list[dict[str, Any]]) -> float | None:
    start = _parse_ts(night.get("start"))
    if start is None or len(prior) < 3:
        return None
    minutes = []
    for row in prior[-7:]:
        ts = _parse_ts(row.get("start"))
        if ts is None:
            continue
        local = ts
        minutes.append(local.hour * 60 + local.minute)
    if len(minutes) < 3:
        return None
    # Bedtimes after midnight wrap: treat 00:00-12:00 as +24h.
    adj = [m + 1440 if m < 12 * 60 else m for m in minutes]
    center = float(median(adj))
    tonight = start.hour * 60 + start.minute
    if tonight < 12 * 60:
        tonight += 1440
    delta = abs(tonight - center)
    if delta <= 60:
        return 100.0
    if delta <= 90:
        return 80.0
    if delta <= 120:
        return 60.0
    return 40.0


def sleep_score(night: dict[str, Any], prior: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    prior = prior or []
    parts: dict[str, float] = {
        "duration": duration_score(float(night.get("duration_hours") or 0)),
    }
    # Duration dominates: this ring often reports short, high-efficiency nights.
    weights = {"duration": 0.55, "efficiency": 0.12, "waso": 0.12, "awakenings": 0.08, "stages": 0.08, "timing": 0.05}
    eff = efficiency_score(night.get("efficiency_pct"))
    if eff is not None:
        parts["efficiency"] = eff
    parts["waso"] = waso_score(float(night.get("awake_minutes") or 0))
    parts["awakenings"] = awakenings_score(int(night.get("awakenings") or 0))
    stages = stage_score(night)
    if stages is not None:
        parts["stages"] = stages
    timing = timing_score(night, prior)
    if timing is not None:
        parts["timing"] = timing
    total_w = sum(weights[k] for k in parts)
    score = sum(parts[k] * weights[k] for k in parts) / total_w
    return {
        "sleep_score": int(round(_clamp(score))),
        "sleep_score_parts": {k: int(round(v)) for k, v in parts.items()},
    }


def _baseline(values: list[float], floor: float) -> tuple[float, float] | None:
    if len(values) < BASELINE_MIN_NIGHTS:
        return None
    window = values[-BASELINE_MAX_NIGHTS:]
    center = float(median(window))
    scale = max(1.4826 * _mad(window, center), floor)
    return center, scale


def _z_eff(z: float) -> float:
    if z == 0:
        return 0.0
    return math.copysign(max(0.0, abs(z) - SWC), z)


def logistic_score(z_eff: float) -> float:
    return 100.0 / (1.0 + math.exp(-(1.386 + 1.19 * z_eff)))


def nadir_score(hours: float | None) -> float | None:
    if hours is None:
        return None
    if hours >= 5.5:
        return 100.0
    return _clamp(_lerp(hours, 0.0, 5.5, 40.0, 100.0))


def recovery_score(
    night: dict[str, Any],
    prior: list[dict[str, Any]],
    *,
    sleep_score_value: int | None = None,
) -> dict[str, Any]:
    valid_prior = [
        row
        for row in prior
        if float(row.get("duration_hours") or 0) >= VALID_NIGHT_MIN_H
        and not row.get("exclude_from_baseline")
    ]
    rhr_hist = [float(row["overnight_rhr"]) for row in valid_prior if row.get("overnight_rhr") is not None]
    hrv_hist = [
        math.log(float(row["overnight_hrv"]))
        for row in valid_prior
        if row.get("overnight_hrv") not in (None, 0)
    ]
    parts: dict[str, float] = {}
    calibrating = True
    rhr = night.get("overnight_rhr")
    hrv = night.get("overnight_hrv")
    rhr_base = _baseline(rhr_hist, RHR_FLOOR)
    hrv_base = _baseline(hrv_hist, LN_HRV_FLOOR)
    if rhr is not None and rhr_base is not None:
        z = -((float(rhr) - rhr_base[0]) / rhr_base[1])
        parts["rhr"] = logistic_score(_z_eff(z))
        calibrating = False
    recent_hrv = [
        math.log(float(row["overnight_hrv"]))
        for row in (valid_prior + [night])[-7:]
        if row.get("overnight_hrv") not in (None, 0)
    ]
    if hrv not in (None, 0) and hrv_base is not None and recent_hrv:
        z_tonight = (math.log(float(hrv)) - hrv_base[0]) / hrv_base[1]
        z_week = ((sum(recent_hrv) / len(recent_hrv)) - hrv_base[0]) / hrv_base[1]
        z = 0.4 * z_tonight + 0.6 * z_week
        parts["hrv"] = logistic_score(_z_eff(z))
        calibrating = False
    nadir = nadir_score(night.get("hr_nadir_remaining_h"))
    if nadir is not None and not calibrating:
        parts["nadir"] = nadir
    if sleep_score_value is not None:
        parts["sleep"] = float(sleep_score_value)

    if calibrating:
        # Not enough personal nights yet: publish sleep-backed recovery only.
        score = float(sleep_score_value) if sleep_score_value is not None else None
        return {
            "recovery_score": None if score is None else int(round(score)),
            "recovery_calibrating": True,
            "recovery_baseline_nights": max(len(rhr_hist), len(hrv_hist)),
            "recovery_parts": {k: int(round(v)) for k, v in parts.items()},
        }

    weights = {"hrv": 0.40, "rhr": 0.30, "sleep": 0.20, "nadir": 0.10}
    total_w = sum(weights[k] for k in parts)
    total = sum(parts[k] * weights[k] for k in parts) / total_w
    phys = [parts[k] for k in ("hrv", "rhr") if k in parts]
    if phys and min(phys) < 40:
        total = min(total, min(phys) + 30.0)
    if (
        rhr is not None
        and rhr_base is not None
        and float(rhr) >= rhr_base[0] + 4.0
    ):
        total = min(total, 54.0)
    return {
        "recovery_score": int(round(_clamp(total))),
        "recovery_calibrating": False,
        "recovery_baseline_nights": max(len(rhr_hist), len(hrv_hist)),
        "recovery_parts": {k: int(round(v)) for k, v in parts.items()},
    }


def rolling_mean(values: list[float], n: int) -> float | None:
    window = [v for v in values if v is not None][-n:]
    if not window:
        return None
    return round(sum(window) / len(window), 2)


def merge_nights(
    journal: list[dict[str, Any]],
    fresh: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    by_end = {row.get("end"): dict(row) for row in journal if row.get("end")}
    for row in fresh:
        end = row.get("end")
        if not end:
            continue
        prev = by_end.get(end) or {}
        merged = dict(prev)
        merged.update({k: v for k, v in row.items() if v is not None or k not in prev})
        by_end[end] = merged
    nights = sorted(by_end.values(), key=lambda row: row.get("end") or "")
    return nights[-BASELINE_MAX_NIGHTS:]


def score_nights(
    sessions: list[dict[str, Any]],
    *,
    journal: list[dict[str, Any]] | None = None,
    heart_samples: list[dict[str, Any]] | None = None,
    body_samples: list[dict[str, Any]] | None = None,
    all_samples: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    fresh: list[dict[str, Any]] = []
    for session in sessions or []:
        night = night_from_session(session)
        if night is None:
            continue
        fresh.append(
            attach_overnight_vitals(
                night,
                heart_samples=heart_samples,
                body_samples=body_samples,
                all_samples=all_samples,
            )
        )
    nights = merge_nights(journal or [], fresh)
    if not nights:
        return {"nights": [], "score_extra": {}}
    scored: list[dict[str, Any]] = []
    for i, night in enumerate(nights):
        prior = scored[:i]
        sleep = sleep_score(night, prior)
        rec = recovery_score(night, prior, sleep_score_value=sleep["sleep_score"])
        row = dict(night)
        row.update(sleep)
        row.update(rec)
        scored.append(row)
    last = scored[-1]
    durations = [float(row["duration_hours"]) for row in scored if row.get("duration_hours") is not None]
    scores = [float(row["sleep_score"]) for row in scored if row.get("sleep_score") is not None]
    rhrs = [float(row["overnight_rhr"]) for row in scored if row.get("overnight_rhr") is not None]
    hrvs = [float(row["overnight_hrv"]) for row in scored if row.get("overnight_hrv") is not None]
    extra = {
        "efficiency_pct": last.get("efficiency_pct"),
        "tst_hours": round(float(last.get("tst_minutes") or 0) / 60.0, 2),
        "waso_minutes": last.get("awake_minutes"),
        "awakenings": last.get("awakenings"),
        "deep_pct": None,
        "rem_pct": None,
        "parts": last.get("sleep_score_parts"),
        "avg_7d": rolling_mean(durations, 7),
        "avg_14d": rolling_mean(durations, 14),
        "score_avg_7d": rolling_mean(scores, 7),
        "nights_used": len(scored),
    }
    tst = float(last.get("tst_minutes") or 0)
    if tst:
        extra["deep_pct"] = round(100.0 * float(last.get("deep_minutes") or 0) / tst, 1)
        extra["rem_pct"] = round(100.0 * float(last.get("rem_minutes") or 0) / tst, 1)
    return {
        "nights": scored,
        "sleep_score": last.get("sleep_score"),
        "recovery_score": last.get("recovery_score"),
        "sleep_avg_7d": rolling_mean(durations, 7),
        "sleep_avg_14d": rolling_mean(durations, 14),
        "overnight_rhr": last.get("overnight_rhr"),
        "overnight_hrv": last.get("overnight_hrv"),
        "rhr_avg_7d": rolling_mean(rhrs, 7),
        "hrv_avg_7d": rolling_mean(hrvs, 7),
        "score_extra": extra,
        "recovery_extra": {
            "calibrating": last.get("recovery_calibrating"),
            "baseline_nights": last.get("recovery_baseline_nights"),
            "parts": last.get("recovery_parts"),
            "overnight_rhr": last.get("overnight_rhr"),
            "overnight_hrv": last.get("overnight_hrv"),
            "hr_nadir_remaining_h": last.get("hr_nadir_remaining_h"),
            "rhr_avg_7d": rolling_mean(rhrs, 7),
            "hrv_avg_7d": rolling_mean(hrvs, 7),
        },
    }
