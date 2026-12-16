"""Custom firmware channel: firmware.json schema + offer selection.

Normative contract for first-party and third-party CFW repos consumed by
UpdateEntity when options.firmware_source=custom_repo. Stock CDN stays
firmware_cdn.py / firmware_source=stock_cdn.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from .firmware_cdn import is_newer, version_tuple

SCHEMA_VERSION = 1
DEFAULT_CHANNEL = "stable"
SUPPORTED_MODELS = frozenset({"TK5"})
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


@dataclass(frozen=True, slots=True)
class ChannelOffer:
    """One installable CFW package from a channel index."""

    version: str
    ufw_url: str
    ufw_sha256: str
    channel: str
    notes: str
    features: tuple[str, ...]
    min_battery_pct: int
    size: int | None
    source: str = "custom_repo"


class FirmwareChannelError(ValueError):
    """Invalid firmware.json or unresolvable repo URL."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def normalize_repo_ref(repo: str) -> str:
    """Accept owner/name or a github.com URL; return owner/name."""
    raw = (repo or "").strip().rstrip("/")
    if not raw:
        raise FirmwareChannelError("repo_empty", "Custom firmware repo is empty")
    if _REPO_RE.match(raw):
        return raw
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    host = (parsed.netloc or "").lower()
    if host in {"github.com", "www.github.com"}:
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2:
            return f"{parts[0]}/{parts[1].removesuffix('.git')}"
    raise FirmwareChannelError(
        "repo_invalid",
        "Custom firmware repo must be owner/name or a github.com URL",
    )


def firmware_json_url(repo: str, *, branch: str = "main") -> str:
    """Raw GitHub URL for the channel index at repo root."""
    owner_repo = normalize_repo_ref(repo)
    br = (branch or "main").strip() or "main"
    return f"https://raw.githubusercontent.com/{owner_repo}/{br}/firmware.json"


def resolve_channel_index_url(repo_or_url: str, *, branch: str = "main") -> str:
    """Resolve options value to a fetchable firmware.json URL."""
    raw = (repo_or_url or "").strip()
    if not raw:
        raise FirmwareChannelError("repo_empty", "Custom firmware repo is empty")
    if raw.lower().endswith("firmware.json") and (
        raw.startswith("http://") or raw.startswith("https://")
    ):
        return raw
    return firmware_json_url(raw, branch=branch)


def _require_str(obj: dict[str, Any], key: str, *, code: str) -> str:
    val = obj.get(key)
    if not isinstance(val, str) or not val.strip():
        raise FirmwareChannelError(code, f"release missing string field '{key}'")
    return val.strip()


def parse_firmware_channel(doc: dict[str, Any] | str | bytes) -> dict[str, Any]:
    """Parse and lightly validate a firmware.json document; return normalized dict."""
    if isinstance(doc, (str, bytes)):
        try:
            data = json.loads(doc)
        except json.JSONDecodeError as err:
            raise FirmwareChannelError("json_invalid", f"firmware.json is not JSON: {err}") from err
    else:
        data = doc
    if not isinstance(data, dict):
        raise FirmwareChannelError("schema_invalid", "firmware.json root must be an object")

    schema = data.get("schema")
    if schema != SCHEMA_VERSION:
        raise FirmwareChannelError(
            "schema_unsupported",
            f"firmware.json schema must be {SCHEMA_VERSION} (got {schema!r})",
        )

    model = str(data.get("model") or "").strip().upper()
    if model not in SUPPORTED_MODELS:
        raise FirmwareChannelError(
            "model_unsupported",
            f"firmware.json model must be one of {sorted(SUPPORTED_MODELS)} (got {model!r})",
        )

    releases = data.get("releases")
    if not isinstance(releases, list) or not releases:
        raise FirmwareChannelError("releases_empty", "firmware.json needs a non-empty releases[]")

    normalized: list[dict[str, Any]] = []
    for i, item in enumerate(releases):
        if not isinstance(item, dict):
            raise FirmwareChannelError("release_invalid", f"releases[{i}] must be an object")
        version = _require_str(item, "version", code="release_version")
        ufw_url = _require_str(item, "ufw_url", code="release_ufw_url")
        if not (ufw_url.startswith("http://") or ufw_url.startswith("https://")):
            raise FirmwareChannelError(
                "release_ufw_url",
                f"releases[{i}].ufw_url must be http(s)",
            )
        sha = _require_str(item, "ufw_sha256", code="release_sha256").lower()
        if not _SHA256_RE.match(sha):
            raise FirmwareChannelError(
                "release_sha256",
                f"releases[{i}].ufw_sha256 must be 64 hex chars",
            )
        channel = str(item.get("channel") or DEFAULT_CHANNEL).strip() or DEFAULT_CHANNEL
        notes = str(item.get("notes") or "").strip()
        features_raw = item.get("features") or []
        if not isinstance(features_raw, list):
            raise FirmwareChannelError(
                "release_features",
                f"releases[{i}].features must be a list of strings",
            )
        features = tuple(str(f).strip() for f in features_raw if str(f).strip())
        try:
            min_batt = int(item.get("min_battery_pct", 30))
        except (TypeError, ValueError) as err:
            raise FirmwareChannelError(
                "release_min_battery",
                f"releases[{i}].min_battery_pct must be an int",
            ) from err
        size = item.get("size")
        size_i: int | None
        if size is None or size == "":
            size_i = None
        else:
            try:
                size_i = int(size)
            except (TypeError, ValueError) as err:
                raise FirmwareChannelError(
                    "release_size",
                    f"releases[{i}].size must be an int when set",
                ) from err
        normalized.append(
            {
                "version": version,
                "ufw_url": ufw_url,
                "ufw_sha256": sha,
                "channel": channel,
                "notes": notes,
                "features": list(features),
                "min_battery_pct": min_batt,
                "size": size_i,
            }
        )

    return {"schema": SCHEMA_VERSION, "model": model, "releases": normalized}


