"""Linger companion launcher.

Linger (https://github.com/simplexai-labs/linger) — отдельное приложение на
React + Go + Node + PostgreSQL. Встроить его внутрь Python-харнеса нельзя,
поэтому LocalHarness выступает лаунчером: клонирует репозиторий, ставит
зависимости, поднимает и останавливает dev-стек, проверяет health-порты и
показывает, какой локальный OpenAI-совместимый endpoint выбрать в настройках
моделей Linger.

Модуль намеренно не импортирует Node/Go-код и ничего не запускает при импорте.
"""
from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import webbrowser

from . import config as config_mod

REPO_URL = "https://github.com/simplexai-labs/linger.git"
BRANCH = "main"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

_LOCK = threading.RLock()
_JOB = {
    "action": "",
    "status": "idle",          # idle | running | ok | error
    "message": "",
    "step": "",
    "started": 0.0,
    "finished": 0.0,
    "log": "",
}
_PROC = None
_TOOLS_CACHE = {"at": 0.0, "val": None}


def _settings(cfg):
    raw = (cfg or {}).get("linger") or {}
    if not isinstance(raw, dict):
        raw = {}
    default_dir = os.path.join(config_mod.data_dir(), "linger")
    out = {
        "dir": str(raw.get("dir") or "").strip() or default_dir,
        "web_port": config_mod.as_int(raw.get("web_port"), 3000, 1024, 65535),
        "autostart": bool(raw.get("autostart", False)),
        "node_major": config_mod.as_int(raw.get("node_major"), 26, 18, 40),
    }
    return out


def repo_dir(cfg):
    return _settings(cfg)["dir"]


def _which(name):
    return shutil.which(name) or ""


def _cmdline(name, *args, cwd=None, timeout=4.0):
    exe = _which(name)
    if not exe:
        return None
    try:
        p = subprocess.run(
            [exe, *args], cwd=cwd, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, creationflags=NO_WINDOW,
        )
        return (p.stdout or p.stderr or "").strip()
    except Exception:
        return None


def _node_major():
    out = _cmdline("node", "-v", timeout=4.0)
    m = re.search(r"v?(\d+)", out or "")
    return int(m.group(1)) if m else 0


def tools_snapshot(force=False):
    now = time.time()
    with _LOCK:
        if not force and _TOOLS_CACHE["val"] is not None and now - _TOOLS_CACHE["at"] < 20.0:
            return dict(_TOOLS_CACHE["val"])
    val = {
        "git": _which("git"),
        "node": _which("node"),
        "pnpm": _which("pnpm"),
        "go": _which("go"),
        "docker": _which("docker"),
        "psql": _which("psql"),
        "node_major": _node_major() if _which("node") else 0,
    }
    with _LOCK:
        _TOOLS_CACHE.update({"at": now, "val": dict(val)})
    return val


def _port_open(host, port, timeout=0.35):
    if not port:
        return False
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _http_ok(url, timeout=1.0):
    try:
        import urllib.request
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= int(resp.status) < 500
    except Exception:
        return False


