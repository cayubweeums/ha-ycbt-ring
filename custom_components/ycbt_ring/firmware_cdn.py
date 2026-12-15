"""SmartHealth CDN firmware plist: parse + pick offer for a MAC."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from xml.etree import ElementTree as ET

FIRMWARE_CDN_BASE = "https://staticpage.ycaviation.com/firmware"
DEFAULT_FIRMWARE_MODEL = "TK5"


@dataclass(frozen=True, slots=True)
class FirmwareOffer:
    """One installable CDN package."""

    version: str
    url: str
    source: str  # "general" | "mac"


def version_tuple(version: str) -> tuple[int, ...]:
    """Parse '1.20' / '1.20.0' into comparable ints (missing parts = 0)."""
    parts: list[int] = []
    for piece in str(version).strip().split("."):
        if not piece:
            continue
        try:
            parts.append(int(piece))
        except ValueError:
            parts.append(0)
    return tuple(parts) if parts else (0,)


def is_newer(candidate: str, installed: str) -> bool:
    """True when candidate version is strictly newer than installed."""
    return version_tuple(candidate) > version_tuple(installed)


def _plist_dict(xml_text: str) -> dict[str, str]:
    """Flat Apple plist dict of string values (comments ignored by ET)."""
    root = ET.fromstring(xml_text)
    # ElementTree drops comments; expect <plist><dict>…
    dict_el = root.find("dict")
    if dict_el is None:
        raise ValueError("plist missing dict")
    out: dict[str, str] = {}
    key: str | None = None
    for child in dict_el:
        tag = child.tag.lower()
        if tag == "key":
            key = (child.text or "").strip()
            continue
        if key is None:
            continue
        if tag == "string":
            out[key] = (child.text or "").strip()
        elif tag == "integer":
            out[key] = (child.text or "0").strip()
        key = None
    return out


def parse_firmware_plist(xml_text: str) -> dict[str, str]:
    """Parse CDN firmware plist XML into a flat string map."""
    return _plist_dict(xml_text)


def _offer_from(
    data: dict[str, str],
    *,
    url_key: str,
    b_key: str,
    s_key: str,
    source: str,
) -> FirmwareOffer | None:
    url = (data.get(url_key) or "").strip()
    if not url:
        return None
    try:
        b_no = int(data.get(b_key) or 0)
        s_no = int(data.get(s_key) or 0)
    except ValueError:
        return None
    if b_no <= 0 and s_no <= 0:
        return None
    return FirmwareOffer(version=f"{b_no}.{s_no}", url=url, source=source)


def mac_allowlist(data: dict[str, str]) -> set[str]:
    """Normalize comma-separated MAC allowlist to uppercase."""
    raw = data.get("mac") or ""
    return {m.strip().upper() for m in raw.split(",") if m.strip()}


def select_firmware_offer(
    data: dict[str, str],
    mac: str,
    *,
    allow_mac_gated_without_list: bool = False,
) -> FirmwareOffer | None:
    """Pick the best CDN offer for this MAC (SmartHealth rules).

    General `url` when present; else MAC-gated `mac_url` when the MAC is on
    the allowlist (or allow_mac_gated_without_list for offline/debug).
    """
    general = _offer_from(data, url_key="url", b_key="bNo", s_key="sNo", source="general")
    mac_offer = _offer_from(
        data, url_key="mac_url", b_key="mac_bNo", s_key="mac_sNo", source="mac"
    )
    address = mac.strip().upper()
    if mac_offer is not None and (
        address in mac_allowlist(data) or allow_mac_gated_without_list
    ):
        pass
    else:
        mac_offer = None

    candidates = [o for o in (general, mac_offer) if o is not None]
    if not candidates:
        return None
    return max(candidates, key=lambda o: version_tuple(o.version))


def mac_gated_preview(data: dict[str, str]) -> FirmwareOffer | None:
    """MAC-gated package even when this MAC is not allowlisted (diagnostic)."""
    return _offer_from(
        data, url_key="mac_url", b_key="mac_bNo", s_key="mac_sNo", source="mac"
    )


def firmware_plist_url(model: str = DEFAULT_FIRMWARE_MODEL) -> str:
    """CDN plist URL for a device model stem (e.g. TK5)."""
    stem = (model or DEFAULT_FIRMWARE_MODEL).strip() or DEFAULT_FIRMWARE_MODEL
    return f"{FIRMWARE_CDN_BASE}/{stem}.plist"


def offer_summary(
    data: dict[str, str],
    mac: str,
    installed: str | None,
) -> dict[str, Any]:
    """Compact status dict for UpdateEntity attributes / tests."""
    offer = select_firmware_offer(data, mac)
    preview = mac_gated_preview(data)
    installed_s = str(installed) if installed else None
    latest = offer.version if offer else installed_s
    return {
        "installed": installed_s,
        "latest": latest,
        "update_available": bool(
            offer and installed_s and is_newer(offer.version, installed_s)
        ),
        "offer_source": offer.source if offer else None,
        "offer_url": offer.url if offer else None,
        "mac_gated_version": preview.version if preview else None,
        "mac_allowlisted": mac.strip().upper() in mac_allowlist(data),
    }


def self_test() -> None:
    """Assert CDN parse/select helpers without Home Assistant imports."""
    sample = """<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>mac_url</key><string>https://example/f.zip</string>
<key>mac_bNo</key><string>1</string>
<key>mac_sNo</key><string>20</string>
<key>mac</key><string>AA:BB:CC:DD:EE:FF</string>
<key>url</key><string></string>
<key>bNo</key><string>1</string>
<key>sNo</key><string>0</string>
</dict></plist>"""
    assert version_tuple("1.20") == (1, 20)
    assert is_newer("1.20", "1.18")
    data = parse_firmware_plist(sample)
    listed = select_firmware_offer(data, "AA:BB:CC:DD:EE:FF")
    assert listed is not None and listed.version == "1.20"
    assert select_firmware_offer(data, "07:32:00:0E:B0:97") is None
    forced = select_firmware_offer(
        data, "07:32:00:0E:B0:97", allow_mac_gated_without_list=True
    )
    assert forced is not None and forced.version == "1.20"
    summary = offer_summary(data, "07:32:00:0E:B0:97", "1.20")
    assert summary["mac_gated_version"] == "1.20"
    assert summary["update_available"] is False
