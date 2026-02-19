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
BASE_DIR = "/home/lang/Downloads/LangFinal"
PYTHON = sys.executable  # Same Python running this script
MAX_LOG_LINES = 500

# Bot configurations
BOT_CONFIGS = {
    "lang": {
        "label": "Lang",
        "script": "app.py",
        "cwd": os.path.join(BASE_DIR, "Lang"),
        "files": {
            ".env": os.path.join(BASE_DIR, "Lang/.env"),
            "character.xml": os.path.join(BASE_DIR, "Lang/character.xml"),
        },
    },
    "gardener": {
        "label": "Gardener",
        "script": "gardener_app.py",
        "cwd": os.path.join(BASE_DIR, "Gardener-Enhanced"),
        "files": {
            ".env": os.path.join(BASE_DIR, "Gardener-Enhanced/.env"),
        },
    },
    "groundskeeper": {
        "label": "Groundskeeper",
        "script": "groundskeeper.py",
        "cwd": os.path.join(BASE_DIR, "Groundskeeper"),
        "files": {
            ".env": os.path.join(BASE_DIR, "Groundskeeper/.env"),
        },
    },
}


class BotProcess:
    """Manages a single bot as a subprocess."""

    def __init__(self, name, config):
        self.name = name
        self.config = config
        self.process = None
        self.pid = None
        self.status = "stopped"  # stopped, starting, running, error
        self.start_time = None
        self.log = collections.deque(maxlen=MAX_LOG_LINES)
        self.lock = threading.Lock()

    def start(self):
        with self.lock:
            if self.process and self.process.poll() is None:
                return False, "Already running"

            self.log.clear()
            self.status = "starting"
            self.start_time = time.time()
            self._append_log("[SYSTEM] Starting bot...")

            try:
                env = os.environ.copy()
                env["PYTHONUNBUFFERED"] = "1"
                env["PYTHONIOENCODING"] = "utf-8"

                self.process = subprocess.Popen(
                    [PYTHON, "-u", self.config["script"]],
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

                # Start reader threads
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

                # Monitor thread to detect exit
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
                    # Kill entire process tree
                    try:
                        parent = psutil.Process(self.pid)
                        children = parent.children(recursive=True)
                        for child in children:
                            child.kill()
                        parent.kill()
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
        self.stop()
        time.sleep(1)
        return self.start()

    def get_status(self):
        # Check if process died unexpectedly
        if self.process and self.process.poll() is not None:
            if self.status == "running" or self.status == "starting":
                self.status = "error"
                self._append_log(f"[SYSTEM] Bot exited with code {self.process.returncode}")
                self.process = None
                self.pid = None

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

                # Detect running state from log output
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


# Initialize bot managers
bots = {}
for name, config in BOT_CONFIGS.items():
    bots[name] = BotProcess(name, config)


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


# --- Flask routes ---

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/status")
def api_status():
    result = {}
    for name, bot in bots.items():
        result[name] = bot.get_status()
    return jsonify(result)


@app.route("/api/bot/<name>/<action>", methods=["POST"])
def bot_action(name, action):
    if name not in bots:
        return jsonify({"error": "Unknown bot"}), 404
    if action == "start":
        ok, msg = bots[name].start()
    elif action == "stop":
        ok, msg = bots[name].stop()
    elif action == "restart":
        ok, msg = bots[name].restart()
    elif action == "start-all":
        for b in bots.values():
            b.start()
        return jsonify({"ok": True, "msg": "All started"})
    elif action == "stop-all":
        for b in bots.values():
            b.stop()
        return jsonify({"ok": True, "msg": "All stopped"})
    else:
        return jsonify({"error": "Unknown action"}), 400
    return jsonify({"ok": ok, "msg": msg})


@app.route("/api/logs/<name>")
def api_logs(name):
    if name not in bots:
        return jsonify({"error": "Unknown bot"}), 404
    lines = bots[name].get_log()
    return jsonify({"log": "\n".join(lines) if lines else "[No output yet]"})


@app.route("/api/logs/<name>/clear", methods=["POST"])
def api_clear_logs(name):
    if name not in bots:
        return jsonify({"error": "Unknown bot"}), 404
    bots[name].clear_log()
    return jsonify({"ok": True})



@app.route("/api/status/set", methods=["POST"])
def api_set_status():
    """Write a status file that Lang watches to update Discord presence."""
    import json as _json
    data = request.get_json()
    text = data.get("text", "")
    presence = data.get("presence", "dnd")  # online, idle, dnd
    status_path = os.path.join(BASE_DIR, "Lang", ".status")
    try:
        with open(status_path, "w") as f:
            _json.dump({"text": text, "presence": presence}, f)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


@app.route("/api/status/get_presence")
def api_get_status():
    """Read the current status file."""
    import json as _json
    status_path = os.path.join(BASE_DIR, "Lang", ".status")
    if os.path.exists(status_path):
        with open(status_path, "r") as f:
            return jsonify(_json.load(f))
    return jsonify({"text": "", "presence": "dnd"})


@app.route("/api/config/<name>/<file_key>")
def api_config_get(name, file_key):
    if name not in bots:
        return jsonify({"error": "Unknown bot"}), 404
    files = BOT_CONFIGS[name].get("files", {})
    if file_key not in files:
        return jsonify({"error": "Unknown file"}), 404
    file_path = files[file_key]
    if not os.path.exists(file_path):
        return jsonify({"content": ""})
    with open(file_path, "r") as f:
        raw = f.read()
    return jsonify({"content": raw})


@app.route("/api/config/<name>/<file_key>", methods=["POST"])
def api_config_save(name, file_key):
    if name not in bots:
        return jsonify({"error": "Unknown bot"}), 404
    files = BOT_CONFIGS[name].get("files", {})
    if file_key not in files:
        return jsonify({"error": "Unknown file"}), 404
    data = request.get_json()
    content = data.get("content", "")
    file_path = files[file_key]
    try:
        with open(file_path, "w") as f:
            f.write(content)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


# --- Claude Code Chat ---

CLAUDE_BIN = "/home/lang/.nvm/versions/node/v20.19.3/bin/claude"
claude_chat_proc = None  # Track active Claude process for cancellation


@app.route("/api/claude/chat", methods=["POST"])
def api_claude_chat():
    """Stream a Claude Code response via SSE."""
    global claude_chat_proc
    data = request.get_json()
    message = data.get("message", "").strip()
    session_id = data.get("session_id", "")

    if not message:
        return jsonify({"error": "No message"}), 400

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
        env.pop("CLAUDECODE", None)  # Prevent nested session error
        env["PYTHONUNBUFFERED"] = "1"

        try:
            claude_chat_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                cwd=BASE_DIR,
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
                        # Send session_id to frontend
                        yield f"data: {json.dumps({'type': 'session', 'session_id': obj.get('session_id', '')})}\n\n"

                    elif msg_type == "assistant":
                        # Extract text content from the message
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


@app.route("/api/claude/logs/<name>")
def api_claude_bot_logs(name):
    """Return recent logs for attaching to Claude chat messages."""
    if name not in bots:
        return jsonify({"error": "Unknown bot"}), 404
    lines = bots[name].get_log()
    # Return last 50 lines for context
    recent = lines[-50:] if len(lines) > 50 else lines
    return jsonify({"log": "\n".join(recent)})


def cleanup(signum=None, frame=None):
    """Kill all bots on shutdown."""
    global claude_chat_proc
    print("\nShutting down all bots...")
    if claude_chat_proc and claude_chat_proc.poll() is None:
        claude_chat_proc.kill()
    for name, bot in bots.items():
        bot.stop()
    sys.exit(0)


signal.signal(signal.SIGINT, cleanup)
signal.signal(signal.SIGTERM, cleanup)


if __name__ == "__main__":
    # Auto-start all bots on launch
    print("Starting all bots...")
    for name, bot in bots.items():
        ok, msg = bot.start()
        print(f"  {bot.config['label']}: {msg}")

    print(f"\nDashboard running at http://0.0.0.0:8080")
    print(f"Access from Windows: http://192.168.1.165:8080\n")
    app.run(host="0.0.0.0", port=8080, debug=False, use_reloader=False)
