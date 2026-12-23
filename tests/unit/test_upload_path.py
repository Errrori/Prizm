"""上传落地路径规整单测。"""

from __future__ import annotations

from pathlib import Path

from prizm.datasource.upload_path import normalize_upload_path


def test_normalize_upload_path_adds_missing_xlsx_suffix(tmp_path: Path) -> None:
    saved = tmp_path / "fe2d1d7d-002d-4a1d-a80d-266603c82d80"
    saved.write_bytes(b"xlsx-bytes")

    normalized = normalize_upload_path(saved, "报表.XLSX")

    assert normalized == saved.with_suffix(".xlsx")
    assert normalized.exists()
    assert not saved.exists()


def test_normalize_upload_path_fixes_wrong_mime_suffix(tmp_path: Path) -> None:
    saved = tmp_path / "abc.bin"
    saved.write_bytes(b"xlsx-bytes")

    normalized = normalize_upload_path(saved, "orders.xlsx")

    assert normalized == tmp_path / "abc.xlsx"
    assert normalized.exists()


def test_normalize_upload_path_keeps_existing_suffix(tmp_path: Path) -> None:
    saved = tmp_path / "abc.csv"
    saved.write_bytes(b"a,b\n")

    assert normalize_upload_path(saved, "数据.csv") == saved
    assert saved.exists()


def test_normalize_upload_path_keeps_unknown_original_suffix(tmp_path: Path) -> None:
    saved = tmp_path / "abc"
    saved.write_bytes(b"x")

    assert normalize_upload_path(saved, "file.exe") == saved
    assert saved.exists()

def test_namespaced_upload_path_moves_file_under_owner_session(tmp_path: Path) -> None:
    from prizm.datasource.upload_path import namespaced_upload_path

    saved = tmp_path / "fe2d1d7d-002d-4a1d-a80d-266603c82d80"
    saved.write_bytes(b"xlsx-bytes")
    target = namespaced_upload_path(
        saved,
        "报表.XLSX",
        owner_id="alice",
        session_id="s1",
        app_root=tmp_path,
    )
    assert target == tmp_path / ".files" / "alice" / "s1" / "报表.XLSX"
    assert target.exists()
    assert not saved.exists()


def test_namespaced_upload_path_sanitizes_owner_and_session(tmp_path: Path) -> None:
    from prizm.datasource.upload_path import namespaced_upload_path

    saved = tmp_path / "a.csv"
    saved.write_text("a,b\n1,2\n", encoding="utf-8")
    target = namespaced_upload_path(
        saved,
        "../../evil.csv",
        owner_id="../alice",
        session_id="s/1",
        app_root=tmp_path,
    )
    assert target.parent == tmp_path / ".files" / "alice" / "s_1"
    assert target.name == "evil.csv"
    assert target.exists()
