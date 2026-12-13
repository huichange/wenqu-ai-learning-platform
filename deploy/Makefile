# =============================================================================
# AI 学习平台 · 运维 Makefile（在 deploy/ 目录下执行：`cd deploy && make <target>`）
# -----------------------------------------------------------------------------
# 前置：已安装 Docker + Docker Compose v2（云端主机）。本机无 Docker，故 up/down 等
#       需 Docker 的目标在本机无法执行，请用 `make smoke`（它走 no-docker 测试桩，
#       等价于 scripts/local-up-no-docker.sh --smoke）。
#
# 常用：
#   make up        拉起全部 5 个服务（含构建镜像）
#   make down      停止并移除容器（保留卷）
#   make migrate   Prisma migrate deploy（建表）
#   make seed      执行种子数据
#   make health    一键健康检查
#   make smoke     demo 9/9 + ai 5/5 合并冒烟（无需 Docker）
#   make logs      跟踪全部服务日志
#
# 说明：.env 由 docker compose 自动读取，此处不重复 include（避免 Make 语法冲突）。
#       make smoke 不依赖 Docker，直接复用 scripts/local-up-no-docker.sh --smoke。
# =============================================================================

COMPOSE = docker compose

.PHONY: up down migrate seed health smoke logs help

help:
	@echo "目标: up down migrate seed health smoke logs"
	@echo "详见 deploy/README.md"

up:
	$(COMPOSE) up -d --build

down:
	$(COMPOSE) down

migrate:
	$(COMPOSE) exec -T nestjs npx prisma migrate deploy

seed:
	$(COMPOSE) exec -T nestjs npx prisma db seed

health:
	@echo "== 容器状态 =="; $(COMPOSE) ps
	@echo "== nestjs ==";     curl -fsS http://localhost:$${NESTJS_PORT:-3000}/health    || echo "nestjs 未就绪"
	@echo "== ai-service =="; curl -fsS http://localhost:$${AI_SERVICE_PORT:-8921}/health    || echo "ai-service 未就绪"
	@echo "== nginx ==";      curl -fsS http://localhost:$${NGINX_PORT:-8080}/                || echo "nginx 未就绪"

# 合并冒烟：复用 no-docker 测试桩（demo 9/9 + ai 5/5），不依赖 Docker
smoke:
	bash ../scripts/local-up-no-docker.sh --smoke

logs:
	$(COMPOSE) logs -f --tail=100
