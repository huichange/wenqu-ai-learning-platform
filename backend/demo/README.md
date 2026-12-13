# AI 学习平台 · 师生关联与教学闭环 · 零依赖演示后端

> **试用款（v4.27，当前主线）**：本地一键启动 `python scripts/start_trial.py`，打开
> `http://127.0.0.1:8899/` 即为**主原型 + 首屏登录/注册门**；四种身份（个人自学 /
> 机构试用 / 机构老师 / 机构学员）登录后看到不同的视图与功能链路。
> 账号、发码流程与全部验收数字见 `../../architecture/12-试用款运行与验收手册.md`。
> **v4.28 已接入真实 LLM + token→积分订阅计费 + C 端试用**：密钥只从环境变量或
> `backend/demo/.env.local`（已 gitignore）读取，配置模板见同目录 `.env.example`；
> 新模块 `llm_gateway.py` / `billing.py`、12 条模块单测、12 条 HTTP 集成冒烟，
> 详见 `../../architecture/18-LLM接入与积分订阅实施说明.md`。
> **v4.29 所有生成型 AI 功能（16 项）已接入真实模型**：新增 `ai_capabilities.py`
> 能力注册表、`POST /api/ai/invoke`、`GET /api/ai/capabilities`，`_ai_run()` 为唯一计费链；
> 16 条全能力专项测试、E2E 扩到 39 条。契约见 `../../architecture/19`，
> 说明见 `../../architecture/20`。启动器新增 `--free-points`（默认 500，非定价）。
> 本文件其余章节保留演示后端的原始说明（其中「9/9」为此前版本的历史验收记录，并列保留）。

`backend/demo/` 是一个**零依赖**演示后端：仅用 Python 3 标准库（`http.server` + `sqlite3` + `json`），不安装任何第三方包。种子数据内嵌于 `server.py` 的 `seed_db()`，**不额外生成 `data.json`**。设计语义对照见 `../../architecture/02-师生关联与教学闭环.md` 的「附录 B · 演示后端与正式实现的语义对照」。

## 文件清单

| 文件 | 作用 |
|------|------|
| `server.py` | 演示后端主程序：内嵌种子 + 全部 API + `demo.html` 静态托管 |
| `demo.html` | 独立体验页（不改动项目主原型 `index.html`），纯原生 HTML/CSS/JS + `fetch` |
| `README.md` | 本文：启动 / 账号 / API / 验收 / 常见问题 |
| `test_smoke.py` | 标准库 `unittest` + `urllib` 真实冒烟测试（12 项，支持 `--port`） |
| `demo.db` | 运行时自动生成的 SQLite 数据文件（详见「数据文件」） |

---

## 1. 启动命令

Python 解释器优先用 WorkBuddy 自带环境（下称 `$PY`），没有则回退 `python`：

```bash
# Windows Git Bash
PY="C:/Users/老2/.workbuddy/binaries/python/envs/default/Scripts/python.exe"
# 若该路径不存在：PY="python"

cd "D:/AI学习平台-前端设计/backend/demo"
"$PY" server.py --port 8899
```

启动成功后终端打印：

```
[demo] 服务已启动: http://127.0.0.1:8899/  (体验页 /demo.html)
[demo] 数据文件: D:/AI学习平台-前端设计/backend/demo/demo.db
[demo] 每次启动重置为干净种子；统一口令 trial2026
```

浏览器打开 **<http://127.0.0.1:8899/demo.html>**（或 <http://127.0.0.1:8899/>）。
> 必须经 HTTP 访问，不要直接双击 `demo.html`（`file://` 下 `fetch` 无法调用 `/api/*`）。
> 默认监听 `127.0.0.1`；如需局域网访问，追加 `--host 0.0.0.0`（见「常见问题 · 防火墙」）。

### 编译检查

```bash
"$PY" -m py_compile server.py test_smoke.py
```

### 真实冒烟测试（服务与测试必须放在同一条命令内）

