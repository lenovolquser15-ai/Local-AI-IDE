"""Translate the harness chat format to Ollama's native API (which accepts options)."""
import json


def chat_payload(body):
    messages = []
    tool_names = {}
    for source in body.get("messages") or []:
        msg = {"role": source["role"], "content": ""}
        content = source.get("content") or ""
        if isinstance(content, str):
            msg["content"] = content
        else:
            text, images = [], []
            for part in content:
                if part.get("type") == "text":
                    text.append(part.get("text") or "")
                elif part.get("type") == "image_url":
                    image = part.get("image_url") or {}
                    url = image.get("url", "") if isinstance(image, dict) else image
                    if not url.startswith("data:image/") or ";base64," not in url:
                        raise ValueError("Ollama принимает изображения как base64 data URL")
                    images.append(url.split(";base64,", 1)[1])
                else:
                    raise ValueError("Неподдерживаемый тип сообщения Ollama")
            msg["content"] = "\n".join(text)
            if images:
                msg["images"] = images
        reasoning = source.get("reasoning") or source.get("reasoning_content")
        if reasoning:
            msg["thinking"] = reasoning
        for call in source.get("tool_calls") or []:
            fn = call.get("function") or {}
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                args = json.loads(args)
            if not isinstance(args, dict):
                raise ValueError("Аргументы инструмента Ollama должны быть объектом")
            name = fn.get("name") or ""
            call_id = call.get("id") or ""
            tool_names[call_id] = name
            msg.setdefault("tool_calls", []).append({
                "id": call_id, "type": "function",
                "function": {"name": name, "arguments": args},
            })
        if source["role"] == "tool":
            msg["tool_call_id"] = source.get("tool_call_id") or ""
            msg["tool_name"] = source.get("name") or tool_names.get(msg["tool_call_id"], "")
        messages.append(msg)
    options = dict(body.get("options") or {})
    options["temperature"] = body.get("temperature", 0.4)
    options["num_predict"] = body.get("max_tokens", 1500)
    payload = {
        "model": body["model"], "messages": messages,
        "stream": bool(body.get("stream")), "options": options,
        "keep_alive": body.get("keep_alive", "15m"),
    }
    if body.get("tools"):
        payload["tools"] = body["tools"]
    return payload


def response_chunk(item, index_offset=0):
    """Normalize a native NDJSON response to the harness's existing stream parser."""
    if item.get("error"):
        raise ValueError(str(item["error"]))
    msg = item.get("message") or {}
    calls = []
    for index, call in enumerate(msg.get("tool_calls") or []):
        fn = call.get("function") or {}
        args = fn.get("arguments") or {}
        calls.append({
            "index": index_offset + index,
            "id": call.get("id") or "call_%d" % (index_offset + index),
            "type": "function",
            "function": {"name": fn.get("name") or "",
                         "arguments": args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)},
        })
    delta = {"content": msg.get("content") or "", "tool_calls": calls,
             "reasoning": msg.get("thinking") or ""}
    reason = item.get("done_reason") or "stop" if item.get("done") else ""
    if reason == "stop" and (calls or index_offset):
        reason = "tool_calls"
    chunk = {"choices": [{"delta": delta, "finish_reason": reason}]}
    if item.get("done"):
        prompt = int(item.get("prompt_eval_count") or 0)
        output = int(item.get("eval_count") or 0)
        chunk["usage"] = {"prompt_tokens": prompt, "completion_tokens": output,
                          "total_tokens": prompt + output}
    return chunk


def completion_payload(item):
    chunk = response_chunk(item)
    choice = chunk["choices"][0]
    msg = dict(choice["delta"], role="assistant")
    for call in msg["tool_calls"]:
        call.pop("index", None)
    return {"choices": [{"message": msg, "finish_reason": choice["finish_reason"]}],
            "usage": chunk.get("usage") or {}}
