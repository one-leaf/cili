# -*- coding: utf-8 -*-
"""账号 id 校验：拼路径前挡住分隔符与 ..。"""

import pytest

from core.account_ids import is_valid_account_id, validate_account_id


def test_valid_account_ids():
    for value in ("default", "u_1", "a.b@c+d-e", "13800000000"):
        assert validate_account_id(value) == value
        assert is_valid_account_id(value)


@pytest.mark.parametrize("value", ["", "..", "..\\x", "../x", "a/b", "a b", "a" * 129])
def test_invalid_account_ids(value):
    assert not is_valid_account_id(value)
    with pytest.raises(ValueError):
        validate_account_id(value)


def test_wechat_account_path_rejects_traversal(tmp_path, monkeypatch):
    import interfaces.wechat.account as account_mod

    monkeypatch.setattr(account_mod, "DATA_DIR", tmp_path)
    with pytest.raises(ValueError):
        account_mod.account_path("..\\..\\setting")