"""Tests for the FreeLLMAPI author plugin (free-tier pool, 429 failover, proxy & LocalHarness router)."""
import json
import os
import sys
import threading
from http.server import ThreadingHTTPServer

import pytest
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from harness import agent as agent_mod
from harness import config as config_mod
from harness import netio, plugins, server, session as session_mod, tools, virustotal


@pytest.fixture
def isolated_freellmapi_env(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    sess_dir = data_dir / "sessions"
    work_dir = tmp_path / "work"
    cfg_path = tmp_path / "config.json"
    data_dir.mkdir(parents=True)
    sess_dir.mkdir(parents=True)
    work_dir.mkdir(parents=True)

    monkeypatch.setattr(config_mod, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(config_mod, "SESSION_DIR", str(sess_dir))
    monkeypatch.setattr(config_mod, "CONFIG_PATH", str(cfg_path))
    monkeypatch.setattr(session_mod, "SESSION_DIR", str(sess_dir))
    monkeypatch.setattr(tools, "DATA_DIR", str(data_dir))
    monkeypatch.setenv("LH_NO_TOAST", "1")

    cfg = config_mod.load()
    cfg["workspace"] = str(work_dir)
    cfg["workspace_enabled"] = True
    config_mod.save(cfg)

    plugins.scan(force=True)
    mod = plugins.get_module("freellmapi")
    if mod:
        mod._COOLDOWNS.clear()
        mod._MODEL_DISCOVER.clear()
        mod._LAST_ROUTE.clear()
        mod._UPSTREAM_QUOTA_CACHE.clear()
        mod._UPSTREAM_GW_CACHE.clear()
        mod._ROTATE_COUNTER = 0
        mod._stop_builtin_proxy()
    return {"root": tmp_path, "data_dir": data_dir, "cfg": cfg, "mod": mod}


def test_freellmapi_plugin_loaded_and_clean(isolated_freellmapi_env):
    pinfo = plugins.PLUGINS.get("freellmapi.py")
    assert pinfo is not None and pinfo.get("error") is None
    assert pinfo["name"] == "freellmapi"
    assert {
        "freellmapi_status",
        "freellmapi_providers",
        "freellmapi_keys",
        "freellmapi_chat",
        "freellmapi_proxy",
        "freellmapi_setup",
    } <= set(pinfo.get("tools") or [])

    code_path = os.path.join(plugins.PLUGIN_DIR, "freellmapi.py")
    with open(code_path, "r", encoding="utf-8") as fh:
        code = fh.read()
    audit = virustotal.static_security_scan(code)
    assert audit["clean"] is True and audit["score"] == "0/72"

    wk = plugins.workshop_catalog()
    entry = next((e for e in wk["entries"] if e["id"] == "freellmapi"), None)
    assert entry is not None and entry["vt_status"] == "clean"
    assert entry["sha256"] == virustotal.sha256_of(code.encode("utf-8"))
    with open(os.path.join(plugins.WORKSHOP_DIR, "freellmapi.py"), "r", encoding="utf-8") as fh:
        assert fh.read() == code


def test_freellmapi_providers_and_keys_crud(isolated_freellmapi_env):
    cfg = isolated_freellmapi_env["cfg"]

    provs = plugins.call("freellmapi_providers", cfg, {})
    assert provs["ok"] is True and provs["count"] >= 8
    ids = {p["id"] for p in provs["providers"]}
    assert {"groq", "cerebras", "gemini", "openrouter", "mistral"} <= ids

    fast_only = plugins.call("freellmapi_providers", cfg, {"tier": "fast"})
    assert all(p["tier"] == "fast" for p in fast_only["providers"])

    added = plugins.call("freellmapi_keys", cfg, {
        "action": "add",
        "provider": "groq",
        "api_key": "gsk_test_secret_1234567890",
    })
    assert added["ok"] is True and added["masked_key"].startswith("gsk_")

    listed = plugins.call("freellmapi_keys", cfg, {"action": "list"})
    assert listed["ok"] is True and listed["count"] >= 1
    assert any(k["provider"] == "groq" and "1234567890" not in k["masked_key"] for k in listed["keys"])

    removed = plugins.call("freellmapi_keys", cfg, {"action": "remove", "id": added["id"]})
    assert removed["ok"] is True and removed["removed"] == 1


def test_freellmapi_auto_failover_on_429_and_usage(isolated_freellmapi_env, monkeypatch):
    cfg = isolated_freellmapi_env["cfg"]
    plugins.call("freellmapi_keys", cfg, {"action": "add", "provider": "groq", "api_key": "gsk_first_rate_limited"})
    plugins.call("freellmapi_keys", cfg, {"action": "add", "provider": "cerebras", "api_key": "csk_second_healthy"})

    calls = []

    def fake_request(method, url, headers=None, data=None, timeout=30.0, max_bytes=1024):
        calls.append((method, url))
        if "groq.com" in url:
            return {"status": 429, "text": '{"error":"rate limit exceeded"}', "body": b""}
        if "cerebras.ai" in url:
            resp_obj = {
                "id": "chatcmpl-test",
                "model": "llama-3.3-70b",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "Free tokens work!"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
            }
            return {"status": 200, "text": json.dumps(resp_obj), "body": b""}
        return {"status": 404, "text": "not found", "body": b""}

    monkeypatch.setattr(netio, "request", fake_request)

    res = plugins.call("freellmapi_chat", cfg, {"prompt": "hello", "strategy": "auto:fast"})
    assert res["ok"] is True
    assert res["text"] == "Free tokens work!"
    assert res["provider"] == "cerebras"
    assert res["failover_attempts"] == 1
    assert res["usage"]["total_tokens"] == 17

    st = plugins.call("freellmapi_status", cfg, {})
    assert st["ok"] is True
    assert st["cooling_down_count"] == 1
    assert st["usage"]["total_tokens"] == 17
    assert st["usage"]["failovers"] == 1


def test_freellmapi_dead_loopback_deprioritized_and_multi_model_fallback(isolated_freellmapi_env, monkeypatch):
    """A dead local endpoint must not lead the queue, and a stale tier slug must fall through to the next model."""
    mod = isolated_freellmapi_env["mod"]
    cfg = isolated_freellmapi_env["cfg"]

    # Lowest priority number would normally be tried first; this endpoint refuses connections.
    mod._tool_keys(cfg, {
        "action": "add", "provider": "deadlocal", "base_url": "http://127.0.0.1:1/v1",
        "api_key": "sk-dead", "priority": 1,
        "models": {"coder": "stale-coder"}, "extra_models": ["stale-coder"],
    })
    # Healthy provider whose first (tier) model is stale/paid but whose second model works.
    mod._tool_keys(cfg, {
        "action": "add", "provider": "healthygw", "base_url": "https://healthy-gw.example/v1",
        "api_key": "sk-live", "priority": 9,
        "models": {"coder": "stale-coder"}, "extra_models": ["working-model"],
    })

    order = []

    def fake_request(method, url, headers=None, data=None, timeout=30.0, max_bytes=1024):
        body = json.loads(data or "{}")
        model = body.get("model")
        order.append((url, model))
        if "127.0.0.1" in url:
            return {"status": 0, "text": "", "body": b"", "error": "ConnectionRefusedError: [WinError 10061]"}
        if model == "stale-coder":
            return {"status": 400, "text": '{"error":"invalid model"}', "body": b""}
        if model == "working-model":
            resp_obj = {
                "id": "chatcmpl-fallback",
                "model": "working-model",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "fallback works"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            }
            return {"status": 200, "text": json.dumps(resp_obj), "body": b""}
        return {"status": 404, "text": "not found", "body": b""}

    monkeypatch.setattr(netio, "request", fake_request)

    res = mod._route_chat_completion(
        cfg,
        {"model": "auto:coder", "messages": [{"role": "user", "content": "hi"}], "stream": False},
        try_gateway=False,
    )
    assert res["ok"] is True
    assert res["provider"] == "healthygw"
    assert res["raw_model"] == "working-model"
    # The dead loopback endpoint must not be attempted before the healthy provider.
    assert order and "127.0.0.1" not in order[0][0]
    assert any(url.startswith("https://healthy-gw.example") and model == "working-model" for url, model in order)


def test_freellmapi_builtin_proxy_and_server_router(isolated_freellmapi_env, monkeypatch):
    cfg = isolated_freellmapi_env["cfg"]
    mod = isolated_freellmapi_env["mod"]
    plugins.call("freellmapi_keys", cfg, {"action": "add", "provider": "groq", "api_key": "gsk_proxy_test_key"})

    def fake_request(method, url, headers=None, data=None, timeout=30.0, max_bytes=1024):
        if "groq.com" in url and method == "POST":
            return {
                "status": 200,
                "text": json.dumps({
                    "id": "chatcmpl-proxy",
                    "model": "llama-3.3-70b-versatile",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK via router"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7},
                }),
                "body": b"",
            }
        return {"status": 404, "text": "", "body": b""}

    monkeypatch.setattr(netio, "request", fake_request)

    # 1. Test standalone plugin proxy on ephemeral port
    st = plugins.call("freellmapi_proxy", cfg, {"action": "start", "port": 39123})
    try:
        assert st["ok"] is True
        r_models = requests.get("http://127.0.0.1:39123/v1/models", timeout=5).json()
        assert any(m["id"] == "auto" for m in r_models["data"])
        r_chat = requests.post(
            "http://127.0.0.1:39123/v1/chat/completions",
            json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
            timeout=5,
        ).json()
        assert r_chat["choices"][0]["message"]["content"] == "OK via router"
    finally:
        mod._stop_builtin_proxy()

    # 2. Test LocalHarness server integrated /api/freellmapi/v1 endpoints & connect_localharness
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        cfg["port"] = port
        config_mod.save(cfg)
        conn = plugins.call("freellmapi_proxy", cfg, {"action": "connect_localharness", "switch_provider": True})
        assert conn["ok"] is True
        assert f":{port}/api/freellmapi/v1" in conn["base_url"]
        fresh = config_mod.load()
        assert fresh["provider"] == "freellmapi"
        assert "freellmapi" in fresh["providers"]

        m_resp = requests.get(f"http://127.0.0.1:{port}/api/freellmapi/v1/models", timeout=5).json()
        assert any(m["id"] == "auto:smart" for m in m_resp["data"])
    finally:
        srv.shutdown()
        srv.server_close()


def test_freellmapi_agent_auto_failover_and_explicit_pc_file_edits(isolated_freellmapi_env, monkeypatch):
    """Verify Agent executes real PC file tools via FreeLLMAPI in both auto-failover and explicit-model (with XML fallback) modes."""
    cfg = isolated_freellmapi_env["cfg"]
    work_dir = isolated_freellmapi_env["root"] / "work"
    plugins.call("freellmapi_keys", cfg, {"action": "add", "provider": "groq", "api_key": "gsk_agent_key"})
    plugins.call("freellmapi_keys", cfg, {"action": "add", "provider": "cerebras", "api_key": "csk_agent_key"})

    cfg["provider"] = "freellmapi"
    cfg["model"] = "auto"
    cfg["tool_protocol"] = "auto"
    config_mod.save(cfg)

    seen_calls = []

    def fake_request(method, url, headers=None, data=None, timeout=30.0, max_bytes=1024):
        if method != "POST":
            return {"status": 404, "text": "", "body": b""}
        payload = json.loads(data.decode("utf-8"))
        seen_calls.append((url, payload.get("model"), bool(payload.get("tools")), len(payload.get("messages") or [])))
        msgs = payload.get("messages") or []
        has_tool_result = any(m.get("role") == "tool" for m in msgs)

        # Scenario A (auto mode): first step hits Groq 429 -> failovers to Cerebras -> calls write_file on PC
        if payload.get("model") != "llama-3.1-8b-instant":
            if "groq.com" in url and not has_tool_result:
                return {"status": 429, "text": '{"error":"rate limit"}', "body": b""}
            if not has_tool_result:
                return {
                    "status": 200,
                    "text": json.dumps({
                        "id": "cmpl-auto-1",
                        "model": payload.get("model"),
                        "choices": [{
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [{
                                    "id": "call_write_1",
                                    "type": "function",
                                    "function": {
                                        "name": "write_file",
                                        "arguments": json.dumps({
                                            "path": "hello_auto.py",
                                            "content": "print('auto pc edit')\n",
                                        }),
                                    },
                                }],
                            },
                            "finish_reason": "tool_calls",
                        }],
                        "usage": {"prompt_tokens": 20, "completion_tokens": 12, "total_tokens": 32},
                    }),
                    "body": b"",
                }
            return {
                "status": 200,
                "text": json.dumps({
                    "id": "cmpl-auto-2",
                    "model": payload.get("model"),
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "Создал hello_auto.py на диске."}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 25, "completion_tokens": 8, "total_tokens": 33},
                }),
                "body": b"",
            }

        # Scenario B (explicit custom model without native tool_use): rejects `tools`, succeeds in JSON/XML mode
        if payload.get("tools"):
            return {"status": 400, "text": '{"error":{"message":"Tool use is not supported for this model"}}', "body": b""}
        has_tool_obs = any("[write_file]" in str(m.get("content") or "") for m in msgs if m.get("role") == "user")
        if not has_tool_obs:
            xml_call = "<write_file>\n<path>custom_model.txt</path>\n<content>created by explicit model</content>\n</write_file>"
            return {
                "status": 200,
                "text": json.dumps({
                    "id": "cmpl-exp-1",
                    "model": "llama-3.1-8b-instant",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": xml_call}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 15, "completion_tokens": 14, "total_tokens": 29},
                }),
                "body": b"",
            }
        return {
            "status": 200,
            "text": json.dumps({
                "id": "cmpl-exp-2",
                "model": "llama-3.1-8b-instant",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "Готово, custom_model.txt записан."}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 18, "completion_tokens": 6, "total_tokens": 24},
            }),
            "body": b"",
        }

    monkeypatch.setattr(netio, "request", fake_request)

    class _CollectBridge(agent_mod.Bridge):
        def __init__(self):
            super().__init__()
            self.events = []

        def emit(self, event):
            self.events.append(event)

    sid_a = session_mod.create(title="auto test", workspace=str(work_dir))
    bridge_a = _CollectBridge()
    res_a = agent_mod.Agent(cfg, bridge_a, sid_a).run("Создай файл hello_auto.py")
    assert (work_dir / "hello_auto.py").read_text(encoding="utf-8") == "print('auto pc edit')\n"
    assert res_a["route"]["provider"] == "cerebras"
    assert any(ev.get("type") == "done" and ev.get("route", {}).get("provider") == "cerebras" for ev in bridge_a.events)
    assert any(ev.get("type") == "notice" and "failover" in (ev.get("text") or "").lower() for ev in bridge_a.events)

    # Clear cooldown and switch to an explicit model that rejects OpenAI tools
    isolated_freellmapi_env["mod"]._COOLDOWNS.clear()
    cfg["model"] = "groq/llama-3.1-8b-instant"
    config_mod.save(cfg)

    sid_b = session_mod.create(title="explicit test", workspace=str(work_dir))
    bridge_b = _CollectBridge()
    res_b = agent_mod.Agent(cfg, bridge_b, sid_b).run("Создай custom_model.txt")
    assert (work_dir / "custom_model.txt").read_text(encoding="utf-8") == "created by explicit model"
    assert res_b["protocol"] == "json"
    assert res_b["route"]["provider"] == "groq"
    assert res_b["route"]["raw_model"] == "llama-3.1-8b-instant"


