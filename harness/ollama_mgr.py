"""Native Ollama runtime manager, GPU/VRAM optimizer, and GGUF importer for LocalHarness.

Provides zero-bloat local inference management (~25 MB Go+CUDA headless daemon vs ~700 MB Electron):
- Auto-discovery of `ollama.exe` and headless `ollama serve` autostart (`CREATE_NO_WINDOW`).
- Hardware-tuned GPU environment (`OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q8_0`,
  `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_MAX_LOADED_MODELS=1`) + optional user-level Windows env persistence.
- RAM/VRAM reclaimer that cleanly unloads & terminates bloated background LM Studio processes on demand.
- Native REST integration (`/api/tags`, `/api/ps`, `/api/pull`, `/api/generate`, `/api/delete`) with
  pooled HTTP connections and background pull/import progress streaming.
- Local `.gguf` scanner (`~/.lmstudio/models`, `data/models`) & 1-click Modelfile importer (`ollama create`).
"""
import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time

import requests
from requests.adapters import HTTPAdapter

from . import config as config_mod

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_HTTP = requests.Session()
_ADAPTER = HTTPAdapter(pool_connections=6, pool_maxsize=12, max_retries=0)
_HTTP.mount("http://", _ADAPTER)
_HTTP.mount("https://", _ADAPTER)

OPTIMAL_OLLAMA_ENV = {
    "OLLAMA_FLASH_ATTENTION": "1",
    "OLLAMA_KV_CACHE_TYPE": "q8_0",
    "OLLAMA_NUM_PARALLEL": "1",
    "OLLAMA_MAX_LOADED_MODELS": "1",
}

RECOMMENDED_MODELS_8GB = [
    {
        "id": "qwen2.5-coder:7b",
        "title": "Qwen 2.5 Coder 7B",
        "size": "4.7 ГБ",
        "vram": "~5.4 ГБ VRAM",
        "desc": "Лучшая кодерская модель под 8 ГБ VRAM: быстрый вызов инструментов, Python/JS/C++.",
    },
    {
        "id": "qwen3:8b",
        "title": "Qwen 3 8B",
        "size": "5.2 ГБ",
        "vram": "~6.0 ГБ VRAM (100% GPU с Q8 KV)",
        "desc": "Умная универсальная модель с рассуждениями (<think>), отличным русским языком и агентами.",
    },
    {
        "id": "qwen3:4b",
        "title": "Qwen 3 4B (Турбо)",
        "size": "2.6 ГБ",
        "vram": "~3.3 ГБ VRAM",
        "desc": "Молниеносная скорость (~90+ tok/s на RTX 5060), огромный запас под 32K контекст.",
    },
    {
        "id": "llama3.2:3b",
        "title": "Llama 3.2 3B",
        "size": "2.0 ГБ",
        "vram": "~2.6 ГБ VRAM",
        "desc": "Сверхлёгкая модель для мгновенных ответов при минимальной нагрузке на ноутбук.",
    },
]

_JOB_LOCK = threading.Lock()
_JOB = {
    "running": False,
    "kind": "",
    "target": "",
    "status": "idle",
    "pct": 0,
    "lines": [],
    "started": 0.0,
    "ended": None,
    "error": "",
}


def find_binary(cfg=None):
    """Locate `ollama` CLI / server executable on Windows, macOS, or Linux."""
    if isinstance(cfg, dict):
        prov = (cfg.get("providers") or {}).get("ollama") or {}
        custom = str(prov.get("exe") or "").strip()
        if custom and os.path.isfile(custom):
            return custom
    hit = shutil.which("ollama") or shutil.which("ollama.exe")
    if hit and os.path.isfile(hit):
        return hit
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA") or ""
        pf = os.environ.get("ProgramFiles") or r"C:\Program Files"
        user_pf = os.path.join(os.path.expanduser("~"), "AppData", "Local", "Programs")
        for cand in (
            os.path.join(local, "Programs", "Ollama", "ollama.exe") if local else "",
            os.path.join(user_pf, "Ollama", "ollama.exe"),
            os.path.join(pf, "Ollama", "ollama.exe"),
        ):
            if cand and os.path.isfile(cand):
                return cand
    return ""