> ⚠️ Windows Git Bash 下**后台服务进程会随 Bash 命令结束被回收**，因此「启动服务」与「跑测试」必须在**同一条命令**里完成，不要拆成两条 Bash 命令。

```bash
PY="C:/Users/老2/.workbuddy/binaries/python/envs/default/Scripts/python.exe"
D="D:/AI学习平台-前端设计/backend/demo"

"$PY" "$D/server.py" --port 8899 > /tmp/demo_server.log 2>&1 & PID=$!
"$PY" -c "import time;time.sleep(1)"
"$PY" "$D/test_smoke.py" --port 8899
RC=$?; kill $PID 2>/dev/null; exit $RC
```

`test_smoke.py` 自带「等服务就绪」短轮询，并在 12 项用例全部通过时打印 `OK`。端口占用时换 `8901` / `8902`（`server.py --port 8901` 与 `test_smoke.py --port 8901` 保持一致），**不要用 sleep 循环反复重试端口**。

### 认证与 OIDC 安全边界

- 新注册账号和种子账号使用 **PBKDF2-HMAC-SHA256 + 16 字节随机盐 + 600,000 次迭代**保存口令。历史 `SHA256("demo::" + password)` 仅用于兼容旧库，成功登录后自动升级；错误口令不会触发迁移。
- 本地未设置 `SESSION_SECRET` 时，服务生成进程级随机密钥，**重启后旧 token 全部失效**。注入 `PORT` 或 `DEMO_ENV/APP_ENV/ENVIRONMENT=production` 时必须显式设置高熵 `SESSION_SECRET`，多副本应共享同一环境密钥；公开的历史演示密钥会被拒绝。
- Canvas OIDC 的平台 issuer/JWKS 必须在登记或更新集成时写入服务端 `tenant_integration.config_json`，与工具自己的 `public_jwk` 严格分离：

  ```json
  {"oidc_issuer":"https://canvas.example.edu","oidc_jwks":{"keys":[{"kty":"RSA","kid":"platform-key","n":"...","e":"AQAB"}]}}
  ```

  先调 `POST /api/integration/oidc/login` 获取 state，再以 `integration_id + id_token + state` 调 `/api/integration/oidc/callback`。state 在服务端保存 10 分钟，绑定租户、用户、集成和 nonce，且只能消费一次。回调里的 `trusted_jwk`、`trusted_jwks`、`issuer`、`nonce` 一律不参与校验。
- 此处仅验证本地构造的测试断言，不代表与真实 Canvas 完成联调，也不会隐式访问外网。Moodle 等未实现专属适配器的连接器，OIDC 与同步接口继续明确返回 `501 NOT_IMPLEMENTED`。
- `app_user.phone_masked` 只是种子数据的脱敏展示字段；当前目录没有手机号验证、唯一绑定、换号或解绑接口，不应把它当作已完成的手机号关联能力。

---

## 2. 完整账号表

**统一口令：`trial2026`**（`server.py` 常量 `TRIAL_PASSWORD`）。

| 分组 | 账号 username | 显示名 | 角色 role | 所属机构 tenant_id | 机构名 |
|------|---------------|--------|-----------|--------------------|--------|
| 机构试用 | `qihang-demo` | 启航体验账号 | `org_trial` | `t-qihang` | 启航考研·马原 |
| 机构试用 | `wendu-demo` | 文都体验账号 | `org_trial` | `t-wendu` | 文都教育·政治 |
| 机构试用 | `self-demo` | 自学体验账号 | `org_trial` | `t-self` | 个人自学 |
| 老师 | `teacher-qihang` | 张启明老师 | `teacher` | `t-qihang` | 启航考研·马原 |
| 老师 | `teacher-wendu` | 李文都老师 | `teacher` | `t-wendu` | 文都教育·政治 |
| 学生 | `stu-qihang-01` | 李同学 | `student` | `t-qihang` | 启航考研·马原 |
| 学生 | `stu-wendu-01` | 王同学 | `student` | `t-wendu` | 文都教育·政治 |

班级与任教 / 在班关系（用于发布重点扇出、学情看板）：