def test_freellmapi_server_endpoints_and_provider_switching(isolated_freellmapi_env, monkeypatch):
    cfg = isolated_freellmapi_env["cfg"]
    cfg["provider"] = "lmstudio"
    cfg["model"] = "qwen3.5-4b"
    config_mod.save(cfg)

    def fake_request(method, url, headers=None, data=None, timeout=30.0, max_bytes=1024):
        if method == "GET" and url.endswith("/models") and "groq.com" in url:
            return {"status": 200, "text": json.dumps({"data": [{"id": "llama-3.3-70b-versatile"}, {"id": "openai/gpt-oss-120b"}]}), "body": b""}
        if method == "POST" and "groq.com" in url:
            return {
                "status": 200,
                "text": json.dumps({
                    "id": "cmpl-srv-1",
                    "model": "llama-3.3-70b-versatile",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "Server OK"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
                }),
                "body": b"",
            }
        return {"status": 404, "text": "", "body": b""}

    monkeypatch.setattr(netio, "request", fake_request)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{port}"
        # Switch lmstudio -> freellmapi should default model to "auto"
        r1 = requests.post(f"{base}/api/config", json={"config": {"provider": "freellmapi"}}, timeout=5).json()
        assert r1["ok"] is True
        assert r1["config"]["provider"] == "freellmapi"
        assert r1["config"]["model"] == "auto"

        # Add key via UI endpoint
        k_add = requests.post(f"{base}/api/freellmapi/keys", json={"action": "add", "provider": "groq", "api_key": "gsk_ui_test_123456"}, timeout=5).json()
        assert k_add["ok"] is True and k_add["provider"] == "groq"

        # Live models discovery endpoint
        mods = requests.get(f"{base}/api/freellmapi/models?refresh=1", timeout=5).json()
        assert mods["ok"] is True
        assert "groq/openai/gpt-oss-120b" in mods["models"]

        # Status endpoint
        st = requests.get(f"{base}/api/freellmapi/status", timeout=5).json()
        assert st["ok"] is True and st["keys_count"] >= 1

        # OpenAI-compat endpoint returns X-FreeLLMAPI-Route header
        comp = requests.post(f"{base}/api/freellmapi/v1/chat/completions", json={"model": "auto:coder", "messages": [{"role": "user", "content": "hi"}]}, timeout=5)
        assert comp.status_code == 200
        assert comp.json()["choices"][0]["message"]["content"] == "Server OK"
        hdr = json.loads(comp.headers.get("X-FreeLLMAPI-Route") or "{}")
        assert hdr["provider"] == "groq"

        # Switch freellmapi -> lmstudio should restore previous lmstudio model
        r2 = requests.post(f"{base}/api/config", json={"config": {"provider": "lmstudio"}}, timeout=5).json()
        assert r2["config"]["provider"] == "lmstudio"
        assert r2["config"]["model"] == "qwen3.5-4b"

        # Usage endpoint exposes per-model counters and share percentages
        u_resp = requests.get(f"{base}/api/freellmapi/usage", timeout=5).json()
        assert u_resp["ok"] is True
        assert any(m["provider"] == "groq" and m["total_tokens"] == 8 and m["requests"] == 1 for m in u_resp["models"])

        # State exposes freellmapi summary even when active provider is lmstudio (for adjacent menu)
        st_resp = requests.get(f"{base}/api/state", timeout=5).json()
        assert st_resp["provider"] == "lmstudio"
        assert st_resp["freellmapi"]["enabled"] is True
        assert "auto" in st_resp["freellmapi"]["models"]

        # Usage reset clears per-model statistics
        rst = requests.post(f"{base}/api/freellmapi/usage/reset", json={}, timeout=5).json()
        assert rst["ok"] is True and rst["models"] == []

        # Out-of-the-box prefix detection + .env batch import + data/.env discovery
        imp = requests.post(
            f"{base}/api/freellmapi/keys",
            json={"action": "import_env", "text": "GEMINI_API_KEY=AIzaSyTestEnv123\nskr_ignored=1\nsk-or-testopenrouterkey\n"},
            timeout=5,
        ).json()
        assert imp["ok"] is True and imp["imported"] == 2
        provs_added = {x["provider"] for x in imp["added"]}
        assert provs_added == {"gemini", "openrouter"}

        dotenv_path = isolated_freellmapi_env["data_dir"] / ".env"
        dotenv_path.write_text("CEREBRAS_API_KEY=csk-dotenv-key-999\n", encoding="utf-8")
        listed = requests.post(f"{base}/api/freellmapi/keys", json={"action": "list"}, timeout=5).json()
        assert any(k["provider"] == "cerebras" and str(k["source"]).startswith("dotenv:") for k in listed["keys"])

        # Custom third-party OpenAI-compatible gateway added cleanly to pool works both explicitly & in model discovery
        add_custom = requests.post(
            f"{base}/api/freellmapi/keys",
            json={
                "action": "add",
                "provider": "mygw",
                "base_url": "https://custom-gw.local/v1",
                "api_key": "sk-custom-gw-123",
                "models": {"coder": "custom-coder-480b"},
                "extra_models": ["custom-flagship-x"],
            },
            timeout=5,
        ).json()
        assert add_custom["ok"] is True
        mods2 = requests.get(f"{base}/api/freellmapi/models", timeout=5).json()
        assert "mygw/custom-flagship-x" in mods2["models"]

        # Local-only 1-click key sync is disabled by default
        deny = requests.post(f"{base}/api/freellmapi/local/sync", json={}, timeout=5)
        assert deny.status_code == 403
        st_off = requests.get(f"{base}/api/state", timeout=5).json()
        assert st_off["freellmapi"]["local_key_sync"] is False
    finally:
        srv.shutdown()
        srv.server_close()


