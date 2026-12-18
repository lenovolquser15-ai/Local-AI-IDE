"""Local HTTP server: SSE event stream for the web UI, plus provider autostart."""
import gzip
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import dnsfix
from . import LOCALHARNESS
from . import llm as llm_mod
from . import lms as lms_mod
from . import ollama_mgr
from . import memory as mem_mod
from . import plugins
from . import remote
from . import schemas
from . import session as session_mod
from . import sizing as sizing_mod
from . import thermal as thermal_mod
from . import vision as vision_mod
from . import dashboard as dashboard_mod
from . import cluster as cluster_mod
from . import obscura_browser as obscura_mod
from . import backup as backup_mod
from . import scheduler as scheduler_mod
from . import updater as updater_mod
from . import notify as notify_mod
from . import rag as rag_mod
from . import mcp_client as mcp_mod
from . import voice as voice_mod
from . import unsloth_trainer as train_mod
from . import files as files_mod
from . import local_sync as local_sync_mod
from . import linger as linger_mod


_OBSCURA_CACHE = {"key": None, "at": 0.0, "val": None}


def _obscura_status_safe(cfg):
    key = (cfg.get("obscura_path", ""), cfg.get("obscura_cdp", "")) if isinstance(cfg, dict) else ("", "")
    now = time.time()
    if _OBSCURA_CACHE["val"] is not None and _OBSCURA_CACHE["key"] == key and (now - _OBSCURA_CACHE["at"]) < 15.0:
        return dict(_OBSCURA_CACHE["val"])
    try:
        val = obscura_mod.status(cfg)
    except Exception:
        val = {"available": False, "installed": False, "running": False, "exe": "", "cdp_url": "http://127.0.0.1:9223"}
    _OBSCURA_CACHE.update({"key": key, "at": now, "val": dict(val)})
    return val
from .agent import Agent, Bridge
from .config import (DATA_DIR, ROOT, LOCK as CONFIG_LOCK, load, save, _merge,
                     config_path, data_dir,
                     as_int, normalize_context, MAX_TOKENS_MIN, MAX_TOKENS_MAX)

RUNS = {}
RUNS_LOCK = threading.Lock()
STARTED = time.time()

# Смена lan_access меняет адрес привязки (127.0.0.1 ↔ 0.0.0.0), а живой сокет
# перепривязать нельзя: сервер закрывается и открывается заново на том же порту.
_RESTART = threading.Event()
_RESTARTER = {"fn": None}
_RESTARTER_LOCK = threading.Lock()

# события, которые живут только в прямом эфире и не засоряют журнал сессии
TRANSIENT = {"delta", "reason", "speed", "tool_start"}

# provider probe cache: /api/state is polled, and a cold /models with 15s timeout hurts the UI
_PROBE = {"at": 0.0, "key": None, "value": None, "busy": False, "lock": threading.Lock()}
_PROBE_TTL = 4.0
_STATIC_CACHE = {}
_STATIC_LOCK = threading.Lock()
_MICRO_CACHE = {"lock": threading.Lock(), "slots": {}}


def _invalidate_probe(*_args):
    with _PROBE["lock"]:
        _PROBE["at"] = 0.0


def _micro_cached(slot_name, ttl, builder):
    now = time.monotonic()
    full_key = (slot_name, config_path(), data_dir())
    with _MICRO_CACHE["lock"]:
        hit = _MICRO_CACHE["slots"].get(full_key)
        if hit is not None and (now - hit[0]) < ttl:
            return hit[1]
    val = builder()
    with _MICRO_CACHE["lock"]:
        _MICRO_CACHE["slots"][full_key] = (time.monotonic(), val)
    return val

# LM Studio long jobs (download / load / import): one at a time, log tail for the UI
LMS_JOB = {"id": None, "kind": "", "status": "idle", "lines": [], "started": 0.0, "ended": None,
           "running": False, "rc": None}
LMS_LOCK = threading.Lock()


class Run:
    """Один прогон агента: лента событий с индексами и условием для SSE-подписчиков."""

    def __init__(self, sid):
        self.sid = sid
        self.events = []
        self.cond = threading.Condition()
        self.finished = False
        self.thread = None
        self.bridge = None

    def broadcast(self, event):
        with self.cond:
            event = dict(event)
            event["_i"] = len(self.events)
            self.events.append(event)
            if event.get("type") == "done":
                self.finished = True
            self.cond.notify_all()


class SseBridge(Bridge):
    """Мост агента в веб: durable-события пишутся в журнал сессии, всё уходит в эфир."""

    def __init__(self, run):
        Bridge.__init__(self)
        self.run = run

    def emit(self, event):
        if isinstance(event, dict) and event.get("type") not in TRANSIENT:
            try:
                session_mod.event(self.run.sid, event)
            except Exception:
                pass
        self.run.broadcast(event)


_DNS_PROBE = {"value": None, "at": 0.0, "busy": False, "lock": threading.Lock()}
_DNS_PROBE_TTL = 60.0


def cached_dns_probe():
    now = time.time()
    if _DNS_PROBE["value"] is not None and now - _DNS_PROBE["at"] < _DNS_PROBE_TTL:
        return _DNS_PROBE["value"]

    def _refresh():
        try:
            val = {"ok": True, "ip": dnsfix.resolve("html.duckduckgo.com")}
        except Exception as exc:
            val = {"ok": False, "error": str(exc)}
        with _DNS_PROBE["lock"]:
            _DNS_PROBE["value"] = val
            _DNS_PROBE["at"] = time.time()
            _DNS_PROBE["busy"] = False

    with _DNS_PROBE["lock"]:
        if _DNS_PROBE["value"] is not None and now - _DNS_PROBE["at"] < _DNS_PROBE_TTL:
            return _DNS_PROBE["value"]
        if not _DNS_PROBE["busy"]:
            _DNS_PROBE["busy"] = True
            t = threading.Thread(target=_refresh, daemon=True)
            t.start()
        else:
            t = None
    if _DNS_PROBE["value"] is None and t is not None:
        t.join(timeout=1.5)
    return _DNS_PROBE["value"] or {"ok": True, "ip": "cached"}


def cached_provider_status(cfg, force=False):
    now = time.time()
    prov_name = cfg.get("provider")
    base_url = ((cfg.get("providers") or {}).get(prov_name) or {}).get("base_url")
    pkey = (prov_name, base_url, cfg.get("model"))
    if not force and _PROBE["value"] is not None and _PROBE.get("key") == pkey and now - _PROBE["at"] < _PROBE_TTL:
        return _PROBE["value"]

    # Stale-while-revalidate when same provider/base_url already has a cached value:
    # refresh in background so /api/state never stalls on subprocess or TCP timeouts!
    if not force and _PROBE["value"] is not None and _PROBE.get("key") and _PROBE["key"][:2] == pkey[:2]:
        with _PROBE["lock"]:
            if not _PROBE.get("busy"):
                _PROBE["busy"] = True
                cfg_snap = dict(cfg)

                def _bg_probe():
                    try:
                        val = provider_status(cfg_snap)
                        with _PROBE["lock"]:
                            _PROBE["value"] = val
                            _PROBE["key"] = pkey
                            _PROBE["at"] = time.time()
                    finally:
                        with _PROBE["lock"]:
                            _PROBE["busy"] = False

                threading.Thread(target=_bg_probe, daemon=True, name="lh-probe-bg").start()
            return _PROBE["value"]

    with _PROBE["lock"]:
        if not force and _PROBE["value"] is not None and _PROBE.get("key") == pkey and time.time() - _PROBE["at"] < _PROBE_TTL:
            return _PROBE["value"]
        value = provider_status(cfg)
        _PROBE["value"] = value
        _PROBE["key"] = pkey
        _PROBE["at"] = time.time()
        return value


def _lms_snapshot():
    with LMS_LOCK:
        return {k: (list(v) if isinstance(v, list) else v) for k, v in LMS_JOB.items()}


def _lms_line(job, text):
    import re
    clean = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", str(text or ""))
    for chunk in clean.replace("\r", "\n").split("\n"):
        chunk = chunk.strip()
        if not chunk:
            continue
        # Схлопываем повторяющиеся кадры спиннера Loading ... % в одну живую строку
        if job["lines"] and chunk.startswith("Loading ") and job["lines"][-1].startswith("Loading "):
            job["lines"][-1] = chunk[:400]
        else:
            job["lines"].append(chunk[:400])
    del job["lines"][:-80]


_LAN_IP = {"value": "", "at": 0.0, "lock": threading.Lock()}
_LAN_IP_TTL = 15.0

# виртуальные адаптеры: их адрес не откроется с телефона в той же Wi-Fi
_VIRTUAL_IFACES = ("vethernet", "wsl", "hyper-v", "virtualbox", "vmware", "loopback", "bluetooth",
                   "throne", "zero", "zerotier", "radmin", "tailscale", "hamachi", "vpn", "tun", "tap",
                   "docker", "br-", "utun", "wg", "wireguard", "npcap", "teredo", "isatap")


def _lan_candidates():
    """Приватные IPv4 с метрикой «насколько похоже на домашнюю сеть»."""
    import ipaddress
    import socket
    try:
        import psutil
    except Exception:
        return []
    stats = {}
    try:
        stats = psutil.net_if_stats()
    except Exception:
        pass
    found = []
    for name, addrs in psutil.net_if_addrs().items():
        low = name.lower()
        st = stats.get(name)
        if st is not None and not st.isup:
            continue
        if any(bad in low for bad in _VIRTUAL_IFACES):
            continue
        for a in addrs:
            if a.family != socket.AF_INET or not a.address:
                continue
            try:
                ip = ipaddress.ip_address(a.address)
            except ValueError:
                continue
            if not ip.is_private or ip.is_loopback or ip.is_link_local:
                continue
            text = str(ip)
            score = 100
            if text.startswith("192.168."):
                score = 0
            elif text.startswith("10."):
                score = 10
            elif text.startswith("172."):
                score = 20
            if any(word in low for word in ("wi-fi", "wifi", "wlan", "ethernet", "eth")):
                score -= 5
            found.append((score, text))
    found.sort()
    return [ip for _, ip in found]


def get_lan_ip():
    with _LAN_IP["lock"]:
        if _LAN_IP["value"] and time.time() - _LAN_IP["at"] < _LAN_IP_TTL:
            return _LAN_IP["value"]
        candidates = _lan_candidates()
        ip = candidates[0] if candidates else ""
        if not ip:
            # UDP-трюк знает только маршрут наружу: VPN-адаптер может оказаться первым
            try:
                import socket
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.connect(("8.8.8.8", 80))
                ip = s.getsockname()[0]
                s.close()
            except Exception:
                ip = "127.0.0.1"
        _LAN_IP["value"] = ip
        _LAN_IP["at"] = time.time()
        return ip


def is_allowed_client(addr, cfg):
    """Loopback всегда; при lan_access — только приватные адреса (LAN/VPN), не интернет."""
    addr = str(addr or "")
    if addr.startswith("::ffff:"):
        addr = addr[7:]
    if addr in ("127.0.0.1", "::1", "localhost"):
        return True
    if not cfg.get("lan_access", False):
        return False
    try:
        import ipaddress
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    # LAN, VPN и link-local: всё, что не является публичным адресом интернета
    return not ip.is_global


def make_qr_svg(url):
    try:
        import io
        import qrcode
        import qrcode.image.svg
        factory = qrcode.image.svg.SvgPathImage
        img = qrcode.make(url, image_factory=factory, box_size=6)
        buf = io.BytesIO()
        img.save(buf)
        return buf.getvalue().decode("utf-8")
    except Exception:
        return ""


def lms_cli(cfg):
    return lms_mod.cli_path(cfg)


def lms_state(cfg):
    """Две плашки LM Studio: что в памяти (ps) и что на диске (ls --json) + оценка совместимости."""
    cfg = dict(cfg, provider="lmstudio")
    base, alive, err = "", False, ""
    try:
        client = llm_mod.LLM(cfg)
        base = client.base
        alive = client.alive()
    except Exception as exc:
        err = str(exc)[:200]
    disk, disk_err = lms_mod.disk_models(cfg)
    loaded, ps_err = lms_mod.loaded_models(cfg)
    hw = sizing_mod.get_hardware_profile()
    ctx_len = normalize_context(cfg.get("lms_context_length") or cfg.get("context_tokens"), 8192)
    gpu_def = cfg.get("lms_gpu_offload", "max")
    kv_def = cfg.get("lms_kv_quant", "f16")
    enriched_disk = []
    for m in (disk or []):
        em = sizing_mod.enrich_model_item(m, context_length=ctx_len, hw=hw)
        if isinstance(em, dict):
            em["saved_preset"] = lms_mod.read_model_load_preset(m.get("path") or m.get("modelKey"), cfg)
        enriched_disk.append(em)
    enriched_loaded = [sizing_mod.enrich_model_item(m, context_length=m.get("contextLength") or ctx_len, hw=hw)
                       for m in (loaded or [])]
    runtimes = lms_mod.list_runtimes(cfg)
    defaults = {
        "context_length": ctx_len,
        "gpu_offload": gpu_def,
        "parallel": as_int(cfg.get("lms_parallel"), 1, 1, 16),
        "flash_attention": bool(cfg.get("lms_flash_attention", True)),
        "kv_quant": str(kv_def or "f16"),
        "eval_batch_size": as_int(cfg.get("lms_eval_batch"), 512, 32, 8192),
        "ttl": as_int(cfg.get("lms_ttl"), 0, 0, 864000),
    }
    return {"base": base, "alive": alive, "disk": enriched_disk, "loaded": enriched_loaded,
            "hardware": hw, "runtimes": runtimes, "defaults": defaults,
            "error": err or disk_err or ps_err or "", "job": _lms_snapshot()}


def start_lms_job(kind, args, timeout=3600, after_ok=None):
    cli = lms_cli(load())
    if not cli:
        return {"ok": False, "error": "lms.exe не найден (config providers.lmstudio.lms_cli)"}
    with LMS_LOCK:
        if LMS_JOB.get("running"):
            return {"ok": False, "error": "уже выполняется: %s" % LMS_JOB.get("kind"), "job": _lms_snapshot()}
        LMS_JOB.update({"id": "%s-%d" % (kind, int(time.time())), "kind": kind, "status": "running",
                        "lines": [], "started": time.time(), "ended": None, "running": True, "rc": None})
    flags = 0x08000000 if os.name == "nt" else 0

    def runner():
        try:
            proc = subprocess.Popen([cli] + list(args), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    creationflags=flags)
            deadline = time.time() + timeout
            for raw in proc.stdout:
                _lms_line(LMS_JOB, raw.decode("utf-8", "replace"))
                if time.time() > deadline:
                    proc.kill()
                    _lms_line(LMS_JOB, "таймаут %s с — убил процесс" % timeout)
                    break
            rc = proc.wait(timeout=30)
            if rc == 0 and callable(after_ok):
                try:
                    after_ok()
                except Exception:
                    pass
            with LMS_LOCK:
                LMS_JOB["rc"] = rc
                LMS_JOB["status"] = "done" if rc == 0 else "failed (код %s)" % rc
                LMS_JOB["ended"] = time.time()
                LMS_JOB["running"] = False
        except Exception as exc:
            with LMS_LOCK:
                LMS_JOB["status"] = "упал: %s" % exc
                LMS_JOB["ended"] = time.time()
                LMS_JOB["running"] = False
        finally:
            lms_mod.invalidate()
            with _PROBE["lock"]:
                _PROBE["at"] = 0.0

    threading.Thread(target=runner, daemon=True).start()
    return {"ok": True, "job": _lms_snapshot()}


def _freellmapi_module():
    mod = plugins.get_module("freellmapi")
    if mod is None:
        try:
            plugins.scan()
            mod = plugins.get_module("freellmapi")
        except Exception:
            mod = None
    return mod


def _click_qa_module():
    mod = plugins.get_module("click_qa")
    if mod is None:
        try:
            plugins.scan()
            mod = plugins.get_module("click_qa")
        except Exception:
            mod = None
    return mod