| 班级 class_id | 机构 | 班级名 | 老师 | 在班学生 |
|---------------|------|--------|------|----------|
| `qh-class-01` | `t-qihang` | 2027 马原强化 A 班 | `teacher-qihang` | `stu-qihang-01` |
| `wd-class-01` | `t-wendu` | 2027 政治全程班 | `teacher-wendu` | `stu-wendu-01` |

知识点 `scope_ref_id` 示例：启航 `kp-qh-01` 实践与认识 / `kp-qh-02` 真理的绝对性与相对性；文都 `kp-wd-01` 社会存在与社会意识 / `kp-wd-03` 商品二因素与劳动二重性。资料 `material_id` 示例：启航 `qh-m01`、文都 `wd-m01`、自学 `sf-m01`。三家机构的课程树、讲义标题、知识点、题目**互不相同**。

**来源 chip 四色**（`bootstrap.source_chips`，硬口径 H7）：

| key | 标签 | 颜色 |
|-----|------|------|
| `org` | 机构资料 | 绿 `#A24B2B`（主色（砖红） H9） |
| `teacher` | 老师辅导 | 橙 `#B8935A` |
| `mine` | 你的资料 | 紫 `#6B5B8A` |
| `ai` | AI 生成 | 蓝 `#4A6B8A` |

---

## 3. API 清单

**鉴权**：除 `/api/login`、`/api/health` 与静态页外，所有接口都需请求头
`Authorization: Bearer <token>` 或 `X-Token: <token>`。
`tenant_id` 是租户**唯一事实源**，只从验签通过的 token payload 解析并回查账号核对；请求体 / 查询串里的 `tenant_id` **一律忽略**（部分接口会把它回显到 `ignored_query_tenant_id` / `ignored_body_tenant_id` 以证明被忽略）。所有响应均带 CORS 头。

| # | 方法 | 路径 | 鉴权 | 入参 | 出参（关键字段） |
|---|------|------|------|------|------------------|
| 1 | GET | `/api/health` | 无 | — | `ok, service:"demo-backend", time, db` |
| 2 | POST | `/api/login` | 无 | body `{username, password}` | `ok, token, user{id,username,display_name,role}, tenant{tenant_id,name,slogan,subject,primary,term}, hint`；失败 `401 {ok:false,error,message}` |
| 3 | GET | `/api/bootstrap` | Bearer | query `tenant_id`（可伪造，被忽略） | `ok, tenant, tenant_source:"token(auth_session)", ignored_query_tenant_id, user, source_chips{org/teacher/mine/ai:{label,color}}, main_accent, courses[{id,title,subject,status,chapters[{id,title,order_no}]}], materials[{id,title,type,kp_id,course_id,chapter_id,source_type,source_chip,body}], knowledge_points[{id,name}], questions[{id,kp_id,stem,difficulty}], classes[{id,name,term}], teachers[{id,display_name,role}], plan[], reminders[]` |
| 4 | GET | `/api/materials` | Bearer | query `tenant_id`（忽略） | `ok, tenant_id, tenant_source, ignored_query_tenant_id, count, materials[]` |
| 5 | GET | `/api/materials/{id}` | Bearer | path `id` | `200 {ok, material{id,tenant_id,title,type,kp_id,course_id,chapter_id,source_type,source_chip,body}}`；跨机构 `403 {ok:false,error:"FORBIDDEN",message,constraints[{key,requested,effective,constrained_by,reason,action_hint}],enforced_tenant_id,resource_tenant_id}` |
| 6 | POST | `/api/teacher/instructions` | Bearer + `teacher` | body `{class_id, type, scope_type, scope_ref_id, priority, content}` | `ok, instruction_id, note_id, class_id, type, scope_ref_id, scope_name, priority, source_chip, fanout_count, deliveries[{student_user_id,idempotent_key,channels}], suggestions[{suggestion_id,student_user_id,config_version,constraints,diff,status}], adjudication{formula,apply_mode,note,constraints}, digest_merged, push_suppressed_by_policy` |
| 7 | GET | `/api/student/inbox` | Bearer + `student` | — | `ok, tenant_id, user_id, reminders[{id,type,title,channel,digest,ref_id}], suggestions[{suggestion_id,instruction_id,type,priority,scope_name,content,source_chip,status,config_version,constraints,diff,expires_at}], inbox_count, hint` |
| 8 | POST | `/api/student/inbox/{sid}/adopt` | Bearer + `student` | path `sid` | 首次 `{ok,already:false,source,plan_item_ids,count,plan_diff_applied,hint}`；重复 `{ok,already:true,source,plan_item_ids,count,hint}`（幂等，返回同一组 id） |
| 9 | GET | `/api/student/plan` | Bearer + `student` | — | `ok, tenant_id, user_id, count, plan_items[{id,title,kp_id,due_at,minutes,source,source_chip,source_color,instruction_id,suggestion_id,status,review_at}], source_chips, teacher_items` |
| 10 | GET | `/api/teacher/dashboard` | Bearer + `teacher` | query `class_id`（可选，默认本人第一个任教班级） | `ok, tenant_id, class_id, class_name, term, aggregation_level, metric_version, student_count, students_masked, mastery_avg, task_done_rate, weak_kp_topn, active_minutes_avg, reminder_response_rate, instruction_adopt_rate, data_latency, privacy{private_notes_included:false,excluded_fields,reason}, hint` |
| 11 | POST | `/api/admin/try-cross-tenant` | Bearer | body `{tenant_id(伪造), target_tenant_id, material_id}` | 跨机构 `403 {ok:false,error:"FORBIDDEN",message,constraints[],enforced_tenant_id,ignored_body_tenant_id,attempted_target_tenant_id,attempted_material_id,resource_real_tenant_id,rls_equivalent}`；同租户 `200 {ok,note}` |
| 12 | GET | `/` 或 `/demo.html` | 无 | — | 返回 `demo.html` 体验页（HTML） |

