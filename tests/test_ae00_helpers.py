"""Pure-unit tests for AE00 auth/OTA helpers (no BLE, no ring flash)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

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
