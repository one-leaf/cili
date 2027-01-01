"""Cron v2 测试：规则、迁移、种子、服务、引擎、投递。"""

from __future__ import annotations

import json
import shutil
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.config import get_workspace_sessions_dir
from core.cron import delivery, migration, schedule, seeds, service, store
from core.cron import engine as engine_mod
from core.cron.model import CronValidationError, Job, JobState, RunResult
from core.cron.runtime import cron_run_active
from core.cron.sessions import ensure_cron_session
from core.session.session import SessionStore


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


# ─── rules ──────────────────────────────────────────────────────


class TestRules:
    def test_interval_first_run_uses_initial_delay(self):
        job = Job.from_dict({
            "id": "j", "name": "j",
            "schedule": {"type": "interval", "minutes": 60, "initial_delay_minutes": 5},
            "content": {"task": "x"},
        })
        now = datetime(2026, 11, 14, 10, 0, 0)
        assert schedule.compute_next_run(job, None, now=now) == datetime(2026, 11, 14, 10, 5, 0)

    def test_interval_after_base(self):
        job = Job.from_dict({
            "id": "j", "name": "j",
            "schedule": {"type": "interval", "minutes": 30},
            "content": {"task": "x"},
        })
        base = datetime(2026, 11, 14, 10, 0, 0)
        assert schedule.compute_next_run(job, base) == datetime(2026, 11, 14, 10, 30, 0)

    def test_cron_next_occurrence(self):
        job = Job.from_dict({
            "id": "j", "name": "j",
            "schedule": {"type": "cron", "expr": "0 9 * * *"},
            "content": {"task": "x"},
        })
        base = schedule.parse_iso("2026-11-14T08:30:00")
        assert schedule.compute_next_run(job, base) == datetime(2026, 11, 14, 9, 0, 0)

    def test_impossible_cron_is_rejected_not_fallback(self):
        """8 年内无命中的表达式必须报错，不能静默回退成每 60 分钟。"""
        job = Job.from_dict({
            "id": "j", "name": "j",
            "schedule": {"type": "cron", "expr": "0 0 31 4 *"},
            "content": {"task": "x"},
        })
        now = datetime(2026, 1, 1, 10, 0, 0)
        with pytest.raises(CronValidationError):
            schedule.compute_next_run(job, now, now=now)
        with pytest.raises(CronValidationError):
            schedule.validate_schedule(job)

    def test_cron_timezone_offset(self):
        job = Job.from_dict({
            "id": "j", "name": "j",
            "schedule": {"type": "cron", "expr": "0 9 * * *", "timezone": "Asia/Shanghai"},
            "content": {"task": "x"},
        })
        base = schedule.parse_iso("2026-11-14T08:30:00+08:00")
        assert schedule.compute_next_run(job, base).isoformat() == "2026-11-14T09:00:00+08:00"

    def test_dst_gap_is_skipped(self):
        job = Job.from_dict({
            "id": "j", "name": "j",
            "schedule": {
                "type": "cron",
                "expr": "30 2 * * *",
                "timezone": "America/New_York",
            },
            "content": {"task": "x"},
        })
        # 2026-03-08 02:30  America/New_York 不存在（春季跳变）
        base = schedule.parse_iso("2026-03-08T00:00:00-05:00")
        nxt = schedule.compute_next_run(job, base)
        assert nxt.isoformat() == "2026-03-09T02:30:00-04:00"

    def test_invalid_cron_rejected(self):
        with pytest.raises(CronValidationError):
            Job.from_dict({
                "id": "j", "name": "j",
                "schedule": {"type": "cron", "expr": "bad expr"},
                "content": {"task": "x"},
            })


# ─── migration ──────────────────────────────────────────────────


class TestMigration:
    def _legacy(self, cron_env, tasks, state=None):
        legacy = Path(cron_env["workspace_dir"]) / ".cili" / "cron.d"
        (legacy / "state").mkdir(parents=True)
        _write_json(legacy / "user_tasks.json", tasks)
        if state:
            for name, payload in state.items():
                _write_json(legacy / "state" / f"{name}.json", payload)
        return legacy

    def test_migrate_success_and_delete_legacy(self, cron_env):
        ws = cron_env["workspace_uuid"]
        legacy = self._legacy(
            cron_env,
            [{
                "name": "daily-report",
                "description": "report",
                "enabled": True,
                "schedule": {"type": "interval", "minutes": 120},
                "one_time": False,
                "config": {"max_executions": 7},
                "content": {"task": "make report", "plan": ["a"]},
            }],
            {"daily-report": {"last_run": "2026-11-14T08:00:00", "run_count": 3,
                              "session_id": "sess-old", "remaining": 4}},
        )

        report = migration.migrate_workspace(ws)
        assert report["status"] == "migrated"
        root = store.cron_root(ws)
        assert (root / "daily-report" / "job.json").exists()
        assert (root / ".migrated.json").exists()
        job = store.load_job(ws, "daily-report")
        assert job.execution["max_executions"] == 7
        state = store.load_state(ws, "daily-report")
        assert state.remaining == 4 and state.run_count == 3
        assert state.cron_session_id == "sess-old"
        # 迁移不写 next_run；引擎首次加载时按 last_run 规则计算
        assert state.next_run is None
        engine_mod.CronEngine()._load_all()
        assert store.load_state(ws, "daily-report").next_run is not None
        assert not legacy.exists()

    def test_migration_is_idempotent(self, cron_env):
        ws = cron_env["workspace_uuid"]
        self._legacy(cron_env, [{
            "name": "t", "schedule": {"type": "interval", "minutes": 10},
            "content": {"task": "x"},
        }])
        assert migration.migrate_workspace(ws)["status"] == "migrated"
        assert migration.migrate_workspace(ws)["status"] == "already"

    def test_invalid_task_keeps_legacy(self, cron_env):
        ws = cron_env["workspace_uuid"]
        legacy = self._legacy(cron_env, [{
            "name": "bad", "schedule": {"type": "interval", "minutes": 0},
            "content": {"task": "x"},
        }])
        with pytest.raises(migration.legacy.MigrationError):
            migration.migrate_workspace(ws)
        assert legacy.exists()
        assert not store.cron_root(ws).exists()

    def test_python_content_file_copied(self, cron_env):
        ws = cron_env["workspace_uuid"]
        legacy = self._legacy(cron_env, [{
            "name": "dyn", "schedule": {"type": "interval", "minutes": 10},
            "content": "task.py",
        }])
        (legacy / "task.py").write_text(
            "def get_tasks():\n    return [{'task': 'dynamic'}]\n", encoding="utf-8"
        )
        migration.migrate_workspace(ws)
        job = store.load_job(ws, "dyn")
        assert job.content == "task.py"
        assert (store.job_dir(ws, "dyn") / "task.py").exists()

    def test_system_state_migrated_to_system_workspace(self, cron_env):
        system_state = (
            Path(cron_env["root"]) / "system" / ".cili" / "cron.d" / "state"
        )
        _write_json(system_state / "memory-consolidation.json", {
            "last_run": "2026-11-14T08:00:00",
            "run_count": 2,
            "session_id": "sess-sys",
            "remaining": 10,
        })
        migration.migrate_system_states(["memory-consolidation"])
        state = store.load_state("system", "memory-consolidation")
        assert state.run_count == 2 and state.cron_session_id == "sess-sys"
        assert not (system_state / "memory-consolidation.json").exists()


