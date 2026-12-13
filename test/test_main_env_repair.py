"""启动期环境自检与修复的单元测试（不触网、不启动服务）。

被测代码已从 main.py 拆到 ``bootstrap/``：这里直接对 owning 模块打补丁，
而不是 main 的转发别名——实现内部调用的是 bootstrap 里的符号。
"""

import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from bootstrap import launcher_repl, packages, paths, settings


def _fake_result(stdout="", stderr="", returncode=0):
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)


def test_requirement_dist_name_strips_version_and_extras():
    """requirements 行 → 发行名；否则 playwright>=1.62.0 会被当成永远缺失。"""
    assert packages.requirement_dist_names(["playwright>=1.62.0"]) == ["playwright"]
    assert packages.requirement_dist_names(["uvicorn[standard]>=0.27"]) == ["uvicorn"]
    assert packages.requirement_dist_names(["httpx; python_version>'3.8'"]) == ["httpx"]


def test_requirement_min_version_parsing():
    """版本约束 → 最低版本；无约束或排除版本（!=）不触发升级。"""
    assert packages.requirement_min_version("playwright>=1.62.0") == (1, 62, 0)
    assert packages.requirement_min_version("playwright >= 1.62.0") == (1, 62, 0)
    assert packages.requirement_min_version("fastapi==0.165.1") == (0, 165, 1)
    assert packages.requirement_min_version("uvicorn[standard]>=0.27") == (0, 27)
    assert packages.requirement_min_version("httpx") is None
    assert packages.requirement_min_version("httpx!=0.28.0") is None


def test_version_tuple_keeps_numeric_prefix():
    """回归 D2：post/rc 后缀不能把整段版本解析成空元组。

    同名函数曾被定义两次、后者覆盖前者；合并后必须保留数字前缀，
    否则 ``>=x.y.z.post1`` 会被当作「无最低版本」而永不升级。
    """
    assert packages.version_tuple("2.0.0.post1") == (2, 0, 0)
    assert packages.version_tuple("7.7.1rc1") == (7, 7, 1)
    assert packages.version_tuple("1.62.0") == (1, 62, 0)
    assert packages.requirement_min_version("pkg>=1.2.3.post1") == (1, 2, 3)


class TestFindBrokenImports:
    """导入探测：解析、失败容错与空输入。"""

    def test_parses_probe_result(self, monkeypatch):
        payload = [{
            "dist": "fastapi",
            "module": "fastapi",
            "error": "ModuleNotFoundError: No module named 'fastapi.routing'",
            "missing_dist": "fastapi",
        }]
        stdout = "some package noise\n" + packages.IMPORT_PROBE_MARKER + json.dumps(payload) + "\n"
        monkeypatch.setattr(subprocess, "run", lambda *a, **kw: _fake_result(stdout=stdout))
        assert packages.find_broken_imports(["fastapi"]) == payload

    def test_probe_failure_is_fail_open(self, monkeypatch):
        monkeypatch.setattr(
            subprocess, "run",
            lambda *a, **kw: _fake_result(returncode=1, stderr="traceback\nlast line"),
        )
        assert packages.find_broken_imports(["fastapi"]) == []

    def test_empty_input_skips_probe(self, monkeypatch):
        calls = []
        monkeypatch.setattr(subprocess, "run", lambda *a, **kw: calls.append(a))
        assert packages.find_broken_imports([]) == []
        assert calls == []


class TestSavePipMirror:
    """A6：写镜像必须走 core.config 的配置锁，不能「读旧快照 → 整份写回」。"""

    def test_write_uses_locked_update(self, monkeypatch, isolated_config):
        import json

        isolated_config.write_text(json.dumps({"system": {"access_token": "t"}}), encoding="utf-8")
        monkeypatch.setattr(settings, "settings_cache", None)
        monkeypatch.setattr(settings, "settings_load_failed", False)

        settings.save_pip_mirror("https://mirror.example/simple/")

        data = json.loads(isolated_config.read_text(encoding="utf-8"))
        assert data["system"]["pip_mirror"] == "https://mirror.example/simple/"
        assert data["system"]["access_token"] == "t"  # 其它段保留

    def test_write_skipped_after_parse_failure(self, monkeypatch, isolated_config):
        isolated_config.write_text('{"system": {', encoding="utf-8")
        monkeypatch.setattr(settings, "settings_cache", None)
        monkeypatch.setattr(settings, "settings_load_failed", True)

        settings.save_pip_mirror("https://mirror.example/simple/")

        assert isolated_config.read_text(encoding="utf-8") == '{"system": {'  # 不覆盖用户配置


