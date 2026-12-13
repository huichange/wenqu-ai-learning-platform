# 问渠 AI 学习平台（WenQu · AI Learning Platform）

> 会赚钱的 AI 学习教练 —— 上传一份资料，自动生成摘要、知识点、思维导图与练习题；额度用尽即付费解锁，全链路支付宝真实收款。
>
> 在线演示：<https://ai-39-103-58-143.sslip.io/> ｜ 体验账号 `demo2026` / `Wenqu2026`

本仓库是**线上演示版的真实代码**：Python 标准库单体后端 + 原生前端 + SQLite，单容器部署。不含任何密钥、真实账号数据与私有配置。

## 为什么开源这份代码

这是一个「按次计费」的 AI 学习产品，商业闭环是它的核心：**额度 → 402 → 支付宝付款 → 验签 → 秒级解锁**。这条链路写在这份代码里，所以把它公开，方便评审与同行核对：

- 计费口径与套餐（`billing.py` / `model_price` 表）
- 支付下单、RSA2 签名、异步通知验签、幂等发货（`payment.py`）
- 多租户隔离与服务端会话签名（`server.py`）
- 单元测试 185+（`test_*.py`）

## 目录

```
backend/demo/
├── server.py            # HTTP 服务、路由、会话、多租户、静态资源
├── payment.py           # 支付宝下单 / 回调验签 / 查单
├── billing.py           # 积分计费、套餐、用量流水
├── llm_gateway.py       # 模型网关（OpenAI 兼容）
├── study_reader.py      # 文档精读与解析
├── importer.py          # PDF / DOCX / 文本导入与安全校验
├── kms_crypto.py        # 凭据加密
├── web-src/             # 前端页面
└── test_*.py            # 185+ 单元测试
deploy/                  # Docker Compose / Nginx / 环境变量模板
docs/                    # API 契约、功能流程、部署说明
```

## 快速运行

```bash
cd backend/demo
python -m pip install -r requirements.txt   # 仅 PDF 解析等可选依赖
python server.py                            # 默认 http://127.0.0.1:8899
```

无第三方依赖也能跑：核心只用 Python 标准库（`http.server` + `sqlite3`）。

首次启动会建表并写入演示数据（`DEMO_SEED=0` 可关闭）。数据库文件默认为 `backend/demo/demo.db`，可用 `DEMO_DB` 覆盖。

## 环境变量

见 `backend/demo/.env.example` 与 `deploy/.env.example`。关键项：

| 变量 | 作用 |
| --- | --- |
| `PAY_PROVIDER` | `mock` / `alipay` |
| `ALIPAY_APP_ID` / `ALIPAY_PRIVATE_KEY` / `ALIPAY_PUBLIC_KEY` | 支付宝应用凭据（**必须由部署者自行注入**） |
| `ALIPAY_GATEWAY` | 生产网关 `https://openapi.alipay.com/gateway.do`（留空按模式自动选） |
| `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY` | 模型网关（OpenAI 兼容） |
| `SESSION_SECRET` | 会话 HMAC 密钥，**生产必须注入** |

> ⚠️ 源码中的 `_DEMO_SECRET`、`TRIAL_PASSWORD` 是**公开演示用默认值**，代码里有守卫（`_KNOWN_PUBLIC_SECRETS`）识别并拒绝它们作为部署密钥。生产环境请务必通过环境变量注入独立密钥。

## 支付与计费口径

- 计价模型：`deepseek-chat`，输入 4 积分 / 1k tokens，输出 16 积分 / 1k tokens，单次 1–200 积分
- 积分价值：1 积分 = ¥0.01（¥5 = 500 积分）
- 套餐：免费档 / 会员 7 日卡 ¥6.9 / 月付 ¥29 / 年付 ¥299 / 机构席位 ¥20 月付 / 积分加油包 ¥5
- 下单：`alipay.trade.page.pay`（PC 与 H5 按 UA 分流）
- 通知：RSA2 验签 → 校验金额与订单状态 → 幂等发货；伪造签名的通知一律返回 `failure`

## 安全设计

- 多租户：`tenant_id` 只从 token 上下文取，SQL 全程 `WHERE tenant_id=?`，跨租户返回 403
- 会话：HMAC-SHA256 无状态签名，密钥由环境变量注入
- 文档解析：禁 DTD 与外部实体，独立进程 + 资源上限，扩展名与文件魔数双校验
- 凭据：`kms_crypto.py` 加密存储第三方接入凭据

## 许可

源码用于评审与学习参考。演示站点与「问渠 AI 学习平台」名称、视觉素材版权归作者所有。