补充说明：
- 接口 6 的 `type` 有效值：`must_read` / `error_prone` / `forbidden` / `plan_adjust`；`priority`：`P0` / `P1` / `P2`；`content` 非空。
- `constraints[]` 每项都保证 `reason` 与 `action_hint` 非空（硬门槛 H6），对应「三层裁决 = 用户偏好 ∩ 机构策略 ∩ 平台底线」。
- 查询串里的 `tenant_id` 经 `parse_qs` 解析为数组，故 `ignored_query_tenant_id` 回显可能是 `["xxx"]`；body 里的伪造值 `ignored_body_tenant_id` 为字符串。
- 老师发重点**只进建议池**（`apply_mode=suggest_only`），不直接改写学生计划；学生逐条「纳入计划」后才写 `plan_item(source=teacher)` 并留痕。

---

## 4. 端到端验收 8 步

下面用体验页点选（也可对照接口用 `curl` / `test_smoke.py`）。建议按 2→8 顺序操作，状态在同一服务实例内递进。

**第 1 步 · 启动与健康检查**
启动服务（见 §1），访问 `GET /api/health` 应返回 `200 {"ok":true,"service":"demo-backend",...}`；浏览器打开 `/demo.html` 能看到「选择身份登录」。

**第 2 步 · 三组机构试用账号登录，资料互不相同**
依次一键填入并登录 `qihang-demo` / `wendu-demo` / `self-demo`（口令 `trial2026`）。每次「我的机构资料」区显示不同机构品牌（启航考研·马原 / 文都教育·政治 / 个人自学）、不同课程树与讲义，并展示四色来源 chip；身份条显示当前身份与所属机构。`bootstrap` 回显伪造 `tenant_id` 被忽略。

**第 3 步 · 老师发布重点并扇出**
切换 `teacher-qihang`，在「发布重点」填类型（易错）、知识点（`kp-qh-01` 实践与认识）、内容、优先级 `P1`、期限，点「发布重点并扇出」。结果区显示**扇出人数 `fanout_count`**（启航班 1 人）、`deliveries` / `suggestions` 数量，以及完整 `constraints[]`（含 `reason` / `action_hint`）；并明确 `apply_mode=suggest_only`、未写任何 `plan_item`。

