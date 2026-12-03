# M5Tab Flasher & Git Sync

**M5Stack Tab5（ESP32-P4 / 16MB Flash）** に Windows の **COMポート** で接続し、以下の操作を GUI / CLI で行えるツールです。

- **データ吸い出し（Backup）**: フルフラッシュ（16MB: `0x0` ～ `0x1000000`）または Bootloader / Partition Table / NVS / App / カスタム範囲を吸い出し、SHA-256 チェックサム付きメタデータ JSON とともに保存（`.bin.gz` 圧縮対応）
- **Git / GitHub 連携**: 吸い出したバックアップの `git init` / `commit` / `push` / `pull`、および GitHub CLI (`gh`) による新規リポジトリ作成・GitHub Release への大容量バイナリアップロードに対応
- **データ焼き込み（Flash / Restore）**: 吸い出した `.bin` / `.bin.gz` のフル復元、または ESP32-P4 標準オフセット（`0x2000` Bootloader / `0x8000` Partition Table / `0x10000` App）での分割書き込み・フラッシュ全消去に対応

## インストール（Windows）

GitHub の **[Releases](../../releases)** ページから最新のインストーラーをダウンロードして実行してください。

- **`M5TabFlasher-Setup-*.exe`**: Windows用インストーラー（スタートメニュー登録・アンインストーラー付き）
- **`M5TabFlasher.exe`**: インストール不要でそのまま起動できるポータブル版

> Git 同期機能を使う場合は [Git for Windows](https://git-scm.com/download/win)、GitHub リポジトリ作成・Release 連携を使う場合は [GitHub CLI (`gh`)](https://cli.github.com/) をインストールして `gh auth login` を済ませておくと利用できます。

## ソースから実行する場合

```bash
pip install -r requirements.txt
python main.py
```

### CLI モードでの使用例

```bash
# COMポート一覧を表示
python main.py ports

# 接続テスト (flash_id)
python main.py check --port COM5

# フルフラッシュ(16MB)をgzip圧縮して吸い出し、そのままGitへプッシュ
python main.py dump --port COM5 --compress --git-push --memo "工場出荷時バックアップ"

# フルバックアップを焼き込み（.bin.gz は自動展開）
python main.py flash --port COM5 0x0 m5tab_backups/m5tab5_esp32p4_0x0_20261203_181000.bin.gz
```

## M5Stack Tab5 接続時のヒント

- USB Type-C ポートで PC に接続すると、USB-Serial-JTAG として COM ポートが認識されます。
- 自動でダウンロードモードに入らない場合は、本体側面の **BOOT ボタンを押しながらリセット** してから「接続テスト」を実行してください。
- 高速転送（`921600` bps）で通信エラーが出る場合は、ボーレートを `460800` や `115200` に下げてお試しください。
