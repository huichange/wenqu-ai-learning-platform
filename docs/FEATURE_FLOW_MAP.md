# AI 学习平台前后端接口与处理连接地图

> **文档定位说明**：
> - `docs/API_CONTRACT.md` 是**请求/响应契约**（定义基址、鉴权头、状态码、请求体与响应体字段）。
> - 本文档（`docs/FEATURE_FLOW_MAP.md`）是**开发者与验收者使用的前后端连接地图**，用于按功能族追踪「用户入口 → 前端调用 → 后端路由 → 处理函数与模块 → 数据落库/读取 → AI/Gemini 调用链 → 返回与前端消费 → 失败/降级 → 权限/计费」。
> - 本文不重复 `docs/API_CONTRACT.md` 中的大段字段定义，所有路由与函数名均回溯自仓库真实代码（`index.html`、`web/index.html`、`backend/demo/server.py` 及 `backend/demo/*.py`）。

---

## 1. 总览表（按功能族）

| 功能族 | 前端入口/页面 | 前端核心调用 | 后端路由 | 后端处理函数 / 模块 | 数据落库/读取 | AI / Gemini 调用链 | 真实性标注 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 登录/注册/角色/Bootstrap | 登录弹窗、首屏初始化 | `onbApi('POST', '/login')`、`onbApi('POST', '/register')`、`onbApi('GET', '/bootstrap')`、`fetch('/health')` | `GET /api/health`、`POST /api/login`、`POST /api/register`、`GET /api/roles`、`GET /api/bootstrap`、`GET /api/me` | `api_login`、`api_register`、`api_bootstrap`（`server.py`、`identity.py`） | 用户/租户/角色状态读写（`server.py` 内置存储） | 无 | 真实走后端；离线时首屏可展示静态壳 |
| 资料上传与导入 | 资料汇总 `D10`、个人文件导入 | `onbApi('GET/POST', '/materials')`、`onbApi('POST', '/import/init\|complete\|parse')`、`fetch('/import/chunk')`、`onbApi('GET', '/import/assets\|courses\|jobs/*')` | `GET/POST /api/materials`、`POST /api/materials/upload`、`POST /api/import/init\|chunk\|complete\|parse`、`GET /api/import/assets\|courses\|jobs/*` | `api_materials`、`api_create_material`、`api_upload_material`（`server.py`）；`importer.py` | 机构资料写入 `material`；C 端导入写入导入资产与任务表 | `/api/import/parse` 可触发解析；`/api/materials/upload` 纯本地解析正文 | 真实走后端；`/api/materials/upload` 供机构资料入库，`/api/import/*` 供 C 端文件库 |
| 材料精读 | 精读工作台（`desk` 弹窗） | `call('POST', 'analyze')`、`call('GET', 'archive')`、`call('GET', 'material?id=...')`、`call('POST', 'archive')`、`call('POST', 'ask')` | `POST /api/study/analyze`、`GET/POST /api/study/archive`、`GET /api/study/material`、`POST /api/study/ask` | `study_reader.py`、`reading_vision.py`、`reading_rules_seed.py`、`study_pedagogy.py` | 精读材料与归档记录（按 `tenant_id + user_id` 隔离） | `server._ai_run`（`reject_mock=True`）→ `llm_gateway.py` → Gemini 原生或 OpenAI 兼容 | 真实走后端；模型不可用时回补预扣并返回 `503` |
| 拍照/图片处理 | 图片处理入口 | `onbApi('POST', '/image/process')`、`nfApi('POST', '/image/process')` | `POST /api/image/process` | `api_image_process`（`server.py`）、`reading_vision.py` | 处理结果按需返回或关联材料 | 经模型网关做图像识别/处理 | 真实走后端 |
| T12 方法规则 | 方法规则面板 | `onbApi('GET', '/methods/rules')`、`onbApi('POST', '/methods/apply')` | `GET /api/methods/rules`、`POST /api/methods/apply` | `api_methods_rules`、`api_methods_apply`（`server.py`）、`study_methods.py` | 读取规则库清单 | `methods/apply` 可结合模型应用规则 | 真实走后端 |
| 视频问答/转写/进度/笔记/洞察 | 视频学习页 | `onbApi('GET/POST', '/video/progress')`、`onbApi('POST', '/video/ask')`、`onbApi('POST', '/video/transcribe')`、`onbApi('GET', '/video/insight')`、`onbApi('GET/POST', '/video/notes')` | `GET/POST /api/video/progress`、`POST /api/video/ask`、`POST /api/video/transcribe`、`GET /api/video/insight`、`GET/POST /api/video/notes` | `api_video_ask`、`api_video_transcribe`（`server.py`）、`video_gateway.py` | 视频进度、笔记、洞察记录 | `video/ask` 与 `video/transcribe` 经 `video_gateway.py` / 模型网关 | 真实走后端 |
| 段落技能 | 段落精析入口 | `nfApi('POST', '/paragraph/skill')` | `POST /api/paragraph/skill` | `api_paragraph_skill`（`server.py`）、`paragraph_skills.py` | 无强制落库 | 经 `_ai_run` 调用模型生成段落技能结果 | 真实走后端 |
| AI Chat / Invoke | AI 助手/伴学入口 | `onbApi('POST', '/ai/chat')`、`onbApi('POST', '/ai/invoke')`、`onbApi('GET', '/ai/health')` | `GET /api/ai/health`、`GET /api/ai/capabilities`、`POST /api/ai/chat`、`POST /api/ai/invoke` | `api_ai_health`、`api_ai_capabilities`、`api_ai_chat`、`api_ai_invoke`（`server.py`）、`ai_capabilities.py`、`assistant.py` | 计费流水与幂等键记录 | 唯一执行链 `server._ai_run` → `llm_gateway.py` | 真实走后端 |
| 背诵库 | 二级页 `RECITE` | `nfApi('GET', '/recite/list\|reminders')`、`nfApi('POST', '/recite/add\|keywords\|logic\|check\|cloze\|proficiency')` | `/api/recite/list`、`reminders`、`add`、`keywords`、`logic`、`check`、`cloze`、`proficiency` | `api_recite_*`（`server.py`）、`recite_methods.py` | 背诵条目、熟练度与复习提醒 | `keywords/logic/check/cloze` 可调用模型辅助生成与校验 | 真实走后端 |
| 试卷库 | 二级页 `PAPER` | `nfApi('GET', '/paper/library\|detail')`、`nfApi('POST', '/paper/summarize\|save')` | `GET /api/paper/library`、`GET /api/paper/detail`、`POST /api/paper/save`、`POST /api/paper/summarize` | `api_paper_library`、`api_paper_detail`、`api_paper_save`、`api_paper_summarize`（`server.py`）、`study_documents.py` | 试卷库存储（区分于错题本） | `paper/summarize` 调用模型归纳试卷 | 真实走后端 |
| 错题与练习 | 错题本 `L9`、练习交卷 | `onbApi('GET/POST', '/wrong/log')`、`fetch('/practice/submit')` | `GET/POST /api/wrong/log`、`POST /api/practice/submit`、`GET /api/practice/ledger` | `api_practice_submit`、`api_practice_ledger`（`server.py`） | 错题日志与练习提交流水 | 无 | 真实走后端；`L8` 模考页无 `/v1/mock/info` 路由，离线/示例态仅前端展示 |
| 归档与阅读批注 | 阅读器/归档页 | `onbApi('GET/POST', '/reader/marks')` | `GET /api/archive/list`、`POST /api/archive/set`、`GET/POST /api/reader/marks` | `api_archive_list`、`api_archive_set`（`server.py`） | 归档状态与阅读划线批注 | 无 | 真实走后端 |
| 知识卡 | 个人知识卡 `D6` | `onbApi('GET', '/kp/personal')`、`onbApi('POST', '/kp/personal/'+action)` | `GET /api/kp/personal`、`POST /api/kp/personal/*`（merge/save/undo） | `api_kp_personal`、`api_kp_personal_merge`、`api_kp_personal_save`、`api_kp_personal_undo`（`server.py`） | 个人知识卡节点与撤销历史 | 无 | 真实走后端 |
| 老师/学生/机构 | 教师看板、学生收件箱、机构邀请 | `onbApi('GET', '/teacher/dashboard')`、`onbApi('POST', '/teacher/instructions')`、`onbApi('GET', '/student/inbox\|plan')`、`onbApi('POST', '/student/inbox/*/adopt')` | `/api/teacher/dashboard`、`/api/teacher/instructions`、`/api/student/inbox`、`/api/student/inbox/*/adopt`、`/api/student/plan`、`/api/org/invites` | `api_teacher_dashboard`、`api_teacher_instructions`、`api_student_inbox`、`api_adopt`、`api_student_plan`、`api_org_invites`（`server.py`） | 班级指令、收件箱采纳状态、学习计划、邀请码 | 无 | 真实走后端，严格受角色闸门控制 |
| 计费/支付/额度 | 额度面板、套餐订阅、支付弹窗 | `onbApi('GET', '/billing/quota\|prices\|plans\|usage')`、`onbApi('POST', '/billing/subscribe')`、`onbApi('GET/POST', '/pay/*')` | `/api/billing/*`、`/api/pay/catalog\|orders\|refunds\|ledger`、`/api/pay/notify/*`、`/api/pay/return` | `api_billing_*`（`server.py`）、`billing.py`、`payment.py` | 额度账户、用量流水、支付订单与账本 | 计费链由 `server._ai_run` 统一预扣与结算 | 真实走后端 |
| 集成 / OIDC | 外部平台连接器与 OIDC 登录 | 集成配置与 OIDC 回调入口 | `/api/integration/connectors`、`consent/*`、`register\|list\|update/*`、`identities`、`jwks/*`、`oidc/login\|callback`、`sync/*`、`jobs/*` | `integration.py`、`kms_crypto.py`、`server.py` | 连接器配置、授权同意书、同步任务 | 无 | 真实走后端 |
| 静态资源与回调 | 页面静态资源、支付回跳 | 浏览器直接请求 | `GET /demo.html`、`GET /favicon.ico`、`GET /web-src/*`、`GET /api/import/file/*`、`GET /api/pay/return`、`POST /api/pay/notify/alipay\|mock` | `server.py` 静态与回调分发 | 无 | 无 | 真实走后端；支付回调原样返回 `success`/`fail` |

