"""TK5/YCBT ring protocol — pure functions, no BLE dependency.

Ported 1:1 from orbit-health (Apache-2.0): CRC + frame encoding from
ring-ycbt/Crc16.kt and Frame.kt, record layouts from HistoryDecoders.kt /
Decoders.kt, RingTime.kt. probe.py and the HA tk5_dump custom component both
import from here — do not duplicate this logic elsewhere.

Safety rules (inherited, never relaxed):
- frame() refuses 0x054x history-delete frames. Read-only sync only.
- setUserInfo is NOT sent (profile stays as-is on the ring).
"""
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

SERVICE = "be940000-7333-be46-b7ae-689e71722bd5"
CMD_CHAR = "be940001-7333-be46-b7ae-689e71722bd5"   # write; replies also indicate here
DATA_CHAR = "be940003-7333-be46-b7ae-689e71722bd5"  # indications (live values, history blocks)
NAME_PREFIX = "TK5"
FEE7 = "0000fee7-0000-1000-8000-00805f9b34fb"
ZONE = ZoneInfo("America/Chicago")
EPOCH_2000 = 946684800  # RingTime.kt: ring timestamps are seconds since 2000-01-01, local wall clock
# Orbit DailySteps.CarryOver: totals stamped within 15m after local midnight belong to yesterday.
STEPS_CARRYOVER = timedelta(minutes=15)

# HistoryType from Commands.kt: requestSub only (deleteSub unused — read-only).
HISTORY_TYPES = {
    "SPORT": 0x02, "SLEEP": 0x04, "HEART": 0x06, "BLOOD": 0x08,
    "ALL": 0x09, "SPO2": 0x1A, "BODY": 0x33,
}
HISTORY_GROUP = 0x05
END_SUB = 0x80          # HistoryAssembler.kt
NO_DATA_MAX_PAYLOAD = 9  # HistoryAssembler.kt
COMMAND_TIMEOUT = 5.0    # YcbtDriver.kt commandTimeout
ATTEMPTS = 2             # YcbtDriver.kt repeat block
MEASURE_TYPES = {"HEART_RATE": 0, "BLOOD_PRESSURE": 1, "SPO2": 2, "HRV": 10, "STRESS": 12}
LIVE_FRAMES = {"HEART_RATE": 0x0601, "SPO2": 0x0602, "BLOOD_PRESSURE": 0x0603, "HRV": 0x0603, "STRESS": 0x0610}
MEASURE_TYPICAL_S = {"HEART_RATE": 30, "SPO2": 45, "HRV": 75, "STRESS": 60, "BLOOD_PRESSURE": 50}
MEASURE_GRACE_S = 30  # YcbtDriver.kt measureGrace
DEVICE_LOG = 0x0208  # GetDeviceLog — FatFS USERLOG journal (live FSM + optional CFW S:N)
DEVICE_LOG_WAIT_S = 6.0   # initial wait for first 0x0208 frame
DEVICE_LOG_IDLE_S = 3.0   # idle timeout once frames are streaming
DEVICE_LOG_MAX_S = 30.0   # hard cap; full 128-line weak-BLE journals take ~10-17s
# Live stage enum (2..6): shared by CFW USERLOG "S:%u" and stock FSM transitions.
SLEEP_STAGE_NAMES = {2: "light", 3: "deep", 4: "rem", 5: "awake", 6: "end"}
_CFW_STAGE_RE = re.compile(r"(?:^|[^A-Za-z0-9])S:([2-6])(?:[^0-9]|$)")
_FSM_STAGE_CODES = {"LIGHT": 2, "DEEP": 3, "REM": 4, "WAKE": 5, "AWAKE": 5, "END": 6}
_FSM_STAGE_RE = re.compile(
    r"\b(?:START|LIGHT|DEEP|REM|AWAKE|END|ASLEEP)\s*->\s*(LIGHT|DEEP|REM|AWAKE|WAKE|END)\b"
)


def crc16(data: bytes, seed: int = 0xFFFF) -> int:
    """Verbatim port of Crc16.kt."""
    s = seed
    for b in data:
        s = ((s << 8) & 0xFF00) | ((s >> 8) & 0xFF)
        s ^= b
        s ^= (s & 0xFF) >> 4
        s ^= (s << 12) & 0xFFFF
        s ^= ((s & 0xFF) << 5) & 0xFFFF
    return s & 0xFFFF