def select_channel_offer(
    data: dict[str, Any],
    *,
    channel: str = DEFAULT_CHANNEL,
    installed: str | None = None,
    allow_same_or_older: bool = False,
) -> ChannelOffer | None:
    """Pick the newest release on the named channel (optionally newer than installed)."""
    ch = (channel or DEFAULT_CHANNEL).strip() or DEFAULT_CHANNEL
    candidates: list[dict[str, Any]] = [
        r for r in data.get("releases") or [] if str(r.get("channel") or DEFAULT_CHANNEL) == ch
    ]
    if not candidates:
        return None
    best = max(candidates, key=lambda r: version_tuple(str(r["version"])))
    if installed and not allow_same_or_older and not is_newer(str(best["version"]), installed):
        # Still return the channel tip so UpdateEntity can show "up to date".
        pass
    return ChannelOffer(
        version=str(best["version"]),
        ufw_url=str(best["ufw_url"]),
        ufw_sha256=str(best["ufw_sha256"]),
        channel=ch,
        notes=str(best.get("notes") or ""),
        features=tuple(best.get("features") or ()),
        min_battery_pct=int(best.get("min_battery_pct") or 30),
        size=best.get("size"),
    )


def channel_summary(
    data: dict[str, Any],
    *,
    channel: str,
    installed: str | None,
    index_url: str | None = None,
) -> dict[str, Any]:
    """Compact status for UpdateEntity attributes / diagnostics."""
    offer = select_channel_offer(data, channel=channel, installed=installed)
    installed_s = str(installed) if installed else None
    latest = offer.version if offer else installed_s
    return {
        "firmware_source": "custom_repo",
        "firmware_channel": channel,
        "firmware_index_url": index_url,
        "installed": installed_s,
        "latest": latest,
        "update_available": bool(
            offer and installed_s and is_newer(offer.version, installed_s)
        ),
        "offer_source": offer.source if offer else None,
        "offer_url": offer.ufw_url if offer else None,
        "offer_sha256": offer.ufw_sha256 if offer else None,
        "offer_features": list(offer.features) if offer else [],
        "offer_notes": offer.notes if offer else None,
        "model": data.get("model"),
        "release_count": len(data.get("releases") or []),
    }


def self_test() -> None:
    """Assert channel helpers without Home Assistant imports."""
    sample = {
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
    parsed = parse_firmware_channel(sample)
    assert parsed["model"] == "TK5"
    stable = select_channel_offer(parsed, channel="stable", installed="1.20")
    assert stable is not None and stable.version == "1.22"
    assert stable.features == ("mid_sleep_stage_userlog",)
    assert normalize_repo_ref("cayubweeums/tk5-cfw") == "cayubweeums/tk5-cfw"
    assert "firmware.json" in firmware_json_url("cayubweeums/tk5-cfw")
    summary = channel_summary(parsed, channel="stable", installed="1.20")
    assert summary["update_available"] is True