# ─── store：job_id 校验 ──────────────────────────────────────────


class TestStoreJobIdValidation:
    def test_invalid_job_id_rejected_by_path_helpers(self, cron_env):
        ws = cron_env["workspace_uuid"]
        for bad in ("..\\..\\Windows\\Temp", "../x", "a/b", "", "a.b", "a" * 65):
            with pytest.raises(CronValidationError):
                store.job_dir(ws, bad)
            with pytest.raises(CronValidationError):
                store.state_path(ws, bad)

    def test_delete_traversal_is_rejected_without_touching_target(self, cron_env):
        ws = cron_env["workspace_uuid"]
        victim = Path(cron_env["root"]) / "victim"
        victim.mkdir(parents=True)
        (victim / "job.json").write_text("{}", encoding="utf-8")
        with pytest.raises(CronValidationError):
            store.delete_job(ws, "..\\victim")
        assert victim.exists()

    def test_delete_requires_real_job_dir(self, cron_env):
        ws = cron_env["workspace_uuid"]
        orphan = store.cron_root(ws) / "orphan"
        orphan.mkdir(parents=True)
        store.delete_job(ws, "orphan")
        assert orphan.exists()  # 没有 job.json，不按任务删除


# ─── seeds ──────────────────────────────────────────────────────


class TestSeeds:
    def test_install_and_idempotent(self, cron_env):
        first = seeds.install_seeds()
        assert {item["status"] for item in first} == {"installed"}
        second = seeds.install_seeds()
        assert {item["status"] for item in second} == {"unchanged"}
        job = store.load_job("system", "memory-consolidation")
        assert job.managed and job.scope == "global"
        assert job.seed_checksum
        assert job.execution.get("executor") == "python"
        assert job.content.get("script") == "memory_consolidation"
        assert job.content.get("task")  # 兜底 prompt 保留

    def test_reinstall_after_delete(self, cron_env):
        seeds.install_seeds()
        store.delete_job("system", "memory-consolidation")
        result = seeds.install_seeds()
        assert any(
            item["id"] == "memory-consolidation" and item["status"] == "installed"
            for item in result
        )

    def test_corrupt_job_reinstalled(self, cron_env):
        seeds.install_seeds()
        path = store.job_path("system", "memory-consolidation")
        path.write_text("{not json", encoding="utf-8")
        result = seeds.install_seeds()
        assert any(
            item["id"] == "memory-consolidation" and item["status"] == "reinstalled"
            for item in result
        )
        assert store.load_job("system", "memory-consolidation") is not None
        assert list(path.parent.glob("job.json.corrupt-*"))

    def test_retired_managed_seed_removed(self, cron_env):
        seeds.install_seeds()
        seed_data = json.loads(
            (seeds.SEED_DIR / "memory-consolidation.json").read_text(encoding="utf-8")
        )
        seed_data["id"] = "retired-task"
        seed_data["name"] = "retired-task"
        job = Job.from_dict(seed_data, workspace_uuid="system")
        job.managed = True
        store.save_job(job)

        result = seeds.install_seeds()

        assert any(
            item["id"] == "retired-task" and item["status"] == "removed"
            for item in result
        )
        assert store.load_job("system", "retired-task") is None

    def test_revision_upgrade_keeps_state(self, cron_env, monkeypatch, tmp_path):
        seed_dir = tmp_path / "seeds"
        seed_dir.mkdir()
        for path in seeds.SEED_DIR.glob("*.json"):
            shutil.copy(path, seed_dir / path.name)
        monkeypatch.setattr(seeds, "SEED_DIR", seed_dir)

        seeds.install_seeds()
        state = store.load_state("system", "memory-consolidation")
        state.remaining = 5
        store.save_state("system", "memory-consolidation", state)

        path = seed_dir / "memory-consolidation.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["seed_revision"] = 3
        data["description"] = "v3 description"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        seeds.install_seeds()
        job = store.load_job("system", "memory-consolidation")
        assert job.description == "v3 description"
        assert job.seed_revision == 3
        assert store.load_state("system", "memory-consolidation").remaining == 5

    def test_checksum_drift_restored(self, cron_env):
        seeds.install_seeds()
        path = store.job_path("system", "memory-consolidation")
        data = json.loads(path.read_text(encoding="utf-8"))
        data["description"] = "tampered"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        result = seeds.install_seeds()
        assert any(item["status"] == "restored" for item in result)
        assert store.load_job("system", "memory-consolidation").description != "tampered"

    def test_copy_script_seed_degrades_to_agent_task(self, cron_env):
        """受管脚本任务复制给用户：脚本执行器仅限受管任务，副本退化为 agent 任务。"""
        seeds.install_seeds()
        copied = service.copy_job("system", "memory-consolidation")
        assert not copied.managed
        assert copied.execution.get("executor") != "python"
        assert "script" not in copied.content
        assert copied.content.get("task")
        assert copied.content.get("plan")

    def test_copy_script_only_content_gets_fallback_task(self, cron_env):
        ws = cron_env["workspace_uuid"]
        job = Job.from_dict({
            "id": "script-only", "name": "script-only", "managed": True,
            "workspace_uuid": ws,
            "schedule": {"type": "interval", "minutes": 10},
            "content": {"script": "memory_consolidation"},
            "execution": {"executor": "python"},
        }, workspace_uuid=ws)
        store.save_job(job)
        copied = service.copy_job(ws, "script-only")
        assert "script" not in copied.content
        assert copied.content.get("task")


