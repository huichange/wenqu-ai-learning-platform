# AI 学习平台 · 部署与运维手册（README）

> 本仓库已收敛为「可一键拉起 / 可发布上线」形态。本文档面向**运维与交付**，配合 `deploy/` 与 `scripts/` 使用。
>
> 配套代码（只读，不在本文档修改范围）：`backend/demo/`（零依赖演示后端）、`backend/ai-service/`（FastAPI AI 微服务）、`backend/nestjs/`（NestJS + Prisma）、`architecture/01~08`（架构与验收文档）。

---

## 0. 目录结构（本次新增）

```
deploy/
├── docker-compose.yml        # 5 服务编排（postgres/redis/nestjs/ai-service/frontend-nginx）
├── .env.example              # 全部环境变量（中文注释）
├── Makefile                  # make up / down / migrate / seed / health / smoke / logs
├── nginx.conf                # 静态托管 + 反代 /api→nestjs、/ai→ai-service + 安全头
├── README.md                 # 本文件
└── docker/
    ├── Dockerfile.nestjs     # 多阶段构建 NestJS
    ├── Dockerfile.aiservice  # FastAPI + LangGraph（MOCK 零密钥可跑）
    └── Dockerfile.frontend   # nginx 托管单文件原型
scripts/
└── local-up-no-docker.sh     # 本机无 Docker 一键体验 + 合并冒烟（支持 --smoke）
```

> **构建上下文约定**：`docker-compose.yml` 中所有 `build.context` 指向项目根（`..`），Dockerfile 位于 `deploy/docker/`，因此可在不改动 `backend/*` 的前提下 `COPY` 源码与 `index.html`。

---

## 1. 本机无 Docker 一键体验（开发 / 演示）

本机环境：**无 Docker、无本地 Postgres/Redis、Python(FastAPI 依赖已就位)、Node 22 可用**。因此用「零依赖 + MOCK」跑通可体验产品。

```bash
# 在 Git Bash（Windows）中执行，从项目根目录：
bash scripts/local-up-no-docker.sh
```

脚本会：
1. 启动 `backend/demo/server.py`（演示后端，默认 **8899**，托管 `/prototype`、`/demo.html`、`/api/*`）；
2. 启动 `backend/ai-service`（**MOCK_MODE=1**，默认 **8921**，零密钥可跑 SSE 流式与六段流水线）；
3. 用 Python 标准库 `http.server` 托管前端根（默认 **8900**）；
4. **同一条命令内**跑合并冒烟：`demo 9/9` + `ai 5/5`，打印汇总；
5. 默认模式常驻运行，按 `Ctrl-C` 停止并清理（trap 回收全部子进程）。

端口冲突时自动轮询候选端口（8899/8902…、8921/8922…、8900/8905…），**不会 sleep 死循环**。

体验入口：
- 完整体验（真实后端联调）：`http://127.0.0.1:<demo端口>/demo.html`
- 静态前端根：`http://127.0.0.1:<http端口>/`
- `index.html` 启动即探测 `/api/health`：可达走 `POST /api/login` + `GET /api/bootstrap`；不可达（纯静态）回退到内置 3 家机构快照，体验一致。

> **租户铁律（前端已落实）**：`index.html` 仅把登录返回的 token 放进 `Authorization: Bearer` 头；`tenant_id` 由 `/api/bootstrap` 回传，前端**绝不**自行拼装或外发 `tenant_id`。

### 仅跑冒烟（CI / 快速校验）

```bash
bash scripts/local-up-no-docker.sh --smoke     # 起服务→跑 demo 9/9 + ai 5/5→退出（退出码 0/1）
# 等价于：
cd deploy && make smoke
```

实际在本机跑通结果（交付时实测）：**demo 9/9 PASS、ai 5/5 PASS**，ai-service 因本机 8921 被占用自动切换至 8922 后仍全部通过，验证端口冲突自动切换有效。

---

## 2. 云端 Docker 部署（生产 / 发布上线）

目标主机需预装 **Docker Engine + Docker Compose v2**，且能访问容器镜像源。

