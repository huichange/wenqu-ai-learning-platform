# AI 学习平台后端 API 契约（v4.71.1）

> 适用范围：`backend/demo/server.py` 同源演示后端。本文是前端、E2E 与后端联调测试的共同契约；
> 任何路由或字段变更必须同步本文与 `backend/demo/test_study_reader_http.py`。
> 所有金额单位均为**整数分**，所有时间均为 ISO 8601 字符串。

---

## 1. 公共约定

### 1.1 基址与传输

- 默认开发基址：`http://127.0.0.1:8792`（以实际启动端口为准）。
- `Content-Type: application/json; charset=utf-8`。
- `OPTIONS` 预检返回 `204`；响应带 CORS 头与 `Cache-Control: no-store`。
- 所有 JSON 响应带 `X-Trial-Project` 与 `X-Trial-Pid` 头，用于确认连接到正确实例。

### 1.2 认证与租户

- 登录后把 `token` 放到任一受支持通道：`Authorization: Bearer <token>`、`X-Token`、`X-Demo-Session`、`X-Session-Token`、查询串 token 键或会话 Cookie。
- token 是自包含 HMAC-SHA256 签名载荷，内含 `tenant_id / user_id / role / exp`。
- **`tenant_id` 只从验签后的 token 上下文取得**。请求体、查询串、请求头中的 `tenant_id` 一律忽略；跨机构访问返回 `403 FORBIDDEN`。
- 角色闸：`/api/teacher/*` 仅 `teacher`；`/api/student/*` 仅 `student`；`/api/org/*` 仅 `org_trial`。未列出的接口登录即可用。
- 演示种子口令：`trial2026`（仅试用/演示环境）。

### 1.3 响应结构

成功：`{ "ok": true, ...业务字段 }`。

失败：

```json
{
  "ok": false,
  "error": "ERROR_CODE",
  "message": "可直接展示给用户的中文说明",
  "constraints": [],
  "extra": {}
}
```

常见状态码：

| 状态码 | error | 含义 |
| --- | --- | --- |
| 400 | `BAD_REQUEST` | 参数缺失/非法 |
| 401 | `UNAUTHORIZED` | 未登录或验签失败 |
| 402 | `PAYMENT_REQUIRED` | 额度不足；`upgrade` 字段给出套餐、商品与下单接口 |
| 403 | `FORBIDDEN` | 角色或租户越权 |
| 404 | `NOT_FOUND` | 路由或资源不存在 |
| 405 | `METHOD_NOT_ALLOWED` | 方法不支持 |
| 413 | `SIZE` | 请求体/材料超出限制 |
| 415 | `FORMAT` | 媒介类型不支持 |
| 422 | `CONTENT` / `QUESTION` / `PDF_NO_TEXT` | 内容校验失败 |
| 429 | `RATE_LIMITED` | 触发限流 |
| 502 | `STORE_CORRUPT` | 存储数据损坏 |
| 503 | `LLM_UNAVAILABLE` / `MODEL_UNAVAILABLE` | 模型不可用；预扣已回补 |

---

## 2. 匿名诊断与身份

### `GET /api/health`

返回服务状态、当前数据库文件名、构建号、认证通道列表与脱敏 LLM 健康信息。
`secret_fp` 只是会话密钥前 12 位 SHA-256 指纹；**不返回密钥、完整 base_url 或 prompt**。

`secret_source` 与 `demo_auth` 用于线上审计「当前是否处于 token 可伪造的演示态」：

- `secret_source = "env"`：显式注入了 ≥32 字节 `SESSION_SECRET`，正式态，token 不可伪造。
- `secret_source = "demo-public-constant"` 且 `demo_auth = true`：回退到公开演示常量（发布沙箱多副本保持一致），仅演示语义，**绝不可上生产**。
- 正式部署守卫：`DEMO_MODE=0` 且设置 `PORT` 但未配置强密钥时拒绝启动，避免演示常量误入生产。

### `GET /api/ai/health`

返回 `{ ok, gateway, note }`。无需登录，只回脱敏指纹。

### `POST /api/login`

```json
{ "username": "stu-qihang-01", "password": "trial2026", "org_code": "可选机构码" }
```

成功返回 `{ ok, token, user, tenant_id, role }`。口令错误统一 `401 UNAUTHORIZED`，不区分账号是否存在。

### `POST /api/register`

个人自学账号注册。字段至少包含 `username / password / display_name`；弱口令返回 `400`。机构账号只能由平台或机构发放。

### `GET /api/roles`

返回角色矩阵与各角色可见能力，用于前端首屏差异化。

---

## 3. AI 能力与计费

### `GET /api/ai/capabilities`（登录）

返回能力清单：`id / name / fields / max_tokens / billable`，**不返回 prompt 原文**。

### `POST /api/ai/chat`（登录）