**第 4 步 · 学生收件箱有提醒与待采纳建议**
切换 `stu-qihang-01`，收件箱出现「提醒」（站内信 / 推送 / 每日摘要）与「待采纳建议」，建议里显示可解释的**裁决原因**（`constraints[].reason`）与 **plan diff 原因**（`diff[].reason`），状态为 `draft`。

**第 5 步 · 纳入计划，且重复点击验证幂等**
对同一条建议点「纳入计划」：首次返回 `already=false`，写入若干条 `plan_item(source=teacher)`，计划表刷新。**再点一次同一按钮**：返回 `already=true`、`plan_item_ids` 与首次完全一致、计划条数不变 —— 幂等验证通过。

**第 6 步 · 计划表来源 chip 四色**
「我的计划表」中同时出现 AI 生成（蓝）与老师辅导（橙）来源的任务，每条带四色 chip 标签与到期 / 分钟数；`teacher_items` 计数正确。

**第 7 步 · 老师学情看板只见聚合数字**
切回 `teacher-qihang` 点「刷新看板」：显示在班学生数、平均掌握度、任务完成率、提醒响应率、重点采纳率等聚合数字，`privacy.private_notes_included=false`，**不含任何学生私人笔记原文 / 计划条目原文**，学生名脱敏为 `李*`。

**第 8 步 · 跨机构越权测试明确 403**
任意账号登录后点「执行跨机构越权测试」：用当前 A 机构 token 直接 `GET /api/materials/{B 机构资料}` 与 `POST /api/admin/try-cross-tenant`，页面明确显示**两次均 HTTP 403**，并列出 `constraints[].reason` / `action_hint`、`enforced_tenant_id`、被忽略的伪造 `tenant_id` 与 RLS 等价说明。

自动化的等价覆盖见 `test_smoke.py`（12 项：健康检查 / 7 账号登录 / bootstrap 互不相同 / 跨机构 403 / 老师扇出 / 学生收件箱 / 纳入计划幂等 / 看板不含私人笔记 / 四色 chip / 反代覆盖 token 的多通道验签 / 自助注册与凭码注册 / 角色闸门与机构发码）。

---

## 5. 数据文件 `demo.db` 说明

- 位置：`backend/demo/demo.db`，由 `server.py` 的 `DB_PATH`（`os.path.dirname(__file__)`）定位，运行时自动创建，是标准 SQLite 文件。
- **每次启动重置为干净种子**：`init_db()` 先删除旧文件（删不掉则靠 `DDL` 的 `DROP TABLE` 清理），再 `executescript(DDL)` 重建全部表并执行内嵌 `seed_db()`。因此发重点 / 采纳等写操作只在本次运行期内有效，**服务停止后重启即重置**。
- **种子内嵌于 `server.py`**（`ORGS / USERS / COURSES / MATERIALS / ...` 常量 + `seed_db()`），**不额外生成 `data.json`**；演示后端文件清单即 `server.py`、`demo.html`、`README.md`、`test_smoke.py` 加运行时 `demo.db`。
- 并发：`ThreadingHTTPServer` 多线程 + 单个 `sqlite3` 连接（`check_same_thread=False`）+ 全局 `RLock` 串行化，写操作集中在 `with CONN:` 事务内。
- 安全语义：`tenant_id` 全表携带并强制过滤（等价 PostgreSQL RLS），个人私有数据再叠 `user_id`；日志脱敏（token 只记前 6 位、不打印笔记正文、姓名掩码）。

---

## 6. 常见问题

**端口被占用**
`OSError: [WinError 10048] 通常每个套接字地址只允许使用一次` 表示 `8899` 被占。换成 `8901` / `8902`：
`"$PY" server.py --port 8901`，并让 `test_smoke.py --port 8901` 保持一致；体验页改开 `http://127.0.0.1:8901/demo.html`。不要用 sleep 循环反复重试端口占用。可用 `netstat -ano | findstr :8899` 查占用进程。