class TestInstallPackagesSelfCheck:
    """名字齐全后的两道检查（pip check + 导入探测）。"""

    @staticmethod
    def _patch_clean(monkeypatch, probe_results, probe_calls=None):
        monkeypatch.setattr(packages, "load_requirements", lambda: ["fastapi", "uvicorn[standard]"])
        monkeypatch.setattr(packages, "check_installed_packages", lambda: {"fastapi": "1.0", "uvicorn": "1.0"})
        monkeypatch.setattr(packages, "find_broken_packages", lambda pip_exe: [])
        monkeypatch.setattr(settings, "save_pip_mirror", lambda mirror: None)
        results = iter(probe_results)

        def fake_probe(names):
            if probe_calls is not None:
                probe_calls.append(list(names))
            return next(results)

        monkeypatch.setattr(packages, "find_broken_imports", fake_probe)

    def test_clean_environment_touches_nothing(self, monkeypatch):
        installed_calls = []
        monkeypatch.setattr(
            packages, "pip_install_one",
            lambda *a, **kw: installed_calls.append(a) or (True, 0),
        )
        probe_calls = []
        self._patch_clean(monkeypatch, [[]], probe_calls)

        assert packages.install_packages([""]) == (True, False)
        assert installed_calls == []
        # 常规启动只探关键路径，不做全量导入
        assert probe_calls == [list(packages.STARTUP_CRITICAL_DISTS)]

    def test_broken_import_force_reinstalled(self, monkeypatch):
        failure = {"dist": "fastapi", "module": "fastapi", "error": "ImportError: DLL load failed"}
        self._patch_clean(monkeypatch, [[failure], []])
        install_calls = []
        monkeypatch.setattr(
            packages, "pip_install_one",
            lambda pip_exe, pkg, mirrors, idx, extra_args=(): (
                install_calls.append((pkg, extra_args)) or (True, idx)
            ),
        )

        ok, installed_new = packages.install_packages([""])
        assert ok is True
        assert installed_new is True  # 重装过 → 调用方重启进程
        assert install_calls == [
            ("fastapi", ("--force-reinstall", "--no-deps", "--no-cache-dir"))
        ]

    def test_missing_module_owner_also_reinstalled(self, monkeypatch):
        failure = {
            "dist": "pydantic",
            "module": "pydantic",
            "error": "ModuleNotFoundError: No module named 'pydantic_core'",
            "missing_dist": "pydantic-core",
        }
        self._patch_clean(monkeypatch, [[failure], []])
        install_calls = []
        monkeypatch.setattr(
            packages, "pip_install_one",
            lambda pip_exe, pkg, mirrors, idx, extra_args=(): (
                install_calls.append(pkg) or (True, idx)
            ),
        )

        assert packages.install_packages([""]) == (True, True)
        assert install_calls == ["pydantic", "pydantic-core"]

    def test_critical_import_still_failing_raises(self, monkeypatch):
        failure = {"dist": "fastapi", "module": "fastapi", "error": "ImportError: broken"}
        self._patch_clean(monkeypatch, [[failure], [failure]])
        monkeypatch.setattr(packages, "pip_install_one", lambda *a, **kw: (True, 0))
        monkeypatch.setattr(paths, "running_in_deps", True)

        # 服务运行在 deps Python 上且关键包仍不可导入 → 报环境损坏（启动器重建）
        with pytest.raises(packages.EnvironmentBrokenError) as excinfo:
            packages.install_packages([""])
        assert excinfo.value.failures == [failure]

    def test_broken_managed_env_does_not_block_other_runtime(self, monkeypatch):
        failure = {"dist": "fastapi", "module": "fastapi", "error": "ImportError: broken"}
        self._patch_clean(monkeypatch, [[failure], [failure]])
        monkeypatch.setattr(packages, "pip_install_one", lambda *a, **kw: (True, 0))
        monkeypatch.setattr(paths, "running_in_deps", False)

        # 服务跑在别的解释器（如系统 Python）上：managed 工具环境损坏只告警
        assert packages.install_packages([""]) == (True, False)

    def test_optional_package_failure_only_warns(self, monkeypatch):
        failure = {"dist": "qrcode", "module": "qrcode", "error": "ImportError: broken"}
        self._patch_clean(monkeypatch, [[failure], [failure]])
        monkeypatch.setattr(packages, "pip_install_one", lambda *a, **kw: (True, 0))

        # 可选包失败不阻断启动（也不重启），深探测模式下同样如此
        assert packages.install_packages([""], deep=True) == (True, False)

    def test_deep_mode_probes_all_requirements(self, monkeypatch):
        probe_calls = []
        self._patch_clean(monkeypatch, [[]], probe_calls)

        assert packages.install_packages([""], deep=True) == (True, False)
        assert probe_calls == [["fastapi", "uvicorn"]]


