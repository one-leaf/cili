"""网络原语（下载、归档获取）。"""

from core.net.download import BLOCK_SIZE, DownloadError, DownloadResult, download_stream

__all__ = ["BLOCK_SIZE", "DownloadError", "DownloadResult", "download_stream"]
