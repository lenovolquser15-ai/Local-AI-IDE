"""Client for any OpenAI-compatible endpoint (LM Studio / Ollama) with two tool protocols.

Local GGUF reasoning models often ignore or mangle native function calling, so the
same loop can drive them with a text JSON protocol instead of the tools parameter.
"""
import json
import os
import re
import threading
import time

import requests
from requests.adapters import HTTPAdapter

from .config import DATA_DIR, normalize_context
from . import ollama_protocol

PROTOCOL_CACHE = os.path.join(DATA_DIR, "protocol_cache.json")
CHARS_PER_TOKEN = 3.6

_ORIG_REQ_GET = requests.get
_ORIG_REQ_POST = requests.post
_HTTP_SESSION = requests.Session()
_HTTP_ADAPTER = HTTPAdapter(pool_connections=12, pool_maxsize=24, max_retries=0)
_HTTP_SESSION.mount("http://", _HTTP_ADAPTER)
_HTTP_SESSION.mount("https://", _HTTP_ADAPTER)
_PROTO_MEM_CACHE = {"mtime_ns": -1, "data": {}, "lock": threading.Lock()}


def _is_loopback(url):
    low = str(url or "").lower()
    return "://127.0.0.1" in low or "://localhost" in low or "://[::1]" in low


def _http_get(url, **kwargs):
    fn = _HTTP_SESSION.get if requests.get is _ORIG_REQ_GET else requests.get
    return fn(url, **kwargs)


def _http_post(url, **kwargs):
    fn = _HTTP_SESSION.post if requests.post is _ORIG_REQ_POST else requests.post
    return fn(url, **kwargs)


def _read_protocol_cache():
    with _PROTO_MEM_CACHE["lock"]:
        try:
            st = os.stat(PROTOCOL_CACHE)
            if st.st_mtime_ns == _PROTO_MEM_CACHE["mtime_ns"]:
                return dict(_PROTO_MEM_CACHE["data"])
            with open(PROTOCOL_CACHE, "r", encoding="utf-8") as fh:
                parsed = json.load(fh)
            if isinstance(parsed, dict):
                _PROTO_MEM_CACHE["mtime_ns"] = st.st_mtime_ns
                _PROTO_MEM_CACHE["data"] = parsed
                return dict(parsed)
        except Exception:
            pass
    return {}


class SpeedMeter:
    """tok/s measured at the socket: the local server rarely reports usage, so estimate from
    the stream and let usage override the estimate when it does arrive."""

    def __init__(self, cb=None):
        self.cb = cb
        self.t0 = time.time()
        self.first = None
        self.chars = 0
        self.tokens = None
        self.reported = 0.0

    def piece(self, text):
        now = time.time()
        if self.first is None:
            self.first = now
        self.chars += len(text)
        if self.cb and now - self.reported >= 0.4:
            self.reported = now
            self.cb(self.snapshot(now))

    def usage(self, data):
        if isinstance(data, dict) and data.get("completion_tokens"):
            self.tokens = int(data["completion_tokens"])

    def snapshot(self, now=None):
        now = now or time.time()
        gen = max(0.0, now - (self.first or now))
        tokens = self.tokens if self.tokens is not None else max(1, int(round(self.chars / CHARS_PER_TOKEN)))
        snap = {"tokens": tokens, "chars": self.chars, "exact": self.tokens is not None,
                "seconds": round(now - self.t0, 2), "gen_seconds": round(gen, 2),
                "ttft": round(self.first - self.t0, 2) if self.first else None,
                "tps": round(tokens / gen, 1) if gen >= 0.5 else None}
        try:
            from . import thermal
            th = thermal.get_cached_thermal()
            if th and th.get("temp_c") is not None:
                snap["gpu_temp"] = th.get("temp_c")
                snap["gpu_status"] = th.get("status")
                snap["gpu_throttled"] = th.get("throttle_active", False)
        except Exception:
            pass
        return snap

    def finish(self):
        snap = self.snapshot()
        try:
            from . import dashboard
            if snap.get("tokens"):
                dashboard.record_tokens(snap["tokens"], tps=snap.get("tps"))
        except Exception:
            pass
        if self.cb:
            self.cb(snap)


class LLMError(Exception):
    pass


def _split_url(base_url):
    return base_url.rstrip("/")


def _as_parts(content):
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if isinstance(content, list):
        return [p for p in content if isinstance(p, dict)]
    return [{"type": "text", "text": str(content)}]


def _parts_text(parts):
    return "\n".join(p.get("text", "") for p in parts if p.get("type") == "text" and p.get("text"))


def _merge_content(a, b):
    parts = _as_parts(a) + _as_parts(b)
    if not parts:
        return ""
    if all(p.get("type") == "text" for p in parts):
        return "\n".join(p.get("text", "") for p in parts if p.get("text"))
    return parts


def normalize_messages(messages):
    """Strict jinja templates (Mistral/Ministral) demand one leading system message,
    user/assistant alternation and tool results bound to the preceding tool_calls.
    Repair broken histories here instead of letting the server answer HTTP 400."""
    systems = []
    rest = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "system":
            text = _parts_text(_as_parts(msg.get("content")))
            if text:
                systems.append(text)
        elif role in ("user", "assistant", "tool"):
            rest.append(msg)
    out = []
    if systems:
        out.append({"role": "system", "content": "\n\n".join(systems)})
    pending = {}

    def flush_pending():
        for cid, name in pending.items():
            item = {"role": "tool", "tool_call_id": cid, "content": "(прервано)"}
            if name:
                item["name"] = name
            out.append(item)
        pending.clear()

    def push_user(content):
        if not _parts_text(_as_parts(content)) and not _as_parts(content):
            content = "(пусто)"
        if out and out[-1]["role"] == "user":
            out[-1]["content"] = _merge_content(out[-1].get("content"), content)
        else:
            out.append({"role": "user", "content": content})

    for msg in rest:
        role = msg["role"]
        if role == "tool":
            cid = msg.get("tool_call_id")
            if cid and cid in pending:
                item = {"role": "tool", "tool_call_id": cid,
                        "content": msg.get("content") if msg.get("content") is not None else ""}
                if pending.get(cid):
                    item["name"] = pending[cid]
                out.append(item)
                pending.pop(cid, None)
            else:
                flush_pending()
                text = _parts_text(_as_parts(msg.get("content")))
                push_user("Наблюдение: %s" % (text or "(пусто)"))
        elif role == "user":
            flush_pending()
            push_user(msg.get("content") or "")
        elif role == "assistant":
            flush_pending()
            calls = msg.get("tool_calls") or []
            content = msg.get("content")
            if calls:
                out.append({"role": "assistant", "content": content or "", "tool_calls": calls})
                for call in calls:
                    cid = call.get("id")
                    if cid:
                        pending[cid] = (call.get("function") or {}).get("name") or ""
            elif out and out[-1]["role"] == "assistant" and not out[-1].get("tool_calls"):
                out[-1]["content"] = _merge_content(out[-1].get("content"), content)
            elif _as_parts(content):
                out.append({"role": "assistant", "content": content})
    flush_pending()
    return _enforce_alternation(out, has_system=bool(systems))


