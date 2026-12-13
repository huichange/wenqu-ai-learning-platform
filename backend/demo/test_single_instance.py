import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest


HERE = Path(__file__).resolve().parent
HOST = "127.0.0.1"

# 仅将真实锁函数抛出的 SystemExit 映射为 73。端口绑定或导入失败不会误判。
LOCK_PROBE = """
import server
acquire = server._acquire_instance_lock

def checked_acquire(path):
    try:
        return acquire(path)
    except SystemExit:
        raise SystemExit(73) from None

def unexpected_init():
    raise SystemExit(74)

server._acquire_instance_lock = checked_acquire
server.init_db = unexpected_init
server.main()
"""


class SingleInstanceTest(unittest.TestCase):
    def start_server(self, db, port, *, probe=False):
        entry = ["-c", LOCK_PROBE] if probe else ["server.py"]
        stderr_path = db.parent / f"stderr-{port}.log"
        with stderr_path.open("wb") as stderr:
            proc = subprocess.Popen(
                [sys.executable, *entry, "--host", HOST, "--port", str(port)],
                cwd=HERE,
                env={**os.environ, "DEMO_DB": str(db)},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
            )
        self.addCleanup(self.stop_server, proc)
        return proc, stderr_path

    @staticmethod
    def stop_server(proc):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)

    @staticmethod
    def healthy(proc, port, stderr_path):
        deadline = time.monotonic() + 20
        while proc.poll() is None and time.monotonic() < deadline:
            conn = http.client.HTTPConnection(HOST, port, timeout=0.4)
            try:
                conn.request("GET", "/api/health")
                response = conn.getresponse()
                if response.status == 200:
                    data = json.loads(response.read())
                    if isinstance(data, dict) and data.get("single_process_mode") is True:
                        return True
            except (OSError, http.client.HTTPException, ValueError):
                pass
            finally:
                conn.close()
            time.sleep(0.05)

        # 独立读句柄不影响子进程继续写入；只读取末尾，不输出日志内容。
        try:
            with stderr_path.open("rb") as stderr:
                size = stderr.seek(0, os.SEEK_END)
                stderr.seek(max(0, size - 4096))
                stderr.read(4096)
        except OSError:
            pass
        return False

    def test_single_process_per_database(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        first_db = Path(tmp.name) / "first.db"
        other_db = Path(tmp.name) / "other.db"

        # 三个端口同时预留，每个端口仅在对应子进程启动前释放。
        with socket.socket() as other_slot:
            other_slot.bind((HOST, 0))
            other_port = other_slot.getsockname()[1]
            with socket.socket() as denied_slot:
                denied_slot.bind((HOST, 0))
                denied_port = denied_slot.getsockname()[1]
                with socket.socket() as first_slot:
                    first_slot.bind((HOST, 0))
                    first_port = first_slot.getsockname()[1]
                    self.assertEqual(len({first_port, denied_port, other_port}), 3)

                first, first_stderr = self.start_server(first_db, first_port)
                self.assertTrue(self.healthy(first, first_port, first_stderr))

            denied, _ = self.start_server(first_db, denied_port, probe=True)
            self.assertEqual(denied.wait(timeout=5), 73)

        other, other_stderr = self.start_server(other_db, other_port)
        self.assertTrue(self.healthy(other, other_port, other_stderr))
        self.assertTrue(self.healthy(first, first_port, first_stderr))


if __name__ == "__main__":
    unittest.main()