# ─── service ────────────────────────────────────────────────────


class TestService:
    def test_create_with_origin_and_paths(self, cron_env):
        ws = cron_env["workspace_uuid"]
        job = service.create_job(
            {
                "name": "New Task",
                "workspace_uuid": ws,
                "schedule": {"type": "interval", "minutes": 10},
                "content": {"task": "do"},
                "execution": {"timeout_seconds": 30},
            },
            origin={"workspace_uuid": ws, "session_id": "sess-1", "interface": "web"},
        )
        assert job.id == "new-task"
        assert job.delivery["mode"] == "origin"
        assert job.origin["session_id"] == "sess-1"
        from core.platform.node_identity import get_node_id, get_node_name
        from core.session.session_owner import OWNER_KEYS
        assert job.owner_node_id == get_node_id()
        assert job.owner_node_name == get_node_name()
        # 归属字段与会话/工作流同一模型（core.session.session_owner.OWNER_KEYS）
        assert set(OWNER_KEYS) <= set(job.to_dict())
        assert store.job_path(ws, job.id).exists()
        state = store.load_state(ws, job.id)
        assert state.next_run and state.remaining == 9999

    def test_non_owner_can_only_view_and_copy(self, cron_env):
        ws = cron_env["workspace_uuid"]
        job = service.create_job({
            "name": "别人的任务", "workspace_uuid": ws,
            "schedule": {"type": "interval", "minutes": 10},
            "content": {"task": "x"},
        })
        job.owner_node_id = "other-node"
        job.owner_node_name = "Other"
        job.owner_user_id = "other-user"
        job.owner_user_label = "Other"
        store.save_job(job)

        with pytest.raises(service.CronForbiddenError):
            service.update_job(ws, job.id, {"description": "改"})
        with pytest.raises(service.CronForbiddenError):
            service.set_enabled(ws, job.id, False)
        with pytest.raises(service.CronForbiddenError):
            service.run_now(ws, job.id)
        with pytest.raises(service.CronForbiddenError):
            service.delete_job(ws, job.id)

        listed = service.list_jobs([ws])
        item = next(item for item in listed if item["id"] == job.id)
        assert item["owner_mine"] is False

        copied = service.copy_job(ws, job.id)
        assert copied.id != job.id
        assert copied.name.endswith("（副本）")
        assert copied.enabled is False
        assert copied.delivery["mode"] == "none"
        from core.session.session_owner import is_mine
        assert is_mine(copied.to_dict()) is True

    def test_unique_id_suffix(self, cron_env):
        ws = cron_env["workspace_uuid"]
        first = service.create_job({
            "name": "same", "workspace_uuid": ws, "schedule": {"type": "interval", "minutes": 10},
            "content": {"task": "x"},
        })
        second = service.create_job({
            "name": "same", "workspace_uuid": ws, "schedule": {"type": "interval", "minutes": 10},
            "content": {"task": "x"},
        })
        assert first.id == "same"
        assert second.id == "same-2"

    def test_update_schedule_resets_next_run(self, cron_env):
        ws = cron_env["workspace_uuid"]
        job = service.create_job({
            "name": "u", "workspace_uuid": ws, "schedule": {"type": "interval", "minutes": 10},
            "content": {"task": "x"},
        })
        before = store.load_state(ws, job.id).next_run
        time.sleep(1.1)
        service.update_job(ws, job.id, {"schedule": {"type": "interval", "minutes": 60}})
        after = store.load_state(ws, job.id).next_run
        assert after != before
        assert service.get_job(ws, job.id).schedule["minutes"] == 60

    def test_enable_resets_remaining(self, cron_env):
        ws = cron_env["workspace_uuid"]
        job = service.create_job({
            "name": "e", "workspace_uuid": ws, "schedule": {"type": "interval", "minutes": 10},
            "content": {"task": "x"}, "execution": {"max_executions": 3},
        })
        service.set_enabled(ws, job.id, False)
        state = store.load_state(ws, job.id)
        state.remaining = 0
        store.save_state(ws, job.id, state)
        service.set_enabled(ws, job.id, True)
        assert store.load_state(ws, job.id).remaining == 3

    def test_delete(self, cron_env):
        ws = cron_env["workspace_uuid"]
        job = service.create_job({
            "name": "d", "workspace_uuid": ws, "schedule": {"type": "interval", "minutes": 10},
            "content": {"task": "x"},
        })
        service.delete_job(ws, job.id)
        assert store.load_job(ws, job.id) is None

    def test_managed_task_read_only(self, cron_env):
        seeds.install_seeds()
        with pytest.raises(service.CronError, match="只读"):
            service.set_enabled("system", "memory-consolidation", False)
        with pytest.raises(service.CronError, match="只读"):
            service.delete_job("system", "memory-consolidation")
        with pytest.raises(service.CronError, match="只读"):
            service.run_now("system", "memory-consolidation")


# ─── sessions / delivery ────────────────────────────────────────


