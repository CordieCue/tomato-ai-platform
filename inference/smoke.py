"""Probe the two local OpenAI-compatible upstreams without involving the platform."""

import argparse
import json
from urllib.request import Request, urlopen

PROVIDERS = {
    "llama": ("http://127.0.0.1:11435/v1", "qwen3-1.7b"),
    "ollama": ("http://127.0.0.1:11436/v1", "qwen2.5:1.5b"),
}
TOOL = {
    "type": "function",
    "function": {
        "name": "get_order",
        "description": "Look up an order by ID.",
        "parameters": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}},
            "required": ["order_id"],
        },
    },
}


def complete(url: str, **body):
    data = json.dumps({"temperature": 0, "max_tokens": 128, **body}).encode()
    request = Request(url + "/chat/completions", data, {"Content-Type": "application/json"})  # noqa: S310
    return urlopen(request, timeout=120)  # noqa: S310


def smoke(provider: str):
    url, model = PROVIDERS[provider]
    history = [
        {"role": "system", "content": "Call get_order to look up each order. Use its exact ID."},
        {"role": "user", "content": "Look up order T123. What is its delivery status?"},
    ]
    call_id = name = args = ""
    usage = None
    with complete(
        url,
        model=model,
        messages=history,
        tools=[TOOL],
        stream=True,
        stream_options={"include_usage": True},
    ) as response:
        for line in response:
            if not line.startswith(b"data:"):
                continue
            event = line[5:].strip()
            if event == b"[DONE]":
                break
            chunk = json.loads(event)
            usage = chunk.get("usage") or usage
            for choice in chunk["choices"]:
                for call in choice["delta"].get("tool_calls", []):
                    call_id = call.get("id") or call_id
                    function = call.get("function", {})
                    name += function.get("name") or ""
                    args += function.get("arguments") or ""
        else:
            raise RuntimeError("stream closed before [DONE]")
    if not call_id or name != "get_order" or json.loads(args) != {"order_id": "T123"}:
        raise RuntimeError(f"unexpected tool call: {call_id=} {name=} {args=}")
    if not usage or usage["completion_tokens"] < 1 or usage["prompt_tokens"] < 1:
        raise RuntimeError(f"missing stream usage: {usage}")
    call = {"id": call_id, "type": "function", "function": {"name": name, "arguments": args}}
    history.extend([
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": call_id, "content": '{"status":"delivered"}'},
    ])
    with complete(url, model=model, messages=history) as response:
        result = json.load(response)
    answer = result["choices"][0]["message"]["content"]
    if "deliver" not in answer.lower() or result["usage"]["total_tokens"] <= 0:
        raise RuntimeError(f"unexpected follow-up: {result}")
    print(json.dumps({"provider": provider, "model": model, "call": call, "usage": usage,
                      "follow_up": answer, "follow_up_usage": result["usage"]}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", nargs="?", choices=PROVIDERS)
    name = parser.parse_args().provider
    for provider in [name] if name else PROVIDERS:
        smoke(provider)
