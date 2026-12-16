"""测试共享辅助：测试用协议配置、剧本化假传输层与 JSON 文件助手。

conftest 只保留 fixture 与隔离逻辑；跨文件复制的构造器放这里。
默认配置仍指向本地 DGX 端点，但测试已不再真实联网——LLM 调用一律走
``ScriptedTransport``（见文件后半），配置仅用于构造协议/模型对象。
"""

from __future__ import annotations

import json
from typing import Any

from core.config import (
    AgentConfig,
    Config,
    ModelSpec,
    ProviderConfig,
    SystemConfig,
)

# ── DGX 本地 LLM 端点（同时支持 Anthropic 和 OpenAI 协议）──
DGX_BASE_URL = "http://192.168.3.3:8080"
DGX_API_KEY = "no_need_for_local"
DGX_MODEL = "dgx"


def make_dgx_config(protocol: str = "anthropic") -> Config:
    """构建 DGX 端点配置，支持 anthropic / openai 两种协议。

    reasoning 用 ``off``：DGX 网关的 OpenAI 兼容层只接受 xhigh/high/low/off
    （没有标准 OpenAI 的 medium/minimal），统一发 off 才能跨协议跑通。
    """
    return Config(
        providers={
            "dgx": ProviderConfig(
                protocol=protocol,
                api_key=DGX_API_KEY,
                base_url=DGX_BASE_URL,
                models={"dgx": ModelSpec(
                    name=DGX_MODEL, max_output_tokens=4096,
                    max_context_tokens=256000, reasoning="off",
                )},
            )
        },
        agents={"master": AgentConfig(model="dgx/dgx")},
        system=SystemConfig(),
    )


# ── 剧本化假传输层：把「真实 DGX 调用」换成可断言的确定性响应 ──────────
#
# 用途：原来直接连 DGX 的集成测试（base_runner_integration / llm_client /
# multimodal_image）只验证「能连上 + 模型肯按指令说话」，本质上测的是网络与
# 模型随机性，既不稳也不验证 cili 的代码。改用本类后，测试断言的是
# 「cili 把请求序列化对了、把响应解析对了、会话/usage/多模态链路完整」。
#
# 用法：
#   transport = ScriptedTransport([ScriptedTransport.text("4")])
#   monkeypatch.setattr(LLMClient, "__init__", patched)  # 见 patch_llm_transport
#   # 或直接 client.transport = transport
#
# 每条剧本对应一次 LLM 请求（非流式走 post，流式走 stream，语义等价）；
# 剧本耗尽后重复最后一条，避免多轮工具调用意外报错。


class ScriptedTransport:
    """按剧本返回 Anthropic / OpenAI 双协议响应的假 Transport。

    ``step["text"]`` 非空 → 纯文本回复；``step["tool"]`` 非空 → 工具调用。
    ``requests`` 记录每次请求 body，供断言「请求是否被正确序列化」。
    """

    def __init__(self, steps: list[dict[str, Any]]):
        if not steps:
            raise ValueError("ScriptedTransport 至少需要一条剧本")
        self._steps = list(steps)
        self._index = 0
        self.requests: list[dict[str, Any]] = []

    # ── 剧本构造 ───────────────────────────────────────────────────

    @staticmethod
    def text(content: str, *, model: str = "scripted-model") -> dict[str, Any]:
        return {"text": content, "model": model}

    @staticmethod
    def tool_call(name: str, arguments: dict[str, Any], *,
                  tool_id: str = "toolu_scripted",
                  model: str = "scripted-model") -> dict[str, Any]:
        return {"tool": {"name": name, "arguments": arguments, "id": tool_id},
                "model": model}

    # ── Transport 接口 ─────────────────────────────────────────────

    def _next(self, body: dict[str, Any]) -> dict[str, Any]:
        self.requests.append(body)
        step = self._steps[min(self._index, len(self._steps) - 1)]
        self._index += 1
        return step

    def post(self, url, headers, body, timeout=None):
        step = self._next(body)
        if _is_anthropic_request(headers):
            data = _anthropic_response(step)
        else:
            data = _openai_response(step)
        return 200, {}, data, json.dumps(data, ensure_ascii=False).encode("utf-8")

    def stream(self, url, headers, body, stop_check=None, timeout=None):
        step = self._next(body)
        if _is_anthropic_request(headers):
            yield from _anthropic_stream(step)
        else:
            yield from _openai_stream(step)

    def with_retry(self, operation, total_timeout=None, stop_check=None,
                   max_retries=None):
        """假传输不做重试：测试要的是确定性的单次调用。"""
        return operation()

    def close(self) -> None:
        pass


def _is_anthropic_request(headers: dict[str, str]) -> bool:
    """Anthropic 协议头带 anthropic-version；OpenAI 兼容只带 content-type。

    不能靠 body 形状判断：Anthropic 的 system 是顶层字段，但无 system 时
    两者都有 ``model/max_tokens/messages``，无法区分。
    """
    return "anthropic-version" in headers


