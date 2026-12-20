import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hub import cli, config


class CliPackagingTests(unittest.TestCase):
    def test_resolve_data_dir_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_root = base / "repo"
            fake_home = base / "home"
            fake_root.mkdir()
            fake_home.mkdir()

            # 1. Default without legacy DB -> ~/.harnest
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("HARNEST_DATA_DIR", None)
                self.assertEqual(config.resolve_data_dir(fake_root, fake_home), fake_home / ".harnest")

            # 2. Legacy repo-local data/harness.db exists -> keep using repo/data
            legacy_dir = fake_root / "data"
            legacy_dir.mkdir()
            (legacy_dir / "harness.db").write_bytes(b"")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("HARNEST_DATA_DIR", None)
                self.assertEqual(config.resolve_data_dir(fake_root, fake_home), legacy_dir)

            # 3. Explicit HARNEST_DATA_DIR env var always wins
            custom_dir = base / "custom_data"
            with mock.patch.dict(os.environ, {"HARNEST_DATA_DIR": str(custom_dir)}):
                self.assertEqual(config.resolve_data_dir(fake_root, fake_home), custom_dir.resolve())

    def test_pick_port_skips_occupied_port(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
            occupied.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            occupied.bind(("127.0.0.1", 0))
            occupied.listen(1)
            busy_port = occupied.getsockname()[1]

            chosen = cli.pick_port("127.0.0.1", busy_port, strict=False, span=10)
            self.assertNotEqual(chosen, busy_port)
            self.assertGreater(chosen, busy_port)

            with self.assertRaises(OSError):
                cli.pick_port("127.0.0.1", busy_port, strict=True)

    def test_doctor_command_runs_cleanly(self) -> None:
        rc = cli.main(["doctor"])
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