def api_root(cfg=None):
    """Return native Ollama API root (`http://127.0.0.1:11434`) stripped of `/v1`."""
    cur = cfg if isinstance(cfg, dict) else config_mod.load()
    prov = (cur.get("providers") or {}).get("ollama") or {}
    base = str(prov.get("base_url") or "http://127.0.0.1:11434/v1").strip().rstrip("/").removesuffix("/v1")
    return base or "http://127.0.0.1:11434"


def build_optimal_env(cfg=None):
    """Build process environment dictionary with GPU-optimized Ollama flags."""
    cur = cfg if isinstance(cfg, dict) else config_mod.load()
    env = os.environ.copy()
    flash = "1" if cur.get("ollama_flash_attention", True) else "0"
    kv_type = str(cur.get("ollama_kv_cache_type") or "q8_0").strip()
    if kv_type not in ("f16", "q8_0", "q4_0"):
        kv_type = "q8_0"
    parallel = str(max(1, min(int(cur.get("ollama_num_parallel") or 1), 8)))
    keep_alive = str(cur.get("ollama_keep_alive") or "15m").strip() or "15m"

    env["OLLAMA_FLASH_ATTENTION"] = flash
    env["OLLAMA_KV_CACHE_TYPE"] = kv_type
    env["OLLAMA_NUM_PARALLEL"] = parallel
    env["OLLAMA_MAX_LOADED_MODELS"] = "1"
    env["OLLAMA_KEEP_ALIVE"] = keep_alive
    env["OLLAMA_CONTEXT_LENGTH"] = str(config_mod.normalize_context(cur.get("context_tokens"), 16384))
    exe = find_binary(cur)
    if exe:
        lib_dir = os.path.join(os.path.dirname(exe), "lib", "ollama")
        has_vk = os.path.isfile(os.path.join(lib_dir, "vulkan", "ggml-vulkan.dll"))
        has_cuda = any(os.path.isfile(os.path.join(lib_dir, version, "ggml-cuda.dll"))
                       for version in ("cuda_v13", "cuda_v12"))
        if has_vk and not has_cuda:
            env["OLLAMA_VULKAN"] = "1"
    return env


def persist_windows_user_env(cfg=None):
    """Persist optimal Ollama environment variables in HKCU\\Environment via `setx` / PowerShell."""
    env_vals = build_optimal_env(cfg)
    keys = ["OLLAMA_FLASH_ATTENTION", "OLLAMA_KV_CACHE_TYPE", "OLLAMA_NUM_PARALLEL", "OLLAMA_MAX_LOADED_MODELS", "OLLAMA_KEEP_ALIVE", "OLLAMA_CONTEXT_LENGTH"]
    if env_vals.get("OLLAMA_VULKAN") == "1":
        keys.append("OLLAMA_VULKAN")
    applied = {}
    for key in keys:
        val = env_vals[key]
        os.environ[key] = val
        applied[key] = val
    if os.name == "nt":
        ps_lines = [
            f"[Environment]::SetEnvironmentVariable('{k}', '{v}', 'User')"
            for k, v in applied.items()
        ]
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", "; ".join(ps_lines)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=8,
                check=False,
                creationflags=NO_WINDOW,
            )
    return applied


def is_alive(cfg=None, timeout=0.6):
    root = api_root(cfg)
    try:
        r = _HTTP.get(root + "/api/version", timeout=(min(0.45, timeout), timeout))
        if r.status_code == 200:
            return True, (r.json() or {}).get("version") or ""
    except (requests.RequestException, ValueError):
        pass
    return False, ""


