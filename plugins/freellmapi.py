"""Author Plugin: FreeLLMAPI — Free-Tier LLM Aggregator & Failover Router for LocalHarness.

Based on https://github.com/tashfeenahmed/freellmapi:
- Connects to a running local FreeLLMAPI gateway (http://127.0.0.1:3001/v1 or :31415/v1),
  or installs/starts the upstream repository (Node.js / Docker).
- Includes a zero-dependency built-in multi-provider free-tier router & local OpenAI-compatible
  proxy (/v1/models, /v1/chat/completions) with automatic 429/5xx failover, cooldown tracking,
  token usage accounting, and one-click integration into LocalHarness providers.
"""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import shutil
import subprocess
import threading
import time

from harness import config as config_mod
from harness import netio

NAME = "freellmapi"
AUTHOR = "LocalHarness Core Team"
VERSION = "1.0"
DESC = (
    "Авторский плагин бесплатных токенов на базе tashfeenahmed/freellmapi: "
    "агрегатор free-tier провайдеров (Groq, Cerebras, Gemini, OpenRouter :free, "
    "Mistral, GitHub Models, NVIDIA NIM, SambaNova, HuggingFace), авто-failover при 429 "
    "и встроенный локальный OpenAI-совместимый шлюз."
)

SETTINGS = [
    {"key": "gateway_url", "label": "URL шлюза FreeLLMAPI (локальный или upstream)", "type": "string", "default": "http://127.0.0.1:3001/v1"},
    {"key": "gateway_api_key", "label": "Единый ключ FreeLLMAPI (если используется upstream-шлюз)", "type": "password", "default": ""},
    {"key": "proxy_port", "label": "Порт встроенного локального роутера", "type": "number", "default": 3001},
    {"key": "default_strategy", "label": "Стратегия роутинга (auto | auto:fast | auto:smart | auto:balanced)", "type": "string", "default": "auto"},
    {"key": "auto_start_proxy", "label": "Автозапуск встроенного прокси при выборе провайдера freellmapi", "type": "bool", "default": True},
    {"key": "groq_api_key", "label": "Groq API Key (бесплатный быстрый тир)", "type": "password", "default": ""},
    {"key": "cerebras_api_key", "label": "Cerebras API Key (~1M бесплатных токенов/день)", "type": "password", "default": ""},
    {"key": "gemini_api_key", "label": "Google AI Studio / Gemini API Key", "type": "password", "default": ""},
    {"key": "openrouter_api_key", "label": "OpenRouter API Key (для :free моделей)", "type": "password", "default": ""},
    {"key": "mistral_api_key", "label": "Mistral API Key (Experiment free tier)", "type": "password", "default": ""},
    {"key": "nvidia_api_key", "label": "NVIDIA NIM API Key (build.nvidia.com)", "type": "password", "default": ""},
    {"key": "github_token", "label": "GitHub PAT (для GitHub Models)", "type": "password", "default": ""},
    {"key": "sambanova_api_key", "label": "SambaNova Cloud API Key", "type": "password", "default": ""},
    {"key": "hf_token", "label": "Hugging Face Token (router.huggingface.co)", "type": "password", "default": ""},
]

UPSTREAM_REPO = "https://github.com/tashfeenahmed/freellmapi.git"

