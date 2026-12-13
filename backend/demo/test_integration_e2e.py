#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨软件接入层 · HTTP 端到端（architecture/26 路由落地验证）。

需与本脚本【同一条命令】内启动服务（后台进程会随命令结束被回收）。
用环境变量 DEMO_DB 指向临时库，可重复运行且不污染开发库 demo.db：

    PY=python
    export DEMO_DB="$(mktemp -u).db"
    $PY server.py --port 8901 > /tmp/integ_server.log 2>&1 & PID=$!
    $PY -c "import time;time.sleep(1.5)"
    $PY test_integration_e2e.py --port 8901
    RC=$?; kill $PID 2>/dev/null; exit $RC

覆盖：登录 → connectors 列表 → 登记 canvas 集成(自动生成 JWKS) → 列表/密钥发布 →
OIDC 回调验签落外部身份 → roster 同步 → 资料同步落库 → jobs 查询。
"""
from __future__ import annotations

import base64
import json
import sys
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

PORT = 8901
if "--port" in sys.argv:
    try:
        _i = sys.argv.index("--port")
        PORT = int(sys.argv[_i + 1])
        del sys.argv[_i:_i + 2]
    except (ValueError, IndexError):
        pass
BASE = "http://127.0.0.1:%d" % PORT
PW = "trial2026"
ACCOUNT = ("qihang-demo", "trial2026")  # 机构试用账号（username, password）

# 绕过本沙箱对 127.0.0.1 走系统代理导致连接失败（历史铁律）
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
TOKEN = {"v": None}


def req(method, path, body=None, query=None):
    url = BASE + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"}
    if TOKEN["v"]:
        headers["Authorization"] = "Bearer " + TOKEN["v"]
    r = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _OPENER.open(r, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, (json.loads(raw) if raw else {})
        except ValueError:
            return e.code, {"raw": raw}


def gen_keys():
    """本地生成一对 RSA（模拟 LMS 平台密钥），用于签发并验签 id_token。"""
    import kms_crypto
    return kms_crypto.generate_rsa_keypair()


_REG = {}  # mode -> integration_id（每种模式只登记一次，避免 409）
_PLATFORM_KEYS = {}  # mode -> (private_jwk, public_jwk)，仅测试进程持有私钥


def _register(mode: str) -> str:
    if mode in _REG:
        return _REG[mode]
    priv, pub = gen_keys()
    _PLATFORM_KEYS[mode] = (priv, pub)
    st, obj = req("POST", "/api/integration/register", {
        "connector_type": "canvas", "mode": mode,
        "display_name": "试点 %s" % mode, "base_url": "https://canvas.example.edu",
        "client_id": "cid-%s" % mode, "secret": "sup3r", "lti_signing": True,
        "config": {"oidc_issuer": "https://canvas.example.edu",
                   "oidc_jwks": {"keys": [pub]}}})
    assert st == 200, obj
    _REG[mode] = obj["integration"]["integration_id"]
    return _REG[mode]


def _begin_oidc(integration_id: str) -> dict:
    st, obj = req("POST", "/api/integration/oidc/login",
                  {"integration_id": integration_id, "target_link_uri": "https://tool.example/launch"})
    assert st == 200, obj
    return obj


def _make_id_token(mode: str, login: dict, *, private_key=None,
                   issuer="https://canvas.example.edu", nonce=None, sub=None) -> str:
    import kms_crypto
    now = int(time.time())
    payload = {
        "iss": issuer, "aud": "cid-%s" % mode,
        "sub": sub or ("lms-user-%d" % time.time_ns()),
        "nonce": nonce if nonce is not None else login["nonce"],
        "exp": now + 600, "iat": now, "name": "试点用户",
        "roles": ["http://purl.imsglobal.org/vocab/lis/v2#Instructor"],
        "https://purl.imsglobal.org/spec/lti/claim/message_type":
            "LtiResourceLinkRequest"}
    key = private_key or _PLATFORM_KEYS[mode][0]
    return kms_crypto.sign_jws(payload, key)


_GRANTED = set()  # (integration_id, scope) 已授权（授权是幂等 UPSERT，重复调用亦安全）


def _grant_consent(integration_id: str, scope: str):
    if (integration_id, scope) in _GRANTED:
        return
    st, obj = req("POST", "/api/integration/consent/grant",
                  {"integration_id": integration_id, "scope": scope})
    assert st == 200, obj
    _GRANTED.add((integration_id, scope))


class IntegrationE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        st, obj = req("POST", "/api/login",
                      {"username": ACCOUNT[0], "password": ACCOUNT[1]})
        assert st == 200 and "token" in obj, "登录失败: %s %s" % (st, obj)
        TOKEN["v"] = obj["token"]

    def test_01_connectors(self):
        st, obj = req("GET", "/api/integration/connectors")
        self.assertEqual(st, 200)
        types = {c["type"] for c in obj["connectors"]}
        self.assertIn("canvas", types)
        # 跨境 connector 标记存在但不开放
        gc = next(c for c in obj["connectors"] if c["type"] == "google_classroom")
        self.assertTrue(gc["cross_border"])

    def test_02_register_and_jwks(self):
        iid = _register("org")
        st, obj = req("GET", "/api/integration/list")
        self.assertEqual(st, 200)
        integ = next(x for x in obj["integrations"] if x["integration_id"] == iid)
        self.assertNotIn("encrypted_secret", integ)
        self.assertTrue(integ["has_secret"])
        # JWKS 发布（工具公钥明文）
        st2, jwks = req("GET", "/api/integration/jwks/" + iid)
        self.assertEqual(st2, 200)
        self.assertIn("keys", jwks)
        self.assertEqual(len(jwks["keys"]), 1)
        self.assertEqual(jwks["keys"][0]["kty"], "RSA")

    def test_03_oidc_link(self):
        iid = _register("personal")
        login = _begin_oidc(iid)
        token = _make_id_token("personal", login, sub="lms-teacher-9")
        st, obj = req("POST", "/api/integration/oidc/callback", {
            "integration_id": iid, "id_token": token, "state": login["state"]})
        self.assertEqual(st, 200, obj)
        self.assertEqual(obj["identity"]["external_user_id"], "lms-teacher-9")
        self.assertEqual(obj["identity"]["role"], "teacher")

    def test_04_roster_sync(self):
        iid = _register("personal")
        _grant_consent(iid, "roster")
        nrps = {"members": [
            {"user_id": "u-1", "name": "甲", "email": "a@x.com",
             "roles": ["http://purl.imsglobal.org/vocab/lis/v2#Learner"]},
            {"user_id": "u-2", "name": "乙",
             "roles": ["http://purl.imsglobal.org/vocab/lis/v2#Instructor"]}]}
        st, obj = req("POST", "/api/integration/sync/" + iid,
                      {"kind": "roster", "nrps": nrps})
        self.assertEqual(st, 200, obj)
        self.assertEqual(obj["imported"], 2)
        st2, ids = req("GET", "/api/integration/identities", query={"provider": "canvas"})
        self.assertEqual(st2, 200)
        synced = {i["external_user_id"] for i in ids["identities"]}
        self.assertIn("u-1", synced)
        self.assertIn("u-2", synced)

    def test_05_materials_sync(self):
        iid = _register("personal")
        _grant_consent(iid, "course_materials")
        files = {"files": [
            {"filename": "lecture1.txt", "size": 11, "url": "/f/1"},
            {"filename": "notes.pdf", "size": 9, "url": "/f/2"}]}
        contents = {
            "lecture1.txt": base64.b64encode(b"hello world").decode(),
            "notes.pdf": base64.b64encode(b"%PDF-1.4 fake").decode()}
        st, obj = req("POST", "/api/integration/sync/" + iid, {
            "kind": "materials", "files": files, "contents": contents})
        self.assertEqual(st, 200, obj)
        self.assertEqual(obj["summary"]["imported"], 2)
        self.assertEqual(obj["summary"]["skipped"], 0)
        self.assertEqual(obj["summary"]["failed"], 0)

    def test_06_jobs(self):
        iid = _register("personal")
        _grant_consent(iid, "roster")
        nrps = {"members": [{"user_id": "z1", "roles": ["http://purl.imsglobal.org/vocab/lis/v2#Learner"]}]}
        req("POST", "/api/integration/sync/" + iid, {"kind": "roster", "nrps": nrps})
        st, obj = req("GET", "/api/integration/jobs", query={"integration_id": iid})
        self.assertEqual(st, 200)
        self.assertTrue(len(obj["jobs"]) >= 1)
        self.assertEqual(obj["jobs"][0]["kind"], "roster")

    def test_07_consent_gate_403_then_200(self):
        """无授权同步 403 CONSENT_REQUIRED；授权后 200。撤回后再次 403。"""
        iid = _register("org")
        nrps = {"members": [{"user_id": "g1", "roles": ["http://purl.imsglobal.org/vocab/lis/v2#Learner"]}]}
        # 未授权 → 403
        st, obj = req("POST", "/api/integration/sync/" + iid, {"kind": "roster", "nrps": nrps})
        self.assertEqual(st, 403, obj)
        self.assertEqual(obj.get("error"), "CONSENT_REQUIRED")
        # 授权 roster → 200
        _grant_consent(iid, "roster")
        st, obj = req("POST", "/api/integration/sync/" + iid, {"kind": "roster", "nrps": nrps})
        self.assertEqual(st, 200, obj)
        self.assertEqual(obj["imported"], 1)
        # 撤回 → 再次 403
        req("POST", "/api/integration/consent/revoke",
            {"integration_id": iid, "scope": "roster"})
        st, obj = req("POST", "/api/integration/sync/" + iid, {"kind": "roster", "nrps": nrps})
        self.assertEqual(st, 403, obj)
        self.assertEqual(obj.get("error"), "CONSENT_REQUIRED")
        # 授权记录列表确认已撤回
        st, obj = req("GET", "/api/integration/consent/list",
                      query={"integration_id": iid})
        self.assertEqual(st, 200)
        self.assertEqual(obj["consents"][0]["status"], "revoked")

    def test_08_oidc_rejects_forged_self_signed_key(self):
        iid = _register("personal")
        login = _begin_oidc(iid)
        attacker_priv, attacker_pub = gen_keys()
        token = _make_id_token("personal", login, private_key=attacker_priv,
                               sub="forged-self-signed")
        st, obj = req("POST", "/api/integration/oidc/callback", {
            "integration_id": iid, "id_token": token, "state": login["state"],
            "trusted_jwk": attacker_pub, "trusted_jwks": {"keys": [attacker_pub]},
            "issuer": "https://canvas.example.edu", "nonce": login["nonce"]})
        self.assertEqual(st, 400, obj)
        self.assertEqual(obj["error"], "LTI_TOKEN_INVALID")

    def test_09_oidc_rejects_wrong_issuer(self):
        iid = _register("personal")
        login = _begin_oidc(iid)
        token = _make_id_token("personal", login, issuer="https://attacker.example")
        st, obj = req("POST", "/api/integration/oidc/callback", {
            "integration_id": iid, "id_token": token, "state": login["state"],
            "issuer": "https://attacker.example"})
        self.assertEqual(st, 400, obj)
        self.assertEqual(obj["error"], "LTI_TOKEN_INVALID")
        self.assertIn("iss", obj["message"])

    def test_10_oidc_rejects_wrong_nonce_despite_body_override(self):
        iid = _register("personal")
        login = _begin_oidc(iid)
        token = _make_id_token("personal", login, nonce="wrong-nonce")
        st, obj = req("POST", "/api/integration/oidc/callback", {
            "integration_id": iid, "id_token": token, "state": login["state"],
            "nonce": login["nonce"]})
        self.assertEqual(st, 400, obj)
        self.assertEqual(obj["error"], "LTI_TOKEN_INVALID")
        self.assertIn("nonce", obj["message"])

    def test_11_oidc_rejects_replayed_state(self):
        iid = _register("personal")
        login = _begin_oidc(iid)
        token = _make_id_token("personal", login, sub="replay-check")
        body = {"integration_id": iid, "id_token": token, "state": login["state"]}
        st, obj = req("POST", "/api/integration/oidc/callback", body)
        self.assertEqual(st, 200, obj)
        st2, obj2 = req("POST", "/api/integration/oidc/callback", body)
        self.assertEqual(st2, 400, obj2)
        self.assertEqual(obj2["error"], "OIDC_STATE_INVALID")

    def test_12_oidc_rejects_cross_tenant_state_binding(self):
        qihang_token = TOKEN["v"]
        try:
            iid_a = _register("personal")
            login_a = _begin_oidc(iid_a)
            token_a = _make_id_token("personal", login_a, sub="cross-tenant-check")
            st, obj = req("POST", "/api/login",
                          {"username": "wendu-demo", "password": PW})
            self.assertEqual(st, 200, obj)
            TOKEN["v"] = obj["token"]
            _, other_pub = gen_keys()
            st, obj = req("POST", "/api/integration/register", {
                "connector_type": "canvas", "mode": "personal",
                "base_url": "https://canvas.example.edu", "client_id": "cid-wendu",
                "config": {"oidc_issuer": "https://canvas.example.edu",
                           "oidc_jwks": {"keys": [other_pub]}}})
            self.assertEqual(st, 200, obj)
            iid_b = obj["integration"]["integration_id"]
            st, obj = req("POST", "/api/integration/oidc/callback", {
                "integration_id": iid_b, "id_token": token_a, "state": login_a["state"]})
            self.assertEqual(st, 400, obj)
            self.assertEqual(obj["error"], "OIDC_STATE_INVALID")
        finally:
            TOKEN["v"] = qihang_token

    def test_13_oidc_ignores_all_client_trust_override_fields(self):
        iid = _register("personal")
        login = _begin_oidc(iid)
        token = _make_id_token("personal", login, sub="server-trust-check")
        attacker_priv, attacker_pub = gen_keys()
        st, obj = req("POST", "/api/integration/oidc/callback", {
            "integration_id": iid, "id_token": token, "state": login["state"],
            "trusted_jwk": attacker_pub, "trusted_jwks": {"keys": [attacker_pub]},
            "issuer": "https://attacker.example", "nonce": "attacker-nonce"})
        self.assertEqual(st, 200, obj)
        self.assertEqual(obj["identity"]["external_user_id"], "server-trust-check")

    def test_14_unimplemented_moodle_remains_501(self):
        st, obj = req("POST", "/api/integration/register", {
            "connector_type": "moodle", "mode": "personal",
            "base_url": "https://moodle.example.edu", "client_id": "moodle-cid"})
        self.assertEqual(st, 200, obj)
        iid = obj["integration"]["integration_id"]
        for path, body in (
                ("/api/integration/oidc/login", {"integration_id": iid}),
                ("/api/integration/oidc/callback", {"integration_id": iid}),
                ("/api/integration/sync/" + iid, {"kind": "roster", "nrps": {}})):
            st, obj = req("POST", path, body)
            self.assertEqual(st, 501, obj)
            self.assertEqual(obj["error"], "NOT_IMPLEMENTED")


if __name__ == "__main__":
    unittest.main(verbosity=2)
