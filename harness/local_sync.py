"""Local-only 1-click API key synchronization and guided single-account capture helper.

Disabled by default (`config.local_key_sync.enabled` is false/absent), so public
installations never see local-only controls or directories. When enabled in the
user's local config.json, provides:
1. Local folder scanning (.env, JSON, text token files, configured local gateways).
2. Self-service key issuance against operator's own token_abuse_engine gateway
   (`POST /dashboard/register`, no third-party CAPTCHA interaction).
3. Opening official provider API-key pages in the user's desktop browser so the
   user can complete login/CAPTCHA themselves on their own single account, plus
   strict prefix-matched clipboard API-key capture.
"""
import ctypes
import json
import os
import re
import webbrowser

from . import config as config_mod
from . import netio

_SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "build", "dist", ".pytest_cache", ".ruff_cache"}

_KEY_PATTERNS = (
    ("groq", re.compile(r"\b(gsk_[A-Za-z0-9]{20,})\b")),
    ("cerebras", re.compile(r"\b(csk-[A-Za-z0-9_-]{20,})\b")),
    ("gemini", re.compile(r"\b(AIza[0-9A-Za-z_-]{30,})\b")),
    ("openrouter", re.compile(r"\b(sk-or-(?:v1-)?[0-9A-Za-z_-]{20,})\b")),
    ("nvidia", re.compile(r"\b(nvapi-[A-Za-z0-9_-]{20,})\b")),
    ("huggingface", re.compile(r"\b(hf_[A-Za-z0-9]{20,})\b")),
    ("github", re.compile(r"\b((?:ghp|github_pat)_[A-Za-z0-9_]{20,})\b")),
)


def is_enabled(cfg=None):
    cur = cfg if isinstance(cfg, dict) else config_mod.load()
    lcfg = cur.get("local_key_sync")
    return bool(isinstance(lcfg, dict) and lcfg.get("enabled"))


def sync_config(cfg=None):
    cur = cfg if isinstance(cfg, dict) else config_mod.load()
    raw = cur.get("local_key_sync")
    return dict(raw) if isinstance(raw, dict) else {}


def detect_key_in_text(text):
    """Extract strict provider + API key pair from arbitrary pasted/clipboard text."""
    s = str(text or "").strip()
    if not s or len(s) > 4096:
        return None
    for prov, pat in _KEY_PATTERNS:
        m = pat.search(s)
        if m:
            return {"provider": prov, "api_key": m.group(1)}
    return None


