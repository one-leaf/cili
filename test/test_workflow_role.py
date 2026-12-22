"""工作流不再有监督者角色：步骤执行器复用 worker/lite。"""

import pytest

from core.config import (
    AgentConfig,
    Config,
    ModelSpec,
    ProviderConfig,
    SystemConfig,
)
from core.role_config import load_role


def make_config(agents):
    return Config(
        providers={
            "dgx": ProviderConfig(
                protocol="anthropic",
                api_key="no_need",
                base_url="http://127.0.0.1:1",
                models={
                    "m": ModelSpec(name="m", max_output_tokens=4096, max_context_tokens=100000),
                    "w": ModelSpec(name="w", max_output_tokens=4096, max_context_tokens=100000),
                    "t": ModelSpec(name="t", max_output_tokens=4096, max_context_tokens=100000),
                },
            )
        },
        agents=agents,
        system=SystemConfig(),
    )


def test_workflow_supervisor_role_is_removed():
    config = make_config({"master": AgentConfig(model="dgx/m")})
    assert "workflow" not in config.role_refs()
    assert "workflow" not in config.role_models
    with pytest.raises(ValueError, match="Unknown runner role"):
        load_role("workflow", config)


def test_worker_and_lite_follow_master_by_default():
    config = make_config({
        "master": AgentConfig(model="dgx/m"),
        "worker": AgentConfig(model="dgx/w"),
    })
    assert config.role_refs()["worker"] == "dgx/w"
    assert config.role_refs()["lite"] == "dgx/m"
    assert config.role_models["lite"].name == "m"


def test_explicit_lite_model_wins():
    config = make_config({
        "master": AgentConfig(model="dgx/m"),
        "lite": AgentConfig(model="dgx/t"),
    })
    assert config.role_refs()["lite"] == "dgx/t"


def test_step_executors_are_worker_and_lite():
    config = make_config({"master": AgentConfig(model="dgx/m")})
    worker = load_role("worker", config)
    lite = load_role("lite", config)
    assert worker.mode == "autonomous"
    assert lite.mode == "autonomous"
    assert "workflow_agent" not in worker.tools
    assert "workflow_agent" not in lite.tools