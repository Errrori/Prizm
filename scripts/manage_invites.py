"""管理员命令行：生成 / 查看 / 吊销一次性邀请码。"""

from __future__ import annotations

import argparse
import time
from collections.abc import Sequence

from prizm.auth.store import AuthStore, InviteCode
from prizm.config import get_settings


def _status(invite: InviteCode, now: float) -> str:
    if invite.is_used():
        return "used"
    if invite.is_revoked():
        return "revoked"
    if invite.is_expired(now):
        return "expired"
    return "available"


def _format_time(value: float | None) -> str:
    if value is None:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="管理 Prizm 一次性邀请码")
    parser.add_argument("--db", default=None, help="auth.sqlite3 路径（默认读配置）")
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("generate", help="生成邀请码（明文只输出一次）")
    gen.add_argument("--note", default="", help="备注")
    gen.add_argument("--expires-days", type=int, default=7, help="有效天数，0 表示不过期")

    sub.add_parser("list", help="查看邀请码状态（不输出明文）")

    revoke = sub.add_parser("revoke", help="吊销未使用的邀请码")
    revoke.add_argument("invite_id", type=int)

    args = parser.parse_args(list(argv) if argv is not None else None)
    db_path = args.db or get_settings().auth_db_path
    store = AuthStore(db_path)
    try:
        if args.command == "generate":
            if args.expires_days < 0:
                raise SystemExit("expires-days 不能为负数")
            expires_in = args.expires_days * 86400 if args.expires_days > 0 else None
            invite, code = store.create_invite(
                note=args.note,
                expires_in_seconds=expires_in,
            )
            print(f"邀请码 ID: {invite.id}")
            print(f"邀请码（仅显示一次）: {code}")
            print(f"备注: {invite.note or '-'}")
            print(f"过期时间: {_format_time(invite.expires_at)}")
            return 0
        if args.command == "list":
            now = time.time()
            invites = store.list_invites()
            if not invites:
                print("暂无邀请码")
                return 0
            for invite in invites:
                print(
                    f"{invite.id}\t{_status(invite, now)}\t"
                    f"创建={_format_time(invite.created_at)}\t"
                    f"过期={_format_time(invite.expires_at)}\t"
                    f"备注={invite.note or '-'}"
                )
            return 0
        if args.command == "revoke":
            changed = store.revoke_invite(args.invite_id)
            print("已吊销" if changed else "未吊销（不存在、已使用或已吊销）")
            return 0 if changed else 1
    finally:
        store.close()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
