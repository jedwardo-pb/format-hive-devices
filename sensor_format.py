#!/usr/bin/env python3
"""
Hive-sensor FORMAT / provisioning tool
==================================================

One hands-off station for turning a bare Heltec Wireless Stick Lite V3 into a
tagged, registered hive sensor. Per board it:

  1. FLASHES the hive_sensor_fw firmware (audio + temp/humidity + battery),
     v2.2 or v3b carrier pin-map.
  2. READS BACK the sensor's identity (HS-<MAC>) over USB serial.
  3. Waits for you to place an RFID tag on the RL863 reader, then ASSOCIATES
     that tag's UID with this sensor so a later scan says exactly which board
     it is.
  4. SAVES the mapping to sensor_assignments.json and tries to push it to the
     backend app (see app_sync — currently a stub while the app's custom
     hostname cert is down; the mapping is always kept locally regardless).

Run:   python3 sensor_format.py          then open http://localhost:8044
(The "Format Hive Sensor" desktop icon launches exactly this.)

Reuses the proven RL863 driver from ~/rfid_debug (rl863_reader.Reader).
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
SAVE = os.path.join(HERE, "sensor_assignments.json")
PORT = 8044
PRESENT_HOLD = 0.5          # s a "no tag" must persist before the tag counts as removed

# Firmware images (pre-built in the hive-bridge tree). One per carrier PCB rev.
FW_ROOT = os.path.expanduser("~/hive-bridge/sketches/hive_sensor_fw")
FIRMWARE = {
    "v3b":  os.path.join(FW_ROOT, "build_v3b", "hive_sensor_fw.ino.merged.bin"),
    "v2.2": os.path.join(FW_ROOT, "build",
                         "Heltec-esp32.esp32.heltec_wireless_stick_lite_V3",
                         "hive_sensor_fw.ino.merged.bin"),
}
DEFAULT_PCB = "v3b"
ID_RE = re.compile(rb"HS-([0-9A-Fa-f]{12})")


# ===========================================================================
# Hardware helpers
# ===========================================================================
def find_litestick_port():
    """Return the /dev/ttyUSB* path of a connected Heltec (CP2102), or None."""
    for link in glob.glob("/dev/serial/by-id/*CP2102*"):
        try:
            return os.path.realpath(link)
        except Exception:
            pass
    # fallback: any ttyUSB
    cands = sorted(glob.glob("/dev/ttyUSB*"))
    return cands[0] if cands else None


def flash_firmware(port, pcb):
    """Flash the merged image at 0x0. Returns (ok, log_text)."""
    img = FIRMWARE.get(pcb)
    if not img or not os.path.exists(img):
        return False, f"firmware image for PCB {pcb} not found:\n  {img}"
    cmd = [sys.executable, "-m", "esptool", "--chip", "esp32s3",
           "--port", port, "--baud", "460800",
           "write-flash", "0x0", img]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        ok = (r.returncode == 0)
        log = (r.stdout or "") + (r.stderr or "")
        # keep the log compact
        tail = "\n".join([l for l in log.splitlines()
                          if any(k in l for k in ("MAC:", "Writing", "Wrote",
                                                  "Verifying", "Hash", "error",
                                                  "Error", "Fatal"))][-12:])
        return ok, tail or log[-800:]
    except subprocess.TimeoutExpired:
        return False, "flash timed out after 180 s"
    except Exception as e:
        return False, f"flash failed: {e}"


def read_sensor_id(port, settle=9.0):
    """Reset the board and read its HS-<MAC> identity from the serial banner.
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
        # nudge it into bench mode so the HS- banner prints promptly & it stays awake
        t0 = time.time()
        while time.time() - t0 < 1.5:
            p.write(b"bench\r\n"); time.sleep(0.2)
        buf = b""
        end = time.time() + settle
        while time.time() < end:
            data = p.read(512)
            if data:
                buf += data
                m = ID_RE.search(buf)
                if m:
                    sid = "HS-" + m.group(1).decode().upper()
                    return sid, buf.decode("utf-8", "replace")[-600:]
        return None, buf.decode("utf-8", "replace")[-600:]
    finally:
        try: p.close()
        except Exception: pass


