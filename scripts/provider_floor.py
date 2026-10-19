#!/usr/bin/env python3
"""Provider floor benchmark (Velocity Plan v2, phase V0).

Answers one question: on the *same* task shape, what does one model call actually cost, end to end, per provider?
The plan's whole design assumed 3.3-4.7 s per call; the vault records a measured spread of 0.23 s to 4.7 s across
providers. This script reproduces that spread and splits the cost into the two parts that behave differently:

    ttft_ms     queueing + prefill + time to the first token (grows with prompt length)
    decode_ms   ttft -> last token (grows with output length, at a fixed tokens/second)

It is deliberately stdlib + httpx only, calls no Comex code, runs no browser, and writes nothing into the app's
databases. API keys are read from the environment / .env and are never printed, logged or written to the report.

Usage:
    python3 scripts/provider_floor.py                 # dry run: shows what would be measured, calls nothing
    python3 scripts/provider_floor.py --run           # measure small + medium prompts
    python3 scripts/provider_floor.py --run --large   # add the 43k-token prompt (costs more, Groq will refuse it)
    python3 scripts/provider_floor.py --run --trials 5 --json
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path

try:
    import httpx
except ImportError:  # pragma: no cover - the venv always has httpx
    print("httpx is required (it is already in requirements.txt)", file=sys.stderr)
    raise SystemExit(2)

REPO_ROOT = Path(__file__).resolve().parents[1]

# Same endpoints and env var names agent_service.py uses, so the numbers describe the real paths.
PROVIDERS = [
    {
        "name": "router",
        "base_url_env": "OPENAI_BASE_URL",
        "base_url": "http://localhost:20128/v1",
        "key_env": "ROUTER_API_KEY",
        "model_env": "MODEL_NAME",
        "model": "ag/gemini-3.8-flash",
    },
    {
        "name": "gemini-direct",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "key_env": "GEMINI_API_KEY",
        "model_env": "GEMINI_WEB_MODEL",
        "model": "gemini-3.8-flash",
    },
    {
        "name": "groq",
        "base_url": "https://api.groq.com/openai/v1",
        "key_env": "GROQ_API_KEY",
        "model_env": "GROQ_MODEL",
        "model": "qwen/qwen3.8-27b",
    },
    {
        "name": "mistral",
        "base_url": "https://api.mistral.ai/v1",
        "key_env": "MISTRAL_API_KEY",
        "model_env": "MISTRAL_MODEL",
        "model": "ministral-8b-latest",
    },
]

# Approximate token counts; the filler is prose-like so tokenisers behave normally rather than seeing one long word.
SIZES = {"small": 200, "medium": 4700, "large": 43000}
CHARS_PER_TOKEN = 4
MAX_OUTPUT_TOKENS = 256
# A fixed, long-ish answer so decode rate is measured over many deltas rather than one.
ANSWER_INSTRUCTION = "\n\nAnswer with about 60 short words explaining what a web browser does. No preamble."


def load_env() -> None:
    """.env first, real environment wins (same precedence as load_dotenv)."""
    env_path = REPO_ROOT / ".env"
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def filler(tokens: int) -> str:
    """A deterministic prompt of roughly `tokens` tokens with a measurable, stable shape."""
    words = ("the agent reads a page, decides what to click, and verifies the effect before moving on".split())
    out = []
    target_chars = tokens * CHARS_PER_TOKEN
    n = 0
    i = 0
    while n < target_chars:
        w = words[i % len(words)]
        out.append(w)
        n += len(w) + 1
        i += 1
    return " ".join(out)


def scrub(text: str, secrets: list[str]) -> str:
    """Never let a key reach stdout or the report, even inside a provider's error body."""
    for s in secrets:
        if s and len(s) > 7:
            text = text.replace(s, "[redacted]")
    return text