class TestSessionsAndDelivery:
    def test_each_job_gets_its_own_session(self, cron_env):
        ws = cron_env["workspace_uuid"]
        job_a = service.create_job({
            "name": "a", "workspace_uuid": ws, "schedule": {"type": "interval", "minutes": 10},
            "content": {"task": "x"},
        })
        job_b = service.create_job({
            "name": "b", "workspace_uuid": ws, "schedule": {"type": "interval", "minutes": 10},
            "content": {"task": "x"},
        })
        state_a = store.load_state(ws, job_a.id)
        state_b = store.load_state(ws, job_b.id)
        session_a = ensure_cron_session(ws, job_a, state_a)
        session_b = ensure_cron_session(ws, job_b, state_b)
        assert session_a.session_id != session_b.session_id
        assert session_a.name == "[Cron] a"
        # 同一任务复用
        again = ensure_cron_session(ws, job_a, store.load_state(ws, job_a.id))
        assert again.session_id == session_a.session_id

    def test_deliver_to_origin_session(self, cron_env):
        ws = cron_env["workspace_uuid"]
        sessions_dir = Path(cron_env["workspace_dir"]) / ".cili" / "sessions"
        target = SessionStore.create_new_session(sessions_dir, "Target")
        job = service.create_job(
            {
                "name": "notify",
                "workspace_uuid": ws,
                "schedule": {"type": "interval", "minutes": 10},
                "content": {"task": "x"},
            },
            origin={"workspace_uuid": ws, "session_id": target.session_id, "interface": "web"},
        )
        state = store.load_state(ws, job.id)
        result = RunResult(
            job_id=job.id, slot="s1", status="ok", final_text="hello", duration_ms=1
        )
        receipt = delivery.deliver(job, state, result)
        assert receipt["status"] == "delivered"
        assert receipt["session_id"] == target.session_id
        loaded = SessionStore.load_session(target.session_id, sessions_dir)
        assert loaded.messages[-1]["content"] == "hello"
        # 新格式白名单不落盘 cron_delivery（投递事件走内存/SSE）
        assert "cron_delivery" not in loaded.messages[-1]["_meta"]

    def test_deliver_to_hosted_session_shares_memory_store(self, cron_env):
        """目标会话由托管 runner 持有时，投递必须写同一 SessionStore。

        另开磁盘副本会与运行中的 runner 各分各的 seq、互相覆盖 index.json：
        同一 seq 两行，投递消息从模型提交视图里丢失。
        """
        from core.session.session import load_history_messages
        from core.session.session_registry import HostedSession, registry, session_key

        ws = cron_env["workspace_uuid"]
        sessions_dir = Path(cron_env["workspace_dir"]) / ".cili" / "sessions"
        live = SessionStore.create_new_session(sessions_dir, "Live")
        live.add_message("user", "before")
        live.save()
        key = session_key(ws, live.session_id)
        runner = SimpleNamespace(session=live, is_running=lambda: False)
        with registry._data_lock:
            registry._hosted[key] = HostedSession(key=key, runner=runner)
        try:
            job = service.create_job(
                {
                    "name": "live-notify",
                    "workspace_uuid": ws,
                    "schedule": {"type": "interval", "minutes": 10},
                    "content": {"task": "x"},
                },
                origin={"workspace_uuid": ws, "session_id": live.session_id, "interface": "web"},
            )
            state = store.load_state(ws, job.id)
            receipt = delivery.deliver(
                job, state,
                RunResult(job_id=job.id, slot="s1", status="ok", final_text="hello", duration_ms=1),
            )
            assert receipt["status"] == "delivered"
            assert live.messages[-1]["content"] == "hello"

            # 运行中的会话继续追加消息并保存：序号不重复，投递消息保留在提交视图
            live.add_message("assistant", "after")
            live.save()
            loaded = SessionStore.load_session(live.session_id, sessions_dir)
            assert [m["content"] for m in loaded.messages] == ["before", "hello", "after"]
            seqs = [m["_meta"]["seq"] for m in loaded.messages]
            assert seqs == [0, 1, 2]
            hist = load_history_messages(sessions_dir / live.session_id)
            assert [m["_meta"]["seq"] for m in hist] == seqs
        finally:
            with registry._data_lock:
                registry._hosted.pop(key, None)
                registry._access.pop(key, None)

    def test_deliver_while_session_running_queues_until_turn_end(self, cron_env):
        """运行中的会话正在工具批内：投递暂存，turn/end 安全边界再落盘。"""
        from core.kernel import HookBus
        from core.runtime.providers import cron_delivery
        from core.session.session_registry import HostedSession, registry, session_key

        ws = cron_env["workspace_uuid"]
        sessions_dir = Path(cron_env["workspace_dir"]) / ".cili" / "sessions"
        live = SessionStore.create_new_session(sessions_dir, "Running")
        live.add_message("user", "before")
        key = session_key(ws, live.session_id)
        runner_obj = SimpleNamespace(
            session=live, is_running=lambda: True, _mode="interactive",
            workspace_uuid=ws,
        )
        with registry._data_lock:
            registry._hosted[key] = HostedSession(key=key, runner=runner_obj)
        try:
            job = service.create_job(
                {
                    "name": "running-notify",
                    "workspace_uuid": ws,
                    "schedule": {"type": "interval", "minutes": 10},
                    "content": {"task": "x"},
                },
                origin={"workspace_uuid": ws, "session_id": live.session_id, "interface": "web"},
            )
            state = store.load_state(ws, job.id)
            receipt = delivery.deliver(
                job, state,
                RunResult(job_id=job.id, slot="s1", status="ok", final_text="hello", duration_ms=1),
            )
            assert receipt["status"] == "queued"
            assert [m["content"] for m in live.messages] == ["before"]
            assert live.metadata["pending_cron_deliveries"][0]["text"] == "hello"

            # 回合结束（无待答卡片）：turn/end 钩子把暂存投递写入
            bus = HookBus()
            cron_delivery.register(bus)
            bus.freeze()
            bus.emit("turn/end", state=runner_obj, status="completed",
                     summary="", outcome="completed")
            assert [m["content"] for m in live.messages] == ["before", "hello"]
            assert "pending_cron_deliveries" not in live.metadata
            assert live.messages[-1]["_meta"]["cron_delivery"]["job_id"] == job.id

            live.save()
            loaded = SessionStore.load_session(live.session_id, sessions_dir)
            assert [m["content"] for m in loaded.messages] == ["before", "hello"]
            assert [m["_meta"]["seq"] for m in loaded.messages] == [0, 1]
        finally:
            with registry._data_lock:
                registry._hosted.pop(key, None)
                registry._access.pop(key, None)

    def test_missing_target_falls_back_to_cron_session(self, cron_env):
        ws = cron_env["workspace_uuid"]
        job = service.create_job(
            {
                "name": "fallback",
                "workspace_uuid": ws,
                "schedule": {"type": "interval", "minutes": 10},
                "content": {"task": "x"},
            },
            origin={"workspace_uuid": ws, "session_id": "missing", "interface": "web"},
        )
        state = store.load_state(ws, job.id)
        receipt = delivery.deliver(
            job, state, RunResult(job_id=job.id, slot="s1", status="ok", final_text="text")
        )
        assert receipt["status"] == "fallback"
        assert state.cron_session_id
        cron_session = SessionStore.load_session(
            state.cron_session_id, get_workspace_sessions_dir(ws)
        )
        assert cron_session is not None


