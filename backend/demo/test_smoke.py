#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AI 学习平台 · 师生关联与教学闭环 · 演示后端真实冒烟测试

零依赖：Python 3 标准库 unittest + urllib，不安装任何第三方包。
服务需与本脚本在【同一条命令】内启动（后台进程会随 Bash 命令结束被回收）：

    PY=python
    $PY server.py --port 8899 > /tmp/demo_server.log 2>&1 & PID=$!
    $PY -c "import time;time.sleep(1)"
    $PY test_smoke.py --port 8899
    RC=$?; kill $PID 2>/dev/null; exit $RC

覆盖 9 项（方法名数字前缀保证执行顺序，用例间通过同一服务实例的状态递进）：
  01 健康检查
  02 三组机构试用账号 + 老师/学生账号登录（共 7 个账号）
  03 各账号 bootstrap 机构/课程树/讲义互不相同 + 伪造 tenant_id 被忽略并回显
  04 跨机构读资料 403（资料详情 + 越权演示接口，均带 constraints[]）
  05 老师发重点并按班级扇出（fanout_count / suggestions / 三层裁决 constraints[]）
  06 学生收件箱有提醒与待采纳建议（含可解释 reason）
  07 纳入计划且重复采纳幂等 + 计划表刷新不重复写入
  08 老师学情看板不含私人笔记原文、学生实名脱敏
  09 计划来源 chip 四色（额外）
"""
from __future__ import annotations

import json
import sys
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

# ---------------------------------------------------------------------------
# --port 解析：必须在 unittest.main() 之前把自定义参数从 sys.argv 摘掉
# ---------------------------------------------------------------------------
PORT = 8899
if "--port" in sys.argv:
    try:
        _i = sys.argv.index("--port")
        PORT = int(sys.argv[_i + 1])
        del sys.argv[_i:_i + 2]
    except (ValueError, IndexError):
        pass
BASE = "http://127.0.0.1:%d" % PORT

# 与 server.py 常量 / USERS 保持一致
PW = "trial2026"
ACCOUNTS = {
    "qihang_trial": "qihang-demo",
    "wendu_trial": "wendu-demo",
    "self_trial": "self-demo",
    "teacher_qh": "teacher-qihang",
    "teacher_wd": "teacher-wendu",
    "stu_qh": "stu-qihang-01",
    "stu_wd": "stu-wendu-01",
}

# 跨用例共享状态（同一服务实例，按方法名数字前缀顺序执行）
STATE = {}


def req(method, path, token=None, body=None, query=None, extra_headers=None):
    """返回 (status, obj)；HTTPError 也把 JSON body 读出来，便于断言 403 结构。

    extra_headers 用于模拟发布平台反代覆盖 / 注入鉴权头的场景（第 10 项回归）。
    """
    url = BASE + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if extra_headers:
        headers.update(extra_headers)
    r = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(r, timeout=8) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, (json.loads(raw) if raw else {})
        except ValueError:
            return e.code, {"raw": raw}


def wait_ready(timeout=8.0):
    """等服务就绪（不属于端口占用重试，只是固定短轮询握手）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            st, _ = req("GET", "/api/health")
            if st == 200:
                return True
        except Exception:
            pass
        time.sleep(0.3)
    return False


