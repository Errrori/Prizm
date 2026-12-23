"""并发上限与上传大小限制单测。"""

from __future__ import annotations

from pathlib import Path

import pytest

from prizm.utils.limits import (
    ConcurrencyLimiter,
    UploadTooLargeError,
    ensure_upload_size,
)


def test_concurrency_limiter_rejects_when_full_and_releases() -> None:
    limiter = ConcurrencyLimiter(2)

    assert limiter.try_acquire() is True
    assert limiter.try_acquire() is True
    assert limiter.try_acquire() is False
    assert limiter.in_use == 2
    assert limiter.available == 0

    limiter.release()
    assert limiter.try_acquire() is True
    assert limiter.in_use == 2


def test_concurrency_limiter_context_releases_slot() -> None:
    limiter = ConcurrencyLimiter(1)
    with limiter:
        assert limiter.in_use == 1
        assert limiter.try_acquire() is False
    assert limiter.in_use == 0
    assert limiter.try_acquire() is True


@pytest.mark.parametrize("limit", [0, -1])
def test_concurrency_limiter_rejects_invalid_limit(limit: int) -> None:
    with pytest.raises(ValueError):
        ConcurrencyLimiter(limit)


def test_ensure_upload_size_accepts_within_limit(tmp_path: Path) -> None:
    path = tmp_path / "small.csv"
    path.write_bytes(b"a" * 1024)

    assert ensure_upload_size(path, max_mb=1) == 1024


def test_ensure_upload_size_rejects_oversized_file(tmp_path: Path) -> None:
    path = tmp_path / "big.csv"
    path.write_bytes(b"a" * (1024 * 1024 + 1))

    with pytest.raises(UploadTooLargeError):
        ensure_upload_size(path, max_mb=1)


def test_ensure_upload_size_rejects_invalid_limit(tmp_path: Path) -> None:
    path = tmp_path / "small.csv"
    path.write_bytes(b"a")

    with pytest.raises(ValueError):
        ensure_upload_size(path, max_mb=0)
