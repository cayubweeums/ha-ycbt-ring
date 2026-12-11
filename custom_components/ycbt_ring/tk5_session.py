"""TK5/YCBT read-only BLE session — transport-agnostic.

Works with any bleak-style client object (local BleakClient, or HA's
BleakClientWithServiceCache which routes through HA's Bluetooth stack and
can use remote adapters like the bedroom ESP32 proxy). Both probe.py (local)
and the tk5_dump HA custom component call run_session() — single source of truth.

Read-only guarantees:
- NEVER sends 0x054x history-delete frames (frame() in ycbt_protocol refuses them).
- setUserInfo NOT sent; setTime/setTimeZone are idempotent and safe to re-apply.
- Live-measure stop frames always sent (try/finally) so the ring doesn't drain overnight.
"""
import asyncio
import time

from .ycbt_protocol import (
    ATTEMPTS, CMD_CHAR, COMMAND_TIMEOUT, DATA_CHAR, END_SUB, HISTORY_GROUP, HISTORY_TYPES,
    LIVE_FRAMES, MEASURE_GRACE_S, MEASURE_TYPICAL_S, MEASURE_TYPES, NO_DATA_MAX_PAYLOAD,
    ZONE, crc16, decode_frame, decode_history, frame,
)
from datetime import datetime


