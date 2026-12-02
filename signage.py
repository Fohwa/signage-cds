r"""Video wall for Windows: mpv supervisor + upload/hot-swap API + web UI in one process.

Production:  C:\signage\venv\Scripts\pythonw.exe C:\signage\app\signage.py
Debugging:   C:\signage\venv\Scripts\python.exe  C:\signage\app\signage.py
Layout:      C:\signage\venv\Scripts\python.exe  C:\signage\app\signage.py --layout
Password:    C:\signage\venv\Scripts\python.exe  C:\signage\app\signage.py --set-password  (elevated)
"""
import atexit
import ctypes
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutTimeout
from ctypes import wintypes
from logging.handlers import RotatingFileHandler
from pathlib import Path

BASE = Path(os.environ.get("SIGNAGE_BASE", r"C:\signage"))
LOGS = BASE / "logs"
LOGS.mkdir(parents=True, exist_ok=True)

# ---------- logging (pythonw.exe has no console) ----------
HAS_CONSOLE = sys.stderr is not None
if not HAS_CONSOLE:
    _console = open(LOGS / "console.log", "a", buffering=1, encoding="utf-8")
    sys.stdout = sys.stdout or _console
    sys.stderr = _console
_handlers = [RotatingFileHandler(LOGS / "signage.log", maxBytes=5_000_000,
                                 backupCount=3, encoding="utf-8")]
if HAS_CONSOLE:
    _handlers.append(logging.StreamHandler())
logging.basicConfig(level=logging.INFO, handlers=_handlers,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
log = logging.getLogger("signage")

# ---------- config ----------
CFG = json.loads((BASE / "config.json").read_text(encoding="utf-8-sig"))
PASSWORD_HASH = CFG.get("password_hash", "")
SESSION_HOURS = float(CFG.get("session_hours", 12))
PORT = int(CFG.get("port", 8080))
MPV_EXE = CFG.get("mpv", str(BASE / "mpv" / "mpv.exe"))
FFPROBE = CFG.get("ffprobe") or "ffprobe"
KEEP = int(CFG.get("keep", 3))                      # active + backups
STRICT_RES = bool(CFG.get("strict_resolution", False))
WALL = CFG.get("wall", "auto")                      # "auto" or {"x":..,"y":..,"w":..,"h":..}
TEST_MODE = bool(CFG.get("test_mode", False))       # normal window, visible cursor
EXPECTED_W = int(CFG.get("video_width", 1920))
EXPECTED_H = int(CFG.get("video_height", 3240))

MEDIA = BASE / "media"
MEDIA.mkdir(exist_ok=True)
POINTER = MEDIA / "current.txt"                     # name of the active video file
MAINT_FLAG = BASE / "maintenance.flag"              # exists = maintenance mode on
PIPE = r"\\.\pipe\mpvsocket"
ALLOWED_EXT = {".mp4", ".mkv", ".webm", ".mov"}
CHUNK = 1024 * 1024
NOWIN = subprocess.CREATE_NO_WINDOW                 # no console flashes for ffprobe/taskkill

(BASE / "tmp").mkdir(exist_ok=True)
tempfile.tempdir = str(BASE / "tmp")                # where multipart uploads are spooled

# ---------- Win32 ----------
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
try:  # use physical pixels regardless of scaling
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
except Exception:
    pass

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, wintypes.UINT]
kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE
HWND_TOPMOST = wintypes.HWND(-1)
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x1, 0x2, 0x4, 0x10, 0x40
ERROR_ALREADY_EXISTS = 183


def wall_rect() -> tuple[int, int, int, int]:
    """(x, y, w, h) of the wall. 'auto' = bounding box of all monitors."""
    if isinstance(WALL, dict):
        return int(WALL["x"]), int(WALL["y"]), int(WALL["w"]), int(WALL["h"])
    g = user32.GetSystemMetrics
    return g(76), g(77), g(78), g(79)  # SM_X/YVIRTUALSCREEN, SM_CX/CYVIRTUALSCREEN


def find_window(pid: int):
    found = []

    def cb(hwnd, _):
        p = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value == pid and user32.IsWindowVisible(hwnd):
            found.append(hwnd)
            return False
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return found[0] if found else None


