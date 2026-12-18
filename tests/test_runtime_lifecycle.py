"""Runtime startup/shutdown regressions; no model is loaded."""
from unittest.mock import Mock

import pytest

from harness import server, tools


@pytest.mark.parametrize("cfg", [
    {},
    {"provider": "lmstudio"},
    {"provider": "ollama", "providers": {"ollama": {"autostart": False}}},
])
def test_ollama_autostart_respects_provider_and_setting(cfg, monkeypatch):
    thread = Mock()
    monkeypatch.setattr(server.threading, "Thread", thread)
    assert server.autostart_ollama(cfg) is None
    thread.assert_not_called()


def test_ollama_autostart_only_starts_daemon(monkeypatch):
    cfg = {"provider": "ollama"}
    thread = Mock()
    monkeypatch.setattr(server.threading, "Thread", thread)
    assert server.autostart_ollama(cfg) is thread.return_value
    assert thread.call_args.kwargs["target"] is server.ollama_mgr.start_server
    assert thread.call_args.kwargs["args"] == (cfg, 12.0)
    assert thread.call_args.kwargs["daemon"] is True
    thread.return_value.start.assert_called_once_with()


@pytest.mark.parametrize("failure", [None, KeyboardInterrupt(), RuntimeError("HTTP failed")])
def test_headless_server_stops_background_monitors(monkeypatch, failure):
    cfg = {"provider": "mock", "port": 0}
    httpd = Mock()
    httpd.serve_forever.side_effect = failure
    monkeypatch.setattr(server, "load", lambda: cfg)
    monkeypatch.setattr(server, "make_server", lambda current: httpd)
    monkeypatch.setattr(server, "_freellmapi_module", lambda: None)
    monkeypatch.setattr(server.remote, "autostart", Mock())
    monkeypatch.setattr(server, "autostart_ollama", Mock())
    starts, stops = [], []
    for name, module in (("dashboard", server.dashboard_mod), ("scheduler", server.scheduler_mod)):
        monkeypatch.setattr(module, "start", lambda label=name: starts.append(label))
        monkeypatch.setattr(module, "stop", lambda label=name: stops.append(label))
    if isinstance(failure, RuntimeError):
        with pytest.raises(RuntimeError, match="HTTP failed"):
            server.serve(cfg)
    else:
        server.serve(cfg)
    assert starts == ["dashboard", "scheduler"]
    assert stops == ["dashboard", "scheduler"]
    httpd.server_close.assert_called_once_with()
    assert server._RESTARTER["fn"] is None


@pytest.mark.skipif(tools.os.name != "nt", reason="Windows process flags")
def test_timeout_cleanup_does_not_open_console(monkeypatch):
    run = Mock()
    monkeypatch.setattr(tools.subprocess, "run", run)
    tools.kill_tree(12345)
    assert run.call_args.kwargs["creationflags"] & 0x08000000