def _read_env(db_dir):
    path = os.path.join(db_dir, ".env")
    data = {}
    if not os.path.isfile(path):
        return data
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                data[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return data


def _database_target(db_dir):
    url = os.environ.get("TEAMHUB_DATABASE_URL") or _read_env(db_dir).get("TEAMHUB_DATABASE_URL") or ""
    if not url:
        return {"host": "127.0.0.1", "port": 5432, "source": "default"}
    try:
        parsed = urllib.parse.urlparse(url)
        return {
            "host": parsed.hostname or "127.0.0.1",
            "port": int(parsed.port or 5432),
            "source": "env" if os.environ.get("TEAMHUB_DATABASE_URL") else ".env",
        }
    except Exception:
        return {"host": "127.0.0.1", "port": 5432, "source": "unparsed"}


def _git_state(db_dir):
    if not os.path.isdir(os.path.join(db_dir, ".git")):
        return {"is_repo": False, "branch": "", "commit": ""}
    branch = _cmdline("git", "-C", db_dir, "rev-parse", "--abbrev-ref", "HEAD", timeout=3.0) or ""
    commit = _cmdline("git", "-C", db_dir, "rev-parse", "--short", "HEAD", timeout=3.0) or ""
    return {"is_repo": True, "branch": branch.strip(), "commit": commit.strip()}


def _tail(path, lines=60):
    if not path or not os.path.isfile(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            rows = fh.readlines()
        return "".join(rows[-max(1, int(lines)):])
    except OSError:
        return ""


def _job_snapshot():
    with _LOCK:
        job = dict(_JOB)
    if job.get("log"):
        job["log_tail"] = _tail(job["log"], 80)
    return job


def log_path():
    jobs = os.path.join(config_mod.data_dir(), "jobs")
    os.makedirs(jobs, exist_ok=True)
    return os.path.join(jobs, "linger.log")


def _log(line):
    try:
        with open(log_path(), "a", encoding="utf-8", errors="replace") as fh:
            fh.write("%s %s\n" % (time.strftime("%H:%M:%S"), line))
    except OSError:
        pass


def _job_update(**kw):
    with _LOCK:
        _JOB.update(kw)


def status(cfg):
    db_dir = repo_dir(cfg)
    settings = _settings(cfg)
    tools = tools_snapshot()
    git = _git_state(db_dir)
    env_file = os.path.join(db_dir, ".env")
    env_sample = os.path.join(db_dir, ".env.example")
    node_modules = os.path.join(db_dir, "node_modules")
    db = _database_target(db_dir)
    services = {
        "web": _port_open("127.0.0.1", settings["web_port"]),
        "teamhub": _port_open("127.0.0.1", 8080),
        "node_services": _port_open("127.0.0.1", 4319),
        "document": _port_open("127.0.0.1", 4321),
        "postgres": _port_open(db["host"], db["port"]),
    }
    with _LOCK:
        proc_pid = _PROC.pid if (_PROC is not None and _PROC.poll() is None) else None
    missing = []
    if not tools["git"]:
        missing.append("git")
    if not tools["node"]:
        missing.append("Node.js")
    elif tools["node_major"] and tools["node_major"] < settings["node_major"]:
        missing.append("Node.js >= %d (сейчас %d)" % (settings["node_major"], tools["node_major"]))
    if not tools["pnpm"]:
        missing.append("pnpm")
    if not git["is_repo"]:
        missing.append("репозиторий Linger не склонирован")
    if git["is_repo"] and not os.path.isdir(node_modules):
        missing.append("зависимости Node (pnpm install)")
    if not services["postgres"]:
        missing.append("PostgreSQL на %s:%d" % (db["host"], db["port"]))
    provider = (cfg or {}).get("provider") or ""
    prov = ((cfg or {}).get("providers") or {}).get(provider) or {}
    model_hint = {
        "provider": provider,
        "label": prov.get("label") or provider,
        "base_url": prov.get("base_url") or "",
        "api_key": prov.get("api_key") or "",
        "model": (cfg or {}).get("model") or "",
    }
    return {
        "ok": True,
        "url": "http://127.0.0.1:%d/" % settings["web_port"],
        "dir": db_dir,
        "exists": os.path.isdir(db_dir),
        "git": git,
        "tools": tools,
        "env_file": os.path.isfile(env_file),
        "env_sample": os.path.isfile(env_sample),
        "node_modules": os.path.isdir(node_modules),
        "services": services,
        "running": bool(proc_pid or services["web"]),
        "pid": proc_pid,
        "database": db,
        "missing": missing,
        "settings": settings,
        "job": _job_snapshot(),
        "model_hint": model_hint,
        "log_tail": _tail(60),
    }


def _clone_or_pull(cfg):
    db_dir = repo_dir(cfg)
    if os.path.isdir(os.path.join(db_dir, ".git")):
        _job_update(step="git pull")
        out = _cmdline("git", "-C", db_dir, "pull", "--ff-only", timeout=300.0)
        if out is None:
            raise RuntimeError("git pull не удался: git не найден или таймаут")
        _log("$ git pull\n" + out)
        return
    if os.path.isdir(db_dir) and os.listdir(db_dir):
        raise RuntimeError("папка %s уже существует и не является git-репозиторием" % db_dir)
    if not _which("git"):
        raise RuntimeError("git не найден в PATH — установи Git for Windows")
    parent = os.path.dirname(os.path.abspath(db_dir))
    os.makedirs(parent, exist_ok=True)
    _job_update(step="git clone")
    _log("$ git clone --depth 1 %s %s" % (REPO_URL, db_dir))
    p = subprocess.run(
        ["git", "clone", "--depth", "1", "--branch", BRANCH, REPO_URL, db_dir],
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
        encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
    )
    _log((p.stdout or "") + (p.stderr or ""))
    if p.returncode != 0:
        raise RuntimeError("git clone завершился с кодом %d" % p.returncode)


def _ensure_env(cfg):
    db_dir = repo_dir(cfg)
    env_file = os.path.join(db_dir, ".env")
    sample = os.path.join(db_dir, ".env.example")
    if os.path.isfile(env_file) or not os.path.isfile(sample):
        return
    try:
        shutil.copyfile(sample, env_file)
        _log("создан .env из .env.example")
    except OSError as exc:
        _log("не удалось создать .env: %s" % exc)


def _install_deps(cfg):
    db_dir = repo_dir(cfg)
    pnpm = _which("pnpm")
    if not pnpm:
        raise RuntimeError("pnpm не найден — установи Node.js >= 26 и `corepack enable pnpm`")
    _job_update(step="pnpm install")
    _log("$ pnpm install --frozen-lockfile --prefer-offline")
    p = subprocess.run(
        [pnpm, "install", "--frozen-lockfile", "--prefer-offline"],
        cwd=db_dir, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
    )
    _log((p.stdout or "")[-12000:] + (p.stderr or "")[-4000:])
    if p.returncode != 0:
        _job_update(step="pnpm install (без frozen lockfile)")
        _log("frozen install не удался — повтор без --frozen-lockfile")
        p = subprocess.run(
            [pnpm, "install"],
            cwd=db_dir, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
        )
        _log((p.stdout or "")[-12000:] + (p.stderr or "")[-4000:])
        if p.returncode != 0:
            raise RuntimeError("pnpm install завершился с кодом %d" % p.returncode)


def _install_worker(cfg, action):
    try:
        if action in ("all", "clone", "pull"):
            _clone_or_pull(cfg)
            _ensure_env(cfg)
        if action in ("all", "deps"):
            if not os.path.isdir(os.path.join(repo_dir(cfg), ".git")):
                raise RuntimeError("репозиторий Linger не найден — сначала клонируй его")
            _install_deps(cfg)
        with _LOCK:
            _JOB.update(status="ok", message="готово", step="", finished=time.time())
        _log("готово")
    except Exception as exc:
        with _LOCK:
            _JOB.update(status="error", message=str(exc), finished=time.time())
        _log("ошибка: %s" % exc)


def install(cfg, action="all"):
    action = str(action or "all").strip().lower()
    if action not in ("all", "clone", "pull", "deps"):
        return {"ok": False, "error": "неизвестное действие: %s" % action}
    with _LOCK:
        if _JOB["status"] == "running":
            return {"ok": False, "error": "уже идёт операция: %s" % _JOB.get("step")}
        _JOB.update({
            "action": action, "status": "running", "message": "запущено",
            "step": "", "started": time.time(), "finished": 0.0, "log": log_path(),
        })
    try:
        open(log_path(), "a", encoding="utf-8").close()
    except OSError:
        pass
    _log("=== Linger: %s ===" % action)
    thread = threading.Thread(target=_install_worker, args=(dict(cfg), action),
                              name="LH-linger-install", daemon=True)
    thread.start()
    return {"ok": True, "job": _job_snapshot()}


def _dev_command():
    pnpm = _which("pnpm")
    if not pnpm:
        return None
    if os.name == "nt":
        return [os.environ.get("COMSPEC") or "cmd.exe", "/c", pnpm, "dev:windows"]
    return [pnpm, "dev"]


def start(cfg, wait=8.0):
    global _PROC
    db_dir = repo_dir(cfg)
    settings = _settings(cfg)
    if _port_open("127.0.0.1", settings["web_port"]):
        return {"ok": True, "already_running": True, "url": "http://127.0.0.1:%d/" % settings["web_port"]}
    if not os.path.isdir(os.path.join(db_dir, ".git")):
        return {"ok": False, "error": "Сначала склонируй репозиторий Linger (кнопка «Клонировать/обновить»)."}
    if not os.path.isdir(os.path.join(db_dir, "node_modules")):
        return {"ok": False, "error": "Зависимости не установлены — нажми «Зависимости» (pnpm install)."}
    with _LOCK:
        if _JOB["status"] == "running":
            return {"ok": False, "error": "идёт установка, дождись завершения"}
    db = _database_target(db_dir)
    if not _port_open(db["host"], db["port"]):
        hint = (
            "PostgreSQL не отвечает на %s:%d. Запусти базу: `docker compose up -d postgres` "
            "в папке Linger, либо укажи TEAMHUB_DATABASE_URL в .env." % (db["host"], db["port"])
        )
        return {"ok": False, "error": hint, "database": db}
    cmd = _dev_command()
    if not cmd:
        return {"ok": False, "error": "pnpm не найден — установи Node.js >= 26 и включи corepack"}
    _ensure_env(cfg)
    try:
        logf = open(log_path(), "a", encoding="utf-8", errors="replace")
    except OSError:
        logf = subprocess.DEVNULL
    if logf is not subprocess.DEVNULL:
        logf.write("\n=== %s Linger dev: %s ===\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), " ".join(cmd)))
        logf.flush()
    env = dict(os.environ)
    env.setdefault("WEB_PUBLIC_ORIGIN", "http://localhost:%d" % settings["web_port"])
    try:
        proc = subprocess.Popen(
            cmd, cwd=db_dir, env=env, stdin=subprocess.DEVNULL,
            stdout=logf, stderr=subprocess.STDOUT,
            creationflags=NO_WINDOW | _NEW_GROUP,
        )
    except Exception as exc:
        return {"ok": False, "error": "не удалось запустить Linger: %s" % exc}
    finally:
        if logf is not subprocess.DEVNULL:
            try:
                logf.close()
            except OSError:
                pass
    with _LOCK:
        _PROC = proc
    deadline = time.time() + max(1.0, min(float(wait or 8.0), 20.0))
    while time.time() < deadline:
        if proc.poll() is not None:
            return {
                "ok": False,
                "error": "процесс Linger завершился с кодом %s" % proc.returncode,
                "log": _tail(log_path(), 40),
            }
        if _port_open("127.0.0.1", settings["web_port"]):
            break
        time.sleep(0.5)
    return {
        "ok": True,
        "pid": proc.pid,
        "url": "http://127.0.0.1:%d/" % settings["web_port"],
        "starting": not _port_open("127.0.0.1", settings["web_port"]),
        "log": _tail(log_path(), 30),
    }


def stop(cfg=None):
    global _PROC
    with _LOCK:
        proc = _PROC
        _PROC = None
    if proc is None or proc.poll() is not None:
        return {"ok": True, "stopped": False, "message": "Linger не запущен этим процессом"}
    pid = proc.pid
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, creationflags=NO_WINDOW, timeout=15)
        else:
            import signal
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        proc.wait(timeout=10)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    _log("остановлено (pid %s)" % pid)
    return {"ok": True, "stopped": True, "pid": pid}


def open_ui(cfg):
    url = "http://127.0.0.1:%d/" % _settings(cfg)["web_port"]
    try:
        webbrowser.open(url)
        return {"ok": True, "url": url, "opened": True}
    except Exception as exc:
        return {"ok": False, "url": url, "error": str(exc)}


def save_settings(cfg, body):
    conf = dict((cfg or {}).get("linger") or {})
    if "dir" in body:
        conf["dir"] = str(body.get("dir") or "").strip()
    if "web_port" in body:
        conf["web_port"] = config_mod.as_int(body.get("web_port"), 3000, 1024, 65535)
    if "autostart" in body:
        conf["autostart"] = bool(body.get("autostart"))
    cfg["linger"] = conf
    return conf
