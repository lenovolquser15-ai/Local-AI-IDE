"""LM Studio native REST compatibility; no real daemon or models required."""
import io
import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock

import pytest

from harness import lms, llm


@pytest.fixture
def cfg():
    return {"provider": "lmstudio", "model": "chat:2", "context_tokens": 8192,
            "providers": {"lmstudio": {"base_url": "http://127.0.0.1:1234/v1",
                                       "api_key": "test-token", "lms_cli": "configured-lms"}}}


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch):
    for name in ("disk", "ps"):
        monkeypatch.setitem(lms._CACHE, name, None)
        monkeypatch.setitem(lms._CACHE, name + "_at", 0)
        monkeypatch.setitem(lms._CACHE, name + "_err", "")
        monkeypatch.setitem(lms._CACHE, name + "_key", None)


def response(payload):
    return io.BytesIO(json.dumps(payload).encode("utf-8"))


def native_model(**overrides):
    return {"type": "llm", "key": "publisher/chat", "max_context_length": 131072,
            "capabilities": {"vision": True, "trained_for_tool_use": True},
            "loaded_instances": [
                {"id": "chat:1", "config": {"context_length": 4096}},
                {"id": "chat:2", "config": {"context_length": 16384}}], **overrides}


def test_native_instances_capabilities_and_context(cfg, monkeypatch):
    http = Mock(return_value=response({"models": [native_model()]}))
    monkeypatch.setattr("urllib.request.urlopen", http)
    monkeypatch.setattr(lms, "disk_models", Mock(side_effect=AssertionError("must not run disk CLI")))
    models = lms._http_models(cfg)
    assert [m["identifier"] for m in models] == ["chat:1", "chat:2"]
    assert [m["contextLength"] for m in models] == [4096, 16384]
    assert all(m["vision"] and m["trainedForToolUse"] for m in models)
    assert models[1]["maxContextLength"] == 131072
    assert models[1]["config"] == {"context_length": 16384}
    req = http.call_args.args[0]
    assert req.full_url == "http://127.0.0.1:1234/api/v1/models"
    assert req.get_header("Authorization") == "Bearer test-token"
    monkeypatch.setattr(lms, "loaded_models", lambda *a, **kw: (models, ""))
    assert lms.readiness(cfg) == {"loaded": True, "context_length": 16384, "warnings": []}


@pytest.mark.parametrize("suffix", ["", "/", "/v1/", "/api/v1", "/api/v0/"])
def test_native_url_normalization_and_provider_isolation(cfg, monkeypatch, suffix):
    cfg["provider"] = "ollama"
    cfg["providers"]["ollama"] = {"base_url": "http://wrong-server/v1", "api_key": "wrong-key"}
    cfg["providers"]["lmstudio"]["base_url"] = "http://localhost:1234/prefix" + suffix
    http = Mock(return_value=response({"models": []}))
    monkeypatch.setattr("urllib.request.urlopen", http)
    assert lms._http_models(cfg) == []
    assert http.call_args.args[0].full_url == "http://localhost:1234/prefix/api/v1/models"
    assert http.call_args.args[0].get_header("Authorization") == "Bearer test-token"


def test_no_authorization_header_without_key(cfg, monkeypatch):
    cfg["providers"]["lmstudio"].pop("api_key")
    http = Mock(return_value=response({"models": []}))
    monkeypatch.setattr("urllib.request.urlopen", http)
    assert lms._http_models(cfg) == []
    assert http.call_args.args[0].get_header("Authorization") is None


@pytest.mark.parametrize("bad", [{}, [], {"error": "unauthorized"}, {"models": None}])
def test_malformed_v1_falls_back_to_v0(cfg, monkeypatch, bad):
    http = Mock(side_effect=[response(bad), response({"data": [
        {"id": "chat:2", "type": "llm", "state": "loaded", "loaded_context_length": 8192,
         "max_context_length": 131072}]})])
    monkeypatch.setattr("urllib.request.urlopen", http)
    models = lms._http_models(cfg)
    assert models[0]["contextLength"] == 8192
    assert http.call_args.args[0].full_url.endswith("/api/v0/models")


def test_empty_native_response_is_authoritative(cfg, monkeypatch):
    http = Mock(return_value=response({"models": []}))
    monkeypatch.setattr("urllib.request.urlopen", http)
    assert lms._http_models(cfg) == []
    http.assert_called_once()


