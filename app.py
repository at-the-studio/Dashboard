import os
import sys
import time
import signal
import subprocess
import threading
import collections
import psutil
import json
from datetime import datetime, timedelta  # /api/state-data time window
import mysql.connector  # for the memory-graph viewer (reads each bot's memory DB)
import re  # people-hub matching in the memory graph
from flask import Flask, jsonify, request, render_template, Response, session, redirect

app = Flask(__name__)
app.secret_key = os.urandom(24)

# 🔹---💠---🔹•DASHBOARD PASSWORD•🔹---💠---🔹
# 2026-12-19 (Myra): repo went public, so the password is no longer in the code.
# Set it in the DASHBOARD_PASSWORD env var, or put it alone in .dashboard_password
# next to this file (gitignored). No fallback: if neither is set, the dashboard refuses to start.
_PW_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".dashboard_password")
DASHBOARD_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "").strip()
if not DASHBOARD_PASSWORD and os.path.exists(_PW_FILE):
    with open(_PW_FILE) as _f:
        DASHBOARD_PASSWORD = _f.read().strip()
if not DASHBOARD_PASSWORD:
    raise RuntimeError("No dashboard password set. Put it in .dashboard_password (next to app.py) or the DASHBOARD_PASSWORD env var.")
DASHBOARD_DIR = os.path.dirname(os.path.abspath(__file__))
ECOSYSTEMS_FILE = os.path.join(DASHBOARD_DIR, "ecosystems.json")
PYTHON = sys.executable  # Same Python running this script
MAX_LOG_LINES = 2000  # raised 2026-06-27 — /lang-stream viewer needs more history

# Default ecosystem for auto-bootstrap (Lang)
DEFAULT_ECOSYSTEMS = {
    "lang": {
        "label": "Lang",
        "base_dir": "/home/lang/Downloads/LangFinal",
        "bots": {
            "main": {
                "label": "Lang",
                "script": "app.py",
                "dir": "Lang",
                "files": {
                    ".env": ".env",
                    "character.xml": "character.xml"
                }
            },
            "gardener": {
                "label": "Gardener",
                "script": "gardener_app.py",
                "dir": "Gardener-Enhanced",
                "files": {
                    ".env": ".env"
                }
            },
            "groundskeeper": {
                "label": "Groundskeeper",
                "script": "groundskeeper.py",
                "dir": "Groundskeeper",
                "files": {
                    ".env": ".env"
                }
            }
        }
    }
}


# --- Ecosystem Persistence ---

def load_ecosystems():
    """Load ecosystems from JSON file, auto-bootstrap with Lang if missing."""
    if os.path.exists(ECOSYSTEMS_FILE):
        try:
            with open(ECOSYSTEMS_FILE, "r") as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            pass
    # First run — create with Lang ecosystem
    save_ecosystems(DEFAULT_ECOSYSTEMS)
    return dict(DEFAULT_ECOSYSTEMS)


def save_ecosystems(data):
    """Persist ecosystems to JSON."""
    with open(ECOSYSTEMS_FILE, "w") as f:
        json.dump(data, f, indent=2)


def build_bot_configs(eco):
    """Convert ecosystem definition into BotProcess-ready config dicts."""
    configs = {}
    base_dir = eco["base_dir"]
    # Per-ecosystem Python (e.g. for venv-isolated bots like Sydney). Falls back to dashboard Python.
    eco_python = eco.get("python", PYTHON)
    if not os.path.isabs(eco_python):
        eco_python = os.path.join(base_dir, eco_python)
    for role, bot_def in eco.get("bots", {}).items():
        bot_cwd = os.path.join(base_dir, bot_def["dir"])
        files = {}
        for file_key, rel_path in bot_def.get("files", {}).items():
            files[file_key] = os.path.join(bot_cwd, rel_path)
        # Per-BOT Python wins over the ecosystem's (2026-09-28). Lang's main bot needs venv_dpy
        # (discord.py 2.7.1 + davey for voice) while his Gardener/Groundskeeper run on the system
        # Python. The key was set per-bot in ecosystems.json but only the ecosystem-level one was
        # read, so a dashboard restart put Lang on system discord.py 2.3.2 and every voice join
        # failed with 4006. Relative paths resolve against the BOT's dir.
        bot_python = bot_def.get("python")
        if bot_python and not os.path.isabs(bot_python):
            bot_python = os.path.join(bot_cwd, bot_python)
        configs[role] = {
            "label": bot_def["label"],
            "script": bot_def["script"],
            "cwd": bot_cwd,
            "files": files,
            "python": bot_python or eco_python,
            # Only bots that register a SIGUSR1 handler (the persona "main" bots —
            # Lang/Salina/Sydney) can be hot-reloaded. Gardener/Groundskeeper do NOT,
            # and SIGUSR1's OS default is to TERMINATE — so the Reload button must be
            # gated on this or it kills them. Overridable per-bot in the ecosystem JSON. (audit #2)
            "supports_reload": bot_def.get("supports_reload", role == "main"),
            # Boot-time auto-start opt-out. The boot loop starts every managed bot that
            # wasn't adopted, which means restarting the dashboard RESURRECTS anything
            # deliberately stopped — that is what put Salina back on Discord 2026-08-01
            # after she'd been switched off on purpose. Defaults True, so nothing changes
            # for bots that don't set it. Only the boot loop honours this: the UI's
            # Start and Start-All buttons are explicit user actions and stay ungated,
            # so a false here still leaves the bot one click away. (2026-08-04)
            "autostart": bot_def.get("autostart", True),
        }
    return configs