def _counted_role(msg):
    """Ministral jinja counts only user and assistant-without-tool_calls toward the
    alternation index; assistant tool_calls and tool results are transparent."""
    role = msg.get("role")
    if role == "user":
        return "user"
    if role == "assistant" and not (msg.get("tool_calls") or []):
        return "assistant"
    return None


def _enforce_alternation(out, has_system):
    """Гарантия против jinja-400 Ministral: после ведущего system counted-роли
    (user / текстовый assistant) строго чередуются, начиная с user. Прозрачные
    assistant(tool_calls)/tool остаются на местах. Любое нарушение (два user или
    два текстовых assistant подряд, в т.ч. разделённые tool-блоком после сжатия)
    чинится минимальным плейсхолдером нужной роли — смысл истории не теряется."""
    first = 1 if has_system else 0
    body = out[first:]
    if body and body[0].get("role") != "user":
        body.insert(0, {"role": "user", "content": "(продолжение разговора)"})
    fixed = []
    index = 0
    for msg in body:
        counted = _counted_role(msg)
        if counted is None:
            fixed.append(msg)
            continue
        expected = "user" if index % 2 == 0 else "assistant"
        if counted != expected:
            fixed.append({"role": expected,
                          "content": "(продолжение разговора)" if expected == "user" else "(продолжаю)"})
            index += 1
        fixed.append(msg)
        index += 1
    return out[:first] + fixed


