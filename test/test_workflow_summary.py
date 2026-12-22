"""确定性 summary.md 渲染单测。"""

from __future__ import annotations

from types import SimpleNamespace

from core.workflows.summary import render_summary


def _workflow():
    return SimpleNamespace(
        id="wf123456",
        name="测试工作流",
        description="描述",
        inputs={
            "type": "object",
            "properties": {
                "url": {"type": "string", "title": "网址"},
                "password": {"type": "string", "format": "password", "title": "密码"},
            },
        },
        steps=[
            SimpleNamespace(id="s1aaaaaa", name="抓取", executor="script",
                            outputs=["articles", "count"]),
            SimpleNamespace(id="s2bbbbbb", name="汇总", executor="worker",
                            outputs=["report"]),
        ],
    )


def _state(**overrides):
    base = dict(
        status="completed",
        outcome="done",
        workflow_run_id="20261222_120000_ab12",
        started_at="2026-12-22 12:00:00",
        finished_at="2026-12-22 12:00:05",
        duration_ms=5000,
        run_inputs={"url": "https://x", "password": "***"},
        items={
            "s1aaaaaa": {"status": "done", "run_id": "run_0001",
                         "result_path": ".cili/runtime/w/steps/s1/runs/run_0001/result.json",
                         "run_dir": ".cili/runtime/w/steps/s1/runs/run_0001"},
            "s2bbbbbb": {"status": "done", "run_id": "run_0002"},
        },
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _results():
    return {
        "s1aaaaaa": {
            "status": "done",
            "summary": "抓到 2 篇",
            "articles": ["a", "b"],
            "count": 2,
            "artifacts": ["workflows/测试工作流-wf123456/artifacts/r/s1.json"],
            "generated_at": "2026-12-22 12:00:02",
        },
        "s2bbbbbb": {
            "status": "done",
            "summary": "报告已生成",
            "report": "out/report.md",
            "generated_at": "2026-12-22 12:00:05",
        },
    }


def test_render_summary_done_is_deterministic():
    wf, st, res = _workflow(), _state(), _results()
    text = render_summary(wf, st, res)
    assert text == render_summary(wf, st, res)
    assert "# 测试工作流" in text
    assert "- 状态：完成" in text
    assert "20261222_120000_ab12" in text
    assert "- 网址：https://x" in text
    assert "password" not in text  # 只渲染有值的可见输入
    assert "### 1. 抓取（script）— 完成" in text
    assert "- 运行：run_0001" in text
    assert "articles: [\"a\", \"b\"]" in text
    assert "count: 2" in text
    assert "[workflows/测试工作流-wf123456/artifacts/r/s1.json]" in text
    assert "- 结果文件：`.cili/runtime/w/steps/s1/runs/run_0001/result.json`" in text
    assert "## 结果" in text
    assert text.rstrip().endswith("报告已生成")


def test_render_summary_partial_outdated_and_blocked():
    wf, st, res = _workflow(), _state(outcome="partial"), _results()
    st.items["s2bbbbbb"]["outdated"] = True
    text = render_summary(wf, st, res)
    assert "部分完成" in text
    assert "### 2. 汇总（worker）— 完成（已过期，下游未重跑）" in text
    assert "结果可能过期" in text

    st2 = _state(outcome="blocked")
    st2.items["s2bbbbbb"] = {"status": "blocked", "run_id": "run_0002",
                             "blocked_reason": "缺少权限"}
    res2 = dict(res)
    res2["s2bbbbbb"] = {"status": "blocked", "summary": "被阻止",
                        "blocked_reason": "缺少权限",
                        "generated_at": "2026-12-22 12:00:05"}
    text2 = render_summary(wf, st2, res2)
    assert "- 受阻原因：缺少权限" in text2
    assert "受阻：缺少权限" in text2


def test_render_summary_failed_and_redaction():
    wf, st = _workflow(), _state(outcome="failed")
    st.items["s2bbbbbb"] = {"status": "failed", "error": "脚本失败 pw S3CR3T-v9",
                            "run_id": "run_0002"}
    text = render_summary(wf, st, {"s1aaaaaa": _results()["s1aaaaaa"]},
                          secrets=["S3CR3T-v9"])
    assert "### 2. 汇总（worker）— 失败" in text
    assert "S3CR3T-v9" not in text
    assert "pw ***" in text
    assert "失败：脚本失败 pw ***" in text


def test_render_summary_failed_step_ignores_stale_done_result():
    wf, st = _workflow(), _state(outcome="failed")
    st.items["s2bbbbbb"] = {"status": "failed", "error": "脚本退出码 1",
                            "run_id": "run_0002"}
    res = _results()
    res["s2bbbbbb"] = {
        "status": "done", "summary": "不应展示的假成功", "report": "out/report.md",
    }
    text = render_summary(wf, st, res)
    assert "### 2. 汇总（worker）— 失败" in text
    assert "不应展示的假成功" not in text
    assert "失败：脚本退出码 1" in text


def test_render_summary_no_results():
    wf, st = _workflow(), _state(status="idle", outcome="idle")
    st.items = {}
    text = render_summary(wf, st, {})
    assert "（暂无结果）" in text
    assert "### 1. 抓取（script）— 未运行" in text