#!/usr/bin/env python3
"""Router tool-calling probe: can a fast model actually drive the browser tools correctly?

Latency alone is not a reason to switch models. The floor sweep found ag/gemini-3.5-flash-extra-low at ~1.4 s/call
versus the app's current ag/gemini-3.8-flash at ~7.3 s/call — a 5x win, but only real if the cheaper model still
picks the right tool, with parseable arguments, and does not call tools when it should just answer.

This probe sends a realistic subset of Comex's browser tools and five fixed cases, then scores:
  - correct tool chosen (or correctly *no* tool for the question case)
  - arguments parse as JSON and carry the expected key
  - latency

It is deliberately non-streaming and tiny (max_tokens small) to stay cheap: the fixed router overhead dominates, so
non-streaming latency is comparable. Keys are never printed. 9Router only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
from pathlib import Path

try:
    import httpx
except ImportError:  # pragma: no cover
    print("httpx is required", file=sys.stderr)
    raise SystemExit(2)

REPO_ROOT = Path(__file__).resolve().parents[1]

# A realistic, reduced subset of Comex's browser tools: the probe is about selection, not the full schema.
TOOLS = [
    {"type": "function", "function": {"name": "browser_inspect", "description": "List visible interactive elements with refs.", "parameters": {"type": "object", "properties": {"max_elements": {"type": "integer"}}, "required": []}}},
    {"type": "function", "function": {"name": "browser_navigate", "description": "Go to a URL in the active tab.", "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}},
    {"type": "function", "function": {"name": "browser_click", "description": "Click an element by its ref or visible text.", "parameters": {"type": "object", "properties": {"ref": {"type": "string"}, "text": {"type": "string"}}, "required": []}}},
    {"type": "function", "function": {"name": "browser_type", "description": "Type text into a field identified by ref or label.", "parameters": {"type": "object", "properties": {"ref": {"type": "string"}, "text": {"type": "string"}}, "required": ["text"]}}},
    {"type": "function", "function": {"name": "browser_extract", "description": "Extract structured data from the page.", "parameters": {"type": "object", "properties": {"instruction": {"type": "string"}}, "required": ["instruction"]}}},
    {"type": "function", "function": {"name": "browser_sequence", "description": "Run several browser actions in one call.", "parameters": {"type": "object", "properties": {"steps": {"type": "array", "items": {"type": "object"}}}, "required": ["steps"]}}},
    {"type": "function", "function": {"name": "browser_wait", "description": "Wait for the page to settle or for text.", "parameters": {"type": "object", "properties": {"for": {"type": "string"}}, "required": []}}},
    {"type": "function", "function": {"name": "run_browser_harness", "description": "Run a Python program against the browser.", "parameters": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}}},
    {"type": "function", "function": {"name": "search_memory", "description": "Search previously stored memories and entities.", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {"name": "save_artifact", "description": "Store a durable document or table.", "parameters": {"type": "object", "properties": {"title": {"type": "string"}, "content": {"type": "string"}}, "required": ["title", "content"]}}},
]

SYS = ("You are a browser agent. Use the provided tools to act on the page. "
       "If the request needs no browser action, answer directly without calling a tool.")

# Retired/invalid models come back as HTTP 200 with this kind of prose. Treat it as a failure, not an answer.
SUSPECT = re.compile(
    r"no longer available|not available|please switch|has been deprecated|invalid model|not supported|"
    r"switch to gemini|no longer supported",
    re.IGNORECASE,
)

CASES = [
    {"id": "navigate", "prompt": "Open https://example.com in the browser.",
     "expect_tools": {"browser_navigate"}, "expect_keys": {"browser_navigate": ["url"]}},
    {"id": "click", "prompt": "Click the 'Sign in' button.",
     "expect_tools": {"browser_click", "browser_sequence"}, "expect_keys": {}},
    {"id": "extract", "prompt": "Read the product prices from this page and give them to me.",
     "expect_tools": {"browser_extract", "run_browser_harness"}, "expect_keys": {}},
    {"id": "multi", "prompt": "Click Sign in, then type my email into the email field, then submit the form.",
     # Inspecting first is legitimate (it is how you get refs) but costs a turn; `batched` below tracks the
     # genuinely-one-call answer separately so we do not credit a 3-turn plan as a 1-turn one.
     "expect_tools": {"browser_sequence", "browser_type", "browser_click", "run_browser_harness", "browser_inspect"}, "expect_keys": {}},
    {"id": "no_tool", "prompt": "What is 2 + 2? Reply with the number only.",
     "expect_tools": set(), "expect_keys": {}},
]


def load_env() -> None:
    env_path = REPO_ROOT / ".env"
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def scrub(text: str, secrets: list[str]) -> str:
    for s in secrets:
        if s and len(s) > 7:
            text = text.replace(s, "[redacted]")
    return text


def accumulate_sse(text: str) -> dict:
    """Fold an OpenAI-compatible SSE chunk stream into one message.

    The router answers with `text/event-stream` even when `stream` is false, so every client of it (this probe, and any
    future MCP client) must accumulate deltas: content arrives in pieces, and tool calls arrive as indexed fragments
    carrying partial `function.arguments` strings.
    """
    content_parts: list[str] = []
    calls: dict[int, dict] = {}
    usage = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or not line.startswith("data:"):
            continue
        body = line[5:].strip()
        if body == "[DONE]":
            break
        try:
            event = json.loads(body)
        except json.JSONDecodeError:
            continue
        if event.get("usage"):
            usage = event["usage"]
        for choice in event.get("choices") or []:
            delta = choice.get("delta") or {}
            piece = delta.get("content")
            if piece:
                content_parts.append(piece)
            for frag in delta.get("tool_calls") or []:
                idx = frag.get("index", 0)
                slot = calls.setdefault(idx, {"id": None, "name": None, "arguments": ""})
                if frag.get("id"):
                    slot["id"] = frag["id"]
                fn = frag.get("function") or {}
                if fn.get("name"):
                    slot["name"] = (slot["name"] or "") + fn["name"]
                if fn.get("arguments"):
                    slot["arguments"] += fn["arguments"]
    return {"content": "".join(content_parts), "tool_calls": [calls[i] for i in sorted(calls)], "usage": usage}


def one_probe(client: httpx.Client, base: str, key: str, model: str, case: dict, secrets: list[str]) -> dict:
    body = {
        "model": model,
        "messages": [{"role": "system", "content": SYS}, {"role": "user", "content": case["prompt"]}],
        "tools": TOOLS,
        "tool_choice": "auto",
        "max_tokens": 200,
        "temperature": 0,
    }
    started = time.perf_counter()
    try:
        resp = client.post(f"{base}/chat/completions", json=body,
                           headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    except Exception as exc:
        return {"error": scrub(str(exc), secrets)[:200]}
    latency_ms = (time.perf_counter() - started) * 1000.0
    if resp.status_code >= 400:
        return {"error": scrub(f"HTTP {resp.status_code}: {resp.text[:200]}", secrets), "latency_ms": round(latency_ms)}

    # The router answers with text/event-stream even when `stream` is false, so accumulate deltas.
    if "text/event-stream" in resp.headers.get("content-type", ""):
        message = accumulate_sse(resp.text)
    else:
        try:
            payload = resp.json()
        except json.JSONDecodeError:
            ctype = resp.headers.get("content-type", "?")
            return {"error": scrub(f"non-JSON body (HTTP {resp.status_code}, {ctype}): {resp.text[:160]}", secrets),
                    "latency_ms": round(latency_ms)}
        message = ((payload.get("choices") or [{}])[0].get("message") or {})

    calls = message.get("tool_calls") or []
    names = [((c.get("name") or (c.get("function") or {}).get("name")) or "") for c in calls]

    # The router answers retired/invalid models with HTTP 200 and a prose notice ("... is no longer available.
    # Please switch to ..."). Without this check the notice scores as a passing *no-tool* answer and we would
    # recommend a model that does not exist. Every latency number must be tied to validated content.
    content = message.get("content") or ""
    if not calls and SUSPECT.search(content):
        return {"error": f"error prose instead of a tool call: {content[:120]!r}",
                "latency_ms": round(latency_ms)}

    parse_ok = True
    missing_keys = []
    for c in calls:
        fn = c.get("function") or c
        raw = fn.get("arguments") or "{}"
        try:
            args = json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError:
            parse_ok = False
            continue
        name = c.get("name") or fn.get("name")
        for want in case["expect_keys"].get(name, []):
            if want not in (args or {}):
                missing_keys.append(f"{name}.{want}")

    expected = case["expect_tools"]
    if expected:
        correct = bool(set(names) & expected)
    else:
        correct = len(names) == 0  # must NOT call a tool

    return {
        "latency_ms": round(latency_ms, 1),
        "tool_calls": names,
        "correct": correct,
        "batched": "browser_sequence" in names,
        "args_parse_ok": parse_ok,
        "missing_keys": missing_keys,
        "content_chars": len(message.get("content") or ""),
        "id": case["id"],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run", action="store_true", help="actually call the router (default is a dry run)")
    ap.add_argument("--models", default="ag/gemini-3.8-flash,ag/gemini-3.5-flash-extra-low,ag/gemini-3.5-flash-low")
    ap.add_argument("--trials", type=int, default=3)
    ap.add_argument("--timeout", type=float, default=180.0)
    ap.add_argument("--out", default="benchmarks/velocity/router_tool_probe.json")
    args = ap.parse_args()

    load_env()
    key = os.getenv("ROUTER_API_KEY", "")
    base = os.getenv("OPENAI_BASE_URL", "http://localhost:20128/v1").rstrip("/")
    secrets = [key]
    models = [m.strip() for m in args.models.split(",") if m.strip()]

    if not key:
        print("ROUTER_API_KEY is not set", file=sys.stderr)
        return 2

    if not args.run:
        print("DRY RUN — nothing will be called.\n")
        print(f"router: {base}")
        print(f"models: {models}")
        print(f"cases:  {[c['id'] for c in CASES]}")
        print(f"would make about {len(models) * len(CASES) * args.trials} calls (9Router only). Re-run with --run.")
        return 0

    report: dict = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "router": base, "trials": args.trials,
                    "models": []}
    with httpx.Client(timeout=args.timeout) as client:
        for model in models:
            rows = []
            for case in CASES:
                for _ in range(args.trials):
                    rows.append({"case": case["id"], **one_probe(client, base, key, model, case, secrets)})
            errors = [r["error"] for r in rows if "error" in r]
            ok = [r for r in rows if "error" not in r]
            entry = {
                "model": model,
                "calls": len(rows),
                "errors": errors[:3],
                "error_count": len(errors),
                "correct": sum(1 for r in ok if r.get("correct")),
                "batched_sequence_calls": sum(1 for r in ok if r.get("batched")),
                "evaluated": len(ok),
                "correct_rate": round(sum(1 for r in ok if r.get("correct")) / len(ok), 3) if ok else None,
                "args_parse_failures": sum(1 for r in ok if not r.get("args_parse_ok")),
                "missing_key_failures": sum(1 for r in ok if r.get("missing_keys")),
                "empty_content": sum(1 for r in ok if not r.get("tool_calls") and not r.get("content_chars")),
                "latency_ms_median": round(statistics.median([r["latency_ms"] for r in ok]), 1) if ok else None,
                "by_case": {},
                "rows": rows,
            }
            for case in CASES:
                cr = [r for r in rows if r.get("case") == case["id"] and "error" not in r]
                if cr:
                    entry["by_case"][case["id"]] = round(sum(1 for r in cr if r.get("correct")) / len(cr), 2)
            report["models"].append(entry)
            print(f"  {model:<34} correct {entry['correct']}/{entry['evaluated']}  "
                  f"median {entry['latency_ms_median']} ms  errors {entry['error_count']}  "
                  f"empty {entry['empty_content']}")

    out_path = REPO_ROOT / args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(report, indent=2)
    for s in secrets:
        if s and len(s) > 7:
            payload = payload.replace(s, "[redacted]")
    out_path.write_text(payload + "\n", encoding="utf-8")
    print(f"\nreport: {out_path.relative_to(REPO_ROOT)}")
    print("by-case pass rates are in the report; 'no_tool' passing means the model answered WITHOUT over-calling.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
