# YCBT Ring (Home Assistant)

Local, cloud-free Home Assistant integration for YCBT / TK5-class smart rings.

Connects through **Home Assistant’s Bluetooth stack**, so any local adapter and any **Bluetooth Proxy** (ESPHome, Shelly, …) can reach the ring. At connect time HA ranks scanners that recently heard the MAC (RSSI, free slots, recent failures) and routes through the winner — walk the house and the next sync uses the nearest proxy. In-flight GATT sessions stay on one radio until disconnect (short sync windows).

Protocol framing is ported from [orbit-health](https://github.com/Kno2gether-Labs-LTD/orbit-health) (`ring-ycbt`, Apache-2.0). Sync is **read-only** (never sends history-delete `0x054x` frames).

## Install (Home Assistant Marketplace)

Requires Home Assistant **2026.11+** (Marketplace replaced HACS).

1. **Settings → Marketplace**
2. Upper-right → **Add from link**
3. Paste: `https://github.com/cayubweeums/ha-ycbt-ring` (or `cayubweeums/ha-ycbt-ring`)
4. **Install**, then **Settings → Devices & services → Add integration → YCBT Ring**
5. Enter the ring MAC (example: `07:32:00:0E:B0:97`) and poll interval

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=ycbt_ring)

## Entities

| Entity | Source |
| --- | --- |
| Battery | deviceInfo |
| Firmware (sensor) | deviceInfo `0x0200` — live installed version; also writes device-registry `sw_version` on each successful sync |
| Firmware (update) | hourly check vs installed: default SmartHealth CDN (`TK5.plist`), or optional **custom firmware repo** (`firmware.json` channel — see [docs/FIRMWARE-CHANNEL.md](docs/FIRMWARE-CHANNEL.md)); Install downloads + verifies (SHA on custom) then AE00 dual-pass flash (pure-Python E1, or BYO `libjl_ota_auth.so` under `<config>/ycbt_ring/`) |
| Steps | history ALL |
| Heart rate / SpO₂ / BP / HRV | last valid history; live measure overrides when it succeeds (HRV live only if history missed it) |
| Sleep duration / start / end | last **completed** SLEEP history session (`end > start`) via `0x0504` |
| Sleep score | 0–100 from last night duration, efficiency, WASO, awakenings, light stage weight, and bedtime regularity |
| Recovery score | 0–100 overnight recovery vs personal rolling baseline (RHR + HRV index + sleep); stays sleep-backed until 7 valid nights |
| Sleep average 7 / 14 days | rolling mean of completed-night duration hours |
| Overnight resting HR / HRV | lowest 30-min overnight HR average and median overnight HRV index from HEART/BODY history |
| Sleep stage / stage code | optional mid-sleep stage from GetDeviceLog `0x0208` when firmware emits `S:2`…`S:6` (custom FW); **stock stays unknown** — not required |
| Debug device log * | last GetDeviceLog pull ok + line count (diagnostic) |
| Debug sleep * | in-progress / experimental SLEEP fields (`end <= start`) + history byte counts |
| Debug sync ok / last error | last poll outcome; metrics keep last-good values when a connect/sync fails |
| Debug awaiting finalize | true overnight/post-wake while completed sleep is still the prior night |
| BLE source / BLE RSSI | chosen scanner MAC + RSSI from the last connect attempt that resolved a device |
| Last sync / last sync success | last **successful** poll (partial history still counts as success) |
| Last sync attempt | every poll try, including BLE miss/connect fail |
| Sync now (button) | manual coordinator refresh (`ycbt_ring.sync_now` service too) |

Completed sleep never writes into manual Health `sensor.sleep_duration_hours`. Debug sleep entities stay diagnostic so an overnight sync can capture a partial session if the ring exposes one. On BLE miss/connect failure the coordinator keeps the previous snapshot (sensors stay available) and sets `debug_sync_ok=false` + `debug_last_error` + advances `last_sync_attempt` only. A cold first poll with no prior data soft-fails the same way so setup can load instead of looping `setup_retry`. Partial/quick polls merge onto that snapshot so missing SLEEP/steps do not blank earlier values.

### Poll interval (day / night)

Configure under **Settings → Devices & services → YCBT Ring → Configure**:

| Option | Default | Purpose |
| --- | --- | --- |
| Day poll interval | 30 min | Battery-friendly daytime sync |
| Night poll interval | 10 min | Faster sync inside the bedtime window |
| Bedtime start / end | 22:00 / 07:00 | Local HH:MM window (may cross midnight) |
| Firmware source | `stock_cdn` | Or `custom_repo` to follow a first/third-party CFW index |
| Custom firmware repo | (empty) | `owner/name`, GitHub URL, or full `https://…/firmware.json` |
| Firmware channel / branch | `stable` / `main` | Channel filter + raw index branch when using `owner/name` |

Custom channel shape, progress phases, and `firmware_error_code` values: [docs/FIRMWARE-CHANNEL.md](docs/FIRMWARE-CHANNEL.md). Stock installs leave source at `stock_cdn` — CFW is never required for sync.

The coordinator shortens the wait near a window boundary so night mode starts promptly. After a BLE miss/connect/sync failure it temporarily polls every **2 minutes** for up to **5** failed attempts, then returns to the day/night interval until a success clears the streak. The **last 60 minutes before bedtime end** densify to **5 minutes**; for **90 minutes after bedtime end** (and after a long RF gap / RF-fail recovery) it densifies to **2 minutes** so a newly finalized night is picked up sooner. Stale GATT service caches that raise characteristic-not-found are cleared once and retried. Before each connect it INFO-logs ranked scanner candidates (`source:rssi`) and skips the connect when the best known RSSI is below **−90 dBm** (avoids 20s timeout storms). Each poll ends with one structured `sync_outcome` INFO line; a new completed night also emits `new_completed_sleep`. Setup also logs effective Configure options (`options_persisted=true` once saved via the UI). Use the **Sync now** button (or `ycbt_ring.sync_now`) for a manual poll.

**TK5-class stock firmware does not expose in-progress sleep over `0x0504`.** Mid-sleep syncs that succeed still show the prior completed night; the new night appears after finalize/wake. Denser night/pre-wake/post-wake polling is for RF reliability and that catch — not live open-sleep rows. Optional **Sleep stage** comes from GetDeviceLog `0x0208` only when the ring’s USERLOG contains `S:2`…`S:6` (custom firmware); stock installs leave that sensor unknown and otherwise behave the same.

**Marketplace update:** after a new GitHub release, Marketplace → refresh/install the repo (or WS `marketplace/repository/install`), then **full Home Assistant restart** so the new Python loads. Entry reload alone is not enough.

For overnight forensics, set the integration logger to debug (INFO logs SLEEP summaries + full hex when history changes; DEBUG keeps every TX/RX and unchanged SLEEP blobs). Re-apply after restart if `/config` YAML is not writable:

```yaml
logger:
  logs:
    custom_components.ycbt_ring: debug
```

HA’s on-screen system log buffer is tiny — use the file logger / download logs when reviewing an overnight run.

## Development

```
custom_components/ycbt_ring/
```

**Releases:** on every push to `main`, after Validate (`hassfest` + `hacs`) is green, CI creates a GitHub release for `manifest.json` `version` (`vX.Y.Z`) if that tag does not already exist. Bump the manifest version in the same PR as the change you want Marketplace to pick up.

Protocol self-check:

```bash
python -c "from custom_components.ycbt_ring.ycbt_protocol import self_test; self_test(); print('ok')"
python tests/test_firmware_cdn.py
python tests/test_firmware_channel.py
```
