#!/usr/bin/env python3
"""
Hive device FORMAT dashboard  (sensors + hubs)
==================================================

One hands-off station for formatting the two kinds of hive-network
device and tagging each with an RFID chip so a later scan says exactly which
board it is:

  • SENSORS — a bare Heltec Wireless Stick Lite V3 -> tagged hive sensor:
      flash hive_sensor_fw (audio + temp/humidity + battery, v2.2 or v3b
      carrier), read back HS-<MAC>, scan an RFID tag, save the mapping.

  • HUBS — a bare board -> tagged yard hub / repeater, for three board types:
      - Heltec Wireless Stick Lite V3   (pb_farm_hub,   CP2102 / ttyUSB)
      - Heltec WiFi LoRa 32 (V4)        (v4_yard_hub,   native USB / ttyACM)
      - LilyGO T-Beam Supreme           (tbeam_yard_hub, native USB / ttyACM)
    Flash the hub firmware, read back HR-<MAC>, scan an RFID tag, save.

The hub identity (HR-<MAC>) is read with `esptool read-mac` rather than from a
serial banner, because the native-USB boards (V4 / T-Beam) drop their boot
banner during USB-CDC enumeration — the hub id is simply "HR-" + the board's
WiFi MAC, which is exactly what read-mac reports.

Run:   python3 format_dashboard.py          then open http://localhost:8044
(The "Format Hive Devices" desktop icon launches exactly this.)

Reuses the proven RL863 RFID driver from ~/rfid_debug (rl863_reader.Reader) and
the firmware images pre-built in the ~/hive-bridge/sketches tree.
"""
import json, os, re, sys, time, threading, subprocess, glob, urllib.request, ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

# --- reuse the existing, working RL863 reader ------------------------------
sys.path.insert(0, os.path.expanduser("~/rfid_debug"))
try:
    from rl863_reader import Reader
    HAVE_READER_LIB = True
except Exception as _e:
    Reader = None
    HAVE_READER_LIB = False
    _READER_IMPORT_ERR = str(_e)

try:
    import serial  # pyserial (ships with esptool)
    HAVE_SERIAL = True
except Exception:
    HAVE_SERIAL = False

HERE = os.path.dirname(os.path.abspath(__file__))
SENSOR_SAVE = os.path.join(HERE, "sensor_assignments.json")
HUB_SAVE    = os.path.join(HERE, "hub_assignments.json")
PORT = 8044
PRESENT_HOLD = 0.5          # s a "no tag" must persist before the tag counts as removed

# --- Sensor firmware images (pre-built in the hive-bridge tree) ------------
SENSOR_FW_ROOT = os.path.expanduser("~/hive-bridge/sketches/hive_sensor_fw")
SENSOR_FIRMWARE = {
    "v3b":  os.path.join(SENSOR_FW_ROOT, "build_v3b", "hive_sensor_fw.ino.merged.bin"),
    "v2.2": os.path.join(SENSOR_FW_ROOT, "build",
                         "Heltec-esp32.esp32.heltec_wireless_stick_lite_V3",
                         "hive_sensor_fw.ino.merged.bin"),
}
DEFAULT_PCB = "v3b"
HS_RE = re.compile(rb"HS-([0-9A-Fa-f]{12})")

# --- Hub firmware images + per-board-type metadata -------------------------
SKETCHES = os.path.expanduser("~/hive-bridge/sketches")
# port_kind: "usb" = CP2102 (/dev/ttyUSB*), "acm" = native ESP32-S3 USB (/dev/ttyACM*)
HUB_FIRMWARE = {
    "v3": {
        "name": "Heltec Stick Lite V3",
        "port_kind": "usb",
        "img": os.path.join(SKETCHES, "pb_farm_hub", "build",
                            "Heltec-esp32.esp32.heltec_wireless_stick_lite_V3",
                            "pb_farm_hub.ino.merged.bin"),
    },
    "v4": {
        "name": "Heltec WiFi LoRa 32 V4",
        "port_kind": "acm",
        "img": os.path.join(SKETCHES, "v4_yard_hub", "build",
                            "Heltec-esp32.esp32.heltec_wifi_lora_32_V4",
                            "v4_yard_hub.ino.merged.bin"),
    },
    "tbeam": {
        "name": "LilyGO T-Beam Supreme",
        "port_kind": "acm",
        "img": os.path.join(SKETCHES, "tbeam_yard_hub", "build",
                            "esp32.esp32.esp32s3",
                            "tbeam_yard_hub.ino.merged.bin"),
    },
}
DEFAULT_BOARD = "v3"
MAC_RE = re.compile(r"MAC:\s*([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})")


# ===========================================================================
# Hardware helpers
# ===========================================================================
def _realpath_first(patterns):
    for pat in patterns:
        for link in sorted(glob.glob(pat)):
            try:
                return os.path.realpath(link)
            except Exception:
                pass
    return None


