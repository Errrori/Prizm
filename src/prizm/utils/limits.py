"""在线部署的并发与上传大小限制。"""

from __future__ import annotations

from pathlib import Path


class UploadTooLargeError(ValueError):
    """上传文件超过配置上限。"""


class ConcurrencyLimiter:
    """全局并发上限：满时立即拒绝（不排队），空闲时放行。"""

    def __init__(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("limit 必须是 >= 1 的整数")
        self._limit = limit
        self._in_use = 0

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def in_use(self) -> int:
        return self._in_use

    @property
    def available(self) -> int:
        return self._limit - self._in_use

    def try_acquire(self) -> bool:
        if self._in_use >= self._limit:
            return False
        self._in_use += 1
        return True

    def release(self) -> None:
        if self._in_use > 0:
            self._in_use -= 1

    def __enter__(self) -> ConcurrencyLimiter:
        if not self.try_acquire():
            raise RuntimeError("并发已达上限")
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()


def ensure_upload_size(path: str | Path, max_mb: int) -> int:
    """校验落地文件大小，超限抛 UploadTooLargeError；返回字节数。"""
    if max_mb < 1:
        raise ValueError("max_mb 必须是 >= 1 的整数")
    file_path = Path(path)
    size = file_path.stat().st_size
    limit = max_mb * 1024 * 1024
    if size > limit:
        raise UploadTooLargeError(
            f"文件大小 {size / 1024 / 1024:.1f}MB 超过上限 {max_mb}MB，请压缩或拆分后重试。"
        )
    return size


__all__ = ["ConcurrencyLimiter", "UploadTooLargeError", "ensure_upload_size"]
