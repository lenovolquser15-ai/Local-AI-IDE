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

from harness import config as config_mod
from harness import netio, plugins, server, tools, virustotal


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

    def fake_request(method, url, headers=None, body=None, timeout=30.0, max_bytes=1024):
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


def test_freellmapi_builtin_proxy_and_server_router(isolated_freellmapi_env, monkeypatch):
    cfg = isolated_freellmapi_env["cfg"]
    mod = isolated_freellmapi_env["mod"]
    plugins.call("freellmapi_keys", cfg, {"action": "add", "provider": "groq", "api_key": "gsk_proxy_test_key"})

    def fake_request(method, url, headers=None, body=None, timeout=30.0, max_bytes=1024):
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
