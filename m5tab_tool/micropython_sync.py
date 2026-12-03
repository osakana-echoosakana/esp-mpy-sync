"""COMポート経由の MicroPython Raw REPL フォルダ吸い出し・書き込みモジュール.

M5Stack Tab5 (ESP32-P4 / UIFlow2 / MicroPython)、ESP32、ESP32-S3、ESP32-C3、ESP32-C6、
Raspberry Pi Pico など、COMポートで MicroPython REPL が動作するデバイス全般に対応します。

M5Stack Tab5 等でのフリーズ対策:
- stop_mode="auto": まず改行(\\r\\n)でREPLが既に待機中か確認し、不要なCtrl-Cを送らない。
  動作中だった場合のみ Ctrl-C を1回送信して長めに待機し、連打によるハングを防止。
- stop_mode="none": Ctrl-C を一切送信せずに Raw REPL へ移行。
- 64バイト小チャンク送信 & seek()+read() 分割ハンドシェイク受信。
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
        timeout: float = 6.0,
        safe_mode: bool = True,
        dtr_rts_mode: str = "cdc",
        stop_mode: str = "auto",
        log_cb: Optional[LogCallback] = None,
    ) -> None:
        if serial is None:
            raise MicroPythonError("pyserial がインストールされていません。")
        self.port = port
        self.baud = baud
        self.timeout = timeout
        self.safe_mode = safe_mode
        self.dtr_rts_mode = dtr_rts_mode
        self.stop_mode = stop_mode  # "auto" | "none" | "force"
        self.log_cb = log_cb
        self._ser = None
        self._rx_buf = bytearray()

    def open(self) -> None:
        ser = serial.Serial()
        ser.port = self.port
        ser.baudrate = self.baud
        ser.timeout = 0.2
        ser.write_timeout = 5.0
        ser.rtscts = False
        ser.dsrdtr = False
        ser.xonxoff = False

        if self.dtr_rts_mode == "low":
            ser.dtr = False
            ser.rts = False
        else:
            ser.dtr = True
            ser.rts = True

        ser.open()
        if self.dtr_rts_mode == "low":
            ser.dtr = False
            ser.rts = False
        else:
            ser.dtr = True
            ser.rts = True

        self._ser = ser
        time.sleep(0.2)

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

    def _clear_rx_buffer(self) -> None:
        self._rx_buf.clear()
        if self._ser is not None:
            self._ser.reset_input_buffer()

    def _read_until(self, ending: bytes, timeout: Optional[float] = None) -> bytes:
        assert self._ser is not None
        deadline = time.monotonic() + (timeout if timeout is not None else self.timeout)
        while True:
            idx = self._rx_buf.find(ending)
            if idx != -1:
                end_pos = idx + len(ending)
                result = bytes(self._rx_buf[:end_pos])
                del self._rx_buf[:end_pos]
                return result
            if time.monotonic() >= deadline:
                break
            waiting = getattr(self._ser, "in_waiting", 0)
            chunk = self._ser.read(max(1, waiting))
            if chunk:
                self._rx_buf.extend(chunk)
            else:
                time.sleep(0.01)
        raise MicroPythonError(
            f"デバイス応答タイムアウト (期待終端: {ending!r}, 受信末尾: {bytes(self._rx_buf[-120:])!r})"
        )

    def _wait_for_prompt(self, wait_sec: float) -> bool:
        """一定時間内に >>> プロンプトが返ってくるか確認する."""
        assert self._ser is not None
        buf = bytearray()
        deadline = time.monotonic() + wait_sec
        while time.monotonic() < deadline:
            chunk = self._read_available()
            if chunk:
                buf.extend(chunk)
                if b">>> " in buf or buf.rstrip().endswith(b">>>"):
                    time.sleep(0.1)
                    self._clear_rx_buffer()
                    return True
            else:
                time.sleep(0.015)
        return False

    def _write_chunked(self, data: bytes) -> None:
        """USB-Serial-JTAG バッファ溢れを防ぐため小チャンクで送信する."""
        assert self._ser is not None
        chunk_sz = 64 if self.safe_mode else 128
        delay = 0.015 if self.safe_mode else 0.005
        for i in range(0, len(data), chunk_sz):
            self._ser.write(data[i : i + chunk_sz])
            try:
                self._ser.flush()
            except Exception:
                pass
            time.sleep(delay)

    def stop_running_program(
        self, max_attempts: Optional[int] = None, interval: Optional[float] = None
    ) -> bool:
        """stop_mode に応じて安全に実行中プログラムを停止させる."""
        assert self._ser is not None

        if self.stop_mode == "none":
            if self.log_cb:
                self.log_cb("[MicroPython] Ctrl-C をスキップしてそのまま接続します。\n")
            self._clear_rx_buffer()
            return True

        # まず改行だけで既に REPL が待機中か確認する（無用な Ctrl-C によるフリーズを回避）
        self._clear_rx_buffer()
        self._ser.write(b"\r\n")
        try:
            self._ser.flush()
        except Exception:
            pass

        if self._wait_for_prompt(0.45):
            if self.log_cb:
                self.log_cb("[MicroPython] すでに REPL 待機中のため Ctrl-C をスキップしました。\n")
            return True

        if self.stop_mode == "auto":
            # 安全モード: 連打せず Ctrl-C を1回だけ送って長めに待つ（最大2回まで）
            attempts = max_attempts if max_attempts is not None else 2
            wait_sec = interval if interval is not None else 1.8
        else:
            # 強制連打モード
            attempts = max_attempts if max_attempts is not None else 8
            wait_sec = interval if interval is not None else 0.3

        if self.log_cb:
            self.log_cb(
                f"[MicroPython] 実行中のプログラムを停止しています (mode={self.stop_mode})...\n"
            )

        for attempt in range(attempts):
            self._ser.write(b"\x03")
            try:
                self._ser.flush()
            except Exception:
                pass

            if self._wait_for_prompt(wait_sec):
                if self.log_cb:
                    self.log_cb(
                        f"[MicroPython] プログラムを停止しました (Ctrl-C {attempt + 1} 回)。\n"
                    )
                return True

        self._clear_rx_buffer()
        if self.log_cb:
            self.log_cb("[MicroPython] プロンプト応答なし、Raw REPL への移行を試みます...\n")
        return False

    def enter_raw_repl(self) -> None:
        assert self._ser is not None
        self.stop_running_program()

        last_err: Optional[Exception] = None
        for retry in range(2):
            self._clear_rx_buffer()
            self._ser.write(b"\r\x01")
            try:
                self._ser.flush()
            except Exception:
                pass
            try:
                data = self._read_until(b"raw REPL; CTRL-B to exit\r\n>", timeout=self.timeout)
                if b"raw REPL; CTRL-B to exit" in data:
                    if self.safe_mode:
                        time.sleep(0.05)
                    return
            except MicroPythonError as exc:
                last_err = exc
                if self.log_cb:
                    self.log_cb(f"[MicroPython] Raw REPL 移行リトライ ({retry + 1}/2)...\n")
                if self.stop_mode == "force":
                    self._ser.write(b"\x03")
                time.sleep(0.5)

        raise MicroPythonError(
            f"Raw REPL に入れませんでした。Ctrl-C 送信を 'none' に切り替えるか、デバイスを再起動してください。\n{last_err}"
        )

    def exit_raw_repl(self) -> None:
        if self._ser is not None:
            self._ser.write(b"\r\x02")
            time.sleep(0.05)

    def exec_raw(self, code: str, timeout: float = 20.0) -> str:
        """Raw REPL 上で Python コードを実行し stdout を返す."""
        assert self._ser is not None
        self._write_chunked(code.encode("utf-8"))
        self._ser.write(b"\x04")  # Ctrl-D で実行
        try:
            self._ser.flush()
        except Exception:
            pass

        ack = self._read_until(b"OK", timeout=timeout)
        if not ack.endswith(b"OK"):
            raise MicroPythonError(f"Raw REPL 実行開始応答異常: {ack!r}")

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
        "import os, json, gc\n"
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
        "gc.collect()\n"
        "print(json.dumps(_res))\n"
    )


def stop_device_program(
    port: str,
    baud: int = DEFAULT_MPY_BAUD,
    safe_mode: bool = True,
    dtr_rts_mode: str = "cdc",
    stop_mode: str = "auto",
    log_cb: Optional[LogCallback] = None,
) -> bool:
    """デバイス上で動作中の MicroPython プログラムを停止させる."""
    repl = MicroPythonRepl(
        port=port,
        baud=baud,
        safe_mode=safe_mode,
        dtr_rts_mode=dtr_rts_mode,
        stop_mode=stop_mode,
        log_cb=log_cb,
    )
    repl.open()
    try:
        return repl.stop_running_program()
    finally:
        repl.close()


def list_remote_files(
    port: str,
    remote_root: str = "/",
    baud: int = DEFAULT_MPY_BAUD,
    safe_mode: bool = True,
    dtr_rts_mode: str = "cdc",
    stop_mode: str = "auto",
    log_cb: Optional[LogCallback] = None,
) -> List[RemoteEntry]:
    """デバイス上のファイル・ディレクトリ一覧を再帰取得する."""
    root = normalize_remote_root(remote_root)
    if log_cb:
        log_cb(f"[MicroPython] {port} ({baud} bps) へ接続し '{root}' をスキャン中...\n")
    with MicroPythonRepl(
        port=port,
        baud=baud,
        safe_mode=safe_mode,
        dtr_rts_mode=dtr_rts_mode,
        stop_mode=stop_mode,
        log_cb=log_cb,
    ) as repl:
        out = repl.exec_raw(_build_walk_code(root), timeout=25.0)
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


def _read_remote_file_bytes(
    repl: MicroPythonRepl,
    remote_path: str,
    known_size: Optional[int] = None,
    block_size: Optional[int] = None,
) -> bytes:
    """USB-Serial-JTAG バッファ詰まりを防ぐため、seek()+read() で分割ハンドシェイク受信する."""
    step = block_size if block_size is not None else (2048 if repl.safe_mode else 4096)

    if known_size == 0:
        return b""

    chunks: List[bytes] = []
    offset = 0
    while True:
        code = (
            "import binascii\n"
            f"with open({remote_path!r}, 'rb') as _f:\n"
            f"    _f.seek({offset})\n"
            f"    _b = _f.read({step})\n"
            "print(binascii.b2a_base64(_b).decode('ascii').strip() if _b else '')\n"
        )
        out = repl.exec_raw(code, timeout=20.0).strip()
        if not out:
            break
        decoded = base64.b64decode(out)
        if not decoded:
            break
        chunks.append(decoded)
        offset += len(decoded)
        if len(decoded) < step:
            break
        if repl.safe_mode:
            time.sleep(0.01)

    if repl.safe_mode:
        repl.exec_raw("import gc; gc.collect()\n", timeout=10.0)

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
    repl: MicroPythonRepl, remote_path: str, data: bytes, chunk_size: Optional[int] = None
) -> None:
    step = chunk_size if chunk_size is not None else (256 if repl.safe_mode else 512)
    repl.exec_raw(f"open({remote_path!r}, 'wb').close()\n", timeout=10.0)
    if not data:
        return

    for i in range(0, len(data), step):
        b64 = base64.b64encode(data[i : i + step]).decode("ascii")
        code = (
            "import binascii\n"
            f"with open({remote_path!r}, 'ab') as _f:\n"
            f"    _f.write(binascii.a2b_base64({b64!r}))\n"
        )
        repl.exec_raw(code, timeout=20.0)
        if repl.safe_mode:
            time.sleep(0.01)

    if repl.safe_mode:
        repl.exec_raw("import gc; gc.collect()\n", timeout=10.0)


def pull_folder(
    port: str,
    local_dir: Path,
    remote_root: str = "/",
    baud: int = DEFAULT_MPY_BAUD,
    safe_mode: bool = True,
    dtr_rts_mode: str = "cdc",
    stop_mode: str = "auto",
    log_cb: Optional[LogCallback] = None,
    progress_cb: Optional[ProgressCallback] = None,
    cancel_flag: Optional[Callable[[], bool]] = None,
) -> Tuple[bool, List[Path]]:
    """指定されたデバイス側フォルダをローカルディレクトリへ吸い出す."""
    root = normalize_remote_root(remote_root)
    local_dir.mkdir(parents=True, exist_ok=True)
    saved_files: List[Path] = []

    if log_cb:
        log_cb(f"[吸い出し] {port} ({baud} bps) の '{root}' -> {local_dir}\n")
    if progress_cb:
        progress_cb(0.0)

    with MicroPythonRepl(
        port=port,
        baud=baud,
        safe_mode=safe_mode,
        dtr_rts_mode=dtr_rts_mode,
        stop_mode=stop_mode,
        log_cb=log_cb,
    ) as repl:
        out = repl.exec_raw(_build_walk_code(root), timeout=25.0)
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
                log_cb(f"[情報] '{root}' 配下に吸い出し対象のファイルが見つかりませんでした。\n")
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
            data = _read_remote_file_bytes(repl, entry.path, known_size=entry.size)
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
    safe_mode: bool = True,
    dtr_rts_mode: str = "cdc",
    stop_mode: str = "auto",
    exclude_names: Optional[Iterable[str]] = None,
    log_cb: Optional[LogCallback] = None,
    progress_cb: Optional[ProgressCallback] = None,
    cancel_flag: Optional[Callable[[], bool]] = None,
) -> bool:
    """ローカルフォルダ内のプログラム・データ一式を指定デバイスフォルダへ書き込む."""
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

    with MicroPythonRepl(
        port=port,
        baud=baud,
        safe_mode=safe_mode,
        dtr_rts_mode=dtr_rts_mode,
        stop_mode=stop_mode,
        log_cb=log_cb,
    ) as repl:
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