class LLM:
    def __init__(self, cfg):
        self.cfg = cfg
        prov = cfg["providers"][cfg["provider"]]
        self.base = _split_url(prov["base_url"])
        self.key = prov.get("api_key") or "none"
        self.model = cfg.get("model")
        self.label = prov.get("label", cfg["provider"])
        self.last_route = {}

    def _freellmapi_mod(self):
        if (self.cfg or {}).get("provider") != "freellmapi":
            return None
        if "/api/freellmapi" not in (self.base or ""):
            return None
        try:
            from . import plugins as plugins_mod
            mod = plugins_mod.get_module("freellmapi")
            if mod is None:
                plugins_mod.scan()
                mod = plugins_mod.get_module("freellmapi")
            return mod
        except Exception:
            return None

    def headers(self):
        return {"Authorization": "Bearer %s" % self.key, "Content-Type": "application/json"}

    def models(self):
        mod = self._freellmapi_mod()
        if mod is not None:
            return [m.get("id") for m in mod._available_proxy_models(self.cfg, include_live=True) if m.get("id")]
        try:
            t_out = (0.55, 6.0) if _is_loopback(self.base) else (4.0, 15.0)
            resp = _http_get(self.base + "/models", headers=self.headers(), timeout=t_out)
            resp.raise_for_status()
            items = resp.json().get("data", [])
            return [m.get("id") for m in items if m.get("id")]
        except requests.RequestException as exc:
            raise LLMError("%s недоступен (%s). Запусти локальный сервер." % (self.label, exc.__class__.__name__))

    def alive(self):
        mod = self._freellmapi_mod()
        if mod is not None:
            try:
                return bool(mod._detect_upstream_gateway(self.cfg).get("alive") or mod._collect_entries(self.cfg))
            except Exception:
                return False
        try:
            t_out = (0.45, 2.0) if _is_loopback(self.base) else 4
            resp = _http_get(self.base + "/models", headers=self.headers(), timeout=t_out)
            try:
                resp.raise_for_status()
            finally:
                resp.close()
            return True
        except Exception:
            return False

    def detect_context_length(self, model=None):
        """Автоопределение размера контекста из Ollama / LM Studio (GET /v1/models или CLI)."""
        target = model or self.model
        if (self.cfg or {}).get("provider") == "lmstudio":
            # /v1/models may expose the architecture maximum, not the loaded
            # instance's context. Unknown is safer than an inflated budget.
            try:
                from . import lms
                return lms.readiness(dict(self.cfg, model=target)).get("context_length")
            except Exception:
                return None
        if (self.cfg or {}).get("provider") == "ollama":
            try:
                from . import ollama_mgr
                _mods, running = ollama_mgr.list_models_and_ps(self.cfg)
                wanted = normalize_context(self.cfg.get("context_tokens"), 16384)
                current = next((r for r in running if r.get("name") == target), None)
                # Native /api/chat will request this context too. Prepare it before
                # the agent computes its compaction budget, not after the first turn.
                if target and (not current or int(current.get("context_length") or 0) != wanted):
                    if ollama_mgr.load_model(target, self.cfg).get("ok"):
                        _mods, running = ollama_mgr.list_models_and_ps(self.cfg)
                for r in running:
                    if (not target or r.get("name") == target) and int(r.get("context_length") or 0) > 512:
                        return int(r["context_length"])
            except Exception:
                pass
        try:
            t_out = (0.5, 3.0) if _is_loopback(self.base) else 4
            resp = _http_get(self.base + "/models", headers=self.headers(), timeout=t_out)
            if resp.ok:
                items = resp.json().get("data", [])
                for m in items:
                    if target and m.get("id") != target:
                        continue
                    ctx = (m.get("context_length") or m.get("contextLength") or
                           m.get("max_model_len") or m.get("context_window"))
                    if isinstance(ctx, int) and ctx > 512:
                        return ctx
        except Exception:
            pass
        return None

    def _ensure_model(self):
        if not self.model:
            if (self.cfg or {}).get("provider") == "freellmapi":
                self.model = "auto"
                return self.model
            available = [m for m in self.models() if "embedding" not in m.lower()]
            if not available:
                raise LLMError("на %s нет ни одной модели — скачай модель в %s" % (self.base, self.label))
            self.model = available[0]
        return self.model

    def _payload(self, messages, tools, stream, protocol):
        body = {
            "model": self._ensure_model(),
            "messages": normalize_messages(messages),
            "stream": stream,
            "temperature": self.cfg.get("temperature", 0.4),
            "max_tokens": self.cfg.get("max_tokens", 1500),
        }
        if (self.cfg or {}).get("provider") == "ollama":
            from . import ollama_tuning
            body["keep_alive"] = str(self.cfg.get("ollama_keep_alive") or "15m")
            body["options"] = ollama_tuning.load_options(self.cfg)
        if stream:
            body["stream_options"] = {"include_usage": True}
        if protocol == "native" and tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        return body

    def _model_hint(self, text):
        if "model" not in (text or "").lower():
            return ""
        try:
            available = [m for m in self.models() if "embedding" not in m.lower()]
        except LLMError:
            available = []
        if available:
            return " | доступные модели: %s" % ", ".join(available[:8])
        return ""

    def _capture_route_header(self, resp):
        route_hdr = resp.headers.get("X-FreeLLMAPI-Route")
        if not route_hdr:
            return
        try:
            parsed = json.loads(route_hdr)
            if isinstance(parsed, dict):
                self.last_route = parsed
        except Exception:
            pass

    def _finish_json_payload(self, payload, emit_stream=False):
        meter = self.meter
        meter.usage((payload.get("usage") or {}))
        choices = payload.get("choices") or []
        if not choices:
            raise LLMError("Пустой ответ LLM (нет choices)")
        msg_in = dict(choices[0].get("message") or {})
        msg_in["finish_reason"] = choices[0].get("finish_reason") or ""
        extra = _reason_of(msg_in)
        if extra:
            msg_in["reasoning"] = extra
            if emit_stream and self.reason_cb:
                self.reason_cb(extra)
        piece = msg_in.get("content") or ""
        if piece:
            splitter = ThinkSplitter(self.reason_cb if emit_stream else None)
            visible = splitter.feed(piece) + splitter.flush()
            if splitter.reason:
                msg_in["reasoning"] = ((msg_in.get("reasoning") or "") + splitter.reason).strip()
            msg_in["content"] = visible
            meter.piece(piece)
            if visible and emit_stream and self.stream_cb:
                self.stream_cb(visible)
        meter.finish()
        msg_in.setdefault("tool_calls", [])
        return msg_in

    def _post(self, body, stream):
        mod = self._freellmapi_mod()
        if mod is not None:
            req_model = str(body.get("model") or self.model or "auto").strip() or "auto"
            splitter = ThinkSplitter(self.reason_cb) if stream else None
            stream_acc = {"content": [], "reasoning": []}

            def _on_free_delta(delta):
                if not isinstance(delta, dict):
                    return
                if delta.get("usage"):
                    self.meter.usage(delta["usage"])
                r_txt = delta.get("reasoning") or ""
                if r_txt:
                    stream_acc["reasoning"].append(r_txt)
                    if self.reason_cb:
                        self.reason_cb(r_txt)
                piece = delta.get("content") or ""
                if piece:
                    self.meter.piece(piece)
                    vis = splitter.feed(piece) if splitter else piece
                    if vis:
                        stream_acc["content"].append(vis)
                        if self.stream_cb:
                            self.stream_cb(vis)

            res = mod._route_chat_completion(
                self.cfg,
                body,
                strategy=req_model,
                on_delta=_on_free_delta if stream else None,
            )
            if not res.get("ok"):
                raise LLMError(res.get("error") or "FreeLLMAPI routing failed")
            self.last_route = {
                "routed_via": res.get("routed_via") or "builtin_pool",
                "provider": res.get("provider") or "",
                "provider_name": res.get("provider_name") or "",
                "model": res.get("model") or res.get("model_used") or req_model,
                "raw_model": res.get("raw_model") or res.get("model_used") or "",
                "strategy": res.get("strategy") or ("explicit" if not mod._is_auto_strategy(req_model) else req_model),
                "failovers": int(res.get("failovers") or 0),
            }
            if stream and res.get("streamed"):
                tail = splitter.flush() if splitter else ""
                if tail:
                    stream_acc["content"].append(tail)
                    if self.stream_cb:
                        self.stream_cb(tail)
                data = res.get("data") or {}
                self.meter.usage(data.get("usage") or {})
                self.meter.finish()
                ch0 = (data.get("choices") or [{}])[0]
                msg_out = dict(ch0.get("message") or {})
                msg_out["role"] = msg_out.get("role") or "assistant"
                msg_out["content"] = "".join(stream_acc["content"])
                reason_all = ("".join(stream_acc["reasoning"]) + (splitter.reason if splitter else "")).strip()
                if reason_all:
                    msg_out["reasoning"] = reason_all
                msg_out.setdefault("tool_calls", [])
                msg_out["finish_reason"] = ch0.get("finish_reason") or "stop"
                return msg_out
            return self._finish_json_payload(res["data"], emit_stream=stream)
        url = self.base + "/chat/completions"
        try:
            from . import cluster as cluster_mod
            from . import thermal as thermal_mod
            th = thermal_mod.get_cached_thermal(self.cfg)
            remote_node = cluster_mod.pick_llm_node(self.cfg, th)
            if remote_node:
                url = remote_node["url"] + "/chat/completions"
                body = dict(body, model=remote_node["model"])
        except Exception:
            pass
        native_ollama = (self.cfg or {}).get("provider") == "ollama" and url == self.base + "/chat/completions"
        if native_ollama:
            from . import ollama_tuning
            ollama_tuning.apply_cpu_budget(self.cfg)
            url = self.base.rstrip("/").removesuffix("/v1") + "/api/chat"
            try:
                body = ollama_protocol.chat_payload(body)
            except (ValueError, TypeError) as exc:
                raise LLMError(str(exc)) from exc
        meter = self.meter
        conn_t = 1.5 if _is_loopback(url) else 15
        if not stream:
            resp = _http_post(url, headers=self.headers(), json=body, timeout=(conn_t, 900))
            try:
                if resp.status_code >= 400:
                    raise LLMError("HTTP %s: %s%s" % (resp.status_code, resp.text[:600], self._model_hint(resp.text)))
                resp.encoding = "utf-8"
                self._capture_route_header(resp)
                payload = resp.json()
                if native_ollama:
                    payload = ollama_protocol.completion_payload(payload)
                return self._finish_json_payload(payload, emit_stream=False)
            finally:
                resp.close()
        result = {"role": "assistant", "content": "", "tool_calls": [], "reasoning": "", "finish_reason": ""}
        buffers = {}
        resp = _http_post(url, headers=self.headers(), json=body, stream=True, timeout=(conn_t, 900))
        with self._active_lock:
            self._active_response = resp
        if resp.status_code >= 400:
            text = resp.text[:600]
            resp.close()
            with self._active_lock:
                self._active_response = None
            raise LLMError("HTTP %s: %s%s" % (resp.status_code, text, self._model_hint(text)))
        resp.encoding = "utf-8"
        self._capture_route_header(resp)
        ctype = (resp.headers.get("content-type") or "").lower()
        if "event-stream" not in ctype and not (native_ollama and "ndjson" in ctype):
            try:
                payload = resp.json()
                if native_ollama:
                    payload = ollama_protocol.completion_payload(payload)
                return self._finish_json_payload(payload, emit_stream=True)
            finally:
                resp.close()
                with self._active_lock:
                    self._active_response = None
        splitter = ThinkSplitter(self.reason_cb)
        try:
            from . import thermal as thermal_mod
        except Exception:
            thermal_mod = None
        thermal_check_at = 0.0
        t_delay = 0.0
        try:
            for raw in resp.iter_lines(decode_unicode=True):
                if not raw or (not native_ollama and not raw.startswith("data:")):
                    continue
                data = raw.strip() if native_ollama else raw[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except ValueError:
                    continue
                if native_ollama:
                    chunk = ollama_protocol.response_chunk(chunk, index_offset=len(buffers))
                if thermal_mod:
                    now = time.monotonic()
                    if now >= thermal_check_at:
                        # Recheck pacing every 250 ms, without reading config.json
                        # and rebuilding thermal status for every token.
                        t_delay = thermal_mod.get_stream_delay(self.cfg)
                        thermal_check_at = now + 0.25
                    if t_delay > 0:
                        time.sleep(t_delay)
                meter.usage(chunk.get("usage") or {})
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                if choices[0].get("finish_reason"):
                    result["finish_reason"] = choices[0]["finish_reason"]
                delta = choices[0].get("delta") or {}
                extra = _reason_of(delta)
                if extra:
                    result["reasoning"] += extra
                    if self.reason_cb:
                        self.reason_cb(extra)
                    meter.piece(extra)
                piece = delta.get("content") or ""
                if piece:
                    visible = splitter.feed(piece)
                    meter.piece(piece)
                    if visible and self.stream_cb:
                        self.stream_cb(visible)
                for call in delta.get("tool_calls") or []:
                    idx = call.get("index", 0)
                    slot = buffers.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if call.get("id"):
                        slot["id"] = call["id"]
                    fn = call.get("function") or {}
                    if fn.get("name"):
                        slot["name"] = fn["name"]
                    if fn.get("arguments"):
                        slot["arguments"] += fn["arguments"]
                        meter.piece(fn["arguments"])
        except Exception as exc:
            raise LLMError("%s оборвал поток на середине (%s). Обычно это переполнение контекста "
                            "модели или её выгрузка — перезагрузи модель и повтори."
                            % (self.label, exc.__class__.__name__ if not str(exc) else str(exc)[:200]))
        finally:
            resp.close()
            with self._active_lock:
                self._active_response = None
        tail = splitter.flush()
        if tail:
            result["content"] += tail
            if self.stream_cb:
                self.stream_cb(tail)
        result["content"] = splitter.answer.strip()
        result["reasoning"] += splitter.reason
        for idx in sorted(buffers):
            slot = buffers[idx]
            if slot["name"]:
                result["tool_calls"].append({
                    "id": slot["id"] or ("call_%d" % idx),
                    "type": "function",
                    "function": {"name": slot["name"], "arguments": slot["arguments"] or "{}"},
                })
        if not result["content"]:
            result["content"] = None
        if not result["reasoning"]:
            result.pop("reasoning")
        if not result["finish_reason"]:
            result.pop("finish_reason")
        meter.finish()
        return result

    stream_cb = None
    stats_cb = None
    reason_cb = None

    @staticmethod
    def _is_transient_llm_error(exc):
        if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
            return True
        msg = str(exc)
        return any(code in msg for code in ("HTTP 502", "HTTP 503", "HTTP 504", "Bad Gateway", "Service Unavailable", "Gateway Timeout"))

    def complete(self, messages, tools=None, protocol="native", stream_cb=None, stats_cb=None,
                 reason_cb=None, stop=None):
        self.stream_cb = stream_cb
        self.stats_cb = stats_cb
        self.reason_cb = reason_cb
        self._active_response = None
        self._active_lock = threading.Lock()
        body = self._payload(messages, tools, True, protocol)
        backoffs = (0.6, 1.4)
        try:
            for attempt in range(len(backoffs) + 1):
                self.meter = SpeedMeter(stats_cb)
                try:
                    return self._post(body, True)
                except LLMError as exc:
                    if stop is not None and stop.is_set():
                        raise LLMError("остановлено пользователем") from exc
                    if "stream_options" in str(exc) and body.pop("stream_options", None):
                        self.meter = SpeedMeter(stats_cb)
                        return self._post(body, True)
                    if attempt < len(backoffs) and self.meter.chars == 0 and self._is_transient_llm_error(exc):
                        wait_s = backoffs[attempt]
                        if stop is not None and stop.wait(wait_s):
                            raise LLMError("остановлено пользователем") from exc
                        if stop is None:
                            time.sleep(wait_s)
                        continue
                    raise
                except requests.RequestException as exc:
                    if stop is not None and stop.is_set():
                        raise LLMError("остановлено пользователем") from exc
                    if (
                        attempt == 0
                        and self.meter.chars == 0
                        and (self.cfg or {}).get("provider") == "ollama"
                        and (((self.cfg or {}).get("providers") or {}).get("ollama") or {}).get("autostart", True)
                    ):
                        try:
                            from . import ollama_mgr
                            ollama_mgr.start_server(self.cfg, wait=10.0)
                            continue
                        except Exception:
                            pass
                    if attempt < len(backoffs) and self.meter.chars == 0 and self._is_transient_llm_error(exc):
                        wait_s = backoffs[attempt]
                        if stop is not None and stop.wait(wait_s):
                            raise LLMError("остановлено пользователем") from exc
                        if stop is None:
                            time.sleep(wait_s)
                        continue
                    raise LLMError("сбой локального инференса: %s" % exc) from exc
        finally:
            with self._active_lock:
                self._active_response = None

    def stop(self):
        with getattr(self, "_active_lock", threading.Lock()):
            response = getattr(self, "_active_response", None)
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass

    @staticmethod
    def is_compact_model(model_name):
        """Определяет сверхкомпактные модели (0.5B–3.8B), которые теряются от 30+ OpenAI JSON-схем
        и гораздо точнее работают через лаконичный текстовый/XML протокол."""
        low = str(model_name or "").lower()
        return bool(re.search(r"(?:^|[-_.\s])(0\.[568]|1(?:\.[2578])?|2(?:\.[057])?|3(?:\.[0258])?)b(?:[-_.\s]|$)", low))

    def probe_protocol(self, tools, model=None):
        """Try native function calling once; fall back to the text JSON protocol."""
        if model:
            self.model = model
        try:
            self._ensure_model()
        except LLMError:
            pass
        # Компактные модели <= 3.8B (например Qwen3-VL-2B, Llama-3.2-3B) на длинных native JSON-схемах
        # часто перестают вызывать инструменты и просто пишут код в чат — для них сразу включаем
        # наш универсальный текстовый/XML протокол (при этом они могут писать и <tool_call>, и XML, и JSON!).
        if self.model and self.is_compact_model(self.model):
            return "json"
        if (self.cfg or {}).get("provider") == "freellmapi":
            low = str(self.model or "auto").lower()
            if "abliterated" in low:
                return "json"
            if low.startswith("auto"):
                return "native"
            cache_f = _read_protocol_cache()
            known = cache_f.get("%s|%s" % (self.base, self.model or "auto"))
            if known:
                return known
            return "native"
        # Fast-path: if LM Studio metadata explicitly marks model as NOT trained for tool use,
        # skip the slow network probe and use our universal text/JSON protocol immediately.
        if (self.cfg or {}).get("provider") == "lmstudio" and self.model:
            try:
                from . import lms as lms_mod
                disk, _ = lms_mod.disk_models(self.cfg, timeout=5)
                for item in (disk or []):
                    if any(lms_mod._match_alias(item.get(k), self.model)
                           for k in ("modelKey", "path", "identifier", "displayName", "indexedModelIdentifier")):
                        if item.get("trainedForToolUse") is False:
                            return "json"
                        if self.is_compact_model(item.get("paramsString") or ""):
                            return "json"
                        break
            except Exception:
                pass
        cache = _read_protocol_cache()
        key = "%s|%s" % (self.base, self.model or "auto")
        known = cache.get(key)
        if known:
            return known
        probe = [{"role": "user", "content": "Call the tool ping once. Do not answer in prose."}]
        protocol = "json"
        try:
            msg = self.complete(probe, tools=tools, protocol="native")
            if msg.get("tool_calls"):
                protocol = "native"
        except Exception:
            protocol = "json"
        cache["%s|%s" % (self.base, self.model or "auto")] = protocol
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(PROTOCOL_CACHE, "w", encoding="utf-8") as fh:
                json.dump(cache, fh, indent=2)
        except Exception:
            pass
        return protocol


REASON_TAGS = (
    (r"<think>", r"</think>"),
    (r"<thinking>", r"</thinking>"),
    (r"<reasoning>", r"</reasoning>"),
    (r"\[THINK\]", r"\[/THINK\]"),
)

_OPEN_TAGS = ("<think>", "<thinking>", "<reasoning>", "[THINK]", "[think]")
_REASON_KEYS = ("reasoning_content", "reasoning", "thinking", "reflection")


class ThinkSplitter:
    """Splits an inline  stream into answer and reasoning channels."""

    def __init__(self, reason_cb=None):
        self.reason_cb = reason_cb
        self.in_reason = False
        self.answer = ""
        self.reason = ""
        self._pending = ""

    def feed(self, piece):
        buf = self._pending + piece
        answer_bits = []
        while buf:
            if self.in_reason:
                pos = _find_first(buf, _CLOSE_TAGS)
                if pos is None:
                    keep = _tail_overlap(buf, _CLOSE_TAGS)
                    emit_len = len(buf) - len(keep)
                    if emit_len > 0:
                        chunk = buf[:emit_len]
                        self.reason += chunk
                        if self.reason_cb:
                            self.reason_cb(chunk)
                        buf = buf[emit_len:]
                    self._pending = buf
                    break
                chunk, buf = buf[:pos[0]], buf[pos[0] + len(pos[1]):]
                self.reason += chunk
                if self.reason_cb and chunk:
                    self.reason_cb(chunk)
                self.in_reason = False
            else:
                pos = _find_first(buf, _OPEN_TAGS)
                if pos is None:
                    keep = _tail_overlap(buf, _OPEN_TAGS)
                    answer_bits.append(buf[:len(buf) - len(keep)])
                    self.answer += buf[:len(buf) - len(keep)]
                    self._pending = buf[len(buf) - len(keep):]
                    buf = ""
                    break
                answer_bits.append(buf[:pos[0]])
                self.answer += buf[:pos[0]]
                buf = buf[pos[0] + len(pos[1]):]
                self.in_reason = True
        return "".join(answer_bits)

    def flush(self):
        if not self._pending:
            return ""
        text, self._pending = self._pending, ""
        if self.in_reason:
            self.reason += text
            if self.reason_cb:
                self.reason_cb(text)
            return ""
        self.answer += text
        return text


def _find_first(buf, tags):
    best = None
    for tag in tags:
        pos = buf.find(tag)
        if pos != -1 and (best is None or pos < best[0]):
            best = (pos, tag)
    return best


def _tail_overlap(buf, tags):
    longest = 0
    for tag in tags:
        for size in range(min(len(tag) - 1, len(buf)), 0, -1):
            if buf.endswith(tag[:size]):
                longest = max(longest, size)
                break
    return buf[len(buf) - longest:] if longest else ""


_CLOSE_TAGS = ("</think>", "</thinking>", "</reasoning>", "[/THINK]", "[/think]")


def _reason_of(part):
    """Servers disagree on the native reasoning channel's name, so take the first one carrying text."""
    if not isinstance(part, dict):
        return ""
    for key in _REASON_KEYS:
        value = part.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def strip_reasoning(text):
    if not text:
        return text
    for opener, closer in REASON_TAGS:
        text = re.sub(opener + r".*?" + closer, "", text, flags=re.S | re.I)
        text = re.sub(opener + r".*$", "", text, flags=re.S | re.I)
    text = re.sub(r"^[ \t]*(Thought|Думаю|Рассуждение)\s*:[^\n]*\n", "", text)
    return text.strip()


def _repair_json_candidate(raw):
    """Мягкая починка типичных ошибок локальных GGUF-моделей без tool_use:
    висячие запятые, неэкранированные переводы строк внутри кавычек, одинарные кавычки / Python-словари."""
    import ast
    s = (raw or "").strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except ValueError:
        pass
    # 1. Убираем trailing commas перед } и ] и экранируем сырые переводы строк внутри JSON-строк
    repaired_chars = []
    in_str = False
    esc = False
    for ch in s:
        if in_str:
            if esc:
                repaired_chars.append(ch)
                esc = False
            elif ch == "\\":
                repaired_chars.append(ch)
                esc = True
            elif ch == '"':
                repaired_chars.append(ch)
                in_str = False
            elif ch == "\n":
                repaired_chars.append("\\n")
            elif ch == "\r":
                repaired_chars.append("\\r")
            elif ch == "\t":
                repaired_chars.append("\\t")
            else:
                repaired_chars.append(ch)
        else:
            if ch == '"':
                in_str = True
            repaired_chars.append(ch)
    fixed = re.sub(r",\s*([}\]])", r"\1", "".join(repaired_chars))
    try:
        return json.loads(fixed)
    except ValueError:
        pass
    # 2. Fallback для Python-литералов ({'tool': 'shell', 'args': {'cmd': 'dir'}, 'all': True})
    py_cand = re.sub(r"\btrue\b", "True", fixed)
    py_cand = re.sub(r"\bfalse\b", "False", py_cand)
    py_cand = re.sub(r"\bnull\b", "None", py_cand)
    try:
        val = ast.literal_eval(py_cand)
        if isinstance(val, (dict, list)):
            return val
    except Exception:
        pass
    return None


def _balanced_object(text):
    """Извлекает первый сбалансированный JSON/Python объект {...} из текста."""
    objs = _all_balanced_structures(text, limit=1, allow_arrays=False)
    return objs[0][0] if objs else None


def _all_balanced_structures(text, limit=8, allow_arrays=True):
    """Находит до `limit` сбалансированных JSON-объектов {...} (и массивов [...]) с их позициями (obj, start, end)."""
    results = []
    if not text:
        return results
    openers = "{[" if allow_arrays else "{"
    idx = 0
    n = len(text)
    while idx < n and len(results) < limit:
        best_pos = -1
        for op in openers:
            p = text.find(op, idx)
            if p != -1 and (best_pos == -1 or p < best_pos):
                best_pos = p
        if best_pos == -1:
            break
        stack = []
        in_str = None
        esc = False
        parsed_end = -1
        for i in range(best_pos, n):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == in_str:
                    in_str = None
                continue
            if ch in ('"', "'"):
                in_str = ch
            elif ch in "{[":
                stack.append("}" if ch == "{" else "]")
            elif ch in "}]":
                if not stack or ch != stack[-1]:
                    break
                stack.pop()
                if not stack:
                    cand = text[best_pos:i + 1]
                    obj = _repair_json_candidate(cand)
                    if isinstance(obj, (dict, list)):
                        results.append((obj, best_pos, i + 1))
                        parsed_end = i + 1
                    break
        idx = parsed_end if parsed_end != -1 else (best_pos + 1)
    return results


def _coerce_call_item(item, index=0):
    """Превращает словарь любого популярного формата (LocalHarness / OpenAI / Hermes / Qwen / ReAct)
    в стандартный OpenAI tool_call dict, либо возвращает None."""
    if not isinstance(item, dict):
        return None
    fn_block = item.get("function") if isinstance(item.get("function"), dict) else None
    name = (
        item.get("tool")
        or item.get("tool_name")
        or item.get("action")
        or (fn_block.get("name") if fn_block else None)
        or item.get("name")
    )
    if not name or not isinstance(name, str):
        return None
    name = name.strip()
    if not name or name.lower() in ("final", "final_answer", "none", "null", "answer", "response"):
        return None
    if fn_block and "arguments" in fn_block:
        args = fn_block.get("arguments")
    else:
        for key in ("args", "arguments", "parameters", "params", "action_input", "input"):
            if key in item:
                args = item[key]
                break
        else:
            # Некоторые маленькие GGUF пишут плоский JSON: {"tool": "shell", "cmd": "dir"}
            reserved = {"tool", "tool_name", "name", "action", "id", "type", "note", "thought", "reasoning"}
            extra = {k: v for k, v in item.items() if k not in reserved}
            args = extra if extra else {}
    if isinstance(args, str):
        repaired = _repair_json_candidate(args)
        args = repaired if isinstance(repaired, dict) else ({"input": args} if args.strip() else {})
    elif not isinstance(args, dict):
        args = {}
    return {
        "id": str(item.get("id") or ("json_%d_%d" % (int(time.time() * 1000), index))),
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
    }


_XML_TOOL_BLOCK_RE = re.compile(
    r"(?:<(?:tool_call|Seed:tool_call|function_call)>|<\|tool_call_start\|>)\s*(.*?)\s*"
    r"(?:</(?:tool_call|Seed:tool_call|function_call)>|<\|tool_call_end\|>)",
    re.S | re.I,
)
_DEEPSEEK_TOOL_RE = re.compile(
    r"<[｜|]tool[▁_]call[▁_]begin[｜|]>(?:function<[｜|]tool[▁_]sep[｜|]>)?\s*([a-zA-Z0-9_.\-]+)\s*"
    r"(?:```(?:json)?\s*)?(\{.*?\})(?:\s*```)?\s*<[｜|]tool[▁_]call[▁_]end[｜|]>",
    re.S,
)
_FUNC_TAG_RE = re.compile(
    r"<function\s*=\s*([a-zA-Z0-9_.\-]+)\s*>(.*?)</function>|<function\s*=\s*([a-zA-Z0-9_.\-]+)\s*\((\{.*?\})\)\s*/?>",
    re.S | re.I,
)
_INVOKE_TAG_RE = re.compile(
    r"<invoke\s+name=[\"']([a-zA-Z0-9_.\-]+)[\"']\s*>(.*?)</invoke>",
    re.S | re.I,
)
_INVOKE_PARAM_RE = re.compile(
    r"<parameter\s+name=[\"']([a-zA-Z0-9_.\-]+)[\"']\s*>(.*?)</parameter>",
    re.S | re.I,
)
_REACT_RE = re.compile(
    r"(?:^|\n)\s*Action\s*:\s*`?([a-zA-Z0-9_.\-]+)`?\s*\n\s*Action\s+Input\s*:\s*(\{.*?\})",
    re.S | re.I,
)


_DIRECT_XML_TOOL_RE = re.compile(
    r"<([a-zA-Z_][a-zA-Z0-9_]*)\s*>(.*?)</\1\s*>",
    re.S,
)
_DIRECT_XML_PARAM_RE = re.compile(
    r"<([a-zA-Z_][a-zA-Z0-9_]*)\s*>(.*?)</\1\s*>",
    re.S,
)
_PY_CALL_LINE_RE = re.compile(
    r"(?:^|\n|```(?:python|tool_call|tool)?\s*)([a-zA-Z_][a-zA-Z0-9_]*)\s*\((.*?)\)\s*(?:```|$|\n)",
    re.S,
)
_POS_PRIMARY_PARAM = {
    "read_file": ["path", "offset", "limit"],
    "write_file": ["path", "content", "mode"],
    "edit_file": ["path", "find", "replace", "all"],
    "make_dir": ["path"],
    "move_file": ["src", "dst"],
    "copy_file": ["src", "dst"],
    "delete_file": ["path", "recursive"],
    "shell": ["cmd", "cwd"],
    "powershell": ["cmd", "cwd"],
    "list_dir": ["path"],
    "glob": ["pattern", "path"],
    "grep": ["pattern", "path"],
    "python": ["code"],
    "web_search": ["query"],
    "web_fetch": ["url"],
}


def _parse_inner_tool_block(inner):
    """Разбирает внутренность <tool_call>...</tool_call>, включая формат Qwen `tool_name\n{...}`."""
    s = (inner or "").strip()
    if not s:
        return []
    parsed = _repair_json_candidate(s)
    if parsed is None:
        # Формат: `write_file\n{"path": "a.py", ...}` или `write_file({"path": ...})`
        m_head = re.match(r"^([a-zA-Z_][a-zA-Z0-9_.\-]*)\s*[\n:(]\s*(\{.*\})\s*\)?$", s, re.S)
        if m_head:
            arg_obj = _repair_json_candidate(m_head.group(2)) or _balanced_object(m_head.group(2)) or {}
            return [{"name": m_head.group(1).strip(), "arguments": arg_obj}]
        sub = _balanced_object(s)
        parsed = sub
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict):
        return [parsed]
    return []