def frame(ftype: int, payload: bytes = b"") -> bytes:
    """Verbatim Frame.encode(): [type>>8, type&0xFF, len&0xFF, len>>8, payload..., crc&0xFF, crc>>8]."""
    assert not (0x40 <= (ftype & 0xFF) <= 0x4F and (ftype >> 8) == 0x05), "refusing: 0x054x frames delete ring history"
    n = len(payload) + 6
    head = bytes([ftype >> 8, ftype & 0xFF, n & 0xFF, n >> 8]) + payload
    c = crc16(head)
    return head + bytes([c & 0xFF, c >> 8])


def decode_frame(b: bytes):
    """Verbatim FrameDecoder.decode(): returns (type, payload) or None."""
    if len(b) < 6:
        return None
    declared = b[2] | (b[3] << 8)
    if declared != len(b):
        return None
    crc = b[-2] | (b[-1] << 8)
    if crc16(b[:-2]) != crc:
        return None
    ftype = (b[0] << 8) | b[1]
    return ftype, b[4:-2]


def device_log_payload_text(payload: bytes) -> str:
    """ASCII from one GetDeviceLog body (skip short ACK; strip leading type byte)."""
    if len(payload) <= 2:
        return ""
    body = payload[1:] if payload[0] in (0x02, 0xFF) else payload
    return "".join(chr(b) if 32 <= b < 127 else "\n" for b in body)


def extract_device_log_lines(payloads: list[bytes]) -> list[str]:
    """Flatten 0x0208 reply bodies into stripped journal lines."""
    text = "\n".join(device_log_payload_text(p) for p in payloads)
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


def is_device_log_final_payload(payload: bytes) -> bool:
    """True when the USERLOG stream marks the final record (leading 0xFF)."""
    return bool(payload) and payload[0] == 0xFF


def sleep_stage_from_device_log(lines: list[str] | str) -> dict[str, Any]:
    """Parse latest live sleep stage from USERLOG (CFW S:2..S:6 or stock FSM)."""
    if isinstance(lines, str):
        line_list = [ln.strip() for ln in lines.splitlines() if ln.strip()]
    else:
        line_list = list(lines)

    last_code: int | None = None
    last_line: str | None = None
    last_source: str | None = None
    s_count = 0
    fsm_count = 0

    for ln in line_list:
        if "Reset source:" in ln:
            # Reboot clears live RAM FSM state; do not carry pre-reset stages forward.
            last_code = None
            last_line = None
            last_source = None
            continue
        m_cfw = _CFW_STAGE_RE.search(ln)
        if m_cfw:
            s_count += 1
            last_code = int(m_cfw.group(1))
            last_line = ln
            last_source = "cfw"
            continue
        m_fsm = _FSM_STAGE_RE.search(ln)
        if m_fsm:
            fsm_count += 1
            last_code = _FSM_STAGE_CODES[m_fsm.group(1)]
            last_line = ln
            last_source = "fsm"

    return {
        "sleep_stage": SLEEP_STAGE_NAMES[last_code] if last_code is not None else None,
        "sleep_stage_code": last_code,
        "debug_device_log_stage_line": last_line,
        "debug_device_log_stage_source": last_source,
        "debug_device_log_s_count": s_count,
        "debug_device_log_fsm_count": fsm_count,
    }


def ring_instant(raw: int) -> datetime | None:
    """RingTime.kt: seconds since 2000-01-01 local wall clock -> aware datetime in ZONE."""
    if raw == 0:
        return None
    naive = datetime.fromtimestamp(EPOCH_2000 + raw, tz=timezone.utc).replace(tzinfo=None)
    return naive.replace(tzinfo=ZONE)


def ring_time(raw: int) -> str:
    """RingTime.kt: seconds since 2000-01-01 local wall clock -> ISO string."""
    dt = ring_instant(raw)
    return "0 (unset/placeholder)" if dt is None else dt.isoformat()