# ===========================================================================
# backend app sync  (STUB — see status note)
# ===========================================================================
APP_BASE = os.environ.get("HIVE_APP_BASE", "https://app.example.com")

def app_status():
    """Quick reachability probe for the backend app. Returns (ok, note)."""
    try:
        ctx = ssl.create_default_context()
        req = urllib.request.Request(APP_BASE + "/", method="HEAD")
        urllib.request.urlopen(req, timeout=6, context=ctx)
        return True, "reachable"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"

def app_sync(record):
    """Push one {uid, sensor_id, label} mapping to the backend app.

    TODO: wire this to the real endpoint once the backend app is back up and
    its sensor data-model is known (the custom-hostname TLS cert is currently
    failing, so the app can't be inspected). Until then the mapping is saved
    locally and flagged pb_synced=false; re-run 'Sync pending to Backend' later.
    """
    ok, note = app_status()
    if not ok:
        return False, f"Backend unreachable ({note})"
    # --- placeholder for the real call, e.g.: -------------------------------
    # data = json.dumps({"rfid": record["uid"],
    #                    "sensor_id": record["sensor_id"],
    #                    "label": record.get("label", "")}).encode()
    # req = urllib.request.Request(APP_BASE + "/api/sensors/tag",
    #        data=data, headers={"Content-Type": "application/json",
    #                            "Authorization": "Bearer <token>"}, method="POST")
    # urllib.request.urlopen(req, timeout=10)
    return False, "Backend reachable, but the sensor endpoint is not wired yet"


