import json
import urllib.error
import urllib.request
from typing import Any

from . import config


def chat(messages, tools=None, tool_choice=None, max_tokens=256,
         base_url=None, timeout=60, extra=None):
    """One chat call to /v1/chat/completions. `base_url=None` resolves from
    config.PORT (single source of truth: a bare call must not be pinned to a
    hardcoded port — it already diverged once and talked to the wrong server);
    the Strata path passes its own URL explicitly. `extra` overwrites/adds body
    fields (see config.thinking_body: disable the thinking chain so tasks are
    measured under the same conditions)."""
    if base_url is None:
        base_url = f"http://127.0.0.1:{config.PORT}"
    body = {"messages": messages, "max_tokens": max_tokens,
            "temperature": config.TEMPERATURE, "seed": config.SEED}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = tool_choice or "auto"
    if extra:
        body.update(extra)
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(f"{base_url}/v1/chat/completions", data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def parse_timings(resp: dict[str, Any]) -> dict[str, float | None] | None:
    t = (resp or {}).get("timings") or {}
    if not t:
        return None
    tps = t.get("predicted_per_second")
    if tps is None:
        n = t.get("predicted_n") or (resp.get("usage", {}) or {}).get("completion_tokens") or 0
        ms = t.get("predicted_ms") or 0
        tps = (n / (ms / 1000.0)) if (n and ms) else None
    ptps = t.get("prompt_per_second")
    p_ms = t.get("prompt_ms")
    c_ms = t.get("predicted_ms")
    return {"gen_tps": tps, "prompt_tps": ptps,
            "prompt_ms": p_ms, "completion_ms": c_ms, "total_ms": p_ms + c_ms if p_ms and c_ms else None}


def parse_usage(resp: dict[str, Any]) -> int | None:
    """Tokens SENT per call (in_tokens, context receipts R1): usage.prompt_tokens
    when the server reports usage; derived from the timings when it does not
    (prompt_tps * prompt_ms / 1000 ~= prompt_n — the same trade parse_timings makes
    for predicted_n); None when neither source is present."""
    n = ((resp or {}).get("usage") or {}).get("prompt_tokens")
    if n:
        return int(n)
    t = (resp or {}).get("timings") or {}
    ptps, p_ms = t.get("prompt_per_second"), t.get("prompt_ms")
    if ptps and p_ms:
        return round(ptps * p_ms / 1000.0)
    return None


def extract_tool_call(resp: dict[str, Any]) -> dict[str, Any] | None:
    try:
        m = resp["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return None
    tcs = m.get("tool_calls") or []
    fr = (resp.get("choices", [{}])[0]).get("finish_reason")
    if not tcs and fr != "tool_calls":
        return None
    if not tcs:
        return None
    fn = tcs[0].get("function", tcs[0])
    args = fn.get("arguments")
    try:
        args_parsed = json.loads(args) if isinstance(args, str) else args
    except ValueError:                 # JSONDecodeError is a ValueError
        args_parsed = None
    return {"name": fn.get("name"), "arguments": args_parsed}


def first_text(resp):
    try:
        return resp["choices"][0]["message"].get("content") or ""
    except (KeyError, IndexError, TypeError):
        return ""