```bash
cd deploy
cp .env.example .env          # 按需修改：强随机 JWT_SECRET / 密码 / 域名
# ⚠️ 关键：nestjs 与 ai-service 的 JWT_SECRET 必须完全相同（见 .env.example 注释）
make up                       # 构建镜像并拉起 5 个服务（含依赖顺序与 healthcheck）
make migrate                  # Prisma migrate deploy 建表
make seed                     # 写入种子数据（可选）
make health                   # 一键健康检查
```

访问入口：`http://<服务器IP或域名>:<NGINX_PORT，默认 8080>/`。
- 浏览器请求 `/api/*` → 反代到 `nestjs:3000`
- 浏览器请求 `/ai/*` → 反代到 `ai-service:8921`（去 `/ai` 前缀）
- 前端静态由 `frontend-nginx` 托管

### 服务拓扑

```
                ┌─────────────────┐
   浏览器 ─────▶ │ frontend-nginx │ :8080
                └────────┬────────┘
            /api/*      │      /ai/*
         ┌──────────────┴───────────────┐
         ▼                              ▼
   ┌────────────┐                 ┌──────────────┐
   │   nestjs   │◀──JWT(HS256)──▶│ ai-service   │
   │  :3000     │                 │  :8921       │
   └──┬─────┬──┘                 └──────────────┘
      │     │
      ▼     ▼
  postgres  redis
  :5432    :6379
```

### 生产注意
- `MOCK_MODE` 默认 `1`（零密钥即可拉起演示）。接真实 LLM/向量库时，将 `.env` 中 `MOCK_MODE=0` 并填妥 `LLM_*` / `QDRANT_*`。
- 生产务必启用 TLS：在 `nginx.conf` 的 server 块增加 `listen 443 ssl;` 与证书，并开启 `Strict-Transport-Security` 头；`DOMAIN` 仅作文档/证书用途。
- `postgres` / `redis` 的宿主机端口映射默认开启便于调试；生产建议注释掉，仅经内网/compose 网络访问。

---

## 3. 环境变量清单（`.env`）

完整清单见 `deploy/.env.example`（逐行中文注释）。要点：

| 分组 | 变量 | 说明 |
|---|---|---|
| 域名 | `DOMAIN` | 仅文档/TLS 用 |
| Postgres | `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` / `POSTGRES_PORT` | 主库；compose 内拼为 `DATABASE_URL` |
| Redis | `REDIS_PASSWORD` / `REDIS_PORT` | 队列/缓存；compose 内拼为 `REDIS_URL` |
| NestJS | `NESTJS_PORT`、`JWT_SECRET`、`REFRESH_TOKEN_SECRET`、`JWT_EXPIRES_IN` | **JWT_SECRET 须与 ai-service 一致** |
| NestJS | `DATABASE_URL`(自动)、`REDIS_URL`(自动)、`LLM_*`、`VECTOR_DIM`、`QUOTA_*`、`TRIAL_*`、`CORS_ORIGINS`、`RATE_LIMIT_*` | 缺失即占位降级 |
| AI 服务 | `AI_SERVICE_PORT`、`JWT_SECRET`(共享)、`JWT_ALGORITHM`、`MOCK_MODE`、`LLM_*`、`EMBED_*`、`QDRANT_*` | **JWT_SECRET 须与 nestjs 一致** |
| Nginx | `NGINX_PORT` | 浏览器入口 |
| 前端 | `VITE_API_BASE` / `VITE_AI_BASE` | Vite 工程用；当前单文件原型走相对 `/api` |

> **共享密钥红线**：`nestjs` 与 `ai-service` 的 `JWT_SECRET` 必须为**同一值**（HS256 同一把密钥），否则 ai-service 无法验签 nestjs 签发的 token。`.env.example` 两处均加注强调。

---

## 4. 健康检查与排查

### 一键检查
```bash
cd deploy && make health
```
逐项探测 `nestjs /api/health`、`ai-service /health`、`nginx /`。

### 单服务排查
```bash
make logs                       # 跟踪全部服务日志
docker compose logs -f nestjs   # 单服务
docker compose ps               # 容器状态与健康状况
curl -fsS http://localhost:3000/api/health     # nestjs
curl -fsS http://localhost:8921/health         # ai-service
curl -fsS http://localhost:8921/ready          # ai-service 就绪（依赖检查）
```

