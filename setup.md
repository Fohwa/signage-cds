# Video Wall: Installation & Operations Guide (Windows)

A self-hosted player that stretches one tall video seamlessly across **three 1920×1080 landscape screens stacked vertically** (one 1920×3240 canvas). Videos are uploaded from any device on the LAN through a password-protected web UI (in German) and swapped in without restarting the player. A maintenance switch in the web UI stops the player so the desktop can be used.

**Audience:** someone comfortable with terminals, HTTP APIs, Python virtualenvs and JSON. Windows-specific parts are explained in detail.
**Time needed:** about 45–60 minutes.

---

## Table of contents

1. [Architecture](#1-architecture)
2. [Requirements](#2-requirements)
3. [The project files](#3-the-project-files)
4. [Step 1: Windows account and auto-login](#4-step-1-windows-account-and-auto-login)
5. [Step 2: Display arrangement](#5-step-2-display-arrangement)
6. [Step 3: Taskbar, notifications, BIOS, screens](#6-step-3-taskbar-notifications-bios-screens)
7. [Step 4: Install Python, FFmpeg and mpv](#7-step-4-install-python-ffmpeg-and-mpv)
8. [Step 5: Run the setup script](#8-step-5-run-the-setup-script)
9. [Step 6: Test on the device](#9-step-6-test-on-the-device)
10. [Step 7: Go live and verify after reboot](#10-step-7-go-live-and-verify-after-reboot)
11. [Preparing videos](#11-preparing-videos)
12. [Using the web UI and API](#12-using-the-web-ui-and-api)
13. [Operations](#13-operations)
14. [Troubleshooting](#14-troubleshooting)
15. [Security notes](#15-security-notes)
16. [Uninstall](#16-uninstall)
17. [Final checklist](#17-final-checklist)

---

## 1. Architecture

```
  Browser / curl (LAN) ─────────────────────────┐
                                                 ▼
 ┌──────────────── Mini PC (Windows, auto-logged-in user) ─────────────────┐
 │  Task Scheduler ──(at logon + check every minute)──▶ pythonw signage.py │
 │                                                                          │
 │   ┌──────────────────────── one Python process ───────────────────────┐ │
 │   │ FastAPI / uvicorn :8080           mpv supervisor thread           │ │
 │   │  /login /upload /status           - starts / restarts mpv.exe     │ │
 │   │  /maintenance                     - pins window to the wall rect  │ │
 │   │        └──── JSON IPC over \\.\pipe\mpvsocket ────▶ mpv.exe        │ │
 │   └────────────────────────────────────────────────────────────────────┘ │
 │  C:\signage\media\video_*.mp4 + current.txt   C:\signage\maintenance.flag│
 └──────────────────────────────────────────────────────────────────────────┘
        │                    │                    │
   ┌─────────┐          ┌─────────┐          ┌─────────┐
   │   top   │          │ middle  │          │ bottom  │  = one 1920×3240 canvas
   └─────────┘          └─────────┘          └─────────┘
```

| Concern | Solution |
|---|---|
| Span 3 monitors | Borderless mpv window sized to the whole virtual desktop. A watchdog re-applies size, position and always-on-top every 0.5 s. |
| Player control | mpv JSON IPC over a Windows named pipe |
| Swap video without exposing the desktop | `loadfile <path> replace` via IPC. The mpv window never closes. |
| Survive reboots | `current.txt` holds the active filename and is replaced atomically |
| Autostart | Task Scheduler at logon. Windows services can't show windows (session 0 isolation). |
| Crash recovery | Supervisor restarts mpv in about 2 s. Task Scheduler relaunches Python within 1 min. |
| Maintenance | Web UI button stops mpv. The state persists in `maintenance.flag`. |
| Auth | Static password (PBKDF2 hash in config) exchanged for a 12 h in-memory session token |

**Folder layout after installation:**

```
C:\signage\
├── mpv\mpv.exe          downloaded manually
├── bin\                 optional: ffprobe.exe if not on PATH
├── app\signage.py       copied by setup.ps1
├── venv\                Python virtualenv
├── media\               video_*.mp4, current.txt
├── tmp\                 upload spool
├── logs\                signage.log, mpv.log, console.log
├── config.json          settings + password hash
└── maintenance.flag     exists only while maintenance mode is on
```

---

## 2. Requirements

**Hardware**
- Mini PC with an x64 (Intel/AMD) CPU and a GPU that drives **three displays natively** (HDMI / DisplayPort / USB-C alt mode).
  - ⚠️ **No USB DisplayLink adapters.** They render on the CPU and stutter with full-screen video.
- Three 1920×1080 screens, landscape, stacked vertically.
- Wired Ethernet recommended.

**Software**
- Windows 10 or 11, 64-bit. **Pro** recommended for better control over update reboots.
- A local account with admin rights, at least during installation.
- Internet access during installation.

**Network**
- A fixed IP for the mini PC (DHCP reservation on the router, or static IP), so the web UI URL doesn't change.

---

## 3. The project files

Create `C:\signage-setup\` and put these two files in it:

| File | Purpose |
|---|---|
| `signage.py` | The application: mpv supervisor, HTTP API, web UI |
| `setup.ps1` | One-time installer. Re-run it to update the app. |

Both must be saved as **UTF-8** (the web UI contains German umlauts).

---

## 4. Step 1: Windows account and auto-login

The player runs inside a normal logged-in desktop session, so the PC must log in automatically.

1. **Create or choose a local account** for the wall, e.g. `signage`. It must be an **administrator during setup**.
2. **Log in as that account.** All remaining steps happen in this session, because the setup script registers the autostart for the logged-in user.
3. Go to *Settings → Accounts → Sign-in options* and turn **off** *"For improved security, only allow Windows Hello sign-in…"*.
4. In an **elevated PowerShell** (Start → `powershell` → *Run as administrator*):
   ```powershell
   winget install -e --id Microsoft.Sysinternals.Autologon
   ```
   Start **Autologon**, enter the username, the domain (the computer name for local accounts) and the password, then click **Enable**.
5. Reboot. Windows should go straight to the desktop.

---

## 5. Step 2: Display arrangement

Windows must see the three screens as one seamless 1920×3240 desktop. Open *Settings → System → Display*:

1. **Multiple displays:** choose **"Extend these displays"**.
2. Click **Identify** to see which number is which physical screen.
3. **Drag the screens into a vertical stack** that matches reality: top, middle, bottom. Edges must be flush, with no horizontal offset.
4. For **each** screen:
   - Resolution **1920 × 1080**
   - Scale **100%**. This is critical: other values break the pixel math.
   - The same refresh rate on all screens (*Advanced display*, e.g. 60 Hz)
5. Optional: make the **top** screen the main display, so the desktop spans `(0,0)` to `(1920,3240)`. Negative coordinates (another screen as main) also work.

You'll verify this with `--layout` in Step 6.

---

## 6. Step 3: Taskbar, notifications, BIOS, screens

- **Taskbar settings → Taskbar behaviors:** ✅ *Automatically hide the taskbar*, ❌ *Show my taskbar on all displays*.
- **Notifications:** *Settings → System → Notifications*. Turn them off or enable *Do not disturb*. The setup script also disables toasts.
- **BIOS/UEFI:** set *"Restore on AC power loss" / "Power On after power failure"* to **On**.
- **Each TV/monitor:** disable auto-standby, eco mode, "no signal → power off" and HDMI-CEC power sync. Some TVs drop off HDMI in standby, which makes Windows rearrange the desktop.

Sleep, display-off and the screensaver are disabled by the setup script.

---

## 7. Step 4: Install Python, FFmpeg and mpv

### 7.1 Python, FFmpeg, 7-Zip

In an **elevated PowerShell**:

```powershell
winget install -e --id Python.Python.3.12
winget install -e --id Gyan.FFmpeg
winget install -e --id 7zip.7zip
```

**Close and reopen** the elevated PowerShell (to refresh `PATH`), then check:

```powershell
py -3 --version     # Python 3.12.x
ffprobe -version    # ffprobe version ...
```

If `ffprobe` isn't found, download a build from <https://www.gyan.dev/ffmpeg/builds/> and copy `ffprobe.exe` to `C:\signage\bin\`.

### 7.2 mpv

1. Go to <https://mpv.io/installation/> → *Windows* → **shinchiro builds** (GitHub releases).
2. Open the latest release and click **"Show all … assets"**. The list is collapsed, and the file you need is often hidden.
3. Download **`mpv-x86_64-<date>-git-<hash>.7z`**:

   | Asset | Use? |
   |---|---|
   | `mpv-x86_64-…` | ✅ **This one** |
   | `mpv-x86_64-v3-…` | AVX2-only CPUs. No benefit here, since decoding runs on the GPU. |
   | `mpv-dev-…` | ❌ Developer library, no `mpv.exe` |
   | `mpv-i686-…` | ❌ 32-bit |
   | `mpv-aarch64-…` | Only for ARM (Snapdragon) PCs |
   | `ffmpeg-…` | ❌ Not needed |

   To check your architecture, run `$env:PROCESSOR_ARCHITECTURE`. `AMD64` means x86_64.

4. Extract so that `mpv.exe` ends up at **exactly** `C:\signage\mpv\mpv.exe`:
   ```powershell
   New-Item -ItemType Directory -Force C:\signage\mpv | Out-Null
   & "C:\Program Files\7-Zip\7z.exe" x "$env:USERPROFILE\Downloads\mpv-x86_64-*.7z" -oC:\signage\mpv -y
   ```
   If it landed in a subfolder, move the contents up one level.
5. Check it:
   ```powershell
   C:\signage\mpv\mpv.exe --version
   ```
   You need mpv **0.38 or newer** (any build from 2024 onward).

---

## 8. Step 5: Run the setup script

Logged in **as the wall account**, open an **elevated PowerShell**:

```powershell
cd C:\signage-setup
Set-ExecutionPolicy -Scope Process Bypass -Force
.\setup.ps1
```

- The first line, `Installing for user …`, must show the wall account.
- When prompted, choose the **web UI password** (at least 8 characters, typed blind).
- At the end, the script prints the web UI URL(s).

**What the script does:**
- Stops a running instance (if any) and creates `C:\signage\…`.
- Grants the wall user write access to the folder, copies the app, and builds the venv (FastAPI, uvicorn, python-multipart).
- Writes `config.json` (read-only for the wall user, writable by admins) and asks for the password.
- Disables sleep, display-off, hibernate, screensaver, toasts and Windows "finish setup" nags.
- Blocks automatic Windows Update reboots while a user is logged on (honored on Pro).
- Opens TCP 8080 for **Private/Domain** networks only.
- Registers the `SignageWall` scheduled task: it starts 10 s after logon and re-checks every minute. A mutex prevents duplicate instances.

**Set the network profile to Private**, or the firewall rule won't apply:

```powershell
Get-NetConnectionProfile
Set-NetConnectionProfile -InterfaceAlias "Ethernet" -NetworkCategory Private   # use your alias
```

Optional parameters: `.\setup.ps1 -Port 9000`. Keep the default base path `C:\signage`, because the app expects it.

---

## 9. Step 6: Test on the device

### 9.1 Make sure the scheduled instance is off

During testing, the scheduled task would relaunch the app every minute. Disable it first (elevated):

```powershell
Disable-ScheduledTask -TaskName SignageWall | Out-Null
Stop-ScheduledTask    -TaskName SignageWall
taskkill /IM pythonw.exe /F; taskkill /IM mpv.exe /F
```

### 9.2 Check the detected wall size

```powershell
C:\signage\venv\Scripts\python.exe C:\signage\app\signage.py --layout
```

The expected output is `Wall rectangle (x, y, w, h): (0, 0, 1920, 3240)`. `w`/`h` must be **1920/3240**, and `x`/`y` may be negative. Anything else means you should go back to Step 2.

### 9.3 Optional: test mode (small window)

To test on the device while still using the desktop, give the player a small fixed window that behaves like a normal window: not always-on-top, with a visible cursor. Edit `C:\signage\config.json` in an **elevated** editor (`notepad C:\signage\config.json`):

```json
"wall": {"x": 1400, "y": 40, "w": 480, "h": 810},
"test_mode": true,
```

- `480×810` is ¼ of the real wall, with the same 16:27 shape.
- `x`/`y` is the top-left corner in desktop pixels. `(0,0)` is the top-left of the main display.

The window still snaps back to that rectangle if moved. Revert both keys before going live (see Step 7).

### 9.4 Run the app with a console

```powershell
C:\signage\venv\Scripts\python.exe C:\signage\app\signage.py
```

You should see log lines like `Wall rect (...), API on port 8080` and `Starting mpv (idle)`, plus a black window (full wall, or the small test window).

If a **Windows Firewall popup** appears for Python, click **Allow** for private networks. Don't click Cancel: that creates *block* rules, which override the allow rules.

### 9.5 Test the API

Locally, `curl.exe http://localhost:8080/` should return HTML.

From another device, open `http://<mini-pc-ip>:8080/`, log in (**Anmelden**), and upload a test clip (**Hochladen & abspielen**). To create a test clip:

```powershell
ffmpeg -f lavfi -i testsrc2=size=1920x3240:rate=30 -t 20 -c:v libx264 -pix_fmt yuv420p test_wall.mp4
```

The video should start within a couple of seconds, and the status should show **Zustand: Läuft**. Also try **Wiedergabe stoppen (Wartung)** and **Wiedergabe fortsetzen**.

Stop the app with **Ctrl+C** in the terminal. mpv closes with it.

---

## 10. Step 7: Go live and verify after reboot

1. If you used test mode, set these in `config.json` (elevated):
   ```json
   "wall": "auto",
   "test_mode": false,
   ```
2. Re-enable and start the task:
   ```powershell
   Enable-ScheduledTask -TaskName SignageWall | Out-Null
   Start-ScheduledTask  -TaskName SignageWall
   ```
3. **Reboot** and check the full chain:
   - auto-login, then about 10 s later the black canvas, then the last uploaded video
   - the web UI is reachable from the LAN
4. Test self-healing:
   - `taskkill /IM mpv.exe /F` should bring mpv back in about 2 s.
   - `taskkill /IM pythonw.exe /F` should bring everything back within about 1 min.

---

## 11. Preparing videos

The wall is **1920×3240 (16:27)**. Other sizes play letterboxed. Use **H.264 / yuv420p** for reliable GPU decoding. Accepted containers are `.mp4 .mkv .webm .mov`. Audio is disabled. These commands are PowerShell, where the backtick continues a line.

**Fill the wall from any source (scale + center crop):**
```powershell
ffmpeg -i input.mp4 `
  -vf "scale=1920:3240:force_original_aspect_ratio=increase,crop=1920:3240" `
  -c:v libx264 -profile:v high -level 5.1 -pix_fmt yuv420p -crf 18 -preset slow `
  -an -movflags +faststart wall.mp4
```

**Three separate 1080p clips (top, middle, bottom):**
```powershell
ffmpeg -i top.mp4 -i mid.mp4 -i bot.mp4 `
  -filter_complex "[0:v][1:v][2:v]vstack=inputs=3" `
  -c:v libx264 -pix_fmt yuv420p -crf 18 -an wall.mp4
```

**Bezel compensation (optional).** Render a taller master that includes the strips hidden behind the bezels, then cut them out. Example for a 60 px gap (master 1920×3360):
```powershell
ffmpeg -i master_1920x3360.mp4 -filter_complex `
 "[0:v]split=3[a][b][c];[a]crop=1920:1080:0:0[t];[b]crop=1920:1080:0:1140[m];[c]crop=1920:1080:0:2280[l];[t][m][l]vstack=inputs=3" `
 -c:v libx264 -pix_fmt yuv420p -crf 18 -an wall.mp4
```
Gap in pixels = physical gap (mm) ÷ (panel image height (mm) ÷ 1080).

For seamless looping, make the last frame flow into the first.

---

## 12. Using the web UI and API

### Web UI (German labels)

`http://<mini-pc-ip>:8080/`

| Label | Meaning |
|---|---|
| **Passwort / Anmelden** | Log in. The session lasts 12 h per device. |
| **Abmelden** | Log out |
| **Hochladen & abspielen** | Upload a video. It plays as soon as validation finishes. |
| **Zustand** | `Läuft` (playing), `Wartungsmodus – Player gestoppt`, `Kein Video geladen`, `Gestört`, `Player nicht erreichbar` |
| **Aktuelles Video / Position** | Active file and playback position |
| **Wiedergabe stoppen (Wartung)** | Stop the player (maintenance mode). The desktop becomes visible. |
| **Wiedergabe fortsetzen** | Leave maintenance mode and restart the player with the current video |
| **Technische Details** | Raw `/status` JSON |

### Endpoints

| Method | Path | Auth | Body | Response |
|---|---|---|---|---|
| `GET` | `/` | – | – | Web UI |
| `POST` | `/login` | – | `{"password": "…"}` | `{"token", "expires_in"}` or `401` |
| `POST` | `/logout` | Bearer | – | `{"ok": true}` |
| `POST` | `/upload` | Bearer | multipart, field `file` | `{"file", "codec", "width", "height", "duration", "warning", "mpv_reloaded", "mpv_message", "removed"}` |
| `GET` | `/status` | Bearer | – | mpv properties (`filename`, `time-pos`, `duration`, `pause`, `idle-active`, `width`, `height`, `hwdec-current`) plus `maintenance`, `healthy`, `current_target`, `wall_rect`, `stored_videos` |
| `POST` | `/maintenance` | Bearer | `{"enabled": true\|false}` | `{"maintenance": bool}` |
| `GET` | `/docs` | – | – | Swagger UI |

Errors: `400` for an invalid file, `401` when not logged in or for a wrong password, `503` when the player isn't reachable. Error messages are in German.

### Scripted use (PowerShell)

```powershell
$ip = "192.168.1.50"
$T = (Invoke-RestMethod -Method Post -Uri "http://${ip}:8080/login" `
      -ContentType "application/json" -Body '{"password":"your-password"}').token
$H = @{Authorization = "Bearer $T"}

curl.exe -H "Authorization: Bearer $T" -F "file=@wall.mp4" "http://${ip}:8080/upload"
Invoke-RestMethod -Uri "http://${ip}:8080/status" -Headers $H
Invoke-RestMethod -Method Post -Uri "http://${ip}:8080/maintenance" -Headers $H `
  -ContentType "application/json" -Body '{"enabled":true}'
```

In Windows PowerShell 5, use `curl.exe` explicitly. Plain `curl` is an alias for `Invoke-WebRequest`.

### Scripted use (bash)

```bash
IP=192.168.1.50
T=$(curl -s -X POST -H 'Content-Type: application/json' \
    -d '{"password":"your-password"}' http://$IP:8080/login | jq -r .token)
curl -H "Authorization: Bearer $T" -F "file=@wall.mp4" http://$IP:8080/upload
```

### What happens on upload

1. The file is streamed to `media\incoming_<ts>.<ext>` and fsynced.
2. `ffprobe` validates it. A video stream is required. A size mismatch produces a warning, or a rejection in strict mode.
3. It is renamed to `video_<ts>_<original-name>.<ext>`.
4. `current.txt` is atomically replaced with the new name, so reboots play it.
5. `loadfile … replace` is sent to mpv. This is a hard cut with a few black frames. The desktop is never exposed. In maintenance mode this step is skipped, and the video starts on resume.
6. Only the newest `keep` videos are kept. Files still locked by mpv are removed on a later upload.

---

## 13. Operations

### Starting and stopping

There are two restart layers: the Python supervisor restarts mpv, and Task Scheduler restarts Python. Pick the right method for the job:

| Goal | How |
|---|---|
| Quick desktop access (settings, checks) | Web UI → **Wiedergabe stoppen (Wartung)**, later **Wiedergabe fortsetzen** |
| Stop everything (code/config work, manual test runs) | `Disable-ScheduledTask SignageWall; Stop-ScheduledTask SignageWall; taskkill /IM pythonw.exe /F; taskkill /IM mpv.exe /F` |
| Start again after that | `Enable-ScheduledTask SignageWall; Start-ScheduledTask SignageWall` |
| Restart (e.g. after a config change) | `Stop-ScheduledTask SignageWall; taskkill /IM pythonw.exe /F; taskkill /IM mpv.exe /F; Start-ScheduledTask SignageWall` |

Run the task commands in an **elevated** PowerShell.

**Maintenance mode survives reboots on purpose.** If the wall stays dark after a restart, check the web UI or look for `C:\signage\maintenance.flag` first.

**Emergency maintenance without the web UI:** create the flag file, then restart:
```powershell
Set-Content C:\signage\maintenance.flag "manual"
```
Delete the file and restart to resume.

### Logs (`C:\signage\logs\`)

| File | Contents |
|---|---|
| `signage.log` | Startups, uploads, logins and failed logins (with IP), maintenance on/off (with IP), window repositioning. Rotates at 5 MB × 3. |
| `mpv.log` | mpv warnings and errors (overwritten on each mpv start) |
| `console.log` | Uncaught Python errors when running under `pythonw.exe` |

```powershell
Get-Content C:\signage\logs\signage.log -Tail 50 -Wait
```

### Change the password

Elevated:
```powershell
C:\signage\venv\Scripts\python.exe C:\signage\app\signage.py --set-password
```
Then restart. Restarting logs out all sessions.

### Update the app

Put the new `signage.py` in `C:\signage-setup\` and re-run `.\setup.ps1` (elevated). It stops the running instance, copies the file, keeps the existing `config.json` and password, and re-registers the task.

### Roll back to a previous video

```powershell
Get-ChildItem C:\signage\media\video_*
Set-Content C:\signage\media\current.txt "video_20260101-120000_ab12cd_name.mp4" -NoNewline
```

Then click **Wiedergabe stoppen (Wartung)** followed by **Wiedergabe fortsetzen** in the web UI. The player restarts and reads `current.txt`. Re-uploading the old file also works.

### `config.json` reference

Edit it in an elevated editor, then restart.

| Key | Default | Meaning |
|---|---|---|
| `port` | `8080` | HTTP port. If changed, re-run `setup.ps1 -Port N` for the firewall rule. |
| `mpv` | `C:\signage\mpv\mpv.exe` | mpv binary |
| `ffprobe` | auto-detected | ffprobe binary |
| `wall` | `"auto"` | `"auto"` = bounding box of all monitors, or fixed `{"x":0,"y":0,"w":1920,"h":3240}` |
| `test_mode` | `false` | `true` = normal window (not on top, cursor visible) for testing |
| `video_width` / `video_height` | `1920` / `3240` | Expected video size (validation only, not the window size) |
| `strict_resolution` | `false` | `true` = reject videos that aren't exactly the expected size |
| `keep` | `3` | Videos kept on disk (active + backups) |
| `session_hours` | `12` | Login session lifetime |
| `password_hash` | set by `--set-password` | PBKDF2-SHA256 hash. Don't edit by hand. |

---

## 14. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Wall stays dark after reboot, desktop visible | Maintenance mode is still on. Check the web UI or `C:\signage\maintenance.flag`. |
| Video only on one screen / wrong size | Run `--layout`. It must report 1920 wide and 3240 tall. Fix the arrangement: edges flush, **100% scale**. As a last resort, set a fixed `wall` in `config.json`. |
| Screens in the wrong order | Re-drag them in Display settings (use *Identify*). |
| mpv starts and exits in a loop | Check `mpv.log`. *"Unknown option auto-window-resize"* means mpv is too old, so update it. *"Cannot start mpv"* in `signage.log` means a wrong path. |
| Can't close the player, it keeps coming back | Expected. Use maintenance mode, or disable the scheduled task (section 13). |
| Manual test run exits immediately ("Another instance is already running") | The scheduled instance is still running. Disable and stop it first (section 9.1). |
| Nothing happens after reboot | Did auto-login work? Check `taskschd.msc` → `SignageWall` → *Last Run Result* / *History*, and `console.log`. Run the app manually with `python.exe` to see errors. |
| Web UI not reachable from LAN | Is `curl.exe http://localhost:8080/` OK locally? If so, set the network profile to **Private** and check `Get-NetFirewallRule -DisplayName Signage*`. Remove any *block* rules for Python (created by clicking Cancel on a firewall popup) under *wf.msc → Inbound Rules*. Third-party antivirus firewalls need their own rule. |
| "Falsches Passwort" despite the correct password | No password set (`signage.log` warns), or the app wasn't restarted after `--set-password`. |
| `--set-password` → *PermissionError* | Run it in an **elevated** PowerShell. |
| Large uploads fail | Check free disk space. You need about 2× the file size, because files are spooled in `tmp` and then copied to `media`. |
| Stutter / high CPU | Check `hwdec-current` under **Technische Details**: `d3d11va` is good, `null` means CPU decoding. Update the GPU driver from Intel/AMD directly, re-encode to H.264, and don't use DisplayLink. |
| Tearing between screens | Use the same refresh rate on all screens and native GPU outputs. |
| Taskbar / popups over the video | Enable taskbar auto-hide and turn off "show on all displays". Turn on Do Not Disturb. |
| A screen goes black at night / the layout breaks | The TV standby disconnected HDMI. Disable auto-standby/eco/CEC. The wall re-expands automatically when the screen returns. |
| PC rebooted for Windows Update | Expected occasionally. The wall recovers on its own. On Pro, configure active hours / Group Policy for tighter control. |
| Upload: "Player nicht erreichbar" | mpv was restarting. The video is saved as current and starts automatically. |

---

## 15. Security notes

- Static password (PBKDF2-SHA256, 200k iterations, salted) exchanged for a random 256-bit session token. Sessions live in memory, expire after `session_hours`, and are cleared on restart.
- Logins are serialized, and every failure costs 1 s (about 1 guess per second at most). Failures are logged with the client IP.
- `config.json` is readable only by the wall user and writable only by admins.
- The firewall allows the port on **Private/Domain** networks only.
- ⚠️ **Plain HTTP:** the password and tokens travel unencrypted on the LAN. That's acceptable on a trusted network. For more, add a TLS reverse proxy (e.g. Caddy) or use a VPN (Tailscale/WireGuard).
- **Never port-forward** the port to the internet.
- After setup you may remove admin rights from the wall account. Admin tasks then need another admin account in an elevated shell.

---

## 16. Uninstall

Elevated PowerShell:

```powershell
Unregister-ScheduledTask -TaskName SignageWall -Confirm:$false
taskkill /IM pythonw.exe /F; taskkill /IM mpv.exe /F
Get-NetFirewallRule -DisplayName "Signage*" | Remove-NetFirewallRule
Remove-Item C:\signage -Recurse -Force
Remove-ItemProperty "HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU" NoAutoRebootWithLoggedOnUsers
```

Then disable auto-login (Autologon → **Disable**) and restore the power settings.

---

## 17. Final checklist

- [ ] Wall account logs in automatically
- [ ] 3 screens extended, vertical stack, flush, 1920×1080, 100% scale, same refresh rate
- [ ] Taskbar auto-hide on, "show on all displays" off, notifications off
- [ ] BIOS "power on after AC loss" on, TV auto-standby off
- [ ] `C:\signage\mpv\mpv.exe --version` works, `ffprobe -version` works
- [ ] `setup.ps1` ran successfully for the correct user, password set
- [ ] Network profile **Private**, fixed IP / DHCP reservation
- [ ] `--layout` reports 1920 × 3240
- [ ] Upload from another device plays, Zustand shows **Läuft**
- [ ] Maintenance stop/resume works
- [ ] `test_mode` is `false` and `wall` is `"auto"`; scheduled task enabled
- [ ] After a full reboot, the last video plays automatically
- [ ] Killing `mpv.exe` / `pythonw.exe` recovers on its own