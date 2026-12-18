"""Repeatable local-only LM Studio streaming benchmark (no user chat data)."""
import argparse
import json
from pathlib import Path
import statistics
import time

import requests


PROMPT = (
    "Write a detailed technical explanation of how a CPU and a GPU cooperate "
    "during local language model inference. Include memory bandwidth, the KV "
    "cache, prompt processing and token generation. Write at least 700 words."
)


def measure(base_url, model, max_tokens):
    start = time.perf_counter()
    first = None
    last = None
    usage = {}
    chunks = 0
    body = {
        "model": model,
        "messages": [{"role": "user", "content": PROMPT}],
        "max_tokens": max_tokens,
        "temperature": 0,
        "seed": 42,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    # Ignore system proxies: this tool deliberately talks only to a local server.
    with requests.Session() as client:
        client.trust_env = False
        with client.post(base_url.rstrip("/") + "/chat/completions", json=body,
                         stream=True, timeout=(5, 180), allow_redirects=False) as response:
            response.raise_for_status()
            for line in response.iter_lines(chunk_size=1):
                if not line.startswith(b"data:"):
                    continue
                raw = line[5:].strip()
                if raw == b"[DONE]":
                    break
                item = json.loads(raw)
                usage.update(item.get("usage") or {})
                choices = item.get("choices") or []
                delta = choices[0].get("delta", {}) if choices else {}
                if delta.get("content") or delta.get("reasoning_content"):
                    now = time.perf_counter()
                    if first is None:
                        first = now
                    last = now
                    chunks += 1
    elapsed = time.perf_counter() - start
    tokens = usage.get("completion_tokens")
    gen = last - first if first is not None and last is not None else 0
    return {
        "ttft_s": round(first - start, 4) if first is not None else None,
        "elapsed_s": round(elapsed, 4),
        "completion_tokens": tokens,
        "prompt_tokens": usage.get("prompt_tokens"),
        "decode_tps": round((tokens - 1) / gen, 2) if tokens and gen > 0 else None,
        "end_to_end_tps": round(tokens / elapsed, 2) if tokens else None,
        "content_chunks": chunks,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:1234/v1")
    parser.add_argument("--model", required=True)
    parser.add_argument("--label", default="current")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--tokens", type=int, default=256)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    from urllib.parse import urlsplit
    if urlsplit(args.base_url).hostname not in ("127.0.0.1", "localhost", "::1"):
        parser.error("Only loopback endpoints are allowed.")
    if not 1 <= args.runs <= 20 or not 32 <= args.tokens <= 2048:
        parser.error("Use 1..20 runs and 32..2048 tokens.")
    warmup = measure(args.base_url, args.model, 32)
    runs = [measure(args.base_url, args.model, args.tokens) for _ in range(args.runs)]
    tps = [r["decode_tps"] for r in runs if r["decode_tps"] is not None]
    result = {"label": args.label, "model": args.model, "warmup": warmup, "runs": runs,
              "median_decode_tps": round(statistics.median(tps), 2) if tps else None}
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
