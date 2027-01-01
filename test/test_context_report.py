"""上下文报告：last_request、三桶用量、stale 与消息数聚合。"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

from core.prompt.context_report import build_context_report


class _Session:
    def __init__(self, session_dir: Path, metadata=None, messages=None):
        self.session_dir = session_dir
        self.metadata = metadata or {}
        self._messages = messages or []

    def get_usage(self):
        return {}

    def get_valid_messages(self):
        return self._messages


class _Runner:
    def __init__(self, usage, *, server_usage=None, session=None, model=None):
        self._usage = usage
        self._last_server_usage = server_usage
        self.session = session
        self.model = model

    def get_usage(self):
        return copy.deepcopy(self._usage)


def _model(max_tokens=10000):
    return SimpleNamespace(max_context_tokens=max_tokens, protocol="anthropic", name="m")


def _base_usage():
    return {
        "input_tokens": 100,
        "output_tokens": 20,
        "api_calls": 3,
        "cache_read_tokens": 300,
        "cache_creation_tokens": 50,
        "kinds": {
            "main": {
                "input_tokens": 40,
                "output_tokens": 8,
                "api_calls": 2,
                "cache_read_tokens": 300,
                "cache_creation_tokens": 50,
            },
            "compact": {
                "input_tokens": 60,
                "output_tokens": 12,
                "api_calls": 1,
                "cache_read_tokens": 0,
                "cache_creation_tokens": 0,
            },
        },
    }


def test_last_request_from_runner_memory_and_ratio():
    runner = _Runner({}, model=_model(), server_usage={
        "prompt_tokens": 800, "output_tokens": 200,
        "total_tokens": 1000, "model": "m", "protocol": "anthropic",
        "captured_at": "2026-12-05 10:00:00",
    })
    report = build_context_report(runner=runner, config=None)
    assert report["last_request"]["total_tokens"] == 1000
    assert report["last_request"]["ratio"] == 0.1
    assert report["thresholds"]["remaining_tokens"] == 9000
    # M=10000，模型未配 max_output_tokens → R_out=0，compact_line=10000-800=9200
    assert report["thresholds"]["compact_threshold_tokens"] == 9200
    assert report["thresholds"]["soft_context_tokens"] == 9200
    assert report["thresholds"]["warn_threshold_tokens"] == 7500
    assert report["thresholds"]["blocking_threshold_tokens"] == 9800


def test_last_request_falls_back_to_session_metadata():
    tmp = Path(".")
    session = _Session(tmp, metadata={
        "last_server_usage": {"prompt_tokens": 500, "output_tokens": 100},
    })
    report = build_context_report(runner=None, session=session, config=None)
    assert report["last_request"]["total_tokens"] == 600
    assert report["last_request"]["captured_at"] == ""


def test_no_server_usage_returns_none():
    report = build_context_report(runner=_Runner({}), config=None)
    assert report["last_request"] is None
    assert report["thresholds"]["max_context_tokens"] == 0


def test_usage_buckets_main_compact_subagent(tmp_path):
    exec_dir = tmp_path / "exec_1"
    exec_dir.mkdir()
    (exec_dir / "meta.json").write_text(json.dumps({
        "metadata": {
            "exec_id": "exec_1",
            "usage": {
                "input_tokens": 7, "output_tokens": 3, "api_calls": 1,
                "cache_read_tokens": 0, "cache_creation_tokens": 0,
            },
            "stats": {"message_count": 4},
        },
    }), encoding="utf-8")
    session = _Session(tmp_path, messages=[
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "yo"},
    ])
    runner = _Runner(_base_usage(), session=session)

    report = build_context_report(runner=runner, config=None)

    usage = report["usage"]
    assert usage["main"]["input_tokens"] == 40
    assert usage["compact"]["input_tokens"] == 60
    assert usage["subagent"]["input_tokens"] == 7
    assert usage["total"]["input_tokens"] == 107
    assert usage["cache_hit_ratio"] == round(300 / (107 + 300 + 50), 4)
    assert report["session"]["main_message_count"] == 2
    assert report["session"]["subagent_message_count"] == 4
    assert report["session"]["message_count"] == 6
    assert report["session"]["user_turn_count"] == 1


def test_model_switch_over_hard_line_marked():
    """模型切换后旧请求值超 100%：保留旧模型标记并注明仅参考（设计 5.10.12）。"""
    runner = _Runner({}, model=_model(10000), server_usage={
        "prompt_tokens": 11000, "output_tokens": 1000,
        "total_tokens": 12000, "model": "old-model", "protocol": "anthropic",
        "captured_at": "2026-12-05 10:00:00",
    })
    report = build_context_report(runner=runner, config=None)
    last = report["last_request"]
    assert last["ratio"] == 1.2
    assert last["model"] == "old-model"
    assert last["model_changed"] is True
    assert last["note"] == "模型已切换，旧值仅参考"


def test_model_switch_below_hard_line_not_marked():
    runner = _Runner({}, model=_model(10000), server_usage={
        "prompt_tokens": 5000, "output_tokens": 500,
        "total_tokens": 5500, "model": "old-model",
    })
    last = build_context_report(runner=runner, config=None)["last_request"]
    assert not last.get("model_changed")


def test_exec_scan_cached_within_ttl(tmp_path, monkeypatch):
    """轮询取报告不重复扫 exec 目录；超过 TTL 才重新扫描（设计 5.10.10）。"""
    from core.prompt import context_report

    exec_dir = tmp_path / "exec_1"
    exec_dir.mkdir()
    (exec_dir / "meta.json").write_text(json.dumps({
        "metadata": {"exec_id": "exec_1",
                     "usage": {"input_tokens": 7, "output_tokens": 3, "api_calls": 1}},
    }), encoding="utf-8")

    now = [1000.0]
    monkeypatch.setattr(context_report, "time", SimpleNamespace(monotonic=lambda: now[0]))
    calls = []
    real = context_report.usage_total_for_session_dir

    def _counted(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(context_report, "usage_total_for_session_dir", _counted)
    context_report._exec_scan_cache.clear()
    try:
        session = _Session(tmp_path)
        runner = _Runner(_base_usage(), session=session)
        first = build_context_report(runner=runner, config=None)
        second = build_context_report(runner=runner, config=None)
        assert len(calls) == 1
        assert second["usage"]["subagent"]["input_tokens"] == 7

        now[0] += context_report._EXEC_SCAN_TTL + 1
        build_context_report(runner=runner, config=None)
        assert len(calls) == 2
        assert first["usage"]["subagent"]["input_tokens"] == 7
    finally:
        context_report._exec_scan_cache.clear()


def test_stale_after_compact():
    session = _Session(Path("."), metadata={
        "last_server_usage": {
            "prompt_tokens": 100, "output_tokens": 10,
            "captured_at": "2026-12-05 09:00:00",
        },
        "last_compact_at": "2026-12-05 09:30:00",
    })
    report = build_context_report(runner=None, session=session, config=None)
    assert report["stale"] is True
    assert report["compacted_at"] == "2026-12-05 09:30:00"


def test_not_stale_when_request_after_compact():
    session = _Session(Path("."), metadata={
        "last_server_usage": {
            "prompt_tokens": 100, "output_tokens": 10,
            "captured_at": "2026-12-05 10:00:00",
        },
        "last_compact_at": "2026-12-05 09:30:00",
    })
    report = build_context_report(runner=None, session=session, config=None)
    assert report["stale"] is False


def test_last_request_prefers_state_server_usage_total():
    """新格式：state.context.usage 的 total 字段优先于 runner/metadata。"""
    session = _Session(Path("."), metadata={
        "last_server_usage": {"prompt_tokens": 1, "output_tokens": 1},
    })
    session.get_server_usage = lambda: {
        "version": 1, "epoch": 0, "total": 1500,
        "prompt_tokens": 1000, "output_tokens": 500,
        "captured_at": "2026-12-05 10:00:00",
    }
    runner = _Runner({}, server_usage={
        "prompt_tokens": 9, "output_tokens": 9, "total_tokens": 18,
    }, session=session, model=_model())
    report = build_context_report(runner=runner, config=None)
    assert report["last_request"]["total_tokens"] == 1500
    assert report["last_request"]["prompt_tokens"] == 1000
    assert report["last_request"]["output_tokens"] == 500


def _checkpoint(reason, timestamp, *, summary_id=None, cid="ck", gen=1):
    from core.session.session_format import CHECKPOINT_VERSION

    rec = {
        "type": "checkpoint", "version": CHECKPOINT_VERSION, "id": cid,
        "generation": gen, "timestamp": timestamp, "reason": reason,
        "summary_id": summary_id, "kept_ids": [],
    }
    if summary_id is None:
        rec["anchor_id"] = None
    return rec


def test_compacted_at_from_latest_compaction_checkpoint(tmp_path):
    """新格式压缩时间取最新 compaction checkpoint；revert/clear 不是压缩。"""
    from core.session.session_format import append_checkpoint

    append_checkpoint(tmp_path, _checkpoint(
        "compaction", "2026-12-05 09:30:00", summary_id="s1", cid="ck1"))
    append_checkpoint(tmp_path, _checkpoint(
        "revert", "2026-12-05 09:40:00", cid="ck2", gen=2))
    session = _Session(tmp_path)
    session.get_server_usage = lambda: {
        "total": 100, "prompt_tokens": 80, "output_tokens": 20,
        "captured_at": "2026-12-05 09:00:00",
    }
    report = build_context_report(runner=None, session=session, config=None)
    assert report["compacted_at"] == "2026-12-05 09:30:00"
    assert report["stale"] is True


def test_compacted_at_checkpoint_overrides_metadata(tmp_path):
    from core.session.session_format import append_checkpoint

    append_checkpoint(tmp_path, _checkpoint(
        "compaction", "2026-12-05 11:00:00", summary_id="s1", cid="ck1"))
    session = _Session(tmp_path, metadata={"last_compact_at": "2026-12-05 09:30:00"})
    session.get_server_usage = lambda: {
        "total": 100, "captured_at": "2026-12-05 10:00:00",
    }
    report = build_context_report(runner=None, session=session, config=None)
    assert report["compacted_at"] == "2026-12-05 11:00:00"
    assert report["stale"] is True
