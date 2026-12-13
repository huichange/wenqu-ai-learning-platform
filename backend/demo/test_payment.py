# -*- coding: utf-8 -*-
"""支付专项单测：22 §6 七条 + 上线用例 + grant_points 单测 + 向后兼容。

运行： python test_payment.py
完全独立：每个用例用 :memory: 临时库（billing.ensure_tables + payment.ensure_tables），
绝不连接 / 污染真实 demo.db，也不需要启动 8899 服务。
判据一律「测行为不测实现」：真下单、真通知、真入账、真回收、真隔离、真幂等。
"""
import inspect
import os
import sqlite3
import sys
import unittest
import uuid
from unittest import mock

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
import billing   # noqa: E402
import payment   # noqa: E402


def make_ctx(uid="u1", tid="t1", role="self"):
    return {"user_id": uid, "tenant_id": tid, "username": uid, "role": role}


class PaymentTest(unittest.TestCase):
    def setUp(self):
        # 独立内存库：不污染真实 demo.db；无需 HTTP 服务
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        billing.ensure_tables(self.conn)
        payment.ensure_tables(self.conn)
        billing.init_for_user(self.conn, "u1", "t1", "personal")
        self.ctx = make_ctx()
        self.base_points = self._points()

    def tearDown(self):
        self.conn.close()

    # ---------------------------------------------------------------- helpers
    def _points(self, uid="u1", tid="t1"):
        r = self.conn.execute(
            "SELECT points_balance FROM billing_account WHERE tenant_id=? AND user_id=?",
            (tid, uid)).fetchone()
        return int(r[0]) if r else 0

    def _order_row(self, no):
        return self.conn.execute(
            "SELECT * FROM pay_order WHERE tenant_id=? AND out_trade_no=?",
            (self.ctx["tenant_id"], no)).fetchone()

    def _status(self, no):
        row = self._order_row(no)
        return row["status"] if row else None

    def _events(self, no):
        return [r[0] for r in self.conn.execute(
            "SELECT event FROM pay_event WHERE tenant_id=? AND out_trade_no=? ORDER BY seq, rowid",
            (self.ctx["tenant_id"], no))]

    def _grants(self, no=None, event_type=None):
        sql = "SELECT * FROM point_grant WHERE tenant_id=?"
        args = [self.ctx["tenant_id"]]
        if no:
            sql += " AND out_trade_no=?"
            args.append(no)
        if event_type:
            sql += " AND event_type=?"
            args.append(event_type)
        return [dict(r) for r in self.conn.execute(sql + " ORDER BY rowid", args)]

    def _compensations(self, no=None, reason=None):
        sql = "SELECT * FROM pay_compensation WHERE tenant_id=?"
        args = [self.ctx["tenant_id"]]
        if no:
            sql += " AND out_trade_no=?"
            args.append(no)
        if reason:
            sql += " AND reason=?"
            args.append(reason)
        return [dict(r) for r in self.conn.execute(sql, args)]

    def api(self, path, ctx=None):
        return payment.PaymentAPI(self.conn, ctx or self.ctx, path, {})

    def catalog(self):
        st, obj = self.api("/api/pay/catalog").catalog()
        self.assertEqual(st, 200, obj)
        return obj

    def create(self, sku="points_500", **extra):
        body = {"sku": sku}
        body.update(extra)
        st, obj = self.api("/api/pay/orders").create_order(body)
        self.assertEqual(st, 200, obj)
        return obj["order"]

    def notify(self, no, trade_status="TRADE_SUCCESS", total_amount=None,
               notify_id=None, sign=None, ctx=None, **kw):
        order = self._order_row(no)
        amt = total_amount if total_amount is not None else int(order["amount_fen"])
        params = {
            "out_trade_no": no,
            "notify_id": notify_id or ("NID_" + uuid.uuid4().hex[:12]),
            "trade_status": trade_status,
            "total_amount": str(amt),
        }
        params.update(kw)
        params["sign"] = sign if sign is not None else payment.build_mock_sign(params)
        return self.api("/api/pay/notify/mock", ctx).notify(params)

    def confirm(self, no, action, ctx=None):
        return self.api("/api/pay/orders/%s/confirm" % no, ctx).confirm({"action": action})

    def refund(self, no, out_request_no=None, ctx=None):
        body = {"out_trade_no": no}
        if out_request_no:
            body["out_request_no"] = out_request_no
        return self.api("/api/pay/refunds", ctx).refund(body)

    def ledger(self, ctx=None):
        st, obj = self.api("/api/pay/ledger", ctx).ledger()
        self.assertEqual(st, 200, obj)
        return obj

    def pay_ok(self, no):
        self.assertEqual(self.notify(no), "success")
        self.assertEqual(self._status(no), "FULFILLED")

    # ================================================================ 22 §6 七坑
    def test_01_k1_price_only_in_server_catalog(self):
        """坑1：价格只在 payment.py 常量表；前端只传 sku。"""
        cat = self.catalog()
        self.assertEqual(cat["currency"], "CNY")
        self.assertEqual(cat["scale"], 100)
        self.assertEqual(cat["provider"], "mock")
        self.assertTrue(cat["mock_only"])
        items = {i["sku"]: i for i in cat["items"]}
        # v4.72 会员积分制目录：积分加油包 + 7日/月/年会员卡（删旧 points_2900）
        self.assertEqual(set(items), {"points_500", "sub_7day", "sub_month", "sub_year"})
        self.assertEqual(items["points_500"]["amount_fen"], 500)
        self.assertEqual(items["points_500"]["points"], 500)
        self.assertEqual(items["sub_7day"]["amount_fen"], 690)
        self.assertEqual(items["sub_7day"]["kind"], "subscription")
        self.assertEqual(items["sub_7day"]["period_days"], 7)
        self.assertEqual(items["sub_month"]["amount_fen"], 2900)
        self.assertEqual(items["sub_month"]["kind"], "subscription")
        self.assertEqual(items["sub_month"]["period_days"], 30)
        self.assertEqual(items["sub_month"]["notice"], "¥29/月")
        self.assertEqual(items["sub_year"]["amount_fen"], 29900)
        self.assertEqual(items["sub_year"]["points"], 34800)
        self.assertIn("体验定价占位", cat["notice"])
        # 前端不带任何金额字段，价格仍由服务端目录决定
        o = self.create("points_500")
        self.assertEqual(o["amount_fen"], 500)
        self.assertEqual(o["points"], 500)
        self.assertEqual(o["status"], "CREATED")
        self.assertEqual(o["provider"], "mock")
        self.assertTrue(o["mock_only"])
        self.assertFalse(o["payment_called"])

    def test_02_k2_amount_fields_ignored(self):
        """坑2：前端传任何金额字段一律忽略并以服务端目录为准（金额篡改必拦）。"""
        o1 = self.create("points_500", amount=1, amount_fen=1, total_amount=1,
                         price=1, total_fee=1, fee=0)
        self.assertEqual(o1["amount_fen"], 500)
        self.assertEqual(o1["points"], 500)
        o2 = self.create("sub_month", amount_fen=999999, total_amount="0.01")
        self.assertEqual(o2["amount_fen"], 2900)
        self.assertEqual(o2["points"], 2900)
        o3 = self.create("sub_7day", amount_fen=1)
        self.assertEqual(o3["amount_fen"], 690)
        self.assertEqual(o3["kind"], "subscription")
        self.assertEqual(o3["period_days"], 7)

    def test_03_k3_paid_and_fulfilled_are_distinct(self):
        """坑3：PAID ≠ FULFILLED，支付成功与权益发放是两个状态。"""
        o = self.create("points_500")
        self.pay_ok(o["out_trade_no"])
        ev = self._events(o["out_trade_no"])
        self.assertIn("PAID", ev)
        self.assertIn("FULFILLED", ev)
        self.assertLess(ev.index("PAID"), ev.index("FULFILLED"))
        self.assertEqual(self._status(o["out_trade_no"]), "FULFILLED")
        self.assertEqual(self._points(), self.base_points + 500)
        self.assertEqual(payment.SUCCESS_STATES, {"TRADE_SUCCESS", "TRADE_FINISHED"})

    def test_04_k4_confirm_pay_does_not_rewrite_order(self):
        """坑4：只信前端跳转——confirm 仅 mock，同步回跳不改写订单，真实态由 notify 推进。"""
        o = self.create("points_500")
        st, view = self.confirm(o["out_trade_no"], "pay")
        self.assertEqual(st, 200, view)
        self.assertEqual(view["order"]["status"], "CREATED")
        self.assertEqual(self._status(o["out_trade_no"]), "CREATED")
        self.assertIn("CONFIRM_PAY", self._events(o["out_trade_no"]))
        self.assertNotIn("PAID", self._events(o["out_trade_no"]))
        self.assertEqual(self._points(), self.base_points)
        # 真实态只能由 notify/mock 推进
        self.pay_ok(o["out_trade_no"])

    def test_05_k5_code_10000_is_not_success(self):
        """坑5：只认 TRADE_SUCCESS / TRADE_FINISHED；code=10000 / 未知状态一律走查单占位。"""
        o = self.create("points_500")
        self.assertEqual(
            self.notify(o["out_trade_no"], trade_status="10000", code="10000",
                        notify_id="NID_CODE10000"), "success")  # 已接收，但不认成功
        self.assertEqual(self._status(o["out_trade_no"]), "CREATED")
        self.assertEqual(self._points(), self.base_points)
        self.assertNotIn("PAID", self._events(o["out_trade_no"]))
        self.assertIn("QUERY_REQUIRED", self._events(o["out_trade_no"]))
        self.assertTrue(self._compensations(o["out_trade_no"], "QUERY_REQUIRED"))
        # WAIT_BUYER_PAY 同样不认
        self.notify(o["out_trade_no"], trade_status="WAIT_BUYER_PAY",
                    notify_id="NID_WAIT")
        self.assertEqual(self._status(o["out_trade_no"]), "CREATED")
        self.assertEqual(self._points(), self.base_points)

    def test_06_k6_notify_idempotent(self):
        """坑6：通知幂等——重复 notify_id / 重复通知，同一订单积分只发一次。"""
        o = self.create("points_500")
        self.assertEqual(self.notify(o["out_trade_no"], notify_id="NID_DUP"), "success")
        self.assertEqual(self._points(), self.base_points + 500)
        # 完全相同 notify_id 再来一次
        self.assertEqual(self.notify(o["out_trade_no"], notify_id="NID_DUP"), "success")
        # 不同 notify_id 的重复成功通知
        self.assertEqual(self.notify(o["out_trade_no"], notify_id="NID_AGAIN"), "success")
        self.assertEqual(self._points(), self.base_points + 500)
        self.assertEqual(self._status(o["out_trade_no"]), "FULFILLED")
        self.assertEqual(len(self._grants(o["out_trade_no"], "grant")), 1)
        dup = self.conn.execute(
            "SELECT COUNT(*) FROM pay_notify WHERE tenant_id=? AND notify_id=?",
            (self.ctx["tenant_id"], "NID_DUP")).fetchone()[0]
        self.assertEqual(dup, 1)

    def test_07_k7_no_secret_no_network_no_bypass(self):
        """坑7：零密钥 / 零外网 / 验签占位不可旁路，mock 开关不得触达真实分支。"""
        self.assertEqual(payment.PROVIDER, "mock")
        cfg = payment.PAY_CONFIG
        # mock 态允许保留沙箱网关默认值，但不得注入任何 app_id / 回调 / 密钥。
        self.assertIn(cfg["gateway"], ("", "https://openapi-sandbox.dl.alipaydev.com/gateway.do"))
        self.assertEqual(cfg["app_id"], "")
        self.assertEqual(cfg["notify_url"], "")
        self.assertEqual(cfg["return_url"], "")
        self.assertEqual(payment._ALIPAY_PRIVATE_KEY, "")
        self.assertEqual(payment._ALIPAY_PUBLIC_KEY, "")
        with open(os.path.join(BASE_DIR, "payment.py"), "r", encoding="utf-8") as f:
            src = f.read()
        for bad in ("open.alipay.com", "openapi.alipay.com", "urllib.request",
                    "requests", "npm ", "install", "BEGIN RSA"):
            self.assertNotIn(bad, src, "payment.py 不得出现 %r" % bad)
        # 验签占位：mock 下也要求 sign 非空且匹配，绝不固定成功
        self.assertFalse(payment._verify_sign({"sign": ""}))
        self.assertFalse(payment._verify_sign({"sign": "tampered", "out_trade_no": "x"}))
        good = {"out_trade_no": "x", "notify_id": "n",
                "trade_status": "TRADE_SUCCESS", "total_amount": "500"}
        good["sign"] = payment.build_mock_sign(good)
        self.assertTrue(payment._verify_sign(good))
        # 3) 无 sign / 错 sign / 错 app_id 的通知必须 fail，不落账
        o = self.create("points_500")
        self.assertEqual(self.notify(o["out_trade_no"], sign="wrong-sign"), "fail")
        self.assertEqual(self.notify(o["out_trade_no"], app_id="REAL_APP_ID"), "fail")
        self.assertEqual(self._status(o["out_trade_no"]), "CREATED")

    # ================================================================ 上线用例
    def test_08_duplicate_order(self):
        """上线：重复下单——同 sku 连续提交被幂等吸收，不产生两笔有效订单。"""
        o1 = self.create("points_500")
        st, obj2 = self.api("/api/pay/orders").create_order({"sku": "points_500"})
        self.assertEqual(st, 200)
        self.assertTrue(obj2["replay"])
        self.assertEqual(obj2["order"]["out_trade_no"], o1["out_trade_no"])
        n = self.conn.execute(
            "SELECT COUNT(*) FROM pay_order WHERE tenant_id=? AND user_id=? AND status='CREATED'",
            (self.ctx["tenant_id"], self.ctx["user_id"])).fetchone()[0]
        self.assertEqual(n, 1)
        self.pay_ok(o1["out_trade_no"])
        self.assertEqual(self._points(), self.base_points + 500)

    def test_09_notify_duplicate_notify_id(self):
        """上线：通知重复——notify_id 去重，积分只发一次。"""
        o = self.create("points_500")
        self.assertEqual(self.notify(o["out_trade_no"], notify_id="SAME_ID"), "success")
        before = self._points()
        self.assertEqual(self.notify(o["out_trade_no"], notify_id="SAME_ID"), "success")
        self.assertEqual(self._points(), before)
        self.assertEqual(self._status(o["out_trade_no"]), "FULFILLED")
        self.assertEqual(len(self._grants(o["out_trade_no"], "grant")), 1)
        n = self.conn.execute(
            "SELECT COUNT(*) FROM pay_notify WHERE tenant_id=? AND notify_id=?",
            (self.ctx["tenant_id"], "SAME_ID")).fetchone()[0]
        self.assertEqual(n, 1)

    def test_10_notify_out_of_order(self):
        """上线：通知乱序——先非成功、后成功、再迟到旧状态，不回退、不重复发积分。"""
        o = self.create("points_500")
        self.notify(o["out_trade_no"], trade_status="WAIT_BUYER_PAY", notify_id="N_A")
        self.assertEqual(self._status(o["out_trade_no"]), "CREATED")
        self.notify(o["out_trade_no"], trade_status="TRADE_SUCCESS", notify_id="N_B")
        self.assertEqual(self._status(o["out_trade_no"]), "FULFILLED")
        # 迟到的旧状态不得把 FULFILLED 回退
        self.notify(o["out_trade_no"], trade_status="WAIT_BUYER_PAY", notify_id="N_C")
        self.assertEqual(self._status(o["out_trade_no"]), "FULFILLED")
        self.assertEqual(self._points(), self.base_points + 500)
        self.assertEqual(len(self._grants(o["out_trade_no"], "grant")), 1)

    def test_11_pay_timeout(self):
        """上线：支付超时——CLOSED 后到账不得复活订单 / 发权益，走查单占位。"""
        o1 = self.create("points_500")
        st, view = self.confirm(o1["out_trade_no"], "timeout")
        self.assertEqual(st, 200)
        self.assertEqual(view["order"]["status"], "CLOSED")
        self.assertIn("QUERY_REQUIRED", self._events(o1["out_trade_no"]))
        self.notify(o1["out_trade_no"], notify_id="NID_LATE")
        self.assertEqual(self._status(o1["out_trade_no"]), "CLOSED")
        self.assertEqual(self._points(), self.base_points)
        self.assertTrue(self._compensations(o1["out_trade_no"], "PAID_AFTER_CLOSE"))
        # 过期到账：pay_before 已过，通知不得推断成功
        o2 = self.create("sub_month")
        self.conn.execute(
            "UPDATE pay_order SET pay_before=? WHERE tenant_id=? AND out_trade_no=?",
            ("2000-01-01T00:00:00+00:00", self.ctx["tenant_id"], o2["out_trade_no"]))
        self.conn.commit()
        self.notify(o2["out_trade_no"], notify_id="NID_EXPIRED")
        self.assertEqual(self._status(o2["out_trade_no"]), "CLOSED")
        self.assertEqual(self._points(), self.base_points)

    def test_12_amount_mismatch_rejected(self):
        """上线：金额不一致——前端传 amount 被忽略；通知金额与订单不符必须拒。"""
        o = self.create("points_500", amount_fen=1)   # 前端传金额：忽略
        self.assertEqual(o["amount_fen"], 500)
        self.assertEqual(self.notify(o["out_trade_no"], total_amount=501,
                                     notify_id="NID_BAD1"), "fail")
        self.assertEqual(self.notify(o["out_trade_no"], total_amount="6.00",
                                     notify_id="NID_BAD2"), "fail")
        self.assertEqual(self._status(o["out_trade_no"]), "CREATED")
        self.assertEqual(self._points(), self.base_points)
        self.assertIn("NOTIFY_REJECTED", self._events(o["out_trade_no"]))
        # 元口径 5.00 与整数分 500 都能正确核对
        self.assertEqual(self.notify(o["out_trade_no"], total_amount="5.00",
                                     notify_id="NID_GOOD_YUAN"), "success")
        self.assertEqual(self._status(o["out_trade_no"]), "FULFILLED")

    def test_13_fulfill_failed_stays_paid(self):
        """上线：履约失败——停在 PAID、积分未发、进补偿队列、对账可检出。"""
        o = self.create("points_500")
        with mock.patch.object(billing, "grant_points",
                               side_effect=RuntimeError("grant service down")):
            self.assertEqual(self.notify(o["out_trade_no"], notify_id="NID_FAIL"), "success")
        self.assertEqual(self._status(o["out_trade_no"]), "PAID")   # 停在 PAID
        self.assertEqual(self._points(), self.base_points)          # 积分未发
        self.assertIn("PAID", self._events(o["out_trade_no"]))
        self.assertNotIn("FULFILLED", self._events(o["out_trade_no"]))
        self.assertEqual(self._grants(o["out_trade_no"], "grant"), [])
        self.assertTrue(self._compensations(o["out_trade_no"], "FULFILL_FAILED"))
        rec = self.ledger()["reconciliation"]
        self.assertTrue(any(m.get("reason") == "FULFILL_PENDING" for m in rec["mismatch"]))

    def test_14_refund_clawback(self):
        """上线：退款后权益回收——REFUNDING→REFUNDED，积分经账务函数回收。"""
        o = self.create("points_500")
        self.pay_ok(o["out_trade_no"])
        self.assertEqual(self._points(), self.base_points + 500)
        st, res = self.refund(o["out_trade_no"], "RR_1")
        self.assertEqual(st, 200, res)
        self.assertEqual(res["refund"]["refunded_fen"], 500)
        self.assertEqual(res["refund"]["clawback_points"], -500)
        self.assertEqual(self._status(o["out_trade_no"]), "REFUNDED")
        self.assertEqual(self._points(), self.base_points)
        self.assertEqual(len(self._grants(o["out_trade_no"], "clawback")), 1)
        self.assertIn("REFUNDING", self._events(o["out_trade_no"]))
        self.assertIn("REFUNDED", self._events(o["out_trade_no"]))
        rec = self.ledger()["reconciliation"]
        self.assertEqual(rec["paid_fen"], 0)
        self.assertEqual(rec["granted_points"], 0)
        self.assertEqual(rec["mismatch"], [])

    def test_15_refund_never_exceeds_paid(self):
        """上线：退款累计不超实付——整单退一次；不同 out_request_no 再退必拒，相同号回放。"""
        o = self.create("points_500")
        self.pay_ok(o["out_trade_no"])
        st1, _ = self.refund(o["out_trade_no"], "RR_1")
        self.assertEqual(st1, 200)
        # 不同 out_request_no 再次退款：累计会超实付，拒绝
        st2, res2 = self.refund(o["out_trade_no"], "RR_2")
        self.assertEqual(st2, 409)
        self.assertEqual(res2["error"], "REFUND_EXCEEDS_PAID")
        self.assertEqual(self._order_row(o["out_trade_no"])["refunded_fen"], 500)
        self.assertLessEqual(self._order_row(o["out_trade_no"])["refunded_fen"], 500)
        # 相同 out_request_no 幂等回放，不再退
        st3, res3 = self.refund(o["out_trade_no"], "RR_1")
        self.assertEqual(st3, 200)
        self.assertTrue(res3["replay"])
        self.assertEqual(self._points(), self.base_points)

    def test_15b_real_order_refund_blocked_without_gateway_receipt(self):
        """GPT 阶段1 C2：真实/未知渠道缺少网关凭据时，禁止本地记退款并回收积分。"""
        o = self.create("points_500")
        no = o["out_trade_no"]
        self.pay_ok(no)
        self.conn.execute(
            "UPDATE pay_order SET provider='alipay', mock_only=0 WHERE out_trade_no=?", (no,))
        self.conn.commit()
        before = self._points()
        for provider, mock_only, tag in (
            ("alipay", 0, "REAL"), ("", 1, "EMPTY_PROVIDER"),
            ("unknown", 1, "UNKNOWN_PROVIDER"),             ("mock", 0, "MOCK_FLAG_0"),
            ("mock", "bad", "BAD_FLAG"),
            ("mock", 1.5, "MOCK_FLAG_FLOAT"),
            ("mock", 2, "MOCK_FLAG_TWO"),
        ):
            self.conn.execute(
                "UPDATE pay_order SET provider=?, mock_only=? WHERE out_trade_no=?",
                (provider, mock_only, no))
            self.conn.commit()
            st, res = self.refund(no, "RR_BLOCKED_" + tag)
            self.assertEqual(st, 409, (tag, res))
            self.assertEqual(res["error"], "REFUND_REQUIRES_GATEWAY_CONFIRMATION")
            self.assertIn("退款", res["message"])
            self.assertNotIn(res["error"], res["message"])
            self.assertNotIn("/api/", res["message"])
            self.assertEqual(self._status(no), "FULFILLED")
            self.assertEqual(self._points(), before)
            self.assertEqual(len(self._grants(no, "clawback")), 0)
        self.assertIn("REFUND_BLOCKED", self._events(no))

    def test_15c_non_mock_historical_refund_request_is_not_replayed(self):
        """GPT 复核 C2：真实/未知渠道已有同号退款终态也不得回放成功。"""
        o = self.create("points_500")
        no = o["out_trade_no"]
        self.pay_ok(no)
        st, first = self.refund(no, "RR_HIST")
        self.assertEqual(st, 200)
        refunded_fen = int(first["refund"]["refunded_fen"])
        points_after_refund = self._points()
        claw_count = len(self._grants(no, "clawback"))
        self.assertEqual(self._status(no), "REFUNDED")

        for provider, mock_only, tag in (
            ("alipay", 0, "REAL_HIST"), ("unknown", 1, "UNKNOWN_HIST"),
        ):
            self.conn.execute(
                "UPDATE pay_order SET provider=?, mock_only=? WHERE out_trade_no=?",
                (provider, mock_only, no))
            self.conn.commit()
            st, res = self.refund(no, "RR_HIST")
            self.assertEqual(st, 409, (tag, res))
            self.assertEqual(res["error"], "REFUND_REQUIRES_GATEWAY_CONFIRMATION")
            self.assertFalse(res.get("replay"))
            self.assertEqual(self._status(no), "REFUNDED")
            self.assertEqual(self._order_row(no)["refunded_fen"], refunded_fen)
            self.assertEqual(self._points(), points_after_refund)
            self.assertEqual(len(self._grants(no, "clawback")), claw_count)

    def test_16_cross_tenant_isolation(self):
        """上线：跨租户订单不可查（tenant_id 只来自验签 token）。"""
        o = self.create("points_500")
        self.pay_ok(o["out_trade_no"])
        other = make_ctx("u2", "t2", "self")
        st, _ = self.api("/api/pay/orders/%s" % o["out_trade_no"], other).order_detail()
        self.assertEqual(st, 404)
        st2, _ = self.refund(o["out_trade_no"], "RR_X", ctx=other)
        self.assertEqual(st2, 404)
        self.assertEqual(self.notify(o["out_trade_no"], notify_id="NID_CROSS", ctx=other), "fail")
        led = self.ledger(ctx=other)
        self.assertEqual(led["orders"], [])
        self.assertEqual(led["point_grants"], [])
        self.assertEqual(led["reconciliation"]["paid_fen"], 0)
        # 本人可读
        st3, view = self.api("/api/pay/orders/%s" % o["out_trade_no"]).order_detail()
        self.assertEqual(st3, 200)
        self.assertTrue(view["events"])

    def test_17_points_granted_once_per_order(self):
        """上线：同一订单积分只发一次——多次成功通知 / 正常闭环对账为零差异。"""
        o = self.create("sub_month")
        for i in range(3):
            self.assertEqual(self.notify(o["out_trade_no"], notify_id="NID_%d" % i), "success")
        self.assertEqual(self._status(o["out_trade_no"]), "FULFILLED")
        self.assertEqual(self._points(), self.base_points + 2900)
        self.assertEqual(len(self._grants(o["out_trade_no"], "grant")), 1)
        rec = self.ledger()["reconciliation"]
        self.assertEqual(rec["paid_fen"], 2900)
        self.assertEqual(rec["granted_points"], 2900)
        self.assertEqual(rec["mismatch"], [])

    # ==================================================== grant_points 单测 / 向后兼容
    def test_18_grant_points_idempotent(self):
        """grant_points：真入账 + 写流水 + 幂等回放不二次加。"""
        r1 = billing.grant_points(self.conn, self.ctx, points=500,
                                  order_no="ORD_1", idempotency_key="K_1")
        self.assertTrue(r1["ok"])
        self.assertEqual(self._points(), self.base_points + 500)
        self.assertEqual(r1["points_after"], self.base_points + 500)
        r2 = billing.grant_points(self.conn, self.ctx, points=500,
                                  order_no="ORD_1", idempotency_key="K_1")
        self.assertTrue(r2["replay"])
        self.assertEqual(self._points(), self.base_points + 500)
        n = self.conn.execute(
            "SELECT COUNT(*) FROM billing_point_ledger WHERE tenant_id=? AND event_type='grant'",
            (self.ctx["tenant_id"],)).fetchone()[0]
        self.assertEqual(n, 1)

    def test_19_grant_points_negative_clawback(self):
        """grant_points：负 points 表示退款权益回收（走账务流水，不直接 UPDATE 余额）。"""
        billing.grant_points(self.conn, self.ctx, points=500,
                             order_no="ORD_2", idempotency_key="K_2")
        r = billing.grant_points(self.conn, self.ctx, points=-500,
                                 order_no="ORD_2", idempotency_key="K_3")
        self.assertTrue(r["ok"])
        self.assertEqual(r["event"], "clawback")
        self.assertEqual(self._points(), self.base_points)
        n = self.conn.execute(
            "SELECT COUNT(*) FROM billing_point_ledger WHERE tenant_id=? AND event_type='clawback'",
            (self.ctx["tenant_id"],)).fetchone()[0]
        self.assertEqual(n, 1)

    def test_20_backward_compatible(self):
        """grant_points 的加入不改动任何既有函数签名 / mock 语义 / 表结构。"""
        expected = {
            "price_of": ["model", "strict"], "points_for": ["usage", "model"],
            "quota_view": ["conn", "ctx"],
            "precheck": ["conn", "ctx", "est_tokens", "idempotency_key"],
            # v4.35：settle 末尾追加带默认值的可选关键字参数 extra_fields
            # （AI 生成文本缓存附加字段 _ai_text，billing 只透传不解释）；
            # 既有调用不传该参数，行为零变化。
            "settle": ["conn", "ctx", "hold_id", "usage", "model",
                       "idempotency_key", "success", "extra_fields"],
            "compensate": ["conn", "ctx", "hold_id", "reason"],
            "usage_list": ["conn", "ctx", "limit"], "plans": [],
            "subscribe": ["conn", "ctx", "plan_code", "mock"],
            "ensure_tables": ["conn"],
            "init_for_user": ["conn", "user_id", "tenant_id", "channel", "now"],
        }
        for name, params in expected.items():
            sig = inspect.signature(getattr(billing, name))
            self.assertEqual(list(sig.parameters.keys()), params, name)
        sig = inspect.signature(billing.grant_points)
        self.assertEqual(list(sig.parameters.keys()),
                         ["conn", "ctx", "points", "order_no", "idempotency_key"])
        # 既有 subscribe() mock 入口 100% 保留
        sub = billing.subscribe(self.conn, self.ctx, "member_monthly", mock=True)
        self.assertTrue(sub["ok"])
        self.assertTrue(sub["mock"])
        self.assertTrue(sub["mock_only"])
        self.assertFalse(sub["payment_called"])
        # 既有 precheck/settle 计费闭环仍可跑
        pre = billing.precheck(self.conn, self.ctx, est_tokens=100,
                               idempotency_key="compat:k")
        self.assertTrue(pre["allowed"])
        r = billing.settle(self.conn, self.ctx, hold_id=pre["hold_id"],
                           usage={"prompt_tokens": 9, "completion_tokens": 21},
                           model="deepseek-chat", idempotency_key="compat:k", success=True)
        self.assertTrue(r["ok"])

    def test_21_tables_and_init_db_paths(self):
        """数据库硬规矩：新表全部带 tenant_id；CREATE TABLE IF NOT EXISTS；两条 init_db 路径都建表。"""
        billing.ensure_tables(self.conn)
        payment.ensure_tables(self.conn)   # 二次幂等，不破坏数据
        for tbl in ("pay_order", "pay_notify", "pay_compensation", "point_grant", "pay_event"):
            cols = [r[1] for r in self.conn.execute("PRAGMA table_info(%s)" % tbl)]
            self.assertIn("tenant_id", cols, tbl)
        self.assertNotIn("DROP TABLE", payment.PAY_DDL.upper())
        with open(os.path.join(BASE_DIR, "server.py"), "r", encoding="utf-8") as f:
            srv = f.read()
        # 新库路径 + 旧库路径各一次，共两次
        self.assertEqual(srv.count("payment.ensure_tables(CONN)"), 2)
        self.assertIn("import payment", srv)

    # ==================================================== v4.30 action="notify" 闭环增量
    def test_22_confirm_notify_closed_loop(self):
        """v4.30 闭环：pay 仍 CREATED → notify 到 FULFILLED 且积分只发一次 → 重复 notify 不重复发放。"""
        o = self.create("points_500")
        no = o["out_trade_no"]
        # ① action="pay"：同步回跳仅留痕，订单保持 CREATED，积分不变
        st, view = self.confirm(no, "pay")
        self.assertEqual(st, 200, view)
        self.assertEqual(view["order"]["status"], "CREATED")
        self.assertEqual(self._status(no), "CREATED")
        self.assertIn("CONFIRM_PAY", self._events(no))
        self.assertEqual(self._points(), self.base_points)
        # ② action="notify"：服务端可信通知复用 notify 全链路，CREATED→PAID→FULFILLED
        st, view = self.confirm(no, "notify")
        self.assertEqual(st, 200, view)
        self.assertEqual(view["order"]["status"], "FULFILLED")
        ev = self._events(no)
        self.assertIn("PAID", ev)
        self.assertIn("FULFILLED", ev)
        self.assertLess(ev.index("PAID"), ev.index("FULFILLED"))
        self.assertEqual(self._points(), self.base_points + 500)
        self.assertEqual(len(self._grants(no, "grant")), 1)
        # ③ 再点一次 notify：订单已终态被 confirm 状态守卫拦下，积分不重复发放
        self.confirm(no, "notify")
        self.assertEqual(self._points(), self.base_points + 500)
        self.assertEqual(len(self._grants(no, "grant")), 1)
        self.assertEqual(self._status(no), "FULFILLED")
        self.assertEqual(self.ledger()["reconciliation"]["mismatch"], [])

    def test_23_confirm_notify_repeat_notify_id_idempotent(self):
        """v4.30 闭环补充：notify 全链路复用——闭环后重复 notify_id 通知不重复履约、对账为零。"""
        o = self.create("points_500")
        no = o["out_trade_no"]
        st, view = self.confirm(no, "notify")
        self.assertEqual(st, 200, view)
        self.assertEqual(view["order"]["status"], "FULFILLED")
        after = self._points()
        # 相同 notify_id 连发两次：notify() 幂等去重 + 终态忽略，积分只发一次
        self.assertEqual(self.notify(no, notify_id="NID_REPEAT"), "success")
        self.assertEqual(self.notify(no, notify_id="NID_REPEAT"), "success")
        self.assertEqual(self._points(), after)
        self.assertEqual(len(self._grants(no, "grant")), 1)
        self.assertEqual(self._status(no), "FULFILLED")
        self.assertEqual(self.ledger()["reconciliation"]["mismatch"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