### 常见现象
- **nestjs 一直 unhealthy**：确认 `postgres`/`redis` 已 healthy（依赖顺序）；查 `docker compose logs nestjs` 是否 `DATABASE_URL` 连不上。
- **ai-service 5/5 失败（MOCK 却 500）**：确认 `MOCK_MODE=1` 且 `JWT_SECRET` 与冒烟签名的密钥一致；真实模式需 `LLM_*` 就绪。
- **前端白屏 / /api 404**：确认 nginx 反代 `/api/` → `nestjs:3000` 未遗漏；`nginx -t` 校验配置。

---

## 5. 备份与恢复

### PostgreSQL（主库，最重要）
```bash
# 备份
docker compose exec -T postgres pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB" > backup_$(date +%F).sql
# 恢复
docker compose exec -T postgres psql -U "$POSTGRES_USER" "$POSTGRES_DB" < backup_YYYY-MM-DD.sql
```
卷 `postgres_data` 持久化于宿主机；迁移主机时也可直接备份该卷目录。

### Redis
- 默认已开启 AOF（`appendonly yes`），数据在卷 `redis_data`。常规无需单独备份；如需冷备，停服后拷贝卷目录。

### 应用层（代码/配置）
- `deploy/` 下的 compose / Dockerfile / nginx.conf / .env 纳入版本管理（`.env` 加 `.gitignore`，绝不提交明文密钥）。
- 密钥通过 KMS / Vault 下发，不在仓库留存。

---

## 6. 与 architecture/01~08 的对应关系

| 文档 | 主题 | 本交付物的落点 |
|---|---|---|
| `architecture/00-架构与UI完善总纲.md` | 总纲 | 整体编排与 README 总览 |
| `architecture/01-多租户与机构试用账号体系.md` | 多租户 + 试用账号 | compose 中 nestjs/ai-service **共用 JWT_SECRET**；前端不读请求头 `tenant_id`（§3.8） |
| `architecture/02-师生关联与教学闭环.md` | 师生闭环 | demo 后端 `/api/teacher/*`、`/api/student/*`（已 9/9 验证） |
| `architecture/03-全功能实现流程框架.md` | 实现流程 | ai-service 六段流水线 + 三层裁决（SSE 治理元数据已验证） |
| `architecture/04-接口契约与口径归一.md` | 接口契约 | nginx 反代 `/api`/`/ai` 的路由前缀与 README 端口约定 |
| `architecture/05-待确认决策台账.md` | 待确认项 | `.env` 中 `OSS_*`/`LLM_*` 等占位待生产填妥 |
| `architecture/06-一致性与回归验收报告.md` | 一致性验收 | `make smoke` = demo 9/9 + ai 5/5，作为回归基线 |
| `architecture/07-端到端联调验证.md` | 端到端联调 | `local-up-no-docker.sh` 即为无 Docker 的端到端联调入口 |
| `architecture/08-PrepDojo-backend复用分析.md` | AI 微服务复用 | `backend/ai-service` 的 MOCK 降级路径（requirements.txt 可选依赖） |

---

## 7. 已知约束 / 遗留风险

- **本机无法 `docker compose config`**：交付机无 Docker，compose YAML 经人工核对结构自洽，未在容器引擎验证构建；首次在云端 `make up` 时若报错请反馈具体日志。
- **nestjs 本机不可 boot**：无 Postgres/Docker，仅能跑 `demo`（零依赖）与 `ai-service`（MOCK）验证闭环；NestJS + Prisma 的真实建表/启动需在云端进行。
- **前端为单文件原型**：`index.html` 非 Vite 构建物，`VITE_*` 暂未生效；若改造为 Vite 工程，`Dockerfile.frontend` 应改为 `COPY dist/`。
- **ai-service 真实模式依赖**：`openai`/`langgraph`/`qdrant-client` 为可选降级依赖；开启 `MOCK_MODE=0` 前需 `pip install` 这些包并填妥 `LLM_*`/`QDRANT_*`。
- **租户铁律贯穿**：任何服务均不读请求头里的 `tenant_id`；跨服务信任仅来自 JWT。已在前端与 compose 注释双重固化。