def read_clipboard_text():
    """Read plain Unicode text from Windows clipboard (returns '' on unsupported OS)."""
    if os.name != "nt":
        return ""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    CF_UNICODETEXT = 13
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_int
    user32.GetClipboardData.argtypes = [ctypes.c_uint]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = ctypes.c_int
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_int

    if not user32.OpenClipboard(None):
        return ""
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr) or ""
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def _scan_dir_for_keys(sync_dir, fmod):
    """Scan local sync_dir (depth <= 2) for .env files, configured gateways, and API keys."""
    found = []
    if not sync_dir or not os.path.isdir(sync_dir):
        return found

    env_paths = [os.path.join(sync_dir, ".env")]
    for sub in sorted(os.listdir(sync_dir)):
        sub_p = os.path.join(sync_dir, sub)
        if os.path.isdir(sub_p) and sub not in _SKIP_DIRS:
            env_paths.append(os.path.join(sub_p, ".env"))

    for ep in env_paths:
        if os.path.isfile(ep):
            try:
                raw = open(ep, "r", encoding="utf-8", errors="replace").read()
            except Exception:
                continue
            res = fmod._tool_keys(config_mod.load(), {"action": "import_env", "text": raw})
            if res.get("ok"):
                for item in res.get("added") or []:
                    item["via"] = os.path.basename(os.path.dirname(ep)) or ".env"
                    found.append(item)
            # Also detect local token_abuse_engine GATEWAY_API_KEY + GATEWAY_HOST/PORT in .env
            kv = {}
            for raw_line in raw.splitlines():
                line = raw_line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    kv[k.strip().upper()] = v.strip().strip('"').strip("'")
            gw_key = kv.get("GATEWAY_API_KEY") or ""
            gw_port = kv.get("GATEWAY_PORT") or ""
            gw_host = kv.get("GATEWAY_HOST") or "127.0.0.1"
            if gw_key and gw_port:
                gw_url = f"http://{gw_host}:{gw_port}/v1"
                r2 = fmod._tool_keys(config_mod.load(), {
                    "action": "add",
                    "provider": "ai_provider_local",
                    "label": f"Local Gateway (:{gw_port})",
                    "base_url": gw_url,
                    "api_key": gw_key,
                    "priority": 3,
                })
                if r2.get("ok"):
                    found.append({**r2, "via": os.path.basename(os.path.dirname(ep)) or ".env"})

    # Bounded scan of small config/text files inside sync_dir (depth <= 1) for standard API key prefixes
    scan_files = []
    for root, dirs, files in os.walk(sync_dir):
        rel = os.path.relpath(root, sync_dir)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
        if depth > 2:
            dirs[:] = []
            continue
        for fname in files:
            low = fname.lower()
            if not low.endswith((".py", ".txt", ".json", ".yaml", ".yml", ".env")):
                continue
            fpath = os.path.join(root, fname)
            try:
                if os.path.getsize(fpath) > 256_000:
                    continue
            except OSError:
                continue
            scan_files.append(fpath)

    seen_keys = set()
    for fpath in scan_files:
        try:
            text = open(fpath, "r", encoding="utf-8", errors="replace").read()
        except Exception:
            continue
        for prov, pat in _KEY_PATTERNS:
            for m in pat.finditer(text):
                key_val = m.group(1)
                if (prov, key_val) in seen_keys:
                    continue
                seen_keys.add((prov, key_val))
                res = fmod._tool_keys(config_mod.load(), {"action": "add", "provider": prov, "api_key": key_val})
                if res.get("ok"):
                    found.append({
                        "id": res["id"],
                        "provider": res["provider"],
                        "masked_key": res["masked_key"],
                        "via": os.path.basename(fpath),
                    })
    return found


