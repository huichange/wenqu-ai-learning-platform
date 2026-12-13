#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""演示后端口令迁移与 SESSION_SECRET 安全回归（仅标准库）。

v4.75（GPT 复核·认证）：
  - 子进程只输出「来源 / 指纹 / 是否为公开常量」，绝不打印密钥值；
  - 覆盖纯本地演示、仅设 PORT、持久化试用、正式配置、弱密钥五类配置；
  - 验证注册与登录两条真实写入路径都按规定轮数重哈希。
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import identity
import server


class PasswordHashTest(unittest.TestCase):
    def test_new_password_uses_random_salt_and_constant_time_verification(self):
        first = identity.hash_password("Study@2026")
        second = identity.hash_password("Study@2026")
        self.assertNotEqual(first, second, "同一口令的随机盐不得重复")
        parts = first.split("$")
        self.assertEqual(parts[0], "pbkdf2_sha256")
        self.assertGreaterEqual(int(parts[1]), identity.PBKDF2_ITER)
        self.assertGreaterEqual(int(parts[1]), 600_000)
        self.assertNotEqual(parts[2], second.split("$")[2])
        self.assertTrue(identity.verify_password("Study@2026", first))
        self.assertFalse(identity.verify_password("Study@2027", first))
        self.assertFalse(identity.verify_password("Study@2026", "malformed"))
        self.assertFalse(identity.verify_password("Study@2026", "pbkdf2_sha256$1$A$bad"))

    def test_low_iteration_pbkdf2_is_upgraded_on_next_login(self):
        weak = identity.hash_password("Study@2026", iters=1000)
        self.assertTrue(identity.needs_upgrade(weak))
        self.assertFalse(identity.needs_upgrade(identity.hash_password("Study@2026")))

    def test_legacy_hash_remains_deterministic_for_migration_only(self):
        legacy = server._pw("Legacy@2026")
        self.assertEqual(legacy, identity.legacy_hash("Legacy@2026"))
        self.assertEqual(legacy, server._pw("Legacy@2026"))
        self.assertNotIn("$", legacy)


