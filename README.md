# Tuya Beacon P1 for Home Assistant (`ha-tuya-beacon-p1`)

Local, cloud-free Home Assistant custom integration for **Tuya Beacon P1** smart bulbs (tested on the **LED BULB B509Z2**, `product_id: bpqbwf8y`).

Unlike standard Tuya BLE devices (supported by `ha_tuya_ble`), Tuya Beacon P1 bulbs do **not** use GATT connections. They communicate via encrypted, connectionless BLE advertisements (XXTEA + CRC-8).

## Features

- **Full RGB + CCT light (`COLOR_TEMP` + `HS`)**: power, white brightness (`10–1000`), white color temperature (`2000–6500 K`), and HSV color (`DP 11` + `work_mode` `DP 2`).
- **Countdown timer (`number`)**: `DP 7` (`0–86400` seconds).
- **Connectivity sensor (`binary_sensor`)**: tracks the bulb's periodic encrypted `0xD007` heartbeat (~20–25 s interval, 55 s timeout checked every 5 s) so you know when mains power is lost.
- **Physical switch state sync & persistent state restore**: persists the last known power state, color mode, brightness, color temperature, and HS color across off states and Home Assistant restarts (with `RestoreEntity` fallback on initial upgrade), and updates the light automatically when reachability changes — marks the light `off` when the bulb goes unreachable and `on` when it comes back online (matching bulbs that power on after mains is restored). No false `on` is triggered on the first heartbeat after Home Assistant startup.
- **Automatic counter resync (`SnReplyResp`)**: listens passively for encrypted `0xD007` `SnReplyResp` packets, sends a silent read-only ping (`0x03`) when the bulb comes back online after losing power, and waits briefly (`250 ms` normally, `1.2 s` pending resync) after each command so delayed `SnReplyResp` replies trigger an automatic retry on the very first press.
- **Blackout recovery button (`button`)**: sends a P1 ping (`0x03`), waits for `SnReplyResp` to resync the 24-bit counter, and turns the bulb on (`0x07`).
- **Fast BlueZ transmission**: uses BlueZ Management extended advertising with explicit `100–120 ms` intervals (`MGMT_ADV_PARAM_INTERVALS`) and `0.5 s` burst duration (with automatic fallback to `1.6 s` on older kernels/controllers).

## Requirements

- Linux host running Home Assistant with Bluetooth adapter access (e.g. `hci0`).
- Home Assistant's built-in **Bluetooth** integration enabled (used passively for `0xD007` `SnReplyResp` and heartbeat reception).
- For Docker installations, grant raw Bluetooth management permissions:

```yaml
network_mode: host
privileged: true
cap_add:
  - NET_ADMIN
  - NET_RAW
```

## Installation

### Via HACS (Custom Repository)

1. Open **HACS** → **Integrations** → menu (`⋮`) → **Custom repositories**.
2. Add `https://github.com/M4th12/ha-tuya-beacon-p1` with category **Integration**.
3. Install **Tuya Beacon P1 (B509Z2)** and restart Home Assistant.

### Manual

1. Copy `custom_components/b509z2_ble` into your Home Assistant `config/custom_components/` directory.
2. Restart Home Assistant.

## Configuration

Go to **Settings → Devices & services → Add integration** and search for **Tuya Beacon P1 (B509Z2)**.

| Field | Description |
|---|---|
| **Name** | Friendly name of the bulb |
| **MAC address** | Bulb Bluetooth MAC address (e.g. `AA:BB:CC:DD:EE:FF`) — used automatically to derive the advertised local name (`Base64(MAC)[:8]`) and header byte (`CRC-8(MAC)`) |
| **Beacon key** | 16-character ASCII Tuya Beacon key for the device/home (never share it publicly!) |
| **Adapter** | Linux Bluetooth adapter index (`0` = `hci0`) |

> The rolling 24-bit counter starts at `0` and automatically resynchronizes from the bulb's `SnReplyResp` on the first ping or command.

> **Upgrading from v0.4–v0.6:** Existing entries without `mac` automatically learn and persist the bulb's MAC address from the first authenticated `0xD007` heartbeat packet (~15–25 s after startup).

## Verified B509Z2 (`bpqbwf8y`) Data Points

| DP | Type | Length | Function | Format |
|---:|---|---:|---|---|
| `1` | Bool (`1`) | 1 | `switch_led` | `0` = off, `1` = on |
| `2` | Enum (`4`) | 1 | `work_mode` | `0` = `white`, `1` = `colour`, `2` = `scene`, `3` = `music` |
| `3` | Int (`2`) | 4 (BE) | `bright_value_v2` | `10..1000` |
| `4` | Int (`2`) | 4 (BE) | `temp_value_v2` | `0..1000` (`2000–6500 K`) |
| `7` | Int (`2`) | 4 (BE) | `countdown_1` | `0..86400` seconds |
| `11` | Raw (`0`) | 4 | HSV color | `[H u16 BE 0..360][S u8 0..100][V u8 0..100]` |
| `18` | Raw (`0`) | 6 | Time sync (app) | `00 64 [unix_ts u32 BE]` (observed before countdown in Tuya app) |

## Protocol Overview

### Host → Bulb (TX)
Legacy 31-byte BLE advertisement:
- `02 01 01` — Flags
- `09 09 <8 ASCII bytes>` — `Base64(bulb_mac)[:8]`
- `11 07 <16 encrypted bytes>` — big-endian XXTEA block encrypted with the 16-char Beacon key

Plaintext (16 bytes):
- `[0]`: cmd (`0x07` = DP control, `0x03` = ping)
- `[1]`: `CRC-8(bulb_mac)` (poly `0x07`, init `0x00`)
- `[2:5]`: 24-bit big-endian rolling counter (`sn`)
- `[5:14]`: payload (9 bytes, zero-padded; ping uses `02 00 00...`; DP uses `[dp_id, dp_type, dp_len, ...data]`)
- `[14]`: `CRC-8(plaintext[1:14])` (poly `0x07`, init `0x00`, excludes cmd byte)
- `[15]`: flag (`0x00` single-frame, `0x80` first frame of split 16-byte DP)

### Bulb → Host (RX)
`AD Type 0xFF` Manufacturer Specific Data, Company ID **`0xD007`** (`07 d0` LE), followed by 27 bytes:
- `[0]`: `(version << 6) | cmd` (`version = 0`)
- `[1:7]`: 6-byte bulb MAC
- `[7:11]`: 4-byte big-endian `recv_sn`
- `[11:27]`: 16-byte big-endian XXTEA ciphertext (`plaintext[0:4] == recv_sn`)

Key messages in `plaintext[4:14]`:
- `cmd == 4, body[0] == 0x00` (`SnReplyResp`): `bulb_sn = u24_be(body[1:4])` — resync next TX counter to `(bulb_sn + 1) & 0xFFFFFF`.
- `cmd == 4, body[0] == 0x02`: periodic empty heartbeat (~15–25 s).
- `cmd in (5, 6)`: DP upload `[dp_id, dp_type, dp_len, ...data]` (supported if emitted).

## Limitations

- The B509Z2 does not send DP status feedback after normal commands, so power/brightness/color state is optimistic until a DP upload packet is received.
- Scene and music modes are not exposed yet (music uses the phone microphone).
- Tested on Linux/Docker with BlueZ extended advertising.

## License

MIT — see [LICENSE](LICENSE).

The bundled icons and logos in `custom_components/b509z2_ble/brand/` (used natively by Home Assistant 2026.3+) are sourced from [home-assistant/brands](https://github.com/home-assistant/brands/tree/master/core_integrations/tuya). Tuya is a trademark of its respective owner.
