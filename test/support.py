"""测试共享辅助：DGX 端点配置与 JSON 文件助手（不依赖 pytest fixture）。

conftest 只保留 fixture 与隔离逻辑；跨文件复制的构造器放这里。
"""

from __future__ import annotations

import json
from pathlib import Path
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
    """构建 DGX 端点配置，支持 anthropic / openai 两种协议。"""
    return Config(
        providers={
            "dgx": ProviderConfig(
                protocol=protocol,
                api_key=DGX_API_KEY,
                base_url=DGX_BASE_URL,
                models={"dgx": ModelSpec(name=DGX_MODEL, max_output_tokens=4096, max_context_tokens=256000)},
            )
        },
        agents={"master": AgentConfig(model="dgx/dgx")},
        system=SystemConfig(),
    )


_MID_SYSTEM_SUPPORT: dict[str, bool] = {}


def mid_system_unsupported(protocol: str) -> bool:
    """探测 DGX 后端是否拒绝中途 system 消息（设计 5.10.11）。

    不支持时真机集成测试无法运行（环境段会 400），按风险矩阵跳过而不是
    伪装成测试失败。结果按协议缓存，一次会话只探测一次。
    """
    if protocol in _MID_SYSTEM_SUPPORT:
        return _MID_SYSTEM_SUPPORT[protocol]
    from core.llm import Message
    from core.llm.client import create_llm_client
    from core.llm.errors import classify_llm_error

    config = make_dgx_config(protocol)
    model = config.resolve_model("dgx/dgx")
    client = create_llm_client(model)
    try:
        client.chat(
            messages=[
                Message(role="user", content="ping"),
                Message(role="system", content="probe"),
                Message(role="user", content="ok"),
            ],
            system="You are a test.",
            max_tokens=8,
        )
        unsupported = False
    except Exception as e:  # noqa: BLE001 —— 探测失败按支持处理，让真实用例暴露问题
        info = classify_llm_error(e, getattr(model, "base_url", ""))
        unsupported = info.error_type == "mid_system_unsupported"
    finally:
        client.close()
    _MID_SYSTEM_SUPPORT[protocol] = unsupported
    return unsupported


def read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path: str | Path, data: Any) -> Path:
    p = Path(path)
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return p