def enforce_window(pid: int):
    """Keep mpv's window covering the wall rect (and on top, unless in test mode)."""
    hwnd = find_window(pid)
    if not hwnd:
        return
    x, y, w, h = wall_rect()
    r = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    if (r.left, r.top, r.right - r.left, r.bottom - r.top) != (x, y, w, h):
        log.info("Repositioning mpv window to %dx%d%+d%+d", w, h, x, y)
        flags = SWP_NOACTIVATE | SWP_SHOWWINDOW | (SWP_NOZORDER if TEST_MODE else 0)
        user32.SetWindowPos(hwnd, HWND_TOPMOST, x, y, w, h, flags)
    elif not TEST_MODE:
        user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                            SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE)


# ---------- mpv supervisor ----------
_player = {"proc": None}
_maint = threading.Event()               # set = player stopped for maintenance
if MAINT_FLAG.exists():
    _maint.set()


def current_video() -> Path | None:
    try:
        name = POINTER.read_text(encoding="utf-8").strip()
    except (FileNotFoundError, PermissionError):
        return None
    p = MEDIA / name
    return p if name and p.is_file() else None


def mpv_cmdline() -> list[str]:
    x, y, w, h = wall_rect()
    args = [
        MPV_EXE,
        "--no-config",
        "--idle=yes", "--force-window=yes",
        "--no-border", "--no-window-dragging",
        "--keepaspect-window=no", "--auto-window-resize=no",   # needs mpv >= 0.38
        "--loop-file=inf",
        "--hwdec=auto-safe",
        "--no-audio",
        "--no-osc", "--no-osd-bar", "--osd-level=0",
        "--no-input-default-bindings", "--input-vo-keyboard=no",
        f"--input-ipc-server={PIPE}",
        "--title=SignageWall",
        f"--log-file={LOGS / 'mpv.log'}", "--msg-level=all=warn",
    ]
    if TEST_MODE:
        args.append("--cursor-autohide=1000")          # hide after 1 s idle
    else:
        args += ["--ontop", "--cursor-autohide=always"]
    if x >= 0 and y >= 0:   # negative offsets aren't expressible; the enforcer handles those
        args.append(f"--geometry={w}x{h}+{x}+{y}")
    return args


def player_loop():
    while True:
        if _maint.is_set():                      # maintenance: don't start mpv
            time.sleep(0.5)
            continue
        args = mpv_cmdline()
        video = current_video()
        if video:
            args.append(str(video))
        log.info("Starting mpv (%s)", video.name if video else "idle")
        try:
            proc = subprocess.Popen(args)
        except OSError as e:
            log.error("Cannot start mpv at %s: %s", MPV_EXE, e)
            time.sleep(10)
            continue
        _player["proc"] = proc
        while proc.poll() is None:
            if _maint.is_set():                  # maintenance switched on: close mpv
                log.info("Maintenance mode: stopping mpv")
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                break
            try:
                enforce_window(proc.pid)
            except Exception:
                log.exception("Window enforcement failed")
            time.sleep(0.5)
        if not _maint.is_set():
            log.warning("mpv exited with code %s, restarting", proc.returncode)
            time.sleep(2)


@atexit.register
def _stop_player():
    p = _player["proc"]
    if p and p.poll() is None:
        p.terminate()


# ---------- mpv JSON IPC over named pipe ----------
_ipc_pool = ThreadPoolExecutor(max_workers=4)


def _ipc_raw(commands: list[list]) -> list[dict]:
    for attempt in range(20):            # pipe may be busy or not created yet
        try:
            pipe = open(PIPE, "r+b", buffering=0)
            break
        except OSError:
            if attempt == 19:
                raise
            time.sleep(0.1)
    with pipe:
        payload = "".join(json.dumps({"command": c, "request_id": i}) + "\n"
                          for i, c in enumerate(commands, 1))
        pipe.write(payload.encode("utf-8"))
        buf, results = b"", {}
        while len(results) < len(commands):
            data = pipe.read(65536)
            if not data:
                raise ConnectionError("mpv closed the pipe")
            buf += data
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if not line.strip():
                    continue
                msg = json.loads(line)
                rid = msg.get("request_id")          # events have no request_id
                if isinstance(rid, int) and 1 <= rid <= len(commands):
                    results[rid] = msg
        return [results[i] for i in range(1, len(commands) + 1)]


