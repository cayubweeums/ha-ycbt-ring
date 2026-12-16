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
        stubs["ycbt_ring_stub.const"] = const_mod
        stubs["ycbt_ring_stub.sync"] = sync_stub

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
            async with coord.async_ota_session():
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
            async with coord.async_ota_session():
                assert coord.ota_active is True
                raise RuntimeError("boom")
        assert coord.ota_active is False

    asyncio.run(_run())
