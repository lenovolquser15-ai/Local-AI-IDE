"""Author Plugin: FreeLLMAPI — Free-Tier LLM Aggregator & Failover Router for LocalHarness.

Based on https://github.com/tashfeenahmed/freellmapi:
- Connects to a running local FreeLLMAPI gateway (http://127.0.0.1:3001/v1 or :31415/v1),
  or installs/starts the upstream repository (Node.js / Docker).
- Works natively inside LocalHarness as a full agent provider (`freellmapi`):
  supports BOTH automatic model/provider rotation (`auto`, `auto:coder`, `auto:smart`,
  `auto:fast`, `auto:balanced`) AND any user-selected or custom model ID, executing all
  LocalHarness PC tools (file editing, shell, browser, goal mode, etc.) with automatic
  429/5xx failover and cooldown tracking.
"""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.parse
import webbrowser

from harness import config as config_mod
from harness import dnsfix
from harness import netio

_ORIG_NETIO_REQUEST = netio.request

NAME = "freellmapi"
AUTHOR = "LocalHarness Core Team"
VERSION = "1.1"
DESC = (
    "Авторский плагин бесплатных токенов на базе tashfeenahmed/freellmapi: "
    "агрегатор free-tier провайдеров (Groq, Cerebras, Gemini, OpenRouter :free, "
    "Mistral, GitHub Models, NVIDIA NIM, SambaNova, HuggingFace), авто-ротация моделей "
    "и выбор любой модели для полноценной работы агента с файлами на ПК."
)