# ===========================================================================
# Provisioning state machine
# ===========================================================================
class Provisioner:
    def __init__(self):
        self.lock = threading.Lock()
        self.state = "IDLE"      # IDLE -> FLASHING -> READING -> TAGGING -> SAVED(->WAIT_REMOVE)-> IDLE
        self.pcb = DEFAULT_PCB
        self.port = None
        self.sensor_id = None
        self.label = ""
        self.message = "Plug in a litestick, choose the PCB rev, then Flash or Read ID."
        self.flash_log = ""
        self.detected = None            # UID currently on the reader
        self.last_present = 0.0
        self.reader_ok = False
        self.reader_note = ""
        self.records = {}               # uid -> record
        self.busy = False               # a flash/read is running
        self.load()

    # persistence ----------------------------------------------------------
    def load(self):
        if os.path.exists(SAVE):
            try:
                d = json.load(open(SAVE))
                self.records = {r["uid"]: r for r in d.get("sensors", [])}
            except Exception:
                self.records = {}

    def save(self):
        d = {"updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
             "count": len(self.records),
             "sensors": list(self.records.values()),
             "by_sensor": {r["sensor_id"]: r["uid"] for r in self.records.values()}}
        tmp = SAVE + ".tmp"
        json.dump(d, open(tmp, "w"), indent=2)
        os.replace(tmp, SAVE)

    # long operations run in a worker thread so the HTTP server stays live --
    def _run_async(self, fn):
        if self.busy:
            return
        self.busy = True
        threading.Thread(target=fn, daemon=True).start()

    def do_flash(self):
        def work():
            try:
                port = find_litestick_port()
                if not port:
                    self._set(message="No litestick found. Plug one in over USB.",
                              state="IDLE"); return
                self._set(port=port, state="FLASHING",
                          message=f"Flashing {self.pcb} firmware to {port} …")
                ok, log = flash_firmware(port, self.pcb)
                self._set(flash_log=log)
                if not ok:
                    self._set(state="IDLE", message="Flash FAILED — see log below.")
                    return
                self._set(state="READING", message="Flashed. Reading sensor ID …")
                self._read_id(port)
            finally:
                self.busy = False
        self._run_async(work)

    def do_read_only(self):
        """Skip flashing (board already has firmware) — just read its ID."""
        def work():
            try:
                port = find_litestick_port()
                if not port:
                    self._set(message="No litestick found. Plug one in over USB.",
                              state="IDLE"); return
                self._set(port=port, state="READING",
                          message="Reading sensor ID (no reflash) …")
                self._read_id(port)
            finally:
                self.busy = False
        self._run_async(work)

    def _read_id(self, port):
        sid, excerpt = read_sensor_id(port)
        if not sid:
            self._set(state="IDLE",
                      message="Could not read a sensor ID. Check the cable / try again.",
                      flash_log=excerpt)
            return
        with self.lock:
            self.sensor_id = sid
            self.state = "TAGGING"
            existing = next((r for r in self.records.values() if r["sensor_id"] == sid), None)
            if existing:
                self.message = (f"{sid} is already tagged → {existing['uid']}. "
                                f"Place a tag to RE-assign, or Skip.")
            else:
                self.message = f"{sid} ready. Place its RFID tag on the reader."

    # reader tick (called from poll thread) --------------------------------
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
                    self.sensor_id = None
                    self.label = ""
                    self.message = "Tag lifted. Ready for the next sensor."
                return
            if self.state != "TAGGING" or uid is None:
                return
            # assign this tag to the current sensor
            if uid in self.records and self.records[uid]["sensor_id"] != self.sensor_id:
                self.message = (f"⚠ Tag {uid} already belongs to "
                                f"{self.records[uid]['sensor_id']}. Use another tag or Skip.")
                return
            rec = {
                "uid": uid,
                "sensor_id": self.sensor_id,
                "label": self.label,
                "pcb": self.pcb,
                "assigned_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "pb_synced": False,
                "pb_note": "",
            }
            synced, note = app_sync(rec)
            rec["pb_synced"] = synced
            rec["pb_note"] = note
            self.records[uid] = rec
            self.save()
            tick = "✓" if synced else "✓ (local only)"
            self.message = f"{tick} {self.sensor_id} ← tag {uid}. Backend: {note}"
            self.state = "WAIT_REMOVE"

    def skip(self):
        with self.lock:
            if self.state in ("TAGGING", "WAIT_REMOVE"):
                self.state = "IDLE"
                self.sensor_id = None
                self.message = "Skipped. Ready for the next sensor."

    def set_pcb(self, pcb):
        with self.lock:
            if pcb in FIRMWARE:
                self.pcb = pcb
                self.message = f"PCB set to {pcb}."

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

    # helpers --------------------------------------------------------------
    def _set(self, **kw):
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)

    def snapshot(self):
        with self.lock:
            port = self.port or find_litestick_port()
            recs = sorted(self.records.values(), key=lambda r: r["assigned_at"], reverse=True)
            return {
                "state": self.state, "pcb": self.pcb, "port": port,
                "sensor_id": self.sensor_id, "label": self.label,
                "message": self.message, "detected": self.detected,
                "reader_ok": self.reader_ok, "reader_note": self.reader_note,
                "busy": self.busy, "flash_log": self.flash_log,
                "count": len(self.records),
                "pending": sum(1 for r in self.records.values() if not r.get("pb_synced")),
                "records": recs[:50],
                "have_serial": HAVE_SERIAL, "have_reader_lib": HAVE_READER_LIB,
            }


PROV = Provisioner()


