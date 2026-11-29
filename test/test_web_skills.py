"""技能管理路由：直接调用端点函数（仓库约定，不用 TestClient）。"""

from __future__ import annotations

import asyncio
import io
import zipfile

import pytest
from fastapi import HTTPException
from starlette.requests import Request

import core.skill_store as store
import core.skills_catalog as catalog
from web import routes_skills

WS = "test"


def call(coro):
    return asyncio.run(coro)


def make_request():
    return Request({"type": "http", "method": "POST", "headers": []})


def skill_md(name="Demo", description="demo"):
    return f"---\nname: {name}\ndescription: {description}\n---\n# body"


def zip_bytes(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


@pytest.fixture
def env(tmp_path, monkeypatch):
    builtin = tmp_path / "builtin"
    builtin.mkdir()
    skills = tmp_path / "ws" / ".cili" / "skills"
    skills.mkdir(parents=True)
    monkeypatch.setattr(catalog, "SKILLS_DIR", str(builtin))
    monkeypatch.setattr(catalog, "workspace_skills_dir", lambda workspace_uuid="": str(skills))
    return builtin, skills


@pytest.fixture
def mock_zip(env, monkeypatch):
    def install_zip(entries):
        data = zip_bytes(entries)

        def fake(addr, dest):
            dest.write_bytes(data)

        monkeypatch.setattr(store, "_download_zip", fake)

    return install_zip


def test_list_endpoint_returns_workspace_and_builtin(env):
    builtin, skills = env
    (builtin / "excel").mkdir()
    (builtin / "excel" / "skill.md").write_text(skill_md("Excel"), encoding="utf-8")
    (skills / "report").mkdir()
    (skills / "report" / "skill.md").write_text(
        "---\nname: 周报\ndescription: 写周报\nroles: [worker]\n---\n", encoding="utf-8"
    )

    data = call(routes_skills.list_skills(WS))
    by_id = {s["id"]: s for s in data["skills"]}
    assert by_id["excel"]["source"] == "builtin"
    assert by_id["report"]["source"] == "workspace"
    assert by_id["report"]["roles"] == ["worker"]


def test_get_endpoint_returns_content_and_files(env):
    _, skills = env
    (skills / "demo").mkdir()
    (skills / "demo" / "skill.md").write_text(skill_md("Demo"), encoding="utf-8")
    (skills / "demo" / "references").mkdir()
    (skills / "demo" / "references" / "notes.md").write_text("x", encoding="utf-8")

    data = call(routes_skills.get_skill("demo", WS))
    assert data["id"] == "demo"
    assert data["source"] == "workspace"
    assert "name: Demo" in data["content"]
    assert data["files"] == ["references/notes.md", "skill.md"]


def test_get_endpoint_404(env):
    with pytest.raises(HTTPException) as exc:
        call(routes_skills.get_skill("nope", WS))
    assert exc.value.status_code == 404


def test_preview_and_install_flow(env, mock_zip):
    _, skills = env
    mock_zip({"repo-main/skills/foo/skill.md": skill_md("Foo")})

    preview = call(routes_skills.preview_skill(
        routes_skills.PreviewRequest(workspace=WS, address="https://example.com/pack.zip"),
        make_request(),
    ))
    assert preview["candidates"][0]["id"] == "foo"

    result = call(routes_skills.install_skill(
        routes_skills.InstallRequest(
            workspace=WS, token=preview["token"], select="skills/foo",
        ),
        make_request(),
    ))
    assert result["id"] == "foo"
    assert (skills / "foo" / "skill.md").is_file()


def test_preview_error_maps_to_http(env):
    with pytest.raises(HTTPException) as exc:
        call(routes_skills.preview_skill(
            routes_skills.PreviewRequest(workspace=WS, address="ftp://example.com/a.zip"),
            make_request(),
        ))
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "invalid_address"


def test_delete_endpoint(env):
    _, skills = env
    (skills / "foo").mkdir()
    (skills / "foo" / "skill.md").write_text(skill_md(), encoding="utf-8")

    data = call(routes_skills.delete_skill("foo", make_request(), WS))
    assert data == {"deleted": True, "id": "foo"}
    assert not (skills / "foo").exists()


def test_delete_builtin_forbidden(env):
    builtin, _ = env
    (builtin / "excel").mkdir()
    (builtin / "excel" / "skill.md").write_text(skill_md(), encoding="utf-8")

    with pytest.raises(HTTPException) as exc:
        call(routes_skills.delete_skill("excel", make_request(), WS))
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "builtin_readonly"
