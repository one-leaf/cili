"""工作区技能安装测试：地址解析、ZIP 校验、候选枚举、staging、落位/删除。"""

from __future__ import annotations

import http.server
import io
import json
import threading
import zipfile
from pathlib import Path

import pytest

import core.skill_store as store
import core.skills_catalog as catalog


@pytest.fixture
def env(tmp_path, monkeypatch):
    """隔离内置技能目录与工作区技能目录。"""
    builtin = tmp_path / "builtin"
    builtin.mkdir()
    skills = tmp_path / "ws" / ".cili" / "skills"
    skills.mkdir(parents=True)
    monkeypatch.setattr(catalog, "SKILLS_DIR", str(builtin))
    monkeypatch.setattr(catalog, "workspace_skills_dir", lambda workspace_uuid="": str(skills))
    return builtin, skills


def _skill_md(name="Demo", description="demo", roles=None, interfaces=None):
    lines = ["---", f"name: {name}", f"description: {description}"]
    if roles:
        lines.append(f"roles: {roles}")
    if interfaces:
        lines.append(f"interfaces: {interfaces}")
    lines.append("---")
    lines.append("# body")
    return "\n".join(lines)


def _zip_bytes(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _mock_download(monkeypatch, data: bytes):
    def fake(addr, dest):
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(data)

    monkeypatch.setattr(store, "_download_zip", fake)


def _preview(monkeypatch, workspace_uuid, address, entries):
    _mock_download(monkeypatch, _zip_bytes(entries))
    return store.preview(workspace_uuid, address)


class TestParseAddress:
    def test_github_repo(self):
        addr = store.parse_address("https://github.com/owner/repo")
        assert (addr.kind, addr.owner, addr.repo, addr.ref, addr.subpath) == (
            "github", "owner", "repo", "HEAD", ""
        )

    def test_github_tree_subpath(self):
        addr = store.parse_address("https://github.com/owner/repo/tree/dev/skills/foo")
        assert (addr.ref, addr.subpath) == ("dev", "skills/foo")

    def test_github_archive_treated_as_zip(self):
        addr = store.parse_address("https://github.com/owner/repo/archive/main.zip")
        assert addr.kind == "zip"

    def test_generic_zip(self):
        addr = store.parse_address("https://example.com/foo-skill.zip?download=1")
        assert addr.kind == "zip"

    @pytest.mark.parametrize("address", [
        "ftp://example.com/a.zip",
        "file:///etc/passwd",
        "https://user:pass@example.com/a.zip",
        "https://github.com/",
        "https://github.com/owner/repo/blob/main/skill.md",
    ])
    def test_rejects_bad_address(self, address):
        with pytest.raises(store.SkillInstallError):
            store.parse_address(address)

    def test_rejects_subpath_traversal(self):
        with pytest.raises(store.SkillInstallError):
            store.parse_address("https://github.com/o/r/tree/main/../../x")

    def test_rejects_malformed_url(self):
        with pytest.raises(store.SkillInstallError):
            store.parse_address("http://[")


class TestPreview:
    def test_finds_multiple_candidates(self, env, monkeypatch):
        _, _ = env
        data = _preview(monkeypatch, "test", "https://example.com/pack.zip", {
            "repo-main/skills/foo/skill.md": _skill_md("Foo"),
            "repo-main/skills/bar/SKILL.md": _skill_md("Bar"),
        })
        candidates = {c["path"]: c for c in data["candidates"]}
        assert set(candidates) == {"skills/foo", "skills/bar"}
        assert candidates["skills/foo"]["id"] == "foo"
        assert candidates["skills/bar"]["id"] == "bar"
        assert candidates["skills/foo"]["valid"] is True

    def test_github_subpath_limits_candidates(self, env, monkeypatch):
        data = _preview(
            monkeypatch, "test",
            "https://github.com/o/r/tree/main/skills/foo",
            {
                "r-main/skills/foo/skill.md": _skill_md("Foo"),
                "r-main/skills/bar/skill.md": _skill_md("Bar"),
            },
        )
        assert [c["path"] for c in data["candidates"]] == ["skills/foo"]

    def test_single_top_dir_uses_dir_name_as_id(self, env, monkeypatch):
        data = _preview(monkeypatch, "test", "https://example.com/weird-name.zip", {
            "foo/skill.md": _skill_md("Foo"),
        })
        assert data["candidates"][0]["id"] == "foo"

    def test_root_skill_uses_archive_stem(self, env, monkeypatch):
        data = _preview(monkeypatch, "test", "https://example.com/foo-skill.zip", {
            "skill.md": _skill_md("Foo"),
            "references/notes.md": "notes",
        })
        assert data["candidates"][0]["id"] == "foo-skill"

    def test_no_skill_raises(self, env, monkeypatch):
        _mock_download(monkeypatch, _zip_bytes({"repo-main/README.md": "hi"}))
        with pytest.raises(store.SkillInstallError) as exc:
            store.preview("test", "https://example.com/pack.zip")
        assert exc.value.code == "no_skill"

    def test_missing_subpath_raises(self, env, monkeypatch):
        _mock_download(monkeypatch, _zip_bytes({"r-main/other/skill.md": _skill_md()}))
        with pytest.raises(store.SkillInstallError) as exc:
            store.preview("test", "https://github.com/o/r/tree/main/skills/foo")
        assert exc.value.code == "subpath_missing"

    def test_invalid_frontmatter_marked_invalid(self, env, monkeypatch):
        data = _preview(monkeypatch, "test", "https://example.com/pack.zip", {
            "foo/skill.md": "---\nname: Foo\n---\nbody",
        })
        candidate = data["candidates"][0]
        assert candidate["valid"] is False
        assert "description" in candidate["error"]

    def test_description_over_limit_marked_invalid(self, env, monkeypatch):
        data = _preview(monkeypatch, "test", "https://example.com/pack.zip", {
            "foo/skill.md": _skill_md(description="x" * 1025),
        })
        candidate = data["candidates"][0]
        assert candidate["valid"] is False
        assert "1024" in candidate["error"]

    def test_description_at_limit_is_valid(self, env, monkeypatch):
        data = _preview(monkeypatch, "test", "https://example.com/pack.zip", {
            "foo/skill.md": _skill_md(description="x" * 1024),
        })
        assert data["candidates"][0]["valid"] is True

    def test_unknown_role_marked_invalid(self, env, monkeypatch):
        data = _preview(monkeypatch, "test", "https://example.com/pack.zip", {
            "foo/skill.md": _skill_md(roles="[master, wizard]"),
        })
        candidate = data["candidates"][0]
        assert candidate["valid"] is False
        assert "wizard" in candidate["error"]

    def test_builtin_shadow_warning(self, env, monkeypatch):
        builtin, _ = env
        (builtin / "foo").mkdir()
        (builtin / "foo" / "skill.md").write_text(_skill_md("Builtin Foo"), encoding="utf-8")

        data = _preview(monkeypatch, "test", "https://example.com/pack.zip", {
            "foo/skill.md": _skill_md("Foo"),
        })
        assert "shadows_builtin" in data["candidates"][0]["warnings"]


class TestZipValidation:
    def test_zip_slip_rejected(self, env, monkeypatch):
        _mock_download(monkeypatch, _zip_bytes({"../evil.txt": "x"}))
        with pytest.raises(store.SkillInstallError) as exc:
            store.preview("test", "https://example.com/pack.zip")
        assert exc.value.code == "invalid_archive"

    def test_absolute_path_rejected(self, env, monkeypatch):
        _mock_download(monkeypatch, _zip_bytes({"/abs/skill.md": _skill_md()}))
        with pytest.raises(store.SkillInstallError) as exc:
            store.preview("test", "https://example.com/pack.zip")
        assert exc.value.code == "invalid_archive"

    def test_windows_reserved_name_rejected(self, env, monkeypatch):
        _mock_download(monkeypatch, _zip_bytes({"CON/skill.md": _skill_md()}))
        with pytest.raises(store.SkillInstallError) as exc:
            store.preview("test", "https://example.com/pack.zip")
        assert exc.value.code == "invalid_archive"

    def test_symlink_entry_rejected(self, env, monkeypatch):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            info = zipfile.ZipInfo("foo/link")
            info.external_attr = (0o120777 << 16)
            zf.writestr(info, "target")
            zf.writestr("foo/skill.md", _skill_md())
        _mock_download(monkeypatch, buf.getvalue())
        with pytest.raises(store.SkillInstallError) as exc:
            store.preview("test", "https://example.com/pack.zip")
        assert exc.value.code == "invalid_archive"

    def test_file_count_limit(self, env, monkeypatch):
        monkeypatch.setattr(store, "MAX_SKILL_FILES", 2)
        _mock_download(monkeypatch, _zip_bytes({
            "foo/skill.md": _skill_md(),
            "foo/a.txt": "a",
            "foo/b.txt": "b",
        }))
        with pytest.raises(store.SkillInstallError) as exc:
            store.preview("test", "https://example.com/pack.zip")
        assert exc.value.code == "too_large"

    def test_duplicate_case_insensitive_path_rejected(self, env, monkeypatch):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("foo/skill.md", _skill_md())
            zf.writestr("foo/SKILL.md", _skill_md())
        _mock_download(monkeypatch, buf.getvalue())
        with pytest.raises(store.SkillInstallError) as exc:
            store.preview("test", "https://example.com/pack.zip")
        assert exc.value.code == "invalid_archive"


class TestInstall:
    def test_installs_selected_candidate(self, env, monkeypatch):
        _, skills = env
        data = _preview(monkeypatch, "test", "https://example.com/pack.zip", {
            "repo-main/skills/foo/skill.md": _skill_md("Foo"),
            "repo-main/skills/bar/skill.md": _skill_md("Bar"),
        })
        result = store.install("test", data["token"], select="skills/foo")

        assert result["id"] == "foo"
        target = skills / "foo" / "skill.md"
        assert target.is_file()
        assert "name: Foo" in target.read_text(encoding="utf-8")
        # staging 已清理
        assert not (store.staging_root("test") / data["token"]).exists()

    def test_multi_candidate_requires_select(self, env, monkeypatch):
        data = _preview(monkeypatch, "test", "https://example.com/pack.zip", {
            "repo-main/a/skill.md": _skill_md("A"),
            "repo-main/b/skill.md": _skill_md("B"),
        })
        with pytest.raises(store.SkillInstallError) as exc:
            store.install("test", data["token"])
        assert exc.value.code == "invalid_candidate"

    def test_refuses_existing_workspace_skill(self, env, monkeypatch):
        _, skills = env
        (skills / "foo").mkdir()
        (skills / "foo" / "skill.md").write_text(_skill_md("Old"), encoding="utf-8")

        data = _preview(monkeypatch, "test", "https://example.com/pack.zip", {
            "foo/skill.md": _skill_md("New"),
        })
        with pytest.raises(store.SkillInstallError) as exc:
            store.install("test", data["token"])
        assert exc.value.status == 409
        assert exc.value.code == "exists"
        # 旧内容未被覆盖
        assert "Old" in (skills / "foo" / "skill.md").read_text(encoding="utf-8")

    def test_builtin_shadow_requires_overwrite(self, env, monkeypatch):
        builtin, skills = env
        (builtin / "foo").mkdir()
        (builtin / "foo" / "skill.md").write_text(_skill_md("Builtin"), encoding="utf-8")

        data = _preview(monkeypatch, "test", "https://example.com/pack.zip", {
            "foo/skill.md": _skill_md("Workspace"),
        })
        with pytest.raises(store.SkillInstallError) as exc:
            store.install("test", data["token"])
        assert exc.value.code == "shadows_builtin"

        result = store.install("test", data["token"], overwrite=True)
        assert result["id"] == "foo"
        assert (skills / "foo" / "skill.md").is_file()
        # 内置保持不变
        assert "Builtin" in (builtin / "foo" / "skill.md").read_text(encoding="utf-8")

    def test_explicit_id_override(self, env, monkeypatch):
        _, skills = env
        data = _preview(monkeypatch, "test", "https://example.com/pack.zip", {
            "中文技能/skill.md": _skill_md("Chinese Name"),
        })
        result = store.install("test", data["token"], skill_id="my-skill")
        assert result["id"] == "my-skill"
        assert (skills / "my-skill" / "skill.md").is_file()

    def test_invalid_candidate_refused(self, env, monkeypatch):
        data = _preview(monkeypatch, "test", "https://example.com/pack.zip", {
            "foo/skill.md": "---\nname: Foo\n---\n",
        })
        with pytest.raises(store.SkillInstallError) as exc:
            store.install("test", data["token"])
        assert exc.value.code == "invalid_candidate"

    def test_staging_expired(self, env, monkeypatch):
        data = _preview(monkeypatch, "test", "https://example.com/pack.zip", {
            "foo/skill.md": _skill_md("Foo"),
        })
        meta_path = store.staging_root("test") / data["token"] / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["created_at"] = 0
        meta_path.write_text(json.dumps(meta), encoding="utf-8")

        with pytest.raises(store.SkillInstallError) as exc:
            store.install("test", data["token"])
        assert exc.value.status == 410

    def test_invalid_token(self, env):
        with pytest.raises(store.SkillInstallError):
            store.install("test", "../meta")


class TestDelete:
    def test_deletes_workspace_skill(self, env):
        _, skills = env
        (skills / "foo").mkdir()
        (skills / "foo" / "skill.md").write_text(_skill_md(), encoding="utf-8")

        store.delete("test", "foo")
        assert not (skills / "foo").exists()

    def test_builtin_is_readonly(self, env):
        builtin, _ = env
        (builtin / "foo").mkdir()
        (builtin / "foo" / "skill.md").write_text(_skill_md(), encoding="utf-8")

        with pytest.raises(store.SkillInstallError) as exc:
            store.delete("test", "foo")
        assert exc.value.status == 403

    def test_missing_raises_404(self, env):
        with pytest.raises(store.SkillInstallError) as exc:
            store.delete("test", "nope")
        assert exc.value.status == 404

    def test_path_traversal_rejected(self, env):
        with pytest.raises(store.SkillInstallError):
            store.delete("test", "../x")


class TestDownloadMirrors:
    def test_tries_next_mirror_after_failure(self, env, monkeypatch):
        attempts: list[str] = []

        def fake_download(url, dest):
            attempts.append(url)
            if len(attempts) == 1:
                raise store.SkillInstallError("blocked", code="download_failed")
            Path(dest).write_bytes(_zip_bytes({"foo/skill.md": _skill_md()}))

        monkeypatch.setattr(store, "_download_to", fake_download)
        dest = Path(env[1]).parent / "tmp" / "archive.zip"
        store._download_zip(store.parse_address("https://github.com/o/r"), dest)

        assert dest.is_file()
        assert attempts[0].startswith("https://codeload.github.com/")
        assert len(attempts) == 2

    def test_too_large_stops_immediately(self, env, monkeypatch):
        attempts: list[str] = []

        def fake_download(url, dest):
            attempts.append(url)
            raise store.SkillInstallError("too big", code="too_large")

        monkeypatch.setattr(store, "_download_to", fake_download)
        with pytest.raises(store.SkillInstallError):
            store._download_zip(
                store.parse_address("https://github.com/o/r"),
                Path(env[1]).parent / "tmp" / "archive.zip",
            )
        assert len(attempts) == 1

    def test_downloads_zip_over_http(self, env, monkeypatch):
        """走真实 httpx 下载路径：本地 HTTP 服务返回 ZIP。"""
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        data = _zip_bytes({"foo/skill.md": _skill_md()})

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/pack.zip"
            result = store.preview("test", url)
            assert result["candidates"][0]["id"] == "foo"
        finally:
            server.shutdown()
            server.server_close()
