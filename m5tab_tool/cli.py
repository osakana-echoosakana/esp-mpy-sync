"""コマンドラインから M5Stack Tab5 の吸い出し・焼き込み・Git同期を実行する CLI."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional, Tuple

from .esptool_wrapper import (
    DEFAULT_BAUD,
    DEFAULT_CHIP,
    DEFAULT_FLASH_SIZE_HEX,
    check_connection,
    dump_flash,
    flash_firmware,
    list_serial_ports,
)
from .git_manager import commit_and_push, gh_upload_release


def _stdout_log(msg: str) -> None:
    sys.stdout.write(msg)
    sys.stdout.flush()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="m5tab_flasher",
        description="M5Stack Tab5 (ESP32-P4) フラッシュ吸い出し・焼き込み・Git同期ツール",
    )
    sub = parser.add_subparsers(dest="command")

    # ports
    sub.add_parser("ports", help="接続されているCOM/シリアルポート一覧を表示")

    # check
    p_check = sub.add_parser("check", help="COMポート経由でM5Tabとの接続を確認 (flash_id)")
    p_check.add_argument("--port", required=True, help="COMポート (例: COM5)")
    p_check.add_argument("--chip", default=DEFAULT_CHIP)
    p_check.add_argument("--baud", type=int, default=DEFAULT_BAUD)

    # dump
    p_dump = sub.add_parser("dump", help="M5Tabからフラッシュデータを吸い出す")
    p_dump.add_argument("--port", required=True, help="COMポート (例: COM5)")
    p_dump.add_argument("--out-dir", default="m5tab_backups", help="保存先ディレクトリ")
    p_dump.add_argument("--filename", default=None, help="出力ファイル名 (省略時は日時自動付与)")
    p_dump.add_argument("--address", default="0x0", help="開始アドレス (デフォルト: 0x0)")
    p_dump.add_argument("--size", default=DEFAULT_FLASH_SIZE_HEX, help="吸い出しサイズ (デフォルト: 0x1000000 = 16MB)")
    p_dump.add_argument("--chip", default=DEFAULT_CHIP)
    p_dump.add_argument("--baud", type=int, default=DEFAULT_BAUD)
    p_dump.add_argument("--compress", action="store_true", help="gzip圧縮 (.bin.gz) で保存")
    p_dump.add_argument("--memo", default="", help="メタデータに記録するメモ")
    p_dump.add_argument("--git-push", action="store_true", help="吸い出し後に自動で git commit & push")
    p_dump.add_argument("--branch", default="main", help="Gitプッシュ先ブランチ")

    # flash
    p_flash = sub.add_parser("flash", help="M5Tabへバイナリデータを焼き込む")
    p_flash.add_argument("--port", required=True, help="COMポート (例: COM5)")
    p_flash.add_argument("pairs", nargs="+", help="アドレスとファイルパスのペア (例: 0x0 backup.bin.gz)")
    p_flash.add_argument("--chip", default=DEFAULT_CHIP)
    p_flash.add_argument("--baud", type=int, default=DEFAULT_BAUD)
    p_flash.add_argument("--erase", action="store_true", help="書き込み前にフラッシュ全消去")

    # push
    p_push = sub.add_parser("push", help="指定ディレクトリの変更をGitへコミット＆プッシュ")
    p_push.add_argument("--dir", default="m5tab_backups", help="Gitリポジトリディレクトリ")
    p_push.add_argument("-m", "--message", default="Backup M5Stack Tab5 flash image", help="コミットメッセージ")
    p_push.add_argument("--branch", default="main", help="ブランチ名")

    # release
    p_rel = sub.add_parser("release", help="gh CLI を使ってバックアップを GitHub Release へアップロード")
    p_rel.add_argument("--dir", default="m5tab_backups", help="Gitリポジトリディレクトリ")
    p_rel.add_argument("--tag", required=True, help="リリースタグ (例: backup-20261203)")
    p_rel.add_argument("--title", default=None, help="リリースタイトル")
    p_rel.add_argument("--notes", default="M5Stack Tab5 flash backup", help="リリースノート")
    p_rel.add_argument("files", nargs="+", help="添付するファイルパス")

    return parser


def run_cli(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "ports":
        ports = list_serial_ports()
        if not ports:
            print("利用可能なCOM/シリアルポートが見つかりませんでした。")
            return 0
        for p in ports:
            print(f"{p.label}  [{p.hwid}]")
        return 0

    if args.command == "check":
        ok, _ = check_connection(port=args.port, chip=args.chip, baud=args.baud, log_cb=_stdout_log)
        return 0 if ok else 1

    if args.command == "dump":
        out_dir = Path(args.out_dir)
        ok, saved, meta = dump_flash(
            port=args.port,
            output_dir=out_dir,
            filename=args.filename,
            address=args.address,
            size=args.size,
            chip=args.chip,
            baud=args.baud,
            compress=args.compress,
            memo=args.memo,
            log_cb=_stdout_log,
        )
        if not ok:
            return 1
        if args.git_push and saved:
            files = [p for p in (saved, meta) if p is not None]
            msg = f"Backup M5Stack Tab5: {saved.name}"
            if args.memo:
                msg += f" ({args.memo})"
            ok_git, _ = commit_and_push(
                repo_dir=out_dir,
                message=msg,
                files=files,
                branch=args.branch,
                log_cb=_stdout_log,
            )
            return 0 if ok_git else 1
        return 0

    if args.command == "flash":
        if len(args.pairs) % 2 != 0:
            parser.error("pairs は 'アドレス ファイルパス' のペアで指定してください (例: 0x0 backup.bin)")
        entries: List[Tuple[str, Path]] = []
        for i in range(0, len(args.pairs), 2):
            entries.append((args.pairs[i], Path(args.pairs[i + 1])))
        ok = flash_firmware(
            port=args.port,
            file_entries=entries,
            chip=args.chip,
            baud=args.baud,
            erase_first=args.erase,
            log_cb=_stdout_log,
        )
        return 0 if ok else 1

    if args.command == "push":
        ok, _ = commit_and_push(
            repo_dir=Path(args.dir),
            message=args.message,
            branch=args.branch,
            log_cb=_stdout_log,
        )
        return 0 if ok else 1

    if args.command == "release":
        files = [Path(f) for f in args.files]
        ok, _ = gh_upload_release(
            repo_dir=Path(args.dir),
            tag=args.tag,
            title=args.title or f"M5Stack Tab5 Backup ({args.tag})",
            notes=args.notes,
            asset_files=files,
            log_cb=_stdout_log,
        )
        return 0 if ok else 1

    parser.print_help()
    return 0