# ─── engine ─────────────────────────────────────────────────────


class TestEngine:
    def _due_job(self, ws, **overrides):
        data = {
            "name": "due",
            "workspace_uuid": ws,
            "schedule": {"type": "interval", "minutes": 60},
            "content": {"task": "x"},
            "misfire": {"policy": "once", "grace_minutes": 120},
        }
        data.update(overrides)
        job = service.create_job(data)
        state = store.load_state(ws, job.id)
        state.next_run = (datetime.now() - timedelta(minutes=1)).isoformat()
        store.save_state(ws, job.id, state)
        return job

    def test_next_run_has_no_microseconds(self, cron_env):
        """cron list 直接展示 next_run：精确到秒，不带微秒。"""
        ws = cron_env["workspace_uuid"]
        job = service.create_job({
            "name": "fmt", "workspace_uuid": ws,
            "schedule": {"type": "interval", "minutes": 10},
            "content": {"task": "x"},
        })
        state = store.load_state(ws, job.id)
        state.next_run = None
        store.save_state(ws, job.id, state)
        engine_mod.CronEngine()._load_all()
        next_run = store.load_state(ws, job.id).next_run
        assert next_run and "." not in next_run

    def test_due_job_runs_and_records_history(self, cron_env, monkeypatch):
        ws = cron_env["workspace_uuid"]
        job = self._due_job(ws)
        calls: list[str] = []

        def fake_execute(job, state, slot, scheduled_iso, *, timeout_seconds):
            calls.append(slot)
            return RunResult(job_id=job.id, slot=slot, status="ok",
                             final_text="done", duration_ms=5)

        monkeypatch.setattr(engine_mod.executor, "execute", fake_execute)
        engine = engine_mod.CronEngine()
        engine._load_all()
        engine._tick(time.time())
        deadline = time.time() + 5
        while engine._queue_depth.get(ws, 0) and time.time() < deadline:
            time.sleep(0.02)
        state = store.load_state(ws, job.id)
        assert calls and calls[0].startswith("due@")
        assert state.last_status == "ok"
        assert state.history[0]["status"] == "ok"
        assert state.remaining == 9998
        engine.stop()

    def test_misfire_skip_does_not_execute(self, cron_env, monkeypatch):
        ws = cron_env["workspace_uuid"]
        job = self._due_job(ws, misfire={"policy": "skip", "grace_minutes": 120})
        state = store.load_state(ws, job.id)
        state.next_run = (datetime.now() - timedelta(hours=3)).isoformat()
        store.save_state(ws, job.id, state)
        calls: list[str] = []
        monkeypatch.setattr(
            engine_mod.executor,
            "execute",
            lambda *a, **k: calls.append("x"),
        )
        engine = engine_mod.CronEngine()
        engine._load_all()
        engine._tick(time.time())
        assert calls == []
        state = store.load_state(ws, job.id)
        assert state.missed_count == 1
        assert schedule.parse_iso(state.next_run).timestamp() > time.time()
        engine.stop()

    def test_at_task_fires_once_and_is_deleted(self, cron_env, monkeypatch):
        ws = cron_env["workspace_uuid"]
        at_time = (datetime.now() - timedelta(seconds=5)).isoformat()
        job = service.create_job({
            "name": "once", "workspace_uuid": ws,
            "schedule": {"type": "at", "time": at_time},
            "content": {"task": "x"},
            "misfire": {"policy": "once", "grace_minutes": 120},
        })
        assert job.one_time is True
        calls: list[str] = []
        monkeypatch.setattr(
            engine_mod.executor,
            "execute",
            lambda job, state, slot, iso, *, timeout_seconds: (
                calls.append(slot) or RunResult(job_id=job.id, slot=slot, status="ok", final_text="done")
            ),
        )
        engine = engine_mod.CronEngine()
        engine._load_all()
        engine._tick(time.time())
        deadline = time.time() + 5
        while engine._queue_depth.get(ws, 0) and time.time() < deadline:
            time.sleep(0.02)
        assert calls
        assert store.load_job(ws, job.id) is None  # one-time 删除
        engine.stop()

    def test_running_slot_recovered_only_on_startup(self, cron_env):
        ws = cron_env["workspace_uuid"]
        job = service.create_job({
            "name": "recover", "workspace_uuid": ws,
            "schedule": {"type": "interval", "minutes": 60},
            "content": {"task": "x"},
        })
        state = store.load_state(ws, job.id)
        state.running = {"slot": "recover@x", "started_at": "2026-11-14 10:00:00"}
        store.save_state(ws, job.id, state)

        engine = engine_mod.CronEngine()
        engine._load_all()  # reload 路径：运行中的槽位保持，不误判 interrupted
        assert store.load_state(ws, job.id).running is not None

        engine._load_all(recover_running=True)  # 启动路径：标记 interrupted
        recovered = store.load_state(ws, job.id)
        assert recovered.running is None
        assert recovered.last_status == "interrupted"
        assert recovered.history[0]["status"] == "interrupted"
        engine.stop()

    def test_manual_run_is_extra_fire(self, cron_env, monkeypatch):
        ws = cron_env["workspace_uuid"]
        job = service.create_job({
            "name": "manual", "workspace_uuid": ws, "schedule": {"type": "interval", "minutes": 60},
            "content": {"task": "x"},
        })
        before = store.load_state(ws, job.id).next_run
        monkeypatch.setattr(
            engine_mod.executor,
            "execute",
            lambda job, state, slot, iso, *, timeout_seconds: RunResult(
                job_id=job.id, slot=slot, status="ok", final_text="manual"
            ),
        )
        engine = engine_mod.CronEngine()
        engine._load_all()
        slot = engine.run_now(ws, job.id)
        assert slot
        deadline = time.time() + 5
        while engine._queue_depth.get(ws, 0) and time.time() < deadline:
            time.sleep(0.02)
        state = store.load_state(ws, job.id)
        assert state.next_run == before
        assert state.remaining == 9999
        assert any(item.get("extra") and item.get("slot") == slot for item in state.history)
        listed = next(i for i in service.list_jobs([ws]) if i["id"] == job.id)
        assert listed["state"]["manual_count"] == 1
        engine.stop()

    def test_finish_without_loaded_entry_clears_running(self, cron_env):
        """手动执行非本节点托管任务时，结果仍要落 state，不能永远 running。"""
        ws = cron_env["workspace_uuid"]
        job = service.create_job({
            "name": "ad-hoc", "workspace_uuid": ws,
            "schedule": {"type": "interval", "minutes": 60},
            "content": {"task": "x"},
        })
        state = store.load_state(ws, job.id)
        state.running = {"slot": "ad-hoc@manual", "started_at": "2026-12-01 13:00:00"}
        store.save_state(ws, job.id, state)
        engine = engine_mod.CronEngine()
        dispatch = engine_mod._Dispatch(
            job=job, state=state, slot="ad-hoc@manual", extra=True
        )
        result = RunResult(job_id=job.id, slot="ad-hoc@manual", status="ok", final_text="done")
        engine._finish(dispatch, result)
        saved = store.load_state(ws, job.id)
        assert saved.running is None
        assert saved.last_status == "ok"
        assert saved.history and saved.history[0]["extra"] is True

    def test_manual_run_keeps_one_time_job_and_history(self, cron_env, monkeypatch):
        """手动 run 一次性任务不应把任务和历史一起删掉。"""
        ws = cron_env["workspace_uuid"]
        at_time = (datetime.now() + timedelta(hours=1)).isoformat()
        job = service.create_job({
            "name": "once-manual", "workspace_uuid": ws,
            "schedule": {"type": "at", "time": at_time},
            "content": {"task": "x"},
        })
        assert job.one_time is True
        monkeypatch.setattr(
            engine_mod.executor,
            "execute",
            lambda job, state, slot, iso, *, timeout_seconds: RunResult(
                job_id=job.id, slot=slot, status="ok", final_text="manual"
            ),
        )
        engine = engine_mod.CronEngine()
        engine._load_all()
        assert engine.run_now(ws, job.id)
        deadline = time.time() + 5
        while engine._queue_depth.get(ws, 0) and time.time() < deadline:
            time.sleep(0.02)
        assert store.load_job(ws, job.id) is not None
        state = store.load_state(ws, job.id)
        assert any(item.get("extra") for item in state.history)
        engine.stop()