def find_stick_port():
    """Heltec stick / CP2102 -> /dev/ttyUSB*."""
    p = _realpath_first(["/dev/serial/by-id/*CP2102*", "/dev/serial/by-id/*CP210*"])
    if p:
        return p
    cands = sorted(glob.glob("/dev/ttyUSB*"))
    return cands[0] if cands else None


def find_native_port():
    """Native-USB ESP32-S3 (V4 / T-Beam) -> /dev/ttyACM*."""
    p = _realpath_first(["/dev/serial/by-id/*USB_JTAG*",
                         "/dev/serial/by-id/*Espressif*"])
    if p:
        return p
    cands = sorted(glob.glob("/dev/ttyACM*"))
    return cands[0] if cands else None


def find_hub_port(board):
    return find_stick_port() if HUB_FIRMWARE[board]["port_kind"] == "usb" else find_native_port()


def _flash_cmd(port, img):
    return [sys.executable, "-m", "esptool", "--chip", "esp32s3",
            "--port", port, "--baud", "460800", "write-flash", "0x0", img]


def _run_flash(port, img):
    """Flash a merged image at 0x0. Returns (ok, log_text)."""
    if not img or not os.path.exists(img):
        return False, f"firmware image not found:\n  {img}"
    try:
        r = subprocess.run(_flash_cmd(port, img), capture_output=True,
                           text=True, timeout=240)
        ok = (r.returncode == 0)
        log = (r.stdout or "") + (r.stderr or "")
        tail = "\n".join([l for l in log.splitlines()
                          if any(k in l for k in ("MAC:", "Writing", "Wrote",
                                                  "Verifying", "Hash", "error",
                                                  "Error", "Fatal", "Compressed"))][-14:])
        return ok, tail or log[-800:]
    except subprocess.TimeoutExpired:
        return False, "flash timed out after 240 s"
    except Exception as e:
        return False, f"flash failed: {e}"


def read_sensor_id(port, settle=9.0):
    """Reset the board and read HS-<MAC> from the sensor firmware's serial banner.
    Returns (sensor_id or None, raw_excerpt)."""
    if not HAVE_SERIAL:
        return None, "pyserial not available"
    try:
        p = serial.Serial(port, 115200, timeout=0.2)
    except Exception as e:
        return None, f"cannot open {port}: {e}"
    try:
        p.dtr = False
        p.rts = True; time.sleep(0.1); p.rts = False      # pulse EN -> reset
        time.sleep(0.2)
        t0 = time.time()
        while time.time() - t0 < 1.5:
            p.write(b"bench\r\n"); time.sleep(0.2)         # keep it awake + print id
        buf = b""
        end = time.time() + settle
        while time.time() < end:
            data = p.read(512)
            if data:
                buf += data
                m = HS_RE.search(buf)
                if m:
                    sid = "HS-" + m.group(1).decode().upper()
                    return sid, buf.decode("utf-8", "replace")[-600:]
        return None, buf.decode("utf-8", "replace")[-600:]
    finally:
        try: p.close()
        except Exception: pass


