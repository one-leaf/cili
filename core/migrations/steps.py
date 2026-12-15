"""已登记的迁移步骤（顺序即执行顺序；新增破坏性变更在此追加）。"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from core.fs_utils import atomic_write_json, atomic_write_text
from core.paths import to_storage_path
from core.session.session_format import INDEX_FILE

logger = logging.getLogger(__name__)


def migrate_workspace_paths_relative(workspaces_json: Path,
                                     global_config_path: Path) -> bool:
    """把项目内的绝对工作区路径改写为相对路径（幂等）。

    - ``workspaces.json`` 每个 ``directory``：位于项目根内 → 相对；否则保持绝对；
    - ``setting.json -> workspaces.root``：同样处理。

    任一文件读不出（非“不存在”）抛 ``RuntimeError``，由 run_pending 下次重试。
    返回 True 表示至少一个文件存在并已处理（无论是否有改动）。
    """
    found = False

    workspaces_path = Path(workspaces_json)
    if workspaces_path.is_file():
        found = True
        try:
            entries = json.loads(workspaces_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise RuntimeError(f"无法读取 {workspaces_path}: {e}") from e
        if isinstance(entries, list):
            changed = False
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                directory = entry.get("directory")
                if not isinstance(directory, str) or not directory:
                    continue
                encoded = to_storage_path(directory)
                if encoded != directory:
                    entry["directory"] = encoded
                    changed = True
            if changed:
                atomic_write_json(workspaces_path, entries)

    config_path = Path(global_config_path)
    if config_path.is_file():
        found = True
        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise RuntimeError(f"无法读取 {config_path}: {e}") from e
        if isinstance(config, dict):
            section = config.get("workspaces")
            if isinstance(section, dict):
                root = section.get("root")
                if isinstance(root, str) and root:
                    encoded = to_storage_path(root)
                    if encoded != root:
                        section["root"] = encoded
                        atomic_write_json(config_path, config)

    return found


def migrate_placeholder_meta(workspaces_json: Path, get_data_dir) -> int:
    """会话占位标记 ``completed`` → ``ask_user_completed``（旧会话一次性重写）。

    block 级 _meta 实际存在 index.json 的 commits[].blocks；messages.jsonl
    只存内容历史。两处都扫一遍兼容更老的格式。幂等（新键存在即跳过）。
    """
    changed = 0
    try:
        entries = json.loads(Path(workspaces_json).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(entries, list):
        return 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        sessions_dir = Path(get_data_dir(entry.get("uuid", ""))) / "sessions"
        if not sessions_dir.is_dir():
            continue
        for session_dir in sessions_dir.iterdir():
            if not session_dir.is_dir():
                continue
            if _rewrite_index_json(session_dir / INDEX_FILE):
                changed += 1
            if _rewrite_messages_jsonl(session_dir / "messages.jsonl"):
                changed += 1
    return changed


def _rewrite_block_meta(meta: dict) -> bool:
    if not isinstance(meta, dict) or "completed" not in meta:
        return False
    if "ask_user_completed" in meta:
        return False
    meta["ask_user_completed"] = bool(meta["completed"])
    return True


def migrate_session_meta_completed(workspaces_json: Path, get_data_dir) -> int:
    """块级 ``_meta.completed`` 退役：按语义拆到 ``status`` / ``ask_user_completed``。

    这个键历史上兼了两种语义，读法互相矛盾：

    - **exec 卡片**（带 ``exec_id``）：表示「这次调用已返回」。前端拿它兜底推导
      卡片状态，缺失时退回运行中。→ 落成 ``status``。
    - **占位 tool_result**：是 ``ask_user_completed`` 的旧名。→ 落成新键。

    旧迁移 ``migrate_placeholder_meta`` 不区分两种，给所有带 ``completed`` 的块
    都补了 ``ask_user_completed``，于是后台 agent 卡（``completed: False``）被
    ``approval_cards._find_pending_block`` 当成待答占位符，遮蔽真正的 ask_user。
    本步骤顺带清掉 exec 卡片上的 ``ask_user_completed``。

    幂等：第二次运行已无 ``completed`` 键，返回 0。
    """
    changed = 0
    try:
        entries = json.loads(Path(workspaces_json).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(entries, list):
        return 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        sessions_dir = Path(get_data_dir(entry.get("uuid", ""))) / "sessions"
        if not sessions_dir.is_dir():
            continue
        for session_dir in sessions_dir.iterdir():
            if not session_dir.is_dir():
                continue
            if _rewrite_index_json(session_dir / INDEX_FILE, _retire_completed):
                changed += 1
            if _rewrite_messages_jsonl(session_dir / "messages.jsonl", _retire_completed):
                changed += 1
    return changed


def _retire_completed(meta: dict) -> bool:
    """单个 block 级 _meta：把 completed 拆成 status / ask_user_completed 后删除。"""
    if not isinstance(meta, dict):
        return False
    is_exec_card = bool(meta.get("exec_id"))
    changed = False

    if "completed" in meta:
        if is_exec_card:
            if "status" not in meta:
                meta["status"] = "completed" if meta["completed"] else "running"
        elif "ask_user_completed" not in meta:
            meta["ask_user_completed"] = bool(meta["completed"])
        del meta["completed"]
        changed = True

    # exec 卡片从不携带占位语义；旧迁移误加的键会让它被当成待答卡片
    if is_exec_card and "ask_user_completed" in meta:
        del meta["ask_user_completed"]
        changed = True

    return changed


def _rewrite_index_json(path: Path, rewrite=_rewrite_block_meta) -> bool:
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    commits = data.get("commits") if isinstance(data, dict) else None
    if not isinstance(commits, list):
        return False
    touched = False
    for commit in commits:
        if not isinstance(commit, dict):
            continue
        blocks = commit.get("blocks")
        if not isinstance(blocks, dict):
            continue
        for meta in blocks.values():
            if rewrite(meta):
                touched = True
    if touched:
        atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))
    return touched


def _rewrite_messages_jsonl(path: Path, rewrite=_rewrite_block_meta) -> bool:
    if not path.is_file():
        return False
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return False
    out: list[str] = []
    touched = False
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            out.append(line)
            continue
        content = record.get("content") if isinstance(record, dict) else None
        if not isinstance(content, list):
            out.append(line)
            continue
        record_touched = False
        for block in content:
            if isinstance(block, dict) and rewrite(block.get("_meta")):
                record_touched = True
        if record_touched:
            touched = True
            out.append(json.dumps(record, ensure_ascii=False))
        else:
            out.append(line)
    if touched:
        atomic_write_text(path, "\n".join(out) + "\n")
    return touched


def migrate_provider_interface_type(global_config_path: Path) -> bool:
    """setting.json providers 的 `interface_type` 键 → `protocol`（§4 契约统一）。"""
    path = Path(global_config_path)
    if not path.is_file():
        return False
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        # 读不出不等于不适用：抛出以便 run_pending 不记入版本文件，下次启动重试
        raise RuntimeError(f"无法读取 {path}: {e}") from e
    if not isinstance(raw, dict):
        return False
    providers = raw.get("providers")
    if not isinstance(providers, dict):
        return False
    changed = False
    for entry in providers.values():
        if not isinstance(entry, dict):
            continue
        if "interface_type" in entry:
            entry.setdefault("protocol", entry.pop("interface_type"))
            changed = True
    if changed:
        atomic_write_text(
            Path(global_config_path),
            json.dumps(raw, ensure_ascii=False, indent=2),
        )
    return changed


def migrate_chatgpt_oauth_naming(global_config_path: Path) -> bool:
    """`chatgpt-siwc` provider 键与 `siwc:` 凭证前缀 → `chatgpt-oauth`（§4）。"""
    path = Path(global_config_path)
    if not path.is_file():
        return False
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RuntimeError(f"无法读取 {path}: {e}") from e
    if not isinstance(raw, dict):
        return False

    changed = False
    providers = raw.get("providers")
    if isinstance(providers, dict):
        if "chatgpt-siwc" in providers:
            # 目标键已存在时不能覆盖用户新配置：只迁移、丢弃旧键前先合并模型
            old = providers["chatgpt-siwc"]
            if "chatgpt-oauth" in providers:
                target = providers["chatgpt-oauth"]
                if isinstance(target, dict) and isinstance(old, dict):
                    old_models = old.get("models") or {}
                    if not isinstance(target.get("models"), dict):
                        target["models"] = {}
                    for k, v in old_models.items():
                        target["models"].setdefault(k, v)
                    providers.pop("chatgpt-siwc")
                changed = True
            else:
                providers["chatgpt-oauth"] = providers.pop("chatgpt-siwc")
                changed = True
        for entry in providers.values():
            if not isinstance(entry, dict):
                continue
            cred = str(entry.get("credential") or "")
            if cred.startswith("siwc:"):
                entry["credential"] = "chatgpt-oauth:" + cred[len("siwc:"):]
                changed = True
            backend = entry.get("backend")
            if backend == "chatgpt-siwc":
                entry["backend"] = "chatgpt-oauth"
                changed = True

    agents = raw.get("agents")
    if isinstance(agents, dict):
        for name, agent in agents.items():
            if not isinstance(agent, dict):
                continue
            model = str(agent.get("model") or "")
            if model.startswith("chatgpt-siwc/"):
                agent["model"] = "chatgpt-oauth/" + model[len("chatgpt-siwc/"):]
                changed = True

    if changed:
        atomic_write_text(path, json.dumps(raw, ensure_ascii=False, indent=2))
    return changed


def migrate_tui_channel(workspaces_json: Path, get_data_dir) -> int:
    """历史步骤：旧会话 metadata 的通道/档案名 `tui` → `cli`。

    CLI 客户端移除后，``migrate_cli_channel_to_web`` 会紧接着把 ``cli`` 统一
    归到 ``web``；保留本步骤是为了让尚未跑过它的旧安装按原顺序迁移。
    """
    changed = 0
    try:
        entries = json.loads(Path(workspaces_json).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(entries, list):
        return 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        sessions_dir = Path(get_data_dir(entry.get("uuid", ""))) / "sessions"
        if not sessions_dir.is_dir():
            continue
        for meta_path in sessions_dir.glob("*/meta.json"):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            metadata = meta.get("metadata")
            if not isinstance(metadata, dict):
                continue
            touched = False
            for key in ("channel", "interface"):
                if metadata.get(key) == "tui":
                    metadata[key] = "cli"
                    touched = True
            if touched:
                atomic_write_text(
                    meta_path, json.dumps(meta, ensure_ascii=False, indent=2)
                )
                changed += 1
    return changed


def migrate_cli_channel_to_web(workspaces_json: Path, get_data_dir) -> int:
    """旧终端客户端会话的通道/档案名 `cli` → `web`（CLI 客户端已移除）。

    与 ``migrate_tui_channel`` 配合：更早的 ``tui`` 先被改为 ``cli``，本步骤
    再统一归到 ``web``；已运行过旧步骤的安装也会执行本步骤。幂等。
    """
    changed = 0
    try:
        entries = json.loads(Path(workspaces_json).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(entries, list):
        return 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        sessions_dir = Path(get_data_dir(entry.get("uuid", ""))) / "sessions"
        if not sessions_dir.is_dir():
            continue
        for meta_path in sessions_dir.glob("*/meta.json"):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            metadata = meta.get("metadata")
            if not isinstance(metadata, dict):
                continue
            touched = False
            for key in ("channel", "interface"):
                if metadata.get(key) in ("cli", "tui"):
                    metadata[key] = "web"
                    touched = True
            if touched:
                atomic_write_text(
                    meta_path, json.dumps(meta, ensure_ascii=False, indent=2)
                )
                changed += 1
    return changed


_LEGACY_FILE_URL_PREFIXES = ("/api/workspace/files/", "/api/workspace/")


def migrate_legacy_file_urls(workspaces_json: Path, get_data_dir) -> int:
    """旧消息里的 `/api/workspace*/...` 文件 URL → 规范路由（§4）。

    旧 URL 不带 workspace uuid；迁移时按所在工作区补全为
    ``/api/workspaces/{uuid}/files/...``，扫描 messages.jsonl。
    """
    changed = 0
    try:
        entries = json.loads(Path(workspaces_json).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(entries, list):
        return 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        uuid = str(entry.get("uuid") or "")
        if not uuid:
            continue
        sessions_dir = Path(get_data_dir(uuid)) / "sessions"
        if not sessions_dir.is_dir():
            continue
        for jsonl in sessions_dir.glob("*/messages.jsonl"):
            try:
                text = jsonl.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                # 旧数据可能是 ANSI 写盘：跳过单文件并告警，不阻塞启动迁移
                logger.warning("[migration] 跳过不可解码的会话文件: %s", jsonl)
                continue
            if not any(p in text for p in _LEGACY_FILE_URL_PREFIXES):
                continue
            new_text = text
            for prefix in _LEGACY_FILE_URL_PREFIXES:
                new_text = new_text.replace(
                    prefix, f"/api/workspaces/{uuid}/files/"
                )
            if new_text != text:
                atomic_write_text(jsonl, new_text)
                changed += 1
    return changed


def migrate_mcp_servers_to_workspace(global_config_path: Path,
                                     workspaces_json: Path,
                                     get_data_dir) -> bool:
    """setting.json 顶层 ``mcp_servers`` → Default 工作区 ``.cili/mcp/{name}.json``。

    每台服务器一个文件（文件名即服务器名）；目标文件已存在时保留工作区
    版本、不覆盖。全部写成功后才从 setting.json 移除该键（失败则抛出让
    run_pending 下次启动重试，全局配置不丢）。幂等。
    """
    config_path = Path(global_config_path)
    if not config_path.is_file():
        return False
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RuntimeError(f"无法读取 {config_path}: {e}") from e
    if not isinstance(raw, dict):
        return False
    servers = raw.get("mcp_servers")
    if not isinstance(servers, dict) or not servers:
        return False

    from core.mcp_store import MCP_DIRNAME, validate_server_name

    # 目标：Default 工作区（索引缺失时按约定兜底到默认父目录）
    default_uuid = ""
    try:
        entries = json.loads(Path(workspaces_json).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        entries = []
    if isinstance(entries, list):
        for entry in entries:
            if (
                isinstance(entry, dict)
                and entry.get("workspace_name") in ("Default", "default")
                and entry.get("uuid")
            ):
                default_uuid = str(entry["uuid"])
                break

    target_dir = Path(get_data_dir(default_uuid)) / MCP_DIRNAME
    target_dir.mkdir(parents=True, exist_ok=True)

    for name, cfg in servers.items():
        error = validate_server_name(str(name))
        if error:
            raise RuntimeError(f"无法迁移 MCP 服务器 {name!r}: {error}")
        if not isinstance(cfg, dict):
            raise RuntimeError(f"MCP 服务器 {name!r} 配置不是 JSON 对象")
        dest = target_dir / f"{name}.json"
        if dest.exists():
            logger.warning("[migration] 工作区已存在 MCP 服务器 %s，保留工作区版本", name)
            continue
        atomic_write_json(dest, cfg)

    raw.pop("mcp_servers", None)
    atomic_write_text(config_path, json.dumps(raw, ensure_ascii=False, indent=2))
    logger.info("[migration] 已把 %d 个 MCP 服务器迁移到 Default 工作区 .cili/mcp/", len(servers))
    return True


def _permission_rules_key(rule: dict) -> tuple:
    match = rule.get("match") or {}
    return (
        rule.get("tool", "*"),
        rule.get("kind"),
        rule.get("decision"),
        match.get("type"),
        str(match.get("value")).lower(),
    )


def _rename_migrated(path: Path) -> None:
    """把旧文件/目录改名带 .migrated 后缀（重名时加时间戳），保留回滚现场。"""
    if not path.exists():
        return
    target = path.with_name(path.name + ".migrated")
    if target.exists():
        from datetime import datetime

        target = path.with_name(
            f"{path.name}.migrated-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        )
    path.rename(target)


def migrate_permissions_to_workspaces(global_config_path: Path,
                                      workspaces_json: Path,
                                      get_data_dir) -> bool:
    """全局 ``permissions`` 策略字段 → 各工作区 ``.cili/config/permission.json``。

    同时把旧全局规则（``data/cili/approval_rules.json`` 或
    ``data/cili/config/approval_rules/``）合并进每个工作区的规则，然后把
    ``setting.json → permissions`` 收缩为运行时参数子集（default_preset /
    judge 其余字段 / approval / rules_hot_reload）。

    幂等：``permissions._migrated_workspace_scope`` 已存在直接返回 False；
    已有 ``permission.json`` 的工作区不覆盖。任一步写盘失败抛
    ``RuntimeError``，由 run_pending 下次启动重试（全局规则原文件只在全部
    工作区合并成功后才改名）。
    """
    config_path = Path(global_config_path)
    if not config_path.is_file():
        return False
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RuntimeError(f"无法读取 {config_path}: {e}") from e
    if not isinstance(raw, dict):
        return False
    permissions = raw.get("permissions")
    if not isinstance(permissions, dict):
        return False
    if permissions.get("_migrated_workspace_scope") is True:
        return False

    from core.permission_settings import PermissionConfig
    from core.security.permission_rules import (
        PermissionRules,
        new_rule_id,
    )
    from core.security.workspace_permission import doc_from_config

    legacy_cfg = PermissionConfig.from_dict(permissions)
    workspace_doc = doc_from_config(legacy_cfg)

    # ── 枚举工作区数据目录（索引条目 + system + 默认兜底） ──
    uuids: list[str] = []
    try:
        entries = json.loads(Path(workspaces_json).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        entries = []
    if isinstance(entries, list):
        for entry in entries:
            if isinstance(entry, dict) and entry.get("uuid"):
                uuids.append(str(entry["uuid"]))
    uuids.extend(["system", ""])

    data_dirs: list[Path] = []
    seen_dirs: set[str] = set()
    for uuid in uuids:
        try:
            d = Path(get_data_dir(uuid))
        except Exception as e:  # noqa: BLE001 —— 单个条目解析失败不阻断其余
            logger.warning("[migration] 解析工作区 %r 数据目录失败: %s", uuid, e)
            continue
        key = str(d).lower()
        if key not in seen_dirs:
            seen_dirs.add(key)
            data_dirs.append(d)

    # ── 1) 每个工作区写 permission.json（已有则跳过） ──
    written = 0
    try:
        for data_dir in data_dirs:
            target = data_dir / "config" / "permission.json"
            if target.exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(target, workspace_doc)
            written += 1
    except OSError as e:
        raise RuntimeError(f"写入工作区 permission.json 失败: {e}") from e

    # ── 2) 合并全局规则到每个工作区 ──
    global_data_dir = config_path.parent
    global_rules_path = global_data_dir / "approval_rules.json"
    global_rules_dir = global_data_dir / "config" / "approval_rules"
    global_rules: list[dict] = []
    global_constraints: list[dict] = []
    if global_rules_path.exists() or global_rules_dir.exists():
        src = PermissionRules(global_rules_path, hot_reload=False)
        global_rules = src.all_rules()
        global_constraints = list(src._workspace_constraints)

    merged_rules = 0
    if global_rules or global_constraints:
        for data_dir in data_dirs:
            store = PermissionRules(
                data_dir / "approval_rules.json", hot_reload=False
            )
            existing = store.all_rules()
            seen_keys = {_permission_rules_key(r) for r in existing}
            ids = {r.get("id") for r in existing}
            for rule in global_rules:
                rkey = _permission_rules_key(rule)
                if rkey in seen_keys:
                    continue
                new_rule = {k: v for k, v in rule.items() if k != "scope"}
                if new_rule.get("id") in ids:
                    new_rule["id"] = new_rule_id()
                saved = store.add_rule(new_rule)
                if saved:
                    merged_rules += 1
                    seen_keys.add(rkey)
                    ids.add(saved.get("id"))
            if global_constraints:
                path = data_dir / "config" / "approval_rules" / "_constraints.json"
                if store._workspace_path and store._workspace_path.is_dir():
                    try:
                        cdata = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
                    except (OSError, ValueError):
                        cdata = {}
                    existing_c = {
                        c.get("id"): c for c in (cdata.get("constraints") or [])
                        if isinstance(c, dict)
                    }
                    for c in global_constraints:
                        existing_c.setdefault(c.get("id"), c)
                    try:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        atomic_write_json(path, {
                            "version": 1,
                            "constraints": list(existing_c.values()),
                        })
                    except OSError as e:
                        raise RuntimeError(f"合并全局约束失败: {e}") from e

        _rename_migrated(global_rules_path)
        _rename_migrated(global_rules_dir)

    # ── 3) 收缩 setting.json → permissions 为运行时参数子集 ──
    judge = legacy_cfg.judge.to_dict()
    judge.pop("enabled", None)
    runtime_permissions = {
        "default_preset": "standard",
        "judge": judge,
        "approval": legacy_cfg.approval.to_dict(),
        "rules_hot_reload": legacy_cfg.rules_hot_reload,
        "_migrated_workspace_scope": True,
    }
    raw["permissions"] = runtime_permissions
    try:
        atomic_write_json(config_path, raw)
    except OSError as e:
        raise RuntimeError(f"收缩 setting.json 权限配置失败: {e}") from e

    logger.info(
        "[migration] 权限下放工作区：%d 个工作区写入 permission.json，合并 %d 条全局规则",
        written, merged_rules,
    )
    return True