def _try_parse_py_call(name, args_src, index=0):
    """Безопасно разбирает вызов вида `write_file(path='a.py', content='...')` или `read_file('a.py')`."""
    import ast
    from . import tools as tools_mod
    expr_src = "%s(%s)" % (name, args_src)
    try:
        tree = ast.parse(expr_src, mode="eval")
    except SyntaxError:
        return None
    call_node = tree.body
    if not isinstance(call_node, ast.Call):
        return None
    canon = tools_mod.TOOL_NAME_ALIASES.get(name.lower(), name)
    pos_names = _POS_PRIMARY_PARAM.get(canon, [])
    out_args = {}
    for idx, node in enumerate(call_node.args):
        try:
            val = ast.literal_eval(node)
        except Exception:
            return None
        if idx == 0 and isinstance(val, dict) and not call_node.keywords:
            out_args = val
            break
        if idx < len(pos_names):
            out_args[pos_names[idx]] = val
        else:
            return None
    for kw in call_node.keywords:
        if not kw.arg:
            return None
        try:
            out_args[kw.arg] = ast.literal_eval(kw.value)
        except Exception:
            return None
    return _coerce_call_item({"name": name, "arguments": out_args}, index)


def parse_json_protocol(text, known_tools=None, strict_for_native=False):
    """Универсальный парсер вызовов инструментов без native tool_use (и резервный перехватчик для native).
    Поддерживает чистый JSON, markdown ```json```, <tool_call> (в т.ч. незакрытый и Qwen name+json),
    Cline/Qwen-Coder XML (<write_file><path>...</path><content>...</content></write_file>),
    DeepSeek, Mistral [TOOL_CALLS], Llama <function=...>, Claude <invoke>, ReAct Action/Action Input,
    Python-вызовы write_file(...) и мягкую починку синтаксиса для слабых 2B+ GGUF-моделей."""
    raw_text = text or ""
    clean = strip_reasoning(raw_text)
    # Если модель открыла <think>, забыла закрыть </think>, но в конце явно написала инструмент:
    if not clean and any(tok in raw_text for tok in ("<tool_call>", "<function=", '"tool"', "<write_file>", "<edit_file>", "<read_file>", "<shell>")):
        for marker in ("<tool_call>", "<Seed:tool_call>", "<function=", "[TOOL_CALLS]", "<write_file>", "<edit_file>", "<read_file>", "<shell>"):
            pos = raw_text.find(marker)
            if pos != -1:
                clean = raw_text[pos:].strip()
                break

    allowed = {str(t).strip() for t in known_tools} if known_tools else None
    calls = []
    spans_to_strip = []

    def _accept_name(cname):
        if not cname or cname.lower() in ("think", "thinking", "reasoning", "code", "pre", "div", "span", "p", "html", "body"):
            return False
        if not allowed:
            return True
        if cname in allowed:
            return True
        from . import tools as tools_mod
        canon = tools_mod.TOOL_NAME_ALIASES.get(cname.lower())
        return bool(canon and canon in allowed)

    # 1. Явные XML / специальные теги (<tool_call>, DeepSeek, <function=...>, <invoke ...>)
    for m in _XML_TOOL_BLOCK_RE.finditer(clean):
        spans_to_strip.append(m.span())
        for it in _parse_inner_tool_block(m.group(1)):
            c = _coerce_call_item(it, len(calls))
            if c and _accept_name(c["function"]["name"]):
                calls.append(c)

    # Незакрытый <tool_call> в самом конце ответа (частый случай на 2B моделях!)
    if not calls and ("<tool_call>" in clean or "<Seed:tool_call>" in clean or "<|tool_call_start|>" in clean):
        for open_tok in ("<tool_call>", "<Seed:tool_call>", "<|tool_call_start|>"):
            opos = clean.rfind(open_tok)
            if opos != -1:
                tail_inner = clean[opos + len(open_tok):].strip()
                for it in _parse_inner_tool_block(tail_inner):
                    c = _coerce_call_item(it, len(calls))
                    if c and _accept_name(c["function"]["name"]):
                        calls.append(c)
                if calls:
                    spans_to_strip.append((opos, len(clean)))
                    break

    for m in _DEEPSEEK_TOOL_RE.finditer(clean):
        spans_to_strip.append(m.span())
        tname = m.group(1).strip()
        targs = _repair_json_candidate(m.group(2)) or {}
        c = _coerce_call_item({"name": tname, "arguments": targs}, len(calls))
        if c and _accept_name(c["function"]["name"]):
            calls.append(c)

    for m in _FUNC_TAG_RE.finditer(clean):
        spans_to_strip.append(m.span())
        tname = (m.group(1) or m.group(3) or "").strip()
        raw_arg = (m.group(2) if m.group(1) else m.group(4)) or "{}"
        targs = _repair_json_candidate(raw_arg.strip()) or _balanced_object(raw_arg) or {}
        c = _coerce_call_item({"name": tname, "arguments": targs}, len(calls))
        if c and _accept_name(c["function"]["name"]):
            calls.append(c)

    for m in _INVOKE_TAG_RE.finditer(clean):
        spans_to_strip.append(m.span())
        tname = m.group(1).strip()
        params = {}
        for pm in _INVOKE_PARAM_RE.finditer(m.group(2)):
            pkey = pm.group(1).strip()
            pval = pm.group(2).strip()
            conv = _repair_json_candidate(pval)
            params[pkey] = conv if conv is not None and pval.startswith(("{", "[", "true", "false")) else pval
        c = _coerce_call_item({"name": tname, "arguments": params}, len(calls))
        if c and _accept_name(c["function"]["name"]):
            calls.append(c)

    # 1b. Прямой XML по имени инструмента (<write_file><path>a.py</path><content>...</content></write_file>)
    # Идеально для 2B моделей: не требует экранирования кавычек и переносов строк в коде!
    if not calls:
        for m in _DIRECT_XML_TOOL_RE.finditer(clean):
            tname = m.group(1).strip()
            if not _accept_name(tname):
                continue
            inner_xml = m.group(2)
            params = {}
            for pm in _DIRECT_XML_PARAM_RE.finditer(inner_xml):
                pkey = pm.group(1).strip()
                pval = pm.group(2)
                if pval.startswith("\n"):
                    pval = pval[1:]
                if pval.endswith("\n"):
                    pval = pval[:-1]
                if pkey in ("all", "done", "achieved", "background") and pval.strip().lower() in ("true", "false"):
                    params[pkey] = pval.strip().lower() == "true"
                elif pkey in ("offset", "limit", "index", "timeout", "count") and pval.strip().isdigit():
                    params[pkey] = int(pval.strip())
                else:
                    params[pkey] = pval
            if not params:
                # Может внутри <write_file>{"path": ...}</write_file> лежал JSON
                j_inner = _repair_json_candidate(inner_xml.strip()) or _balanced_object(inner_xml)
                if isinstance(j_inner, dict):
                    params = j_inner
            if params:
                c = _coerce_call_item({"name": tname, "arguments": params}, len(calls))
                if c and _accept_name(c["function"]["name"]):
                    spans_to_strip.append(m.span())
                    calls.append(c)

    if calls:
        note = clean
        for s, e in sorted(spans_to_strip, reverse=True):
            note = note[:s] + " " + note[e:]
        note = re.sub(r"```(?:xml|json|tool_call|tool|python)?\s*```", "", note).strip()
        return {"kind": "tools", "content": note, "calls": calls}

    # 2. Mistral [TOOL_CALLS] [...]
    if "[TOOL_CALLS]" in clean:
        pos = clean.find("[TOOL_CALLS]")
        after = clean[pos + len("[TOOL_CALLS]"):].strip()
        structs = _all_balanced_structures(after, limit=4, allow_arrays=True)
        for obj, _s, _e in structs:
            items = obj if isinstance(obj, list) else [obj]
            for it in items:
                c = _coerce_call_item(it, len(calls))
                if c and _accept_name(c["function"]["name"]):
                    calls.append(c)
        if calls:
            return {"kind": "tools", "content": clean[:pos].strip(), "calls": calls}

    # 3. ReAct формат: Action: <tool> / Action Input: {...} (работает и в native fallback!)
    rm = _REACT_RE.search(clean)
    if rm:
        tname = rm.group(1).strip()
        targs = _repair_json_candidate(rm.group(2)) or _balanced_object(rm.group(2)) or {}
        c = _coerce_call_item({"name": tname, "arguments": targs}, 0)
        if c and _accept_name(c["function"]["name"]):
            prefix = clean[:rm.start()].strip()
            prefix = re.sub(r"^\s*Thought\s*:\s*", "", prefix, flags=re.I).strip()
            return {"kind": "tools", "content": prefix, "calls": [c]}

    # 4. В native-режиме перехватываем JSON вызова известного инструмента В ЛЮБОМ МЕСТЕ ответа (даже после слов!)
    if strict_for_native:
        fenced_tc = re.search(r"```(?:tool_call|tool|json)\s*(\{.*?\}|\[.*?\])\s*```", clean, re.S)
        structs = _all_balanced_structures(fenced_tc.group(1) if fenced_tc else clean, limit=4, allow_arrays=True)
        used_spans = []
        for obj, s_p, e_p in structs:
            items = obj if isinstance(obj, list) else ([obj] if isinstance(obj, dict) else [])
            for it in items:
                if not isinstance(it, dict):
                    continue
                if not any(k in it for k in ("tool", "tools", "tool_calls", "function")) and not (
                    "name" in it and ("arguments" in it or "args" in it or "parameters" in it)
                ):
                    continue
                c = _coerce_call_item(it, len(calls))
                if c and _accept_name(c["function"]["name"]):
                    calls.append(c)
                    used_spans.append((fenced_tc.start(), fenced_tc.end()) if fenced_tc else (s_p, e_p))
        if calls:
            rem = clean
            for s, e in sorted(set(used_spans), reverse=True):
                rem = rem[:s] + " " + rem[e:]
            return {"kind": "tools", "content": rem.strip(), "calls": calls}
        return {"kind": "final", "content": clean, "calls": []}

    # 5. Fenced code blocks ```json / ```tool_call ИЛИ JSON-объекты/массивы прямо в тексте
    fenced_blocks = list(re.finditer(r"```(?:json|tool_call|tool)?\s*(\{.*?\}|\[.*?\])\s*```", clean, re.S))
    structs = []
    if fenced_blocks:
        for fm in fenced_blocks:
            obj = _repair_json_candidate(fm.group(1))
            if obj is None:
                sub = _all_balanced_structures(fm.group(1), limit=4, allow_arrays=True)
                for sobj, _, _ in sub:
                    structs.append((sobj, fm.start(), fm.end()))
            else:
                structs.append((obj, fm.start(), fm.end()))
    if not structs:
        structs = _all_balanced_structures(clean, limit=6, allow_arrays=True)

    if not structs:
        # 6. Резервный разбор Python-вызовов вида `write_file(path="a.py", content="...")` или `read_file("a.py")`
        for pm in _PY_CALL_LINE_RE.finditer(clean):
            fn_name = pm.group(1).strip()
            if not _accept_name(fn_name):
                continue
            py_c = _try_parse_py_call(fn_name, pm.group(2), len(calls))
            if py_c and _accept_name(py_c["function"]["name"]):
                calls.append(py_c)
                spans_to_strip.append(pm.span())
        if calls:
            rem = clean
            for s, e in sorted(spans_to_strip, reverse=True):
                rem = rem[:s] + " " + rem[e:]
            return {"kind": "tools", "content": rem.strip(), "calls": calls}
        return {"kind": "final", "content": clean, "calls": []}

    notes = []
    used_spans = []
    for blob, s_pos, e_pos in structs:
        if isinstance(blob, list):
            for it in blob:
                c = _coerce_call_item(it, len(calls))
                if c and _accept_name(c["function"]["name"]):
                    calls.append(c)
                    used_spans.append((s_pos, e_pos))
            continue
        if not isinstance(blob, dict):
            continue
        # Финальный ответ {"final": "..."}
        if ("final" in blob or "final_answer" in blob) and not any(k in blob for k in ("tool", "tools", "calls", "tool_calls")):
            fin_val = blob.get("final") if "final" in blob else blob.get("final_answer")
            return {"kind": "final", "content": str(fin_val if fin_val is not None else clean), "calls": []}
        if "content" in blob and not any(k in blob for k in ("tool", "tools", "calls", "tool_calls", "name", "function", "action")):
            return {"kind": "final", "content": str(blob.get("content") or clean), "calls": []}

        raw_calls = blob.get("tools") or blob.get("calls") or blob.get("tool_calls") or []
        if isinstance(raw_calls, dict):
            raw_calls = [raw_calls]
        single = _coerce_call_item(blob, len(calls))
        candidates = ([single] if single else []) + [
            _coerce_call_item(it, len(calls) + idx + 1) for idx, it in enumerate(raw_calls)
        ]
        matched_here = False
        for c in candidates:
            if c and _accept_name(c["function"]["name"]):
                calls.append(c)
                matched_here = True
        if matched_here:
            used_spans.append((s_pos, e_pos))
            if blob.get("note"):
                notes.append(str(blob["note"]).strip())

    if not calls:
        first_blob = structs[0][0]
        if isinstance(first_blob, dict):
            fallback = first_blob.get("note") or first_blob.get("answer") or first_blob.get("response") or clean
            return {"kind": "final", "content": str(fallback), "calls": []}
        return {"kind": "final", "content": clean, "calls": []}

    if notes:
        note_text = " ".join(notes)
    else:
        rem = clean
        for s, e in sorted(set(used_spans), reverse=True):
            rem = rem[:s] + " " + rem[e:]
        note_text = rem.strip()
    return {"kind": "tools", "content": note_text, "calls": calls}
