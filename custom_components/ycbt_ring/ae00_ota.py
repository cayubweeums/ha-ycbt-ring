"""JieLi AE00 RCSP dual-pass OTA client (adapted from AesApp bt_ota, BSD-3).

Transport invariants (must ship together):
- Exact device-requested E5 lengths (ATT-chunk in _write_raw only)
- Write-with-response + one GATT write lock
- Scan-before-connect for every connect, including post-128 loader
- Status 128 → MAC+1 loader; status 9 → soft same-MAC reconnect
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable, Optional

from bleak import BleakClient, BleakScanner

from . import ae00_rcsp as rcsp
from .ae00_auth import AuthBackend, AuthEmulator, RcspAuthSession

UUID_SERVICE = "0000ae00-0000-1000-8000-00805f9b34fb"
UUID_WRITE = "0000ae01-0000-1000-8000-00805f9b34fb"
UUID_NOTIFY = "0000ae02-0000-1000-8000-00805f9b34fb"

DEFAULT_NAME_PREFIXES = ("ET25SE_BLE", "ET25", "D890", "D578", "D168", "AT-D")

# ESPHome Bluetooth Proxy treats write_gatt_char(..., response=False) as
# fire-and-forget TCP send_message() with zero backpressure. Spacing each ATT
# write-without-response chunk prevents ESP32 Bluedroid TX buffer drops mid-E5
# frame (which abort OTA with E6 status 4).
DEFAULT_WWR_CHUNK_DELAY = 0.02

UPDATE_RESULT = {
    1: "received-data check failed",
    2: "device reported update failed",
    3: "upgrade key / firmware does not match this device",
    4: "remote file read / transfer verification failed",
    5: "flash erase failed",
}

INQUIRE_RESULT = {
    0: "OK - device will update",
    1: "device busy / not ready",
    2: "upgrade-file check failed",
    3: "firmware already up to date",
    4: "TWS peer not connected",
    5: "not in charging case",
}


def _noop_log(msg: str) -> None:
    pass


def _noop_progress(sent: int, total: int) -> None:
    pass


def mac_plus_one(addr: str) -> str:
    """Increment BLE MAC by one (loader identity after status 128)."""
    parts = addr.upper().replace("-", ":").split(":")
    if len(parts) != 6:
        return addr
    b = [int(x, 16) for x in parts]
    for i in range(5, -1, -1):
        b[i] = (b[i] + 1) & 0xFF
        if b[i] != 0:
            break
    return ":".join(f"{x:02X}" for x in b)


def prefer_loader_after_status(
    result: int | None, *, content_size: int, single_backup: bool
) -> tuple[bool, bool, str]:
    """Return (need_reconnect, prefer_loader, why) for dual-pass status codes.

    Status 128 (or missing status after a real staged transfer) → MAC+1 loader.
    Status 9 / short-stage → soft same-MAC reconnect (never hunt MAC+1).
    """
    need_reconnect = (result in (9, 128)) or (result is None and single_backup)
    if not need_reconnect:
        return False, False, ""
    staged = bool(content_size) and content_size >= 16384
    if result == 128 or (result is None and staged):
        why = (
            "status 128 (data staged; reboot to loader MAC+1)"
            if result == 128
            else "no status after staged transfer — try loader MAC+1"
        )
        return True, True, why
    why = (
        "status 9 (JL soft reconnect — same MAC)"
        if result == 9
        else "no status after short stage — same-MAC soft reconnect"
    )
    return True, False, why


class OtaError(RuntimeError):
    pass


class AnytoneBtOta:
    def __init__(
        self,
        auth_backend: AuthBackend | None = None,
        use_auth: bool = True,
        write_without_response: bool = False,
        log_cb: Callable[[str], None] = _noop_log,
        *,
        connect_fn: Callable[[Any], Any] | None = None,
        find_device_fn: Callable[..., Any] | None = None,
        wwr_chunk_delay: float = DEFAULT_WWR_CHUNK_DELAY,
    ):
        self._use_auth = use_auth
        self._auth_backend = auth_backend
        # TK5: prefer write-with-response when supported; when AE01 only exposes
        # write-without-response, pace ATT chunks for ESPHome BLE proxies.
        self._prefer_wwr = write_without_response
        self._wwr = write_without_response
        self._wwr_chunk_delay = max(0.0, float(wwr_chunk_delay))
        self._max_wwr_size: Optional[int] = None
        self._log = log_cb
        self._connect_fn = connect_fn
        self._find_device_fn = find_device_fn
        self.client: Optional[BleakClient] = None
        self._address = None
        self._assembler = rcsp.PacketAssembler()
        self._auth: Optional[RcspAuthSession] = None
        self._emu: Optional[AuthEmulator] = None
        self._pending: dict[int, asyncio.Future] = {}
        self._sn = 0
        self._mtu = 20
        self._write_char = UUID_WRITE
        self._ufw = b""
        self._content_size = 0
        self._sent = 0
        self._progress: Callable[[int, int], None] = _noop_progress
        self._transfer_done: Optional[asyncio.Future] = None
        self._transfer_error: Optional[Exception] = None
        self._transfer_started = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._write_lock: Optional[asyncio.Lock] = None
        self._write_queue: Optional[asyncio.Queue[bytes]] = None
        self._writer_task: Optional[asyncio.Task[None]] = None

    @staticmethod
    async def scan(timeout: float = 8.0, name_filter: Optional[str] = None):
        found = await BleakScanner.discover(timeout=timeout, return_adv=True)
        out = []
        for dev, adv in found.values():
            name = adv.local_name or dev.name or ""
            uuids = [u.lower() for u in (adv.service_uuids or [])]
            is_candidate = UUID_SERVICE in uuids or any(
                name.upper().startswith(p.upper()) for p in DEFAULT_NAME_PREFIXES
            )
            if name_filter:
                is_candidate = name_filter.lower() in name.lower() or name_filter.lower() == dev.address.lower()
            if is_candidate:
                out.append((dev, adv.rssi, name))
        out.sort(key=lambda t: t[1], reverse=True)
        return out

    async def connect(self, address_or_device) -> None:
        self._loop = asyncio.get_running_loop()
        await self._stop_writer()
        self._write_lock = asyncio.Lock()
        self._ensure_writer()
        self.client = None
        self._address = getattr(address_or_device, "address", address_or_device)
        if self._connect_fn is not None:
            self.client = await self._connect_fn(address_or_device)
        else:
            # TK5: default Bleak ~10s often times out while ADV is live; 40s matches smoke.
            self.client = BleakClient(
                address_or_device,
                disconnected_callback=self._on_disconnect,
                timeout=40.0,
            )
            await self.client.connect()
        self._address = getattr(self.client, "address", self._address)
        self._log(f"connected: {self._address}")
        try:
            # Walk wrapper chain (e.g. HaBleakClientWrapper ->
            # BleakClientWithServiceCache -> BleakClientBlueZDBus) to reach
            # _acquire_mtu() when the backend needs it to populate mtu_size.
            obj: Any = self.client
            seen: set[int] = set()
            for _ in range(5):
                if obj is None or id(obj) in seen:
                    break
                seen.add(id(obj))
                acquire = getattr(obj, "_acquire_mtu", None)
                if callable(acquire):
                    await acquire()
                    break
                obj = getattr(obj, "_backend", None)
            self._mtu = max(self.client.mtu_size, 23)
        except Exception:
            self._mtu = 23
        self._wwr = self._prefer_wwr
        self._max_wwr_size = None
        try:
            ch = self.client.services.get_characteristic(UUID_WRITE)
            props = set(ch.properties) if ch else set()
            if self._wwr and "write-without-response" not in props:
                self._wwr = False
            elif not self._wwr and "write" not in props and "write-without-response" in props:
                self._wwr = True
            max_wwr = getattr(ch, "max_write_without_response_size", None) if ch else None
            if isinstance(max_wwr, int) and max_wwr >= 20:
                self._max_wwr_size = max_wwr
        except Exception:
            pass
        self._log(
            f"ATT MTU: {self._mtu} max_wwr={self._max_wwr_size} "
            f"chunk={self._chunk_size()} wwr={self._wwr} "
            f"delay={self._wwr_chunk_delay if self._wwr else 0.0:.3f}s"
        )
        self._assembler = rcsp.PacketAssembler()
        self._pending.clear()
        self._auth = None
        self._auth_future = None
        await self.client.start_notify(UUID_NOTIFY, self._on_notify)
        if self._use_auth:
            await self._authenticate()

    async def disconnect(self) -> None:
        await self._stop_writer()
        if self.client and self.client.is_connected:
            try:
                await self.client.stop_notify(UUID_NOTIFY)
            except Exception:
                pass
            await self.client.disconnect()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.disconnect()

    def _chunk_size(self) -> int:
        mtu_chunk = max(self._mtu - 3, 20)
        if self._wwr and self._max_wwr_size is not None:
            # HA/Bleak wrappers can report default mtu_size=23 even when the
            # characteristic already exposes the real negotiated WWR size
            # (e.g. 182 on TK5); do not crush 182 down to 20.
            if self._mtu <= 23 and self._max_wwr_size > 20:
                return self._max_wwr_size
            return max(min(mtu_chunk, self._max_wwr_size), 20)
        return mtu_chunk

    async def _write_raw(self, data: bytes) -> None:
        # Serialize every ATT write so multi-chunk RCSP frames never interleave.
        lock = self._write_lock
        if lock is None:
            lock = asyncio.Lock()
            self._write_lock = lock
        async with lock:
            chunk = self._chunk_size()
            for i in range(0, len(data), chunk):
                await self.client.write_gatt_char(
                    self._write_char, data[i:i + chunk], response=not self._wwr
                )
                if self._wwr and self._wwr_chunk_delay > 0:
                    await asyncio.sleep(self._wwr_chunk_delay)

    def _ensure_writer(self) -> asyncio.Queue[bytes]:
        if self._write_queue is None:
            self._write_queue = asyncio.Queue()
        if self._writer_task is None or self._writer_task.done():
            loop = self._loop or asyncio.get_running_loop()
            self._loop = loop
            self._writer_task = loop.create_task(self._writer_loop())
        return self._write_queue

    async def _writer_loop(self) -> None:
        queue = self._write_queue
        if queue is None:
            return
        while True:
            data = await queue.get()
            try:
                await self._write_raw(data)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._log(f"write failed: {e!r}")
                self._fail_transfer(e)
                if self._auth_future and not self._auth_future.done():
                    self._auth_future.set_exception(e)
            finally:
                queue.task_done()

    async def _drain_writes(self, timeout: float = 15.0) -> None:
        queue = self._write_queue
        if queue is None:
            return
        await asyncio.wait_for(queue.join(), timeout=timeout)

    async def _stop_writer(self) -> None:
        task = self._writer_task
        self._writer_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._write_queue = None

    def _schedule_write(self, data: bytes) -> None:
        self._ensure_writer().put_nowait(data)

    def on_disconnect(self, client: Any = None) -> None:
        # Ignore late callbacks from a prior pass's client after reconnect.
        if client is not None and self.client is not None and client is not self.client:
            return
        self._log("BLE disconnected")
        if self._transfer_done and not self._transfer_done.done():
            self._fail_transfer(OtaError("BLE disconnected during transfer"))
        if self._auth_future and not self._auth_future.done():
            self._auth_future.set_exception(OtaError("BLE disconnected during auth"))
        for sn, fut in list(self._pending.items()):
            self._pending.pop(sn, None)
            if not fut.done():
                fut.set_exception(OtaError("BLE disconnected"))

    def _on_disconnect(self, client: Any = None) -> None:
        self.on_disconnect(client)

    def _next_sn(self) -> int:
        self._sn = (self._sn % 255) + 1
        return self._sn

    def _on_notify(self, _char, data: bytearray) -> None:
        data = bytes(data)
        if self._auth is not None and not self._auth.authenticated and RcspAuthSession.is_auth_data(data):
            try:
                reply = self._auth.handle(data)
            except Exception as e:
                self._fail_transfer(e)
                fut = self._auth_future
                if fut and not fut.done():
                    fut.set_exception(e)
                return
            if reply is not None:
                self._schedule_write(reply)
            if self._auth.authenticated:
                fut = self._auth_future
                if fut and not fut.done():
                    fut.set_result(True)
            return
        pkts = self._assembler.feed(data)

        def _rank(p: rcsp.Packet) -> int:
            if p.opcode == rcsp.CMD_OTA_NOTIFY_UPDATE_CONTENT_SIZE:
                return 0
            if p.opcode == rcsp.CMD_OTA_SEND_FIRMWARE_UPDATE_BLOCK:
                off, ln = rcsp.parse_block_request(p.param) if p.param else (0, 0)
                if off == 0 and ln == 0:
                    return 2
                return 1
            return 1

        for pkt in sorted(pkts, key=_rank):
            self._dispatch(pkt)

    def _dispatch(self, pkt: rcsp.Packet) -> None:
        if pkt.is_response:
            fut = self._pending.pop(pkt.sn, None)
            if fut and not fut.done():
                fut.set_result(pkt)
            return
        if pkt.opcode == rcsp.CMD_OTA_SEND_FIRMWARE_UPDATE_BLOCK:
            self._handle_block_request(pkt)
        elif pkt.opcode == rcsp.CMD_OTA_NOTIFY_UPDATE_CONTENT_SIZE:
            self._handle_content_size(pkt)
        elif pkt.opcode == rcsp.CMD_SETTINGS_COMMUNICATION_MTU:
            self._schedule_write(
                rcsp.build_response(pkt.opcode, pkt.sn, status=0, param=pkt.param))

    def _handle_block_request(self, pkt: rcsp.Packet) -> None:
        self._transfer_started = True
        offset, length = rcsp.parse_block_request(pkt.param)
        if offset == 0 and length == 0:
            self._log(f"E5 done signal (offset=0 len=0) after sent={self._sent}")
            self._schedule_write(rcsp.build_response(pkt.opcode, pkt.sn, status=0))
            # Do not delay E6 — waiting for a late E8 after 0,0 loses the status
            # reply (upgrade14: 25s wait → "no status" → false loader hunt).
            if self._transfer_done and not self._transfer_done.done():
                self._transfer_done.set_result(True)
            return
        # Honor the device-requested length exactly. Short replies abort the
        # loader (seen as E5 0,0 after ~2 blocks + E6 status 4). Large frames
        # are still ATT-chunked in _write_raw by mtu-3.
        end = offset + length
        if end > len(self._ufw):
            self._fail_transfer(OtaError(
                f"device requested [{offset}:{end}] beyond ufw ({len(self._ufw)} bytes)"))
            self._schedule_write(rcsp.build_response(pkt.opcode, pkt.sn, status=1))
            return
        block = self._ufw[offset:end]
        self._sent += length
        # Log every request until E8; short-stage stalls hide behind the old throttle.
        if not self._content_size or self._sent % 4096 < length:
            self._log(f"E5 req offset={offset} len={length} sent={self._sent}")
        self._progress(min(self._sent, self._content_size or self._sent),
                       self._content_size or len(self._ufw))
        self._schedule_write(
            rcsp.build_response(pkt.opcode, pkt.sn, status=0, param=block))

    def _handle_content_size(self, pkt: rcsp.Packet) -> None:
        self._transfer_started = True
        size, progress = rcsp.parse_content_size(pkt.param)
        self._content_size = size
        self._sent = progress
        self._log(f"content size = {size} bytes, resume at {progress}")
        self._schedule_write(rcsp.build_response(pkt.opcode, pkt.sn, status=0))

    def _fail_transfer(self, exc: Exception) -> None:
        self._transfer_error = exc
        if self._transfer_done and not self._transfer_done.done():
            self._transfer_done.set_exception(exc)

    async def _command(self, opcode: int, param: bytes = b"", timeout: float = 8.0) -> rcsp.Packet:
        sn = self._next_sn()
        fut = self._loop.create_future()
        self._pending[sn] = fut
        await self._write_raw(rcsp.build_command(opcode, sn, param))
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            self._pending.pop(sn, None)
            raise OtaError(f"timeout waiting for response to opcode 0x{opcode:02X}")

    async def _authenticate(self, timeout: float = 20.0) -> None:
        if self._emu is None:
            if self._auth_backend is None:
                raise OtaError("auth backend missing")
            self._emu = AuthEmulator(self._auth_backend)
        self._auth = RcspAuthSession(self._emu)
        self._auth_future = self._loop.create_future()
        self._log("authenticating (JieLi RCSP mutual challenge/response)...")
        await self._write_raw(self._auth.initial_message())
        try:
            await asyncio.wait_for(self._auth_future, timeout)
            await self._drain_writes(timeout=5.0)
        except asyncio.TimeoutError:
            raise OtaError(
                "auth timed out. The device may not require auth (try --no-auth), "
                "or the link key differs from this firmware's default.")
        self._log("auth OK")

    _auth_future: Optional[asyncio.Future] = None

    async def get_target_info(self) -> rcsp.TargetInfo:
        resp = await self._command(rcsp.CMD_GET_TARGET_INFO, rcsp.get_target_info_param())
        self.last_target_info_raw = resp.param
        return rcsp.parse_target_info(resp.param)

    last_target_info_raw: bytes = b""

    async def upgrade(
        self,
        ufw: bytes,
        progress_cb: Callable[[int, int], None] = _noop_progress,
        transfer_timeout: float = 600.0,
        max_reconnects: int = 3,
    ) -> str:
        if len(ufw) < 64:
            raise OtaError("ufw file too small to be valid")
        self._ufw = ufw
        self._progress = progress_cb

        info = await self.get_target_info()
        single = not info.support_double_backup
        self._log(f"device: fw={info.firmware_version_name or 'n/a'} sdk={info.sdk_type} "
                  f"backup={'single' if single else 'double'} "
                  f"needBootLoader={info.need_boot_loader} rcsp_mtu={info.communication_mtu} "
                  f"mandatory={info.mandatory_upgrade} request_ota={info.request_ota} "
                  f"ota_way={info.single_backup_ota_way}")
        if single:
            self._log("single-backup: after the transfer the module reboots into its loader; "
                      "the tool will reconnect and resume automatically.")

        pass_no = 0
        reconnects = 0
        while True:
            pass_no += 1
            self._log(f"--- OTA pass {pass_no} ---")
            result = await self._run_ota_pass(transfer_timeout)

            if result == 0:
                self._log("update result: 0 (success)")
                try:
                    await self._command(rcsp.CMD_REBOOT_DEVICE, rcsp.reboot_param(0), timeout=5.0)
                except OtaError:
                    pass
                self._log("done - module rebooting to apply the new BT firmware")
                return "verified"

            # 128 = staged OK → reboot into loader (MAC+1). 9 = JL_OTAResultReconnect
            # → soft reconnect on the *same* app MAC (never hunt MAC+1 for status 9).
            need, prefer_loader, why = prefer_loader_after_status(
                result, content_size=self._content_size, single_backup=single
            )
            if need:
                reconnects += 1
                if reconnects > max_reconnects:
                    raise OtaError(f"gave up after {max_reconnects} reconnect attempts")
                self._log(
                    f"{why}; reconnecting (attempt {reconnects}/{max_reconnects})..."
                )
                await self._reboot_and_reconnect(way=0, prefer_loader=prefer_loader)
                continue

            raise OtaError(
                f"update failed (code {result}: {UPDATE_RESULT.get(result, 'unknown')}; "
                f"pass={pass_no}, sent={self._sent}/{self._content_size}, "
                f"mtu={self._mtu}, wwr={self._wwr})"
            )

    async def _run_ota_pass(self, transfer_timeout: float):
        ufw = self._ufw
        self._sent = 0
        self._content_size = 0
        self._transfer_error = None

        off_resp = await self._command(rcsp.CMD_OTA_GET_DEVICE_UPDATE_FILE_INFO_OFFSET)
        flag_offset = int.from_bytes(off_resp.param[0:4], "big") if len(off_resp.param) >= 4 else 0
        flag_len = int.from_bytes(off_resp.param[4:6], "big") if len(off_resp.param) >= 6 else 0
        if flag_offset == 0 and flag_len == 0:
            flag = bytes([0])
            self._log("file-flag region: none (0,0) -> inquire with priority byte 0x00")
        else:
            flag = ufw[flag_offset:flag_offset + flag_len]
            self._log(f"file-flag region: offset={flag_offset} len={flag_len}")

        inq = await self._command(rcsp.CMD_OTA_INQUIRE_DEVICE_IF_CAN_UPDATE, flag)
        code = inq.param[0] if inq.param else 0xFF
        self._log(f"inquire: {code} ({INQUIRE_RESULT.get(code, 'unknown')})")
        if code == 3:
            raise OtaError("device firmware already up to date")
        if code != 0:
            raise OtaError(f"device refused update: {INQUIRE_RESULT.get(code, code)}")

        self._transfer_done = self._loop.create_future()
        self._transfer_started = False

        enter_sn = self._next_sn()
        enter_fut = self._loop.create_future()
        self._pending[enter_sn] = enter_fut
        await self._write_raw(rcsp.build_command(rcsp.CMD_OTA_ENTER_UPDATE_MODE, enter_sn))
        try:
            enter = await asyncio.wait_for(enter_fut, timeout=6.0)
            eflag = enter.param[0] if enter.param else 0
            if eflag != 0:
                raise OtaError(f"device declined to enter update mode (flag={eflag})")
            self._log("update mode entered; streaming firmware (device-driven)...")
        except asyncio.TimeoutError:
            self._pending.pop(enter_sn, None)
            if not self._transfer_started:
                raise OtaError("no reply to enter-update-mode and no transfer started")
            self._log("update mode entered (no explicit reply; transfer already underway)...")

        try:
            await asyncio.wait_for(self._transfer_done, transfer_timeout)
        except asyncio.TimeoutError:
            raise OtaError("timed out during firmware block transfer")
        if self._transfer_error:
            raise self._transfer_error
        try:
            await self._drain_writes(timeout=15.0)
        except asyncio.TimeoutError:
            raise OtaError("timed out flushing queued OTA responses")
        if self._transfer_error:
            raise self._transfer_error
        self._progress(self._content_size or len(ufw), self._content_size or len(ufw))
        self._log("block transfer complete; querying status...")

        try:
            status = await self._command(rcsp.CMD_OTA_GET_DEVICE_REFRESH_FIRMWARE_STATUS, timeout=15.0)
            return status.param[0] if status.param else 0
        except OtaError:
            return None

    @staticmethod
    def _mac_plus_one(addr: str) -> str:
        return mac_plus_one(addr)

    async def _find_by_address(self, address: str, timeout: float = 8.0):
        if self._find_device_fn is not None:
            return await self._find_device_fn(address, timeout=timeout)
        return await BleakScanner.find_device_by_address(address, timeout=timeout)

    async def _reboot_and_reconnect(self, way: int = 0, settle: float = 5.0,
                                    attempts: int = 10,
                                    prefer_loader: bool = True) -> None:
        app_address = self._address
        loader_address = self._mac_plus_one(app_address) if app_address else None
        # status 128: SWITCH + wait for MAC+1. status 9: soft same-MAC reconnect
        # (no SWITCH — ring stays in app mode; B098 never shows for status 9).
        if prefer_loader:
            try:
                await self._command(
                    rcsp.CMD_SWITCH_DEVICE_REQUEST, bytes([way & 0xFF, 1]), timeout=5.0)
            except Exception:
                pass
            settle = max(settle, 8.0)
        try:
            await self.disconnect()
        except Exception:
            pass
        await asyncio.sleep(settle)
        last_err: Optional[Exception] = None
        for i in range(attempts):
            if prefer_loader and loader_address:
                try:
                    self._log(f"reconnecting to loader {loader_address} ({i + 1}/{attempts})...")
                    dev = await self._find_by_address(loader_address, timeout=8.0)
                    if dev is not None:
                        await self.connect(dev)
                        self._log("reconnected + re-authenticated (loader MAC+1)")
                        return
                except Exception as e:
                    last_err = e
            # Same-MAC / scan path (primary for status 9; fallback for 128)
            try:
                target = app_address
                if prefer_loader:
                    # Prefer direct MAC+1 wait via find_device; fall back to name scan
                    # only when using stock Bleak (HA injects find_device_fn).
                    if self._find_device_fn is None:
                        cands = await self.scan(timeout=8.0, name_filter="TK5")
                        if not cands:
                            cands = await self.scan(timeout=6.0)
                        if cands:
                            def _rank(t):
                                addr = t[0].address.upper()
                                if loader_address and addr == loader_address.upper():
                                    return (0, -t[1])
                                if app_address and addr == str(app_address).upper():
                                    return (2, -t[1])
                                return (1, -t[1])
                            cands.sort(key=_rank)
                            pick = cands[0]
                            if (i < attempts - 2 and app_address
                                    and pick[0].address.upper() == str(app_address).upper()
                                    and len(cands) == 1):
                                self._log(
                                    f"only app MAC {app_address} visible — waiting for loader…"
                                )
                                await asyncio.sleep(settle)
                                continue
                            self._log(
                                f"scan pick {pick[2]} {pick[0].address} rssi={pick[1]}; connecting..."
                            )
                            await self.connect(pick[0])
                            self._log("reconnected + re-authenticated")
                            return
                elif target:
                    self._log(f"soft reconnect to {target} ({i + 1}/{attempts})...")
                    dev = await self._find_by_address(str(target), timeout=8.0)
                    await self.connect(dev or target)
                    self._log("reconnected + re-authenticated (same MAC)")
                    return
            except Exception as e:
                last_err = e
            if prefer_loader and i >= attempts - 2 and app_address:
                try:
                    self._log(f"fallback reconnect to app {app_address} ({i + 1}/{attempts})...")
                    dev = await self._find_by_address(str(app_address), timeout=6.0)
                    await self.connect(dev or app_address)
                    self._log("reconnected + re-authenticated (app MAC fallback)")
                    return
                except Exception as e:
                    last_err = e
            await asyncio.sleep(settle)
        raise OtaError(f"failed to reconnect after reboot: {last_err}")
