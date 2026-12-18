"""Author Plugin: LookAtMyQuant (lamq) runtime for LocalHarness.

LookAtMyQuant — компилятор квантования и CUDA/MLX-рантайм для trellis-моделей
(https://github.com/ShinMegamiBoson/lookatmyquant). Плагин управляет локальной
копией репозитория, ставит пакет `lookatmyquant[cuda]`, поднимает
OpenAI-совместимый сервер `lamq serve` и проверяет его ответ.

Провайдер `lookatmyquant` в config.json указывает на тот же сервер
(http://127.0.0.1:8098/v1), поэтому после запуска модель доступна в чате.
"""
from __future__ import annotations

import importlib.metadata
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

from harness import config as config_mod

NAME = "lookatmyquant"
AUTHOR = "LocalHarness Core Team"
VERSION = "1.0"
DESC = (
    "Рантайм LookAtMyQuant: установка из GitHub, запуск OpenAI-совместимого "
    "`lamq serve` на CUDA, статус моделей и проверка ответа. Провайдер "
    "«LookAtMyQuant (CUDA)» появляется в списке провайдеров чата."
)

SETTINGS = [
    {"key": "repo_dir", "label": "Папка репозитория (пусто — data\\lookatmyquant)", "type": "string", "default": ""},
    {"key": "python_exe", "label": "Python для lamq (пусто — встроенный)", "type": "string", "default": ""},
    {"key": "port", "label": "Порт сервера lamq", "type": "number", "default": 8098},
    {"key": "device", "label": "Устройство (cuda / cuda:0 / mlx)", "type": "string", "default": "cuda"},
    {"key": "model_pack", "label": "Пакет модели (3.9GB, 5.4GB, 8.9GB, 11.2GB…)", "type": "string", "default": "3.9GB"},
    {"key": "context", "label": "Контекст сервера (токены)", "type": "number", "default": 32768},
    {"key": "extra_args", "label": "Доп. аргументы lamq serve", "type": "string", "default": ""},
]

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

_LOCK = threading.RLock()
_PROC = None
_JOB = {"status": "idle", "step": "", "message": "", "started": 0.0, "finished": 0.0, "log": ""}


def _settings(cfg):
    raw = ((cfg or {}).get("plugin_settings") or {}).get(NAME) or {}
    if not isinstance(raw, dict):
        raw = {}
    port = config_mod.as_int(raw.get("port"), 8098, 1024, 65535)
    return {
        "repo_dir": str(raw.get("repo_dir") or "").strip()
        or os.path.join(config_mod.data_dir(), "lookatmyquant"),
        "python_exe": str(raw.get("python_exe") or "").strip() or sys.executable,
        "port": port,
        "device": str(raw.get("device") or "cuda").strip() or "cuda",
        "model_pack": str(raw.get("model_pack") or "3.9GB").strip() or "3.9GB",
        "context": config_mod.as_int(raw.get("context"), 32768, 512, 1048576),
        "extra_args": str(raw.get("extra_args") or "").strip(),
    }


def _log_path():
    jobs = os.path.join(config_mod.data_dir(), "jobs")
    os.makedirs(jobs, exist_ok=True)
    return os.path.join(jobs, "lookatmyquant.log")


def _log(line):
    try:
        with open(_log_path(), "a", encoding="utf-8", errors="replace") as fh:
            fh.write("%s %s\n" % (time.strftime("%H:%M:%S"), line))
    except OSError:
        pass


def _tail(lines=60):
    path = _log_path()
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return "".join(fh.readlines()[-max(1, int(lines)):])
    except OSError:
        return ""


def _http(url, timeout=1.5, payload=None, api_key="lamq"):
    data = None
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer %s" % api_key
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return {"raw": raw.decode("utf-8", "replace")}


def _server_models(port, timeout=1.5):
    try:
        data = _http("http://127.0.0.1:%d/v1/models" % port, timeout=timeout)
        return [m.get("id") for m in (data.get("data") or []) if m.get("id")]
    except Exception:
        return []


def _pid_on_port(port):
    try:
        import psutil
    except Exception:
        return None
    for conn in psutil.net_connections(kind="inet"):
        try:
            if conn.laddr and int(conn.laddr.port) == int(port) and conn.status == psutil.CONN_LISTEN:
                return conn.pid
        except Exception:
            continue
    return None


