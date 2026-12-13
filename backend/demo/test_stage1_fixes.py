# -*- coding: utf-8 -*-
"""GPT 阶段1 修复回归：旧库迁移保数、迁移失败中止、新库路径不受影响。"""
import contextlib
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server  # noqa: E402


class InitDbSafety(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = os.path.join(self.tmp.name, "migration.db")
        self._env = {k: os.environ.get(k) for k in
                     ("DEMO_DB", "PORT", "TRIAL_PERSIST", "DEMO_SEED")}
        self._db_path = server.DB_PATH
        self._conn = server.CONN
        server.CONN = None
        os.environ.update({"DEMO_DB": self.db, "TRIAL_PERSIST": "1", "DEMO_SEED": "0"})
        os.environ.pop("PORT", None)
        server.DB_PATH = self.db

    def tearDown(self):
        if server.CONN is not None:
            with contextlib.suppress(Exception):
                server.CONN.close()
        server.CONN = self._conn   # 恢复进入本测试前的连接，避免跨测试污染
        server.DB_PATH = self._db_path
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _legacy_db(self):
        conn = sqlite3.connect(self.db)
        conn.executescript(server.DDL)
        conn.execute(
            "INSERT INTO org(tenant_id,name,brand_json) VALUES(?,?,?)",
            ("t-legacy", "旧库机构", "{}"))
        conn.execute(
            "INSERT INTO app_user(id,tenant_id,username,password_hash,display_name,role) "
            "VALUES(?,?,?,?,?,?)",
            ("u-legacy", "t-legacy", "legacy", "hash", "旧库用户", "student"))
        conn.commit()
        conn.close()

    def _sentinel_exists(self):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(
                "SELECT 1 FROM app_user WHERE id='u-legacy'").fetchone() is not None
        finally:
            conn.close()

    def _has_backup(self):
        return bool(list(pathlib.Path(self.tmp.name).glob("*.migration-backup-*")))

    def _first_backup(self):
        files = list(pathlib.Path(self.tmp.name).glob("*.migration-backup-*"))
        return min(files, key=lambda p: p.stat().st_mtime_ns) if files else None

    def _backup_has_sentinel(self):
        backup = self._first_backup()
        if backup is None:
            return False
        conn = sqlite3.connect(str(backup))
        try:
            return conn.execute(
                "SELECT 1 FROM app_user WHERE id='u-legacy'").fetchone() is not None
        except sqlite3.Error:
            return False
        finally:
            conn.close()

    def test_new_db_still_initializes(self):
        server.init_db()
        self.assertTrue(os.path.exists(self.db))
        self.assertIsNotNone(server.CONN)
        self.assertFalse(self._has_backup())

    def test_persistent_db_is_backed_up_and_preserved(self):
        self._legacy_db()
        server.init_db()
        self.assertTrue(self._sentinel_exists())
        self.assertTrue(self._has_backup())
        self.assertTrue(self._backup_has_sentinel())

    def test_missing_core_table_aborts_without_rebuild(self):
        self._legacy_db()
        conn = sqlite3.connect(self.db)
        conn.execute("DROP TABLE material")
        conn.commit()
        conn.close()
        with self.assertRaises(RuntimeError) as caught:
            server.init_db()
        self.assertIn("旧库缺少核心表", str(caught.exception))
        self.assertTrue(self._sentinel_exists())
        self.assertTrue(self._has_backup())
        self.assertTrue(self._backup_has_sentinel())
        conn = sqlite3.connect(self.db)
        try:
            names = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            self.assertNotIn("material", names)   # 未走 DROP+重建出口
        finally:
            conn.close()

    def test_migration_error_aborts_and_keeps_data(self):
        self._legacy_db()
        with mock.patch.object(server, "repair_demo_seed_passwords",
                               side_effect=sqlite3.OperationalError("injected")):
            with self.assertRaises(RuntimeError) as caught:
                server.init_db()
        self.assertIn("旧库升级失败", str(caught.exception))
        self.assertTrue(self._sentinel_exists())
        self.assertTrue(self._has_backup())
        self.assertTrue(self._backup_has_sentinel())
        self.assertIsNone(server.CONN)

    def test_two_processes_share_one_initializer(self):
        """GPT 复核 A：同一路径双进程首启，文件锁串行化，旧库数据不得被重建。"""
        self._legacy_db()
        base = os.path.dirname(os.path.abspath(__file__))
        ready = [os.path.join(self.tmp.name, "ready-1"), os.path.join(self.tmp.name, "ready-2")]
        child = '''
import os,sys,time,pathlib
sys.path.insert(0, %r)
import server
for p in (%r,%r):
    while not pathlib.Path(p).exists():
        time.sleep(0.02)
server.init_db()
print('CHILD_OK', flush=True)
''' % (base, ready[0], ready[1])
        env = dict(os.environ, DEMO_DB=self.db, TRIAL_PERSIST="1", DEMO_SEED="0",
                   PYTHONIOENCODING="utf-8")
        procs = [subprocess.Popen([sys.executable, "-u", "-c", child], cwd=base, env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, encoding="utf-8") for _ in range(2)]
        try:
            for path in ready:
                pathlib.Path(path).write_text("1", encoding="ascii")
            for proc in procs:
                out, _ = proc.communicate(timeout=90)
                self.assertEqual(proc.returncode, 0, out)
                self.assertIn("CHILD_OK", out)
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=10)
        self.assertTrue(self._sentinel_exists())
        # 锁文件按设计保留，但句柄锁已释放：第三个进程仍能立即进入初始化。
        server.init_db()
        self.assertTrue(self._sentinel_exists())

    def test_two_children_cold_start_are_mutually_exclusive(self):
        """GPT 复核 A：数据库不存在时两个真实子进程同步首启，慢初始化不得重叠。"""
        base = os.path.dirname(os.path.abspath(__file__))
        self.assertFalse(os.path.exists(self.db))
        ready = os.path.join(self.tmp.name, "cold-ready")
        enter_dir = os.path.join(self.tmp.name, "enter")
        exit_dir = os.path.join(self.tmp.name, "exit")
        os.mkdir(enter_dir)
        os.mkdir(exit_dir)
        child = '''
import os,sys,time,pathlib
sys.path.insert(0, %r)
import server
while not pathlib.Path(%r).exists():
    time.sleep(0.02)
real = server._init_db_impl
def slow():
    pathlib.Path(%r, str(os.getpid())).write_text(str(time.time()), encoding="ascii")
    time.sleep(1.5)
    real()
    pathlib.Path(%r, str(os.getpid())).write_text(str(time.time()), encoding="ascii")
server._init_db_impl = slow
server.init_db()
print('COLD_OK', flush=True)
''' % (base, ready, enter_dir, exit_dir)
        env = dict(os.environ, DEMO_DB=self.db, TRIAL_PERSIST="1", DEMO_SEED="0",
                   PYTHONIOENCODING="utf-8")
        procs = [subprocess.Popen([sys.executable, "-u", "-c", child], cwd=base, env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, encoding="utf-8") for _ in range(2)]
        try:
            pathlib.Path(ready).write_text("1", encoding="ascii")
            for proc in procs:
                out, _ = proc.communicate(timeout=90)
                self.assertEqual(proc.returncode, 0, out)
                self.assertIn("COLD_OK", out)
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=10)
        enters = sorted(float(p.read_text(encoding="ascii"))
                        for p in pathlib.Path(enter_dir).iterdir())
        exits = sorted(float(p.read_text(encoding="ascii"))
                       for p in pathlib.Path(exit_dir).iterdir())
        self.assertEqual(len(enters), 2)
        self.assertEqual(len(exits), 2)
        # 第二个进程必须在第一个进程完全退出临界区后才进入。
        self.assertGreaterEqual(enters[1], exits[0])
        # 两个进程退出后，持锁者释放句柄，第三个进程可立即恢复初始化。
        server.init_db()
        self.assertIsNotNone(server.CONN)

    def test_demo_mode_zero_keeps_existing_business_data(self):
        """GPT 复核 A：DEMO_MODE=0 未设 PORT 时也不能删库重建。"""
        base = os.path.dirname(os.path.abspath(__file__))
        child = '''
import os, sqlite3, sys
os.environ.update({"DEMO_MODE": "0", "SESSION_SECRET": "x" * 48,
                   "DEMO_DB": %r, "DEMO_SEED": "0"})
os.environ.pop("PORT", None)
os.environ.pop("TRIAL_PERSIST", None)
sys.path.insert(0, %r)
import server
c = sqlite3.connect(server.DB_PATH)
c.executescript(server.DDL)
c.execute("INSERT INTO org(tenant_id,name,brand_json) VALUES(?,?,?)",
          ("t-formal", "正式库机构", "{}"))
c.execute("INSERT INTO app_user(id,tenant_id,username,password_hash,display_name,role) "
          "VALUES(?,?,?,?,?,?)",
          ("u-formal", "t-formal", "formal", "hash", "正式库用户", "student"))
c.commit(); c.close()
server.init_db()
server.init_db()
row = server.CONN.execute(
    "SELECT display_name FROM app_user WHERE id='u-formal'").fetchone()
print('FORMAL_SENTINEL=' + str(row is not None and row[0] == "正式库用户"), flush=True)
''' % (self.db, base)
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        for key in ("PORT", "TRIAL_PERSIST", "DEMO_MODE", "SESSION_SECRET"):
            env.pop(key, None)
        proc = subprocess.run([sys.executable, "-u", "-c", child], cwd=base, env=env,
                              capture_output=True, text=True, encoding="utf-8", timeout=90)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("FORMAL_SENTINEL=True", proc.stdout)
        self.assertNotIn("x" * 48, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
