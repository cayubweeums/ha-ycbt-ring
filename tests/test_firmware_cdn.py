"""Pure-unit tests for CDN firmware plist selection (no HA deps)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_MOD_PATH = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "ycbt_ring"
    / "firmware_cdn.py"
)
_SPEC = importlib.util.spec_from_file_location("firmware_cdn", _MOD_PATH)
assert _SPEC and _SPEC.loader
firmware_cdn = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = firmware_cdn
_SPEC.loader.exec_module(firmware_cdn)

is_newer = firmware_cdn.is_newer
offer_summary = firmware_cdn.offer_summary
parse_firmware_plist = firmware_cdn.parse_firmware_plist
select_firmware_offer = firmware_cdn.select_firmware_offer
version_tuple = firmware_cdn.version_tuple

SAMPLE_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>mac_url</key>
	<string>https://staticpage.ycaviation.com/firmware/TK5-APP-DFU-KEY1-V1.20_1.zip</string>
	<key>mac_bNo</key>
	<string>1</string>
	<key>mac_sNo</key>
	<string>20</string>
	<key>mac</key>
	<string>07:32:00:0D:55:63,07:32:00:11:97:22</string>
	<key>url</key>
	<string></string>
	<key>bNo</key>
	<string>1</string>
	<key>sNo</key>
	<string>0</string>
</dict>
</plist>
"""


def test_version_tuple_and_newer() -> None:
    assert version_tuple("1.20") == (1, 20)
    assert version_tuple("1.8") == (1, 8)
    assert is_newer("1.20", "1.18")
    assert not is_newer("1.18", "1.20")
    assert not is_newer("1.20", "1.20")


def test_select_mac_gated_when_allowlisted() -> None:
    data = parse_firmware_plist(SAMPLE_PLIST)
    offer = select_firmware_offer(data, "07:32:00:0D:55:63")
    assert offer is not None
    assert offer.version == "1.20"
    assert offer.source == "mac"
    assert offer.url.endswith("V1.20_1.zip")


def test_select_none_when_not_allowlisted_and_no_general() -> None:
    data = parse_firmware_plist(SAMPLE_PLIST)
    assert select_firmware_offer(data, "07:32:00:0E:B0:97") is None


def test_select_mac_gated_override_without_list() -> None:
    data = parse_firmware_plist(SAMPLE_PLIST)
    offer = select_firmware_offer(
        data, "07:32:00:0E:B0:97", allow_mac_gated_without_list=True
    )
    assert offer is not None
    assert offer.version == "1.20"


def test_offer_summary_attributes() -> None:
    data = parse_firmware_plist(SAMPLE_PLIST)
    summary = offer_summary(data, "07:32:00:0E:B0:97", "1.20")
    assert summary["installed"] == "1.20"
    assert summary["update_available"] is False
    assert summary["mac_gated_version"] == "1.20"
    assert summary["mac_allowlisted"] is False


def test_module_self_test() -> None:
    firmware_cdn.self_test()


if __name__ == "__main__":
    test_version_tuple_and_newer()
    test_select_mac_gated_when_allowlisted()
    test_select_none_when_not_allowlisted_and_no_general()
    test_select_mac_gated_override_without_list()
    test_offer_summary_attributes()
    test_module_self_test()
    print("ok")