def sync_local_sources(cfg, fmod):
    """Run local 1-click key fill: configured gateways + sync_dir scan + optional /dashboard/register."""
    lcfg = sync_config(cfg)
    if not lcfg.get("enabled"):
        return {"ok": False, "error": "local_key_sync is not enabled"}

    added = []
    notes = []

    # 1. Sync explicit personal gateways defined in local config.json
    for gw in lcfg.get("gateways") or []:
        if not isinstance(gw, dict) or not gw.get("base_url") or not gw.get("api_key"):
            continue
        res = fmod._tool_keys(cfg, {
            "action": "add",
            "provider": gw.get("provider") or "custom_gw",
            "label": gw.get("label") or gw.get("provider") or "Custom Gateway",
            "base_url": gw["base_url"],
            "api_key": gw["api_key"],
            "priority": gw.get("priority", 5),
            "models": gw.get("models") if isinstance(gw.get("models"), dict) else None,
            "extra_models": gw.get("extra_models") if isinstance(gw.get("extra_models"), list) else None,
        })
        if res.get("ok"):
            added.append({**res, "via": "gateway_config"})

    # 2. Scan local directory (.env, text files, scripts)
    sdir = str(lcfg.get("dir") or "").strip()
    if sdir:
        added.extend(_scan_dir_for_keys(sdir, fmod))

    # 3. Admin-issued unlimited/high-quota client keys on user's own gateway (POST /admin/api-keys)
    for adm in lcfg.get("admin_issue") or []:
        if not isinstance(adm, dict) or not adm.get("url") or not adm.get("admin_key"):
            continue
        adm_url = str(adm["url"]).rstrip("/")
        prov = str(adm.get("provider") or "admin_gw").strip().lower()
        endpoint = adm_url + ("/admin/api-keys" if not adm_url.endswith("/api-keys") else "")
        gw_base = str(adm.get("base_url") or (re.sub(r"/admin/api-keys$", "", endpoint).rstrip("/") + "/v1"))
        try:
            resp = netio.request(
                "POST",
                endpoint,
                headers={
                    "Authorization": f"Bearer {adm['admin_key']}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                data=json.dumps({
                    "name": adm.get("name") or "localharness",
                    "rpm_limit": int(adm.get("rpm_limit") if adm.get("rpm_limit") is not None else 1000),
                    "rpd_limit": int(adm.get("rpd_limit") if adm.get("rpd_limit") is not None else 100000),
                    "token_limit": int(adm.get("token_limit") if adm.get("token_limit") is not None else 0),
                    "metadata": {"source": "localharness"},
                }).encode("utf-8"),
                timeout=5.0,
                max_bytes=65536,
            )
            if 200 <= int(resp.get("status") or 0) < 300:
                payload = json.loads(resp.get("text") or "{}")
                new_key = str(payload.get("api_key") or "").strip()
                if new_key:
                    res = fmod._tool_keys(cfg, {
                        "action": "add",
                        "provider": prov,
                        "label": adm.get("label") or f"{prov} (без лимита)",
                        "base_url": gw_base,
                        "api_key": new_key,
                        "priority": int(adm.get("priority") or 2),
                        "models": adm.get("models") if isinstance(adm.get("models"), dict) else None,
                    })
                    if res.get("ok"):
                        added.append({**res, "via": "admin/api-keys", "token_limit": adm.get("token_limit", 0)})
            else:
                notes.append(f"{prov}: /admin/api-keys HTTP {resp.get('status')}")
        except Exception as exc:
            notes.append(f"{prov}: админ-шлюз недоступен ({type(exc).__name__})")

    # 4. Self-register a client key on user's own token_abuse_engine gateway (/dashboard/register)
    for reg in lcfg.get("self_register") or []:
        if not isinstance(reg, dict) or not reg.get("url"):
            continue
        reg_url = str(reg["url"]).rstrip("/")
        prov = str(reg.get("provider") or "self_gw").strip().lower()
        existing = fmod._collect_entries(cfg, provider_filter=prov)
        if existing and not reg.get("force"):
            notes.append(f"{prov}: ключ шлюза уже в пуле")
            continue
        endpoint = reg_url + ("/dashboard/register" if not reg_url.endswith("/register") else "")
        gw_base = str(reg.get("base_url") or (re.sub(r"/dashboard/register$", "", endpoint).rstrip("/") + "/v1"))
        try:
            resp = netio.request(
                "POST",
                endpoint,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                data=json.dumps({"name": reg.get("name") or "localharness", "daily_drip": int(reg.get("daily_drip") or 100000)}).encode("utf-8"),
                timeout=6.0,
                max_bytes=65536,
            )
            if 200 <= int(resp.get("status") or 0) < 300:
                payload = json.loads(resp.get("text") or "{}")
                new_key = str(payload.get("api_key") or "").strip()
                if new_key:
                    res = fmod._tool_keys(cfg, {
                        "action": "add",
                        "provider": prov,
                        "label": reg.get("label") or prov,
                        "base_url": gw_base,
                        "api_key": new_key,
                        "priority": int(reg.get("priority") or 4),
                        "models": reg.get("models") if isinstance(reg.get("models"), dict) else None,
                    })
                    if res.get("ok"):
                        added.append({**res, "via": "dashboard/register"})
                else:
                    notes.append(f"{prov}: ответ без api_key")
            else:
                notes.append(f"{prov}: /dashboard/register HTTP {resp.get('status')}")
        except Exception as exc:
            notes.append(f"{prov}: шлюз недоступен ({type(exc).__name__})")

    return {
        "ok": True,
        "synced": len(added),
        "added": added,
        "notes": notes,
        "total_keys": len(fmod._collect_entries(cfg)),
    }


def open_provider_pages(providers, fmod):
    """Open official API key / signup pages in the user's browser for manual login & key creation."""
    by_id = {p["id"]: p for p in fmod.PROVIDERS_CATALOG}
    opened = []
    for pid in providers or []:
        meta = by_id.get(str(pid).strip().lower())
        if not meta or not meta.get("signup_url"):
            continue
        url = meta["signup_url"]
        try:
            webbrowser.open_new_tab(url)
            opened.append({"provider": meta["id"], "url": url})
        except Exception:
            pass
    return {"ok": True, "opened": opened}
