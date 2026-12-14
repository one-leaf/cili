"""微信出站上传：必须整体 post 密文（带 Content-Length），不能走 chunked。

回归：上传参数传异步生成器时 httpx 会自动改用 ``Transfer-Encoding: chunked``，
微信 CDN 对这种请求直接返回 500，用户侧表现为「发送文件失败」。
"""

from __future__ import annotations

import asyncio

import httpx

from core.interfaces.wechat.config import WechatConfig
from core.interfaces.wechat.media import upload_media


class _FakeClient:
    def __init__(self) -> None:
        self.content = None
        self.request = None

    async def get_upload_url(self, body):
        return {"upload_param": "tok", "filekey": body["filekey"]}

    async def upload_encrypted_stream(self, url, chunks):
        # 与真实 client 相同的建请求方式，用于检查最终发出的头部
        self.request = httpx.Request(
            "POST", url, content=chunks,
            headers={"Content-Type": "application/octet-stream"},
        )
        self.content = chunks if isinstance(chunks, (bytes, bytearray)) else None
        return "download-param"


def test_upload_sends_bytes_with_content_length(tmp_path):
    path = tmp_path / "报告.md"
    path.write_bytes(b"# hello\n" * 500)

    client = _FakeClient()
    item = asyncio.run(upload_media(client, WechatConfig(id="a"), path, "user@x"))

    headers = dict(client.request.headers)
    assert "transfer-encoding" not in headers, "chunked 会被微信 CDN 拒收（500）"
    assert int(headers["content-length"]) == len(client.content)
    assert len(client.content) % 16 == 0          # PKCS7 填充后按块对齐
    assert item["file_item"]["file_name"] == "报告.md"
