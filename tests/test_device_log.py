"""Unit tests for 0x0208 GetDeviceLog streaming and sleep-stage parsing (no HA deps)."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path

_COMP_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "ycbt_ring"


def _load_pkg_module(mod_name: str):
    pkg_name = "_test_ycbt_ring"
    if pkg_name not in sys.modules:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(_COMP_DIR)]
        sys.modules[pkg_name] = pkg
    full = f"{pkg_name}.{mod_name}"
    if full in sys.modules:
        return sys.modules[full]
    spec = importlib.util.spec_from_file_location(full, _COMP_DIR / f"{mod_name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[full] = mod
    spec.loader.exec_module(mod)
    return mod


proto = _load_pkg_module("ycbt_protocol")
sync = _load_pkg_module("sync")


def test_awake_asleep_alone_stays_unknown() -> None:
    lines = [
        "Log 4: <2026-12-15 20:35:10> [V1.20-1]Awake->Asleep: 20:35:10",
        "Log 5: <2026-12-15 20:50:26> [V1.20-1]START SLEEP: 20:25:10",
    ]
    st = proto.sleep_stage_from_device_log(lines)
    assert st["sleep_stage"] is None
    assert st["sleep_stage_code"] is None
    assert st["debug_device_log_stage_source"] is None
    assert st["debug_device_log_s_count"] == 0
    assert st["debug_device_log_fsm_count"] == 0


def test_overnight_stock_fsm_mid_sleep_transitions() -> None:
    # Real captured USERLOG sequence from 2026-12-16 05:08 active sleep session
    lines = [
        "Log 69: <2026-12-16 01:41:08> [V1.20-1]Start sleep: 01:05:30",
        "Log 70: <2026-12-16 01:41:08> [V1.20-1]START->LIGHT: 01:41:08",
        "Log 73: <2026-12-16 02:06:33> [V1.20-1]LIGHT->WAKE: 02:06:33",
        "Log 75: <2026-12-16 02:10:55> [V1.20-1]AWAKE->LIGHT(Long): 02:10:55",
        "Log 77: <2026-12-16 02:23:29> [V1.20-1]LIGHT->DEEP: 02:23:29",
        "Log 115: <2026-12-16 04:53:32> [V1.20-1]LIGHT->DEEP: 04:53:32",
        "Log 118: <2026-12-16 05:00:36> [V1.20-1]DEEP->REM: 05:00:36",
    ]
    st = proto.sleep_stage_from_device_log(lines)
    assert st["sleep_stage"] == "rem"
    assert st["sleep_stage_code"] == 4
    assert st["debug_device_log_stage_source"] == "fsm"
    assert st["debug_device_log_fsm_count"] == 6
    assert st["debug_device_log_s_count"] == 0
    assert "DEEP->REM" in st["debug_device_log_stage_line"]


def test_all_firmware_fsm_literals_map_correctly() -> None:
    cases = [
        ("START->LIGHT: 21:16:40", "light", 2),
        ("AWAKE->LIGHT(Long): 21:31:21", "light", 2),
        ("AWAKE->LIGHT(Short): 21:31:21", "light", 2),
        ("END->LIGHT(Short): 21:31:21", "light", 2),
        ("END->LIGHT(Long): 21:31:21", "light", 2),
        ("REM->LIGHT: 22:06:46", "light", 2),
        ("LIGHT->DEEP: 21:39:55", "deep", 3),
        ("LIGHT->REM: 00:23:34", "rem", 4),
        ("DEEP->REM: 21:51:12", "rem", 4),
        ("LIGHT->WAKE: 21:17:32", "awake", 5),
        ("END->WAKE: 07:00:00", "awake", 5),
        ("END->AWAKE: 07:00:00", "awake", 5),
        ("ASLEEP -> AWAKE: 07:00:00", "awake", 5),
        ("AWAKE->END: 01:02:28", "end", 6),
    ]
    for msg, want_name, want_code in cases:
        st = proto.sleep_stage_from_device_log([f"Log 1: <2026-12-16 01:00:00> [V1.20-1]{msg}"])
        assert st["sleep_stage"] == want_name, msg
        assert st["sleep_stage_code"] == want_code, msg
        assert st["debug_device_log_stage_source"] == "fsm", msg


def test_cfw_and_fsm_follow_chronological_order() -> None:
    lines = [
        "Log 1: <2026-12-16 01:41:08> [V1.20-1]START->LIGHT: 01:41:08",
        "Log 2: <2026-12-16 01:50:00> [V1.20-1]S:3",
    ]
    st = proto.sleep_stage_from_device_log(lines)
    assert st["sleep_stage"] == "deep"
    assert st["sleep_stage_code"] == 3
    assert st["debug_device_log_stage_source"] == "cfw"
    assert st["debug_device_log_s_count"] == 1
    assert st["debug_device_log_fsm_count"] == 1


def test_reset_source_clears_pre_reboot_stage() -> None:
    lines = [
        "Log 10: <2026-12-16 01:41:08> [V1.20-1]LIGHT->DEEP: 01:41:08",
        "Log 11: <2026-12-16 02:00:00> [V1.20-1]Reset source:10401[10400], wakeup:B0, P33RST, POR,",
        "Log 12: <2026-12-16 02:10:00> [V1.20-1]fatfs_record_history,total=10,cur=0,w_ret=20",
    ]
    st = proto.sleep_stage_from_device_log(lines)
    assert st["sleep_stage"] is None
    assert st["sleep_stage_code"] is None
    assert st["debug_device_log_stage_source"] is None


def test_collect_device_log_streams_past_initial_wait_until_final_ff() -> None:
    async def _run() -> list[bytes]:
        q: asyncio.Queue[bytes] = asyncio.Queue()

        async def producer() -> None:
            # 6 frames spaced 0.04s apart = 0.24s total > first_wait_s (0.12s),
            # proving idle-timeout keeps reading until 0xFF instead of truncating.
            for i in range(5):
                await asyncio.sleep(0.04)
                await q.put(proto.frame(proto.DEVICE_LOG, b"\x02Log %d: line\n" % i))
            await asyncio.sleep(0.04)
            await q.put(proto.frame(proto.DEVICE_LOG, b"\xffLog 5: DEEP->REM: 05:00:36\n"))

        task = asyncio.create_task(producer())
        payloads = await sync._collect_device_log(
            q, first_wait_s=0.12, idle_wait_s=0.10, max_wait_s=1.0
        )
        await task
        return payloads

    payloads = asyncio.run(_run())
    assert len(payloads) == 6
    lines = proto.extract_device_log_lines(payloads)
    st = proto.sleep_stage_from_device_log(lines)
    assert st["sleep_stage"] == "rem"


def test_collect_device_log_stops_on_idle_without_ff_and_handles_empty() -> None:
    async def _run() -> tuple[list[bytes], list[bytes]]:
        q1: asyncio.Queue[bytes] = asyncio.Queue()
        await q1.put(proto.frame(proto.DEVICE_LOG, b"\x02Log 1: START->LIGHT: 01:00:00\n"))
        got1 = await sync._collect_device_log(
            q1, first_wait_s=0.15, idle_wait_s=0.06, max_wait_s=1.0
        )

        q2: asyncio.Queue[bytes] = asyncio.Queue()
        got2 = await sync._collect_device_log(
            q2, first_wait_s=0.06, idle_wait_s=0.05, max_wait_s=1.0
        )
        return got1, got2

    got1, got2 = asyncio.run(_run())
    assert len(got1) == 1
    assert got2 == []


def test_ycbt_protocol_self_test() -> None:
    _load_pkg_module("const")
    proto.self_test()