def stop_ollama_processes():
    """Stop running `ollama` / `ollama app` processes so server can restart with fresh GPU env vars."""
    killed = []
    try:
        import psutil
        for proc in psutil.process_iter(["pid", "name"]):
            pname = (proc.info.get("name") or "").lower()
            if pname in ("ollama.exe", "ollama app.exe", "ollama"):
                with contextlib.suppress(psutil.Error):
                    proc.terminate()
                    killed.append(proc.info["pid"])
        if killed:
            time.sleep(0.8)
    except ImportError:
        if os.name == "nt":
            for img in ("ollama app.exe", "ollama.exe"):
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    subprocess.run(["taskkill", "/F", "/IM", img], capture_output=True, timeout=4, check=False, creationflags=NO_WINDOW)
    return killed


def kill_lmstudio_bloat():
    """Terminate background LM Studio Electron/server processes to reclaim ~650+ MB RAM & VRAM."""
    freed_mb = 0.0
    killed_pids = []
    try:
        import psutil
        targets = []
        for proc in psutil.process_iter(["pid", "name", "memory_info"]):
            pname = (proc.info.get("name") or "").lower()
            if "lm studio" in pname or pname in ("lms.exe", "lmstudio.exe"):
                mem = getattr(proc.info.get("memory_info"), "rss", 0) or 0
                freed_mb += mem / (1024 * 1024)
                targets.append(proc)
        for proc in targets:
            with contextlib.suppress(psutil.Error):
                proc.terminate()
                killed_pids.append(proc.pid)
        if targets:
            psutil.wait_procs(targets, timeout=2.5)
            for proc in targets:
                if proc.is_running():
                    with contextlib.suppress(psutil.Error):
                        proc.kill()
    except ImportError:
        pass
    return {"killed_processes": len(killed_pids), "freed_ram_mb": round(freed_mb, 1)}


