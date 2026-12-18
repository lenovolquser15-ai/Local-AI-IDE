"""Native Ollama transport: options must reach /api/chat, not the OpenAI shim."""
import json
from unittest import mock

import pytest

from harness import ollama_mgr, ollama_protocol
from harness.llm import LLM, LLMError


def config():
    return {"provider": "ollama", "model": "test:latest", "context_tokens": 32768,
            "max_tokens": 80, "temperature": 0.2,
            "providers": {"ollama": {"base_url": "http://127.0.0.1:11434/v1", "api_key": "ollama"}},
            "cluster_enabled": False}


def test_native_payload_preserves_images_tool_history_and_options():
    client = LLM(config())
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "look"},
         {"type": "image_url", "image_url": {"url": "data:image/png;base64,aGVsbG8="}}]},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "abc", "function": {"name": "read_file", "arguments": '{"path":"test.txt"}'}}]},
        {"role": "tool", "tool_call_id": "abc", "content": "result"},
    ]
    body = client._payload(messages, [{"type": "function", "function": {"name": "read_file"}}], True, "native")
    payload = ollama_protocol.chat_payload(body)
    assert payload["options"] == {"num_ctx": 32768, "num_batch": 512, "temperature": 0.2, "num_predict": 80}
    assert payload["messages"][0]["images"] == ["aGVsbG8="]
    assert payload["messages"][1]["tool_calls"][0]["function"]["arguments"] == {"path": "test.txt"}
    assert payload["messages"][2]["tool_name"] == "read_file"
    assert payload["messages"][2]["tool_call_id"] == "abc"
    assert payload["tools"] == body["tools"]


def test_native_rejects_remote_image_without_fetching():
    with pytest.raises(ValueError, match="base64"):
        ollama_protocol.chat_payload({"model": "test", "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "https://example.com/private.png"}}]}]})


def response(events):
    resp = mock.Mock(status_code=200, headers={"content-type": "application/x-ndjson"})
    resp.iter_lines.return_value = [json.dumps(item) for item in events]
    return resp


def test_native_stream_uses_correct_endpoint_reasoning_tools_usage_and_closes():
    resp = response([
        {"message": {"thinking": "checking", "content": "Hello "}},
        {"message": {"content": "world", "tool_calls": [
            {"function": {"name": "ping", "arguments": {"x": 1}}}]}},
        {"message": {"tool_calls": [{"function": {"name": "pong", "arguments": {}}}]}},
        {"done": True, "done_reason": "stop", "eval_count": 7, "prompt_eval_count": 20},
    ])
    client = LLM(config())
    text, reasoning = [], []
    with mock.patch("harness.llm._http_post", return_value=resp) as post:
        result = client.complete([{"role": "user", "content": "hi"}], stream_cb=text.append, reason_cb=reasoning.append)
    assert post.call_args.args[0] == "http://127.0.0.1:11434/api/chat"
    assert post.call_args.kwargs["json"]["options"]["num_ctx"] == 32768
    assert "".join(text) == "Hello world"
    assert "".join(reasoning) == "checking"
    assert result["finish_reason"] == "tool_calls"
    assert [c["function"]["name"] for c in result["tool_calls"]] == ["ping", "pong"]
    assert json.loads(result["tool_calls"][0]["function"]["arguments"]) == {"x": 1}
    assert client.meter.tokens == 7
    resp.close.assert_called_once()


def test_native_stream_error_is_not_silently_swallowed():
    resp = response([{"error": "out of memory"}])
    with mock.patch("harness.llm._http_post", return_value=resp):
        with pytest.raises(LLMError, match="out of memory"):
            LLM(config()).complete([{"role": "user", "content": "hi"}])
    resp.close.assert_called_once()


def test_native_json_response_and_length_finish():
    resp = mock.Mock(status_code=200, headers={"content-type": "application/json"})
    resp.json.return_value = {"message": {"role": "assistant", "content": "Hi"},
                              "done": True, "done_reason": "length", "eval_count": 3}
    with mock.patch("harness.llm._http_post", return_value=resp):
        result = LLM(config()).complete([{"role": "user", "content": "hi"}])
    assert result["content"] == "Hi"
    assert result["finish_reason"] == "length"
    resp.close.assert_called_once()


def test_remote_cluster_keeps_openai_protocol():
    resp = mock.Mock(status_code=200, headers={"content-type": "application/json"})
    resp.json.return_value = {"choices": [{"message": {"content": "remote"}, "finish_reason": "stop"}]}
    with mock.patch("harness.cluster.pick_llm_node", return_value={"url": "http://192.168.1.5:1234/v1", "model": "remote"}), \
         mock.patch("harness.llm._http_post", return_value=resp) as post:
        assert LLM(config()).complete([{"role": "user", "content": "hi"}])["content"] == "remote"
    assert post.call_args.args[0] == "http://192.168.1.5:1234/v1/chat/completions"


def test_context_is_prepared_before_agent_compaction():
    old = [{"name": "test:latest", "context_length": 16384}]
    new = [{"name": "test:latest", "context_length": 32768}]
    with mock.patch.object(ollama_mgr, "list_models_and_ps", side_effect=[([], old), ([], new)]), \
         mock.patch.object(ollama_mgr, "load_model", return_value={"ok": True}) as load:
        assert LLM(config()).detect_context_length() == 32768
    load.assert_called_once()


def test_empty_cuda_directories_do_not_hide_available_vulkan(tmp_path):
    exe = tmp_path / "ollama.exe"
    exe.touch()
    lib = tmp_path / "lib" / "ollama"
    (lib / "cuda_v13").mkdir(parents=True)
    (lib / "vulkan").mkdir()
    (lib / "vulkan" / "ggml-vulkan.dll").touch()
    cfg = config()
    cfg["providers"]["ollama"]["exe"] = str(exe)
    with mock.patch.dict("os.environ", {}, clear=True):
        env = ollama_mgr.build_optimal_env(cfg)
    assert env["OLLAMA_VULKAN"] == "1"
    assert env["OLLAMA_CONTEXT_LENGTH"] == "32768"