def mpv_ipc(commands: list[list], timeout: float = 3.0) -> list[dict]:
    return _ipc_pool.submit(_ipc_raw, commands).result(timeout=timeout)


IPC_ERRORS = (OSError, ConnectionError, FutTimeout, ValueError)

# ---------- API + auth ----------
from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile  # noqa: E402
from fastapi.responses import HTMLResponse  # noqa: E402
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer  # noqa: E402
from pydantic import BaseModel  # noqa: E402

app = FastAPI(title="Videowand")
security = HTTPBearer(auto_error=False)
swap_lock = threading.Lock()

_sessions: dict[str, float] = {}        # session token -> expiry (unix time)
_sessions_lock = threading.Lock()
_login_lock = threading.Lock()           # serializes login attempts


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def hash_password(pw: str, salt: bytes | None = None, iterations: int = 200_000) -> str:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${dk.hex()}"


def verify_password(pw: str) -> bool:
    try:
        algo, iterations, salt, _ = PASSWORD_HASH.split("$")
        if algo != "pbkdf2_sha256":
            return False
        candidate = hash_password(pw, bytes.fromhex(salt), int(iterations))
    except ValueError:
        return False                      # no/invalid hash configured
    return secrets.compare_digest(candidate, PASSWORD_HASH)


def auth(creds: HTTPAuthorizationCredentials | None = Depends(security)) -> str:
    if creds is None:
        raise HTTPException(401, "Nicht angemeldet")
    with _sessions_lock:
        exp = _sessions.get(creds.credentials)
        if exp is None or exp < time.time():
            _sessions.pop(creds.credentials, None)
            raise HTTPException(401, "Nicht angemeldet oder Sitzung abgelaufen")
    return creds.credentials


class LoginBody(BaseModel):
    password: str


class MaintBody(BaseModel):
    enabled: bool


@app.post("/login")
def login(body: LoginBody, request: Request):
    with _login_lock:                      # one attempt at a time ...
        if not verify_password(body.password):
            log.warning("Failed login from %s", client_ip(request))
            time.sleep(1)                  # ... and each wrong guess costs 1 s
            raise HTTPException(401, "Falsches Passwort")
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _sessions_lock:
        for t, e in list(_sessions.items()):   # drop expired sessions
            if e < now:
                del _sessions[t]
        _sessions[token] = now + SESSION_HOURS * 3600
    log.info("Login from %s", client_ip(request))
    return {"token": token, "expires_in": int(SESSION_HOURS * 3600)}


@app.post("/logout")
def logout(token: str = Depends(auth)):
    with _sessions_lock:
        _sessions.pop(token, None)
    return {"ok": True}


@app.post("/maintenance", dependencies=[Depends(auth)])
def set_maintenance(body: MaintBody, request: Request):
    if body.enabled:
        MAINT_FLAG.write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
        _maint.set()
        log.info("Maintenance mode ON (by %s)", client_ip(request))
    else:
        MAINT_FLAG.unlink(missing_ok=True)
        _maint.clear()
        log.info("Maintenance mode OFF (by %s)", client_ip(request))
    return {"maintenance": _maint.is_set()}