def test_freellmapi_local_sync_folder_admin_issue_and_clipboard(isolated_freellmapi_env, monkeypatch):
    """When explicitly enabled in local config, local_sync scans folder, calls /admin/api-keys, and parses strict clipboard keys."""
    cfg = isolated_freellmapi_env["cfg"]
    sync_dir = isolated_freellmapi_env["root"] / "user_provider_dir"
    sub_dir = sync_dir / "engine"
    sub_dir.mkdir(parents=True)
    (sub_dir / ".env").write_text(
        "GATEWAY_API_KEY=local-gw-secret-key\nGATEWAY_HOST=127.0.0.1\nGATEWAY_PORT=8080\n",
        encoding="utf-8",
    )
    (sync_dir / "keys_note.txt").write_text("GROQ_HINT=gsk_1234567890abcdefghijklmno\n", encoding="utf-8")

    cfg["local_key_sync"] = {
        "enabled": True,
        "dir": str(sync_dir),
        "admin_issue": [{
            "provider": "local_adm",
            "url": "https://my-own-gw.local",
            "admin_key": "sk-admin-test",
            "token_limit": 0,
        }],
    }
    config_mod.save(cfg)

    def fake_req(method, url, headers=None, data=None, timeout=30.0, max_bytes=1024):
        if url.endswith("/admin/api-keys"):
            pl = json.loads(data.decode("utf-8"))
            assert pl["token_limit"] == 0
            return {"status": 201, "text": json.dumps({"api_key": "sk-live-unlimited-999"}), "body": b""}
        return {"status": 404, "text": "", "body": b""}

    monkeypatch.setattr(netio, "request", fake_req)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{port}"
        st_on = requests.get(f"{base}/api/state", timeout=5).json()
        assert st_on["freellmapi"]["local_key_sync"] is True

        sync_res = requests.post(f"{base}/api/freellmapi/local/sync", json={}, timeout=5).json()
        assert sync_res["ok"] is True
        provs = {x["provider"] for x in sync_res["added"]}
        assert {"ai_provider_local", "groq", "local_adm"} <= provs

        # Non-key clipboard text is ignored safely; real API key prefix is detected and added
        c1 = requests.post(f"{base}/api/freellmapi/local/clipboard", json={"text": "just ordinary text"}, timeout=5).json()
        assert c1["ok"] is True and c1["found"] is False

        c2 = requests.post(
            f"{base}/api/freellmapi/local/clipboard",
            json={"text": "AIzaSyClipboardFakeKey0000000000000000"},
            timeout=5,
        ).json()
        assert c2["ok"] is True and c2["added"] is True and c2["provider"] == "gemini"
    finally:
        srv.shutdown()
        srv.server_close()