def read_hub_id(port):
    """Read HR-<MAC> with `esptool read-mac` (works on every board type, and on
    the native-USB boards whose boot banner is eaten by USB-CDC). Also doubles
    as a liveness/connection check. Returns (hub_id or None, excerpt)."""
    cmd = [sys.executable, "-m", "esptool", "--chip", "esp32s3",
           "--port", port, "read-mac"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return None, "read-mac timed out after 60 s"
    except Exception as e:
        return None, f"read-mac failed: {e}"
    log = (r.stdout or "") + (r.stderr or "")
    m = MAC_RE.search(log)
    excerpt = "\n".join([l for l in log.splitlines()
                         if any(k in l for k in ("MAC", "Chip", "error", "Error",
                                                 "Fatal", "Serial", "Connecting"))][-10:])
    if m:
        return "HR-" + m.group(1).replace(":", "").upper(), excerpt or log[-400:]
    return None, excerpt or log[-400:]


# ===========================================================================
# backend app sync  (STUB — see status note on the sensor tool)
# ===========================================================================
APP_BASE = os.environ.get("HIVE_APP_BASE", "https://app.example.com")

def app_status():
    try:
        ctx = ssl.create_default_context()
        req = urllib.request.Request(APP_BASE + "/", method="HEAD")
        urllib.request.urlopen(req, timeout=6, context=ctx)
        return True, "reachable"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"

def app_sync(record):
    """Push one mapping to the backend app. TODO: wire to the real endpoint
    once the backend app + its data-model are reachable. Until then the
    mapping is kept locally (pb_synced=false)."""
    ok, note = app_status()
    if not ok:
        return False, f"Backend unreachable ({note})"
    return False, "Backend reachable, but the device endpoint is not wired yet"


# ===========================================================================
# Provisioner base — the common flash -> read-id -> tag -> save flow
# ===========================================================================
class BaseProvisioner:
    kind = "device"          # "sensor" | "hub"
    id_prefix = ""           # "HS-" | "HR-"

    def __init__(self, save_path):
        self.lock = threading.Lock()
        self.save_path = save_path
        self.state = "IDLE"      # IDLE -> FLASHING -> READING -> TAGGING -> WAIT_REMOVE -> IDLE
        self.port = None
        self.device_id = None
        self.label = ""
        self.message = "Plug in a board, then Flash or Read ID."
        self.flash_log = ""
        self.detected = None
        self.last_present = 0.0
        self.busy = False
        self.records = {}        # uid -> record
        self.load()

    # --- persistence ---
    def load(self):
        if os.path.exists(self.save_path):
            try:
                d = json.load(open(self.save_path))
                self.records = {r["uid"]: r for r in d.get(self._list_key(), [])}
            except Exception:
                self.records = {}

    def save(self):
        d = {"updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
             "count": len(self.records),
             self._list_key(): list(self.records.values()),
             "by_" + self.kind: {r[self._id_key()]: r["uid"] for r in self.records.values()}}
        tmp = self.save_path + ".tmp"
        json.dump(d, open(tmp, "w"), indent=2)
        os.replace(tmp, self.save_path)

    def _list_key(self):   return self.kind + "s"      # "sensors" / "hubs"
    def _id_key(self):     return self.kind + "_id"     # "sensor_id" / "hub_id"

    # --- async worker ---
    def _run_async(self, fn):
        if self.busy:
            return
        self.busy = True
        threading.Thread(target=fn, daemon=True).start()

    def _set(self, **kw):
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)

    # --- subclasses implement the hardware specifics ---
    def _find_port(self):            raise NotImplementedError
    def _do_flash_image(self, port): raise NotImplementedError   # (ok, log)
    def _do_read_id(self, port):     raise NotImplementedError   # (id, excerpt)

    # --- flows ---
    def do_flash(self):
        def work():
            try:
                port = self._find_port()
                if not port:
                    self._set(message="No board found — plug one in over USB.", state="IDLE")
                    return
                self._set(port=port, state="FLASHING",
                          message=f"Flashing firmware to {port} …")
                ok, log = self._do_flash_image(port)
                self._set(flash_log=log)
                if not ok:
                    self._set(state="IDLE", message="Flash FAILED — see log below.")
                    return
                self._set(state="READING", message="Flashed. Reading ID …")
                self._read_id_into_state(port)
            finally:
                self.busy = False
        self._run_async(work)

    def do_read_only(self):
        def work():
            try:
                port = self._find_port()
                if not port:
                    self._set(message="No board found — plug one in over USB.", state="IDLE")
                    return
                self._set(port=port, state="READING", message="Reading ID (no reflash) …")
                self._read_id_into_state(port)
            finally:
                self.busy = False
        self._run_async(work)

    def _read_id_into_state(self, port):
        did, excerpt = self._do_read_id(port)
        if not did:
            self._set(state="IDLE",
                      message="Could not read an ID. Check the cable / board type / try again.",
                      flash_log=excerpt)
            return
        with self.lock:
            self.device_id = did
            self.state = "TAGGING"
            self.flash_log = excerpt or self.flash_log
            existing = next((r for r in self.records.values()
                             if r[self._id_key()] == did), None)
            if existing:
                self.message = (f"{did} is already tagged → {existing['uid']}. "
                                f"Place a tag to RE-assign, or Skip.")
            else:
                self.message = f"{did} ready. Scan its RFID tag now."

    # --- RFID reader tick (routed here only while this tab is active) ---
    def tick(self, uid):
        with self.lock:
            now = time.time()
            self.detected = uid
            if uid is not None:
                self.last_present = now
            present = (now - self.last_present) < PRESENT_HOLD

            if self.state == "WAIT_REMOVE":
                if not present:
                    self.state = "IDLE"
                    self.device_id = None
                    self.label = ""
                    self.message = "Tag lifted. Ready for the next board."
                return
            if self.state != "TAGGING" or uid is None:
                return
            if self._commit_tag(uid):
                self.state = "WAIT_REMOVE"

    def _commit_tag(self, uid):
        """Assign uid to the current device_id. Call with self.lock held and
        state == TAGGING. Returns True if committed, False if the tag already
        belongs to a different device."""
        if uid in self.records and self.records[uid][self._id_key()] != self.device_id:
            self.message = (f"⚠ Tag {uid} already belongs to "
                            f"{self.records[uid][self._id_key()]}. Use another tag or Skip.")
            return False
        rec = self._new_record(uid)
        synced, note = app_sync(rec)
        rec["pb_synced"] = synced
        rec["pb_note"] = note
        self.records[uid] = rec
        self.save()
        mark = "✓" if synced else "✓ (local only)"
        self.message = f"{mark} {self.device_id} ← tag {uid}. Backend: {note}"
        return True

    def scan(self, uid):
        """One-shot tag from a USB-HID keyboard-wedge scanner (Netum DS8500, or
        a Yanzeo wand in HID mode). Unlike the RL863 reader there is no
        continuous presence stream to detect tag removal, so after committing we
        drop straight back to IDLE, ready for the next board."""
        uid = (uid or "").strip()
        with self.lock:
            if not uid:
                return
            self.detected = uid
            self.last_present = time.time()
            if self.state != "TAGGING":
                self.message = f"Scanned {uid} — flash or read a device ID first."
                return
            if not self._commit_tag(uid):
                return
            self.message += "  (scanned)"
            self.state = "IDLE"
            self.device_id = None
            self.label = ""

    def _new_record(self, uid):
        return {
            "uid": uid,
            self._id_key(): self.device_id,
            "label": self.label,
            "assigned_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "pb_synced": False,
            "pb_note": "",
        }

    def skip(self):
        with self.lock:
            if self.state in ("TAGGING", "WAIT_REMOVE"):
                self.state = "IDLE"
                self.device_id = None
                self.message = "Skipped. Ready for the next board."

    def set_label(self, label):
        with self.lock:
            self.label = label.strip()[:40]

    def sync_pending(self):
        def work():
            try:
                changed = 0
                for r in self.records.values():
                    if not r.get("pb_synced"):
                        ok, note = app_sync(r)
                        r["pb_synced"] = ok; r["pb_note"] = note
                        if ok: changed += 1
                self.save()
                self._set(message=f"Sync pass done. {changed} newly synced to Backend.")
            finally:
                self.busy = False
        self._run_async(work)

    def snapshot(self):
        with self.lock:
            recs = sorted(self.records.values(),
                          key=lambda r: r.get("assigned_at", ""), reverse=True)
            return {
                "state": self.state, "port": self.port or self._find_port(),
                "device_id": self.device_id, "label": self.label,
                "message": self.message, "detected": self.detected,
                "busy": self.busy, "flash_log": self.flash_log,
                "count": len(self.records),
                "pending": sum(1 for r in self.records.values() if not r.get("pb_synced")),
                "records": recs[:50],
                "id_key": self._id_key(),
            }