---

## 2. 逐功能链路详解

### 2.1 登录、注册、角色与 Bootstrap
- **用户入口**：首屏登录/注册弹窗、页面初始化。
- **前端函数与请求**：`fetch(__apiBase()+'/health')`、`onbApi('POST', __apiBase()+'/login', {username, password}, true)`、`onbApi('POST', __apiBase()+'/register', ...)`、`onbApi('GET', __apiBase()+'/bootstrap')`。
- **后端路由与处理**：`GET /api/health`、`POST /api/login`（`api_login`）、`POST /api/register`（`api_register`）、`GET /api/roles`、`GET /api/bootstrap`（`api_bootstrap`），依赖 `identity.py`。
- **数据与 AI**：验证口令并签发 HMAC-SHA256 token（含 `tenant_id / user_id / role / exp`）；无 AI 调用。
- **返回与前端消费**：返回 `{ ok, token, user, tenant_id, role }` 及首屏差异化配置；前端存入会话并刷新视图。
- **失败/降级与权限**：口令错误统一 `401 UNAUTHORIZED`；离线或无后端时前端仅展示静态示例壳。

### 2.2 资料上传与导入
- **用户入口**：资料汇总页 `D10`、个人文件上传/导入弹窗。
- **前端函数与请求**：`onbApi('GET', '/materials')`、`onbApi('POST', '/import/init')`、`fetch(sessionAuthUrl(url), {method:'POST', body:blob})`（分片上传 `/api/import/chunk`）、`onbApi('POST', '/import/complete')`、`onbApi('POST', '/import/parse')`、`onbApi('GET', '/import/assets|courses|jobs/*')`。
- **后端路由与处理**：`/api/materials`（`api_materials`、`api_create_material`）、`/api/materials/upload`（`api_upload_material`）、`/api/import/*`（`importer.py`）。
- **数据与 AI**：`/api/materials/upload` 解析正文后写入 `material` 表（不落盘原件）；`/api/import/*` 写入个人文件库与解析任务，`/api/import/parse` 可调用模型抽取。
- **失败/降级与权限**：`org_student` 上传机构资料返回 `403 FORBIDDEN`；超限返回 `413`。