def start_server(cfg=None, wait=12.0, restart=False):
    """Start headless `ollama serve` with GPU-tuned env vars (no tray/Electron GUI overhead)."""
    if restart:
        stop_ollama_processes()
    alive, ver = is_alive(cfg)
    if alive and not restart:
        return {"ok": True, "alive": True, "version": ver, "started": False}

    exe = find_binary(cfg)
    if not exe:
        return {
            "ok": False,
            "alive": False,
            "error": "Ollama не установлена (не найден ollama.exe). Скачайте с https://ollama.com/download/OllamaSetup.exe",
        }

    env = build_optimal_env(cfg)
    spawn_flags = NO_WINDOW
    if os.name == "nt":
        spawn_flags |= getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        subprocess.Popen(
            [exe, "serve"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            close_fds=True,
            creationflags=spawn_flags,
        )
    except OSError as exc:
        return {"ok": False, "alive": False, "error": f"Не удалось запустить ollama serve: {exc}"}

    deadline = time.time() + max(1.0, float(wait))
    while time.time() < deadline:
        time.sleep(0.35)
        alive, ver = is_alive(cfg, timeout=0.8)
        if alive:
            return {"ok": True, "alive": True, "version": ver, "started": True, "env": {k: env[k] for k in OPTIMAL_OLLAMA_ENV}}
    return {"ok": False, "alive": False, "error": "Сервер ollama serve не ответил на 127.0.0.1:11434 за отведённое время"}


def apply_turbo_optimization(cfg=None, stop_lmstudio=True):
    """1-click hardcore GPU setup: persist Flash Attention + Q8_0 KV-cache, reclaim LM Studio RAM,
    restart headless `ollama serve` with optimal flags, and switch active provider to `ollama`."""
    cur = cfg if isinstance(cfg, dict) else config_mod.load()
    cur["ollama_flash_attention"] = True
    cur["ollama_kv_cache_type"] = "q8_0"
    cur["ollama_num_parallel"] = 1
    cur["ollama_keep_alive"] = cur.get("ollama_keep_alive") or "15m"
    cur["lms_kv_quant"] = "q8_0"
    cur["lms_flash_attention"] = True
    cur["provider"] = "ollama"
    if isinstance(cur.get("providers"), dict) and isinstance(cur["providers"].get("ollama"), dict):
        cur["providers"]["ollama"]["autostart"] = True
        exe = find_binary(cur)
        if exe:
            cur["providers"]["ollama"]["exe"] = exe
    if isinstance(cur.get("providers"), dict) and isinstance(cur["providers"].get("lmstudio"), dict):
        cur["providers"]["lmstudio"]["autostart"] = False
    config_mod.save(cur)

    applied_env = persist_windows_user_env(cur)
    reclaimed = kill_lmstudio_bloat() if stop_lmstudio else {"killed_processes": 0, "freed_ram_mb": 0.0}
    srv_res = start_server(cur, wait=12.0, restart=True)
    st = status(cur)
    if st.get("models") and not cur.get("model"):
        cur["model"] = st["models"][0]["name"]
        cur.setdefault("provider_models", {})["ollama"] = cur["model"]
        config_mod.save(cur)
    return {
        "ok": bool(srv_res.get("ok")),
        "alive": bool(srv_res.get("alive")),
        "version": srv_res.get("version") or st.get("version") or "",
        "applied_env": applied_env,
        "reclaimed_lmstudio": reclaimed,
        "models_count": len(st.get("models") or []),
        "error": srv_res.get("error") or "",
    }


def list_models_and_ps(cfg=None):
    """Fetch installed `/api/tags` and VRAM-resident `/api/ps` in <5ms over pooled keep-alive socket."""
    root = api_root(cfg)
    models = []
    running = []
    try:
        rt = _HTTP.get(root + "/api/tags", timeout=(0.45, 3.0))
        if rt.status_code == 200:
            for m in (rt.json() or {}).get("models") or []:
                det = m.get("details") or {}
                name = m.get("name") or m.get("model") or ""
                if not name:
                    continue
                models.append({
                    "name": name,
                    "size_bytes": int(m.get("size") or 0),
                    "size_gb": round(int(m.get("size") or 0) / (1024 ** 3), 2),
                    "family": det.get("family") or "",
                    "parameter_size": det.get("parameter_size") or "",
                    "quantization": det.get("quantization_level") or "",
                    "modified_at": m.get("modified_at") or "",
                })
    except (requests.RequestException, ValueError):
        pass

    try:
        rp = _HTTP.get(root + "/api/ps", timeout=(0.45, 2.5))
        if rp.status_code == 200:
            for p in (rp.json() or {}).get("models") or []:
                name = p.get("name") or p.get("model") or ""
                sz = int(p.get("size") or 0)
                vram = int(p.get("size_vram") or 0)
                gpu_pct = round((vram / sz) * 100) if sz > 0 else (100 if vram > 0 else 0)
                running.append({
                    "name": name,
                    "size_bytes": sz,
                    "size_vram_bytes": vram,
                    "vram_mb": round(vram / (1024 * 1024), 1),
                    "gpu_offload_pct": gpu_pct,
                    "context_length": p.get("context_length") or 0,
                    "expires_at": p.get("expires_at") or "",
                })
    except (requests.RequestException, ValueError):
        pass
    return models, running


def discover_local_ggufs():
    """Find existing `.gguf` files on disk (e.g. from LM Studio cache) for 1-click zero-download import."""
    home = os.path.expanduser("~")
    roots = [
        os.path.join(home, ".lmstudio", "models"),
        os.path.join(home, ".cache", "lm-studio", "models"),
        os.path.join(config_mod.data_dir(), "models"),
    ]
    found = []
    seen = set()
    for rdir in roots:
        if not os.path.isdir(rdir):
            continue
        for cur, _dirs, files in os.walk(rdir):
            mmproj_in_dir = next((os.path.join(cur, f) for f in files if f.lower().startswith("mmproj") and f.lower().endswith(".gguf")), "")
            for fn in files:
                low = fn.lower()
                if not low.endswith(".gguf") or low.startswith("mmproj"):
                    continue
                full = os.path.realpath(os.path.join(cur, fn))
                if full in seen:
                    continue
                seen.add(full)
                try:
                    sz = os.path.getsize(full)
                except OSError:
                    continue
                if sz < 32 * 1024 * 1024:
                    continue
                stem = re.sub(r"[^a-zA-Z0-9._-]+", "-", os.path.splitext(fn)[0]).strip("-").lower()
                suggested = (stem[:42] or "local-gguf") + ":latest"
                found.append({
                    "path": full,
                    "filename": fn,
                    "size_gb": round(sz / (1024 ** 3), 2),
                    "mmproj_path": mmproj_in_dir,
                    "suggested_name": suggested,
                })
    found.sort(key=lambda x: x["size_gb"])
    return found


def job_snapshot():
    with _JOB_LOCK:
        return {k: (list(v) if isinstance(v, list) else v) for k, v in _JOB.items()}


def _job_log(line, pct=None, status_txt=None):
    with _JOB_LOCK:
        if pct is not None:
            _JOB["pct"] = max(0, min(100, int(pct)))
        if status_txt is not None:
            _JOB["status"] = str(status_txt)
        if line:
            if _JOB["lines"] and line.startswith("pulling ") and _JOB["lines"][-1].startswith("pulling "):
                _JOB["lines"][-1] = line[:300]
            else:
                _JOB["lines"].append(line[:300])
            del _JOB["lines"][:-60]


def pull_model_async(model_name, cfg=None, on_done=None):
    """Start `POST /api/pull` in a background thread with live byte progress."""
    clean = str(model_name or "").strip()
    if not clean:
        return {"ok": False, "error": "Укажите имя модели (например qwen3:4b или qwen2.5-coder:7b)"}
    with _JOB_LOCK:
        if _JOB["running"]:
            return {"ok": False, "error": f"Уже выполняется задача: {_JOB['kind']} {_JOB['target']}"}
        _JOB.update({
            "running": True,
            "kind": "pull",
            "target": clean,
            "status": f"Скачивание {clean}…",
            "pct": 0,
            "lines": [f"Запуск скачивания модели {clean}…"],
            "started": time.time(),
            "ended": None,
            "error": "",
        })

    def _worker():
        cur_cfg = cfg if isinstance(cfg, dict) else config_mod.load()
        srv = start_server(cur_cfg, wait=10.0)
        if not srv.get("alive"):
            with _JOB_LOCK:
                _JOB.update({"running": False, "status": "ошибка", "error": srv.get("error") or "Ollama offline", "ended": time.time()})
            return
        root = api_root(cur_cfg)
        try:
            with _HTTP.post(root + "/api/pull", json={"model": clean, "stream": True}, stream=True, timeout=(5, 3600)) as resp:
                if resp.status_code >= 400:
                    err_txt = (resp.text or "")[:300]
                    raise RuntimeError(f"HTTP {resp.status_code}: {err_txt}")
                for raw in resp.iter_lines(decode_unicode=True):
                    if not raw:
                        continue
                    try:
                        ev = json.loads(raw)
                    except ValueError:
                        continue
                    if ev.get("error"):
                        raise RuntimeError(str(ev["error"]))
                    st_msg = str(ev.get("status") or "")
                    tot = int(ev.get("total") or 0)
                    comp = int(ev.get("completed") or 0)
                    if tot > 0:
                        pct = int((comp / tot) * 100)
                        mb_c = comp / (1024 * 1024)
                        mb_t = tot / (1024 * 1024)
                        _job_log(f"pulling {st_msg}: {mb_c:.0f} / {mb_t:.0f} МБ ({pct}%)", pct=pct, status_txt=f"{st_msg} ({pct}%)")
                    elif st_msg:
                        _job_log(st_msg, status_txt=st_msg)
            with _JOB_LOCK:
                _JOB.update({"running": False, "pct": 100, "status": f"Готово: {clean}", "ended": time.time()})
            if callable(on_done):
                with contextlib.suppress(OSError, RuntimeError, ValueError):
                    on_done(clean)
        except (OSError, RuntimeError, ValueError, requests.RequestException) as exc:
            with _JOB_LOCK:
                _JOB.update({"running": False, "status": f"Ошибка: {exc}", "error": str(exc)[:300], "ended": time.time()})
            _job_log(f"Ошибка: {exc}")

    threading.Thread(target=_worker, daemon=True, name="ollama-pull").start()
    return {"ok": True, "job": job_snapshot()}


def import_gguf_sync(gguf_path, model_name="", cfg=None):
    """Import an existing local `.gguf` file into Ollama via `ollama create` without re-downloading."""
    full = os.path.realpath(str(gguf_path or "").strip())
    if not full or not os.path.isfile(full) or not full.lower().endswith(".gguf"):
        return {"ok": False, "error": f"Файл .gguf не найден: {gguf_path}"}
    exe = find_binary(cfg)
    if not exe:
        return {"ok": False, "error": "Не найден ollama.exe"}
    srv = start_server(cfg, wait=10.0)
    if not srv.get("alive"):
        return srv

    raw_name = str(model_name or "").strip().lower()
    if not raw_name:
        stem = re.sub(r"[^a-zA-Z0-9._-]+", "-", os.path.splitext(os.path.basename(full))[0]).strip("-").lower()
        raw_name = (stem[:40] or "local-model")
    raw_name = re.sub(r"[^a-z0-9._:-]+", "-", raw_name).strip("-")
    if not raw_name:
        raw_name = "local-model"
    if ":" not in raw_name:
        raw_name += ":latest"

    ctx_len = config_mod.normalize_context((cfg or {}).get("context_tokens"), 16384)
    modelfile_lines = [
        f'FROM "{full}"',
        f"PARAMETER num_ctx {min(ctx_len, 32768)}",
    ]
    tmp_mf = None
    try:
        fd, tmp_mf = tempfile.mkstemp(prefix="lh_ollama_", suffix=".Modelfile")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(modelfile_lines) + "\n")
        proc = subprocess.run(
            [exe, "create", raw_name, "-f", tmp_mf],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
            env=build_optimal_env(cfg),
            creationflags=NO_WINDOW,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "ollama create failed").strip()
            return {"ok": False, "error": err[:400]}
        return {"ok": True, "model": raw_name, "source": full}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        if tmp_mf and os.path.exists(tmp_mf):
            with contextlib.suppress(OSError):
                os.remove(tmp_mf)