def one_call(client: httpx.Client, provider: dict, secrets: list[str], prompt_tokens: int) -> dict:
    """One streamed call. Returns ttft_ms, total_ms, output tokens, and any error."""
    base = os.getenv(provider.get("base_url_env") or "", provider.get("base_url") or "http://localhost:20128/v1").rstrip("/")
    url = f"{base}/chat/completions"
    model = os.getenv(provider.get("model_env") or "", provider.get("model") or "")
    key = os.getenv(provider["key_env"], "")
    prompt = filler(prompt_tokens)

    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt + ANSWER_INSTRUCTION}],
        "max_tokens": MAX_OUTPUT_TOKENS,
        "temperature": 0,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    started = time.perf_counter()
    ttft_ms = None
    chunks = 0
    usage_out = None
    usage_in = None

    def attempt(payload: dict):
        nonlocal ttft_ms, chunks, usage_out, usage_in
        with client.stream("POST", url, json=payload, headers=headers) as resp:
            if resp.status_code >= 400:
                detail = scrub(resp.read().decode("utf-8", "replace")[:400], secrets)
                raise RuntimeError(f"HTTP {resp.status_code}: {detail}")
            for line in resp.iter_lines():
                if not line:
                    continue
                if line.startswith("data: "):
                    line = line[6:]
                if line.strip() == "[DONE]":
                    break
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if event.get("usage"):
                    usage_out = event["usage"].get("completion_tokens", usage_out)
                    usage_in = event["usage"].get("prompt_tokens", usage_in)
                for choice in event.get("choices") or []:
                    piece = (choice.get("delta") or {}).get("content")
                    if piece:
                        if ttft_ms is None:
                            ttft_ms = (time.perf_counter() - started) * 1000.0
                        chunks += 1

    try:
        attempt(body)
    except RuntimeError as exc:
        # Some OpenAI-compatible endpoints reject stream_options; retry once without it rather than losing the row.
        if "stream_options" in str(exc):
            body.pop("stream_options", None)
            ttft_ms = None
            chunks = 0
            try:
                attempt(body)
            except Exception as exc2:
                return {"error": scrub(str(exc2), secrets)[:300]}
        else:
            return {"error": str(exc)[:300]}
    except Exception as exc:
        return {"error": scrub(str(exc), secrets)[:300]}

    total_ms = (time.perf_counter() - started) * 1000.0
    decode_ms = (total_ms - ttft_ms) if ttft_ms is not None else None
    rate = (chunks / (decode_ms / 1000.0)) if (decode_ms and decode_ms > 0 and chunks) else None
    return {
        "ttft_ms": round(ttft_ms, 1) if ttft_ms is not None else None,
        "total_ms": round(total_ms, 1),
        "decode_ms": round(decode_ms, 1) if decode_ms is not None else None,
        "chunks": chunks,
        "prompt_tokens_reported": usage_in,
        "output_tokens_reported": usage_out,
        "decode_tokens_per_s": round(rate, 1) if rate else None,
    }


