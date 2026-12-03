"""コアロジック（esptoolラッパー・MicroPythonフォルダ同期・Gitラッパー）のユニットテスト."""

from __future__ import annotations

import base64
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from m5tab_tool import esptool_wrapper as ew
from m5tab_tool import git_manager as gm
from m5tab_tool import micropython_sync as mpy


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
            ["python", "-m", "esptool", "--port", "COM5", "--baud", "460800"],
        )

    def test_build_base_command_specific_chip(self) -> None:
        cmd = ew.build_base_command(port="COM3", chip="esp32p4", baud=921600, python_exe="python")
        self.assertEqual(
            cmd,
            ["python", "-m", "esptool", "--chip", "esp32p4", "--port", "COM3", "--baud", "921600"],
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
                    chip="esp32p4",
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


class TestMicroPythonSync(unittest.TestCase):
    def test_normalize_remote_root(self) -> None:
        self.assertEqual(mpy.normalize_remote_root(""), "/")
        self.assertEqual(mpy.normalize_remote_root("/"), "/")
        self.assertEqual(mpy.normalize_remote_root("flash/"), "/flash")
        self.assertEqual(mpy.normalize_remote_root("/flash/apps/"), "/flash/apps")

    def test_collect_local_files_excludes_git(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "main.py").write_text("print('hi')\n", encoding="utf-8")
            (root / "lib").mkdir()
            (root / "lib" / "sensor.py").write_text("x = 1\n", encoding="utf-8")
            (root / ".git").mkdir()
            (root / ".git" / "config").write_text("secret\n", encoding="utf-8")
            (root / "__pycache__").mkdir()
            (root / "__pycache__" / "a.pyc").write_bytes(b"123")

            files = mpy.collect_local_files(root)
            rels = [f.relative_to(root).as_posix() for f in files]
            self.assertEqual(rels, ["lib/sensor.py", "main.py"])

    def test_pull_folder_mocked(self) -> None:
        fake_fs = {
            "/flash/main.py": b"print('hello M5Tab')\n",
            "/flash/apps/demo.py": b"def run():\n    pass\n",
        }
        walk_json = json.dumps(
            [
                ["/flash/apps", True, 0],
                ["/flash/apps/demo.py", False, len(fake_fs["/flash/apps/demo.py"])],
                ["/flash/main.py", False, len(fake_fs["/flash/main.py"])],
            ]
        )

        class FakeRepl:
            def __init__(self, *args, **kwargs):
                self.safe_mode = kwargs.get("safe_mode", True)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                pass

            def exec_raw(self, code: str, timeout: float = 20.0) -> str:
                if "os.listdir" in code:
                    return walk_json
                if "gc.collect()" in code:
                    return ""
                for path, content in fake_fs.items():
                    if repr(path) in code:
                        offset = 0
                        if "_f.seek(" in code:
                            offset = int(code.split("_f.seek(", 1)[1].split(")", 1)[0])
                        step = 2048
                        if "_f.read(" in code:
                            step = int(code.split("_f.read(", 1)[1].split(")", 1)[0])
                        chunk = content[offset : offset + step]
                        return (base64.b64encode(chunk).decode("ascii") + "\n") if chunk else "\n"
                return ""

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "pulled"
            with mock.patch.object(mpy, "MicroPythonRepl", FakeRepl):
                ok, saved = mpy.pull_folder(port="COM5", local_dir=out_dir, remote_root="/flash")

            self.assertTrue(ok)
            self.assertEqual(len(saved), 2)
            self.assertEqual((out_dir / "main.py").read_bytes(), fake_fs["/flash/main.py"])
            self.assertEqual((out_dir / "apps" / "demo.py").read_bytes(), fake_fs["/flash/apps/demo.py"])

    def test_push_folder_mocked(self) -> None:
        written = {}

        class FakeRepl:
            def __init__(self, *args, **kwargs):
                self.reset_called = False
                self.safe_mode = kwargs.get('safe_mode', True)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                pass

            def exec_raw(self, code: str, timeout: float = 15.0) -> str:
                if "open(" in code and "'wb'" in code:
                    path = code.split("open(", 1)[1].split(",", 1)[0].strip().strip("'\"")
                    written[path] = bytearray()
                elif "a2b_base64(" in code:
                    path = code.split("open(", 1)[1].split(",", 1)[0].strip().strip("'\"")
                    b64 = code.split("a2b_base64(", 1)[1].split(")", 1)[0].strip().strip("'\"")
                    written[path].extend(base64.b64decode(b64))
                return ""

            def soft_reset(self) -> None:
                self.reset_called = True

        with tempfile.TemporaryDirectory() as tmp:
            src_dir = Path(tmp) / "src"
            (src_dir / "lib").mkdir(parents=True)
            (src_dir / "main.py").write_bytes(b"print('ok')\n")
            (src_dir / "lib" / "util.py").write_bytes(b"VAL = 42\n")

            with mock.patch.object(mpy, "MicroPythonRepl", FakeRepl):
                ok = mpy.push_folder(port="COM5", local_dir=src_dir, remote_root="/")

            self.assertTrue(ok)
            self.assertEqual(bytes(written["/main.py"]), b"print('ok')\n")
            self.assertEqual(bytes(written["/lib/util.py"]), b"VAL = 42\n")

    def test_stop_running_program_skips_ctrl_c_when_prompt_ready(self) -> None:
        class FakeSerial:
            def __init__(self) -> None:
                self.writes = []
                self._chunks = [b"\r\n>>> "]

            @property
            def in_waiting(self) -> int:
                return len(self._chunks[0]) if self._chunks else 0

            def read(self, n: int = 1) -> bytes:
                return self._chunks.pop(0) if self._chunks else b""

            def write(self, data: bytes) -> int:
                self.writes.append(data)
                return len(data)

            def flush(self) -> None:
                pass

            def reset_input_buffer(self) -> None:
                pass

        with mock.patch.object(mpy, "serial", object()):
            repl = mpy.MicroPythonRepl(port="COM5", stop_mode="auto")
            repl._ser = FakeSerial()
            stopped = repl.stop_running_program()
        self.assertTrue(stopped)
        self.assertFalse(any(b"\x03" in w for w in repl._ser.writes))

    def test_stop_running_program_sends_single_ctrl_c_when_busy(self) -> None:
        class FakeSerial:
            def __init__(self) -> None:
                self.writes = []
                self._sent_ctrl_c = False

            @property
            def in_waiting(self) -> int:
                return 4 if self._sent_ctrl_c else 0

            def read(self, n: int = 1) -> bytes:
                if self._sent_ctrl_c:
                    self._sent_ctrl_c = False
                    return b">>> "
                return b""

            def write(self, data: bytes) -> int:
                self.writes.append(data)
                if b"\x03" in data:
                    self._sent_ctrl_c = True
                return len(data)

            def flush(self) -> None:
                pass

            def reset_input_buffer(self) -> None:
                pass

        with mock.patch.object(mpy, "serial", object()):
            repl = mpy.MicroPythonRepl(port="COM5", stop_mode="auto")
            repl._ser = FakeSerial()
            with mock.patch.object(repl, "_wait_for_prompt", side_effect=[False, True]):
                stopped = repl.stop_running_program(max_attempts=2, interval=0.05)
        self.assertTrue(stopped)
        self.assertEqual(sum(w.count(b"\x03") for w in repl._ser.writes), 1)

    def test_exec_raw_single_packet_response(self) -> None:
        class FakeSerial:
            def __init__(self) -> None:
                self.writes = []
                # USB-Serial-JTAG のように OK + stdout + \x04 + \x04> が1パケットで届くケース
                self._rx = [b"OK[1, 2, 3]\r\n\x04\x04>"]

            @property
            def in_waiting(self) -> int:
                return len(self._rx[0]) if self._rx else 0

            def read(self, n: int = 1) -> bytes:
                return self._rx.pop(0) if self._rx else b""

            def write(self, data: bytes) -> int:
                self.writes.append(data)
                return len(data)

            def flush(self) -> None:
                pass

            def reset_input_buffer(self) -> None:
                pass

        with mock.patch.object(mpy, "serial", object()):
            repl = mpy.MicroPythonRepl(port="COM5", safe_mode=False)
            repl._ser = FakeSerial()
            out = repl.exec_raw("print([1, 2, 3])")
        self.assertEqual(out, "[1, 2, 3]\r\n")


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
