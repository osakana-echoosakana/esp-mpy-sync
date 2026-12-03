"""M5Tab Flasher & Git Sync エントリーポイント.

- 引数なしで起動すると GUI が開きます。
- サブコマンドを指定すると CLI として動作します。
- PyInstaller (.exe) 実行時は内部フラグ `--_run-esptool` で同梱の esptool を実行します。
"""

import sys


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--_run-esptool":
        import esptool

        esptool.main(sys.argv[2:])
        return 0

    if len(sys.argv) > 1:
        from m5tab_tool.cli import run_cli

        return run_cli(sys.argv[1:])

    from m5tab_tool.app import launch_gui

    launch_gui()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