# Free-tier providers catalog aligned with tashfeenahmed/freellmapi
PROVIDERS_CATALOG = [
    {
        "id": "groq",
        "name": "Groq",
        "base_url": "https://api.groq.com/openai/v1",
        "signup_url": "https://console.groq.com/keys",
        "env_vars": ["GROQ_API_KEY"],
        "setting_key": "groq_api_key",
        "tier": "fast",
        "quota_note": "Бесплатный LPU-тир: ~30-60 RPM, ~6K-14K RPD в зависимости от модели",
        "models": {
            "fast": "llama-3.1-8b-instant",
            "balanced": "llama-3.3-70b-versatile",
            "smart": "qwen/qwen3-32b",
        },
        "priority": 10,
    },
    {
        "id": "cerebras",
        "name": "Cerebras",
        "base_url": "https://api.cerebras.ai/v1",
        "signup_url": "https://cloud.cerebras.ai/",
        "env_vars": ["CEREBRAS_API_KEY"],
        "setting_key": "cerebras_api_key",
        "tier": "fast",
        "quota_note": "Бесплатный тир: ~1M токенов/день и сверхбыстрый инференс",
        "models": {
            "fast": "llama3.1-8b",
            "balanced": "llama-3.3-70b",
            "smart": "qwen-3-32b",
        },
        "priority": 15,
    },
    {
        "id": "gemini",
        "name": "Google AI Studio (Gemini)",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "signup_url": "https://aistudio.google.com/apikey",
        "env_vars": ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
        "setting_key": "gemini_api_key",
        "tier": "smart",
        "quota_note": "Бесплатный API-тир Google AI Studio (Flash / Pro с лимитами RPM/RPD)",
        "models": {
            "fast": "gemini-2.5-flash-lite",
            "balanced": "gemini-2.5-flash",
            "smart": "gemini-2.5-pro",
        },
        "priority": 20,
    },
    {
        "id": "openrouter",
        "name": "OpenRouter (:free)",
        "base_url": "https://openrouter.ai/api/v1",
        "signup_url": "https://openrouter.ai/keys",
        "env_vars": ["OPENROUTER_API_KEY"],
        "setting_key": "openrouter_api_key",
        "tier": "smart",
        "quota_note": "Бесплатные модели с суффиксом :free (до ~20 RPM / ~50-1000 RPD)",
        "models": {
            "fast": "meta-llama/llama-3.3-70b-instruct:free",
            "balanced": "qwen/qwen3-coder:free",
            "smart": "deepseek/deepseek-r1:free",
        },
        "priority": 25,
        "extra_headers": {"HTTP-Referer": "https://github.com/lenovolquser15-ai/Local-AI-IDE", "X-Title": "LocalHarness-FreeLLMAPI"},
    },
    {
        "id": "mistral",
        "name": "Mistral AI (Experiment)",
        "base_url": "https://api.mistral.ai/v1",
        "signup_url": "https://console.mistral.ai/api-keys",
        "env_vars": ["MISTRAL_API_KEY"],
        "setting_key": "mistral_api_key",
        "tier": "balanced",
        "quota_note": "Бесплатный тариф Experiment (большой месячный лимит токенов на 1 RPS)",
        "models": {
            "fast": "ministral-8b-latest",
            "balanced": "mistral-small-latest",
            "smart": "codestral-latest",
        },
        "priority": 30,
    },
    {
        "id": "github",
        "name": "GitHub Models",
        "base_url": "https://models.inference.ai.azure.com",
        "signup_url": "https://github.com/settings/tokens",
        "env_vars": ["GITHUB_TOKEN"],
        "setting_key": "github_token",
        "tier": "smart",
        "quota_note": "Бесплатный лимит запросов по обычному GitHub PAT (GPT-4o / DeepSeek / Llama)",
        "models": {
            "fast": "gpt-4o-mini",
            "balanced": "gpt-4o",
            "smart": "DeepSeek-R1",
        },
        "priority": 35,
    },
    {
        "id": "nvidia",
        "name": "NVIDIA NIM",
        "base_url": "https://integrate.api.nvidia.com/v1",
        "signup_url": "https://build.nvidia.com/",
        "env_vars": ["NVIDIA_API_KEY", "NVAPI_KEY"],
        "setting_key": "nvidia_api_key",
        "tier": "smart",
        "quota_note": "Бесплатные стартовые кредиты разработчика (1000-5000 запросов)",
        "models": {
            "fast": "meta/llama-3.1-8b-instruct",
            "balanced": "qwen/qwen2.5-coder-32b-instruct",
            "smart": "deepseek-ai/deepseek-r1",
        },
        "priority": 40,
    },
    {
        "id": "sambanova",
        "name": "SambaNova Cloud",
        "base_url": "https://api.sambanova.ai/v1",
        "signup_url": "https://cloud.sambanova.ai/",
        "env_vars": ["SAMBANOVA_API_KEY"],
        "setting_key": "sambanova_api_key",
        "tier": "fast",
        "quota_note": "Бесплатный разработческий тир на RDU-ускорителях",
        "models": {
            "fast": "Meta-Llama-3.1-8B-Instruct",
            "balanced": "Meta-Llama-3.3-70B-Instruct",
            "smart": "DeepSeek-R1-Distill-Llama-70B",
        },
        "priority": 45,
    },
    {
        "id": "huggingface",
        "name": "Hugging Face Inference",
        "base_url": "https://router.huggingface.co/v1",
        "signup_url": "https://huggingface.co/settings/tokens",
        "env_vars": ["HF_TOKEN", "HUGGINGFACE_TOKEN"],
        "setting_key": "hf_token",
        "tier": "balanced",
        "quota_note": "Бесплатный serverless-роутер HF (нужен токен с правом Inference)",
        "models": {
            "fast": "Qwen/Qwen2.5-7B-Instruct",
            "balanced": "Qwen/Qwen2.5-Coder-32B-Instruct",
            "smart": "deepseek-ai/DeepSeek-R1",
        },
        "priority": 50,
    },
]

_CATALOG_BY_ID = {p["id"]: p for p in PROVIDERS_CATALOG}
_LOCK = threading.RLock()
_COOLDOWNS = {}  # key_id -> unix timestamp until ready
_PROXY_STATE = {"server": None, "thread": None, "port": 0, "started_at": 0.0}
_UPSTREAM_PROC = {"proc": None, "cwd": "", "port": 3001}


def _plugin_settings(cfg=None):
    cur = cfg if isinstance(cfg, dict) else config_mod.load()
    return dict(((cur.get("plugin_settings") or {}).get(NAME)) or {})


def _pool_path():
    return os.path.join(config_mod.data_dir(), "freellmapi_pool.json")


def _upstream_dir():
    return os.path.join(config_mod.data_dir(), "freellmapi")


def _mask_key(key):
    s = str(key or "").strip()
    if len(s) <= 8:
        return "*" * len(s)
    return s[:4] + "…" + s[-4:]


def _key_id(provider_id, api_key):
    digest = hashlib.sha256(f"{provider_id}:{api_key}".encode("utf-8")).hexdigest()[:12]
    return f"{provider_id}_{digest}"


