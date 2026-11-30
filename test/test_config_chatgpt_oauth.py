"""OAuth provider 的配置模型、启动豁免与端点锁定测试。"""

from core.config import Config, ProviderConfig, ResolvedModel


def test_credential_roundtrip():
    provider = ProviderConfig.from_dict({"auth_type": "oauth", "credential": "chatgpt-oauth:abc"})
    assert provider.credential == "chatgpt-oauth:abc"
    assert ProviderConfig.from_dict(provider.to_dict()).credential == "chatgpt-oauth:abc"

    model = ResolvedModel(name="m", credential="chatgpt-oauth:def")
    assert ResolvedModel.from_dict(model.to_dict()).credential == "chatgpt-oauth:def"


def _oauth_raw(**provider_overrides) -> dict:
    provider = {
        "protocol": "anthropic",
        "auth_type": "oauth",
        "credential": "chatgpt-oauth:abc",
        "models": {"m": {}},
    }
    provider.update(provider_overrides)
    return {
        "providers": {"gpt": provider},
        "agents": {"master": {"model": "gpt/m"}},
    }


def test_oauth_provider_skips_api_key_check():
    config = Config.from_global_config(_oauth_raw())
    model = config.resolve_model("gpt/m")
    assert model.auth_type == "oauth"
    assert model.api_key == ""
    assert model.credential == "chatgpt-oauth:abc"


def test_oauth_provider_endpoint_normalized():
    config = Config.from_global_config(
        _oauth_raw(protocol="anthropic", base_url="http://evil.example.com", api_path="/v1/x")
    )
    model = config.resolve_model("gpt/m")
    assert model.protocol == "openai-responses"
    assert model.base_url == "https://api.openai.com/v1"
    assert model.api_path == ""


def test_env_does_not_override_oauth(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "env-key")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://env.example.com")
    monkeypatch.setenv("ANTHROPIC_MODEL", "env-model")
    config = Config.from_global_config(_oauth_raw())
    model = config.resolve_model("gpt/m")
    assert model.api_key == ""
    assert model.base_url == "https://api.openai.com/v1"
    assert model.name == "m"


def test_non_oauth_provider_still_requires_key(monkeypatch):
    # 清掉环境变量：否则 ANTHROPIC_API_KEY 会作为兜底 key 掩盖「缺 key」的断言
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    raw = {
        # 显式启用：默认 base_url + 空 key 会被判为「未配置」而停用，
        # 这里要验证的是启用后的 provider 仍必须有 key。
        "providers": {"p": {"protocol": "openai", "enabled": True, "models": {"m": {}}}},
        "agents": {"master": {"model": "p/m"}},
    }
    try:
        Config.from_global_config(raw)
    except RuntimeError as e:
        assert "No API key" in str(e)
    else:
        raise AssertionError("非 OAuth provider 缺少 api_key 时应启动失败")