### 2.3 材料精读 `/api/study/*`
- **用户入口**：精读工作台（`desk` 弹窗，支持上传原稿、查看批注、归档、划词追问）。
- **前端函数与请求**：`call('POST', 'analyze', ...)`、`call('GET', 'archive')`、`call('GET', 'material?id=...')`、`call('POST', 'archive', {id})`、`call('POST', 'ask', {id, quote, question})`。
- **后端路由与处理**：`POST /api/study/analyze`、`GET/POST /api/study/archive`、`GET /api/study/material`、`POST /api/study/ask`，由 `study_reader.py`、`reading_vision.py`、`reading_rules_seed.py`、`study_pedagogy.py` 处理。
- **数据与 AI**：按 `tenant_id + user_id` 隔离存储精读结果与归档；通过 `server._ai_run(..., reject_mock=True)` → `llm_gateway.py` 调用 Gemini 原生或 OpenAI 兼容模型。
- **返回与前端消费**：返回 `summary / concepts / annotations / mindmap / practice / keyword_hits / question_reference`；前端渲染原稿定位与笔记。
- **失败/降级与权限**：模型不可用时回补预扣并返回 `503 MODEL_UNAVAILABLE`；未交卷学生屏蔽 `question_reference` 答案。

### 2.4 拍照 / 图片处理
- **用户入口**：拍照/图片上传处理按钮。
- **前端函数与请求**：`onbApi('POST', '/image/process', payload)`、`nfApi('POST', '/image/process', payload)`。
- **后端路由与处理**：`POST /api/image/process` → `api_image_process`（`server.py`）+ `reading_vision.py`。
- **数据与 AI**：经模型网关做图像识别与结构化解析。
- **失败/降级与权限**：需登录；鉴权失败返回 `401`。

