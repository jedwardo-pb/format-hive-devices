#!/usr/bin/env bash
# Launches the Format Hive Devices dashboard (serves http://localhost:8044 and
# opens it in the browser) — formats & RFID-tags hive SENSORS and HUBS.
# Ctrl-C in this window stops it.
# (The old sensor-only tool is still here as sensor_format.py if ever needed.)
cd "$(dirname "$0")" || exit 1
exec python3 format_dashboard.py
