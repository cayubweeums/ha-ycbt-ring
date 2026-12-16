"""Pure-unit tests for custom firmware.json channel (no HA deps)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "ycbt_ring"


def _load(name: str):
    path = _ROOT / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    # firmware_channel imports firmware_cdn relatively — preload sibling.
    if name == "firmware_channel" and "firmware_cdn" not in sys.modules:
        _load("firmware_cdn")
    # Rewrite relative import for standalone load.
    source = path.read_text()
    if name == "firmware_channel":
        source = source.replace(
            "from .firmware_cdn import is_newer, version_tuple",
            "from firmware_cdn import is_newer, version_tuple",
        )
        # exec rewritten source
        code = compile(source, str(path), "exec")
        mod.__dict__["__file__"] = str(path)
        exec(code, mod.__dict__)  # noqa: S102 — test harness
        return mod
    spec.loader.exec_module(mod)
    return mod


firmware_channel = _load("firmware_channel")

FirmwareChannelError = firmware_channel.FirmwareChannelError
channel_summary = firmware_channel.channel_summary
firmware_json_url = firmware_channel.firmware_json_url
normalize_repo_ref = firmware_channel.normalize_repo_ref
parse_firmware_channel = firmware_channel.parse_firmware_channel
resolve_channel_index_url = firmware_channel.resolve_channel_index_url
select_channel_offer = firmware_channel.select_channel_offer

SAMPLE = {
    "schema": 1,
    "model": "TK5",
    "releases": [
        {
            "version": "1.20",
            "channel": "stable",
            "ufw_url": "https://example.test/tk5-1.20.ufw",
            "ufw_sha256": "a" * 64,
            "notes": "stock-parity",
            "features": [],
            "min_battery_pct": 30,
        },
        {
            "version": "1.22",
            "channel": "stable",
            "ufw_url": "https://example.test/tk5-1.22.ufw",
            "ufw_sha256": "b" * 64,
            "notes": "mid-sleep S:",
            "features": ["mid_sleep_stage_userlog"],
            "min_battery_pct": 35,
            "size": 534784,
        },
        {
            "version": "1.23",
            "channel": "beta",
            "ufw_url": "https://example.test/tk5-1.23.ufw",
            "ufw_sha256": "c" * 64,
        },
    ],
}


def test_parse_and_select_stable_tip() -> None:
    data = parse_firmware_channel(SAMPLE)
    offer = select_channel_offer(data, channel="stable", installed="1.20")
    assert offer is not None
    assert offer.version == "1.22"
    assert offer.features == ("mid_sleep_stage_userlog",)
    assert offer.min_battery_pct == 35
    assert offer.size == 534784


def test_select_beta_channel() -> None:
    data = parse_firmware_channel(SAMPLE)
    offer = select_channel_offer(data, channel="beta")
    assert offer is not None
    assert offer.version == "1.23"


def test_empty_channel() -> None:
    data = parse_firmware_channel(SAMPLE)
    assert select_channel_offer(data, channel="nightly") is None


def test_bad_sha_rejected() -> None:
    bad = {
        "schema": 1,
        "model": "TK5",
        "releases": [
            {
                "version": "1.0",
                "ufw_url": "https://example.test/x.ufw",
                "ufw_sha256": "deadbeef",
            }
        ],
    }
    try:
        parse_firmware_channel(bad)
        raise AssertionError("expected FirmwareChannelError")
    except FirmwareChannelError as err:
        assert err.code == "release_sha256"


def test_repo_normalize_and_url() -> None:
    assert normalize_repo_ref("cayubweeums/tk5-cfw") == "cayubweeums/tk5-cfw"
    assert (
        normalize_repo_ref("https://github.com/cayubweeums/tk5-cfw.git")
        == "cayubweeums/tk5-cfw"
    )
    url = firmware_json_url("cayubweeums/tk5-cfw", branch="main")
    assert url.endswith("/main/firmware.json")
    assert resolve_channel_index_url("https://cdn.example/firmware.json").endswith(
        "firmware.json"
    )


def test_summary_update_available() -> None:
    data = parse_firmware_channel(SAMPLE)
    summary = channel_summary(data, channel="stable", installed="1.20")
    assert summary["update_available"] is True
    assert summary["latest"] == "1.22"


def test_module_self_test() -> None:
    firmware_channel.self_test()


if __name__ == "__main__":
    test_parse_and_select_stable_tip()
    test_select_beta_channel()
    test_empty_channel()
    test_bad_sha_rejected()
    test_repo_normalize_and_url()
    test_summary_update_available()
    test_module_self_test()
    print("ok")