class BotProcess:
    """Manages a single bot as a subprocess."""

    def __init__(self, name, config):
        self.name = name
        self.config = config
        self.supports_reload = config.get("supports_reload", False)  # SIGUSR1 hot-reload capable? (audit #2)
        self.process = None
        self.pid = None
        self.status = "stopped"  # stopped, starting, running, error
        self.start_time = None
        self.log = collections.deque(maxlen=MAX_LOG_LINES)
        self.lock = threading.Lock()
        self._restarting = False

    def adopt_existing(self):
        """Detect and adopt an already-running process for this bot."""
        with self.lock:
            # Skip if we already own a running process
            if self.process and self.process.poll() is None:
                return False
            if self.pid:
                try:
                    psutil.Process(self.pid)
                    return False  # Already tracking a valid PID
                except psutil.NoSuchProcess:
                    self.pid = None

            script = self.config["script"]
            expected_cwd = os.path.realpath(self.config["cwd"])

            for proc in psutil.process_iter(["pid", "cmdline", "cwd", "create_time"]):
                try:
                    info = proc.info
                    cmdline = info.get("cmdline") or []
                    proc_cwd = info.get("cwd") or ""

                    # Match: python running our script in our directory
                    if len(cmdline) < 2:
                        continue
                    if not any(arg.endswith(script) or arg == script for arg in cmdline):
                        continue
                    if not any("python" in arg.lower() for arg in cmdline[:1]):
                        continue
                    if os.path.realpath(proc_cwd) != expected_cwd:
                        continue
                    if proc.pid == os.getpid():
                        continue

                    # Found it — adopt this process
                    self.pid = proc.pid
                    self.process = None
                    self.status = "running"
                    self.start_time = info.get("create_time") or time.time()
                    self._append_log(f"[SYSTEM] Adopted existing process (pid {self.pid})")

                    threading.Thread(
                        target=self._monitor_adopted,
                        args=(self.pid,),
                        daemon=True,
                    ).start()
                    return True

                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    continue

            return False

    def _monitor_adopted(self, pid):
        """Monitor an adopted (externally started) process until it exits."""
        try:
            proc = psutil.Process(pid)
            proc.wait()
        except psutil.NoSuchProcess:
            pass
        with self.lock:
            if self.pid == pid:
                self.status = "error"
                self.pid = None
                self._append_log(f"[SYSTEM] Adopted process (pid {pid}) exited")

    def start(self):
        with self.lock:
            if self.process and self.process.poll() is None:
                return False, "Already running"
            if self.pid:
                try:
                    psutil.Process(self.pid)
                    return False, "Already running (adopted process)"
                except psutil.NoSuchProcess:
                    self.pid = None

            self.log.clear()
            self.status = "starting"
            self.start_time = time.time()
            self._append_log("[SYSTEM] Starting bot...")

            try:
                env = os.environ.copy()
                env["PYTHONUNBUFFERED"] = "1"
                env["PYTHONIOENCODING"] = "utf-8"

                # Spawn writing console to the bot's recovery log file, NOT a pipe.
                # A dashboard-held pipe freezes the bot if the dashboard dies or
                # restarts: nobody reads the pipe, it fills (~64KB), and the bot's
                # next print() blocks forever (Sydney's freezes, 2026-07-09). A file
                # can't do that, survives dashboard restarts, and is what the console
                # viewer tails anyway. Reuse the dir's existing *recovery*.log so
                # Lang stays on lang_recovery.log across dash/detached starts.
                import glob as _glob
                _cwd = self.config["cwd"]
                _existing = sorted(_glob.glob(os.path.join(_cwd, "*recovery*.log")),
                                   key=os.path.getmtime, reverse=True)
                log_path = _existing[0] if _existing else os.path.join(_cwd, f"{self.name}_recovery.log")
                logf = open(log_path, "a", encoding="utf-8", errors="replace")
                _marker_offset = logf.tell()   # only scan output from THIS run for the running-marker

                self.process = subprocess.Popen(
                    [self.config.get("python", PYTHON), "-u", self.config["script"]],
                    cwd=_cwd,
                    stdout=logf,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    env=env,
                )
                logf.close()   # child holds its own copy of the fd
                self.pid = self.process.pid
                self._append_log(f"[SYSTEM] Console → {os.path.basename(log_path)} (freeze-proof; viewer tails the file)")

                # No pipe → no _read_stream threads. Status flips to "running" via
                # the file watcher; _monitor still catches exit.
                threading.Thread(
                    target=self._watch_file_for_running,
                    args=(log_path, _marker_offset),
                    daemon=True,
                ).start()
                threading.Thread(
                    target=self._monitor,
                    daemon=True,
                ).start()

                return True, f"Started (pid {self.pid})"

            except Exception as e:
                self.status = "error"
                self._append_log(f"[ERROR] Failed to start: {e}")
                return False, str(e)

    def stop(self):
        with self.lock:
            if not self.process and not self.pid:
                return False, "Not running"

            self._append_log("[SYSTEM] Stopping bot...")
            self.status = "stopped"

            try:
                if self.pid:
                    try:
                        parent = psutil.Process(self.pid)
                        children = parent.children(recursive=True)
                        # Send SIGTERM first so bot can send goodbye messages
                        for child in children:
                            child.terminate()
                        parent.terminate()
                        # Give the bot a few seconds to notify active channels
                        import time as _time
                        _time.sleep(4)
                        # Force kill anything still alive
                        for child in children:
                            try:
                                child.kill()
                            except psutil.NoSuchProcess:
                                pass
                        try:
                            parent.kill()
                        except psutil.NoSuchProcess:
                            pass
                    except psutil.NoSuchProcess:
                        pass

                if self.process:
                    self.process = None
                self.pid = None
                self.start_time = None
                self._append_log("[SYSTEM] Bot stopped.")
                return True, "Stopped"

            except Exception as e:
                self._append_log(f"[ERROR] Error stopping: {e}")
                return False, str(e)

    def restart(self):
        if self._restarting:
            return False, "Restart already in progress"
        self._restarting = True
        try:
            self.stop()
            time.sleep(1)
            return self.start()
        finally:
            self._restarting = False

    def reload_character(self):
        """Send SIGUSR1 to the bot process to trigger hot-reload of character.xml
        without restarting. The bot MUST have a SIGUSR1 handler registered (the
        persona 'main' bots — Lang/Salina — do; Gardener/Groundskeeper do NOT).

        WARNING: SIGUSR1's OS default action is to TERMINATE the process, not ignore
        it (the old docstring's SIG_IGN claim was false and got bots killed). So we
        only send it to bots flagged supports_reload — never blindly. (audit #2)"""
        if not self.supports_reload:
            return False, (f"'{self.config.get('label', self.name)}' has no SIGUSR1 hot-reload "
                           "handler — sending the signal would KILL it. Use Restart instead.")
        with self.lock:
            if not self.pid:
                return False, "Bot is not running"
            try:
                import signal as _sig
                os.kill(self.pid, _sig.SIGUSR1)
                self._append_log("[DASHBOARD] Sent SIGUSR1 — hot-reload character.xml requested")
                return True, "Reload signal sent (check log for confirmation)"
            except ProcessLookupError:
                self.pid = None
                self.status = "error"
                return False, "Process not found (PID stale — was the bot killed?)"
            except PermissionError:
                return False, "Permission denied sending signal to bot process"
            except Exception as e:
                return False, f"{type(e).__name__}: {e}"

    def get_status(self):
        if self.process and self.process.poll() is not None:
            # Tracked subprocess exited. Clear the dead refs REGARDLESS of status
            # so the adopt/self-heal path below can run. Bug (2026-07-05): these
            # were only cleared when status was still running/starting — but
            # _monitor() flips status to "error" the instant the process dies, so
            # this branch was skipped, leaving a stale pid that wedged the bot as
            # permanently "offline" and blocked re-adoption of an externally
            # (re)started process.
            if self.status in ("running", "starting"):
                self.status = "error"
                self._append_log(f"[SYSTEM] Bot exited with code {self.process.returncode}")
            self.process = None
            self.pid = None

        if self.pid and not self.process:
            try:
                psutil.Process(self.pid)
            except psutil.NoSuchProcess:
                if self.status in ("running", "starting"):
                    self.status = "error"
                    self._append_log(f"[SYSTEM] Adopted process (pid {self.pid}) exited")
                self.pid = None

        if self.status in ("stopped", "error") and not self.pid:
            self.adopt_existing()

        uptime = None
        if self.start_time and self.status in ("running", "starting"):
            uptime = int(time.time() - self.start_time)

        mem_mb = 0
        if self.pid:
            try:
                proc = psutil.Process(self.pid)
                mem_mb = round(proc.memory_info().rss / 1024 / 1024, 1)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

        return {
            "label": self.config["label"],
            "status": self.status,
            "online": self.status in ("running", "starting"),
            "pid": self.pid,
            "uptime": uptime,
            "memory_mb": mem_mb,
            "files": list(self.config.get("files", {}).keys()),
        }

    def get_log(self):
        lines = list(self.log)
        # The deque is only LIVE while the running process is one WE spawned (we
        # hold its stdout pipes). For an adopted process the deque is at best a
        # frozen snapshot of a previous spawn — keying the fallback on "deque
        # empty" froze the console at the old process's shutdown after every
        # external restart (Myra 2026-07-09). Detached starts append to an
        # on-disk recovery log, so that file is the live view when adopted.
        if self.process is not None and self.process.poll() is None and self.process.stdout is not None:
            # If we spawned it but the stdout deque holds no real output, the bot has
            # redirected its own stdout to an on-disk recovery log (freeze-proof
            # logging — e.g. Sydney 2026-07-09), so the pipe is intentionally empty.
            # Read that file as the live console. Bots that log to the pipe normally
            # have real deque content and skip this branch — unaffected.
            if not any("[SYSTEM]" not in ln for ln in lines):
                tail = self._tail_recovery_log()
                if tail:
                    return tail
            return lines                      # we spawned it with pipes, pipes are live
        if self.process is not None and self.process.poll() is None:
            tail = self._tail_recovery_log()  # we spawned it stdout→file → file is the live view
            return tail if tail else lines
        if self.process is None and self.pid is not None and self.status in ("running", "starting"):
            tail = self._tail_recovery_log()  # adopted → file is the live view
            return tail if tail else lines
        # Nothing running: prefer the deque's death rattle if it holds real
        # stdout (a spawned process's last words), else the file's.
        if any("[SYSTEM]" not in ln for ln in lines):
            return lines
        tail = self._tail_recovery_log()
        return (tail + lines) if tail else lines

    def _tail_recovery_log(self):
        """Last MAX_LOG_LINES lines of the newest *recovery*.log in the bot's dir.
        Reads only the final 1MB so a huge log can't stall the dashboard."""
        try:
            import glob as _glob
            cwd = self.config.get("cwd") or ""
            candidates = sorted(_glob.glob(os.path.join(cwd, "*recovery*.log")),
                                key=os.path.getmtime, reverse=True)
            if not candidates:
                return []
            path = candidates[0]
            size = os.path.getsize(path)
            with open(path, "rb") as f:
                if size > 1_000_000:
                    f.seek(-1_000_000, os.SEEK_END)
                data = f.read()
            lines = data.decode("utf-8", errors="replace").splitlines()
            if size > 1_000_000 and lines:
                lines = lines[1:]   # first line is probably a partial — drop it
            return lines[-MAX_LOG_LINES:]
        except Exception:
            return []

    def clear_log(self):
        self.log.clear()
        # Also truncate the on-disk recovery log so Clear doubles as rotation for
        # detached-started bots. truncate (not delete) keeps the bot's append-mode
        # fd valid — O_APPEND writes continue cleanly at the new EOF.
        try:
            import glob as _glob
            cwd = self.config.get("cwd") or ""
            for path in _glob.glob(os.path.join(cwd, "*recovery*.log")):
                with open(path, "r+") as f:
                    f.truncate(0)
        except Exception:
            pass

    def _watch_file_for_running(self, log_path, offset):
        """File-fed spawns have no pipe for _read_stream's marker detection —
        watch the log file (from this run's offset only, so a previous run's
        markers can't false-positive) and flip status to running. Falls back to
        'process survived 3 minutes = running' if the markers never appear."""
        deadline = time.time() + 180
        markers = ("has connected to discord", "logged in as", "bot activated", "serving flask")
        while time.time() < deadline and self.status == "starting":
            try:
                with open(log_path, "rb") as f:
                    f.seek(offset)
                    chunk = f.read().decode("utf-8", errors="replace").lower()
                if any(m in chunk for m in markers):
                    self.status = "running"
                    return
            except FileNotFoundError:
                pass
            time.sleep(3)
        if self.status == "starting" and self.process and self.process.poll() is None:
            self.status = "running"

    def _read_stream(self, stream, stream_name):
        try:
            for line in stream:
                line = line.rstrip("\n\r")
                if not line:
                    continue

                if self.status == "starting":
                    running_markers = [
                        "has connected to Discord",
                        "logged in as",
                        "Bot activated",
                        "Serving Flask",
                    ]
                    if any(m.lower() in line.lower() for m in running_markers):
                        self.status = "running"

                prefix = "[err] " if stream_name == "stderr" else ""
                self._append_log(f"{prefix}{line}")
        except Exception:
            pass

    def _monitor(self):
        """Wait for process to exit, then update status."""
        if self.process:
            self.process.wait()
            if self.status not in ("stopped",):
                self.status = "error"
                self._append_log(f"[SYSTEM] Bot exited (code {self.process.returncode})")

    def _append_log(self, line):
        timestamp = time.strftime("%H:%M:%S")
        self.log.append(f"[{timestamp}] {line}")


