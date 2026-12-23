"""workspace_git 凭证处理测试。

回归背景：origin 曾存 `https://user:token@host/...`，`git remote -v` 与
.git/config 会直接暴露明文 token。改为 origin 只存干净 URL，凭证写入
.git/cili-credentials 并由 credential.helper 提供。
"""

import subprocess

import pytest

from core.ws.workspace_git import (
    _CREDENTIALS_FILENAME,
    _build_commit_message,
    _clean_remote_url,
    _credentials_path,
    _find_git,
    _git_cmd,
    _git_net_cmd,
    _looks_like_secret,
    _sanitize_gitignore,
    _write_credentials_file,
    auto_commit_workspace,
)

TOKEN = "ghp_AbCdEf1234567890"
REMOTE = "https://github.com/owner/repo.git"


class TestCleanRemoteUrl:
    def test_strips_userinfo(self):
        assert _clean_remote_url(f"https://user:{TOKEN}@github.com/owner/repo.git") == REMOTE

    def test_strips_username_only(self):
        assert _clean_remote_url("https://user@github.com/owner/repo.git") == REMOTE

    def test_keeps_port_and_path(self):
        assert _clean_remote_url(f"https://u:{TOKEN}@host:8443/a/b.git") == "https://host:8443/a/b.git"

    def test_clean_url_unchanged(self):
        assert _clean_remote_url(REMOTE) == REMOTE

    def test_ssh_unchanged(self):
        assert _clean_remote_url("git@github.com:owner/repo.git") == "git@github.com:owner/repo.git"
        assert _clean_remote_url("ssh://git@host/repo.git") == "ssh://git@host/repo.git"


class TestWriteCredentialsFile:
    def _path(self, tmp_path):
        return _credentials_path(tmp_path)

    def test_writes_credential_store_line(self, tmp_path):
        (tmp_path / ".git").mkdir()
        _write_credentials_file(tmp_path, REMOTE, "user", TOKEN)
        content = self._path(tmp_path).read_text(encoding="utf-8")
        assert content == f"https://user:{TOKEN}@github.com\n"

    def test_percent_encodes_special_chars(self, tmp_path):
        (tmp_path / ".git").mkdir()
        _write_credentials_file(tmp_path, REMOTE, "u@ser", "to:ken/with@chars")
        content = self._path(tmp_path).read_text(encoding="utf-8")
        assert "u%40ser" in content
        assert "to%3Aken%2Fwith%40chars" in content

    def test_removes_file_when_no_token(self, tmp_path):
        (tmp_path / ".git").mkdir()
        _write_credentials_file(tmp_path, REMOTE, "user", TOKEN)
        assert self._path(tmp_path).exists()

        _write_credentials_file(tmp_path, REMOTE, "", "")
        assert not self._path(tmp_path).exists()

    def test_removes_file_for_ssh_remote(self, tmp_path):
        (tmp_path / ".git").mkdir()
        _write_credentials_file(tmp_path, REMOTE, "user", TOKEN)
        _write_credentials_file(tmp_path, "git@github.com:owner/repo.git", "user", TOKEN)
        assert not self._path(tmp_path).exists()


@pytest.fixture
def git_repo(tmp_path):
    """一个真实的空 git 仓库（git 不可用时跳过）。"""
    if not _find_git():
        pytest.skip("git not available")
    repo = tmp_path / "repo"
    repo.mkdir()
    if _git_cmd(repo, ["init", "-q"]).returncode != 0:
        pytest.skip("git init failed")
    return repo