**Windows 防火墙**
默认 `--host 127.0.0.1` 只监听本机回环，浏览器访问本机地址**不需要**防火墙放行。若用 `--host 0.0.0.0` 让同网段其它设备访问，Windows Defender 防火墙可能弹出「是否允许 Python 访问网络」，需勾选允许（或新建该端口的入站规则），否则其它设备连不上。演示建议保持默认 `127.0.0.1`。

**进程回收（最重要）**
Windows Git Bash 下，用 `&` 放到后台的服务进程**会随该条 Bash 命令结束被回收**。所以：
- 「启动服务」与「跑测试 / 访问页面」必须在**同一条 Bash 命令**内完成（见 §1 的单命令示例，命令末尾 `kill $PID`）；
- 不要先单独起一条命令启动服务、再另起一条命令跑测试 —— 第二条命令开始时服务已被回收，会连接被拒；
- 若想长时间手动点页面，就在**一条前台命令**里直接 `"$PY" server.py --port 8899`（不加 `&`），保持该终端不关闭，另开浏览器访问；验收完成后 `Ctrl+C` 结束。

**`file://` 打开页面接口全失败**
必须通过 `http://127.0.0.1:8899/demo.html` 访问，不要双击本地文件。

**登录失败 / 401**
统一口令是 `trial2026`；账号名见 §2 账号表（区分大小写、含连字符）。token 默认 1 天有效，过期重新登录即可。

**`python` 不是内部命令**
用本文开头的 `$PY` 绝对路径，或把 Python 加入 PATH；`test_smoke.py` 同样用该解释器执行。

---

## 7. 本次对 `server.py` 的最小修补

验收前通读 `server.py` 并用 AST + SQLite `PRAGMA` 核对所有 `INSERT` 语句的「占位符数 / 绑定值数 / 表列数」，发现 4 处 `VALUES` 占位符多写了 1 个 `?`；首轮真实冒烟又暴露 1 处对 `sqlite3.Row` 误用 `.get()` 的运行时错误。共 5 处「必然导致跑不起来 / 核心链路 500」的缺陷，均按「最小修补」处理（其余逻辑、种子、API 一律未动）：

| 行 | 位置 | 问题 | 修补 | 不修的后果 |
|----|------|------|------|------------|
| L463 | `INSERT INTO material` | 11 个 `?` / 10 列 / 10 值 | 改为 10 个 `?` | `seed_db()` 第一步即 `OperationalError`，**服务启动即崩** |
| L937 | `INSERT INTO teacher_note` | 10 个 `?` / 9 列 / 9 值 | 改为 9 个 `?` | 老师发重点 `500` |
| L941 | `INSERT INTO teacher_instruction` | 16 个 `?` / 15 列 / 15 值 | 改为 15 个 `?` | 老师发重点 `500` |
| L953 | `INSERT INTO teacher_note_delivery` | 13 个 `?` / 12 列 / 12 值 | 改为 12 个 `?` | 老师发重点 `500` |
| L1019 | `api_student_inbox` 的 `insts` | 值为 `sqlite3.Row`，却在 L1026-1028 调用 `row.get()`（Row 无 `get` 方法） | 改为 `{r["id"]: dict(r) ...}` | 学生收件箱 `AttributeError` → `500`，「收件箱 / 纳入计划」全链路不可用 |

修补后 `python -m py_compile server.py test_smoke.py` 通过、`init_db()` 真实执行成功，其余 20 处 `INSERT` 均匹配；`test_smoke.py` 真实冒烟 **9/9 PASS**。

> 备注：第 2 轮冒烟曾因端口 `8901` 被系统占用而「服务看似启动、实则连不上」（`wait_ready` 超时），第 3 轮换回 `8899` 后全绿。端口占用时请按 §1 / §6 换端口，不要 sleep 循环重试。

---

## 8. 演示端点 ↔ 正式契约映射（口径以 04 为准）

