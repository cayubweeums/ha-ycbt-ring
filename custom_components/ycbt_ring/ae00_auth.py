"""AE00 RCSP mutual-auth backends for in-HA flash.

Prefer pure-Python ``jl_auth.function_E1test`` when the offline vector matches
the host-proven native digest. Optionally load a user-supplied
``libjl_ota_auth.so`` (BYO — never redistributed) from the HA config dir.
"""

from __future__ import annotations

import ctypes
import logging
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

from . import jl_auth

_LOGGER = logging.getLogger(__name__)

NATIVE_VECTOR = "e5807e887bde07630b4d0e715b3e8991"
INPUT_00_0F = bytes(range(16))
MAGIC = bytes(jl_auth.MAGIC)
STATIC = bytes(jl_auth.STATIC_KEY)
AUTH_OK = bytes([0x02, 0x70, 0x61, 0x73, 0x73])  # 02||"pass"

# Relative to HA config path (e.g. /config on HA OS).
BYO_SO_RELATIVE = Path("ycbt_ring") / "libjl_ota_auth.so"
BYO_SO_ENV = "YCBT_JL_OTA_AUTH_SO"


class AuthUnavailableError(RuntimeError):
    """No portable E1 backend matches the host-proven vector."""

    code = "ae00_auth_unavailable"


class E1Fn(Protocol):
    def __call__(self, inp: bytes) -> bytes: ...


def e1_python(inp: bytes) -> bytes:
    if len(inp) != 16:
        raise ValueError("input must be 16 bytes")
    out = [0] * 16
    jl_auth.function_E1test(
        list(jl_auth.MAGIC), list(inp), list(jl_auth.STATIC_KEY), out
    )
    return bytes(out)


def python_vector_hex() -> str:
    return e1_python(INPUT_00_0F).hex()


def python_vector_matches() -> bool:
    return python_vector_hex() == NATIVE_VECTOR


def byo_so_candidates(config_dir: Path | str) -> list[Path]:
    """Ordered search paths for a user-supplied libjl_ota_auth.so."""
    out: list[Path] = []
    env = os.environ.get(BYO_SO_ENV)
    if env:
        out.append(Path(env))
    root = Path(config_dir)
    out.append(root / BYO_SO_RELATIVE)
    out.append(root / "libjl_ota_auth.so")
    # Dedup while preserving order.
    seen: set[str] = set()
    uniq: list[Path] = []
    for p in out:
        key = str(p.resolve()) if p.exists() else str(p)
        if key in seen:
            continue
        seen.add(key)
        uniq.append(p)
    return uniq


def find_byo_so(config_dir: Path | str) -> Path | None:
    for cand in byo_so_candidates(config_dir):
        if cand.is_file():
            return cand
    return None


def _load_native_e1(so_path: Path) -> Callable[[bytes], bytes]:
    """ctypes-bind function_E1test from a BYO .so (no Android shim re-exec)."""
    lib = ctypes.CDLL(str(so_path))
    lib.function_E1test.argtypes = [
        ctypes.POINTER(ctypes.c_ubyte),
        ctypes.POINTER(ctypes.c_ubyte),
        ctypes.POINTER(ctypes.c_ubyte),
        ctypes.POINTER(ctypes.c_ubyte),
    ]
    lib.function_E1test.restype = None

    def e1(inp: bytes) -> bytes:
        if len(inp) != 16:
            raise ValueError("input must be 16 bytes")
        magic = (ctypes.c_ubyte * 6)(*MAGIC)
        din = (ctypes.c_ubyte * 16)(*inp)
        seed = (ctypes.c_ubyte * 16)(*STATIC)
        out = (ctypes.c_ubyte * 16)()
        lib.function_E1test(magic, din, seed, out)
        return bytes(out)

    return e1