def test_unavailable_native_api_is_unknown_not_empty(cfg, monkeypatch):
    http = Mock(side_effect=OSError("offline"))
    monkeypatch.setattr("urllib.request.urlopen", http)
    assert lms._http_models(cfg) is None
    assert http.call_count == 2
    assert all("/api/v" in c.args[0].full_url for c in http.call_args_list)


def test_skip_embeddings_decision_models_and_unloaded_models(cfg, monkeypatch):
    payload = {"models": [native_model(type="embedding"), native_model(type="decision"),
                          native_model(loaded_instances=[]), native_model(loaded_instances=[None]),
                          None, native_model()]}
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: response(payload))
    assert len(lms._http_models(cfg)) == 2


@pytest.mark.parametrize("ctx", [None, True, -1, 0, "unknown", 4096.5])
def test_architecture_maximum_never_substitutes_for_loaded_context(cfg, monkeypatch, ctx):
    payload = {"models": [native_model(loaded_instances=[{"id": "chat:2", "config": {"context_length": ctx}}])]}
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: response(payload))
    model = lms._http_models(cfg)[0]
    assert model["contextLength"] is None
    assert model["maxContextLength"] == 131072


@pytest.mark.parametrize("cli_result", [([], "CLI missing"), ([], "timeout"), ({}, ""), ([], "")])
@pytest.mark.parametrize("http_result", [[], [{"identifier": "chat:2", "contextLength": 8192}]])
def test_rest_fallback_recovers_cli_errors(cfg, monkeypatch, cli_result, http_result):
    cli = Mock(return_value=cli_result)
    http = Mock(return_value=http_result)
    monkeypatch.setattr(lms, "json_cli", cli)
    monkeypatch.setattr(lms, "_http_models", http)
    assert lms.loaded_models(cfg) == (http_result, "")
    assert lms.loaded_models(cfg) == (http_result, "")
    cli.assert_called_once()
    http.assert_called_once_with(cfg)


def test_failed_fallback_preserves_cli_error(cfg, monkeypatch):
    monkeypatch.setattr(lms, "json_cli", lambda *a, **kw: ([], "CLI missing"))
    monkeypatch.setattr(lms, "_http_models", lambda *a: None)
    assert lms.readiness(cfg)["loaded"] is None
    assert "CLI missing" in lms.readiness(cfg)["warnings"][0]


@pytest.mark.parametrize("source", ["disk_models", "loaded_models"])
@pytest.mark.parametrize("field", ["base_url", "api_key", "lms_cli"])
def test_model_cache_is_scoped_to_connection(cfg, monkeypatch, source, field):
    cli = Mock(return_value=([{"identifier": "first"}], ""))
    monkeypatch.setattr(lms, "json_cli", cli)
    get = getattr(lms, source)
    assert get(cfg)[0][0]["identifier"] == "first"
    assert get(cfg)[0][0]["identifier"] == "first"
    cli.assert_called_once()
    cfg["providers"]["lmstudio"][field] += "-changed"
    cli.return_value = ([{"identifier": "second"}], "")
    assert get(cfg)[0][0]["identifier"] == "second"
    assert cli.call_count == 2
    lms.invalidate()
    get(cfg)
    assert cli.call_count == 3


def test_lms_cli_uses_lmstudio_config_even_when_another_provider_is_active(cfg, monkeypatch):
    cfg["provider"] = "ollama"
    cfg["providers"]["ollama"] = {"lms_cli": "wrong-cli"}
    monkeypatch.setattr(lms.os.path, "isfile", lambda path: path == "configured-lms")
    assert lms.cli_path(cfg) == "configured-lms"


def test_cli_respects_lmstudio_home(cfg, monkeypatch, tmp_path):
    home = tmp_path / "custom-lmstudio"
    binary = home / "bin" / ("lms.exe" if lms.os.name == "nt" else "lms")
    binary.parent.mkdir(parents=True)
    binary.touch()
    monkeypatch.setenv("LMSTUDIO_HOME", str(home))
    assert lms.cli_path(cfg) == str(binary)


def test_nonzero_cli_exit_always_reports_error(cfg, monkeypatch):
    monkeypatch.setattr(lms, "cli_path", lambda *a: "mock-lms")
    monkeypatch.setattr(lms.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 7, b"", b""))
    out, err = lms.run_cli(["ps", "--json"], cfg)
    assert out is None
    assert "7" in err