class TestOutdatedPackageUpgrade:
    """requirements 声明版本约束时，已装旧版需升级、已满足不折腾。"""

    @staticmethod
    def _patch(monkeypatch, required, installed, install_calls):
        monkeypatch.setattr(packages, "load_requirements", lambda: required)
        monkeypatch.setattr(packages, "check_installed_packages", lambda: installed)
        monkeypatch.setattr(packages, "find_broken_packages", lambda pip_exe: [])
        monkeypatch.setattr(packages, "find_broken_imports", lambda names: [])
        monkeypatch.setattr(settings, "save_pip_mirror", lambda mirror: None)
        monkeypatch.setattr(
            packages, "pip_install_one",
            lambda pip_exe, pkg, mirrors, idx, extra_args=(): (
                install_calls.append(pkg) or (True, idx)
            ),
        )

    def test_outdated_package_gets_upgraded(self, monkeypatch):
        install_calls = []
        self._patch(
            monkeypatch, ["playwright>=1.62.0", "httpx"],
            {"playwright": "1.60.0", "httpx": "0.28.1"}, install_calls,
        )

        # 有包要装 → 调用方重启进程加载新版本
        assert packages.install_packages([""]) == (True, True)
        assert install_calls == ["playwright>=1.62.0"]

    def test_outdated_upgrade_failure_keeps_running(self, monkeypatch):
        install_calls = []
        self._patch(
            monkeypatch, ["playwright>=1.62.0"],
            {"playwright": "1.60.0"}, install_calls,
        )
        monkeypatch.setattr(
            packages, "pip_install_one",
            lambda pip_exe, pkg, mirrors, idx, extra_args=(): (False, idx),
        )

        # 升级失败（如离线）不阻断启动，也不重启；继续用已装旧版
        assert packages.install_packages([""]) == (True, False)

    def test_failed_package_does_not_exhaust_mirrors_for_next(self, monkeypatch):
        """首个包全部镜像失败后，后续包仍要从镜像 0 开始尝试。"""
        install_calls = []
        self._patch(
            monkeypatch, ["numpy==2.5.5", "pyyaml==6.0.4"],
            {"numpy": "2.3.5", "pyyaml": "6.0.2"}, install_calls,
        )
        mirror_tries = []

        def fake_install(pip_exe, pkg, mirrors, idx, extra_args=()):
            mirror_tries.append((pkg, idx))
            if pkg == "numpy==2.5.5":
                return False, len(mirrors)  # 全部镜像失败
            return True, 0

        monkeypatch.setattr(packages, "pip_install_one", fake_install)

        assert packages.install_packages(["m1", "m2"]) == (True, True)
        assert mirror_tries == [("numpy==2.5.5", 0), ("pyyaml==6.0.4", 0)]

    def test_satisfied_or_unconstrained_version_not_upgraded(self, monkeypatch):
        install_calls = []
        self._patch(
            monkeypatch, ["playwright>=1.62.0", "httpx"],
            {"playwright": "1.65.3", "httpx": "0.28.1"}, install_calls,
        )

        assert packages.install_packages([""]) == (True, False)
        assert install_calls == []

    def test_pinned_version_does_not_downgrade(self, monkeypatch):
        install_calls = []
        self._patch(
            monkeypatch, ["fastapi==0.165.1"],
            {"fastapi": "0.170.0"}, install_calls,
        )

        assert packages.install_packages([""]) == (True, False)
        assert install_calls == []


class TestEnvironmentErrorDetection:
    """启动异常是否属于环境问题。"""

    def test_module_not_found(self):
        assert launcher_repl.is_environment_error(ModuleNotFoundError("No module named 'fastapi'"))

    def test_wrapped_cause(self):
        try:
            try:
                raise ImportError("DLL load failed while importing pydantic_core")
            except ImportError as inner:
                raise RuntimeError("startup failed") from inner
        except RuntimeError as exc:
            assert launcher_repl.is_environment_error(exc)

    def test_plain_error_is_not_environment_error(self):
        assert not launcher_repl.is_environment_error(ValueError("bad setting.json"))


