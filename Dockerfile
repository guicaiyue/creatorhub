# CreatorHub 服务器 Web 版镜像
#
# 多阶段构建：
#   1) frontend：Node 22 构建 app/web/（index.html / app.js / workbench.js）
#   2) runtime：Python 3.12 + 运行依赖 + 前端产物
#
# 浏览器内核：**不在镜像内**。服务器版通过 CloakBrowser 共享渲染服务
# （cloakserve，`browser_backend=cloak_cdp`）按账号 seed 派生远程 Chrome；
# 本镜像不含 Chromium，也不需要 Xvfb。
#
# 构建：
#   docker build -t ghcr.io/guicaiyue/creatorhub:latest .
# 运行（见 deploy/docker-compose.yml）：
#   docker run --rm -p 8000:8000 -v creatorhub-data:/app/data \
#     -e CREATORHUB_SERVER_MODE=server -e CREATORHUB_AUTH_PASSWORD=*** \
#     ghcr.io/guicaiyue/creatorhub:latest

# syntax=docker/dockerfile:1.7

# ── 阶段 1：前端构建 ────────────────────────────────────────────────
FROM node:22-slim AS frontend
WORKDIR /build
# 依赖层单独缓存：package.json 不变就不重装。
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend ./frontend
# build.mjs 会把产物写进 app/web/，先放一个空目录占位。
COPY app/web ./app/web
RUN npm run build:ui

# ── 阶段 2：Python 运行时 ───────────────────────────────────────────
FROM python:3.12-slim

# 系统依赖：
#   ffmpeg        —— 媒体转码 / 音频提取（imageio-ffmpeg 是兜底）
#   nodejs        —— PyExecJS 执行小红书创作平台签名 JS
#   curl          —— HEALTHCHECK
#   tini          —— PID 1 收尸（uvicorn 子进程/Playwright driver）
#   libnss3 等    —— patchright 的 driver 运行库（远程 CDP 也需要 driver 进程）
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        nodejs \
        curl \
        tini \
        ca-certificates \
        libnss3 \
        libatk1.0-0 \
        libatk-bridge2.0-0 \
        libcups2 \
        libdrm2 \
        libxkbcommon0 \
        libxcomposite1 \
        libxdamage1 \
        libxfixes3 \
        libxrandr2 \
        libgbm1 \
        libpango-1.0-0 \
        libcairo2 \
        libasound2 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Python 依赖层（requirements.txt 不变就不重装）。
COPY requirements.txt ./
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

# 应用代码 + 前端产物。
COPY . .
COPY --from=frontend /build/app/web ./app/web

# 运行时目录（data 卷挂载点；config.yaml 由部署时挂载或环境变量注入）。
RUN mkdir -p /app/data /app/logs \
    && chmod 0755 /app/data /app/logs

ENV PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PYTHONIOENCODING=utf-8 \
    TZ=Asia/Shanghai \
    CREATORHUB_SERVER_MODE=server

EXPOSE 8000

# 健康检查打公开的 /api/health（不需要认证）。
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "uvicorn", "app.main:app", \
     "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--forwarded-allow-ips", "*"]