# ===========================================================================
# RFID reader thread
# ===========================================================================
def poll_loop():
    if not HAVE_READER_LIB:
        PROV.reader_note = f"RL863 driver not importable: {_READER_IMPORT_ERR}"
        return
    rdr = None
    while True:
        try:
            if rdr is None:
                rdr = Reader().open()
                PROV.reader_ok = True
                PROV.reader_note = "connected"
            uid = rdr.poll_uid()
            PROV.tick(uid)
        except Exception as e:
            PROV.reader_ok = False
            PROV.reader_note = f"{e} (retrying…)"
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
<title>Format Hive Sensor</title><style>
:root{--bg:#0f1115;--card:#1a1d24;--ink:#e8eaed;--mut:#9aa0aa;--ok:#39d98a;--warn:#ffcc55;--accent:#f0b429;--line:#2a2e37;--bad:#ff8080}
*{box-sizing:border-box}body{margin:0;font:16px/1.45 system-ui,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--ink)}
.wrap{max-width:900px;margin:0 auto;padding:18px 16px 70px}
h1{font-size:19px;margin:2px 0}.sub{color:var(--mut);font-size:13px;margin-bottom:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px;margin-bottom:14px}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.prompt{font-size:21px;font-weight:650;margin:4px 0}
.status{min-height:22px;font-size:15px;margin:6px 0}.ok{color:var(--ok)}.warn{color:var(--warn)}.bad{color:var(--bad)}
.sid{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:22px;color:var(--accent);font-weight:700}
.uid{font-family:ui-monospace,Menlo,Consolas,monospace;color:#9ecbff}
.pill{font-size:12px;padding:3px 9px;border-radius:999px;border:1px solid var(--line);color:var(--mut)}
.pill.good{color:var(--ok);border-color:#2c5}.pill.bad{color:var(--bad);border-color:#633}
button{background:#232732;color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:10px 15px;font-size:14px;cursor:pointer}
button:hover{border-color:var(--accent)}button.primary{background:var(--accent);color:#1a1200;border-color:var(--accent);font-weight:700}
button:disabled{opacity:.4;cursor:not-allowed}
input,select{background:#15181e;color:var(--ink);border:1px solid var(--line);border-radius:8px;padding:8px 10px;font-size:14px}
table{width:100%;border-collapse:collapse;font-size:13px}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line)}
th{color:var(--mut);font-weight:600}.mono{font-family:ui-monospace,Menlo,Consolas,monospace}
pre{background:#0b0d11;border:1px solid var(--line);border-radius:8px;padding:10px;font-size:12px;overflow:auto;max-height:160px;color:#bcd}
.step{display:flex;align-items:center;gap:8px;margin:2px 0;color:var(--mut);font-size:13px}
.step b{color:var(--ink)}.step.active{color:var(--accent)}
</style></head><body><div class="wrap">
<h1>🐝 Format Hive Sensor</h1>
<div class="sub">Flash firmware · read sensor ID · tag it with RFID · register in the backend</div>

<div class="card">
  <div class="row" style="justify-content:space-between">
    <div class="row">
      <label>Carrier PCB:
        <select id="pcb" onchange="setpcb(this.value)">
          <option value="v3b">v3b (SDA33/SCL34)</option>
          <option value="v2.2">v2.2 (SDA6/SCL7)</option>
        </select></label>
      <span class="pill" id="portpill">port…</span>
    </div>
    <div class="row">
      <span class="pill" id="rdrpill">reader…</span>
      <span class="pill" id="pbpill">Backend…</span>
    </div>
  </div>
</div>

<div class="card">
  <div class="prompt" id="prompt">—</div>
  <div class="status" id="msg">&nbsp;</div>
  <div class="row">
    <div>Sensor: <span class="sid" id="sid">—</span></div>
  </div>
  <div class="row" style="margin-top:10px">
    <label>Label (optional): <input id="label" placeholder="e.g. Hive 3 / V2-1" oninput="setlabel(this.value)" style="width:220px"></label>
  </div>
  <div class="row" style="margin-top:12px">
    <button class="primary" id="btnflash" onclick="act('flash')">⚡ Flash &amp; format</button>
    <button id="btnread" onclick="act('read')">Read ID only (skip flash)</button>
    <button id="btnskip" onclick="act('skip')">Skip / cancel</button>
  </div>
  <div class="row" style="margin-top:12px;color:var(--mut);font-size:13px">
    <div class="step" id="s1">1 · Flash firmware</div><span>→</span>
    <div class="step" id="s2">2 · Read HS-id</div><span>→</span>
    <div class="step" id="s3">3 · Scan RFID tag</div><span>→</span>
    <div class="step" id="s4">4 · Saved</div>
  </div>
  <div id="logwrap" style="margin-top:12px;display:none"><pre id="log"></pre></div>
</div>

<div class="card">
  <div class="row" style="justify-content:space-between">
    <b>Registered sensors (<span id="count">0</span>)</b>
    <button onclick="act('sync')">Sync pending to Backend (<span id="pending">0</span>)</button>
  </div>
  <table><thead><tr><th>Sensor ID</th><th>RFID UID</th><th>Label</th><th>PCB</th><th>PB</th><th>When</th></tr></thead>
  <tbody id="rows"></tbody></table>
</div>
</div>
<script>
async function act(a){await fetch('/'+a,{method:'POST'});poll();}
async function setpcb(v){await fetch('/pcb?v='+encodeURIComponent(v),{method:'POST'});}
let lblT;
function setlabel(v){clearTimeout(lblT);lblT=setTimeout(()=>fetch('/label?v='+encodeURIComponent(v),{method:'POST'}),300);}
function stepcls(s){
  const map={IDLE:0,FLASHING:1,READING:2,TAGGING:3,WAIT_REMOVE:4,SAVED:4};
  const n=map[s]||0;
  for(let i=1;i<=4;i++)document.getElementById('s'+i).className='step'+((i===n||(n===4&&i===4))?' active':'');
}
async function poll(){
  let s;try{s=await(await fetch('/status')).json();}catch(e){return;}
  const prompt={IDLE:'Plug in a sensor, then Flash or Read ID',
    FLASHING:'Flashing firmware…',READING:'Reading sensor ID…',
    TAGGING:'Place the RFID tag on the reader',
    WAIT_REMOVE:'Saved — lift the tag for the next sensor'}[s.state]||'—';
  document.getElementById('prompt').textContent=prompt;
  const msg=document.getElementById('msg');msg.textContent=s.message||' ';
  msg.className='status'+(s.message&&s.message[0]==='✓'?' ok':(s.message&&s.message[0]==='⚠'?' warn':''));
  document.getElementById('sid').textContent=s.sensor_id||'—';
  document.getElementById('count').textContent=s.count;
  document.getElementById('pending').textContent=s.pending;
  // pills
  const pp=document.getElementById('portpill');pp.textContent=s.port?('● '+s.port):'no board';
  pp.className='pill '+(s.port?'good':'bad');
  const rp=document.getElementById('rdrpill');rp.textContent=s.reader_ok?'RFID reader ●':'RFID reader ✕';
  rp.className='pill '+(s.reader_ok?'good':'bad');rp.title=s.reader_note||'';
  // buttons
  document.getElementById('btnflash').disabled=s.busy;
  document.getElementById('btnread').disabled=s.busy;
  stepcls(s.state);
  // log
  const lw=document.getElementById('logwrap');
  if(s.flash_log){lw.style.display='block';document.getElementById('log').textContent=s.flash_log;}else{lw.style.display='none';}
  // table
  const tb=document.getElementById('rows');tb.innerHTML='';
  for(const r of s.records){const tr=document.createElement('tr');
    tr.innerHTML=`<td class="mono">${r.sensor_id}</td><td class="mono uid">${r.uid}</td>`+
      `<td>${r.label||''}</td><td>${r.pcb||''}</td>`+
      `<td>${r.pb_synced?'<span class="ok">✓</span>':'<span class="warn" title="'+(r.pb_note||'')+'">pending</span>'}</td>`+
      `<td>${(r.assigned_at||'').replace('T',' ')}</td>`;
    tb.appendChild(tr);}
  if(s.pbNoteDone)return;
}
// one-shot Backend probe for the header pill
async function pbprobe(){try{const r=await(await fetch('/pbstatus')).json();
  const e=document.getElementById('pbpill');e.textContent='Backend '+(r.ok?'●':'✕');
  e.className='pill '+(r.ok?'good':'bad');e.title=r.note||'';}catch(e){}}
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
            self._send(200, json.dumps(PROV.snapshot()))
        elif p.path == "/pbstatus":
            ok, note = app_status()
            self._send(200, json.dumps({"ok": ok, "note": note}))
        else:
            self._send(404, "{}")

    def do_POST(self):
        p = urlparse(self.path); q = parse_qs(p.query)
        if   p.path == "/flash": PROV.do_flash()
        elif p.path == "/read":  PROV.do_read_only()
        elif p.path == "/skip":  PROV.skip()
        elif p.path == "/sync":  PROV.sync_pending()
        elif p.path == "/pcb":   PROV.set_pcb(q.get("v", ["v3b"])[0])
        elif p.path == "/label": PROV.set_label(q.get("v", [""])[0])
        else:
            self._send(404, "{}"); return
        self._send(200, json.dumps({"ok": True}))

    def log_message(self, *a):
        pass


def main():
    threading.Thread(target=poll_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    url = f"http://localhost:{PORT}"
    print(f"[*] Format Hive Sensor → {url}")
    print(f"[*] Firmware: {FIRMWARE[DEFAULT_PCB]}")
    print(f"[*] Saving mappings to {SAVE}")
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
