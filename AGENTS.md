# CreatorHub — 项目说明与重构约定

> 本文件是 dsh / AI agent 进入本仓库的第一读物。先读完再动手。

## 这是什么

CreatorHub 是**多平台内容管理工作台**（11 平台：抖音 / 小红书 / 海外小红书 / 快手 /
视频号 / TikTok / 哔哩哔哩 / Instagram / Twitter / Facebook / YouTube）。
Python 3.10+ / FastAPI / SQLModel(SQLite) / uvicorn / React 19 + esbuild / Playwright(Patchright)。

两种运行形态（同一套代码，靠 `server.mode` 与 `engine.browser_backend` 切换）：

| 形态 | 访问边界 | 浏览器内核 |
| --- | --- | --- |
| **local**（桌面版默认） | 仅回环，免登录 | 本机 Chrome / Patchright / fingerprint-chromium |
| **server**（服务器 Web 版） | 密码认证，tailnet 反代 | 共享 CloakBrowser 渲染服务（`cloak_cdp`） |

服务器版已落地并在 NAS 生产验证（提交 `8776d80`）；方案、契约与验证记录见
[`docs/REFACTOR-server-web.md`](docs/REFACTOR-server-web.md)，部署见 [`deploy/README.md`](deploy/README.md)。

## 目录速查

| 路径 | 作用 |
| --- | --- |
| `app/main.py` | FastAPI 入口（中间件 + 路由装配） |
| `app/local_access.py` | 访问边界：`AccessControlMiddleware`（local 回环 / server 密码认证） |
| `app/api/auth.py` | 服务器模式登录 / 登出 / 状态 |
| `app/api/browser_stream.py` | 远程浏览器画面推流（CDP Screencast WS）与输入转发 |
| `app/browser/` | 浏览器生命周期（48 文件，核心 `manager.py` 约 2800 行） |
| `app/browser/backends.py` | 后端抽象（`default` / `local` / `fingerprint_chromium` / `cloak_cdp`） |
| `app/browser/cloak.py` | CloakBrowser 远程 CDP 客户端（健康检查 / 预热 / 连接 / 回收） |
| `app/platforms/` | 11 平台实现（108 文件，重构不碰） |
| `app/api/` | 37 个路由模块 |
| `app/services/` | 16 个领域服务 |
| `app/models.py` | SQLModel 表（`DouyinAccount` 承载全部平台账号） |
| `app/web/` | **构建产物**，不要手改（源码在 `frontend/`） |
| `frontend/` | 前端源码（`app/*.js` 业务、`matrix/*.jsx` 矩阵、`html/*.html` 分区） |
| `desktop/` | 桌面壳（Windows WebView2 / macOS WKWebView），服务器版不加载 |
| `scripts/` | 冒烟与工具脚本（`smoke_cloak.py` / `test_cloak_manager.py` / `hash_password.py`） |
| `deploy/` | Docker 部署（compose / env 模板 / 运维说明） |
| `docs/` | 设计文档 |

## 常用命令

```bash
# 源码运行（首次自动建 .venv 并装依赖；local 模式）
./start.sh

# 服务器模式（本机验证用；容器部署见 deploy/README.md）
CREATORHUB_SERVER_MODE=server CREATORHUB_AUTH_PASSWORD='***' \
CREATORHUB_BROWSER_BACKEND=cloak_cdp CREATORHUB_CLOAK_URL=http://127.0.0.1:3000 \
  .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8001

# 前端构建（改了 frontend/ 必须跑）
npm ci && npm run build:ui

# 冒烟（cloak 契约 / manager 集成）
.venv/bin/python scripts/smoke_cloak.py
.venv/bin/python scripts/test_cloak_manager.py

# 只读健康检查（公开路径，不需要认证）
curl -s http://127.0.0.1:8000/health
```

**注意**：仓库**没有 tests 目录**。CI 有 5 个 workflow：`docker-image.yml`（push main
构建推送 ghcr 镜像）、`windows-installer.yml` / `macos-installer.yml`（打 tag 时打包）、
`pages-preview.yml` / `star-history.yml`（文档站与图表）。改核心逻辑时先补冒烟脚本（`scripts/`），
再动 `app/browser/`。

## 重构红线（2026-12-05 起）

1. **不碰 `app/platforms/`**：只要 Playwright API 不变，108 个平台文件一行不改。
   改平台层先证明现有 API 不够用，并在本文档记录理由。
2. **`app/web/` 是产物**：所有前端改动落在 `frontend/`，跑 `npm run build:ui` 生成。
3. **`local` 模式必须保持可用**：`cloak_cdp` 是**加分支**不是替换。
   本机开发仍走本地 Chrome/Patchright；服务器部署才切 cloak。
4. **共享 Chrome 的释放顺序固定**：只关本会话 page → 断连 → 按需
   `POST /fingerprint/<seed>/close`。`connect_over_cdp` 的 `browser.close()` 实测是
   断开连接（Chrome 存活、`connections` 归零），但不要依赖这个语义——runner-captcha
   用的是 sync API + 线程 driver，语义不同。
5. **seed 一旦分配永不改**：`ch-{platform}-{account_id}-{hash12}`，等于现有 `fp_seed` 的画像固定原则。
   同一台 cloakserve 上 seed 前缀必须与 runner-captcha（`rc-`）区分。
6. **登录态以 DB `storage_state` 为准**：远程模式没有本地 profile 目录，
   连接后注入、断开前回写，回写失败要留日志。`storage_state` 不覆盖 IndexedDB——
   抖音等 SPA 需逐平台验证。
7. **健康检查只用根路径 `/`**：`/json/version` 不带 fingerprint 会派生 `__default__` Chrome，
   污染 first-launch-wins。
8. **环境变量覆盖写在 `load_config` 的 `if p.exists()` 外面**：容器里没有 `config.yaml`，
   写进块内会导致 `CREATORHUB_SERVER_MODE` 等全部静默失效（2026-12-05 踩过）。

## 部署形态

- **NAS（xrzNas）**：容器 `creatorhub`（`/vol1/1000/docker/creatorhub/`，`127.0.0.1:8000`，
  healthy），复用现有 `cloak-browser`（`10.77.20.2:3000`，`browser-shared` 网络），
  `NO_PROXY` 含 `cloak-browser`。
- **访问**：tailnet `https://xrznas.tail1eeff.ts.net:8000/`（tailscale serve），不开公网。
- **镜像**：CI 构建推送 `ghcr.io/guicaiyue/creatorhub:latest`（多架构 amd64+arm64）。
- **本机（arch-desktop）**：`~/Projects/cloak-browser`（`127.0.0.1:3000`），开发调试用。

## 参考实现

- `~/Projects/cloak-browser/README.md` — cloakserve 的 compose 与 seed 契约。
- `~/Projects/runner-captcha/server/browser_session/remote_cdp.py` — 远程 CDP 的时序契约
  （预热、502、不 close、reclaim；记忆节点 275）。
- `gee-fox/geefox` 的 `geefox-actuator/src/geefox_actuator/server/preview.py` 与
  `geefox-orchestrator/src/components/debugger/usePreviewStream.ts` — 登录可视化的
  screencast 实现（24fps / frame.ack 背压 / 快照兜底 / 可见性暂停）。