class TestRecoverEnvironment:
    """启动异常后的修复与重启。"""

    def test_reexecs_deps_python_with_force_repair(self, monkeypatch):
        monkeypatch.setenv(launcher_repl.ENV_REPAIR_ENV, "0")
        monkeypatch.delenv(launcher_repl.ENV_FORCE_REPAIR_ENV, raising=False)
        monkeypatch.setattr(os.path, "exists", lambda path: True)
        execs = []
        monkeypatch.setattr(
            os, "execv",
            lambda exe, argv: execs.append((exe, argv)),
        )

        launcher_repl.recover_environment(ModuleNotFoundError("No module named 'fastapi'"))
        assert len(execs) == 1
        assert execs[0][0] == paths.deps_python_exe
        # 修复在新进程里做：带上深修复标记，并记录已尝试次数
        assert os.environ[launcher_repl.ENV_FORCE_REPAIR_ENV] == "1"
        assert os.environ[launcher_repl.ENV_REPAIR_ENV] == "1"

    def test_stops_after_limit(self, monkeypatch):
        monkeypatch.setenv(launcher_repl.ENV_REPAIR_ENV, str(launcher_repl.MAX_ENV_REPAIRS))
        execs = []
        monkeypatch.setattr(os, "execv", lambda *a: execs.append(a))

        launcher_repl.recover_environment(ModuleNotFoundError("x"))
        assert execs == []


class TestHandleBrokenEnvironment:
    """环境损坏的处理：启动器托管时交接重建，否则提示人工处理。"""

    def _exc(self):
        return packages.EnvironmentBrokenError([{
            "dist": "fastapi",
            "module": "fastapi",
            "error": "ModuleNotFoundError: No module named 'fastapi.routing'",
        }])

    def test_launcher_managed_exits_with_rebuild_code(self, monkeypatch):
        import core.platform.restart as restart_mod
        monkeypatch.setattr(restart_mod, "is_launcher_managed", lambda: True)
        with pytest.raises(SystemExit) as excinfo:
            launcher_repl.handle_broken_environment(self._exc())
        assert excinfo.value.code == restart_mod.ENV_REBUILD_EXIT_CODE

    def test_direct_run_prints_remediation_and_exits(self, monkeypatch):
        import core.platform.restart as restart_mod
        monkeypatch.setattr(restart_mod, "is_launcher_managed", lambda: False)
        with pytest.raises(SystemExit) as excinfo:
            launcher_repl.handle_broken_environment(self._exc())
        assert excinfo.value.code == 1


class TestConfigureStdioUtf8:
    """apply 子进程的 stdio 编码（控制台中文日志防乱码）。"""

    def test_reconfigures_streams_on_windows(self, monkeypatch):
        calls = []
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(
            sys, "stdout",
            SimpleNamespace(reconfigure=lambda **kw: calls.append(("out", kw))),
        )
        monkeypatch.setattr(
            sys, "stderr",
            SimpleNamespace(reconfigure=lambda **kw: calls.append(("err", kw))),
        )

        launcher_repl.configure_stdio_utf8()
        assert calls == [
            ("out", {"encoding": "utf-8", "errors": "replace"}),
            ("err", {"encoding": "utf-8", "errors": "replace"}),
        ]

    def test_noop_on_non_windows(self, monkeypatch):
        calls = []
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(
            sys, "stdout",
            SimpleNamespace(reconfigure=lambda **kw: calls.append(kw)),
        )

        launcher_repl.configure_stdio_utf8()
        assert calls == []


class TestSwitchToDepsPython:
    """系统解释器缺依赖时的运行时切换。"""

    def test_noop_when_already_in_deps(self, monkeypatch):
        monkeypatch.setattr(paths, "running_in_deps", True)
        execs = []
        monkeypatch.setattr(os, "execv", lambda *a: execs.append(a))
        launcher_repl.switch_to_deps_python_if_needed()
        assert execs == []

    def test_noop_when_deps_python_missing(self, monkeypatch):
        monkeypatch.setattr(paths, "running_in_deps", False)
        monkeypatch.setattr(paths, "deps_python_exe", "Z:/nonexistent/python.exe")
        execs = []
        monkeypatch.setattr(os, "execv", lambda *a: execs.append(a))
        launcher_repl.switch_to_deps_python_if_needed()
        assert execs == []
