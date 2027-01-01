"""web_task 存储层测试：路径/校验/目录扫描/搜索/创建/登记/回写/stale/运行目录。"""

from __future__ import annotations

import ast
import json
import threading
from pathlib import Path

import pytest

from core.web_tasks import store
from core.web_tasks.store import WebTaskBusyError, WebTaskError


def make_meta(**overrides):
    meta = {
        "name": "京东机械键盘比价",
        "site": "jd.com",
        "purpose": "按价格区间筛选机械键盘，按销量排序取前 N 个",
        "task_template": "京东 {min_price}-{max_price} 元机械键盘按销量排序前 {top_n}",
        "params": {
            "min_price": {"type": "int", "desc": "最低价（元）"},
            "max_price": {"type": "int", "desc": "最高价（元）"},
            "top_n": {"type": "int", "default": 5, "desc": "取前几个"},
            "only_self_owned": {"type": "bool", "default": False, "desc": "只看自营"},
        },
        "required": ["min_price", "max_price"],
        "outputs": ["items", "generated_at"],
    }
    meta.update(overrides)
    return meta


@pytest.fixture
def ws():
    return "test-workspace"


@pytest.fixture(autouse=True)
def _isolate(ws):
    """每个用例从空的任务目录与 runtime 开始。"""
    import shutil

    root = store.web_tasks_dir(ws)
    rt = store.runtime_task_dir(ws, "x").parent
    shutil.rmtree(root, ignore_errors=True)
    shutil.rmtree(rt, ignore_errors=True)
    yield
    shutil.rmtree(root, ignore_errors=True)
    shutil.rmtree(rt, ignore_errors=True)


class TestPaths:
    def test_layout(self, ws):
        assert store.web_tasks_dir(ws).name == "web-tasks"
        assert store.task_dir(ws, "demo").parent == store.web_tasks_dir(ws)
        rtdir = store.runtime_task_dir(ws, "demo")
        assert rtdir.parent.name == "web-tasks"
        assert rtdir.parent.parent.name == "runtime"


class TestValidateMeta:
    def test_ok(self):
        meta = store.validate_meta(make_meta(), "demo")
        assert meta["slug"] == "demo"
        assert meta["required"] == ["min_price", "max_price"]
        assert meta["timeout_seconds"] == store.DEFAULT_TIMEOUT_SECONDS
        assert meta["required"] != []

    @pytest.mark.parametrize("slug", ["", "A", "a_b", "-a", "a" * 49, "a b"])
    def test_bad_slug(self, slug):
        with pytest.raises(WebTaskError):
            store.validate_slug(slug)

    def test_missing_required_fields(self):
        for key in ("name", "site", "purpose"):
            bad = make_meta()
            bad[key] = " "
            with pytest.raises(WebTaskError):
                store.validate_meta(bad, "demo")

    def test_slug_mismatch(self):
        with pytest.raises(WebTaskError):
            store.validate_meta({**make_meta(), "slug": "other"}, "demo")

    def test_bad_param_type(self):
        with pytest.raises(WebTaskError):
            store.validate_meta(make_meta(params={"x": {"type": "date"}}), "demo")

    def test_enum_requires_options(self):
        with pytest.raises(WebTaskError):
            store.validate_meta(make_meta(params={"x": {"type": "enum"}}), "demo")
        with pytest.raises(WebTaskError):
            store.validate_meta(make_meta(params={"x": {"type": "enum", "options": []}}), "demo")
        base = make_meta(params={"x": {"type": "enum", "options": ["a"]}}, required=[])
        ok = store.validate_meta(base, "demo")
        assert ok["params"]["x"]["options"] == ["a"]

    def test_required_subset(self):
        with pytest.raises(WebTaskError):
            store.validate_meta(make_meta(required=["nope"]), "demo")

    def test_default_type_mismatch(self):
        with pytest.raises(WebTaskError):
            store.validate_meta(make_meta(params={"n": {"type": "int", "default": "x"}}), "demo")
        with pytest.raises(WebTaskError):
            store.validate_meta(
                make_meta(params={"m": {"type": "enum", "options": ["a"], "default": "b"}}), "demo"
            )

    def test_bad_timeout(self):
        with pytest.raises(WebTaskError):
            store.validate_meta(make_meta(timeout_seconds=0), "demo")


