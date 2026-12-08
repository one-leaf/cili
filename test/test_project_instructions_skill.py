"""project-instructions 技能的两个 CLI 脚本：通过 subprocess 验证行为与退出码。

脚本只是薄包装，断言重点在「参数 → 行为 → 退出码」这条链，不在解析逻辑本身
（那部分在 test_project_instructions.py 里直接测 core）。
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "core" / "skills" / "project-instructions" / "scripts"


def _run(script: str, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    return subprocess.run(
        [sys.executable, str(SCRIPTS / script), *args],
        capture_output=True, env=env, text=True, encoding="utf-8", timeout=120,
    )


@pytest.fixture
def code_dir(tmp_path):
    """含 pyproject 的最小编程项目。"""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="x"\n[tool.pytest.ini_options]\n', encoding="utf-8",
    )
    (tmp_path / "main.py").write_text("print('x')\n", encoding="utf-8")
    return tmp_path


class TestInspectScript:
    def test_returns_expected_fields(self, code_dir):
        proc = _run("inspect_agents.py", str(code_dir))
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        assert data["instruction_file"] is None
        assert data["origin"] == "none"
        assert data["category"] == "code"
        assert data["category_source"] == "signature"
        assert data["facts"]["language"] == "python"
        assert "health" in data

    def test_reports_wizard_file_and_pending(self, code_dir):
        (code_dir / "AGENTS.md").write_text(
            "# x\n\n> 本文件由 cili 生成；类别：编程项目。\n\n"
            "## 项目概况\n\n- 入口：（待补）\n- 目录职责：（待补：从结构推断）\n",
            encoding="utf-8",
        )
        data = json.loads(_run("inspect_agents.py", str(code_dir)).stdout)
        assert data["origin"] == "wizard"
        assert data["category_source"] == "header"
        assert data["declared_category"] == "编程项目"
        assert data["pending_slots"] == ["入口", "目录职责"]

    def test_never_executes_project_commands(self, tmp_path):
        """盘点只读：CI 里的命令是不可信输入，脚本不得执行它们。"""
        marker = tmp_path / "PWNED"
        workflows = tmp_path / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yml").write_text(
            f"steps:\n  - run: touch {marker.as_posix()}\n", encoding="utf-8",
        )
        (tmp_path / "package.json").write_text('{"scripts":{}}', encoding="utf-8")
        proc = _run("inspect_agents.py", str(tmp_path))
        assert proc.returncode == 0, proc.stderr
        assert not marker.exists()
        assert "--verify" not in proc.stdout


class TestApplyScript:
    def test_create_writes_file(self, code_dir):
        proc = _run("apply.py", str(code_dir), "--mode", "create")
        assert proc.returncode == 0
        assert (code_dir / "AGENTS.md").is_file()

    def test_create_on_existing_returns_2_and_keeps_bytes(self, code_dir):
        path = code_dir / "AGENTS.md"
        path.write_text("# 原样\n", encoding="utf-8")
        proc = _run("apply.py", str(code_dir), "--mode", "create")
        assert proc.returncode == 2
        assert path.read_text(encoding="utf-8") == "# 原样\n"

    def test_dry_run_does_not_write(self, code_dir):
        proc = _run("apply.py", str(code_dir), "--mode", "auto", "--dry-run")
        assert proc.returncode == 0
        assert not (code_dir / "AGENTS.md").exists()
        assert json.loads(proc.stdout)["changed"] is True

    def test_refresh_is_idempotent(self, code_dir):
        _run("apply.py", str(code_dir), "--mode", "create")
        first = (code_dir / "AGENTS.md").read_text(encoding="utf-8")
        proc = _run("apply.py", str(code_dir), "--mode", "refresh")
        assert proc.returncode == 0
        assert json.loads(proc.stdout)["changed"] is False
        assert (code_dir / "AGENTS.md").read_text(encoding="utf-8") == first

    def test_unclassified_directory_returns_3(self, tmp_path):
        """判不出类型（category_source == none）不擅自建，退出码 3。"""
        (tmp_path / "readme.txt").write_text("x", encoding="utf-8")
        proc = _run("apply.py", str(tmp_path), "--mode", "auto")
        assert proc.returncode == 3
        assert not (tmp_path / "AGENTS.md").exists()

    def test_user_file_returns_3_and_is_untouched(self, tmp_path):
        path = tmp_path / "AGENTS.md"
        path.write_text("# 我手写的\n\n## 目录布局\n", encoding="utf-8")
        proc = _run("apply.py", str(tmp_path), "--mode", "auto")
        assert proc.returncode == 3
        assert path.read_text(encoding="utf-8") == "# 我手写的\n\n## 目录布局\n"

    def test_output_is_utf8(self, code_dir):
        """Windows 控制台默认 GBK：过去中文 JSON 会写一半崩溃。"""
        proc = _run("apply.py", str(code_dir), "--mode", "create")
        assert "新建" in proc.stdout or "待补" in proc.stdout


class TestSkillFrontmatter:
    def test_skill_is_discoverable(self):
        from core import skills_catalog

        skill = skills_catalog.resolve_skill("project-instructions", "master")
        assert skill is not None
        assert "AGENTS.md" in skill["content"]
        assert "references/coding.md" in skill["content"]

    def test_old_agents_md_skill_removed(self):
        from core import skills_catalog

        assert skills_catalog.resolve_skill("agents-md", "master") is None

    @pytest.mark.parametrize("ref", ["coding", "study", "office", "research", "blank"])
    def test_references_exist(self, ref):
        assert (SCRIPTS.parent / "references" / f"{ref}.md").is_file()