def _installed_version():
    try:
        return importlib.metadata.version("lookatmyquant")
    except Exception:
        return ""


def _lamq_bin():
    for name in ("lamq", "lamq.exe"):
        found = shutil.which(name)
        if found:
            return found
    return ""


def _git_rev(repo):
    if not os.path.isdir(os.path.join(repo, ".git")):
        return {"is_repo": False, "commit": "", "branch": ""}
    try:
        p = subprocess.run(["git", "-C", repo, "rev-parse", "--short", "HEAD"],
                           capture_output=True, text=True, timeout=4,
                           encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
        b = subprocess.run(["git", "-C", repo, "rev-parse", "--abbrev-ref", "HEAD"],
                           capture_output=True, text=True, timeout=4,
                           encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
        return {
            "is_repo": True,
            "commit": (p.stdout or "").strip(),
            "branch": (b.stdout or "").strip(),
        }
    except Exception:
        return {"is_repo": True, "commit": "", "branch": ""}


def _job_snapshot():
    with _LOCK:
        job = dict(_JOB)
    job["log_tail"] = _tail(40) if job.get("status") == "running" else ""
    return job


def _status(cfg, args):
    st = _settings(cfg)
    port = st["port"]
    models = _server_models(port)
    repo = st["repo_dir"]
    provider = ((cfg or {}).get("providers") or {}).get("lookatmyquant") or {}
    gpu = ""
    try:
        p = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
                           capture_output=True, text=True, timeout=4,
                           encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
        gpu = (p.stdout or "").strip()
    except Exception:
        gpu = ""
    return {
        "ok": True,
        "installed_version": _installed_version(),
        "lamq_cli": _lamq_bin(),
        "python": st["python_exe"],
        "repo_dir": repo,
        "repo_exists": os.path.isdir(repo),
        "git": _git_rev(repo),
        "port": port,
        "server_alive": bool(models),
        "models": models,
        "device": st["device"],
        "model_pack": st["model_pack"],
        "provider": {
            "base_url": provider.get("base_url", "http://127.0.0.1:%d/v1" % port),
            "label": provider.get("label", "LookAtMyQuant (CUDA)"),
        },
        "gpu": gpu,
        "job": _job_snapshot(),
        "log_tail": _tail(30),
        "ready": bool(_installed_version() or _lamq_bin()),
    }


def _install_worker(py, repo, use_cuda):
    try:
        with _LOCK:
            _JOB.update(step="git clone/pull", message="обновляю репозиторий")
        _log("=== установка LookAtMyQuant ===")
        if os.path.isdir(os.path.join(repo, ".git")):
            p = subprocess.run(["git", "-C", repo, "pull", "--ff-only"],
                               capture_output=True, text=True, timeout=900,
                               encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
            _log("$ git pull\n" + (p.stdout or "") + (p.stderr or ""))
            if p.returncode != 0:
                raise RuntimeError("git pull завершился с кодом %d" % p.returncode)
        elif os.path.isdir(repo) and os.listdir(repo):
            raise RuntimeError("папка %s не пуста и не является git-репозиторием" % repo)
        else:
            os.makedirs(os.path.dirname(os.path.abspath(repo)), exist_ok=True)
            _log("$ git clone --depth 1 %s" % repo)
            p = subprocess.run(
                ["git", "clone", "--depth", "1", "https://github.com/ShinMegamiBoson/lookatmyquant.git", repo],
                capture_output=True, text=True, timeout=1800,
                encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
            )
            _log((p.stdout or "") + (p.stderr or ""))
            if p.returncode != 0:
                raise RuntimeError("git clone завершился с кодом %d" % p.returncode)

        with _LOCK:
            _JOB.update(step="pip install", message="ставлю lookatmyquant")
        spec = repo + ("[cuda]" if use_cuda else "")
        cmd = [py, "-m", "pip", "install", "--upgrade", "--no-input", "-e", spec]
        _log("$ " + " ".join(cmd))
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=7200,
                           encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
        _log((p.stdout or "")[-16000:] + (p.stderr or "")[-6000:])
        if p.returncode != 0:
            raise RuntimeError(
                "pip install завершился с кодом %d. Частая причина — нет колеса torch==2.14.0 "
                "под эту версию Python; смотри лог." % p.returncode
            )
        with _LOCK:
            _JOB.update(status="ok", step="", message="готово", finished=time.time())
        _log("готово: %s" % (_installed_version() or "версия не определилась"))
    except Exception as exc:
        with _LOCK:
            _JOB.update(status="error", message=str(exc), finished=time.time())
        _log("ошибка: %s" % exc)


def _install(cfg, args):
    st = _settings(cfg)
    with _LOCK:
        if _JOB["status"] == "running":
            return {"ok": False, "error": "установка уже идёт: %s" % _JOB.get("step")}
        _JOB.update({"status": "running", "step": "", "message": "запущено",
                     "started": time.time(), "finished": 0.0, "log": _log_path()})
    try:
        open(_log_path(), "a", encoding="utf-8").close()
    except OSError:
        pass
    use_cuda = str(st["device"]).lower().startswith("cuda")
    threading.Thread(target=_install_worker, args=(st["python_exe"], st["repo_dir"], use_cuda),
                     name="LH-lmq-install", daemon=True).start()
    return {
        "ok": True,
        "message": "Установка идёт в фоне. Прогресс — в lmq_status.",
        "job": _job_snapshot(),
        "repo_dir": st["repo_dir"],
    }


def _start(cfg, args):
    global _PROC
    st = _settings(cfg)
    port = st["port"]
    if _server_models(port):
        _save_provider(cfg, port)
        return {"ok": True, "already_running": True, "port": port,
                "models": _server_models(port)}
    with _LOCK:
        if _JOB["status"] == "running":
            return {"ok": False, "error": "сначала дождись окончания установки"}
    cmd = []
    lamq = _lamq_bin()
    if lamq:
        cmd = [lamq, "serve", st["model_pack"], "--device", st["device"],
               "--port", str(port), "--host", "127.0.0.1", "--context", str(st["context"])]
    elif os.path.isdir(st["repo_dir"]):
        cmd = [st["python_exe"], "-m", "runtime_cuda", "serve", st["model_pack"],
               "--device", st["device"], "--port", str(port), "--host", "127.0.0.1",
               "--context", str(st["context"])]
    else:
        return {"ok": False, "error": "lookatmyquant не установлен — вызови lmq_install (нужен GPU CUDA и Python 3.10+)"}
    if st["extra_args"]:
        try:
            cmd.extend(shlex.split(st["extra_args"]))
        except ValueError as exc:
            return {"ok": False, "error": "не разобрал extra_args: %s" % exc}
    logf = None
    try:
        logf = open(_log_path(), "a", encoding="utf-8", errors="replace")
        logf.write("\n=== %s %s ===\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), " ".join(cmd)))
        logf.flush()
        cwd = st["repo_dir"] if os.path.isdir(st["repo_dir"]) else None
        proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL,
                                stdout=logf, stderr=subprocess.STDOUT,
                                creationflags=NO_WINDOW | _NEW_GROUP)
    except Exception as exc:
        return {"ok": False, "error": "не удалось запустить lamq serve: %s" % exc}
    finally:
        if logf is not None:
            try:
                logf.close()
            except OSError:
                pass
    with _LOCK:
        _PROC = proc
    _save_provider(cfg, port)
    deadline = time.time() + max(2.0, min(float(args.get("wait") or 8.0), 30.0))
    alive = False
    while time.time() < deadline:
        if proc.poll() is not None:
            return {"ok": False, "pid": proc.pid,
                    "error": "lamq serve завершился с кодом %s" % proc.returncode,
                    "log_tail": _tail(40)}
        if _server_models(port, timeout=1.0):
            alive = True
            break
        time.sleep(0.75)
    return {
        "ok": True,
        "pid": proc.pid,
        "port": port,
        "base_url": "http://127.0.0.1:%d/v1" % port,
        "loading": not alive,
        "log_tail": _tail(30),
        "message": "Сервер отвечает" if alive else "Процесс запущен, модель грузится — проверь lmq_status через минуту",
    }


def _save_provider(cfg, port):
    try:
        with config_mod.LOCK:
            fresh = config_mod.load()
            providers = fresh.setdefault("providers", {})
            entry = dict(providers.get("lookatmyquant") or {})
            entry.update({
                "label": entry.get("label") or "LookAtMyQuant (CUDA)",
                "base_url": "http://127.0.0.1:%d/v1" % port,
                "api_key": entry.get("api_key") or "lamq",
                "autostart": bool(entry.get("autostart", False)),
            })
            providers["lookatmyquant"] = entry
            config_mod.save(fresh)
    except Exception:
        pass


def _stop(cfg, args):
    global _PROC
    st = _settings(cfg)
    with _LOCK:
        proc = _PROC
        _PROC = None
    pid = None
    if proc is not None and proc.poll() is None:
        pid = proc.pid
    if pid is None:
        pid = _pid_on_port(st["port"])
    if not pid:
        return {"ok": True, "stopped": False, "message": "сервер lamq не запущен"}
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, creationflags=NO_WINDOW, timeout=15)
        else:
            os.kill(pid, 15)
    except Exception as exc:
        return {"ok": False, "error": "не удалось остановить pid %s: %s" % (pid, exc)}
    _log("остановлено (pid %s)" % pid)
    return {"ok": True, "stopped": True, "pid": pid}


def _test(cfg, args):
    st = _settings(cfg)
    port = st["port"]
    models = _server_models(port, timeout=3.0)
    if not models:
        return {"ok": False, "error": "Сервер lamq не отвечает на 127.0.0.1:%d — сначала lmq_start" % port}
    model = str(args.get("model") or "").strip() or models[0]
    prompt = str(args.get("prompt") or "Ответь одним предложением: кто ты?").strip()
    try:
        data = _http("http://127.0.0.1:%d/v1/chat/completions" % port, timeout=300.0, payload={
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": config_mod.as_int(args.get("max_tokens"), 96, 1, 4096),
            "temperature": 0,
        })
    except urllib.error.HTTPError as exc:
        return {"ok": False, "error": "HTTP %s от lamq" % exc.code,
                "body": (exc.read() or b"")[:600].decode("utf-8", "replace")}
    except Exception as exc:
        return {"ok": False, "error": "ошибка запроса к lamq: %s" % exc}
    choice = ((data.get("choices") or [None])[0] or {})
    msg = choice.get("message") or {}
    text = msg.get("content")
    if isinstance(text, list):
        text = "".join(p.get("text", "") for p in text if isinstance(p, dict))
    return {"ok": True, "model": model, "answer": (text or "").strip(),
            "reasoning": msg.get("reasoning_content") or ""}


TOOLS = [
    {
        "name": "lmq_status",
        "desc": "Проверить LookAtMyQuant: установлена ли версия, жив ли lamq serve, какие модели и GPU доступны",
        "params": {},
        "required": [],
        "fn": _status,
    },
    {
        "name": "lmq_install",
        "desc": "Склонировать/обновить lookatmyquant и поставить пакет lookatmyquant[cuda] в текущий Python (долго, в фоне)",
        "params": {},
        "required": [],
        "fn": _install,
    },
    {
        "name": "lmq_start",
        "desc": "Запустить OpenAI-совместимый сервер lamq serve и включить провайдер LookAtMyQuant в LocalHarness",
        "params": {
            "wait": ("number?", "сколько секунд ждать ответа сервера (по умолчанию 8)"),
        },
        "required": [],
        "fn": _start,
    },
    {
        "name": "lmq_stop",
        "desc": "Остановить сервер lamq serve (дерево процессов на порту плагина)",
        "params": {},
        "required": [],
        "fn": _stop,
    },
    {
        "name": "lmq_test",
        "desc": "Отправить короткий тестовый промпт в lamq serve и вернуть ответ модели",
        "params": {
            "prompt": ("string?", "текст проверочного запроса"),
            "model": ("string?", "id модели (по умолчанию первая из /v1/models)"),
            "max_tokens": ("number?", "лимит ответа, по умолчанию 96"),
        },
        "required": [],
        "fn": _test,
    },
]
