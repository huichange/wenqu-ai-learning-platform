import os
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing, contextmanager
from pathlib import Path


DEMO = Path(__file__).resolve().parent
READY = "[demo] 服务已启动:".encode("utf-8")
REJECTED = "对外监听或非演示实例必须配置合规的 SESSION_SECRET".encode("utf-8")


class StartupGuardTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / "demo.sqlite3"
        self.log = self.root / "startup.log"
        self.env = {
            k: v for k, v in os.environ.items()
            if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL"}
        }
        self.env.update(
            DEMO_DB=str(self.db),
            HOME=str(self.root),
            USERPROFILE=str(self.root),
            TMPDIR=str(self.root),
            TEMP=str(self.root),
            TMP=str(self.root),
            PYTHONIOENCODING="utf-8",
        )

        with self.start(49181, {}) as proc:
            self.wait_ready(proc)

        # mode=rw 禁止 SQLite 悄悄新建空库，确保检查的就是服务初始化的库。
        with closing(self.connect("rw")) as db, db:
            self.assertIsNotNone(db.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type='table' AND name='reading_rules'"
            ).fetchone())
            self.marker = secrets.token_hex(16)
            db.execute("CREATE TABLE startup_guard_sentinel(value TEXT NOT NULL)")
            db.execute("INSERT INTO startup_guard_sentinel VALUES (?)", (self.marker,))

    def connect(self, mode):
        return sqlite3.connect(
            f"{self.db.as_uri()}?mode={mode}", uri=True, timeout=0.5
        )

    @contextmanager
    def start(self, port, env, *args):
        with self.log.open("wb") as out:
            proc = subprocess.Popen(
                [sys.executable, "-u", "server.py", "--port", str(port), *args],
                cwd=DEMO,
                env={**self.env, **env},
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
            )
            try:
                yield proc
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=1)

    def wait_ready(self, proc):
        deadline = time.monotonic() + 5
        with self.log.open("rb") as stream:
            seen = b""
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    self.fail(f"服务在就绪前退出，退出码 {proc.returncode}")
                seen += stream.read(65536)
                if READY in seen:
                    return
                seen = seen[-(len(READY) - 1):]
                time.sleep(0.025)
        self.fail("服务在 5 秒内未报告就绪")

    def assert_preserved(self):
        with closing(self.connect("ro")) as db:
            rows = db.execute("SELECT value FROM startup_guard_sentinel").fetchall()
        self.assertEqual(rows, [(self.marker,)])

    def assert_rejected(self, port, env, *args):
        with self.start(port, env, *args) as proc:
            try:
                code = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.fail("缺少 SESSION_SECRET 的服务在 5 秒内未退出")
            self.assertEqual(code, 1)
            lines = self.log.read_bytes().splitlines()
            self.assertTrue(lines and lines[-1].startswith(REJECTED),
                            "服务未以预期的密钥配置错误退出")
        self.assert_preserved()

    def test_external_env_without_secret(self):
        self.assert_rejected(49182, {"HOST": "0.0.0.0"})

    def test_external_cli_without_secret(self):
        self.assert_rejected(49183, {}, "--host", "0.0.0.0")

    def test_external_restarts_preserve_database(self):
        secret = secrets.token_hex(32)
        for port, env, args in (
            (49184, {"HOST": "0.0.0.0"}, ()),
            (49185, {}, ("--host", "0.0.0.0")),
        ):
            with self.subTest(port=port):
                with self.start(port, {**env, "SESSION_SECRET": secret}, *args) as proc:
                    self.wait_ready(proc)
                self.assert_preserved()


    def test_external_env_with_loopback_cli_preserves_database(self):
        port = 49186
        env = {"HOST": "0.0.0.0", "SESSION_SECRET": secrets.token_hex(32)}
        with self.start(port, env, "--host", "127.0.0.1") as proc:
            self.wait_ready(proc)
            self.assertIsNone(proc.poll(), "服务就绪后意外退出")
            self.assert_preserved()


if __name__ == "__main__":
    unittest.main()
