"""Provider enabled：默认地址推断、模型可用性、master 自动跳转。"""

from __future__ import annotations

import pytest

from core.config import Config, ProviderConfig


def _cfg(providers: dict, agents: dict | None = None) -> Config:
    return Config.from_dict({
        "providers": providers,
        "agents": agents or {},
    })


def test_default_url_without_key_is_disabled():
    p = ProviderConfig.from_dict({
        "protocol": "anthropic",
        "base_url": "https://api.anthropic.com",
        "api_key": "",
        "auth_type": "none",
        "models": {"m": {}},
    })
    assert p.enabled is False


def test_default_url_with_real_key_is_enabled():
    p = ProviderConfig.from_dict({
        "protocol": "anthropic",
        "base_url": "https://api.anthropic.com",
        "api_key": "sk-real",
        "models": {"m": {}},
    })
    assert p.enabled is True


def test_oauth_without_key_is_enabled():
    p = ProviderConfig.from_dict({
        "protocol": "openai-responses",
        "auth_type": "oauth",
        "credential": "chatgpt-oauth:abc",
        "models": {"m": {}},
    })
    assert p.enabled is True


def test_disabled_provider_excluded_and_master_jumps():
    cfg = _cfg({
        "off": {"api_key": "", "models": {"m": {}}, "enabled": False},
        "on": {"api_key": "k", "base_url": "http://local", "models": {"m": {}}},
    }, {"master": {"model": "off/m"}})

    assert cfg.available_refs() == ["on/m"]
    assert cfg.master_ref() == "on/m"


def test_master_keeps_enabled_user_choice():
    cfg = _cfg({
        "a": {"api_key": "k", "base_url": "http://a", "models": {"m": {}}},
        "b": {"api_key": "k", "base_url": "http://b", "models": {"m": {}}},
    }, {"master": {"model": "b/m"}})

    assert cfg.master_ref() == "b/m"


def test_no_enabled_provider_raises():
    cfg = _cfg({"off": {"api_key": "", "models": {"m": {}}, "enabled": False}})
    with pytest.raises(RuntimeError, match="没有可用的模型 provider"):
        cfg.master_ref()


def test_org_sync_auto_binds_empty_master(monkeypatch):
    from core.org import apply as org_apply

    saved = {}
    monkeypatch.setattr(org_apply, "load_global_config", lambda: {"providers": {}, "agents": {}})
    monkeypatch.setattr(org_apply, "save_global_config", lambda cfg: saved.update(cfg) or True)
    monkeypatch.setattr(org_apply, "_reload_cached_runners", lambda: None)

    state = org_apply.apply_config({
        "org": {"id": "acme"},
        "user": {},
        "model": {"provider_key": "org-acme", "models": {"m": {}}},
    }, existing_state={})

    assert saved["providers"]["org-acme"]["enabled"] is True
    assert saved["agents"]["master"]["model"] == "org-acme/m"
    assert state["master_auto_ref"] == "org-acme/m"


def test_org_sync_keeps_enabled_user_master(monkeypatch):
    from core.org import apply as org_apply

    saved = {}
    monkeypatch.setattr(org_apply, "load_global_config", lambda: {
        "providers": {"personal": {"api_key": "k", "base_url": "http://local", "models": {"m": {}}}},
        "agents": {"master": {"model": "personal/m"}},
    })
    monkeypatch.setattr(org_apply, "save_global_config", lambda cfg: saved.update(cfg) or True)
    monkeypatch.setattr(org_apply, "_reload_cached_runners", lambda: None)

    state = org_apply.apply_config({
        "org": {"id": "acme"},
        "user": {},
        "model": {"provider_key": "org-acme", "models": {"m": {}}},
    }, existing_state={})

    assert saved["agents"]["master"]["model"] == "personal/m"
    assert "master_auto_ref" not in state


def test_org_sync_replaces_disabled_old_default(monkeypatch):
    from core.org import apply as org_apply

    saved = {}
    monkeypatch.setattr(org_apply, "load_global_config", lambda: {
        "providers": {"default": {
            "protocol": "anthropic",
            "base_url": "https://api.anthropic.com",
            "api_key": "your-api-key-here",
            "models": {"main": {}},
        }},
        "agents": {"master": {"model": "default/main"}},
    })
    monkeypatch.setattr(org_apply, "save_global_config", lambda cfg: saved.update(cfg) or True)
    monkeypatch.setattr(org_apply, "_reload_cached_runners", lambda: None)

    state = org_apply.apply_config({
        "org": {"id": "acme"},
        "user": {},
        "model": {"provider_key": "org-acme", "models": {"m": {}}},
    }, existing_state={})

    assert saved["agents"]["master"]["model"] == "org-acme/m"
    assert state["master_auto_ref"] == "org-acme/m"


def test_org_sync_updates_auto_bound_master(monkeypatch):
    from core.org import apply as org_apply

    saved = {}
    monkeypatch.setattr(org_apply, "load_global_config", lambda: saved)
    monkeypatch.setattr(org_apply, "save_global_config", lambda cfg: saved.update(cfg) or True)
    monkeypatch.setattr(org_apply, "_reload_cached_runners", lambda: None)

    state = org_apply.apply_config({
        "org": {"id": "acme"}, "user": {},
        "model": {"provider_key": "org-acme", "models": {"m": {}, "m2": {}}},
    }, existing_state={})
    assert saved["agents"]["master"]["model"] == "org-acme/m"

    state = org_apply.apply_config({
        "org": {"id": "acme"}, "user": {},
        "model": {"provider_key": "org-acme", "default_model": "m2", "models": {"m": {}, "m2": {}}},
    }, existing_state=state)
    assert saved["agents"]["master"]["model"] == "org-acme/m2"


def test_org_sync_user_change_after_auto_sticks(monkeypatch):
    from core.org import apply as org_apply

    saved = {}
    monkeypatch.setattr(org_apply, "load_global_config", lambda: saved)
    monkeypatch.setattr(org_apply, "save_global_config", lambda cfg: saved.update(cfg) or True)
    monkeypatch.setattr(org_apply, "_reload_cached_runners", lambda: None)

    state = org_apply.apply_config({
        "org": {"id": "acme"}, "user": {},
        "model": {"provider_key": "org-acme", "models": {"m": {}}},
    }, existing_state={})
    # 用户改成自己的可用 provider
    saved["providers"]["mine"] = {"api_key": "k", "base_url": "http://mine", "models": {"m": {}}}
    saved["agents"]["master"]["model"] = "mine/m"

    state = org_apply.apply_config({
        "org": {"id": "acme"}, "user": {},
        "model": {"provider_key": "org-acme", "models": {"m": {}}},
    }, existing_state=state)
    assert saved["agents"]["master"]["model"] == "mine/m"
