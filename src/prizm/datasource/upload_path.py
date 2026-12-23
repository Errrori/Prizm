"""上传落地文件路径规整与按 owner/session 命名空间隔离。"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

_ALLOWED_SUFFIXES = {".csv", ".xlsx", ".sqlite", ".sqlite3", ".db", ".md", ".txt"}
_SAFE_SEGMENT = re.compile(r"[^A-Za-z0-9._-]+")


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


def _safe_segment(value: str, fallback: str = "unknown") -> str:
    cleaned = _SAFE_SEGMENT.sub("_", (value or "").strip()).strip("._")
    return cleaned or fallback


def upload_root(app_root: str | Path | None = None) -> Path:
    if app_root is None:
        raw = os.environ.get("CHAINLIT_APP_ROOT", "").strip()
        base = Path(raw) if raw else Path.cwd()
    else:
        base = Path(app_root)
    return base / ".files"


def namespaced_upload_path(
    path: str | Path,
    original_name: str,
    *,
    owner_id: str,
    session_id: str,
    app_root: str | Path | None = None,
) -> Path:
    """把上传文件移动到 `<app_root>/.files/<owner_id>/<session_id>/` 下。"""
    normalized = normalize_upload_path(path, original_name)
    target_dir = (
        upload_root(app_root)
        / _safe_segment(owner_id, "owner")
        / _safe_segment(session_id, "session")
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    safe_name = Path(original_name).name.strip()
    if not safe_name or safe_name in {".", ".."}:
        safe_name = normalized.name
    target = target_dir / safe_name
    if normalized.resolve(strict=False) == target.resolve(strict=False):
        return target
    if target.exists():
        target.unlink()
    shutil.move(str(normalized), str(target))
    return target


__all__ = ["namespaced_upload_path", "normalize_upload_path", "upload_root"]
