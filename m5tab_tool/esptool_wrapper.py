"""COMポート検出および esptool ラッパー（ESP32系全般 / M5Stack Tab5 対応）."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional, Tuple

try:
    from serial.tools import list_ports
except ImportError:
    list_ports = None  # type: ignore

LogCallback = Callable[[str], None]
ProgressCallback = Callable[[Optional[float]], None]

# デフォルト設定（ESP32系全般に自動対応）
DEFAULT_CHIP = "auto"
DEFAULT_BAUD = 460800
DEFAULT_FLASH_SIZE_HEX = "0x1000000"  # 16 MB
DEFAULT_FLASH_SIZE_BYTES = 16 * 1024 * 1024

SUPPORTED_CHIPS = [
    "auto",
    "esp32p4",
    "esp32",
    "esp32s3",
    "esp32s2",
    "esp32c3",
    "esp32c6",
    "esp32h2",
]

# フラッシュ吸い出しプリセット
FLASH_PRESETS = {
    "full_16mb": ("0x0", "0x1000000", "フルフラッシュ 16MB (M5Stack Tab5 / 16MB ESP32等)"),
    "full_8mb": ("0x0", "0x800000", "フルフラッシュ 8MB (ESP32-S3 8MB等)"),
    "full_4mb": ("0x0", "0x400000", "フルフラッシュ 4MB (標準 ESP32 / C3 / C6等)"),
    "bootloader_p4": ("0x2000", "0x6000", "Bootloader ESP32-P4 (0x2000, 24KB)"),
    "bootloader_esp32": ("0x1000", "0x7000", "Bootloader ESP32 (0x1000, 28KB)"),
    "partition": ("0x8000", "0x1000", "Partition Table (0x8000, 4KB)"),
    "nvs": ("0x9000", "0x6000", "NVS設定領域 (0x9000, 24KB)"),
    "app": ("0x10000", "0x400000", "メインアプリ領域例 (0x10000, 4MB)"),
}


@dataclass
class PortInfo:
    device: str
    description: str
    hwid: str

    @property
    def label(self) -> str:
        if self.description and self.description != "n/a":
            return f"{self.device} - {self.description}"
        return self.device


def list_serial_ports() -> List[PortInfo]:
    """利用可能なCOM/シリアルポート一覧を返す."""
    if list_ports is None:
        return []
    ports: List[PortInfo] = []
    for p in list_ports.comports():
        ports.append(
            PortInfo(
                device=p.device,
                description=p.description or "",
                hwid=p.hwid or "",
            )
        )

    def sort_key(item: PortInfo) -> Tuple[int, str]:
        desc = (item.description + " " + item.hwid).lower()
        priority = (
            0
            if any(
                k in desc
                for k in (
                    "esp",
                    "jtag",
                    "cp210",
                    "ch340",
                    "ch9102",
                    "usb serial",
                    "303a",
                    "pico",
                    "micropython",
                    "2e8a",
                )
            )
            else 1
        )
        return (priority, item.device)

    ports.sort(key=sort_key)
    return ports


def _esptool_prefix(python_exe: Optional[str] = None) -> List[str]:
    """Python直接実行とPyInstaller(.exe)実行の双方に対応するesptool起動プレフィックスを返す."""
    if python_exe is None and getattr(sys, "frozen", False):
        return [sys.executable, "--_run-esptool"]
    exe = python_exe or sys.executable
    return [exe, "-m", "esptool"]


def detect_esptool_major_version(python_exe: Optional[str] = None) -> int:
    """インストールされている esptool のメジャーバージョンを返す（取得失敗時は 4）."""
    try:
        import esptool  # type: ignore

        ver = getattr(esptool, "__version__", "")
        m = re.match(r"(\d+)\.", str(ver))
        if m:
            return int(m.group(1))
    except Exception:
        pass

    try:
        res = subprocess.run(
            _esptool_prefix(python_exe) + ["version"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        output = (res.stdout or "") + "\n" + (res.stderr or "")
        m = re.search(r"esptool(?:\.py)?\s+v?(\d+)\.", output, re.IGNORECASE)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return 4


def _cmd_name(base_underscore: str, major_version: int) -> str:
    """esptool v5以降はハイフン形式、v4以前はアンダースコア形式を返す."""
    if major_version >= 5:
        return base_underscore.replace("_", "-")
    return base_underscore


def build_base_command(
    port: str,
    chip: str = DEFAULT_CHIP,
    baud: int = DEFAULT_BAUD,
    python_exe: Optional[str] = None,
) -> List[str]:
    cmd = _esptool_prefix(python_exe)
    if chip and chip != "auto":
        cmd += ["--chip", chip]
    cmd += ["--port", port, "--baud", str(baud)]
    return cmd


def compute_sha256(file_path: Path) -> str:
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def compress_gzip(src_path: Path, dst_path: Path) -> Path:
    with open(src_path, "rb") as f_in, gzip.open(dst_path, "wb", compresslevel=6) as f_out:
        shutil.copyfileobj(f_in, f_out, length=1024 * 1024)
    return dst_path


def decompress_gzip(src_path: Path, dst_path: Path) -> Path:
    with gzip.open(src_path, "rb") as f_in, open(dst_path, "wb") as f_out:
        shutil.copyfileobj(f_in, f_out, length=1024 * 1024)
    return dst_path


def _run_streaming(
    cmd: List[str],
    log_cb: Optional[LogCallback] = None,
    progress_cb: Optional[ProgressCallback] = None,
    cancel_flag: Optional[Callable[[], bool]] = None,
) -> Tuple[int, str]:
    """サブプロセスを実行し、出力をリアルタイムにコールバックへ流す."""
    if log_cb:
        log_cb(f"$ {' '.join(cmd)}\n")

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        universal_newlines=True,
        creationflags=creationflags,
    )

    lines: List[str] = []
    pct_pattern = re.compile(r"\((\d{1,3})\s*%\)")

    assert proc.stdout is not None
    for raw_line in proc.stdout:
        if cancel_flag and cancel_flag():
            proc.terminate()
            if log_cb:
                log_cb("\n[中断] ユーザーにより処理がキャンセルされました。\n")
            return -1, "".join(lines)
        lines.append(raw_line)
        if log_cb:
            log_cb(raw_line)
        if progress_cb:
            m = pct_pattern.search(raw_line)
            if m:
                progress_cb(min(100.0, float(m.group(1))))

    rc = proc.wait()
    if progress_cb and rc == 0:
        progress_cb(100.0)
    return rc, "".join(lines)


def check_connection(
    port: str,
    chip: str = DEFAULT_CHIP,
    baud: int = DEFAULT_BAUD,
    log_cb: Optional[LogCallback] = None,
) -> Tuple[bool, str]:
    """flash_id を実行して ESP32 系デバイスとのCOM接続を確認する."""
    major = detect_esptool_major_version()
    cmd = build_base_command(port=port, chip=chip, baud=baud)
    cmd.append(_cmd_name("flash_id", major))
    rc, out = _run_streaming(cmd, log_cb=log_cb)
    return rc == 0, out


def dump_flash(
    port: str,
    output_dir: Path,
    filename: Optional[str] = None,
    address: str = "0x0",
    size: str = DEFAULT_FLASH_SIZE_HEX,
    chip: str = DEFAULT_CHIP,
    baud: int = DEFAULT_BAUD,
    compress: bool = False,
    memo: str = "",
    log_cb: Optional[LogCallback] = None,
    progress_cb: Optional[ProgressCallback] = None,
    cancel_flag: Optional[Callable[[], bool]] = None,
) -> Tuple[bool, Optional[Path], Optional[Path]]:
    """ESP32系デバイスからフラッシュデータを吸い出し、メタデータJSONとともに保存する."""
    output_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if not filename:
        base_name = f"esp_{chip}_{address}_{timestamp}.bin"
    else:
        base_name = filename if filename.endswith(".bin") else f"{filename}.bin"

    raw_bin_path = output_dir / base_name
    major = detect_esptool_major_version()
    cmd = build_base_command(port=port, chip=chip, baud=baud)
    cmd += [_cmd_name("read_flash", major), address, size, str(raw_bin_path)]

    if progress_cb:
        progress_cb(0.0)
    rc, _ = _run_streaming(cmd, log_cb=log_cb, progress_cb=progress_cb, cancel_flag=cancel_flag)
    if rc != 0 or not raw_bin_path.exists():
        return False, None, None

    raw_sha256 = compute_sha256(raw_bin_path)
    raw_size = raw_bin_path.stat().st_size
    final_path = raw_bin_path

    if compress:
        gz_path = raw_bin_path.with_suffix(raw_bin_path.suffix + ".gz")
        if log_cb:
            log_cb(f"\n[圧縮] gzip圧縮中: {gz_path.name} ...\n")
        compress_gzip(raw_bin_path, gz_path)
        raw_bin_path.unlink()
        final_path = gz_path
        if log_cb:
            ratio = (final_path.stat().st_size / raw_size * 100.0) if raw_size else 0.0
            log_cb(f"[圧縮完了] {final_path.stat().st_size:,} bytes ({ratio:.1f}%)\n")

    meta = {
        "chip": chip,
        "port": port,
        "baud": baud,
        "address": address,
        "requested_size": size,
        "raw_size_bytes": raw_size,
        "raw_sha256": raw_sha256,
        "compressed": compress,
        "file_name": final_path.name,
        "file_size_bytes": final_path.stat().st_size,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "memo": memo,
    }
    meta_path = final_path.with_name(final_path.name + ".meta.json")
    meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    if log_cb:
        log_cb(f"\n[完了] 保存先: {final_path}\n[メタデータ] {meta_path}\n")
    return True, final_path, meta_path


def flash_firmware(
    port: str,
    file_entries: List[Tuple[str, Path]],
    chip: str = DEFAULT_CHIP,
    baud: int = DEFAULT_BAUD,
    erase_first: bool = False,
    flash_mode: str = "keep",
    flash_freq: str = "keep",
    flash_size: str = "detect",
    log_cb: Optional[LogCallback] = None,
    progress_cb: Optional[ProgressCallback] = None,
    cancel_flag: Optional[Callable[[], bool]] = None,
) -> bool:
    """指定された (offset, file_path) のリストを ESP32 系デバイスへ焼き込む."""
    if not file_entries:
        if log_cb:
            log_cb("[エラー] 書き込むファイルが指定されていません。\n")
        return False

    major = detect_esptool_major_version()
    temp_dir: Optional[str] = None
    try:
        resolved_entries: List[Tuple[str, Path]] = []
        for offset, path in file_entries:
            if not path.exists():
                if log_cb:
                    log_cb(f"[エラー] ファイルが見つかりません: {path}\n")
                return False
            if path.suffix.lower() == ".gz":
                if temp_dir is None:
                    temp_dir = tempfile.mkdtemp(prefix="esp_mpy_flash_")
                extracted = Path(temp_dir) / path.stem
                if log_cb:
                    log_cb(f"[展開] gzip展開中: {path.name} -> {extracted.name}\n")
                decompress_gzip(path, extracted)
                resolved_entries.append((offset, extracted))
            else:
                resolved_entries.append((offset, path))

        if erase_first:
            if log_cb:
                log_cb("\n[消去] フラッシュ全消去を実行中...\n")
            erase_cmd = build_base_command(port=port, chip=chip, baud=baud)
            erase_cmd.append(_cmd_name("erase_flash", major))
            rc, _ = _run_streaming(erase_cmd, log_cb=log_cb, cancel_flag=cancel_flag)
            if rc != 0:
                if log_cb:
                    log_cb("[エラー] フラッシュ消去に失敗しました。\n")
                return False

        cmd = build_base_command(port=port, chip=chip, baud=baud)
        cmd += [
            _cmd_name("write_flash", major),
            "--flash_mode" if major < 5 else "--flash-mode",
            flash_mode,
            "--flash_freq" if major < 5 else "--flash-freq",
            flash_freq,
            "--flash_size" if major < 5 else "--flash-size",
            flash_size,
        ]
        for offset, path in resolved_entries:
            cmd += [offset, str(path)]

        if progress_cb:
            progress_cb(0.0)
        rc, _ = _run_streaming(cmd, log_cb=log_cb, progress_cb=progress_cb, cancel_flag=cancel_flag)
        if rc == 0:
            if log_cb:
                log_cb("\n[完了] データの焼き込みが正常に終了しました。\n")
            return True
        if log_cb:
            log_cb("\n[エラー] データの焼き込みに失敗しました。\n")
        return False
    finally:
        if temp_dir and os.path.isdir(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)