@dataclass(frozen=True)
class AuthBackend:
    name: str
    e1: E1Fn
    so_path: Path | None = None

    def encrypt17(self, msg17: bytes) -> bytes:
        if len(msg17) != 17:
            raise ValueError("auth message must be 17 bytes")
        return bytes([0x01]) + self.e1(bytes(msg17[1:17]))


def resolve_auth_backend(config_dir: Path | str) -> AuthBackend:
    """Pick pure-Python (preferred) or BYO native .so when vector matches."""
    py_hex = python_vector_hex()
    py_ok = py_hex == NATIVE_VECTOR
    if py_ok:
        _LOGGER.info(
            "ae00 auth backend=python vector=%s match=true",
            py_hex,
        )
        return AuthBackend(name="python", e1=e1_python)

    so = find_byo_so(config_dir)
    if so is not None:
        try:
            e1 = _load_native_e1(so)
            got = e1(INPUT_00_0F).hex()
        except OSError as err:
            _LOGGER.warning(
                "ae00 BYO .so present but unloadable path=%s err=%s; "
                "python vector=%s (mismatch)",
                so,
                err,
                py_hex,
            )
        else:
            if got == NATIVE_VECTOR:
                _LOGGER.info(
                    "ae00 auth backend=native so=%s vector=%s match=true",
                    so,
                    got,
                )
                return AuthBackend(name="native", e1=e1, so_path=so)
            _LOGGER.warning(
                "ae00 BYO .so vector mismatch path=%s got=%s expected=%s",
                so,
                got,
                NATIVE_VECTOR,
            )

    raise AuthUnavailableError(
        "AE00 RCSP auth unavailable: pure-Python E1 vector "
        f"{py_hex} != {NATIVE_VECTOR}, and no matching BYO "
        f"{BYO_SO_RELATIVE} under the HA config dir"
        + (f" (looked for {so})" if so else "")
        + ". Drop a verified libjl_ota_auth.so at that path, or fix KS_TABLE. "
        f"Error code: {AuthUnavailableError.code}."
    )


class AuthEmulator:
    """Drop-in for AesApp AuthEmulator.get_encrypted_auth_data."""

    def __init__(self, backend: AuthBackend) -> None:
        self._backend = backend

    def get_encrypted_auth_data(self, msg17: bytes) -> bytes:
        return self._backend.encrypt17(msg17)

    def validate_ufw(self, ufw: bytes) -> int:
        # Device E2 inquire is the real gate; skip unicorn parse_fw_info.
        return 0 if len(ufw) >= 64 else -2


class RcspAuthSession:
    """Host-first mutual auth (00||rand → 01||E → 02||pass ↔ device challenge)."""

    def __init__(self, emu: AuthEmulator, nonce16: bytes | None = None) -> None:
        self.emu = emu
        if nonce16 is None:
            nonce16 = secrets.token_bytes(16)
        if len(nonce16) != 16:
            raise ValueError("nonce must be 16 bytes")
        self.host_nonce = bytes([0x00]) + nonce16
        self._progress = False
        self.authenticated = False

    @staticmethod
    def is_auth_data(data: bytes) -> bool:
        if len(data) == 5 and data[0] == 2:
            return True
        if len(data) == 17 and data[0] in (0, 1):
            return True
        return False

    def initial_message(self) -> bytes:
        return self.host_nonce

    def handle(self, data: bytes) -> bytes | None:
        if self.authenticated or not self.is_auth_data(data):
            return None
        reply: bytes | None = None
        if self._progress:
            if len(data) == 17 and data[0] == 0:
                reply = self.emu.get_encrypted_auth_data(bytes(data))
            elif bytes(data) == AUTH_OK:
                self.authenticated = True
                return None
            else:
                return None
        else:
            if not (len(data) == 17 and data[0] == 1):
                return None
            expected = self.emu.get_encrypted_auth_data(self.host_nonce)
            if expected != bytes(data):
                raise RuntimeError("device auth response mismatch (wrong key?)")
            reply = AUTH_OK
        self._progress = True
        return reply
