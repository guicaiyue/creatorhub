# CreatorHub — 项目说明与重构约定

> 本文件是 dsh / AI agent 进入本仓库的第一读物。先读完再动手。

## 这是什么

CreatorHub 是**本地单用户**的多平台内容管理工作台（11 平台：抖音 / 小红书 / 海外小红书 /
快手 / 视频号 / TikTok / 哔哩哔哩 / Instagram / Twitter / Facebook / YouTube）。
Python 3.10+ / FastAPI / SQLModel(SQLite) / uvicorn / React 19 + esbuild / Playwright(Patchright)。

当前分支正在做 **服务器 Web 版重构**（浏览器内核换 CloakBrowser 共享渲染服务），
方案见 [`docs/REFACTOR-server-web.md`](docs/REFACTOR-server-web.md)。

## 目录速查

| 路径 | 作用 |
| --- | --- |
| `app/main.py` | FastAPI 入口（中间件 + 路由装配） |
| `app/local_access.py` | 访问边界（重构中：local/server 双模式） |
| `app/browser/` | 浏览器生命周期（47 文件，核心 `manager.py` 2632 行） |
| `app/browser/backends.py` | 浏览器后端抽象（default/local/fingerprint_chromium，重构中加 `cloak_cdp`） |
| `app/browser/cloak.py` | **新增**：CloakBrowser 远程 CDP 客户端 |
| `app/platforms/` | 11 平台实现（108 文件，重构中基本不动） |
| `app/api/` | 35 个路由模块 |
| `app/services/` | 16 个领域服务 |
| `app/models.py` | SQLModel 表（`DouyinAccount` 承载全部平台账号） |
| `app/web/` | **构建产物**，不要手改（源码在 `frontend/`） |
| `frontend/` | 前端源码（`app/*.js` 业务、`matrix/*.jsx` 矩阵、`html/*.html` 分区） |
| `desktop/` | 桌面壳（Windows WebView2 / macOS WKWebView），服务器版不加载 |
| `docs/` | 设计文档 |

## 常用命令

```bash
# 源码运行（首次自动建 .venv 并装依赖）
./start.sh

# 前端构建（改了 frontend/ 必须跑）
npm ci && npm run build:ui

# 只读健康检查
curl -s http://127.0.0.1:8000/api/health 2>/dev/null || echo "no health route"
```

**注意**：仓库当前**没有 tests 目录**，CI 只有打包（windows/macos installer）。
重构期间每个阶段先补冒烟脚本（`scripts/`），再动核心代码。

## 重构红线（2026-12-05 起）

1. **不碰 `app/platforms/`**：只要 Playwright API 不变，108 个平台文件一行不改。
   改平台层先证明现有 API 不够用，并在本文档记录理由。
2. **`app/web/` 是产物**：所有前端改动落在 `frontend/`，跑 `npm run build:ui` 生成。
3. **`local` 模式必须保持可用**：新增 `cloak_cdp` backend 是**加分支**，不是替换。
   本机开发仍走本地 Chrome/Patchright；服务器部署才切 cloak。
4. **绝不 `browser.close()` 共享 Chrome**（cloakserve 是多租户的）：
   只关本会话 page + 断开 Playwright 连接，回收走 `POST /fingerprint/<seed>/close`。
5. **seed 一旦分配永不改**：`ch-{platform}-{account_id}-{hash}`，等于现有 `fp_seed` 的画像固定原则。
   同一台 cloakserve 上 seed 前缀必须与 runner-captcha（`rc-`）区分。
6. **登录态以 DB `storage_state` 为准**：远程模式没有本地 profile 目录，
   连接后注入、断开前回写，回写失败要留日志。
7. **健康检查只用根路径 `/`**：`/json/version` 不带 fingerprint 会派生 `__default__` Chrome，
   污染 first-launch-wins。

## 部署形态

- **NAS（xrzNas）**：复用现有 `cloak-browser` 容器（`10.77.20.2:3000`，`browser-shared` 网络），
  CreatorHub 容器加入同一网络，`NO_PROXY` 含 `cloak-browser`。
- **访问**：tailnet（Tailscale serve），不开公网。
- **本机（arch-desktop）**：`~/Projects/cloak-browser`（`127.0.0.1:3000`），开发调试用。

## 参考实现

- `~/Projects/cloak-browser/README.md` — cloakserve 的 compose 与 seed 契约。
- `~/Projects/runner-captcha/server/browser_session/remote_cdp.py` — 远程 CDP 的时序契约
  （预热、502、不 close、reclaim）。
- `gee-fox/geefox` 的 `geefox-actuator/src/geefox_actuator/server/preview.py` 与
  `geefox-orchestrator/src/components/debugger/usePreviewStream.ts` — 登录可视化的
  screencast 实现（24fps / frame.ack 背压 / 快照兜底 / 可见性暂停）。