class LegacyPasswordMigrationTest(unittest.TestCase):
    def setUp(self):
        self.old_conn = server.CONN
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
CREATE TABLE org (tenant_id TEXT PRIMARY KEY, name TEXT NOT NULL, brand_json TEXT NOT NULL);
CREATE TABLE app_user (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, username TEXT NOT NULL,
  password_hash TEXT NOT NULL, display_name TEXT NOT NULL, role TEXT NOT NULL,
  phone_masked TEXT, UNIQUE (tenant_id, username)
);
""")
        self.conn.execute("INSERT INTO org VALUES (?,?,?)",
                          ("t-legacy", "旧账号机构", "{}"))
        self.legacy = hashlib.sha256(b"demo::Legacy@2026").hexdigest()
        self.conn.execute("INSERT INTO app_user VALUES (?,?,?,?,?,?,?)",
                          ("u-legacy", "t-legacy", "legacy-user", self.legacy,
                           "旧账号", "self", None))
        self.conn.commit()
        server.CONN = self.conn

    def tearDown(self):
        self.conn.close()
        server.CONN = self.old_conn

    def test_low_iteration_pbkdf2_is_rewritten_on_successful_login_only(self):
        weak = identity.hash_password("Legacy@2026", iters=1000)
        self.conn.execute("UPDATE app_user SET password_hash=? WHERE id='u-legacy'", (weak,))
        self.conn.commit()
        with self.assertRaises(server.HttpError):
            server.api_login({"username": "legacy-user", "password": "Wrong@2026"}, None)
        unchanged = self.conn.execute(
            "SELECT password_hash FROM app_user WHERE id='u-legacy'").fetchone()[0]
        self.assertEqual(unchanged, weak)

        server.api_login({"username": "legacy-user", "password": "Legacy@2026"}, None)
        upgraded = self.conn.execute(
            "SELECT password_hash FROM app_user WHERE id='u-legacy'").fetchone()[0]
        self.assertNotEqual(upgraded, weak)
        self.assertGreaterEqual(int(upgraded.split("$")[1]), 600_000)

    def test_wrong_password_does_not_migrate_but_success_upgrades(self):
        with self.assertRaises(server.HttpError) as rejected:
            server.api_login({"username": "legacy-user", "password": "Wrong@2026"}, None)
        self.assertEqual(rejected.exception.status, 401)
        stored = self.conn.execute(
            "SELECT password_hash FROM app_user WHERE id='u-legacy'").fetchone()[0]
        self.assertEqual(stored, self.legacy)

        status, payload = server.api_login(
            {"username": "legacy-user", "password": "Legacy@2026"}, None)
        self.assertEqual(status, 200)
        self.assertTrue(server.verify_token(payload["token"]))
        upgraded = self.conn.execute(
            "SELECT password_hash FROM app_user WHERE id='u-legacy'").fetchone()[0]
        self.assertTrue(upgraded.startswith("pbkdf2_sha256$"))
        self.assertGreaterEqual(int(upgraded.split("$")[1]), 600_000)
        self.assertNotEqual(upgraded, self.legacy)
        self.assertTrue(identity.verify_password("Legacy@2026", upgraded))
        self.assertFalse(identity.verify_password("Wrong@2026", upgraded))


class RegistrationWritePathTest(unittest.TestCase):
    """验证「注册」这条真实写入路径也走新哈希，不是只测哈希函数本身。"""

    def setUp(self):
        self.old_conn = server.CONN
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(server.DDL)
        identity.ensure_tables(self.conn)
        self.conn.commit()
        server.CONN = self.conn

    def tearDown(self):
        self.conn.close()
        server.CONN = self.old_conn

    def test_registration_stores_strong_pbkdf2(self):
        status, payload = server.api_register({
            "username": "secureuser", "password": "Study@2026",
            "display_name": "安全账号", "tenant_id": "attacker-tenant", "role": "teacher"
        }, None)
        self.assertEqual(status, 200)
        row = self.conn.execute(
            "SELECT * FROM app_user WHERE username='secureuser'").fetchone()
        self.assertIsNotNone(row)
        self.assertTrue(row["password_hash"].startswith("pbkdf2_sha256$"))
        self.assertGreaterEqual(int(row["password_hash"].split("$")[1]), 600_000)
        self.assertNotEqual(row["tenant_id"], "attacker-tenant")
        self.assertTrue(identity.verify_password("Study@2026", row["password_hash"]))


class SessionSecretTest(unittest.TestCase):
    @staticmethod
    def _clean_env():
        env = os.environ.copy()
        for key in ("SESSION_SECRET", "PORT", "TRIAL_PERSIST", "DEMO_DB",
                    "DEMO_MODE", "DEMO_ENV", "APP_ENV", "ENVIRONMENT"):
            env.pop(key, None)
        return env

    @staticmethod
    def _run_import(env):
        """只输出来源、指纹与是否公开常量；绝不把密钥值写进 stdout/stderr。"""
        code = (
            "import hashlib,server; "
            "print('SOURCE='+server.SESSION_SECRET_SOURCE); "
            "print('FP='+hashlib.sha256(server.SESSION_SECRET.encode()).hexdigest()[:12]); "
            "print('PUBLIC='+str(server.SESSION_SECRET==server._DEMO_SECRET))"
        )
        return subprocess.run(
            [sys.executable, "-c", code], cwd=BASE_DIR, env=env,
            capture_output=True, text=True, timeout=30)

    @staticmethod
    def _out(result):
        return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)

    def test_local_demo_secret_is_public_constant_by_design(self):
        """纯本地演示态才允许公开常量；该态 token 可伪造，健康检查会标明来源。"""
        result = self._run_import(self._clean_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        out = self._out(result)
        self.assertEqual(out.get("SOURCE"), "demo-public-constant")
        self.assertEqual(out.get("PUBLIC"), "True")

    def test_port_without_secret_is_rejected(self):
        """仅设 PORT 即对外可访问，不能靠 DEMO_MODE 绕过强密钥门禁。"""
        env = self._clean_env()
        env["PORT"] = "8899"
        missing = self._run_import(env)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("必须配置", missing.stderr)
        self.assertIn("SESSION_SECRET", missing.stderr)
        # 子进程不得输出任何密钥值（这里用的是弱密钥，禁止原样回显）
        self.assertNotIn("short", missing.stderr)

        env["SESSION_SECRET"] = "short"
        weak = self._run_import(env)
        self.assertNotEqual(weak.returncode, 0)
        self.assertIn("必须配置", weak.stderr)

        # 公开演示值即使达到长度也不得当作部署密钥。
        env["SESSION_SECRET"] = server._DEMO_SECRET
        published = self._run_import(env)
        self.assertNotEqual(published.returncode, 0)
        self.assertIn("必须配置", published.stderr)
        self.assertNotIn(server._DEMO_SECRET, published.stderr)

    def test_demo_mode_zero_alone_is_rejected(self):
        env = self._clean_env()
        env["DEMO_MODE"] = "0"
        result = self._run_import(env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("必须配置", result.stderr)

    def test_trial_persist_uses_local_secret_not_public_constant(self):
        """持久化试用承载真实注册用户，必须用本地生成的强密钥且重启后稳定。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = os.path.join(tmp, "trial.db")
            env = self._clean_env()
            env.update({"TRIAL_PERSIST": "1", "DEMO_DB": db})
            first = self._run_import(env)
            self.assertEqual(first.returncode, 0, first.stderr)
            a = self._out(first)
            self.assertEqual(a.get("SOURCE"), "local-persisted")
            self.assertEqual(a.get("PUBLIC"), "False")

            second = self._run_import(env)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(self._out(second).get("FP"), a.get("FP"))

            other = self._clean_env()
            other.update({"TRIAL_PERSIST": "1", "DEMO_DB": os.path.join(tmp, "other.db")})
            c = self._out(self._run_import(other))
            self.assertNotEqual(c.get("FP"), a.get("FP"))
            self.assertTrue(os.path.exists(db + ".session_secret"))

    def test_concurrent_trial_starts_share_one_secret(self):
        """v4.76：同步双进程首次创建密钥文件，指纹必须一致且输出不含密钥值。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = os.path.join(tmp, "race.db")
            ready = os.path.join(tmp, "ready")
            code = (
                "import os,sys,pathlib,hashlib,time\n"
                "os.environ.update(TRIAL_PERSIST='1',DEMO_DB=%r)\n"
                "for k in ('SESSION_SECRET','PORT','DEMO_MODE'): os.environ.pop(k,None)\n"
                "sys.path.insert(0,%r)\n"
                "while not pathlib.Path(%r).exists(): time.sleep(0.01)\n"
                "import server\n"
                "print('FP='+hashlib.sha256(server.SESSION_SECRET.encode()).hexdigest()[:12],flush=True)\n"
            ) % (db, BASE_DIR, ready)
            env = self._clean_env()
            procs = [subprocess.Popen([sys.executable, "-u", "-c", code], cwd=BASE_DIR,
                                      env=env, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True, encoding="utf-8")
                     for _ in range(2)]
            try:
                with open(ready, "w", encoding="ascii") as fh:
                    fh.write("1")
                outputs = []
                for proc in procs:
                    out, err = proc.communicate(timeout=40)
                    self.assertEqual(proc.returncode, 0, out + err)
                    outputs.append(out + err)
            finally:
                for proc in procs:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=10)
            fps = [dict(line.split("=", 1) for line in o.splitlines()
                        if line.startswith("FP=")).get("FP") for o in outputs]
            self.assertEqual(fps[0], fps[1])
            self.assertTrue(fps[0])
            with open(db + ".session_secret", encoding="ascii") as fh:
                secret = fh.read().strip()
            # 只断言布尔，失败时不会把密钥原值带入断言消息。
            self.assertTrue(secret not in "".join(outputs))

    def test_secret_file_is_published_only_after_full_write(self):
        import hashlib
        from pathlib import Path
        from textwrap import dedent

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            final = root / "atomic.db.session_secret"
            env = self._clean_env()
            env.update(TRIAL_PERSIST="1")
            for key in ("SESSION_SECRET", "PORT", "DEMO_MODE"):
                env.pop(key, None)

            code = dedent("""\
                import errno
                import hashlib
                import os
                import sys
                import time
                from pathlib import Path

                root, role = Path(sys.argv[1]), sys.argv[2]
                # 隔离 import 的初始化副作用，不删除或预创建被测文件。
                os.environ["DEMO_DB"] = str(root / (role + "-bootstrap.db"))
                import server
                server.DB_PATH = str(root / "atomic.db")

                def fp(data):
                    return hashlib.sha256(data).hexdigest()

                if role == "writer":
                    def before_replace(tmp):
                        path = Path(tmp)
                        data = path.read_bytes()
                        if (path.parent != root or len(data) != 64 or
                                (os.name != "nt" and path.stat().st_mode & 0o077)):
                            raise RuntimeError(False)
                        (root / "staged.fp").write_text(fp(data), encoding="ascii")
                        (root / "staged").touch()
                        while not (root / "release").exists():
                            time.sleep(0.01)
                    server._SECRET_PUBLISH_HOOK = before_replace
                else:
                    if os.name == "nt":
                        import msvcrt as api
                        name, attempt = "locking", api.LK_NBLCK
                    else:
                        import fcntl as api
                        name, attempt = "flock", api.LOCK_EX | api.LOCK_NB

                    original = getattr(api, name)
                    def observe(fd, operation, *args):
                        try:
                            return original(fd, operation, *args)
                        except OSError as exc:
                            if operation == attempt and (
                                exc.errno in (errno.EACCES, errno.EAGAIN,
                                              errno.EWOULDBLOCK, errno.EDEADLK)
                                or getattr(exc, "winerror", None) == 33
                            ):
                                (root / "contended").touch()
                            raise
                    setattr(api, name, observe)

                result = server._session_secret_from_file()
                (root / (role + ".fp")).write_text(
                    fp(result.encode("ascii")), encoding="ascii")
            """)

            procs = []

            def start(role):
                proc = subprocess.Popen(
                    [sys.executable, "-c", code, tmp, role],
                    cwd=BASE_DIR, env=env,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                procs.append(proc)
                return proc

            def wait_for(marker, proc):
                deadline = time.monotonic() + 30
                while not marker.exists() and proc.poll() is None:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.01)
                self.assertTrue(marker.exists())

            try:
                writer = start("writer")
                wait_for(root / "staged", writer)
                reader = start("reader")
                wait_for(root / "contended", reader)

                self.assertTrue(writer.poll() is None and reader.poll() is None)
                self.assertTrue(not final.exists() and not (root / "reader.fp").exists())
                (root / "release").touch()

                for proc in procs:
                    try:
                        ok = proc.wait(timeout=40) == 0
                    except subprocess.TimeoutExpired:
                        ok = False
                    self.assertTrue(ok)
            finally:
                for proc in procs:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait()

            self.assertTrue(final.is_file())
            disk_fp = hashlib.sha256(final.read_bytes()).hexdigest().encode("ascii")
            for name in ("staged.fp", "writer.fp", "reader.fp"):
                result = root / name
                self.assertTrue(result.is_file() and result.read_bytes() == disk_fp)

    def test_failed_secret_write_leaves_no_partial_file(self):
        from pathlib import Path
        from textwrap import dedent

        code = dedent("""\
            import errno
            import os
            import sys
            from pathlib import Path
            from unittest.mock import patch

            root, mode = Path(sys.argv[1]), sys.argv[2]
            os.environ["DEMO_DB"] = str(root / "bootstrap.db")
            import server
            server.DB_PATH = str(root / "broken.db")

            if mode == "crash":
                def crash(tmp):
                    if Path(tmp).stat().st_size == 64:
                        os._exit(73)
                    os._exit(1)
                server._session_secret_from_file(publish_hook=crash)
                sys.exit(1)

            # 先创建锁文件，使注入的短写只作用于密钥临时文件。
            lock = server._acquire_init_lock(server.DB_PATH + ".session_secret")
            server._release_init_lock(*lock)

            original_write = os.write
            calls = 0
            def fail_write(fd, data):
                global calls
                calls += 1
                if calls == 1:
                    return original_write(fd, data[:1])
                raise OSError(errno.ENOSPC, "False")

            with patch.object(os, "write", fail_write):
                try:
                    server._session_secret_from_file()
                except OSError as exc:
                    sys.exit(0 if calls == 2 and exc.errno == errno.ENOSPC else 1)
            sys.exit(1)
        """)

        env = self._clean_env()
        env.update(TRIAL_PERSIST="1")
        for key in ("SESSION_SECRET", "PORT", "DEMO_MODE"):
            env.pop(key, None)

        for mode, expected in (("short-write", 0), ("crash", 73)):
            with tempfile.TemporaryDirectory() as tmp:
                try:
                    proc = subprocess.run(
                        [sys.executable, "-c", code, tmp, mode],
                        cwd=BASE_DIR, env=env, timeout=40,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                    ok = proc.returncode == expected
                except subprocess.TimeoutExpired:
                    ok = False
                self.assertTrue(ok)

                root = Path(tmp)
                self.assertTrue(not (root / "broken.db.session_secret").exists())
                if mode == "short-write":
                    self.assertTrue(not any(root.glob("broken.db.session_secret.tmp.*")))

def test_deployed_process_uses_environment_secret(self):
        import secrets

        if __package__:
            from . import server
        else:
            import server

        secret = secrets.token_urlsafe(48)
        env = self._clean_env()
        env.update({"PORT": "8899", "DEMO_MODE": "0", "SESSION_SECRET": secret})

        result = self._run_import(env)
        self.assertFalse(secret in result.stdout, "stdout 泄露了部署密钥")
        self.assertFalse(secret in result.stderr, "stderr 泄露了部署密钥")
        self.assertEqual(result.returncode, 0)
        out = self._out(result)
        self.assertEqual(out.get("SOURCE"), "env")
        self.assertEqual(out.get("PUBLIC"), "False")

        env["SESSION_SECRET"] = server._DEMO_SECRET
        rejected = self._run_import(env)
        self.assertNotEqual(rejected.returncode, 0, "部署模式必须拒绝公开演示值")
        self.assertFalse(server._DEMO_SECRET in rejected.stdout, "stdout 泄露了演示值")
        self.assertFalse(server._DEMO_SECRET in rejected.stderr, "stderr 泄露了演示值")
        self.assertFalse("SOURCE" in self._out(rejected), "被拒绝的进程不应报告初始化成功")


if __name__ == "__main__":
    unittest.main(verbosity=2)
