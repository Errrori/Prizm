"""邀请码管理脚单测。"""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts import manage_invites


def test_manage_invites_generate_list_revoke(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db = str(tmp_path / "auth.sqlite3")
    args = ["--db", db, "generate", "--note", "demo", "--expires-days", "1"]
    assert manage_invites.main(args) == 0
    output = capsys.readouterr().out
    assert "邀请码（仅显示一次）" in output
    code = output.split("邀请码（仅显示一次）: ", 1)[1].splitlines()[0].strip()
    invite_id = int(output.split("邀请码 ID: ", 1)[1].splitlines()[0].strip())

    assert manage_invites.main(["--db", db, "list"]) == 0
    list_output = capsys.readouterr().out
    assert "available" in list_output
    assert code not in list_output
    assert "demo" in list_output

    assert manage_invites.main(["--db", db, "revoke", str(invite_id)]) == 0
    assert "已吊销" in capsys.readouterr().out
    assert manage_invites.main(["--db", db, "revoke", str(invite_id)]) == 1