class SmokeTest(unittest.TestCase):

    # 1 ---------------------------------------------------------------------
    def test_01_health(self):
        st, obj = req("GET", "/api/health")
        self.assertEqual(st, 200, obj)
        self.assertTrue(obj.get("ok"), obj)
        self.assertEqual(obj.get("service"), "demo-backend", obj)
        self.assertIn("db", obj)

    # 2 ---------------------------------------------------------------------
    def test_02_login_all_accounts(self):
        tokens, tenants = {}, {}
        for key, uname in ACCOUNTS.items():
            st, obj = req("POST", "/api/login",
                          body={"username": uname, "password": PW})
            self.assertEqual(st, 200, "%s -> %s" % (uname, obj))
            self.assertTrue(obj.get("ok"), uname)
            self.assertTrue(obj.get("token"), "token 为空: " + uname)
            self.assertIn("tenant", obj)
            self.assertIn("tenant_id", obj["tenant"])
            self.assertEqual(obj["user"]["username"], uname)
            tokens[key] = obj["token"]
            tenants[key] = obj["tenant"]["tenant_id"]
        STATE["tokens"] = tokens
        # 三组机构试用账号分属不同租户
        self.assertEqual(
            len({tenants[k] for k in ("qihang_trial", "wendu_trial", "self_trial")}),
            3, "三组试用账号应分属 3 个不同租户")

    # 3 ---------------------------------------------------------------------
    def test_03_bootstrap_diff_per_tenant(self):
        t = STATE["tokens"]
        snaps = {}
        for k in ("qihang_trial", "wendu_trial", "self_trial"):
            st, obj = req("GET", "/api/bootstrap", token=t[k],
                          query={"tenant_id": "t-forged-999"})  # 伪造值应被忽略并回显
            self.assertEqual(st, 200, obj)
            self.assertEqual(obj["tenant_source"], "token(auth_session)")
            self.assertIn("t-forged-999", str(obj.get("ignored_query_tenant_id")))
            self.assertTrue(obj["courses"], "课程树为空")
            self.assertTrue(obj["materials"], "机构资料为空")
            self.assertTrue(obj["knowledge_points"], "知识点为空")
            self.assertEqual(len(obj["source_chips"]), 4, "来源 chip 应为四色")
            snaps[k] = obj
        self.assertEqual(len({snaps[k]["tenant"]["tenant_id"] for k in snaps}), 3,
                         "三家机构 tenant_id 应互不相同")
        self.assertEqual(len({snaps[k]["tenant"]["name"] for k in snaps}), 3,
                         "机构品牌名应互不相同")
        self.assertEqual(
            len({tuple(c["title"] for c in snaps[k]["courses"]) for k in snaps}), 3,
            "课程树应互不相同")
        self.assertEqual(
            len({tuple(m["title"] for m in snaps[k]["materials"]) for k in snaps}), 3,
            "讲义/资料应互不相同")

    # 4 ---------------------------------------------------------------------
    def test_04_cross_tenant_read_403(self):
        t = STATE["tokens"]["qihang_trial"]
        # ① 直接拿 A 机构 token 访问 B 机构资料详情
        st, obj = req("GET", "/api/materials/wd-m01", token=t)
        self.assertEqual(st, 403, obj)
        self.assertFalse(obj.get("ok"))
        self.assertTrue(obj.get("constraints"), "403 需带可解释 constraints[]")
        c = obj["constraints"][0]
        self.assertTrue(c.get("reason") and c.get("action_hint"))
        self.assertEqual(obj.get("enforced_tenant_id"), "t-qihang")
        self.assertEqual(obj.get("resource_tenant_id"), "t-wendu")
        # ② 越权演示接口：body 里伪造的 tenant_id 被忽略并回显
        st2, obj2 = req("POST", "/api/admin/try-cross-tenant", token=t,
                        body={"tenant_id": "t-wendu-FORGED",
                              "target_tenant_id": "t-wendu",
                              "material_id": "wd-m01"})
        self.assertEqual(st2, 403, obj2)
        self.assertTrue(obj2.get("constraints"))
        self.assertEqual(obj2.get("ignored_body_tenant_id"), "t-wendu-FORGED")
        self.assertEqual(obj2.get("enforced_tenant_id"), "t-qihang")
        self.assertEqual(obj2.get("attempted_target_tenant_id"), "t-wendu")

    # 5 ---------------------------------------------------------------------
    def test_05_teacher_publish_fanout(self):
        t = STATE["tokens"]["teacher_qh"]
        st, obj = req("POST", "/api/teacher/instructions", token=t, body={
            "class_id": "qh-class-01", "type": "error_prone", "scope_type": "kp",
            "scope_ref_id": "kp-qh-01", "priority": "P1",
            "content": "易错：把『实践是认识的来源』与『实践是检验真理的唯一标准』混用，务必辨析。",
        })
        self.assertEqual(st, 200, obj)
        self.assertTrue(obj.get("ok"), obj)
        self.assertGreaterEqual(obj.get("fanout_count", 0), 1, "应至少扇出 1 名学生")
        self.assertTrue(obj.get("deliveries"), "应有 delivery 扇出记录")
        self.assertTrue(obj.get("suggestions"), "应生成建议池（draft）")
        self.assertEqual(obj["adjudication"]["apply_mode"], "suggest_only")
        cons = obj["adjudication"]["constraints"]
        self.assertTrue(cons, "三层裁决应产出 constraints[]")
        for c in cons:
            self.assertTrue(c.get("reason"), "constraints[].reason 须非空")
            self.assertTrue(c.get("action_hint"), "constraints[].action_hint 须非空")
        STATE["instruction_id"] = obj["instruction_id"]

    # 6 ---------------------------------------------------------------------
    def test_06_student_inbox_reminder_and_suggestion(self):
        t = STATE["tokens"]["stu_qh"]
        st, obj = req("GET", "/api/student/inbox", token=t)
        self.assertEqual(st, 200, obj)
        self.assertTrue(obj.get("reminders"), "应有老师重点提醒")
        self.assertTrue(obj.get("suggestions"), "应有待采纳建议")
        s = obj["suggestions"][0]
        self.assertEqual(s.get("status"), "draft")
        self.assertEqual(s.get("source_chip"), "teacher")
        self.assertTrue(s.get("constraints"), "建议需带可解释 constraints")
        self.assertTrue(s.get("diff"), "建议需带 plan diff")
        reasons = [c.get("reason") for c in s["constraints"]] + \
                  [d.get("reason") for d in s["diff"]]
        self.assertTrue(all(reasons), "可解释 reason 须全部非空: %s" % reasons)
        STATE["sid"] = s["suggestion_id"]

    # 7 ---------------------------------------------------------------------
    def test_07_adopt_idempotent(self):
        t = STATE["tokens"]["stu_qh"]
        sid = STATE["sid"]
        st1, o1 = req("POST", "/api/student/inbox/%s/adopt" % sid, token=t, body={})
        self.assertEqual(st1, 200, o1)
        self.assertFalse(o1.get("already"), "首次采纳 already 应为 False")
        self.assertGreaterEqual(o1.get("count", 0), 1, "应写入至少 1 条 plan_item")
        first_ids = o1["plan_item_ids"]
        # 重复采纳：幂等命中，返回同一组 plan_item_id
        st2, o2 = req("POST", "/api/student/inbox/%s/adopt" % sid, token=t, body={})
        self.assertEqual(st2, 200, o2)
        self.assertTrue(o2.get("already"), "重复采纳 already 应为 True")
        self.assertEqual(o2["plan_item_ids"], first_ids, "幂等：plan_item_ids 须完全一致")
        # 计划表刷新，且不重复写入
        st3, o3 = req("GET", "/api/student/plan", token=t)
        self.assertEqual(st3, 200, o3)
        self.assertGreaterEqual(o3.get("teacher_items", 0), len(first_ids))
        teacher_ids = [i["id"] for i in o3["plan_items"] if i["source"] == "teacher"]
        for pid in first_ids:
            self.assertEqual(teacher_ids.count(pid), 1, "plan_item 不应重复: " + pid)

    # 8 ---------------------------------------------------------------------
    def test_08_dashboard_no_private_note(self):
        t = STATE["tokens"]["teacher_qh"]
        st, obj = req("GET", "/api/teacher/dashboard", token=t,
                      query={"class_id": "qh-class-01"})
        self.assertEqual(st, 200, obj)
        self.assertTrue(obj.get("ok"))
        self.assertEqual(obj["aggregation_level"], "class")
        self.assertFalse(obj["privacy"]["private_notes_included"])
        self.assertIn("private_note.content", obj["privacy"]["excluded_fields"])
        text = json.dumps(obj, ensure_ascii=False)
        for secret in ("周三晚再刷一遍认识论", "【私人笔记", "搞混"):
            self.assertNotIn(secret, text, "看板泄露私人笔记原文: " + secret)
        self.assertNotIn("李同学", text, "看板不应出现学生实名")
        self.assertIn("李*", obj.get("students_masked", []), "学生名应脱敏为 李*")

    # 9 ---------------------------------------------------------------------
    def test_09_plan_source_chips(self):
        t = STATE["tokens"]["stu_qh"]
        st, obj = req("GET", "/api/student/plan", token=t)
        self.assertEqual(st, 200, obj)
        self.assertEqual(len(obj["source_chips"]), 4)
        chips = {k: v["color"] for k, v in obj["source_chips"].items()}
        self.assertEqual(chips.get("org"), "#A24B2B")
        self.assertEqual(chips.get("teacher"), "#B8935A")
        self.assertEqual(chips.get("mine"), "#6B5B8A")
        self.assertEqual(chips.get("ai"), "#4A6B8A")
        sources = {i["source"] for i in obj["plan_items"]}
        self.assertIn("ai", sources, "应含 AI 生成(蓝)来源")
        self.assertIn("teacher", sources, "应含老师辅导(橙)来源")

    # 10 --------------------------------------------------------------------
    def test_10_multichannel_token_survives_proxy_override(self):
        """发布平台反代覆盖 Authorization / X-Token 时，验签择优仍能放行。

        线上实测：客户端发出 180 字符 token，服务端收到 379 字符平台固定凭证。
        回归锁：被注入的假凭证不得被当作身份，但自定义头 / query / Cookie 里的
        真 token 必须能救活请求；且 tenant_id 仍只取自验签通过的 payload。
        """
        t = STATE["tokens"]["qihang_trial"]
        fake = "PLATFORM-INJECTED-" + "x" * 360  # 379 字符量级的假凭证
        # ① 标准头被覆盖，但自定义头带真 token → 200，且仍是本机构
        st, obj = req("GET", "/api/bootstrap", token=fake,
                      extra_headers={"X-Demo-Session": t})
        self.assertEqual(st, 200, obj)
        self.assertTrue(obj.get("ok"))
        self.assertEqual(obj["tenant"]["tenant_id"], "t-qihang")
        # ② query 通道兜底（自定义头也被剥离时）
        st2, obj2 = req("GET", "/api/bootstrap", token=fake, query={"_tk": t})
        self.assertEqual(st2, 200, obj2)
        self.assertEqual(obj2["tenant"]["tenant_id"], "t-qihang")
        # ③ Cookie 通道兜底
        st3, obj3 = req("GET", "/api/bootstrap", token=fake,
                        extra_headers={"Cookie": "demo_session=" + t})
        self.assertEqual(st3, 200, obj3)
        self.assertEqual(obj3["tenant"]["tenant_id"], "t-qihang")
        # ④ 全部通道都是假凭证 → 必须 401（假凭证绝不提升为身份）
        st4, obj4 = req("GET", "/api/bootstrap", token=fake,
                        extra_headers={"X-Demo-Session": fake, "X-Token": fake,
                                       "X-Session-Token": fake},
                        query={"_tk": fake})
        self.assertEqual(st4, 401, obj4)
        self.assertEqual(obj4.get("error"), "UNAUTHORIZED")
        # ⑤ 无任何 token → 401，且诊断信息不回显 token 明文
        st5, obj5 = req("GET", "/api/bootstrap")
        self.assertEqual(st5, 401, obj5)
        self.assertNotIn("Bearer", obj5.get("message", ""))

    # 11 --------------------------------------------------------------------
    def test_11_register_self_and_invite_code(self):
        """注册：个人自学自助注册；机构老师/学员凭发放码注册，身份由码决定。"""
        # ① 身份矩阵公开可读，且不泄露任何 tenant 归属规则之外的信息
        st, obj = req("GET", "/api/roles")
        self.assertEqual(st, 200, obj)
        self.assertEqual(set(obj["roles"]), {"self", "org_trial", "teacher", "student"})
        self.assertNotIn("抽题练习", obj["roles"]["teacher"]["features"])

        # ② 自助注册 = 个人自学，注册即登录，且立刻有可学内容（不是空壳租户）
        uname = "self_" + str(int(time.time()))[-6:]
        st, obj = req("POST", "/api/register",
                      body={"username": uname, "password": "study2026a",
                            "display_name": "自学新同学",
                            "tenant_id": "t-forged-999", "role": "org_trial"})
        self.assertEqual(st, 200, obj)
        self.assertTrue(obj.get("registered"))
        self.assertEqual(obj["user"]["role"], "self")
        self.assertEqual(obj["capabilities"]["landing"], "L1")
        self.assertEqual(obj["ignored_body_fields"],
                         {"tenant_id": "t-forged-999", "role": "org_trial"})
        self.assertNotEqual(obj["tenant"]["tenant_id"], "t-forged-999")
        tok = obj["token"]
        st, boot = req("GET", "/api/bootstrap", token=tok)
        self.assertEqual(st, 200, boot)
        self.assertTrue(boot["courses"] and boot["materials"], "自学注册后必须有课程与讲义")
        self.assertTrue(boot["questions"], "自学注册后必须有可练题目")
        self.assertEqual(boot["capabilities"]["role"], "self")
        STATE["self_token"] = tok
        STATE["self_name"] = uname

        # ③ 重复账号 409；弱口令 400
        st, obj = req("POST", "/api/register",
                      body={"username": uname, "password": "study2026a",
                            "display_name": "重复"})
        self.assertEqual(st, 409, obj)
        for bad in ("12345678", "abcdefgh", "ab1"):
            st, obj = req("POST", "/api/register",
                          body={"username": "x" + str(abs(hash(bad)))[:8],
                                "password": bad, "display_name": "弱口令"})
            self.assertEqual(st, 400, (bad, obj))

        # ④ 凭机构发放码注册 = 身份与租户都由码决定，请求体伪造无效
        code = "QIHANG-STUDENT-2027"
        uname2 = "stu_" + str(int(time.time()))[-6:]
        st, obj = req("POST", "/api/register",
                      body={"username": uname2, "password": "study2026b",
                            "display_name": "新学员", "invite_code": code,
                            "tenant_id": "t-wendu", "role": "teacher"})
        self.assertEqual(st, 200, obj)
        self.assertEqual(obj["user"]["role"], "student", "身份必须由发放码决定")
        self.assertEqual(obj["tenant"]["tenant_id"], "t-qihang", "租户必须由发放码决定")
        self.assertEqual(obj["capabilities"]["label"], "机构学员")
        STATE["invited_token"] = obj["token"]

        # ⑤ 无效码 / 过期形态不放行
        st, obj = req("POST", "/api/register",
                      body={"username": "badcode01", "password": "study2026c",
                            "display_name": "坏码", "invite_code": "NOT-A-CODE"})
        self.assertEqual(st, 400, obj)

    # 12 --------------------------------------------------------------------
    def test_12_role_gates_and_invite_issuing(self):
        """身份差异：后端按角色闸接口，机构可发码，越权 403 可解释。"""
        t = STATE["tokens"]
        # ① 机构试用账号可查看 / 新建发放码
        st, obj = req("GET", "/api/org/invites", token=t["qihang_trial"])
        self.assertEqual(st, 200, obj)
        self.assertTrue(any(i["role"] == "student" for i in obj["invites"]))
        st, obj = req("POST", "/api/org/invites", token=t["qihang_trial"],
                      body={"role": "teacher", "quota": 3})
        self.assertEqual(st, 200, obj)
        self.assertTrue(obj["code"].startswith("QIHANG-TEACHER-"))
        self.assertEqual(obj["quota"], 3)
        # 不能发放机构试用身份给自己人
        st, obj = req("POST", "/api/org/invites", token=t["qihang_trial"],
                      body={"role": "org_trial", "quota": 1})
        self.assertEqual(st, 400, obj)

        # ② 闸门：学生不能发重点 / 看学情看板；老师不能收件箱 / 纳入计划
        cases = [
            ("stu_qh", "POST", "/api/teacher/instructions", {"class_id": "qh-class-01", "content": "x"}),
            ("stu_qh", "GET", "/api/teacher/dashboard", None),
            ("teacher_qh", "GET", "/api/student/inbox", None),
            ("teacher_qh", "GET", "/api/student/plan", None),
            ("stu_qh", "GET", "/api/org/invites", None),
            ("teacher_qh", "POST", "/api/org/invites", {"role": "student", "quota": 1}),
        ]
        for who, method, path, body in cases:
            st, obj = req(method, path, token=t[who], body=body)
            self.assertEqual(st, 403, (who, path, obj))
            self.assertEqual(obj.get("error"), "FORBIDDEN")
            c = obj.get("constraints") or []
            self.assertTrue(c and c[0].get("reason") and c[0].get("action_hint"),
                            (who, path, obj))
            self.assertIn("required_roles", obj)

        # ③ 个人自学用户看不到机构链路，也不具备发放码能力
        st, obj = req("GET", "/api/org/invites", token=STATE["self_token"])
        self.assertEqual(st, 403, obj)
        st, obj = req("GET", "/api/me", token=STATE["self_token"])
        self.assertEqual(st, 200, obj)
        self.assertEqual(obj["capabilities"]["account_source"], "self_register")
        self.assertNotIn("班级学情", obj["capabilities"]["features"])


if __name__ == "__main__":
    print("[smoke] 目标服务: %s" % BASE, flush=True)
    if not wait_ready():
        print("[smoke] 服务未就绪: %s" % BASE, file=sys.stderr, flush=True)
        sys.exit(2)
    unittest.main(verbosity=2)