def load_model(model_name, cfg=None):
    """Warm-load a model into GPU VRAM via `/api/generate` with empty prompt."""
    clean = str(model_name or "").strip()
    if not clean:
        return {"ok": False, "error": "Укажите имя модели"}
    cur = cfg if isinstance(cfg, dict) else config_mod.load()
    srv = start_server(cur, wait=10.0)
    if not srv.get("alive"):
        return srv
    keep_alive = str(cur.get("ollama_keep_alive") or "15m")
    from . import ollama_tuning
    options = ollama_tuning.load_options(cur)
    ollama_tuning.apply_cpu_budget(cur, force=True)
    try:
        r = _HTTP.post(
            api_root(cur) + "/api/generate",
            json={"model": clean, "prompt": "", "stream": False, "keep_alive": keep_alive, "options": options},
            timeout=(2.0, 120.0),
        )
        if r.status_code >= 400:
            return {"ok": False, "error": f"HTTP {r.status_code}: {(r.text or '')[:240]}"}
        cpu = ollama_tuning.apply_cpu_budget(cur, force=True)
        _models, running = list_models_and_ps(cur)
        actual = next((row for row in running if row["name"] == clean), None)
        warnings = []
        if ollama_tuning.profile(cur)["enabled"] and not cpu.get("applied"):
            warnings.append("CPU affinity не применена; передано только число потоков. Проверьте права и локальный сервер.")
        if actual and actual.get("gpu_offload_pct", 0) < 95 and options.get("num_gpu", -1) != 0:
            warnings.append("Часть памяти модели вне GPU. Меньший контекст или batch может уменьшить CPU offload.")
        return {"ok": True, "model": clean, "loaded": True, "options": options,
                "cpu_budget": cpu, "actual": actual, "warnings": warnings}
    except requests.RequestException as exc:
        return {"ok": False, "error": str(exc)}


