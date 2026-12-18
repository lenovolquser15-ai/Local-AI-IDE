"""Shared, opt-in Ollama load options and local-server CPU affinity.

Affinity limits Ollama's logical CPU capacity, not total Windows usage. GPU
utilization cannot be capped with num_gpu: that option counts model layers.
"""
import math
import os
import threading
import time
from urllib.parse import urlparse

from .config import as_int, normalize_context

DEFAULT_PROFILE = {
    "enabled": False, "cpu_pct": 50, "threads": 0,
    "gpu_layers": -1, "batch": 256, "gpu_warn_pct": 75,
}
_LOCK = threading.Lock()
_CACHE = {"key": None, "at": 0.0, "result": None}
_ORIGINAL = {}


def profile(cfg):
    raw = cfg.get("ollama_load_profile")
    raw = raw if isinstance(raw, dict) else {}
    return {
        "enabled": raw.get("enabled") is True,
        "cpu_pct": as_int(raw.get("cpu_pct"), 50, 10, 100),
        "threads": as_int(raw.get("threads"), 0, 0, 1024),
        "gpu_layers": as_int(raw.get("gpu_layers"), -1, -1, 999),
        "batch": as_int(raw.get("batch"), 256, 32, 2048),
        "gpu_warn_pct": as_int(raw.get("gpu_warn_pct"), 75, 10, 100),
    }


def cpu_budget(pct, available=None):
    available = list(available if available is not None else range(os.cpu_count() or 1))
    if not available:
        available = [0]
    count = max(1, min(len(available), math.floor(len(available) * pct / 100)))
    # Spread the budget instead of concentrating it on adjacent SMT siblings.
    return [available[i * len(available) // count] for i in range(count)]


def load_options(cfg):
    result = {
        "num_ctx": normalize_context(cfg.get("context_tokens"), 16384),
        "num_batch": as_int(cfg.get("lms_eval_batch"), 512, 64, 2048),
    }
    p = profile(cfg)
    if p["enabled"]:
        budget = len(cpu_budget(p["cpu_pct"]))
        result["num_batch"] = p["batch"]
        result["num_thread"] = min(p["threads"] or budget, budget)
        # -1 = scheduler auto; 0 = CPU; 999 = request every layer on GPU.
        result["num_gpu"] = p["gpu_layers"]
    return result


def apply_cpu_budget(cfg, force=False):
    """Touch only the verified loopback listener and its bundled runners.

    The daemon's affinity is set before loading so new runner processes inherit
    the same budget. Remote Ollama, unrelated apps and Windows are never touched.
    """
    from .ollama_mgr import api_root, find_binary
    url = urlparse(api_root(cfg))
    if url.hostname not in ("localhost", "127.0.0.1", "::1"):
        return {"ok": True, "applied": False, "reason": "remote_server"}
    p = profile(cfg)
    key = (api_root(cfg), tuple(p.items()))
    with _LOCK:
        if not force and _CACHE["key"] == key and time.monotonic() - _CACHE["at"] < 3:
            return dict(_CACHE["result"])
        if not p["enabled"] and not _ORIGINAL:
            return {"ok": True, "applied": False, "reason": "disabled"}
        try:
            import psutil
            if not hasattr(psutil.Process(), "cpu_affinity"):
                return {"ok": False, "applied": False, "reason": "affinity_unsupported"}
            available = psutil.Process().cpu_affinity()
            cores = cpu_budget(p["cpu_pct"], available)
            exe = os.path.normcase(os.path.realpath(find_binary(cfg)))
            listener_pids = {c.pid for c in psutil.net_connections(kind="tcp")
                             if c.status == psutil.CONN_LISTEN and c.laddr
                             and c.laddr.port == (url.port or 11434) and c.pid}
            touched, errors = [], []
            for pid in listener_pids:
                try:
                    server = psutil.Process(pid)
                    if os.path.normcase(os.path.realpath(server.exe())) != exe:
                        continue
                    if "serve" not in server.cmdline()[1:]:
                        continue
                    server_identity = (server.pid, server.create_time())
                    candidates = [server] + server.children(recursive=True)
                    lib = os.path.join(os.path.dirname(exe), "lib", "ollama") + os.sep
                    for proc in candidates:
                        try:
                            path = os.path.normcase(os.path.realpath(proc.exe()))
                            name = os.path.basename(path).lower()
                            if path != exe and not (path.startswith(lib) and name in (
                                    "ollama_llama_server.exe", "ollama_llama_server", "llama-server.exe", "llama-server")):
                                continue
                            identity = (proc.pid, proc.create_time())
                            if p["enabled"]:
                                original = proc.cpu_affinity()
                                if proc.pid != server.pid and original == cores:
                                    original = _ORIGINAL.get(server_identity, original)
                                _ORIGINAL.setdefault(identity, original)
                                proc.cpu_affinity(cores)
                            elif identity in _ORIGINAL:
                                proc.cpu_affinity(_ORIGINAL.pop(identity))
                            else:
                                continue
                            touched.append(proc.pid)
                        except psutil.Error as exc:
                            errors.append(type(exc).__name__)
                except psutil.Error as exc:
                    errors.append(type(exc).__name__)
            # Do not retain stale PIDs or let PID reuse restore another process.
            for identity in list(_ORIGINAL):
                try:
                    if psutil.Process(identity[0]).create_time() == identity[1]:
                        continue
                except psutil.Error:
                    pass
                _ORIGINAL.pop(identity, None)
            result = {"ok": not errors, "applied": bool(touched), "pids": touched,
                      "logical_cpus": len(available), "allowed_cpus": cores if p["enabled"] else [],
                      "cpu_pct": p["cpu_pct"], "errors": errors}
        except Exception as exc:
            # QoS is optional: denied OS inspection must not break inference.
            result = {"ok": False, "applied": False, "reason": str(exc)}
        _CACHE.update(key=key, at=time.monotonic(), result=result)
        return dict(result)
