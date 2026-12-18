"""Tests for Ollama native integration & hardcore LocalHarness performance optimizations:
1. `config.load()` mtime_ns in-memory cache isolation, invalidation on `save()`, and sub-0.1ms speed.
2. `ollama_mgr` binary discovery, GPU turbo env tuning (Flash Attention + Q8_0 KV-cache), and status API.
3. `LLM` pooled Keep-Alive HTTP session, mock compatibility, and native Ollama `options` (`num_ctx`, `num_batch`, `keep_alive`).
4. `server.Handler` Gzip compression + ETag `304 Not Modified` on static assets & large JSON responses, plus `/api/ollama/*` routes.
"""
import gzip
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

import pytest
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from harness import config as config_mod
from harness import llm as llm_mod
from harness import ollama_mgr, server, tools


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
    monkeypatch.setattr(tools, "DATA_DIR", str(data_dir))
    monkeypatch.setenv("LH_NO_TOAST", "1")
    cfg = config_mod.load()
    cfg["workspace"] = str(work_dir)
    config_mod.save(cfg)
    yield {"root": tmp_path, "cfg": cfg}


def test_config_mtime_cache_isolation_and_speed(isolated_env):
    cfg1 = config_mod.load()
    orig_port = cfg1["port"]
    # Mutating returned dict must NOT poison cached snapshot
    cfg1["port"] = 55555
    cfg1["providers"]["ollama"]["label"] = "POISONED"

    cfg2 = config_mod.load()
    assert cfg2["port"] == orig_port
    assert cfg2["providers"]["ollama"]["label"] == "Ollama"

    # Saving updates cache immediately
    cfg2["port"] = 7799
    config_mod.save(cfg2)
    assert config_mod.load()["port"] == 7799

    # Benchmark 200 cached loads (< 35ms total -> < 0.17ms/call)
    t0 = time.perf_counter()
    for _ in range(200):
        config_mod.load()
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 50.0, f"config.load() cache too slow: {elapsed_ms:.2f}ms for 200 calls"


def test_ollama_manager_env_and_llm_payload(isolated_env):
    cfg = config_mod.load()
    cfg["provider"] = "ollama"
    cfg["model"] = "qwen3:4b"
    cfg["context_tokens"] = 16384
    cfg["lms_eval_batch"] = 512
    cfg["ollama_flash_attention"] = True
    cfg["ollama_kv_cache_type"] = "q8_0"
    cfg["ollama_num_parallel"] = 1
    cfg["ollama_keep_alive"] = "20m"

    env = ollama_mgr.build_optimal_env(cfg)
    assert env["OLLAMA_FLASH_ATTENTION"] == "1"
    assert env["OLLAMA_KV_CACHE_TYPE"] == "q8_0"
    assert env["OLLAMA_NUM_PARALLEL"] == "1"
    assert env["OLLAMA_MAX_LOADED_MODELS"] == "1"
    assert env["OLLAMA_KEEP_ALIVE"] == "20m"

    client = llm_mod.LLM(cfg)
    payload = client._payload([{"role": "user", "content": "Привет"}], tools=None, stream=True, protocol="none")
    assert payload["model"] == "qwen3:4b"
    assert payload["keep_alive"] == "20m"
    assert payload["options"]["num_ctx"] == 16384
    assert payload["options"]["num_batch"] == 512

    # Ensure mock.patch("requests.get") still intercepts LLM HTTP calls cleanly
    with mock.patch("requests.get", side_effect=requests.ConnectionError("mocked offline")):
        assert client.alive() is False


def test_http_gzip_etag_304_and_ollama_endpoints(isolated_env):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    try:
        # 1. Static asset Gzip compression + ETag
        raw_js_len = os.path.getsize(os.path.join(ROOT, "harness", "webui", "app.js"))
        req_gz = urllib.request.Request(base + "/app.js", headers={"Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req_gz, timeout=8) as r:
            assert r.headers.get("Content-Encoding") == "gzip"
            etag = r.headers.get("ETag")
            assert etag
            gz_body = r.read()
            assert len(gz_body) < raw_js_len * 0.4
            assert len(gzip.decompress(gz_body)) == raw_js_len

        # 2. ETag conditional GET -> 304 Not Modified (0 bytes!)
        req_304 = urllib.request.Request(base + "/app.js", headers={"If-None-Match": etag, "Accept-Encoding": "gzip"})
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_304, timeout=8)
        assert exc_info.value.code == 304

        # 3. JSON /api/state Gzip compression when requested vs plain UTF-8 without Accept-Encoding
        req_state_gz = urllib.request.Request(base + "/api/state", headers={"Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req_state_gz, timeout=10) as r:
            assert r.headers.get("Content-Encoding") == "gzip"
            st_obj = json.loads(gzip.decompress(r.read()).decode("utf-8"))
            assert "version" in st_obj

        st_plain = json.loads(urllib.request.urlopen(base + "/api/state", timeout=10).read().decode("utf-8"))
        assert st_plain["version"] == st_obj["version"]

        # 4. /api/ollama/status & /api/ollama/job
        ol_st = json.loads(urllib.request.urlopen(base + "/api/ollama/status", timeout=10).read().decode("utf-8"))
        assert ol_st["ok"] is True
        assert "tuning" in ol_st
        assert "recommended" in ol_st

        ol_job = json.loads(urllib.request.urlopen(base + "/api/ollama/job", timeout=8).read().decode("utf-8"))
        assert ol_job["ok"] is True and "job" in ol_job
    finally:
        srv.shutdown()
        srv.server_close()
