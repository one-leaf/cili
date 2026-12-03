"""月度记忆维护：调度、认领 lease、候选分组、合并与状态收尾。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from core.config import upsert_workspace_entry
from core.memory_maintenance import (
    apply_merges,
    claim,
    ensure_schedule,
    find_candidates,
    load_state,
    run,
    state_path,
)
from core.memory_store import MemoryStore


@pytest.fixture
def ws(tmp_path, monkeypatch):
    """临时工作区 + 记忆目录；维护备份/节点身份都隔离到 tmp。"""
    import core.config as config_mod
    import core.memory_maintenance as mm

    monkeypatch.setattr(config_mod, "WORKSPACES_JSON", tmp_path / "workspaces.json")
    monkeypatch.setattr(mm, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(mm, "get_node_id", lambda: "node-test000000")
    d = tmp_path / "ws1"
    d.mkdir()
    upsert_workspace_entry({
        "uuid": "ws1", "workspace_name": "Test", "directory": str(d),
        "memory_enabled": True,
    })
    (d / ".cili" / "memory").mkdir(parents=True)
    return d


def _store(ws: Path) -> MemoryStore:
    return MemoryStore(str(ws / ".cili" / "memory"))


def _seed_duplicate(ws: Path) -> MemoryStore:
    store = _store(ws)
    store.store(type_="fact", name="alpha", title="Same Title",
                description="a", content="alpha body", source="session")
    store.store(type_="preference", name="beta", title="Same Title",
                description="b", content="beta body", source="session")
    return store


def test_ensure_schedule_is_idempotent(ws):
    ensure_schedule("ws1")
    first = load_state("ws1")["next_due_at"]
    ensure_schedule("ws1")
    assert load_state("ws1")["next_due_at"] == first
    due = datetime.strptime(first, "%Y-%m-%d %H:%M:%S")
    assert due > datetime.now() + timedelta(days=25)


def test_claim_respects_other_lease_and_takes_expired(ws):
    _seed_duplicate(ws)
    state = {
        "version": 1,
        "next_due_at": "2000-01-01 00:00:00",
        "catalog_fingerprint": "sha256:stale",
        "lease": {
            "owner_node_id": "node-other00000",
            "run_id": "maint-other",
            "acquired_at": "2026-01-01 00:00:00",
            "expires_at": "2999-01-01 00:00:00",
        },
    }
    state_path("ws1").parent.mkdir(parents=True, exist_ok=True)
    state_path("ws1").write_text(json.dumps(state), encoding="utf-8")
    assert claim("ws1") is None

    state["lease"]["expires_at"] = "2000-01-01 00:00:00"
    state_path("ws1").write_text(json.dumps(state), encoding="utf-8")
    run_id = claim("ws1")
    assert run_id and run_id.startswith("maint-")


def test_find_candidates_groups_same_title(ws):
    store = _seed_duplicate(ws)
    groups = find_candidates(store)
    assert any(set(group) == {"alpha", "beta"} for group in groups)


def test_apply_merges_archives_and_keeps_user(ws):
    store = _seed_duplicate(ws)
    store.store(type_="fact", name="mine", title="Same Title", content="mine",
                source="user")

    stats = apply_merges(store, [{
        "keep": "alpha", "archive": ["beta", "mine"],
        "description": "merged", "content": "alpha + beta",
        "tags": ["x"], "refs": ["file:a"], "reason": "duplicate",
    }])

    assert stats == {"merged": 1, "archived": 1}
    assert store.peek("beta")[0]["status"] == "archived"
    assert store.peek("mine")[0]["status"] == "active"
    fm, body = store.peek("alpha")
    assert body.strip() == "alpha + beta"
    assert fm["tags"] == ["x"]


def test_run_merges_and_updates_state(ws, monkeypatch):
    import core.memory_maintenance as mm

    store = _seed_duplicate(ws)
    monkeypatch.setattr(mm, "run_summary_refresh", lambda uuid: {"skipped": True})

    def merger(messages, system, schema, max_tokens=4000):
        return {"merges": [{
            "keep": "alpha", "archive": ["beta"], "content": "merged body",
            "description": "merged", "reason": "duplicate",
        }]}

    result = run("ws1", merger=merger, force=True)
    assert result["skipped"] is False
    assert result["merged"] == 1
    assert result["archived"] == 1
    assert store.peek("beta")[0]["status"] == "archived"
    assert store.peek("alpha")[1].strip() == "merged body"

    state = load_state("ws1")
    assert state["last_run_at"]
    assert state["last_run_node"] == "node-test000000"
    assert "lease" not in state
    assert state["catalog_fingerprint"] == store.catalog_fingerprint()

    report = ws / ".cili" / "runtime" / "memory" / "maintenance" / f"{result['run_id']}.json"
    assert report.is_file()
    backups = list((ws.parent / "data" / "backup" / "memory-maintenance").iterdir())
    assert backups
