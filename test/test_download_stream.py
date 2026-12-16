"""共享流式下载（core.net.download）的边界用例。

升级包与技能包共用这一份传输循环；各自策略（换源、错误翻译、大小上限）
在上层，这里测原语本身。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import core.net.download as dl


class _Resp:
    def __init__(self, chunks, *, headers=None, status=200, scheme="https"):
        self._chunks = chunks
        self.headers = headers or {}
        self.status_code = status
        self.url = SimpleNamespace(scheme=scheme)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx

            request = httpx.Request("GET", "https://example.invalid/x")
            response = httpx.Response(self.status_code, request=request)
            raise httpx.HTTPStatusError("boom", request=request, response=response)

    def iter_bytes(self, size=None):
        yield from self._chunks


class _Client:
    def __init__(self, resp):
        self._resp = resp
        self.kwargs = None

    def stream(self, method, url, **kwargs):
        self.stream_kwargs = kwargs
        return self._resp

    def close(self):
        pass


def _patch(monkeypatch, resp) -> _Client:
    client = _Client(resp)
    monkeypatch.setattr(dl, "httpx", SimpleNamespace(
        Client=lambda **kw: client,
        HTTPStatusError=__import__("httpx").HTTPStatusError,
        HTTPError=__import__("httpx").HTTPError,
    ))
    return client


def test_writes_file_and_reports_progress(tmp_path, monkeypatch):
    resp = _Resp([b"abc", b"def"], headers={"content-length": "6"})
    _patch(monkeypatch, resp)
    seen = []
    dest = tmp_path / "out.bin"
    result = dl.download_stream(
        "https://example.invalid/x", str(dest),
        on_progress=lambda written, total: seen.append((written, total)),
    )
    assert dest.read_bytes() == b"abcdef"
    assert seen == [(3, 6), (6, 6)]
    assert result.bytes_written == 6 and result.total_bytes == 6


def test_content_encoding_yields_unknown_total(tmp_path, monkeypatch):
    """有 Content-Encoding 时 Content-Length 是编码后大小，不可用于百分比。"""
    resp = _Resp([b"abc"], headers={"content-length": "6", "content-encoding": "gzip"})
    _patch(monkeypatch, resp)
    totals = []
    dl.download_stream(
        "https://example.invalid/x", str(tmp_path / "o.bin"),
        on_content_length=totals.append,
    )
    assert totals == [None]


def test_empty_body_raises(tmp_path, monkeypatch):
    _patch(monkeypatch, _Resp([]))
    with pytest.raises(dl.DownloadError):
        dl.download_stream("https://example.invalid/x", str(tmp_path / "o.bin"))


def test_max_bytes_enforced_while_streaming(tmp_path, monkeypatch):
    _patch(monkeypatch, _Resp([b"x" * 100]))
    with pytest.raises(dl.DownloadError):
        dl.download_stream(
            "https://example.invalid/x", str(tmp_path / "o.bin"), max_bytes=50,
        )


def test_max_bytes_enforced_before_body(tmp_path, monkeypatch):
    """Content-Length 已超限时不必先下完再报错。"""
    _patch(monkeypatch, _Resp([b"x" * 100], headers={"content-length": "1000"}))
    with pytest.raises(dl.DownloadError):
        dl.download_stream(
            "https://example.invalid/x", str(tmp_path / "o.bin"), max_bytes=50,
        )


def test_http_error_is_wrapped(tmp_path, monkeypatch):
    _patch(monkeypatch, _Resp([b"x"], status=500))
    with pytest.raises(dl.DownloadError):
        dl.download_stream("https://example.invalid/x", str(tmp_path / "o.bin"))


def test_non_http_redirect_scheme_rejected(tmp_path, monkeypatch):
    _patch(monkeypatch, _Resp([b"x"], scheme="file"))
    with pytest.raises(dl.DownloadError):
        dl.download_stream("https://example.invalid/x", str(tmp_path / "o.bin"))


def test_on_response_runs_before_body(tmp_path, monkeypatch):
    """技能包靠 on_response 在写盘前拒绝 401/403。"""
    _patch(monkeypatch, _Resp([b"x"], status=403))
    called = []
    with pytest.raises(dl.DownloadError):
        dl.download_stream(
            "https://example.invalid/x", str(tmp_path / "o.bin"),
            on_response=lambda resp: called.append(resp.status_code),
        )
    assert called == [403]


def test_resume_appends_with_range(tmp_path, monkeypatch):
    dest = tmp_path / "out.bin"
    dest.write_bytes(b"abc")
    resp = _Resp([b"def"], headers={"content-length": "3"}, status=206)
    client = _patch(monkeypatch, resp)
    seen = []
    result = dl.download_stream(
        "https://example.invalid/x", str(dest), resume=True,
        on_progress=lambda written, total: seen.append((written, total)),
    )
    assert client.stream_kwargs["headers"] == {"Range": "bytes=3-"}
    assert dest.read_bytes() == b"abcdef"
    assert seen == [(6, 6)]
    assert result.bytes_written == 6 and result.total_bytes == 6


def test_resume_falls_back_when_server_ignores_range(tmp_path, monkeypatch):
    dest = tmp_path / "out.bin"
    dest.write_bytes(b"abc")
    resp = _Resp([b"xyz"], headers={"content-length": "3"}, status=200)
    _patch(monkeypatch, resp)
    result = dl.download_stream("https://example.invalid/x", str(dest), resume=True)
    assert dest.read_bytes() == b"xyz"
    assert result.bytes_written == 3 and result.total_bytes == 3