### 2.5 T12 方法规则
- **用户入口**：解析方法规则面板。
- **前端函数与请求**：`onbApi('GET', '/methods/rules')`、`onbApi('POST', '/methods/apply', payload)`。
- **后端路由与处理**：`GET /api/methods/rules`（`api_methods_rules`）、`POST /api/methods/apply`（`api_methods_apply`）、`study_methods.py`。
- **数据与 AI**：读取规则库清单；`apply` 结合模型执行规则套用。

### 2.6 视频问答 / 讲稿转写 / 进度 / 笔记 / 洞察
- **用户入口**：视频学习页。
- **前端函数与请求**：`onbApi('GET/POST', '/video/progress')`、`onbApi('POST', '/video/ask')`、`onbApi('POST', '/video/transcribe')`、`onbApi('GET', '/video/insight')`、`onbApi('GET/POST', '/video/notes')`。
- **后端路由与处理**：对应 `/api/video/*` 路由，`api_video_ask`、`api_video_transcribe`（`server.py`）及 `video_gateway.py`。
- **数据与 AI**：进度与笔记落库；问答与转写经 `video_gateway.py` 调用模型。

### 2.7 段落技能
- **用户入口**：段落精析按钮。
- **前端函数与请求**：`nfApi('POST', '/paragraph/skill', payload)`。
- **后端路由与处理**：`POST /api/paragraph/skill` → `api_paragraph_skill`（`server.py`）、`paragraph_skills.py`。
- **数据与 AI**：经 `_ai_run` 调用模型生成段落分析结果。

### 2.8 AI Chat / Invoke
- **用户入口**：AI 对话与伴学能力入口。
- **前端函数与请求**：`onbApi('GET', '/ai/health')`、`onbApi('POST', '/ai/chat', {prompt, client_request_id})`、`onbApi('POST', '/ai/invoke', {capability, payload, client_request_id})`。
- **后端路由与处理**：`api_ai_health`、`api_ai_capabilities`、`api_ai_chat`、`api_ai_invoke`（`server.py`）、`ai_capabilities.py`、`assistant.py`。
- **数据与 AI**：唯一执行链 `server._ai_run`（预检 → 预扣 → `llm_gateway.py` → 结算 → 失败回补）；支持 `client_request_id` 幂等重放。

### 2.9 背诵库（`RECITE`）
- **用户入口**：二级页 `RECITE`（挂靠于 `GROUPS.G8`）。
- **前端函数与请求**：`nfApi('GET', '/recite/list')`、`nfApi('GET', '/recite/reminders')`、`nfApi('POST', '/recite/add|keywords|logic|check|cloze|proficiency')`。
- **后端路由与处理**：`/api/recite/*` → `api_recite_*`（`server.py`）、`recite_methods.py`。
- **数据与 AI**：背诵条目、熟练度与复习提醒落库；关键词、逻辑链、挖空与背诵校验可调用模型。

### 2.10 试卷库（`PAPER`）
- **用户入口**：二级页 `PAPER`（挂靠于 `GROUPS.G8`）。
- **前端函数与请求**：`nfApi('GET', '/paper/library')`、`nfApi('GET', '/paper/detail?id=...')`、`nfApi('POST', '/paper/summarize')`、`nfApi('POST', '/paper/save')`。
- **后端路由与处理**：`/api/paper/*` → `api_paper_*`（`server.py`）、`study_documents.py`。
- **数据与 AI**：试卷库独立存储（不与错题本混用）；`summarize` 调用模型归纳试卷。