def provider_status(cfg):
    """Модели для выпадающего списка: API + скачанные на диск (JIT загрузит их по запросу)."""
    client = llm_mod.LLM(cfg)
    base = client.base
    prov = cfg.get("provider")
    api_models, alive, err = [], False, ""
    fmod = _freellmapi_module() if prov == "freellmapi" else None
    if prov == "freellmapi" and fmod is not None:
        try:
            api_models = client.models()
            entries = fmod._collect_entries(cfg)
            gw = fmod._detect_upstream_gateway(cfg)
            alive = bool(entries or gw.get("alive"))
            if not alive:
                err = "Нет бесплатных API-ключей — добавьте ключ Groq, Cerebras, Gemini или OpenRouter"
        except Exception as exc:
            err = str(exc)[:300]
    else:
        try:
            api_models = client.models()
            alive = True
        except Exception as exc:
            err = str(exc)[:300]
    chat = [m for m in api_models if m and "embedding" not in m.lower()]
    disk = []
    loaded_list = []
    ollama_models = []
    ollama_running = []
    if cfg.get("provider") == "lmstudio":
        try:
            disk, _disk_err = lms_mod.disk_models(cfg, timeout=8)
        except Exception:
            disk = []
        try:
            loaded_list, _ps_err = lms_mod.loaded_models(cfg, timeout=6)
        except Exception:
            loaded_list = []
    elif cfg.get("provider") == "ollama" and alive:
        try:
            ollama_models, ollama_running = ollama_mgr.list_models_and_ps(cfg)
        except Exception:
            ollama_models, ollama_running = [], []
    model_meta = {}
    if ollama_models:
        run_by_name = {r["name"]: r for r in ollama_running}
        for om in ollama_models:
            key = om["name"]
            if "embed" in key.lower():
                continue
            if key not in chat:
                chat.append(key)
            r_hit = run_by_name.get(key)
            model_meta[key] = {
                "modelKey": key,
                "path": key,
                "displayName": key,
                "maxContextLength": (r_hit.get("context_length") if r_hit else 0) or 32768,
                "sizeBytes": om.get("size_bytes") or 0,
                "paramsString": om.get("parameter_size") or "",
                "quantization": om.get("quantization") or "",
                "vision": any(h in key.lower() for h in vision_mod.VISION_HINTS),
                "trainedForToolUse": True,
                "loaded": bool(r_hit),
                "loadedContextLength": r_hit.get("context_length") if r_hit else None,
                "vramMb": r_hit.get("vram_mb") if r_hit else 0.0,
                "gpuOffloadPct": r_hit.get("gpu_offload_pct") if r_hit else 0,
            }
    for item in disk:
        key = lms_mod.model_key(item)
        if not key or item.get("type") == "embedding" or "embedding" in key.lower():
            continue
        if key not in chat:
            chat.append(key)
        q_obj = item.get("quantization")
        q_str = q_obj.get("name") if isinstance(q_obj, dict) else str(q_obj or "")
        model_meta[key] = {
            "modelKey": key,
            "path": item.get("path") or key,
            "displayName": item.get("displayName") or key,
            "maxContextLength": item.get("maxContextLength") or 32768,
            "sizeBytes": item.get("sizeBytes") or 0,
            "paramsString": item.get("paramsString") or "",
            "quantization": q_str,
            "vision": bool(item.get("vision")),
            "trainedForToolUse": bool(item.get("trainedForToolUse")),
            "loaded": False,
            "loadedContextLength": None,
        }
    for litem in (loaded_list or []):
        if not lms_mod._chat_model(litem):
            continue
        for cand_key, meta in model_meta.items():
            if not meta.get("loaded") and any(lms_mod._match_alias(litem.get(k), cand_key)
                    for k in ("identifier", "modelKey", "path", "id", "displayName", "indexedModelIdentifier")):
                meta["loaded"] = True
                meta["loadedContextLength"] = litem.get("contextLength")
                meta["identifier"] = litem.get("identifier") or cand_key
        # Each API instance can have its own identifier and context. Keep them
        # separately selectable instead of overwriting one disk-model entry.
        lk = litem.get("identifier") or lms_mod.model_key(litem)
        if lk and lk not in model_meta and "embedding" not in lk.lower():
            q_obj = litem.get("quantization")
            model_meta[lk] = {
                "modelKey": lms_mod.model_key(litem),
                "path": litem.get("path") or lk,
                "displayName": litem.get("displayName") or lk,
                "maxContextLength": litem.get("maxContextLength") or litem.get("contextLength") or 32768,
                "sizeBytes": litem.get("sizeBytes") or 0,
                "paramsString": litem.get("paramsString") or "",
                "quantization": q_obj.get("name") if isinstance(q_obj, dict) else str(q_obj or ""),
                "vision": bool(litem.get("vision")),
                "trainedForToolUse": bool(litem.get("trainedForToolUse")),
                "loaded": True,
                "loadedContextLength": litem.get("contextLength"),
                "identifier": litem.get("identifier") or lk,
            }
        if lk and lk not in chat:
            chat.append(lk)
    current = cfg.get("model")
    if current and current not in chat and "embedding" not in current.lower():
        chat.insert(0, current)
    vision_models = []
    for m in chat:
        low = m.lower()
        flagged = bool((model_meta.get(m) or {}).get("vision"))
        for item in disk:
            if not item.get("vision"):
                continue
            mk = lms_mod.model_key(item).lower()
            if mk and (mk == low or mk in low or low in mk):
                flagged = True
                break
        if flagged or any(h in low for h in vision_mod.VISION_HINTS):
            vision_models.append(m)
    ok = alive if prov == "freellmapi" else (alive or bool(chat))
    out = {"ok": ok, "label": client.label, "base": base, "alive": alive,
           "models": chat, "current": current, "vision_models": vision_models,
           "model_meta": model_meta, "error": "" if ok else err}
    if prov == "freellmapi" and fmod is not None:
        try:
            out["freellmapi"] = fmod._tool_status(cfg, {})
        except Exception:
            pass
    return out


def autostart_ollama(cfg):
    """Start the configured daemon in either server mode, without loading a model."""
    provider = (cfg.get("providers") or {}).get("ollama") or {}
    if cfg.get("provider") != "ollama" or not provider.get("autostart", True):
        return None
    thread = threading.Thread(target=ollama_mgr.start_server, args=(cfg, 12.0),
                              name="LH-ollama-start", daemon=True)
    thread.start()
    return thread


def ensure_provider(cfg, wait=45.0):
    """Разбудить провайдера: для Ollama — быстрый headless `ollama serve` (~25 МБ ОЗУ),
    для LM Studio — GUI через explorer + lms server start."""
    status = provider_status(cfg)
    if status["alive"]:
        return status
    if cfg.get("provider") == "ollama":
        ollama_mgr.start_server(cfg, wait=min(float(wait or 15.0), 18.0))
        _invalidate_probe()
        return provider_status(cfg)
    prov = cfg["providers"][cfg["provider"]]
    if not prov.get("autostart"):
        return status
    exe = prov.get("exe")
    if exe and os.path.exists(exe):
        try:
            if os.name == "nt":
                subprocess.Popen(["explorer.exe", exe])
            else:
                subprocess.Popen([exe])
        except Exception:
            pass
    cli_tried = False
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(1.5)
        status = provider_status(cfg)
        if status["alive"]:
            return status
        if not cli_tried and cfg.get("provider") == "lmstudio" and time.time() > deadline - wait / 2:
            cli_tried = True
            threading.Thread(target=lms_mod.server_start, args=(cfg, 20), daemon=True).start()
    return provider_status(cfg)


def bind_address(cfg=None):
    cfg = load() if cfg is None else cfg
    host = "0.0.0.0" if cfg.get("lan_access", False) else cfg.get("host", "127.0.0.1")
    return host, int(cfg.get("port", 7788))


def _active_workspace(cfg):
    """Возвращает путь активного рабочего пространства, либо '' если выбран общий режим без пространства."""
    if not cfg.get("workspace_enabled", False):
        return ""
    return session_mod.normalize_ws(cfg.get("workspace") or "")


def _collect_workspaces(cfg, sessions=None):
    """Собирает список рабочих пространств из config.json + активного workspace + существующих сессий."""
    active_ws = _active_workspace(cfg)
    active_key = os.path.normcase(active_ws) if active_ws else ""
    seen = {}
    order = []

    def _add(raw_p, raw_name=""):
        p = session_mod.normalize_ws(raw_p)
        if not p:
            return
        k = os.path.normcase(p)
        label = str(raw_name or "").strip() or session_mod.workspace_label(p)
        if k not in seen:
            seen[k] = {
                "path": p,
                "name": label,
                "exists": os.path.isdir(p),
                "active": k == active_key,
            }
            order.append(k)
        elif raw_name and str(raw_name).strip():
            seen[k]["name"] = str(raw_name).strip()

    for item in (cfg.get("workspaces") or []):
        if isinstance(item, dict):
            _add(item.get("path"), item.get("name"))
        elif isinstance(item, str):
            _add(item)
    if active_ws:
        _add(active_ws)
    for row in (sessions if sessions is not None else session_mod.list_sessions()):
        if isinstance(row, dict) and row.get("workspace"):
            _add(row.get("workspace"), row.get("workspace_name") or "")

    return [seen[k] for k in order]


def make_server(cfg=None, handler=None):
    host, port = bind_address(cfg)
    srv = ThreadingHTTPServer((host, port), handler or Handler)
    srv.daemon_threads = True
    return srv


def register_restarter(fn):
    with _RESTARTER_LOCK:
        _RESTARTER["fn"] = fn


def request_restart():
    """Перезапустить приём соединений с новым адресом привязки.

    Обработчик уже отправил ответ; остановка старого сервера идёт в отдельном
    потоке с небольшой задержкой, чтобы ответ успел уйти клиенту.
    """
    _RESTART.set()
    with _RESTARTER_LOCK:
        fn = _RESTARTER["fn"]
    if fn is None:
        return False
    threading.Thread(target=fn, name="LH-restart", daemon=True).start()
    return True


_MAX_POST_BYTES = 50 * 1024 * 1024


def _json_response(handler, data, status=200, headers=None):
    raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
    extra_hdrs = dict(headers or {})
    if len(raw) >= 1024 and "gzip" in (handler.headers.get("Accept-Encoding") or "").lower():
        gz = gzip.compress(raw, compresslevel=4)
        if len(gz) < len(raw):
            raw = gz
            extra_hdrs["Content-Encoding"] = "gzip"
            extra_hdrs["Vary"] = "Accept-Encoding"
    try:
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(raw)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("Referrer-Policy", "no-referrer")
        for hk, hv in extra_hdrs.items():
            handler.send_header(hk, str(hv))
        handler.end_headers()
        handler.wfile.write(raw)
    except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError):
        pass