def test_leap_day_cron_is_valid():
    """0 0 29 2 * 是合法表达式；366 天窗口会误判为不可达。"""
    from datetime import datetime
    from core.cron import schedule

    nxt = schedule._next_cron_occurrence(
        "0 0 29 2 *", datetime(2026, 12, 1), None
    )
    assert nxt.month == 2 and nxt.day == 29


# ─── tool guards ────────────────────────────────────────────────


class TestTool:
    def _tool(self, ws):
        from core.tools.cron import CronTool

        tool = CronTool(
            cwd=str(Path(ws) / "x"),
            workspace_uuid=ws,
            session=SimpleNamespace(session_id="sess-tool", session_dir=None),
        )
        return tool

    def test_recursion_guard(self, cron_env):
        ws = cron_env["workspace_uuid"]
        tool = self._tool(ws)
        token = cron_run_active.set(True)
        try:
            result = tool.execute(
                action="create",
                name="nested",
                schedule={"type": "interval", "minutes": 10},
                task="x",
            )
        finally:
            cron_run_active.reset(token)
        assert result.error
        assert "cron run" in result.output

    def test_managed_tool_action_rejected(self, cron_env):
        seeds.install_seeds()
        tool = self._tool(cron_env["workspace_uuid"])
        result = tool.execute(action="disable", name="memory-consolidation")
        assert result.error
        assert "只读" in result.output

    def test_run_receipt_says_async_and_history_reports_running(self, cron_env, monkeypatch):
        """run 回执说明异步；history 在运行中回执点名 slot，而不是空历史。"""
        ws = cron_env["workspace_uuid"]
        job = service.create_job({
            "name": "异步回执", "workspace_uuid": ws,
            "schedule": {"type": "interval", "minutes": 10},
            "content": {"task": "x"},
        })
        monkeypatch.setattr(
            "core.cron.engine.CronEngine._submit", lambda self, dispatch: None)
        tool = self._tool(ws)

        run = tool.execute(action="run", name=job.id)
        assert not run.error
        assert "asynchronously" in run.output

        history = tool.execute(action="history", name=job.id)
        assert not history.error
        assert "in progress" in history.output
        assert job.id in history.output

    def test_run_receipt_notes_one_time_still_scheduled(self, cron_env, monkeypatch):
        """手动 run 一次性任务：回执说明计划槽仍会触发，避免误以为已消耗。"""
        ws = cron_env["workspace_uuid"]
        once = service.create_job({
            "name": "一次性回执", "workspace_uuid": ws,
            "schedule": {"type": "interval", "minutes": 10},
            "content": {"task": "x"},
            "one_time": True,
        })
        recurring = service.create_job({
            "name": "周期回执", "workspace_uuid": ws,
            "schedule": {"type": "interval", "minutes": 10},
            "content": {"task": "x"},
            "one_time": False,
        })
        monkeypatch.setattr(
            "core.cron.engine.CronEngine._submit", lambda self, dispatch: None)
        tool = self._tool(ws)

        run_once = tool.execute(action="run", name=once.id)
        assert not run_once.error
        assert "still fires" in run_once.output

        run_recurring = tool.execute(action="run", name=recurring.id)
        assert not run_recurring.error
        assert "still fires" not in run_recurring.output

        # 已停用的一次性任务：不会再计划触发，不应提示 "still fires"
        disabled_job = service.create_job({
            "name": "停用一次性", "workspace_uuid": ws,
            "schedule": {"type": "interval", "minutes": 10},
            "content": {"task": "x"},
            "one_time": True,
        })
        service.set_enabled(ws, disabled_job.id, False)
        run_disabled = tool.execute(action="run", name=disabled_job.id)
        assert not run_disabled.error
        assert "still fires" not in run_disabled.output

        # 已过期的一次性任务（next_run 已清空）：同样不提示
        expired_job = service.create_job({
            "name": "过期一次性", "workspace_uuid": ws,
            "schedule": {"type": "interval", "minutes": 10},
            "content": {"task": "x"},
            "one_time": True,
        })
        expired_state = store.load_state(ws, expired_job.id)
        expired_state.next_run = None
        store.save_state(ws, expired_job.id, expired_state)
        engine = engine_mod.get_engine()
        loaded = engine._jobs.get((ws, expired_job.id))
        if loaded is not None:
            loaded.state.next_run = None
        run_expired = tool.execute(action="run", name=expired_job.id)
        assert not run_expired.error
        assert "still fires" not in run_expired.output