> ⚠️ **口径以 `architecture/04-接口契约与口径归一.md` 为准**（Q8 裁决）。本演示服务是 `demo.html` 的**并列独立体验页后端**，用 `/api/*` 命名体系，与前端原型 `index.html` 的 `/v1/*` **不是同一契约**；`/v1/*` 别名层（`backend/nestjs/src/common/alias/legacy-alias.controller.ts`）**不转发到本服务**。下表仅为语义对照，供联调时理解「演示验证了正式契约的哪一段」。
> **本轮未改 `server.py` 的任何路由**（9/9 冒烟依赖现有 `route()` 表）。

| # | 演示端点（`server.py route()`） | 方法 | 正式契约路径 | 正式出处 | 说明 |
|---|--------------------------------|------|--------------|----------|------|
| 1 | `/api/health` | GET | `/health` | 01 §6.2 G1 | 健康检查（另有 `/ready` 演示未覆盖） |
| 2 | `/api/login` | POST | `/auth/login` | 01 §6.2 B1 | 演示以 `token` + `auth_session` 表等价 JWT |
| 3 | `/api/bootstrap` | GET | `/bootstrap` | 01 §6.2 C1 | 一次返回品牌 / 课程树 / 资料 / 老师 / 计划 / 提醒 |
| 4 | `/api/materials` | GET | `/materials` | 01 §6.2 C4 | 租户过滤的资料列表 |
| 5 | `/api/materials/{id}` | GET | `/materials/:id` | 骨架新增端点 | 跨机构 → 403 |
| 6 | `/api/teacher/instructions` | POST | `/teacher/instructions` | 02 §7.4 | 发重点 + 扇出 + 建议池 |
| 7 | `/api/student/inbox` | GET | `/student/inbox` | 02 §7.4 | 提醒 + 待采纳建议（含 `constraints[]`） |
| 8 | `/api/student/inbox/{sid}/adopt` | POST | `/student/inbox/{id}/adopt` | 02 §7.4 | 纳入计划（幂等） |
| 9 | `/api/teacher/dashboard` | GET | `/teacher/dashboard` | 02 §7.3 | 班级聚合学情，不含私人笔记原文 |
| 10 | `/api/student/plan` | GET | `/student/plan` | 02 §7.4 | 我的计划（含四色 chip） |
| 11 | `/api/admin/try-cross-tenant` | POST | 演示专用，无正式对应 | 02 §7.5 | 越权被拦验证（403 + `constraints[]`） |
| 12 | `/` · `/demo.html` | GET | 静态体验页，无正式对应 | — | `demo.html`（边界文件不改） |

补充说明：

- 正式契约 = 方案路径（无 `/v1` 前缀），逐行「原型 `/v1/*` → 正式路径」映射见 `04 §2 完整路径映射表`（36 行）；骨架已实现端点对照见 `04 §2.1`。
- 中间件顺序以 `04 §1` 为准（Q9 裁决：租户解析紧随 JWT、限流在 RBAC 之后）；本演示服务用 `_auth()` + 查询层 `WHERE tenant_id = ?` 等价表达，不实现完整中间件链。
- 来源 chip 四色以 `04 §3.7` 为准：`org` `#A24B2B` / `teacher` `#B8935A` / `mine` `#6B5B8A` / `ai` `#4A6B8A`。

---

## 9. 主原型联调入口（v4.25 · HTTP 模式端到端验收）

> 背景：项目主原型 `../../index.html`（v4.25）接了账号与租户身份，此前只在 `file://`
> 静态降级路径验过。本节给出让它走**真实后端分支**的联调入口：
> 探测 `/api/health` 可达 → `POST /api/login` → `GET /api/bootstrap`。
> 本轮在 `server.py` **仅新增一条只读静态路由** `GET /prototype`（别名 `/index.html`），
> 返回项目根 `index.html`；**未改动任何 `/api/*` 路由、handler 与 seed**（9/9 冒烟零回归）。

### 启动与访问

```bash
PY="C:/Users/老2/.workbuddy/binaries/python/envs/default/Scripts/python.exe"
D="D:/AI学习平台-前端设计/backend/demo"
"$PY" "$D/server.py" --port 8911
```

