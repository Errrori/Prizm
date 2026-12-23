"""上传落地文件路径规整：Chainlit 按 MIME 猜后缀，某些 xlsx 会落成无后缀的 UUID 文件。"""

from __future__ import annotations

from pathlib import Path

_ALLOWED_SUFFIXES = {".csv", ".xlsx", ".sqlite", ".sqlite3", ".db", ".md", ".txt"}


def normalize_upload_path(path: str | Path, original_name: str) -> Path:
    """按原始文件名补正/纠正落地文件后缀，返回可用路径。

    Chainlit 用 MIME 猜后缀，Excel/二进制 xlsx 上传时可能不带 `.xlsx` 后缀，
    导致 connector 的后缀校验误判为不支持格式；这里以用户原始文件名为准重命名。
    """
    file_path = Path(path)
    suffix = Path(original_name).suffix.lower()
    if not suffix or suffix not in _ALLOWED_SUFFIXES:
        return file_path
    if file_path.suffix.lower() == suffix:
        return file_path
    target = file_path.with_suffix(suffix)
    file_path.replace(target)
    return target


__all__ = ["normalize_upload_path"]
