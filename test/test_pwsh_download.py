"""pwsh 下载候选解析与安装测试：镜像索引解析、多镜像候选、代理链兜底。"""

import io
import urllib.request
import zipfile
from types import SimpleNamespace

from bootstrap import shell_runtime


class _Resp:
    def __init__(self, body=b"", headers=None):
        self._body = body
        self.headers = headers or {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _page(version):
    return f'<a href="PowerShell-{version}-win-x64.zip">x</a>'


def _fake_urlopen(pages, head_sizes=None, forbidden=()):
    head_sizes = head_sizes or {}

    def fake(url, timeout=None):
        if isinstance(url, urllib.request.Request):
            target = url.full_url
            if target in forbidden:
                raise OSError("HTTP Error 403: Forbidden")
            return _Resp(headers={"Content-Length": str(head_sizes.get(target, 0))})
        if url in forbidden:
            raise OSError("HTTP Error 403: Forbidden")
        return _Resp(pages[url].encode("utf-8"))

    return fake


def test_collects_all_mirrors_then_fallback(monkeypatch):
    """三个镜像索引都能解析时全部收为候选，同版本共用字节数，末尾追加代理链兜底。"""
    pages = {u: _page("7.7.1") for u in shell_runtime.PWSH_MIRROR_INDEX}
    tuna_zip = shell_runtime.PWSH_MIRROR_INDEX[0] + "PowerShell-7.7.1-win-x64.zip"
    monkeypatch.setattr(
        "urllib.request.urlopen",
        _fake_urlopen(pages, head_sizes={tuna_zip: 123456}),
    )

    candidates = shell_runtime.resolve_pwsh_download()

    assert [c[0] for c in candidates[:3]] == [
        index + "PowerShell-7.7.1-win-x64.zip" for index in shell_runtime.PWSH_MIRROR_INDEX
    ]
    assert candidates[0][1] == "7.7.1"
    assert [c[2] for c in candidates[:3]] == [123456] * 3
    assert [c[0] for c in candidates[3:]] == list(shell_runtime.PWSH_FALLBACK_URLS)
    assert candidates[3] == (shell_runtime.PWSH_FALLBACK_URLS[0], shell_runtime.PWSH_VERSION, 0)


def test_403_mirror_skipped_rest_kept(monkeypatch):
    """首个镜像索引 403（异常）时跳过它，其余镜像仍是候选。"""
    pages = {u: _page("7.7.1") for u in shell_runtime.PWSH_MIRROR_INDEX}
    banned = shell_runtime.PWSH_MIRROR_INDEX[0]
    monkeypatch.setattr(
        "urllib.request.urlopen",
        _fake_urlopen(pages, forbidden={banned}),
    )

    candidates = shell_runtime.resolve_pwsh_download()

    urls = [c[0] for c in candidates]
    assert not any(u.startswith(banned) for u in urls)
    assert urls[0].startswith(shell_runtime.PWSH_MIRROR_INDEX[1])
    assert urls[-1] == shell_runtime.PWSH_FALLBACK_URLS[-1]


def test_version_drift_mirror_kept_without_size_check(monkeypatch):
    """版本漂移的镜像仍保留为候选，但字节数校验归零（不同版本的字节数不同）。"""
    pages = {
        shell_runtime.PWSH_MIRROR_INDEX[0]: _page("7.7.1"),
        shell_runtime.PWSH_MIRROR_INDEX[1]: _page("7.7.0"),
        shell_runtime.PWSH_MIRROR_INDEX[2]: _page("7.7.1"),
    }
    tuna_zip = shell_runtime.PWSH_MIRROR_INDEX[0] + "PowerShell-7.7.1-win-x64.zip"
    monkeypatch.setattr(
        "urllib.request.urlopen",
        _fake_urlopen(pages, head_sizes={tuna_zip: 123456}),
    )

    candidates = shell_runtime.resolve_pwsh_download()

    assert [c[0] for c in candidates[:3]] == [
        index + f"PowerShell-{ver}-win-x64.zip"
        for index, ver in zip(shell_runtime.PWSH_MIRROR_INDEX, ("7.7.1", "7.7.0", "7.7.1"))
    ]
    assert [c[2] for c in candidates[:3]] == [123456, 0, 123456]


def test_below_floor_mirror_skipped(monkeypatch):
    """镜像最新版低于兜底版本时跳过：装上也会被判过期反复重装。"""
    pages = {
        shell_runtime.PWSH_MIRROR_INDEX[0]: _page("7.5.0"),
        shell_runtime.PWSH_MIRROR_INDEX[1]: _page("7.7.1"),
        shell_runtime.PWSH_MIRROR_INDEX[2]: _page("7.7.1"),
    }
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen(pages))

    candidates = shell_runtime.resolve_pwsh_download()

    assert candidates[0][0].startswith(shell_runtime.PWSH_MIRROR_INDEX[1])
    assert [c[1] for c in candidates[:2]] == ["7.7.1", "7.7.1"]