class TestRemoteUrlHasNoToken:
    """端到端：设置 origin 后，git 配置里不得出现明文 token。"""

    def test_remote_url_and_config_are_clean(self, git_repo):
        _write_credentials_file(git_repo, REMOTE, "user", TOKEN)
        clean = _clean_remote_url(f"https://user:{TOKEN}@github.com/owner/repo.git")
        assert _git_cmd(git_repo, ["remote", "add", "origin", clean]).returncode == 0

        shown = _git_cmd(git_repo, ["remote", "get-url", "origin"]).stdout
        assert shown.strip() == REMOTE
        assert TOKEN not in shown

        # 完整配置导出中也不得出现 token
        config_dump = _git_cmd(git_repo, ["config", "--list"]).stdout
        assert TOKEN not in config_dump

        # 凭证在 .git/ 下的独立文件中（不会被提交、不会出现在 remote -v）
        assert _credentials_path(git_repo).is_file()

    def test_net_cmd_injects_credential_helper(self, git_repo):
        _write_credentials_file(git_repo, REMOTE, "user", TOKEN)
        # -c 覆盖会反映在 config 查询结果里，据此确认 helper 已挂上
        out = _git_net_cmd(git_repo, ["config", "--get", "credential.helper"]).stdout
        assert f"store --file=.git/{_CREDENTIALS_FILENAME}" in out

    def test_net_cmd_without_credentials_has_no_helper(self, git_repo):
        out = _git_net_cmd(git_repo, ["config", "--get", "credential.helper"]).stdout
        assert "cili-credentials" not in out

    def test_credential_fill_reads_workspace_token(self, git_repo):
        """端到端：git 取到的必须是本工作区 token，而非用户全局凭据。

        只写 `-c credential.helper=store --file=...` 是追加到 helper 链，
        用户全局 helper 会先命中（实测取到全局 token）—— 必须先用空值清空。
        """
        import os as _os

        _write_credentials_file(git_repo, REMOTE, "user", TOKEN)
        env = {**_os.environ, "GIT_TERMINAL_PROMPT": "0"}
        proc = subprocess.run(
            [
                _find_git(),
                "-c", "credential.helper=",
                "-c", f"credential.helper=store --file=.git/{_CREDENTIALS_FILENAME}",
                "credential", "fill",
            ],
            cwd=str(git_repo),
            input="protocol=https\nhost=github.com\n\n",
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        assert "username=user" in proc.stdout
        assert f"password={TOKEN}" in proc.stdout


class TestBuildCommitMessage:
    """提交信息 = 用户原话 + 会话 ID + 变更统计，不调用模型。"""

    def test_uses_user_text_as_subject(self):
        msg = _build_commit_message("改一下登录页", "s-123", "1 file changed, 2 insertions(+)")
        lines = msg.splitlines()
        assert lines[0] == "改一下登录页"
        assert "Session: s-123" in lines
        assert "Files: 1 file changed, 2 insertions(+)" in lines

    def test_truncates_long_text(self):
        msg = _build_commit_message("啊" * 100, "", "")
        assert msg.splitlines()[0] == "啊" * 71 + "…"

    def test_collapses_whitespace(self):
        msg = _build_commit_message("  第一行\n\n第二行  ", "", "")
        assert msg.splitlines()[0] == "第一行 第二行"

    def test_empty_text_falls_back(self):
        assert _build_commit_message("  \n ", "", "") == "自动提交"


class TestLooksLikeSecret:
    def test_matches_common_credential_names(self):
        for path in (".env", ".env.local", "config/credentials.json", "a/b/secrets.json",
                     "server.pem", "id_rsa", ".npmrc", "cert.p12"):
            assert _looks_like_secret(path), path

    def test_ignores_regular_files(self):
        for path in ("notes.md", ".env.example", ".env.dist", "id_ed25519.pub",
                     "src/main.py", "docs/setting.json"):
            assert not _looks_like_secret(path), path


@pytest.fixture
def commit_repo(git_repo):
    """带本地 user 配置和初始提交的仓库，可直接 commit/reset。"""
    _git_cmd(git_repo, ["config", "user.email", "test@example.com"])
    _git_cmd(git_repo, ["config", "user.name", "test"])
    _git_cmd(git_repo, ["commit", "--allow-empty", "-q", "-m", "init"])
    return git_repo


def _bind_workspace(monkeypatch, repo, meta=None):
    import core.ws.workspace_git as ws_git

    monkeypatch.setattr(ws_git, "_get_workspace_dir", lambda uuid: repo)
    monkeypatch.setattr(ws_git, "get_workspace_meta", lambda uuid: dict(meta or {}))


class TestAutoCommit:
    def _write_session(self, repo):
        session_dir = repo / ".cili" / "sessions" / "s1"
        session_dir.mkdir(parents=True)
        (session_dir / "messages.jsonl").write_text("{}\n", encoding="utf-8")

    def test_local_session_only_skips(self, commit_repo, monkeypatch):
        """本地模式纯对话只改会话记录 → 不产生提交，也不留在暂存区。"""
        # 先让 .gitignore 就位并入库，避免首次自动提交顺手补它
        _sanitize_gitignore(commit_repo)
        _git_cmd(commit_repo, ["add", ".gitignore"])
        _git_cmd(commit_repo, ["commit", "-q", "-m", "gitignore"])
        self._write_session(commit_repo)
        _bind_workspace(monkeypatch, commit_repo)

        ok, msg = auto_commit_workspace("uuid", "s1", user_text="你好")

        assert ok is True
        assert "跳过提交" in msg
        count = _git_cmd(commit_repo, ["rev-list", "--count", "HEAD"]).stdout.strip()
        assert count == "2"
        assert _git_cmd(commit_repo, ["diff", "--cached", "--name-only"]).stdout.strip() == ""

    def test_local_file_change_commits_with_user_text(self, commit_repo, monkeypatch):
        (commit_repo / "notes.md").write_text("hi", encoding="utf-8")
        self._write_session(commit_repo)
        _bind_workspace(monkeypatch, commit_repo)

        ok, msg = auto_commit_workspace("uuid", "s1", user_text="写个笔记")

        assert ok is True
        assert msg == "写个笔记"
        assert _git_cmd(commit_repo, ["log", "-1", "--pretty=%s"]).stdout.strip() == "写个笔记"
        body = _git_cmd(commit_repo, ["log", "-1", "--pretty=%b"]).stdout
        assert "Session: s1" in body
        assert "Files:" in body

    def test_remote_commits_session_only(self, commit_repo, monkeypatch):
        """配了远程仓库时保留每回合提交（会话数据需要同步）。"""
        self._write_session(commit_repo)
        _bind_workspace(
            monkeypatch, commit_repo,
            {"git_remote_url": "https://example.invalid/repo.git"},
        )

        ok, msg = auto_commit_workspace("uuid", "s1", user_text="继续")

        assert ok is True
        assert msg == "继续"
        assert _git_cmd(commit_repo, ["log", "-1", "--pretty=%s"]).stdout.strip() == "继续"


class TestSanitizeGitignore:
    def test_adds_secret_entries_and_keeps_custom(self, git_repo):
        path = git_repo / ".gitignore"
        path.write_text(".cili/\n.custom-rule\n", encoding="utf-8")

        _sanitize_gitignore(git_repo)

        lines = {line.strip() for line in path.read_text(encoding="utf-8").splitlines()}
        assert ".cili/" not in lines
        assert ".custom-rule" in lines
        for entry in (".cili/tmp/", ".env.*", "!.env.example",
                      "credentials.json", "*.pem", "id_rsa*"):
            assert entry in lines
        # 敏感词规则按用户要求照常纳入 Git
        assert ".cili/sensitive_words.json" not in lines

    def test_existing_repo_gets_gitignore_entries_on_commit(self, commit_repo, monkeypatch):
        """老工作区升级后不必打开设置页：首次自动提交就补齐忽略项。"""
        (commit_repo / ".gitignore").write_text(".custom\n", encoding="utf-8")
        (commit_repo / "notes.md").write_text("hi", encoding="utf-8")
        _bind_workspace(monkeypatch, commit_repo)

        ok, _msg = auto_commit_workspace("uuid", "s1", user_text="改笔记")

        assert ok is True
        text = (commit_repo / ".gitignore").read_text(encoding="utf-8")
        assert ".env.*" in text
        assert "credentials.json" in text
        assert ".custom" in text

    def test_existing_repo_without_identity_still_commits(
        self, git_repo, monkeypatch, tmp_path,
    ):
        """用户自带仓库/便携 git 没有全局身份 → 补本地兜底后照常提交。"""
        empty_cfg = tmp_path / "empty-gitconfig"
        empty_cfg.write_text("", encoding="utf-8")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty_cfg))
        monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(empty_cfg))
        (git_repo / "notes.md").write_text("hi", encoding="utf-8")
        _bind_workspace(monkeypatch, git_repo)

        ok, msg = auto_commit_workspace("uuid", "s1", user_text="写笔记")

        assert ok is True
        assert msg == "写笔记"
        assert _git_cmd(git_repo, ["log", "-1", "--pretty=%s"]).stdout.strip() == "写笔记"