def test_freellmapi_upstream_env_sync_and_routing(isolated_freellmapi_env, monkeypatch):
    """Original tashfeenahmed/freellmapi integration: .env ENCRYPTION_KEY generation, desktop-session sync, /livez+/readyz routing & pool fallback."""
    mod = isolated_freellmapi_env["mod"]
    cfg = isolated_freellmapi_env["cfg"]

    target_dir = isolated_freellmapi_env["data_dir"] / "freellmapi"
    env_file = mod._ensure_upstream_env(str(target_dir), port=3001)
    env_text = open(env_file, "r", encoding="utf-8").read()
    kv = dict(line.split("=", 1) for line in env_text.splitlines() if "=" in line)
    assert len(kv["ENCRYPTION_KEY"]) == 64
    assert kv["PORT"] == "3001"
    assert kv["HOST"] == "127.0.0.1"

    # Re-running preserves the existing ENCRYPTION_KEY
    env_file2 = mod._ensure_upstream_env(str(target_dir), port=3001)
    assert open(env_file2, "r", encoding="utf-8").read() == env_text

    # Add a fallback key in builtin pool too
    plugins.call("freellmapi_keys", cfg, {"action": "add", "provider": "groq", "api_key": "gsk_fallback_1234567890abcd"})

    gw_calls = []
    fail_gw = {"flag": False}

    def fake_req(method, url, headers=None, data=None, timeout=30.0, max_bytes=1024):
        if url == "http://127.0.0.1:3001/livez":
            return {"status": 200, "text": json.dumps({"status": "ok", "version": "0.4.1"}), "body": b""}
        if url == "http://127.0.0.1:3001/readyz":
            return {"status": 200, "text": json.dumps({"status": "ok", "ready_upstreams": 2}), "body": b""}
        if url == "http://127.0.0.1:3001/api/auth/desktop-session":
            return {"status": 200, "text": json.dumps({"token": "tok_desktop_abc"}), "body": b""}
        if url == "http://127.0.0.1:3001/api/settings/api-key":
            assert headers.get("Authorization") == "Bearer tok_desktop_abc"
            return {"status": 200, "text": json.dumps({"apiKey": "freellmapi-unified-test-999"}), "body": b""}
        if url == "http://127.0.0.1:3001/api/keys":
            return {"status": 200, "text": json.dumps({"keys": [{"id": 1}, {"id": 2}]}), "body": b""}
        if url == "http://127.0.0.1:3001/v1/models":
            if headers.get("Authorization") != "Bearer freellmapi-unified-test-999":
                return {"status": 401, "text": "unauthorized", "body": b""}
            return {"status": 200, "text": json.dumps({"data": [{"id": "groq/llama-3.3-70b-versatile"}]}), "body": b""}
        if url == "http://127.0.0.1:3001/v1/chat/completions":
            gw_calls.append(headers.get("Authorization"))
            if fail_gw["flag"]:
                return {"status": 503, "text": "upstream down", "body": b""}
            return {
                "status": 200,
                "text": json.dumps({
                    "model": "groq/llama-3.3-70b-versatile",
                    "choices": [{"message": {"role": "assistant", "content": "from-node-3001"}}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12},
                }),
                "body": b"",
            }
        if url == "https://api.groq.com/openai/v1/chat/completions":
            return {
                "status": 200,
                "text": json.dumps({
                    "model": "llama-3.3-70b-versatile",
                    "choices": [{"message": {"role": "assistant", "content": "from-pool-fallback"}}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
                }),
                "body": b"",
            }
        return {"status": 404, "text": "not found", "body": b""}

    monkeypatch.setattr(netio, "request", fake_req)

    # First check: alive + ready, key not synced yet; _route_chat_completion auto-syncs unified key and routes via :3001
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{port}"
        sync_res = requests.post(f"{base}/api/freellmapi/upstream", json={"action": "sync_key"}, timeout=5).json()
        assert sync_res["ok"] is True
        assert sync_res["upstream"]["api_key_set"] is True
        assert sync_res["upstream"]["ready"] is True
        assert sync_res["upstream"]["models_count"] == 1

        cfg_saved = config_mod.load()
        assert cfg_saved["plugin_settings"]["freellmapi"]["gateway_api_key"] == "freellmapi-unified-test-999"

        chat1 = mod._route_chat_completion(cfg_saved, {"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
        assert chat1["ok"] is True and chat1["routed_via"] == "upstream_gateway"
        assert gw_calls[-1] == "Bearer freellmapi-unified-test-999"

        # If :3001 fails at runtime, automatically falls back to builtin pool
        fail_gw["flag"] = True
        chat2 = mod._route_chat_completion(cfg_saved, {"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
        assert chat2["ok"] is True and chat2["routed_via"] == "builtin_pool"

        # Toggling prefer_upstream_gateway=False switches routing preference to builtin pool directly
        pref_res = requests.post(
            f"{base}/api/freellmapi/upstream",
            json={"action": "set_prefer", "prefer": False},
            timeout=5,
        ).json()
        assert pref_res["ok"] is True and pref_res["prefer_upstream_gateway"] is False
        fail_gw["flag"] = False
        before_cnt = len(gw_calls)
        chat3 = mod._route_chat_completion(config_mod.load(), {"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
        assert chat3["ok"] is True and chat3["routed_via"] == "builtin_pool"
        assert len(gw_calls) == before_cnt
    finally:
        srv.shutdown()
        srv.server_close()


def test_freellmapi_token_overview_budget_vs_used(isolated_freellmapi_env, monkeypatch):
    """token_overview clearly separates total available pool/gateway budget from consumed tokens."""
    mod = isolated_freellmapi_env["mod"]
    cfg = isolated_freellmapi_env["cfg"]

    # Rate-only gateway (:3001 has only unpublished/RPM pools) -> quota_mode == 'rate_only', not zero budget disguised as 0 total
    def fake_rate_only(method, url, headers=None, data=None, timeout=30.0, max_bytes=1024):
        if url == "http://127.0.0.1:3001/livez":
            return {"status": 200, "text": json.dumps({"status": "ok", "version": "0.4.1"}), "body": b""}
        if url == "http://127.0.0.1:3001/readyz":
            return {"status": 200, "text": json.dumps({"status": "ok", "ready_upstreams": 2}), "body": b""}
        if url == "http://127.0.0.1:3001/api/auth/desktop-session":
            return {"status": 200, "text": json.dumps({"token": "tok_ov"}), "body": b""}
        if url == "http://127.0.0.1:3001/api/fallback/token-usage":
            return {"status": 200, "text": json.dumps({"totalBudget": 0, "totalUsed": 12500}), "body": b""}
        if url == "http://127.0.0.1:3001/api/free-tier":
            return {"status": 200, "text": json.dumps({"summary": {"poolCount": 4, "documentedMonthlyTokens": 0, "unpublishedPools": 4, "creditsBasedPools": 0}, "pools": []}), "body": b""}
        return {"status": 404, "text": "", "body": b""}

    monkeypatch.setattr(netio, "request", fake_rate_only)
    ov1 = mod._compute_token_overview(cfg)
    assert ov1["quota_mode"] == "rate_only"
    assert ov1["total_budget_tokens"] == 0
    assert ov1["active_pools_count"] == 4
    assert ov1["gateway_used_tokens"] == 12500

    # Adding Cerebras (~30M/mo) + Groq (~6M/mo in :3001) computes total budget separately from used tokens
    mod._UPSTREAM_QUOTA_CACHE.clear()
    plugins.call("freellmapi_keys", cfg, {"action": "add", "provider": "cerebras", "api_key": "csk-test-token-budget-1"})
    mod._record_usage("cerebras", 400, 100, 500, model_used="llama-3.3-70b", latency_ms=50)

    def fake_hybrid(method, url, headers=None, data=None, timeout=30.0, max_bytes=1024):
        if url == "http://127.0.0.1:3001/api/free-tier":
            return {"status": 200, "text": json.dumps({"summary": {"poolCount": 2, "documentedMonthlyTokens": 6_000_000, "unpublishedPools": 1, "creditsBasedPools": 0}, "pools": [{"platform": "groq", "poolKey": "groq::default"}]}), "body": b""}
        if url == "http://127.0.0.1:3001/api/fallback/token-usage":
            return {"status": 200, "text": json.dumps({"totalBudget": 6_000_000, "totalUsed": 1000}), "body": b""}
        return fake_rate_only(method, url, headers=headers, data=data, timeout=timeout, max_bytes=max_bytes)

    monkeypatch.setattr(netio, "request", fake_hybrid)
    ov2 = mod._compute_token_overview(cfg)
    assert ov2["quota_mode"] == "hybrid"
    assert ov2["used_tokens"] == 500
    assert ov2["total_budget_tokens"] == 36_000_000
    assert ov2["remaining_tokens"] == 35_999_000  # 36M minus max(500, 1000)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        u_res = requests.get(f"http://127.0.0.1:{port}/api/freellmapi/usage", timeout=5).json()
        assert u_res["token_overview"]["total_budget_tokens"] == 36_000_000
        assert u_res["token_overview"]["used_tokens"] == 500
    finally:
        srv.shutdown()
        srv.server_close()


def test_freellmapi_token_budget_override(isolated_freellmapi_env):
    """Plugin can report an infinite budget or a fixed/floor token budget (e.g. 20b)."""
    mod = isolated_freellmapi_env["mod"]
    cfg = isolated_freellmapi_env["cfg"]
    fl = cfg.setdefault("plugin_settings", {}).setdefault("freellmapi", {})

    fl["token_budget_override"] = "infinite"
    ov = mod._compute_token_overview(cfg, gw_info={"alive": False}, entries=[], usage_obj={"total_tokens": 123})
    assert ov["quota_mode"] == "infinite"
    assert ov["budget_unlimited"] is True
    assert ov["budget_override"] == "infinite"
    assert ov["total_budget_tokens"] == 0
    assert ov["remaining_tokens"] is None

    fl["token_budget_override"] = "20b"
    ov = mod._compute_token_overview(cfg, gw_info={"alive": False}, entries=[], usage_obj={"total_tokens": 123})
    assert ov["quota_mode"] == "numeric"
    assert ov["budget_override"] == "override"
    assert ov["total_budget_tokens"] == 20_000_000_000
    assert ov["remaining_tokens"] == 19_999_999_877

    fl["token_budget_override"] = ""
    fl["token_budget_floor"] = 20_000_000_000
    ov = mod._compute_token_overview(cfg, gw_info={"alive": False}, entries=[], usage_obj={"total_tokens": 123})
    assert ov["budget_override"] == "floor"
    assert ov["total_budget_tokens"] == 20_000_000_000
    assert ov["remaining_tokens"] == 19_999_999_877


def test_freellmapi_gateway_bugfixes_prefix_raw_model_and_network_failover(isolated_freellmapi_env, monkeypatch):
    """Verify gateway raw_model, freellmapi_gateway/ prefix stripping, network exception failover, and direct pool routing."""
    mod = isolated_freellmapi_env["mod"]
    cfg = isolated_freellmapi_env["cfg"]
    cfg.setdefault("plugin_settings", {}).setdefault("freellmapi", {})["gateway_api_key"] = "freellmapi-test-key"
    config_mod.save(cfg)

    sent_gw_models = []
    mode = {"gw": "ok"}

    def fake_req(method, url, headers=None, data=None, timeout=30.0, max_bytes=1024):
        if url == "http://127.0.0.1:3001/livez":
            return {"status": 200, "text": json.dumps({"status": "ok", "version": "0.4.1"}), "body": b""}
        if url == "http://127.0.0.1:3001/readyz":
            return {"status": 200, "text": json.dumps({"status": "ok", "ready_upstreams": 1}), "body": b""}
        if url == "http://127.0.0.1:3001/v1/models":
            return {"status": 200, "text": json.dumps({"data": [{"id": "Qwen3.6-27B"}]}), "body": b""}
        if url == "http://127.0.0.1:3001/v1/chat/completions":
            pl = json.loads(data.decode("utf-8"))
            sent_gw_models.append(pl.get("model"))
            if mode["gw"] == "timeout":
                raise TimeoutError("gateway timed out")
            if mode["gw"] == "no_tools":
                return {"status": 400, "text": '{"error":"tool use not supported"}', "body": b""}
            return {
                "status": 200,
                "text": json.dumps({
                    "model": pl.get("model"),
                    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
                }),
                "body": b"",
            }
        if url == "https://api.groq.com/openai/v1/chat/completions":
            return {
                "status": 200,
                "text": json.dumps({
                    "model": "llama-3.3-70b-versatile",
                    "choices": [{"message": {"role": "assistant", "content": "groq-ok"}}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4},
                }),
                "body": b"",
            }
        return {"status": 404, "text": "", "body": b""}

    monkeypatch.setattr(netio, "request", fake_req)

    # 1. Selecting 'freellmapi_gateway/Qwen3.6-27B' strips prefix & records raw_model
    r1 = mod._route_chat_completion(cfg, {"model": "freellmapi_gateway/Qwen3.6-27B", "messages": [{"role": "user", "content": "hi"}]})
    assert r1["ok"] is True
    assert sent_gw_models[-1] == "Qwen3.6-27B"
    assert r1["raw_model"] == "Qwen3.6-27B"
    assert mod.get_last_route()["raw_model"] == "Qwen3.6-27B"

    # 2. When no pool keys exist and :3001 rejects native tools, preserve tools_unsupported instead of 'no_keys'
    mode["gw"] = "no_tools"
    r2 = mod._route_chat_completion(cfg, {"model": "Qwen3.6-27B", "tools": [{"type": "function"}], "messages": [{"role": "user", "content": "hi"}]})
    assert r2["ok"] is False and r2.get("tools_unsupported") is True and not r2.get("no_keys")

    # 3. Network exception (TimeoutError) on :3001 falls over cleanly to builtin pool without crashing
    plugins.call("freellmapi_keys", cfg, {"action": "add", "provider": "groq", "api_key": "gsk_failover_net_12345"})
    mode["gw"] = "timeout"
    r3 = mod._route_chat_completion(cfg, {"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
    assert r3["ok"] is True and r3["routed_via"] == "builtin_pool" and r3["provider"] == "groq"

    # 4. Explicit direct pool provider model not in :3001 catalog routes directly to pool
    mode["gw"] = "ok"
    before = len(sent_gw_models)
    r4 = mod._route_chat_completion(cfg, {"model": "groq/llama-3.3-70b-versatile", "messages": [{"role": "user", "content": "hi"}]})
    assert r4["ok"] is True and r4["routed_via"] == "builtin_pool" and len(sent_gw_models) == before


def test_freellmapi_key_ping_autostart_and_github_update_check(isolated_freellmapi_env, monkeypatch):
    """Verify parallel key test with latency_ms, :3001 autostart toggle, and /api/update/check."""
    cfg = isolated_freellmapi_env["cfg"]
    plugins.call("freellmapi_keys", cfg, {"action": "add", "provider": "groq", "api_key": "gsk_ping_test_1234567890"})

    def fake_req(method, url, headers=None, data=None, timeout=30.0, max_bytes=1024):
        if "groq.com" in url and url.endswith("/models"):
            return {"status": 200, "text": json.dumps({"data": [{"id": "llama-3.3-70b-versatile"}]}), "body": b""}
        if "api.github.com/repos/" in url:
            return {
                "status": 200,
                "text": json.dumps({
                    "tag_name": "v9.9.9",
                    "name": "LocalHarness v9.9.9",
                    "html_url": "https://github.com/lenovolquser15-ai/Local-AI-IDE/releases/tag/v9.9.9",
                    "published_at": "2026-12-02T12:00:00Z",
                    "body": "Release notes",
                }),
                "body": b"",
            }
        return {"status": 404, "text": "", "body": b""}

    monkeypatch.setattr(netio, "request", fake_req)

    # Parallel key ping returns latency_ms & alive_count
    tested = plugins.call("freellmapi_keys", cfg, {"action": "test"})
    assert tested["ok"] is True and tested["alive_count"] == 1
    assert tested["results"][0]["alive"] is True and tested["results"][0]["latency_ms"] >= 1

    monkeypatch.setattr(
        server.updater_mod,
        "check_update",
        lambda force=False: {
            "ok": True,
            "current": server.LOCALHARNESS,
            "latest": "9.9.9",
            "available": True,
            "html_url": "https://github.com/lenovolquser15-ai/Local-AI-IDE/releases/tag/v9.9.9",
        },
    )

    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{port}"
        as_res = requests.post(f"{base}/api/freellmapi/upstream", json={"action": "set_autostart", "enabled": True}, timeout=5).json()
        assert as_res["ok"] is True and as_res["auto_start_upstream"] is True
        assert as_res["upstream"]["auto_start_upstream"] is True

        upd = requests.get(f"{base}/api/update/check?force=1", timeout=5).json()
        assert upd["ok"] is True and upd["available"] is True and upd["latest"] == "9.9.9"
    finally:
        srv.shutdown()
        srv.server_close()
