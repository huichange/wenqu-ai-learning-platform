# -*- coding: utf-8 -*-
"""计费模块黑盒单测：纯函数 + 内存 sqlite 闭环，不依赖任何 HTTP 服务。

运行： python test_billing_unit.py
判据一律「测行为不测实现」：真扣、真重放、真回补、真耗尽、真隔离。
"""
import os
import sqlite3
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import billing  # noqa: E402


def ctx(uid="u1", tid="t1", role="self"):
    return {"user_id": uid, "tenant_id": tid, "username": uid, "role": role}


class BillingUnitTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        billing.ensure_tables(self.conn)
        self.c = ctx()
        billing.init_for_user(self.conn, "u1", "t1", "personal")

    def tearDown(self):
        self.conn.close()

    def _account(self, uid="u1", tid="t1"):
        return self.conn.execute(
            "SELECT * FROM billing_account WHERE tenant_id=? AND user_id=?", (tid, uid)
        ).fetchone()

    def test_01_price_and_formula(self):
        # v4.72 会员积分制价目（20 倍加价、锚定 1 积分=¥0.01）；
        # 换算公式与取整/兜底行为契约口径不变。
        p = billing.price_of("deepseek-chat")
        self.assertEqual(p["p_in"], 4)
        self.assertEqual(p["p_out"], 16)
        self.assertEqual(p["min_charge"], 1)
        self.assertEqual(p["max_charge"], 200)
        # (1000*4 + 500*16 + 999)//1000 = (4000+8000+999)//1000 = 12
        self.assertEqual(billing.points_for({"prompt_tokens": 1000,
                                             "completion_tokens": 500}, "deepseek-chat"), 12)
        self.assertEqual(billing.points_for({"prompt_tokens": 9,
                                             "completion_tokens": 1}, "deepseek-chat"), 1)

    def test_02_formula_floor_and_cap(self):
        self.assertGreaterEqual(billing.points_for({}, "deepseek-chat"), 1)
        # 10^7 输入 token：10^7*4 = 4*10^7 milli → 40000 分，被 max_charge=200 封顶
        self.assertLessEqual(billing.points_for({"prompt_tokens": 10 ** 7}, "deepseek-chat"), 200)
        # 未知模型不拦截，回退默认价目
        self.assertEqual(billing.price_of("not-exist")["p_in"], 4)

    def test_03_tables_idempotent(self):
        billing.ensure_tables(self.conn)  # 二次调用不得报错、不得破坏数据
        names = {r[0] for r in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for t in ("model_price", "billing_account", "billing_subscription",
                  "billing_hold", "billing_idempotency", "usage_log", "billing_point_ledger",
                  "ai_request_binding"):
            self.assertIn(t, names)
        self.assertEqual(self._account()["free_left"], 20)

    def test_04_initial_quota(self):
        v = billing.quota_view(self.conn, self.c)
        self.assertEqual(v["free_left"], 20)
        self.assertEqual(v["points_balance"], 10000)
        self.assertEqual(v["channel"], "personal")
        self.assertEqual(v["plan"], "free")

    def test_05_success_settle_charges_once(self):
        pre = billing.precheck(self.conn, self.c, est_tokens=100, idempotency_key="t1:u1:k1")
        self.assertTrue(pre["allowed"])
        r = billing.settle(self.conn, self.c, hold_id=pre["hold_id"],
                           usage={"prompt_tokens": 9, "completion_tokens": 21},
                           model="deepseek-chat", idempotency_key="t1:u1:k1", success=True)
        self.assertTrue(r["ok"])
        # (9*4 + 21*16 + 999)//1000 = (36+336+999)//1000 = 1 → min_charge 地板 1 积分
        self.assertEqual(r["points"], 1)
        self.assertEqual(r["total_tokens"], 30)
        row = billing.usage_list(self.conn, self.c)
        self.assertEqual(len([x for x in row if x["event_type"] == "charge"]), 1)
        # 预扣 1（estimate 同为地板 1）→ 全走免费桶：20 - 1 = 19
        self.assertEqual(self._account()["free_left"], 19)

    def test_06_idempotent_replay_no_double_charge(self):
        pre = billing.precheck(self.conn, self.c, est_tokens=100, idempotency_key="t1:u1:k2")
        billing.settle(self.conn, self.c, hold_id=pre["hold_id"],
                       usage={"prompt_tokens": 9, "completion_tokens": 21},
                       model="deepseek-chat", idempotency_key="t1:u1:k2", success=True)
        before = self._account()["free_left"]
        again = billing.precheck(self.conn, self.c, est_tokens=100, idempotency_key="t1:u1:k2")
        self.assertTrue(again.get("replay"))
        self.assertEqual(self._account()["free_left"], before)
        self.assertEqual(len(billing.usage_list(self.conn, self.c)), 1)

    def test_07_compensate_refunds_hold(self):
        before = self._account()["free_left"]
        pre = billing.precheck(self.conn, self.c, est_tokens=100, idempotency_key="t1:u1:k3")
        self.assertLess(self._account()["free_left"], before)
        billing.compensate(self.conn, self.c, hold_id=pre["hold_id"], reason="LLM_TIMEOUT")
        self.assertEqual(self._account()["free_left"], before)
        self.assertFalse([x for x in billing.usage_list(self.conn, self.c)
                          if x["event_type"] == "charge"])

    def test_08_settle_false_refunds(self):
        before = self._account()["free_left"]
        pre = billing.precheck(self.conn, self.c, est_tokens=100, idempotency_key="t1:u1:k4")
        r = billing.settle(self.conn, self.c, hold_id=pre["hold_id"], usage={},
                           model="deepseek-chat", idempotency_key="t1:u1:k4", success=False)
        self.assertEqual(self._account()["free_left"], before)
        self.assertIsNotNone(r)

    def test_09_quota_exhausted_rejected(self):
        self.conn.execute("UPDATE billing_account SET free_left=0, points_balance=0 "
                          "WHERE tenant_id='t1' AND user_id='u1'")
        self.conn.commit()
        pre = billing.precheck(self.conn, self.c, est_tokens=100, idempotency_key="t1:u1:k5")
        self.assertFalse(pre["allowed"])
        self.assertEqual(pre["reason"], "QUOTA_EXHAUSTED")
        self.assertIsNone(pre["hold_id"])
        self.assertFalse(billing.usage_list(self.conn, self.c))

    def test_10_cross_tenant_isolation(self):
        billing.init_for_user(self.conn, "u2", "t2", "personal")
        pre = billing.precheck(self.conn, self.c, est_tokens=100, idempotency_key="t1:u1:k6")
        billing.settle(self.conn, self.c, hold_id=pre["hold_id"],
                       usage={"prompt_tokens": 9, "completion_tokens": 21},
                       model="deepseek-chat", idempotency_key="t1:u1:k6", success=True)
        self.assertEqual(len(billing.usage_list(self.conn, self.c)), 1)
        self.assertEqual(len(billing.usage_list(self.conn, ctx("u2", "t2"))), 0)

    def test_11_grant_never_touches_personal_bucket(self):
        b = ctx("ub", "tb", "teacher")
        billing.init_for_user(self.conn, "ub", "tb", "grant")
        before = self._account("ub", "tb")
        pre = billing.precheck(self.conn, b, est_tokens=100, idempotency_key="tb:ub:kg")
        r = billing.settle(self.conn, b, hold_id=pre["hold_id"],
                           usage={"prompt_tokens": 9, "completion_tokens": 21},
                           model="deepseek-chat", idempotency_key="tb:ub:kg", success=True)
        self.assertEqual(r["channel"], "grant")
        after = self._account("ub", "tb")
        self.assertEqual(after["free_left"], before["free_left"])
        self.assertEqual(after["points_balance"], before["points_balance"])

    def test_12_subscribe_is_mock_only(self):
        codes = [p["plan_code"] for p in billing.plans()]
        self.assertIn("free", codes)
        paid = next(c for c in codes if c != "free")
        r = billing.subscribe(self.conn, self.c, paid, mock=True)
        self.assertTrue(r["ok"])
        self.assertTrue(r["mock"])
        self.assertFalse(r["payment_called"])
        self.assertEqual(billing.quota_view(self.conn, self.c)["plan"], paid)

    def test_13_same_tenant_idempotency_is_user_bound(self):
        """GPT 阶段1 C1：同租户不同用户不得借同一幂等键读取结果或删除补偿行。"""
        billing.init_for_user(self.conn, "u2", "t1", "personal")
        key = "t1:shared:same-key"
        pre = billing.precheck(self.conn, self.c, est_tokens=100, idempotency_key=key)
        billing.settle(self.conn, self.c, hold_id=pre["hold_id"],
                       usage={"prompt_tokens": 9, "completion_tokens": 21},
                       model="deepseek-chat", idempotency_key=key, success=True)
        before_free = self._account()["free_left"]
        other = ctx("u2", "t1")

        replay = billing.precheck(self.conn, other, est_tokens=100, idempotency_key=key)
        self.assertFalse(replay["allowed"])
        self.assertEqual(replay["reason"], "IDEMPOTENCY_OWNER_MISMATCH")
        self.assertIsNone(replay.get("result"))
        self.assertEqual(self._account()["free_left"], before_free)
        self.assertEqual(len(billing.usage_list(self.conn, other)), 0)

        # 原用户仍可正常回放，账目不变。
        own = billing.precheck(self.conn, self.c, est_tokens=100, idempotency_key=key)
        self.assertTrue(own["replay"])
        self.assertEqual(self._account()["free_left"], before_free)

    def test_14_compensated_retry_cannot_be_deleted_by_another_user(self):
        """GPT 阶段1 C1：失败补偿后的重试放行只能由发起用户触发。"""
        billing.init_for_user(self.conn, "u2", "t1", "personal")
        key = "t1:shared:compensated"
        pre = billing.precheck(self.conn, self.c, est_tokens=100, idempotency_key=key)
        billing.compensate(self.conn, self.c, hold_id=pre["hold_id"],
                           reason="LLM_TIMEOUT")
        other = ctx("u2", "t1")
        other_pre = billing.precheck(self.conn, other, est_tokens=100, idempotency_key=key)
        self.assertEqual(other_pre["reason"], "IDEMPOTENCY_OWNER_MISMATCH")
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM billing_idempotency WHERE tenant_id='t1' AND idempotency_key=?",
            (key,)).fetchone())
        own_pre = billing.precheck(self.conn, self.c, est_tokens=100, idempotency_key=key)
        self.assertTrue(own_pre["allowed"])
        self.assertFalse(own_pre["replay"])
        row = self.conn.execute(
            "SELECT * FROM billing_idempotency WHERE tenant_id='t1' AND idempotency_key=?",
            (key,)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "pending")   # 已放行新的重试，不再是旧补偿结果
        self.assertNotEqual(row["hold_id"], pre["hold_id"])

    def test_15_settle_rejects_hold_key_mismatch_without_charging(self):
        """GPT 复核 C1：settle 必须校验 hold 与幂等键配对。"""
        key = "t1:u1:paired-key"
        pre = billing.precheck(self.conn, self.c, est_tokens=100, idempotency_key=key)
        before = self._account()["free_left"]
        wrong = billing.settle(self.conn, self.c, hold_id=pre["hold_id"],
                               usage={"prompt_tokens": 9, "completion_tokens": 21},
                               model="deepseek-chat", idempotency_key="t1:u1:other-key",
                               success=True)
        self.assertFalse(wrong["ok"])
        self.assertEqual(wrong["reason"], "HOLD_KEY_MISMATCH")
        self.assertEqual(self._account()["free_left"], before)
        self.assertEqual(len(billing.usage_list(self.conn, self.c)), 0)
        right = billing.settle(self.conn, self.c, hold_id=pre["hold_id"],
                               usage={"prompt_tokens": 9, "completion_tokens": 21},
                               model="deepseek-chat", idempotency_key=key, success=True)
        self.assertTrue(right["ok"])

    def test_16_refund_rejects_hold_key_mismatch_without_refunding(self):
        """GPT 复核 C1：补偿/回补同样不能拿错 key 操作他人 hold。"""
        key = "t1:u1:refund-pair"
        pre = billing.precheck(self.conn, self.c, est_tokens=100, idempotency_key=key)
        after_hold = self._account()["free_left"]
        wrong = billing._refund(self.conn, self.c, pre["hold_id"], "t1:u1:wrong-key",
                                "LLM_TIMEOUT", "compensate")
        self.assertFalse(wrong["ok"])
        self.assertEqual(wrong["reason"], "HOLD_KEY_MISMATCH")
        self.assertEqual(self._account()["free_left"], after_hold)
        right = billing.compensate(self.conn, self.c, hold_id=pre["hold_id"],
                                   reason="LLM_TIMEOUT")
        self.assertTrue(right["ok"])
        self.assertEqual(self._account()["free_left"], 20)

    def test_17_committed_key_with_wrong_hold_cannot_replay(self):
        """GPT 复核 C1：已提交的 key 必须配对的 hold 才能回放正文。"""
        k1 = "t1:u1:committed-key"
        pre1 = billing.precheck(self.conn, self.c, est_tokens=100, idempotency_key=k1)
        settled = billing.settle(self.conn, self.c, hold_id=pre1["hold_id"],
                                 usage={"prompt_tokens": 9, "completion_tokens": 21},
                                 model="deepseek-chat", idempotency_key=k1, success=True,
                                 extra_fields={"_ai_text": "只属于 k1 的正文"})
        self.assertTrue(settled["ok"])
        k2 = "t1:u1:other-hold"
        pre2 = billing.precheck(self.conn, self.c, est_tokens=100, idempotency_key=k2)
        before_free = self._account()["free_left"]
        before_charges = len([x for x in billing.usage_list(self.conn, self.c)
                              if x["event_type"] == "charge"])

        wrong = billing.settle(self.conn, self.c, hold_id=pre2["hold_id"],
                               usage={"prompt_tokens": 9, "completion_tokens": 21},
                               model="deepseek-chat", idempotency_key=k1, success=True)
        self.assertFalse(wrong["ok"])
        self.assertIn("HOLD_", wrong["reason"])
        self.assertNotIn("_ai_text", wrong)
        self.assertEqual(self._account()["free_left"], before_free)
        self.assertEqual(len([x for x in billing.usage_list(self.conn, self.c)
                              if x["event_type"] == "charge"]), before_charges)

        # 合法配对仍可正常回放正文。
        replay = billing.settle(self.conn, self.c, hold_id=pre1["hold_id"],
                                usage={}, model="deepseek-chat",
                                idempotency_key=k1, success=True)
        self.assertTrue(replay.get("replay"))
        self.assertEqual(replay.get("_ai_text"), "只属于 k1 的正文")

    def test_18_late_old_hold_cannot_touch_retried_request(self):
        """GPT 复核 C1：补偿重试产生新 hold 后，迟到的旧 hold 不得回读/二次回补。"""
        key = "t1:u1:late-old-hold"
        old = billing.precheck(self.conn, self.c, est_tokens=100, idempotency_key=key)
        billing.compensate(self.conn, self.c, hold_id=old["hold_id"],
                           reason="LLM_TIMEOUT")
        new = billing.precheck(self.conn, self.c, est_tokens=100, idempotency_key=key)
        self.assertNotEqual(new["hold_id"], old["hold_id"])
        settled = billing.settle(self.conn, self.c, hold_id=new["hold_id"],
                                 usage={"prompt_tokens": 9, "completion_tokens": 21},
                                 model="deepseek-chat", idempotency_key=key, success=True,
                                 extra_fields={"_ai_text": "重试后的正文"})
        self.assertTrue(settled["ok"])
        before_free = self._account()["free_left"]
        before_rows = len(billing.usage_list(self.conn, self.c))

        late_settle = billing.settle(self.conn, self.c, hold_id=old["hold_id"],
                                     usage={}, model="deepseek-chat",
                                     idempotency_key=key, success=True)
        self.assertFalse(late_settle["ok"])
        self.assertEqual(late_settle["reason"], "HOLD_IDEM_MISMATCH")
        self.assertNotIn("_ai_text", late_settle)

        late_refund = billing._refund(self.conn, self.c, old["hold_id"], key,
                                      "LLM_TIMEOUT", "compensate")
        self.assertFalse(late_refund["ok"])
        self.assertEqual(late_refund["reason"], "HOLD_IDEM_MISMATCH")
        self.assertEqual(self._account()["free_left"], before_free)
        self.assertEqual(len(billing.usage_list(self.conn, self.c)), before_rows)

    def test_19_request_binding_is_first_write_wins(self):
        """GPT 复核 C1：同一请求号绑定首次输入；换正文或能力直接冲突，不建账务。"""
        args = dict(crid="bind-1", capability="chat", input_hash="hash-a",
                    idem_key="t1:u1:bind-1:hash-a")
        first = billing.bind_request(self.conn, self.c, **args)
        self.assertTrue(first["ok"])
        again = billing.bind_request(self.conn, self.c, **args)
        self.assertTrue(again["ok"])
        changed_text = billing.bind_request(
            self.conn, self.c, crid="bind-1", capability="chat",
            input_hash="hash-b", idem_key="t1:u1:bind-1:hash-b")
        self.assertEqual(changed_text["reason"], "REQUEST_BINDING_CONFLICT")
        changed_cap = billing.bind_request(
            self.conn, self.c, crid="bind-1", capability="annotate",
            input_hash="hash-a", idem_key="t1:u1:bind-1:hash-a")
        self.assertEqual(changed_cap["reason"], "REQUEST_BINDING_CONFLICT")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM ai_request_binding WHERE tenant_id='t1' AND user_id='u1'"
        ).fetchone()[0], 1)
        self.assertEqual(billing.usage_list(self.conn, self.c), [])

    def test_20_incomplete_idem_row_never_replays_body(self):
        """GPT 复核 C1：幂等行缺 hold 指向时，三条路径都不得回放正文或改账。"""
        key = "t1:u1:incomplete-idem"
        pre = billing.precheck(self.conn, self.c, est_tokens=100, idempotency_key=key)
        billing.settle(self.conn, self.c, hold_id=pre["hold_id"],
                       usage={"prompt_tokens": 9, "completion_tokens": 21},
                       model="deepseek-chat", idempotency_key=key, success=True,
                       extra_fields={"_ai_text": "不能泄露的正文"})
        self.conn.execute(
            "UPDATE billing_idempotency SET hold_id=NULL WHERE tenant_id='t1' AND idempotency_key=?",
            (key,))
        self.conn.commit()
        before_free = self._account()["free_left"]
        before_rows = len(billing.usage_list(self.conn, self.c))

        preplay = billing.precheck(self.conn, self.c, est_tokens=100, idempotency_key=key)
        self.assertFalse(preplay["allowed"])
        self.assertEqual(preplay["reason"], "IDEMPOTENCY_HOLD_MISSING")
        self.assertIsNone(preplay.get("result"))

        bad_settle = billing.settle(self.conn, self.c, hold_id=pre["hold_id"],
                                    usage={}, model="deepseek-chat",
                                    idempotency_key=key, success=True)
        self.assertFalse(bad_settle["ok"])
        self.assertEqual(bad_settle["reason"], "HOLD_IDEM_MISMATCH")
        self.assertNotIn("_ai_text", bad_settle)

        bad_refund = billing._refund(self.conn, self.c, pre["hold_id"], key,
                                     "LLM_TIMEOUT", "compensate")
        self.assertFalse(bad_refund["ok"])
        self.assertEqual(bad_refund["reason"], "HOLD_IDEM_MISMATCH")
        self.assertEqual(self._account()["free_left"], before_free)
        self.assertEqual(len(billing.usage_list(self.conn, self.c)), before_rows)

    def test_21_bind_store_failure_ends_transaction_without_409(self):
        """GPT 复核 C1：存储失败不是输入冲突，且不得遗留写事务。"""
        args = dict(crid="bind-store-fail", capability="chat",
                    input_hash="hash-a", idem_key="t1:u1:bind-store-fail:hash-a")
        with mock.patch.object(billing, "_one", return_value=None):
            res = billing.bind_request(self.conn, self.c, **args)
        self.assertEqual(res["reason"], "REQUEST_BINDING_STORE_FAILED")
        self.assertFalse(res["ok"])
        self.assertFalse(self.conn.in_transaction)

        with mock.patch.object(billing, "_one",
                               side_effect=sqlite3.OperationalError("injected")):
            with self.assertRaises(sqlite3.OperationalError):
                billing.bind_request(self.conn, self.c, **args)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(billing.usage_list(self.conn, self.c), [])

    def test_22_bind_all_exit_paths_release_write_lock(self):
        """GPT 复核 C1：冲突/未保存/库异常/中断四类出口都先释放写事务。"""
        import tempfile
        args = dict(crid="bind-exits", capability="chat",
                    input_hash="hash-a", idem_key="t1:u1:bind-exits:hash-a")
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "exits.db")
            conn = sqlite3.connect(path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            billing.ensure_tables(conn)
            billing.init_for_user(conn, "u1", "t1", "personal")
            other = sqlite3.connect(path, timeout=2)
            def assert_other_writable():
                self.assertFalse(conn.in_transaction)
                other.execute("UPDATE billing_account SET updated_at=updated_at "
                              "WHERE tenant_id='t1' AND user_id='u1'")
                other.commit()
            try:
                # 1) 首次绑定成功
                self.assertTrue(billing.bind_request(conn, self.c, **args)["ok"])
                # 2) 真实输入冲突
                conflict = billing.bind_request(conn, self.c, **dict(args, input_hash="hash-b"))
                self.assertEqual(conflict["reason"], "REQUEST_BINDING_CONFLICT")
                assert_other_writable()
                # 3) 回读为空
                with mock.patch.object(billing, "_one", return_value=None):
                    miss = billing.bind_request(conn, self.c,
                        **dict(args, crid="bind-miss", idem_key="t1:u1:bind-miss:hash-a"))
                self.assertEqual(miss["reason"], "REQUEST_BINDING_STORE_FAILED")
                assert_other_writable()
                # 4) 数据库异常
                with mock.patch.object(billing, "_one",
                                       side_effect=sqlite3.OperationalError("injected")):
                    with self.assertRaises(sqlite3.OperationalError):
                        billing.bind_request(conn, self.c,
                            **dict(args, crid="bind-err", idem_key="t1:u1:bind-err:hash-a"))
                assert_other_writable()
                # 5) 中断（BaseException，不是 Exception）
                with mock.patch.object(billing, "_one", side_effect=KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        billing.bind_request(conn, self.c,
                            **dict(args, crid="bind-int", idem_key="t1:u1:bind-int:hash-a"))
                assert_other_writable()
                # 账务未被任何失败出口污染
                self.assertEqual(len(billing.usage_list(conn, self.c)), 0)
            finally:
                other.close()
                conn.close()

    def test_23_bind_rollback_failure_marks_connection_untrusted(self):
        """回滚失败时不得静默复用状态未知的连接。"""
        class BrokenConn:
            in_transaction = True
            def __init__(self):
                self._billing_untrusted = False
            def execute(self, *a, **k):
                return None
            def rollback(self):
                raise sqlite3.OperationalError("rollback fail")
        broken = BrokenConn()
        args = dict(crid="bind-rb", capability="chat",
                    input_hash="hash-a", idem_key="t1:u1:bind-rb:hash-a")
        with mock.patch.object(billing, "_one",
                               side_effect=sqlite3.OperationalError("read fail")):
            with self.assertRaises(sqlite3.OperationalError):
                billing.bind_request(broken, self.c, **args)
        self.assertTrue(broken._billing_untrusted)


if __name__ == "__main__":
    unittest.main(verbosity=2)