async def run_session(client, emit, quick: bool = False):
    """Run the full read-only TK5 session against a connected bleak-style client.

    emit(kind: str, **fields) — caller decides where events go (JSONL file, HA log, ...).
    quick=True skips live-measure phase.
    """
    replies: asyncio.Queue = asyncio.Queue()

    def on_notify(_, data):
        replies.put_nowait(bytes(data))

    pending_results: list = []
    expected_type: list = [0]  # exact ftype int to match replies on (YcbtDriver.command: it.type == f.type)

    async def safe_write(f: bytes) -> bool:
        """write_gatt_char with the same Unlikely-Error retry as send_wait. True if written."""
        for wattempt in range(4):
            try:
                await client.write_gatt_char(CMD_CHAR, f, response=True)
                return True
            except Exception:
                await asyncio.sleep(0.75 * (wattempt + 1))
        return False

    async def send_wait(f: bytes, timeout: float = COMMAND_TIMEOUT):
        """Write one command frame to CMD_CHAR (with response); collect matching-type reply."""
        # BlueZ quirk: the first write right after start_notify often fails with
        # "Unlikely Error" while the ring's stack settles. Retry the write a few times
        # with short delays instead of propagating (CoreBluetooth never hit this).
        for wattempt in range(4):
            try:
                await client.write_gatt_char(CMD_CHAR, f, response=True)
                break
            except Exception as e:
                if wattempt == 3:
                    emit("tx_write_fail", hex=f.hex(), err=f"{type(e).__name__}")
                    return None
                await asyncio.sleep(0.75 * (wattempt + 1))
        emit("tx", hex=f.hex())
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                raw = await asyncio.wait_for(replies.get(), timeout=max(0.1, deadline - time.monotonic()))
            except asyncio.TimeoutError:
                break
            emit("rx", hex=raw.hex())
            df = decode_frame(raw)
            if df is None:
                emit("rx_badcrc", hex=raw.hex())
                continue
            ftype, payload = df
            # history blocks stream in on group 0x05; caller filters by expected type
            if (ftype >> 8) == HISTORY_GROUP or ftype == expected_type[0]:
                pending_results.append((ftype, payload))
        return None

    async def command(ftype: int, payload: bytes = b"", timeout: float = COMMAND_TIMEOUT):
        """YcbtDriver.command(): write frame, wait for same-type reply, one retry."""
        for _ in range(ATTEMPTS):
            expected_type[0] = ftype
            pending_results.clear()
            await send_wait(frame(ftype, payload), timeout)
            for t, p in pending_results:
                if t == ftype:
                    return p
        emit("note", msg=f"no reply to 0x{ftype:04x} (SyncFailed)")
        return None

    try:
        # enumerate everything the ring exposes (GATT-level inventory)
        for svc in client.services:
            chars = svc.characteristics
            chars = chars.values() if isinstance(chars, dict) else chars
            for ch in chars:
                props = ch.properties if isinstance(ch.properties, list) else [str(ch.properties)]
                emit("gatt_char", uuid=str(ch.uuid), props=props)

        await client.start_notify(CMD_CHAR, on_notify)
        await client.start_notify(DATA_CHAR, on_notify)
        emit("note", msg="subscribed to be940001 + be940003")

        # --- handshake subset from YcbtDriver.handshake: time only (no setUserInfo; profile stays as-is) ---
        now = datetime.now(ZONE)
        await command(0x0100, bytes([now.year & 0xFF, (now.year >> 8) & 0xFF, now.month, now.day,
                                     now.hour, now.minute, now.second, now.weekday()]))  # setTime
        await command(0x0144, int(now.timestamp()).to_bytes(8, "little") + bytes([int(now.utcoffset().total_seconds() / 3600) & 0xFF]))  # setTimeZone

        # --- device info (battery at payload byte 5, firmware "{p3}.{p2}") ---
        p = await command(0x0200, bytes([0x47, 0x43]))
        if p and len(p) >= 6:
            emit("device_info", device_id=p[0] | (p[1] << 8), firmware=f"{p[3]}.{p[2]}", battery_pct=p[5], raw=p.hex())
        else:
            emit("note", msg="deviceInfo: no/short reply")

        # --- support bitmap (Decoders.kt CapabilityBits) ---
        p = await command(0x0201, bytes([0x47, 0x46]))
        if p:
            def bit(byte_i, bit_i): return byte_i < len(p) and ((p[byte_i] >> bit_i) & 1) == 1
            caps = {"step_count": bit(0, 7), "sleep": bit(0, 6), "real_data": bit(0, 5), "heart_rate": bit(0, 3),
                    "blood": bit(0, 0), "spo2": bit(1, 3), "respiratory_rate": bit(1, 2), "hrv": bit(1, 1),
                    "more_sport": bit(1, 0), "running": bit(11, 7), "pressure": bit(22, 6)}
            emit("capabilities", raw=p.hex(), bits=caps)
        else:
            emit("note", msg="supportFunction: no reply")

        # --- GATT standard battery char, if present ---
        try:
            bat = await client.read_gatt_char("00002a19-0000-1000-8000-00805f9b34fb")
            emit("gatt_battery", pct=bat[0])
        except Exception as e:
            emit("note", msg=f"GATT battery 0x2A19 not readable: {type(e).__name__}")

        # --- monitoring config (write-only on TK5; idempotent re-apply of verified values) ---
        for ftype, payload, name in ((0x010C, bytes([1, 10]), "HR monitor 10min"), (0x0126, bytes([1, 30]), "SpO2 monitor 30min")):
            p = await command(ftype, payload)
            ack = (p[0] if p else None)
            emit("monitor_write", name=name, frame=frame(ftype, payload).hex(),
                 ack="accepted" if ack == 0 else ("unsupported(FC)" if ack == 0xFC else f"other({ack})"))

        # --- history: request each type, assemble blocks, verify CRC+total, ack. NEVER delete. ---
        for name, sub in HISTORY_TYPES.items():
            req = frame((HISTORY_GROUP << 8) | sub)  # request ftype is 0x05<<8|sub (e.g. SLEEP 0x0504), NOT HISTORY_GROUP|sub
            pending_results.clear()
            await safe_write(req)
            emit("tx", hex=req.hex(), note=f"history request {name} (0x{(HISTORY_GROUP << 8) | sub:04x})")
            buf = bytearray()
            started = False
            header_seen = False
            end = None
            deadline = time.monotonic() + 60  # whole-transfer cap
            while time.monotonic() < deadline and end is None:
                try:
                    raw = await asyncio.wait_for(replies.get(), timeout=min(COMMAND_TIMEOUT, max(0.1, deadline - time.monotonic())))
                except asyncio.TimeoutError:
                    break
                emit("rx", hex=raw.hex())
                df = decode_frame(raw)
                if df is None:
                    emit("rx_badcrc", hex=raw.hex(), note=f"{name}: frame dropped (CRC/len)")
                    continue
                ftype, payload = df
                if (ftype >> 8) != HISTORY_GROUP:
                    continue
                s = ftype & 0xFF
                if s == sub and not header_seen:
                    header_seen = True
                    if len(payload) <= NO_DATA_MAX_PAYLOAD:
                        emit("history", type=name, result="EMPTY (ring has no stored records of this type)")
                        break
                    started = True
                elif started and s == END_SUB:
                    end = payload
                elif started:
                    buf.extend(payload)
            if not header_seen:
                emit("history", type=name, result="NO HEADER (stalled/timeout)")
                continue
            if end is None:
                emit("history", type=name, result=f"STALLED mid-transfer ({len(buf)} bytes buffered, no 0x0580 end frame)")
                continue
            # HistoryAssembler.finish(): verify total + CRC before acking
            ok = len(end) >= 6 and (end[2] | (end[3] << 8)) == (len(buf) & 0xFFFF) and crc16(bytes(buf)) == (end[4] | (end[5] << 8))
            if ok:
                await safe_write(frame(0x0580, bytes([0])))
                emit("tx", hex=frame(0x0580, bytes([0])).hex(), note=f"{name}: ack ok")
                decoded = decode_history(name, bytes(buf))
                emit("history", type=name, result="OK", bytes=len(buf), decoded=decoded)
            else:
                await safe_write(frame(0x0580, bytes([4])))
                emit("tx", hex=frame(0x0580, bytes([4])).hex(), note=f"{name}: nack (CRC/total mismatch)")
                emit("history", type=name, result=f"CORRUPT ({len(buf)} buffered; end payload {end.hex()})", raw_hex=bytes(buf).hex())

        # --- live measurements (skipped with quick=True) ---
        if not quick:
            t0 = time.monotonic()
            for kind, mtype in MEASURE_TYPES.items():
                live_type = LIVE_FRAMES[kind]
                typical = MEASURE_TYPICAL_S[kind]
                values = []
                done_status = None
                try:
                    if kind == "HEART_RATE":
                        await command(0x0309, bytes([1, 1, 2]))  # realtime on (YcbtDriver.kt REALTIME_HEART_KIND=1)
                    p = await command(0x032F, bytes([1, mtype]))
                    ack = p[0] if p else None
                    if ack not in (0, None):
                        emit("measure", metric=kind, result=f"start ack {ack:#x}" + (" (FC unsupported)" if ack == 0xFC else ""))
                        continue
                    deadline = time.monotonic() + typical + MEASURE_GRACE_S
                    while time.monotonic() < deadline and done_status is None:
                        try:
                            raw = await asyncio.wait_for(replies.get(), timeout=max(0.1, deadline - time.monotonic()))
                        except asyncio.TimeoutError:
                            break
                        emit("rx", hex=raw.hex())
                        df = decode_frame(raw)
                        if df is None:
                            continue
                        ftype, payload = df
                        if ftype == live_type and payload:
                            values.append({"bpm_or_val": payload[0], "raw": payload.hex(),
                                           "at": round(time.monotonic() - t0, 1)})
                        elif ftype == 0x040E and len(payload) >= 2:
                            done_status = payload[1]  # 01=done, 02=not worn (Decoders.kt)
                finally:
                    # YcbtDriver: stop frames always sent, also on failure/cancel
                    try:
                        await safe_write(frame(0x032F, bytes([0, mtype])))
                        if kind == "HEART_RATE":
                            await safe_write(frame(0x0309, bytes([0, 1, 2])))
                    except Exception:
                        pass
                status_txt = {1: "done", 2: "NOT_WORN"}.get(done_status, f"status={done_status}") if done_status is not None else "no done-frame (TIMEOUT)"
                emit("measure", metric=kind, result=status_txt, live_value_count=len(values),
                     values=values[:40], first_raw_hex=(values[0]["raw"] if values else None))
    finally:
        try:
            await client.disconnect()
            emit("note", msg="disconnected")
        except Exception:
            pass