class TestToolOwnership:
    def _tool(self, ws):
        from core.tools.cron import CronTool

        return CronTool(
            cwd=str(Path(ws) / "x"),
            workspace_uuid=ws,
            session=SimpleNamespace(session_id="sess-tool", session_dir=None),
        )

    def test_non_owner_can_only_copy(self, cron_env):
        ws = cron_env["workspace_uuid"]
        job = service.create_job({
            "name": "另一节点任务", "workspace_uuid": ws,
            "schedule": {"type": "interval", "minutes": 10},
            "content": {"task": "x"},
        })
        job.owner_node_id = "other-node"
        job.owner_node_name = "Other"
        job.owner_user_id = "other-user"
        store.save_job(job)

        tool = self._tool(ws)
        copied = tool.execute(action="copy", name=job.id)
        assert not copied.error
        assert "Copied" in copied.output

        run = tool.execute(action="run", name=job.id)
        assert run.error and "只能查看或复制" in run.output

        history = tool.execute(action="history", name=job.id)
        assert not history.error


class TestCopyNaming:
    def test_create_ignores_spoofed_owner(self, cron_env):
        from core.session.session_owner import is_mine

        ws = cron_env["workspace_uuid"]
        job = service.create_job({
            "name": "伪造归属", "workspace_uuid": ws,
            "schedule": {"type": "interval", "minutes": 10},
            "content": {"task": "x"},
            "owner_node_id": "other-node", "owner_user_id": "other-user",
        })
        assert is_mine(job.to_dict()) is True

    def test_copies_get_unique_names(self, cron_env):
        ws = cron_env["workspace_uuid"]
        job = service.create_job({
            "name": "来源", "workspace_uuid": ws,
            "schedule": {"type": "interval", "minutes": 10},
            "content": {"task": "x"},
        })
        first = service.copy_job(ws, job.id)
        second = service.copy_job(ws, job.id)
        assert first.name.endswith("（副本）")
        assert second.name.endswith("（副本 2）")


# ─── executor ───────────────────────────────────────────────────


class TestCronExecutor:
    def test_get_runner_creates_session_runner(self, cron_env, config, monkeypatch):
        """回归 D1：_get_runner 必须真正构造 SessionRunner，而不是被 NameError 吞成 None。"""
        from core.cron import executor as executor_mod

        # CI 无 setting.json；注入测试配置避免 load_config() 找不到模型 provider
        monkeypatch.setattr(executor_mod, "load_config", lambda: config)
        ws = cron_env["workspace_uuid"]
        runner = executor_mod._get_runner(ws)
        try:
            assert runner is not None
            assert runner.role == "master"
            assert runner.workspace_uuid == ws
        finally:
            with executor_mod._runner_lock:
                executor_mod._runners.pop(ws, None)


class TestScriptExecutor:
    def _script_job(self, *, task: str = "兜底的旧任务说明") -> Job:
        content: dict = {"script": "memory_consolidation"}
        if task:
            content["task"] = task
        return Job.from_dict(
            {
                "id": "script-job",
                "name": "script-job",
                "workspace_uuid": "system",
                "schedule": {"type": "interval", "minutes": 120},
                "content": content,
                "execution": {"executor": "python", "timeout_seconds": 10},
                "managed": True,
            },
            workspace_uuid="system",
        )

    def test_python_executor_requires_managed(self):
        with pytest.raises(CronValidationError):
            Job.from_dict({
                "id": "j", "name": "j",
                "schedule": {"type": "interval", "minutes": 10},
                "content": {"script": "memory_consolidation"},
                "execution": {"executor": "python"},
            })

    def test_script_must_be_registered(self):
        with pytest.raises(CronValidationError):
            Job.from_dict({
                "id": "j", "name": "j", "managed": True,
                "schedule": {"type": "interval", "minutes": 10},
                "content": {"script": "no_such_script"},
                "execution": {"executor": "python"},
            })

    def test_unknown_executor_rejected(self):
        with pytest.raises(CronValidationError):
            Job.from_dict({
                "id": "j", "name": "j",
                "schedule": {"type": "interval", "minutes": 10},
                "content": {"task": "x"},
                "execution": {"executor": "shell"},
            })

    def test_script_runs_without_agent_and_logs_to_cron_session(
        self, cron_env, monkeypatch
    ):
        from core.cron import executor as executor_mod
        from core.cron import scripts

        monkeypatch.setitem(scripts.SCRIPTS, "memory_consolidation", lambda: "整合完成报告")
        monkeypatch.setattr(
            executor_mod,
            "_get_runner",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应启动 agent")),
        )
        result = executor_mod.execute(
            self._script_job(), JobState(remaining=5), "slot-1",
            "2026-12-27T10:00:00", timeout_seconds=10,
        )
        assert result.status == "ok"
        assert result.final_text == "整合完成报告"
        assert result.session_id
        session = SessionStore.load_session(
            result.session_id, get_workspace_sessions_dir("system")
        )
        assert any("整合完成报告" in str(m.get("content")) for m in session.messages)

    def test_idle_script_creates_no_session(self, cron_env, monkeypatch):
        from core.cron import executor as executor_mod
        from core.cron import scripts

        monkeypatch.setitem(scripts.SCRIPTS, "memory_consolidation", lambda: "")
        state = JobState(remaining=5)
        result = executor_mod.execute(
            self._script_job(), state, "slot-2",
            "2026-12-27T10:00:00", timeout_seconds=10,
        )
        assert result.status == "ok"
        assert result.final_text == ""
        assert result.session_id == ""
        assert state.cron_session_id == ""

    def test_script_error_falls_back_to_agent(self, cron_env, monkeypatch):
        from core.cron import executor as executor_mod
        from core.cron import scripts

        def boom():
            raise RuntimeError("整合崩了")

        monkeypatch.setitem(scripts.SCRIPTS, "memory_consolidation", boom)
        captured: dict = {}

        def fake_agent(job, state, slot, scheduled_iso, timeout_seconds, started,
                       fallback_error=""):
            captured["fallback_error"] = fallback_error
            return RunResult(
                job_id=job.id, slot=slot, status="ok",
                final_text="兜底完成", duration_ms=1,
            )

        monkeypatch.setattr(executor_mod, "_execute_agent", fake_agent)
        result = executor_mod.execute(
            self._script_job(), JobState(remaining=5), "slot-3",
            "2026-12-27T10:00:00", timeout_seconds=10,
        )
        assert result.status == "ok"
        assert result.final_text == "兜底完成"
        assert "整合崩了" in captured["fallback_error"]

    def test_script_error_without_fallback_prompt_returns_error(
        self, cron_env, monkeypatch
    ):
        from core.cron import executor as executor_mod
        from core.cron import scripts

        def boom():
            raise RuntimeError("整合崩了")

        monkeypatch.setitem(scripts.SCRIPTS, "memory_consolidation", boom)
        monkeypatch.setattr(
            executor_mod,
            "_execute_agent",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("无兜底 prompt 不应起 agent")),
        )
        result = executor_mod.execute(
            self._script_job(task=""), JobState(remaining=5), "slot-4",
            "2026-12-27T10:00:00", timeout_seconds=10,
        )
        assert result.status == "error"
        assert "整合崩了" in (result.error or "")

    def test_call_with_timeout_returns_timed_out(self):
        from core.cron.executor import _call_with_timeout

        timed_out, text, error = _call_with_timeout(lambda: time.sleep(0.2), 0.05)
        assert timed_out is True
        assert text == ""
        assert error is None

    def test_running_script_marks_busy_and_blocks_overlap(self, cron_env, monkeypatch):
        import threading

        from core.cron import executor as executor_mod
        from core.cron import scripts

        started = threading.Event()
        release = threading.Event()

        def slow():
            started.set()
            release.wait(5)
            return ""

        monkeypatch.setitem(scripts.SCRIPTS, "memory_consolidation", slow)
        job = self._script_job()
        results: list[RunResult] = []

        def run_once():
            results.append(executor_mod.execute(
                job, JobState(remaining=5), "slot-5",
                "2026-12-27T10:00:00", timeout_seconds=5,
            ))

        worker = threading.Thread(target=run_once)
        worker.start()
        try:
            assert started.wait(2)
            assert executor_mod.any_running() is True
            # 脚本可能跨工作区操作：任意工作区迁移预检都视为忙碌
            assert executor_mod.any_running_for_workspace("any-ws") is True
            overlap = executor_mod.execute(
                job, JobState(remaining=5), "slot-6",
                "2026-12-27T10:00:00", timeout_seconds=5,
            )
            assert overlap.status == "skipped"
        finally:
            release.set()
            worker.join(2)
        assert executor_mod.any_running() is False
        assert executor_mod.any_running_for_workspace("any-ws") is False
        assert results and results[0].status == "ok"


