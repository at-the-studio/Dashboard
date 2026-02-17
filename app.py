import json
import os
import subprocess
from flask import Flask, jsonify, request, render_template

app = Flask(__name__)

BASE_DIR = "/home/lang/Downloads/LangFinal"
PM2 = "/home/lang/.nvm/versions/node/v20.19.3/bin/pm2"

BOTS = {
    "lang-bot": {
        "label": "Lang",
        "env": os.path.join(BASE_DIR, "Lang/.env"),
        "log_out": os.path.join(BASE_DIR, "Lang/logs/lang-out.log"),
        "log_err": os.path.join(BASE_DIR, "Lang/logs/lang-error.log"),
    },
    "gardener-bot": {
        "label": "Gardener",
        "env": os.path.join(BASE_DIR, "Gardener-Enhanced/.env"),
        "log_out": os.path.join(BASE_DIR, "Gardener-Enhanced/logs/gardener-out.log"),
        "log_err": os.path.join(BASE_DIR, "Gardener-Enhanced/logs/gardener-error.log"),
    },
    "groundskeeper": {
        "label": "Groundskeeper",
        "env": os.path.join(BASE_DIR, "Groundskeeper/.env"),
        "log_out": os.path.join(BASE_DIR, "Groundskeeper/logs/knowledge-out.log"),
        "log_err": os.path.join(BASE_DIR, "Groundskeeper/logs/knowledge-error.log"),
    },
}

SENSITIVE_KEYS = {"TOKEN", "PASSWORD", "API_KEY", "SECRET", "PASS"}

def mask_env_value(key, value):
    if any(s in key.upper() for s in SENSITIVE_KEYS):
        if len(value) > 8:
            return value[:4] + "..." + value[-4:]
    return value

def run_pm2(args):
    try:
        result = subprocess.run(
            [PM2] + args,
            capture_output=True, text=True, timeout=10
        )
        return result.returncode == 0, result.stdout, result.stderr
    except Exception as e:
        return False, "", str(e)

def get_pm2_status():
    ok, stdout, _ = run_pm2(["jlist"])
    if not ok or not stdout.strip():
        return {}
    try:
        processes = json.loads(stdout)
        status = {}
        for p in processes:
            name = p.get("name")
            status[name] = {
                "status": p.get("pm2_env", {}).get("status", "unknown"),
                "uptime": p.get("pm2_env", {}).get("pm_uptime"),
                "restarts": p.get("pm2_env", {}).get("restart_time", 0),
                "memory": p.get("monit", {}).get("memory", 0),
                "cpu": p.get("monit", {}).get("cpu", 0),
                "pid": p.get("pid"),
            }
        return status
    except Exception:
        return {}

def tail_file(path, lines=150):
    if not os.path.exists(path):
        return f"[Log file not found: {path}]"
    try:
        result = subprocess.run(
            ["tail", "-n", str(lines), path],
            capture_output=True, text=True, timeout=5
        )
        return result.stdout or "[Empty log]"
    except Exception as e:
        return f"[Error reading log: {e}]"

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/api/status")
def api_status():
    pm2 = get_pm2_status()
    result = {}
    for bot_id, info in BOTS.items():
        pm2_info = pm2.get(bot_id, {})
        status = pm2_info.get("status", "stopped")
        mem_bytes = pm2_info.get("memory", 0)
        mem_mb = round(mem_bytes / 1024 / 1024, 1) if mem_bytes else 0
        result[bot_id] = {
            "label": info["label"],
            "status": status,
            "online": status == "online",
            "restarts": pm2_info.get("restarts", 0),
            "memory_mb": mem_mb,
            "cpu": pm2_info.get("cpu", 0),
            "pid": pm2_info.get("pid"),
        }
    return jsonify(result)

@app.route("/api/bot/<name>/<action>", methods=["POST"])
def bot_action(name, action):
    if name not in BOTS:
        return jsonify({"error": "Unknown bot"}), 404
    if action not in ("start", "stop", "restart"):
        return jsonify({"error": "Unknown action"}), 400
    ok, stdout, stderr = run_pm2([action, name])
    return jsonify({"ok": ok, "out": stdout, "err": stderr})

@app.route("/api/logs/<name>")
def api_logs(name):
    if name not in BOTS:
        return jsonify({"error": "Unknown bot"}), 404
    log_type = request.args.get("type", "out")
    path = BOTS[name]["log_out"] if log_type == "out" else BOTS[name]["log_err"]
    return jsonify({"log": tail_file(path)})

@app.route("/api/config/<name>")
def api_config_get(name):
    if name not in BOTS:
        return jsonify({"error": "Unknown bot"}), 404
    env_path = BOTS[name]["env"]
    if not os.path.exists(env_path):
        return jsonify({"content": "", "masked": {}})
    with open(env_path, "r") as f:
        raw = f.read()
    # Build masked preview
    masked = {}
    for line in raw.splitlines():
        if "=" in line and not line.startswith("#"):
            k, _, v = line.partition("=")
            masked[k.strip()] = mask_env_value(k.strip(), v.strip())
    return jsonify({"content": raw, "masked": masked})

@app.route("/api/config/<name>", methods=["POST"])
def api_config_save(name):
    if name not in BOTS:
        return jsonify({"error": "Unknown bot"}), 404
    data = request.get_json()
    content = data.get("content", "")
    env_path = BOTS[name]["env"]
    try:
        with open(env_path, "w") as f:
            f.write(content)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080, debug=False)