```json
{
  "messages": [{ "role": "user", "content": "解释一下内角和" }],
  "client_request_id": "可选幂等键",
  "est_tokens": 0
}
```

也可只传 `prompt`。成功返回：

```json
{
  "ok": true,
  "text": "...",
  "usage": { "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0 },
  "model_used": "实际模型或回落模型",
  "mock": false,
  "billing": {},
  "quota": {},
  "client_request_id": "..."
}
```

同一 `client_request_id` 重放会返回 `replay: true`，**不重复扣费**。

### `POST /api/ai/invoke`（登录）

```json
{
  "capability": "companion",
  "payload": { "question": "我还是不懂", "context": "内角和" },
  "client_request_id": "可选幂等键",
  "est_tokens": 0
}
```

服务端按注册表白名单构造 messages；`payload` 中的 `tenant_id / token / api_key / system / messages` 等禁用键会被丢弃。响应在 `/api/ai/chat` 基础上增加 `capability`；`capability=chat` 时还会追加来源/跳转/联网状态字段。

### 计费链

唯一执行链是 `server._ai_run`：预检 → 预扣 → 调用模型 → 按真实 usage 结算 → 失败全额回补。
精读等调用方传 `reject_mock=True`；网关 `auto` 模式降级为 mock 时，在结算前回补并抛 `503 MODEL_UNAVAILABLE`。

### `GET /api/billing/quota`、`/api/billing/usage?limit=50`、`/api/billing/plans`、`/api/billing/prices`

分别返回额度视图、流水、套餐与模型单价。1 积分 = ¥0.01。

---

## 4. 精读闭环 `/api/study/*`

所有精读接口登录即可用；租户、用户与权限全部来自 token 上下文。

### `POST /api/study/analyze`

```json
{
  "mode": "question | reading",
  "mime": "text/plain | image/png | image/jpeg | application/pdf | DOCX",
  "name": "原稿名称",
  "content": "base64（不含 data: 前缀）",
  "web": false
}
```

约束：

- `Content-Length` 上限 `7,050,000` 字节，超出返回 `413 SIZE`。
- base64 解码后不超过 `5 MiB`；文本不超过 `14,000` 字且不得含 `\0`。
- PNG/JPEG 必须带正确魔数；PDF 必须有可提取文字层，扫描件返回 `422 PDF_NO_TEXT`。
- 幂等键掺入**内容哈希 + mode + mime**，同一材料不同模式不会误命中。

成功返回：

```json
{
  "id": "材料 ID",
  "title": "...",
  "text": "...",
  "summary": "...",
  "concepts": [],
  "annotations": [{ "kind": "重点|易错|理解|方法", "quote": "...", "note": "...", "box": [0,0,0,0], "page": 1 }],
  "mindmap": [],
  "table": [],
  "practice": [],
  "sources": [],
  "keyword_hits": [{ "keyword": "...", "tag": "...", "note": "...", "source": "reading_rules" }],
  "question_reference": {},
  "created_at": "ISO 8601",
  "mode": "question",
  "mime": "image/png",
  "status": "ready"
}
```

题库引用（`question_reference`）规则：

- 同租户、归一化题面**唯一命中**才挂引用；歧义或零命中不返回。
- 学生未交卷：`answer = null`、`analysis = null`、`answer_revealed = false`。
- 学生通过 `/api/practice/submit` 交卷后，或教师身份：`answer / analysis` 揭晓。
- `reveal_answer=None` 一律 fail-closed，绝不泄露答案。

### `GET /api/study/archive`

返回当前用户已归档材料的精简列表：`id / title / concepts / created_at / mime / mode`。

### `GET /api/study/material?id=<材料ID>`

返回完整分析结果，并附加 `original: { name, mime, content }`。其他租户或用户返回 `404 NOT_FOUND`。

### `POST /api/study/archive`

```json
{ "id": "材料 ID" }
```

幂等；重复归档同一 ID 返回 `{ ok: true, id }`。

### `POST /api/study/ask`

```json
{ "id": "材料 ID", "quote": "材料中真实存在的原文", "question": "不理解的地方" }
```

`question` 长度 1–1500；`quote` 必须逐字出现在材料 `text` 中，否则 `422 QUESTION`。
服务端把材料与选段作为数据传入模型，明确要求区分原文与指令、引用选段并给一个例子。

---

## 5. 资料与上传 `/api/materials*`

登录即可用；租户与权限全部来自 token 上下文（`tenant_id` 不读 body / query / header）。

### `POST /api/materials`

```json
{ "title": "...", "body": "...", "type": "文档", "visibility": "...", "course_id": "...", "kp_id": "..." }
```

创建资料；权限、可见性与租户校验在 `api_create_material` 内完成。

### `POST /api/materials/upload`（文件上传转资料，方案 B）

