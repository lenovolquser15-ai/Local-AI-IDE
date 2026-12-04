"""Tests for marathon upgrades: HTTP security headers, body cap, LLM retry, session search, file grep/check, diagnostics."""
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
from harness import files as files_mod
from harness import llm as llm_mod
from harness import server, session as session_mod


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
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

    cfg = config_mod.load()
    cfg["workspace"] = str(work_dir)
    cfg["workspace_enabled"] = True
    config_mod.save(cfg)
    return {"root": tmp_path, "work": work_dir, "cfg": cfg}


def test_llm_transient_retry_recovers_on_503_and_stops_on_400(monkeypatch):
    monkeypatch.setattr(llm_mod.time, "sleep", lambda _s: None)
    client = llm_mod.LLM({"provider": "lmstudio", "providers": {"lmstudio": {"base_url": "http://127.0.0.1:1234/v1"}}, "model": "test"})

    attempts = {"n": 0}

    def fake_post(body, stream):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise llm_mod.LLMError("HTTP 503: Service Unavailable")
        return {"role": "assistant", "content": "recovered", "tool_calls": []}

    monkeypatch.setattr(client, "_post", fake_post)
    out = client.complete([{"role": "user", "content": "hi"}])
    assert out["content"] == "recovered"
    assert attempts["n"] == 3

    # Non-transient 400 fails immediately without retrying
    attempts2 = {"n": 0}

    def fake_400(body, stream):
        attempts2["n"] += 1
        raise llm_mod.LLMError("HTTP 400: invalid request")

    monkeypatch.setattr(client, "_post", fake_400)
    with pytest.raises(llm_mod.LLMError):
        client.complete([{"role": "user", "content": "hi"}])
    assert attempts2["n"] == 1


def test_session_search_file_grep_check_diagnostics_and_headers(isolated_env):
    work = isolated_env["work"]
    (work / "hello.py").write_text("def greet(name):\n    return f'Hello {name}'\n", encoding="utf-8")
    (work / "bad.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
    (work / "data.json").write_text('{"ok": true, "token_key": "needle_123"}', encoding="utf-8")
    (work / "binary.bin").write_bytes(b"\x00\x01\x02needle_123\x00")

    sid1 = session_mod.create(title="Разбор нейросети", workspace=str(work))
    session_mod.message(sid1, "user", "Как ускорить инференс на Vulkan?")
    session_mod.message(sid1, "assistant", "Используй flash_attention и квантизацию KV-кэша Q8_0.")

    sid2 = session_mod.create(title="Обычный чат", workspace=str(work))
    session_mod.message(sid2, "user", "Привет мир")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{port}"

        # 1. Security headers + /api/diagnostics
        diag_resp = requests.get(f"{base}/api/diagnostics", timeout=5)
        assert diag_resp.status_code == 200
        assert diag_resp.headers.get("X-Content-Type-Options") == "nosniff"
        assert diag_resp.headers.get("Referrer-Policy") == "no-referrer"
        diag = diag_resp.json()
        assert diag["ok"] is True and diag["sessions_count"] >= 2

        # 2. Full-text session search + JSON export
        s_res = requests.get(f"{base}/api/sessions/search", params={"q": "flash_attention"}, timeout=5).json()
        assert s_res["ok"] is True and s_res["count"] == 1
        assert s_res["results"][0]["id"] == sid1
        assert "flash_attention" in s_res["results"][0]["snippet"]

        exp_json = requests.get(f"{base}/api/session/export", params={"session": sid1, "format": "json"}, timeout=5)
        assert exp_json.status_code == 200
        assert "application/json" in exp_json.headers.get("Content-Type", "")
        assert exp_json.json()["meta"]["id"] == sid1
        assert len(exp_json.json()["messages"]) == 2

        # 3. Full-text project grep (skips binary files)
        g_res = requests.get(f"{base}/api/files/grep", params={"q": "needle_123"}, timeout=5).json()
        assert g_res["ok"] is True
        paths = [m["path"] for m in g_res["matches"]]
        assert "data.json" in paths
        assert "binary.bin" not in paths

        # 4. Syntax quick-check for Python & JSON
        c_ok = requests.post(f"{base}/api/files/check", json={"path": "hello.py"}, timeout=5).json()
        assert c_ok["ok"] is True and c_ok["valid"] is True and c_ok["lang"] == "python"

        c_bad = requests.post(f"{base}/api/files/check", json={"path": "bad.py"}, timeout=5).json()
        assert c_bad["ok"] is True and c_bad["valid"] is False and c_bad["line"] == 1

        c_buf = requests.post(f"{base}/api/files/check", json={"path": "data.json", "content": '{"bad": }'}, timeout=5).json()
        assert c_buf["ok"] is True and c_buf["valid"] is False and c_buf["lang"] == "json"

        # 5. Content-Length guard rejects oversized POST with 413
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.putrequest("POST", "/api/files/check")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(server._MAX_POST_BYTES + 100))
        conn.endheaders()
        big_resp = conn.getresponse()
        assert big_resp.status == 413
        conn.close()
    finally:
        srv.shutdown()
        srv.server_close()
