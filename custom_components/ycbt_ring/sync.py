"""Focused read-only sync for HA sensors (any bleak-style / HA Bluetooth client)."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any

from .ycbt_protocol import (
    ATTEMPTS,
    CMD_CHAR,
    COMMAND_TIMEOUT,
    DATA_CHAR,
    END_SUB,
    HISTORY_GROUP,
    LIVE_FRAMES,
    MEASURE_GRACE_S,
    MEASURE_TYPICAL_S,
    MEASURE_TYPES,
    NO_DATA_MAX_PAYLOAD,
    ZONE,
    crc16,
    daily_steps,
    decode_frame,
    decode_history,
    frame,
    valid_bp,
    valid_hr,
    valid_hrv,
    valid_spo2,
)

_LOGGER = logging.getLogger(__name__)

# ALL first (coarse vitals), then dedicated types overwrite. Skip SLEEP/STRESS.
HISTORY_FOR_SENSORS = ("ALL", "SPORT", "HEART", "BLOOD", "SPO2", "BODY")
# Live overrides history. HRV live (~105s) only when BODY/ALL did not fill it.
LIVE_FOR_SENSORS = ("HEART_RATE", "BLOOD_PRESSURE", "SPO2", "HRV")


def _apply_history_vitals(state: dict[str, Any], name: str, decoded: dict[str, Any]) -> None:
    """Orbit-like: seed sensors from last valid history sample (live may overwrite)."""
    last = decoded.get("last_valid") or {}
    if name == "ALL":
        for key in (
            "heart_rate",
            "spo2",
            "hrv",
            "blood_pressure_systolic",
            "blood_pressure_diastolic",
        ):
            if key not in state and key in last:
                state[key] = last[key]
    elif name == "HEART" and "value" in last:
        state["heart_rate"] = last["value"]
    elif name == "SPO2" and "value" in last:
        state["spo2"] = last["value"]
    elif name == "BLOOD" and "sys" in last and "dia" in last:
        state["blood_pressure_systolic"] = last["sys"]
        state["blood_pressure_diastolic"] = last["dia"]
        if "hr" in last and valid_hr(last["hr"]):
            state["heart_rate"] = last["hr"]
    elif name == "BODY" and "hrv" in last:
        state["hrv"] = last["hrv"]


async def collect_metrics(client: Any, *, quick: bool = False) -> dict[str, Any]:
    """Read battery/steps/history vitals (+ live override unless quick)."""
    state: dict[str, Any] = {}
    replies: asyncio.Queue[bytes] = asyncio.Queue()
    pending: list[tuple[int, bytes]] = []
    expected_type = [0]

    def on_notify(_: Any, data: bytes) -> None:
        replies.put_nowait(bytes(data))

    async def safe_write(payload: bytes) -> bool:
        for attempt in range(4):
            try:
                await client.write_gatt_char(CMD_CHAR, payload, response=True)
                return True
            except Exception:
                await asyncio.sleep(0.75 * (attempt + 1))
        return False

    async def send_wait(payload: bytes, timeout: float = COMMAND_TIMEOUT) -> None:
        for attempt in range(4):
            try:
                await client.write_gatt_char(CMD_CHAR, payload, response=True)
                break
            except Exception as err:
                if attempt == 3:
                    _LOGGER.warning("tk5 write failed: %s", err)
                    return
                await asyncio.sleep(0.75 * (attempt + 1))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                raw = await asyncio.wait_for(
                    replies.get(), timeout=max(0.1, deadline - time.monotonic())
                )
            except asyncio.TimeoutError:
                break
            decoded = decode_frame(raw)
            if decoded is None:
                continue
            ftype, body = decoded
            if (ftype >> 8) == HISTORY_GROUP or ftype == expected_type[0]:
                pending.append((ftype, body))

    async def command(ftype: int, payload: bytes = b"", timeout: float = COMMAND_TIMEOUT):
        for _ in range(ATTEMPTS):
            expected_type[0] = ftype
            pending.clear()
            await send_wait(frame(ftype, payload), timeout)
            for t, body in pending:
                if t == ftype:
                    return body
        return None

    try:
        await client.start_notify(CMD_CHAR, on_notify)
        await client.start_notify(DATA_CHAR, on_notify)

        now = datetime.now(ZONE)
        await command(
            0x0100,
            bytes(
                [
                    now.year & 0xFF,
                    (now.year >> 8) & 0xFF,
                    now.month,
                    now.day,
                    now.hour,
                    now.minute,
                    now.second,
                    now.weekday(),
                ]
            ),
        )
        await command(
            0x0144,
            int(now.timestamp()).to_bytes(8, "little")
            + bytes([int(now.utcoffset().total_seconds() / 3600) & 0xFF]),
        )

        info = await command(0x0200, bytes([0x47, 0x43]))
        if info and len(info) >= 6:
            state["battery"] = info[5]
            state["firmware"] = f"{info[3]}.{info[2]}"

        # Orbit DailySteps: max(SPORT bucket sum, max ALL STEPS_DAY_TOTAL) for local day.
        all_totals: list[tuple[datetime, int]] = []
        sport_buckets: list[tuple[datetime, int]] = []
        for name in HISTORY_FOR_SENSORS:
            from .ycbt_protocol import HISTORY_TYPES

            sub = HISTORY_TYPES[name]
            req = frame((HISTORY_GROUP << 8) | sub)
            pending.clear()
            await safe_write(req)
            buf = bytearray()
            started = False
            header_seen = False
            end = None
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline and end is None:
                try:
                    raw = await asyncio.wait_for(
                        replies.get(),
                        timeout=min(COMMAND_TIMEOUT, max(0.1, deadline - time.monotonic())),
                    )
                except asyncio.TimeoutError:
                    break
                decoded = decode_frame(raw)
                if decoded is None:
                    continue
                ftype, body = decoded
                if (ftype >> 8) != HISTORY_GROUP:
                    continue
                s = ftype & 0xFF
                if s == sub and not header_seen:
                    header_seen = True
                    if len(body) <= NO_DATA_MAX_PAYLOAD:
                        break
                    started = True
                elif started and s == END_SUB:
                    end = body
                elif started:
                    buf.extend(body)
            if not header_seen or end is None:
                continue
            ok = (
                len(end) >= 6
                and (end[2] | (end[3] << 8)) == (len(buf) & 0xFFFF)
                and crc16(bytes(buf)) == (end[4] | (end[5] << 8))
            )
            await safe_write(frame(0x0580, bytes([0 if ok else 4])))
            if not ok:
                continue
            decoded_hist = decode_history(name, bytes(buf))
            if name == "ALL":
                all_totals.extend(decoded_hist.get("steps_day_totals") or [])
            elif name == "SPORT":
                sport_buckets.extend(decoded_hist.get("sport_buckets") or [])
            _apply_history_vitals(state, name, decoded_hist)

        if all_totals or sport_buckets:
            state["steps"] = daily_steps(
                all_totals=all_totals, sport_buckets=sport_buckets, now=datetime.now(ZONE)
            )

        if not quick:
            for kind in LIVE_FOR_SENSORS:
                # Skip expensive HRV live when BODY/ALL history already filled it.
                if kind == "HRV" and "hrv" in state:
                    continue
                mtype = MEASURE_TYPES[kind]
                live_type = LIVE_FRAMES[kind]
                typical = MEASURE_TYPICAL_S[kind]
                values: list[dict[str, Any]] = []
                done_status = None
                try:
                    if kind == "HEART_RATE":
                        await command(0x0309, bytes([1, 1, 2]))
                    start = await command(0x032F, bytes([1, mtype]))
                    ack = start[0] if start else None
                    if ack not in (0, None):
                        continue
                    deadline = time.monotonic() + typical + MEASURE_GRACE_S
                    while time.monotonic() < deadline and done_status is None:
                        try:
                            raw = await asyncio.wait_for(
                                replies.get(),
                                timeout=max(0.1, deadline - time.monotonic()),
                            )
                        except asyncio.TimeoutError:
                            break
                        decoded = decode_frame(raw)
                        if decoded is None:
                            continue
                        ftype, body = decoded
                        if ftype == live_type and body:
                            values.append({"bpm_or_val": body[0], "raw": body.hex()})
                        elif ftype == 0x040E and len(body) >= 2:
                            done_status = body[1]
                finally:
                    try:
                        await safe_write(frame(0x032F, bytes([0, mtype])))
                        if kind == "HEART_RATE":
                            await safe_write(frame(0x0309, bytes([0, 1, 2])))
                    except Exception:
                        pass
                if not values:
                    continue
                last = int(values[-1]["bpm_or_val"])
                if kind == "HEART_RATE" and valid_hr(last):
                    state["heart_rate"] = last
                elif kind == "SPO2" and valid_spo2(last):
                    state["spo2"] = last
                elif kind == "HRV" and valid_hrv(last):
                    state["hrv"] = last
                elif kind == "BLOOD_PRESSURE":
                    # Live 0x0603 payload: sys@0, dia@1 (dump evidence 75 4e → 117/78).
                    try:
                        b = bytes.fromhex(values[-1]["raw"])
                    except ValueError:
                        continue
                    if len(b) >= 2 and valid_bp(b[0], b[1]):
                        state["blood_pressure_systolic"] = b[0]
                        state["blood_pressure_diastolic"] = b[1]
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass

    state["last_sync"] = datetime.now(timezone.utc)
    return state
