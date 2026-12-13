"""main.py 启动端口解析的接线测试（不启动真实服务）。"""

import json
import sys
from types import SimpleNamespace

from bootstrap import app as app_mod
from bootstrap import paths, settings, web_launcher


class TestDefaultPort:
    def test_default_is_1618(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["main.py"])
        assert web_launcher.parse_args().port == 1618

    def test_cli_port_overrides_default(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["main.py", "--port", "9000"])
        assert web_launcher.parse_args().port == 9000

    def test_no_browser_flag(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["main.py", "--no-browser"])
        assert web_launcher.parse_args().no_browser is True

    def test_force_open_browser_flag(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["main.py", "--force-open-browser"])
        assert web_launcher.parse_args().force_open_browser is True


class TestAutoOpenBrowser:
    def test_no_browser_flag_suppresses(self):
        assert web_launcher.should_open_browser(SimpleNamespace(no_browser=True)) is False

    def test_restart_env_suppresses(self, monkeypatch):
        monkeypatch.setenv("CILI_LAUNCH_RESTART", "1")
        assert web_launcher.should_open_browser(SimpleNamespace(no_browser=False)) is False

    def test_opens_on_first_launch(self, monkeypatch):
        monkeypatch.delenv("CILI_LAUNCH_RESTART", raising=False)
        assert web_launcher.should_open_browser(SimpleNamespace(no_browser=False)) is True


class TestOpenUrlInBrowser:
    """打开界面时优先手工配置的浏览器；没配就现场探测（Edge→Chrome），最后回退默认。"""

    @staticmethod
    def _patch_detection(monkeypatch, path):
        import core.config as config_mod
        monkeypatch.setattr(config_mod, "_detect_browser_path", lambda: path)

    def test_prefers_configured_browser(self, monkeypatch):
        launched = []
        monkeypatch.setattr(
            settings, "load_settings_cached",
            lambda: {"system": {"browser_path": __file__}},
        )
        self._patch_detection(monkeypatch, "")
        monkeypatch.setattr(
            web_launcher.subprocess, "Popen",
            lambda args, **kwargs: launched.append(args),
        )
        web_launcher.open_url_in_browser("http://localhost:1618")
        assert launched == [[__file__, "http://localhost:1618"]]

    def test_detects_browser_when_unconfigured(self, monkeypatch):
        launched = []
        monkeypatch.setattr(
            settings, "load_settings_cached",
            lambda: {"system": {"browser_path": ""}},
        )
        self._patch_detection(monkeypatch, __file__)
        monkeypatch.setattr(
            web_launcher.subprocess, "Popen",
            lambda args, **kwargs: launched.append(args),
        )
        web_launcher.open_url_in_browser("http://localhost:1618")
        assert launched == [[__file__, "http://localhost:1618"]]

    def test_falls_back_to_default_browser(self, monkeypatch):
        opened = []
        monkeypatch.setattr(
            settings, "load_settings_cached",
            lambda: {"system": {"browser_path": ""}},
        )
        self._patch_detection(monkeypatch, "")
        monkeypatch.setattr(web_launcher.webbrowser, "open", lambda url: opened.append(url))
        web_launcher.open_url_in_browser("http://localhost:1618")
        assert opened == ["http://localhost:1618"]

    def test_falls_back_when_launch_fails(self, monkeypatch):
        opened = []

        def _boom(args, **kwargs):
            raise OSError("launch failed")

        monkeypatch.setattr(
            settings, "load_settings_cached",
            lambda: {"system": {"browser_path": __file__}},
        )
        self._patch_detection(monkeypatch, "")
        monkeypatch.setattr(web_launcher.subprocess, "Popen", _boom)
        monkeypatch.setattr(web_launcher.webbrowser, "open", lambda url: opened.append(url))
        web_launcher.open_url_in_browser("http://localhost:1618")
        assert opened == ["http://localhost:1618"]


class TestStartWebInterfacePortResolution:
    def test_resolved_port_reaches_args_server_info_and_uvicorn(
        self, tmp_path, monkeypatch
    ):
        import uvicorn

        import core.platform.port_guard
        import web.deps

        captured = {}

        def _resolve(host, port, probe_token=""):
            captured["probe_token"] = probe_token
            return 8123

        class _FakeServer:
            """替身 uvicorn.Server：捕获配置，不真正启动服务。"""

            def __init__(self, config):
                self.config = config
                self.should_exit = False
                captured["config"] = config

            def run(self):
                info_path = tmp_path / "data" / "cili" / "server.json"
                captured["server_info"] = json.loads(
                    info_path.read_text(encoding="utf-8")
                )

        monkeypatch.setattr(core.platform.port_guard, "resolve_web_port", _resolve)
        monkeypatch.setattr(web_launcher, "check_web_auth", lambda host: None)
        monkeypatch.setattr(
            settings,
            "load_settings_cached",
            lambda: {"system": {"access_token": "tok"}},
        )
        monkeypatch.setattr(paths, "PROJECT_ROOT", str(tmp_path))
        # 日志路径是 import 时算好的常量：一并指到 tmp，避免依赖仓库里的 data/cili/logs
        (tmp_path / "logs").mkdir()
        monkeypatch.setattr(paths, "LOG_DIR", str(tmp_path / "logs"))
        monkeypatch.setattr(paths, "LOG_FILE", str(tmp_path / "logs" / "cili.log"))
        monkeypatch.setattr(paths, "ERROR_LOG_FILE", str(tmp_path / "logs" / "error.log"))
        monkeypatch.setattr(paths, "ACCESS_LOG_FILE", str(tmp_path / "logs" / "access.log"))
        monkeypatch.setattr(web.deps, "init_web_deps", lambda: None)
        monkeypatch.setattr(
            web_launcher.threading,
            "Thread",
            lambda *args, **kwargs: SimpleNamespace(start=lambda: None),
        )
        monkeypatch.setattr(web_launcher.webbrowser, "open", lambda url: None)
        monkeypatch.setattr(uvicorn, "Server", _FakeServer)
        # 端口解析发生在 _start_services 里（核心服务启动前），这里验证整条接线
        monkeypatch.setattr(app_mod, "start_core_services", lambda: None)

        args = SimpleNamespace(host="127.0.0.1", port=8000, no_browser=True)
        app_mod.start_services(args)

        assert args.port == 8123
        assert captured["probe_token"] == "tok"
        assert captured["server_info"]["port"] == 8123
        assert captured["config"].port == 8123
        assert captured["config"].timeout_graceful_shutdown == 15
        assert not (tmp_path / "data" / "cili" / "server.json").exists()