class TestMemoryConsolidationScript:
    def test_summary_idle_and_migration_skip(self, monkeypatch):
        import core.memory.memory_pipeline as memory_pipeline
        import core.ws.workspace_git as workspace_git
        import core.ws.workspace_migration_state as migration_state
        import core.ws.workspaces as workspaces
        from core.cron import scripts

        entries = [
            {"uuid": "ws1", "workspace_name": "WS1", "git_enabled": True},
            {"uuid": "ws2", "workspace_name": "WS2", "git_enabled": True},
        ]
        monkeypatch.setattr(workspaces, "load_workspaces_index", lambda: entries)
        monkeypatch.setattr(workspaces, "memory_enabled", lambda uuid: uuid == "ws1")
        monkeypatch.setattr(
            migration_state, "is_workspace_migrating", lambda uuid: uuid == "ws2"
        )
        consolidations: list[str] = []

        def fake_consolidate(uuid):
            consolidations.append(uuid)
            return {
                "processed": 2,
                "applied": [{"op": "store", "name": "a"}, {"op": "update", "name": "b"}],
                "archived": [], "pending_after": 0,
            }

        git_calls: list[str] = []

        def fake_git(uuid, **kwargs):
            git_calls.append(uuid)
            return True, "同步推送成功"

        monkeypatch.setattr(memory_pipeline, "run_consolidation", fake_consolidate)
        monkeypatch.setattr(workspace_git, "auto_commit_workspace", fake_git)
        out = scripts.memory_consolidation()
        assert consolidations == ["ws1"]  # 迁移中的 ws2 不整合
        assert git_calls == ["ws1"]  # 迁移中的 ws2 不碰 Git
        assert "WS1" in out and "WS2" not in out
        assert "新建 1" in out and "更新 1" in out
        assert "同步推送成功" in out

        monkeypatch.setattr(
            memory_pipeline,
            "run_consolidation",
            lambda uuid: {"processed": 0, "applied": [], "archived": [], "pending_after": 0},
        )
        monkeypatch.setattr(
            workspace_git, "auto_commit_workspace", lambda *a, **k: (True, "无变更")
        )
        assert scripts.memory_consolidation() == ""

    def test_reports_workspace_failures(self, monkeypatch):
        import core.memory.memory_pipeline as memory_pipeline
        import core.ws.workspace_git as workspace_git
        import core.ws.workspace_migration_state as migration_state
        import core.ws.workspaces as workspaces
        from core.cron import scripts

        entries = [{"uuid": "ws1", "workspace_name": "WS1", "git_enabled": True}]
        monkeypatch.setattr(workspaces, "load_workspaces_index", lambda: entries)
        monkeypatch.setattr(workspaces, "memory_enabled", lambda uuid: True)
        monkeypatch.setattr(migration_state, "is_workspace_migrating", lambda uuid: False)
        monkeypatch.setattr(
            memory_pipeline, "run_consolidation", lambda uuid: {"error": "lite 调用失败"}
        )
        monkeypatch.setattr(
            workspace_git, "auto_commit_workspace", lambda *a, **k: (False, "push 失败")
        )
        out = scripts.memory_consolidation()
        assert "记忆整合失败：lite 调用失败" in out
        assert "Git 同步失败：push 失败" in out
