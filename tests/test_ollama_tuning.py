"""CPU budgets are scoped to Ollama, options agree for preload and inference."""
import json
import os
import threading
from types import SimpleNamespace
from unittest import mock
from http.server import ThreadingHTTPServer

import pytest
import requests

from harness import config, ollama_mgr, ollama_tuning as tuning, server
from harness.llm import LLM


def cfg(**overrides):
    return {"provider": "ollama", "model": "test", "context_tokens": 8192,
            "providers": {"ollama": {"base_url": "http://127.0.0.1:11434/v1"}},
            "ollama_load_profile": {"enabled": True, "cpu_pct": 50, "threads": 0,
                                    "gpu_layers": 999, "batch": 256, "gpu_warn_pct": 75},
            **overrides}


@pytest.fixture(autouse=True)
def reset_qos(monkeypatch):
    monkeypatch.setattr(tuning, "_ORIGINAL", {})
    monkeypatch.setattr(tuning, "_CACHE", {"key": None, "at": 0, "result": None})
    monkeypatch.setattr(tuning.os, "cpu_count", lambda: 16)


def test_legacy_options_and_disabled_profile_are_unchanged():
    c = cfg(ollama_load_profile={})
    assert tuning.load_options(c) == {"num_ctx": 8192, "num_batch": 512}
    with mock.patch("psutil.net_connections") as inspect:
        assert tuning.apply_cpu_budget(c)["reason"] == "disabled"
    inspect.assert_not_called()


@pytest.mark.parametrize("layers", [-1, 0, 22, 999])
def test_load_and_chat_have_identical_options(layers):
    c = cfg()
    c["ollama_load_profile"]["gpu_layers"] = layers
    running = [{"name": "test", "gpu_offload_pct": 100}]
    with mock.patch.object(ollama_mgr, "start_server", return_value={"alive": True}), \
         mock.patch.object(ollama_mgr, "list_models_and_ps", return_value=([], running)), \
         mock.patch.object(tuning, "apply_cpu_budget", return_value={"applied": True}), \
         mock.patch.object(ollama_mgr._HTTP, "post", return_value=mock.Mock(status_code=200)) as post:
        result = ollama_mgr.load_model("test", c)
    body = LLM(c)._payload([], None, False, "none")
    assert result["ok"]
    assert post.call_args.kwargs["json"]["options"] == body["options"] == {
        "num_ctx": 8192, "num_batch": 256, "num_thread": 8, "num_gpu": layers}


def test_bad_values_and_oversized_threads_are_clamped():
    c = cfg(ollama_load_profile={"enabled": True, "cpu_pct": 25, "threads": 2000,
                               "gpu_layers": 2000, "batch": "bad", "gpu_warn_pct": 999})
    assert tuning.load_options(c)["num_thread"] == 4
    assert tuning.load_options(c)["num_gpu"] == 999
    assert tuning.profile(c)["gpu_warn_pct"] == 100
    assert tuning.profile({"ollama_load_profile": "invalid"}) == tuning.DEFAULT_PROFILE
    assert tuning.cpu_budget(50, [2, 4, 6, 8]) == [2, 6]
    assert tuning.cpu_budget(10, [7]) == [7]
    assert len(tuning.cpu_budget(50, range(15))) == 7


def test_remote_server_does_not_touch_local_processes():
    c = cfg(providers={"ollama": {"base_url": "http://192.168.0.5:11434/v1"}})
    with mock.patch("psutil.net_connections") as inspect:
        assert tuning.apply_cpu_budget(c)["reason"] == "remote_server"
    inspect.assert_not_called()


def test_affinity_only_verified_listener_and_bundled_runner(monkeypatch, tmp_path):
    import psutil
    exe = str(tmp_path / "ollama.exe")
    runner_exe = str(tmp_path / "lib" / "ollama" / "cuda_v13" / "ollama_llama_server.exe")
    host = mock.Mock()
    host.cpu_affinity.return_value = list(range(16))
    daemon = mock.Mock(pid=100)
    daemon.exe.return_value = exe
    daemon.cmdline.return_value = [exe, "serve"]
    daemon.create_time.return_value = 1
    daemon.cpu_affinity.return_value = list(range(16))
    runner = mock.Mock(pid=101)
    runner.exe.return_value = runner_exe
    runner.create_time.return_value = 2
    runner.cpu_affinity.return_value = list(range(16))
    unrelated = mock.Mock(pid=102)
    unrelated.exe.return_value = str(tmp_path / "ag_dns.exe")
    daemon.children.return_value = [runner, unrelated]
    processes = {100: daemon, 101: runner, 102: unrelated}
    monkeypatch.setattr(psutil, "Process", lambda pid=None: host if pid is None else processes[pid])
    monkeypatch.setattr(psutil, "net_connections", lambda **kw: [
        SimpleNamespace(pid=100, status=psutil.CONN_LISTEN, laddr=SimpleNamespace(port=11434))])
    monkeypatch.setattr(ollama_mgr, "find_binary", lambda c: exe)
    result = tuning.apply_cpu_budget(cfg(), force=True)
    assert result["pids"] == [100, 101]
    daemon.cpu_affinity.assert_called_with(list(range(0, 16, 2)))
    runner.cpu_affinity.assert_called_with(list(range(0, 16, 2)))
    unrelated.cpu_affinity.assert_not_called()
    tuning.apply_cpu_budget(cfg(ollama_load_profile={"enabled": False}), force=True)
    daemon.cpu_affinity.assert_called_with(list(range(16)))
    runner.cpu_affinity.assert_called_with(list(range(16)))
    assert not tuning._ORIGINAL


def test_affinity_denial_is_reported_not_raised():
    import psutil
    with mock.patch.object(psutil, "net_connections", side_effect=psutil.AccessDenied()):
        result = tuning.apply_cpu_budget(cfg(), force=True)
    assert not result["ok"] and not result["applied"]


def test_profile_endpoint_saves_without_loading_and_busy_load_is_rejected(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setattr(config, "CONFIG_PATH", str(path))
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(config, "SESSION_DIR", str(tmp_path / "data" / "sessions"))
    initial = cfg(workspace=str(tmp_path / "work"), private_key="must-survive")
    config.save(initial)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    http = requests.Session()
    http.trust_env = False
    base = "http://127.0.0.1:%d" % httpd.server_port
    try:
        with mock.patch.object(ollama_mgr, "load_model") as load, \
             mock.patch.object(server, "_invalidate_probe"):
            response = http.post(base + "/api/ollama/profile", json={
                "profile": {"enabled": True, "cpu_pct": 50, "gpu_layers": 999}, "context_tokens": 8192})
            assert response.status_code == 200
            assert response.json()["options"]["num_thread"] == 8
            load.assert_not_called()
            saved = json.loads(path.read_text(encoding="utf-8"))
            assert saved["private_key"] == "must-survive" and saved["model"] == "test"
            assert http.post(base + "/api/ollama/profile", json={"profile": []}).status_code == 400
            monkeypatch.setattr(server, "RUNS", {"busy": SimpleNamespace(finished=False)})
            assert http.post(base + "/api/ollama/load", json={"model": "test"}).status_code == 409
            load.assert_not_called()
    finally:
        http.close()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
