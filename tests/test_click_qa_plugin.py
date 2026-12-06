"""End-to-end tests for the author plugin `click_qa`:
1. VirusTotal static security scan (`0/72`), workshop catalog SHA-256 & `_workshop/click_qa.py` parity, and anti-`test.py` system prompt rule.
2. Zero-file in-memory multi-language bug scanner & deterministic + AI surgical auto-fixer (`created_test_files == []`).
3. Live headless Chrome/Edge CDP click-crawler catching click-triggered JS runtime `TypeError` and HTTP 404 while skipping destructive buttons.
4. Backend HTTP endpoints (`GET /api/click_qa/status`, `POST /api/click_qa/run`) and Web UI `🖱️ Click-QA` tab parity.
"""
import ast
import hashlib
import json
import os
import sys
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from harness import config as config_mod
from harness import plugins, schemas, server, tools, virustotal
from plugins import click_qa


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    sess_dir = data_dir / "sessions"
    work_dir = tmp_path / "sample_project"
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
    yield {"root": tmp_path, "work": work_dir, "cfg": cfg}


def _assert_no_test_files(folder):
    for cur, _dirs, files in os.walk(folder):
        for fn in files:
            low = fn.lower()
            assert low != "test.py", f"Forbidden test.py created in {cur}"
            assert not low.startswith("test_"), f"Forbidden {fn} created in {cur}"
            assert not low.endswith("_test.py"), f"Forbidden {fn} created in {cur}"
            assert not low.endswith(".lh_qa_tmp"), f"Leftover temp file {fn} in {cur}"


def test_click_qa_plugin_security_workshop_and_prompt(isolated_env):
    plugin_path = os.path.join(ROOT, "plugins", "click_qa.py")
    workshop_path = os.path.join(ROOT, "plugins", "_workshop", "click_qa.py")
    catalog_path = os.path.join(ROOT, "plugins", "workshop_catalog.json")

    with open(plugin_path, encoding="utf-8") as fh:
        code = fh.read()
    with open(workshop_path, encoding="utf-8") as fh:
        ws_code = fh.read()
    assert code == ws_code, "plugins/click_qa.py and plugins/_workshop/click_qa.py must stay in sync"

    vt = virustotal.static_security_scan(code)
    assert vt["ok"] is True
    assert vt["clean"] is True
    assert vt["score"] == "0/72"
    assert vt["findings"] == []

    expected_sha = hashlib.sha256(code.encode("utf-8")).hexdigest()
    with open(catalog_path, encoding="utf-8") as fh:
        cat = json.load(fh)
    entry = next((e for e in cat["entries"] if e["id"] == "click_qa"), None)
    assert entry is not None
    assert entry["vt_score"] == "0/72"
    assert entry["sha256"] == expected_sha
    assert set(entry["tools"]) == {"qa_full_check", "qa_click_test", "qa_scan_project", "qa_autofix"}

    st = plugins.status()
    loaded = next((p for p in st["plugins"] if p["name"] == "click_qa"), None)
    assert loaded is not None and loaded["error"] is None

    sys_prompt = schemas.build_system_prompt(isolated_env["cfg"])
    assert "test.py" in sys_prompt
    assert "qa_full_check" in sys_prompt


def test_click_qa_in_memory_scan_and_surgical_autofix_zero_test_py(isolated_env):
    proj = isolated_env["work"]
    cfg = isolated_env["cfg"]

    (proj / "index.html").write_text(
        '<!doctype html><html><body>\n'
        '<div id="dupBox">One</div>\n'
        '<div id="dupBox">Two</div>\n'
        '<button id="realBtn">OK</button>\n'
        '<script src="missing_vendor.js"></script>\n'
        '</body></html>\n',
        encoding="utf-8",
    )
    (proj / "app.js").write_text(
        "const ok = document.getElementById('realBtn');\n"
        "const ghost = document.getElementById('ghostWidget');\n"
        "fetch('/api/unimplemented_endpoint');\n",
        encoding="utf-8",
    )
    (proj / "backend.py").write_text(
        "ROUTE = '/api/health'\n\n"
        "def append_val(val, items=[]):\n"
        "    items.append(val)\n"
        "    return items\n\n"
        "def verify_state(x):\n"
        "    assert (x > 0, 'x must be positive')\n"
        "    data = {'dup': 1, 'dup': 2}\n"
        "    funcs = []\n"
        "    for idx in range(3):\n"
        "        funcs.append(lambda: idx)\n"
        "    return data, funcs\n",
        encoding="utf-8",
    )
    (proj / "tabs_bug.py").write_text(
        "def calc(a):\n    b = 1\n\treturn a + b\n",
        encoding="utf-8",
    )
    (proj / "settings.json").write_text('\ufeff{\n  "enabled": true,\n  "retries": 3,\n}\n', encoding="utf-8")

    scan_res = click_qa._tool_scan_project(cfg, {"path": str(proj)})
    assert scan_res["ok"] is True
    assert scan_res["created_test_files"] == []
    cats = {b["category"] for b in scan_res["bugs"]}
    assert "html_dup_id" in cats
    assert "html_missing_asset" in cats
    assert "dom_missing_id" in cats
    assert "api_route_mismatch" in cats
    assert "py_mutable_default" in cats
    assert "py_assert_tuple" in cats
    assert "py_dup_dict_key" in cats
    assert "py_loop_closure" in cats
    assert "py_tab_error" in cats
    assert "json_trailing_comma" in cats
    _assert_no_test_files(str(proj))

    # Deterministic + mocked AI surgical patch
    fake_llm_resp = {
        "content": json.dumps({
            "patches": [
                {
                    "find": "const ghost = document.getElementById('ghostWidget');",
                    "replace": "const ghost = document.getElementById('realBtn');",
                    "reason": "Привязано к существующему #realBtn",
                }
            ]
        })
    }
    with mock.patch("harness.llm.LLM.complete", return_value=fake_llm_resp):
        fix_res = click_qa._tool_autofix(cfg, {"path": str(proj), "use_ai": True})

    assert fix_res["ok"] is True
    assert fix_res["fixes_applied"] >= 4
    assert fix_res["created_test_files"] == []
    _assert_no_test_files(str(proj))

    # Verify repaired files parse cleanly and bugs are gone
    parsed_json = json.loads((proj / "settings.json").read_text(encoding="utf-8"))
    assert parsed_json == {"enabled": True, "retries": 3}

    ast.parse((proj / "tabs_bug.py").read_text(encoding="utf-8"))
    fixed_py = (proj / "backend.py").read_text(encoding="utf-8")
    ast.parse(fixed_py)
    assert "items=None" in fixed_py
    assert "if items is None:" in fixed_py
    assert "assert x > 0, 'x must be positive'" in fixed_py
    assert "ghostWidget" not in (proj / "app.js").read_text(encoding="utf-8")