def daily_steps(
    *,
    all_totals: list[tuple[datetime, int]],
    sport_buckets: list[tuple[datetime, int]],
    now: datetime | None = None,
) -> int:
    """Orbit DailySteps.of: max(sum of today's SPORT buckets, max ALL STEPS_DAY_TOTAL for local day)."""
    now = (now or datetime.now(ZONE))
    now = now.replace(tzinfo=ZONE) if now.tzinfo is None else now.astimezone(ZONE)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    totals = [
        v for t, v in all_totals
        if (day_start + STEPS_CARRYOVER) <= t.astimezone(ZONE) < (day_end + STEPS_CARRYOVER)
    ]
    buckets = [v for t, v in sport_buckets if day_start <= t.astimezone(ZONE) < day_end]
    return max(sum(buckets), max(totals) if totals else 0)


def valid_hr(v): return 30 <= v <= 220          # Decoders.kt Validity
def valid_spo2(v): return 70 <= v <= 100
def valid_bp(s, d): return 70 <= s <= 230 and 40 <= d <= 150 and s > d
def valid_hrv(v): return 1 <= v <= 250


def decode_history(name: str, data: bytes):
    """Best-effort record decode (HistoryDecoders.kt). Raw hex is always logged regardless; this adds meaning."""
    out = {}
    try:
        if name == "SLEEP":
            # 20-byte header (len u16@2, start u32@4, end u32@8) + 8-byte segments (stage@0, ts u32@1, dur u24@5)
            sessions = []
            o = 0
            while o < len(data):
                if o + 20 > len(data):
                    out["trailing_bytes"] = len(data) - o
                    break
                ln = data[o + 2] | (data[o + 3] << 8)
                if ln < 20 or o + ln > len(data):
                    out["malformed_at"] = o
                    break
                start_raw = int.from_bytes(data[o + 4:o + 8], "little")
                end_raw = int.from_bytes(data[o + 8:o + 12], "little")
                segs = []
                for i in range((ln - 20) // 8):
                    s = o + 20 + i * 8
                    stage = {241: "DEEP", 242: "LIGHT", 243: "REM", 244: "AWAKE"}.get(data[s])
                    if stage is None:
                        continue
                    ts = int.from_bytes(data[s + 1:s + 5], "little")
                    dur = data[s + 5] | (data[s + 6] << 8) | (data[s + 7] << 16)
                    segs.append({"stage": stage, "start": ring_time(ts), "duration_sec": dur})
                # KEY EXPERIMENT FIELD: end_raw==0 or end<=start would mean an in-progress record exists on-ring
                sessions.append({
                    "start": ring_time(start_raw),
                    "end": ring_time(end_raw),
                    "start_raw": start_raw,
                    "end_raw": end_raw,
                    "in_progress_flag": (end_raw <= start_raw),
                    "segment_count": len(segs),
                    "segments": segs,
                })
                o += ln
            out["sleep_sessions"] = sessions
        elif name in ("HEART", "SPO2"):
            # 6-byte records: ts u32@0, value u8@5
            recs = []
            for o in range(0, len(data) - 5, 6):
                ts = int.from_bytes(data[o:o + 4], "little")
                v = data[o + 5]
                ok = valid_hr(v) if name == "HEART" else valid_spo2(v)
                recs.append({"t": ring_time(ts), "value": v, "valid": ok})
            out["records"] = len(recs)
            out["samples"] = recs
            out["first"] = recs[0] if recs else None
            out["last"] = recs[-1] if recs else None
            out["all_valid"] = all(r["valid"] for r in recs) if recs else None
            for r in reversed(recs):
                if r["valid"]:
                    out["last_valid"] = {"value": r["value"], "t": r["t"]}
                    break
        elif name == "ALL":
            # 20-byte records: ts@0, steps_day_total u16@4, hr@6, sys@7, dia@8, spo2@9, resp@10, hrv@11
            recs = []
            totals: list[tuple[datetime, int]] = []
            last_valid: dict = {}
            for o in range(0, len(data), 20):
                if o + 20 > len(data):
                    break
                ts = int.from_bytes(data[o:o + 4], "little")
                steps = data[o + 4] | (data[o + 5] << 8)
                hr, sys, dia = data[o + 6], data[o + 7], data[o + 8]
                spo2, resp, hrv = data[o + 9], data[o + 10], data[o + 11]
                inst = ring_instant(ts)
                if inst is not None:
                    totals.append((inst, steps))
                recs.append({"t": ring_time(ts), "steps_day_total": steps,
                             "hr": hr, "sys": sys, "dia": dia,
                             "spo2": spo2, "resp": resp, "hrv": hrv})
            # Walk newest→oldest so each metric keeps its last valid sample.
            for r in reversed(recs):
                if "heart_rate" not in last_valid and valid_hr(r["hr"]):
                    last_valid["heart_rate"] = r["hr"]
                if "spo2" not in last_valid and valid_spo2(r["spo2"]):
                    last_valid["spo2"] = r["spo2"]
                if "hrv" not in last_valid and valid_hrv(r["hrv"]):
                    last_valid["hrv"] = r["hrv"]
                if "blood_pressure_systolic" not in last_valid and valid_bp(r["sys"], r["dia"]):
                    last_valid["blood_pressure_systolic"] = r["sys"]
                    last_valid["blood_pressure_diastolic"] = r["dia"]
            out["records"] = len(recs)
            out["samples"] = recs
            out["sample_first_last"] = [recs[0], recs[-1]] if recs else None
            out["steps_day_totals"] = totals
            if last_valid:
                out["last_valid"] = last_valid
        elif name == "BODY":
            # 28-byte records: ts@0, hrv u8@6, stress u8@8 (Decoders.kt BODY)
            recs = []
            for o in range(0, len(data), 28):
                if o + 28 > len(data):
                    break
                ts = int.from_bytes(data[o:o + 4], "little")
                hrv, stress = data[o + 6], data[o + 8]
                recs.append({"t": ring_time(ts), "hrv": hrv, "stress": stress,
                             "valid": valid_hrv(hrv)})
            out["records"] = len(recs)
            out["samples"] = recs
            for r in reversed(recs):
                if r["valid"]:
                    out["last_valid"] = {"hrv": r["hrv"], "t": r["t"]}
                    break
        elif name == "SPORT":
            # 14-byte activity buckets (start, end, steps u16@8, dist u16@10, kcal u16@12)
            buckets: list[tuple[datetime, int]] = []
            for o in range(0, len(data), 14):
                if o + 14 > len(data):
                    break
                start = int.from_bytes(data[o:o + 4], "little")
                steps = data[o + 8] | (data[o + 9] << 8)
                inst = ring_instant(start)
                if inst is not None:
                    buckets.append((inst, steps))
            out["records"] = len(buckets)
            out["sport_buckets"] = buckets
        elif name == "BLOOD":
            # 8-byte records: ts@0, sys@5, dia@6, hr@7
            recs = []
            for o in range(0, len(data) - 7, 8):
                ts = int.from_bytes(data[o:o + 4], "little")
                s, d, h = data[o + 5], data[o + 6], data[o + 7]
                recs.append({"t": ring_time(ts), "sys": s, "dia": d, "hr": h, "valid": valid_bp(s, d)})
            out["records"] = len(recs)
            out["first_last"] = [recs[0], recs[-1]] if recs else None
            for r in reversed(recs):
                if r["valid"]:
                    out["last_valid"] = {"sys": r["sys"], "dia": r["dia"], "hr": r["hr"], "t": r["t"]}
                    break
    except Exception as e:  # decode is best-effort; raw hex already logged
        out["decode_error"] = f"{type(e).__name__}: {e}"
    return out


def _stage_minutes(segments: list) -> dict[str, int]:
    keys = {"DEEP": "deep_minutes", "LIGHT": "light_minutes", "REM": "rem_minutes", "AWAKE": "awake_minutes"}
    out = {"deep_minutes": 0, "light_minutes": 0, "rem_minutes": 0, "awake_minutes": 0}
    for seg in segments or []:
        k = keys.get(seg.get("stage"))
        if k:
            out[k] += int(seg.get("duration_sec") or 0) // 60
    return out


def sleep_state_from_sessions(sessions: list) -> dict:
    """Map SLEEP history sessions to HA state keys (completed + debug in-progress)."""
    completed = [s for s in sessions if not s.get("in_progress_flag")]
    in_progress = [s for s in sessions if s.get("in_progress_flag")]
    out = {
        "debug_sleep_in_progress": bool(in_progress),
        "debug_sleep_in_progress_count": len(in_progress),
        "debug_sleep_session_total": len(sessions),
        "debug_sleep_completed_count": len(completed),
    }
    if completed:
        last = max(completed, key=lambda s: int(s.get("end_raw") or 0))
        start_dt = ring_instant(int(last["start_raw"]))
        end_dt = ring_instant(int(last["end_raw"]))
        if start_dt and end_dt and end_dt > start_dt:
            out["sleep_duration_hours"] = round((end_dt - start_dt).total_seconds() / 3600.0, 2)
            out["sleep_start"] = start_dt
            out["sleep_end"] = end_dt
        segs = last.get("segments") or []
        out["sleep_extra"] = {
            **_stage_minutes(segs),
            "segment_count": last.get("segment_count", len(segs)),
            "completed_sessions": len(completed),
        }
    if in_progress:
        cur = max(in_progress, key=lambda s: int(s.get("start_raw") or 0))
        start_dt = ring_instant(int(cur["start_raw"]))
        segs = cur.get("segments") or []
        seg_secs = sum(int(s.get("duration_sec") or 0) for s in segs)
        out["debug_sleep_start"] = start_dt
        if seg_secs:
            out["debug_sleep_duration_hours"] = round(seg_secs / 3600.0, 2)
        out["debug_sleep_segment_count"] = cur.get("segment_count", len(segs))
        out["debug_sleep_extra"] = {
            "start_raw": cur.get("start_raw"),
            "end_raw": cur.get("end_raw"),
            "start": cur.get("start"),
            "end": cur.get("end"),
            "stage_minutes": _stage_minutes(segs),
            "segments": segs[:80],
        }
    else:
        # Explicit clears so merge_sync_state does not keep a stale open session.
        out["debug_sleep_start"] = None
        out["debug_sleep_duration_hours"] = None
        out["debug_sleep_segment_count"] = None
        out["debug_sleep_extra"] = {}
    return out


def self_test():
    """Assert-based check against FrameTest.kt vectors."""
    assert frame(0x0200, bytes.fromhex("4743")).hex() == "0200080047436fec", "CRC vector 1 failed"
    assert frame(0x0220).hex() == "02200600c845", "CRC vector 2 failed"
    assert decode_frame(bytes.fromhex("0200080047436fec")) == (0x0200, bytes.fromhex("4743")), "decode failed"
    b = bytearray(frame(0x0200, bytes.fromhex("4743"))); b[-1] = 0
    assert decode_frame(bytes(b)) is None, "corrupt CRC accepted"
    # read-only guarantee: delete frames must be refused; end/ack 0x0580 must pass
    for bad in (0x0540, 0x0542, 0x054F):
        try:
            frame(bad)
            raise AssertionError(f"delete frame {bad:#06x} was not refused")
        except AssertionError as e:
            if "delete frame" in str(e):
                raise
    frame(0x0580, bytes([0]))  # history end/ack must NOT be blocked by the assert
    # Orbit DailySteps.of: max(bucket sum, max day total); trailing 0 must not wipe the day.
    day = datetime(2026, 12, 10, 18, 30, tzinfo=ZONE)
    totals = [
        (datetime(2026, 12, 10, 15, 0, tzinfo=ZONE), 8142),
        (datetime(2026, 12, 10, 16, 0, tzinfo=ZONE), 10672),
        (datetime(2026, 12, 10, 17, 0, tzinfo=ZONE), 10761),
        (datetime(2026, 12, 10, 18, 31, tzinfo=ZONE), 0),
    ]
    buckets = [
        (datetime(2026, 12, 10, 14, 0, tzinfo=ZONE), 228),
        (datetime(2026, 12, 10, 14, 30, tzinfo=ZONE), 1240),
        (datetime(2026, 12, 10, 15, 0, tzinfo=ZONE), 666),
        (datetime(2026, 12, 10, 15, 30, tzinfo=ZONE), 1864),
        (datetime(2026, 12, 10, 16, 0, tzinfo=ZONE), 72),
        (datetime(2026, 12, 10, 16, 30, tzinfo=ZONE), 17),
    ]
    assert daily_steps(all_totals=totals, sport_buckets=buckets, now=day) == 10761
    # After local midnight, yesterday's totals fall outside the carryover window.
    next_day = datetime(2026, 12, 11, 0, 20, tzinfo=ZONE)
    assert daily_steps(all_totals=totals, sport_buckets=buckets, now=next_day) == 0
    # last_valid: trailing invalid must not wipe the previous good sample.
    heart = bytes([0, 0, 0, 1, 0, 72, 0, 0, 0, 2, 0, 0])  # valid 72, then invalid 0
    assert decode_history("HEART", heart)["last_valid"]["value"] == 72
    spo2 = bytes([0, 0, 0, 1, 0, 97, 0, 0, 0, 2, 0, 50])  # valid 97, then invalid 50
    assert decode_history("SPO2", spo2)["last_valid"]["value"] == 97
    blood = bytes([0, 0, 0, 1, 0, 120, 80, 70, 0, 0, 0, 2, 0, 40, 90, 60])  # valid then invalid BP
    assert decode_history("BLOOD", blood)["last_valid"]["sys"] == 120
    body = bytearray(28 * 2)
    body[6], body[8] = 42, 3
    body[28 + 6] = 0  # trailing invalid hrv
    assert decode_history("BODY", bytes(body))["last_valid"]["hrv"] == 42
    all20 = bytearray(40)
    all20[6], all20[7], all20[8], all20[9], all20[11] = 65, 118, 76, 96, 55
    # second record zeros vitals — last_valid must keep first
    assert decode_history("ALL", bytes(all20))["last_valid"]["heart_rate"] == 65
    assert decode_history("ALL", bytes(all20))["last_valid"]["hrv"] == 55
    # SLEEP: completed (end>start) vs in-progress (end<=start) for HA prod/debug split.
    sleep_buf = bytearray(40)
    sleep_buf[2], sleep_buf[3] = 20, 0  # len=20 header only
    sleep_buf[4:8] = (1000).to_bytes(4, "little")
    sleep_buf[8:12] = (4600).to_bytes(4, "little")  # 1.0h
    sleep_buf[22], sleep_buf[23] = 20, 0
    sleep_buf[24:28] = (5000).to_bytes(4, "little")
    sleep_buf[28:32] = (0).to_bytes(4, "little")  # in progress
    decoded_sleep = decode_history("SLEEP", bytes(sleep_buf))
    assert len(decoded_sleep["sleep_sessions"]) == 2
    assert decoded_sleep["sleep_sessions"][0]["in_progress_flag"] is False
    assert decoded_sleep["sleep_sessions"][1]["in_progress_flag"] is True
    st = sleep_state_from_sessions(decoded_sleep["sleep_sessions"])
    assert st["sleep_duration_hours"] == 1.0
    assert st["debug_sleep_in_progress"] is True
    assert st["debug_sleep_in_progress_count"] == 1
    assert st["debug_sleep_completed_count"] == 1
    # Completed-only SLEEP must explicitly clear in-progress debug fields for merge.
    completed_only = sleep_state_from_sessions([decoded_sleep["sleep_sessions"][0]])
    assert completed_only["debug_sleep_in_progress"] is False
    assert completed_only["debug_sleep_start"] is None
    assert completed_only["debug_sleep_extra"] == {}
    # Partial sync overlay keeps prior sleep/steps when fresh omits them.
    from .const import (
        compute_awaiting_finalize,
        format_scanner_rank_log,
        in_pre_wake_window,
        in_post_wake_window,
        is_gatt_characteristic_missing,
        is_rssi_too_weak,
        merge_sync_state,
        minutes_since_hhmm,
        next_poll_minutes_after_outcome,
        rank_scanner_rows,
        sleep_fingerprint,
    )

    mins, streak = next_poll_minutes_after_outcome(
        success=False, fail_streak=0, schedule_minutes=30
    )
    assert mins == 2 and streak == 1
    mins, streak = next_poll_minutes_after_outcome(
        success=False, fail_streak=5, schedule_minutes=30
    )
    assert mins == 30 and streak == 6  # past max streak → resume schedule
    mins, streak = next_poll_minutes_after_outcome(
        success=True, fail_streak=6, schedule_minutes=10
    )
    assert mins == 10 and streak == 0
    assert is_gatt_characteristic_missing(
        Exception("Characteristic be940001-… was not found!")
    )
    assert not is_gatt_characteristic_missing(Exception("connection timeout"))
    morning = datetime(2026, 12, 11, 7, 30)
    assert in_post_wake_window(morning, "07:00")
    assert minutes_since_hhmm(morning, "07:00") == 30
    assert not in_post_wake_window(datetime(2026, 12, 11, 10, 0), "07:00")
    ranked = rank_scanner_rows(
        [("proxy-b", -88), ("proxy-a", -62), ("hci0", None)]
    )
    assert ranked[0] == ("proxy-a", -62)
    assert ranked[-1][0] == "hci0"  # missing RSSI sorts weakest
    assert format_scanner_rank_log(ranked).startswith("proxy-a:-62")
    assert is_rssi_too_weak(-91)
    assert not is_rssi_too_weak(-90)
    assert not is_rssi_too_weak(None)  # unknown RSSI is not gated
    assert in_pre_wake_window(datetime(2026, 12, 11, 6, 30), "07:00")
    assert not in_pre_wake_window(datetime(2026, 12, 11, 5, 0), "07:00")
    night = datetime(2026, 12, 11, 2, 0)
    prior_end = datetime(2026, 12, 10, 7, 0)
    assert compute_awaiting_finalize(
        night, bedtime_start="22:00", bedtime_end="07:00", sleep_end=prior_end
    )
    assert not compute_awaiting_finalize(
        night,
        bedtime_start="22:00",
        bedtime_end="07:00",
        sleep_end=datetime(2026, 12, 11, 6, 59),
    )
    assert sleep_fingerprint({"sleep_end": prior_end, "debug_sleep_history_bytes": 100}) != sleep_fingerprint(
        {"sleep_end": prior_end, "debug_sleep_history_bytes": 200}
    )

    # GetDeviceLog / optional CFW S:N — stock FatFS lines alone stay unknown.
    assert extract_device_log_lines([bytes.fromhex("0174")]) == []
    stock_pl = b"\x02Log 4: <2026-12-14 06:29:19> [V1.20-1]Awake->Asleep: 06:29:19 \n"
    stock_lines = extract_device_log_lines([stock_pl])
    assert any("Awake->Asleep" in ln for ln in stock_lines)
    assert sleep_stage_from_device_log(stock_lines)["sleep_stage"] is None
    cfw_lines = [
        "Log 1: <2026-12-15 23:00:00> [V1.22-1]fatfs_record_history",
        "Log 2: <2026-12-15 23:10:00> [V1.22-1]S:2",
        "Log 3: <2026-12-15 23:40:00> [V1.22-1]S:3",
    ]
    cfw = sleep_stage_from_device_log(cfw_lines)
    assert cfw["sleep_stage"] == "deep" and cfw["sleep_stage_code"] == 3
    assert cfw["debug_device_log_s_count"] == 2
    assert cfw["debug_device_log_stage_line"].endswith("S:3")
    assert is_device_log_final_payload(b"\xffS:5")
    assert not is_device_log_final_payload(b"\x02S:5")

    prior = {
        "battery": 80,
        "steps": 5000,
        "sleep_duration_hours": 4.1,
        "debug_last_error": "old",
        "last_sync_success": "earlier",
        "last_sync": "earlier",
    }
    partial = {
        "battery": 100,
        "last_sync": "now",
        "last_sync_success": "now",
        "last_sync_attempt": "now",
        "debug_last_error": None,
    }
    merged = merge_sync_state(prior, partial)
    assert merged["battery"] == 100
    assert merged["steps"] == 5000
    assert merged["sleep_duration_hours"] == 4.1
    assert merged["debug_last_error"] is None
    assert merged["last_sync_success"] == "now"
    # Failure overlay advances attempt only — success timestamps stay from prior.
    fail_overlay = {
        "debug_sync_ok": False,
        "debug_last_error": "timeout",
        "last_sync_attempt": "later",
    }
    kept = merge_sync_state(merged, fail_overlay)
    assert kept["last_sync_success"] == "now"
    assert kept["last_sync"] == "now"
    assert kept["last_sync_attempt"] == "later"
    assert kept["steps"] == 5000