def probe(path: Path) -> dict:
    try:
        r = subprocess.run(
            [FFPROBE, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name,width,height:format=duration",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=120, creationflags=NOWIN)
    except FileNotFoundError:
        raise HTTPException(500, f"ffprobe nicht gefunden ({FFPROBE})")
    if r.returncode != 0:
        raise HTTPException(400, f"Datei konnte nicht gelesen werden: {r.stderr.strip()[:300]}")
    data = json.loads(r.stdout)
    streams = data.get("streams") or []
    if not streams:
        raise HTTPException(400, "Die Datei enthält keine Videospur")
    s = streams[0]
    w, h = s.get("width"), s.get("height")
    warning = None
    if (w, h) != (EXPECTED_W, EXPECTED_H):
        warning = (f"Video ist {w}×{h} Pixel, die Wand ist {EXPECTED_W}×{EXPECTED_H} "
                   f"(wird mit schwarzen Rändern angezeigt)")
        if STRICT_RES:
            raise HTTPException(400, warning)
    return {"codec": s.get("codec_name"), "width": w, "height": h,
            "duration": float(data.get("format", {}).get("duration") or 0),
            "warning": warning}


def cleanup() -> list[str]:
    active = current_video()
    vids = sorted(MEDIA.glob("video_*"), key=lambda p: p.stat().st_mtime, reverse=True)
    removed = []
    for p in vids[KEEP:]:
        if active and p == active:
            continue
        try:
            p.unlink()
            removed.append(p.name)
        except OSError:
            log.info("%s still in use, will retry on next upload", p.name)
    return removed


@app.get("/", response_class=HTMLResponse)
def index():
    return INDEX_HTML.replace("__W__", str(EXPECTED_W)).replace("__H__", str(EXPECTED_H))


@app.post("/upload", dependencies=[Depends(auth)])
def upload(file: UploadFile = File(...)):
    src = Path(file.filename or "")
    ext = src.suffix.lower()
    if ext not in ALLOWED_EXT:
        raise HTTPException(400, f"Dateityp {ext or '(keiner)'} wird nicht unterstützt "
                                 f"(erlaubt: mp4, mkv, webm, mov)")

    stamp = f"{time.strftime('%Y%m%d-%H%M%S')}_{secrets.token_hex(3)}"
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", src.stem).strip("_")[:60] or "video"
    incoming = MEDIA / f"incoming_{stamp}{ext}"
    final = MEDIA / f"video_{stamp}_{safe}{ext}"

    try:
        with open(incoming, "wb") as f:
            shutil.copyfileobj(file.file, f, CHUNK)
            f.flush()
            os.fsync(f.fileno())
        info = probe(incoming)
        os.replace(incoming, final)
    except Exception:
        incoming.unlink(missing_ok=True)
        raise

    with swap_lock:
        # Atomically point current.txt at the new file (survives reboots)
        tmp = MEDIA / "current.txt.tmp"
        tmp.write_text(final.name, encoding="utf-8")
        os.replace(tmp, POINTER)

        if _maint.is_set():
            mpv_ok = False
            mpv_msg = "Wartungsmodus aktiv – das Video startet, sobald die Wiedergabe fortgesetzt wird"
        else:
            try:
                resp = mpv_ipc([["loadfile", str(final), "replace"]])[0]
                mpv_ok, mpv_msg = resp.get("error") == "success", resp.get("error")
            except IPC_ERRORS as e:
                log.warning("mpv unreachable during upload: %r", e)
                mpv_ok = False
                mpv_msg = "Player nicht erreichbar – das Video startet beim nächsten Player-Start"

        removed = cleanup()

    log.info("Now playing %s (%s)", final.name, info)
    return {"file": final.name, **info, "mpv_reloaded": mpv_ok,
            "mpv_message": mpv_msg, "removed": removed}


@app.get("/status", dependencies=[Depends(auth)])
def status():
    cur = current_video()
    base = {"maintenance": _maint.is_set(),
            "current_target": cur.name if cur else None,
            "wall_rect": wall_rect(),
            "test_mode": TEST_MODE,
            "stored_videos": sorted(p.name for p in MEDIA.glob("video_*"))}
    if _maint.is_set():
        return {**base, "healthy": False}

    props = ["filename", "time-pos", "duration", "pause", "idle-active",
             "width", "height", "hwdec-current"]
    try:
        res = mpv_ipc([["get_property", p] for p in props])
    except IPC_ERRORS as e:
        raise HTTPException(503, f"Player nicht erreichbar: {e!r}")
    out = {p: (r.get("data") if r.get("error") == "success" else None)
           for p, r in zip(props, res)}
    out["healthy"] = (not out["idle-active"]) and out["time-pos"] is not None
    return {**out, **base}


INDEX_HTML = """<!doctype html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Videowand</title>
<style>
 body{font-family:system-ui,sans-serif;max-width:600px;margin:2rem auto;padding:0 1rem;color:#222}
 input,button{font-size:1rem;margin:.3rem 0}
 button{padding:.4rem .9rem;cursor:pointer}
 progress{width:100%}
 pre{background:#f4f4f4;padding:.8rem;overflow:auto;font-size:.8rem}
 .top{display:flex;justify-content:space-between;align-items:center}
 .box{border:1px solid #ddd;border-radius:8px;padding:1rem;margin:1rem 0}
 .box h2{margin-top:0;font-size:1.2rem}
 td{padding:.15rem .8rem .15rem 0;vertical-align:top}
 .ok{color:#080;font-weight:bold}.warn{color:#b60;font-weight:bold}.bad{color:#b00;font-weight:bold}
 small{color:#666}
</style></head><body>
<h1>Videowand</h1>

<div id="login" hidden>
  <form id="lf">
    <label>Passwort<br><input id="pw" type="password" autocomplete="current-password" required></label><br>
    <button>Anmelden</button>
  </form>
  <p id="lmsg"></p>
</div>

<div id="main" hidden>
  <div class="top"><span>Angemeldet</span><button id="logout">Abmelden</button></div>

  <div class="box">
    <h2>Neues Video</h2>
    <form id="f">
      <input id="file" type="file" accept=".mp4,.mkv,.webm,.mov,video/*" required><br>
      <button id="upbtn">Hochladen &amp; abspielen</button>
    </form>
    <small>Optimale Auflösung: __W__ × __H__ Pixel, MP4 (H.264)</small>
    <progress id="p" value="0" max="100" hidden></progress>
    <p id="msg"></p>
  </div>

  <div class="box">
    <h2>Status</h2>
    <table>
      <tr><td>Zustand:</td><td id="s_state">…</td></tr>
      <tr><td>Aktuelles Video:</td><td id="s_file">…</td></tr>
      <tr><td>Position:</td><td id="s_pos">…</td></tr>
    </table>
    <p><button id="maint">Wiedergabe stoppen (Wartung)</button></p>
    <details><summary>Technische Details</summary><pre id="status">…</pre></details>
  </div>
</div>

<script>
const $ = id => document.getElementById(id);
let token = localStorage.getItem('token');
let maint = false;
const authHeader = () => ({'Authorization': 'Bearer ' + token});

function show(loggedIn) {
  $('login').hidden = loggedIn; $('main').hidden = !loggedIn;
  if (loggedIn) poll(); else $('pw').focus();
}
function expired() {
  token = null; localStorage.removeItem('token'); show(false);
  $('lmsg').textContent = 'Sitzung abgelaufen – bitte erneut anmelden.';
}
function fmt(t) {
  if (t === null || t === undefined) return '–';
  t = Math.floor(t);
  return Math.floor(t / 60) + ':' + String(t % 60).padStart(2, '0');
}
function detailText(d) { return typeof d === 'string' ? d : JSON.stringify(d); }
function setState(text, cls) { $('s_state').textContent = text; $('s_state').className = cls; }

$('lf').onsubmit = async e => {
  e.preventDefault(); $('lmsg').textContent = 'Wird geprüft …';
  try {
    const r = await fetch('/login', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({password: $('pw').value})});
    if (r.ok) {
      token = (await r.json()).token; localStorage.setItem('token', token);
      $('pw').value = ''; $('lmsg').textContent = ''; show(true);
    } else if (r.status === 401) {
      $('lmsg').textContent = 'Falsches Passwort';
    } else {
      $('lmsg').textContent = 'Fehler ' + r.status;
    }
  } catch (err) { $('lmsg').textContent = 'Netzwerkfehler'; }
};

$('logout').onclick = async () => {
  try { await fetch('/logout', {method: 'POST', headers: authHeader()}); } catch (e) {}
  token = null; localStorage.removeItem('token'); show(false);
};

$('f').onsubmit = e => {
  e.preventDefault();
  const fd = new FormData(); fd.append('file', $('file').files[0]);
  const x = new XMLHttpRequest();
  x.open('POST', '/upload');
  x.setRequestHeader('Authorization', 'Bearer ' + token);
  $('upbtn').disabled = true;
  $('p').hidden = false; $('p').value = 0; $('msg').textContent = 'Wird hochgeladen …';
  x.upload.onprogress = ev => { if (ev.lengthComputable) $('p').value = ev.loaded / ev.total * 100; };
  x.upload.onload = () => { $('msg').textContent = 'Wird geprüft und umgeschaltet …'; };
  x.onload = () => {
    $('p').hidden = true; $('upbtn').disabled = false;
    if (x.status === 401) { $('msg').textContent = ''; expired(); return; }
    let r; try { r = JSON.parse(x.responseText); } catch (err) { r = {detail: x.responseText}; }
    if (x.status === 200) {
      $('msg').textContent = (r.mpv_reloaded ? 'Läuft jetzt: ' : 'Gespeichert: ') + r.file
        + (r.warning ? ' – Hinweis: ' + r.warning : '')
        + (r.mpv_reloaded ? '' : ' – ' + r.mpv_message);
      $('file').value = '';
    } else {
      $('msg').textContent = 'Fehler ' + x.status + ': ' + detailText(r.detail);
    }
    poll();
  };
  x.onerror = () => { $('p').hidden = true; $('upbtn').disabled = false; $('msg').textContent = 'Netzwerkfehler'; };
  x.send(fd);
};

function renderMaint() {
  $('maint').textContent = maint ? 'Wiedergabe fortsetzen' : 'Wiedergabe stoppen (Wartung)';
}

$('maint').onclick = async () => {
  const enable = !maint;
  if (enable && !confirm('Videowand wirklich stoppen? Auf den Bildschirmen ist dann der Desktop zu sehen.')) return;
  $('maint').disabled = true;
  try {
    const r = await fetch('/maintenance', {method: 'POST',
      headers: Object.assign({'Content-Type': 'application/json'}, authHeader()),
      body: JSON.stringify({enabled: enable})});
    if (r.status === 401) { expired(); return; }
    if (r.ok) { maint = (await r.json()).maintenance; renderMaint(); setTimeout(poll, 1500); }
    else { $('msg').textContent = 'Fehler ' + r.status; }
  } catch (e) { $('msg').textContent = 'Netzwerkfehler'; }
  finally { $('maint').disabled = false; }
};

function renderStatus(s) {
  maint = !!s.maintenance; renderMaint();
  if (s.maintenance) setState('Wartungsmodus – Player gestoppt', 'warn');
  else if (s.healthy) setState('Läuft', 'ok');
  else if (s['idle-active']) setState('Kein Video geladen', 'warn');
  else setState('Gestört', 'bad');
  $('s_file').textContent = s.current_target || '–';
  $('s_pos').textContent = s.maintenance ? '–' : fmt(s['time-pos']) + ' / ' + fmt(s.duration);
  $('status').textContent = JSON.stringify(s, null, 2);
}

async function poll() {
  if (!token) return;
  try {
    const r = await fetch('/status', {headers: authHeader()});
    if (r.status === 401) { expired(); return; }
    const s = await r.json();
    if (r.ok) { renderStatus(s); }
    else {
      setState('Player nicht erreichbar (startet ggf. gerade neu)', 'bad');
      $('status').textContent = JSON.stringify(s, null, 2);
    }
  } catch (e) { setState('Keine Verbindung zum Server', 'bad'); }
}

setInterval(() => { if (token) poll(); }, 5000);
show(!!token);
</script></body></html>
"""

_MUTEX = None


def main():
    global _MUTEX
    if "--layout" in sys.argv:
        print("Wall rectangle (x, y, w, h):", wall_rect())
        return

    if "--set-password" in sys.argv:
        import getpass
        pw = getpass.getpass("New web UI password: ")
        if len(pw) < 8:
            print("Password must be at least 8 characters.")
            sys.exit(1)
        if getpass.getpass("Repeat password: ") != pw:
            print("Passwords do not match.")
            sys.exit(1)
        cfg_path = BASE / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        cfg["password_hash"] = hash_password(pw)
        cfg.pop("token", None)
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        print("Password saved. Restart the wall app for it to take effect.")
        return

    if not PASSWORD_HASH:
        log.warning("No password set! Run: python signage.py --set-password")

    ctypes.set_last_error(0)
    _MUTEX = kernel32.CreateMutexW(None, False, "Local\\SignageVideoWall")
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        log.info("Another instance is already running, exiting")
        return

    # Kill orphaned mpv from a previous crash (would hold the pipe name)
    subprocess.run(["taskkill", "/IM", "mpv.exe", "/F"],
                   capture_output=True, creationflags=NOWIN)
    for leftover in MEDIA.glob("incoming_*"):
        leftover.unlink(missing_ok=True)

    log.info("Wall rect %s, test_mode=%s, maintenance=%s, API on port %d",
             wall_rect(), TEST_MODE, _maint.is_set(), PORT)
    threading.Thread(target=player_loop, daemon=True, name="player").start()

    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_config=None)


if __name__ == "__main__":
    main()