"""--geminiweb transport: Gemini 3 thought signatures survive a LangChain tool round trip, and Google's error bodies
(JSON lists) reach the OpenAI client as real HTTP errors instead of crashing the transport. No network: fake server."""
import asyncio
import json

import httpx
import openai
from langchain_core.messages import HumanMessage, ToolMessage
from langchain_openai import ChatOpenAI

import agent_service as a

SIGNATURE = {"google": {"thought_signature": "sig-abc"}}


def _reply(message):
    return {"id": "x", "object": "chat.completion", "created": 0, "model": "m",
            "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}


def _llm(handler):
    transport = a._GeminiSignatureTransport(httpx.MockTransport(handler))
    return ChatOpenAI(model="m", base_url="https://fake.test/v1", api_key="k", max_retries=1,
                      http_async_client=httpx.AsyncClient(transport=transport))


def test_signature_is_sent_back_with_its_tool_call():
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        if len(seen) == 1:
            return httpx.Response(200, json=_reply({"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_1", "type": "function", "extra_content": SIGNATURE,
                "function": {"name": "nav", "arguments": "{\"url\": \"https://a.test\"}"}}]}))
        return httpx.Response(200, json=_reply({"role": "assistant", "content": "done"}))

    async def run():
        llm = _llm(handler)
        first = await llm.ainvoke([HumanMessage(content="go")])
        return await llm.ainvoke([HumanMessage(content="go"), first,
                                  ToolMessage(content="ok", tool_call_id=first.tool_calls[0]["id"])])

    assert asyncio.run(run()).content == "done"
    sent = [m for m in seen[1]["messages"] if m.get("tool_calls")][0]["tool_calls"][0]
    assert sent["extra_content"] == SIGNATURE


def test_google_error_list_body_is_retried_not_a_connection_error():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": "0"},
                                  json=[{"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}}])
        return httpx.Response(200, json=_reply({"role": "assistant", "content": "ok"}))

    assert asyncio.run(_llm(handler).ainvoke([HumanMessage(content="hi")])).content == "ok"
    assert len(calls) == 2


def test_persistent_rate_limit_is_reported_as_rate_limit():
    def handler(request):
        return httpx.Response(429, headers={"retry-after": "0"},
                              json=[{"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}}])

    try:
        asyncio.run(_llm(handler).ainvoke([HumanMessage(content="hi")]))
    except openai.RateLimitError:
        return
    raise AssertionError("expected openai.RateLimitError")
