# Custom firmware channel contract

Home Assistant `ycbt_ring` can follow a **custom firmware repo** instead of (or in addition to planning for) the SmartHealth CDN. This document is the normative shape that first-party and third-party CFW repos must publish so Install / progress / errors stay consistent.

Stock CDN (`TK5.plist`) remains the default. Custom channel is opt-in under **Configure**.

## Options (integration)

| Option | Values | Default |
| --- | --- | --- |
| Firmware source | `stock_cdn` \| `custom_repo` | `stock_cdn` |
| Custom firmware repo | `owner/name`, `https://github.com/owner/name`, or a full `https://…/firmware.json` URL | empty |
| Firmware channel | string (e.g. `stable`, `beta`) | `stable` |
| Index branch | branch for raw `firmware.json` when repo is `owner/name` | `main` |

When source is `custom_repo`, the Update entity polls the channel index hourly (same cadence as CDN).

## `firmware.json` (schema 1)

Published at repo root (`https://raw.githubusercontent.com/<owner>/<repo>/<branch>/firmware.json`) **or** any https URL that returns this JSON.

```json
{
  "schema": 1,
  "model": "TK5",
  "releases": [
    {
      "version": "1.22",
      "channel": "stable",
      "ufw_url": "https://github.com/OWNER/REPO/releases/download/v1.22/tk5-cfw-1.22.ufw",
      "ufw_sha256": "c220edb400fc01c7c7b9b3e993a00d684a480facd61ad7a6e3079f7935d3f746",
      "size": 534784,
      "notes": "Intentional mid-sleep USERLOG S:2..S:6 (optional CFW).",
      "features": ["mid_sleep_stage_userlog"],
      "min_battery_pct": 30
    }
  ]
}
```

### Required fields

| Field | Rule |
| --- | --- |
| `schema` | Must be `1` |
| `model` | Must be `TK5` (extend later when multi-model lands) |
| `releases` | Non-empty array |
| `releases[].version` | Comparable dotted version (`1.22`, `1.22.0`) — compared to YCBT `0x0200` |
| `releases[].ufw_url` | https URL to a **CDN-shaped** `.ufw` (not fat `isd_download -output-ufw`) |
| `releases[].ufw_sha256` | Lower/upper hex, 64 chars; HA verifies after download |

### Optional fields

| Field | Default | Notes |
| --- | --- | --- |
| `channel` | `stable` | Filter key; HA option selects one channel |
| `notes` | `""` | Shown in Update release notes |
| `features` | `[]` | e.g. `mid_sleep_stage_userlog` — informational for UI |
| `min_battery_pct` | `30` | Preflight before flash |
| `size` | omit | Expected byte length; mismatch → hard fail |

### Selection rules

1. Filter `releases` where `channel` equals the configured channel.
2. Pick the maximum `version` (numeric dotted compare).
3. `update_available` when that tip is **strictly newer** than installed YCBT firmware.

## GitHub Release packaging (recommended)

On merge to `main` + green CI, CFW repos should:

1. Build packer-valid CDN-shaped UFW.
2. Tag `v{version}` and attach `*.ufw` (+ `.sha256`).
3. Update root `firmware.json` so `ufw_url` points at that release asset and `ufw_sha256` matches.

HA does **not** scrape GitHub Releases API as the primary index — `firmware.json` is the source of truth (stable URLs, third-party mirrors OK).

## Install phases + error codes

Update entity progress / attributes use these phases and codes:

| Phase | Meaning |
| --- | --- |
| `check` | Fetching index / selecting offer |
| `download` | Fetching `.ufw` |
| `verify` | SHA-256 (+ optional size) |
| `flash` | AE00 dual-pass RCSP OTA |
| `done` | Post-flash success |
| `error` | Stopped; see `firmware_error_code` |

| `firmware_error_code` | When |
| --- | --- |
| `repo_empty` / `repo_invalid` | Bad Configure repo |
| `schema_unsupported` / `model_unsupported` / `json_invalid` / `releases_empty` | Bad index |
| `channel_empty` | No releases on selected channel |
| `battery_low` | Below offer/`min_battery_pct` |
| `download_failed` | HTTP error fetching UFW |
| `sha256_mismatch` | Downloaded bytes ≠ declared hash |
| `size_mismatch` | Declared `size` ≠ file length |
| `ae00_auth_unavailable` | Pure-Python E1 vector mismatch and no matching BYO `.so` |
| `flash_failed` | AE00 dual-pass OTA failed after auth |
| `flash_in_progress` | Re-entrant Install |
| `offer_missing` | No selectable offer |

Logs: `custom_components.ycbt_ring` INFO for phase transitions + AE00 dual-pass status; DEBUG for URLs/hashes (never log MAC allowlists from CDN into custom path).

## AE00 flash (auth + dual-pass)

Install downloads + verifies, then flashes over AE00 when auth resolves:

1. **Pure-Python** `jl_auth.function_E1test` when offline vector `00..0f` → `e5807e887bde07630b4d0e715b3e8991` (default; no vendor binary).
2. Else **BYO** native oracle: drop `libjl_ota_auth.so` at
   `<HA config>/ycbt_ring/libjl_ota_auth.so` (or set env `YCBT_JL_OTA_AUTH_SO`).
   The `.so` is **not** redistributed with this integration — extract from JieLi
   JL_OTA / SmartHealth yourself. HA must be able to `dlopen` it on the host
   architecture (Android NEEDED libs / libc shim are your problem).

Dual-pass: status **128** → hunt **MAC+1** loader after fresh ADV; status **9** →
soft reconnect **same** app MAC (never MAC+1). Exact E5 lengths + serialized
GATT writes + scan-before-connect are required for pass 2.

## Stock vs custom

- **Stock users:** leave source `stock_cdn`. Optional CFW features (e.g. sleep stage `S:`) stay unknown — sync still works.
- **Custom users:** point at a repo that follows this contract. Install verifies SHA then runs the same AE00 dual-pass flash path.

## Brick / safety

- Prefer packer-valid CDN-shaped images only.
- Dual-pass OTA: expect status 128 → MAC+1 loader → pass 2; status 9 is not loader hunt.
- Charge ≥ configured `min_battery_pct`; keep the ring near a Bluetooth adapter/proxy.
- Never stream a UFW except through the Update entity Install path (download + verify first).
