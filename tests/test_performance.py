"""Regression tests for polling and streaming hot paths; no local model needed."""
import builtins
from concurrent.futures import ThreadPoolExecutor
import json
import threading
from unittest.mock import Mock

from harness import llm, lms, session, thermal


def test_session_poll_reuses_metadata_and_returns_copies(tmp_path, monkeypatch):
    monkeypatch.setattr(session, "SESSION_DIR", str(tmp_path))
    sid = session.create("Original")
    session.message(sid, "user", "hello")
    spy = Mock(wraps=builtins.open)
    monkeypatch.setattr(builtins, "open", spy)
    row = session.list_sessions()[0]
    assert spy.call_count == 1
    row["title"] = "must not change cache"
    assert session.list_sessions()[0]["title"] == "Original"
    assert spy.call_count == 1
    assert session.list_sessions(query="original")[0]["id"] == sid
    assert session.list_sessions(query="missing") == []
    assert spy.call_count == 1


def test_session_poll_tracks_local_and_external_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(session, "SESSION_DIR", str(tmp_path))
    sid = session.create()
    assert session.list_sessions()[0]["has_messages"] is False
    session.message(sid, "user", "hello")
    assert session.list_sessions()[0]["has_messages"] is True
    session.set_title(sid, "Renamed")
    assert session.list_sessions()[0]["title"] == "Renamed"
    session.set_workspace(sid, str(tmp_path / "workspace"))
    assert session.list_sessions()[0]["workspace_name"] == "workspace"
    path = tmp_path / (sid + ".jsonl")
    records = path.read_text(encoding="utf-8").splitlines()
    meta = json.loads(records[0])
    meta["title"] = "External change"
    records[0] = json.dumps(meta)
    path.write_text("\n".join(records) + "\n", encoding="utf-8")
    assert session.list_sessions()[0]["title"] == "External change"
    path.unlink()
    assert session.list_sessions() == []
    assert sid not in session._LIST_CACHE


def test_session_metadata_cache_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(session, "SESSION_DIR", str(tmp_path))
    monkeypatch.setattr(session, "_LIST_CACHE_MAX", 2)
    for _ in range(4):
        session.create()
    assert len(session.list_sessions()) == 4
    assert len(session._LIST_CACHE) == 2


def test_runtime_poll_cache_reacts_to_files_and_invalidation(tmp_path, monkeypatch):
    monkeypatch.setenv("LMSTUDIO_HOME", str(tmp_path))
    internal = tmp_path / ".internal"
    internal.mkdir()
    pref = internal / "backend-preferences-v1.json"
    pref.write_text("[]", encoding="utf-8")
    spy = Mock(return_value={"runtimes": [{"name": "vulkan"}]})
    monkeypatch.setattr(lms, "_list_runtimes", spy)
    lms.invalidate()
    result = lms.list_runtimes()
    result["runtimes"][0]["name"] = "corrupted"
    assert lms.list_runtimes()["runtimes"][0]["name"] == "vulkan"
    assert spy.call_count == 1
    pref.write_text('[{"name": "cuda"}]', encoding="utf-8")
    lms.list_runtimes()
    assert spy.call_count == 2
    lms.invalidate()
    lms.list_runtimes()
    assert spy.call_count == 3
    monkeypatch.setenv("LMSTUDIO_HOME", str(tmp_path / "different"))
    lms.list_runtimes()
    assert spy.call_count == 4


def test_sensor_queries_are_shared_between_threads(monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    barrier = threading.Barrier(8)
    data = {"has_gpu": True, "gpu_name": "test", "temp_c": 55, "simulated": False}

    def query():
        entered.set()
        assert release.wait(5)
        return data

    spy = Mock(side_effect=query)
    monkeypatch.setattr(thermal, "_query_gpu_sensors", spy)
    thermal.set_simulated_temp(None)

    def read():
        barrier.wait(timeout=5)
        return thermal.read_gpu_sensors()

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(read) for _ in range(8)]
            try:
                assert entered.wait(5)
            finally:
                release.set()
            rows = [f.result(timeout=5) for f in futures]
        assert spy.call_count == 1
        assert all(row["temp_c"] == 55 for row in rows)
        rows[0]["temp_c"] = 99
        assert thermal.read_gpu_sensors()["temp_c"] == 55
        thermal.read_gpu_sensors(force=True)
        assert spy.call_count == 2
    finally:
        thermal.set_simulated_temp(None)


def test_stream_checks_thermal_on_interval_not_every_chunk(monkeypatch):
    client = llm.LLM({"provider": "lmstudio", "model": "test", "providers": {
        "lmstudio": {"base_url": "http://127.0.0.1:1234/v1"}}})
    client._active_lock = threading.Lock()
    client.meter = llm.SpeedMeter()
    response = Mock(status_code=200, headers={"content-type": "text/event-stream"})
    chunk = 'data: ' + json.dumps({"choices": [{"delta": {"content": "word "}}]})
    response.iter_lines.return_value = iter([chunk] * 200 + ["data: [DONE]"])
    monkeypatch.setattr(llm.requests, "post", lambda *a, **kw: response)
    monkeypatch.setattr(thermal.time, "monotonic", lambda: 100.0)
    spy = Mock(return_value=0.0)
    monkeypatch.setattr(thermal, "get_stream_delay", spy)
    monkeypatch.setattr(thermal, "get_cached_thermal", lambda *a, **kw: {})
    result = client._post({}, stream=True)
    assert result["content"] == ("word " * 200).strip()
    assert spy.call_count == 1
    response.close.assert_called_once()
    assert client._active_response is None


def test_stream_refreshes_pacing_and_keeps_thermal_delays(monkeypatch):
    client = llm.LLM({"provider": "lmstudio", "model": "test", "providers": {
        "lmstudio": {"base_url": "http://127.0.0.1:1234/v1"}}})
    client._active_lock = threading.Lock()
    client.meter = llm.SpeedMeter()
    response = Mock(status_code=200, headers={"content-type": "text/event-stream"})
    chunk = 'data: ' + json.dumps({"choices": [{"delta": {"content": "hi "}}]})
    response.iter_lines.return_value = iter([chunk] * 3 + ["data: [DONE]"])
    monkeypatch.setattr(llm.requests, "post", lambda *a, **kw: response)
    monkeypatch.setattr(llm.time, "monotonic", Mock(side_effect=[100.0, 100.1, 100.3]))
    spy = Mock(side_effect=[0.0, 0.01])
    monkeypatch.setattr(thermal, "get_stream_delay", spy)
    monkeypatch.setattr(thermal, "get_cached_thermal", lambda *a, **kw: {})
    sleep = Mock()
    monkeypatch.setattr(llm.time, "sleep", sleep)
    result = client._post({}, stream=True)
    assert result["content"] == "hi hi hi"
    assert spy.call_count == 2
    sleep.assert_called_once_with(0.01)
    response.close.assert_called_once()


def test_json_stream_fallback_closes_response(monkeypatch):
    client = llm.LLM({"provider": "lmstudio", "model": "test", "providers": {
        "lmstudio": {"base_url": "http://127.0.0.1:1234/v1"}}})
    client._active_lock = threading.Lock()
    client.meter = llm.SpeedMeter()
    response = Mock(status_code=200, headers={"content-type": "application/json"})
    response.json.return_value = {"choices": [{"message": {"content": "hello"}}]}
    monkeypatch.setattr(llm.requests, "post", lambda *a, **kw: response)
    monkeypatch.setattr(thermal, "get_cached_thermal", lambda *a, **kw: {})
    assert client._post({}, stream=True)["content"] == "hello"
    response.close.assert_called_once()
    assert client._active_response is None