浏览器打开 **<http://127.0.0.1:8911/prototype>**（或 <http://127.0.0.1:8911/index.html>）。

> 必须经 HTTP 访问该地址；直接双击 `index.html`（`file://`）会走静态降级，不是真实后端。
> 端口避开已被占用的 `8899/8903/8905/8907`，本轮联调使用 `8911`。

### 三组试用账号（统一口令 `trial2026`）

| 账号 | 口令 | 机构品牌名 | tenant_id |
|------|------|-----------|-----------|
| `qihang-demo` | `trial2026` | 启航考研·马原 | `t-qihang` |
| `wendu-demo` | `trial2026` | 文都教育·政治 | `t-wendu` |
| `self-demo` | `trial2026` | 个人自学 | `t-self` |

点页面「切换机构账号」→ 一键填入 → 「登录并查看机构资料」，机构品牌名 / 课程树 / 讲义随账号切换。

### 静态降级 vs HTTP 模式 · 判别方法

| 判别项 | 静态降级（`file://` 或后端不可达） | HTTP 模式（经 `/prototype` 同源访问） |
|--------|-----------------------------------|----------------------------------------|
| 地址栏协议 | `file:` | `http:` |
| `SESSION.backend` | `false` | `true` |
| `SESSION.probeDone` | `true` | `true` |
| `/api/health` | 失败（800ms 超时，静默降级） | `200 {"ok":true,"service":"demo-backend"}` |
| 登录链路 | 内置 `TENANT_SNAPSHOTS` 快照（`snapshotBoot`） | 真实 `POST /api/login` → `GET /api/bootstrap` |
| `SESSION.token` | `snapshot:<账号>`（本地占位） | 服务端签发的随机 token |
| `SESSION.reqLog` | 仅 `{kind:'snapshot'}` | 含 `{kind:'login'}` 与 `{kind:'bootstrap'}` |
| 机构资料来源 | 前端内置快照 | 服务端按 `auth_session.tenant_id` 过滤后的真实 seed |

浏览器控制台可直接读：

```js
SESSION.backend             // true = 真实后端（false = 静态降级）
SESSION.reqLog              // 应含 login / bootstrap 两条
SESSION.boot.tenant_source  // 'token(auth_session)'
```

> 红线（两种模式都成立）：token 只放在 `Authorization: Bearer` 头；登录 body 只有
> `username/password`，任何请求都不构造 / 透传 `tenant_id`；租户身份完全由服务端回传。
> HTTP 模式下前端 `normalizeBoot()` 只把真实响应映射成 `tenantData()` 期望形状
> （补齐真实响应缺失的 `tenant.days_left`、品牌名以内置快照兜底），**静态快照路径
> 不经过该函数**，故零回归；`/api/bootstrap` 响应结构未改。

### 常见问题

- **端口占用**：`OSError: [WinError 10048]` 表示端口被占。换 `8912` 等空闲端口（`server.py --port` 与访问 URL 保持一致），`netstat -ano | findstr :8911` 查占用进程；不要用 sleep 循环反复重试端口。
- **进程回收**：Windows Git Bash 下用 `&` 放到后台的服务进程会随该条 Bash 命令结束被回收。「启动服务」与「浏览器验收」必须在**同一条命令**内完成（命令末尾 `kill $PID`）；不要先起一条命令启动服务、再另起一条命令验收。
- **浏览器同源（关键）**：必须用 `http://127.0.0.1:8911/prototype` 打开，使页面与 `/api/*` **同源**；若用 `file://` 打开 `index.html`，`fetch('/api/health')` 因协议不同失败而静默降级，看起来「能登录」其实是静态快照、不是真实后端。若把 `index.html` 拷到别处用其它静态服务器托管，`/api/*` 会 404，同样降级。
- **判别失误**：看到「已切换到「XXX」资料」toast **不等于** HTTP 模式；一律以 `SESSION.backend === true` 且 `SESSION.reqLog` 含 login/bootstrap 为准（这是本轮验收的硬判据）。