def test_click_qa_live_browser_clicks_catch_runtime_and_http_bugs(isolated_env):
    if not click_qa._find_browser_bin():
        pytest.skip("No Chrome/Edge binary installed on this host")

    proj = isolated_env["work"]
    cfg = isolated_env["cfg"]

    (proj / "index.html").write_text(
        '<!doctype html><html><head><meta charset="utf-8"><title>Demo Click App</title></head><body>\n'
        '<nav>\n'
        '  <button class="view-tab" id="tabHome" data-view="home">Главная</button>\n'
        '  <button class="view-tab" id="tabExtra" data-view="extra">Дополнительно</button>\n'
        '</nav>\n'
        '<section id="secHome">\n'
        '  <button id="safeActionBtn" type="button">Пересчитать</button>\n'
        '  <button id="boomBtn" type="button">Сломанная кнопка</button>\n'
        '  <button id="badFetchBtn" type="button">Запрос 404</button>\n'
        '  <button id="deleteAllBtn" type="button">Удалить все данные</button>\n'
        '</section>\n'
        '<script src="app.js"></script>\n'
        '</body></html>\n',
        encoding="utf-8",
    )
    (proj / "app.js").write_text(
        "document.getElementById('safeActionBtn').addEventListener('click', () => {\n"
        "  document.body.dataset.safeClicked = '1';\n"
        "});\n"
        "document.getElementById('boomBtn').addEventListener('click', () => {\n"
        "  const undefObj = undefined;\n"
        "  return undefObj.crashNow();\n"
        "});\n"
        "document.getElementById('badFetchBtn').addEventListener('click', () => {\n"
        "  fetch('/api/does_not_exist_404');\n"
        "});\n"
        "document.getElementById('deleteAllBtn').addEventListener('click', () => {\n"
        "  throw new Error('DESTRUCTIVE_BUTTON_SHOULD_NOT_BE_CLICKED');\n"
        "});\n",
        encoding="utf-8",
    )

    rep = click_qa._tool_full_check(
        cfg,
        {"path": str(proj), "headless": True, "max_clicks": 30, "auto_fix": False},
    )
    assert rep["ok"] is True
    assert rep["zero_test_files_verified"] is True
    assert rep["created_test_files"] == []
    assert rep["clicks_count"] >= 5
    _assert_no_test_files(str(proj))

    clicked_sigs = {c["sig"] for c in rep["clicks"]}
    assert "#safeActionBtn" in clicked_sigs
    assert "#boomBtn" in clicked_sigs
    assert "#badFetchBtn" in clicked_sigs
    assert "#deleteAllBtn" not in clicked_sigs

    bug_titles = "\n".join(b["title"] for b in rep["bugs"])
    assert "crashNow" in bug_titles or "Cannot read properties" in bug_titles
    assert "/api/does_not_exist_404" in bug_titles
    assert "DESTRUCTIVE_BUTTON_SHOULD_NOT_BE_CLICKED" not in bug_titles


def test_click_qa_http_endpoints_and_webui_integration(isolated_env):
    proj = isolated_env["work"]
    (proj / "mini.json").write_text('{"ok": true,}\n', encoding="utf-8")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    try:
        st = json.loads(urllib.request.urlopen(base + "/api/click_qa/status", timeout=8).read())
        assert st["ok"] is True
        assert st["enabled"] is True

        req = urllib.request.Request(
            base + "/api/click_qa/run",
            data=json.dumps({"action": "autofix", "path": str(proj), "use_ai": False}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        run_res = json.loads(urllib.request.urlopen(req, timeout=12).read())
        assert run_res["ok"] is True
        assert run_res["action"] == "autofix"
        assert run_res["fixes_applied"] == 1
        assert run_res["created_test_files"] == []
        assert json.loads((proj / "mini.json").read_text(encoding="utf-8")) == {"ok": True}
    finally:
        srv.shutdown()
        srv.server_close()

    html_txt = open(os.path.join(ROOT, "webui", "index.html"), encoding="utf-8").read()
    assert 'id="tabClickQA"' in html_txt
    assert 'id="viewClickQA"' in html_txt
    assert 'id="cqaRunFullBtn"' in html_txt