def unload_model(model_name="", cfg=None):
    """Immediately free GPU VRAM (`keep_alive: 0`) for one or all loaded Ollama models."""
    cur = cfg if isinstance(cfg, dict) else config_mod.load()
    _models, running = list_models_and_ps(cur)
    targets = [str(model_name).strip()] if str(model_name or "").strip() else [m["name"] for m in running]
    unloaded = []
    for name in targets:
        try:
            r = _HTTP.post(
                api_root(cur) + "/api/generate",
                json={"model": name, "prompt": "", "stream": False, "keep_alive": 0},
                timeout=(1.0, 15.0),
            )
            if r.status_code < 400:
                unloaded.append(name)
        except requests.RequestException:
            continue
    return {"ok": True, "unloaded": unloaded}


def delete_model(model_name, cfg=None):
    clean = str(model_name or "").strip()
    if not clean:
        return {"ok": False, "error": "Укажите имя модели"}
    try:
        r = _HTTP.delete(api_root(cfg) + "/api/delete", json={"model": clean}, timeout=(1.0, 15.0))
        if r.status_code >= 400:
            return {"ok": False, "error": f"HTTP {r.status_code}: {(r.text or '')[:240]}"}
        return {"ok": True, "deleted": clean}
    except requests.RequestException as exc:
        return {"ok": False, "error": str(exc)}


