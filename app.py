import os
import sys
import time
import signal
import subprocess
import threading
import collections
import psutil
import json
from flask import Flask, jsonify, request, render_template, Response, session, redirect

app = Flask(__name__)
app.secret_key = os.urandom(24)

DASHBOARD_PASSWORD = "lilfarty2025"
DASHBOARD_DIR = os.path.dirname(os.path.abspath(__file__))
ECOSYSTEMS_FILE = os.path.join(DASHBOARD_DIR, "ecosystems.json")
PYTHON = sys.executable  # Same Python running this script
MAX_LOG_LINES = 500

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
        configs[role] = {
            "label": bot_def["label"],
            "script": bot_def["script"],
            "cwd": bot_cwd,
            "files": files,
            "python": eco_python,
            # Only bots that register a SIGUSR1 handler (the persona "main" bots —
            # Lang/Salina/Sydney) can be hot-reloaded. Gardener/Groundskeeper do NOT,
            # and SIGUSR1's OS default is to TERMINATE — so the Reload button must be
            # gated on this or it kills them. Overridable per-bot in the ecosystem JSON. (audit #2)
            "supports_reload": bot_def.get("supports_reload", role == "main"),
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

                self.process = subprocess.Popen(
                    [self.config.get("python", PYTHON), "-u", self.config["script"]],
                    cwd=self.config["cwd"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    stdin=subprocess.DEVNULL,
                    env=env,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                self.pid = self.process.pid

                threading.Thread(
                    target=self._read_stream,
                    args=(self.process.stdout, "stdout"),
                    daemon=True,
                ).start()
                threading.Thread(
                    target=self._read_stream,
                    args=(self.process.stderr, "stderr"),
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
            if self.status == "running" or self.status == "starting":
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
        return list(self.log)

    def clear_log(self):
        self.log.clear()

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
    if request.endpoint in ("login", "static"):
        return
    if not session.get("authenticated"):
        return redirect("/login")


@app.route("/login", methods=["GET", "POST"])
def login():
    error = ""
    if request.method == "POST":
        if request.form.get("password") == DASHBOARD_PASSWORD:
            session["authenticated"] = True
            return redirect("/")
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


signal.signal(signal.SIGINT, cleanup)
signal.signal(signal.SIGTERM, cleanup)


if __name__ == "__main__":
    # Try to adopt already-running bot processes first
    print("Checking for existing bot processes...")
    for eco_name, eco_bots in bots.items():
        for role, bot in eco_bots.items():
            if bot.adopt_existing():
                print(f"  [{ecosystems[eco_name]['label']}] {bot.config['label']}: Adopted (pid {bot.pid})")

    # Auto-start any bots that weren't adopted
    print("Starting remaining bots...")
    for eco_name, eco_bots in bots.items():
        for role, bot in eco_bots.items():
            if bot.status == "running":
                continue
            ok, msg = bot.start()
            print(f"  [{ecosystems[eco_name]['label']}] {bot.config['label']}: {msg}")

    print(f"\nDashboard running at http://0.0.0.0:8080")
    print(f"Access from Windows: http://192.168.1.165:8080\n")
    app.run(host="0.0.0.0", port=8080, debug=False, use_reloader=False)
