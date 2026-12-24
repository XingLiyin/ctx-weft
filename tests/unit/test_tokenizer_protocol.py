"""LLMClient.tokenizer 硬契约：三 adapter + _FixedModelClient 符合性；count_tokens 已删。"""
from __future__ import annotations

import pytest

from ctx_weft.core.utils.estimate import estimate_message_tokens
from ctx_weft.protocols.llm import LLMClient, LLMMessage, LLMStreamResult, Tokenizer, ToolCall
from ctx_weft.providers.llm.adapters.anthropic import AnthropicAdapter
from ctx_weft.providers.llm.adapters.mock import MockLLMAdapter, MockResponse
from ctx_weft.providers.llm.adapters.openai import OpenAIAdapter
from ctx_weft.providers.llm.adapters.openai_compatible import OpenAICompatibleAdapter
from ctx_weft.providers.llm.provider import _FixedModelClient


def test_adapters_expose_tokenizer():
    for client in (
        OpenAICompatibleAdapter(api_key="k", model="m"),
        AnthropicAdapter(api_key="k", model="m"),
        MockLLMAdapter(responses=[]),
    ):
        assert isinstance(client.tokenizer, Tokenizer)


@pytest.mark.parametrize("adapter, replay", [
    (OpenAICompatibleAdapter, "visible and private"),
    (OpenAIAdapter, None),
    (AnthropicAdapter, "visible"),
])
async def test_continuation_counts_only_replayed_reasoning_and_each_message_once(adapter, replay):
    client = adapter(api_key="k", model="m")
    try:
        tokenizer = client.tokenizer
        call = ToolCall(id="t", name="write", arguments={"content": "large payload"})
        response = LLMStreamResult(
            text="working", reasoning="visible and private", tool_calls=(call,),
            provider_state={"anthropic": {"thinking_blocks": [
                {"type": "thinking", "thinking": "visible", "signature": "sig"}
            ]}},
        )
        appended = [LLMMessage("tool", "written", tool_call_id="t"), LLMMessage("user", "continue")]
        assistant = LLMMessage(
            "assistant", "working", reasoning_content=replay,
            tool_calls=[{"id": "t", "name": "write", "arguments": call.arguments}],
        )
        expected = sum(estimate_message_tokens(m, tokenizer.count) for m in [assistant, *appended])
        assert tokenizer.count_continuation(response, appended) == expected
        with pytest.raises(ValueError, match="user and tool"):
            tokenizer.count_continuation(response, [assistant, *appended])
        with pytest.raises(TypeError, match="LLMStreamResult"):
            tokenizer.count_continuation(None, appended)
    finally:
        if isinstance(client, OpenAIAdapter):
            await client.aclose()
        else:
            await client._client.aclose()


def test_tokenizer_per_model_isolated():
    adapter = OpenAICompatibleAdapter(api_key="k", model="m1")
    t1 = adapter.tokenizer_for("m1")
    t2 = adapter.tokenizer_for("m2")
    assert t1 is not t2
    assert adapter.tokenizer_for("m1") is t1        # 同 model 稳定同一实例
    t1.observe(1000, 2000)
    assert t1.factor != t2.factor                   # 各学各的


def test_fixed_model_client_binds_model_tokenizer():
    adapter = MockLLMAdapter(responses=[])
    client = _FixedModelClient(adapter, "mx", context_limit=100_000, output_reserve=4096)
    assert client.tokenizer is adapter.tokenizer_for("mx")


def test_count_tokens_removed_from_protocol():
    assert not hasattr(LLMClient, "count_tokens")


async def test_mock_usage_via_own_tokenizer():
    adapter = MockLLMAdapter(responses=[MockResponse(text="ok")])
    from ctx_weft.protocols import LLMMessage, LLMRequest
    req = LLMRequest(model="mock", system="SYS",
                     messages=[LLMMessage(role="user", content="hello world")])
    usage = None
    async for ch in adapter.complete(req):
        if ch.kind == "usage":
            usage = ch.usage
    expected = adapter.tokenizer.count("SYS" + "\n".join(["hello world"]))
    assert usage.prompt_tokens == expected


async def test_mock_usage_buckets_by_request_model_not_own_tokenizer():
    # _FixedModelClient(adapter, "mx") 路径下 core 用 "mx" 桶取估算；usage 生成必须走同一
    # 桶（request.model="mx"），否则 mock 自洽承诺在 provider 路径破（Minor）。
    adapter = MockLLMAdapter(responses=[MockResponse(text="ok")])
    from ctx_weft.protocols import LLMMessage, LLMRequest
    req = LLMRequest(model="mx", system="SYS",
                      messages=[LLMMessage(role="user", content="hello world")])
    # 先让 "mx" 桶学到不同于默认 "mock" 桶的校准因子，制造分桶错位若存在即可暴露的场景。
    adapter.tokenizer_for("mx").observe(1000, 2000)
    usage = None
    async for ch in adapter.complete(req):
        if ch.kind == "usage":
            usage = ch.usage
    expected = adapter.tokenizer_for("mx").count("SYS" + "\n".join(["hello world"]))
    assert usage.prompt_tokens == expected
