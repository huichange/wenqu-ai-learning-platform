# -*- coding: utf-8 -*-
"""LLM + 积分订阅的 HTTP 集成冒烟（自包含：自动起服，行为断言）。

运行： `python test_billing_api.py` 即可。setUpClass 自动以临时库 + LLM_MODE=mock
      拉起 server.py 子进程（随机空闲端口），tearDownClass 关闭并清理，无需手动起服、
      不污染 demo.db、不调真实 LLM。

断言只要求「usage 结构完整 + 计费落账」，不依赖具体模型回复内容。
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BASE = "http://127.0.0.1:8899"  # setUpClass 起服后按实际端口覆盖
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def req(method, path, token=None, body=None, timeout=60):
    url = BASE + path
    if token:
        url += ("&" if "?" in url else "?") + "_tk=" + urllib.parse.quote(token)
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers.update({"Authorization": "Bearer " + token, "X-Demo-Session": token,
                        "X-Token": token, "X-Session-Token": token})
    r = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with OPENER.open(r, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


class BillingApiTest(unittest.TestCase):
    _proc = None
    _tmpdb = None

    @classmethod
    def setUpClass(cls):
        global BASE
        # 随机空闲端口，避免与本地已起的 8899 冲突
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        BASE = "http://127.0.0.1:%d" % port
        # 临时库 + 离线 mock LLM：不污染 demo.db、不调真实 LLM
        cls._tmpdb = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
        env = dict(os.environ)
        env.update({
            "SESSION_SECRET": "test-only-secret-for-billing-api-0123456789abcdef",
            "DEMO_DB": cls._tmpdb,
            "DEMO_SEED": "1",
            "LLM_MODE": "mock",
        })
        cls._proc = subprocess.Popen(
            [sys.executable, os.path.join(BASE_DIR, "server.py"),
             "--port", str(port), "--host", "127.0.0.1"],
            cwd=BASE_DIR, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                st, obj = req("GET", "/api/health", timeout=3)
                if st == 200 and obj.get("ok"):
                    return
            except Exception:
                pass
            if cls._proc.poll() is not None:
                break
            time.sleep(0.2)
        cls._proc.terminate()
        try:
            cls._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            cls._proc.kill()
        raise RuntimeError("服务未就绪：自动启动 server.py 失败，请检查依赖/端口")

    @classmethod
    def tearDownClass(cls):
        if cls._proc:
            cls._proc.terminate()
            try:
                cls._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                cls._proc.kill()
        if cls._tmpdb:
            try:
                os.unlink(cls._tmpdb)
            except OSError:
                pass

    def test_01_health_exposes_desensitized_gateway(self):
        st, h = req("GET", "/api/health")
        self.assertEqual(st, 200)
        # 只锁行为不锁实现：版本号会随迭代变化，写死字面量每次升级都假红。
        self.assertIsInstance(h.get("build"), str)
        self.assertTrue(h["build"].startswith("v"), h["build"])
        llm = h.get("llm") or {}
        self.assertIn("mode", llm)
        self.assertIn("key_fp", llm)
        self.assertNotIn("api_key", llm)
        blob = json.dumps(h, ensure_ascii=False)
        self.assertNotIn("sk-", blob, "health 不得泄露任何密钥明文")

    def test_02_ai_health_no_auth_but_no_secret(self):
        st, h = req("GET", "/api/ai/health")
        self.assertEqual(st, 200)
        g = h.get("gateway") or {}
        self.assertIn("circuit", g)
        self.assertNotIn("sk-", json.dumps(h, ensure_ascii=False))

    def test_03_register_c_end_account(self):
        u = "billapi_%d" % int(time.time())
        st, r = req("POST", "/api/register", body={
            "username": u, "password": "Trial@2026x", "display_name": "计费验收"})
        self.assertEqual(st, 200, r)
        self.assertEqual((r.get("user") or {}).get("role"), "self")
        self.__class__.token = r["token"]
        self.__class__.username = u

    def test_04_quota_initial_state(self):
        st, r = req("GET", "/api/billing/quota", token=self.__class__.token)
        self.assertEqual(st, 200)
        q = r["quota"]
        self.assertEqual(q["channel"], "personal")
        self.assertEqual(q["plan"], "free")
        self.assertGreaterEqual(q["free_left"], 1)
        self.assertGreater(q["points_balance"], 0)

    def test_05_price_is_public_and_formula_clear(self):
        st, r = req("GET", "/api/billing/prices", token=self.__class__.token)
        self.assertEqual(st, 200)
        self.assertEqual(r["price"]["p_in"], 4)   # v4.72 会员积分制价目
        self.assertIn("points", r["formula"])

    def test_06_ai_chat_charges_by_real_usage(self):
        key = "api-idem-%d" % int(time.time())
        st, r = req("POST", "/api/ai/chat", token=self.__class__.token,
                    body={"prompt": "用一句话说明什么是机器学习", "client_request_id": key})
        self.assertEqual(st, 200, r)
        self.assertTrue(r.get("text"))
        u = r["usage"]
        self.assertEqual(u["total_tokens"], u["prompt_tokens"] + u["completion_tokens"])
        self.assertGreater(r["billing"]["points"], 0)
        self.__class__.idem = key
        self.__class__.points = r["billing"]["points"]

    def test_07_same_idempotency_key_not_charged_twice(self):
        st, r = req("POST", "/api/ai/chat", token=self.__class__.token,
                    body={"prompt": "用一句话说明什么是机器学习",
                          "client_request_id": self.__class__.idem})
        self.assertEqual(st, 200)
        self.assertTrue(r.get("replay"), r)
        st2, ul = req("GET", "/api/billing/usage", token=self.__class__.token)
        self.assertEqual(st2, 200)
        charges = [x for x in ul["items"] if x.get("event_type") == "charge"]
        self.assertEqual(len(charges), 1, "幂等键重复请求只能落 1 条扣费流水")

    def test_08_usage_log_explains_the_bill(self):
        st, ul = req("GET", "/api/billing/usage", token=self.__class__.token)
        self.assertEqual(st, 200)
        self.assertGreaterEqual(ul["count"], 1)
        row = ul["items"][0]
        for k in ("model", "prompt_tokens", "completion_tokens", "total_tokens",
                  "points", "channel", "idempotency_key"):
            self.assertIn(k, row)

    def test_09_plans_and_mock_subscribe(self):
        st, p = req("GET", "/api/billing/plans", token=self.__class__.token)
        self.assertEqual(st, 200)
        codes = [x["plan_code"] for x in p["plans"]]
        self.assertIn("free", codes)
        paid = next(c for c in codes if c != "free")
        st2, s = req("POST", "/api/billing/subscribe", token=self.__class__.token,
                     body={"plan_code": paid})
        self.assertEqual(st2, 200, s)
        sub = s["subscription"]
        self.assertTrue(sub["mock"])
        self.assertFalse(sub["payment_called"], "一期绝不能产生真实支付语义")
        self.assertTrue(sub["mock_only"])

    def test_10_b_end_goes_to_org_account(self):
        st, t = req("POST", "/api/login", body={
            "username": "teacher-qihang", "password": "trial2026"})
        self.assertEqual(st, 200, t)
        st2, r = req("POST", "/api/ai/chat", token=t["token"],
                     body={"prompt": "一句话说明教学重点", "client_request_id": "org-%d" % int(time.time())})
        self.assertEqual(st2, 200, r)
        self.assertEqual(r["billing"]["channel"], "grant")

    def test_11_usage_is_tenant_scoped(self):
        st, t = req("POST", "/api/login", body={
            "username": "teacher-qihang", "password": "trial2026"})
        st2, ul = req("GET", "/api/billing/usage", token=t["token"])
        self.assertEqual(st2, 200)
        other = [x for x in ul["items"]
                 if x.get("idempotency_key", "").startswith("t-personal-")]
        self.assertEqual(other, [], "B 端账号不得读到 C 端租户流水")

    def test_12_unauthenticated_chat_rejected(self):
        st, r = req("POST", "/api/ai/chat", body={"prompt": "hi"})
        self.assertEqual(st, 401, r)


if __name__ == "__main__":
    unittest.main(verbosity=2)
