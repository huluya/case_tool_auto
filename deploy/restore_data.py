"""Restore a case-manager full backup into the configured MySQL database."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from zipfile import ZipFile


APP_ROOT = Path(__file__).resolve().parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from app import app  # noqa: E402
from backend.backup import create_full_database_backup, restore_full_database_backup  # noqa: E402
from backend.core import create_database, initialize_auth_data  # noqa: E402
from backend.migrations import migrate_sort_order  # noqa: E402
from models import db  # noqa: E402


def read_manifest(backup_path: Path) -> dict:
    with ZipFile(backup_path) as archive:
        manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
    if manifest.get("format") != "case-manager-full-backup":
        raise ValueError("不是用例管理平台全量备份文件")
    if manifest.get("format_version") != 1:
        raise ValueError(f"不支持的备份版本：{manifest.get('format_version')}")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="恢复用例管理平台全量数据")
    parser.add_argument("--backup", required=True, help="全量备份 ZIP 文件")
    parser.add_argument("--confirm", action="store_true", help="确认覆盖目标库")
    args = parser.parse_args()
    if not args.confirm:
        parser.error("必须明确指定 --confirm 才会执行数据恢复")

    backup_path = Path(args.backup).expanduser().resolve()
    if not backup_path.is_file():
        raise FileNotFoundError(f"备份文件不存在：{backup_path}")
    manifest = read_manifest(backup_path)

    print(
        "准备恢复：数据库={database}，表={table_count}，行={row_count}，图片={image_count}，创建时间={created_at}".format(
            **manifest
        )
    )

    with app.app_context():
        # 先创建库和当前版本的表，便于恢复新库以及兼容旧库。
        create_database()
        db.create_all()

        # 保护目标库现状；即使是空库，也会留下一个可审计的快照。
        safety_path, _ = create_full_database_backup(reason="restore_safety_cli")
        migrate_sort_order()
        restored_manifest = restore_full_database_backup(str(backup_path))

        # 恢复后补齐权限字段、系统账号和历史版本兼容字段，不覆盖已有账号密码。
        initialize_auth_data()
        migrate_sort_order()

    print(f"恢复完成：{restored_manifest}")
    print(f"目标库保护备份：{safety_path}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"恢复失败：{exc}", file=sys.stderr)
        raise
