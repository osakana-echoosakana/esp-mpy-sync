"""COMポート経由の MicroPython Raw REPL フォルダ吸い出し・書き込みモジュール.

M5Stack Tab5 (UIFlow2 / MicroPython)、ESP32、ESP32-S3、ESP32-C3、ESP32-C6、
Raspberry Pi Pico など、COMポートで MicroPython REPL が動作するデバイス全般に対応します。
"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Set, Tuple

try:
    import serial
except ImportError:
    serial = None  # type: ignore

LogCallback = Callable[[str], None]
ProgressCallback = Callable[[Optional[float]], None]

DEFAULT_MPY_BAUD = 115200
DEFAULT_EXCLUDE_NAMES: Set[str] = {
    ".git",
    ".github",
    "__pycache__",
    ".DS_Store",
    "Thumbs.db",
    ".venv",
    "venv",
}


@dataclass
class RemoteEntry:
    path: str
    is_dir: bool
    size: int


class MicroPythonError(RuntimeError):
    """MicroPython デバイスとの通信・実行エラー."""


class MicroPythonRepl:
    """pyserial を用いた軽量 MicroPython Raw REPL クライアント."""

    def __init__(
        self,
        port: str,
        baud: int = DEFAULT_MPY_BAUD,
        timeout: float = 5.0,
        log_cb: Optional[LogCallback] = None,
    ) -> None:
        if serial is None:
            raise MicroPythonError("pyserial がインストールされていません。")
        self.port = port
        self.baud = baud
        self.timeout = timeout
        self.log_cb = log_cb
        self._ser = None

    def open(self) -> None:
        ser = serial.Serial()
        ser.port = self.port
        ser.baudrate = self.baud
        ser.timeout = 0.2
        ser.write_timeout = 5.0
        # ESP32等でポートオープン時に意図せずリセットされるのを軽減
        ser.dtr = False
        ser.rts = False
        ser.open()
        self._ser = ser
        time.sleep(0.15)

    def close(self) -> None:
        if self._ser is not None:
            try:
                self._ser.close()
            finally:
                self._ser = None

    def __enter__(self) -> "MicroPythonRepl":
        self.open()
        self.enter_raw_repl()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            self.exit_raw_repl()
        except Exception:
            pass
        self.close()

    def _read_available(self) -> bytes:
        assert self._ser is not None
        waiting = getattr(self._ser, "in_waiting", 0)
        if waiting > 0:
            return self._ser.read(waiting)
        return self._ser.read(1)

    def _read_until(self, ending: bytes, timeout: Optional[float] = None) -> bytes:
        assert self._ser is not None
        deadline = time.monotonic() + (timeout if timeout is not None else self.timeout)
        buf = bytearray()
        while time.monotonic() < deadline:
            waiting = getattr(self._ser, "in_waiting", 0)
            chunk = self._ser.read(max(1, waiting))
            if chunk:
                buf.extend(chunk)
                if ending in buf:
                    return bytes(buf)
            else:
                time.sleep(0.01)
        raise MicroPythonError(
            f"デバイス応答タイムアウト (期待終端: {ending!r}, 受信末尾: {bytes(buf[-120:])!r})"
        )

    def stop_running_program(self, max_attempts: int = 12, interval: float = 0.25) -> bool:
        """実行中のプログラムへ Ctrl-C (KeyboardInterrupt) を繰り返し送り、REPLプロンプトまで停止させる."""
        assert self._ser is not None
        if self.log_cb:
            self.log_cb("[MicroPython] 実行中のプログラムを停止しています (Ctrl-C)...\n")

        self._ser.reset_input_buffer()
        buf = bytearray()

        for attempt in range(max_attempts):
            # Ctrl-C を送信して実行中ループに割り込む
            self._ser.write(b"\r\x03\x03")
            deadline = time.monotonic() + interval
            while time.monotonic() < deadline:
                chunk = self._read_available()
                if chunk:
                    buf.extend(chunk)
                    if b"\r\n>>> " in buf or buf.endswith(b">>> "):
                        # 追加の出力を少し待ってバッファを掃除する
                        time.sleep(0.1)
                        self._ser.reset_input_buffer()
                        if self.log_cb:
                            self.log_cb(
                                f"[MicroPython] プログラムを停止しました (試行 {attempt + 1} 回)。\n"
                            )
                        return True
                else:
                    time.sleep(0.01)

        # プロンプト文字列が見えなかった場合も、念のためバッファを掃除して次段へ渡す
        self._ser.reset_input_buffer()
        if self.log_cb:
            self.log_cb("[MicroPython] プロンプト応答を確認しつつ Raw REPL へ移行します...\n")
        return False

    def enter_raw_repl(self) -> None:
        assert self._ser is not None
        self.stop_running_program()

        last_err: Optional[Exception] = None
        for retry in range(3):
            self._ser.reset_input_buffer()
            # Raw REPL へ移行 (Ctrl-A)
            self._ser.write(b"\r\x01")
            try:
                data = self._read_until(b"raw REPL; CTRL-B to exit\r\n>", timeout=self.timeout)
                if b"raw REPL; CTRL-B to exit" in data:
                    return
            except MicroPythonError as exc:
                last_err = exc
                # まだユーザーコードが動いている可能性があるため再度 Ctrl-C を送る
                if self.log_cb:
                    self.log_cb(
                        f"[MicroPython] Raw REPL 移行リトライ ({retry + 1}/3): Ctrl-C 再送信...\n"
                    )
                self._ser.write(b"\r\x03\x03")
                time.sleep(0.3)

        raise MicroPythonError(
            f"Raw REPL に入れませんでした。実行中のプログラムが停止できないか、MicroPythonが動作していません。\n{last_err}"
        )

    def exit_raw_repl(self) -> None:
        if self._ser is not None:
            self._ser.write(b"\r\x02")
            time.sleep(0.05)

    def exec_raw(self, code: str, timeout: float = 15.0) -> str:
        """Raw REPL 上で Python コードを実行し stdout を返す."""
        assert self._ser is not None
        data = code.encode("utf-8")
        # バッファ溢れ防止のため256バイト単位で送信
        for i in range(0, len(data), 256):
            self._ser.write(data[i : i + 256])
            time.sleep(0.005)
        self._ser.write(b"\x04")  # Ctrl-D で実行

        ack = self._read_until(b"OK", timeout=timeout)
        if not ack.endswith(b"OK"):
            raise MicroPythonError(f"Raw REPL 実行開始応答異常: {ack!r}")

        # 出力形式: <stdout>\x04<stderr>\x04>
        out_raw = self._read_until(b"\x04", timeout=timeout)
        err_raw = self._read_until(b"\x04>", timeout=timeout)

        stdout = out_raw[:-1].decode("utf-8", errors="replace")
        stderr = err_raw[:-2].decode("utf-8", errors="replace")
        if stderr.strip():
            raise MicroPythonError(f"デバイス側エラー:\n{stderr.strip()}")
        return stdout

    def soft_reset(self) -> None:
        """通常REPLに戻してから Ctrl-D でソフトリセットを行う."""
        assert self._ser is not None
        self.exit_raw_repl()
        time.sleep(0.1)
        self._ser.write(b"\x04")
        time.sleep(0.1)


def normalize_remote_root(root: str) -> str:
    root = (root or "/").strip().replace("\\", "/")
    if not root.startswith("/"):
        root = "/" + root
    if len(root) > 1 and root.endswith("/"):
        root = root[:-1]
    return root


def _build_walk_code(remote_root: str) -> str:
    return (
        "import os, json\n"
        f"_root = {remote_root!r}\n"
        "_res = []\n"
        "def _walk(d):\n"
        "    try:\n"
        "        names = os.listdir(d)\n"
        "    except Exception:\n"
        "        return\n"
        "    for n in sorted(names):\n"
        "        p = ('' if d == '/' else d) + '/' + n\n"
        "        try:\n"
        "            st = os.stat(p)\n"
        "        except Exception:\n"
        "            continue\n"
        "        is_dir = (st[0] & 0x4000) != 0\n"
        "        _res.append([p, is_dir, int(st[6])])\n"
        "        if is_dir:\n"
        "            _walk(p)\n"
        "_walk(_root)\n"
        "print(json.dumps(_res))\n"
    )


def stop_device_program(
    port: str,
    baud: int = DEFAULT_MPY_BAUD,
    log_cb: Optional[LogCallback] = None,
) -> bool:
    """デバイス上で動作中の MicroPython プログラムを Ctrl-C で停止させる."""
    repl = MicroPythonRepl(port=port, baud=baud, log_cb=log_cb)
    repl.open()
    try:
        return repl.stop_running_program()
    finally:
        repl.close()


def list_remote_files(
    port: str,
    remote_root: str = "/",
    baud: int = DEFAULT_MPY_BAUD,
    log_cb: Optional[LogCallback] = None,
) -> List[RemoteEntry]:
    """実行中プログラムを停止し、デバイス上のファイル・ディレクトリ一覧を再帰取得する."""
    root = normalize_remote_root(remote_root)
    if log_cb:
        log_cb(f"[MicroPython] {port} ({baud} bps) へ接続し '{root}' をスキャン中...\n")
    with MicroPythonRepl(port=port, baud=baud, log_cb=log_cb) as repl:
        out = repl.exec_raw(_build_walk_code(root), timeout=20.0)
    raw_list = json.loads(out.strip() or "[]")
    entries = [RemoteEntry(path=item[0], is_dir=bool(item[1]), size=int(item[2])) for item in raw_list]
    if log_cb:
        file_count = sum(1 for e in entries if not e.is_dir)
        dir_count = sum(1 for e in entries if e.is_dir)
        log_cb(f"[完了] ファイル {file_count} 件 / フォルダ {dir_count} 件を検出しました。\n")
    return entries


def _rel_path_from_remote(remote_path: str, remote_root: str) -> Path:
    root = normalize_remote_root(remote_root)
    if root == "/":
        rel = remote_path.lstrip("/")
    else:
        prefix = root + "/"
        rel = remote_path[len(prefix) :] if remote_path.startswith(prefix) else remote_path.lstrip("/")
    return Path(*[part for part in rel.split("/") if part and part not in (".", "..")])


def _read_remote_file_bytes(repl: MicroPythonRepl, remote_path: str, chunk_size: int = 1024) -> bytes:
    code = (
        "import binascii\n"
        f"with open({remote_path!r}, 'rb') as _f:\n"
        "    while True:\n"
        f"        _b = _f.read({chunk_size})\n"
        "        if not _b:\n"
        "            break\n"
        "        print(binascii.b2a_base64(_b).decode('ascii').strip())\n"
    )
    out = repl.exec_raw(code, timeout=60.0)
    chunks: List[bytes] = []
    for line in out.splitlines():
        s = line.strip()
        if s:
            chunks.append(base64.b64decode(s))
    return b"".join(chunks)


def _ensure_remote_dirs(repl: MicroPythonRepl, remote_dir: str) -> None:
    remote_dir = normalize_remote_root(remote_dir)
    if remote_dir == "/":
        return
    parts = [p for p in remote_dir.split("/") if p]
    cur = ""
    lines = ["import os"]
    for part in parts:
        cur += "/" + part
        lines.append(f"try:\n    os.mkdir({cur!r})\nexcept OSError:\n    pass")
    repl.exec_raw("\n".join(lines) + "\n", timeout=10.0)


def _write_remote_file_bytes(
    repl: MicroPythonRepl, remote_path: str, data: bytes, chunk_size: int = 512
) -> None:
    if not data:
        repl.exec_raw(f"open({remote_path!r}, 'wb').close()\n", timeout=10.0)
        return

    repl.exec_raw(f"open({remote_path!r}, 'wb').close()\n", timeout=10.0)
    for i in range(0, len(data), chunk_size):
        b64 = base64.b64encode(data[i : i + chunk_size]).decode("ascii")
        code = (
            "import binascii\n"
            f"with open({remote_path!r}, 'ab') as _f:\n"
            f"    _f.write(binascii.a2b_base64({b64!r}))\n"
        )
        repl.exec_raw(code, timeout=20.0)


def pull_folder(
    port: str,
    local_dir: Path,
    remote_root: str = "/",
    baud: int = DEFAULT_MPY_BAUD,
    log_cb: Optional[LogCallback] = None,
    progress_cb: Optional[ProgressCallback] = None,
    cancel_flag: Optional[Callable[[], bool]] = None,
) -> Tuple[bool, List[Path]]:
    """実行中プログラムを停止し、MicroPython デバイスからフォルダ構造ごとローカルディレクトリへ吸い出す."""
    root = normalize_remote_root(remote_root)
    local_dir.mkdir(parents=True, exist_ok=True)
    saved_files: List[Path] = []

    if log_cb:
        log_cb(f"[吸い出し] {port} ({baud} bps) の '{root}' -> {local_dir}\n")
    if progress_cb:
        progress_cb(0.0)

    with MicroPythonRepl(port=port, baud=baud, log_cb=log_cb) as repl:
        out = repl.exec_raw(_build_walk_code(root), timeout=20.0)
        raw_list = json.loads(out.strip() or "[]")
        entries = [RemoteEntry(path=i[0], is_dir=bool(i[1]), size=int(i[2])) for i in raw_list]

        dirs = [e for e in entries if e.is_dir]
        files = [e for e in entries if not e.is_dir]

        for d in dirs:
            rel = _rel_path_from_remote(d.path, root)
            if str(rel):
                (local_dir / rel).mkdir(parents=True, exist_ok=True)

        total = len(files)
        if total == 0:
            if log_cb:
                log_cb("[情報] デバイス上に吸い出し対象のファイルが見つかりませんでした。\n")
            if progress_cb:
                progress_cb(100.0)
            return True, saved_files

        for idx, entry in enumerate(files, start=1):
            if cancel_flag and cancel_flag():
                if log_cb:
                    log_cb("\n[中断] ユーザーにより吸い出しがキャンセルされました。\n")
                return False, saved_files
            rel = _rel_path_from_remote(entry.path, root)
            dst = local_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if log_cb:
                log_cb(f"  [{idx}/{total}] 取得中: {entry.path} ({entry.size:,} bytes) -> {rel}\n")
            data = _read_remote_file_bytes(repl, entry.path)
            dst.write_bytes(data)
            saved_files.append(dst)
            if progress_cb:
                progress_cb(idx / total * 100.0)

    if log_cb:
        log_cb(f"\n[完了] {len(saved_files)} 件のファイルを {local_dir} へ吸い出しました。\n")
    return True, saved_files


def collect_local_files(
    local_dir: Path,
    exclude_names: Optional[Iterable[str]] = None,
) -> List[Path]:
    """アップロード対象のローカルファイル一覧を収集する（.git等は自動除外）."""
    excludes = set(DEFAULT_EXCLUDE_NAMES if exclude_names is None else exclude_names)
    files: List[Path] = []
    for p in sorted(local_dir.rglob("*")):
        rel_parts = p.relative_to(local_dir).parts
        if any(part in excludes for part in rel_parts):
            continue
        if p.is_file():
            files.append(p)
    return files


def push_folder(
    port: str,
    local_dir: Path,
    remote_root: str = "/",
    baud: int = DEFAULT_MPY_BAUD,
    soft_reset: bool = True,
    exclude_names: Optional[Iterable[str]] = None,
    log_cb: Optional[LogCallback] = None,
    progress_cb: Optional[ProgressCallback] = None,
    cancel_flag: Optional[Callable[[], bool]] = None,
) -> bool:
    """実行中プログラムを停止し、ローカルフォルダ内のプログラム・データ一式を MicroPython デバイスへ書き込む."""
    if not local_dir.is_dir():
        if log_cb:
            log_cb(f"[エラー] フォルダが存在しません: {local_dir}\n")
        return False

    root = normalize_remote_root(remote_root)
    files = collect_local_files(local_dir, exclude_names=exclude_names)
    if not files:
        if log_cb:
            log_cb("[エラー] 書き込む対象ファイルがフォルダ内に見つかりません。\n")
        return False

    if log_cb:
        log_cb(f"[書き込み] {local_dir} -> {port} ({baud} bps) の '{root}' ({len(files)} 件)\n")
    if progress_cb:
        progress_cb(0.0)

    with MicroPythonRepl(port=port, baud=baud, log_cb=log_cb) as repl:
        if root != "/":
            _ensure_remote_dirs(repl, root)

        created_dirs: Set[str] = {root}
        total = len(files)
        for idx, file_path in enumerate(files, start=1):
            if cancel_flag and cancel_flag():
                if log_cb:
                    log_cb("\n[中断] ユーザーにより書き込みがキャンセルされました。\n")
                return False

            rel_posix = file_path.relative_to(local_dir).as_posix()
            remote_path = ("/" + rel_posix) if root == "/" else (root + "/" + rel_posix)
            remote_parent = remote_path.rsplit("/", 1)[0] or "/"

            if remote_parent not in created_dirs:
                _ensure_remote_dirs(repl, remote_parent)
                created_dirs.add(remote_parent)

            raw_bytes = file_path.read_bytes()
            if log_cb:
                log_cb(f"  [{idx}/{total}] 書き込み中: {rel_posix} ({len(raw_bytes):,} bytes) -> {remote_path}\n")
            _write_remote_file_bytes(repl, remote_path, raw_bytes)

            if progress_cb:
                progress_cb(idx / total * 100.0)

        if soft_reset:
            if log_cb:
                log_cb("[リセット] デバイスをソフトリセットしています...\n")
            repl.soft_reset()

    if log_cb:
        log_cb(f"\n[完了] {len(files)} 件のファイルをデバイスへ書き込みました。\n")
    return True