SETTINGS = [
    {"key": "gateway_url", "label": "URL внешнего шлюза FreeLLMAPI (если запущен Node/Docker)", "type": "string", "default": "http://127.0.0.1:3001/v1"},
    {"key": "gateway_api_key", "label": "Единый ключ FreeLLMAPI (если используется внешний шлюз)", "type": "password", "default": ""},
    {"key": "prefer_upstream_gateway", "label": "Предпочитать локальный шлюз :3001 (tashfeenahmed/freellmapi), когда он готов", "type": "bool", "default": True},
    {"key": "auto_start_upstream", "label": "Автозапуск оригинального шлюза :3001 вместе с LocalHarness", "type": "bool", "default": False},
    {"key": "proxy_port", "label": "Порт отдельного локального прокси-шлюза", "type": "number", "default": 3001},
    {"key": "default_strategy", "label": "Стратегия по умолчанию (auto | auto:coder | auto:smart | auto:fast | auto:balanced)", "type": "string", "default": "auto"},
    {"key": "token_budget_override", "label": "Оверрайд бюджета токенов: infinite | 20000000000 | 20b (пусто = реальный расчёт)", "type": "string", "default": ""},
    {"key": "token_budget_floor", "label": "Минимальный показываемый бюджет токенов (0 = без порога, напр. 20000000000)", "type": "number", "default": 0},
    {"key": "auto_start_proxy", "label": "Автозапуск встроенного прокси при старте", "type": "bool", "default": True},
    {"key": "groq_api_key", "label": "Groq API Key (console.groq.com/keys)", "type": "password", "default": ""},
    {"key": "cerebras_api_key", "label": "Cerebras API Key (cloud.cerebras.ai)", "type": "password", "default": ""},
    {"key": "gemini_api_key", "label": "Google AI Studio / Gemini Key (aistudio.google.com/apikey)", "type": "password", "default": ""},
    {"key": "openrouter_api_key", "label": "OpenRouter API Key (:free модели, openrouter.ai/keys)", "type": "password", "default": ""},
    {"key": "mistral_api_key", "label": "Mistral API Key (console.mistral.ai/api-keys)", "type": "password", "default": ""},
    {"key": "nvidia_api_key", "label": "NVIDIA NIM API Key (build.nvidia.com)", "type": "password", "default": ""},
    {"key": "github_token", "label": "GitHub PAT (для GitHub Models)", "type": "password", "default": ""},
    {"key": "sambanova_api_key", "label": "SambaNova Cloud API Key (cloud.sambanova.ai)", "type": "password", "default": ""},
    {"key": "hf_token", "label": "Hugging Face Token (huggingface.co/settings/tokens)", "type": "password", "default": ""},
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
        "monthly_tokens": 6_000_000,
        "quota_type": "tokens",
        "quota_note": "Бесплатный LPU-тир: ~6M токенов/мес (~30-60 RPM, ~6K-14K RPD)",
        "models": {
            "fast": "llama-3.1-8b-instant",
            "balanced": "llama-3.3-70b-versatile",
            "coder": "llama-3.3-70b-versatile",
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
        "monthly_tokens": 30_000_000,
        "quota_type": "tokens",
        "quota_note": "Бесплатный тир: ~1M токенов/день (~30M/мес) и сверхбыстрый инференс",
        "models": {
            "fast": "llama3.1-8b",
            "balanced": "llama-3.3-70b",
            "coder": "qwen-3-32b",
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
        "monthly_tokens": 3_000_000,
        "quota_type": "tokens",
        "quota_note": "Бесплатный API-тир Google AI Studio (~3M+ токенов и лимиты RPM/RPD)",
        "models": {
            "fast": "gemini-2.5-flash-lite",
            "balanced": "gemini-2.5-flash",
            "coder": "gemini-2.5-flash",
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
            "coder": "qwen/qwen3-coder:free",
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
        "monthly_tokens": 100_000_000,
        "quota_type": "tokens",
        "quota_note": "Бесплатный тариф Experiment (~50-100M токенов/мес на 1 RPS)",
        "models": {
            "fast": "ministral-8b-latest",
            "balanced": "mistral-small-latest",
            "coder": "codestral-latest",
            "smart": "mistral-large-latest",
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
            "coder": "gpt-4o",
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
            "coder": "qwen/qwen2.5-coder-32b-instruct",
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
            "coder": "Qwen2.5-Coder-32B-Instruct",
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
            "coder": "Qwen/Qwen2.5-Coder-32B-Instruct",
            "smart": "deepseek-ai/DeepSeek-R1",
        },
        "priority": 50,
    },
]

STRATEGIES = ("auto", "auto:coder", "auto:smart", "auto:fast", "auto:balanced")

_CATALOG_BY_ID = {p["id"]: p for p in PROVIDERS_CATALOG}
_LOCK = threading.RLock()
_COOLDOWNS = {}       # key_id -> unix timestamp until ready
_MODEL_DISCOVER = {}  # key_id -> {"at": ts, "models": [...]}
_ROTATE_COUNTER = 0
_LAST_ROUTE = {}      # latest successful route metadata
_PROXY_STATE = {"server": None, "thread": None, "port": 0, "started_at": 0.0}
_UPSTREAM_PROC = {"proc": None, "cwd": "", "port": 3001}
_UPSTREAM_QUOTA_CACHE = {}  # root_url -> {"at": ts, "data": {...}}
_UPSTREAM_GW_CACHE = {}     # (gw_url, gw_key) -> {"at": ts, "data": {...}}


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
            "by_model": {},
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


def _full_model_key(provider_id, model_name):
    raw = str(model_name or "").strip()
    pid = str(provider_id or "").strip().lower() or "unknown"
    if not raw:
        return f"{pid}/unknown"
    prefix = raw.split("/", 1)[0].lower() if "/" in raw else ""
    if prefix == pid or prefix in _CATALOG_BY_ID:
        return raw
    return f"{pid}/{raw}"


def _infer_provider_from_key(api_key):
    s = str(api_key or "").strip()
    if s.startswith("gsk_"):
        return "groq"
    if s.startswith("csk-"):
        return "cerebras"
    if s.startswith("AIza"):
        return "gemini"
    if s.startswith("sk-or-"):
        return "openrouter"
    if s.startswith("nvapi-"):
        return "nvidia"
    if s.startswith("hf_"):
        return "huggingface"
    if s.startswith(("ghp_", "github_pat_")):
        return "github"
    return ""


def _read_dotenv_env_vars():
    """Read provider API keys from local .env files for out-of-the-box discovery."""
    found = {}
    candidates = [
        os.path.join(config_mod.data_dir(), ".env"),
        os.path.join(config_mod.app_root(), ".env"),
        os.path.join(os.path.expanduser("~"), ".freellmapi", ".env"),
    ]
    for path in candidates:
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    if line.startswith("export "):
                        line = line[7:].strip()
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k and v and k not in found:
                        found[k] = v
        except Exception:
            continue
    return found


def _record_usage(provider_id, prompt_tok, comp_tok, total_tok, failover=False, model_used="", latency_ms=0):
    with _LOCK:
        pool = _load_pool()
        u = pool["usage"]
        pt = int(prompt_tok or 0)
        ct = int(comp_tok or 0)
        tt = int(total_tok or 0) or (pt + ct)
        u["requests"] = int(u.get("requests") or 0) + 1
        if failover:
            u["failovers"] = int(u.get("failovers") or 0) + 1
        u["prompt_tokens"] = int(u.get("prompt_tokens") or 0) + pt
        u["completion_tokens"] = int(u.get("completion_tokens") or 0) + ct
        u["total_tokens"] = int(u.get("total_tokens") or 0) + tt

        bp = u.setdefault("by_provider", {})
        cur = bp.setdefault(provider_id, {"requests": 0, "tokens": 0, "errors": 0})
        cur["requests"] += 1
        cur["tokens"] += tt
        if model_used:
            cur["last_model"] = model_used

        bm = u.setdefault("by_model", {})
        mkey = _full_model_key(provider_id, model_used)
        raw_m = mkey.split("/", 1)[1] if mkey.startswith(f"{provider_id}/") else (model_used or mkey)
        meta = _CATALOG_BY_ID.get(provider_id) or {}
        mrow = bm.setdefault(mkey, {
            "model": mkey,
            "raw_model": raw_m,
            "provider": provider_id,
            "provider_name": meta.get("name") or provider_id,
            "requests": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "errors": 0,
            "failovers": 0,
            "last_used": 0,
            "last_latency_ms": 0,
        })
        mrow["requests"] = int(mrow.get("requests") or 0) + 1
        mrow["prompt_tokens"] = int(mrow.get("prompt_tokens") or 0) + pt
        mrow["completion_tokens"] = int(mrow.get("completion_tokens") or 0) + ct
        mrow["total_tokens"] = int(mrow.get("total_tokens") or 0) + tt
        if failover:
            mrow["failovers"] = int(mrow.get("failovers") or 0) + 1
        mrow["last_used"] = int(time.time())
        if latency_ms:
            mrow["last_latency_ms"] = int(latency_ms)
        _save_pool(pool)


def _record_error(provider_id, model_used=""):
    with _LOCK:
        pool = _load_pool()
        u = pool["usage"]
        bp = u.setdefault("by_provider", {})
        cur = bp.setdefault(provider_id, {"requests": 0, "tokens": 0, "errors": 0})
        cur["errors"] += 1
        if model_used:
            bm = u.setdefault("by_model", {})
            mkey = _full_model_key(provider_id, model_used)
            raw_m = mkey.split("/", 1)[1] if mkey.startswith(f"{provider_id}/") else model_used
            meta = _CATALOG_BY_ID.get(provider_id) or {}
            mrow = bm.setdefault(mkey, {
                "model": mkey,
                "raw_model": raw_m,
                "provider": provider_id,
                "provider_name": meta.get("name") or provider_id,
                "requests": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "errors": 0,
                "failovers": 0,
                "last_used": int(time.time()),
                "last_latency_ms": 0,
            })
            mrow["errors"] = int(mrow.get("errors") or 0) + 1
            mrow["last_used"] = int(time.time())
        _save_pool(pool)


def _reset_usage():
    _UPSTREAM_QUOTA_CACHE.clear()
    _UPSTREAM_GW_CACHE.clear()
    with _LOCK:
        pool = _load_pool()
        pool["usage"] = {
            "requests": 0,
            "failovers": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "by_provider": {},
            "by_model": {},
        }
        _save_pool(pool)
        return dict(pool["usage"])


def _usage_by_model_rows(usage):
    u = usage if isinstance(usage, dict) else {}
    bm = u.get("by_model") or {}
    grand_total = sum(int(v.get("total_tokens") or 0) for v in bm.values() if isinstance(v, dict))
    rows = []
    for k, v in bm.items():
        if not isinstance(v, dict):
            continue
        tot = int(v.get("total_tokens") or 0)
        reqs = int(v.get("requests") or 0)
        row = dict(v)
        row.setdefault("model", k)
        row["share_pct"] = round((tot * 100.0 / grand_total), 1) if grand_total > 0 else 0.0
        row["avg_tokens"] = round(tot / reqs, 1) if reqs > 0 else 0.0
        rows.append(row)
    rows.sort(key=lambda r: (-int(r.get("total_tokens") or 0), -int(r.get("requests") or 0), -int(r.get("last_used") or 0)))
    return rows


def _collect_entries(cfg=None, provider_filter=""):
    """Gather all configured keys from pool file, plugin SETTINGS, and environment variables."""
    ps = _plugin_settings(cfg)
    pool = _load_pool()
    seen = set()
    entries = []
    pf = str(provider_filter or "").strip().lower()

    def _add(prov_id, api_key, label="", base_url="", model="", priority=None, source="pool", models=None, extra_models=None, monthly_tokens=None, token_limit=None):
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
        merged_models = dict(meta.get("models") or {})
        if isinstance(models, dict):
            merged_models.update({str(k): str(v) for k, v in models.items() if k and v})
        ext_list = [str(m).strip() for m in (extra_models or []) if str(m).strip()]
        m_tok = monthly_tokens if monthly_tokens is not None else token_limit
        entries.append({
            "id": _key_id(pid, key),
            "provider": pid,
            "provider_name": label or meta.get("name") or pid,
            "label": label or meta.get("name") or pid,
            "api_key": key,
            "masked_key": _mask_key(key),
            "base_url": (base_url or meta.get("base_url") or "").rstrip("/"),
            "models": merged_models,
            "extra_models": ext_list,
            "custom_model": str(model or "").strip(),
            "extra_headers": dict(meta.get("extra_headers") or {}),
            "priority": int(priority if priority is not None else meta.get("priority", 60)),
            "monthly_tokens": int(m_tok) if (m_tok is not None and str(m_tok).strip() != "") else meta.get("monthly_tokens"),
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
            models=row.get("models"),
            extra_models=row.get("extra_models"),
            monthly_tokens=row.get("monthly_tokens"),
            token_limit=row.get("token_limit"),
        )

    dotenv_vars = _read_dotenv_env_vars()
    for prov in PROVIDERS_CATALOG:
        s_key = prov.get("setting_key")
        if s_key and ps.get(s_key):
            _add(prov["id"], ps[s_key], priority=prov.get("priority"), source="settings")
        for env_name in prov.get("env_vars") or []:
            val = os.environ.get(env_name)
            if val:
                _add(prov["id"], val, priority=prov.get("priority"), source=f"env:{env_name}")
            elif dotenv_vars.get(env_name):
                _add(prov["id"], dotenv_vars[env_name], priority=prov.get("priority"), source=f"dotenv:{env_name}")

    entries.sort(key=lambda item: item["priority"])
    return entries


def _probe_gateway(url, api_key="", timeout=2.5):
    base = str(url or "").strip().rstrip("/")
    if not base:
        return {"alive": False, "url": "", "models": [], "status": 0}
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
        res = netio.request("GET", cand_models, headers=headers, timeout=timeout, max_bytes=1_024_000)
        status = int(res.get("status") or 0)
        if 200 <= status < 300:
            payload = json.loads(res.get("text") or "{}")
            models = [m.get("id") for m in (payload.get("data") or []) if isinstance(m, dict) and m.get("id")]
            return {"alive": True, "url": base_v1, "models": models, "status": status}
        return {"alive": False, "url": base_v1, "models": [], "status": status}
    except Exception:
        pass
    return {"alive": False, "url": base_v1, "models": [], "status": 0}


def _upstream_root_from_url(url):
    base = str(url or "").strip().rstrip("/")
    if base.endswith("/v1"):
        return base[:-3].rstrip("/")
    return base


def _find_node_bins():
    """Locate node and npm binaries via PATH or standard Windows/AutoClaw paths."""
    node_bin = shutil.which("node") or ""
    npm_bin = shutil.which("npm") or ""
    candidates = []
    if os.name == "nt":
        pf = os.environ.get("ProgramFiles") or r"C:\Program Files"
        pfx86 = os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"
        local_app = os.environ.get("LOCALAPPDATA") or ""
        candidates.extend([
            os.path.join(pf, "AutoClaw", "resources", "node"),
            os.path.join(pf, "nodejs"),
            os.path.join(pfx86, "nodejs"),
            os.path.join(local_app, "Programs", "nodejs") if local_app else "",
            os.path.join(local_app, "Programs", "AutoClaw", "resources", "node") if local_app else "",
        ])
    else:
        candidates.extend(["/usr/local/bin", "/usr/bin", os.path.expanduser("~/.nvm/current/bin")])
    for folder in candidates:
        if not folder or not os.path.isdir(folder):
            continue
        if not node_bin:
            c_node = os.path.join(folder, "node.exe" if os.name == "nt" else "node")
            if os.path.isfile(c_node):
                node_bin = c_node
        if not npm_bin:
            for nm in (("npm.cmd", "npm.exe", "npm") if os.name == "nt" else ("npm",)):
                c_npm = os.path.join(folder, nm)
                if os.path.isfile(c_npm):
                    npm_bin = c_npm
                    break
    return {"node": node_bin, "npm": npm_bin}


def _node_env(bins=None, extra=None):
    env = dict(os.environ)
    dirs = []
    for p in ((bins or {}).get("node"), (bins or {}).get("npm")):
        if p:
            d = os.path.dirname(p)
            if d and d not in dirs:
                dirs.append(d)
    if dirs:
        env["PATH"] = os.pathsep.join(dirs + ([env.get("PATH", "")] if env.get("PATH") else []))
    if extra:
        env.update(extra)
    return env


def _upstream_pid_file():
    return os.path.join(config_mod.data_dir(), "freellmapi_upstream.pid")


def _ensure_upstream_env(target_dir, port=3001):
    """Ensure target_dir/.env exists with a generated 64-hex ENCRYPTION_KEY, PORT and HOST."""
    os.makedirs(target_dir, exist_ok=True)
    env_path = os.path.join(target_dir, ".env")
    existing_lines = []
    keys = {}
    if os.path.isfile(env_path):
        try:
            with open(env_path, "r", encoding="utf-8", errors="replace") as fh:
                existing_lines = fh.read().splitlines()
        except Exception:
            existing_lines = []
        for ln in existing_lines:
            s = ln.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1)
                keys[k.strip()] = v.strip()

    changed = False
    enc = str(keys.get("ENCRYPTION_KEY") or "").strip()
    if len(enc) != 64:
        enc = secrets.token_hex(32)
        keys["ENCRYPTION_KEY"] = enc
        changed = True
    if not str(keys.get("PORT") or "").strip():
        keys["PORT"] = str(int(port or 3001))
        changed = True
    if not str(keys.get("HOST") or "").strip():
        keys["HOST"] = "127.0.0.1"
        changed = True

    if changed or not os.path.isfile(env_path):
        new_lines = []
        seen_k = set()
        for ln in existing_lines:
            s = ln.strip()
            if s and not s.startswith("#") and "=" in s:
                k = s.split("=", 1)[0].strip()
                if k in ("ENCRYPTION_KEY", "PORT", "HOST"):
                    if k not in seen_k:
                        new_lines.append(f"{k}={keys[k]}")
                        seen_k.add(k)
                    continue
            new_lines.append(ln)
        for req_k in ("ENCRYPTION_KEY", "PORT", "HOST"):
            if req_k not in seen_k:
                new_lines.append(f"{req_k}={keys[req_k]}")
        with open(env_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(new_lines).rstrip("\n") + "\n")
    return env_path


def _is_loopback_url(url):
    low = str(url or "").lower()
    return low.startswith(("http://127.0.0.1", "http://localhost", "http://[::1]"))


def _fetch_upstream_unified_key(root_url, timeout=2.5):
    """Fetch unified freellmapi-... key from upstream desktop-session + /api/settings/api-key."""
    root = str(root_url or "").strip().rstrip("/")
    if not root or not _is_loopback_url(root):
        return {"ok": False, "error": "Desktop-автосинхронизация ключа работает только на 127.0.0.1 / localhost"}
    try:
        sess = netio.request(
            "POST",
            f"{root}/api/auth/desktop-session",
            headers={"Accept": "application/json", "Content-Type": "application/json", "Origin": root},
            data=b"{}",
            timeout=timeout,
            max_bytes=64_000,
        )
        if int(sess.get("status") or 0) != 200:
            err_txt = (sess.get("text") or "")[:200]
            return {"ok": False, "status": int(sess.get("status") or 0), "error": err_txt or "Desktop session disabled"}
        token = str((json.loads(sess.get("text") or "{}")).get("token") or "").strip()
        if not token:
            return {"ok": False, "error": "Пустой session token от шлюза"}
        res = netio.request(
            "GET",
            f"{root}/api/settings/api-key",
            headers={"Accept": "application/json", "Authorization": f"Bearer {token}"},
            timeout=timeout,
            max_bytes=64_000,
        )
        if int(res.get("status") or 0) != 200:
            return {"ok": False, "status": int(res.get("status") or 0), "error": (res.get("text") or "")[:200]}
        api_key = str((json.loads(res.get("text") or "{}")).get("apiKey") or "").strip()
        if not api_key:
            return {"ok": False, "error": "Не удалось получить единый ключ из /api/settings/api-key"}
        keys_count = None
        try:
            kres = netio.request(
                "GET",
                f"{root}/api/keys",
                headers={"Accept": "application/json", "Authorization": f"Bearer {token}"},
                timeout=timeout,
                max_bytes=512_000,
            )
            if int(kres.get("status") or 0) == 200:
                kd = json.loads(kres.get("text") or "{}")
                if isinstance(kd, dict) and isinstance(kd.get("keys"), list):
                    keys_count = len(kd["keys"])
                elif isinstance(kd, list):
                    keys_count = len(kd)
        except Exception:
            pass
        return {"ok": True, "api_key": api_key, "keys_count": keys_count}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _sync_upstream_unified_key(cfg=None, root_url=""):
    gw = _detect_upstream_gateway(cfg) if not root_url else {"alive": True, "dashboard_url": _upstream_root_from_url(root_url), "url": _upstream_root_from_url(root_url) + "/v1"}
    root = _upstream_root_from_url(root_url or gw.get("dashboard_url") or gw.get("url") or "http://127.0.0.1:3001")
    fetched = _fetch_upstream_unified_key(root)
    if not fetched.get("ok"):
        return fetched
    api_key = fetched["api_key"]
    base_v1 = f"{root}/v1"
    with config_mod.LOCK:
        cur = config_mod.load()
        p_all = dict(cur.get("plugin_settings") or {})
        f_set = dict(p_all.get(NAME) or {})
        f_set["gateway_url"] = base_v1
        f_set["gateway_api_key"] = api_key
        p_all[NAME] = f_set
        cur["plugin_settings"] = p_all
        provs = dict(cur.get("providers") or {})
        if isinstance(provs.get("freellmapi"), dict):
            existing_bu = str(provs["freellmapi"].get("base_url") or "").rstrip("/")
            if not existing_bu or existing_bu.startswith(root):
                provs["freellmapi"] = dict(provs["freellmapi"], api_key=api_key)
                cur["providers"] = provs
        config_mod.save(cur)
    return {
        "ok": True,
        "url": base_v1,
        "dashboard_url": root,
        "api_key": api_key,
        "masked_key": _mask_key(api_key),
        "keys_count": fetched.get("keys_count"),
    }


def _fetch_upstream_token_overview(root_url, force=False, timeout=1.5):
    """Query loopback tashfeenahmed/freellmapi /api/fallback/token-usage & /api/free-tier (cached 10s)."""
    root = str(root_url or "").strip().rstrip("/")
    if not root or not _is_loopback_url(root):
        return {"ok": False}
    now = time.time()
    cached = _UPSTREAM_QUOTA_CACHE.get(root)
    if not force and cached and (now - cached.get("at", 0)) < 10.0:
        return dict(cached["data"])

    result = {
        "ok": False,
        "gateway_budget_tokens": 0,
        "gateway_used_tokens": 0,
        "pool_count": 0,
        "unpublished_pools": 0,
        "credits_pools": 0,
        "platforms": [],
        "live_quotas": [],
    }
    try:
        sess = netio.request(
            "POST",
            f"{root}/api/auth/desktop-session",
            headers={"Accept": "application/json", "Content-Type": "application/json", "Origin": root},
            data=b"{}",
            timeout=timeout,
            max_bytes=64_000,
        )
        if int(sess.get("status") or 0) != 200:
            _UPSTREAM_QUOTA_CACHE[root] = {"at": now, "data": result}
            return result
        token = str((json.loads(sess.get("text") or "{}")).get("token") or "").strip()
        if not token:
            _UPSTREAM_QUOTA_CACHE[root] = {"at": now, "data": result}
            return result
        auth_h = {"Accept": "application/json", "Authorization": f"Bearer {token}"}

        tu = netio.request("GET", f"{root}/api/fallback/token-usage", headers=auth_h, timeout=timeout, max_bytes=1_024_000)
        if int(tu.get("status") or 0) == 200:
            tu_data = json.loads(tu.get("text") or "{}")
            result["gateway_budget_tokens"] = max(result["gateway_budget_tokens"], int(tu_data.get("totalBudget") or 0))
            result["gateway_used_tokens"] = int(tu_data.get("totalUsed") or 0)
            result["ok"] = True

        ft = netio.request("GET", f"{root}/api/free-tier", headers=auth_h, timeout=timeout, max_bytes=1_024_000)
        if int(ft.get("status") or 0) == 200:
            ft_data = json.loads(ft.get("text") or "{}")
            summ = ft_data.get("summary") or {}
            doc_tok = int(summ.get("documentedMonthlyTokens") or 0)
            result["gateway_budget_tokens"] = max(result["gateway_budget_tokens"], doc_tok)
            result["pool_count"] = int(summ.get("poolCount") or 0)
            result["unpublished_pools"] = int(summ.get("unpublishedPools") or 0)
            result["credits_pools"] = int(summ.get("creditsBasedPools") or 0)
            plats = set()
            live_q = []
            for p in (ft_data.get("pools") or []):
                if not isinstance(p, dict):
                    continue
                if p.get("platform"):
                    plats.add(str(p["platform"]).lower())
                q = p.get("quota")
                if isinstance(q, dict) and (q.get("limit") is not None or q.get("remaining") is not None):
                    live_q.append({
                        "platform": p.get("platform"),
                        "pool": p.get("poolKey"),
                        "metric": q.get("metric"),
                        "limit": q.get("limit"),
                        "remaining": q.get("remaining"),
                        "reset_at": q.get("resetAt"),
                    })
            result["platforms"] = sorted(plats)
            result["live_quotas"] = live_q
            result["ok"] = True
    except Exception:
        pass
    _UPSTREAM_QUOTA_CACHE[root] = {"at": now, "data": result}
    return result


def _parse_budget_override(raw):
    """Parse a budget override: 'infinite'/'inf'/'∞' or a number with optional k/m/b suffix.

    Returns (mode, value): mode is '', 'infinite' or 'numeric'.
    """
    s = str(raw if raw is not None else "").strip().lower()
    if not s:
        return ("", 0)
    if s in ("inf", "infinite", "unlimited", "max", "∞", "-1"):
        return ("infinite", 0)
    s = s.replace("_", "").replace(" ", "").replace(",", ".")
    mult = 1
    if s.endswith("b"):
        mult, s = 1_000_000_000, s[:-1]
    elif s.endswith("m"):
        mult, s = 1_000_000, s[:-1]
    elif s.endswith("k"):
        mult, s = 1_000, s[:-1]
    try:
        n = int(float(s) * mult)
    except Exception:
        return ("", 0)
    return ("numeric", n) if n > 0 else ("", 0)


def _compute_token_overview(cfg=None, gw_info=None, entries=None, usage_obj=None, use_cache=False):
    """Aggregate total available/budget tokens vs consumed tokens across pool + :3001 gateway."""
    if entries is None:
        entries = _collect_entries(cfg)
    if usage_obj is None:
        usage_obj = (_load_pool().get("usage") or {})
    if gw_info is None:
        gw_info = _detect_upstream_gateway(cfg, use_cache=use_cache)

    ps = _plugin_settings(cfg)
    ov_mode, ov_value = _parse_budget_override(ps.get("token_budget_override"))
    floor_mode, floor_value = _parse_budget_override(ps.get("token_budget_floor"))

    used_tokens = int(usage_obj.get("total_tokens") or 0)
    prompt_tokens = int(usage_obj.get("prompt_tokens") or 0)
    completion_tokens = int(usage_obj.get("completion_tokens") or 0)

    up_over = {"ok": False, "gateway_budget_tokens": 0, "gateway_used_tokens": 0, "pool_count": 0, "unpublished_pools": 0, "credits_pools": 0, "platforms": [], "live_quotas": []}
    if gw_info.get("alive") and gw_info.get("dashboard_url"):
        up_over = _fetch_upstream_token_overview(gw_info["dashboard_url"])

    up_platforms = set(up_over.get("platforms") or [])
    pool_budget = 0
    pool_unlim = 0
    local_provs = set()
    for e in entries:
        pid = str(e.get("provider") or "").lower()
        local_provs.add(pid)
        # Map gemini <-> google when avoiding double-count with :3001
        norm_pid = "google" if pid == "gemini" else pid
        if norm_pid in up_platforms and up_over.get("ok"):
            continue
        m_tok = e.get("monthly_tokens")
        if isinstance(m_tok, int) and m_tok > 0:
            pool_budget += m_tok
        else:
            pool_unlim += 1

    gw_budget = int(up_over.get("gateway_budget_tokens") or 0)
    gw_used = int(up_over.get("gateway_used_tokens") or 0)
    total_budget = gw_budget + pool_budget
    effective_used = max(used_tokens, gw_used)
    unlim_count = pool_unlim + int(up_over.get("unpublished_pools") or 0) + int(up_over.get("credits_pools") or 0)
    active_pools = int(up_over.get("pool_count") or 0) + len([p for p in local_provs if (("google" if p == "gemini" else p) not in up_platforms or not up_over.get("ok"))])

    budget_override = ""
    if ov_mode == "infinite" or (ov_mode == "" and floor_mode == "infinite"):
        budget_override = "infinite"
    elif ov_mode == "numeric":
        total_budget = ov_value
        budget_override = "override"
    elif floor_mode == "numeric" and floor_value > total_budget:
        total_budget = floor_value
        budget_override = "floor"

    remaining = None if budget_override == "infinite" else (max(0, total_budget - effective_used) if total_budget > 0 else None)

    if budget_override == "infinite":
        quota_mode = "infinite"
    elif total_budget > 0 and unlim_count > 0:
        quota_mode = "hybrid"
    elif total_budget > 0:
        quota_mode = "numeric"
    elif active_pools > 0 or unlim_count > 0:
        quota_mode = "rate_only"
    else:
        quota_mode = "empty"

    return {
        "used_tokens": used_tokens,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "gateway_used_tokens": gw_used,
        "gateway_budget_tokens": gw_budget,
        "pool_budget_tokens": pool_budget,
        "total_budget_tokens": total_budget,
        "remaining_tokens": remaining,
        "unlimited_or_rate_pools": unlim_count,
        "active_pools_count": active_pools,
        "quota_mode": quota_mode,
        "budget_override": budget_override,
        "budget_unlimited": budget_override == "infinite",
        "live_quotas": up_over.get("live_quotas") or [],
    }


def _probe_upstream_health(root_url, api_key="", timeout=1.2):
    """Probe Node tashfeenahmed/freellmapi gateway using /livez, /readyz and optional /v1/models."""
    root = str(root_url or "").strip().rstrip("/")
    base_v1 = f"{root}/v1"
    result = {
        "alive": False,
        "ready": False,
        "ready_upstreams": 0,
        "ready_reason": "",
        "version": "",
        "url": base_v1,
        "dashboard_url": root,
        "models": [],
        "api_key": api_key,
        "api_key_set": bool(api_key),
        "api_key_masked": _mask_key(api_key) if api_key else "",
    }
    if not root:
        return result
    try:
        lz = netio.request("GET", f"{root}/livez", headers={"Accept": "application/json"}, timeout=timeout, max_bytes=64_000)
        if 200 <= int(lz.get("status") or 0) < 300:
            payload = json.loads(lz.get("text") or "{}")
            if isinstance(payload, dict) and payload.get("status") == "ok":
                result["alive"] = True
                result["version"] = str(payload.get("version") or "")
    except OSError:
        # Port is closed / unreachable — do not repeat connect retries on /api/ping and /v1/models
        return result
    except Exception:
        pass
    if not result["alive"]:
        try:
            pg = netio.request("GET", f"{root}/api/ping", headers={"Accept": "application/json"}, timeout=timeout, max_bytes=32_000)
            if 200 <= int(pg.get("status") or 0) < 300:
                payload = json.loads(pg.get("text") or "{}")
                if isinstance(payload, dict) and payload.get("status") == "ok":
                    result["alive"] = True
        except OSError:
            return result
        except Exception:
            pass
    if result["alive"]:
        try:
            rz = netio.request("GET", f"{root}/readyz", headers={"Accept": "application/json"}, timeout=timeout, max_bytes=64_000)
            rstat = int(rz.get("status") or 0)
            rdata = json.loads(rz.get("text") or "{}")
            if 200 <= rstat < 300 and isinstance(rdata, dict) and rdata.get("status") == "ok":
                result["ready"] = True
                result["ready_upstreams"] = int(rdata.get("ready_upstreams") or 1)
            elif isinstance(rdata, dict):
                result["ready_reason"] = str(rdata.get("reason") or f"http_{rstat}")
        except Exception:
            pass
        if api_key:
            mp = _probe_gateway(base_v1, api_key=api_key, timeout=timeout)
            result["models"] = list(mp.get("models") or [])
        return result
    mp = _probe_gateway(base_v1, api_key=api_key, timeout=timeout)
    if mp.get("alive"):
        result["alive"] = True
        result["ready"] = True
        result["models"] = list(mp.get("models") or [])
    return result


def _detect_upstream_gateway(cfg=None, use_cache=False):
    ps = _plugin_settings(cfg)
    gw_url = str(ps.get("gateway_url") or "http://127.0.0.1:3001/v1").strip()
    gw_key = str(ps.get("gateway_api_key") or os.environ.get("FREELLMAPI_KEY") or "").strip()
    cache_key = (gw_url, gw_key)
    now = time.time()
    if use_cache:
        cached = _UPSTREAM_GW_CACHE.get(cache_key)
        if cached and (now - cached.get("at", 0)) < 8.0:
            return dict(cached["data"])
    candidates = [gw_url] if use_cache else [gw_url, "http://127.0.0.1:3001/v1", "http://127.0.0.1:31415/v1"]
    seen = set()
    for url in candidates:
        norm = url.rstrip("/")
        if not norm or norm in seen:
            continue
        seen.add(norm)
        if _PROXY_STATE.get("server") and f":{_PROXY_STATE['port']}" in norm:
            continue
        root = _upstream_root_from_url(norm)
        probe = _probe_upstream_health(root, api_key=gw_key, timeout=0.35 if use_cache else 1.2)
        if probe["alive"]:
            _UPSTREAM_GW_CACHE[cache_key] = {"at": now, "data": probe}
            return probe
    root = _upstream_root_from_url(gw_url or "http://127.0.0.1:3001")
    miss = {
        "alive": False,
        "ready": False,
        "ready_upstreams": 0,
        "ready_reason": "",
        "version": "",
        "url": f"{root}/v1",
        "dashboard_url": root,
        "models": [],
        "api_key": gw_key,
        "api_key_set": bool(gw_key),
        "api_key_masked": _mask_key(gw_key) if gw_key else "",
    }
    _UPSTREAM_GW_CACHE[cache_key] = {"at": now, "data": miss}
    return miss


def _infer_provider_for_model(model_str, entries=None):
    """Infer target provider from 'provider/model', configured pool entries, or bare model heuristics."""
    raw = str(model_str or "").strip()
    if not raw or raw.lower().startswith("auto"):
        return ""
    known_provs = {e["provider"] for e in (entries or []) if e.get("provider")}
    if "/" in raw:
        pref = raw.split("/", 1)[0].lower()
        if pref in _CATALOG_BY_ID or pref in known_provs:
            return pref
    low = raw.lower()
    for e in (entries or []):
        cand_models = [e.get("custom_model") or ""] + list((e.get("models") or {}).values()) + list(e.get("extra_models") or [])
        cand_models += list((_MODEL_DISCOVER.get(e["id"]) or {}).get("models") or [])
        if any(str(cm).strip().lower() == low for cm in cand_models if cm):
            return e["provider"]
    if ":free" in low or low.startswith("openrouter/"):
        return "openrouter"
    if low.startswith("gemini-"):
        return "gemini"
    if low.startswith(("mistral-", "ministral-", "codestral", "pixtral")):
        return "mistral"
    if low.startswith(("gpt-", "o1", "o3", "o4")):
        return "github"
    if low.startswith(("nvidia/", "nvdev/")):
        return "nvidia"
    if "versatile" in low or "8b-instant" in low or low.startswith("llama-3.3-70b-versatile"):
        return "groq"
    return ""


def _effective_strategy(requested_model, payload, default_strategy="auto"):
    req = str(requested_model or "").strip().lower()
    if req.startswith("auto:"):
        return req.split(":", 1)[1]
    if req in ("fast", "smart", "balanced", "coder"):
        return req
    if req == "auto" or not req:
        # Task-aware auto selection: if LocalHarness sends tools or coding context, prefer coder/balanced
        if payload.get("tools"):
            return "coder"
        msgs = payload.get("messages") or []
        tail = " ".join(str(m.get("content") or "") for m in msgs[-3:] if isinstance(m, dict)).lower()
        if any(w in tail for w in ("write_file", "edit_file", "python", "код", "файл", "скрипт", "ошибк", "bug", "test")):
            return "coder"
        def_s = str(default_strategy or "auto").strip().lower()
        if def_s.startswith("auto:"):
            return def_s.split(":", 1)[1]
        return "balanced"
    return "explicit"


def _pick_model_for_entry(entry, requested_model="", strategy="auto"):
    req = str(requested_model or "").strip()
    if req and not req.lower().startswith("auto"):
        if "/" in req:
            prefix, rest = req.split("/", 1)
            if prefix.lower() == entry["provider"]:
                return rest
        return req

    strat = str(strategy or "balanced").strip().lower()
    if strat.startswith("auto:"):
        tier = strat.split(":", 1)[1]
    elif strat in ("fast", "smart", "balanced", "coder"):
        tier = strat
    else:
        tier = "balanced"

    if entry.get("custom_model"):
        return entry["custom_model"]
    models = entry.get("models") or {}
    return models.get(tier) or models.get("coder") or models.get("balanced") or models.get("fast") or "auto"


def _call_openai_compat(base_url, api_key, payload, extra_headers=None, timeout=45.0):
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "LocalHarness-FreeLLMAPI/1.1",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if extra_headers:
        headers.update(extra_headers)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        res = netio.request("POST", url, headers=headers, data=body, timeout=timeout, max_bytes=4_000_000)
    except Exception as exc:
        return {"ok": False, "status": 0, "error": f"{type(exc).__name__}: {exc}"}
    status = int(res.get("status") or 0)
    text = res.get("text") or ""
    if status >= 400:
        return {"ok": False, "status": status, "error": text[:500]}
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        return {"ok": False, "status": status, "error": f"invalid JSON from upstream: {exc}"}
    return {"ok": True, "status": status, "streamed": False, "data": parsed}


def _call_openai_compat_stream(base_url, api_key, payload, on_delta=None, extra_headers=None, timeout=90.0):
    """Stream OpenAI-compatible SSE chunks in real time; falls back cleanly to non-streaming when mocked or JSON."""
    if on_delta is None or netio.request is not _ORIG_NETIO_REQUEST:
        return _call_openai_compat(base_url, api_key, payload, extra_headers=extra_headers, timeout=timeout)

    url = base_url.rstrip("/") + "/chat/completions"
    parsed_u = urllib.parse.urlsplit(url)
    path = parsed_u.path or "/"
    if parsed_u.query:
        path += "?" + parsed_u.query
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json",
        "User-Agent": "LocalHarness-FreeLLMAPI/1.2",
        "Connection": "close",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if extra_headers:
        headers.update(extra_headers)
    req_payload = dict(payload)
    req_payload["stream"] = True
    body = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")

    conn = None
    emitted_any = False
    try:
        conn = dnsfix.connection_for(url, timeout=timeout)
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        status = int(resp.status or 0)
        ctype = str(resp.getheader("Content-Type") or "").lower()
        if status >= 400:
            raw_err = resp.read(65536).decode("utf-8", "replace")
            return {"ok": False, "status": status, "error": raw_err[:500]}
        if "event-stream" not in ctype:
            raw_json = resp.read(4_000_000).decode("utf-8", "replace")
            try:
                parsed = json.loads(raw_json)
            except ValueError as exc:
                return {"ok": False, "status": status, "error": f"invalid JSON from upstream: {exc}"}
            return {"ok": True, "status": status, "streamed": False, "data": parsed}

        content_parts = []
        reason_parts = []
        tool_buffers = {}
        usage = {}
        model_id = str(req_payload.get("model") or "")
        finish_reason = ""
        resp_id = ""

        while True:
            raw_line = resp.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", "replace").strip()
            if not line or not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
            except ValueError:
                continue
            if not isinstance(chunk, dict):
                continue
            if chunk.get("id") and not resp_id:
                resp_id = str(chunk["id"])
            if chunk.get("model"):
                model_id = str(chunk["model"])
            if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
                usage.update(chunk["usage"])
            choices = chunk.get("choices") or []
            if not choices:
                continue
            ch0 = choices[0] if isinstance(choices[0], dict) else {}
            if ch0.get("finish_reason"):
                finish_reason = str(ch0["finish_reason"])
            delta = ch0.get("delta") or {}
            if not isinstance(delta, dict):
                continue
            piece = delta.get("content") or ""
            r_piece = delta.get("reasoning_content") or delta.get("reasoning") or ""
            if piece:
                content_parts.append(piece)
            if r_piece:
                reason_parts.append(r_piece)
            for tc in delta.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                idx_tc = int(tc.get("index", 0))
                buf = tool_buffers.setdefault(idx_tc, {
                    "id": tc.get("id") or f"call_{idx_tc}",
                    "type": "function",
                    "function": {"name": "", "arguments": ""},
                })
                if tc.get("id"):
                    buf["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    buf["function"]["name"] += str(fn["name"])
                if fn.get("arguments"):
                    buf["function"]["arguments"] += str(fn["arguments"])
            if piece or r_piece or usage:
                emitted_any = True
                try:
                    on_delta({"content": piece, "reasoning": r_piece, "usage": usage})
                except Exception:
                    pass

        msg_out = {
            "role": "assistant",
            "content": "".join(content_parts),
        }
        if reason_parts:
            msg_out["reasoning_content"] = "".join(reason_parts)
        if tool_buffers:
            msg_out["tool_calls"] = [tool_buffers[k] for k in sorted(tool_buffers)]
        assembled = {
            "id": resp_id or f"chatcmpl-stream-{int(time.time())}",
            "object": "chat.completion",
            "model": model_id,
            "choices": [{
                "index": 0,
                "message": msg_out,
                "finish_reason": finish_reason or "stop",
            }],
            "usage": usage,
        }
        return {"ok": True, "status": status, "streamed": emitted_any, "data": assembled}
    except Exception as exc:
        if emitted_any:
            return {"ok": False, "status": 0, "partial_stream": True, "error": f"{type(exc).__name__}: {exc}"}
        return {"ok": False, "status": 0, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _is_tools_error(status, err_text):
    if status not in (400, 404, 422):
        return False
    low = str(err_text or "").lower()
    return any(w in low for w in ("tool", "function", "tool_choice", "tool use", "not support"))


_LOOPBACK_REACH_CACHE = {}


def _entry_reachable(entry, timeout=0.35):
    """Cheaply check local loopback endpoints; non-local hosts are assumed reachable."""
    base = str((entry or {}).get("base_url") or "")
    if not _is_loopback_url(base):
        return True
    now = time.time()
    cached = _LOOPBACK_REACH_CACHE.get(base)
    if cached and (now - cached[0]) < 15.0:
        return cached[1]
    ok = False
    try:
        parts = urllib.parse.urlsplit(base)
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=timeout):
            ok = True
    except Exception:
        ok = False
    _LOOPBACK_REACH_CACHE[base] = (now, ok)
    return ok


def _entry_model_candidates(entry, requested_model="", strategy="auto", is_auto=False):
    """In auto mode try the tier model plus a few alternatives before dropping the provider.

    Providers often advertise a stale or paid-only model for a tier (e.g. a coder slug that
    later became paid). Falling back to the provider's other configured/live models keeps
    failover useful instead of exhausting the whole pool on a single bad slug.
    """
    first = _pick_model_for_entry(entry, requested_model=requested_model, strategy=strategy)
    if not is_auto:
        return [first]
    out = []

    def add(model):
        item = str(model or "").strip()
        if item and item not in out:
            out.append(item)

    add(entry.get("custom_model"))
    add(first)
    models = entry.get("models") or {}
    for tier in ("balanced", "coder", "fast", "smart"):
        add(models.get(tier))
    for live_model in (_MODEL_DISCOVER.get(entry["id"]) or {}).get("models") or []:
        add(live_model)
    for extra_model in entry.get("extra_models") or []:
        add(extra_model)
    return out[:4]


def _route_chat_completion(cfg, payload, strategy="auto", provider_filter="", try_gateway=True, on_delta=None):
    """Execute an OpenAI-compatible chat completion with smart rotation, any-model support & 429 failover."""
    global _ROTATE_COUNTER
    req_model = str(payload.get("model") or "").strip()
    ps = _plugin_settings(cfg)
    is_auto = not req_model or req_model.lower().startswith("auto") or req_model.lower() in ("fast", "smart", "balanced", "coder")
    eff_tier = _effective_strategy(req_model, payload, default_strategy=ps.get("default_strategy") or strategy or "auto")

    entries = _collect_entries(cfg, provider_filter=provider_filter)
    gw = _detect_upstream_gateway(cfg) if try_gateway else {"alive": False}
    if gw.get("alive") and not gw.get("api_key") and _is_loopback_url(gw.get("dashboard_url") or ""):
        synced = _sync_upstream_unified_key(cfg, root_url=gw.get("dashboard_url") or "")
        if synced.get("ok"):
            gw["api_key"] = synced["api_key"]
            gw["api_key_set"] = True
            gw["api_key_masked"] = synced["masked_key"]
    prefer_gw = bool(ps.get("prefer_upstream_gateway", True))
    gw_model_req = req_model[len("freellmapi_gateway/"):] if req_model.lower().startswith("freellmapi_gateway/") else req_model
    req_pref_for_gw = req_model.split("/", 1)[0].lower() if "/" in req_model else ""
    direct_pool_target = (
        not is_auto
        and not req_model.lower().startswith("freellmapi_gateway/")
        and req_pref_for_gw
        and any(e["provider"] == req_pref_for_gw for e in entries)
        and req_model not in set(gw.get("models") or [])
    )
    use_gw = gw.get("alive") and (
        strategy == "local_gateway"
        or not entries
        or (
            prefer_gw
            and not provider_filter
            and not direct_pool_target
            and bool(gw.get("api_key"))
            and bool(gw.get("ready"))
        )
    )
    gw_error = None
    if use_gw:
        gw_payload = dict(payload)
        gw_payload["model"] = gw_model_req or (ps.get("default_strategy") or "auto")
        gw_payload["stream"] = False
        gw_payload.pop("stream_options", None)
        t_gw = time.time()
        res = (
            _call_openai_compat_stream(gw["url"], gw.get("api_key") or "freellmapi", gw_payload, on_delta=on_delta)
            if on_delta is not None
            else _call_openai_compat(gw["url"], gw.get("api_key") or "freellmapi", gw_payload)
        )
        gw_lat = max(1, int((time.time() - t_gw) * 1000))
        if res.get("ok"):
            data = res["data"]
            usage = data.get("usage") or {}
            m_used = data.get("model") or gw_payload["model"]
            _UPSTREAM_QUOTA_CACHE.clear()
            _record_usage(
                "freellmapi_gateway",
                usage.get("prompt_tokens", 0),
                usage.get("completion_tokens", 0),
                usage.get("total_tokens", 0),
                model_used=m_used,
                latency_ms=gw_lat,
            )
            route_info = {
                "routed_via": "upstream_gateway",
                "provider": "freellmapi_gateway",
                "provider_name": "FreeLLMAPI Gateway",
                "model": m_used,
                "raw_model": m_used,
                "strategy": eff_tier if is_auto else "explicit",
                "failovers": 0,
            }
            with _LOCK:
                _LAST_ROUTE.clear()
                _LAST_ROUTE.update(route_info)
            return {"ok": True, **route_info, "model_used": m_used, "streamed": bool(res.get("streamed")), "data": data}
        gw_status = int(res.get("status") or 0)
        gw_err_txt = str(res.get("error") or "unknown error")
        _record_error("freellmapi_gateway", model_used=gw_payload["model"])
        gw_error = {
            "ok": False,
            "tools_unsupported": bool(payload.get("tools") and _is_tools_error(gw_status, gw_err_txt)),
            "error": f"Upstream FreeLLMAPI HTTP {gw_status}: {gw_err_txt}",
        }
        if strategy == "local_gateway" or (gw_error["tools_unsupported"] and not entries):
            return gw_error

    if not entries:
        if gw_error is not None:
            return gw_error
        return {
            "ok": False,
            "no_keys": True,
            "error": (
                "В пуле FreeLLMAPI нет ни одного бесплатного API-ключа. "
                "Открой меню FreeLLMAPI (или вкладку «⚡ FreeLLMAPI») и добавь бесплатный ключ Groq, Cerebras, Gemini, OpenRouter или Mistral."
            ),
        }

    if req_model.lower().startswith("freellmapi_gateway/"):
        req_model = gw_model_req

    now = time.time()
    with _LOCK:
        ready = [e for e in entries if _COOLDOWNS.get(e["id"], 0) <= now]
        if is_auto and len(ready) > 1:
            # Soft round-robin rotation across top-tier healthy providers so free RPM limits spread naturally
            shift = _ROTATE_COUNTER % len(ready)
            _ROTATE_COUNTER += 1
            candidates = ready[shift:] + ready[:shift]
        else:
            candidates = ready or entries

    known_provs = {e["provider"] for e in entries if e.get("provider")}
    target_prov = _infer_provider_for_model(req_model, entries=entries) if not is_auto else ""
    if target_prov:
        candidates = sorted(candidates, key=lambda e: (0 if e["provider"] == target_prov else 1, e["priority"]))

    # Never let a dead local endpoint (e.g. a stopped :8080) lead the queue or hide healthy providers.
    if len(candidates) > 1:
        alive, dead = [], []
        for cand in candidates:
            (alive if _entry_reachable(cand) else dead).append(cand)
        candidates = alive + dead

    errors = []
    tools_rejected = []
    for idx, entry in enumerate(candidates):
        model_ids = _entry_model_candidates(entry, requested_model=req_model, strategy=eff_tier, is_auto=is_auto)
        if not model_ids:
            model_ids = [_pick_model_for_entry(entry, requested_model=req_model, strategy=eff_tier)]
        for m_pos, model_id in enumerate(model_ids):
            up_payload = dict(payload)
            up_payload["model"] = model_id
            up_payload["stream"] = False
            up_payload.pop("stream_options", None)

            t0 = time.time()
            res = (
                _call_openai_compat_stream(
                    entry["base_url"],
                    entry["api_key"],
                    up_payload,
                    on_delta=on_delta,
                    extra_headers=entry.get("extra_headers"),
                )
                if on_delta is not None
                else _call_openai_compat(
                    entry["base_url"],
                    entry["api_key"],
                    up_payload,
                    extra_headers=entry.get("extra_headers"),
                )
            )
            lat_ms = max(1, int((time.time() - t0) * 1000))
            if res.get("ok"):
                data = res["data"]
                usage = data.get("usage") or {}
                actual_model = data.get("model") or model_id
                _record_usage(
                    entry["provider"],
                    usage.get("prompt_tokens", 0),
                    usage.get("completion_tokens", 0),
                    usage.get("total_tokens", 0),
                    failover=(idx > 0),
                    model_used=actual_model,
                    latency_ms=lat_ms,
                )
                route_info = {
                    "routed_via": "builtin_pool",
                    "provider": entry["provider"],
                    "provider_name": entry["provider_name"],
                    "model": f"{entry['provider']}/{actual_model}" if "/" not in str(actual_model) else str(actual_model),
                    "raw_model": actual_model,
                    "strategy": eff_tier if is_auto else "explicit",
                    "failovers": idx,
                }
                with _LOCK:
                    _LAST_ROUTE.clear()
                    _LAST_ROUTE.update(route_info)
                return {
                    "ok": True,
                    **route_info,
                    "model_used": actual_model,
                    "failover_attempts": idx,
                    "streamed": bool(res.get("streamed")),
                    "data": data,
                }

            status = int(res.get("status") or 0)
            err_msg = res.get("error") or "unknown error"
            if payload.get("tools") and _is_tools_error(status, err_msg):
                tools_rejected.append(f"{entry['provider']}({model_id})")
                if not is_auto and entry["provider"] == target_prov:
                    # Signal cleanly to Agent so it switches from native tools to XML/JSON tool_use!
                    return {
                        "ok": False,
                        "tools_unsupported": True,
                        "error": f"Модель {model_id} на {entry['provider']} не поддерживает native tools ({err_msg[:180]})",
                    }
                errors.append(f"{entry['provider']}({model_id}) no native tools")
                break

            # Stale/paid/missing model slug: try the provider's next configured model before giving up on it.
            if is_auto and status in (400, 402, 404, 422) and m_pos + 1 < len(model_ids):
                continue

            errors.append(f"{entry['provider']}({model_id}) HTTP {status}: {err_msg[:140]}")
            _record_error(entry["provider"], model_used=model_id)
            cooldown = 60.0 if status == 429 else (180.0 if status in (401, 403) else 20.0)
            if status in (400, 402, 404, 422):
                cooldown = 0.0
            if cooldown > 0:
                with _LOCK:
                    _COOLDOWNS[entry["id"]] = time.time() + cooldown
            break

        # Explicit provider/model shouldn't silently run a completely unrelated provider unless model had no prefix
        req_pref = req_model.split("/", 1)[0].lower() if "/" in req_model else ""
        if not is_auto and req_pref and (req_pref in _CATALOG_BY_ID or req_pref in known_provs):
            if not any(e["provider"] == target_prov and e["id"] != entry["id"] for e in candidates[idx + 1:]):
                break

    if tools_rejected and len(tools_rejected) == len(errors):
        return {
            "ok": False,
            "tools_unsupported": True,
            "error": "Выбранные модели не поддерживают native tools: " + ", ".join(tools_rejected),
        }

    hint = ""
    if is_auto and candidates:
        hint = " Все бесплатные пулы сейчас заняты или недоступны — повторите позже или добавьте ключ."
    elif not is_auto:
        hint = " Проверьте, доступна ли модель на бесплатном тарифе (или выберите auto)."
    return {
        "ok": False,
        "pool_exhausted": True,
        "error": "Провайдеры FreeLLMAPI ответили ошибкой: " + " | ".join(errors[:5]) + hint,
        "attempts": len(candidates),
    }


def _discover_entry_models(entry, force=False, timeout=2.0):
    now = time.time()
    cached = _MODEL_DISCOVER.get(entry["id"])
    ttl = (cached or {}).get("ttl", 300)
    if not force and cached and (now - cached["at"]) < ttl:
        return list(cached["models"])
    probe = _probe_gateway(entry["base_url"], api_key=entry["api_key"], timeout=timeout)
    models = list(probe.get("models") or [])
    if entry["provider"] == "openrouter":
        # Prioritize :free models first on OpenRouter
        free_first = [m for m in models if ":free" in m]
        models = free_first[:25]
    else:
        models = models[:25]
    if probe.get("alive"):
        _MODEL_DISCOVER[entry["id"]] = {"at": now, "models": models, "ttl": 300}
    else:
        # Negative-cache offline/unreachable endpoints for 60s so UI status doesn't stall
        prev_models = list((cached or {}).get("models") or [])
        _MODEL_DISCOVER[entry["id"]] = {"at": now, "models": prev_models, "ttl": 60}
        return prev_models
    return models


def _available_proxy_models(cfg=None, include_live=False, force_refresh=False):
    models = [
        {"id": "auto", "object": "model", "owned_by": "freellmapi"},
        {"id": "auto:coder", "object": "model", "owned_by": "freellmapi"},
        {"id": "auto:smart", "object": "model", "owned_by": "freellmapi"},
        {"id": "auto:fast", "object": "model", "owned_by": "freellmapi"},
        {"id": "auto:balanced", "object": "model", "owned_by": "freellmapi"},
    ]
    seen = {m["id"] for m in models}
    entries = _collect_entries(cfg)
    live_by_id = {}
    if include_live and entries:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(8, len(entries))) as pool_exec:
            futs = {e["id"]: pool_exec.submit(_discover_entry_models, e, force=force_refresh) for e in entries}
            for eid, fut in futs.items():
                try:
                    live_by_id[eid] = fut.result(timeout=3.0)
                except Exception:
                    live_by_id[eid] = []
    for entry in entries:
        if entry.get("custom_model"):
            mid = f"{entry['provider']}/{entry['custom_model']}"
            if mid not in seen:
                seen.add(mid)
                models.append({"id": mid, "object": "model", "owned_by": entry["provider"]})
        for m_name in list((entry.get("models") or {}).values()) + list(entry.get("extra_models") or []):
            mid = f"{entry['provider']}/{m_name}" if not str(m_name).startswith(entry["provider"] + "/") else str(m_name)
            if mid not in seen:
                seen.add(mid)
                models.append({"id": mid, "object": "model", "owned_by": entry["provider"]})
        live_list = (
            live_by_id.get(entry["id"], [])
            if include_live
            else list((_MODEL_DISCOVER.get(entry["id"]) or {}).get("models") or [])
        )
        for live_m in live_list:
            mid = f"{entry['provider']}/{live_m}" if not str(live_m).startswith(entry["provider"] + "/") else str(live_m)
            if mid not in seen:
                seen.add(mid)
                models.append({"id": mid, "object": "model", "owned_by": entry["provider"]})
    # Include models exposed by the local tashfeenahmed/freellmapi gateway when alive
    if include_live or not entries:
        gw = _detect_upstream_gateway(cfg)
        if gw.get("alive") and gw.get("models"):
            for gm in (gw.get("models") or [])[:60]:
                if gm not in seen:
                    seen.add(gm)
                    models.append({"id": gm, "object": "model", "owned_by": "freellmapi-gateway"})
    # Also include popular catalog presets so every supported provider's top models are browsable out-of-the-box
    for p in PROVIDERS_CATALOG:
        for m_name in (p.get("models") or {}).values():
            mid = f"{p['id']}/{m_name}"
            if mid not in seen:
                seen.add(mid)
                models.append({"id": mid, "object": "model", "owned_by": p["id"]})
    return models


def get_last_route():
    with _LOCK:
        return dict(_LAST_ROUTE) if _LAST_ROUTE else {}


class _FreeLLMProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _send_json(self, code, obj, extra_headers=None):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        for hk, hv in (extra_headers or {}).items():
            self.send_header(hk, str(hv))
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
                "last_route": get_last_route(),
            })
            return
        if path in ("/v1/models", "/models"):
            cfg = config_mod.load()
            self._send_json(200, {"object": "list", "data": _available_proxy_models(cfg, include_live=True)})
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
            code = 400 if routed.get("tools_unsupported") else 502
            self._send_json(code, {"error": {"message": routed.get("error") or "Upstream failover failed"}})
            return
        route_hdr = json.dumps({
            "provider": routed.get("provider"),
            "provider_name": routed.get("provider_name"),
            "model": routed.get("model"),
            "strategy": routed.get("strategy"),
            "failovers": routed.get("failovers", 0),
        }, ensure_ascii=False)
        self._send_json(200, routed["data"], extra_headers={"X-FreeLLMAPI-Route": route_hdr})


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
    usage_obj = pool.get("usage") or {}
    port = int((cfg if isinstance(cfg, dict) else config_mod.load()).get("port") or 7788)
    return {
        "ok": True,
        "repo": "https://github.com/tashfeenahmed/freellmapi",
        "router_url": f"http://127.0.0.1:{port}/api/freellmapi/v1",
        "upstream_gateway": gw,
        "builtin_proxy": {
            "running": proxy_running,
            "port": proxy_port,
            "base_url": f"http://127.0.0.1:{proxy_port}/v1" if proxy_running else "",
        },
        "env": {
            "node": bool(_find_node_bins().get("node")),
            "npm": bool(_find_node_bins().get("npm")),
            "docker": bool(shutil.which("docker")),
            "git": bool(shutil.which("git")),
            "cloned_dir": _upstream_dir() if os.path.isdir(_upstream_dir()) else "",
        },
        "keys_count": len(entries),
        "cooling_down_count": cooling,
        "keys": keys_summary,
        "usage": usage_obj,
        "usage_by_model": _usage_by_model_rows(usage_obj),
        "token_overview": _compute_token_overview(cfg, gw_info=gw, entries=entries, usage_obj=usage_obj),
        "last_route": get_last_route(),
        "strategies": list(STRATEGIES),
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


_ENV_VAR_TO_PROVIDER = {}
for _p in PROVIDERS_CATALOG:
    for _ev in (_p.get("env_vars") or []):
        _ENV_VAR_TO_PROVIDER[_ev.upper()] = _p["id"]


def _upsert_pool_key(prov, api_key, base_url="", model="", label="", priority=None, models=None, extra_models=None):
    prov = str(prov or "").strip().lower()
    api_key = str(api_key or "").strip()
    if not prov or prov == "auto":
        prov = _infer_provider_from_key(api_key)
    meta = _CATALOG_BY_ID.get(prov)
    resolved_base = str(base_url or (meta["base_url"] if meta else "")).strip().rstrip("/")
    if not prov or not api_key:
        return None, "Нужен API-ключ и провайдер (или узнаваемый префикс gsk_/csk-/AIza/sk-or-/nvapi-/hf_/ghp_)"
    if not resolved_base:
        return None, f"Неизвестный провайдер '{prov}': укажи base_url или выбери провайдера из списка"
    row_obj = {
        "id": _key_id(prov, api_key),
        "provider": prov,
        "api_key": api_key,
        "label": str(label or (meta["name"] if meta else prov)),
        "base_url": resolved_base,
        "model": str(model or "").strip(),
        "priority": int(priority or (meta["priority"] if meta else 50)),
        "enabled": True,
        "added_at": int(time.time()),
    }
    if isinstance(models, dict) and models:
        row_obj["models"] = {str(k): str(v) for k, v in models.items() if k and v}
    if isinstance(extra_models, list) and extra_models:
        row_obj["extra_models"] = [str(m).strip() for m in extra_models if str(m).strip()]
    with _LOCK:
        pool = _load_pool()
        kid = row_obj["id"]
        prev_row = next((k for k in (pool.get("keys") or []) if _key_id(k.get("provider"), k.get("api_key")) == kid), None)
        if isinstance(prev_row, dict):
            if "models" not in row_obj and isinstance(prev_row.get("models"), dict):
                row_obj["models"] = dict(prev_row["models"])
            if "extra_models" not in row_obj and isinstance(prev_row.get("extra_models"), list):
                row_obj["extra_models"] = list(prev_row["extra_models"])
            if not label and prev_row.get("label"):
                row_obj["label"] = prev_row["label"]
        pool["keys"] = [k for k in (pool.get("keys") or []) if _key_id(k.get("provider"), k.get("api_key")) != kid]
        pool["keys"].append(row_obj)
        _save_pool(pool)
        _COOLDOWNS.pop(kid, None)
        _MODEL_DISCOVER.pop(kid, None)
    return {"id": kid, "provider": prov, "masked_key": _mask_key(api_key)}, None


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
        item, err = _upsert_pool_key(
            args.get("provider"),
            args.get("api_key"),
            base_url=args.get("base_url") or "",
            model=args.get("model") or "",
            label=args.get("label") or "",
            priority=args.get("priority"),
            models=args.get("models"),
            extra_models=args.get("extra_models"),
        )
        if err:
            return {"ok": False, "error": err}
        return {
            "ok": True,
            **item,
            "total_keys": len(_collect_entries(cfg)),
        }

    if action == "import_env":
        raw_text = str(args.get("text") or "").strip()
        if not raw_text:
            return {"ok": False, "error": "Вставьте строки формата GROQ_API_KEY=... или по одному ключу в строке"}
        added = []
        skipped = 0
        for raw_line in raw_text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            prov_hint = ""
            key_val = line
            if "=" in line:
                kpart, vpart = line.split("=", 1)
                kpart = kpart.strip().upper()
                key_val = vpart.strip().strip('"').strip("'")
                prov_hint = _ENV_VAR_TO_PROVIDER.get(kpart, "")
                if not prov_hint and kpart.endswith("_API_KEY"):
                    cand = kpart[:-8].lower()
                    if cand in _CATALOG_BY_ID:
                        prov_hint = cand
            item, _err = _upsert_pool_key(prov_hint, key_val)
            if item:
                added.append(item)
            else:
                skipped += 1
        if not added:
            return {"ok": False, "error": "Не удалось распознать ни одного API-ключа"}
        return {
            "ok": True,
            "imported": len(added),
            "skipped": skipped,
            "added": added,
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
        from concurrent.futures import ThreadPoolExecutor

        def _test_one(e):
            t0 = time.time()
            probe = _probe_gateway(e["base_url"], api_key=e["api_key"], timeout=6.0)
            lat_ms = max(1, int((time.time() - t0) * 1000))
            return {
                "id": e["id"],
                "provider": e["provider"],
                "name": e["provider_name"],
                "masked_key": e["masked_key"],
                "alive": bool(probe.get("alive")),
                "status": int(probe.get("status") or 0),
                "latency_ms": lat_ms,
                "models_found": len(probe.get("models") or []),
                "sample_models": (probe.get("models") or [])[:5],
            }

        with ThreadPoolExecutor(max_workers=min(8, len(entries))) as ex:
            results = list(ex.map(_test_one, entries))
        alive_cnt = sum(1 for r in results if r["alive"])
        return {"ok": True, "tested": len(results), "alive_count": alive_cnt, "results": results}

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
            lh_port = int((cfg or {}).get("port") or config_mod.load().get("port") or 7788)
            base_url = f"http://127.0.0.1:{lh_port}/api/freellmapi/v1"
            api_key = "freellmapi-local"
            mode = "localharness_router"

        switch_now = bool(args.get("switch_provider", True))
        with config_mod.LOCK:
            cur = config_mod.load()
            provs = dict(cur.get("providers") or {})
            provs["freellmapi"] = {
                "label": "FreeLLMAPI (Бесплатно)",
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
            "note": "Провайдер «FreeLLMAPI (Бесплатно)» подключён к агенту LocalHarness — все инструменты ПК (правка файлов, shell, цель) работают!",
        }

    return {"ok": False, "error": f"Неизвестное action='{action}'. Используй status | start | stop | connect_localharness"}


def _upstream_gateway_summary(cfg=None, gw=None):
    target_dir = _upstream_dir()
    bins = _find_node_bins()
    git_bin = shutil.which("git") or ""
    docker_bin = shutil.which("docker") or ""
    gw_info = gw if isinstance(gw, dict) else _detect_upstream_gateway(cfg)
    ps = _plugin_settings(cfg)
    proc = _UPSTREAM_PROC.get("proc")
    managed_pid = proc.pid if (proc and proc.poll() is None) else 0
    if not managed_pid and os.path.isfile(_upstream_pid_file()):
        try:
            with open(_upstream_pid_file(), "r", encoding="utf-8") as fh:
                managed_pid = int(fh.read().strip() or 0)
        except Exception:
            managed_pid = 0
    cloned = os.path.isdir(os.path.join(target_dir, ".git")) or os.path.isfile(os.path.join(target_dir, "package.json"))
    built = os.path.isfile(os.path.join(target_dir, "server", "dist", "index.js")) and os.path.isfile(os.path.join(target_dir, "client", "dist", "index.html"))
    node_modules = os.path.isdir(os.path.join(target_dir, "node_modules"))
    has_env = os.path.isfile(os.path.join(target_dir, ".env"))
    return {
        "ok": True,
        "repo": UPSTREAM_REPO,
        "target_dir": target_dir,
        "cloned": cloned,
        "installed": cloned and node_modules,
        "built": built,
        "has_env": has_env,
        "node_installed": bool(bins.get("node")),
        "npm_installed": bool(bins.get("npm")),
        "node_path": bins.get("node") or "",
        "npm_path": bins.get("npm") or "",
        "docker_installed": bool(docker_bin),
        "git_installed": bool(git_bin),
        "managed_pid": managed_pid,
        "running": bool(gw_info.get("alive")),
        "ready": bool(gw_info.get("ready")),
        "ready_upstreams": int(gw_info.get("ready_upstreams") or 0),
        "ready_reason": gw_info.get("ready_reason") or "",
        "version": gw_info.get("version") or "",
        "url": gw_info.get("url") or "http://127.0.0.1:3001/v1",
        "dashboard_url": gw_info.get("dashboard_url") or "http://127.0.0.1:3001",
        "api_key_set": bool(gw_info.get("api_key")),
        "api_key_masked": gw_info.get("api_key_masked") or "",
        "models_count": len(gw_info.get("models") or []),
        "prefer_upstream_gateway": bool(ps.get("prefer_upstream_gateway", True)),
        "auto_start_upstream": bool(ps.get("auto_start_upstream", False)),
        "gateway": {k: v for k, v in gw_info.items() if k != "api_key"},
    }


def _stop_pid(pid):
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except Exception:
        return False


def upstream_gateway_action(action, args=None, cfg=None):
    """Install, start, stop, inspect or sync unified key from data/freellmapi Node gateway."""
    act = str(action or "check").strip().lower()
    args = dict(args or {})
    target_dir = _upstream_dir()
    bins = _find_node_bins()
    git_bin = shutil.which("git") or ""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    port = int(args.get("port") or 3001)

    if act == "check":
        return _upstream_gateway_summary(cfg)

    if act == "sync_key":
        _UPSTREAM_QUOTA_CACHE.clear()
        _UPSTREAM_GW_CACHE.clear()
        res = _sync_upstream_unified_key(cfg, root_url=str(args.get("url") or ""))
        if not res.get("ok"):
            return res
        return {**res, "upstream": _upstream_gateway_summary(config_mod.load())}

    if act == "open_ui":
        gw = _detect_upstream_gateway(cfg)
        dash = str(gw.get("dashboard_url") or f"http://127.0.0.1:{port}").strip()
        try:
            webbrowser.open(dash)
            return {"ok": True, "opened": dash}
        except Exception as exc:
            return {"ok": False, "dashboard_url": dash, "error": str(exc)}

    if act == "install":
        os.makedirs(os.path.dirname(target_dir), exist_ok=True)
        if not os.path.isdir(target_dir) or not os.path.isfile(os.path.join(target_dir, "package.json")):
            if not git_bin:
                return {"ok": False, "error": "Git не найден для клонирования tashfeenahmed/freellmapi."}
            proc = subprocess.run(
                [git_bin, "clone", "--depth", "1", UPSTREAM_REPO, target_dir],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=180, creationflags=flags,
            )
            if proc.returncode != 0:
                return {"ok": False, "error": (proc.stderr or proc.stdout or "git clone failed")[-600:]}

        _ensure_upstream_env(target_dir, port=port)
        if not bins.get("node") or not bins.get("npm"):
            return {
                "ok": False,
                "dir": target_dir,
                "error": "Node.js / npm (20+) не найдены. Установите Node.js LTS или используйте встроенный Python-пул LocalHarness.",
            }

        env = _node_env(bins)
        force = bool(args.get("force"))
        if force or not os.path.isdir(os.path.join(target_dir, "node_modules")):
            npm_cmd = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", bins["npm"], "install", "--no-audit", "--no-fund"] if os.name == "nt" else [bins["npm"], "install", "--no-audit", "--no-fund"]
            p2 = subprocess.run(
                npm_cmd, cwd=target_dir, env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=420, creationflags=flags,
            )
            if p2.returncode != 0:
                return {"ok": False, "dir": target_dir, "error": "npm install failed: " + (p2.stderr or p2.stdout)[-600:]}

        need_build = force or not os.path.isfile(os.path.join(target_dir, "server", "dist", "index.js")) or not os.path.isfile(os.path.join(target_dir, "client", "dist", "index.html"))
        if need_build:
            bld_cmd = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", bins["npm"], "run", "build"] if os.name == "nt" else [bins["npm"], "run", "build"]
            p3 = subprocess.run(
                bld_cmd, cwd=target_dir, env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=300, creationflags=flags,
            )
            if p3.returncode != 0:
                return {"ok": False, "dir": target_dir, "error": "npm run build failed: " + (p3.stderr or p3.stdout)[-600:]}

        return {
            "ok": True,
            "dir": target_dir,
            "note": "Оригинальный шлюз tashfeenahmed/freellmapi установлен, собран и получил ENCRYPTION_KEY в .env.",
            "upstream": _upstream_gateway_summary(cfg),
        }

    if act == "start":
        _UPSTREAM_QUOTA_CACHE.clear()
        _UPSTREAM_GW_CACHE.clear()
        with _LOCK:
            if _PROXY_STATE.get("server") and int(_PROXY_STATE.get("port") or 0) == port:
                try:
                    _PROXY_STATE["server"].shutdown()
                    _PROXY_STATE["server"].server_close()
                except Exception:
                    pass
                _PROXY_STATE.update({"server": None, "thread": None, "port": 0, "started_at": 0.0})

        gw = _detect_upstream_gateway(cfg)
        if gw.get("alive"):
            synced = {}
            if not gw.get("api_key") and _is_loopback_url(gw.get("dashboard_url") or ""):
                synced = _sync_upstream_unified_key(cfg, root_url=gw.get("dashboard_url") or "")
            return {
                "ok": True,
                "already_running": True,
                "synced_key": bool(synced.get("ok")),
                "upstream": _upstream_gateway_summary(config_mod.load()),
            }

        dist_entry = os.path.join(target_dir, "server", "dist", "index.js")
        if not os.path.isdir(target_dir) or not os.path.isdir(os.path.join(target_dir, "node_modules")) or not os.path.isfile(dist_entry):
            if args.get("auto_install"):
                inst = upstream_gateway_action("install", args=args, cfg=cfg)
                if not inst.get("ok"):
                    return inst
            else:
                return {
                    "ok": False,
                    "error": "Шлюз ещё не установлен/не собран в data/freellmapi. Нажмите «Установить :3001» (или вызовите action='install').",
                }
        if not bins.get("node"):
            return {"ok": False, "error": "Node.js не найден на компьютере."}

        _ensure_upstream_env(target_dir, port=port)
        env = _node_env(bins, extra={
            "FREEAPI_DESKTOP": "1",
            "HOST": "127.0.0.1",
            "PORT": str(port),
        })
        log_path = os.path.join(config_mod.data_dir(), "freellmapi_upstream.log")
        os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
        log_fh = open(log_path, "a", encoding="utf-8", errors="replace")
        detach_flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        try:
            proc = subprocess.Popen(
                [bins["node"], dist_entry],
                cwd=target_dir,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                creationflags=detach_flags or flags,
            )
        finally:
            try:
                log_fh.close()
            except Exception:
                pass

        _UPSTREAM_PROC["proc"] = proc
        _UPSTREAM_PROC["cwd"] = target_dir
        _UPSTREAM_PROC["port"] = port
        try:
            with open(_upstream_pid_file(), "w", encoding="utf-8") as fh:
                fh.write(str(proc.pid))
        except Exception:
            pass

        deadline = time.time() + 14.0
        while time.time() < deadline:
            time.sleep(0.45)
            if proc.poll() is not None:
                return {"ok": False, "error": f"Шлюз :3001 завершился при старте (код {proc.returncode}). См. {log_path}"}
            gw = _detect_upstream_gateway(cfg)
            if gw.get("alive"):
                synced = {}
                if not gw.get("api_key") and _is_loopback_url(gw.get("dashboard_url") or ""):
                    synced = _sync_upstream_unified_key(cfg, root_url=gw.get("dashboard_url") or "")
                return {
                    "ok": True,
                    "pid": proc.pid,
                    "synced_key": bool(synced.get("ok")),
                    "upstream": _upstream_gateway_summary(config_mod.load()),
                }
        return {
            "ok": True,
            "pid": proc.pid,
            "note": f"Процесс запущен (PID {proc.pid}), дашборд поднимается на http://127.0.0.1:{port}",
            "upstream": _upstream_gateway_summary(cfg),
        }

    if act == "stop":
        _UPSTREAM_QUOTA_CACHE.clear()
        _UPSTREAM_GW_CACHE.clear()
        stopped = False
        proc = _UPSTREAM_PROC.get("proc")
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=4)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            _UPSTREAM_PROC["proc"] = None
            stopped = True
        if not stopped and os.path.isfile(_upstream_pid_file()):
            try:
                with open(_upstream_pid_file(), "r", encoding="utf-8") as fh:
                    pid = int(fh.read().strip() or 0)
                if pid > 0 and _stop_pid(pid):
                    stopped = True
            except Exception:
                pass
        try:
            if os.path.isfile(_upstream_pid_file()):
                os.remove(_upstream_pid_file())
        except Exception:
            pass
        time.sleep(0.3)
        return {
            "ok": True,
            "stopped": stopped,
            "upstream": _upstream_gateway_summary(cfg),
            "note": "Узел :3001 остановлен." if stopped else "Управляемый процесс не был запущен (если сервер запущен отдельно в терминале, закройте его там).",
        }

    if act == "install_and_start":
        inst = upstream_gateway_action("install", args=args, cfg=cfg)
        if not inst.get("ok"):
            return inst
        return upstream_gateway_action("start", args=args, cfg=config_mod.load())

    if act == "set_prefer":
        prefer = bool(args.get("prefer", True))
        with config_mod.LOCK:
            cur = config_mod.load()
            p_all = dict(cur.get("plugin_settings") or {})
            f_set = dict(p_all.get(NAME) or {})
            f_set["prefer_upstream_gateway"] = prefer
            p_all[NAME] = f_set
            cur["plugin_settings"] = p_all
            config_mod.save(cur)
        return {"ok": True, "prefer_upstream_gateway": prefer, "upstream": _upstream_gateway_summary(config_mod.load())}

    if act == "set_autostart":
        enabled = bool(args.get("enabled", False))
        with config_mod.LOCK:
            cur = config_mod.load()
            p_all = dict(cur.get("plugin_settings") or {})
            f_set = dict(p_all.get(NAME) or {})
            f_set["auto_start_upstream"] = enabled
            p_all[NAME] = f_set
            cur["plugin_settings"] = p_all
            config_mod.save(cur)
        return {"ok": True, "auto_start_upstream": enabled, "upstream": _upstream_gateway_summary(config_mod.load())}

    return {"ok": False, "error": f"Неизвестное action='{act}'. Используй check | install | start | install_and_start | stop | sync_key | open_ui | set_prefer | set_autostart"}


def autostart_upstream_if_enabled(cfg=None):
    """Optionally auto-start installed :3001 gateway when LocalHarness server boots."""
    ps = _plugin_settings(cfg)
    if not ps.get("auto_start_upstream"):
        return {"ok": True, "skipped": True}
    target_dir = _upstream_dir()
    if not os.path.isfile(os.path.join(target_dir, "server", "dist", "index.js")):
        return {"ok": False, "skipped": True, "reason": "not_built"}
    return upstream_gateway_action("start", cfg=cfg)


def _tool_setup(cfg, args):
    action = str(args.get("action") or "check").strip().lower()
    return upstream_gateway_action(action, args=args, cfg=cfg)


TOOLS = [
    {
        "name": "freellmapi_status",
        "desc": "Статус FreeLLMAPI: внешний шлюз :3001, встроенный роутер, количество бесплатных ключей, кулдауны 429, последний маршрут и счётчик токенов",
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
        "desc": "Запрос в LLM через FreeLLMAPI с авто-ротацией (auto / auto:coder / auto:smart / auto:fast) или выбранной моделью и failover при 429",
        "params": {
            "prompt": ("string", "текст запроса"),
            "system": ("string?", "системный промпт"),
            "strategy": ("string?", "auto | auto:coder | auto:smart | auto:fast | auto:balanced | local_gateway"),
            "provider": ("string?", "принудительно выбрать конкретного провайдера (напр. groq)"),
            "model": ("string?", "модель (напр. auto:coder или groq/llama-3.3-70b-versatile)"),
            "temperature": ("number?", "температура (по умолчанию 0.4)"),
            "max_tokens": ("number?", "максимум токенов ответа (по умолчанию 1024)"),
        },
        "required": ["prompt"],
        "fn": _tool_chat,
    },
    {
        "name": "freellmapi_proxy",
        "desc": "Локальный OpenAI-совместимый шлюз FreeLLMAPI (start/stop/status) и подключение в LocalHarness (connect_localharness)",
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
        "desc": "Установка, запуск и синхронизация ключа оригинального Node.js шлюза github.com/tashfeenahmed/freellmapi в data/freellmapi (check | install | start | stop | sync_key)",
        "params": {
            "action": ("string", "check | install | start | stop | sync_key"),
        },
        "required": ["action"],
        "fn": _tool_setup,
    },
]
