"""流式下载到文件（httpx）：换源重试、进度回调、大小上限。

有两个调用方，差异都在回调里表达，传输循环只有一份：

- **升级包**（``updater``）：多镜像依次尝试，每次尝试重置进度；错误收集成
  ``(是否成功, 最后错误)``。
- **技能包**（``skill_store``）：单地址，内容超限即中止；错误翻译成
  ``SkillInstallError``。

``main.py`` 的启动期下载不用这里：它必须只依赖标准库（urllib + certutil 兜底），
不能拉进 httpx。
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass

import httpx

# 每块读取大小：64KB 在吞吐与进度粒度间取平衡。
BLOCK_SIZE = 64 * 1024


class DownloadError(Exception):
    """单次下载失败（网络、HTTP 状态或内容为空）。"""


@dataclass
class DownloadResult:
    bytes_written: int
    total_bytes: int | None


def download_stream(
    url: str,
    dest: str,
    *,
    client: httpx.Client | None = None,
    timeout: float = 120.0,
    headers: dict[str, str] | None = None,
    max_redirects: int = 5,
    allowed_schemes: tuple[str, ...] = ("http", "https"),
    max_bytes: int | None = None,
    resume: bool = False,
    on_progress: Callable[[int, int | None], None] | None = None,
    on_response: Callable[[httpx.Response], None] | None = None,
    on_content_length: Callable[[int | None], None] | None = None,
) -> DownloadResult:
    """把 ``url`` 流式写入 ``dest``；失败抛 ``DownloadError``。

    ``resume=True`` 时若 ``dest`` 已存在且非空，会带 ``Range`` 续传（服务端回
    200 表示不支持 Range，则覆盖重下）；该模式下 ``on_progress`` 与
    ``DownloadResult.bytes_written`` 都是文件总字节数（含已下部分）。

    回调约定（调用方据此实现进度条 / 大小上限，传输层不猜业务语义）：

    - ``on_response(resp)``：收到响应头后、写盘前调用一次（可查状态码、URL）。
    - ``on_content_length(total)``：Content-Length 可用时给 ``int``，否则 ``None``；
      存在 Content-Encoding 时按 ``None`` 处理——那是编码后大小，与解码后的
      分块字节不可比，拿它算百分比会超过 100%。
    - ``on_progress(written, total)``：每写一块调用一次。
    """
    own_client = client is None
    if client is None:
        client = httpx.Client(
            timeout=timeout, follow_redirects=True, max_redirects=max_redirects,
        )
    offset = 0
    if resume:
        try:
            offset = os.path.getsize(dest)
        except OSError:
            offset = 0
        if offset > 0:
            headers = {**(headers or {}), "Range": f"bytes={offset}-"}
    try:
        stream_args = {"headers": headers} if headers else {}
        with client.stream("GET", url, **stream_args) as resp:
            if on_response is not None:
                on_response(resp)
            resp.raise_for_status()
            url_obj = getattr(resp, "url", None)
            scheme = str(getattr(url_obj, "scheme", "") or "").lower()
            if allowed_schemes and scheme and scheme not in allowed_schemes:
                raise DownloadError(f"下载地址重定向到了非 HTTP(S) 协议: {scheme}")

            encoding = (resp.headers.get("content-encoding") or "").strip().lower()
            total: int | None = None
            if encoding in ("", "identity"):
                try:
                    total = int(resp.headers.get("content-length") or 0) or None
                except (TypeError, ValueError):
                    total = None
            if on_content_length is not None:
                on_content_length(total)
            if offset > 0 and getattr(resp, "status_code", None) == 200:
                offset = 0  # 服务端不支持 Range：从头覆盖下载
            total_full = total + offset if (total is not None and offset) else total
            if max_bytes is not None and total_full is not None and total_full > max_bytes:
                raise DownloadError(f"下载内容超过 {max_bytes // (1024 * 1024)} MB 上限")

            written = 0
            mode = "ab" if offset > 0 else "wb"
            with open(dest, mode) as f:
                for chunk in resp.iter_bytes(BLOCK_SIZE):
                    if not chunk:
                        continue
                    f.write(chunk)
                    written += len(chunk)
                    done = offset + written
                    if max_bytes is not None and done > max_bytes:
                        raise DownloadError(f"下载内容超过 {max_bytes // (1024 * 1024)} MB 上限")
                    if on_progress is not None:
                        on_progress(done, total_full)
            if written == 0 and offset == 0:
                raise DownloadError("下载内容为空")
            return DownloadResult(bytes_written=offset + written, total_bytes=total_full)
    except httpx.HTTPStatusError as e:
        raise DownloadError(f"HTTP {e.response.status_code}") from e
    except httpx.HTTPError as e:
        raise DownloadError(str(e) or type(e).__name__) from e
    finally:
        if own_client:
            client.close()


