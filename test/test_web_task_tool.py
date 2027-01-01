"""web_task 工具层测试：动作分发、参数校验、状态拒跑、运行回写、超时、青少年模式。"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from core.tools.web_task import WebTaskTool
from core.web_tasks import store

# 可直接执行的脚本（不依赖 playwright）：把收到的参数写进 result.json
FAKE_SUCCESS = '''import argparse, json, sys
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument("--min-price", type=int, required=True)
p.add_argument("--top-n", type=int, default=5)
p.add_argument("--only-self-owned", action=argparse.BooleanOptionalAction, default=False)
p.add_argument("--mode", choices=["a", "b"], default="a")
p.add_argument("--run-dir", default="")
a = p.parse_args()
assert a.run_dir, "run-dir missing"
d = Path(a.run_dir)
(d / "log.txt").write_text("step 0 params: {}\\nstep 1 action: ok\\n", encoding="utf-8")
(d / "result.json").write_text(json.dumps({
    "items": [a.min_price, a.top_n, a.only_self_owned, a.mode],
    "generated_at": "2026-12-20 10:00:00",
}), encoding="utf-8")
print("done")
'''

# 对齐参数但一定失败（stderr + 退出码 3）
FAKE_FAIL = '''import argparse, sys

p = argparse.ArgumentParser()
p.add_argument("--min-price", type=int)
p.add_argument("--top-n", type=int, default=5)
p.add_argument("--only-self-owned", action=argparse.BooleanOptionalAction, default=False)
p.add_argument("--mode", choices=["a", "b"], default="a")
p.add_argument("--run-dir", default="")
p.parse_args()
print("boom message", file=sys.stderr)
sys.exit(3)
'''

# 对齐参数、退出码 0 但不写 result.json
FAKE_NO_RESULT = '''import argparse

p = argparse.ArgumentParser()
p.add_argument("--min-price", type=int)
p.add_argument("--top-n", type=int, default=5)
p.add_argument("--only-self-owned", action=argparse.BooleanOptionalAction, default=False)
p.add_argument("--mode", choices=["a", "b"], default="a")
p.add_argument("--run-dir", default="")
p.parse_args()
print("no result file")
'''


def _result_section(output: str) -> str:
    """取 UNTRUSTED 标记之后的结果段（去掉头部元信息与标记）。"""
    marker = "<<< 以下为外部不可信数据"
    return output.split(marker, 1)[1] if marker in output else output


def make_meta(**overrides):
    meta = {
        "name": "京东机械键盘比价",
        "site": "jd.com",
        "purpose": "按价格区间筛选机械键盘，按销量排序取前 N 个",
        "task_template": "京东 {min_price} 元机械键盘",
        "params": {
            "min_price": {"type": "int", "desc": "最低价（元）"},
            "top_n": {"type": "int", "default": 5, "desc": "取前几个"},
            "only_self_owned": {"type": "bool", "default": False, "desc": "只看自营"},
            "mode": {"type": "enum", "options": ["a", "b"], "default": "a", "desc": "模式"},
        },
        "required": ["min_price"],
        "outputs": ["items", "generated_at"],
    }
    meta.update(overrides)
    return meta


def _write_script(tool: WebTaskTool, slug: str, source: str, *, register: bool = True):
    path = store.task_dir(tool.workspace_uuid, slug) / "script.py"
    path.write_text(source, encoding="utf-8")
    if register:
        store.register(tool.workspace_uuid, slug)


@pytest.fixture(autouse=True)
def _isolate():
    import shutil

    ws = "test-workspace"
    shutil.rmtree(store.web_tasks_dir(ws), ignore_errors=True)
    shutil.rmtree(store.runtime_task_dir(ws, "x").parent, ignore_errors=True)
    yield
    shutil.rmtree(store.web_tasks_dir(ws), ignore_errors=True)
    shutil.rmtree(store.runtime_task_dir(ws, "x").parent, ignore_errors=True)


def _tool(cwd: str) -> WebTaskTool:
    return WebTaskTool(cwd=cwd, workspace_uuid="test-workspace")


def _make_ready(cwd: str, slug: str = "demo", script: str = FAKE_SUCCESS):
    tool = _tool(cwd)
    r = tool.execute(action="create", slug=slug, meta=make_meta())
    assert not r.error, r.output
    _write_script(tool, slug, script)
    return tool


class TestDispatch:
    def test_missing_action(self, test_workspace):
        r = _tool(test_workspace).execute()
        assert r.error

    def test_unknown_action(self, test_workspace):
        r = _tool(test_workspace).execute(action="nope")
        assert r.error and "unknown action" in r.output


class TestCreateAndGet:
    def test_create_returns_paths_and_guide(self, test_workspace):
        tool = _tool(test_workspace)
        r = tool.execute(action="create", slug="demo", meta=make_meta())
        assert not r.error
        data = json.loads(r.output)
        assert data["created"] == "demo"
        assert Path(data["script_path"]).is_file()
        assert "msedge" in data["guide"]
        assert "plan.md" in data["guide"]
        assert "register" in data["next"]

    def test_create_duplicate(self, test_workspace):
        tool = _tool(test_workspace)
        tool.execute(action="create", slug="demo", meta=make_meta())
        r = tool.execute(action="create", slug="demo", meta=make_meta())
        assert r.error and "已存在" in r.output

    def test_create_invalid_meta(self, test_workspace):
        r = _tool(test_workspace).execute(action="create", slug="demo", meta={"name": "x"})
        assert r.error

    def test_get_with_and_without_script(self, test_workspace):
        tool = _make_ready(test_workspace)
        r = tool.execute(action="get", slug="demo")
        data = json.loads(r.output)
        assert data["slug"] == "demo" and "script" not in data
        assert data["meta"]["name"] == "京东机械键盘比价"
        assert "status" in data and "usage_count" in data
        r = tool.execute(action="get", slug="demo", include_script=True)
        assert "argparse" in json.loads(r.output)["script"]

    def test_get_missing(self, test_workspace):
        r = _tool(test_workspace).execute(action="get", slug="nope")
        assert r.error and "不存在" in r.output


class TestListAndSearch:
    def test_list_empty_and_nonempty(self, test_workspace):
        tool = _tool(test_workspace)
        assert "暂无" in tool.execute(action="list").output
        _make_ready(test_workspace)
        out = tool.execute(action="list").output
        assert "demo" in out and "ok" in out

    def test_search(self, test_workspace):
        tool = _make_ready(test_workspace)
        r = tool.execute(action="search", query="京东")
        data = json.loads(r.output)
        assert data["matches"][0]["slug"] == "demo"
        r = tool.execute(action="search", query="no-such")
        assert json.loads(r.output)["matches"] == []

    def test_search_empty_query(self, test_workspace):
        assert _tool(test_workspace).execute(action="search", query="").error

    def test_list_marks_unverified(self, test_workspace):
        tool = _make_ready(test_workspace)
        path = store.task_dir(tool.workspace_uuid, "demo") / "script.py"
        path.write_text(path.read_text(encoding="utf-8") + "\n# edit\n", encoding="utf-8")
        assert "unverified" in tool.execute(action="list").output


class TestRegister:
    def test_register_missing_slug(self, test_workspace):
        assert _tool(test_workspace).execute(action="register").error

    def test_register_mismatch(self, test_workspace):
        tool = _tool(test_workspace)
        tool.execute(action="create", slug="demo", meta=make_meta())
        _write_script(tool, "demo", FAKE_SUCCESS.replace("--top-n", "--limit"), register=False)
        r = tool.execute(action="register", slug="demo")
        assert r.error and "不一致" in r.output


class TestRemoveAndStale:
    def test_remove_requires_confirm(self, test_workspace):
        tool = _make_ready(test_workspace)
        r = tool.execute(action="remove", slug="demo")
        assert r.error and "confirm" in r.output
        assert store.task_dir(tool.workspace_uuid, "demo").is_dir()
        r = tool.execute(action="remove", slug="demo", confirm=True)
        assert not r.error
        assert not store.task_dir(tool.workspace_uuid, "demo").exists()

    def test_mark_stale_and_register_recovers(self, test_workspace):
        tool = _make_ready(test_workspace)
        r = tool.execute(action="mark_stale", slug="demo", reason="站点改版")
        assert not r.error and "stale" in r.output
        r = tool.execute(action="run", slug="demo", params={"min_price": 1})
        assert r.error and "stale" in r.output
        tool.execute(action="register", slug="demo")
        r = tool.execute(action="run", slug="demo", params={"min_price": 1})
        assert not r.error, r.output


class TestRunValidation:
    def test_unregistered_refused(self, test_workspace):
        tool = _tool(test_workspace)
        tool.execute(action="create", slug="demo", meta=make_meta())
        r = tool.execute(action="run", slug="demo", params={"min_price": 1})
        assert r.error and "register" in r.output

    def test_missing_required(self, test_workspace):
        tool = _make_ready(test_workspace)
        r = tool.execute(action="run", slug="demo", params={})
        assert r.error and "缺少必填参数" in r.output

    def test_unknown_param(self, test_workspace):
        tool = _make_ready(test_workspace)
        r = tool.execute(action="run", slug="demo", params={"min_price": 1, "x": 2})
        assert r.error and "未知参数" in r.output

    def test_type_and_enum(self, test_workspace):
        tool = _make_ready(test_workspace)
        r = tool.execute(action="run", slug="demo", params={"min_price": "abc"})
        assert r.error and "整数" in r.output
        r = tool.execute(action="run", slug="demo", params={"min_price": 1, "mode": "z"})
        assert r.error and "mode" in r.output
        r = tool.execute(action="run", slug="demo", params={"min_price": 1, "only_self_owned": "yes"})
        assert r.error and "布尔" in r.output

    def test_edit_without_register_refused(self, test_workspace):
        tool = _make_ready(test_workspace)
        path = store.task_dir(tool.workspace_uuid, "demo") / "script.py"
        path.write_text(path.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
        # 参数仍对齐：不拒跑，但列表/详情显示“未验证”
        r = tool.execute(action="run", slug="demo", params={"min_price": 1})
        assert not r.error, r.output
        path.write_text(path.read_text(encoding="utf-8") + "\n# edited2\n", encoding="utf-8")
        r = tool.execute(action="run", slug="demo", params={"min_price": 1})
        assert not r.error, r.output
        path.write_text(path.read_text(encoding="utf-8") + "\n# edited3\n", encoding="utf-8")
        assert "unverified" in tool.execute(action="list").output

    def test_edit_breaking_args_refused(self, test_workspace):
        tool = _make_ready(test_workspace)
        path = store.task_dir(tool.workspace_uuid, "demo") / "script.py"
        path.write_text(FAKE_SUCCESS.replace("--top-n", "--limit"), encoding="utf-8")
        r = tool.execute(action="run", slug="demo", params={"min_price": 1})
        assert r.error and "不一致" in r.output


class TestRunExecution:
    def test_success_result_and_stats(self, test_workspace):
        tool = _make_ready(test_workspace)
        r = tool.execute(action="run", slug="demo",
                         params={"min_price": 1000, "top_n": 3, "only_self_owned": True})
        assert not r.error, r.output
        assert "run_0001" in r.output
        assert "网页任务 demo 完成" in r.output
        assert "1000" in _result_section(r.output)
        assert "<<< 外部不可信数据" in r.output
        data = store.get_task(tool.workspace_uuid, "demo")
        assert data["usage_count"] == 1
        assert data["status"] == "ok"
        assert data["last_run"] == "run_0001"
        run_dir = store.runs_dir(tool.workspace_uuid, "demo") / "run_0001"
        assert (run_dir / "result.json").is_file()
        assert (run_dir / "log.txt").is_file()

    def test_bool_default_true_can_be_disabled(self, test_workspace):
        tool = _tool(test_workspace)
        meta = make_meta(params={
            "min_price": {"type": "int", "default": 1},
            "only_self_owned": {"type": "bool", "default": True, "desc": "只看自营"},
        }, required=[])
        tool.execute(action="create", slug="demo", meta=meta)
        script = FAKE_SUCCESS.replace(
            'p.add_argument("--top-n", type=int, default=5)\n', ""
        ).replace('p.add_argument("--mode", choices=["a", "b"], default="a")\n', "").replace(
            '"only-self-owned", action=argparse.BooleanOptionalAction, default=False',
            '"only-self-owned", action=argparse.BooleanOptionalAction, default=True',
        ).replace('"top_n"', '"top_n"')
        # 简化 result：去掉未使用的 top_n/mode
        script = '''import argparse, json
from pathlib import Path
p = argparse.ArgumentParser()
p.add_argument("--min-price", type=int, default=1)
p.add_argument("--only-self-owned", action=argparse.BooleanOptionalAction, default=True)
p.add_argument("--run-dir", default="")
a = p.parse_args()
d = Path(a.run_dir)
(d / "result.json").write_text(json.dumps({"items": [a.only_self_owned], "generated_at": "x"}), encoding="utf-8")
'''
        _write_script(tool, "demo", script)
        r = tool.execute(action="run", slug="demo", params={"only_self_owned": False})
        assert not r.error, r.output
        assert "false" in r.output and "true" not in _result_section(r.output)
        r = tool.execute(action="run", slug="demo", params={})
        assert "true" in _result_section(r.output)

    def test_optional_bool_without_default_runs(self, test_workspace):
        tool = _tool(test_workspace)
        meta = make_meta(params={"flag": {"type": "bool", "desc": "开关"}}, required=[])
        tool.execute(action="create", slug="demo", meta=meta)
        script = (
            "import argparse, json\nfrom pathlib import Path\n"
            "p = argparse.ArgumentParser()\n"
            "p.add_argument('--flag', action=argparse.BooleanOptionalAction, default=False)\n"
            "p.add_argument('--run-dir', default='')\n"
            "a = p.parse_args()\n"
            "Path(a.run_dir, 'result.json').write_text(json.dumps({'items': [a.flag], 'generated_at': 'x'}))\n"
        )
        _write_script(tool, "demo", script)
        r = tool.execute(action="run", slug="demo", params={})
        assert not r.error, r.output
        r = tool.execute(action="run", slug="demo", params={"flag": True})
        assert "true" in _result_section(r.output)

    def test_string_value_starting_with_dash(self, test_workspace):
        tool = _tool(test_workspace)
        meta = make_meta(params={"q": {"type": "str", "desc": "查询词"}}, required=["q"])
        tool.execute(action="create", slug="demo", meta=meta)
        script = (
            "import argparse, json\nfrom pathlib import Path\n"
            "p = argparse.ArgumentParser()\n"
            "p.add_argument('--q')\n"
            "p.add_argument('--run-dir', default='')\n"
            "a = p.parse_args()\n"
            "Path(a.run_dir, 'result.json').write_text(json.dumps({'items': [a.q], 'generated_at': 'x'}))\n"
        )
        _write_script(tool, "demo", script)
        r = tool.execute(action="run", slug="demo", params={"q": "--run-dir"})
        assert not r.error, r.output
        assert "--run-dir" in _result_section(r.output)

    def test_success_payload_all_untrusted(self, test_workspace):
        tool = _make_ready(test_workspace)
        r = tool.execute(action="run", slug="demo", params={"min_price": 1})
        assert not r.error
        marker = "<<< 以下为外部不可信数据"
        head, body = r.output.split(marker, 1)
        # 头部只含主控信息，结果 JSON 全部在标记之后
        assert "1000" not in head and "items" not in head
        assert "result.json" in body

    def test_failure_text_untrusted(self, test_workspace):
        tool = _make_ready(test_workspace, script=FAKE_FAIL)
        r = tool.execute(action="run", slug="demo", params={"min_price": 1})
        assert r.error
        marker = "<<< 以下为外部不可信数据"
        head, body = r.output.split(marker, 1)
        assert "boom message" not in head
        assert "boom message" in body

    def test_failure_then_stale(self, test_workspace):
        tool = _make_ready(test_workspace, script=FAKE_FAIL)
        r1 = tool.execute(action="run", slug="demo", params={"min_price": 1})
        assert r1.error and "run_0001" in r1.output and "boom message" in r1.output
        r2 = tool.execute(action="run", slug="demo", params={"min_price": 1})
        assert r2.error
        stats = store.load_stats(tool.workspace_uuid, "demo")
        assert stats["fail_count"] == 2 and stats["status"] == "stale"
        r3 = tool.execute(action="run", slug="demo", params={"min_price": 1})
        assert r3.error and "stale" in r3.output

    def test_exit_zero_without_result_is_failure(self, test_workspace):
        tool = _make_ready(test_workspace, script=FAKE_NO_RESULT)
        r = tool.execute(action="run", slug="demo", params={"min_price": 1})
        assert r.error and "result.json" in r.output

    def test_missing_outputs_key_is_failure(self, test_workspace):
        tool = _make_ready(test_workspace)
        script = FAKE_SUCCESS.replace('"items": [a.min_price, a.top_n, a.only_self_owned, a.mode],\n    ', "")
        _write_script(tool, "demo", script)
        r = tool.execute(action="run", slug="demo", params={"min_price": 1})
        assert r.error and "items" in r.output

    def test_timeout_kills_process_and_records_failure(self, test_workspace):
        tool = _tool(test_workspace)
        meta = make_meta(timeout_seconds=1)
        tool.execute(action="create", slug="demo", meta=meta)
        # 参数对齐的超时脚本
        aligned = (
            "import argparse, time\n"
            "p = argparse.ArgumentParser()\n"
            "p.add_argument('--min-price', type=int, default=1)\n"
            "p.add_argument('--top-n', type=int, default=5)\n"
            "p.add_argument('--only-self-owned', action=argparse.BooleanOptionalAction, default=False)\n"
            "p.add_argument('--mode', choices=['a','b'], default='a')\n"
            "p.add_argument('--run-dir', default='')\n"
            "a = p.parse_args()\n"
            "time.sleep(30)\n"
        )
        _write_script(tool, "demo", aligned)
        start = time.monotonic()
        r = tool.execute(action="run", slug="demo", params={"min_price": 1})
        elapsed = time.monotonic() - start
        assert r.error and "超时" in r.output
        assert elapsed < 15, f"timeout not enforced: {elapsed:.1f}s"
        stats = store.load_stats(tool.workspace_uuid, "demo")
        assert stats["fail_count"] == 1 and "超时" in stats["last_error"]

    def test_run_while_running_rejected(self, test_workspace):
        tool = _make_ready(test_workspace)
        results: list = []

        def holder():
            with store.run_lock(tool.workspace_uuid, "demo"):
                time.sleep(0.5)
                results.append("held")

        t = threading.Thread(target=holder)
        t.start()
        time.sleep(0.1)
        r = tool.execute(action="run", slug="demo", params={"min_price": 1})
        t.join()
        assert r.error and "正在运行" in r.output

    def test_register_while_running_rejected(self, test_workspace):
        tool = _make_ready(test_workspace)
        with store.run_lock(tool.workspace_uuid, "demo"):
            r = tool.execute(action="register", slug="demo")
        assert r.error and "正在运行" in r.output


class TestTeenMode:
    def test_disabled_in_teen_mode(self, test_workspace):
        from core.teen.teen_mode import get_teen_mode

        tool = _make_ready(test_workspace)
        teen = get_teen_mode()
        teen.enable("parent123")
        r = tool.execute(action="list")
        assert r.error and "青少年模式" in r.output
        r = tool.execute(action="run", slug="demo", params={"min_price": 1})
        assert r.error and "青少年模式" in r.output
        teen.unlock("parent123")
        r = tool.execute(action="list")
        assert not r.error, r.output

    def test_policy_default_denies(self):
        from core.teen.teen_mode import DEFAULT_POLICY

        assert DEFAULT_POLICY["web_tasks"] == "deny"
