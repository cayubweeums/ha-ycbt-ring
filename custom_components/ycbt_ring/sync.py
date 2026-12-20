"""Focused read-only sync for HA sensors (any bleak-style / HA Bluetooth client)."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any

from .const import sleep_fingerprint
from .ycbt_protocol import (
    ATTEMPTS,
    CMD_CHAR,
    COMMAND_TIMEOUT,
    DATA_CHAR,
    DEVICE_LOG,
    DEVICE_LOG_IDLE_S,
    DEVICE_LOG_MAX_S,
    DEVICE_LOG_WAIT_S,
    END_SUB,
    HISTORY_GROUP,
    HISTORY_TYPES,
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
    extract_device_log_lines,
    frame,
    is_device_log_final_payload,
    sleep_stage_from_device_log,
    sleep_state_from_sessions,
    valid_bp,
    valid_hr,
    valid_hrv,
    valid_spo2,
)

_LOGGER = logging.getLogger(__name__)

# SLEEP first (Orbit sync order). ALL first among vitals, then dedicated types overwrite.
HISTORY_FOR_SENSORS = ("SLEEP", "ALL", "SPORT", "HEART", "BLOOD", "SPO2", "BODY")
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


async def _collect_device_log(
    replies: asyncio.Queue[bytes],
    *,
    first_wait_s: float = DEVICE_LOG_WAIT_S,
    idle_wait_s: float = DEVICE_LOG_IDLE_S,
    max_wait_s: float = DEVICE_LOG_MAX_S,
) -> list[bytes]:
    """Read 0x0208 USERLOG frames until 0xFF final marker, idle gap, or hard cap."""
    payloads: list[bytes] = []
    now = time.monotonic()
    hard_deadline = now + max_wait_s
    idle_deadline = min(hard_deadline, now + first_wait_s)
    while True:
        remaining = min(idle_deadline, hard_deadline) - time.monotonic()
        if remaining <= 0:
            break
        try:
            raw = await asyncio.wait_for(replies.get(), timeout=min(0.5, remaining))
        except asyncio.TimeoutError:
            continue
        decoded = decode_frame(raw)
        if decoded is None:
            continue
        ftype, body = decoded
        if ftype != DEVICE_LOG:
            continue
        payloads.append(body)
        if is_device_log_final_payload(body):
            break
        idle_deadline = min(hard_deadline, time.monotonic() + idle_wait_s)
    return payloads


async def collect_metrics(
    client: Any,
    *,
    quick: bool = False,
    prior_sleep_fingerprint: tuple[Any, ...] | None = None,
) -> dict[str, Any]:
    """Read battery/steps/history vitals/sleep (+ live override unless quick)."""
    state: dict[str, Any] = {}
    replies: asyncio.Queue[bytes] = asyncio.Queue()
    pending: list[tuple[int, bytes]] = []
    expected_type = [0]

    def on_notify(_: Any, data: bytes) -> None:
        raw = bytes(data)
        _LOGGER.debug("RX %s", raw.hex())
        replies.put_nowait(raw)

    async def safe_write(payload: bytes) -> bool:
        _LOGGER.debug("TX %s", payload.hex())
        for attempt in range(4):
            try:
                await client.write_gatt_char(CMD_CHAR, payload, response=True)
                return True
            except Exception:
                await asyncio.sleep(0.75 * (attempt + 1))
        return False

    async def send_wait(payload: bytes, timeout: float = COMMAND_TIMEOUT) -> None:
        _LOGGER.debug("TX %s", payload.hex())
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
        _LOGGER.info("sync start quick=%s", quick)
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
            _LOGGER.info(
                "deviceInfo battery=%s firmware=%s raw=%s",
                state["battery"],
                state["firmware"],
                info.hex(),
            )
        else:
            _LOGGER.info("deviceInfo missing/short payload=%s", None if info is None else info.hex())

        # Orbit DailySteps: max(SPORT bucket sum, max ALL STEPS_DAY_TOTAL) for local day.
        all_totals: list[tuple[datetime, int]] = []
        sport_buckets: list[tuple[datetime, int]] = []
        for name in HISTORY_FOR_SENSORS:
            sub = HISTORY_TYPES[name]
            req = frame((HISTORY_GROUP << 8) | sub)
            _LOGGER.info("history request %s ftype=0x%04x tx=%s", name, (HISTORY_GROUP << 8) | sub, req.hex())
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
                    _LOGGER.info(
                        "history %s header bytes=%s payload=%s",
                        name,
                        len(body),
                        body.hex(),
                    )
                    if len(body) <= NO_DATA_MAX_PAYLOAD:
                        _LOGGER.info("history %s NO DATA", name)
                        break
                    started = True
                elif started and s == END_SUB:
                    end = body
                    _LOGGER.info("history %s end payload=%s", name, body.hex())
                elif started:
                    buf.extend(body)
                    _LOGGER.debug("history %s block sub=0x%02x +%s total=%s", name, s, len(body), len(buf))
            if not header_seen or end is None:
                # Per-type isolation: skip this family; other history/battery still publish.
                _LOGGER.info(
                    "history %s incomplete header_seen=%s end=%s buf=%s (keeping prior if any)",
                    name,
                    header_seen,
                    None if end is None else end.hex(),
                    len(buf),
                )
                continue
            ok = (
                len(end) >= 6
                and (end[2] | (end[3] << 8)) == (len(buf) & 0xFFFF)
                and crc16(bytes(buf)) == (end[4] | (end[5] << 8))
            )
            await safe_write(frame(0x0580, bytes([0 if ok else 4])))
            _LOGGER.info("history %s assemble ok=%s bytes=%s", name, ok, len(buf))
            if not ok:
                _LOGGER.warning("history %s CRC/length fail end=%s", name, end.hex())
                continue
            decoded_hist = decode_history(name, bytes(buf))
            if name == "SLEEP":
                sessions = decoded_hist.get("sleep_sessions") or []
                state.update(sleep_state_from_sessions(sessions))
                state["_sleep_sessions"] = sessions
                state["debug_sleep_history_bytes"] = len(buf)
                fp = sleep_fingerprint(state)
                sleep_changed = prior_sleep_fingerprint is None or fp != prior_sleep_fingerprint
                raw_hex = bytes(buf).hex()
                # Full blob only when history rotates / first sight; otherwise DEBUG.
                if sleep_changed:
                    _LOGGER.info("SLEEP raw_hex=%s", raw_hex)
                else:
                    _LOGGER.debug("SLEEP raw_hex=%s", raw_hex)
                _LOGGER.info(
                    "SLEEP decoded sessions=%s trailing=%s malformed_at=%s decode_error=%s changed=%s",
                    len(sessions),
                    decoded_hist.get("trailing_bytes"),
                    decoded_hist.get("malformed_at"),
                    decoded_hist.get("decode_error"),
                    sleep_changed,
                )
                for i, sess in enumerate(sessions):
                    summary = {k: v for k, v in sess.items() if k != "segments"}
                    _LOGGER.info("SLEEP session[%s]=%s", i, summary)
                    if sleep_changed:
                        _LOGGER.info("SLEEP session[%s].segments=%s", i, sess.get("segments"))
                    else:
                        _LOGGER.debug("SLEEP session[%s].segments=%s", i, sess.get("segments"))
            elif name == "ALL":
                all_totals.extend(decoded_hist.get("steps_day_totals") or [])
                state["_all_samples"] = decoded_hist.get("samples") or []
                _LOGGER.info("ALL records=%s last_valid=%s", decoded_hist.get("records"), decoded_hist.get("last_valid"))
                _apply_history_vitals(state, name, decoded_hist)
            elif name == "SPORT":
                sport_buckets.extend(decoded_hist.get("sport_buckets") or [])
                _LOGGER.info("SPORT buckets=%s", decoded_hist.get("records"))
            else:
                _LOGGER.info(
                    "%s records=%s last_valid=%s decode_error=%s",
                    name,
                    decoded_hist.get("records"),
                    decoded_hist.get("last_valid"),
                    decoded_hist.get("decode_error"),
                )
                if name == "HEART":
                    state["_heart_samples"] = decoded_hist.get("samples") or []
                elif name == "BODY":
                    state["_body_samples"] = decoded_hist.get("samples") or []
                _apply_history_vitals(state, name, decoded_hist)

        if all_totals or sport_buckets:
            state["steps"] = daily_steps(
                all_totals=all_totals, sport_buckets=sport_buckets, now=datetime.now(ZONE)
            )
            _LOGGER.info("steps=%s", state["steps"])

        # Optional mid-sleep stage via GetDeviceLog (CFW S:2..S:6 or live FSM). Non-fatal.
        try:
            await safe_write(frame(DEVICE_LOG))
            gdl_payloads = await _collect_device_log(replies)
            if gdl_payloads:
                lines = extract_device_log_lines(gdl_payloads)
                stage = sleep_stage_from_device_log(lines)
                state.update(stage)
                state["debug_device_log_ok"] = True
                state["debug_device_log_line_count"] = len(lines)
            else:
                lines = []
                stage = {}
                state["debug_device_log_ok"] = False
                state["debug_device_log_line_count"] = 0
            _LOGGER.info(
                "device_log frames=%s lines=%s stage=%s code=%s source=%s s_count=%s fsm_count=%s",
                len(gdl_payloads),
                len(lines),
                stage.get("sleep_stage"),
                stage.get("sleep_stage_code"),
                stage.get("debug_device_log_stage_source"),
                stage.get("debug_device_log_s_count"),
                stage.get("debug_device_log_fsm_count"),
            )
            if stage.get("debug_device_log_stage_line"):
                _LOGGER.info(
                    "device_log stage_line=%s", stage["debug_device_log_stage_line"]
                )
        except Exception as err:
            _LOGGER.warning("device_log pull failed (non-fatal): %s", err)

        if not quick:
            for kind in LIVE_FOR_SENSORS:
                # Skip expensive HRV live when BODY/ALL history already filled it.
                if kind == "HRV" and "hrv" in state:
                    _LOGGER.info("skip live HRV; history already set hrv=%s", state["hrv"])
                    continue
                mtype = MEASURE_TYPES[kind]
                live_type = LIVE_FRAMES[kind]
                typical = MEASURE_TYPICAL_S[kind]
                values: list[dict[str, Any]] = []
                done_status = None
                _LOGGER.info("live measure start %s mtype=%s typical=%ss", kind, mtype, typical)
                try:
                    if kind == "HEART_RATE":
                        await command(0x0309, bytes([1, 1, 2]))
                    start = await command(0x032F, bytes([1, mtype]))
                    ack = start[0] if start else None
                    _LOGGER.info("live %s start ack=%s payload=%s", kind, ack, None if start is None else start.hex())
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
                            _LOGGER.debug("live %s sample %s", kind, body.hex())
                        elif ftype == 0x040E and len(body) >= 2:
                            done_status = body[1]
                            _LOGGER.info("live %s done status=%s payload=%s", kind, done_status, body.hex())
                finally:
                    try:
                        await safe_write(frame(0x032F, bytes([0, mtype])))
                        if kind == "HEART_RATE":
                            await safe_write(frame(0x0309, bytes([0, 1, 2])))
                    except Exception:
                        pass
                if not values:
                    _LOGGER.info("live %s no samples", kind)
                    continue
                last = int(values[-1]["bpm_or_val"])
                _LOGGER.info("live %s samples=%s last=%s raw=%s", kind, len(values), last, values[-1]["raw"])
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
    summary = {
        k: v
        for k, v in state.items()
        if k not in (
            "sleep_extra",
            "debug_sleep_extra",
            "_sleep_sessions",
            "_heart_samples",
            "_body_samples",
            "_all_samples",
        )
    }
    _LOGGER.info("sync complete %s", summary)
    return state