### 2.11 错题与练习
- **用户入口**：错题本 `L9`、练习交卷。
- **前端函数与请求**：`onbApi('GET/POST', '/wrong/log')`、`fetch(__apiBase()+'/practice/submit')`。
- **后端路由与处理**：`GET/POST /api/wrong/log`、`POST /api/practice/submit`（`api_practice_submit`）、`GET /api/practice/ledger`（`api_practice_ledger`）。
- **真实性说明**：错题与练习真实走后端；`L8` 模考页无 `/v1/mock/info` 后端路由，静态/离线态仅前端展示示例。

### 2.12 归档与阅读批注
- **用户入口**：阅读器划线、归档管理。
- **前端函数与请求**：`onbApi('GET/POST', '/reader/marks')`。
- **后端路由与处理**：`GET/POST /api/reader/marks`、`GET /api/archive/list`（`api_archive_list`）、`POST /api/archive/set`（`api_archive_set`）。

### 2.13 知识卡
- **用户入口**：个人知识卡 `D6`。
- **前端函数与请求**：`onbApi('GET', '/kp/personal?topic=...')`、`onbApi('POST', '/kp/personal/'+action, payload)`。
- **后端路由与处理**：`GET /api/kp/personal`、`POST /api/kp/personal/*`（`api_kp_personal`、`merge`、`save`、`undo`）。

### 2.14 老师 / 学生 / 机构
- **用户入口**：教师看板、发送指令、学生收件箱与计划、机构邀请码。
- **前端函数与请求**：`onbApi('GET', '/teacher/dashboard')`、`onbApi('POST', '/teacher/instructions')`、`onbApi('GET', '/student/inbox|plan')`、`onbApi('POST', '/student/inbox/*/adopt')`。
- **后端路由与处理**：`api_teacher_dashboard`、`api_teacher_instructions`、`api_student_inbox`、`api_adopt`、`api_student_plan`、`api_org_invites`（`server.py`）。
- **权限**：`/api/teacher/*` 仅 `teacher`；`/api/student/*` 仅 `student`；`/api/org/*` 仅 `org_trial`。

### 2.15 计费 / 支付 / 额度
- **用户入口**：额度看板、套餐订阅、支付下单与流水。
- **前端函数与请求**：`onbApi('GET', '/billing/quota|prices|plans|usage')`、`onbApi('POST', '/billing/subscribe')`、`onbApi('GET/POST', '/pay/catalog|orders|ledger')`。
- **后端路由与处理**：`api_billing_*`、`billing.py`、`payment.py`、`/api/pay/*`。
- **安全与权限**：所有金额单位为整数分；`tenant_id` 只从验签 token 取得，绝不读 body/query/header。

### 2.16 集成 / OIDC
- **用户入口**：外部连接器配置与 OIDC 单点登录。
- **后端路由与处理**：`/api/integration/connectors`、`consent/*`、`register|list|update/*`、`identities`、`jwks/*`、`oidc/login|callback`、`sync/*`、`jobs/*`（`integration.py`、`kms_crypto.py`）。

### 2.17 静态资源与回调
- **路由与处理**：`GET /demo.html`、`GET /favicon.ico`、`GET /web-src/*`、`GET /api/import/file/*`、`GET /api/pay/return`、`POST /api/pay/notify/alipay`、`POST /api/pay/notify/mock`（`server.py`）。支付回调原样返回纯文本 `success` / `fail`。

---

## 3. 已知问题与清理动作

1. **前端逻辑链弹窗误暴露**：旧版 `index.html` 与 `web/index.html` 在 `pageShell` 顶部注入 `openLogicChain()` 按钮并弹窗展示内部链路，已裁定从两个 HTML 中彻底移除。
2. **虚假端点与虚构模块名**：旧版 `LOGIC_API` 硬编码了后端不存在的路由（`/v1/mock/info`、`/v1/wrong-list`、`/v1/materials`）和虚构模块名（`paper_store`、`recite_store`、`study_material`），随逻辑链代码一并清理，真实映射以本文档第 1、2 节为准。
3. **测试锁定错误方向**：`tests/unit/fe-impl-features.spec.js` 原断言锁定了 `openLogicChain()` 入口与虚假文案，已同步更新为断言不再暴露该入口，同时保留 `PAPER`、`RECITE` 导航与 `GROUPS.G8` 挂靠测试。