def test_all_indexes_fail_uses_fallback_chain(monkeypatch):
    """全部索引不可用时返回钉住版本的代理链（不校验字节数）。"""
    monkeypatch.setattr(
        "urllib.request.urlopen",
        _fake_urlopen({}, forbidden=set(shell_runtime.PWSH_MIRROR_INDEX)),
    )

    candidates = shell_runtime.resolve_pwsh_download()

    assert candidates == [
        (url, shell_runtime.PWSH_VERSION, 0) for url in shell_runtime.PWSH_FALLBACK_URLS
    ]


def _zip_bytes():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("pwsh.exe", "stub")
    return buf.getvalue()


def _isolate_install(monkeypatch, tmp_path, candidates):
    """隔离 deps 目录、候选列表与子进程自检，返回 attempts 记录列表。"""
    deps = tmp_path / "deps"
    deps.mkdir()
    monkeypatch.setattr(shell_runtime.paths, "DEPS_DIR", str(deps))
    monkeypatch.setattr(shell_runtime, "DEPS_PWSH_DIR", str(deps / "pwsh"))
    monkeypatch.setattr(shell_runtime, "DEPS_PWSH", str(deps / "pwsh" / "pwsh.exe"))
    monkeypatch.setattr(shell_runtime, "resolve_pwsh_download", lambda: candidates)
    monkeypatch.setattr(
        shell_runtime,
        "subprocess",
        SimpleNamespace(run=lambda *a, **k: SimpleNamespace(returncode=0, stderr="")),
    )
    return deps, []


def _fake_download(attempts, payloads):
    def fake(url, dest, timeout=300):
        attempts.append(url)
        payload = payloads(url)
        if payload is None:
            return False  # 模拟 403
        with open(dest, "wb") as f:
            f.write(payload)
        return True

    return fake


def test_install_pwsh_tries_next_candidate_after_download_failure(monkeypatch, tmp_path):
    """首个候选下载失败（403）后依次试下一个候选，VERSION 记录成功候选的版本。"""
    payload = _zip_bytes()
    candidates = [
        ("https://mirror-a/pwsh.zip", "7.7.1", len(payload)),
        ("https://mirror-b/pwsh.zip", "7.7.1", len(payload)),
        ("https://gh-proxy/pwsh.zip", shell_runtime.PWSH_VERSION, 0),
    ]
    deps, attempts = _isolate_install(monkeypatch, tmp_path, candidates)
    def payloads(url):
        return None if url == candidates[0][0] else payload

    monkeypatch.setattr(shell_runtime.deps_python, "download_file", _fake_download(attempts, payloads))

    assert shell_runtime.install_pwsh() is True
    assert attempts == [candidates[0][0], candidates[1][0]]
    assert (deps / "pwsh" / "VERSION").read_text(encoding="ascii") == "7.7.1"


def test_install_pwsh_skips_truncated_and_corrupt_candidates(monkeypatch, tmp_path):
    """大小不符或压缩包损坏的候选会被跳过，继续试下一个。"""
    good = _zip_bytes()
    candidates = [
        ("https://mirror-a/pwsh.zip", "7.7.1", len(good)),
        ("https://mirror-b/pwsh.zip", "7.7.1", len(good)),
        ("https://mirror-c/pwsh.zip", "7.7.1", len(good)),
    ]
    deps, attempts = _isolate_install(monkeypatch, tmp_path, candidates)
    payloads = {
        candidates[0][0]: good[:10],            # 截断：大小不符
        candidates[1][0]: b"not a zip" * 4,     # 大小对但压缩包损坏
        candidates[2][0]: good,                 # 正常
    }
    monkeypatch.setattr(
        shell_runtime.deps_python,
        "download_file",
        _fake_download(attempts, payloads.__getitem__),
    )

    assert shell_runtime.install_pwsh() is True
    assert attempts == [c[0] for c in candidates]
    assert (deps / "pwsh" / "VERSION").read_text(encoding="ascii") == "7.7.1"
