# ESP-MPy-Sync

**M5Stack Tab5（ESP32-P4）** や **ESP32 / ESP32-S3 / ESP32-C3 / ESP32-C6 / Raspberry Pi Pico** などの **MicroPython デバイス** に Windows の **COMポート** で接続し、プログラムのフォルダ同期・フラッシュの吸い出し／焼き込み・Git/GitHub 連携をまとめて行えるデスクトップ＆CLIツールです。

## 主な機能

1. **MicroPython フォルダ同期（Device ⇔ PC）**
   - COM ポート経由の Raw REPL を使い、デバイス上のプログラム（`boot.py`, `main.py`, `apps/`, `lib/`, 画像・設定ファイル等）を **フォルダ構造ごと丸ごと吸い出し** できます。
   - 吸い出したフォルダをそのまま **Git で差分管理・プッシュ** でき、PC 側で編集したフォルダを **フォルダごとデバイスへ書き込み**（ソフトリセット付き）できます。
   - デバイス側ルートパスは `/`（標準 MicroPython）や `/flash`（M5Stack / UIFlow2 等）、`/sd` から選択可能です。
2. **フラッシュ吸い出し・焼き込み（ESP32系全般 / `esptool` 同梱）**
   - `auto` / `esp32p4` / `esp32` / `esp32s3` / `esp32s2` / `esp32c3` / `esp32c6` / `esp32h2` に対応。
   - 16MB / 8MB / 4MB フルフラッシュやパーティション単位の吸い出し（`.bin.gz` 圧縮・SHA-256 メタデータ付き）、フル復元・MicroPython 公式ファームウェア（`.bin`）焼き込み・分割書き込みに対応しています。
3. **Git / GitHub 連携**
   - GUI から `git init` / リモート設定 / `status` / `pull` / `commit & push` を実行可能。
   - GitHub CLI（`gh`）を使った新規リポジトリ作成や GitHub Release へのバックアップアップロードにも対応しています。

## インストール（Windows）

GitHub の **[Releases](../../releases)** ページから最新のインストーラーをダウンロードして実行してください。

- **`ESP-MPy-Sync-Setup-*.exe`**: Windows用インストーラー（スタートメニュー登録・アンインストーラー付き）
- **`ESP-MPy-Sync.exe`**: インストール不要でそのまま起動できるポータブル版

> Git 同期機能を使う場合は [Git for Windows](https://git-scm.com/download/win)、GitHub リポジトリ作成・Release 連携を使う場合は [GitHub CLI (`gh`)](https://cli.github.com/) をインストールして `gh auth login` を済ませておくと利用できます。

## ソースから実行・CLI 利用例

```bash
pip install -r requirements.txt
python main.py
```

```bash
# COMポート一覧を表示
python main.py ports

# MicroPythonデバイス上のファイル一覧を表示
python main.py mpy-ls --port COM5 --remote-root /

# MicroPythonデバイスからフォルダ構造ごと吸い出してGitへプッシュ
python main.py mpy-pull --port COM5 --out-dir mpy_workspace --git-push

# ローカルフォルダのプログラムをMicroPythonデバイスへ書き込み
python main.py mpy-push --port COM5 --src-dir mpy_workspace

# ESP32系のフラッシュ全体を吸い出し (.bin.gz)
python main.py dump --port COM5 --chip auto --size 0x400000 --compress
```