_REMOTE_PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>LocalHarness</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b0f17;
color:#e8eefc;font:15px/1.5 system-ui,Segoe UI,sans-serif;padding:24px}
.box{max-width:420px;background:#131a26;border:1px solid #24314a;border-radius:18px;padding:26px}
h1{font-size:18px;margin:0 0 10px}p{margin:0;color:#9fb0cc}
code{color:#8fd0ff}</style>
<div class="box"><h1>%s</h1><p>%s</p></div></html>"""


def _remote_denied(handler, detail):
    body = _REMOTE_PAGE % ("Нужен код доступа", detail)
    payload = body.encode("utf-8")
    handler.send_response(401)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Robots-Tag", "noindex")
    handler.send_header("Content-Length", str(len(payload)))
    handler.end_headers()
    handler.wfile.write(payload)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if not is_allowed_client(self.client_address[0], load()):
            _json_response(self, {"ok": False, "error": "доступ с этого адреса запрещён"}, 403)
            return

        tunneled = remote.is_tunnel(self.headers)
        if tunneled and path != "/api/remote/claim" and not remote.authorized(self.headers):
            _remote_denied(self, "Открой сайт подключения и введи временный код из раздела "
                                 "«Удалённый доступ» — без него интернет-запросы закрыты.")
            return

        if path == "/api/remote/claim":
            self.serve_remote_claim(query.get("rt", [""])[0])
            return

        if path == "/api/remote/status":
            _json_response(self, remote.status())
            return

        if path == "/api/state":
            cfg = load()
            force_probe = query.get("refresh", ["0"])[0] in ("1", "true", "yes")
            ps = cached_provider_status(cfg, force=force_probe)
            dns_probe = cached_dns_probe()
            pl = plugins.status()
            tools_list = [spec["name"] for spec in schemas.entries(cfg.get("tool_profile", "core"), cfg)]
            meta_map = (ps.get("model_meta") or {}) if isinstance(ps, dict) else {}
            lms_loaded = [k for k, m in meta_map.items() if isinstance(m, dict) and m.get("loaded")]
            lan_ip = get_lan_ip()
            port = int(cfg.get("port", 7788))
            sess_rows = session_mod.list_sessions()
            fmod = _freellmapi_module()
            freellm_summary = None
            if fmod is not None:
                def _build_fl_summary():
                    try:
                        fl_models = [m.get("id") for m in fmod._available_proxy_models(cfg, include_live=False) if m.get("id")]
                        fl_pool = fmod._load_pool()
                        fl_entries = fmod._collect_entries(cfg)
                        fl_usage = fl_pool.get("usage") or {}
                        fl_tov = (
                            (ps.get("freellmapi") or {}).get("token_overview")
                            if isinstance(ps, dict) and isinstance(ps.get("freellmapi"), dict)
                            else None
                        ) or fmod._compute_token_overview(cfg, gw_info={"alive": False}, entries=fl_entries, usage_obj=fl_usage)
                        return {
                            "enabled": True,
                            "keys_count": len(fl_entries),
                            "models": fl_models,
                            "selected_model": (cfg.get("model") if cfg.get("provider") == "freellmapi" else (cfg.get("provider_models") or {}).get("freellmapi")) or "auto",
                            "last_route": fmod.get_last_route(),
                            "usage": fl_usage,
                            "usage_by_model": fmod._usage_by_model_rows(fl_usage),
                            "token_overview": fl_tov,
                            "local_key_sync": (not tunneled and self.client_address[0] in ("127.0.0.1", "::1") and local_sync_mod.is_enabled(cfg)),
                        }
                    except Exception:
                        return None
                fl_key = ("freellm_summary", cfg.get("provider"), cfg.get("model"), bool((cfg.get("local_key_sync") or {}).get("enabled")), bool(tunneled))
                freellm_summary = _micro_cached(fl_key, 1.5, _build_fl_summary)
            mem_count = _micro_cached("mem_count", 2.0, lambda: len(mem_mod.list_facts()))
            rag_st = _micro_cached("rag_status", 2.0, rag_mod.status)
            edge_avail = _micro_cached("edge_tts", 30.0, voice_mod.edge_tts_available)
            lms_rt = _micro_cached("lms_runtimes", 10.0, lambda: lms_mod.list_runtimes(cfg)) if cfg.get("provider") == "lmstudio" else None
            lms_installed = _micro_cached(
                "lms_installed",
                30.0,
                lambda: bool(
                    os.path.isfile(str(((cfg.get("providers") or {}).get("lmstudio") or {}).get("exe") or ""))
                    or lms_mod.cli_path(cfg)
                ),
            )
            visible_providers = {
                k: v["label"]
                for k, v in cfg["providers"].items()
                if k != "lmstudio" or lms_installed or cfg.get("provider") == "lmstudio"
            }
            _json_response(self, {
                "version": LOCALHARNESS,
                "uptime": int(time.time() - STARTED),
                "provider": cfg["provider"],
                "providers": visible_providers,
                "lms_installed": lms_installed,
                "provider_models": cfg.get("provider_models") or {},
                "model": cfg.get("model"),
                "freellmapi": freellm_summary,
                "tool_profile": cfg.get("tool_profile"),
                "tool_protocol": cfg.get("tool_protocol"),
                "permissions": cfg.get("permissions", {"mode": "auto"}),
                "max_steps": cfg.get("max_steps"),
                "goal_rounds": cfg.get("goal_rounds", 10),
                "quiet_bg_mode": bool(cfg.get("quiet_bg_mode", False)),
                "quiet_max_temp": as_int(cfg.get("quiet_max_temp", 68), 68, 45, 90),
                "quiet_max_load": as_int(cfg.get("quiet_max_load", 40), 40, 10, 100),
                "context_tokens": cfg.get("context_tokens"),
                "lms_context_length": cfg.get("lms_context_length"),
                "lms_gpu_offload": cfg.get("lms_gpu_offload", "max"),
                "lms_parallel": cfg.get("lms_parallel", 1),
                "lms_flash_attention": cfg.get("lms_flash_attention", True),
                "lms_kv_quant": cfg.get("lms_kv_quant", "f16"),
                "lms_eval_batch": cfg.get("lms_eval_batch", 512),
                "lms_ttl": cfg.get("lms_ttl"),
                "lms_runtimes": lms_rt,
                "workspace": _active_workspace(cfg),
                "workspace_enabled": bool(cfg.get("workspace_enabled", False)),
                "workspaces": _collect_workspaces(cfg, sess_rows),
                "system_prompt": cfg.get("system_prompt", ""),
                "search_searxng": cfg.get("search_searxng", False),
                "search_searxng_url": cfg.get("search_searxng_url", "http://127.0.0.1:8080"),
                "search_obscura": cfg.get("search_obscura", False),
                "obscura_path": cfg.get("obscura_path", ""),
                "obscura_cdp": cfg.get("obscura_cdp", "http://127.0.0.1:9223"),
                "obscura_status": _obscura_status_safe(cfg),
                "memory_enabled": cfg.get("memory_enabled", False),
                "memory_facts_count": mem_count,
                "image_gen_enabled": cfg.get("image_gen_enabled", False),
                "comfyui_url": cfg.get("comfyui_url", "http://127.0.0.1:8188"),
                "lan_access": cfg.get("lan_access", False),
                "lan_ip": lan_ip,
                "lan_url": "http://%s:%d" % (lan_ip, port),
                "game_failsafe": cfg.get("game_failsafe", True),
                "virustotal_enabled": bool(cfg.get("virustotal_api_key")),
                "sessions": sess_rows,
                "tools": tools_list,
                "plugins": pl,
                "provider_status": ps,
                "lms_loaded": lms_loaded,
                "model_loaded": bool(lms_loaded),
                "dns_probe": dns_probe,
                "gpu_thermal": thermal_mod.get_thermal_status(cfg),
                "theme": cfg.get("theme", "dark"),
                "persona": cfg.get("persona", "default"),
                "personas": schemas.PERSONAS,
                "toast_notifications": cfg.get("toast_notifications", True),
                "rag": rag_st,
                "mcp_servers": mcp_mod.list_servers(cfg).get("servers", []),
                "voice": {
                    "engine": cfg.get("voice_engine", "auto"),
                    "xtts_url": cfg.get("voice_xtts_url", "http://127.0.0.1:8020"),
                    "edge_available": edge_avail,
                    "voice_preset": cfg.get("voice_preset", "ru_female_warm"),
                    "voice_language": cfg.get("voice_language", "ru"),
                    "voice_speed": cfg.get("voice_speed", 1.0),
                    "voice_pitch": cfg.get("voice_pitch", 0),
                    "voice_auto_speak": cfg.get("voice_auto_speak", False),
                    "presets": voice_mod.list_presets(cfg),
                },
            })
            return

        if path == "/api/model/readiness":
            _json_response(self, lms_mod.readiness(load()))
            return

        if path == "/api/thermal/status":
            force = query.get("force", ["1"])[0] not in ("0", "false", "no")
            _json_response(self, thermal_mod.get_thermal_status(load(), force=force))
            return

        if path == "/api/dashboard/history":
            try:
                mins = float(query.get("minutes", ["10"])[0])
            except (TypeError, ValueError):
                mins = 10.0
            mins = max(1.0, min(60.0, mins))
            _json_response(self, {
                "ok": True,
                "history": dashboard_mod.get_history(minutes=mins),
                "summary": dashboard_mod.get_summary(),
            })
            return

        if path == "/api/dashboard/latest":
            _json_response(self, dashboard_mod.get_latest())
            return

        if path == "/api/dashboard/processes":
            _json_response(self, dashboard_mod.get_top_processes())
            return

        if path == "/api/dashboard/export.csv":
            try:
                mins = float(query.get("minutes", ["60"])[0])
            except (TypeError, ValueError):
                mins = 60.0
            csv_bytes = dashboard_mod.export_csv(minutes=max(1.0, min(60.0, mins))).encode("utf-8-sig")
            stamp = time.strftime("%Y%m%d-%H%M%S")
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="localharness-telemetry-{stamp}.csv"')
            self.send_header("Content-Length", str(len(csv_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(csv_bytes)
            return

        if path == "/api/cluster/status":
            cfg = load()
            _json_response(self, cluster_mod.status(cfg, lan_ip=get_lan_ip(), port=int(cfg.get("port", 7788))))
            return

        if path == "/api/cluster/poll":
            wid = query.get("worker_id", [""])[0]
            try:
                wait = float(query.get("wait", ["2.0"])[0])
            except (TypeError, ValueError):
                wait = 2.0
            _json_response(self, cluster_mod.poll_task(wid, wait=wait))
            return

        if path == "/api/backup/export":
            inc_sess = query.get("sessions", ["1"])[0] != "0"
            inc_plug = query.get("plugins", ["1"])[0] != "0"
            inc_mem = query.get("memory", ["1"])[0] != "0"
            payload = backup_mod.export_profile(
                include_sessions=inc_sess, include_plugins=inc_plug, include_memory=inc_mem
            )
            stamp = time.strftime("%Y%m%d-%H%M")
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", 'attachment; filename="localharness-backup-%s.zip"' % stamp)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)
            return

        if path == "/api/scheduler/list":
            _json_response(self, scheduler_mod.list_tasks())
            return

        if path == "/api/update/check":
            force = query.get("force", ["0"])[0] in ("1", "true", "yes")
            _json_response(self, updater_mod.check_update(force=force))
            return

        if path == "/api/update/status":
            _json_response(self, updater_mod.download_status())
            return

        if path == "/api/notify/recent":
            _json_response(self, {"ok": True, "notifications": notify_mod.recent()})
            return

        if path == "/api/rag/status":
            _json_response(self, rag_mod.status())
            return

        if path == "/api/mcp/list":
            _json_response(self, mcp_mod.list_servers(load()))
            return

        if path == "/api/voice/status":
            _json_response(self, voice_mod.status(load()))
            return

        if path == "/api/voice/presets":
            _json_response(self, {"ok": True, "presets": voice_mod.list_presets(load())})
            return

        if path == "/api/train/status":
            _json_response(self, {
                **train_mod.job_status(),
                "datasets": train_mod.list_datasets().get("datasets", []),
                "local_models": train_mod.list_local_models().get("models", []),
                "presets": train_mod.PRESET_MODELS,
                "hf_datasets": train_mod.PRESET_HF_DATASETS,
                "chat_templates": train_mod.CHAT_TEMPLATES,
                "quant_types": train_mod.QUANT_TYPES,
                "llama_quantize_available": bool(train_mod.find_llama_tool("llama-quantize")),
            })
            return

        if path == "/api/train/local_models":
            _json_response(self, train_mod.list_local_models())
            return

        if path == "/api/train/dataset/preview":
            name = query.get("name", [""])[0]
            _json_response(self, train_mod.preview_dataset(name))
            return

        if path == "/api/train/env":
            force = query.get("force", ["0"])[0] in ("1", "true", "yes")
            _json_response(self, train_mod.env_status(force=force))
            return

        if path == "/api/train/datasets":
            _json_response(self, train_mod.list_datasets())
            return

        if path == "/api/desktop":
            from . import desktop
            _json_response(self, desktop.status())
            return

        if path == "/api/sessions/search":
            q_str = query.get("q", [""])[0]
            try:
                lim = int(query.get("limit", ["30"])[0])
            except ValueError:
                lim = 30
            _json_response(self, session_mod.search_sessions(q_str, limit=lim))
            return

        if path == "/api/diagnostics":
            cfg_d = load()
            fmod = _freellmapi_module()
            f_up = fmod._upstream_gateway_summary(cfg_d) if fmod else None
            pl_raw = plugins.status()
            pl_list = pl_raw.get("plugins") if isinstance(pl_raw, dict) else (pl_raw if isinstance(pl_raw, list) else [])
            pl_list = [p for p in (pl_list or []) if isinstance(p, dict)]
            _json_response(self, {
                "ok": True,
                "version": LOCALHARNESS,
                "uptime_sec": int(time.time() - STARTED),
                "python": sys.version.split()[0],
                "platform": sys.platform,
                "provider": cfg_d.get("provider"),
                "model": cfg_d.get("model"),
                "tool_profile": cfg_d.get("tool_profile"),
                "tool_protocol": cfg_d.get("tool_protocol"),
                "lan_access": bool(cfg_d.get("lan_access")),
                "sessions_count": len(session_mod.list_sessions()),
                "plugins_loaded": len([p for p in pl_list if p.get("enabled") and not p.get("error")]),
                "plugins_errors": [
                    {"file": p.get("file"), "error": p.get("error")}
                    for p in pl_list if p.get("error")
                ],
                "freellmapi": {
                    "enabled": bool(fmod),
                    "keys_count": len(fmod._collect_entries(cfg_d)) if fmod else 0,
                    "upstream_running": bool(f_up and f_up.get("running")),
                    "upstream_ready": bool(f_up and f_up.get("ready")),
                    "upstream_version": (f_up or {}).get("version", ""),
                },
                "memory_facts": len(mem_mod.list_facts()),
            })
            return

        if path == "/api/session/export":
            sid = query.get("session", [""])[0]
            fmt = query.get("format", ["md"])[0].strip().lower()
            if fmt == "json":
                data = session_mod.load(sid)
                if data is None:
                    _json_response(self, {"error": "no such session"}, 404)
                    return
                payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="%s.json"' % sid)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(payload)
                return
            text = session_mod.export_markdown(sid)
            if text is None:
                _json_response(self, {"error": "no such session"}, 404)
                return
            payload = text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/markdown; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="%s.md"' % sid)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(payload)
            return

        if path == "/api/history":
            sid = query.get("session", [""])[0]
            data = session_mod.load(sid)
            if not data:
                _json_response(self, {"error": "no such session"}, 404)
            else:
                with RUNS_LOCK:
                    run = RUNS.get(sid)
                data["running"] = bool(run and not run.finished)
                _json_response(self, data)
            return

        if path == "/api/events":
            sid = query.get("session", [""])[0]
            try:
                since = int(query.get("since", ["0"])[0])
            except ValueError:
                since = 0
            self.stream_events(sid, since)
            return

        if path == "/api/new":
            cfg = load()
            ws = session_mod.normalize_ws(query.get("workspace", [_active_workspace(cfg)])[0])
            reuse_empty = query.get("reuse", ["0"])[0] == "1"
            sid = None
            if reuse_empty:
                for row in session_mod.list_sessions(limit=10):
                    if not row.get("has_messages") and row.get("untitled") and os.path.normcase(row.get("workspace") or "") == os.path.normcase(ws or ""):
                        sid = row["id"]
                        break
            if not sid:
                sid = session_mod.create("", workspace=ws)
            _json_response(self, {"session": sid, "workspace": ws, "title": "Новый чат"})
            return

        if path == "/api/workspaces":
            cfg = load()
            _json_response(self, {
                "ok": True,
                "active": _active_workspace(cfg),
                "workspaces": _collect_workspaces(cfg),
            })
            return

        if path == "/api/plugins":
            _json_response(self, plugins.status())
            return

        if path == "/api/linger/status":
            _json_response(self, linger_mod.status(load()))
            return

        if path == "/api/plugins/catalog":
            _json_response(self, plugins.catalog())
            return

        if path == "/api/plugins/workshop":
            _json_response(self, plugins.workshop_catalog())
            return

        if path == "/api/plugins/workshop/code":
            plugin_id = query.get("id", [""])[0]
            _json_response(self, plugins.get_workshop_code(plugin_id))
            return

        if path == "/api/plugins/code":
            fname = os.path.basename(query.get("file", [""])[0])
            _json_response(self, plugins.get_plugin_code(fname))
            return

        if path == "/api/plugins/settings":
            fname = query.get("file", [""])[0]
            _json_response(self, plugins.get_plugin_settings(fname))
            return

        if path == "/api/freellmapi/v1/models":
            mod = _freellmapi_module()
            if not mod:
                _json_response(self, {"error": {"message": "freellmapi plugin is not enabled"}}, 404)
                return
            force = query.get("refresh", ["0"])[0].lower() in ("1", "true", "yes")
            _json_response(self, {"object": "list", "data": mod._available_proxy_models(load(), include_live=True, force_refresh=force)})
            return

        if path == "/api/freellmapi/status":
            mod = _freellmapi_module()
            if not mod:
                _json_response(self, {"ok": False, "error": "freellmapi plugin is not enabled"}, 404)
                return
            cfg_now = load()
            st = mod._tool_status(cfg_now, {})
            st["providers"] = mod.PROVIDERS_CATALOG
            st["strategies"] = list(mod.STRATEGIES)
            st["upstream"] = mod._upstream_gateway_summary(cfg_now, gw=st.get("upstream_gateway"))
            _json_response(self, st)
            return

        if path == "/api/freellmapi/models":
            mod = _freellmapi_module()
            if not mod:
                _json_response(self, {"ok": False, "error": "freellmapi plugin is not enabled"}, 404)
                return
            force = query.get("refresh", ["0"])[0].lower() in ("1", "true", "yes")
            items = mod._available_proxy_models(load(), include_live=True, force_refresh=force)
            if force:
                with _PROBE["lock"]:
                    _PROBE["at"] = 0.0
            _json_response(self, {
                "ok": True,
                "models": [m.get("id") for m in items if m.get("id")],
                "items": items,
                "last_route": mod.get_last_route(),
            })
            return

        if path == "/api/ollama/status":
            _json_response(self, ollama_mgr.status(load()))
            return

        if path == "/api/ollama/job":
            _json_response(self, {"ok": True, "job": ollama_mgr.job_snapshot()})
            return

        if path == "/api/click_qa/status":
            mod = _click_qa_module()
            cfg_now = load()
            default_dir = _active_workspace(cfg_now) or ROOT
            if not mod:
                _json_response(self, {
                    "ok": True,
                    "enabled": False,
                    "browser_found": False,
                    "browser_path": "",
                    "node_found": False,
                    "default_path": default_dir,
                    "last_report": {},
                })
                return
            b_path = mod._find_browser_bin()
            n_path = mod._find_node_bin()
            _json_response(self, {
                "ok": True,
                "enabled": True,
                "browser_found": bool(b_path),
                "browser_path": b_path,
                "node_found": bool(n_path),
                "node_path": n_path,
                "default_path": default_dir,
                "settings": mod._plugin_settings(cfg_now),
                "last_report": mod.get_last_report(),
            })
            return

        if path == "/api/freellmapi/usage":
            mod = _freellmapi_module()
            if not mod:
                _json_response(self, {"ok": False, "error": "freellmapi plugin is not enabled"}, 404)
                return
            cfg_now = load()
            st = mod._tool_status(cfg_now, {})
            _json_response(self, {
                "ok": True,
                "usage": st.get("usage") or {},
                "token_overview": st.get("token_overview") or {},
                "models": st.get("usage_by_model") or [],
                "keys_count": st.get("keys_count", 0),
                "cooling_down_count": st.get("cooling_down_count", 0),
                "keys": st.get("keys") or [],
                "last_route": st.get("last_route") or {},
                "router_url": st.get("router_url") or "",
                "upstream_gateway": st.get("upstream_gateway") or {},
                "upstream": mod._upstream_gateway_summary(cfg_now, gw=st.get("upstream_gateway")),
                "providers": mod.PROVIDERS_CATALOG,
                "strategies": list(mod.STRATEGIES),
                "local_key_sync": (not tunneled and self.client_address[0] in ("127.0.0.1", "::1") and local_sync_mod.is_enabled(cfg_now)),
            })
            return

        if path == "/api/plugins/download":
            fname = os.path.basename(query.get("file", [""])[0])
            code_path = os.path.join(plugins.PLUGIN_DIR, fname)
            if not os.path.isfile(code_path):
                code_path = os.path.join(plugins.WORKSHOP_DIR, fname)
            if not os.path.isfile(code_path):
                self.send_error(404, "File not found")
                return
            with open(code_path, "rb") as fh:
                data = fh.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/x-python; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/memory":
            _json_response(self, {"ok": True, "facts": mem_mod.list_facts()})
            return

        if path == "/api/comfyui/status":
            from . import comfyui
            _json_response(self, comfyui.status(load()))
            return

        if path == "/api/qrcode":
            cfg = load()
            lan_ip = get_lan_ip()
            port = int(cfg.get("port", 7788))
            url_to_encode = query.get("url", [""])[0] or ("http://%s:%d" % (lan_ip, port))
            svg_data = make_qr_svg(url_to_encode)
            if not svg_data:
                self.send_response(500)
                self.end_headers()
                return
            payload = svg_data.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)
            return

        if path == "/api/lms/state":
            _json_response(self, lms_state(load()))
            return

        if path == "/api/lms/runtimes":
            _json_response(self, lms_mod.list_runtimes(load()))
            return

        if path == "/api/lms/job":
            _json_response(self, _lms_snapshot())
            return

        if path == "/api/provider/start":
            try:
                wait = float(query.get("wait", ["45"])[0])
            except ValueError:
                wait = 45.0
            _json_response(self, ensure_provider(load(), wait))
            return

        if path == "/shot":
            self.serve_shot(query.get("path", [""])[0])
            return

        if path == "/api/files/status":
            cfg = load()
            lan_url = "http://%s:%d" % (get_lan_ip(), int(cfg.get("port", 7788)))
            try:
                _json_response(self, files_mod.pair_status(cfg, self.client_address[0], self.headers, lan_url=lan_url))
            except files_mod.FilesError as exc:
                _json_response(self, {"ok": False, "error": str(exc)}, exc.status)
            return

        if path == "/api/files/list":
            cfg = load()
            if not files_mod.authorized(self.client_address[0], self.headers, cfg, write=False):
                _json_response(self, {"ok": False, "error": "требуется код сопряжения редактора файлов"}, 401)
                return
            lroot = query.get("root", [""])[0] if files_mod.is_local(self.client_address[0]) else ""
            try:
                _json_response(self, files_mod.list_dir(cfg, query.get("path", [""])[0], local_root=lroot or None))
            except files_mod.FilesError as exc:
                _json_response(self, {"ok": False, "error": str(exc)}, exc.status)
            return

        if path == "/api/files/read":
            cfg = load()
            if not files_mod.authorized(self.client_address[0], self.headers, cfg, write=False):
                _json_response(self, {"ok": False, "error": "требуется код сопряжения редактора файлов"}, 401)
                return
            lroot = query.get("root", [""])[0] if files_mod.is_local(self.client_address[0]) else ""
            try:
                _json_response(self, files_mod.read_file(cfg, query.get("path", [""])[0], local_root=lroot or None))
            except files_mod.FilesError as exc:
                _json_response(self, {"ok": False, "error": str(exc)}, exc.status)
            return

        if path == "/api/files/search":
            cfg = load()
            if not files_mod.authorized(self.client_address[0], self.headers, cfg, write=False):
                _json_response(self, {"ok": False, "error": "требуется код сопряжения редактора файлов"}, 401)
                return
            lroot = query.get("root", [""])[0] if files_mod.is_local(self.client_address[0]) else ""
            try:
                _json_response(self, files_mod.search_files(cfg, query.get("q", [""])[0], local_root=lroot or None))
            except files_mod.FilesError as exc:
                _json_response(self, {"ok": False, "error": str(exc)}, exc.status)
            return

        if path == "/api/files/grep":
            cfg = load()
            if not files_mod.authorized(self.client_address[0], self.headers, cfg, write=False):
                _json_response(self, {"ok": False, "error": "требуется код сопряжения редактора файлов"}, 401)
                return
            lroot = query.get("root", [""])[0] if files_mod.is_local(self.client_address[0]) else ""
            case_s = query.get("case", ["0"])[0] in ("1", "true", "yes")
            try:
                _json_response(self, files_mod.search_in_files(
                    cfg,
                    query.get("q", [""])[0],
                    subdir=query.get("path", [""])[0],
                    case_sensitive=case_s,
                    local_root=lroot or None,
                ))
            except files_mod.FilesError as exc:
                _json_response(self, {"ok": False, "error": str(exc)}, exc.status)
            return

        if path in ("/", "/index.html"):
            self.serve_file("webui/index.html", "text/html")
            return
        if path in ("/worker", "/worker.html"):
            self.serve_file("webui/worker.html", "text/html")
            return
        if path in ("/files", "/files.html"):
            self.serve_file("webui/files.html", "text/html")
            return
        if path == "/app.js":
            self.serve_file("webui/app.js", "application/javascript")
            return
        if path == "/style.css":
            self.serve_file("webui/style.css", "text/css")
            return
        if path == "/favicon.ico":
            svg = (
                b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
                b'<rect width="32" height="32" rx="8" fill="#38bdf8"/>'
                b'<text x="16" y="21" text-anchor="middle" font-family="sans-serif" font-size="14" font-weight="800" fill="#0b0d12">LH</text>'
                b'</svg>'
            )
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(svg)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(svg)
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if not is_allowed_client(self.client_address[0], load()):
            _json_response(self, {"ok": False, "error": "доступ с этого адреса запрещён"}, 403)
            return
        if remote.is_tunnel(self.headers):
            if not remote.authorized(self.headers):
                _json_response(self, {"ok": False, "error": "нужен временный код доступа"}, 401)
                return
            origin = self.headers.get("Origin")
            if origin and urlparse(origin).netloc != (self.headers.get("Host") or ""):
                _json_response(self, {"ok": False, "error": "запрос с чужого источника"}, 403)
                return
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        if length < 0:
            _json_response(self, {"ok": False, "error": "некорректный Content-Length"}, 400)
            return
        if length > _MAX_POST_BYTES:
            _json_response(self, {"ok": False, "error": "слишком большое тело запроса (макс. 50 МБ)"}, 413)
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except ValueError:
            _json_response(self, {"ok": False, "error": "битый JSON в теле запроса"}, 400)
            return
        if not isinstance(body, dict):
            body = {}

        routes = {
            "/api/chat": self.handle_chat,
            "/api/respond": self.handle_respond,
            "/api/stop": self.handle_stop,
            "/api/session/delete": self.handle_session_delete,
            "/api/session/rename": self.handle_session_rename,
            "/api/session/workspace": self.handle_session_workspace,
            "/api/workspace/select": self.handle_workspace_select,
            "/api/workspace/remove": self.handle_workspace_remove,
            "/api/workspace/browse": self.handle_workspace_browse,
            "/api/desktop/autostart": self.handle_autostart,
            "/api/config": self.handle_config,
            "/api/plugins/toggle": self.handle_plugin_toggle,
            "/api/plugins/remove": self.handle_plugin_remove,
            "/api/plugins/install": self.handle_plugin_install,
            "/api/plugins/create": self.handle_plugin_create,
            "/api/plugins/publish": self.handle_plugin_publish,
            "/api/plugins/unpublish": self.handle_plugin_unpublish,
            "/api/plugins/test_tool": self.handle_plugin_test_tool,
            "/api/plugins/generate_ai": self.handle_plugin_generate_ai,
            "/api/plugins/workshop/install": self.handle_plugin_workshop_install,
            "/api/plugins/convert_repo": self.handle_plugin_convert_repo,
            "/api/plugins/virustotal": self.handle_plugin_virustotal,
            "/api/plugins/save_code": self.handle_plugin_save_code,
            "/api/plugins/settings": self.handle_plugin_save_settings,
            "/api/dashboard/reset": self.handle_dashboard_reset,
            "/api/lms/load": self.handle_lms_load,
            "/api/lms/unload": self.handle_lms_unload,
            "/api/lms/download": self.handle_lms_download,
            "/api/lms/import": self.handle_lms_import,
            "/api/lms/estimate": self.handle_lms_estimate,
            "/api/lms/runtime/select": self.handle_lms_runtime_select,
            "/api/lms/runtime/install": self.handle_lms_runtime_install,
            "/api/lms/vulkan_gpu_preset": self.handle_lms_vulkan_gpu_preset,
            "/api/remote/start": self.handle_remote_start,
            "/api/remote/stop": self.handle_remote_stop,
            "/api/remote/rotate": self.handle_remote_rotate,
            "/api/thermal/status": self.handle_thermal_status,
            "/api/thermal/cooldown/start": self.handle_thermal_cooldown_start,
            "/api/thermal/cooldown/cancel": self.handle_thermal_cooldown_cancel,
            "/api/thermal/unload": self.handle_thermal_unload,
            "/api/thermal/simulate": self.handle_thermal_simulate,
            "/api/cluster/register": self.handle_cluster_register,
            "/api/cluster/heartbeat": self.handle_cluster_heartbeat,
            "/api/cluster/unregister": self.handle_cluster_unregister,
            "/api/cluster/result": self.handle_cluster_result,
            "/api/cluster/benchmark": self.handle_cluster_benchmark,
            "/api/cluster/map": self.handle_cluster_map,
            "/api/cluster/scan": self.handle_cluster_scan,
            "/api/cluster/node/add": self.handle_cluster_node_add,
            "/api/cluster/node/toggle": self.handle_cluster_node_toggle,
            "/api/cluster/node/remove": self.handle_cluster_node_remove,
            "/api/cluster/llm_query": self.handle_cluster_llm_query,
            "/api/cluster/rpc/start": self.handle_cluster_rpc_start,
            "/api/cluster/rpc/stop": self.handle_cluster_rpc_stop,
            "/api/obscura/test": self.handle_obscura_test,
            "/api/backup/import": self.handle_backup_import,
            "/api/scheduler/add": self.handle_scheduler_add,
            "/api/scheduler/toggle": self.handle_scheduler_toggle,
            "/api/scheduler/delete": self.handle_scheduler_delete,
            "/api/scheduler/run": self.handle_scheduler_run,
            "/api/linger/install": self.handle_linger_install,
            "/api/linger/start": self.handle_linger_start,
            "/api/linger/stop": self.handle_linger_stop,
            "/api/linger/open": self.handle_linger_open,
            "/api/linger/save": self.handle_linger_save,
            "/api/update/download": self.handle_update_download,
            "/api/notify/test": self.handle_notify_test,
            "/api/rag/index": self.handle_rag_index,
            "/api/rag/search": self.handle_rag_search,
            "/api/rag/remove": self.handle_rag_remove,
            "/api/rag/clear": self.handle_rag_clear,
            "/api/mcp/add": self.handle_mcp_add,
            "/api/mcp/remove": self.handle_mcp_remove,
            "/api/mcp/toggle": self.handle_mcp_toggle,
            "/api/mcp/connect": self.handle_mcp_connect,
            "/api/voice/speak": self.handle_voice_speak,
            "/api/voice/sample/upload": self.handle_voice_sample_upload,
            "/api/voice/sample/delete": self.handle_voice_sample_delete,
            "/api/session/truncate": self.handle_session_truncate,
            "/api/chat/edit": self.handle_chat_edit,
            "/api/chat/regenerate": self.handle_chat_regenerate,
            "/api/train/install": self.handle_train_install,
            "/api/train/start": self.handle_train_start,
            "/api/train/stop": self.handle_train_stop,
            "/api/train/script": self.handle_train_script,
            "/api/train/dataset/from_sessions": self.handle_train_ds_sessions,
            "/api/train/dataset/append": self.handle_train_ds_append,
            "/api/train/dataset/delete": self.handle_train_ds_delete,
            "/api/train/dataset/import": self.handle_train_ds_import,
            "/api/train/dataset/synthesize": self.handle_train_ds_synthesize,
            "/api/train/autotune": self.handle_train_autotune,
            "/api/train/estimate": self.handle_train_estimate,
            "/api/train/eval": self.handle_train_eval,
            "/api/train/layers": self.handle_train_layers,
            "/api/train/hf/search": self.handle_train_hf_search,
            "/api/train/hf/download": self.handle_train_hf_download,
            "/api/train/quantize": self.handle_train_quantize,
            "/api/train/dataset/clean": self.handle_train_ds_clean,
            "/api/train/benchmark_gguf": self.handle_train_benchmark_gguf,
            "/api/files/pair": self.handle_files_pair,
            "/api/files/rotate": self.handle_files_rotate,
            "/api/files/config": self.handle_files_config,
            "/api/files/save": self.handle_files_save,
            "/api/files/mkdir": self.handle_files_mkdir,
            "/api/files/rename": self.handle_files_rename,
            "/api/files/delete": self.handle_files_delete,
            "/api/files/check": self.handle_files_check,
        }
        if path == "/api/new":
            cfg = load()
            ws = session_mod.normalize_ws(body.get("workspace")) if "workspace" in body else _active_workspace(cfg)
            sid = session_mod.create(str(body.get("title") or ""), workspace=ws)
            _json_response(self, {"session": sid, "workspace": ws, "title": str(body.get("title") or "") or "Новый чат"})
            return
        if path == "/api/memory/add":
            _json_response(self, mem_mod.add_fact(body.get("text")))
            return
        if path == "/api/memory/delete":
            _json_response(self, mem_mod.delete_fact(body.get("id")))
            return
        if path == "/api/memory/clear":
            _json_response(self, mem_mod.clear_facts())
            return
        if path == "/api/plugins/reload":
            plugins.scan(force=True)
            _json_response(self, plugins.status())
            return
        if path == "/api/freellmapi/v1/chat/completions":
            mod = _freellmapi_module()
            if not mod:
                _json_response(self, {"error": {"message": "freellmapi plugin is not enabled"}}, 404)
                return
            routed = mod._route_chat_completion(load(), body, try_gateway=True)
            if not routed.get("ok"):
                _json_response(
                    self,
                    {"error": {"message": routed.get("error") or "FreeLLMAPI failover failed"}},
                    400 if routed.get("no_keys") else 502,
                )
                return
            route_meta = {
                k: routed.get(k)
                for k in ("routed_via", "provider", "provider_name", "model", "raw_model", "strategy", "failovers")
                if routed.get(k) is not None
            }
            _json_response(
                self,
                routed["data"],
                headers={"X-FreeLLMAPI-Route": json.dumps(route_meta, ensure_ascii=False)},
            )
            return
        if path == "/api/freellmapi/keys":
            mod = _freellmapi_module()
            if not mod:
                _json_response(self, {"ok": False, "error": "freellmapi plugin is not enabled"}, 404)
                return
            res = mod._tool_keys(load(), body)
            if res.get("ok") and str(body.get("action") or "").lower() in ("add", "remove", "import_env"):
                with _PROBE["lock"]:
                    _PROBE["at"] = 0.0
            _json_response(self, res, 200 if res.get("ok") else 400)
            return
        if path == "/api/freellmapi/upstream":
            if remote.is_tunnel(self.headers) or self.client_address[0] not in ("127.0.0.1", "::1"):
                _json_response(self, {"ok": False, "error": "Управление локальным шлюзом :3001 доступно только локально"}, 403)
                return
            mod = _freellmapi_module()
            if not mod:
                _json_response(self, {"ok": False, "error": "freellmapi plugin is not enabled"}, 404)
                return
            act = str(body.get("action") or "check").strip().lower()
            res = mod.upstream_gateway_action(act, args=body, cfg=load())
            if res.get("ok") and act in ("start", "stop", "install_and_start", "sync_key", "set_prefer", "set_autostart"):
                with _PROBE["lock"]:
                    _PROBE["at"] = 0.0
            _json_response(self, res, 200 if res.get("ok") else 400)
            return
        if path == "/api/freellmapi/usage/reset":
            mod = _freellmapi_module()
            if not mod:
                _json_response(self, {"ok": False, "error": "freellmapi plugin is not enabled"}, 404)
                return
            usage = mod._reset_usage()
            with _PROBE["lock"]:
                _PROBE["at"] = 0.0
            _json_response(self, {"ok": True, "usage": usage, "models": []})
            return
        if path in ("/api/freellmapi/local/sync", "/api/freellmapi/local/open", "/api/freellmapi/local/clipboard"):
            cfg = load()
            if remote.is_tunnel(self.headers) or self.client_address[0] not in ("127.0.0.1", "::1") or not local_sync_mod.is_enabled(cfg):
                _json_response(self, {"ok": False, "error": "Локальная синхронизация доступна только локально и отключена по умолчанию"}, 403)
                return
            mod = _freellmapi_module()
            if not mod:
                _json_response(self, {"ok": False, "error": "freellmapi plugin is not enabled"}, 404)
                return
            if path == "/api/freellmapi/local/sync":
                res = local_sync_mod.sync_local_sources(cfg, mod)
                if res.get("ok"):
                    with _PROBE["lock"]:
                        _PROBE["at"] = 0.0
                _json_response(self, res, 200 if res.get("ok") else 400)
                return
            if path == "/api/freellmapi/local/open":
                res = local_sync_mod.open_provider_pages(body.get("providers") or [], mod)
                _json_response(self, res)
                return
            raw_clip = body.get("text") if isinstance(body.get("text"), str) else local_sync_mod.read_clipboard_text()
            hit = local_sync_mod.detect_key_in_text(raw_clip)
            if not hit:
                _json_response(self, {"ok": True, "found": False})
                return
            existing_ids = {e["id"] for e in mod._collect_entries(cfg)}
            kid = mod._key_id(hit["provider"], hit["api_key"])
            if kid in existing_ids:
                _json_response(self, {"ok": True, "found": True, "already_present": True, "provider": hit["provider"]})
                return
            added = mod._tool_keys(cfg, {"action": "add", **hit})
            if added.get("ok"):
                with _PROBE["lock"]:
                    _PROBE["at"] = 0.0
            _json_response(self, {
                "ok": bool(added.get("ok")),
                "found": True,
                "added": bool(added.get("ok")),
                "provider": added.get("provider") or hit["provider"],
                "masked_key": added.get("masked_key") or "",
                "total_keys": added.get("total_keys"),
                "error": added.get("error"),
            }, 200 if added.get("ok") else 400)
            return
        if path == "/api/ollama/turbo":
            res = ollama_mgr.apply_turbo_optimization(load(), stop_lmstudio=bool(body.get("stop_lmstudio", True)))
            _invalidate_probe()
            _json_response(self, res, 200 if res.get("ok") else 400)
            return
        if path == "/api/ollama/start":
            res = ollama_mgr.start_server(load(), wait=float(body.get("wait") or 12.0), restart=bool(body.get("restart", False)))
            _invalidate_probe()
            _json_response(self, res, 200 if res.get("ok") else 400)
            return
        if path == "/api/ollama/pull":
            res = ollama_mgr.pull_model_async(body.get("model"), load(), on_done=_invalidate_probe)
            _json_response(self, res, 200 if res.get("ok") else 400)
            return
        if path == "/api/ollama/load":
            with RUNS_LOCK:
                busy = any(not run.finished for run in RUNS.values())
            if busy:
                _json_response(self, {"ok": False, "error": "Сначала остановите текущую генерацию."}, 409)
                return
            cfg = load()
            mname = str(body.get("model") or "").strip()
            res = ollama_mgr.load_model(mname, cfg)
            if res.get("ok") and body.get("activate", True) and mname:
                cfg["provider"] = "ollama"
                cfg["model"] = mname
                cfg.setdefault("provider_models", {})["ollama"] = mname
                save(cfg)
            _invalidate_probe()
            _json_response(self, res, 200 if res.get("ok") else 400)
            return
        if path == "/api/ollama/profile":
            from . import ollama_tuning
            if not isinstance(body.get("profile"), dict):
                _json_response(self, {"ok": False, "error": "Нужен объект profile."}, 400)
                return
            with CONFIG_LOCK:
                cfg = load()
                cfg["ollama_load_profile"] = ollama_tuning.profile({"ollama_load_profile": body["profile"]})
                if "context_tokens" in body:
                    ctx = normalize_context(body["context_tokens"], cfg.get("context_tokens") or 8192)
                    cfg["context_tokens"] = cfg["lms_context_length"] = ctx
                save(cfg)
            _invalidate_probe()
            _json_response(self, {"ok": True, "profile": cfg["ollama_load_profile"],
                                  "options": ollama_tuning.load_options(cfg),
                                  "context_tokens": cfg["context_tokens"]})
            return
        if path == "/api/ollama/unload":
            res = ollama_mgr.unload_model(body.get("model", ""), load())
            _invalidate_probe()
            _json_response(self, res, 200 if res.get("ok") else 400)
            return
        if path == "/api/ollama/delete":
            res = ollama_mgr.delete_model(body.get("model", ""), load())
            _invalidate_probe()
            _json_response(self, res, 200 if res.get("ok") else 400)
            return
        if path == "/api/ollama/import_gguf":
            cfg = load()
            res = ollama_mgr.import_gguf_sync(body.get("path"), body.get("name", ""), cfg)
            if res.get("ok") and res.get("model"):
                cfg["provider"] = "ollama"
                cfg["model"] = res["model"]
                cfg.setdefault("provider_models", {})["ollama"] = res["model"]
                save(cfg)
            _invalidate_probe()
            _json_response(self, res, 200 if res.get("ok") else 400)
            return
        if path == "/api/click_qa/run":
            mod = _click_qa_module()
            if not mod:
                _json_response(self, {"ok": False, "error": "Плагин click_qa отключён или не установлен"}, 404)
                return
            cfg = load()
            action = str(body.get("action") or "full").strip().lower()
            call_args = {}
            for k in ("path", "url", "headless", "max_clicks", "click_delay_ms", "auto_fix", "use_ai", "allow_destructive"):
                if k in body and body[k] is not None:
                    call_args[k] = body[k]
            if action == "click":
                res = mod._tool_click_test(cfg, call_args)
            elif action == "scan":
                res = mod._tool_scan_project(cfg, call_args)
            elif action == "autofix":
                res = mod._tool_autofix(cfg, call_args)
            else:
                action = "full"
                res = mod._tool_full_check(cfg, call_args)
            if isinstance(res, dict):
                res.setdefault("action", action)
            _json_response(self, res, 200 if (isinstance(res, dict) and res.get("ok")) else 400)
            return
        if path == "/api/provider/start":
            try:
                wait = float(body.get("wait", 45))
            except (TypeError, ValueError):
                wait = 45.0
            _json_response(self, ensure_provider(load(), wait))
            return
        handler = routes.get(path)
        if handler:
            handler(body)
            return
        self.send_response(404)
        self.end_headers()

    def serve_file(self, rel_path, content_type):
        name = os.path.basename(rel_path)
        if getattr(sys, "frozen", False):
            exe_dir = os.path.dirname(os.path.abspath(sys.executable))
            bases = [os.path.join(exe_dir, "webui"), os.path.join(exe_dir, "harness", "webui")]
        else:
            bases = [os.path.join(ROOT, "harness", "webui"), os.path.join(ROOT, "webui")]
        for base in bases:
            path = os.path.join(base, name)
            if os.path.isfile(path):
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                cache_key = path
                with _STATIC_LOCK:
                    entry = _STATIC_CACHE.get(cache_key)
                    if not entry or entry[0] != st.st_mtime_ns or entry[1] != st.st_size:
                        with open(path, "rb") as fh:
                            raw_bytes = fh.read()
                        etag = 'W/"%x-%x"' % (st.st_mtime_ns, st.st_size)
                        gz_bytes = gzip.compress(raw_bytes, compresslevel=5) if len(raw_bytes) >= 512 else raw_bytes
                        entry = (st.st_mtime_ns, st.st_size, etag, raw_bytes, gz_bytes)
                        _STATIC_CACHE[cache_key] = entry
                _mt, _sz, etag, raw_bytes, gz_bytes = entry
                inm = (self.headers.get("If-None-Match") or "").strip()
                if inm and etag in inm:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    return
                use_gz = len(gz_bytes) < len(raw_bytes) and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
                payload = gz_bytes if use_gz else raw_bytes
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", content_type + "; charset=utf-8")
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("ETag", etag)
                    if use_gz:
                        self.send_header("Content-Encoding", "gzip")
                        self.send_header("Vary", "Accept-Encoding")
                    self.end_headers()
                    self.wfile.write(payload)
                except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError):
                    pass
                return
        self.send_response(404)
        self.end_headers()

    def serve_shot(self, raw):
        shots = os.path.realpath(os.path.join(DATA_DIR, "shots"))
        target = os.path.realpath(raw) if raw else ""
        if not target or not target.startswith(shots + os.sep) or not os.path.isfile(target):
            self.send_response(404)
            self.end_headers()
            return
        ctype = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".webp": "image/webp", ".gif": "image/gif"}.get(os.path.splitext(target)[1].lower(),
                                                                 "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with open(target, "rb") as fh:
            self.wfile.write(fh.read())

    def handle_chat(self, body):
        cfg = load()
        req_ws = session_mod.normalize_ws(body.get("workspace")) if "workspace" in body else None
        sid = body.get("session") or session_mod.create("", workspace=req_ws if req_ws is not None else _active_workspace(cfg))
        text = str(body.get("text") or "")
        image = body.get("image")
        images = [i for i in (body.get("images") or []) if i]
        if not text.strip() and not image and not images:
            _json_response(self, {"ok": False, "error": "пустой запрос"}, 400)
            return
        history = []
        sess_ws = _active_workspace(cfg)
        if body.get("session"):
            data = session_mod.load(sid)
            if data is None:
                _json_response(self, {"ok": False, "error": "no such session"}, 404)
                return
            history = data.get("messages") or []
            meta = data.get("meta") or {}
            if req_ws is not None:
                sess_ws = req_ws
                session_mod.set_workspace(sid, sess_ws)
            elif "workspace" in meta:
                sess_ws = session_mod.normalize_ws(meta.get("workspace") or "")
            elif not history and sess_ws:
                session_mod.set_workspace(sid, sess_ws)
        elif req_ws is not None:
            sess_ws = req_ws

        run_cfg = dict(cfg, workspace=sess_ws, workspace_enabled=bool(sess_ws))
        run = Run(sid)
        bridge = SseBridge(run)
        run.bridge = bridge
        agent = Agent(run_cfg, bridge, sid)
        is_goal = body.get("mode") == "goal" or bool(body.get("continue_goal"))
        criteria = str(body.get("criteria") or "")
        goal_objective = str(body.get("objective") or text)
        continue_goal = bool(body.get("continue_goal"))
        req_rounds = body.get("rounds")
        auto_goal_triggered = False
        if not is_goal:
            from .agent import detect_goal_intent
            detected = detect_goal_intent(text)
            if detected["is_goal"]:
                is_goal = True
                auto_goal_triggered = True
                goal_objective = detected["objective"] or text
                if not criteria and detected.get("criteria"):
                    criteria = detected["criteria"]

        def run_agent():
            if auto_goal_triggered:
                bridge.emit({"type": "notice", "text": "🎯 Режим цели активирован автоматически по вашему сообщению."})
            if is_goal:
                goal = {"objective": goal_objective, "criteria": criteria}
                if req_rounds is not None and req_rounds != "":
                    try:
                        goal["rounds"] = int(req_rounds)
                    except (TypeError, ValueError):
                        pass
                if continue_goal:
                    goal["continue_from"] = True
            else:
                goal = None
            dashboard_mod.record_session()
            try:
                agent.run(text, history=history, goal=goal, image=image, images=images)
            except Exception as exc:
                bridge.emit({"type": "error", "text": str(exc)})
                bridge.emit({"type": "done", "text": "Error: %s" % exc, "steps": 0, "protocol": "json",
                             "speed": {}, "rounds": 0})
            finally:
                dashboard_mod.record_session_end()

        run.thread = threading.Thread(target=run_agent, daemon=True)
        with RUNS_LOCK:
            if session_mod.load(sid) is None:
                _json_response(self, {"ok": False, "error": "no such session"}, 404)
                return
            existing = RUNS.get(sid)
            if existing and not existing.finished:
                _json_response(self, {"ok": False, "error": "прогон уже идёт — дождись ответа или нажми «стоп»"}, 409)
                return
            RUNS[sid] = run
            if len(RUNS) > 60:
                finished = [k for k, r in RUNS.items() if r.finished]
                for key in finished[:-40]:
                    RUNS.pop(key, None)
        run.thread.start()
        _json_response(self, {"ok": True, "session": sid})

    def handle_respond(self, body):
        sid = body.get("session")
        key = body.get("key")
        value = body.get("value")
        with RUNS_LOCK:
            run = RUNS.get(sid)
        if run and run.bridge.respond(key, value):
            _json_response(self, {"ok": True})
        else:
            _json_response(self, {"ok": False, "error": "no such pending request"}, 404)

    def handle_stop(self, body):
        sid = body.get("session")
        with RUNS_LOCK:
            run = RUNS.get(sid)
        if not run:
            _json_response(self, {"ok": False, "error": "no such run"}, 404)
            return
        run.bridge.request_stop()
        _json_response(self, {"ok": True})

    def handle_session_delete(self, body):
        sid = str(body.get("session") or "")
        with RUNS_LOCK:
            run = RUNS.get(sid)
            if run and (not run.finished or (run.thread and run.thread.is_alive())):
                _json_response(self, {"ok": False,
                                      "error": "сессия ещё выполняется — сначала остановите прогон"}, 409)
                return
            if not session_mod.delete(sid):
                _json_response(self, {"ok": False, "error": "no such session"}, 404)
                return
            RUNS.pop(sid, None)
        _json_response(self, {"ok": True})

    def handle_session_rename(self, body):
        sid = body.get("session")
        title = body.get("title")
        if not isinstance(title, str) or not title.strip() or len(title.strip()) > 120 or any(ord(c) < 32 for c in title):
            _json_response(self, {"ok": False, "error": "название: от 1 до 120 символов, без переносов строк"}, 400)
            return
        if not session_mod.set_title(sid, title.strip()):
            _json_response(self, {"ok": False, "error": "no such session"}, 404)
            return
        _json_response(self, {"ok": True, "title": title.strip()})

    def handle_session_workspace(self, body):
        sid = str(body.get("session") or "").strip()
        raw_ws = str(body.get("workspace") or "").strip()
        ws = session_mod.normalize_ws(raw_ws)
        if ws and not os.path.isdir(ws):
            _json_response(self, {"ok": False, "error": "Папка не найдена: %s" % ws}, 400)
            return
        if not session_mod.set_workspace(sid, ws):
            _json_response(self, {"ok": False, "error": "no such session"}, 404)
            return
        if ws:
            with CONFIG_LOCK:
                cfg = load()
                items = [w for w in (cfg.get("workspaces") or []) if isinstance(w, dict) and w.get("path")]
                if not any(os.path.normcase(session_mod.normalize_ws(w["path"])) == os.path.normcase(ws) for w in items):
                    items.append({"path": ws, "name": session_mod.workspace_label(ws)})
                    cfg["workspaces"] = items
                    save(cfg)
        _json_response(self, {"ok": True, "session": sid, "workspace": ws, "workspace_name": session_mod.workspace_label(ws)})

    def handle_workspace_select(self, body):
        raw_path = str(body.get("path") or "").strip()
        custom_name = str(body.get("name") or "").strip()[:80]
        create_dir = bool(body.get("create_dir", False))
        sid = str(body.get("session") or "").strip()

        if not raw_path:
            # Выбор «Без рабочего пространства» (по желанию)
            with CONFIG_LOCK:
                cfg = load()
                cfg["workspace_enabled"] = False
                save(cfg)
            if sid:
                sdata = session_mod.load(sid)
                if sdata and not (sdata.get("messages") or []):
                    session_mod.set_workspace(sid, "")
            _json_response(self, {"ok": True, "workspace": "", "workspace_name": "", "workspaces": _collect_workspaces(load())})
            return

        ws = session_mod.normalize_ws(raw_path)
        protected = [os.path.realpath(config_path()), os.path.realpath(data_dir())]
        real_ws = os.path.realpath(ws)
        for p_item in protected:
            try:
                if os.path.commonpath([os.path.normcase(real_ws), os.path.normcase(p_item)]) == os.path.normcase(p_item):
                    _json_response(self, {"ok": False, "error": "Нельзя выбирать служебную папку data / config.json как рабочее пространство"}, 400)
                    return
            except ValueError:
                pass

        if not os.path.isdir(ws):
            if create_dir:
                try:
                    os.makedirs(ws, exist_ok=True)
                except OSError as exc:
                    _json_response(self, {"ok": False, "error": "Не удалось создать папку: %s" % exc}, 400)
                    return
            else:
                _json_response(self, {"ok": False, "error": "Папка не существует: %s (включите «Создать папку» или выберите существующую)" % ws}, 400)
                return

        label = custom_name or session_mod.workspace_label(ws)
        with CONFIG_LOCK:
            cfg = load()
            old_ws = _active_workspace(cfg)
            items = []
            found = False
            for w in (cfg.get("workspaces") or []):
                p = session_mod.normalize_ws(w.get("path") if isinstance(w, dict) else w)
                if not p:
                    continue
                wname = (w.get("name") if isinstance(w, dict) else "") or session_mod.workspace_label(p)
                if os.path.normcase(p) == os.path.normcase(ws):
                    items.append({"path": ws, "name": custom_name or wname})
                    found = True
                else:
                    items.append({"path": p, "name": wname})
            if not found:
                items.insert(0, {"path": ws, "name": label})
            cfg["workspaces"] = items
            cfg["workspace"] = ws
            cfg["workspace_enabled"] = True
            # Если корень вкладки «Файлы» совпадал со старым workspace или был пуст — синхронизируем
            mf = cfg.get("mobile_files") if isinstance(cfg.get("mobile_files"), dict) else {}
            mf_root = session_mod.normalize_ws(mf.get("root") or "")
            if not mf_root or (old_ws and os.path.normcase(mf_root) == os.path.normcase(old_ws)):
                mf = dict(mf, root="")
                cfg["mobile_files"] = mf
            save(cfg)

        if sid:
            sdata = session_mod.load(sid)
            if sdata and not (sdata.get("messages") or []):
                session_mod.set_workspace(sid, ws)

        fresh = load()
        _json_response(self, {
            "ok": True,
            "workspace": ws,
            "workspace_name": label,
            "workspaces": _collect_workspaces(fresh),
        })

    def handle_workspace_remove(self, body):
        ws = session_mod.normalize_ws(body.get("path") or "")
        detach = bool(body.get("detach_sessions", True))
        if not ws:
            _json_response(self, {"ok": False, "error": "не указан путь"}, 400)
            return
        with CONFIG_LOCK:
            cfg = load()
            kept = []
            for w in (cfg.get("workspaces") or []):
                p = session_mod.normalize_ws(w.get("path") if isinstance(w, dict) else w)
                if p and os.path.normcase(p) != os.path.normcase(ws):
                    kept.append(w if isinstance(w, dict) else {"path": p, "name": session_mod.workspace_label(p)})
            cfg["workspaces"] = kept
            if os.path.normcase(_active_workspace(cfg)) == os.path.normcase(ws):
                cfg["workspace_enabled"] = False
            save(cfg)
        if detach:
            for row in session_mod.list_sessions():
                if row.get("workspace") and os.path.normcase(row["workspace"]) == os.path.normcase(ws):
                    session_mod.set_workspace(row["id"], "")
        fresh = load()
        _json_response(self, {"ok": True, "workspace": _active_workspace(fresh), "workspaces": _collect_workspaces(fresh)})

    def handle_workspace_browse(self, body):
        if not files_mod.is_local(self.client_address[0]):
            _json_response(self, {"ok": False, "error": "Диалог выбора папки доступен только локально на ПК"}, 403)
            return
        if os.name != "nt":
            _json_response(self, {"ok": False, "error": "Диалог Проводника поддерживается на Windows; введите путь вручную"}, 400)
            return
        ps_script = (
            "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$f = New-Object System.Windows.Forms.Form; $f.TopMost = $true; $f.ShowInTaskbar = $false; "
            "$f.Width = 1; $f.Height = 1; $f.Opacity = 0; $f.StartPosition = 'CenterScreen'; $f.Show(); $f.Activate(); "
            "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
            "$d.Description = 'Выберите папку рабочего пространства проекта (или нажмите Отмена)'; "
            "$d.ShowNewFolderButton = $true; "
            "if ($d.ShowDialog($f) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $d.SelectedPath }; "
            "$f.Close()"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Sta", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=120,
                creationflags=0x08000000,
            )
            chosen = (proc.stdout or b"").decode("utf-8", "replace").strip()
            if not chosen:
                _json_response(self, {"ok": True, "cancelled": True, "path": ""})
                return
            _json_response(self, {"ok": True, "cancelled": False, "path": session_mod.normalize_ws(chosen)})
        except Exception as exc:
            _json_response(self, {"ok": False, "error": "Не удалось открыть окно выбора папки: %s" % exc}, 500)

    def serve_remote_claim(self, token):
        info = remote.verify_token(token)
        insecure = not remote.is_https(self.headers)
        if not info:
            body = _REMOTE_PAGE % ("Код недействителен",
                                   "Срок действия истёк или ссылка повреждена. "
                                   "Запроси новый код в приложении LocalHarness.")
            payload = body.encode("utf-8")
            self.send_response(403)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        max_age = max(60, int(info["exp"] - time.time()))
        cookie = "%s=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d%s" % (
            remote.COOKIE, token, max_age, "" if insecure else "; Secure")
        self.send_response(302)
        self.send_header("Set-Cookie", cookie)
        self.send_header("Location", "/")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Robots-Tag", "noindex")
        self.end_headers()

    def handle_remote_start(self, body):
        remote.save_cfg(auto_start=True)
        _json_response(self, remote.start())

    def handle_remote_stop(self, body):
        remote.save_cfg(auto_start=False)
        _json_response(self, remote.stop())

    def handle_remote_rotate(self, body):
        _json_response(self, remote.rotate())

    def handle_autostart(self, body):
        from . import desktop
        origin = self.headers.get("Origin")
        if (origin and origin != "http://" + self.headers.get("Host", "")) or self.headers.get_content_type() != "application/json":
            _json_response(self, {"ok": False, "error": "требуется запрос из интерфейса LocalHarness"}, 403)
            return
        if not isinstance(body.get("enabled"), bool):
            _json_response(self, {"ok": False, "error": "enabled должен быть true или false"}, 400)
            return
        try:
            desktop.set_autostart(body["enabled"])
            _json_response(self, {"ok": True, **desktop.status()})
        except (OSError, RuntimeError) as exc:
            _json_response(self, {"ok": False, "error": str(exc)}, 400)

    def _auto_reload_lm_for_context(self, cfg, old_ctx, new_ctx, force_on_shrink=False):
        """Если в LM Studio сейчас загружена модель и пользователь увеличил контекст —
        автоматически перезагружаем её с новым окном контекста (и защитой CPU <= 50%)."""
        if str(cfg.get("provider") or "").strip().lower() != "lmstudio":
            return None, []
        loaded, _ = lms_mod.loaded_models(cfg, force=False)
        chat_loaded = [
            m for m in (loaded or [])
            if m.get("type") != "embedding" and "embedding" not in str(m.get("modelKey") or m.get("identifier") or "").lower()
        ]
        if not chat_loaded:
            return None, []
        cur_model = str(cfg.get("model") or "").strip()
        target = None
        if cur_model:
            for m in chat_loaded:
                if any(lms_mod._match_alias(m.get(k), cur_model)
                       for k in ("identifier", "modelKey", "path", "id", "displayName", "indexedModelIdentifier")):
                    target = m
                    break
        if not target:
            target = chat_loaded[0]

        loaded_ctx = lms_mod._positive_int(target.get("contextLength")) or old_ctx or 0
        if new_ctx <= loaded_ctx and not (force_on_shrink and new_ctx != loaded_ctx):
            return None, []

        warnings = []
        max_ctx = lms_mod._positive_int(target.get("maxContextLength"))
        target_ctx = new_ctx
        if max_ctx and target_ctx > max_ctx:
            warnings.append("Окно контекста ограничено максимумом модели (%d → %d токенов)." % (target_ctx, max_ctx))
            target_ctx = max(512, max_ctx)
            with CONFIG_LOCK:
                cur_cfg = load()
                cur_cfg["context_tokens"] = target_ctx
                cur_cfg["lms_context_length"] = target_ctx
                save(cur_cfg)
                cfg = cur_cfg
        if target_ctx == loaded_ctx:
            return None, warnings

        model_key = str(target.get("modelKey") or target.get("identifier") or cur_model).strip()
        inst_id = str(target.get("identifier") or model_key).strip()
        cli_gpu, _ = lms_mod.normalize_gpu_offload(cfg.get("lms_gpu_offload", "max"))
        parallel = as_int(cfg.get("lms_parallel", 1), 1, 1, 16)
        ttl = as_int(cfg.get("lms_ttl", 0), 0, 0, 864000)
        cap = as_int(cfg.get("lms_cpu_cap_pct"), 50, 20, 100)

        lms_mod.run_cli(["unload", inst_id], cfg, timeout=10)
        lms_mod.invalidate()
        args = lms_mod.build_load_cli_args(
            model_key,
            context_length=target_ctx,
            gpu=cli_gpu,
            parallel=parallel,
            ttl=ttl,
        )

        def _after_reload():
            if cap < 100:
                lms_mod.enforce_cpu_cap(cap)
            try:
                if not llm_mod.LLM(cfg).alive():
                    lms_mod.server_start(cfg, 20)
            except Exception:
                pass

        job_res = start_lms_job("load", args, timeout=180, after_ok=_after_reload)
        if not job_res.get("ok"):
            warnings.append("Авто-перезагрузка модели не запустилась: " + str(job_res.get("error") or "занято"))
            return {"ok": False, "reloading": False, "model": model_key, "error": job_res.get("error")}, warnings

        dashboard_mod.record_model_load()
        return {
            "ok": True,
            "reloading": True,
            "model": model_key,
            "from_ctx": loaded_ctx,
            "to_ctx": target_ctx,
            "gpu": cli_gpu,
            "job": job_res.get("job"),
            "message": "🔄 Контекст %d → %d: перезагружаю %s…" % (loaded_ctx, target_ctx, model_key),
        }, warnings

    def handle_config(self, body):
        incoming = body.get("config") if isinstance(body.get("config"), dict) else {}
        warnings = []
        ctx_changed = False
        old_ctx = 8192
        new_ctx = 8192
        with CONFIG_LOCK:
            old = load()
            old_ctx = normalize_context(old.get("lms_context_length") or old.get("context_tokens"), 8192)
            cfg = _merge(old, incoming)
            old_prov = old.get("provider")
            new_prov = cfg.get("provider")
            pmodels = dict(cfg.get("provider_models") or {})
            if "provider" in incoming and new_prov and new_prov != old_prov:
                if old_prov and old.get("model"):
                    pmodels[old_prov] = old.get("model")
                if "model" not in incoming:
                    saved_m = pmodels.get(new_prov)
                    if saved_m:
                        cfg["model"] = saved_m
                    elif new_prov == "freellmapi":
                        cfg["model"] = "auto"
                    else:
                        cfg["model"] = None
            if cfg.get("model") and new_prov:
                pmodels[new_prov] = cfg.get("model")
            if pmodels:
                cfg["provider_models"] = pmodels
            ctx_keys = [k for k in ("context_tokens", "lms_context_length") if k in incoming]
            for key in ctx_keys:
                raw = cfg.get(key)
                fixed = normalize_context(raw, old.get(key) or 8192)
                if str(raw) != str(fixed):
                    warnings.append("Контекст: %s → %d (допустимо 512–262144)" % (raw, fixed))
                cfg[key] = fixed
            # Синхронизируем context_tokens и lms_context_length, если поменяли только одно поле
            if len(ctx_keys) == 1:
                synced = cfg[ctx_keys[0]]
                cfg["context_tokens"] = synced
                cfg["lms_context_length"] = synced
            if ctx_keys:
                new_ctx = normalize_context(cfg.get("lms_context_length") or cfg.get("context_tokens"), old_ctx)
                ctx_changed = True
            if "max_tokens" in incoming:
                raw = cfg.get("max_tokens")
                fixed = as_int(raw, old.get("max_tokens") or 1500, MAX_TOKENS_MIN, MAX_TOKENS_MAX)
                if str(raw) != str(fixed):
                    warnings.append("max_tokens: %s → %d (допустимо 64–32768)" % (raw, fixed))
                cfg["max_tokens"] = fixed
            if "quiet_max_temp" in incoming:
                cfg["quiet_max_temp"] = as_int(cfg.get("quiet_max_temp"), 68, 45, 90)
            if "quiet_max_load" in incoming:
                cfg["quiet_max_load"] = as_int(cfg.get("quiet_max_load"), 40, 10, 100)
            if "goal_rounds" in incoming:
                cfg["goal_rounds"] = as_int(cfg.get("goal_rounds"), 10, 0, 200)
            save(cfg)
        if cfg.get("quiet_bg_mode") and (not old.get("quiet_bg_mode") or "quiet_max_load" in incoming):
            try:
                lms_mod.enforce_cpu_cap(as_int(cfg.get("quiet_max_load"), 40, 10, 100))
            except Exception:
                pass
        elif not cfg.get("quiet_bg_mode") and old.get("quiet_bg_mode"):
            try:
                lms_mod.enforce_cpu_cap(as_int(cfg.get("lms_cpu_cap_pct"), 50, 10, 100))
            except Exception:
                pass
        lms_mod.invalidate()
        with _PROBE["lock"]:
            _PROBE["at"] = 0.0
        payload = {"ok": True, "config": cfg}
        if ctx_changed and body.get("auto_reload", True) is not False:
            reload_info, reload_warns = self._auto_reload_lm_for_context(
                cfg, old_ctx, new_ctx, force_on_shrink=bool(body.get("reload_on_shrink", False))
            )
            if reload_warns:
                warnings.extend(reload_warns)
            if reload_info:
                payload["reloading_model"] = reload_info
                payload["config"] = load()
        if warnings:
            payload["warnings"] = warnings
        if bind_address(old) != bind_address(cfg):
            payload["restart"] = request_restart()
        _json_response(self, payload)

    def handle_plugin_toggle(self, body):
        _json_response(self, plugins.set_enabled(body.get("file"), body.get("enabled", True)))

    def handle_plugin_remove(self, body):
        _json_response(self, plugins.remove_file(body.get("file")))

    def handle_plugin_install(self, body):
        _json_response(self, plugins.install_catalog(body.get("id", ""), body.get("url", "")))

    def handle_plugin_create(self, body):
        _json_response(self, plugins.create_plugin(
            name=body.get("name", ""),
            code=body.get("code", ""),
            desc=body.get("desc", ""),
            author=body.get("author", ""),
            publish=bool(body.get("publish", False)),
            tags=body.get("tags"),
        ))

    def handle_plugin_publish(self, body):
        _json_response(self, plugins.publish_to_workshop(
            fname_or_name=body.get("file") or body.get("name", ""),
            author=body.get("author", "Пользователь LocalHarness"),
            desc=body.get("desc", ""),
            tags=body.get("tags"),
        ))

    def handle_plugin_unpublish(self, body):
        plugin_id = body.get("id") or body.get("name") or body.get("file", "")
        _json_response(self, plugins.unpublish_from_workshop(plugin_id))

    def handle_plugin_test_tool(self, body):
        tool_name = body.get("tool", "")
        args = body.get("args") or {}
        _json_response(self, plugins.test_plugin_tool(tool_name, args, load()))

    def handle_plugin_generate_ai(self, body):
        prompt = body.get("prompt", "")
        _json_response(self, plugins.generate_plugin_ai(prompt, load()))

    def handle_plugin_workshop_install(self, body):
        _json_response(self, plugins.install_workshop(body.get("id", "")))

    def handle_plugin_convert_repo(self, body):
        _json_response(self, plugins.convert_and_install_repo(body.get("url", ""), body.get("name")))

    def handle_plugin_virustotal(self, body):
        _json_response(self, plugins.scan_virustotal(body.get("file") or body.get("code", "")))

    def handle_plugin_save_code(self, body):
        res = plugins.update_plugin_code(body.get("file", ""), body.get("code", ""))
        _json_response(self, res, 200 if res.get("ok") else 400)

    def handle_plugin_save_settings(self, body):
        res = plugins.save_plugin_settings(body.get("file", ""), body.get("values") or {})
        _json_response(self, res, 200 if res.get("ok") else 400)

    def handle_dashboard_reset(self, body):
        _json_response(self, dashboard_mod.reset_counters())

    def handle_lms_load(self, body):
        cfg = load()
        model = str(body.get("model") or "").strip()
        if not model:
            _json_response(self, {"ok": False, "error": "не указана модель"}, 400)
            return

        warnings = []
        # Опциональное переключение runtime-движка (например Vulkan) — только если выбран другой движок
        req_runtime = str(body.get("runtime") or "").strip()
        if req_runtime:
            cur_rts = lms_mod.list_runtimes(cfg)
            cur_active = str(cur_rts.get("active_name") or "").strip()
            target_rt = lms_mod.default_vulkan_runtime_name() if req_runtime.lower() == "vulkan" else req_runtime
            if target_rt != cur_active:
                rt_res = lms_mod.select_runtime(req_runtime, body.get("runtime_version"), cfg)
                if not rt_res.get("ok"):
                    _json_response(self, rt_res, 400)
                    return

        # Находим метаданные модели на диске, чтобы не превысить реальный maxContextLength
        disk, _ = lms_mod.disk_models(cfg)
        target_disk = None
        for item in (disk or []):
            if any(lms_mod._match_alias(item.get(k), model)
                   for k in ("modelKey", "path", "identifier", "indexedModelIdentifier", "displayName")):
                target_disk = item
                break

        context_length = normalize_context(
            body.get("context_length"), cfg.get("lms_context_length") or cfg.get("context_tokens") or 8192)
        max_ctx = lms_mod._positive_int((target_disk or {}).get("maxContextLength"))
        if max_ctx and context_length > max_ctx:
            warnings.append("Окно контекста ограничено максимумом модели (%d → %d токенов)." % (context_length, max_ctx))
            context_length = max(512, max_ctx)

        raw_gpu = body.get("gpu") if "gpu" in body else body.get("gpu_offload", cfg.get("lms_gpu_offload", "max"))
        auto_hybrid = bool(body.get("auto_hybrid", False))
        if str(raw_gpu or "").strip().lower() == "auto":
            cli_gpu, _est, hyb_note = lms_mod.auto_fit_gpu_offload(
                (target_disk or {}).get("modelKey") or model,
                context_length=context_length,
                cfg=cfg,
            )
            if hyb_note:
                warnings.append("⚡ " + hyb_note)
        else:
            cli_gpu, _ = lms_mod.normalize_gpu_offload(raw_gpu)
            if auto_hybrid and cli_gpu == "max":
                hw_now = sizing_mod.get_hardware_profile()
                est_max, _ = lms_mod.estimate_load_cli(
                    (target_disk or {}).get("modelKey") or model,
                    context_length=context_length,
                    gpu="max",
                    cfg=cfg,
                    timeout=10,
                )
                vram_cap = float(hw_now.get("vram_total_gb") or 0.0)
                if est_max and vram_cap > 0 and float(est_max.get("gpu_memory_gb") or 0.0) > (vram_cap * 0.90):
                    cli_gpu, _est2, hyb_note = lms_mod.auto_fit_gpu_offload(
                        (target_disk or {}).get("modelKey") or model,
                        context_length=context_length,
                        cfg=cfg,
                        hw=hw_now,
                    )
                    if hyb_note:
                        warnings.append("⚡ " + hyb_note)
        parallel = as_int(body.get("parallel", cfg.get("lms_parallel", 1)), 1, 1, 16)
        ttl = as_int(body.get("ttl", cfg.get("lms_ttl", 0)), 0, 0, 864000)
        flash_attn = bool(body.get("flash_attention", cfg.get("lms_flash_attention", True)))
        kv_quant = str(body.get("kv_quant", cfg.get("lms_kv_quant", "f16")) or "f16").strip().lower()
        if kv_quant not in ("f16", "q8_0", "q4_0"):
            kv_quant = "f16"
        eval_batch = as_int(body.get("eval_batch_size", cfg.get("lms_eval_batch", 512)), 512, 32, 8192)

        # 1. Сохраняем пресет LM Studio только если пользователь включил нестандартное KV-квантование (q8_0/q4_0)
        if kv_quant != "f16":
            preset_key = (target_disk or {}).get("path") or model
            lms_mod.apply_model_load_preset(
                preset_key,
                context_length=context_length,
                gpu_offload=cli_gpu,
                flash_attention=flash_attn,
                kv_quant=kv_quant,
                eval_batch_size=eval_batch,
                parallel=parallel,
                cfg=cfg,
            )

        # 2. Синхронизируем выбранную модель и окно контекста с конфигом LocalHarness
        select_for_chat = body.get("select_for_chat", True) is not False
        resolved_model_key = (target_disk or {}).get("modelKey") or model
        with CONFIG_LOCK:
            cur_cfg = load()
            cur_cfg["lms_context_length"] = context_length
            cur_cfg["lms_gpu_offload"] = cli_gpu
            cur_cfg["lms_parallel"] = parallel
            cur_cfg["lms_flash_attention"] = flash_attn
            cur_cfg["lms_kv_quant"] = kv_quant
            cur_cfg["lms_eval_batch"] = eval_batch
            cur_cfg["lms_ttl"] = ttl
            if req_runtime:
                cur_cfg["lms_runtime"] = req_runtime
            if select_for_chat and (target_disk or {}).get("type") != "embedding":
                cur_cfg["provider"] = "lmstudio"
                cur_cfg["model"] = resolved_model_key
                cur_cfg["context_tokens"] = context_length
            save(cur_cfg)
            cfg = cur_cfg

        # 3. Если эта же модель уже висит в памяти — выгружаем старый инстанс (быстрый таймаут 10с)
        loaded, _ = lms_mod.loaded_models(cfg, force=False)
        for m in (loaded or []):
            if any(lms_mod._match_alias(m.get(k), model) or lms_mod._match_alias(m.get(k), resolved_model_key)
                   for k in ("identifier", "modelKey", "path", "id", "displayName", "indexedModelIdentifier")):
                lms_mod.run_cli(["unload", str(m.get("identifier") or model)], cfg, timeout=10)
                lms_mod.invalidate()
                break

        args = lms_mod.build_load_cli_args(
            resolved_model_key,
            context_length=context_length,
            gpu=cli_gpu,
            parallel=parallel,
            ttl=ttl,
            identifier=body.get("identifier", ""),
        )
        need_server = False
        if body.get("ensure_server", True) is not False:
            try:
                need_server = not llm_mod.LLM(cfg).alive()
            except Exception:
                need_server = False
        def _after_load():
            cap = as_int(cfg.get("lms_cpu_cap_pct"), 50, 20, 100)
            if cap < 100:
                lms_mod.enforce_cpu_cap(cap)
            if need_server:
                lms_mod.server_start(cfg, 20)

        result = start_lms_job("load", args, timeout=180, after_ok=_after_load)
        if result.get("ok"):
            dashboard_mod.record_model_load()
            result["model"] = resolved_model_key
            result["context_length"] = context_length
            result["gpu"] = cli_gpu
            result["kv_quant"] = kv_quant
            result["flash_attention"] = flash_attn
            if warnings:
                result["warnings"] = warnings
        _json_response(self, result)

    def handle_lms_vulkan_gpu_preset(self, body):
        """1-клик настройка: Vulkan 100% на видеокарте + жёсткое ограничение нагрузки CPU <= 50%."""
        cfg = load()
        rt_info = lms_mod.list_runtimes(cfg)
        if not rt_info.get("vulkan_installed"):
            _json_response(self, {
                "ok": False,
                "need_install": True,
                "install_query": rt_info.get("vulkan_pack") or lms_mod.default_vulkan_runtime_name(),
                "error": "Движок Vulkan ещё не установлен. Нажмите «Скачать / Обновить Vulkan».",
            }, 400)
            return

        # 1. Активируем Vulkan, если ещё не активен
        if not rt_info.get("vulkan_active"):
            sel_res = lms_mod.select_runtime("vulkan", cfg=cfg)
            if not sel_res.get("ok"):
                _json_response(self, sel_res, 400)
                return

        # 2. Выбираем целевую модель (указанная -> текущая -> первая чат-модель на диске)
        disk, _ = lms_mod.disk_models(cfg)
        chat_disk = [m for m in (disk or []) if m.get("type") != "embedding" and "embedding" not in str(m.get("modelKey") or "").lower()]
        req_model = str(body.get("model") or cfg.get("model") or "").strip()
        target_disk = None
        for item in chat_disk:
            if req_model and any(lms_mod._match_alias(item.get(k), req_model)
                                 for k in ("modelKey", "path", "identifier", "indexedModelIdentifier", "displayName")):
                target_disk = item
                break
        if not target_disk and chat_disk:
            target_disk = chat_disk[0]
        if not target_disk and not req_model:
            _json_response(self, {"ok": False, "error": "На диске LM Studio нет чат-моделей. Сначала скачайте модель."}, 400)
            return

        model_key = (target_disk or {}).get("modelKey") or req_model
        max_ctx = lms_mod._positive_int((target_disk or {}).get("maxContextLength")) or 32768
        # Сохраняем выбранное пользователем окно (до 64K), не сбрасывая 32K/64K молча на 16K
        if body.get("context_length"):
            ctx_len = min(max_ctx, normalize_context(body.get("context_length"), 16384))
        else:
            cur_ctx = normalize_context(cfg.get("lms_context_length") or cfg.get("context_tokens"), 16384)
            ctx_len = min(max_ctx, cur_ctx if cur_ctx <= 65536 else 32768)

        cpu_cap_pct = as_int(body.get("cpu_cap_pct", cfg.get("lms_cpu_cap_pct", 50)), 50, 20, 50)
        safe_threads = as_int(body.get("cpu_threads"), lms_mod.recommended_safe_cpu_threads(cpu_cap_pct), 1, 6)

        # 3. Записываем щадящий для CPU + 100% GPU Vulkan пресет в LM Studio
        preset_key = (target_disk or {}).get("path") or model_key
        lms_mod.apply_model_load_preset(
            preset_key,
            context_length=ctx_len,
            gpu_offload="max",
            flash_attention=True,
            kv_quant="f16",
            cpu_threads=safe_threads,
            offload_kv_gpu=True,
            parallel=1,
            cfg=cfg,
        )

        # 4. Сохраняем в config.json LocalHarness
        with CONFIG_LOCK:
            cur_cfg = load()
            cur_cfg["provider"] = "lmstudio"
            cur_cfg["model"] = model_key
            cur_cfg["lms_runtime"] = rt_info.get("vulkan_pack") or lms_mod.default_vulkan_runtime_name()
            cur_cfg["lms_gpu_offload"] = "max"
            cur_cfg["lms_context_length"] = ctx_len
            cur_cfg["context_tokens"] = ctx_len
            cur_cfg["lms_flash_attention"] = True
            cur_cfg["lms_kv_quant"] = "f16"
            cur_cfg["lms_cpu_threads"] = safe_threads
            cur_cfg["lms_cpu_cap_pct"] = cpu_cap_pct
            save(cur_cfg)
            cfg = cur_cfg

        # 5. Выгружаем старый инстанс (если был) и грузим чисто на 100% GPU Vulkan + ставим CPU affinity cap <= 50%
        loaded, _ = lms_mod.loaded_models(cfg, force=False)
        for m in (loaded or []):
            if any(lms_mod._match_alias(m.get(k), model_key)
                   for k in ("identifier", "modelKey", "path", "id", "displayName", "indexedModelIdentifier")):
                lms_mod.run_cli(["unload", str(m.get("identifier") or model_key)], cfg, timeout=10)
                lms_mod.invalidate()
                break

        args = lms_mod.build_load_cli_args(model_key, context_length=ctx_len, gpu="max", parallel=1, ttl=cfg.get("lms_ttl", 0))

        def _after_vulkan_load():
            lms_mod.enforce_cpu_cap(cpu_cap_pct)
            try:
                if not llm_mod.LLM(cfg).alive():
                    lms_mod.server_start(cfg, 20)
            except Exception:
                pass

        result = start_lms_job("load", args, timeout=180, after_ok=_after_vulkan_load)
        if result.get("ok"):
            dashboard_mod.record_model_load()
            result.update({
                "model": model_key,
                "runtime": "vulkan",
                "context_length": ctx_len,
                "gpu": "max",
                "cpu_threads": safe_threads,
                "cpu_cap_pct": cpu_cap_pct,
                "message": "🌋 Vulkan 100%% GPU + защита CPU (≤%d%%, %d потока, контекст %d)" % (cpu_cap_pct, safe_threads, ctx_len),
            })
        _json_response(self, result)

    def handle_lms_runtime_select(self, body):
        cfg = load()
        name = str(body.get("name") or "").strip()
        version = str(body.get("version") or "").strip() or None
        res = lms_mod.select_runtime(name, version=version, cfg=cfg)
        if res.get("ok"):
            with CONFIG_LOCK:
                cur_cfg = load()
                cur_cfg["lms_runtime"] = res.get("active_name") or name
                save(cur_cfg)
        _json_response(self, res, 200 if res.get("ok") else 400)

    def handle_lms_runtime_install(self, body):
        query = str(body.get("query") or "").strip()
        args = lms_mod.install_or_update_runtime_args(query)
        res = start_lms_job("runtime", args, timeout=3600)
        res["query"] = args[2]
        _json_response(self, res, 200 if res.get("ok") else 409)

    def handle_lms_unload(self, body):
        cfg = load()
        model = str(body.get("model") or "").strip()
        if model and model != "all":
            loaded, _ = lms_mod.loaded_models(cfg, force=True)
            target_id = model
            for m in (loaded or []):
                if any(lms_mod._match_alias(m.get(k), model) for k in ("identifier", "modelKey", "path", "id", "displayName", "indexedModelIdentifier")):
                    target_id = str(m.get("identifier") or m.get("modelKey") or model)
                    break
            args = ["unload", target_id]
        else:
            args = ["unload", "--all"]
        out, err = lms_mod.run_cli(args, cfg, timeout=30)
        lms_mod.invalidate()
        with _PROBE["lock"]:
            _PROBE["at"] = 0.0
        if err:
            _json_response(self, {"ok": False, "error": err}, 400)
            return
        _json_response(self, {"ok": True, "unloaded": model or "all", "output": (out or "").strip()})

    def handle_lms_download(self, body):
        query = str(body.get("query") or "").strip()
        if not query:
            _json_response(self, {"ok": False, "error": "пустой запрос поиска"}, 400)
            return
        _json_response(self, start_lms_job("download", ["get", query, "--gguf", "-y"], timeout=7200))

    def handle_lms_import(self, body):
        cfg = load()
        result = lms_mod.import_model(body.get("path"), body.get("mode", "copy"), cfg)
        if result.get("ok") and result.get("job"):
            result = start_lms_job("import", result["args"])
        else:
            lms_mod.invalidate()
        _json_response(self, result)

    def handle_lms_estimate(self, body):
        cfg = load()
        model_name = body.get("model")
        ctx = normalize_context(body.get("context_length"), cfg.get("lms_context_length") or 8192)
        gpu_val = body.get("gpu") if "gpu" in body else body.get("gpu_offload", cfg.get("lms_gpu_offload", "max"))
        kv_quant = str(body.get("kv_quant", cfg.get("lms_kv_quant", "f16")) or "f16")
        disk, _ = lms_mod.disk_models(cfg)
        loaded, _ = lms_mod.loaded_models(cfg)
        target = None
        for item in (loaded or []) + (disk or []):
            if any(lms_mod._match_alias(item.get(k), model_name)
                   for k in ("modelKey", "path", "identifier", "displayName", "indexedModelIdentifier")):
                target = item
                break
        if not target and isinstance(body.get("model_data"), dict):
            target = body["model_data"]
        if not target:
            target = {"modelKey": model_name or "unknown", "paramsString": body.get("params", "8B"),
                      "sizeBytes": body.get("size_bytes", 0)}
        hw = sizing_mod.get_hardware_profile()
        estimate = sizing_mod.estimate_model_fit(
            target, context_length=ctx, hw=hw, gpu_offload=gpu_val, kv_quant=kv_quant
        )
        if body.get("precise") and model_name:
            cli_est, cli_err = lms_mod.estimate_load_cli(
                (target or {}).get("modelKey") or model_name,
                context_length=ctx,
                gpu=gpu_val,
                cfg=cfg,
                timeout=12,
            )
            if cli_est:
                estimate["cli_estimate"] = cli_est
                estimate["est_gpu_gb"] = cli_est.get("gpu_memory_gb", estimate.get("est_gpu_gb"))
                estimate["total_req_gb"] = cli_est.get("total_memory_gb", estimate.get("total_req_gb"))
            elif cli_err:
                estimate["cli_estimate_error"] = cli_err
        _json_response(self, {"ok": True, "model": model_name, "estimate": estimate})

    def handle_thermal_status(self, body):
        _json_response(self, thermal_mod.get_thermal_status(load()))

    def handle_thermal_cooldown_start(self, body):
        duration = body.get("duration")
        target_temp = body.get("target_temp")
        unload = body.get("unload", True)
        status = thermal_mod.start_cooldown(duration=duration, target_temp=target_temp, unload=unload, cfg=load())
        _json_response(self, status)

    def handle_thermal_cooldown_cancel(self, body):
        _json_response(self, thermal_mod.cancel_cooldown())

    def handle_thermal_unload(self, body):
        _json_response(self, thermal_mod.unload_model(load()))

    def handle_thermal_simulate(self, body):
        temp = body.get("temp")
        thermal_mod.set_simulated_temp(temp)
        _json_response(self, thermal_mod.get_thermal_status(load(), force=True))

    def handle_cluster_register(self, body):
        w = cluster_mod.register_worker(body, client_ip=self.client_address[0])
        _json_response(self, {"ok": True, "worker": w})

    def handle_cluster_heartbeat(self, body):
        wid = str(body.get("id") or body.get("worker_id") or "")
        w = cluster_mod.heartbeat_worker(wid, body)
        if not w:
            _json_response(self, {"ok": False, "error": "worker not found"}, 404)
            return
        _json_response(self, {"ok": True, "worker": w})

    def handle_cluster_unregister(self, body):
        wid = str(body.get("id") or body.get("worker_id") or "")
        _json_response(self, cluster_mod.unregister_worker(wid))

    def handle_cluster_result(self, body):
        _json_response(self, cluster_mod.submit_result(
            task_id=body.get("task_id"),
            worker_id=body.get("worker_id"),
            ok=body.get("ok", True),
            result=body.get("result"),
            error=body.get("error"),
            duration_ms=body.get("duration_ms"),
        ))

    def handle_cluster_benchmark(self, body):
        chunks = body.get("chunks", 12)
        iterations = body.get("iterations", 45000)
        _json_response(self, cluster_mod.run_cluster_benchmark(chunks=chunks, iterations=iterations))

    def handle_cluster_map(self, body):
        kind = body.get("kind", "compute_bench")
        items = body.get("items") or []
        _json_response(self, cluster_mod.map_tasks(kind, items))

    def handle_cluster_scan(self, body):
        res = cluster_mod.scan_lan_llm_nodes(get_lan_ip())
        if res.get("found"):
            with CONFIG_LOCK:
                cfg = load()
                cfg["cluster_llm_nodes"] = cluster_mod.export_nodes_for_config()
                save(cfg)
        _json_response(self, res)

    def handle_cluster_node_add(self, body):
        res = cluster_mod.add_llm_node(body.get("url", ""), body.get("label", ""))
        if res.get("ok"):
            with CONFIG_LOCK:
                cfg = load()
                cfg["cluster_llm_nodes"] = cluster_mod.export_nodes_for_config()
                save(cfg)
        _json_response(self, res)

    def handle_cluster_node_toggle(self, body):
        res = cluster_mod.toggle_llm_node(body.get("url", ""), body.get("enabled", True))
        if res.get("ok"):
            with CONFIG_LOCK:
                cfg = load()
                cfg["cluster_llm_nodes"] = cluster_mod.export_nodes_for_config()
                save(cfg)
        _json_response(self, res)

    def handle_cluster_node_remove(self, body):
        res = cluster_mod.remove_llm_node(body.get("url", ""))
        with CONFIG_LOCK:
            cfg = load()
            cfg["cluster_llm_nodes"] = cluster_mod.export_nodes_for_config()
            save(cfg)
        _json_response(self, res)

    def handle_cluster_llm_query(self, body):
        _json_response(self, cluster_mod.query_remote_llm(
            body.get("prompt", ""),
            node_url=body.get("node_url"),
            model=body.get("model"),
        ))

    def handle_cluster_rpc_start(self, body):
        res = cluster_mod.start_rpc_server(
            host=body.get("host", "0.0.0.0"),
            port=int(body.get("port") or 50052),
        )
        _json_response(self, res, 200 if res.get("ok") else 400)

    def handle_cluster_rpc_stop(self, body):
        _json_response(self, cluster_mod.stop_rpc_server())

    def handle_obscura_test(self, body):
        cfg = load()
        if body.get("obscura_path") is not None:
            cfg["obscura_path"] = str(body.get("obscura_path") or "").strip()
        if body.get("obscura_cdp") is not None:
            cfg["obscura_cdp"] = str(body.get("obscura_cdp") or "").strip() or "http://127.0.0.1:9223"
        st = obscura_mod.status(cfg)
        if st.get("running"):
            _json_response(self, {"ok": True, "status": st, "message": "Obscura CDP отвечает на %s" % st["cdp_url"]})
            return
        if st.get("installed"):
            try:
                cdp = obscura_mod.get_session().ensure_started(cfg)
                st = obscura_mod.status(cfg)
                _json_response(self, {"ok": True, "status": st, "message": "Obscura запущен на %s (--stealth)" % cdp})
                return
            except Exception as exc:
                _json_response(self, {"ok": False, "status": st, "error": str(exc)})
                return
        _json_response(self, {
            "ok": False,
            "status": st,
            "error": "Бинарник obscura не найден. Скачайте с github.com/h4ckf0r0day/obscura и укажите путь или добавьте в PATH.",
        })

    def handle_backup_import(self, body):
        res = backup_mod.import_profile_b64(
            body.get("data_b64", ""),
            restore_config=body.get("restore_config", True),
            restore_memory=body.get("restore_memory", True),
            restore_sessions=body.get("restore_sessions", True),
            restore_plugins=body.get("restore_plugins", True),
        )
        _json_response(self, res)

    def handle_scheduler_add(self, body):
        res = scheduler_mod.add_task(
            name=body.get("name"),
            payload=body.get("payload"),
            kind=body.get("kind", "prompt"),
            schedule_type=body.get("schedule_type", "interval"),
            interval_min=body.get("interval_min", 60),
            daily_time=body.get("daily_time", "09:00"),
            enabled=body.get("enabled", True),
        )
        _json_response(self, res)

    def handle_scheduler_toggle(self, body):
        _json_response(self, scheduler_mod.toggle_task(body.get("id"), body.get("enabled", True)))

    def handle_scheduler_delete(self, body):
        _json_response(self, scheduler_mod.delete_task(body.get("id")))

    def handle_scheduler_run(self, body):
        _json_response(self, scheduler_mod.run_now(body.get("id"), sync=bool(body.get("sync", False))))

    def handle_linger_install(self, body):
        res = linger_mod.install(load(), action=body.get("action") or "all")
        _json_response(self, res, 200 if res.get("ok") else 400)

    def handle_linger_start(self, body):
        res = linger_mod.start(load(), wait=body.get("wait") or 8.0)
        _json_response(self, res, 200 if res.get("ok") else 400)

    def handle_linger_stop(self, body):
        res = linger_mod.stop(load())
        _json_response(self, res, 200 if res.get("ok") else 400)

    def handle_linger_open(self, body):
        res = linger_mod.open_ui(load())
        _json_response(self, res, 200 if res.get("ok") else 400)

    def handle_linger_save(self, body):
        with CONFIG_LOCK:
            cfg = load()
            linger_mod.save_settings(cfg, body)
            save(cfg)
        _json_response(self, linger_mod.status(load()))

    def handle_update_download(self, body):
        _json_response(self, updater_mod.download_and_launch(
            installer_url=body.get("installer_url"),
            installer_name=body.get("installer_name"),
            launch=bool(body.get("launch", True)),
        ))

    def handle_notify_test(self, body):
        title = str(body.get("title") or "LocalHarness")
        message = str(body.get("message") or "Тестовое Windows Toast уведомление работает!")
        ok = notify_mod.send(title, message, cfg=load())
        _json_response(self, {"ok": bool(ok), "title": title, "message": message})

    def handle_rag_index(self, body):
        _json_response(self, rag_mod.index_path(
            body.get("path", ""),
            cfg=load(),
            use_embeddings=bool(body.get("use_embeddings", False)),
        ))

    def handle_rag_search(self, body):
        _json_response(self, rag_mod.search(
            body.get("query", ""),
            top_k=body.get("top_k", 5),
            cfg=load(),
        ))

    def handle_rag_remove(self, body):
        _json_response(self, rag_mod.remove_folder(body.get("path", "")))

    def handle_rag_clear(self, body):
        _json_response(self, rag_mod.clear())

    def handle_mcp_add(self, body):
        _json_response(self, mcp_mod.add_server(
            name=body.get("name", ""),
            command=body.get("command", ""),
            args=body.get("args"),
            env=body.get("env"),
            connect=bool(body.get("connect", True)),
        ))

    def handle_mcp_remove(self, body):
        _json_response(self, mcp_mod.remove_server(body.get("name", "")))

    def handle_mcp_toggle(self, body):
        _json_response(self, mcp_mod.toggle_server(body.get("name", ""), body.get("enabled", True)))

    def handle_mcp_connect(self, body):
        _json_response(self, mcp_mod.connect_server(body.get("name", ""), cfg=load()))

    def handle_voice_speak(self, body):
        _json_response(self, voice_mod.synthesize(
            text=body.get("text", ""),
            cfg=load(),
            voice=body.get("voice"),
            language=body.get("language"),
            speed=body.get("speed"),
            pitch=body.get("pitch"),
            engine=body.get("engine"),
            save_file=bool(body.get("save_file", False)),
        ))

    def handle_voice_sample_upload(self, body):
        _json_response(self, voice_mod.save_sample(body.get("name", ""), body.get("data_b64", "")))

    def handle_voice_sample_delete(self, body):
        _json_response(self, voice_mod.delete_sample(body.get("id") or body.get("file", "")))

    def handle_session_truncate(self, body):
        sid = str(body.get("session") or "")
        with RUNS_LOCK:
            run = RUNS.get(sid)
            if run and not run.finished:
                _json_response(self, {"ok": False, "error": "сессия выполняется — сначала остановите прогон"}, 409)
                return
        res = session_mod.truncate_from_user_turn(sid, body.get("turn_index", -1))
        _json_response(self, res, 200 if res.get("ok") else 400)

    def handle_chat_edit(self, body):
        sid = str(body.get("session") or "")
        new_text = str(body.get("text") or "").strip()
        if not sid or not new_text:
            _json_response(self, {"ok": False, "error": "нужны session и text"}, 400)
            return
        with RUNS_LOCK:
            run = RUNS.get(sid)
            if run and not run.finished:
                _json_response(self, {"ok": False, "error": "сессия выполняется — сначала остановите прогон"}, 409)
                return
        trunc = session_mod.truncate_from_user_turn(sid, body.get("turn_index", -1))
        if not trunc.get("ok"):
            _json_response(self, trunc, 400)
            return
        self.handle_chat({"session": sid, "text": new_text, "mode": body.get("mode", "chat")})

    def handle_chat_regenerate(self, body):
        sid = str(body.get("session") or "")
        if not sid:
            _json_response(self, {"ok": False, "error": "нужна session"}, 400)
            return
        with RUNS_LOCK:
            run = RUNS.get(sid)
            if run and not run.finished:
                _json_response(self, {"ok": False, "error": "сессия выполняется — сначала остановите прогон"}, 409)
                return
        trunc = session_mod.truncate_from_user_turn(sid, body.get("turn_index", -1))
        if not trunc.get("ok"):
            _json_response(self, trunc, 400)
            return
        prompt_text = str(body.get("text") or trunc.get("removed_text") or "").strip()
        if not prompt_text:
            _json_response(self, {"ok": False, "error": "не удалось определить исходный текст запроса"}, 400)
            return
        self.handle_chat({"session": sid, "text": prompt_text, "mode": body.get("mode", "chat")})

    def handle_train_install(self, body):
        _json_response(self, train_mod.install_unsloth_env())

    def handle_train_start(self, body):
        res = train_mod.start_training(body)
        _json_response(self, res, 200 if res.get("ok") else 400)

    def handle_train_stop(self, body):
        _json_response(self, train_mod.stop_job())

    def handle_train_script(self, body):
        _json_response(self, {"ok": True, "script": train_mod.generate_unsloth_script(body)})

    def handle_train_ds_sessions(self, body):
        _json_response(self, train_mod.export_sessions_to_dataset(
            dataset_name=body.get("name", "sessions_sft.jsonl"),
            min_chars=int(body.get("min_chars", 8)),
            max_sessions=int(body.get("max_sessions", 100)),
        ))

    def handle_train_ds_append(self, body):
        res = train_mod.append_dataset_example(
            dataset_name=body.get("name", "custom_sft.jsonl"),
            instruction=body.get("instruction", ""),
            output=body.get("output", ""),
            inp=body.get("input", ""),
        )
        _json_response(self, res, 200 if res.get("ok") else 400)

    def handle_train_ds_delete(self, body):
        _json_response(self, train_mod.delete_dataset(body.get("name", "")))

    def handle_train_ds_import(self, body):
        res = train_mod.import_dataset_file(body.get("filename", "imported.jsonl"), body.get("text", ""))
        _json_response(self, res, 200 if res.get("ok") else 400)

    def handle_train_ds_synthesize(self, body):
        res = train_mod.generate_synthetic_dataset(
            topic=body.get("topic", ""),
            count=body.get("count", 10),
            dataset_name=body.get("name", "synthetic_sft.jsonl"),
            cfg=load(),
        )
        _json_response(self, res, 200 if res.get("ok") else 400)

    def handle_train_autotune(self, body):
        _json_response(self, train_mod.autotune_for_gpu(
            model_id=body.get("model", "unsloth/Qwen3-4B-bnb-4bit"),
            method=body.get("method", "sft"),
        ))

    def handle_train_estimate(self, body):
        _json_response(self, train_mod.estimate_training_vram(
            model_id=body.get("model", "unsloth/Qwen3-4B-bnb-4bit"),
            max_seq_length=int(body.get("max_seq_length") or 2048),
            batch_size=int(body.get("batch_size") or 2),
            lora_r=int(body.get("lora_r") or 16),
            method=body.get("method", "sft"),
        ))

    def handle_train_eval(self, body):
        res = train_mod.eval_adapter(
            adapter_dir=body.get("adapter_dir", ""),
            prompt=body.get("prompt", ""),
            max_new_tokens=int(body.get("max_new_tokens") or 256),
        )
        _json_response(self, res, 200 if res.get("ok") else 400)

    def handle_train_layers(self, body):
        _json_response(self, train_mod.inspect_model_layers(body.get("model", "")))

    def handle_train_hf_search(self, body):
        res = train_mod.search_hf_models(
            query=body.get("query", ""),
            min_size=body.get("min_size", 0),
            max_size=body.get("max_size", 0),
            limit=int(body.get("limit") or 15),
        )
        _json_response(self, res, 200 if res.get("ok") else 400)

    def handle_train_hf_download(self, body):
        res = train_mod.download_hf_model(body.get("repo_id", ""))
        _json_response(self, res, 200 if res.get("ok") else 400)

    def handle_train_quantize(self, body):
        res = train_mod.quantize_gguf_standalone(
            input_gguf=body.get("input_gguf", ""),
            output_gguf=body.get("output_gguf", ""),
            quant_type=body.get("quant_type", "Q4_K_M"),
        )
        _json_response(self, res, 200 if res.get("ok") else 400)

    def handle_train_ds_clean(self, body):
        res = train_mod.clean_and_validate_dataset(body.get("name", ""))
        _json_response(self, res, 200 if res.get("ok") else 400)

    def handle_train_benchmark_gguf(self, body):
        res = train_mod.benchmark_gguf_model(
            gguf_path=body.get("gguf_path", ""),
            threads=body.get("threads", 6),
            ngl=body.get("ngl", 99),
        )
        _json_response(self, res, 200 if res.get("ok") else 400)

    def handle_files_pair(self, body):
        cfg = load()
        try:
            res = files_mod.pair(cfg, self.client_address[0], body.get("code", ""))
            payload = json.dumps({"ok": True, "expires": res["expires"]}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Set-Cookie", res["cookie"])
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except files_mod.FilesError as exc:
            _json_response(self, {"ok": False, "error": str(exc)}, exc.status)

    def handle_files_rotate(self, body):
        if not files_mod.is_local(self.client_address[0]):
            _json_response(self, {"ok": False, "error": "сброс кода доступен только с локального ПК"}, 403)
            return
        cfg = load()
        lan_url = "http://%s:%d" % (get_lan_ip(), int(cfg.get("port", 7788)))
        res = files_mod.rotate_pair(cfg)
        res = files_mod.desktop_pair_status(load(), lan_url=lan_url)
        _json_response(self, res)

    def handle_files_config(self, body):
        if not files_mod.is_local(self.client_address[0]):
            _json_response(self, {"ok": False, "error": "настройки редактора меняются только с локального ПК"}, 403)
            return
        try:
            cfg = load()
            files_mod.set_config(cfg, body)
            lan_url = "http://%s:%d" % (get_lan_ip(), int(cfg.get("port", 7788)))
            _json_response(self, files_mod.desktop_pair_status(load(), lan_url=lan_url))
        except files_mod.FilesError as exc:
            _json_response(self, {"ok": False, "error": str(exc)}, exc.status)

    def handle_files_save(self, body):
        cfg = load()
        if not files_mod.authorized(self.client_address[0], self.headers, cfg, write=True):
            _json_response(self, {"ok": False, "error": "нет прав на запись или не пройдено сопряжение"}, 403)
            return
        lroot = str(body.get("root") or "").strip() if files_mod.is_local(self.client_address[0]) else ""
        try:
            res = files_mod.save_file(cfg, body.get("path", ""), body.get("text", ""), body.get("revision"), local_root=lroot or None)
            _json_response(self, res)
        except files_mod.FilesError as exc:
            _json_response(self, {"ok": False, "error": str(exc)}, exc.status)

    def handle_files_mkdir(self, body):
        cfg = load()
        if not files_mod.authorized(self.client_address[0], self.headers, cfg, write=True):
            _json_response(self, {"ok": False, "error": "нет прав на создание папки"}, 403)
            return
        lroot = str(body.get("root") or "").strip() if files_mod.is_local(self.client_address[0]) else ""
        try:
            _json_response(self, files_mod.create_dir(cfg, body.get("path", ""), local_root=lroot or None))
        except files_mod.FilesError as exc:
            _json_response(self, {"ok": False, "error": str(exc)}, exc.status)

    def handle_files_rename(self, body):
        cfg = load()
        if not files_mod.authorized(self.client_address[0], self.headers, cfg, write=True):
            _json_response(self, {"ok": False, "error": "нет прав на переименование"}, 403)
            return
        lroot = str(body.get("root") or "").strip() if files_mod.is_local(self.client_address[0]) else ""
        try:
            _json_response(self, files_mod.rename_entry(cfg, body.get("old_path", ""), body.get("new_path", ""), local_root=lroot or None))
        except files_mod.FilesError as exc:
            _json_response(self, {"ok": False, "error": str(exc)}, exc.status)

    def handle_files_delete(self, body):
        cfg = load()
        if not files_mod.authorized(self.client_address[0], self.headers, cfg, write=True):
            _json_response(self, {"ok": False, "error": "нет прав на удаление"}, 403)
            return
        lroot = str(body.get("root") or "").strip() if files_mod.is_local(self.client_address[0]) else ""
        try:
            _json_response(self, files_mod.delete_entry(cfg, body.get("path", ""), local_root=lroot or None))
        except files_mod.FilesError as exc:
            _json_response(self, {"ok": False, "error": str(exc)}, exc.status)

    def handle_files_check(self, body):
        cfg = load()
        if not files_mod.authorized(self.client_address[0], self.headers, cfg, write=False):
            _json_response(self, {"ok": False, "error": "требуется код сопряжения редактора файлов"}, 401)
            return
        lroot = str(body.get("root") or "").strip() if files_mod.is_local(self.client_address[0]) else ""
        try:
            content = body.get("content") if "content" in body else None
            _json_response(self, files_mod.quick_check_file(cfg, body.get("path", ""), content=content, local_root=lroot or None))
        except files_mod.FilesError as exc:
            _json_response(self, {"ok": False, "error": str(exc)}, exc.status)

    def stream_events(self, sid, since):
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        with RUNS_LOCK:
            run = RUNS.get(sid)
        if run is None:
            data = session_mod.load(sid)
            if not data:
                self.send_event({"type": "error", "text": "session not found", "_i": 0})
                return
            for i, ev in enumerate(data.get("events") or []):
                if i >= since:
                    ev = dict(ev)
                    ev["_i"] = i
                    self.send_event(ev)
            return

        idx = max(0, since)
        if run is not None and idx > len(run.events):
            # If since is beyond current events of this run (e.g. stale since from previous run), reset to 0
            idx = 0
        try:
            while True:
                with run.cond:
                    run.cond.wait_for(lambda _i=idx: _i < len(run.events) or run.finished, timeout=1.0)
                    batch = run.events[idx:]
                    exhausted = run.finished and idx >= len(run.events)
                if batch:
                    for ev in batch:
                        self.send_event(ev)
                        idx = ev.get("_i", idx) + 1
                        if ev.get("type") in ("done", "stopped"):
                            return
                elif exhausted:
                    return
                else:
                    try:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                    except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError):
                        return
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError):
            pass

    def send_event(self, ev):
        try:
            data = "data: %s\n\n" % json.dumps(ev, ensure_ascii=False)
            self.wfile.write(data.encode("utf-8"))
            self.wfile.flush()
        except Exception:
            pass


def serve(cfg):
    """Слушать порт, перепривязываясь при смене lan_access из интерфейса."""
    try:
        while True:
            current = load()
            host, port = bind_address(current)
            server = make_server(current)

            def _stop(srv=server):
                time.sleep(0.35)  # дать ответу /api/config уйти клиенту
                try:
                    srv.shutdown()
                except OSError:
                    pass

            register_restarter(_stop)
            _RESTART.clear()
            print("LocalHarness server on http://%s:%d" % ("127.0.0.1", port))
            if host == "0.0.0.0":
                print("  LAN access enabled: http://%s:%d" % (get_lan_ip(), port))
            try:
                remote.autostart()
            except Exception as exc:
                print("  remote autostart: %s" % exc)
            try:
                fmod = _freellmapi_module()
                if fmod is not None and hasattr(fmod, "autostart_upstream_if_enabled"):
                    threading.Thread(
                        target=fmod.autostart_upstream_if_enabled,
                        args=(current,),
                        daemon=True,
                    ).start()
            except Exception:
                pass
            try:
                autostart_ollama(current)
            except Exception:
                pass
            try:
                dashboard_mod.start()
                scheduler_mod.start()
            except Exception:
                pass
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                return
            finally:
                register_restarter(None)
                server.server_close()
            if not _RESTART.is_set():
                return
    finally:
        register_restarter(None)
        try:
            dashboard_mod.stop()
        finally:
            scheduler_mod.stop()