class TestParseScriptArgs:
    def test_flags(self):
        src = (
            "import argparse\n"
            "p = argparse.ArgumentParser()\n"
            "p.add_argument('--min-price', type=int)\n"
            "p.add_argument('--only-self-owned', action=argparse.BooleanOptionalAction)\n"
            "p.add_argument('--run-dir')\n"
            "p.add_argument('-v', '--verbose')\n"
        )
        assert store.parse_script_args(src) == {"min_price", "only_self_owned", "verbose"}

    def test_bad_syntax(self):
        with pytest.raises(WebTaskError):
            store.parse_script_args("def broken(:\n")

    def test_no_prefixed_param_kept(self):
        src = (
            "p.add_argument('--no-cache', action='store_true')\n"
            "p.add_argument('--no-flag', action=argparse.BooleanOptionalAction)\n"
        )
        # --no-cache 是独立参数；--no-flag 只有 --no- 形式，保留为 no_flag
        assert store.parse_script_args(src) == {"no_cache", "no_flag"}

    def test_inspect_flags_bool_and_run_dir(self):
        src = (
            "import argparse\n"
            "p = argparse.ArgumentParser()\n"
            "p.add_argument('--flag', action=argparse.BooleanOptionalAction)\n"
            "p.add_argument('--pair', '--no-pair', dest='pair')\n"
            "p.add_argument('--plain', action='store_true')\n"
            "p.add_argument('--run-dir', default='')\n"
        )
        info = store.inspect_script_args(src)
        assert info["names"] == {"flag", "pair", "plain"}
        assert info["has_run_dir"] is True
        assert info["boolean_optional"] == {"flag", "pair"}

    def test_ignores_non_literal(self):
        src = "p.add_argument(flag_var)\np.add_argument('--ok')\n"
        assert store.parse_script_args(src) == {"ok"}