# ===========================================================================
# Sensor provisioner  (Heltec Wireless Stick Lite V3, CP2102)
# ===========================================================================
class SensorProvisioner(BaseProvisioner):
    kind = "sensor"
    id_prefix = "HS-"

    def __init__(self):
        self.pcb = DEFAULT_PCB
        super().__init__(SENSOR_SAVE)
        self.message = "Plug in a litestick, choose the PCB rev, then Flash or Read ID."

    def _find_port(self):
        return find_stick_port()

    def _do_flash_image(self, port):
        img = SENSOR_FIRMWARE.get(self.pcb)
        return _run_flash(port, img)

    def _do_read_id(self, port):
        return read_sensor_id(port)

    def set_pcb(self, pcb):
        with self.lock:
            if pcb in SENSOR_FIRMWARE:
                self.pcb = pcb
                self.message = f"PCB set to {pcb}."

    def _new_record(self, uid):
        rec = super()._new_record(uid)
        rec["pcb"] = self.pcb
        return rec

    def snapshot(self):
        s = super().snapshot()
        s["pcb"] = self.pcb
        return s


# ===========================================================================
# Hub provisioner  (V3 stick / V4 / T-Beam yard hubs)
# ===========================================================================
class HubProvisioner(BaseProvisioner):
    kind = "hub"
    id_prefix = "HR-"

    def __init__(self):
        self.board = DEFAULT_BOARD
        super().__init__(HUB_SAVE)
        self.message = "Pick the hub board type, plug it in, then Flash or Read ID."

    def _find_port(self):
        return find_hub_port(self.board)

    def _do_flash_image(self, port):
        return _run_flash(port, HUB_FIRMWARE[self.board]["img"])

    def _do_read_id(self, port):
        return read_hub_id(port)

    def set_board(self, board):
        with self.lock:
            if board in HUB_FIRMWARE:
                self.board = board
                self.message = f"Board set to {HUB_FIRMWARE[board]['name']}."

    def _new_record(self, uid):
        rec = super()._new_record(uid)
        rec["board"] = self.board
        rec["board_name"] = HUB_FIRMWARE[self.board]["name"]
        return rec

    def snapshot(self):
        s = super().snapshot()
        s["board"] = self.board
        s["board_name"] = HUB_FIRMWARE[self.board]["name"]
        s["fw_ready"] = os.path.exists(HUB_FIRMWARE[self.board]["img"])
        return s


SENSOR = SensorProvisioner()
HUB = HubProvisioner()
ACTIVE = "sensor"            # which tab the RFID reader routes tags to
READER_OK = False
READER_NOTE = ""


# ===========================================================================
# RFID reader thread — one reader, routed to the active tab
# ===========================================================================
def poll_loop():
    global READER_OK, READER_NOTE
    if not HAVE_READER_LIB:
        READER_NOTE = f"RL863 driver not importable: {_READER_IMPORT_ERR}"
        return
    rdr = None
    while True:
        try:
            if rdr is None:
                rdr = Reader().open()
                READER_OK = True
                READER_NOTE = "connected"
            uid = rdr.poll_uid()
            (HUB if ACTIVE == "hub" else SENSOR).tick(uid)
        except Exception as e:
            READER_OK = False
            READER_NOTE = f"{e} (retrying…)"
            try:
                if rdr: rdr.close()
            except Exception:
                pass
            rdr = None
            time.sleep(0.8)
        time.sleep(0.08)


