# Format Hive Devices

A single hands-off station for **provisioning beehive-network hardware**: flash
the right firmware, read back the device's ID, tag it with an RFID chip, and
save the mapping so a later RFID scan tells you exactly which board you're
holding. It runs as a small local web dashboard.

- **`format_dashboard.py`** — the current tool. Handles both **sensors** and
  **hubs**, serves `http://localhost:8044`.
- **`sensor_format.py`** — the earlier sensor-only version, kept for reference.
- **`run.sh`** — launches the dashboard from its own directory.
- **`icon.svg`** — desktop icon.

## What it does

1. **Flash firmware** to a freshly connected board (via `esptool`).
2. **Read the device ID** — `HS-<MAC>` for sensors, `HR-<MAC>` for hubs. Hub IDs
   are read with `esptool read-mac`, because native-USB boards (Heltec V4,
   LilyGO T-Beam) drop their boot banner during USB-CDC enumeration.
3. **Scan an RFID tag** and bind it to that device ID.
4. **Save the mapping** locally (`sensor_assignments.json` / `hub_assignments.json`)
   and optionally push it to a backend app (see below).

Supported boards: Heltec Wireless Stick Lite V3 (sensors and `ttyUSB` hubs),
Heltec WiFi LoRa 32 V4 and LilyGO T-Beam Supreme (native-USB hubs).

## Running

```bash
./run.sh
# or: python3 format_dashboard.py
# then open http://localhost:8044
```

Pure Python 3 standard library for the web app itself.

## External dependencies

This tool is the front end of a larger bench setup and expects two things to be
present on the machine:

- **An RFID reader driver.** It imports `rl863_reader.Reader` from `~/rfid_debug`
  (an HF RFID reader driver). If that import fails, the HF reader is simply
  disabled and the page falls back to a **USB keyboard-wedge** scanner (e.g. a
  Netum / Yanzeo HID wand), which types the tag UID as if from a keyboard.
- **Pre-built firmware images** under `~/hive-bridge/sketches/` (one build
  directory per board type). Flashing a board requires the matching
  `*.bin` image to exist; otherwise that board's flash button is disabled.
- **`esptool`** on the Python path (`python3 -m esptool`), which ships with the
  ESP32 Arduino toolchain / `pip install esptool`.

Adjust the paths near the top of `format_dashboard.py` to match your layout.

## Backend sync (optional, stubbed)

The tool can push each `{uid, device_id, label}` mapping to a backend app. The
network call is **stubbed** — it only probes reachability and otherwise stores
mappings locally with `synced = false` so you can re-run "Sync pending" later.
Point it at your own backend by setting the base URL:

```bash
export HIVE_APP_BASE="https://your-backend.example.com"
```

Wire up the real endpoint in `app_sync()` where the sample `POST` is commented
out.

## Related projects

- [hive-sensor-v2](https://github.com/jedwardo-pb/hive-sensor-v2) — firmware for the battery sensor nodes
- [hive-sensor-hardware](https://github.com/jedwardo-pb/hive-sensor-hardware) — case and PCB for the sensor
- [hive-sensor-monitor](https://github.com/jedwardo-pb/hive-sensor-monitor) — logger, dashboard and receiver firmware

## License

MIT — see [`LICENSE`](LICENSE).