class TestCreateAndRegister:
    def test_create_writes_files_and_runtime(self, ws):
        result = store.create_task(ws, "jd-keyboard", make_meta())
        tdir = store.task_dir(ws, "jd-keyboard")
        assert (tdir / "meta.json").is_file()
        assert (tdir / "script.py").is_file()
        assert store.runtime_task_dir(ws, "jd-keyboard").is_dir()
        assert result["script_path"].endswith("script.py")
        assert "msedge" in result["guide"]
        meta = json.loads((tdir / "meta.json").read_text(encoding="utf-8"))
        assert meta["slug"] == "jd-keyboard"
        assert "status" not in meta
        assert meta["created_at"] and meta["updated_at"]
        # 骨架可解析，且 argparse 参数与 meta.params 一一对应
        source = (tdir / "script.py").read_text(encoding="utf-8")
        ast.parse(source)
        assert "BooleanOptionalAction" in source
        assert store.parse_script_args(source) == set(meta["params"])
        # 未登记
        stats = store.load_stats(ws, "jd-keyboard")
        assert stats["status"] == "unregistered"
        assert store.get_task(ws, "jd-keyboard")["status"] == "unregistered"

    def test_create_rejects_duplicate(self, ws):
        store.create_task(ws, "demo", make_meta())
        with pytest.raises(WebTaskError, match="已存在"):
            store.create_task(ws, "demo", make_meta())

    def test_create_strips_extra_meta_fields(self, ws):
        meta = make_meta()
        meta.update({"status": "ok", "usage_count": 99, "junk": 1})
        store.create_task(ws, "demo", meta)
        saved = json.loads((store.task_dir(ws, "demo") / "meta.json").read_text(encoding="utf-8"))
        for key in ("status", "usage_count", "junk"):
            assert key not in saved

    def test_required_bool_renders_required(self, ws):
        store.create_task(ws, "demo", make_meta(
            params={"flag": {"type": "bool", "desc": "开关"}}, required=["flag"],
        ))
        source = (store.task_dir(ws, "demo") / "script.py").read_text(encoding="utf-8")
        assert '"--flag", action=argparse.BooleanOptionalAction, required=True' in source
        store.register(ws, "demo")

    def test_register_ok_clears_stale(self, ws):
        store.create_task(ws, "demo", make_meta())
        store.mark_stale(ws, "demo", "站点改版")
        assert store.load_stats(ws, "demo")["status"] == "stale"
        result = store.register(ws, "demo")
        assert result["params"] == ["max_price", "min_price", "only_self_owned", "top_n"]
        stats = store.load_stats(ws, "demo")
        assert stats["status"] == "ok"
        assert stats["stale_reason"] == ""
        assert stats["fail_count"] == 0
        assert stats["script_sha1"] == store.script_sha1(ws, "demo")
        assert store.get_task(ws, "demo")["status"] == "ok"

    def test_load_meta_non_dict_raises_webtaskerror(self, ws):
        store.create_task(ws, "demo", make_meta())
        (store.task_dir(ws, "demo") / "meta.json").write_text("[]", encoding="utf-8")
        with pytest.raises(WebTaskError):
            store.load_meta(ws, "demo")

    def test_list_survives_bad_stats(self, ws):
        store.create_task(ws, "demo", make_meta())
        store.register(ws, "demo")
        store.stats_path(ws, "demo").write_text(
            '{"status": "ok", "usage_count": "abc", "fail_count": null}',
            encoding="utf-8",
        )
        entries = store.list_tasks(ws)
        assert entries[0]["usage_count"] == 0 and entries[0]["fail_count"] == 0

    def test_purpose_with_backslash_renders_valid_python(self, ws):
        meta = make_meta(purpose="把发票下载到 C:\\Users\\me\\发票")
        store.create_task(ws, "demo", meta)
        source = (store.task_dir(ws, "demo") / "script.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        assert ast.get_docstring(tree).startswith("把发票下载到 C:\\Users\\me\\发票")
        assert not source.startswith('#!/usr/bin/env python3\n""""')
        store.register(ws, "demo")

    def test_register_rejects_store_true_bool(self, ws):
        store.create_task(ws, "demo", make_meta(
            params={"flag": {"type": "bool", "default": False}}, required=[],
        ))
        script = store.task_dir(ws, "demo") / "script.py"
        script.write_text(
            "import argparse\np = argparse.ArgumentParser()\n"
            "p.add_argument('--flag', action='store_true')\n"
            "p.add_argument('--run-dir', default='')\n",
            encoding="utf-8",
        )
        with pytest.raises(WebTaskError, match="BooleanOptionalAction"):
            store.register(ws, "demo")

    def test_register_requires_run_dir(self, ws):
        store.create_task(ws, "demo", make_meta(params={"min_price": {"type": "int"}}, required=["min_price"]))
        script = store.task_dir(ws, "demo") / "script.py"
        script.write_text(
            "import argparse\np = argparse.ArgumentParser()\n"
            "p.add_argument('--min-price', type=int, required=True)\n",
            encoding="utf-8",
        )
        with pytest.raises(WebTaskError, match="run-dir"):
            store.register(ws, "demo")

    def test_register_param_mismatch(self, ws):
        store.create_task(ws, "demo", make_meta())
        script = store.task_dir(ws, "demo") / "script.py"
        source = script.read_text(encoding="utf-8").replace("--top-n", "--limit")
        script.write_text(source, encoding="utf-8")
        with pytest.raises(WebTaskError, match="不一致"):
            store.register(ws, "demo")
        assert store.load_stats(ws, "demo")["status"] == "unregistered"

    def test_register_missing_script(self, ws):
        store.create_task(ws, "demo", make_meta())
        (store.task_dir(ws, "demo") / "script.py").unlink()
        with pytest.raises(WebTaskError, match="script.py 不存在"):
            store.register(ws, "demo")

    def test_register_nonexistent(self, ws):
        with pytest.raises(WebTaskError, match="不存在"):
            store.register(ws, "nope")

    def test_edited_script_shows_unverified(self, ws):
        store.create_task(ws, "demo", make_meta())
        store.register(ws, "demo")
        script = store.task_dir(ws, "demo") / "script.py"
        script.write_text(script.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
        assert store.get_task(ws, "demo")["status"] == "unverified"

    def test_remove(self, ws):
        store.create_task(ws, "demo", make_meta())
        store.register(ws, "demo")
        store.remove_task(ws, "demo")
        assert not store.task_dir(ws, "demo").exists()
        assert not store.runtime_task_dir(ws, "demo").exists()
        with pytest.raises(WebTaskError, match="不存在"):
            store.remove_task(ws, "demo")


class TestListAndSearch:
    def _two_tasks(self, ws):
        store.create_task(ws, "jd-keyboard", make_meta())
        store.register(ws, "jd-keyboard")
        store.create_task(ws, "invoice-pull", {
            "name": "发票下载", "site": "invoice.example.com",
            "purpose": "每周下载电子发票 PDF", "params": {"week": {"type": "str", "desc": "周次"}},
            "required": ["week"],
        })
        store.register(ws, "invoice-pull")

    def test_list_skips_invalid_meta(self, ws):
        self._two_tasks(ws)
        bad = store.task_dir(ws, "broken")
        bad.mkdir(parents=True)
        (bad / "meta.json").write_text("{not json", encoding="utf-8")
        slugs = [e["slug"] for e in store.list_tasks(ws)]
        assert slugs == ["invoice-pull", "jd-keyboard"]

    def test_search_and_multiple_terms(self, ws):
        self._two_tasks(ws)
        hits = store.search_tasks(ws, "京东 键盘")
        assert [h["slug"] for h in hits] == ["jd-keyboard"]
        assert hits[0]["params"]["min_price"] == "最低价（元）"
        assert hits[0]["status"] == "ok"
        # 多词 AND："jd" 命中 site，但 "zzz" 无字段命中 → 不匹配
        assert store.search_tasks(ws, "jd zzz") == []
        assert store.search_tasks(ws, "jd.com 键盘")[0]["slug"] == "jd-keyboard"

    def test_search_case_insensitive_and_field_weight(self, ws):
        self._two_tasks(ws)
        assert store.search_tasks(ws, "JD")[0]["slug"] == "jd-keyboard"
        # site/name 命中权重高于 purpose：先匹配到 invoice 的站点，再匹配到 jd 的用途
        hits = store.search_tasks(ws, "电子发票")
        assert hits and hits[0]["slug"] == "invoice-pull"

    def test_search_usage_tiebreak(self, ws):
        self._two_tasks(ws)
        store.record_run(ws, "invoice-pull", ok=True, run_name="run_0001")
        hits = store.search_tasks(ws, "example")
        assert hits[0]["slug"] == "invoice-pull"

    def test_search_empty_query(self, ws):
        with pytest.raises(WebTaskError):
            store.search_tasks(ws, "  ")

    def test_search_no_match(self, ws):
        self._two_tasks(ws)
        assert store.search_tasks(ws, "nothing-here") == []


class TestStatsAndRuns:
    def test_record_run_success_resets_and_refreshes(self, ws):
        store.create_task(ws, "demo", make_meta())
        store.register(ws, "demo")
        store.record_run(ws, "demo", ok=False, error="boom", run_name="run_0001")
        store.record_run(ws, "demo", ok=True, run_name="run_0002")
        stats = store.load_stats(ws, "demo")
        assert stats["usage_count"] == 1
        assert stats["fail_count"] == 0
        assert stats["last_error"] == ""
        assert stats["last_verified"]
        assert stats["last_run"] == "run_0002"
        assert stats["status"] == "ok"

    def test_two_failures_mark_stale(self, ws):
        store.create_task(ws, "demo", make_meta())
        store.register(ws, "demo")
        store.record_run(ws, "demo", ok=False, error="e1", run_name="run_0001")
        assert store.load_stats(ws, "demo")["status"] == "ok"
        store.record_run(ws, "demo", ok=False, error="e2", run_name="run_0002")
        stats = store.load_stats(ws, "demo")
        assert stats["status"] == "stale"
        assert stats["stale_reason"] == "e2"

    def test_success_after_edit_refreshes_sha(self, ws):
        store.create_task(ws, "demo", make_meta())
        store.register(ws, "demo")
        script = store.task_dir(ws, "demo") / "script.py"
        script.write_text(script.read_text(encoding="utf-8") + "\n# c\n", encoding="utf-8")
        assert store.get_task(ws, "demo")["status"] == "unverified"
        store.record_run(ws, "demo", ok=True, run_name="run_0001")
        assert store.get_task(ws, "demo")["status"] == "ok"

    def test_next_run_dir_increments_and_exclusive(self, ws):
        d1, n1 = store.next_run_dir(ws, "demo")
        d2, n2 = store.next_run_dir(ws, "demo")
        assert (n1, n2) == ("run_0001", "run_0002")
        assert d1 != d2 and d1.is_dir() and d2.is_dir()

    def test_next_run_dir_concurrent(self, ws):
        names: list[str] = []
        lock = threading.Lock()

        def worker():
            _d, name = store.next_run_dir(ws, "demo")
            with lock:
                names.append(name)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(set(names)) == 8


class TestLocks:
    def test_run_lock_blocks_admin_ops(self, ws):
        store.create_task(ws, "demo", make_meta())
        store.register(ws, "demo")
        with store.run_lock(ws, "demo"):
            with pytest.raises(WebTaskBusyError):
                store.remove_task(ws, "demo")
            with pytest.raises(WebTaskBusyError):
                store.register(ws, "demo")
            with pytest.raises(WebTaskBusyError):
                store.mark_stale(ws, "demo", "x")
            with pytest.raises(WebTaskBusyError):
                with store.run_lock(ws, "demo"):
                    pass
        # 释放后可操作
        store.remove_task(ws, "demo")
        assert not store.task_dir(ws, "demo").exists()


class TestTemplate:
    def test_template_renders_valid_python_for_no_params(self, ws):
        store.create_task(ws, "plain", {
            "name": "简单", "site": "example.com", "purpose": "无参数任务",
            "params": {},
        })
        source = (store.task_dir(ws, "plain") / "script.py").read_text(encoding="utf-8")
        ast.parse(source)
        assert store.parse_script_args(source) == frozenset()
        assert Path(store.task_dir(ws, "plain") / "script.py").is_file()