# ===========================================================================
# Web UI
# ===========================================================================
PAGE = r"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Format Hive Devices</title><style>
:root{--bg:#0f1115;--card:#1a1d24;--ink:#e8eaed;--mut:#9aa0aa;--ok:#39d98a;--warn:#ffcc55;--accent:#f0b429;--line:#2a2e37;--bad:#ff8080;--hub:#5aa9ff}
*{box-sizing:border-box}body{margin:0;font:16px/1.45 system-ui,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--ink)}
.wrap{max-width:900px;margin:0 auto;padding:18px 16px 70px}
h1{font-size:19px;margin:2px 0}.sub{color:var(--mut);font-size:13px;margin-bottom:14px}
.tabs{display:flex;gap:8px;margin-bottom:14px}
.tab{flex:0 0 auto;padding:9px 18px;border:1px solid var(--line);border-radius:10px 10px 0 0;background:#15181e;color:var(--mut);cursor:pointer;font-weight:600}
.tab.active{color:#1a1200;background:var(--accent);border-color:var(--accent)}
.tab.hub.active{color:#001326;background:var(--hub);border-color:var(--hub)}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px;margin-bottom:14px}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.prompt{font-size:21px;font-weight:650;margin:4px 0}
.status{min-height:22px;font-size:15px;margin:6px 0}.ok{color:var(--ok)}.warn{color:var(--warn)}.bad{color:var(--bad)}
.sid{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:22px;color:var(--accent);font-weight:700}
.sid.hub{color:var(--hub)}
.uid{font-family:ui-monospace,Menlo,Consolas,monospace;color:#9ecbff}
.pill{font-size:12px;padding:3px 9px;border-radius:999px;border:1px solid var(--line);color:var(--mut)}
.pill.good{color:var(--ok);border-color:#2c5}.pill.bad{color:var(--bad);border-color:#633}
button{background:#232732;color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:10px 15px;font-size:14px;cursor:pointer}
button:hover{border-color:var(--accent)}button.primary{background:var(--accent);color:#1a1200;border-color:var(--accent);font-weight:700}
button.primary.hub{background:var(--hub);color:#001326;border-color:var(--hub)}
button:disabled{opacity:.4;cursor:not-allowed}
input,select{background:#15181e;color:var(--ink);border:1px solid var(--line);border-radius:8px;padding:8px 10px;font-size:14px}
table{width:100%;border-collapse:collapse;font-size:13px}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line)}
th{color:var(--mut);font-weight:600}.mono{font-family:ui-monospace,Menlo,Consolas,monospace}
pre{background:#0b0d11;border:1px solid var(--line);border-radius:8px;padding:10px;font-size:12px;overflow:auto;max-height:160px;color:#bcd}
.step{display:flex;align-items:center;gap:8px;margin:2px 0;color:var(--mut);font-size:13px}
.step b{color:var(--ink)}.step.active{color:var(--accent)}
.hide{display:none}
.note{font-size:12px;color:var(--mut);margin-top:8px}
</style></head><body><div class="wrap">
<h1>🐝 Format Hive Devices</h1>
<div class="sub">Flash firmware · read the device ID · tag it with RFID · register in the backend</div>

<div class="tabs">
  <div class="tab active" id="tab-sensor" onclick="setTab('sensor')">Sensors</div>
  <div class="tab hub" id="tab-hub" onclick="setTab('hub')">Hubs</div>
</div>

<!-- ============ SENSOR TAB ============ -->
<div id="pane-sensor">
  <div class="card">
    <div class="row" style="justify-content:space-between">
      <div class="row">
        <label>Carrier PCB:
          <select id="pcb" onchange="setpcb(this.value)">
            <option value="v3b">v3b (SDA33/SCL34)</option>
            <option value="v2.2">v2.2 (SDA6/SCL7)</option>
          </select></label>
        <span class="pill" id="s_portpill">port…</span>
      </div>
      <div class="row">
        <span class="pill" id="rdrpill">reader…</span>
        <span class="pill" id="pbpill">Backend…</span>
      </div>
    </div>
  </div>
  <div class="card">
    <div class="prompt" id="s_prompt">—</div>
    <div class="status" id="s_msg">&nbsp;</div>
    <div class="row"><div>Sensor: <span class="sid" id="s_sid">—</span></div></div>
    <div class="row" style="margin-top:10px">
      <label>Label (optional): <input id="s_label" placeholder="e.g. Hive 3 / V2-1"
        oninput="setlabel('sensor',this.value)" style="width:220px"></label>
    </div>
    <div class="row" style="margin-top:12px">
      <button class="primary" id="s_btnflash" onclick="act('sensor','flash')">⚡ Flash &amp; format</button>
      <button id="s_btnread" onclick="act('sensor','read')">Read ID only (skip flash)</button>
      <button id="s_btnskip" onclick="act('sensor','skip')">Skip / cancel</button>
    </div>
    <div class="row" style="margin-top:12px;color:var(--mut);font-size:13px">
      <div class="step" id="s_s1">1 · Flash firmware</div><span>→</span>
      <div class="step" id="s_s2">2 · Read HS-id</div><span>→</span>
      <div class="step" id="s_s3">3 · Scan RFID tag</div><span>→</span>
      <div class="step" id="s_s4">4 · Saved</div>
    </div>
    <div id="s_logwrap" style="margin-top:12px;display:none"><pre id="s_log"></pre></div>
  </div>
  <div class="card">
    <div class="row" style="justify-content:space-between">
      <b>Registered sensors (<span id="s_count">0</span>)</b>
      <button onclick="act('sensor','sync')">Sync pending to Backend (<span id="s_pending">0</span>)</button>
    </div>
    <table><thead><tr><th>Sensor ID</th><th>RFID UID</th><th>Label</th><th>PCB</th><th>PB</th><th>When</th></tr></thead>
    <tbody id="s_rows"></tbody></table>
  </div>
</div>

<!-- ============ HUB TAB ============ -->
<div id="pane-hub" class="hide">
  <div class="card">
    <div class="row" style="justify-content:space-between">
      <div class="row">
        <label>Hub board:
          <select id="board" onchange="setboard(this.value)">
            <option value="v3">Heltec Stick Lite V3</option>
            <option value="v4">Heltec WiFi LoRa 32 V4</option>
            <option value="tbeam">LilyGO T-Beam Supreme</option>
          </select></label>
        <span class="pill" id="h_portpill">port…</span>
        <span class="pill" id="h_fwpill">fw…</span>
      </div>
      <div class="row">
        <span class="pill" id="rdrpill2">reader…</span>
      </div>
    </div>
  </div>
  <div class="card">
    <div class="prompt" id="h_prompt">—</div>
    <div class="status" id="h_msg">&nbsp;</div>
    <div class="row"><div>Hub: <span class="sid hub" id="h_sid">—</span></div></div>
    <div class="row" style="margin-top:10px">
      <label>Label / intended name (optional): <input id="h_label" placeholder="e.g. Peach Creek Solar HUB 1"
        oninput="setlabel('hub',this.value)" style="width:280px"></label>
    </div>
    <div class="row" style="margin-top:12px">
      <button class="primary hub" id="h_btnflash" onclick="act('hub','flash')">⚡ Flash &amp; format</button>
      <button id="h_btnread" onclick="act('hub','read')">Read ID only (skip flash)</button>
      <button id="h_btnskip" onclick="act('hub','skip')">Skip / cancel</button>
    </div>
    <div class="row" style="margin-top:12px;color:var(--mut);font-size:13px">
      <div class="step" id="h_s1">1 · Flash firmware</div><span>→</span>
      <div class="step" id="h_s2">2 · Read HR-id</div><span>→</span>
      <div class="step" id="h_s3">3 · Scan RFID tag</div><span>→</span>
      <div class="step" id="h_s4">4 · Saved</div>
    </div>
    <div class="note" id="h_note"></div>
    <div id="h_logwrap" style="margin-top:12px;display:none"><pre id="h_log"></pre></div>
  </div>
  <div class="card">
    <div class="row" style="justify-content:space-between">
      <b>Registered hubs (<span id="h_count">0</span>)</b>
      <button onclick="act('hub','sync')">Sync pending to Backend (<span id="h_pending">0</span>)</button>
    </div>
    <table><thead><tr><th>Hub ID</th><th>RFID UID</th><th>Label / name</th><th>Board</th><th>PB</th><th>When</th></tr></thead>
    <tbody id="h_rows"></tbody></table>
  </div>
</div>

</div>
<script>
let TAB='sensor';
const BOARD_NOTE={v3:'Flashes over USB (CP2102 / ttyUSB), hands-off.',
  v4:'Native USB (ttyACM). Battery reading on V4 is unverified — the radio is fine; check battery mV against a meter before trusting it.',
  tbeam:'Native USB (ttyACM). A full flash erases any stored WiFi/role (expected for a fresh format).'};

async function setTab(t){
  TAB=t;
  document.getElementById('tab-sensor').className='tab'+(t==='sensor'?' active':'');
  document.getElementById('tab-hub').className='tab hub'+(t==='hub'?' active':'');
  document.getElementById('pane-sensor').className=(t==='sensor'?'':'hide');
  document.getElementById('pane-hub').className=(t==='hub'?'':'hide');
  await fetch('/active?v='+t,{method:'POST'});   // route RFID taps to this tab
  poll();
}
async function act(tab,a){const pfx=(tab==='hub'?'/hub/':'/');await fetch(pfx+a,{method:'POST'});poll();}
async function setpcb(v){await fetch('/pcb?v='+encodeURIComponent(v),{method:'POST'});}
async function setboard(v){await fetch('/hub/board?v='+encodeURIComponent(v),{method:'POST'});
  document.getElementById('h_note').textContent=BOARD_NOTE[v]||'';poll();}
let lblT={};
function setlabel(tab,v){clearTimeout(lblT[tab]);const pfx=(tab==='hub'?'/hub/':'/');
  lblT[tab]=setTimeout(()=>fetch(pfx+'label?v='+encodeURIComponent(v),{method:'POST'}),300);}

function stepcls(prefix,s){
  const map={IDLE:0,FLASHING:1,READING:2,TAGGING:3,WAIT_REMOVE:4,SAVED:4};
  const n=map[s]||0;
  for(let i=1;i<=4;i++)document.getElementById(prefix+i).className='step'+((i===n||(n===4&&i===4))?' active':'');
}
function paintMsg(el,msg){el.textContent=msg||' ';
  el.className='status'+(msg&&msg[0]==='✓'?' ok':(msg&&msg[0]==='⚠'?' warn':''));}
function paintRows(tbodyId,recs,idKey,extraKey){
  const tb=document.getElementById(tbodyId);tb.innerHTML='';
  for(const r of recs){const tr=document.createElement('tr');
    tr.innerHTML=`<td class="mono">${r[idKey]||''}</td><td class="mono uid">${r.uid}</td>`+
      `<td>${r.label||''}</td><td>${r[extraKey]||''}</td>`+
      `<td>${r.pb_synced?'<span class="ok">✓</span>':'<span class="warn" title="'+(r.pb_note||'')+'">pending</span>'}</td>`+
      `<td>${(r.assigned_at||'').replace('T',' ')}</td>`;
    tb.appendChild(tr);}
}

async function pollSensor(){
  let s;try{s=await(await fetch('/status')).json();}catch(e){return;}
  const prompt={IDLE:'Plug in a sensor, then Flash or Read ID',
    FLASHING:'Flashing firmware…',READING:'Reading sensor ID…',
    TAGGING:'Scan the RFID tag now',
    WAIT_REMOVE:'Saved — lift the tag for the next sensor'}[s.state]||'—';
  document.getElementById('s_prompt').textContent=prompt;
  paintMsg(document.getElementById('s_msg'),s.message);
  document.getElementById('s_sid').textContent=s.device_id||'—';
  document.getElementById('s_count').textContent=s.count;
  document.getElementById('s_pending').textContent=s.pending;
  const pp=document.getElementById('s_portpill');pp.textContent=s.port?('● '+s.port):'no board';
  pp.className='pill '+(s.port?'good':'bad');
  document.getElementById('s_btnflash').disabled=s.busy;
  document.getElementById('s_btnread').disabled=s.busy;
  stepcls('s_s',s.state);
  const lw=document.getElementById('s_logwrap');
  if(s.flash_log){lw.style.display='block';document.getElementById('s_log').textContent=s.flash_log;}else{lw.style.display='none';}
  paintRows('s_rows',s.records,'sensor_id','pcb');
}
async function pollHub(){
  let s;try{s=await(await fetch('/hub/status')).json();}catch(e){return;}
  const prompt={IDLE:'Pick the board, plug it in, then Flash or Read ID',
    FLASHING:'Flashing firmware…',READING:'Reading hub ID (esptool read-mac)…',
    TAGGING:'Scan the RFID tag now',
    WAIT_REMOVE:'Saved — lift the tag for the next hub'}[s.state]||'—';
  document.getElementById('h_prompt').textContent=prompt;
  paintMsg(document.getElementById('h_msg'),s.message);
  document.getElementById('h_sid').textContent=s.device_id||'—';
  document.getElementById('h_count').textContent=s.count;
  document.getElementById('h_pending').textContent=s.pending;
  const pp=document.getElementById('h_portpill');pp.textContent=s.port?('● '+s.port):'no board';
  pp.className='pill '+(s.port?'good':'bad');
  const fw=document.getElementById('h_fwpill');fw.textContent=s.fw_ready?'firmware ●':'firmware ✕';
  fw.className='pill '+(s.fw_ready?'good':'bad');
  fw.title=s.fw_ready?'':'built image missing for '+s.board_name;
  document.getElementById('h_btnflash').disabled=s.busy||!s.fw_ready;
  document.getElementById('h_btnread').disabled=s.busy;
  stepcls('h_s',s.state);
  const lw=document.getElementById('h_logwrap');
  if(s.flash_log){lw.style.display='block';document.getElementById('h_log').textContent=s.flash_log;}else{lw.style.display='none';}
  paintRows('h_rows',s.records,'hub_id','board_name');
}
async function pollReader(){
  try{const r=await(await fetch('/reader')).json();
    for(const id of ['rdrpill','rdrpill2']){const e=document.getElementById(id);if(!e)continue;
      // The USB keyboard-wedge scanner is always armed in the browser, so the
      // pill stays green even when the server-side RL863 HF reader is absent.
      e.textContent=r.ok?'RFID reader ●':'USB scanner ⌨ ●';
      e.className='pill good';
      e.title=r.ok?(r.note||''):('Keyboard-wedge scan armed (Netum / Yanzeo HID). RL863: '+(r.note||'n/a'));}}catch(e){}
}
async function poll(){ if(TAB==='hub')pollHub(); else pollSensor(); pollReader(); }
async function pbprobe(){try{const r=await(await fetch('/pbstatus')).json();
  const e=document.getElementById('pbpill');if(e){e.textContent='Backend '+(r.ok?'●':'✕');
  e.className='pill '+(r.ok?'good':'bad');e.title=r.note||'';}}catch(e){}}
// --- USB keyboard-wedge scanner (Netum DS8500 / Yanzeo HID) ----------------
// A wedge scanner "types" the tag as a fast burst of keystrokes ending in Enter
// (or Tab). We buffer keystrokes and, on a fast burst of >=MINLEN chars, treat
// it as a scan: swallow the keys and POST the code to the active tab. Slow human
// typing never accumulates past one char, so the label fields keep working.
(function(){
  const MINLEN=6, GAP=60;   // ms: a longer pause between keys starts a new burst
  let buf='', last=0;
  async function sendScan(uid){try{await fetch('/scan?uid='+encodeURIComponent(uid),{method:'POST'});poll();}catch(e){}}
  document.addEventListener('keydown',function(e){
    if(e.ctrlKey||e.altKey||e.metaKey)return;
    const now=Date.now();
    if(now-last>GAP)buf='';                 // gap too long → human typing, reset
    last=now;
    if(e.key==='Enter'||e.key==='Tab'){
      if(buf.length>=MINLEN){e.preventDefault();sendScan(buf.trim());}
      buf='';
      return;
    }
    if(e.key.length===1)buf+=e.key;         // a single printable character
  },true);
})();
setInterval(poll,300);poll();pbprobe();setInterval(pbprobe,20000);
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        p = urlparse(self.path)
        if p.path == "/":
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif p.path == "/status":
            self._send(200, json.dumps(SENSOR.snapshot()))
        elif p.path == "/hub/status":
            self._send(200, json.dumps(HUB.snapshot()))
        elif p.path == "/reader":
            self._send(200, json.dumps({"ok": READER_OK, "note": READER_NOTE}))
        elif p.path == "/pbstatus":
            ok, note = app_status()
            self._send(200, json.dumps({"ok": ok, "note": note}))
        else:
            self._send(404, "{}")

    def do_POST(self):
        global ACTIVE
        p = urlparse(self.path); q = parse_qs(p.query)
        # sensor routes
        if   p.path == "/flash": SENSOR.do_flash()
        elif p.path == "/read":  SENSOR.do_read_only()
        elif p.path == "/skip":  SENSOR.skip()
        elif p.path == "/sync":  SENSOR.sync_pending()
        elif p.path == "/pcb":   SENSOR.set_pcb(q.get("v", ["v3b"])[0])
        elif p.path == "/label": SENSOR.set_label(q.get("v", [""])[0])
        # hub routes
        elif p.path == "/hub/flash": HUB.do_flash()
        elif p.path == "/hub/read":  HUB.do_read_only()
        elif p.path == "/hub/skip":  HUB.skip()
        elif p.path == "/hub/sync":  HUB.sync_pending()
        elif p.path == "/hub/board": HUB.set_board(q.get("v", [DEFAULT_BOARD])[0])
        elif p.path == "/hub/label": HUB.set_label(q.get("v", [""])[0])
        # which tab the RFID reader routes tags to
        elif p.path == "/active":
            ACTIVE = "hub" if q.get("v", ["sensor"])[0] == "hub" else "sensor"
        # keyboard-wedge scan (Netum DS8500 / Yanzeo HID) → active tab
        elif p.path == "/scan":
            (HUB if ACTIVE == "hub" else SENSOR).scan(q.get("uid", [""])[0])
        else:
            self._send(404, "{}"); return
        self._send(200, json.dumps({"ok": True}))

    def log_message(self, *a):
        pass


def main():
    threading.Thread(target=poll_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    url = f"http://localhost:{PORT}"
    print(f"[*] Format Hive Devices → {url}")
    print(f"[*] Sensor firmware: {SENSOR_FIRMWARE[DEFAULT_PCB]}")
    for b, info in HUB_FIRMWARE.items():
        print(f"[*] Hub firmware [{b}] {info['name']}: "
              f"{'OK' if os.path.exists(info['img']) else 'MISSING'}  {info['img']}")
    print(f"[*] Sensor mappings → {SENSOR_SAVE}")
    print(f"[*] Hub mappings    → {HUB_SAVE}")
    if not HAVE_READER_LIB:
        print(f"[!] RL863 driver not importable: {_READER_IMPORT_ERR}")
    try:
        import webbrowser; webbrowser.open(url)
    except Exception:
        pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[*] stopped.")


if __name__ == "__main__":
    main()
