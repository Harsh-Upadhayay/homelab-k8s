#!/usr/bin/env python3
"""Immich -> Google Photos relay.

Pulls originals from Immich over its HTTP API, feeds them to the handset's Google
Photos backup, waits for the batch to reach the cloud, then deletes the local
copies to reclaim phone storage. Repeats forever.

Safety invariant: Immich is the source of truth and the phone is disposable.
A file is only ever deleted from the phone after its batch reports "Backup
complete", and even a wrongly-deleted file is re-derivable from Immich — so no
original can be lost. The relay only deletes files it pushed (RELAY_PREFIX),
never the handset's own camera roll.

All device control is over adb: the phone is not rooted and Google Photos here is
the ReVanced build, so the app UI (via uiautomator) is the only backup-state
oracle. See docs/superpowers/specs/2026-09-02-immich-google-photos-relay-design.md.

Live Photos: Immich stores an iPhone Live Photo as two assets, a visible still
(livePhotoVideoId -> the clip) and a HIDDEN clip. Android Google Photos cannot pair
two separate files, so pushing both gave a static photo plus a stray video. The
relay instead never pushes hidden assets, and muxes each still with its clip into
one Android Motion Photo (Google's Motion Photo format 1.0), which Google Photos
plays as motion. Stills mirrored before this fix are re-pushed ("backfill"), and
their old standalone clips are binned from Google Photos ("cleanup", see
cleanup_legacy). docs: BEHAVIOR.md §11.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ── configuration (all overridable by env; defaults suit this homelab) ─────────
# Immich serves its REST API under /api (the same host also serves the web SPA at
# the root, so the /api prefix is load-bearing — without it every call 404s).
IMMICH_URL = os.environ.get(
    "IMMICH_URL", "http://immich-server.immich.svc.cluster.local:2283/api").rstrip("/")
IMMICH_API_KEY = os.environ.get("IMMICH_API_KEY", "")
STATE_PATH = os.environ.get("STATE_PATH", "/state/relay-state.json")

# Files are pushed into a folder Google Photos already backs up. The prefix makes
# every relay file identifiable so the delete step can never touch a real photo.
PUSH_DIR = os.environ.get("PUSH_DIR", "/sdcard/DCIM/Camera")
RELAY_PREFIX = os.environ.get("RELAY_PREFIX", "immich_")

# A batch is bounded by bytes so the phone never fills up mid-cycle. The Moto G13
# had ~50 GB free; 15 GB leaves generous headroom for Photos' own working space.
BATCH_MAX_BYTES = int(os.environ.get("BATCH_MAX_BYTES", str(15 * 1024**3)))
BATCH_MAX_FILES = int(os.environ.get("BATCH_MAX_FILES", "300"))

# How long to wait for a batch to finish backing up before giving up on it (it
# will simply be retried on the next pass — nothing is lost).
BACKUP_TIMEOUT_S = int(os.environ.get("BACKUP_TIMEOUT_S", str(6 * 3600)))
BACKUP_POLL_S = int(os.environ.get("BACKUP_POLL_S", "60"))
# Idle wait after a full pass finds nothing new, before reconciling again.
IDLE_INTERVAL_S = int(os.environ.get("IDLE_INTERVAL_S", str(3600)))

PHOTOS_PKG = os.environ.get("PHOTOS_PKG", "app.revanced.android.photos")
ADB = os.environ.get("ADB", "adb")

# Where the live-status snapshot is written and the read-only status page served.
# The page is exposed only on the tailnet (a tailscale LoadBalancer Service), so
# it carries no auth of its own — reaching it already requires being on the
# tailnet. It is strictly read-only: it renders progress, it cannot drive adb.
STATUS_PATH = os.environ.get("STATUS_PATH", "/state/status.json")
STATUS_PORT = int(os.environ.get("STATUS_PORT", "8080"))

# Liveness: /healthz reports unhealthy if the main loop hasn't heartbeated within
# this window, so Kubernetes restarts a genuinely stuck relay (deadlock, wedged
# adb). Generously larger than the longest legitimately-blocking step (a single
# adb push, capped at 600s) so a big-file transfer or the idle wait never trips it.
LIVENESS_MAX_AGE = int(os.environ.get("LIVENESS_MAX_AGE", "900"))

# Live Photos -> Motion Photos. exiftool writes the Motion Photo XMP; it is
# installed at pod start (Debian 13's 13.25 knows the Google Camera/Container
# tags, Debian 12's 12.57 does not). No ffmpeg: Google Photos was verified to play
# the iPhone's MOV embedded untouched, PCM audio included, so the clip is copied
# byte-for-byte rather than re-encoded.
EXIFTOOL = os.environ.get("EXIFTOOL", "exiftool")
# Clean-up of the standalone clips the pre-fix relay pushed: how many to re-stage
# and bin per round. Each takes ~15 s of UI driving; a round is one unit of work
# between Immich rescans, so new uploads are never stuck behind the whole backlog.
CLEANUP_LEGACY_VIDEOS = os.environ.get("CLEANUP_LEGACY_VIDEOS", "1") == "1"
CLEANUP_GROUP = int(os.environ.get("CLEANUP_GROUP", "40"))


def log(msg: str) -> None:
    print(f"[relay] {time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


# ── live status (served as a read-only page over the tailnet) ───────────────────
# The relay already tracks everything the page needs; set_status just publishes a
# snapshot. It is deliberately best-effort: a status write or a page request must
# never be able to disrupt the actual mirroring loop.
_STATUS_LOCK = threading.Lock()
STATUS: dict = {
    "phase": "starting",       # coarse state machine, mapped to a label in the UI
    "last_event": "",          # the most recent human-readable line
    "started_at": time.time(),  # process start (rate/ETA are "since start")
    "updated_at": time.time(),
    "total": None,             # assets in the Immich library
    "done": None,              # assets confirmed in Google Photos (persisted set)
    "remaining": None,
    "batch_files": None,       # current batch, while one is in flight
    "batch_bytes": None,
    "batch_done": None,        # files pushed so far within the current batch
    "session_start_done": None,  # `done` when this process started, for rate calc
    "immich_ok": None,         # did the last library scan reach Immich?
    "attention": None,         # set when the phone needs a human (backup off, etc.)
    "cleanup_total": None,     # standalone Live-Photo clips the pre-fix relay pushed
    "cleanup_done": None,      # ...of which binned from Google Photos so far
}


def set_status(**kw) -> None:
    with _STATUS_LOCK:
        STATUS.update(kw)
        STATUS["updated_at"] = time.time()
        snap = dict(STATUS)
    try:  # mirror to disk so a restart (and any external reader) sees last state
        tmp = STATUS_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(snap, f)
        os.replace(tmp, STATUS_PATH)
    except OSError:
        pass


_LAST_HB = [0.0]


def heartbeat() -> None:
    """Cheap liveness tick for the long-running inner loops (big downloads, the
    idle wait). Throttled so it can't hammer the disk, it just refreshes
    updated_at so the liveness probe knows the main loop is alive."""
    now = time.time()
    if now - _LAST_HB[0] >= 10:
        _LAST_HB[0] = now
        set_status()


def idle_sleep(seconds: int) -> None:
    """Sleep in short chunks, heartbeating between them, so the idle wait never
    looks like a hang to the liveness probe."""
    end = time.time() + seconds
    while time.time() < end:
        time.sleep(min(30, max(1, end - time.time())))
        set_status()


# The page is a static shell; it fetches /status.json every few seconds and
# renders client-side, so the server never string-builds a whole page per hit.
_PAGE = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Immich → Google Photos relay</title>
<style>
 :root{--bg:#0f1117;--card:#1a1d27;--line:#252936;--fg:#e6e8ee;--muted:#8b90a0;--ok:#3fb950;--warn:#d29922;--bad:#f85149}
 *{box-sizing:border-box}
 body{margin:0;background:var(--bg);color:var(--fg);padding:24px;
      font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
 .wrap{max-width:640px;margin:0 auto}
 h1{font-size:17px;font-weight:600;margin:0 0 2px}
 .sub{color:var(--muted);font-size:13px;margin-bottom:18px}
 .big{font-size:30px;font-weight:700;letter-spacing:-.5px}
 .big .m{color:var(--muted);font-size:17px;font-weight:600}
 .bar{height:20px;background:var(--line);border-radius:10px;overflow:hidden;margin:12px 0 6px}
 .fill{height:100%;width:0;transition:width .6s ease;
       background:linear-gradient(90deg,#4f8cff,#3fb950)}
 .grid{display:grid;grid-template-columns:repeat(2,1fr);gap:12px;margin-top:16px}
 .card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:13px 15px}
 .card .k{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.6px}
 .card .v{font-size:17px;font-weight:600;margin-top:3px}
 .dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px}
 .foot{color:var(--muted);font-size:12px;margin-top:16px;text-align:center}
</style></head><body><div class="wrap">
 <h1>Immich → Google Photos relay</h1>
 <div class="sub" id="phase">loading…</div>
 <div id="attn" style="display:none;background:var(--bad);color:#fff;padding:10px 14px;border-radius:10px;margin-bottom:14px;font-weight:600"></div>
 <div class="big"><span id="done">–</span> <span class="m">/ <span id="total">–</span> assets · <span id="pct">–%</span></span></div>
 <div class="bar"><div class="fill" id="fill"></div></div>
 <div class="grid">
  <div class="card"><div class="k">Current batch</div><div class="v" id="batch">–</div></div>
  <div class="card"><div class="k">Remaining</div><div class="v" id="rem">–</div></div>
  <div class="card"><div class="k">Rate (since start)</div><div class="v" id="rate">–</div></div>
  <div class="card"><div class="k">ETA</div><div class="v" id="eta">–</div></div>
  <div class="card"><div class="k">Immich</div><div class="v" id="immich">–</div></div>
  <div class="card"><div class="k">Old Live-Photo clips binned</div><div class="v" id="clean">–</div></div>
 </div>
 <div class="foot" id="foot">–</div>
</div><script>
var PH={starting:"Starting…",waiting_device:"Waiting for phone…",
 scanning:"Scanning Immich library…",pushing:"Pushing batch to phone…",
 backing_up:"Waiting for Google Photos backup…",reclaiming:"Reclaiming phone storage…",
 cleaning:"Binning old standalone Live-Photo clips…",
 idle:"Idle — watching for new assets"};
function dur(s){if(!isFinite(s)||s<0)return "–";s=Math.round(s);
 var d=Math.floor(s/86400);s-=d*86400;var h=Math.floor(s/3600);s-=h*3600;var m=Math.floor(s/60);
 if(d)return d+"d "+h+"h";if(h)return h+"h "+m+"m";return m+"m";}
function $(i){return document.getElementById(i);}
async function tick(){try{
 var s=await (await fetch("status.json",{cache:"no-store"})).json();
 var total=s.total,done=s.done;
 $("done").textContent=done==null?"–":done.toLocaleString();
 $("total").textContent=total==null?"–":total.toLocaleString();
 var pct=(total&&done!=null)?done/total*100:0;
 $("pct").textContent=pct.toFixed(1)+"%";$("fill").style.width=pct+"%";
 $("rem").textContent=(total!=null&&done!=null)?(total-done).toLocaleString():"–";
 var a=$("attn");if(s.attention){a.textContent="⚠ "+s.attention;a.style.display="block";}else{a.style.display="none";}
 $("phase").textContent=(PH[s.phase]||s.phase||"–")+(s.last_event?" · "+s.last_event:"");
 $("clean").textContent=s.cleanup_total==null?"–":
  (s.cleanup_done||0).toLocaleString()+" / "+s.cleanup_total.toLocaleString();
 $("batch").textContent=s.batch_files?((s.batch_done!=null?s.batch_done+"/":"")+s.batch_files+" files · "+(s.batch_bytes/1048576).toFixed(0)+" MiB"):"—";
 var rate="–",eta="–";
 if(s.session_start_done!=null&&done!=null){
  var el=s.updated_at-s.started_at,mv=done-s.session_start_done;
  if(el>60&&mv>0){rate=(mv/(el/3600)).toFixed(0)+" /hr";
   if(total!=null)eta=dur((total-done)/(mv/el));}}
 $("rate").textContent=rate;$("eta").textContent=eta;
 var io=s.immich_ok,c=io===false?"var(--bad)":(io?"var(--ok)":"var(--muted)");
 $("immich").innerHTML='<span class="dot" style="background:'+c+'"></span>'+
  (io===false?"unreachable":(io?"reachable":"unknown"));
 var age=Date.now()/1000-s.updated_at;
 $("foot").innerHTML="updated "+dur(age)+" ago"+(age>180?
  ' · <span style="color:var(--warn)">stale</span>':"")+" · auto-refresh 8s";
}catch(e){$("phase").textContent="status unavailable ("+e+")";}}
tick();setInterval(tick,8000);
</script></body></html>"""