def _anthropic_response(step: dict[str, Any]) -> dict[str, Any]:
    model = step.get("model", "scripted-model")
    if step.get("tool"):
        tool = step["tool"]
        return {
            "id": "msg_scripted",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": ""},
                        {"type": "tool_use", "id": tool["id"],
                         "name": tool["name"], "input": tool["arguments"]}],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 12, "output_tokens": 8},
        }
    return {
        "id": "msg_scripted",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": step.get("text", "")}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 12, "output_tokens": 8},
    }


def _openai_response(step: dict[str, Any]) -> dict[str, Any]:
    model = step.get("model", "scripted-model")
    message: dict[str, Any] = {"role": "assistant", "content": step.get("text", "")}
    finish_reason = "stop"
    if step.get("tool"):
        tool = step["tool"]
        message["content"] = step.get("text") or ""
        message["tool_calls"] = [{
            "id": tool["id"],
            "type": "function",
            "function": {"name": tool["name"],
                         "arguments": json.dumps(tool["arguments"], ensure_ascii=False)},
        }]
        finish_reason = "tool_calls"
    return {
        "id": "chatcmpl-scripted",
        "object": "chat.completion",
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
    }


def _anthropic_stream(step: dict[str, Any]):
    model = step.get("model", "scripted-model")
    yield {"type": "message_start",
           "message": {"model": model, "usage": {"input_tokens": 12, "output_tokens": 0}}}
    if step.get("tool"):
        tool = step["tool"]
        yield {"type": "content_block_start", "index": 0,
               "content_block": {"type": "tool_use", "id": tool["id"], "name": tool["name"]}}
        yield {"type": "content_block_delta", "index": 0,
               "delta": {"type": "input_json_delta",
                         "partial_json": json.dumps(tool["arguments"], ensure_ascii=False)}}
        yield {"type": "content_block_stop", "index": 0}
        yield {"type": "message_delta", "delta": {"stop_reason": "tool_use"},
               "usage": {"output_tokens": 8}}
    else:
        yield {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}}
        text = step.get("text", "")
        if text:
            yield {"type": "content_block_delta", "index": 0,
                   "delta": {"type": "text_delta", "text": text}}
        yield {"type": "content_block_stop", "index": 0}
        yield {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
               "usage": {"output_tokens": 8}}
    yield {"type": "message_stop"}


def _openai_stream(step: dict[str, Any]):
    model = step.get("model", "scripted-model")
    if step.get("tool"):
        tool = step["tool"]
        yield {"model": model, "choices": [{"index": 0, "delta": {
            "tool_calls": [{"index": 0, "id": tool["id"], "type": "function",
                            "function": {"name": tool["name"],
                                         "arguments": json.dumps(tool["arguments"],
                                                                 ensure_ascii=False)}}]}}]}
        yield {"model": model, "choices": [{"index": 0, "delta": {},
                                            "finish_reason": "tool_calls"}]}
    else:
        text = step.get("text", "")
        if text:
            yield {"model": model, "choices": [{"index": 0, "delta": {"content": text}}]}
        yield {"model": model, "choices": [{"index": 0, "delta": {},
                                            "finish_reason": "stop"}]}
    yield {"model": model, "choices": [],
           "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}}


def patch_llm_transport(monkeypatch, steps: list[dict[str, Any]]) -> "ScriptedTransport":
    """把所有 ``LLMClient`` 造出的实例接到同一剧本传输层。

    返回 ``ScriptedTransport``，测试可断言 ``transport.requests``。
    """
    from core.llm.client import LLMClient

    transport = ScriptedTransport(steps)
    original_init = LLMClient.__init__

    def _patched(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.transport = transport

    monkeypatch.setattr(LLMClient, "__init__", _patched)
    return transport


def make_text_response(text: str = "完成", *, model: str = "mock-model"):
    """构造纯文本（无 tool_calls）的 LLM 响应 mock。"""
    from unittest.mock import MagicMock

    resp = MagicMock()
    resp.get_tool_calls.return_value = []
    resp.get_text.return_value = text
    resp.content_as_dicts.return_value = [{"type": "text", "text": text}]
    resp.model = model
    return resp


def make_tool_result(tool_use_id: str = "toolu_1", content: str = "ok", **extra):
    """构造最小 tool_result 消息块。"""
    block = {"type": "tool_result", "tool_use_id": tool_use_id, "content": content}
    block.update(extra)
    return block


def make_llm_response(text: str = "完成"):
    """构造真实 LLMResponse（走完整 run_round/压缩路径时用）。"""
    from core.llm import LLMResponse, TextBlock

    return LLMResponse(content=[TextBlock(text=text)], model="mock-model")
