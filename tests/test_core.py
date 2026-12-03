"""コアロジック（esptoolラッパー・圧縮/展開・Gitラッパー）のユニットテスト."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from m5tab_tool import esptool_wrapper as ew
from m5tab_tool import git_manager as gm


class TestEsptoolWrapper(unittest.TestCase):
    def test_cmd_name_version_switch(self) -> None:
        self.assertEqual(ew._cmd_name("read_flash", 4), "read_flash")
        self.assertEqual(ew._cmd_name("write_flash", 4), "write_flash")
        self.assertEqual(ew._cmd_name("read_flash", 5), "read-flash")
        self.assertEqual(ew._cmd_name("write_flash", 5), "write-flash")
        self.assertEqual(ew._cmd_name("erase_flash", 5), "erase-flash")

    def test_build_base_command_defaults(self) -> None:
        cmd = ew.build_base_command(port="COM5", python_exe="python")
        self.assertEqual(
            cmd,
            ["python", "-m", "esptool", "--chip", "esp32p4", "--port", "COM5", "--baud", "921600"],
        )

    def test_build_base_command_auto_chip(self) -> None:
        cmd = ew.build_base_command(port="COM3", chip="auto", baud=460800, python_exe="python")
        self.assertEqual(
            cmd,
            ["python", "-m", "esptool", "--port", "COM3", "--baud", "460800"],
        )

    def test_gzip_roundtrip_and_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            src = p / "sample.bin"
            gz = p / "sample.bin.gz"
            dst = p / "restored.bin"
            data = b"\xAA\x55" * 1024 + b"M5StackTab5" * 128
            src.write_bytes(data)

            ew.compress_gzip(src, gz)
            self.assertTrue(gz.exists())
            ew.decompress_gzip(gz, dst)
            self.assertEqual(ew.compute_sha256(src), ew.compute_sha256(dst))

    def test_dump_flash_mocked_with_compress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "backups"

            def fake_run(cmd, log_cb=None, progress_cb=None, cancel_flag=None):
                target = Path(cmd[-1])
                target.write_bytes(b"\x00\xFF" * 512)
                return 0, "Hard resetting via RTS pin...\n"

            with mock.patch.object(ew, "_run_streaming", side_effect=fake_run), mock.patch.object(
                ew, "detect_esptool_major_version", return_value=4
            ):
                ok, saved, meta = ew.dump_flash(
                    port="COM5",
                    output_dir=out_dir,
                    filename="test_backup",
                    compress=True,
                    memo="unit test",
                )
            self.assertTrue(ok)
            self.assertIsNotNone(saved)
            self.assertIsNotNone(meta)
            assert saved is not None and meta is not None
            self.assertTrue(saved.name.endswith(".bin.gz"))
            meta_data = json.loads(meta.read_text(encoding="utf-8"))
            self.assertEqual(meta_data["chip"], "esp32p4")
            self.assertEqual(meta_data["memo"], "unit test")
            self.assertTrue(meta_data["compressed"])

    def test_flash_firmware_auto_decompress_gz(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            raw = p / "fw.bin"
            gz = p / "fw.bin.gz"
            raw.write_bytes(b"\xE9\x02\x00\x00" * 64)
            ew.compress_gzip(raw, gz)

            captured = {}

            def fake_run(cmd, log_cb=None, progress_cb=None, cancel_flag=None):
                captured["cmd"] = cmd
                captured["exists_during_run"] = Path(cmd[-1]).exists()
                return 0, "Hash of data verified.\n"

            with mock.patch.object(ew, "_run_streaming", side_effect=fake_run), mock.patch.object(
                ew, "detect_esptool_major_version", return_value=5
            ):
                ok = ew.flash_firmware(port="COM5", file_entries=[("0x0", gz)])

            self.assertTrue(ok)
            self.assertTrue(captured["exists_during_run"])
            self.assertIn("write-flash", captured["cmd"])
            self.assertTrue(captured["cmd"][-1].endswith("fw.bin"))


class TestGitManager(unittest.TestCase):
    def test_init_and_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "repo"
            ok, _ = gm.init_repo(repo_dir)
            self.assertTrue(ok)
            self.assertTrue(gm.is_git_repo(repo_dir))
            ok_st, _ = gm.get_status(repo_dir)
            self.assertTrue(ok_st)

    def test_set_remote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "repo"
            gm.init_repo(repo_dir)
            ok1, _ = gm.set_remote(repo_dir, "https://github.com/example/test1.git")
            self.assertTrue(ok1)
            ok2, _ = gm.set_remote(repo_dir, "https://github.com/example/test2.git")
            self.assertTrue(ok2)
            res = subprocess.run(
                ["git", "remote", "get-url", "origin"],
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.stdout.strip(), "https://github.com/example/test2.git")


if __name__ == "__main__":
    unittest.main()
