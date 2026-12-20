"""Pure-unit tests for AE00 auth/OTA helpers (no BLE, no ring flash)."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "ycbt_ring"


def _load(name: str):
    path = _ROOT / f"{name}.py"
    # Preload deps for relative imports when run outside HA.
    if name == "ae00_auth" and "jl_auth" not in sys.modules:
        _load("jl_auth")
    if name == "ae00_ota":
        if "ae00_rcsp" not in sys.modules:
            _load("ae00_rcsp")
        if "ae00_auth" not in sys.modules:
            _load("ae00_auth")
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    source = path.read_text()
    if name == "ae00_auth":
        source = source.replace("from . import jl_auth", "import jl_auth")
        code = compile(source, str(path), "exec")
        mod.__dict__["__file__"] = str(path)
        exec(code, mod.__dict__)  # noqa: S102 — test harness
        return mod
    if name == "ae00_ota":
        source = source.replace(
            "from . import ae00_rcsp as rcsp", "import ae00_rcsp as rcsp"
        ).replace(
            "from .ae00_auth import AuthBackend, AuthEmulator, RcspAuthSession",
            "from ae00_auth import AuthBackend, AuthEmulator, RcspAuthSession",
        )
        # Bleak is unused by pure helpers under test; stub if missing.
        try:
            import bleak  # noqa: F401
        except ImportError:
            import types

            bleak = types.ModuleType("bleak")

            class _Stub:
                pass

            bleak.BleakClient = _Stub
            bleak.BleakScanner = _Stub
            sys.modules["bleak"] = bleak
        code = compile(source, str(path), "exec")
        mod.__dict__["__file__"] = str(path)
        exec(code, mod.__dict__)  # noqa: S102 — test harness
        return mod
    spec.loader.exec_module(mod)
    return mod


jl_auth = _load("jl_auth")
ae00_auth = _load("ae00_auth")
ae00_ota = _load("ae00_ota")
ae00_rcsp = _load("ae00_rcsp")


def test_python_e1_matches_native_vector() -> None:
    assert ae00_auth.python_vector_matches()
    assert ae00_auth.python_vector_hex() == ae00_auth.NATIVE_VECTOR


def test_resolve_auth_prefers_python_without_so(tmp_path: Path) -> None:
    backend = ae00_auth.resolve_auth_backend(tmp_path)
    assert backend.name == "python"
    assert backend.so_path is None
    assert backend.e1(bytes(range(16))).hex() == ae00_auth.NATIVE_VECTOR


def test_byo_so_candidates_order(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv(ae00_auth.BYO_SO_ENV, raising=False)
    cands = ae00_auth.byo_so_candidates(tmp_path)
    assert cands[0] == tmp_path / "ycbt_ring" / "libjl_ota_auth.so"
    assert cands[1] == tmp_path / "libjl_ota_auth.so"


def test_mac_plus_one() -> None:
    assert ae00_ota.mac_plus_one("07:32:00:0E:B0:97") == "07:32:00:0E:B0:98"
    assert ae00_ota.mac_plus_one("AA:BB:CC:DD:EE:FF") == "AA:BB:CC:DD:EF:00"


def test_prefer_loader_status_128() -> None:
    need, prefer, why = ae00_ota.prefer_loader_after_status(
        128, content_size=67928, single_backup=True
    )
    assert need is True
    assert prefer is True
    assert "128" in why


def test_prefer_loader_status_9_same_mac() -> None:
    need, prefer, why = ae00_ota.prefer_loader_after_status(
        9, content_size=3200, single_backup=True
    )
    assert need is True
    assert prefer is False
    assert "9" in why


def test_prefer_loader_success_no_reconnect() -> None:
    need, prefer, why = ae00_ota.prefer_loader_after_status(
        0, content_size=299008, single_backup=True
    )
    assert need is False
    assert prefer is False
    assert why == ""


def test_rcsp_block_request_roundtrip() -> None:
    # Device E5 request: offset + length big-endian.
    param = (0).to_bytes(4, "big") + (512).to_bytes(2, "big")
    off, ln = ae00_rcsp.parse_block_request(param)
    assert off == 0
    assert ln == 512


def test_auth_encrypt17_prefix() -> None:
    backend = ae00_auth.resolve_auth_backend(Path("/tmp"))
    msg = bytes([0x00]) + bytes(range(16))
    enc = backend.encrypt17(msg)
    assert len(enc) == 17
    assert enc[0] == 0x01
    assert enc[1:].hex() == ae00_auth.NATIVE_VECTOR


def test_on_disconnect_fails_active_futures() -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        ota = ae00_ota.AnytoneBtOta()
        active_client = object()
        ota.client = active_client
        ota._transfer_done = loop.create_future()
        ota._auth_future = loop.create_future()
        pending = loop.create_future()
        ota._pending[7] = pending

        ota.on_disconnect(active_client)

        with pytest.raises(ae00_ota.OtaError, match="during transfer"):
            ota._transfer_done.result()
        with pytest.raises(ae00_ota.OtaError, match="during auth"):
            ota._auth_future.result()
        with pytest.raises(ae00_ota.OtaError, match="BLE disconnected"):
            pending.result()
        assert 7 not in ota._pending

    asyncio.run(_run())


def test_on_disconnect_ignores_stale_client() -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        ota = ae00_ota.AnytoneBtOta()
        stale_client = object()
        active_client = object()
        ota.client = active_client
        ota._transfer_done = loop.create_future()

        ota.on_disconnect(stale_client)
        assert not ota._transfer_done.done()

        ota.on_disconnect(active_client)
        assert ota._transfer_done.done()
        with pytest.raises(ae00_ota.OtaError, match="during transfer"):
            ota._transfer_done.result()

    asyncio.run(_run())


def _load_with_ha_stubs(monkeypatch, module_name: str):
    """Load an HA-dependent submodule (ae00_flash / coordinator) with minimal stubs."""
    ha = types.ModuleType("homeassistant")
    ha_comp = types.ModuleType("homeassistant.components")
    ha_bt = types.ModuleType("homeassistant.components.bluetooth")
    ha_core = types.ModuleType("homeassistant.core")
    ha_core.HomeAssistant = object
    ha_helpers = types.ModuleType("homeassistant.helpers")
    ha_dr = types.ModuleType("homeassistant.helpers.device_registry")
    ha_dr.format_mac = lambda addr: addr.lower()
    ha_storage = types.ModuleType("homeassistant.helpers.storage")

    class _FakeStore:
        def __init__(self, *args, **kwargs):
            self._data = None

        async def async_load(self):
            return self._data

        async def async_save(self, data):
            self._data = data

    ha_storage.Store = _FakeStore
    ha_uc = types.ModuleType("homeassistant.helpers.update_coordinator")

    class _FakeCoordinator:
        def __class_getitem__(cls, _item):
            return cls

        def __init__(self, hass, logger, *, name, update_interval):
            self.hass = hass
            self.logger = logger
            self.name = name
            self.update_interval = update_interval
            self.data = None

    class _FakeUpdateFailed(Exception):
        pass

    ha_uc.DataUpdateCoordinator = _FakeCoordinator
    ha_uc.UpdateFailed = _FakeUpdateFailed
    ha_util = types.ModuleType("homeassistant.util")
    ha_dt = types.ModuleType("homeassistant.util.dt")
    from datetime import datetime, timezone

    ha_dt.now = lambda: datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    ha_comp.bluetooth = ha_bt
    ha_util.dt = ha_dt

    brc = types.ModuleType("bleak_retry_connector")
    brc.BleakClientWithServiceCache = object
    brc.establish_connection = None

    pkg = types.ModuleType("ycbt_ring_stub")
    pkg.__path__ = [str(_ROOT)]

    stubs = {
        "homeassistant": ha,
        "homeassistant.components": ha_comp,
        "homeassistant.components.bluetooth": ha_bt,
        "homeassistant.core": ha_core,
        "homeassistant.helpers": ha_helpers,
        "homeassistant.helpers.device_registry": ha_dr,
        "homeassistant.helpers.storage": ha_storage,
        "homeassistant.helpers.update_coordinator": ha_uc,
        "homeassistant.util": ha_util,
        "homeassistant.util.dt": ha_dt,
        "bleak_retry_connector": brc,
        "ycbt_ring_stub": pkg,
        "ycbt_ring_stub.jl_auth": jl_auth,
        "ycbt_ring_stub.ae00_auth": ae00_auth,
        "ycbt_ring_stub.ae00_rcsp": ae00_rcsp,
        "ycbt_ring_stub.ae00_ota": ae00_ota,
    }
    if module_name == "coordinator":
        const_spec = importlib.util.spec_from_file_location(
            "ycbt_ring_stub.const", _ROOT / "const.py"
        )
        assert const_spec and const_spec.loader
        const_mod = importlib.util.module_from_spec(const_spec)
        const_spec.loader.exec_module(const_mod)
        sync_stub = types.ModuleType("ycbt_ring_stub.sync")
        sync_stub.collect_metrics = None
        scoring_spec = importlib.util.spec_from_file_location(
            "ycbt_ring_stub.scoring", _ROOT / "scoring.py"
        )
        assert scoring_spec and scoring_spec.loader
        scoring_mod = importlib.util.module_from_spec(scoring_spec)
        scoring_spec.loader.exec_module(scoring_mod)
        stubs["ycbt_ring_stub.const"] = const_mod
        stubs["ycbt_ring_stub.sync"] = sync_stub
        stubs["ycbt_ring_stub.scoring"] = scoring_mod

    for key, mod in stubs.items():
        monkeypatch.setitem(sys.modules, key, mod)

    full_name = f"ycbt_ring_stub.{module_name}"
    spec = importlib.util.spec_from_file_location(full_name, _ROOT / f"{module_name}.py")
    assert spec and spec.loader
    loaded = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, full_name, loaded)
    spec.loader.exec_module(loaded)
    return loaded, ha_bt, brc


def test_ae00_flash_wires_disconnected_callback(tmp_path: Path, monkeypatch) -> None:
    ae00_flash, ha_bt, _brc = _load_with_ha_stubs(monkeypatch, "ae00_flash")

    ufw = tmp_path / "fw.ufw"
    ufw.write_bytes(b"\xAA" * 128)
    captured: dict[str, object] = {}

    class _FakeBleDevice:
        address = "07:32:00:0E:B0:97"
        name = "TK5"
        rssi = -55

    class _FakeClient:
        address = "07:32:00:0E:B0:97"
        is_connected = True
        mtu_size = 247

        class services:
            @staticmethod
            def get_characteristic(_uuid):
                return None

        async def start_notify(self, _uuid, _cb):
            return None

        async def stop_notify(self, _uuid):
            return None

        async def disconnect(self):
            self.is_connected = False

    fake_client = _FakeClient()

    async def _fake_establish(_cls, _dev, _name, *, disconnected_callback=None, **_kw):
        captured["cb"] = disconnected_callback
        return fake_client

    async def _fake_auth(self, timeout: float = 20.0):
        return None

    async def _fake_upgrade(self, _ufw, **_kw):
        self._transfer_done = asyncio.get_running_loop().create_future()
        cb = captured.get("cb")
        assert callable(cb)
        cb(fake_client)
        await self._transfer_done

    async def _fast_sleep(_s: float) -> None:
        return None

    ha_bt.async_ble_device_from_address = lambda _hass, _addr, connectable=True: _FakeBleDevice()
    monkeypatch.setattr(ae00_flash, "establish_connection", _fake_establish)
    monkeypatch.setattr(ae00_flash.asyncio, "sleep", _fast_sleep)
    monkeypatch.setattr(ae00_ota.AnytoneBtOta, "_authenticate", _fake_auth)
    monkeypatch.setattr(ae00_ota.AnytoneBtOta, "upgrade", _fake_upgrade)

    class _FakeHass:
        class config:
            @staticmethod
            def path():
                return str(tmp_path)

    with pytest.raises(ae00_ota.OtaError, match="during transfer"):
        asyncio.run(
            ae00_flash.async_flash_ufw(
                _FakeHass(),
                address="07:32:00:0E:B0:97",
                ufw_path=ufw,
            )
        )
    assert callable(captured.get("cb"))


def test_coordinator_ota_session_pauses_polls_and_waits_for_inflight(monkeypatch) -> None:
    coord_mod, _ha_bt, _brc = _load_with_ha_stubs(monkeypatch, "coordinator")

    async def _run() -> None:
        coord = coord_mod.YcbtRingCoordinator(
            hass=object(),
            address="07:32:00:0E:B0:97",
            name="TK5",
        )
        coord.data = {"battery": 88, "firmware": "1.22"}

        poll_started = asyncio.Event()
        allow_poll_finish = asyncio.Event()
        poll_calls = 0

        async def _fake_poll_locked():
            nonlocal poll_calls
            poll_calls += 1
            poll_started.set()
            await allow_poll_finish.wait()
            return {"battery": 90, "firmware": "1.22"}

        coord._async_poll_locked = _fake_poll_locked

        # 1. Start an in-flight BLE poll, then request an OTA session.
        inflight = asyncio.create_task(coord._async_update_data())
        await poll_started.wait()

        ota_entered = asyncio.Event()
        ota_release = asyncio.Event()

        async def _run_ota():
            async with coord.async_ota_session(settle_after_poll=0.0):
                ota_entered.set()
                await ota_release.wait()

        ota_task = asyncio.create_task(_run_ota())
        await asyncio.sleep(0)
        # OTA must wait until the in-flight poll releases _ble_lock.
        assert coord.ota_active is True
        assert not ota_entered.is_set()

        # Finish the in-flight poll -> OTA immediately enters.
        allow_poll_finish.set()
        res1 = await inflight
        assert res1["battery"] == 90
        coord.data = res1
        await ota_entered.wait()

        # 2. Scheduled poll during OTA skips BLE without calling _async_poll_locked.
        skipped = await coord._async_update_data()
        assert skipped == {"battery": 90, "firmware": "1.22"}
        assert poll_calls == 1

        # 3. Leaving OTA resumes normal polling.
        ota_release.set()
        await ota_task
        assert coord.ota_active is False

        res2 = await coord._async_update_data()
        assert res2["battery"] == 90
        assert poll_calls == 2

        # 4. OTA session still clears ota_active on exception.
        with pytest.raises(RuntimeError, match="boom"):
            async with coord.async_ota_session(settle_after_poll=0.0):
                assert coord.ota_active is True
                raise RuntimeError("boom")
        assert coord.ota_active is False

    asyncio.run(_run())


def test_coordinator_ota_session_settles_only_when_poll_contended(monkeypatch) -> None:
    coord_mod, _ha_bt, _brc = _load_with_ha_stubs(monkeypatch, "coordinator")
    sleeps: list[float] = []
    orig_sleep = asyncio.sleep

    async def _rec_sleep(delay: float) -> None:
        if delay > 0:
            sleeps.append(delay)
        await orig_sleep(0)

    monkeypatch.setattr(coord_mod.asyncio, "sleep", _rec_sleep)

    async def _run() -> None:
        coord = coord_mod.YcbtRingCoordinator(
            hass=object(),
            address="07:32:00:0E:B0:97",
            name="TK5",
        )
        # Uncontended: no settle sleep needed.
        async with coord.async_ota_session(settle_after_poll=1.5):
            pass
        assert sleeps == []

        # Contended: waits for lock and sleeps once so ring BLE can settle.
        await coord._ble_lock.acquire()

        async def _enter():
            async with coord.async_ota_session(settle_after_poll=1.5):
                return coord.ota_active

        task = asyncio.create_task(_enter())
        await orig_sleep(0)
        coord._ble_lock.release()
        assert await task is True
        assert sleeps == [1.5]

    asyncio.run(_run())


def test_wwr_chunk_pacing_and_per_connection_reset(monkeypatch) -> None:
    sleeps: list[float] = []
    orig_sleep = asyncio.sleep

    async def _rec_sleep(delay: float) -> None:
        if delay > 0:
            sleeps.append(delay)
        await orig_sleep(0)

    monkeypatch.setattr(ae00_ota.asyncio, "sleep", _rec_sleep)

    class _FakeChar:
        def __init__(self, props: list[str], max_wwr: int | None = None):
            self.properties = props
            self.max_write_without_response_size = max_wwr

    class _FakeClient:
        def __init__(self, props: list[str], mtu: int = 247, max_wwr: int | None = None):
            self.address = "07:32:00:0E:B0:97"
            self.is_connected = True
            self.mtu_size = mtu
            self.writes: list[tuple[bytes, bool]] = []
            self._ch = _FakeChar(props, max_wwr)

            class _Services:
                def __init__(self, ch):
                    self._ch = ch

                def get_characteristic(self, _uuid):
                    return self._ch

            self.services = _Services(self._ch)

        async def start_notify(self, _uuid, _cb):
            return None

        async def stop_notify(self, _uuid):
            return None

        async def disconnect(self):
            self.is_connected = False

        async def write_gatt_char(self, _uuid, data: bytes, response: bool = True):
            self.writes.append((bytes(data), response))

    async def _run() -> None:
        # 1. TK5-like WWR-only AE01 with max_write_without_response_size=182.
        c1 = _FakeClient(["write-without-response"], mtu=247, max_wwr=182)

        async def _connect1(_dev):
            return c1

        ota = ae00_ota.AnytoneBtOta(
            use_auth=False,
            write_without_response=False,
            connect_fn=_connect1,
            wwr_chunk_delay=0.02,
        )
        await ota.connect("07:32:00:0E:B0:97")
        assert ota._wwr is True
        assert ota._chunk_size() == 182

        payload = bytes(range(256)) * 2 + b"\xaa" * 10  # 522B E5-sized frame -> 3 chunks
        await ota._write_raw(payload)
        assert [len(w[0]) for w in c1.writes] == [182, 182, 158]
        assert all(w[1] is False for w in c1.writes)
        assert sleeps == [0.02, 0.02, 0.02]
        await ota.disconnect()

        # 2. Reconnect to a client whose AE01 supports write-with-response:
        #    _wwr must reset back to _prefer_wwr (False) and skip WWR sleeps.
        sleeps.clear()
        c2 = _FakeClient(["write", "write-without-response"], mtu=247, max_wwr=182)

        async def _connect2(_dev):
            return c2

        ota._connect_fn = _connect2
        await ota.connect("07:32:00:0E:B0:98")
        assert ota._wwr is False
        assert ota._chunk_size() == 244
        await ota._write_raw(payload)
        assert [len(w[0]) for w in c2.writes] == [244, 244, 34]
        assert all(w[1] is True for w in c2.writes)
        assert sleeps == []
        await ota.disconnect()

    asyncio.run(_run())


def test_fifo_writer_drains_pipelined_e5_before_e6_and_decodes_code4() -> None:
    """Pipelined E5 replies + E5(0,0) ACK must all flush FIFO before E6 is sent."""

    class _FakeChar:
        properties = ["write-without-response"]
        max_write_without_response_size = 244

    class _FakeRingClient:
        def __init__(self):
            self.address = "07:32:00:0E:B0:97"
            self.is_connected = True
            self.mtu_size = 247
            self.notify_cb = None
            self.rx_asm = ae00_rcsp.PacketAssembler()
            self.received_pkts: list[ae00_rcsp.Packet] = []

            class _Services:
                @staticmethod
                def get_characteristic(_uuid):
                    return _FakeChar()

            self.services = _Services()

        async def start_notify(self, _uuid, cb):
            self.notify_cb = cb

        async def stop_notify(self, _uuid):
            return None

        async def disconnect(self):
            self.is_connected = False

        async def write_gatt_char(self, _uuid, data: bytes, response: bool = True):
            # Yield so concurrent tasks would interleave if FIFO queue were missing.
            await asyncio.sleep(0)
            for pkt in self.rx_asm.feed(bytes(data)):
                self.received_pkts.append(pkt)
                self._respond(pkt)

        def _respond(self, pkt: ae00_rcsp.Packet) -> None:
            if pkt.is_response:
                return
            if pkt.opcode == ae00_rcsp.CMD_GET_TARGET_INFO:
                # Minimal single-backup TargetInfo TLV (type 8: double=0, boot=1, way=0)
                tlv = bytes([4, 8, 0, 1, 0])
                self._notify(ae00_rcsp.build_response(pkt.opcode, pkt.sn, 0, tlv))
            elif pkt.opcode == ae00_rcsp.CMD_OTA_GET_DEVICE_UPDATE_FILE_INFO_OFFSET:
                self._notify(ae00_rcsp.build_response(pkt.opcode, pkt.sn, 0, bytes(6)))
            elif pkt.opcode == ae00_rcsp.CMD_OTA_INQUIRE_DEVICE_IF_CAN_UPDATE:
                self._notify(ae00_rcsp.build_response(pkt.opcode, pkt.sn, 0, bytes([0])))
            elif pkt.opcode == ae00_rcsp.CMD_OTA_ENTER_UPDATE_MODE:
                self._notify(ae00_rcsp.build_response(pkt.opcode, pkt.sn, 0, bytes([0])))
                # Send E8 + TWO pipelined 512B E5 requests + E5(0,0) back-to-back.
                self._notify(
                    ae00_rcsp.build_command(
                        ae00_rcsp.CMD_OTA_NOTIFY_UPDATE_CONTENT_SIZE,
                        10,
                        (1024).to_bytes(4, "big") + (0).to_bytes(4, "big"),
                    )
                )
                self._notify(
                    ae00_rcsp.build_command(
                        ae00_rcsp.CMD_OTA_SEND_FIRMWARE_UPDATE_BLOCK,
                        11,
                        (0).to_bytes(4, "big") + (512).to_bytes(2, "big"),
                    )
                )
                self._notify(
                    ae00_rcsp.build_command(
                        ae00_rcsp.CMD_OTA_SEND_FIRMWARE_UPDATE_BLOCK,
                        12,
                        (512).to_bytes(4, "big") + (512).to_bytes(2, "big"),
                    )
                )
                self._notify(
                    ae00_rcsp.build_command(
                        ae00_rcsp.CMD_OTA_SEND_FIRMWARE_UPDATE_BLOCK,
                        13,
                        bytes(6),
                    )
                )
            elif pkt.opcode == ae00_rcsp.CMD_OTA_GET_DEVICE_REFRESH_FIRMWARE_STATUS:
                self._notify(ae00_rcsp.build_response(pkt.opcode, pkt.sn, 0, bytes([4])))

        def _notify(self, frame: bytes) -> None:
            assert self.notify_cb is not None
            self.notify_cb(None, bytearray(frame))

    async def _run() -> None:
        ring = _FakeRingClient()

        async def _connect(_dev):
            return ring

        ota = ae00_ota.AnytoneBtOta(
            use_auth=False,
            write_without_response=False,
            connect_fn=_connect,
            wwr_chunk_delay=0.0,
        )
        ufw = bytes(i & 0xFF for i in range(1024))
        await ota.connect("07:32:00:0E:B0:97")
        with pytest.raises(ae00_ota.OtaError) as exc_info:
            await ota.upgrade(ufw)
        await ota.disconnect()

        # Verify decoded code 4 + diagnostic metadata.
        msg = str(exc_info.value)
        assert "code 4: remote file read / transfer verification failed" in msg
        assert "pass=1" in msg
        assert "sent=1024/1024" in msg
        assert "mtu=247" in msg
        assert "wwr=True" in msg

        # Verify strict FIFO order: E8(sn=10), E5(sn=11, 512B), E5(sn=12, 512B),
        # E5(sn=13, 0B) MUST all precede E6!
        tail = [(p.opcode, p.is_response, p.sn, len(p.param)) for p in ring.received_pkts[-5:]]
        assert tail == [
            (ae00_rcsp.CMD_OTA_NOTIFY_UPDATE_CONTENT_SIZE, True, 10, 0),
            (ae00_rcsp.CMD_OTA_SEND_FIRMWARE_UPDATE_BLOCK, True, 11, 512),
            (ae00_rcsp.CMD_OTA_SEND_FIRMWARE_UPDATE_BLOCK, True, 12, 512),
            (ae00_rcsp.CMD_OTA_SEND_FIRMWARE_UPDATE_BLOCK, True, 13, 0),
            (ae00_rcsp.CMD_OTA_GET_DEVICE_REFRESH_FIRMWARE_STATUS, False, tail[-1][2], 0),
        ]

    asyncio.run(_run())


def test_wrapped_client_acquire_mtu_and_default_mtu23_max_wwr_fallback() -> None:
    """HA wraps BleakClient (HaBleakClientWrapper -> BleakClientWithServiceCache -> backend).

    1. connect() must walk nested _backend wrappers to call _acquire_mtu().
    2. If mtu_size still reports default 23 while max_write_without_response_size
       is > 20 (e.g. 182 on TK5), _chunk_size() must use max_wwr instead of 20.
    """

    class _FakeChar:
        def __init__(self, max_wwr: int | None):
            self.properties = ["write-without-response"]
            self.max_write_without_response_size = max_wwr

    class _FakeServices:
        def __init__(self, ch):
            self._ch = ch

        def get_characteristic(self, _uuid):
            return self._ch

    class _DeepBackend:
        def __init__(self, acquired_mtu: int):
            self.acquired = False
            self._acquired_mtu = acquired_mtu
            self.mtu = 23

        async def _acquire_mtu(self):
            self.acquired = True
            self.mtu = self._acquired_mtu

    class _MidWrapper:
        def __init__(self, backend):
            self._backend = backend

    class _OuterHaWrapper:
        def __init__(self, deep: _DeepBackend | None, *, static_mtu: int = 23, max_wwr: int | None = None):
            self.address = "07:32:00:0E:B0:97"
            self.is_connected = True
            self._deep = deep
            self._static_mtu = static_mtu
            self._backend = _MidWrapper(deep) if deep is not None else None
            self.services = _FakeServices(_FakeChar(max_wwr))
            self.writes: list[bytes] = []

        @property
        def mtu_size(self) -> int:
            return self._deep.mtu if self._deep is not None else self._static_mtu

        async def start_notify(self, _uuid, _cb):
            return None

        async def stop_notify(self, _uuid):
            return None

        async def disconnect(self):
            self.is_connected = False

        async def write_gatt_char(self, _uuid, data: bytes, response: bool = True):
            self.writes.append(bytes(data))

    async def _run() -> None:
        # Case 1: Deep BlueZ backend behind two HA wrappers acquires MTU=185.
        deep = _DeepBackend(acquired_mtu=185)
        wrapped = _OuterHaWrapper(deep, max_wwr=182)
        ota = ae00_ota.AnytoneBtOta(
            use_auth=False,
            write_without_response=False,
            connect_fn=lambda _d: asyncio.sleep(0, result=wrapped),
            wwr_chunk_delay=0.0,
        )
        await ota.connect("07:32:00:0E:B0:97")
        assert deep.acquired is True
        assert ota._mtu == 185
        assert ota._chunk_size() == 182
        await ota._write_raw(b"\x55" * 521)
        assert [len(w) for w in wrapped.writes] == [182, 182, 157]
        await ota.disconnect()

        # Case 2: No _acquire_mtu (mtu_size stays 23), but characteristic reports
        # negotiated max_write_without_response_size=182 -> still 3 chunks, not 27!
        no_acq = _OuterHaWrapper(None, static_mtu=23, max_wwr=182)
        ota._connect_fn = lambda _d: asyncio.sleep(0, result=no_acq)
        await ota.connect("07:32:00:0E:B0:97")
        assert ota._mtu == 23
        assert ota._chunk_size() == 182
        await ota._write_raw(b"\x55" * 521)
        assert [len(w) for w in no_acq.writes] == [182, 182, 157]
        await ota.disconnect()

        # Case 3: Genuine MTU=23 link (max_wwr=20) -> 20B chunks.
        small = _OuterHaWrapper(None, static_mtu=23, max_wwr=20)
        ota._connect_fn = lambda _d: asyncio.sleep(0, result=small)
        await ota.connect("07:32:00:0E:B0:97")
        assert ota._chunk_size() == 20
        await ota.disconnect()

    asyncio.run(_run())


def test_ae00_flash_uses_executor_for_ufw_read(monkeypatch, tmp_path) -> None:
    """async_flash_ufw must read the .ufw via hass.async_add_executor_job (no event-loop I/O)."""
    ae00_flash, ha_bt, _brc = _load_with_ha_stubs(monkeypatch, "ae00_flash")
    ufw = tmp_path / "fw.ufw"
    ufw.write_bytes(b"\x00" * 128)
    executor_calls: list[str] = []

    class _FakeHass:
        class config:
            @staticmethod
            def path():
                return str(tmp_path)

        async def async_add_executor_job(self, func, *args):
            executor_calls.append(getattr(func, "__name__", repr(func)))
            return func(*args)

    ha_bt.async_ble_device_from_address = lambda _hass, _addr, connectable=True: None

    async def _fast_sleep(_s: float) -> None:
        return None

    async def _no_adv(_hass, address: str, *, timeout: float = 25.0):
        raise ae00_ota.OtaError(f"not advertising: {address}")

    monkeypatch.setattr(ae00_flash.asyncio, "sleep", _fast_sleep)
    monkeypatch.setattr(ae00_flash, "_wait_for_adv", _no_adv)

    # Fails cleanly at _wait_for_adv after loading UFW through executor.
    with pytest.raises(ae00_ota.OtaError, match="not advertising"):
        asyncio.run(
            ae00_flash.async_flash_ufw(
                _FakeHass(),
                address="07:32:00:0E:B0:97",
                ufw_path=ufw,
                transfer_timeout=1.0,
            )
        )
    assert executor_calls == ["_read_ufw_bytes"]
