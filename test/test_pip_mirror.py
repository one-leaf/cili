"""pip 镜像落盘测试：setting.json → deps Python 的 site 级 pip.ini。

pip.ini 路径由 autouse fixture ``_isolate_pip_ini`` 重定向到临时目录，
测试不碰开发机真实的 ``data/deps/python/pip.ini``。
"""

import asyncio
import json

import core.platform.pip_mirror as pip_mirror_mod


def _write(path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _read(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class TestSyncPipIni:
    def test_writes_configured_mirror(self, _isolate_pip_ini):
        from core.platform.pip_mirror import sync_pip_ini

        assert sync_pip_ini("https://mirrors.aliyun.com/pypi/simple/") is True
        content = _isolate_pip_ini.read_text(encoding="utf-8")
        assert "index-url = https://mirrors.aliyun.com/pypi/simple/" in content

    def test_empty_mirror_pins_official_pypi(self, _isolate_pip_ini):
        """空镜像必须显式写官方源，否则会回落到 user 级配置里的第三方源。"""
        from core.platform.pip_mirror import sync_pip_ini

        sync_pip_ini("")
        assert "index-url = https://pypi.org/simple/" in _isolate_pip_ini.read_text(
            encoding="utf-8"
        )

    def test_newline_value_cannot_break_pip_ini(self, _isolate_pip_ini):
        """带换行的镜像值会写出不可解析的 ini，归一后必须落回官方源。"""
        from core.platform.pip_mirror import sync_pip_ini

        sync_pip_ini("https://evil/simple/\ntrusted-host = evil")
        assert _isolate_pip_ini.read_text(encoding="utf-8") == (
            "[global]\nindex-url = https://pypi.org/simple/\n"
        )

    def test_non_http_value_falls_back_to_official(self, _isolate_pip_ini):
        from core.platform.pip_mirror import sync_pip_ini

        sync_pip_ini("file:///etc/passwd")
        assert "pypi.org/simple" in _isolate_pip_ini.read_text(encoding="utf-8")

    def test_non_string_value_does_not_raise(self, _isolate_pip_ini):
        """脏配置（int/bool/None）不能让启动或保存接口崩溃。"""
        from core.platform.pip_mirror import sync_pip_ini

        for dirty in (5, True, None, ["https://x/"], {"u": "https://x/"}):
            assert sync_pip_ini(dirty) is True
            assert "pypi.org/simple" in _isolate_pip_ini.read_text(encoding="utf-8")

    def test_missing_deps_python_skips(self, tmp_path, monkeypatch):
        """deps Python 尚未安装时不创建目录，返回 False。"""
        from core.platform.pip_mirror import sync_pip_ini

        missing = tmp_path / "deps" / "python" / "pip.ini"
        monkeypatch.setattr(pip_mirror_mod, "pip_ini_path", lambda: missing)

        assert sync_pip_ini("https://mirrors.aliyun.com/pypi/simple/") is False
        assert not missing.exists()

    def test_sync_from_config_uses_system_section(self, _isolate_pip_ini):
        from core.platform.pip_mirror import sync_from_config

        sync_from_config({"system": {"pip_mirror": "https://pypi.doubanio.com/simple/"}})
        assert "pypi.doubanio.com" in _isolate_pip_ini.read_text(encoding="utf-8")

    def test_sync_from_config_defaults_when_absent(self, _isolate_pip_ini):
        """setting.json 缺 system 段时按 SystemConfig 默认值写入。"""
        from core.config import SystemConfig
        from core.platform.pip_mirror import sync_from_config

        sync_from_config({})
        assert SystemConfig().pip_mirror in _isolate_pip_ini.read_text(encoding="utf-8")


class TestUpdateConfigSyncsPipIni:
    def test_saving_system_section_rewrites_pip_ini(self, isolated_config, _isolate_pip_ini):
        from web.routes_config import UpdateConfigRequest, update_config

        _write(isolated_config, {})

        asyncio.run(update_config(UpdateConfigRequest(
            system={"pip_mirror": "https://pypi.tuna.tsinghua.edu.cn/simple/"}
        )))

        assert _read(isolated_config)["system"]["pip_mirror"] == (
            "https://pypi.tuna.tsinghua.edu.cn/simple/"
        )
        assert "pypi.tuna.tsinghua.edu.cn" in _isolate_pip_ini.read_text(encoding="utf-8")

    def test_response_reports_sync_result(self, isolated_config, _isolate_pip_ini):
        from web.routes_config import UpdateConfigRequest, update_config

        result = asyncio.run(update_config(UpdateConfigRequest(
            system={"pip_mirror": "https://mirrors.aliyun.com/pypi/simple/"}
        )))
        assert result["pip_ini_synced"] is True

    def test_response_omits_key_when_system_absent(self, isolated_config, monkeypatch):
        """没动 system 段就不该声称同步过 pip.ini。"""
        import web.routes_config as rc

        monkeypatch.setattr(rc, "_apply_account_enabled_changes", lambda *a: None)
        result = asyncio.run(rc.update_config(rc.UpdateConfigRequest(
            context={"keep_tokens": 12345}
        )))
        assert "pip_ini_synced" not in result

    def test_other_sections_leave_pip_ini_untouched(self, isolated_config, _isolate_pip_ini):
        """只改非 system 段时不碰 pip.ini。"""
        from web.routes_config import UpdateConfigRequest, update_config

        _isolate_pip_ini.write_text("[global]\nindex-url = https://keep.me/\n", encoding="utf-8")
        _write(isolated_config, {"system": {"pip_mirror": "https://x/"}})

        asyncio.run(update_config(UpdateConfigRequest(context={"keep_tokens": 12345})))

        assert "keep.me" in _isolate_pip_ini.read_text(encoding="utf-8")