class TestSanitizeGitignoreOrder:
    def test_negation_wins_over_env_glob(self, git_repo):
        """旧文件里先写了 !.env.example：重排后模板文件仍不被忽略。"""
        path = git_repo / ".gitignore"
        path.write_text("!.env.example\ncustom\n", encoding="utf-8")

        _sanitize_gitignore(git_repo)

        def check(name):
            return _git_cmd(git_repo, ["check-ignore", "-q", name]).returncode

        assert check(".env.example") == 1  # 未被忽略
        assert check(".env.local") == 0    # 被忽略


class TestLargeFilePushGuard:
    """超过 20MB 的文件不进入自动提交，也不推送远程。"""

    def _setup_gitignore(self, repo):
        _sanitize_gitignore(repo)
        _git_cmd(repo, ["add", ".gitignore"])
        _git_cmd(repo, ["commit", "-q", "-m", "gitignore"])

    def test_default_limit_is_20mb(self):
        import core.ws.workspace_git as ws_git

        assert ws_git.MAX_REMOTE_FILE_BYTES == 20 * 1024 * 1024

    def test_large_file_unstaged_and_kept_local(self, commit_repo, monkeypatch):
        import core.ws.workspace_git as ws_git

        monkeypatch.setattr(ws_git, "MAX_REMOTE_FILE_BYTES", 8192)
        self._setup_gitignore(commit_repo)
        big = commit_repo / "big.bin"
        big.write_bytes(b"x" * 9000)
        (commit_repo / "notes.md").write_text("hi", encoding="utf-8")
        _bind_workspace(monkeypatch, commit_repo)

        ok, msg = auto_commit_workspace("uuid", "s1", user_text="加大文件")

        assert ok is True
        assert "big.bin" in msg
        assert "超过 20MB 未提交/未推送" in msg
        assert big.exists()
        tracked = _git_cmd(commit_repo, ["ls-files"]).stdout.split()
        assert "notes.md" in tracked
        assert "big.bin" not in tracked
        assert "/big.bin" in (commit_repo / ".gitignore").read_text(encoding="utf-8")
        assert _git_cmd(commit_repo, ["check-ignore", "-q", "big.bin"]).returncode == 0
        assert _git_cmd(commit_repo, ["log", "-1", "--pretty=%s"]).stdout.strip() == "加大文件"

    def test_only_large_file_commits_gitignore_only(self, commit_repo, monkeypatch):
        import core.ws.workspace_git as ws_git

        monkeypatch.setattr(ws_git, "MAX_REMOTE_FILE_BYTES", 8192)
        self._setup_gitignore(commit_repo)
        (commit_repo / "big.bin").write_bytes(b"x" * 9000)
        sub = commit_repo / "sub"
        sub.mkdir()
        (sub / "big 2 [x].bin").write_bytes(b"x" * 9000)
        _bind_workspace(monkeypatch, commit_repo)
        before = int(_git_cmd(commit_repo, ["rev-list", "--count", "HEAD"]).stdout.strip())

        ok, msg = auto_commit_workspace("uuid", "s1", user_text="大文件")

        assert ok is True
        assert "big.bin" in msg
        after = int(_git_cmd(commit_repo, ["rev-list", "--count", "HEAD"]).stdout.strip())
        assert after == before + 1
        tracked = _git_cmd(commit_repo, ["ls-files"]).stdout.split()
        assert "big.bin" not in tracked
        assert "sub/big 2 [x].bin" not in tracked
        ignore_text = (commit_repo / ".gitignore").read_text(encoding="utf-8")
        assert "/big.bin" in ignore_text
        assert "/sub/big 2 \\[x\\].bin" in ignore_text
        assert _git_cmd(
            commit_repo, ["check-ignore", "-q", "sub/big 2 [x].bin"]
        ).returncode == 0

        # 已写入 .gitignore，后续自动提交无变更
        ok, msg2 = auto_commit_workspace("uuid", "s1", user_text="再来")
        assert ok is True and msg2 == "无变更"

    def test_pushed_large_files_detected_and_excluded_once_remote(
        self, commit_repo, monkeypatch,
    ):
        import core.ws.workspace_git as ws_git

        monkeypatch.setattr(ws_git, "MAX_REMOTE_FILE_BYTES", 8192)
        (commit_repo / "big.bin").write_bytes(b"x" * 9000)
        _git_cmd(commit_repo, ["add", "big.bin"])
        _git_cmd(commit_repo, ["commit", "-q", "-m", "big"])

        found = ws_git._find_pushed_large_files(commit_repo)
        assert [path for path, _ in found] == ["big.bin"]
        err = ws_git._large_push_error(commit_repo)
        assert err and "big.bin" in err and "20MB" in err

        # 已在远程的旧对象不算待推送
        _git_cmd(commit_repo, ["update-ref", "refs/remotes/origin/main", "HEAD"])
        assert ws_git._find_pushed_large_files(commit_repo) == []
        assert ws_git._large_push_error(commit_repo) is None

        # 只更新 FETCH_HEAD（pull origin HEAD 的场景）同样不算待推送
        _git_cmd(commit_repo, ["update-ref", "-d", "refs/remotes/origin/main"])
        head = _git_cmd(commit_repo, ["rev-parse", "HEAD"]).stdout.strip()
        (commit_repo / ".git" / "FETCH_HEAD").write_text(
            f"{head}\t\tbranch 'main' of example.invalid\n", encoding="utf-8"
        )
        assert ws_git._find_pushed_large_files(commit_repo) == []

    def test_push_remote_refuses_when_large_file_pending(self, commit_repo, monkeypatch):
        import core.ws.workspace_git as ws_git

        monkeypatch.setattr(ws_git, "MAX_REMOTE_FILE_BYTES", 8192)
        (commit_repo / "big.bin").write_bytes(b"x" * 9000)
        _git_cmd(commit_repo, ["add", "big.bin"])
        _git_cmd(commit_repo, ["commit", "-q", "-m", "big"])

        ok, msg = ws_git._push_remote(commit_repo, "main")

        assert ok is False
        assert "big.bin" in msg and "停止推送远程" in msg
