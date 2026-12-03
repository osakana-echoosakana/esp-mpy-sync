"""M5Stack Tab5 Flash Backup / Restore / Git Sync GUI アプリケーション."""

from __future__ import annotations

import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import List, Optional, Tuple

from . import __version__
from .esptool_wrapper import (
    DEFAULT_BAUD,
    DEFAULT_CHIP,
    DEFAULT_FLASH_SIZE_HEX,
    ESP32P4_OFFSETS,
    PortInfo,
    check_connection,
    dump_flash,
    flash_firmware,
    list_serial_ports,
)
from .git_manager import (
    check_tools_available,
    commit_and_push,
    get_status,
    gh_auth_status,
    gh_create_repo,
    gh_upload_release,
    init_repo,
    pull_latest,
    set_remote,
)


class M5TabFlasherApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(f"M5Tab Flasher & Git Sync v{__version__} (M5Stack Tab5 / ESP32-P4)")
        self.root.geometry("880x740")
        self.root.minsize(780, 640)

        self._ports: List[PortInfo] = []
        self._busy = False
        self._cancel_requested = False
        self._last_dumped_file: Optional[Path] = None
        self._last_meta_file: Optional[Path] = None

        default_backup_dir = str((Path.cwd() / "m5tab_backups").resolve())

        # 共通接続設定変数
        self.port_var = tk.StringVar()
        self.chip_var = tk.StringVar(value=DEFAULT_CHIP)
        self.baud_var = tk.StringVar(value=str(DEFAULT_BAUD))

        # 吸い出し設定変数
        self.preset_var = tk.StringVar(value="full")
        self.dump_addr_var = tk.StringVar(value="0x0")
        self.dump_size_var = tk.StringVar(value=DEFAULT_FLASH_SIZE_HEX)
        self.dump_dir_var = tk.StringVar(value=default_backup_dir)
        self.dump_filename_var = tk.StringVar(value="")
        self.dump_memo_var = tk.StringVar(value="")
        self.dump_compress_var = tk.BooleanVar(value=True)
        self.dump_auto_push_var = tk.BooleanVar(value=False)

        # 焼き込み設定変数
        self.flash_mode_var = tk.StringVar(value="single")
        self.flash_file_var = tk.StringVar(value="")
        self.flash_addr_var = tk.StringVar(value="0x0")
        self.flash_boot_var = tk.StringVar(value="")
        self.flash_part_var = tk.StringVar(value="")
        self.flash_app_var = tk.StringVar(value="")
        self.flash_erase_var = tk.BooleanVar(value=False)

        # Git / GitHub 設定変数
        self.git_dir_var = tk.StringVar(value=default_backup_dir)
        self.git_remote_var = tk.StringVar(value="")
        self.git_branch_var = tk.StringVar(value="main")
        self.git_msg_var = tk.StringVar(value="Backup M5Stack Tab5 flash image")
        self.gh_repo_name_var = tk.StringVar(value="m5tab5-backups")
        self.gh_private_var = tk.BooleanVar(value=True)
        self.gh_tag_var = tk.StringVar(value=f"backup-{datetime.now().strftime('%Y%m%d-%H%M')}")

        self._build_ui()
        self.refresh_ports()
        self._log_startup_info()

    # ------------------------------------------------------------------
    # UI 構築
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        style = ttk.Style()
        try:
            if "vista" in style.theme_names():
                style.theme_use("vista")
            elif "clam" in style.theme_names():
                style.theme_use("clam")
        except Exception:
            pass

        main_frame = ttk.Frame(self.root, padding=10)
        main_frame.pack(fill=tk.BOTH, expand=True)

        # 1. 上部: COM ポート接続バー
        conn_frame = ttk.LabelFrame(main_frame, text="COMポート接続設定 (M5Stack Tab5)", padding=8)
        conn_frame.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(conn_frame, text="COMポート:").grid(row=0, column=0, sticky=tk.W, padx=(0, 4))
        self.port_combo = ttk.Combobox(conn_frame, textvariable=self.port_var, width=32)
        self.port_combo.grid(row=0, column=1, sticky=tk.W, padx=(0, 6))

        ttk.Button(conn_frame, text="更新", command=self.refresh_ports, width=7).grid(
            row=0, column=2, padx=(0, 12)
        )

        ttk.Label(conn_frame, text="チップ:").grid(row=0, column=3, sticky=tk.W, padx=(0, 4))
        ttk.Combobox(
            conn_frame,
            textvariable=self.chip_var,
            values=["esp32p4", "auto", "esp32c6"],
            width=10,
            state="readonly",
        ).grid(row=0, column=4, padx=(0, 12))

        ttk.Label(conn_frame, text="ボーレート:").grid(row=0, column=5, sticky=tk.W, padx=(0, 4))
        ttk.Combobox(
            conn_frame,
            textvariable=self.baud_var,
            values=["921600", "460800", "230400", "115200"],
            width=9,
        ).grid(row=0, column=6, padx=(0, 12))

        self.btn_test_conn = ttk.Button(conn_frame, text="接続テスト", command=self.on_test_connection)
        self.btn_test_conn.grid(row=0, column=7, sticky=tk.E)
        conn_frame.columnconfigure(7, weight=1)

        # 2. 中央: 機能タブ
        self.notebook = ttk.Notebook(main_frame)
        self.notebook.pack(fill=tk.X, pady=(0, 8))

        self._build_dump_tab()
        self._build_flash_tab()
        self._build_git_tab()

        # 3. 進捗バー & ステータス
        prog_frame = ttk.Frame(main_frame)
        prog_frame.pack(fill=tk.X, pady=(0, 6))

        self.status_label = ttk.Label(prog_frame, text="待機中", width=28)
        self.status_label.pack(side=tk.LEFT)

        self.progress_bar = ttk.Progressbar(prog_frame, mode="determinate", maximum=100)
        self.progress_bar.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)

        self.btn_cancel = ttk.Button(
            prog_frame, text="中断", command=self.on_cancel, state=tk.DISABLED, width=8
        )
        self.btn_cancel.pack(side=tk.RIGHT)

        # 4. 下部: 実行ログ
        log_frame = ttk.LabelFrame(main_frame, text="実行ログ", padding=6)
        log_frame.pack(fill=tk.BOTH, expand=True)

        log_toolbar = ttk.Frame(log_frame)
        log_toolbar.pack(fill=tk.X, pady=(0, 4))
        ttk.Button(log_toolbar, text="ログをクリア", command=self.clear_log).pack(side=tk.RIGHT)

        self.log_text = scrolledtext.ScrolledText(
            log_frame,
            height=14,
            font=("Consolas", 9),
            state=tk.DISABLED,
            wrap=tk.WORD,
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)

    def _build_dump_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(tab, text=" 1. データ吸い出し (Backup) ")

        # プリセット選択
        ttk.Label(tab, text="吸い出し範囲:").grid(row=0, column=0, sticky=tk.W, pady=3)
        preset_labels = [f"{k}: {v[2]}" for k, v in ESP32P4_OFFSETS.items()] + ["custom: カスタム指定"]
        self.preset_combo = ttk.Combobox(tab, values=preset_labels, width=52, state="readonly")
        self.preset_combo.current(0)
        self.preset_combo.grid(row=0, column=1, columnspan=3, sticky=tk.W, pady=3)
        self.preset_combo.bind("<<ComboboxSelected>>", self._on_preset_changed)

        # アドレス & サイズ
        ttk.Label(tab, text="開始アドレス:").grid(row=1, column=0, sticky=tk.W, pady=3)
        ttk.Entry(tab, textvariable=self.dump_addr_var, width=18).grid(row=1, column=1, sticky=tk.W, pady=3)

        ttk.Label(tab, text="サイズ (hex/bytes):").grid(row=1, column=2, sticky=tk.W, padx=(16, 4), pady=3)
        ttk.Entry(tab, textvariable=self.dump_size_var, width=18).grid(row=1, column=3, sticky=tk.W, pady=3)

        # 保存先フォルダ
        ttk.Label(tab, text="保存先フォルダ:").grid(row=2, column=0, sticky=tk.W, pady=3)
        ttk.Entry(tab, textvariable=self.dump_dir_var, width=54).grid(
            row=2, column=1, columnspan=3, sticky=tk.EW, pady=3
        )
        ttk.Button(tab, text="参照...", command=self._browse_dump_dir).grid(row=2, column=4, padx=(6, 0), pady=3)

        # ファイル名 & メモ
        ttk.Label(tab, text="ファイル名 (任意):").grid(row=3, column=0, sticky=tk.W, pady=3)
        ttk.Entry(tab, textvariable=self.dump_filename_var, width=30).grid(
            row=3, column=1, columnspan=2, sticky=tk.EW, pady=3
        )
        ttk.Label(tab, text="※空欄で日時自動付与").grid(row=3, column=3, sticky=tk.W, padx=(8, 0))

        ttk.Label(tab, text="メモ (任意):").grid(row=4, column=0, sticky=tk.W, pady=3)
        ttk.Entry(tab, textvariable=self.dump_memo_var, width=54).grid(
            row=4, column=1, columnspan=3, sticky=tk.EW, pady=3
        )

        # オプション
        opt_frame = ttk.Frame(tab)
        opt_frame.grid(row=5, column=0, columnspan=5, sticky=tk.W, pady=(6, 8))
        ttk.Checkbutton(
            opt_frame,
            text="gzip圧縮 (.bin.gz) で保存する（Git管理時の容量削減）",
            variable=self.dump_compress_var,
        ).pack(side=tk.LEFT, padx=(0, 18))
        ttk.Checkbutton(
            opt_frame,
            text="吸い出し完了後に自動で Git へコミット＆プッシュする",
            variable=self.dump_auto_push_var,
        ).pack(side=tk.LEFT)

        # 実行ボタン
        self.btn_dump = ttk.Button(
            tab, text="M5Tabからデータを吸い出す", command=self.on_dump_flash
        )
        self.btn_dump.grid(row=6, column=0, columnspan=5, sticky=tk.W, pady=(2, 0))

        tab.columnconfigure(3, weight=1)

    def _build_flash_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(tab, text=" 2. データ焼き込み (Flash) ")

        # モード選択
        mode_frame = ttk.Frame(tab)
        mode_frame.grid(row=0, column=0, columnspan=4, sticky=tk.W, pady=(0, 8))
        ttk.Radiobutton(
            mode_frame,
            text="単一イメージ書き込み（フルバックアップ復元 / 任意アドレス）",
            variable=self.flash_mode_var,
            value="single",
            command=self._toggle_flash_mode,
        ).pack(side=tk.LEFT, padx=(0, 16))
        ttk.Radiobutton(
            mode_frame,
            text="ESP32-P4 分割書き込み (0x2000 / 0x8000 / 0x10000)",
            variable=self.flash_mode_var,
            value="multi",
            command=self._toggle_flash_mode,
        ).pack(side=tk.LEFT)

        # 単一イメージ枠
        self.single_frame = ttk.LabelFrame(tab, text="単一バイナリ設定 (.bin / .bin.gz 対応)", padding=8)
        self.single_frame.grid(row=1, column=0, columnspan=4, sticky=tk.EW, pady=(0, 6))

        ttk.Label(self.single_frame, text="焼き込むファイル:").grid(row=0, column=0, sticky=tk.W, pady=3)
        ttk.Entry(self.single_frame, textvariable=self.flash_file_var, width=50).grid(
            row=0, column=1, sticky=tk.EW, pady=3, padx=(4, 4)
        )
        ttk.Button(self.single_frame, text="参照...", command=self._browse_single_bin).grid(
            row=0, column=2, padx=(0, 4)
        )
        ttk.Button(self.single_frame, text="直近の吸い出し", command=self._use_last_dump).grid(
            row=0, column=3
        )

        ttk.Label(self.single_frame, text="書き込みアドレス:").grid(row=1, column=0, sticky=tk.W, pady=3)
        ttk.Entry(self.single_frame, textvariable=self.flash_addr_var, width=18).grid(
            row=1, column=1, sticky=tk.W, pady=3, padx=(4, 0)
        )
        self.single_frame.columnconfigure(1, weight=1)

        # 分割イメージ枠
        self.multi_frame = ttk.LabelFrame(tab, text="ESP32-P4 分割バイナリ設定 (空欄の項目はスキップ)", padding=8)
        self.multi_frame.grid(row=2, column=0, columnspan=4, sticky=tk.EW, pady=(0, 6))

        rows = [
            ("Bootloader (0x2000):", self.flash_boot_var),
            ("Partition Table (0x8000):", self.flash_part_var),
            ("Application (0x10000):", self.flash_app_var),
        ]
        for idx, (label, var) in enumerate(rows):
            ttk.Label(self.multi_frame, text=label).grid(row=idx, column=0, sticky=tk.W, pady=2)
            ttk.Entry(self.multi_frame, textvariable=var, width=52).grid(
                row=idx, column=1, sticky=tk.EW, padx=4, pady=2
            )
            ttk.Button(
                self.multi_frame, text="参照...", command=lambda v=var: self._browse_bin_to_var(v)
            ).grid(row=idx, column=2, pady=2)
        self.multi_frame.columnconfigure(1, weight=1)

        # オプション & 実行ボタン
        ttk.Checkbutton(
            tab,
            text="書き込み前にフラッシュを全消去する (erase_flash)",
            variable=self.flash_erase_var,
        ).grid(row=3, column=0, columnspan=4, sticky=tk.W, pady=(4, 8))

        self.btn_flash = ttk.Button(
            tab, text="M5Tabへデータを焼き込む", command=self.on_flash_firmware
        )
        self.btn_flash.grid(row=4, column=0, columnspan=4, sticky=tk.W)

        tab.columnconfigure(1, weight=1)
        self._toggle_flash_mode()

    def _build_git_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(tab, text=" 3. Git / GitHub 連携 ")

        # リポジトリフォルダ
        ttk.Label(tab, text="Git作業フォルダ:").grid(row=0, column=0, sticky=tk.W, pady=3)
        ttk.Entry(tab, textvariable=self.git_dir_var, width=52).grid(
            row=0, column=1, columnspan=2, sticky=tk.EW, pady=3, padx=(4, 4)
        )
        ttk.Button(tab, text="参照...", command=self._browse_git_dir).grid(row=0, column=3, pady=3)

        # リモートURL & ブランチ
        ttk.Label(tab, text="リモートURL:").grid(row=1, column=0, sticky=tk.W, pady=3)
        ttk.Entry(tab, textvariable=self.git_remote_var, width=40).grid(
            row=1, column=1, sticky=tk.EW, pady=3, padx=(4, 8)
        )
        ttk.Label(tab, text="ブランチ:").grid(row=1, column=2, sticky=tk.E, pady=3)
        ttk.Entry(tab, textvariable=self.git_branch_var, width=12).grid(
            row=1, column=3, sticky=tk.W, pady=3, padx=(4, 0)
        )

        # 基本Gitボタン行
        git_btns = ttk.Frame(tab)
        git_btns.grid(row=2, column=0, columnspan=4, sticky=tk.W, pady=(6, 6))
        ttk.Button(git_btns, text="Git初期化 (init)", command=self.on_git_init).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(git_btns, text="リモート設定", command=self.on_git_set_remote).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(git_btns, text="状態確認 (status)", command=self.on_git_status).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(git_btns, text="最新取得 (pull)", command=self.on_git_pull).pack(side=tk.LEFT, padx=(0, 6))

        # コミット & プッシュ
        ttk.Label(tab, text="コミットメッセージ:").grid(row=3, column=0, sticky=tk.W, pady=3)
        ttk.Entry(tab, textvariable=self.git_msg_var, width=48).grid(
            row=3, column=1, columnspan=2, sticky=tk.EW, pady=3, padx=(4, 4)
        )
        self.btn_git_push = ttk.Button(
            tab, text="Gitへコミット＆プッシュ", command=self.on_git_push
        )
        self.btn_git_push.grid(row=3, column=3, pady=3)

        # GitHub CLI (gh) 連携枠
        gh_frame = ttk.LabelFrame(tab, text="GitHub CLI (gh) 連携", padding=8)
        gh_frame.grid(row=4, column=0, columnspan=4, sticky=tk.EW, pady=(8, 0))

        ttk.Label(gh_frame, text="新規リポジトリ名:").grid(row=0, column=0, sticky=tk.W, pady=2)
        ttk.Entry(gh_frame, textvariable=self.gh_repo_name_var, width=26).grid(
            row=0, column=1, sticky=tk.W, padx=4, pady=2
        )
        ttk.Checkbutton(gh_frame, text="Privateリポジトリ", variable=self.gh_private_var).grid(
            row=0, column=2, sticky=tk.W, padx=6
        )
        ttk.Button(gh_frame, text="GitHubリポジトリ作成", command=self.on_gh_create_repo).grid(
            row=0, column=3, padx=(4, 6)
        )
        ttk.Button(gh_frame, text="gh認証確認", command=self.on_gh_status).grid(row=0, column=4)

        ttk.Label(gh_frame, text="Releaseタグ名:").grid(row=1, column=0, sticky=tk.W, pady=(6, 2))
        ttk.Entry(gh_frame, textvariable=self.gh_tag_var, width=26).grid(
            row=1, column=1, sticky=tk.W, padx=4, pady=(6, 2)
        )
        ttk.Button(
            gh_frame,
            text="直近/選択ファイルを GitHub Release へアップロード",
            command=self.on_gh_release,
        ).grid(row=1, column=2, columnspan=3, sticky=tk.W, padx=6, pady=(6, 2))

        tab.columnconfigure(1, weight=1)

    # ------------------------------------------------------------------
    # ヘルパーメソッド
    # ------------------------------------------------------------------
    def _log_startup_info(self) -> None:
        has_git, has_gh = check_tools_available()
        self.append_log(
            f"=== M5Tab Flasher & Git Sync v{__version__} 起動 ===\n"
            f"デフォルト設定: M5Stack Tab5 (chip={DEFAULT_CHIP}, flash=16MB, baud={DEFAULT_BAUD})\n"
            f"ツール確認: git={'OK' if has_git else '未検出'}, gh={'OK' if has_gh else '未検出'}\n"
            "M5Stack Tab5 を USB-C でPCに接続し、COMポートを選択してください。\n\n"
        )

    def append_log(self, text: str) -> None:
        def _do() -> None:
            self.log_text.configure(state=tk.NORMAL)
            self.log_text.insert(tk.END, text)
            self.log_text.see(tk.END)
            self.log_text.configure(state=tk.DISABLED)

        self.root.after(0, _do)

    def clear_log(self) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def set_progress(self, value: Optional[float]) -> None:
        def _do() -> None:
            if value is None:
                return
            self.progress_bar["value"] = value

        self.root.after(0, _do)

    def set_busy(self, busy: bool, status_text: str = "") -> None:
        self._busy = busy
        if not busy:
            self._cancel_requested = False

        def _do() -> None:
            state = tk.DISABLED if busy else tk.NORMAL
            for btn in (self.btn_test_conn, self.btn_dump, self.btn_flash, self.btn_git_push):
                btn.configure(state=state)
            self.btn_cancel.configure(state=tk.NORMAL if busy else tk.DISABLED)
            self.status_label.configure(text=status_text or ("処理中..." if busy else "待機中"))

        self.root.after(0, _do)

    def _run_in_thread(self, status_text: str, target) -> None:
        if self._busy:
            messagebox.showwarning("実行中", "別の処理が実行中です。完了または中断をお待ちください。")
            return
        self.set_busy(True, status_text)
        self.set_progress(0.0)

        def _worker() -> None:
            try:
                target()
            except Exception as exc:
                self.append_log(f"\n[例外エラー] {exc}\n")
            finally:
                self.set_busy(False, "待機中")

        threading.Thread(target=_worker, daemon=True).start()

    def _get_selected_port(self) -> Optional[str]:
        val = self.port_var.get().strip()
        if not val:
            messagebox.showerror("COMポート未選択", "COMポートを選択または入力してください。")
            return None
        return val.split(" - ")[0].strip()

    def _get_baud(self) -> int:
        try:
            return int(self.baud_var.get().strip())
        except ValueError:
            return DEFAULT_BAUD

    def refresh_ports(self) -> None:
        self._ports = list_serial_ports()
        labels = [p.label for p in self._ports]
        self.port_combo["values"] = labels
        if labels:
            self.port_combo.current(0)
        else:
            self.port_var.set("")

    def _on_preset_changed(self, _event=None) -> None:
        sel = self.preset_combo.get()
        key = sel.split(":")[0].strip()
        if key in ESP32P4_OFFSETS:
            addr, size, _ = ESP32P4_OFFSETS[key]
            self.dump_addr_var.set(addr)
            self.dump_size_var.set(size)

    def _toggle_flash_mode(self) -> None:
        if self.flash_mode_var.get() == "single":
            self.single_frame.grid()
            self.multi_frame.grid_remove()
        else:
            self.single_frame.grid_remove()
            self.multi_frame.grid()

    def _browse_dump_dir(self) -> None:
        d = filedialog.askdirectory(initialdir=self.dump_dir_var.get() or str(Path.cwd()))
        if d:
            self.dump_dir_var.set(d)
            self.git_dir_var.set(d)

    def _browse_git_dir(self) -> None:
        d = filedialog.askdirectory(initialdir=self.git_dir_var.get() or str(Path.cwd()))
        if d:
            self.git_dir_var.set(d)

    def _browse_single_bin(self) -> None:
        f = filedialog.askopenfilename(
            initialdir=self.dump_dir_var.get() or str(Path.cwd()),
            filetypes=[("Firmware Binary", "*.bin *.bin.gz *.gz"), ("All Files", "*.*")],
        )
        if f:
            self.flash_file_var.set(f)

    def _browse_bin_to_var(self, var: tk.StringVar) -> None:
        f = filedialog.askopenfilename(
            initialdir=self.dump_dir_var.get() or str(Path.cwd()),
            filetypes=[("Firmware Binary", "*.bin *.bin.gz *.gz"), ("All Files", "*.*")],
        )
        if f:
            var.set(f)

    def _use_last_dump(self) -> None:
        if self._last_dumped_file and self._last_dumped_file.exists():
            self.flash_file_var.set(str(self._last_dumped_file))
            self.flash_addr_var.set(self.dump_addr_var.get().strip() or "0x0")
        else:
            messagebox.showinfo("情報", "このセッションでまだ吸い出したファイルがありません。")

    def on_cancel(self) -> None:
        self._cancel_requested = True
        self.append_log("\n[情報] 中断リクエストを送信しました...\n")

    # ------------------------------------------------------------------
    # 各アクションハンドラ
    # ------------------------------------------------------------------
    def on_test_connection(self) -> None:
        port = self._get_selected_port()
        if not port:
            return
        chip = self.chip_var.get()
        baud = self._get_baud()

        def task() -> None:
            self.append_log(f"\n--- COM接続テスト ({port}) ---\n")
            ok, _ = check_connection(port=port, chip=chip, baud=baud, log_cb=self.append_log)
            if ok:
                self.append_log("[成功] M5Stack Tab5 を正常に認識しました。\n")
            else:
                self.append_log(
                    "[失敗] 接続できませんでした。BOOTボタンを押しながらリセットして再試行してください。\n"
                )

        self._run_in_thread("接続テスト中...", task)

    def on_dump_flash(self) -> None:
        port = self._get_selected_port()
        if not port:
            return
        chip = self.chip_var.get()
        baud = self._get_baud()
        addr = self.dump_addr_var.get().strip() or "0x0"
        size = self.dump_size_var.get().strip() or DEFAULT_FLASH_SIZE_HEX
        out_dir = Path(self.dump_dir_var.get().strip() or (Path.cwd() / "m5tab_backups"))
        fname = self.dump_filename_var.get().strip() or None
        compress = self.dump_compress_var.get()
        memo = self.dump_memo_var.get().strip()
        auto_push = self.dump_auto_push_var.get()
        branch = self.git_branch_var.get().strip() or "main"

        def task() -> None:
            self.append_log(f"\n--- データ吸い出し開始 ({port}, {addr}, size={size}) ---\n")
            ok, saved_path, meta_path = dump_flash(
                port=port,
                output_dir=out_dir,
                filename=fname,
                address=addr,
                size=size,
                chip=chip,
                baud=baud,
                compress=compress,
                memo=memo,
                log_cb=self.append_log,
                progress_cb=self.set_progress,
                cancel_flag=lambda: self._cancel_requested,
            )
            if ok and saved_path:
                self._last_dumped_file = saved_path
                self._last_meta_file = meta_path
                self.root.after(0, lambda: self.flash_file_var.set(str(saved_path)))
                if auto_push:
                    self.append_log("\n--- 自動 Git コミット＆プッシュ開始 ---\n")
                    files = [p for p in (saved_path, meta_path) if p is not None]
                    msg = f"Backup M5Stack Tab5: {saved_path.name}"
                    if memo:
                        msg += f" ({memo})"
                    commit_and_push(
                        repo_dir=out_dir,
                        message=msg,
                        files=files,
                        branch=branch,
                        log_cb=self.append_log,
                    )

        self._run_in_thread("データ吸い出し中...", task)

    def on_flash_firmware(self) -> None:
        port = self._get_selected_port()
        if not port:
            return
        chip = self.chip_var.get()
        baud = self._get_baud()
        erase_first = self.flash_erase_var.get()

        entries: List[Tuple[str, Path]] = []
        if self.flash_mode_var.get() == "single":
            fpath = self.flash_file_var.get().strip()
            addr = self.flash_addr_var.get().strip() or "0x0"
            if not fpath:
                messagebox.showerror("ファイル未指定", "焼き込むバイナリファイルを選択してください。")
                return
            entries.append((addr, Path(fpath)))
        else:
            for addr, var in (
                ("0x2000", self.flash_boot_var),
                ("0x8000", self.flash_part_var),
                ("0x10000", self.flash_app_var),
            ):
                p = var.get().strip()
                if p:
                    entries.append((addr, Path(p)))
            if not entries:
                messagebox.showerror("ファイル未指定", "少なくとも1つのバイナリファイルを選択してください。")
                return

        summary = "\n".join(f"  {addr} <- {p.name}" for addr, p in entries)
        confirm_msg = f"以下のデータを {port} ({chip}) に焼き込みます。\n\n{summary}"
        if erase_first:
            confirm_msg += "\n\n※書き込み前にフラッシュを全消去します。"
        if not messagebox.askyesno("焼き込み確認", confirm_msg):
            return

        def task() -> None:
            self.append_log(f"\n--- データ焼き込み開始 ({port}) ---\n")
            flash_firmware(
                port=port,
                file_entries=entries,
                chip=chip,
                baud=baud,
                erase_first=erase_first,
                log_cb=self.append_log,
                progress_cb=self.set_progress,
                cancel_flag=lambda: self._cancel_requested,
            )

        self._run_in_thread("データ焼き込み中...", task)

    def on_git_init(self) -> None:
        repo_dir = Path(self.git_dir_var.get().strip() or Path.cwd())
        branch = self.git_branch_var.get().strip() or "main"

        def task() -> None:
            self.append_log(f"\n--- Git 初期化 ({repo_dir}) ---\n")
            init_repo(repo_dir, default_branch=branch, log_cb=self.append_log)

        self._run_in_thread("Git初期化中...", task)

    def on_git_set_remote(self) -> None:
        repo_dir = Path(self.git_dir_var.get().strip() or Path.cwd())
        url = self.git_remote_var.get().strip()
        if not url:
            messagebox.showerror("URL未入力", "リモートリポジトリのURLを入力してください。")
            return

        def task() -> None:
            self.append_log("\n--- Git リモート設定 ---\n")
            set_remote(repo_dir, remote_url=url, log_cb=self.append_log)

        self._run_in_thread("リモート設定中...", task)

    def on_git_status(self) -> None:
        repo_dir = Path(self.git_dir_var.get().strip() or Path.cwd())

        def task() -> None:
            self.append_log(f"\n--- Git ステータス ({repo_dir}) ---\n")
            get_status(repo_dir, log_cb=self.append_log)

        self._run_in_thread("Git状態確認中...", task)

    def on_git_pull(self) -> None:
        repo_dir = Path(self.git_dir_var.get().strip() or Path.cwd())
        branch = self.git_branch_var.get().strip() or "main"

        def task() -> None:
            self.append_log(f"\n--- Git Pull ({branch}) ---\n")
            pull_latest(repo_dir, branch=branch, log_cb=self.append_log)

        self._run_in_thread("Git Pull 中...", task)

    def on_git_push(self) -> None:
        repo_dir = Path(self.git_dir_var.get().strip() or Path.cwd())
        msg = self.git_msg_var.get().strip() or f"Backup M5Stack Tab5 ({datetime.now().strftime('%Y-%m-%d %H:%M')})"
        branch = self.git_branch_var.get().strip() or "main"

        def task() -> None:
            self.append_log(f"\n--- Git コミット＆プッシュ ({branch}) ---\n")
            ok, _ = commit_and_push(repo_dir=repo_dir, message=msg, branch=branch, log_cb=self.append_log)
            if ok:
                self.append_log("[完了] Gitリモートへプッシュしました。\n")

        self._run_in_thread("Git Push 中...", task)

    def on_gh_status(self) -> None:
        repo_dir = Path(self.git_dir_var.get().strip() or Path.cwd())
        repo_dir.mkdir(parents=True, exist_ok=True)

        def task() -> None:
            self.append_log("\n--- GitHub CLI 認証状態 ---\n")
            gh_auth_status(repo_dir, log_cb=self.append_log)

        self._run_in_thread("gh認証確認中...", task)

    def on_gh_create_repo(self) -> None:
        repo_dir = Path(self.git_dir_var.get().strip() or Path.cwd())
        name = self.gh_repo_name_var.get().strip()
        if not name:
            messagebox.showerror("リポジトリ名未入力", "作成するGitHubリポジトリ名を入力してください。")
            return
        private = self.gh_private_var.get()

        def task() -> None:
            self.append_log(f"\n--- GitHub リポジトリ作成 ({name}) ---\n")
            gh_create_repo(repo_dir=repo_dir, repo_name=name, private=private, log_cb=self.append_log)

        self._run_in_thread("GitHubリポジトリ作成中...", task)

    def on_gh_release(self) -> None:
        repo_dir = Path(self.git_dir_var.get().strip() or Path.cwd())
        tag = self.gh_tag_var.get().strip() or f"backup-{datetime.now().strftime('%Y%m%d-%H%M')}"
        files: List[Path] = []
        if self._last_dumped_file and self._last_dumped_file.exists():
            files.append(self._last_dumped_file)
            if self._last_meta_file and self._last_meta_file.exists():
                files.append(self._last_meta_file)
        else:
            f = filedialog.askopenfilename(
                title="Releaseに添付するファイルを選択",
                initialdir=str(repo_dir),
            )
            if not f:
                return
            files.append(Path(f))

        def task() -> None:
            self.append_log(f"\n--- GitHub Release アップロード (tag={tag}) ---\n")
            gh_upload_release(
                repo_dir=repo_dir,
                tag=tag,
                title=f"M5Stack Tab5 Backup ({tag})",
                notes=self.dump_memo_var.get().strip() or "M5Stack Tab5 flash backup",
                asset_files=files,
                log_cb=self.append_log,
            )

        self._run_in_thread("GitHub Release 作成中...", task)


def launch_gui() -> None:
    root = tk.Tk()
    M5TabFlasherApp(root)
    root.mainloop()
