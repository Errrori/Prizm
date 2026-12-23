"""过期会话清理：会话记录、上传文件与 LangGraph checkpoint。

清理规则：
- 只删除过期会话，且仅删除位于上传根目录内、未被存活会话引用的文件；
- 不删除上传根目录之外的文件；
- checkpoint 按 ``session_id:`` / session_id 精确匹配清理（不会误删前缀相同的其他会话）。
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from prizm.agent.graph import delete_session_checkpoints
from prizm.session.store import SessionStore, checkpoint_session_id


@dataclass(frozen=True, slots=True)
class CleanupResult:
    deleted_sessions: tuple[str, ...] = ()
    deleted_files: tuple[str, ...] = ()
    deleted_checkpoints: int = 0


def default_upload_roots(app_root: str | Path | None = None) -> tuple[Path, ...]:
    """Chainlit 上传文件目录；容器内由 CHAINLIT_APP_ROOT 指定（/data/.files）。"""
    if app_root is None:
        raw = os.environ.get("CHAINLIT_APP_ROOT", "").strip()
        base = Path(raw) if raw else Path.cwd()
    else:
        base = Path(app_root)
    return (base / ".files",)


def _within_roots(path: Path, roots: Sequence[Path]) -> bool:
    resolved = path.resolve(strict=False)
    for root in roots:
        root_resolved = root.resolve(strict=False)
        try:
            if resolved.is_relative_to(root_resolved):
                return True
        except ValueError:
            continue
    return False


def cleanup_expired(
    *,
    store: SessionStore,
    ttl_days: int,
    upload_roots: Sequence[str | Path] | None = None,
    checkpoint_db_path: str | Path | None = None,
) -> CleanupResult:
    """清理过期会话及其上传文件与 checkpoint；存活会话及其文件保留。"""
    roots = (
        tuple(Path(item) for item in upload_roots)
        if upload_roots is not None
        else default_upload_roots()
    )
    expired = store.prune_expired(ttl_days=ttl_days)
    if not expired:
        return CleanupResult()
    referenced = {
        Path(path).resolve(strict=False) for path in store.referenced_paths()
    }
    deleted_files: list[str] = []
    seen_paths: set[Path] = set()
    for record in expired:
        for raw_path in (
            record.dataset_path,
            record.doc_path,
        ):
            if not raw_path:
                continue
            file_path = Path(raw_path)
            resolved = file_path.resolve(strict=False)
            if resolved in seen_paths or resolved in referenced:
                continue
            seen_paths.add(resolved)
            if not _within_roots(file_path, roots) or not file_path.exists():
                continue
            try:
                file_path.unlink()
            except OSError:
                continue
            deleted_files.append(str(file_path))
    deleted_checkpoints = 0
    if checkpoint_db_path is not None:
        deleted_checkpoints = delete_session_checkpoints(
            checkpoint_db_path,
            (checkpoint_session_id(record.owner_id, record.id) for record in expired),
        )
    return CleanupResult(
        deleted_sessions=tuple(record.id for record in expired),
        deleted_files=tuple(deleted_files),
        deleted_checkpoints=deleted_checkpoints,
    )


def main() -> None:
    """独立清理入口：``python -m prizm.session.cleanup``（供 cron 调用）。"""
    from prizm.config import get_settings

    settings = get_settings()
    store = SessionStore(settings.session_db_path)
    try:
        result = cleanup_expired(
            store=store,
            ttl_days=settings.session_ttl_days,
            upload_roots=default_upload_roots(),
            checkpoint_db_path=settings.checkpoint_db_path,
        )
    finally:
        store.close()
    print(
        f"清理完成：会话 {len(result.deleted_sessions)} 个，"
        f"文件 {len(result.deleted_files)} 个，"
        f"checkpoint 行 {result.deleted_checkpoints} 条"
    )


if __name__ == "__main__":
    main()


__all__ = [
    "CleanupResult",
    "cleanup_expired",
    "default_upload_roots",
    "main",
]