def status(cfg=None):
    from . import ollama_tuning, thermal
    cur = cfg if isinstance(cfg, dict) else config_mod.load()
    exe = find_binary(cur)
    alive, ver = is_alive(cur)
    models, running = list_models_and_ps(cur) if alive else ([], [])
    running_map = {r["name"]: r for r in running}
    for m in models:
        r_info = running_map.get(m["name"])
        m["loaded"] = bool(r_info)
        m["vram_mb"] = r_info["vram_mb"] if r_info else 0.0
        m["gpu_offload_pct"] = r_info["gpu_offload_pct"] if r_info else 0

    return {
        "ok": True,
        "installed": bool(exe),
        "binary_path": exe,
        "api_root": api_root(cur),
        "alive": alive,
        "version": ver,
        "active_provider": cur.get("provider") == "ollama",
        "current_model": cur.get("model") or "",
        "tuning": {
            "flash_attention": bool(cur.get("ollama_flash_attention", True)),
            "kv_cache_type": str(cur.get("ollama_kv_cache_type") or "q8_0"),
            "num_parallel": int(cur.get("ollama_num_parallel") or 1),
            "keep_alive": str(cur.get("ollama_keep_alive") or "15m"),
        },
        "load_profile": ollama_tuning.profile(cur),
        "load_options": ollama_tuning.load_options(cur),
        "context_tokens": config_mod.normalize_context(cur.get("context_tokens"), 16384),
        "logical_cpus": os.cpu_count() or 1,
        "gpu_sensor": thermal.get_cached_thermal(cur),
        "models": models,
        "running": running,
        "local_ggufs": discover_local_ggufs(),
        "recommended": RECOMMENDED_MODELS_8GB,
        "job": job_snapshot(),
    }