def _load_pool():
    path = _pool_path()
    default = {
        "keys": [],
        "usage": {
            "requests": 0,
            "failovers": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "by_provider": {},
        },
    }
    if not os.path.isfile(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return default
        data.setdefault("keys", [])
        usage = data.setdefault("usage", {})
        for k, v in default["usage"].items():
            usage.setdefault(k, dict(v) if isinstance(v, dict) else v)
        return data
    except Exception:
        return default


def _save_pool(data):
    path = _pool_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def _record_usage(provider_id, prompt_tok, comp_tok, total_tok, failover=False):
    with _LOCK:
        pool = _load_pool()
        u = pool["usage"]
        u["requests"] = int(u.get("requests") or 0) + 1
        if failover:
            u["failovers"] = int(u.get("failovers") or 0) + 1
        u["prompt_tokens"] = int(u.get("prompt_tokens") or 0) + int(prompt_tok or 0)
        u["completion_tokens"] = int(u.get("completion_tokens") or 0) + int(comp_tok or 0)
        u["total_tokens"] = int(u.get("total_tokens") or 0) + int(total_tok or 0)
        bp = u.setdefault("by_provider", {})
        cur = bp.setdefault(provider_id, {"requests": 0, "tokens": 0, "errors": 0})
        cur["requests"] += 1
        cur["tokens"] += int(total_tok or 0)
        _save_pool(pool)


def _record_error(provider_id):
    with _LOCK:
        pool = _load_pool()
        bp = pool["usage"].setdefault("by_provider", {})
        cur = bp.setdefault(provider_id, {"requests": 0, "tokens": 0, "errors": 0})
        cur["errors"] += 1
        _save_pool(pool)


def _collect_entries(cfg=None, provider_filter=""):
    """Gather all configured keys from pool file, plugin SETTINGS, and environment variables."""
    ps = _plugin_settings(cfg)
    pool = _load_pool()
    seen = set()
    entries = []
    pf = str(provider_filter or "").strip().lower()

    def _add(prov_id, api_key, label="", base_url="", model="", priority=None, source="pool"):
        pid = str(prov_id or "").strip().lower()
        key = str(api_key or "").strip()
        if not pid or not key:
            return
        if pf and pid != pf:
            return
        dedup = (pid, key)
        if dedup in seen:
            return
        seen.add(dedup)
        meta = _CATALOG_BY_ID.get(pid) or {}
        entries.append({
            "id": _key_id(pid, key),
            "provider": pid,
            "provider_name": meta.get("name") or pid,
            "label": label or meta.get("name") or pid,
            "api_key": key,
            "masked_key": _mask_key(key),
            "base_url": (base_url or meta.get("base_url") or "").rstrip("/"),
            "models": dict(meta.get("models") or {}),
            "custom_model": str(model or "").strip(),
            "extra_headers": dict(meta.get("extra_headers") or {}),
            "priority": int(priority if priority is not None else meta.get("priority", 60)),
            "source": source,
        })

    for row in pool.get("keys") or []:
        if not isinstance(row, dict) or row.get("enabled", True) is False:
            continue
        _add(
            row.get("provider"),
            row.get("api_key"),
            label=row.get("label") or "",
            base_url=row.get("base_url") or "",
            model=row.get("model") or "",
            priority=row.get("priority"),
            source="pool",
        )

    for prov in PROVIDERS_CATALOG:
        s_key = prov.get("setting_key")
        if s_key and ps.get(s_key):
            _add(prov["id"], ps[s_key], priority=prov.get("priority"), source="settings")
        for env_name in prov.get("env_vars") or []:
            val = os.environ.get(env_name)
            if val:
                _add(prov["id"], val, priority=prov.get("priority"), source=f"env:{env_name}")

    entries.sort(key=lambda item: item["priority"])
    return entries


def _probe_gateway(url, api_key="", timeout=2.5):
    base = str(url or "").strip().rstrip("/")
    if not base:
        return {"alive": False, "url": "", "models": []}
    if not base.endswith("/v1"):
        cand_models = base + "/v1/models"
        base_v1 = base + "/v1"
    else:
        cand_models = base + "/models"
        base_v1 = base
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        res = netio.request("GET", cand_models, headers=headers, timeout=timeout, max_bytes=512_000)
        if 200 <= int(res.get("status") or 0) < 300:
            payload = json.loads(res.get("text") or "{}")
            models = [m.get("id") for m in (payload.get("data") or []) if isinstance(m, dict) and m.get("id")]
            return {"alive": True, "url": base_v1, "models": models}
    except Exception:
        pass
    return {"alive": False, "url": base_v1, "models": []}


def _detect_upstream_gateway(cfg=None):
    ps = _plugin_settings(cfg)
    gw_url = str(ps.get("gateway_url") or "http://127.0.0.1:3001/v1").strip()
    gw_key = str(ps.get("gateway_api_key") or os.environ.get("FREELLMAPI_KEY") or "").strip()
    candidates = [gw_url, "http://127.0.0.1:3001/v1", "http://127.0.0.1:31415/v1"]
    seen = set()
    for url in candidates:
        norm = url.rstrip("/")
        if norm in seen:
            continue
        seen.add(norm)
        # Skip probing our own in-process proxy port as "upstream"
        if _PROXY_STATE.get("server") and f":{_PROXY_STATE['port']}" in norm:
            continue
        probe = _probe_gateway(norm, api_key=gw_key, timeout=1.5)
        if probe["alive"]:
            return {**probe, "api_key": gw_key}
    return {"alive": False, "url": gw_url, "models": [], "api_key": gw_key}


def _pick_model_for_entry(entry, requested_model="", strategy="auto"):
    req = str(requested_model or "").strip()
    strat = str(strategy or "auto").strip().lower()
    if strat.startswith("auto:"):
        tier = strat.split(":", 1)[1]
    elif strat in ("fast", "smart", "balanced"):
        tier = strat
    else:
        tier = "balanced"

    # Explicit provider/model syntax e.g. "groq/llama-3.3-70b-versatile" or "gemini/gemini-2.5-flash"
    if req and not req.startswith("auto"):
        if "/" in req:
            prefix, rest = req.split("/", 1)
            if prefix.lower() == entry["provider"]:
                return rest
        if entry["provider"] == "openrouter" and ":" in req:
            return req
        if "/" not in req and entry["provider"] != "openrouter":
            return req

    if entry.get("custom_model"):
        return entry["custom_model"]
    models = entry.get("models") or {}
    return models.get(tier) or models.get("balanced") or models.get("fast") or "auto"


def _call_openai_compat(base_url, api_key, payload, extra_headers=None, timeout=45.0):
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "LocalHarness-FreeLLMAPI/1.0",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if extra_headers:
        headers.update(extra_headers)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    res = netio.request("POST", url, headers=headers, body=body, timeout=timeout, max_bytes=4_000_000)
    status = int(res.get("status") or 0)
    text = res.get("text") or ""
    if status >= 400:
        return {"ok": False, "status": status, "error": text[:500]}
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        return {"ok": False, "status": status, "error": f"invalid JSON from upstream: {exc}"}
    return {"ok": True, "status": status, "data": parsed}


def _route_chat_completion(cfg, payload, strategy="auto", provider_filter="", try_gateway=True):
    """Execute an OpenAI-compatible chat completion with automatic 429/5xx failover."""
    req_model = str(payload.get("model") or "").strip()
    eff_strategy = req_model if req_model.startswith("auto") else (strategy or "auto")
    ps = _plugin_settings(cfg)

    # 1. If user runs tashfeenahmed/freellmapi gateway and either asks for local_gateway or has no direct pool keys
    entries = _collect_entries(cfg, provider_filter=provider_filter)
    gw = _detect_upstream_gateway(cfg) if try_gateway else {"alive": False}
    if (eff_strategy == "local_gateway" or not entries) and gw.get("alive"):
        gw_payload = dict(payload)
        gw_payload["model"] = req_model or (ps.get("default_strategy") or "auto")
        gw_payload["stream"] = False
        res = _call_openai_compat(gw["url"], gw.get("api_key") or "freellmapi", gw_payload)
        if res.get("ok"):
            data = res["data"]
            usage = data.get("usage") or {}
            _record_usage(
                "freellmapi_gateway",
                usage.get("prompt_tokens", 0),
                usage.get("completion_tokens", 0),
                usage.get("total_tokens", 0),
            )
            return {"ok": True, "routed_via": "upstream_gateway", "provider": "freellmapi_gateway", "data": data}
        if eff_strategy == "local_gateway":
            return {"ok": False, "error": f"Upstream FreeLLMAPI HTTP {res.get('status')}: {res.get('error')}"}

    if not entries:
        return {
            "ok": False,
            "error": (
                "В пуле FreeLLMAPI нет ни одного API-ключа и не запущен внешний шлюз на :3001. "
                "Вызови `freellmapi_providers` чтобы выбрать бесплатного провайдера, затем `freellmapi_keys` "
                "(action='add', provider='groq'|'cerebras'|'gemini'|'openrouter'|..., api_key='...') "
                "или добавь ключ в Настройках плагина."
            ),
        }

    # Filter out keys on active 429 cooldown unless all are cooling down
    now = time.time()
    with _LOCK:
        ready = [e for e in entries if _COOLDOWNS.get(e["id"], 0) <= now]
    candidates = ready or entries

    # If user explicitly passed a provider prefix like "groq/..." put that provider first
    if "/" in req_model and not req_model.startswith("auto"):
        pref = req_model.split("/", 1)[0].lower()
        if pref in _CATALOG_BY_ID:
            candidates = sorted(candidates, key=lambda e: (0 if e["provider"] == pref else 1, e["priority"]))

    errors = []
    for idx, entry in enumerate(candidates):
        model_id = _pick_model_for_entry(entry, requested_model=req_model, strategy=eff_strategy)
        up_payload = dict(payload)
        up_payload["model"] = model_id
        up_payload["stream"] = False
        up_payload.pop("stream_options", None)

        res = _call_openai_compat(
            entry["base_url"],
            entry["api_key"],
            up_payload,
            extra_headers=entry.get("extra_headers"),
        )
        if res.get("ok"):
            data = res["data"]
            usage = data.get("usage") or {}
            _record_usage(
                entry["provider"],
                usage.get("prompt_tokens", 0),
                usage.get("completion_tokens", 0),
                usage.get("total_tokens", 0),
                failover=(idx > 0),
            )
            return {
                "ok": True,
                "routed_via": "builtin_pool",
                "provider": entry["provider"],
                "provider_name": entry["provider_name"],
                "model_used": model_id,
                "failover_attempts": idx,
                "data": data,
            }

        status = int(res.get("status") or 0)
        err_msg = res.get("error") or "unknown error"
        errors.append(f"{entry['provider']}({model_id}) HTTP {status}: {err_msg[:140]}")
        _record_error(entry["provider"])
        cooldown = 60.0 if status == 429 else (180.0 if status in (401, 403) else 25.0)
        with _LOCK:
            _COOLDOWNS[entry["id"]] = time.time() + cooldown

    return {
        "ok": False,
        "error": "Все провайдеры в пуле FreeLLMAPI ответили ошибкой: " + " | ".join(errors[:5]),
        "attempts": len(candidates),
    }


def _available_proxy_models(cfg=None):
    models = [
        {"id": "auto", "object": "model", "owned_by": "freellmapi"},
        {"id": "auto:fast", "object": "model", "owned_by": "freellmapi"},
        {"id": "auto:smart", "object": "model", "owned_by": "freellmapi"},
        {"id": "auto:balanced", "object": "model", "owned_by": "freellmapi"},
    ]
    seen = {m["id"] for m in models}
    for entry in _collect_entries(cfg):
        for m_name in (entry.get("models") or {}).values():
            mid = f"{entry['provider']}/{m_name}"
            if mid not in seen:
                seen.add(mid)
                models.append({"id": mid, "object": "model", "owned_by": entry["provider"]})
    return models


class _FreeLLMProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _send_json(self, code, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/health", "/api/health"):
            cfg = config_mod.load()
            self._send_json(200, {
                "ok": True,
                "service": "LocalHarness-FreeLLMAPI-Router",
                "keys": len(_collect_entries(cfg)),
                "usage": _load_pool().get("usage"),
            })
            return
        if path in ("/v1/models", "/models"):
            cfg = config_mod.load()
            self._send_json(200, {"object": "list", "data": _available_proxy_models(cfg)})
            return
        self._send_json(404, {"error": {"message": f"Unknown endpoint: {path}"}})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path not in ("/v1/chat/completions", "/chat/completions"):
            self._send_json(404, {"error": {"message": f"Unsupported endpoint: {path}"}})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(min(length, 8_000_000)) if length > 0 else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError as exc:
            self._send_json(400, {"error": {"message": f"Invalid JSON: {exc}"}})
            return

        cfg = config_mod.load()
        routed = _route_chat_completion(cfg, payload, try_gateway=False)
        if not routed.get("ok"):
            self._send_json(502, {"error": {"message": routed.get("error") or "Upstream failover failed"}})
            return
        self._send_json(200, routed["data"])


def _start_builtin_proxy(port=3001):
    port = max(1024, min(65535, int(port or 3001)))
    with _LOCK:
        if _PROXY_STATE.get("server") is not None:
            return {"ok": True, "already_running": True, "port": _PROXY_STATE["port"],
                    "base_url": f"http://127.0.0.1:{_PROXY_STATE['port']}/v1"}
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", port), _FreeLLMProxyHandler)
            srv.daemon_threads = True
        except OSError as exc:
            return {"ok": False, "error": f"Порт {port} уже занят (возможно уже запущен FreeLLMAPI): {exc}"}
        th = threading.Thread(target=srv.serve_forever, daemon=True, name="lh-freellmapi-proxy")
        th.start()
        _PROXY_STATE.update({"server": srv, "thread": th, "port": port, "started_at": time.time()})
        return {"ok": True, "started": True, "port": port, "base_url": f"http://127.0.0.1:{port}/v1"}


def _stop_builtin_proxy():
    with _LOCK:
        srv = _PROXY_STATE.get("server")
        if not srv:
            return {"ok": True, "was_running": False}
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass
        _PROXY_STATE.update({"server": None, "thread": None, "port": 0, "started_at": 0.0})
        return {"ok": True, "stopped": True}


# ---------------- Plugin Tool Handlers ----------------

def _tool_status(cfg, args):
    entries = _collect_entries(cfg)
    pool = _load_pool()
    gw = _detect_upstream_gateway(cfg)
    now = time.time()
    with _LOCK:
        proxy_running = _PROXY_STATE.get("server") is not None
        proxy_port = _PROXY_STATE.get("port") or 0
        cooling = sum(1 for e in entries if _COOLDOWNS.get(e["id"], 0) > now)
    keys_summary = [
        {
            "id": e["id"],
            "provider": e["provider"],
            "name": e["provider_name"],
            "masked_key": e["masked_key"],
            "source": e["source"],
            "cooling_down_sec": max(0, int(_COOLDOWNS.get(e["id"], 0) - now)),
        }
        for e in entries
    ]
    return {
        "ok": True,
        "repo": "https://github.com/tashfeenahmed/freellmapi",
        "upstream_gateway": gw,
        "builtin_proxy": {
            "running": proxy_running,
            "port": proxy_port,
            "base_url": f"http://127.0.0.1:{proxy_port}/v1" if proxy_running else "",
        },
        "env": {
            "node": bool(shutil.which("node")),
            "npm": bool(shutil.which("npm")),
            "docker": bool(shutil.which("docker")),
            "git": bool(shutil.which("git")),
            "cloned_dir": _upstream_dir() if os.path.isdir(_upstream_dir()) else "",
        },
        "keys_count": len(entries),
        "cooling_down_count": cooling,
        "keys": keys_summary,
        "usage": pool.get("usage") or {},
    }


def _tool_providers(cfg, args):
    tier_filter = str(args.get("tier") or "").strip().lower()
    rows = []
    configured_providers = {e["provider"] for e in _collect_entries(cfg)}
    for p in PROVIDERS_CATALOG:
        if tier_filter and p.get("tier") != tier_filter:
            continue
        rows.append({
            "id": p["id"],
            "name": p["name"],
            "tier": p["tier"],
            "base_url": p["base_url"],
            "signup_url": p["signup_url"],
            "quota_note": p["quota_note"],
            "models": p["models"],
            "env_vars": p["env_vars"],
            "configured": p["id"] in configured_providers,
        })
    return {
        "ok": True,
        "count": len(rows),
        "providers": rows,
        "tip": "Получи бесплатный ключ на signup_url и добавь его через freellmapi_keys(action='add', provider='...', api_key='...').",
    }


def _tool_keys(cfg, args):
    action = str(args.get("action") or "list").strip().lower()
    if action == "list":
        rows = [
            {
                "id": e["id"],
                "provider": e["provider"],
                "name": e["provider_name"],
                "masked_key": e["masked_key"],
                "source": e["source"],
                "custom_model": e["custom_model"],
                "priority": e["priority"],
            }
            for e in _collect_entries(cfg)
        ]
        return {"ok": True, "count": len(rows), "keys": rows}

    if action == "add":
        prov = str(args.get("provider") or "").strip().lower()
        api_key = str(args.get("api_key") or "").strip()
        if not prov or not api_key:
            return {"ok": False, "error": "Нужны параметры provider (например groq/cerebras/gemini/openrouter/mistral) и api_key"}
        meta = _CATALOG_BY_ID.get(prov)
        base_url = str(args.get("base_url") or (meta["base_url"] if meta else "")).strip().rstrip("/")
        if not base_url:
            return {"ok": False, "error": f"Неизвестный провайдер '{prov}': укажи base_url или выбери из freellmapi_providers"}
        with _LOCK:
            pool = _load_pool()
            kid = _key_id(prov, api_key)
            pool["keys"] = [k for k in (pool.get("keys") or []) if _key_id(k.get("provider"), k.get("api_key")) != kid]
            pool["keys"].append({
                "id": kid,
                "provider": prov,
                "api_key": api_key,
                "label": str(args.get("label") or (meta["name"] if meta else prov)),
                "base_url": base_url,
                "model": str(args.get("model") or "").strip(),
                "priority": int(args.get("priority") or (meta["priority"] if meta else 50)),
                "enabled": True,
                "added_at": int(time.time()),
            })
            _save_pool(pool)
            _COOLDOWNS.pop(kid, None)
        return {
            "ok": True,
            "id": kid,
            "provider": prov,
            "masked_key": _mask_key(api_key),
            "total_keys": len(_collect_entries(cfg)),
        }

    if action == "remove":
        target = str(args.get("id") or args.get("provider") or "").strip()
        if not target:
            return {"ok": False, "error": "Укажи id или provider ключа для удаления"}
        with _LOCK:
            pool = _load_pool()
            before = len(pool.get("keys") or [])
            pool["keys"] = [
                k for k in (pool.get("keys") or [])
                if _key_id(k.get("provider"), k.get("api_key")) != target
                and str(k.get("provider") or "").lower() != target.lower()
            ]
            removed = before - len(pool["keys"])
            _save_pool(pool)
        return {"ok": True, "removed": removed, "remaining_pool_keys": len(pool["keys"])}

    if action == "test":
        entries = _collect_entries(cfg, provider_filter=args.get("provider") or "")
        if not entries:
            return {"ok": False, "error": "Нет ключей для проверки"}
        results = []
        for e in entries:
            probe = _probe_gateway(e["base_url"], api_key=e["api_key"], timeout=8.0)
            results.append({
                "id": e["id"],
                "provider": e["provider"],
                "masked_key": e["masked_key"],
                "alive": probe["alive"],
                "models_found": len(probe.get("models") or []),
                "sample_models": (probe.get("models") or [])[:5],
            })
        return {"ok": True, "tested": len(results), "results": results}

    return {"ok": False, "error": f"Неизвестное action='{action}'. Используй list | add | remove | test"}


def _tool_chat(cfg, args):
    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        return {"ok": False, "error": "Укажи prompt"}
    system = str(args.get("system") or "").strip()
    strategy = str(args.get("strategy") or _plugin_settings(cfg).get("default_strategy") or "auto").strip()
    model = str(args.get("model") or "").strip()
    provider = str(args.get("provider") or "").strip().lower()
    temperature = float(args.get("temperature") if args.get("temperature") is not None else 0.4)
    max_tokens = int(args.get("max_tokens") or 1024)

    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    payload = {
        "model": model or strategy or "auto",
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    res = _route_chat_completion(cfg, payload, strategy=strategy, provider_filter=provider)
    if not res.get("ok"):
        return res

    data = res["data"]
    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    return {
        "ok": True,
        "text": msg.get("content") or "",
        "routed_via": res.get("routed_via"),
        "provider": res.get("provider"),
        "model": res.get("model_used") or data.get("model") or payload["model"],
        "failover_attempts": res.get("failover_attempts", 0),
        "usage": data.get("usage") or {},
    }


def _tool_proxy(cfg, args):
    action = str(args.get("action") or "status").strip().lower()
    ps = _plugin_settings(cfg)
    port = int(args.get("port") or ps.get("proxy_port") or 3001)

    if action == "status":
        with _LOCK:
            running = _PROXY_STATE.get("server") is not None
            cur_port = _PROXY_STATE.get("port") or 0
        gw = _detect_upstream_gateway(cfg)
        return {
            "ok": True,
            "builtin_running": running,
            "builtin_port": cur_port,
            "builtin_base_url": f"http://127.0.0.1:{cur_port}/v1" if running else "",
            "upstream_gateway": gw,
        }

    if action == "start":
        return _start_builtin_proxy(port=port)

    if action == "stop":
        return _stop_builtin_proxy()

    if action == "connect_localharness":
        gw = _detect_upstream_gateway(cfg)
        use_standalone = bool(args.get("use_standalone_port", False))
        if gw.get("alive"):
            base_url = gw["url"]
            api_key = gw.get("api_key") or "freellmapi"
            mode = "upstream_gateway"
        elif use_standalone:
            st = _start_builtin_proxy(port=port)
            if not st.get("ok"):
                return st
            base_url = st["base_url"]
            api_key = "freellmapi-local"
            mode = "builtin_proxy"
        else:
            # Default: route through LocalHarness server's always-on /api/freellmapi/v1 endpoint
            # (persists across restarts and works even when triggered from the UI sandbox).
            lh_port = int((cfg or {}).get("port") or config_mod.load().get("port") or 7788)
            base_url = f"http://127.0.0.1:{lh_port}/api/freellmapi/v1"
            api_key = "freellmapi-local"
            mode = "localharness_router"

        switch_now = bool(args.get("switch_provider", False))
        with config_mod.LOCK:
            cur = config_mod.load()
            provs = dict(cur.get("providers") or {})
            provs["freellmapi"] = {
                "label": "FreeLLMAPI (Бесплатные токены)",
                "base_url": base_url,
                "api_key": api_key,
                "autostart": False,
            }
            cur["providers"] = provs
            if switch_now:
                cur["provider"] = "freellmapi"
                cur["model"] = str(args.get("model") or ps.get("default_strategy") or "auto")
            config_mod.save(cur)
        return {
            "ok": True,
            "mode": mode,
            "provider_id": "freellmapi",
            "base_url": base_url,
            "switched_active_provider": switch_now,
            "note": "Провайдер «FreeLLMAPI (Бесплатные токены)» добавлен в список провайдеров LocalHarness!",
        }

    return {"ok": False, "error": f"Неизвестное action='{action}'. Используй status | start | stop | connect_localharness"}


def _tool_setup(cfg, args):
    action = str(args.get("action") or "check").strip().lower()
    target_dir = _upstream_dir()
    git_bin = shutil.which("git")
    node_bin = shutil.which("node")
    npm_bin = shutil.which("npm")
    docker_bin = shutil.which("docker")

    if action == "check":
        return {
            "ok": True,
            "repo": UPSTREAM_REPO,
            "target_dir": target_dir,
            "cloned": os.path.isdir(os.path.join(target_dir, ".git")),
            "node_installed": bool(node_bin),
            "npm_installed": bool(npm_bin),
            "docker_installed": bool(docker_bin),
            "git_installed": bool(git_bin),
            "gateway": _detect_upstream_gateway(cfg),
        }

    if action == "install":
        if not git_bin:
            return {"ok": False, "error": "Git не найден в PATH. Либо пользуйся встроенным Python-роутером через freellmapi_keys + freellmapi_proxy (Node/Git не нужны)!"}
        os.makedirs(os.path.dirname(target_dir), exist_ok=True)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if not os.path.isdir(os.path.join(target_dir, ".git")):
            proc = subprocess.run(
                [git_bin, "clone", "--depth", "1", UPSTREAM_REPO, target_dir],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=180, creationflags=flags,
            )
            if proc.returncode != 0:
                return {"ok": False, "error": (proc.stderr or proc.stdout or "git clone failed")[-600:]}
        else:
            subprocess.run([git_bin, "-C", target_dir, "pull"], capture_output=True, timeout=60, creationflags=flags)

        if npm_bin:
            npm_cmd = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", npm_bin, "install"] if os.name == "nt" else [npm_bin, "install"]
            p2 = subprocess.run(
                npm_cmd, cwd=target_dir, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=300, creationflags=flags,
            )
            if p2.returncode != 0:
                return {"ok": False, "dir": target_dir, "error": "npm install failed: " + (p2.stderr or p2.stdout)[-600:]}
        return {
            "ok": True,
            "dir": target_dir,
            "npm_installed": bool(npm_bin),
            "note": "Репозиторий tashfeenahmed/freellmapi установлен в " + target_dir,
        }

    if action == "start":
        gw = _detect_upstream_gateway(cfg)
        if gw.get("alive"):
            return {"ok": True, "already_running": True, "gateway": gw}
        if not os.path.isdir(target_dir) or not npm_bin:
            return {
                "ok": False,
                "error": "Для запуска оригинального Node-шлюза сначала вызови freellmapi_setup(action='install') (требуется Node.js 20+), "
                         "либо используй встроенный Python-шлюз: freellmapi_proxy(action='start').",
            }
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        cmd = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", npm_bin, "start"] if os.name == "nt" else [npm_bin, "start"]
        proc = subprocess.Popen(
            cmd, cwd=target_dir, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        _UPSTREAM_PROC["proc"] = proc
        _UPSTREAM_PROC["cwd"] = target_dir
        deadline = time.time() + 12.0
        while time.time() < deadline:
            time.sleep(0.6)
            gw = _detect_upstream_gateway(cfg)
            if gw.get("alive"):
                return {"ok": True, "pid": proc.pid, "gateway": gw}
        return {"ok": True, "pid": proc.pid, "note": "Процесс запущен, дашборд скоро поднимется на http://127.0.0.1:3001"}

    if action == "stop":
        proc = _UPSTREAM_PROC.get("proc")
        if proc and proc.poll() is None:
            proc.terminate()
            _UPSTREAM_PROC["proc"] = None
            return {"ok": True, "stopped": True}
        return {"ok": True, "stopped": False, "note": "Управляемый процесс upstream не запущен"}

    return {"ok": False, "error": f"Неизвестное action='{action}'. Используй check | install | start | stop"}


# Auto-start local proxy only if LocalHarness is actively configured to use provider 'freellmapi'
try:
    _boot_cfg = config_mod.load()
    if _boot_cfg.get("provider") == "freellmapi":
        _ps_boot = _plugin_settings(_boot_cfg)
        if _ps_boot.get("auto_start_proxy", True):
            _gw_boot = _detect_upstream_gateway(_boot_cfg)
            if not _gw_boot.get("alive"):
                _start_builtin_proxy(int(_ps_boot.get("proxy_port") or 3001))
except Exception:
    pass


TOOLS = [
    {
        "name": "freellmapi_status",
        "desc": "Статус FreeLLMAPI: внешний шлюз :3001, встроенный failover-прокси, количество бесплатных ключей, кулдауны 429 и счётчик токенов",
        "params": {},
        "required": [],
        "fn": _tool_status,
    },
    {
        "name": "freellmapi_providers",
        "desc": "Каталог бесплатных LLM-провайдеров (Groq, Cerebras, Gemini, OpenRouter :free, Mistral, GitHub Models, NVIDIA NIM, SambaNova, HF) с моделями и ссылками на ключи",
        "params": {
            "tier": ("string?", "фильтр по скорости/уровню: fast | balanced | smart"),
        },
        "required": [],
        "fn": _tool_providers,
    },
    {
        "name": "freellmapi_keys",
        "desc": "Управление пулом бесплатных API-ключей FreeLLMAPI: list, add, remove или live-проверка test",
        "params": {
            "action": ("string", "list | add | remove | test"),
            "provider": ("string?", "groq | cerebras | gemini | openrouter | mistral | github | nvidia | sambanova | huggingface"),
            "api_key": ("string?", "API-ключ для action=add"),
            "model": ("string?", "опциональная модель по умолчанию для этого ключа"),
            "base_url": ("string?", "опциональный OpenAI-совместимый URL"),
            "id": ("string?", "ID ключа для action=remove"),
        },
        "required": ["action"],
        "fn": _tool_keys,
    },
    {
        "name": "freellmapi_chat",
        "desc": "Запрос в LLM через FreeLLMAPI с авто-выбором модели и мгновенным failover при лимите 429 между всеми бесплатными ключами",
        "params": {
            "prompt": ("string", "текст запроса"),
            "system": ("string?", "системный промпт"),
            "strategy": ("string?", "auto | auto:fast | auto:smart | auto:balanced | local_gateway"),
            "provider": ("string?", "принудительно выбрать конкретного провайдера (напр. groq)"),
            "model": ("string?", "модель (напр. auto:fast или groq/llama-3.3-70b-versatile)"),
            "temperature": ("number?", "температура (по умолчанию 0.4)"),
            "max_tokens": ("number?", "максимум токенов ответа (по умолчанию 1024)"),
        },
        "required": ["prompt"],
        "fn": _tool_chat,
    },
    {
        "name": "freellmapi_proxy",
        "desc": "Локальный OpenAI-совместимый шлюз FreeLLMAPI (start/stop/status) и подключение его в качестве провайдера чата LocalHarness (connect_localharness)",
        "params": {
            "action": ("string", "status | start | stop | connect_localharness"),
            "port": ("number?", "порт локального шлюза (по умолчанию 3001)"),
            "switch_provider": ("bool?", "сразу переключить активный провайдер LocalHarness на freellmapi (для connect_localharness)"),
            "model": ("string?", "стартовая стратегия/модель (по умолчанию auto)"),
        },
        "required": ["action"],
        "fn": _tool_proxy,
    },
    {
        "name": "freellmapi_setup",
        "desc": "Установка и запуск оригинального Node.js шлюза github.com/tashfeenahmed/freellmapi в data/freellmapi (check | install | start | stop)",
        "params": {
            "action": ("string", "check | install | start | stop"),
        },
        "required": ["action"],
        "fn": _tool_setup,
    },
]