# --- Ecosystem & Bot Initialization ---

ecosystems = load_ecosystems()
bots = {}  # bots[eco_name][role] = BotProcess


def init_ecosystem(eco_name, eco):
    """Create BotProcess instances for an ecosystem."""
    configs = build_bot_configs(eco)
    bots[eco_name] = {}
    for role, config in configs.items():
        bots[eco_name][role] = BotProcess(f"{eco_name}_{role}", config)


for eco_name, eco in ecosystems.items():
    init_ecosystem(eco_name, eco)


# --- Auth ---

@app.before_request
def require_login():
    if request.endpoint in ("login", "static", "live_stream"):   # live_stream: public, sends only "changed" pings
        return
    if not session.get("authenticated"):
        return redirect("/login")


# Login lockout (2026-11-14, Myra): 5 wrong passwords from one address locks that address out for 15 min.
# The public tunnel (cloudflared) connects from loopback, so the real visitor is CF-Connecting-IP there;
# anything not from loopback (tailscale, LAN) is keyed on its own address and the header is ignored.
LOGIN_MAX_FAILS = 5
LOGIN_LOCK_S = 15 * 60
_login_fails = {}   # ip -> [fail count, window start epoch]
_login_fails_lock = threading.Lock()


def _client_ip():
    ip = request.remote_addr or "?"
    if ip in ("127.0.0.1", "::1"):
        ip = request.headers.get("CF-Connecting-IP", ip).strip()
    return ip


