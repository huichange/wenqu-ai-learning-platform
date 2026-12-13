#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨软件接入层单测（architecture/26 / doc#27 §6）。

零依赖：标准库 unittest + 内存 sqlite。把测试用全局（CONN / DB_LOCK / HttpError /
_uid / _now）bind 给 importer 与 integration，复用 importer 的 store_blob / 表结构 /
并发锁。所有「调外部 LMS」的函数都接受已拉取的数据（或 token），不隐式联网。
"""
from __future__ import annotations

import base64
import json
import os
import secrets
import sqlite3
import tempfile
import threading
import time
import unittest

import importer
import integration
import kms_crypto

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in __import__("sys").path:
    __import__("sys").path.insert(0, BASE_DIR)

# -- 测试用全局（模拟 server.py 的 globals()）----------------------------------
_CONN = sqlite3.connect(":memory:")
_CONN.row_factory = sqlite3.Row
_LOCK = threading.Lock()


class HttpError(Exception):
    def __init__(self, status, code, message, constraints=None, extra=None):
        super().__init__(message)
        self.status = status
        self.payload = {"ok": False, "error": code, "message": message}
        if constraints is not None:
            self.payload["constraints"] = constraints
        if extra:
            self.payload.update(extra)


def _uid(prefix: str) -> str:
    return "%s_%s" % (prefix, secrets.token_hex(6))


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


_GLOBALS = dict(CONN=_CONN, DB_LOCK=_LOCK, HttpError=HttpError, _uid=_uid, _now=_now)
importer.bind_server(_GLOBALS)
integration.bind_server(_GLOBALS)

# 落盘目录改到临时目录，避免污染仓库
_TMP = tempfile.mkdtemp(prefix="integration_test_")
importer.CHUNKS_DIR = os.path.join(_TMP, "_chunks")
importer.STORE_DIR = os.path.join(_TMP, "_store")
os.makedirs(importer.CHUNKS_DIR, exist_ok=True)
os.makedirs(importer.STORE_DIR, exist_ok=True)

importer.ensure_tables(_CONN)
integration.ensure_tables(_CONN)


def _reset():
    """每个用例独立：DROP 相关表后重建，避免共享内存库互相污染。"""
    for t in ("external_identity", "tenant_integration", "integration_sync_job",
              "consent_record", "oidc_login_state", "import_job", "user_asset",
              "user_course", "user_course_item"):
        _CONN.execute("DROP TABLE IF EXISTS %s" % t)
    _CONN.commit()
    importer.ensure_tables(_CONN)
    integration.ensure_tables(_CONN)


def _ctx(tenant="t-qihang", user="u-stu-qihang-01"):
    return {"tenant_id": tenant, "user_id": user, "role": "student"}


class WithReset(unittest.TestCase):
    def setUp(self):
        # 其他测试模块（test_new_features 等）import server 时会触发 server 顶层
        # bind_server，覆盖本模块的绑定。每个用例前重新绑定回测试全局，确保隔离。
        importer.bind_server(_GLOBALS)
        integration.bind_server(_GLOBALS)
        _reset()


class TestKms(unittest.TestCase):
    def test_aes_roundtrip(self):
        tok = kms_crypto.encrypt_secret("hello-secret")
        self.assertNotEqual(tok, "hello-secret")
        self.assertEqual(kms_crypto.decrypt_secret(tok), "hello-secret")

    def test_jwks_sign_verify(self):
        priv, pub = kms_crypto.generate_rsa_keypair()
        signed = kms_crypto.sign_jws(
            {"sub": "u1", "exp": int(time.time()) + 600}, priv)
        dec = kms_crypto.verify_jws(signed, pub)
        self.assertEqual(dec["sub"], "u1")

    def test_pkce(self):
        v, c = kms_crypto.generate_pkce_pair()
        self.assertEqual(c, kms_crypto._b64u(
            __import__("hashlib").sha256(v.encode()).digest()))


class TestTables(WithReset):
    def test_ensure_tables(self):
        names = {r[0] for r in _CONN.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for t in ("external_identity", "tenant_integration", "integration_sync_job",
                  "consent_record", "oidc_login_state"):
            self.assertIn(t, names)


class TestDomesticConnectors(WithReset):
    def test_domestic_connectors_registered(self):
        types = {c["type"] for c in integration.list_connectors()}
        for ct in ("canvas", "moodle", "chaoxing", "yuketang", "dingtalk", "wecom",
                  "google_classroom", "ms_education"):
            self.assertIn(ct, types)
        # 国内连接器（含新增 4 个）cross_border 必须 false
        for ct in ("canvas", "moodle", "chaoxing", "yuketang", "dingtalk", "wecom"):
            meta = next(c for c in integration.list_connectors() if c["type"] == ct)
            self.assertFalse(meta["cross_border"], "%s 应为国内 connector" % ct)
        # 跨境仍在
        gc = next(c for c in integration.list_connectors() if c["type"] == "google_classroom")
        self.assertTrue(gc["cross_border"])

    def test_is_connector_implemented_only_canvas(self):
        self.assertTrue(integration.is_connector_implemented("canvas"))
        for ct in ("moodle", "chaoxing", "yuketang", "dingtalk", "wecom",
                   "google_classroom", "ms_education"):
            self.assertFalse(integration.is_connector_implemented(ct))


class TestConsent(WithReset):
    def test_grant_and_active_gate(self):
        ctx = _ctx()
        row = integration.register_integration(
            ctx, connector_type="canvas", mode="org", client_id="c", secret="s")
        iid = row["integration_id"]
        # 无授权 → 闸门关闭
        self.assertFalse(integration.has_active_consent(ctx, iid, "roster"))
        # 授予 roster
        c = integration.grant_consent(ctx, iid, "roster",
                                     connector_type="canvas", external_org="试点")
        self.assertEqual(c["status"], "active")
        self.assertTrue(integration.has_active_consent(ctx, iid, "roster"))
        # 同 (tenant,integration,user,scope) 重复授予仍是同一行（UNIQUE）
        c2 = integration.grant_consent(ctx, iid, "roster", connector_type="canvas")
        self.assertEqual(c["consent_id"], c2["consent_id"])
        self.assertEqual(c2["status"], "active")

    def test_revoke_closes_gate(self):
        ctx = _ctx()
        row = integration.register_integration(
            ctx, connector_type="canvas", mode="personal", client_id="c", secret="s")
        iid = row["integration_id"]
        integration.grant_consent(ctx, iid, "course_materials", connector_type="canvas")
        self.assertTrue(integration.has_active_consent(ctx, iid, "course_materials"))
        revoked = integration.revoke_consent(ctx, iid, "course_materials")
        self.assertEqual(revoked["status"], "revoked")
        self.assertIsNotNone(revoked["revoked_at"])
        self.assertFalse(integration.has_active_consent(ctx, iid, "course_materials"))

    def test_scope_isolation_and_tenant_isolation(self):
        ctx_a = _ctx("t-a", "u-a")
        ctx_b = _ctx("t-b", "u-b")
        row = integration.register_integration(
            ctx_a, connector_type="canvas", mode="org", client_id="c", secret="s")
        iid = row["integration_id"]
        # scope 互相独立：roster 授权不影响 course_materials 闸门
        integration.grant_consent(ctx_a, iid, "roster", connector_type="canvas")
        self.assertTrue(integration.has_active_consent(ctx_a, iid, "roster"))
        self.assertFalse(integration.has_active_consent(ctx_a, iid, "course_materials"))
        # 租户隔离：B 用户无授权
        self.assertFalse(integration.has_active_consent(ctx_b, iid, "roster"))
        # 列表仅回本用户
        lst = integration.list_consents(ctx_a, iid)
        self.assertEqual(len(lst), 1)
        self.assertEqual(integration.list_consents(ctx_b, iid), [])

    def test_consent_terms_shape(self):
        terms = integration.consent_terms("canvas")
        self.assertEqual(terms["version"], integration.CONSENT_TERMS_VERSION)
        self.assertIn("roster", terms["scopes"])
        self.assertIn("course_materials", terms["scopes"])
        self.assertFalse(terms["cross_border"])  # canvas 国内


class TestIntegrationConfig(WithReset):
    def test_register_encrypts_secret(self):
        ctx = _ctx()
        row = integration.register_integration(
            ctx, connector_type="canvas", mode="org", display_name="试点 Canvas",
            base_url="https://canvas.example.edu", client_id="cid-1",
            secret="super-secret", scopes="read")
        self.assertIsNotNone(row["integration_id"])
        # 落库密文不等于明文
        raw = integration.get_integration(row["integration_id"])
        self.assertNotEqual(raw["encrypted_secret"], "super-secret")
        # 解密回明文
        self.assertEqual(integration.get_integration_secret(row["integration_id"]),
                         "super-secret")
        # 公钥 JWK 在登记后由工具方显式生成（标杆），密文私钥可解密还原
        integration.CanvasConnector.generate_lti_keypair(row["integration_id"])
        raw2 = integration.get_integration(row["integration_id"])
        self.assertIsNotNone(raw2["public_jwk"])
        self.assertIsNotNone(raw2["encrypted_private_key"])
        priv_jwk = json.loads(kms_crypto.decrypt_secret(raw2["encrypted_private_key"]))
        self.assertEqual(priv_jwk["kid"], raw2["kid"])

    def test_register_tenant_isolation(self):
        ctx_a = _ctx("t-a", "u-a")
        ctx_b = _ctx("t-b", "u-b")
        row = integration.register_integration(
            ctx_a, connector_type="canvas", mode="personal", client_id="c", secret="s")
        lst_b = integration.list_integrations(ctx_b)
        self.assertEqual(lst_b, [])

    def test_cross_border_fail_closed(self):
        with self.assertRaises(RuntimeError):
            integration.assert_domestic("google_classroom")
        ctx = _ctx()
        with self.assertRaises(RuntimeError):
            integration.register_integration(
                ctx, connector_type="google_classroom", mode="personal",
                client_id="x", secret="y")

    def test_duplicate_integration_conflict(self):
        ctx = _ctx()
        integration.register_integration(
            ctx, connector_type="canvas", mode="org", client_id="c", secret="s")
        with self.assertRaises(HttpError) as cm:
            integration.register_integration(
                ctx, connector_type="canvas", mode="org", client_id="c2", secret="s2")
        self.assertEqual(cm.exception.status, 409)


class TestOidcStateAndTrust(WithReset):
    def _row(self, ctx=None, config=None):
        return integration.register_integration(
            ctx or _ctx(), connector_type="canvas", mode="personal",
            base_url="https://canvas.example.edu", client_id="cid-1",
            config=config)

    def test_trust_comes_from_registered_config_not_tool_key(self):
        _, platform_pub = kms_crypto.generate_rsa_keypair()
        _, tool_pub = kms_crypto.generate_rsa_keypair()
        row = self._row(config={"oidc_issuer": "https://issuer.example.edu",
                                "oidc_jwks": {"keys": [platform_pub]}})
        issuer, trusted = integration.get_oidc_trust(row)
        self.assertEqual(issuer, "https://issuer.example.edu")
        self.assertEqual(trusted["keys"][0]["kid"], platform_pub["kid"])
        # 工具签名公钥绝不能被误当成 LMS 平台验签公钥。
        tool_only = dict(row)
        tool_only["config_json"] = None
        tool_only["public_jwk"] = json.dumps(tool_pub)
        with self.assertRaises(ValueError):
            integration.get_oidc_trust(tool_only)

    def test_state_is_one_time_and_bound_to_tenant_user_integration(self):
        ctx = _ctx("t-a", "u-a")
        row = self._row(ctx)
        iid = row["integration_id"]
        state = secrets.token_urlsafe(32)
        integration.create_oidc_state(ctx, iid, state, "server-nonce")
        for other in (_ctx("t-b", "u-a"), _ctx("t-a", "u-b")):
            with self.assertRaises(HttpError) as cm:
                integration.consume_oidc_state(other, iid, state)
            self.assertEqual(cm.exception.status, 400)
            self.assertEqual(cm.exception.payload["error"], "OIDC_STATE_INVALID")
        consumed = integration.consume_oidc_state(ctx, iid, state)
        self.assertEqual(consumed["nonce"], "server-nonce")
        with self.assertRaises(HttpError) as replay:
            integration.consume_oidc_state(ctx, iid, state)
        self.assertEqual(replay.exception.payload["error"], "OIDC_STATE_INVALID")

    def test_expired_state_is_rejected(self):
        ctx = _ctx()
        row = self._row(ctx)
        state = secrets.token_urlsafe(32)
        integration.create_oidc_state(ctx, row["integration_id"], state, "n")
        _CONN.execute("UPDATE oidc_login_state SET expires_at=? WHERE state=?",
                      (int(time.time()) - 1, state))
        _CONN.commit()
        with self.assertRaises(HttpError) as cm:
            integration.consume_oidc_state(ctx, row["integration_id"], state)
        self.assertEqual(cm.exception.payload["error"], "OIDC_STATE_INVALID")


class TestExternalIdentity(WithReset):
    def test_upsert_and_unique(self):
        ctx = _ctx()
        a = integration.upsert_external_identity(
            ctx, provider="canvas", external_user_id="ext-1",
            external_name="张三", external_email="z@x.com", role="student")
        self.assertIsNotNone(a["link_id"])
        # 同一 (tenant, provider, external_user_id) 更新而非新增
        b = integration.upsert_external_identity(
            ctx, provider="canvas", external_user_id="ext-1",
            external_name="张三(改)", role="student")
        self.assertEqual(a["link_id"], b["link_id"])
        self.assertEqual(b["external_name"], "张三(改)")
        lst = integration.list_external_identities(ctx, "canvas")
        self.assertEqual(len(lst), 1)
        # 跨 provider 不冲突
        integration.upsert_external_identity(
            ctx, provider="moodle", external_user_id="ext-1")
        self.assertEqual(len(integration.list_external_identities(ctx)), 2)


class TestCanvasConnector(WithReset):
    def test_jwks_doc(self):
        _, pub = kms_crypto.generate_rsa_keypair()
        row = {"public_jwk": pub}
        doc = integration.CanvasConnector.jwks(row)
        self.assertIn("keys", doc)
        self.assertEqual(doc["keys"][0]["kid"], pub["kid"])

    def test_validate_id_token(self):
        priv, pub = kms_crypto.generate_rsa_keypair()
        now = int(time.time())
        payload = {
            "iss": "https://canvas.example.edu", "aud": "cid-1",
            "sub": "lms-user-123", "nonce": "n1", "exp": now + 600, "iat": now,
            "name": "张三", "email": "z@x.com",
            "roles": ["http://purl.imsglobal.org/vocab/lis/v2#Learner"],
            "https://purl.imsglobal.org/spec/lti/claim/message_type":
                "LtiResourceLinkRequest",
            "https://purl.imsglobal.org/spec/lti/claim/": {
                "person_name": "张三", "person_email": "z@x.com"},
        }
        token = kms_crypto.sign_jws(payload, priv)
        ident = integration.CanvasConnector.validate_id_token(
            token, pub, client_id="cid-1",
            issuer="https://canvas.example.edu", expected_nonce="n1")
        self.assertEqual(ident["external_user_id"], "lms-user-123")
        self.assertEqual(ident["external_name"], "张三")
        self.assertEqual(ident["role"], "student")

    def test_validate_id_token_rejects_bad_nonce(self):
        priv, pub = kms_crypto.generate_rsa_keypair()
        now = int(time.time())
        payload = {"iss": "i", "aud": "c", "sub": "s", "nonce": "n1",
                   "exp": now + 600, "iat": now,
                   "https://purl.imsglobal.org/spec/lti/claim/message_type":
                       "LtiResourceLinkRequest"}
        token = kms_crypto.sign_jws(payload, priv)
        with self.assertRaises(ValueError):
            integration.CanvasConnector.validate_id_token(
                token, pub, client_id="c", issuer="i", expected_nonce="WRONG")

    def test_validate_id_token_rejects_wrong_aud(self):
        priv, pub = kms_crypto.generate_rsa_keypair()
        now = int(time.time())
        payload = {"iss": "i", "aud": "c", "sub": "s", "nonce": "n1",
                   "exp": now + 600, "iat": now,
                   "https://purl.imsglobal.org/spec/lti/claim/message_type":
                       "LtiResourceLinkRequest"}
        token = kms_crypto.sign_jws(payload, priv)
        with self.assertRaises(ValueError):
            integration.CanvasConnector.validate_id_token(
                token, pub, client_id="OTHER", issuer="i", expected_nonce="n1")

    def test_norm_roster(self):
        nrps = {"members": [
            {"user_id": "u1", "name": "甲", "email": "a@x.com",
             "roles": ["http://purl.imsglobal.org/vocab/lis/v2#Learner"]},
            {"user_id": "u2", "name": "乙", "roles": ["http://purl.imsglobal.org/vocab/lis/v2#Instructor"]},
            {"name": "无 id 跳过"},
        ]}
        out = integration.CanvasConnector.norm_roster(nrps)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["role"], "student")
        self.assertEqual(out[1]["role"], "teacher")

    def test_norm_materials(self):
        files = {"files": [
            {"filename": "lecture1.pdf", "size": 100, "url": "/files/1/download"},
            {"filename": "notes.txt", "size": 10, "url": "https://x/files/9"},
            {"filename": "bad.exe"},
        ]}
        out = integration.CanvasConnector.norm_materials(files, "https://canvas.edu")
        self.assertEqual(len(out), 3)
        by_title = {m["title"]: m for m in out}
        self.assertEqual(by_title["lecture1.pdf"]["kind"], "doc")
        self.assertTrue(by_title["lecture1.pdf"]["content_url"].startswith("https://canvas.edu"))
        self.assertEqual(by_title["notes.txt"]["content_url"], "https://x/files/9")

    def test_import_materials(self):
        ctx = _ctx()
        integration_row = {"connector_type": "canvas", "display_name": "试点",
                           "base_url": "https://canvas.edu"}
        materials = [
            {"title": "a.txt", "ext": ".txt", "kind": "doc", "content_url": "",
             "size": 5},
            {"title": "b.pdf", "ext": ".pdf", "kind": "doc", "content_url": "",
             "size": 5},
            {"title": "c.exe", "ext": ".exe", "kind": "doc", "content_url": "",
             "size": 5},  # 不在白名单 → skipped
        ]
        store = {"a.txt": b"hello world", "b.pdf": b"%PDF-1.4 fake", "c.exe": b"x"}

        def content_for(m):
            return store.get(m["title"])

        summary = integration.CanvasConnector.import_materials(
            ctx, integration_row, materials, content_for=content_for)
        self.assertEqual(summary["imported"], 2)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(summary["failed"], 0)
        # 落库校验：user_course + 2 个 user_asset + 2 个 user_course_item
        course = _CONN.execute(
            "SELECT * FROM user_course WHERE tenant_id=? AND user_id=? AND status='READY'",
            (ctx["tenant_id"], ctx["user_id"])).fetchone()
        self.assertIsNotNone(course)
        assets = _CONN.execute(
            "SELECT COUNT(*) AS n FROM user_asset WHERE course_id=?",
            (course["course_id"],)).fetchone()
        self.assertEqual(assets["n"], 2)
        items = _CONN.execute(
            "SELECT COUNT(*) AS n FROM user_course_item WHERE course_id=?",
            (course["course_id"],)).fetchone()
        self.assertEqual(items["n"], 2)


class TestSyncJob(WithReset):
    def test_create_and_update(self):
        ctx = _ctx()
        row = integration.register_integration(
            ctx, connector_type="canvas", mode="org", client_id="c", secret="s")
        job = integration.create_sync_job(ctx, row["integration_id"], "roster")
        self.assertEqual(job["status"], "pending")
        integration.update_sync_job(job["job_id"], status="success",
                                    total=3, imported=3)
        j2 = integration.get_sync_job(job["job_id"])
        self.assertEqual(j2["imported"], 3)
        self.assertEqual(j2["status"], "success")
        self.assertIsNotNone(j2["finished_at"])

    def test_list_order_stable_within_same_second(self):
        """同秒多个 job（created_at 秒级精度）时，列表顺序必须稳定：最新插入排最前。"""
        ctx = _ctx()
        row = integration.register_integration(
            ctx, connector_type="canvas", mode="org", client_id="c", secret="s")
        j1 = integration.create_sync_job(ctx, row["integration_id"], "roster")
        j2 = integration.create_sync_job(ctx, row["integration_id"], "materials")
        j3 = integration.create_sync_job(ctx, row["integration_id"], "roster")
        jobs = integration.list_sync_jobs(ctx, row["integration_id"])
        self.assertEqual([j["kind"] for j in jobs],
                         ["roster", "materials", "roster"])
        self.assertEqual(jobs[0]["job_id"], j3["job_id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