def summarise(trials: list[dict]) -> dict:
    """Aggregate consistently: ttft/decode only over trials that produced content, and say how many that was.

    Mixing denominators here produced an impossible row (ttft median > total median) in the first run, because a
    provider that streams no content still costs wall time. A call with no content is a result, not a missing datum.
    """
    ok = [t for t in trials if "error" not in t]
    errors = [t["error"] for t in trials if "error" in t]
    with_content = [t for t in ok if t.get("chunks")]
    row: dict = {"trials": len(trials), "errors": errors,
                 "content_trials": len(with_content), "empty_trials": len(ok) - len(with_content)}
    if ok:
        totals = [t["total_ms"] for t in ok]
        row["total_ms"] = round(statistics.median(totals), 1)
        row["total_ms_min"] = round(min(totals), 1)
        row["total_ms_max"] = round(max(totals), 1)
    if with_content:
        for field in ("ttft_ms", "decode_ms", "decode_tokens_per_s", "total_ms"):
            vals = [t[field] for t in with_content if t.get(field) is not None]
            if vals:
                row[field if field != "total_ms" else "content_total_ms"] = round(statistics.median(vals), 1)
    out_tokens = [t["output_tokens_reported"] for t in ok if t.get("output_tokens_reported")]
    if out_tokens:
        row["output_tokens_median"] = statistics.median(out_tokens)
    return row


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run", action="store_true", help="actually make model calls (default is a dry run)")
    ap.add_argument("--large", action="store_true", help="also measure the 43k-token prompt")
    ap.add_argument("--sizes", default="small,medium", help="comma list from: " + ", ".join(SIZES))
    ap.add_argument("--trials", type=int, default=3)
    ap.add_argument("--providers", default="", help="comma list to restrict, e.g. router,mistral")
    ap.add_argument("--model-sweep", default="",
                    help="comma list of model ids to try through the router (9Router only), e.g. ag/gemini-3.5-flash-extra-low,gc/gemini-2.5-flash-lite")
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--json", action="store_true", help="print the report as JSON")
    ap.add_argument("--out", default="benchmarks/velocity/provider_floor.json")
    args = ap.parse_args()

    load_env()
    secrets = [os.getenv(p["key_env"], "") for p in PROVIDERS]

    wanted = [s.strip() for s in args.sizes.split(",") if s.strip() in SIZES]
    if args.large and "large" not in wanted:
        wanted.append("large")
    if not wanted:
        print("no valid sizes", file=sys.stderr)
        return 2

    chosen = PROVIDERS
    if args.providers:
        names = {n.strip() for n in args.providers.split(",")}
        chosen = [p for p in PROVIDERS if p["name"] in names]
    if args.model_sweep:
        # Same router, different routed model: still 9Router only, and on this router the model is the biggest knob.
        chosen = [{"name": f"router/{m.strip()}", "base_url_env": "OPENAI_BASE_URL",
                   "key_env": "ROUTER_API_KEY", "model": m.strip()}
                  for m in args.model_sweep.split(",") if m.strip()]

    available = []
    for p in chosen:
        has_key = bool(os.getenv(p["key_env"], ""))
        available.append((p, has_key))

    if not args.run:
        print("DRY RUN — nothing will be called. Providers and whether a key is present (values are never shown):\n")
        for p, has_key in available:
            base = os.getenv(p.get("base_url_env") or "", p.get("base_url") or "")
            model = os.getenv(p.get("model_env") or "", p.get("model") or "")
            print(f"  {p['name']:<14} key: {'present' if has_key else 'MISSING':<8} model: {model:<26} {base}")
        total = len(wanted) * args.trials * len(available)
        print(f"\nWould make about {total} streamed calls: sizes {wanted} x {args.trials} trials "
              f"x {len(available)} providers, max_tokens={MAX_OUTPUT_TOKENS}.")
        print("Note: Groq's per-minute token cap makes the large prompt fail with 413/429 — that is a result, not a bug.")
        print("Re-run with --run to measure.")
        return 0

    missing = [p["name"] for p, has_key in available if not has_key]
    if missing:
        print(f"skipping providers with no key: {', '.join(missing)}", file=sys.stderr)

    report: dict = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "max_output_tokens": MAX_OUTPUT_TOKENS,
                    "trials": args.trials, "results": []}

    with httpx.Client(timeout=args.timeout) as client:
        for p, has_key in available:
            if not has_key:
                continue
            model = os.getenv(p.get("model_env") or "", p.get("model") or "")
            for size in wanted:
                trials = []
                for _ in range(args.trials):
                    trials.append(one_call(client, p, secrets, SIZES[size]))
                row = {"provider": p["name"], "model": model, "size": size,
                       "prompt_tokens_approx": SIZES[size], "trials_detail": trials, **summarise(trials)}
                report["results"].append(row)
                if not args.json:
                    if row.get("errors") and "total_ms" not in row:
                        print(f"  {p['name']:<14} {size:<7} FAILED: {row['errors'][0][:110]}")
                    else:
                        print(f"  {p['name']:<14} {size:<7} total {row.get('total_ms')} ms   "
                              f"ttft {row.get('ttft_ms')} ms   decode {row.get('decode_tokens_per_s')} tok/s")
                        if row.get("empty_trials"):
                            print(f"  {'':<14} {size:<7} {row['empty_trials']}/{row['trials']} calls returned "
                                  f"NO content (still cost {row.get('total_ms')} ms)")
                        if row.get("errors"):
                            print(f"  {'':<14} {size:<7} ({len(row['errors'])}/{row['trials']} trials failed)")

    out_path = REPO_ROOT / args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(report, indent=2)
    # Belt and braces: nothing that looks like a credential goes into the report file either.
    for s in secrets:
        if s and len(s) > 7:
            payload = payload.replace(s, "[redacted]")
    out_path.write_text(payload + "\n", encoding="utf-8")

    if args.json:
        print(payload)
    else:
        print(f"\nreport: {out_path.relative_to(REPO_ROOT)}")
        # Quick read-out: the floor per size, fastest first.
        for size in wanted:
            rows = [r for r in report["results"] if r["size"] == size and r.get("total_ms")]
            rows.sort(key=lambda r: r["total_ms"])
            if rows:
                fastest = " · ".join(f"{r['provider']} {r['total_ms']:.0f} ms" for r in rows)
                print(f"  {size:<7} floor: {fastest}")
        print("\nread it as: total is the honest per-call floor. ttft is prefill+queue. Decode tok/s is unreliable here:")
        print("these endpoints deliver content in a few large bursts, so the number reflects batching, not generation speed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