@app.route("/login", methods=["GET", "POST"])
def login():
    error = ""
    if request.method == "POST":
        ip, now = _client_ip(), time.time()
        with _login_fails_lock:
            for k in [k for k, v in _login_fails.items() if now - v[1] > LOGIN_LOCK_S]:
                del _login_fails[k]
            fails, since = _login_fails.get(ip, [0, now])
        if fails >= LOGIN_MAX_FAILS:
            mins = max(1, int((LOGIN_LOCK_S - (now - since)) // 60) + 1)
            error = f"Too many wrong passwords. Try again in {mins} min."
        elif request.form.get("password") == DASHBOARD_PASSWORD:
            with _login_fails_lock:
                _login_fails.pop(ip, None)
            session["authenticated"] = True
            return redirect("/")
        else:
            with _login_fails_lock:
                f, t0 = _login_fails.get(ip, [0, now])
                _login_fails[ip] = [f + 1, t0]
            print(f"[LOGIN] wrong password from {ip} ({f + 1}/{LOGIN_MAX_FAILS})")
            error = "Wrong password"
    return f"""<!DOCTYPE html>
<html><head>
<title>Dashboard Login</title>
<style>
  body {{ background: #0f0f0f; color: #e0e0e0; font-family: 'Segoe UI', sans-serif;
         display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; }}
  .login {{ background: #1a1a2e; padding: 2rem; border-radius: 12px; width: 300px; text-align: center; }}
  .login h2 {{ margin: 0 0 1.5rem; color: #7c83ff; }}
  .login input {{ width: 100%; padding: 10px; border: 1px solid #333; border-radius: 6px;
                  background: #0f0f0f; color: #e0e0e0; font-size: 14px; box-sizing: border-box; }}
  .login button {{ width: 100%; padding: 10px; margin-top: 1rem; border: none; border-radius: 6px;
                   background: #7c83ff; color: #fff; font-size: 14px; cursor: pointer; }}
  .login button:hover {{ background: #6a71e0; }}
  .error {{ color: #ff6b6b; margin-top: 0.5rem; font-size: 13px; }}
</style>
</head><body>
<form class="login" method="POST">
  <h2>Bot Dashboard</h2>
  <input type="password" name="password" placeholder="Password" autofocus>
  <button type="submit">Log in</button>
  {"<p class='error'>" + error + "</p>" if error else ""}
</form>
</body></html>"""


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect("/login")


# --- Main page ---

@app.route("/")
def index():
    return render_template("index.html")


# --- Ecosystem Management ---

@app.route("/api/ecosystems")
def api_ecosystems():
    """List all ecosystems with labels."""
    result = {}
    for name, eco in ecosystems.items():
        result[name] = {"label": eco["label"], "base_dir": eco["base_dir"]}
    return jsonify(result)


@app.route("/api/ecosystems/add", methods=["POST"])
def api_ecosystems_add():
    """Add a new ecosystem. Auto-detects bot directories."""
    data = request.get_json()
    name = data.get("name", "").strip().lower().replace(" ", "_")
    label = data.get("label", "").strip()
    base_dir = data.get("base_dir", "").strip()
    main_bot_dir = data.get("main_bot_dir", "").strip()

    if not name or not label or not base_dir:
        return jsonify({"ok": False, "error": "Name, label, and base directory are required"}), 400
    if name in ecosystems:
        return jsonify({"ok": False, "error": f"Ecosystem '{name}' already exists"}), 400
    if not os.path.isdir(base_dir):
        return jsonify({"ok": False, "error": f"Directory not found: {base_dir}"}), 400

    eco_def = {"label": label, "base_dir": base_dir, "bots": {}}

    # Main bot
    if main_bot_dir:
        bot_path = os.path.join(base_dir, main_bot_dir)
        if os.path.isdir(bot_path):
            files = {".env": ".env"}
            if os.path.exists(os.path.join(bot_path, "character.xml")):
                files["character.xml"] = "character.xml"
            eco_def["bots"]["main"] = {
                "label": label,
                "script": "app.py",
                "dir": main_bot_dir,
                "files": files,
            }

    # Gardener
    for dirname in ["Gardener-Enhanced", "Gardener", "gardener", "gardener-enhanced"]:
        gpath = os.path.join(base_dir, dirname)
        if os.path.isdir(gpath):
            script = "gardener_app.py" if os.path.exists(os.path.join(gpath, "gardener_app.py")) else "app.py"
            eco_def["bots"]["gardener"] = {
                "label": "Gardener",
                "script": script,
                "dir": dirname,
                "files": {".env": ".env"},
            }
            break

    # Groundskeeper
    for dirname in ["Groundskeeper", "groundskeeper"]:
        gspath = os.path.join(base_dir, dirname)
        if os.path.isdir(gspath):
            script = "groundskeeper.py" if os.path.exists(os.path.join(gspath, "groundskeeper.py")) else "app.py"
            eco_def["bots"]["groundskeeper"] = {
                "label": "Groundskeeper",
                "script": script,
                "dir": dirname,
                "files": {".env": ".env"},
            }
            break

    if not eco_def["bots"]:
        return jsonify({"ok": False, "error": "No bot directories found in " + base_dir}), 400

    ecosystems[name] = eco_def
    save_ecosystems(ecosystems)
    init_ecosystem(name, eco_def)

    return jsonify({"ok": True, "ecosystem": eco_def})


@app.route("/api/ecosystems/remove", methods=["POST"])
def api_ecosystems_remove():
    """Remove an ecosystem. Stops bots but does NOT delete files."""
    data = request.get_json()
    name = data.get("name", "").strip()

    if not name or name not in ecosystems:
        return jsonify({"ok": False, "error": "Unknown ecosystem"}), 404

    # Stop all bots in this ecosystem
    if name in bots:
        for role, bot in bots[name].items():
            bot.stop()
        del bots[name]

    del ecosystems[name]
    save_ecosystems(ecosystems)

    return jsonify({"ok": True})


@app.route("/api/ecosystems/validate", methods=["POST"])
def api_ecosystems_validate():
    """Check what bot directories exist at a given base path."""
    data = request.get_json()
    base_dir = data.get("base_dir", "").strip()
    main_bot_dir = data.get("main_bot_dir", "").strip()

    result = {"base_exists": os.path.isdir(base_dir), "bots_found": {}}

    if result["base_exists"]:
        # Main bot
        if main_bot_dir:
            mp = os.path.join(base_dir, main_bot_dir)
            result["bots_found"]["main"] = os.path.isdir(mp) and os.path.exists(os.path.join(mp, "app.py"))

        # Gardener
        for dirname in ["Gardener-Enhanced", "Gardener", "gardener", "gardener-enhanced"]:
            gp = os.path.join(base_dir, dirname)
            if os.path.isdir(gp):
                result["bots_found"]["gardener"] = True
                result["gardener_dir"] = dirname
                break
        else:
            result["bots_found"]["gardener"] = False

        # Groundskeeper
        for dirname in ["Groundskeeper", "groundskeeper"]:
            gsp = os.path.join(base_dir, dirname)
            if os.path.isdir(gsp):
                result["bots_found"]["groundskeeper"] = True
                result["groundskeeper_dir"] = dirname
                break
        else:
            result["bots_found"]["groundskeeper"] = False

    return jsonify(result)


# --- Bot Status & Actions (ecosystem-aware) ---

@app.route("/api/status")
def api_status():
    """Return bot statuses. Pass ?ecosystem=name to filter."""
    eco_name = request.args.get("ecosystem", "")
    if eco_name:
        if eco_name not in bots:
            return jsonify({"error": "Unknown ecosystem"}), 404
        result = {}
        for role, bot in bots[eco_name].items():
            result[role] = bot.get_status()
        return jsonify(result)
    # No filter — return nested dict of all ecosystems
    result = {}
    for en, eco_bots in bots.items():
        result[en] = {}
        for role, bot in eco_bots.items():
            result[en][role] = bot.get_status()
    return jsonify(result)


@app.route("/api/bot/<ecosystem>/<role>/<action>", methods=["POST"])
def bot_action(ecosystem, role, action):
    if ecosystem not in bots:
        return jsonify({"error": "Unknown ecosystem"}), 404

    # Bulk actions: /api/bot/<ecosystem>/_all/start  or  stop
    if role == "_all":
        if action == "start":
            for b in bots[ecosystem].values():
                b.start()
            return jsonify({"ok": True, "msg": "All started"})
        elif action == "stop":
            for b in bots[ecosystem].values():
                b.stop()
            return jsonify({"ok": True, "msg": "All stopped"})
        return jsonify({"error": "Unknown bulk action"}), 400

    if role not in bots[ecosystem]:
        return jsonify({"error": "Unknown bot role"}), 404

    bot = bots[ecosystem][role]
    if action == "start":
        ok, msg = bot.start()
    elif action == "stop":
        ok, msg = bot.stop()
    elif action == "restart":
        ok, msg = bot.restart()
    elif action == "reload_character":
        ok, msg = bot.reload_character()
    else:
        return jsonify({"error": "Unknown action"}), 400
    return jsonify({"ok": ok, "msg": msg})


@app.route("/api/logs/<ecosystem>/<role>")
def api_logs(ecosystem, role):
    if ecosystem not in bots or role not in bots[ecosystem]:
        return jsonify({"error": "Unknown bot"}), 404
    lines = bots[ecosystem][role].get_log()
    return jsonify({"log": "\n".join(lines) if lines else "[No output yet]"})


@app.route("/api/logs/<ecosystem>/<role>/clear", methods=["POST"])
def api_clear_logs(ecosystem, role):
    if ecosystem not in bots or role not in bots[ecosystem]:
        return jsonify({"error": "Unknown bot"}), 404
    bots[ecosystem][role].clear_log()
    return jsonify({"ok": True})


# --- Discord Status (ecosystem-aware) ---

@app.route("/api/status/set", methods=["POST"])
def api_set_status():
    """Write a status file that the main bot watches to update Discord presence."""
    data = request.get_json()
    text = data.get("text", "")
    presence = data.get("presence", "dnd")
    eco_name = data.get("ecosystem", "lang")

    if eco_name not in ecosystems:
        return jsonify({"ok": False, "error": "Unknown ecosystem"}), 404

    eco = ecosystems[eco_name]
    main_bot = eco["bots"].get("main", {})
    if main_bot:
        status_path = os.path.join(eco["base_dir"], main_bot["dir"], ".status")
    else:
        first_bot = next(iter(eco["bots"].values()), {})
        status_path = os.path.join(eco["base_dir"], first_bot.get("dir", ""), ".status")

    try:
        with open(status_path, "w") as f:
            json.dump({"text": text, "presence": presence}, f)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


@app.route("/api/status/get_presence")
def api_get_status():
    """Read the current status file for an ecosystem's main bot."""
    eco_name = request.args.get("ecosystem", "lang")

    if eco_name not in ecosystems:
        return jsonify({"text": "", "presence": "dnd"})

    eco = ecosystems[eco_name]
    main_bot = eco["bots"].get("main", {})
    if main_bot:
        status_path = os.path.join(eco["base_dir"], main_bot["dir"], ".status")
    else:
        first_bot = next(iter(eco["bots"].values()), {})
        status_path = os.path.join(eco["base_dir"], first_bot.get("dir", ""), ".status")

    if os.path.exists(status_path):
        try:
            with open(status_path, "r") as f:
                return jsonify(json.load(f))
        except Exception:
            pass
    return jsonify({"text": "", "presence": "dnd"})


# --- Config Editor (ecosystem-aware) ---

@app.route("/api/config/<ecosystem>/<role>/<file_key>")
def api_config_get(ecosystem, role, file_key):
    if ecosystem not in bots or role not in bots[ecosystem]:
        return jsonify({"error": "Unknown bot"}), 404

    eco = ecosystems[ecosystem]
    bot_def = eco["bots"].get(role, {})
    bot_cwd = os.path.join(eco["base_dir"], bot_def.get("dir", ""))
    files_map = {fk: os.path.join(bot_cwd, rp) for fk, rp in bot_def.get("files", {}).items()}

    if file_key not in files_map:
        return jsonify({"error": "Unknown file"}), 404

    file_path = files_map[file_key]
    if not os.path.exists(file_path):
        return jsonify({"content": ""})
    with open(file_path, "r") as f:
        return jsonify({"content": f.read()})


@app.route("/api/config/<ecosystem>/<role>/<file_key>", methods=["POST"])
def api_config_save(ecosystem, role, file_key):
    if ecosystem not in bots or role not in bots[ecosystem]:
        return jsonify({"error": "Unknown bot"}), 404

    eco = ecosystems[ecosystem]
    bot_def = eco["bots"].get(role, {})
    bot_cwd = os.path.join(eco["base_dir"], bot_def.get("dir", ""))
    files_map = {fk: os.path.join(bot_cwd, rp) for fk, rp in bot_def.get("files", {}).items()}

    if file_key not in files_map:
        return jsonify({"error": "Unknown file"}), 404

    data = request.get_json()
    content = data.get("content", "")
    # Never write a blank file (2026-12-28: the editor showed character.xml empty; saving that would have wiped it)
    if not content.strip():
        return jsonify({"ok": False, "error": f"Not saved: the editor is blank, so {file_key} was left as it was."}), 400
    try:
        with open(files_map[file_key], "w") as f:
            f.write(content)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


# --- Claude Code Chat (global, CWD follows ecosystem) ---

CLAUDE_BIN = "/home/lang/.nvm/versions/node/v20.19.3/bin/claude"
claude_chat_proc = None


@app.route("/api/claude/chat", methods=["POST"])
def api_claude_chat():
    """Stream a Claude Code response via SSE."""
    global claude_chat_proc
    data = request.get_json()
    message = data.get("message", "").strip()
    session_id = data.get("session_id", "")
    eco_name = data.get("ecosystem", "lang")

    if not message:
        return jsonify({"error": "No message"}), 400

    # Use ecosystem's base_dir as working directory
    cwd = ecosystems[eco_name]["base_dir"] if eco_name in ecosystems else "/home/lang/Downloads/LangFinal"

    def generate():
        global claude_chat_proc
        cmd = [
            CLAUDE_BIN, "-p", message,
            "--output-format", "stream-json",
            "--verbose",
            "--allowedTools", "Edit",
            "--allowedTools", "Write",
            "--allowedTools", "Bash",
            "--allowedTools", "Read",
            "--allowedTools", "Glob",
            "--allowedTools", "Grep",
        ]
        if session_id:
            cmd.extend(["--resume", session_id])

        env = os.environ.copy()
        env.pop("CLAUDECODE", None)
        env["PYTHONUNBUFFERED"] = "1"

        try:
            claude_chat_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                cwd=cwd,
                env=env,
            )

            for raw_line in claude_chat_proc.stdout:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    msg_type = obj.get("type", "")

                    if msg_type == "system":
                        yield f"data: {json.dumps({'type': 'session', 'session_id': obj.get('session_id', '')})}\n\n"

                    elif msg_type == "assistant":
                        content_blocks = obj.get("message", {}).get("content", [])
                        for block in content_blocks:
                            if block.get("type") == "text" and block.get("text"):
                                yield f"data: {json.dumps({'type': 'text', 'text': block['text']})}\n\n"

                    elif msg_type == "result":
                        yield f"data: {json.dumps({'type': 'done', 'session_id': obj.get('session_id', ''), 'cost': obj.get('total_cost_usd', 0)})}\n\n"

                except json.JSONDecodeError:
                    pass

            claude_chat_proc.wait()

        except Exception as e:
            yield f"data: {json.dumps({'type': 'error', 'text': str(e)})}\n\n"
        finally:
            claude_chat_proc = None

    return Response(generate(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route("/api/claude/stop", methods=["POST"])
def api_claude_stop():
    """Kill the active Claude process."""
    global claude_chat_proc
    if claude_chat_proc and claude_chat_proc.poll() is None:
        try:
            claude_chat_proc.terminate()
            claude_chat_proc.wait(timeout=5)
        except Exception:
            claude_chat_proc.kill()
        claude_chat_proc = None
        return jsonify({"ok": True, "msg": "Stopped"})
    return jsonify({"ok": False, "msg": "No active process"})


@app.route("/api/claude/logs/<ecosystem>/<role>")
def api_claude_bot_logs(ecosystem, role):
    """Return recent logs for attaching to Claude chat messages."""
    if ecosystem not in bots or role not in bots[ecosystem]:
        return jsonify({"error": "Unknown bot"}), 404
    lines = bots[ecosystem][role].get_log()
    recent = lines[-50:] if len(lines) > 50 else lines
    return jsonify({"log": "\n".join(recent)})


# --- Shutdown ---

def cleanup(signum=None, frame=None):
    """Kill all bots on shutdown."""
    global claude_chat_proc
    print("\nShutting down all bots...")
    if claude_chat_proc and claude_chat_proc.poll() is None:
        claude_chat_proc.kill()
    for eco_name, eco_bots in bots.items():
        for role, bot in eco_bots.items():
            bot.stop()
    sys.exit(0)


# ============================================================================
#  🕸️  MEMORY GRAPH VIEWER  (2026-06-25)
#  Force-directed, Obsidian-style view of a bot's memory web. Lives on the
#  dashboard (next to the DB), so it reads LIVE data and is reachable through the
#  domain like everything else here — no Netlify, no cloud-DB-from-the-internet.
# ============================================================================
GRAPH_BOTS = {
    "lang":   "/home/lang/Downloads/LangFinal/Lang/.env",
    "salina": "/home/lang/Downloads/SalinaFinal/Salina/.env",
    "sydney": "/home/lang/Downloads/SydneyFinal/Sydney-main/.env",
}
# Palette matched to the ViiBR Music logo (Myra 2026-07-15): its gradient runs
# orange -> pink/magenta -> purple -> indigo on near-black. Node types are mapped
# along that same run so the graph reads as one family instead of a rainbow.
# event stays at the warm end (it's ~80% of nodes, so it sets the overall tone);
# knowledge is dark lavender per her explicit ask; the old green/red/blue outliers
# are gone. Background lives in _GRAPH_HTML (html,body) — keep the two in sync.
_NODE_COLORS = {
    "event": "#FF8551",        # vivid orange — the V. (#FFA987 first try read as pale pastel)
    "relationship": "#F2545B",  # warm red-orange
    "emotion": "#FF3D9A",       # pink/magenta — the "ii"
    "maintenance": "#C04AE8",   # magenta-purple — the B
    "knowledge": "#8B72C9",     # dark lavender (her ask)
    "entity": "#6C5CE7",        # indigo/blue-violet — the R
    "memory": "#8c7bff", "conversation": "#8c7bff",  # light periwinkle, already in-family
}

# Per-bot graph tuning. Defaults suit Lang/Salina; override per bot where a corpus's
# embedding distribution differs (e.g. Sydney's memory<->memory cosine runs high, so
# her knowledge->memory threshold is raised). person_max caps how many memories a single
# person-hub links to, so a high-frequency person can't re-merge every cluster into a blob.
# kw_etype names which memory_edges edge_type is the KEYWORD backbone for that bot
# (Lang/Salina: 'shares_topic' keyword + 'relates_to' semantic; Sydney: 'relates_to'
# keyword + 'similar_to' semantic). Used to style keyword vs semantic links correctly.
_GRAPH_TUNING_DEFAULT = {"k_to_mem": 3, "k_to_mem_sim": 0.45, "k_to_k": 3, "k_to_k_sim": 0.55,
                         "person_max": 18, "kw_to_mem": 3, "kw_df_max_ratio": 0.15,
                         "kw_etype": "shares_topic"}
_GRAPH_TUNING = {
    # Lang moved to jina-embeddings-v2-small-en on 2026-11-14. Its cosines sit in a
    # narrow high band, so the defaults below (tuned for MiniLM) kept 100% of pairs
    # and this layer linked everything to everything. These values are PERCENTILE
    # PORTS, not guesses: 0.45 kept 9.69% of knowledge-memory pairs under MiniLM and
    # 0.826 keeps the same share under jina; 0.55 kept 11.22% of knowledge-knowledge
    # pairs and 0.899 keeps the same share. Re-measure if the model changes again.
    "lang": {"k_to_mem_sim": 0.826, "k_to_k_sim": 0.899},
    "sydney": {"k_to_mem_sim": 0.55, "kw_etype": "relates_to"},  # higher cosine; relates_to is her keyword backbone
}

def _tuning(bot):
    t = dict(_GRAPH_TUNING_DEFAULT)
    t.update(_GRAPH_TUNING.get(bot, {}))
    return t

def _graph_db_config(bot):
    """Read a bot's memory-DB creds straight from its .env."""
    cfg = {"host": "localhost", "database": "lang_memories", "user": "root", "password": None, "port": 3306}
    env_path = GRAPH_BOTS.get(bot, GRAPH_BOTS["lang"])
    try:
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                for key, field in (("DB_HOST=", "host"), ("DB_NAME=", "database"),
                                   ("DB_USER=", "user"), ("DB_PASSWORD=", "password"), ("DB_PORT=", "port")):
                    if line.startswith(key):
                        val = line.split("=", 1)[1].strip()
                        cfg[field] = int(val) if (field == "port" and val) else val
    except Exception as e:
        print(f"[GRAPH] couldn't read {env_path}: {e}")
    return cfg

def _people_hubs(cfg, mem_rows, person_max=18):
    """Build PEOPLE hub-nodes for legibility.

    The real people Lang/Salina knows live in relationship_profiles (keyed by Discord
    *id*, never username — see CLAUDE.md). For each known person we anchor a single hub
    node and link it to every memory that person appears in. Attribution uses the
    reliable `user_<id>` speaker token in a memory's entities, plus a strict whole-word
    match on the person's (ascii) name — NOT the noisy entity word-bag. So Myra, Sherry,
    KiKi, etc. become visible anchors with their memories clustered around them, exactly
    how he actually associates a memory with a person.
    """
    people = {}
    try:
        conn = mysql.connector.connect(host=cfg["host"], database=cfg["database"], user=cfg["user"],
                                       password=cfg["password"], port=cfg["port"], charset="utf8mb4")
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT user_id, username, affinity_score FROM relationship_profiles")
        for r in cur.fetchall():
            uid = str(r["user_id"]).strip()
            if uid and uid != "0":
                people[uid] = {"name": (r.get("username") or uid), "affinity": r.get("affinity_score")}
        cur.close(); conn.close()
    except Exception as e:
        print(f"[GRAPH] no people hubs ({e})")
        return [], []

    if not people:
        return [], []

    # pre-compile a strict whole-word name matcher per person (ascii names only — unicode/
    # stylized handles mojibake and would mis-match; the user_<id> token covers those)
    name_pat = {}
    for uid, p in people.items():
        nm = str(p["name"]).lower().strip()
        if len(nm) >= 3 and nm.isascii():
            name_pat[uid] = re.compile(r"\b" + re.escape(nm) + r"\b")

    hub_mem = collections.defaultdict(list)
    for r in mem_rows:
        content = r.get("content")
        if isinstance(content, (bytes, bytearray)):
            content = content.decode("utf-8", "ignore")
        try:
            d = json.loads(content) if isinstance(content, str) else (content or {})
        except Exception:
            continue
        ents = d.get("entities") or []
        if isinstance(ents, list):
            toks = [(e if isinstance(e, str) else (e.get("name", "") if isinstance(e, dict) else "")) for e in ents]
        else:
            toks = []
        text = " ".join(toks).lower()
        if not text:
            continue
        imp = float(r.get("importance") or 0.5)
        for uid in people:
            if ("user_" + uid).lower() in text or (uid in name_pat and name_pat[uid].search(text)):
                hub_mem[uid].append((imp, r["id"]))

    nodes, links = [], []
    for uid, mems in hub_mem.items():
        if len(mems) < 2:               # a person needs ≥2 memories to be a meaningful hub
            continue
        total = len(mems)
        # cap to the person's strongest memories (by importance) so a high-frequency
        # person can't re-chain every cluster into one blob (their hub is then a small
        # anchor, not a 500-edge mega-hub). Reversible via the 👤 People toggle.
        mems.sort(key=lambda x: (x[0], x[1]), reverse=True)
        kept = mems[:person_max]
        p = people[uid]
        hub_id = "person:" + uid
        aff = p.get("affinity")
        shown = (f" (top {len(kept)} of {total})" if total > len(kept) else f" · {total} memories")
        nodes.append({
            "id": hub_id, "label": "👤 " + str(p["name"]),
            "title": f"👤 {p['name']}{shown}" + (f" · affinity {aff}" if aff is not None else ""),
            "node_type": "person", "color": "#FF2D95", "value": 6 + len(kept), "is_person": True})
        for _imp, mid in kept:
            links.append({"from": hub_id, "to": mid, "value": 0.6, "kind": "person"})
    return nodes, links


def _knowledge_layer(cfg, mem_emb, tuning):
    """KNOWLEDGE layer: Lang's distilled knowledge lives in a SEPARATE table
    (`knowledge_base`) from his episodic memory (`memory_nodes`). Both share the same
    embedding space, so we can semantically link them:

      • knowledge → memory : each knowledge entry's top-K nearest episodic memories —
        i.e. the experiences it was distilled from / that it relates to.
      • knowledge → knowledge : the knowledge web itself (top-K nearest knowledge).

    Returns (nodes, links). Nodes are flagged is_knowledge + hidden (toggle in the UI)
    so the default episodic view stays light; revealing them shows what Lang *learned*
    layered onto what he *experienced*. Returns ([],[]) if knowledge_base is absent.
    """
    import numpy as np
    K_TO_MEM = tuning["k_to_mem"]        # nearest episodic memories per knowledge entry
    K_TO_MEM_SIM = tuning["k_to_mem_sim"]
    K_TO_K = tuning["k_to_k"]            # nearest other knowledge entries
    K_TO_K_SIM = tuning["k_to_k_sim"]

    try:
        conn = mysql.connector.connect(host=cfg["host"], database=cfg["database"], user=cfg["user"],
                                       password=cfg["password"], port=cfg["port"], charset="utf8mb4")
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT id, title, content, category, importance, embedding FROM knowledge_base")
        krows = cur.fetchall()
        cur.close(); conn.close()
    except Exception as e:
        print(f"[GRAPH] no knowledge layer ({e})")
        return [], [], {"knowledge_total": 0, "knowledge_embedded": 0}

    # Vector width is READ OFF THE DATA, never assumed (2026-11-13). Lang moved to
    # jina-embeddings-v2-small-en (512-dim) because MiniLM's 256-token ceiling was
    # silently truncating a third of his memories; the other ecosystems are still on
    # MiniLM's 384. One dashboard serves all of them, so a hardcoded width would
    # quietly empty this layer for whichever bot disagreed with it. Take the most
    # common width among this bot's knowledge rows and require the memory vectors to
    # match it: cosine between two different models' spaces is meaningless anyway.
    _widths = {}
    for r in krows:
        _b = r.get("embedding")
        if _b and not len(_b) % 4:
            _w = len(_b) // 4
            _widths[_w] = _widths.get(_w, 0) + 1
    if not _widths:
        return [], [], {"knowledge_total": len(krows), "knowledge_embedded": 0}
    EMB_DIM = max(_widths, key=_widths.get)
    if len(_widths) > 1:
        print(f"[GRAPH] mixed embedding widths in knowledge_base {_widths} - using {EMB_DIM}, "
              f"the rest are from another model and cannot be compared")

    # build knowledge matrix
    kids, kvecs, knodes = [], [], []
    for r in krows:
        blob = r.get("embedding")
        if blob is None:
            continue
        try:
            v = np.frombuffer(blob, dtype=np.float32)
        except Exception:
            continue
        if v.shape[0] != EMB_DIM:
            continue
        kid = "kb:" + str(r["id"])
        title = (r.get("title") or "").strip()
        content = r.get("content")
        if isinstance(content, (bytes, bytearray)):
            content = content.decode("utf-8", "ignore")
        snippet = (str(content)[:300] if content else "")
        cat = (r.get("category") or "knowledge")
        label = (title[:44] + "…") if len(title) > 45 else (title or cat)
        kids.append(kid); kvecs.append(v)
        knodes.append({"id": kid, "label": "📚 " + label,
                       "title": f"[{cat}] {title}\n\n{snippet}",
                       "node_type": "knowledge", "color": _NODE_COLORS.get("knowledge", "#8B72C9"),
                       "value": 3 + 6 * float(r.get("importance") or 0.5), "is_knowledge": True})
    if not kids:
        return [], [], {"knowledge_total": len(krows), "knowledge_embedded": 0}
    K = np.vstack(kvecs).astype(np.float32)
    K /= (np.linalg.norm(K, axis=1, keepdims=True) + 1e-9)

    links = []
    # knowledge → episodic memory (what each piece of knowledge was distilled from)
    mids = [m for m, b in mem_emb.items() if b is not None]
    mvecs = []
    keep_mids = []
    for m in mids:
        try:
            v = np.frombuffer(mem_emb[m], dtype=np.float32)
        except Exception:
            continue
        if v.shape[0] == EMB_DIM:
            keep_mids.append(m); mvecs.append(v)
    if mvecs:
        M = np.vstack(mvecs).astype(np.float32)
        M /= (np.linalg.norm(M, axis=1, keepdims=True) + 1e-9)
        KM = K @ M.T                          # knowledge × memory cosine
        k = min(K_TO_MEM, KM.shape[1])
        for i in range(KM.shape[0]):
            nbr = np.argpartition(KM[i], -k)[-k:]
            for j in nbr:
                s = float(KM[i, j])
                if s >= K_TO_MEM_SIM:
                    links.append({"from": kids[i], "to": keep_mids[j], "value": round(s, 4), "kind": "knowledge"})

    # knowledge → knowledge (the knowledge web)
    KK = K @ K.T
    np.fill_diagonal(KK, -1.0)
    k = min(K_TO_K, KK.shape[0] - 1)
    if k >= 1:
        seen = set()
        for i in range(KK.shape[0]):
            nbr = np.argpartition(KK[i], -k)[-k:]
            for j in nbr:
                s = float(KK[i, j])
                if s >= K_TO_K_SIM:
                    a, b = (i, j) if i < j else (j, i)
                    if a != b and (a, b) not in seen:
                        seen.add((a, b))
                        links.append({"from": kids[a], "to": kids[b], "value": round(s, 4), "kind": "knowledge"})
    return knodes, links, {"knowledge_total": len(krows), "knowledge_embedded": len(kids)}


@app.route("/api/graph-data")
def graph_data():
    bot = request.args.get("bot", "lang")
    if bot not in GRAPH_BOTS:
        bot = "lang"
    cfg = _graph_db_config(bot)
    tuning = _tuning(bot)
    try:
        conn = mysql.connector.connect(host=cfg["host"], database=cfg["database"], user=cfg["user"],
                                       password=cfg["password"], port=cfg["port"], charset="utf8mb4")
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT id, content, node_type, importance, embedding FROM memory_nodes")
        rows = cur.fetchall()
        edges = []
        try:
            cur.execute("SELECT source_id, target_id, weight, edge_type FROM memory_edges")
            edges = cur.fetchall()
        except Exception:
            edges = []  # table may not exist for a bot yet
        cur.close(); conn.close()
    except Exception as e:
        return jsonify({"error": str(e), "nodes": [], "links": []})

    valid, nodes, mem_emb = set(), [], {}
    for r in rows:
        nid = r["id"]; valid.add(nid)
        content = r.get("content")
        if isinstance(content, (bytes, bytearray)):
            content = content.decode("utf-8", "ignore")
        summary = ""
        try:
            d = json.loads(content) if isinstance(content, str) else (content or {})
            # node types store their gist under different keys: event→summary,
            # emotion→message, creation→theme/summary/title. Try them all so the
            # detail panel never falls back to the bare id.
            summary = (d.get("summary") or d.get("message") or d.get("theme")
                       or d.get("title") or d.get("action") or d.get("content")
                       or d.get("text") or d.get("description") or d.get("name") or "").strip()
        except Exception:
            summary = (content[:200] if isinstance(content, str) else "")
        label = (summary[:40] + "…") if len(summary) > 41 else (summary or f"#{nid}")
        ntype = (r.get("node_type") or "memory").lower()
        nodes.append({"id": nid, "label": label, "title": (summary[:400] or label),
                      "node_type": ntype, "color": _NODE_COLORS.get(ntype, "#8c7bff"), "value": 1})
        mem_emb[nid] = r.get("embedding")  # for the knowledge cross-layer
    deg = collections.defaultdict(int)
    links = []
    kw_etype = tuning["kw_etype"]
    for e in edges:
        s, t = e["source_id"], e["target_id"]
        if s in valid and t in valid:
            etype = (e.get("edge_type") or "relates_to")
            links.append({"from": s, "to": t, "value": float(e.get("weight") or 0.5),
                          "etype": etype,
                          # 'chosen' = a link Lang made himself (lang_linked, Lang PR 53/41); the views
                          # always show these instead of letting them lose to stronger look-alikes
                          "mrole": ("keyword" if etype == kw_etype else "chosen" if etype == "lang_linked" else "semantic")})
            deg[s] += 1; deg[t] += 1
    by_id = {n["id"]: n for n in nodes}
    for nid, d in deg.items():
        by_id[nid]["value"] = 1 + d

    # people-as-hub-nodes: anchor each known person and link them to their memories
    # (each person capped to their strongest memories so a high-frequency person
    # doesn't re-merge every cluster into a blob)
    person_nodes, person_links = _people_hubs(cfg, rows, tuning["person_max"])
    person_links = [l for l in person_links if l["to"] in valid]
    nodes.extend(person_nodes)
    links.extend(person_links)

    # knowledge layer: his distilled knowledge_base linked to the episodic memories
    # it came from (hidden by default — toggle in the viewer)
    know_nodes, know_links, know_counts = [], [], {"knowledge_total": 0, "knowledge_embedded": 0}
    try:
        know_nodes, know_links, know_counts = _knowledge_layer(cfg, mem_emb, tuning)
        kn_ids = {n["id"] for n in know_nodes}
        know_links = [l for l in know_links if (l["to"] in valid or l["to"] in kn_ids)]
        nodes.extend(know_nodes)
        links.extend(know_links)
    except Exception as e:
        print(f"[GRAPH] knowledge layer skipped: {e}")

    mem_embedded = sum(1 for r in rows if r.get("embedding") is not None)
    return jsonify({"bot": bot, "nodes": nodes, "links": links,
                    "stats": {"nodes": len(nodes), "links": len(links), "connected": len(deg),
                              "memories": len(rows), "memories_embedded": mem_embedded,
                              "people": len(person_nodes),
                              "knowledge": len(know_nodes),
                              "knowledge_total": know_counts.get("knowledge_total", 0),
                              "knowledge_embedded": know_counts.get("knowledge_embedded", 0)}})

@app.route("/api/stream-data")
def stream_data():
    """Parse Lang's in-memory log for [STREAM] (outgoing messages) and
    [THINKING] (native Gemini reasoning) lines, return as structured JSON
    for the /lang-stream live viewer. User messages are intentionally
    omitted per Myra — this is Lang's side of the conversation, his
    thoughts and his replies, nothing else."""
    bot_name = request.args.get("bot", "lang")
    if bot_name not in bots or "main" not in bots[bot_name]:
        return jsonify({"error": "Unknown bot", "entries": []})
    lines = bots[bot_name]["main"].get_log()
    entries = []
    pending_thought = None  # buffer the most recent [THINKING] to pair with the next [STREAM]
    for raw in lines:
        line = raw.strip()
        # Strip the dashboard's timestamp prefix ("[YYYY-MM-DD HH:MM:SS] ") if present
        m = re.match(r'^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\]\s*(.*)$', line)
        if m:
            line = m.group(1)
        if line.startswith("[THINKING]"):
            # Format: [THINKING] (N tokens) <text>
            tm = re.match(r'^\[THINKING\]\s*\((\d+)\s*tokens\)\s*(.*)$', line, re.DOTALL)
            if tm:
                pending_thought = {"tokens": int(tm.group(1)), "text": tm.group(2)}
            else:
                pending_thought = {"tokens": 0, "text": line[len("[THINKING]"):].strip()}
        elif line.startswith("[STREAM]"):
            payload = line[len("[STREAM]"):].strip()
            try:
                entry = json.loads(payload)
                entry["thought"] = pending_thought   # may be None
                entries.append(entry)
            except Exception:
                pass
            pending_thought = None   # consumed (or discarded if STREAM failed to parse)
        elif line.startswith("[CRAFT]"):
            # Lyric-craft verdict. Unlike [THINKING] this attaches BACKWARD: the check is
            # fire-and-forget AFTER the message is sent, so it always lands after its own
            # [STREAM] line. Match on channel id to the most recent entry from that channel
            # so an interleaved send in another channel can't steal it. (2026-08-10)
            try:
                craft = json.loads(line[len("[CRAFT]"):].strip())
            except Exception:
                craft = None
            if craft:
                for prev in reversed(entries):
                    if str(prev.get("cid") or "") == str(craft.get("cid") or ""):
                        prev["craft"] = craft
                        break
    return jsonify({"bot": bot_name, "entries": entries[-200:],   # cap to last 200 for browser sanity
                    "count": len(entries)})



@app.route("/api/state-data")
def api_state_data():
    """State-evaluation timeline for the /lang-stream page (repurposed 2026-09-01 —
    Myra never used the convo/thought stream, and state events were getting lost in
    the console). Reads the bot's state_samples.jsonl directly: every evaluator
    verdict with its cause, plus 'injected' log lines from the live console."""
    bot_name = request.args.get("bot", "lang")
    if bot_name not in bots or "main" not in bots[bot_name]:
        return jsonify({"error": "Unknown bot", "entries": []})
    base = bots[bot_name]["main"].config.get("cwd", "")
    # 2026-09-02: time-bounded, not "last 600 lines". 600 lines reached back two weeks and
    # Myra was reading Aug-18 verdicts as today's. Default 72h; ?hours= up to 60 days.
    try:
        hours = max(1, min(int(request.args.get("hours", 72)), 24 * 60))
    except Exception:
        hours = 72
    cutoff = (datetime.now() - timedelta(hours=hours)).isoformat()
    entries = []
    try:
        path = os.path.join(base, "state_samples.jsonl")
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        for ln in lines:
            ln = ln.strip()
            if not ln:
                continue
            try:
                d = json.loads(ln)
            except Exception:
                continue
            if (d.get("ts") or "") < cutoff:
                continue
            entries.append({
                "ts": d.get("ts", ""), "ch": d.get("ch", ""), "uid": d.get("uid", ""),
                # "partial" is decided by the bot against its own STATE_EVAL_EVERY — the
                # dashboard must not hardcode a window size it doesn't own.
                "n": d.get("n"), "partial": bool(d.get("partial")),
                "applied": d.get("applied") or {}, "discarded": d.get("discarded"),
                "cause": (d.get("cause") or "")[:400], "state": d.get("state") or {},
            })
        entries = entries[-2000:]
    except Exception as e:
        return jsonify({"error": str(e), "entries": []})
    # live injections from the console deque (the 🌡️ lines only exist in LIVE mode)
    injections = []
    for raw in bots[bot_name]["main"].get_log():
        if "State injected for" in raw:
            injections.append(raw.strip()[-220:])
    # "today" from the SAME clock that stamps ts (bot + dashboard share this laptop).
    # The JS must not compute it: toISOString() is UTC, which is tomorrow every evening
    # after 17:00 PDT, so the TODAY marker silently vanished for ~7h a day.
    return jsonify({"entries": entries, "injections": injections[-40:],
                    "today": datetime.now().strftime("%Y-%m-%d")})

# 🌀 Wormhole — Myra talks to Lang from here without opening Discord. Lang (127.0.0.1:WEB_CHAT_PORT)
# posts her text into Discord under her name and answers there; this page mirrors that channel.
# Protected by the dashboard login (require_login) + a shared secret read from Lang's .env.
_LANG_ENV_PATH = "/home/lang/Downloads/LangFinal/Lang/.env"

def _wormhole_cfg():
    cfg = {"WEB_CHAT_SECRET": "", "WEB_CHAT_PORT": "8097"}
    try:
        with open(_LANG_ENV_PATH) as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                if k in cfg and v:
                    cfg[k] = v.split("#", 1)[0].strip()
    except Exception as e:
        print(f"[WORMHOLE] couldn't read Lang .env: {e}")
    return cfg

def _wormhole_call(path, payload=None, query=""):
    import urllib.request, urllib.error
    cfg = _wormhole_cfg()
    url = f"http://127.0.0.1:{cfg['WEB_CHAT_PORT']}{path}{query}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={"X-Web-Chat-Secret": cfg["WEB_CHAT_SECRET"],
                                                           "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return Response(r.read(), status=r.status, mimetype="application/json")
    except urllib.error.HTTPError as e:
        return Response(e.read(), status=e.code, mimetype="application/json")
    except Exception as e:
        return jsonify({"error": f"Lang isn't reachable ({type(e).__name__}) — is he running?"}), 502

@app.route("/wormhole")
def wormhole_page():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "wormhole.html")
    with open(path, encoding="utf-8") as f:
        return Response(f.read(), mimetype="text/html")

@app.route("/api/wormhole/messages")
def wormhole_messages():
    after = request.args.get("after", "")
    return _wormhole_call("/web_chat/messages", query=f"?after={after}" if after.isdigit() else "")

@app.route("/api/wormhole/send", methods=["POST"])
def wormhole_send():
    data = request.get_json(silent=True) or {}
    files = [{"name": str(f.get("name", "file.txt")), "data": str(f.get("data", ""))}
             for f in (data.get("files") or [])[:10] if isinstance(f, dict)]
    # Long text is fine: Lang turns anything over 2000 characters into message.txt, like Discord does.
    return _wormhole_call("/web_chat/send", payload={"text": str(data.get("text", ""))[:500000], "files": files})

@app.route("/lang-stream")
def lang_stream_page():
    return Response(_STREAM_HTML, mimetype="text/html")


_STREAM_HTML = """<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Lang — State Log</title>
<style>
  html,body{margin:0;background:#120a1f;color:#e6e6f0;font-family:system-ui,Segoe UI,sans-serif}
  #bar{position:sticky;top:0;background:#1a1130;padding:10px 16px;display:flex;gap:16px;align-items:center;flex-wrap:wrap;border-bottom:1px solid #2c2050}
  .dial{display:flex;flex-direction:column;min-width:110px}
  .dial .lbl{font-size:.68rem;color:#9a9ac0;letter-spacing:.5px}
  .dial .val{font-size:1.15rem;font-weight:600}
  .dial .band{height:5px;border-radius:3px;background:#2c2050;position:relative;margin-top:3px}
  .dial .band i{position:absolute;top:-2px;width:9px;height:9px;border-radius:50%;background:#FFD54A}
  .dial.ok .val{color:#4ade80}.dial.out .val{color:#FF8551}
  label{font-size:.8rem;color:#9a9ac0}
  #list{max-width:980px;margin:0 auto;padding:14px}
  .row{padding:9px 12px;margin:7px 0;background:#181026;border-left:3px solid #33d6d6;border-radius:0 6px 6px 0}
  .row.discard{border-left-color:#555;opacity:.55}
  .row.inject{border-left-color:#FFD54A;background:#221a10}
  .row.hold{border-left-color:#2c2050;opacity:.45}
  .meta{font-size:.72rem;color:#9a9ac0;display:flex;gap:12px;flex-wrap:wrap;margin-bottom:3px}
  .mv{font-weight:600;font-size:.8rem;padding:1px 7px;border-radius:9px;margin-right:5px}
  .mv.up{background:#3a1f1f;color:#ff9c7a}.mv.down{background:#173225;color:#7ae0a8}
  .cause{font-size:.88rem;color:#d8d8ea;line-height:1.45}
  #empty{text-align:center;color:#555;padding:60px}
  .day{margin:18px 0 6px;padding:4px 0;color:#FFD54A;font-size:.8rem;font-weight:600;letter-spacing:.6px;border-bottom:1px solid #2c2050}
  select{background:#1a1130;color:#e6e6f0;border:1px solid #2c2050;border-radius:4px;padding:2px 6px;font-size:.8rem}
</style></head><body>
<div id="bar">
  <b style="color:#FFD54A">🌡️ Lang — State Log</b>
  <div class="dial" id="d_stress"><span class="lbl">CHARGE (stress)</span><span class="val">—</span><div class="band"><i></i></div></div>
  <div class="dial" id="d_inhibition"><span class="lbl">GUARD (inhibition)</span><span class="val">—</span><div class="band"><i></i></div></div>
  <div class="dial" id="d_coherence"><span class="lbl">COHERENCE</span><span class="val">—</span><div class="band"><i></i></div></div>
  <label><input id="holds" type="checkbox"> show holds</label>
  <label><input id="discards" type="checkbox" checked> show discards</label>
  <label>range <select id="range"><option value="24">24 h</option><option value="72" selected>3 days</option><option value="168">7 days</option><option value="720">30 days</option></select></label>
  <span id="mode" style="font-size:.72rem;color:#9a9ac0"></span>
</div>
<div id="list"><div id="empty">loading…</div></div>
<script>
const BANDS={stress:[0.10,0.50],inhibition:[0.35,0.80],coherence:[0.80,0.95]};
function dial(id,v){const el=document.getElementById('d_'+id);if(v==null)return;
  const [lo,hi]=BANDS[id];el.className='dial '+((v>=lo&&v<=hi)?'ok':'out');
  el.querySelector('.val').textContent=v.toFixed(2);
  el.querySelector('.band i').style.left=Math.min(97,Math.max(0,v*100))+'%';}
function esc(t){return (t||'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));}
async function tick(){
  const showH=document.getElementById('holds').checked, showD=document.getElementById('discards').checked;
  const hours=document.getElementById('range').value;
  let data; try{ data=await (await fetch('/api/state-data?bot=lang&hours='+hours)).json(); }catch(e){ return; }
  const es=data.entries||[];
  if(es.length){ const st=es[es.length-1].state||{}; dial('stress',st.stress); dial('inhibition',st.inhibition); dial('coherence',st.coherence); }
  document.getElementById('mode').textContent=es.length+' evaluation(s) in range · '+(data.injections||[]).length+' live injection(s) in recent console';
  const rows=[];
  (data.injections||[]).slice().reverse().forEach(t=>rows.push(`<div class="row inject"><div class="meta">LIVE INJECTION</div><div class="cause">${esc(t)}</div></div>`));
  const DAYS=['Sun','Mon','Tue','Wed','Thu','Fri','Sat']; let lastDay=null;
  const today=data.today||'';
  es.slice().reverse().forEach(e=>{
    const ap=e.applied||{}, moved=Object.keys(ap).length>0;
    if(e.discarded && !showD) return;
    if(!moved && !e.discarded && !showH) return;
    const day=(e.ts||'').slice(0,10);
    if(day && day!==lastDay){ lastDay=day; const d=new Date(day+'T12:00:00');
      rows.push(`<div class="day">${day===today?'TODAY · ':''}${DAYS[d.getDay()]} ${day}</div>`); }
    const cls=e.discarded?'row discard':(moved?'row':'row hold');
    const badges=Object.entries(ap).map(([k,v])=>`<span class="mv ${v>0?'up':'down'}">${k} ${v>0?'+':''}${v}</span>`).join('')
      || (e.discarded?`<span class="mv" style="background:#333;color:#999">discarded: ${esc(e.discarded)}</span>`:'<span class="mv" style="background:#241d3a;color:#777">hold</span>');
    const n=e.partial?`<span>partial window (${e.n})</span>`:'';
    rows.push(`<div class="${cls}"><div class="meta"><span>${esc((e.ts||'').replace('T',' ').slice(11,16))}</span><span>ch ${esc(e.ch)}</span>${n}</div>${badges}${e.cause?`<div class="cause">${esc(e.cause)}</div>`:''}</div>`);
  });
  document.getElementById('list').innerHTML=rows.join('')||'<div id="empty">nothing in this range</div>';
}
document.getElementById('holds').onchange=tick; document.getElementById('discards').onchange=tick; document.getElementById('range').onchange=tick;
tick(); setInterval(tick,15000);
</script></body></html>"""


@app.route("/graph")
def graph_page():
    # 2026-09-11: served from static/graph.html, read fresh on every request, instead of the
    # old inline page string. The page grew into an Obsidian-style viewer (force sliders,
    # colour groups, per-type colours) too big to keep inside a Python literal, and every
    # tweak to an inline string needed a dashboard restart — which also logs Myra out,
    # because app.secret_key is os.urandom(24). Graph edits now go live on page reload.
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "graph.html")
    with open(path, encoding="utf-8") as f:
        return Response(f.read(), mimetype="text/html")


# ============================================================================
#  LIVE PUSH for the memory core (2026-11-14, Myra: "MAKE IT REAL TIME")
#  The public page used to learn about a reply only by re-reading static/live_<bot>.json, which cron rewrote
#  every 15 s, so events played 35-90 s late. Now one watcher thread per bot checks three cheap "did anything
#  change" numbers once a second (newest reply row, newest recall, newest memory) while someone is watching,
#  rebuilds live_<bot>.json the moment one moves, and pings every open page over Server-Sent Events. The ping
#  carries no data at all: the page then fetches the same censored static file as before, so the public view
#  still never sees memory text, names or ids. Cron keeps rebuilding the file as a fallback.
#  Idle cost: no queries while nobody has the page open.
# ============================================================================
import queue as _queue
import graph_live as _gl

_live_subs = {b: set() for b in _gl.BOTS}
LIVE_PUSH_MAX = 50   # open push connections across all bots; past this, pages poll every 15 s instead
_live_lock = threading.Lock()


def _live_watch(bot):
    cfg, db, last = _gl.BOTS[bot], None, None
    while True:
        try:
            with _live_lock:
                watching = bool(_live_subs[bot])
            if not watching:
                if db is not None:
                    db.close(); db = None
                time.sleep(2); continue
            if db is None:
                env = _gl.dotenv_values(cfg['env'])
                db = mysql.connector.connect(host=env.get('DB_HOST', 'localhost'), user=env.get('DB_USER', 'root'),
                                             password=env.get('DB_PASSWORD', ''), database=env.get('DB_NAME', cfg['db']),
                                             port=int(env.get('DB_PORT', 3306)), autocommit=True)   # autocommit: see new rows
            cur = db.cursor()
            cur.execute("SELECT (SELECT MAX(id) FROM active_conversations), "
                        "(SELECT MAX(last_accessed) FROM memory_nodes), (SELECT MAX(created_at) FROM memory_nodes)")
            sig = tuple(str(v) for v in cur.fetchone()); cur.close()
            try:   # his activity file too (web, Moltbook, P2PCLAW, ... Myra 2026-11-18): a new line pushes like a reply
                sig += (str(os.path.getmtime(cfg['activity'])) if cfg.get('activity') else '',)
            except OSError:
                sig += ('',)
            if sig != last:
                if last is not None:
                    _gl.build_live(bot)
                    with _live_lock:
                        for q in list(_live_subs[bot]):
                            q.put_nowait(1)
                last = sig
            time.sleep(1)
        except Exception as e:
            print(f"[LIVE PUSH] {bot}: {type(e).__name__}: {e}")
            try:
                if db is not None: db.close()
            except Exception:
                pass
            db = None
            time.sleep(10)


for _b in _gl.BOTS:
    threading.Thread(target=_live_watch, args=(_b,), daemon=True, name=f"live-push-{_b}").start()


@app.route("/live/stream/<bot>")
def live_stream(bot):
    if bot not in _live_subs:
        return Response("unknown bot", status=404)
    # Each open page holds one dashboard thread, and the dashboard also runs the bots: cap it (Myra 2026-11-14:
    # "cap it to 50"). 204 tells EventSource to stop retrying; that page falls back to its 15 s polling.
    with _live_lock:
        if sum(len(v) for v in _live_subs.values()) >= LIVE_PUSH_MAX:
            return Response(status=204)
    q = _queue.Queue()

    def gen():
        with _live_lock:
            _live_subs[bot].add(q)
        try:
            yield "retry: 3000\n\n"
            while True:
                try:
                    q.get(timeout=15)
                    while not q.empty():   # several changes at once: one ping
                        q.get_nowait()
                    yield "data: 1\n\n"
                except _queue.Empty:
                    yield ": keepalive\n\n"   # keeps Cloudflare from closing an idle stream
        finally:
            with _live_lock:
                _live_subs[bot].discard(q)

    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


signal.signal(signal.SIGINT, cleanup)
signal.signal(signal.SIGTERM, cleanup)


if __name__ == "__main__":
    # Try to adopt already-running bot processes first
    print("Checking for existing bot processes...")
    for eco_name, eco_bots in bots.items():
        for role, bot in eco_bots.items():
            if bot.adopt_existing():
                print(f"  [{ecosystems[eco_name]['label']}] {bot.config['label']}: Adopted (pid {bot.pid})")

    # Auto-start any bots that weren't adopted, EXCEPT those opted out via
    # "autostart": false in ecosystems.json — see build_bot_configs.
    print("Starting remaining bots...")
    for eco_name, eco_bots in bots.items():
        for role, bot in eco_bots.items():
            if bot.status == "running":
                continue
            if not bot.config.get("autostart", True):
                print(f"  [{ecosystems[eco_name]['label']}] {bot.config['label']}: "
                      f"SKIPPED — autostart:false (stopped on purpose; start it from the dashboard if wanted)")
                continue
            ok, msg = bot.start()
            print(f"  [{ecosystems[eco_name]['label']}] {bot.config['label']}: {msg}")

    print(f"\nDashboard running at http://0.0.0.0:8080")
    print(f"Access from Windows: http://192.168.1.165:8080\n")
    app.run(host="0.0.0.0", port=8080, debug=False, use_reloader=False)