```json
{ "filename": "课件.pdf", "content_b64": "<不含 data: 前缀的 base64>",
  "title": "可选标题", "type": "文档", "visibility": "...", "course_id": "...", "kp_id": "..." }
```

- 接收文件字节后在服务端解析正文并写入 `material`；**不落盘、不保存原件**，因此没有文件服务暴露面，AI 检索可直接命中正文。
- 类型白名单：`pdf / docx / txt / md / markdown / csv`；其他类型返回 `400 INVALID_ARGUMENT`。
- 单文件上限 `6 MiB`（`MAX_UPLOAD_BYTES`）；超出返回 `413 FILE_TOO_LARGE`。
- 入库正文上限 `200,000` 字符（`MAX_MATERIAL_CHARS`），超出截断并回 `source_file.truncated = true`。
- 解析：DOCX 用标准库 `zipfile + ElementTree`（零依赖）；TXT/MD/CSV 按 `utf-8 / utf-8-sig / gbk` 兼容解码；PDF 走可选 `pypdf`，缺失时明确报错而不影响其它格式。
- 空正文或扫描件（不足 20 字）返回 `400 PARSE_FAILED`；加密 PDF 同样拒绝。
- 权限：`org_trial / teacher / self` 可上传，`org_student`（机构学员）返回 `403 FORBIDDEN`。
- 可见性、租户校验全部复用 `api_create_material`，与手动建资料保持同一口径，避免两套逻辑分歧。
- 成功返回体在 `api_create_material` 结果上附加：

```json
"source_file": { "filename": "课件.pdf", "ext": ".pdf", "bytes": 12345, "chars": 6789, "truncated": false }
```

> 说明：此接口面向「机构资料 + AI 可检索」，与 `POST /api/import/*`（C 端个人文件库、只抽 2000 字预览、不进 `material` 表）定位不同，二者并存不互相替代。

---

## 6. 支付路径 `/api/pay/*`

- `GET /api/pay/catalog`：服务端商品目录，价格单位整数分。
- `POST /api/pay/orders`：`{ "sku": "points_500", "quantity": 1 }`，价格只从服务端 `CATALOG` 取。
- `GET /api/pay/orders/<id>`、`POST /api/pay/orders/<id>/confirm`、`POST /api/pay/refunds`、`GET /api/pay/ledger`：订单、确认、退款与流水。
- `POST /api/pay/notify/mock`、`POST /api/pay/notify/alipay`、`GET /api/pay/return`：匿名回调，原样返回纯文本 `success` / `fail`，不走 JSON 统一序列化。
- 所有支付路径的 `tenant_id` 只来自 `ctx`，绝不读 body / query / header。

---

## 7. 模型网关配置（Gemini 原生分支）

当 `LLM_PROVIDER=gemini | google | google-gemini` 时，走原生 `generateContent`：

```bash
LLM_PROVIDER=gemini
LLM_BASE_URL=https://www.blackaicoding.com/v1beta
LLM_MODEL=gemini-4-hydrogen
LLM_API_KEY=<仅在环境变量中提供，禁止写入仓库>
LLM_MODE=live
```

请求形态：

```text
POST {baseURL}/models/{model}:generateContent
x-goog-api-key: <key>
{
  "contents": [{ "role": "user", "parts": [{ "text": "..." }] }],
  "systemInstruction": { "parts": [{ "text": "..." }] },
  "generationConfig": {
    "maxOutputTokens": 9216,
    "thinkingConfig": { "thinkingBudget": 8192 }
  }
}
```

- 图片 `image_url` → `inline_data { mime_type, data }`；PDF `input_file` → `inline_data`。
- `gemini-4-*` 默认 `thinkingBudget=8192`，Pro 模型默认 `24576`；`maxOutputTokens` 会把预算加上，避免思考过程耗尽可见输出。
- 精确模型名 `gemini-4` 在当前账号返回 `404`；已实测可用的是 `gemini-4-hydrogen`。
- OpenAI 兼容分支（DeepSeek 等）完全不变：仍是 `/chat/completions` + `Authorization: Bearer`。
- 密钥只从环境变量读取，响应、日志、报告与仓库中均不得出现明文。

---

## 8. 契约回归测试

执行：

```bash
bash scripts/run-all-tests.sh
```

其中包含：

- `backend/demo/test_llm_gateway_gemini.py`：Gemini 原生端点、鉴权头、多模态载荷、thinking 预算与 OpenAI 分支不回归；
- `backend/demo/test_study_reader_http.py`：真实启动本地后端 + 录制式上游 stub，覆盖 `/api/study/*`、`/api/ai/*`、7MB 限制、租户隔离、答案门控、mock 补偿、Gemini 原生联调，以及 `/api/materials/upload` 的 TXT/DOCX 解析、类型白名单、6MB 上限、权限与空正文拒绝；
- `tests/e2e/engineering-audit.spec.js`：桌面/移动全页面、全弹层、精读输出与截图矩阵。