class _StatusHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # keep HTTP access noise out of the relay log
        pass

    def _send(self, code: int, ctype: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def do_GET(self):  # noqa: N802 — BaseHTTPRequestHandler's required name
        if self.path.startswith("/status.json"):
            with _STATUS_LOCK:
                body = json.dumps(dict(STATUS)).encode()
            self._send(200, "application/json", body)
        elif self.path.startswith("/healthz"):
            # Liveness: healthy only if the main loop heartbeated recently. The
            # status HTTP thread is a daemon independent of the loop, so a plain
            # "ok" here would mask a wedged loop — check the heartbeat instead.
            age = time.time() - STATUS.get("updated_at", 0)
            if age < LIVENESS_MAX_AGE:
                self._send(200, "text/plain", b"ok")
            else:
                self._send(503, "text/plain",
                           f"stale: no heartbeat for {int(age)}s".encode())
        else:
            self._send(200, "text/html; charset=utf-8", _PAGE.encode())


def start_status_server() -> None:
    def serve():
        while True:
            try:
                ThreadingHTTPServer(("0.0.0.0", STATUS_PORT),
                                    _StatusHandler).serve_forever()
            except Exception as e:  # noqa: BLE001 — page must never kill the relay
                log(f"status server error: {e}; retrying in 10s")
                time.sleep(10)
    threading.Thread(target=serve, daemon=True, name="status-http").start()
    log(f"status page serving on :{STATUS_PORT}")


# ── adb helpers ────────────────────────────────────────────────────────────────
def adb(*args: str, timeout: int = 120, check: bool = True,
        binary: bool = False) -> subprocess.CompletedProcess:
    out = subprocess.PIPE
    res = subprocess.run([ADB, *args], stdout=out,
                         stderr=subprocess.PIPE, timeout=timeout)
    if check and res.returncode != 0:
        raise RuntimeError(f"adb {' '.join(args)} failed: "
                           f"{res.stderr.decode('utf-8', 'replace')[:300]}")
    return res


def adb_shell(cmd: str, **kw) -> str:
    return adb("shell", cmd, **kw).stdout.decode("utf-8", "replace")


def wait_for_device() -> None:
    """Block until the handset is present and authorized. Survives phone reboots
    (e.g. after a system update) — the preserved adb key means no re-tap.

    Self-heals the USB-claim race: after a pod restart the fresh adb daemon can
    come up 'blind' when the previous pod's adb server had not yet released the
    device's USB interface, so `adb devices` stays empty even though passthrough
    is fine. When the device stays absent, restart the adb server (kill + start)
    to clear the stale claim instead of waiting for a human to nudge it.

    Also heartbeats the status page each poll so 'waiting for phone' never looks
    frozen (this is otherwise the one phase with no in-loop status write)."""
    misses = 0
    while True:
        try:
            adb("wait-for-device", timeout=BACKUP_POLL_S)
            state = adb_shell("getprop sys.boot_completed", timeout=30).strip()
            devs = adb("devices", timeout=30).stdout.decode()
            if "\tdevice" in devs and state == "1":
                return
            if "unauthorized" in devs:
                log("device present but UNAUTHORIZED — the adb key was not "
                    "accepted; a physical 'Always allow' tap is required once")
        except Exception as e:  # noqa: BLE001 — keep polling through any transient
            log(f"waiting for device: {e}")
        misses += 1
        set_status(phase="waiting_device",
                   last_event=f"waiting for phone… ({misses} polls)")
        # Clear a stale USB claim from the previous pod's adb server. Cheap and
        # safe: wait-for-device has already timed out, so no handshake is in
        # flight. Skip the very first miss so a phone that is merely mid-connect
        # gets one clean poll before we cycle the server under it.
        if misses > 1:
            log("device still absent — restarting adb server to clear any stale "
                "USB claim")
            adb("kill-server", timeout=30, check=False)
            time.sleep(2)
            adb("start-server", timeout=30, check=False)
        time.sleep(BACKUP_POLL_S)


# ── Immich API ─────────────────────────────────────────────────────────────────
def immich(path: str, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(IMMICH_URL + path, data=data, method=method,
                                 headers={"x-api-key": IMMICH_API_KEY,
                                          "Accept": "application/json",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


def list_all_assets() -> tuple[list[dict], dict[str, dict]]:
    """Every non-trashed asset as {id, name, size, live}, split into
    (visible, hidden-by-id). Uses the metadata search endpoint which pages
    deterministically.

    The split is the Live Photo fix. With no visibility filter the endpoint also
    returns HIDDEN assets, and in this library every hidden asset is the motion
    half of a Live Photo, reachable from its still via `livePhotoVideoId`. The
    pre-fix relay mirrored them as stand-alone videos (the stray clip next to
    each static Live Photo in Google Photos). Hidden assets are now never pushed
    on their own: they travel inside their still as a Motion Photo, and are only
    listed so the batch budget can count their bytes and cleanup can find the
    clips that were pushed before."""
    visible: list[dict] = []
    hidden: dict[str, dict] = {}
    page = 1
    while True:
        # withExif gives us fileSizeInByte so batches can be bounded by bytes;
        # isTrashed:false keeps deleted-but-not-purged assets out of the mirror.
        res = immich("/search/metadata", "POST",
                     {"page": page, "size": 1000, "withExif": True,
                      "isTrashed": False})
        items = res.get("assets", {}).get("items", [])
        for a in items:
            rec = {
                "id": a["id"],
                "name": a.get("originalFileName") or f"{a['id']}",
                "size": int((a.get("exifInfo") or {}).get("fileSizeInByte") or 0),
                "live": a.get("livePhotoVideoId"),  # the hidden clip, if any
            }
            if a.get("visibility") == "hidden":
                hidden[rec["id"]] = rec
            else:
                visible.append(rec)
        nxt = res.get("assets", {}).get("nextPage")
        if not nxt:
            break
        page = int(nxt)
    return visible, hidden


def download_original(asset_id: str, dest: str) -> None:
    req = urllib.request.Request(f"{IMMICH_URL}/assets/{asset_id}/original",
                                 headers={"x-api-key": IMMICH_API_KEY})
    with urllib.request.urlopen(req, timeout=300) as r, open(dest, "wb") as f:
        while True:
            chunk = r.read(1024 * 1024)
            if not chunk:
                break
            f.write(chunk)
            heartbeat()  # a multi-GB video download must not look like a hang


# ── Live Photos → Android Motion Photos ────────────────────────────────────────
# Spec: https://developer.android.com/media/platform/motion-photo-format (v1.0).
# A Motion Photo is ONE file: the still, then the clip appended after it, with
# XMP in the still saying where the clip is:
#   Camera:MotionPhoto=1, MotionPhotoVersion=1, MotionPhotoPresentationTimestampUs
#   Container:Directory = [Primary image, MotionPhoto video (Length = its bytes)]
# HEIC adds one rule: the clip must sit inside a top-level `mpvd` box ending the
# file, and the Primary item declares Padding=8 (that box's header). JPEG just
# appends the clip after the image's end marker. The still's pixels and the
# clip's bytes are never re-encoded.
class MotionBuildError(Exception):
    """This one still/clip pair can't be made into a Motion Photo (unsupported
    still format, exiftool rejects the file). Deterministic, so the still is
    mirrored static rather than retried forever."""


_APPLE_STILL_KEY = b"com.apple.quicktime.still-image-time"


def _boxes(buf: bytes, start: int, end: int):
    """Iterate ISO-BMFF boxes (MOV/MP4/HEIC share the format) in buf[start:end]
    as (type, payload_start, box_end)."""
    o = start
    while o + 8 <= end:
        size, typ = struct.unpack(">I4s", buf[o:o + 8])
        hdr = 8
        if size == 1:  # 64-bit size follows the type
            size, hdr = struct.unpack(">Q", buf[o + 8:o + 16])[0], 16
        elif size == 0:  # box runs to the end of its parent
            size = end - o
        if size < hdr or o + size > end:
            return
        yield typ, o + hdr, o + size
        o += size


def _child(buf: bytes, start: int, end: int, typ: bytes):
    return next(((s, e) for t, s, e in _boxes(buf, start, end) if t == typ), None)


def _timescale(buf: bytes, payload: int) -> int:
    """Timescale field of an mvhd/mdhd box: after version+flags and the
    creation/modification times, which are 4 bytes each in v0, 8 in v1."""
    return struct.unpack(">I", buf[payload + (20 if buf[payload] == 1 else 12):]
                         [:4])[0]


def still_frame_us(mov: bytes) -> int:
    """When, inside the clip, the still was taken — Motion Photo's
    PresentationTimestampUs, so playback settles on the right frame.

    Apple marks it with a one-sample timed-metadata track keyed
    com.apple.quicktime.still-image-time. The sample itself sits at media time 0;
    its real position comes from the track's edit list, which starts with an
    "empty edit" lasting exactly up to the shutter moment. (That is why exiftool's
    SampleTime reads 0 — it ignores edit lists.) Verified equal to ffprobe's
    packet time on 10 library clips. Returns -1 (spec: "use the midpoint") if
    the track isn't found."""
    moov = _child(mov, 0, len(mov), b"moov")
    mvhd = moov and _child(mov, *moov, b"mvhd")
    if not mvhd:
        return -1
    movie_ts = _timescale(mov, mvhd[0])
    for typ, s, e in _boxes(mov, *moov):
        if typ != b"trak" or _APPLE_STILL_KEY not in mov[s:e]:
            continue
        mdia = _child(mov, s, e, b"mdia")
        mdhd = mdia and _child(mov, *mdia, b"mdhd")
        edts = _child(mov, s, e, b"edts")
        elst = edts and _child(mov, *edts, b"elst")
        if not (mdhd and elst and movie_ts):
            return -1
        media_ts = _timescale(mov, mdhd[0])
        v1 = mov[elst[0]] == 1
        count = struct.unpack(">I", mov[elst[0] + 4:elst[0] + 8])[0]
        o, empty = elst[0] + 8, 0
        for _ in range(count):
            if v1:
                dur, media_time = struct.unpack(">Qq", mov[o:o + 16])
                o += 20
            else:
                dur, media_time = struct.unpack(">Ii", mov[o:o + 8])
                o += 12
            if media_time == -1:  # empty edit: the track starts later
                empty += dur
                continue
            if not media_ts:
                return -1
            return round((empty / movie_ts - media_time / media_ts) * 1e6)
    return -1


def _exiftool(*args: str) -> str:
    if not shutil.which(EXIFTOOL):
        # Not a per-file problem: raise a plain error so the asset is skipped and
        # retried next pass, never mirrored static for want of a tool.
        raise RuntimeError(f"{EXIFTOOL} not installed")
    res = subprocess.run([EXIFTOOL, *args], stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, timeout=120)
    if res.returncode != 0:
        raise MotionBuildError(res.stderr.decode("utf-8", "replace")[-300:])
    return res.stdout.decode("utf-8", "replace")


def has_embedded_motion(still: str) -> bool:
    """Android-shot motion photos (Pixel .MP.jpg, Samsung) already carry their
    clip inside the still; Immich only extracted a copy of it as the hidden
    asset. Those are pushed as-is."""
    out = _exiftool("-s3", "-n", "-XMP-GCamera:MotionPhoto",
                    "-XMP-GCamera:MicroVideo", "-Samsung:EmbeddedVideoType", still)
    return bool(out.strip())


def build_motion_photo(still: str, still_name: str, clip: str, out: str) -> None:
    ext = still_name.rsplit(".", 1)[-1].lower()
    if ext in ("heic", "heif"):
        mime, heif = "image/heic", True
    elif ext in ("jpg", "jpeg"):
        mime, heif = "image/jpeg", False
    else:
        raise MotionBuildError(f"no Motion Photo form for .{ext} stills")
    with open(clip, "rb") as f:
        video = f.read()  # a Live Photo clip is a few MB
    # Spec MIME for the clip: an iPhone clip is QuickTime, an extracted one MP4.
    vmime = "video/quicktime" if video[4:12] == b"ftypqt  " else "video/mp4"
    shutil.copyfile(still, out)
    # exiftool fills the Directory list-of-structs in order: the 1st value of
    # each field lands on item 0 (Primary), the 2nd on item 1 (the clip).
    # Padding is given once, so only Primary gets it — HEIC only, per the spec.
    _exiftool("-overwrite_original", "-n", "-m",
              "-XMP-GCamera:MotionPhoto=1",
              "-XMP-GCamera:MotionPhotoVersion=1",
              f"-XMP-GCamera:MotionPhotoPresentationTimestampUs={still_frame_us(video)}",
              f"-XMP-GContainer:DirectoryItemMime={mime}",
              "-XMP-GContainer:DirectoryItemSemantic=Primary",
              "-XMP-GContainer:DirectoryItemLength=0",
              *(["-XMP-GContainer:DirectoryItemPadding=8"] if heif else []),
              f"-XMP-GContainer:DirectoryItemMime={vmime}",
              "-XMP-GContainer:DirectoryItemSemantic=MotionPhoto",
              f"-XMP-GContainer:DirectoryItemLength={len(video)}",
              out)
    # Append only after exiftool has rewritten the still: the clip must be the
    # very last bytes of the file (readers seek back Length bytes from EOF).
    with open(out, "ab") as f:
        if heif:
            f.write(struct.pack(">I", 8 + len(video)) + b"mpvd")
        f.write(video)


def prepare_live(a: dict, still: str) -> tuple[str, str, list[str]]:
    """Turn a downloaded Live Photo still into what gets pushed. Returns
    (local file, remote name, extra temp files to remove).

    A failed clip DOWNLOAD propagates (the asset is skipped and retried next
    pass); only a deterministic MotionBuildError falls back to the still alone,
    which is logged — that photo will be static in Google Photos."""
    stem, _, ext = a["name"].replace("/", "_").rpartition(".")
    plain = f"{RELAY_PREFIX}{a['id']}_{a['name'].replace('/', '_')}"
    try:
        if has_embedded_motion(still):
            return still, plain, []
        clip, out = still + ".clip", still + ".mp"
        download_original(a["live"], clip)
        build_motion_photo(still, a["name"], clip, out)
        # The ".MP" suffix is the spec's writer filename pattern (…MP.HEIC).
        return out, f"{RELAY_PREFIX}{a['id']}_{stem}.MP.{ext}", [clip, out]
    except MotionBuildError as e:
        log(f"live photo {a['id']} ({a['name']}): cannot build a Motion Photo "
            f"({e}); mirroring the still alone")
        # Remembered in state, so cleanup KEEPS this photo's old stand-alone
        # clip: it is the only copy of the motion Google Photos will have.
        a["static_live"] = True
        return still, plain, [still + ".clip", still + ".mp"]


# ── Google Photos backup oracle ────────────────────────────────────────────────
# Promo/onboarding dialogs periodically cover the backup status text and would
# otherwise stall detection indefinitely. Tap these dismiss buttons to clear them.
DISMISS_LABELS = ("got it", "no thanks", "no, thanks", "not now", "skip",
                  "dismiss", "maybe later", "done", "continue", "later")
# Text that means backup is not actually running — needs a human, so surface it.
ATTENTION_MARKERS = ("backup is off", "turn on backup", "back up & sync is off",
                     "backup is paused", "sign in", "sign back in",
                     "couldn't back up", "storage full", "account storage full")


def _dump_ui() -> str:
    adb_shell("uiautomator dump /sdcard/ui.xml", timeout=60, check=False)
    return adb_shell("cat /sdcard/ui.xml", timeout=30, check=False)


def _find_node(ui_xml: str, label: str) -> tuple[int, int] | None:
    """Centre of the first node whose text OR content-desc equals `label`.
    Both matter: Android's delete-consent dialog carries the file name only in
    content-desc, Google Photos' buttons carry it in both."""
    for m in re.finditer(r"<node [^>]*>", ui_xml):
        node = m.group(0)
        attrs = dict(re.findall(r'\b(text|content-desc|bounds)="([^"]*)"', node))
        if label in (attrs.get("text"), attrs.get("content-desc")):
            b = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", attrs.get("bounds", ""))
            if b:
                x1, y1, x2, y2 = map(int, b.groups())
                return (x1 + x2) // 2, (y1 + y2) // 2
    return None


def _tap(xy: tuple[int, int]) -> None:
    adb_shell(f"input tap {xy[0]} {xy[1]}", timeout=30, check=False)


def _focus() -> str:
    """The window that has input focus, e.g. '...photos.home.HomeActivity'."""
    out = adb_shell("dumpsys window", timeout=30, check=False)
    m = re.search(r"mCurrentFocus=(\S+ \S+ \S+)", out)
    return m.group(1) if m else ""


def wake_and_unlock() -> None:
    """Screen on and keyguard out of the way, so the app UI is what gets read.
    The handset has no PIN, only the swipe keyguard, which comes back after every
    screen-off; with it up, uiautomator sees the lock screen and the backup
    oracle would wait forever. Swipe only when the keyguard is actually showing —
    a swipe inside Google Photos would just scroll the grid."""
    adb_shell("input keyevent KEYCODE_WAKEUP", timeout=30, check=False)
    pol = adb_shell("dumpsys window policy", timeout=30, check=False)
    if re.search(r"KeyguardServiceDelegate\s+showing=true", pol):
        size = re.search(r"(\d+)x(\d+)", adb_shell("wm size", timeout=30,
                                                   check=False))
        w, h = (int(size.group(1)), int(size.group(2))) if size else (720, 1600)
        adb_shell(f"input swipe {w // 2} {h * 7 // 8} {w // 2} {h // 5} 300",
                  timeout=30, check=False)
        time.sleep(1)


def leave_viewer() -> None:
    """Back out of Google Photos' single-item viewer (or a pending consent
    dialog) to its home grid, where the backup oracle reads its status line.
    Never relaunch HomeActivity directly instead: started without the launcher
    alias it came up with no account selected (seen 2026-12-10)."""
    for _ in range(3):
        if not re.search(r"PhotoPagerActivity|PermissionActivity", _focus()):
            return
        adb_shell("input keyevent KEYCODE_BACK", timeout=30, check=False)
        time.sleep(1.5)


def _dismiss_dialog(ui_xml: str) -> bool:
    """If a known promo-dialog button is on screen, tap its centre. uiautomator
    emits attributes in a fixed order (text before bounds within one <node>), so
    a per-node regex is enough. Returns True if it tapped something."""
    for m in re.finditer(
            r'<node[^>]*\btext="([^"]*)"[^>]*\bbounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
            ui_xml):
        txt = m.group(1).strip().lower()
        if txt and any(lbl == txt for lbl in DISMISS_LABELS):
            x1, y1, x2, y2 = (int(m.group(i)) for i in range(2, 6))
            adb_shell(f"input tap {(x1 + x2) // 2} {(y1 + y2) // 2}",
                      timeout=30, check=False)
            log(f"dismissed Google Photos dialog button: {txt!r}")
            return True
    return False


def backup_complete() -> bool:
    """True when Google Photos reports its backup queue is drained. The global
    'Backup complete' signal means every pushed item in the queue is in the
    cloud; there is no per-file oracle on this unrooted ReVanced build."""
    try:
        wake_and_unlock()
        leave_viewer()  # the status line lives on the home grid, not the viewer
        adb_shell(f"monkey -p {PHOTOS_PKG} -c android.intent.category.LAUNCHER 1",
                  timeout=30, check=False)
        time.sleep(6)
        # Clear up to a few chained promo dialogs before trusting the status text.
        ui_xml = _dump_ui()
        for _ in range(3):
            if not _dismiss_dialog(ui_xml):
                break
            time.sleep(2)
            ui_xml = _dump_ui()
        ui = ui_xml.lower()
    except Exception as e:  # noqa: BLE001
        log(f"backup-oracle read failed: {e}")
        return False
    # Backup disabled / signed out / storage full: the pipeline is stuck until a
    # human acts, so raise it on the status page instead of waiting silently.
    for bad in ATTENTION_MARKERS:
        if bad in ui:
            set_status(attention=f"Google Photos needs a tap on the phone: '{bad}'")
            log(f"ATTENTION: Google Photos not backing up ('{bad}') — needs "
                "manual action on the handset")
            return False
    if "backup complete" in ui:
        set_status(attention=None)
        return True
    # Any of these means the queue is still draining.
    for pending in ("backing up", "backup in progress", "waiting for",
                    "getting ready", "preparing"):
        if pending in ui:
            set_status(attention=None)
            return False
    # Neither string present (Photos not on its home screen): treat as not done.
    return False


def wait_for_backup() -> bool:
    deadline = time.time() + BACKUP_TIMEOUT_S
    start = time.time()
    while time.time() < deadline:
        if backup_complete():
            return True
        # Heartbeat every poll so the status page stays fresh through the wait.
        set_status(last_event="awaiting Google Photos backup… "
                   f"{int(time.time() - start) // 60}m")
        time.sleep(BACKUP_POLL_S)
    return False


# ── state ──────────────────────────────────────────────────────────────────────
# The `done` set is the dedup source of truth: losing it makes the relay re-push
# the whole library (Google Photos' content-hash dedup means no DUPLICATES appear,
# but it is days of wasted work). Two guards: the volume runs multiple Longhorn
# replicas (survives a disk/node loss), and every save also writes a .bak so a
# torn or corrupt primary can be recovered here rather than starting from zero.
#
# Keys:
#   done       asset ids mirrored (any form). For hidden ids this is the legacy
#              set: clips the pre-fix relay pushed as stand-alone videos.
#   live_done  Live Photo still ids mirrored as Motion Photos. A Live Photo still
#              is complete only once it is here; one in `done` but not here is
#              backfill (it reached Google Photos static, before the fix).
#   cleaned    hidden clip ids whose stand-alone Google Photos copy was binned.
#   live_static  Live Photo stills that could not be made a Motion Photo and went
#              static; their old stand-alone clip is never cleaned up.
def load_state() -> dict:
    for path in (STATE_PATH, STATE_PATH + ".bak"):
        try:
            with open(path) as f:
                st = json.load(f)
            if path != STATE_PATH:
                log(f"primary state unreadable — restored from {path} "
                    f"({len(st.get('done', []))} already done)")
            break
        except (FileNotFoundError, json.JSONDecodeError):
            continue
    else:
        st = {}
    for key in ("done", "live_done", "cleaned", "live_static"):
        st.setdefault(key, [])
    return st


def save_state(state: dict) -> None:
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_PATH)  # atomic: a crash never leaves a torn primary
    try:  # rolling backup for corruption/accidental-loss recovery
        shutil.copyfile(STATE_PATH, STATE_PATH + ".bak")
    except OSError:
        pass


# ── batch push / verify / reclaim ──────────────────────────────────────────────
class DeviceLost(Exception):
    """The handset vanished mid-pass. Raised to abort the pass immediately so the
    top-level loop re-enters wait_for_device() (which self-heals the adb server)
    instead of churning every remaining asset against an absent phone — the cause
    of the 2026-09-02 11-hour stall (a device drop turned into 14.5k failed
    pushes, each a wasted Immich download, until the pass finally drained)."""


def device_online() -> bool:
    """Authoritative presence check: adb reports the handset as 'device'. Used to
    tell a genuine device loss (abort the pass) apart from a single bad asset or
    Immich being down (skip and continue — the phone is fine)."""
    try:
        return adb("get-state", timeout=15,
                   check=False).stdout.decode().strip() == "device"
    except Exception:  # noqa: BLE001 — treat any failure to ask as "not online"
        return False


def push_batch(batch: list[dict]) -> list[tuple[dict, str]]:
    """Download each asset from Immich and adb-push it to the phone (a Live
    Photo still as a Motion Photo). Returns (asset, remote path) for every asset
    actually pushed — only those may be marked done once backed up; a skipped
    one must be retried next pass."""
    pushed: list[tuple[dict, str]] = []
    total = len(batch)
    # Don't download a whole batch to feed a phone that is already gone.
    if not device_online():
        raise DeviceLost("handset absent at batch start")
    for i, a in enumerate(batch, 1):
        local = f"/tmp/{RELAY_PREFIX}{a['id']}"
        temps = [local]
        # Per-file heartbeat: keeps the status page's updated_at fresh through the
        # long push loop (a 15 GiB batch takes many minutes) and shows which file
        # is in flight, so the page never looks frozen mid-batch.
        set_status(batch_done=i - 1,
                   last_event=f"pushing {i}/{total}: {a['name'][:48]}")
        try:
            download_original(a["id"], local)
            src, name = local, f"{RELAY_PREFIX}{a['id']}_{a['name'].replace('/', '_')}"
            if a.get("live"):
                src, name, extra = prepare_live(a, local)
                temps += extra
            remote = f"{PUSH_DIR}/{name}"
            adb("push", src, remote, timeout=600)
            pushed.append((a, remote))
        except Exception as e:  # noqa: BLE001 — one bad asset must not stop the batch
            log(f"skip asset {a['id']} ({a['name']}): {e}")
            # A single bad asset is skipped, but if the HANDSET itself has gone,
            # abort the whole pass now rather than re-downloading every remaining
            # asset only to fail the push against nothing.
            if not device_online():
                raise DeviceLost(f"handset lost after {a['id']}") from e
        finally:
            for t in temps:
                if os.path.exists(t):
                    os.remove(t)
    set_status(batch_done=total)
    if pushed:
        # One scan for the whole batch is far cheaper than one per file.
        adb_shell("content call --uri content://media/external/file "
                  "--method scan_volume --arg external_primary",
                  timeout=120, check=False)
    return pushed


def delete_pushed(paths: list[str]) -> None:
    """Delete only the files we pushed (RELAY_PREFIX guarantees this never hits a
    real camera photo), then rescan so MediaStore drops the rows."""
    for p in paths:
        adb_shell(f"rm -f '{p}'", timeout=60, check=False)
    adb_shell("content call --uri content://media/external/file "
              "--method scan_volume --arg external_primary",
              timeout=120, check=False)


def _mark(state: dict, key: str, asset_id: str) -> None:
    if asset_id not in state[key]:
        state[key].append(asset_id)


def mirror(todo: list[dict], state: dict,
           max_batches: int | None = None) -> tuple[int, bool]:
    """Push `todo` in byte-bounded batches, each confirmed in Google Photos
    before it is marked done and reclaimed. Stops after `max_batches` batches
    that actually pushed something (a batch of only-failing assets doesn't
    count, so a permanently broken asset can't wedge the queue).
    Returns (assets mirrored, handset lost)."""
    mirrored = batches = 0
    todo = list(todo)
    while todo and (max_batches is None or batches < max_batches):
        batch, size = [], 0
        while todo and len(batch) < BATCH_MAX_FILES and size < BATCH_MAX_BYTES:
            a = todo.pop(0)
            batch.append(a)
            size += a["size"] or 0
        set_status(phase="pushing", batch_files=len(batch), batch_bytes=size,
                   last_event=f"pushing {len(batch)} assets")
        log(f"pushing batch of {len(batch)} assets (~{size // 1024**2} MiB)")
        try:
            pushed = push_batch(batch)
        except DeviceLost as e:
            # End the pass so main() re-enters wait_for_device(), which restarts
            # the adb server and recovers the handset — turning a device blip into
            # a ~2-minute pause instead of an hours-long churn.
            set_status(phase="waiting_device", batch_files=None, batch_bytes=None,
                       batch_done=None, last_event="handset lost; recovering")
            log(f"handset lost mid-pass ({e}); ending pass to recover the device")
            return mirrored, True
        if not pushed:
            log("nothing pushed in this batch; moving on")
            continue
        batches += 1

        set_status(phase="backing_up",
                   last_event=f"{len(pushed)} files pushed; awaiting backup")
        log(f"pushed {len(pushed)} files; waiting for Google Photos to back up")
        if not wait_for_backup():
            set_status(last_event="backup timed out; will retry next pass")
            log("backup did not complete before timeout — leaving local files "
                "in place and NOT marking done; will retry next pass")
            continue

        # Batch is in the cloud: safe to mark done and reclaim phone storage.
        # Only what was actually pushed — a skipped asset is retried next pass.
        for a, _ in pushed:
            _mark(state, "done", a["id"])
            if a.get("live"):
                _mark(state, "live_done", a["id"])
                if a.get("static_live"):
                    _mark(state, "live_static", a["id"])
        save_state(state)
        set_status(phase="reclaiming", last_event="reclaiming phone storage")
        delete_pushed([r for _, r in pushed])
        mirrored += len(pushed)
        with _STATUS_LOCK:
            done_now = (STATUS.get("done") or 0) + len(pushed)
            remaining = max(0, (STATUS.get("remaining") or 0) - len(pushed))
        set_status(done=done_now, remaining=remaining,
                   batch_files=None, batch_bytes=None, batch_done=None,
                   last_event=f"{mirrored} mirrored this pass")
        log(f"batch mirrored and reclaimed; {mirrored} done this pass")
    return mirrored, False


# ── cleanup of the pre-fix stand-alone Live Photo clips ────────────────────────
# Google Photos has no API to delete arbitrary items, but its own app can: the
# relay re-pushes the clip's exact original bytes under its original name; Google
# Photos recognises the bytes it already holds and links the local file to that
# cloud item instead of uploading ("Backup complete" is that signal); opening the
# local file in Google Photos' viewer and tapping Bin then moves the CLOUD item to
# the Google Photos bin (its own dialog says so: "removed from your Google
# Account"; restorable there for 60 days). Proven by hand on IMG_3648, 2026-12-10.
#
# The only confirmation the relay ever taps is Android's own consent dialog
# ("Allow Photos to move this video to bin?"), and only when that dialog names
# this exact relay-prefixed file. Anything else is denied/backed out of.
_SAFE_NAME = re.compile(r"[A-Za-z0-9._()\- ]+")
_CLEANUP_BROKEN = [False]  # circuit breaker: set when a round fails wholesale


def bin_in_photos(name: str) -> bool:
    """Bin the Google Photos item backing local file PUSH_DIR/name. True only if
    Android confirmed the move for exactly this file."""
    row = adb_shell("content query --uri content://media/external/video/media "
                    "--projection _id:mime_type "
                    f"--where \"_display_name='{name}'\"", timeout=30, check=False)
    m = re.search(r"_id=(\d+), mime_type=(\S+)", row)
    if not m:
        log(f"cleanup: {name} not in MediaStore; skipping")
        return False
    wake_and_unlock()
    leave_viewer()
    adb_shell("am start -W -a android.intent.action.VIEW -d "
              f"content://media/external/video/media/{m.group(1)} "
              f"-t {m.group(2)} -p {PHOTOS_PKG}", timeout=60, check=False)
    time.sleep(4)
    try:
        if "PhotoPagerActivity" not in _focus():
            log(f"cleanup: Google Photos viewer did not open for {name}")
            return False
        ui = _dump_ui()
        # An item Google Photos has NOT linked to the cloud offers a backup
        # action here; binning it would only bin the local file. Skip it.
        if re.search(r'(?:text|content-desc)="[^"]*\bback ?up\b', ui, re.I):
            log(f"cleanup: {name} not linked to its cloud copy yet; skipping")
            return False
        prompt = None
        for _ in range(3):  # a first-view tooltip can swallow a tap
            if "Moving items to the bin" in ui:
                # Google Photos' one-time explainer (seen once per install). It
                # only leads on to Android's dialog, which is still verified.
                ok = _find_node(ui, "Got it")
                if ok:
                    _tap(ok)
                    time.sleep(2.5)
                    ui = _dump_ui()
            if "to bin?" in ui:
                prompt = ui
                break
            btn = _find_node(ui, "Bin")
            if not btn:
                break
            _tap(btn)
            time.sleep(2.5)
            ui = _dump_ui()
        if prompt is None:
            log(f"cleanup: no bin confirmation appeared for {name}")
            return False
        allow = _find_node(prompt, "Allow")
        if allow and _find_node(prompt, name):
            _tap(allow)
            time.sleep(3)
        else:
            deny = _find_node(prompt, "Deny")
            if deny:
                _tap(deny)
            log(f"cleanup: bin dialog did not name {name}; denied")
            return False
    finally:
        # After a bin the viewer has already slid to the NEXT item — leave at
        # once, and the backup oracle needs the home grid anyway.
        leave_viewer()
    return adb("shell", f"ls '{PUSH_DIR}/{name}'", timeout=30,
               check=False).returncode != 0


def cleanup_legacy(state: dict, visible: list[dict],
                   hidden: dict[str, dict]) -> int:
    """One round: bin up to CLEANUP_GROUP stand-alone clips whose still is
    already in Google Photos as a Motion Photo. Returns how many were binned."""
    still_of = {a["live"]: a["id"] for a in visible if a.get("live")}
    done, live_done = set(state["done"]), set(state["live_done"])
    cleaned, static = set(state["cleaned"]), set(state["live_static"])
    # Hidden ids only ever entered `done` as the pre-fix stand-alone pushes. A
    # clip whose still could only be mirrored static is kept: it is the motion.
    legacy = [v for vid, v in hidden.items()
              if vid in done and still_of.get(vid) not in static]
    set_status(cleanup_total=len(legacy),
               cleanup_done=sum(v["id"] in cleaned for v in legacy))
    # Wait for the Motion Photo to exist first, so the motion never disappears
    # from Google Photos even for a moment.
    ready = [v for v in legacy if v["id"] not in cleaned
             and still_of.get(v["id"]) in live_done][:CLEANUP_GROUP]
    if not ready or _CLEANUP_BROKEN[0]:
        return 0

    set_status(phase="cleaning",
               last_event=f"re-staging {len(ready)} old clips to bin")
    log(f"cleanup: re-staging {len(ready)} stand-alone clips to bin them")
    staged: list[tuple[dict, str]] = []
    for v in ready:
        name = f"{RELAY_PREFIX}{v['id']}_{v['name'].replace('/', '_')}"
        if not _SAFE_NAME.fullmatch(name):
            log(f"cleanup: unusual file name {name!r}; leaving it")
            continue
        local = f"/tmp/{name}"
        try:
            download_original(v["id"], local)
            adb("push", local, f"{PUSH_DIR}/{name}", timeout=600)
            staged.append((v, name))
        except Exception as e:  # noqa: BLE001
            log(f"cleanup: could not stage {v['id']}: {e}")
            if not device_online():
                raise DeviceLost("handset lost during cleanup") from e
        finally:
            if os.path.exists(local):
                os.remove(local)
    if not staged:
        return 0
    adb_shell("content call --uri content://media/external/file "
              "--method scan_volume --arg external_primary",
              timeout=120, check=False)
    # Give Google Photos time to notice the files before trusting its status
    # line, then require "Backup complete": that is when each file is linked to
    # its cloud copy, so the Bin reaches the cloud.
    time.sleep(BACKUP_POLL_S)
    if not wait_for_backup():
        log("cleanup: Google Photos never settled; un-staging, will retry")
        delete_pushed([f"{PUSH_DIR}/{n}" for _, n in staged])
        return 0

    binned = failed = 0
    for i, (v, name) in enumerate(staged, 1):
        set_status(phase="cleaning",
                   last_event=f"binning old clip {i}/{len(staged)}: {v['name']}")
        try:
            ok = bin_in_photos(name)
        except Exception as e:  # noqa: BLE001
            log(f"cleanup: {name}: {e}")
            ok = False
        if ok:
            _mark(state, "cleaned", v["id"])
            save_state(state)
            binned += 1
            with _STATUS_LOCK:
                n = (STATUS.get("cleanup_done") or 0) + 1
            set_status(cleanup_done=n)
        else:
            failed += 1
        # Leave nothing of ours behind: the staged copy if it wasn't binned, and
        # Android's 30-day trash copy (.trashed-<ts>-<name>) if it was. The cloud
        # item is already in Google Photos' own bin by then.
        adb_shell(f"rm -f '{PUSH_DIR}/{name}' {PUSH_DIR}/.trashed-*-'{name}'*",
                  timeout=60, check=False)
        if binned == 0 and failed >= 3:
            # The UI flow is not behaving (app update moved a button, etc.).
            # Stop for this process's lifetime rather than churn; flag a human.
            _CLEANUP_BROKEN[0] = True
            set_status(attention="Live-Photo clip cleanup stopped: the Google "
                       "Photos bin flow failed 3× — check the relay log")
            log("cleanup: 3 failures with no success — pausing cleanup until "
                "the pod restarts")
            for _, rest in staged[i:]:
                adb_shell(f"rm -f '{PUSH_DIR}/{rest}'", timeout=60, check=False)
            break
    adb_shell("content call --uri content://media/external/file "
              "--method scan_volume --arg external_primary",
              timeout=120, check=False)
    log(f"cleanup: binned {binned}, failed {failed} this round")
    return binned


def run_pass(state: dict) -> int:
    """One reconciliation pass: every new asset, then one batch of Live Photo
    backfill, then one round of clip cleanup. Returns units of work done, so
    main() goes straight into another pass (rescanning Immich first, so a new
    upload never waits behind the backlog) until nothing is left."""
    set_status(phase="scanning", last_event="scanning Immich library")
    try:
        visible, hidden = list_all_assets()
    except Exception:  # surface Immich being unreachable on the status page
        set_status(immich_ok=False, last_event="Immich unreachable")
        raise
    done, live_done = set(state["done"]), set(state["live_done"])
    for a in visible:  # a Live Photo travels with its clip: budget both
        if a["live"] in hidden:
            a["size"] += hidden[a["live"]]["size"]
    new = [a for a in visible if a["id"] not in done]
    # Mirrored before the fix, i.e. static in Google Photos: push again as a
    # Motion Photo (Google Photos stacks it with the old static copy).
    backfill = [a for a in visible
                if a["live"] and a["id"] in done and a["id"] not in live_done]
    todo = len(new) + len(backfill)
    if STATUS.get("session_start_done") is None:
        set_status(session_start_done=len(visible) - todo)
    set_status(total=len(visible), done=len(visible) - todo, remaining=todo,
               immich_ok=True,
               last_event=f"{len(new)} new, {len(backfill)} Live Photos to redo")
    log(f"library has {len(visible)} assets ({len(hidden)} hidden Live Photo "
        f"clips); {len(new)} new, {len(backfill)} Live Photos to redo as "
        "Motion Photos")

    work, lost = mirror(new, state)
    if lost:
        return work
    if backfill:
        n, lost = mirror(backfill, state, max_batches=1)
        work += n
        if lost:
            return work
    if CLEANUP_LEGACY_VIDEOS:
        try:
            work += cleanup_legacy(state, visible, hidden)
        except DeviceLost as e:
            set_status(phase="waiting_device", last_event="handset lost; recovering")
            log(f"handset lost during cleanup ({e}); ending pass")
    return work


def main() -> int:
    # The status page comes up first so it is inspectable even while the relay is
    # idle for want of a key, or blocked waiting for the handset.
    start_status_server()

    if not IMMICH_API_KEY:
        set_status(phase="idle", last_event="waiting for IMMICH_API_KEY")
        log("IMMICH_API_KEY is empty — set the photos-relay-immich Secret "
            "(see the app README). Idling so the pod stays up for inspection.")
        while True:
            idle_sleep(300)

    # `done` on the page counts COMPLETE assets (a Live Photo only once it is a
    # Motion Photo), which needs the library listing, so the first scan sets it
    # and the rate baseline (run_pass), not the raw state file.
    set_status(phase="starting", last_event="relay starting")
    log(f"relay starting; Immich={IMMICH_URL} push_dir={PUSH_DIR}")
    while True:
        try:
            set_status(phase="waiting_device")
            wait_for_device()
            state = load_state()
            newly = run_pass(state)
            if newly == 0:
                set_status(phase="idle",
                           last_event=f"nothing new; idle {IDLE_INTERVAL_S // 60}m")
                log(f"nothing new; idling {IDLE_INTERVAL_S}s before next pass")
                idle_sleep(IDLE_INTERVAL_S)
        except KeyboardInterrupt:
            return 0
        except Exception as e:  # noqa: BLE001 — the loop must never die
            set_status(last_event=f"pass failed: {str(e)[:120]}")
            log(f"pass failed: {e}; retrying in {BACKUP_POLL_S}s")
            time.sleep(BACKUP_POLL_S)


if __name__ == "__main__":
    sys.exit(main())
