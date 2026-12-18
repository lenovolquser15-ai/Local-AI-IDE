"""Tests for the Linger companion launcher and the LookAtMyQuant plugin."""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from harness import config as config_mod
from harness import linger, plugins, session as session_mod, tools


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
    monkeypatch.setattr(tools, "DATA_DIR", str(data_dir))

    cfg = config_mod.load()
    cfg["workspace"] = str(work_dir)
    config_mod.save(cfg)
    plugins.scan(force=True)
    return {"cfg": cfg, "data_dir": data_dir, "work_dir": work_dir, "cfg_path": cfg_path}


def test_defaults_expose_lookatmyquant_provider_and_linger():
    providers = config_mod.DEFAULTS["providers"]
    assert "lookatmyquant" in providers
    assert providers["lookatmyquant"]["base_url"].endswith(":8098/v1")
    linger_cfg = config_mod.DEFAULTS["linger"]
    assert linger_cfg["web_port"] == 3000
    assert linger_cfg["autostart"] is False


def test_lookatmyquant_plugin_registers_tools(isolated_env):
    info = plugins.PLUGINS.get("lookatmyquant.py")
    assert info is not None and info.get("error") is None
    assert info["name"] == "lookatmyquant"
    assert set(info["tools"]) == {"lmq_status", "lmq_install", "lmq_start", "lmq_stop", "lmq_test"}
    for name in info["tools"]:
        entry = plugins.REGISTRY.get(name)
        assert entry and callable(entry["fn"])


def test_lmq_status_is_offline_safe(isolated_env, monkeypatch):
    mod = plugins.get_module("lookatmyquant")
    monkeypatch.setattr(mod, "_installed_version", lambda: "")
    monkeypatch.setattr(mod, "_lamq_bin", lambda: "")
    monkeypatch.setattr(mod, "_server_models", lambda port, timeout=1.5: [])
    cfg = isolated_env["cfg"]
    cfg["plugin_settings"] = {"lookatmyquant": {"repo_dir": str(isolated_env["work_dir"] / "lmq"), "port": 8098}}
    res = mod._status(cfg, {})
    assert res["ok"] is True
    assert res["server_alive"] is False
    assert res["ready"] is False
    assert res["provider"]["base_url"].endswith(":8098/v1")


def test_lmq_start_requires_installation(isolated_env, monkeypatch):
    mod = plugins.get_module("lookatmyquant")
    monkeypatch.setattr(mod, "_lamq_bin", lambda: "")
    monkeypatch.setattr(mod, "_server_models", lambda port, timeout=1.5: [])
    cfg = isolated_env["cfg"]
    cfg["plugin_settings"] = {"lookatmyquant": {"repo_dir": str(isolated_env["work_dir"] / "nope")}}
    res = mod._start(cfg, {})
    assert res["ok"] is False
    assert "lmq_install" in res["error"]


def test_linger_status_reports_missing_dependencies(isolated_env, monkeypatch):
    monkeypatch.setattr(linger, "_port_open", lambda host, port, timeout=0.35: False)
    monkeypatch.setattr(linger, "tools_snapshot", lambda force=False: {
        "git": "", "node": "", "pnpm": "", "go": "", "docker": "", "psql": "", "node_major": 0,
    })
    cfg = isolated_env["cfg"]
    cfg["linger"] = {"dir": str(isolated_env["work_dir"] / "linger"), "web_port": 3000}
    res = linger.status(cfg)
    assert res["ok"] is True
    assert res["running"] is False
    assert "git" in res["missing"]
    assert res["url"].startswith("http://127.0.0.1:3000")
    assert res["model_hint"]["base_url"]


def test_linger_settings_are_saved():
    cfg = {"linger": {"dir": "", "web_port": 3000}}
    linger.save_settings(cfg, {"dir": r"C:\Linger", "web_port": 3100})
    assert cfg["linger"]["dir"] == r"C:\Linger"
    assert cfg["linger"]["web_port"] == 3100
    # порт за пределами диапазона зажимается
    linger.save_settings(cfg, {"web_port": 1})
    assert cfg["linger"]["web_port"] == 1024


def test_linger_start_guard_without_repo(isolated_env):
    cfg = isolated_env["cfg"]
    cfg["linger"] = {"dir": str(isolated_env["work_dir"] / "missing-repo"), "web_port": 3000}
    res = linger.start(cfg, wait=1.0)
    assert res["ok"] is False
    assert "репозиторий" in res["error"].lower()


def test_linger_stop_without_process():
    res = linger.stop()
    assert res["ok"] is True
    assert res["stopped"] is False


def test_http_status_and_save_endpoints(isolated_env):
    import json
    import threading
    import urllib.request

    from harness import server as server_mod

    cfg = config_mod.load()
    cfg["port"] = 0
    config_mod.save(cfg)

    srv = server_mod.make_server(config_mod.load())
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    host, port = srv.server_address[0], srv.server_address[1]

    def call(path, body=None):
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            "http://%s:%d%s" % (host, port, path), data=payload,
            headers={"Content-Type": "application/json"},
            method="POST" if payload is not None else "GET",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        status = call("/api/linger/status")
        assert status["ok"] is True
        assert "services" in status and "missing" in status

        target = str(isolated_env["work_dir"] / "linger-http")
        saved = call("/api/linger/save", {"dir": target, "web_port": 3101})
        assert saved["ok"] is True
        assert saved["dir"] == target
        assert saved["settings"]["web_port"] == 3101
        assert config_mod.load()["linger"]["web_port"] == 3101
    finally:
        srv.shutdown()
        srv.server_close()
