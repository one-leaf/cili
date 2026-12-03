"""anatomy 技能：元数据、归属声明与 Python 驱动入口。"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

import core.skills_catalog as catalog

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "core" / "skills" / "anatomy"
SCRIPTS = SKILL / "scripts"


def load_script(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_skill_metadata_and_roles():
    entry = catalog.get_skill("anatomy")
    assert entry is not None
    meta = entry["meta"]
    assert meta["name"] == "结构图解"
    assert set(catalog._as_frontmatter_list(meta["roles"])) == {"master", "worker"}


def test_license_and_notices():
    license_text = (SKILL / "LICENSE").read_text(encoding="utf-8")
    assert "Copyright (c) 2026 Ryan" in license_text
    notices = (SKILL / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert "wheresryan22/anatomy" in notices
    assert "1482e8469b0a9e0d8cc18ea2740a01423d29ae80" in notices


def test_build_cli_help():
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "build.py"), "--help"],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0
    assert "--audit" in result.stdout


def test_find_browser_prefers_explicit_path(tmp_path, monkeypatch):
    browser = load_script("anatomy_browser_explicit", "_browser.py")
    executable = tmp_path / "chrome.exe"
    executable.write_bytes(b"")
    monkeypatch.setattr(browser, "_candidates", lambda: [])
    assert browser.find_browser(str(executable)) == str(executable)


def test_resolve_base_requires_server_info(tmp_path, monkeypatch):
    browser = load_script("anatomy_browser_missing", "_browser.py")
    monkeypatch.setattr(browser, "SERVER_INFO_PATH", tmp_path / "missing.json")
    with pytest.raises(browser.BrowserUnavailable):
        browser.resolve_base()


def test_target_url(tmp_path):
    browser = load_script("anatomy_browser_url", "_browser.py")
    local = tmp_path / "figure.html"
    local.write_text("", encoding="utf-8")
    assert browser.target_url(str(local)).startswith("file://")
    assert browser.target_url("https://example.com/a.html") == "https://example.com/a.html"


def test_verification_references_are_wired():
    text = (SKILL / "skill.md").read_text(encoding="utf-8")
    assert "references/quick.md" in text
    assert "references/verify-worker.md" in text
    assert (SKILL / "references" / "quick.md").is_file()
    assert (SKILL / "references" / "verify-worker.md").is_file()