def test_selected_embedding_is_not_ready(cfg, monkeypatch):
    monkeypatch.setattr(lms, "loaded_models", lambda *a: ([{"identifier": "chat:2", "type": "embedding"}], ""))
    assert lms.readiness(cfg)["loaded"] is False


@pytest.mark.parametrize("metadata", [{"loaded_context_length": "4096"},
                                      {"config": {"context_length": "4096"}}])
def test_readiness_accepts_native_context_fields(cfg, monkeypatch, metadata):
    monkeypatch.setattr(lms, "loaded_models", lambda *a: ([{"identifier": "chat:2", **metadata}], ""))
    assert lms.readiness(cfg)["context_length"] == 4096


def test_provider_menu_preserves_distinct_instances_and_vision(cfg, monkeypatch):
    from harness import server

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: response({"models": [native_model()]}))
    models = lms._http_models(cfg)
    monkeypatch.setattr(llm.LLM, "models", lambda *a: ["chat:1", "chat:2"])
    monkeypatch.setattr(lms, "disk_models", lambda *a, **kw: ([{"modelKey": "publisher/chat"}], ""))
    monkeypatch.setattr(lms, "loaded_models", lambda *a, **kw: (models, ""))
    state = server.provider_status(cfg)
    assert set(state["models"]) == {"chat:1", "chat:2", "publisher/chat"}
    assert state["model_meta"]["chat:1"]["loadedContextLength"] == 4096
    assert state["model_meta"]["chat:2"]["loadedContextLength"] == 16384
    assert state["model_meta"]["publisher/chat"]["loadedContextLength"] == 4096
    assert set(state["vision_models"]) >= {"chat:1", "chat:2"}


def test_lms_panel_probes_lmstudio_not_active_provider(cfg, monkeypatch):
    from harness import server

    cfg["provider"] = "ollama"
    alive = Mock(return_value=True)
    monkeypatch.setattr(llm.LLM, "alive", alive)
    monkeypatch.setattr(lms, "disk_models", lambda *a: ([], ""))
    monkeypatch.setattr(lms, "loaded_models", lambda *a: ([], ""))
    monkeypatch.setattr(lms, "list_runtimes", lambda *a: {})
    monkeypatch.setattr(server.sizing_mod, "get_hardware_profile", lambda: {})
    assert server.lms_state(cfg)["base"] == "http://127.0.0.1:1234/v1"
    alive.assert_called_once()
    assert cfg["provider"] == "ollama"


@pytest.mark.parametrize("context", [None, 4096])
def test_context_detection_uses_selected_loaded_instance_only(cfg, monkeypatch, context):
    readiness = Mock(return_value={"context_length": context})
    monkeypatch.setattr(lms, "readiness", readiness)
    http = Mock(side_effect=AssertionError("/v1/models must not supply loaded context"))
    monkeypatch.setattr(llm, "_http_get", http)
    assert llm.LLM(cfg).detect_context_length("chat:1") == context
    assert readiness.call_args.args[0]["model"] == "chat:1"
    assert cfg["model"] == "chat:2"
    http.assert_not_called()


@pytest.mark.parametrize("status", [200, 401, 500])
def test_authenticated_http_round_trip_without_cli(cfg, monkeypatch, status):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            authorized = self.headers.get("Authorization") == "Bearer test-token"
            self.send_response(status if authorized else 401)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if self.path == "/api/v1/models":
                self.wfile.write(json.dumps({"models": [native_model()]}).encode("utf-8"))
            else:
                self.wfile.write(b'{"data": []}')

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    cfg["providers"]["lmstudio"]["base_url"] = "http://127.0.0.1:%s/v1" % httpd.server_port
    monkeypatch.setattr(lms, "cli_path", lambda *a: None)
    try:
        assert llm.LLM(cfg).alive() is (status == 200)
        ready = lms.readiness(cfg)
        if status == 200:
            assert ready == {"loaded": True, "context_length": 16384, "warnings": []}
        else:
            assert ready["loaded"] is None
        assert all(auth == "Bearer test-token" for _, auth in seen)
        assert seen[0][0] == "/v1/models"
        assert seen[1][0] == "/api/v1/models"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
