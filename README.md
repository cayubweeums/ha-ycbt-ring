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
| Steps | history ALL |
| Heart rate / SpO₂ / BP / HRV | last valid history; live measure overrides when it succeeds (HRV live only if history missed it) |
| Last sync | coordinator |

Sleep history is intentionally deferred until SLEEP pulls are reliable on your link.

## Development

```
custom_components/ycbt_ring/
```

Protocol self-check:

```bash
python -c "from custom_components.ycbt_ring.ycbt_protocol import self_test; self_test(); print('ok')"
```
