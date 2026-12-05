# CreatorHub 服务器 Web 版重构方案（多账号内核：CloakBrowser）

> 2026-12-05 立项。目标：把当前的**本地单用户桌面工作台**改造成**服务器部署的 Web 版本**，
> 浏览器内核统一换成**共享 CloakBrowser 渲染服务**（`cloakserve`，每账号一个 fingerprint seed 派生独立 Chrome）。
>
> 本文是实施前的基线文档：先记录现状、目标、关键决策与改造点，再按阶段落地。
>
> **进度（2026-12-05 收尾）**：阶段 0–4 与阶段 6 **已完成并在 NAS 生产验证**——
> 镜像 `ghcr.io/guicaiyue/creatorhub:latest`（CI run `47490621937`）、容器 `creatorhub`
> healthy、tailnet `https://xrznas.tail1eeff.ts.net:8000/` 登录与 SPA 正常、
> WS 推流 8s 114 帧。验证脚本：`scripts/smoke_cloak.py`（5/5）、
> `scripts/test_cloak_manager.py`（5/5）、认证中间件（7/7）。**阶段 5（保活）待做**。

---

## 0. 一句话结论

CreatorHub 的**业务层（11 平台采集/发布/监控/二创）可以原样保留**，需要重构的是
**浏览器生命周期层**（`app/browser/manager.py` 约 2800 行的本地 `launch_persistent_context` 模型）
和**访问边界层**（`app/local_access.py` 的 loopback-only 假设）。
CloakBrowser 的接入点已经现成（`app/browser/backends.py` 的 backend 抽象 + `runner-captcha`
的 `remote_cdp.py` 实测契约），但**登录态持久化**与**远程登录可视化**是必须新做的两块。

---

## 1. 现状架构（基线）

### 1.1 分层

```
┌─────────────────────────────────────────────────────────────┐
│ app/web/（React 19 + esbuild，index.html 74KB + app.js 1MB） │
├─────────────────────────────────────────────────────────────┤
│ app/api/（35 个路由模块）+ app/services/（16 个领域服务）     │
├─────────────────────────────────────────────────────────────┤
│ app/platforms/（108 个平台实现）                             │
│   ├─ 协议直连通道（hybrid/api 模式，不碰浏览器）              │
│   └─ 浏览器通道 ──┐                                          │
├───────────────────┼─────────────────────────────────────────┤
│ app/browser/（48 个文件，核心 manager.py 约 2800 行）       │
│   ├─ Identity（UA/视口/时区/代理/指纹种子）                  │
│   ├─ backends.py（3 种 backend）                             │
│   └─ launch_persistent_context(user_data_dir=profile_dir)   │
├─────────────────────────────────────────────────────────────┤
│ 本地 Chromium / Patchright / fingerprint-chromium 可执行文件 │
└─────────────────────────────────────────────────────────────┘
```

### 1.2 关键事实（已核对）

| 项 | 现状 | 位置 |
| --- | --- | --- |
| Web 边界 | `LocalAccessMiddleware` 只允许 loopback（127.0.0.1/localhost），无登录/用户/角色 | `app/local_access.py:33-62` |
| 浏览器启动 | `launch_persistent_context(user_data_dir=profile_dir)`，每账号一个本地 profile 目录 | `app/browser/manager.py:1345` |
| 后端类型 | `default`（系统 Chrome channel）/ `local`（Patchright 自带）/ `fingerprint_chromium`（指纹内核可执行文件） | `app/browser/backends.py:21-28` |
| 账号画像 | `DouyinAccount`：`profile_dir`、`storage_state`、`fp_seed`、`proxy`、UA/视口/时区 | `app/models.py:70-151` |
| 登录 | `interactive_login` → `open_headed` 开**本地有头窗口** → 用户扫码 → `capture_context_storage_state` 回写 DB | `app/browser/login_platforms.py:34` |
| 窗口操作 | `windowing.py` 用 Win32 API 做置前/截图（Windows 专属） | `app/windowing.py:14-134` |
| 桌面壳 | Windows WebView2 / macOS WKWebView，PyInstaller 打包 | `desktop/`、`frontend/desktop/` |
| 测试 | **无 tests 目录**，CI 只有打包（windows/macos installer） | `.github/workflows/` |
| 数据 | SQLite（SQLModel），单进程 asyncio，全局状态在 `app/runtime.py` | `app/db.py`、`app/runtime.py` |

### 1.3 为什么现在只能本地跑

1. **loopback 中间件**：非 127.0.0.1 请求直接 403。
2. **本地浏览器进程**：服务器上没有 GUI，`launch_persistent_context` 的有头模式起不来（`--headless=false` 需要 X）。
3. **登录必须看窗口**：扫码流程依赖本地可见窗口 + `windowing.py` 置前。
4. **profile 目录即登录态**：断掉本地 profile 就等于断掉登录态。

---

## 2. 目标架构（服务器 Web 版 + CloakBrowser）

### 2.1 分层

```
┌──────────────────────────────────────────────────────────────┐
│ 浏览器（tailnet）→ tailscale serve → 认证（ch_session）        │
├──────────────────────────────────────────────────────────────┤
│ CreatorHub Web（FastAPI，0.0.0.0:8000，单实例）               │
│   ├─ app/web/ 前端（新增：远程浏览器画面组件）                  │
│   ├─ app/api/ + app/services/（业务层，基本不动）              │
│   └─ app/platforms/（11 平台，基本不动）                       │
├──────────────────────────────────────────────────────────────┤
│ app/browser/（重构：新增 cloak_cdp backend）                   │
│   ├─ CloakCdpClient：预热/连接/回收/健康检查                  │
│   ├─ seed 映射：account_id → 稳定 fingerprint seed            │
│   └─ storage_state 注入/回写（替代 profile 目录）              │
├──────────────────────────────────────────────────────────────┤
│ 共享 CloakBrowser 渲染服务（cloakserve，browser-shared 网络）  │
│   └─ 每 seed 派生一台独立 Chrome（Xvfb + openbox）            │
├──────────────────────────────────────────────────────────────┤
│ SQLite / 媒体目录 / 日志（服务器本地卷）                       │
└──────────────────────────────────────────────────────────────┘
```

### 2.2 CloakBrowser 接入契约（来自 `runner-captcha` 实测，2026-12-03）

| 项 | 契约 |
| --- | --- |
| 健康检查 | `GET http://cloak-browser:3000/` —— **只读进程表，不派生 Chrome**（`/json/version` 不带 fingerprint 会派生 `__default__`，禁止） |
| 预热 | `GET <base>/json/version/?<与正式连接完全相同的 query>` 轮询到 200；Chrome 未就绪时返回 **502** 且 `connect_over_cdp` **不重试** |
| 连接 | `playwright.chromium.connect_over_cdp("http://cloak-browser:3000?fingerprint=<seed>&timezone=...&locale=...&proxy=...")` |
| 关闭 | 只关本会话创建的 page + 断开 Playwright 连接；**绝不** `browser.close()`（会杀掉共享 Chrome） |
| 回收 | `POST /fingerprint/<seed>/close`（可选；`terminated=false` 不算失败） |
| 参数语义 | per-connection 的 `fingerprint/timezone/locale/proxy` **first-launch-wins**：同一 seed 后续换参数不生效，要换就换 seed |
| 网络 | 容器内 DNS 名 `cloak-browser:3000`；`NO_PROXY` 必须含 `cloak-browser`（否则容器级 HTTP(S)_PROXY 会吞内网请求） |

> 本机 arch-desktop 已于 2026-12-05 起了一台 `cloak-browser`（`~/Projects/cloak-browser`，
> `127.0.0.1:3000` + `browser-shared` 网络），冒烟通过；服务器部署照抄同一份 compose。

### 2.3 账号 → seed 映射

```python
# 稳定、确定性、满足 cloakserve 白名单 [A-Za-z0-9_-]{1,128}
seed = f"ch-{platform}-{account_id}-{sha256(fp_seed)[:12]}"
```

约束：
- **一旦分配永不改**（等于现有 `fp_seed` 的"画像固定"原则）。
- 变更时要同时回收旧 Chrome（`POST /fingerprint/<旧seed>/close`），否则旧进程占内存。
- 与 runner-captcha 的 `rc-` 前缀区分（同一台 cloakserve 可能同时服务两个系统）。

---

## 3. 关键设计决策

### 3.1 登录态持久化（最大风险点）

现状：**登录态 = 本地 profile 目录**（cookie/localStorage/IndexedDB 全在磁盘）。
目标：cloakserve 的 Chrome 是**临时进程**（`--idle-timeout=900` 回收），必须改为：

```
连接后：DB storage_state → ctx.add_cookies() + 第一方 localStorage 注入
操作后：capture_context_storage_state() → 回写 DB（DouyinAccount.storage_state）
断开前：必须完成回写（否则下次连接是游客态）
```

**风险**：Playwright `storage_state` 只覆盖 **cookies + localStorage**，不覆盖 IndexedDB / ServiceWorker / Cache。
抖音、小红书等 SPA 可能在 IndexedDB 里存会话。缓解：
- 阶段 2 先按 storage_state 跑通，逐平台验证；
- 对依赖 IndexedDB 的平台，评估"cloakserve 的 user-data-dir 是否可持久化"（看 cloakserve 是否支持 per-seed 目录持久化，或者用 CDP `Storage` 域导出）。

### 3.2 远程登录可视化（必须新做）

服务器上没有窗口，扫码登录必须把浏览器画面推到 web。**方案已定：CDP Screencast**，
GeeFox（`gee-fox/geefox`，NAS 上 `geefox:0.0.4-web-r3` 外挂 cloakbrowser 的同一套形态）
已经验证过完整实现，直接参考/移植：

**后端**（参考 `geefox-actuator/src/geefox_actuator/server/preview.py`）：

- `Page.startScreencast`（`{format:"jpeg", quality:70, maxWidth:1280, maxHeight:1000}`）
  + `Page.screencastFrameAck` 逐帧确认（不 ack 会卡帧）。
- 浏览器切换/页面变化时用 `page.screenshot` 快照兜底（`_snapshot`），screencast 异常自动降级。
- WebSocket `/ws/preview/{session_id}`：二进制帧 = `4B 大端长度 + JSON meta + JPEG`；
  `frame.ack` 文本消息做背压；`mini=true` 降频到 8fps；无订阅者时停掉 screencast。
- **交互走独立 HTTP API**（参考 `POST /sessions/{id}/preview-action`）：
  `click / down / up / move / leave / cancel / back / forward / home` + `gestureId` 手势 +
  文本输入列表；后端用 Playwright 在 page 上执行（**不是** CDP `Input.dispatch` 裸转发）。
- 与现有「login_task + poll」模型兼容：**实际落地是前端自查 `/api/auth/status` 的 `mode`**
  后自连 WS（`task_id` 已在 poll 响应里），没有给 `login_tasks` 加 `stream_url` 字段。

**前端**（参考 `geefox-orchestrator/src/components/debugger/usePreviewStream.ts`）：

- WebSocket 二进制解析 → `createImageBitmap` → `canvas.drawImage`；
- `document.visibilityState` 切后台自动断开、切回重连（1.8s 退避）；
- 帧 meta（`pageVersion`/`url`/`viewport`）驱动"页面已变化"提示。

**为什么不用 noVNC**：cloakbrowser 容器内虽有 Xvfb `:99`，但需要额外 websockify 容器 +
暴露 VNC 端口，且输入映射要自己做；screencast 自包含、和 Playwright API 同源、GeeFox 已实测。

### 3.3 访问认证（服务器化）

现状：loopback 白名单。目标（单用户/单管理员，不做多租户）：

```
server.mode: local | server
server.auth:
  enabled: true
  # 密码或 token，二选一；token 可放环境变量
  password_hash: "<argon2/bcrypt>"
  session_cookie: "ch_session"
server.trusted_proxies: ["127.0.0.1", "172.17.0.1"]
```

改造点：
- `LocalAccessMiddleware` → `AccessControlMiddleware`（server 模式走登录态，local 模式保持原行为）
- 登录页 + 会话 cookie（HttpOnly/Secure/SameSite=Lax）
- 反向代理场景：`X-Forwarded-For`/`X-Forwarded-Proto` 白名单
- 保留 CSRF 保护（现有 `_same_origin` 逻辑可复用）

### 3.4 常驻与保活

- 现状：`max_live_contexts=6` LRU + `browser_session_idle_seconds=1800`。
- 目标：cloakserve 侧 `--idle-timeout=900` 自动回收；应用侧只维护"逻辑会话"，不维护本地进程。
- 保活（`session_keepalive.py`）：改成"定期连一次 seed + 刷新 storage_state"，而不是"本地 context 常驻"。

### 3.5 并发与资源

- **内存按并发算，不按账号总数算**：cloakserve 每个活跃 seed 派生一台**真实 Chrome**，
  实测 300–400MB（runner-captcha 文档）；`--idle-timeout=900` 15 分钟无连接自动回收，
  闲置账号不占内存。6 个账号同时操作 ≈ 2.4GB，全部闲置 ≈ 仅 cloakserve 本身（~50MB）。
- 应用侧 `scan_concurrency=2` + `max_live_contexts` 控制的是"同时活跃的 seed 数"，
  不是本地进程数（本地进程已不存在）。
- SQLite 单写锁：采集/发布并发高时评估 WAL（`PRAGMA journal_mode=WAL`）。

### 3.5.1 部署形态（NAS）

- **复用 NAS 上现有的 `cloak-browser` 容器**（`cloakhq/cloakbrowser:0.7.3`，
  `10.77.20.2:3000`，`browser-shared` 网络 `10.77.20.0/24`），不再起第二份。
- CreatorHub 容器加入同一 `browser-shared` 网络，容器内直接走 `http://cloak-browser:3000`；
  `NO_PROXY` 必须含 `cloak-browser`（否则容器级代理会吞内网请求）。
- 本机 arch-desktop 也已有一份（`~/Projects/cloak-browser`，`127.0.0.1:3000`），
  开发时用本机、部署时用 NAS，配置只差 `engine.cloak_url`。
- 访问走 **tailnet**（`https://xrznas.tail1eeff.ts.net`，tailscale serve），不开公网、
  不碰雷池/WAF；NAS 上 tailscale serve 已有先例（13350/8443/8444/13080）。
- 数据卷：SQLite + `data/`（媒体/日志）放 NAS 本地盘；备份沿用现有 restic 链路。

### 3.6 桌面壳剥离

`desktop/`、`app/windowing.py`、`frontend/desktop/` 是本地客户端专属，服务器版不加载；
但 `app/browser/manager.py` 里对 `windowing` 的调用要按 backend 分支跳过（远程无窗口）。

---

## 4. 改造点清单（按文件）

> **2026-12-05 收尾说明**：下面是**实施前的预估**。实际落地与它的差异只保留在相关行内
> （`— 实际：…`），未做的项不是遗漏，而是换了更小的实现路径：没有 `cloak_session.py`
> （逻辑并进 `manager._launch_cloak`）、没有 `app/services/auth.py`（`SessionAuth` 在
> `local_access.py`）、没有 `app/web/remote-browser.js`（前端落在
> `frontend/app/17-remote-browser.js`，随 `npm run build:ui` 进产物）。

### 4.1 新增

| 文件 | 职责 | 预估 |
| --- | --- | --- |
| `app/browser/cloak.py` | CloakCdpClient：健康检查、预热、连接、回收、seed 映射 | ~300 行 |
| ~~`app/browser/cloak_session.py`~~ | 远程会话封装 — **实际：并进 `manager._launch_cloak` / `_close_remote_browser`** | — |
| `app/api/auth.py` | 登录/登出/会话校验路由 | ~150 行 |
| ~~`app/services/auth.py`~~ | 密码哈希 + 会话签名 — **实际：`SessionAuth` 在 `app/local_access.py`** | — |
| `app/api/browser_stream.py` | Screencast WS（帧转发 + 输入事件） | ~250 行 |
| `frontend/app/17-remote-browser.js` | 前端远控画面组件（canvas + 输入）— **实际：源码在 `frontend/`，产物进 `app/web/app.js`** | ~210 行 |
| `deploy/docker-compose.yml` | 服务器部署 — **实际：只起 `creatorhub`，复用已有 `cloak-browser`，无额外反代容器** | ~60 行 |
| `docs/REFACTOR-server-web.md` | 本文档 | — |

### 4.2 修改

| 文件 | 改什么 | 风险 |
| --- | --- | --- |
| `app/browser/backends.py` | 新增 `CLOAK_CDP_BACKEND = "cloak_cdp"`；`BrowserLaunchPlan` 增加 `cdp_url`/`mode` 字段（或新增 `CdpConnectPlan`） | 中 |
| `app/browser/manager.py` | `_launch_persistent` 分支：`cloak_cdp` → `connect_over_cdp`；`open_headed` 远程模式跳过 `windowing`；`stop` 不 stop 共享 pw；`_close_key_unlocked` 回写 storage_state | **高**（约 2800 行核心） |
| `app/browser/identity.py` | `fp_seed` → cloak seed 映射；`resolve_effective_fingerprint_traits` 对齐 cloakserve 参数 | 低 |
| `app/browser/storage_state.py` | 远程 context 的采集（CDP `Network.getAllCookies` + 第一方 localStorage） | 中 |
| `app/local_access.py` | 拆出 `AccessControlMiddleware`（local / server 双模式） | 中 |
| `app/config.py` | `server.mode`、`server.auth.*`、`engine.cloak_url`、`engine.cloak_seed_prefix` | 低 |
| `app/api/login.py` | **实际未改**：登录任务不需要改，推流按 `task_id` 走 WS | — |
| `app/services/login_flows.py` | **实际未改**：`open_headed` 在 manager 层已对 cloak 走 `context_for`，登录流程无感 | — |
| `app/api/account_browser.py` | **实际未改**：`open-browser` 仍返回原结构，前端按 `account_id` 自连 WS | — |
| `app/runtime.py` | **实际未改**：`BrowserManager._pw` 已是全局单实例，远程模式复用 | — |
| `app/services/lifecycle.py` | 启动时健康检查 cloakserve（fail fast） | 低 |

### 4.3 保留不动（重要）

- `app/platforms/`（108 文件）—— 只要 Playwright API 不变，协议直连与页面操作都不用改。
- `app/api/` 其余业务路由 —— 不改。
- `app/web/` 业务页面 —— 不改（新增远控组件）。
- `models.py` —— 不加字段（`fp_seed`/`storage_state` 已够用）。

---

## 5. 实施计划（分阶段，可独立验收）

### 阶段 0：仓库准备（0.5 天）✅ 2026-12-05

- fork 到自己的 GitHub（`origin` = fork，`upstream` = 3441293738/creatorhub），SSH 克隆。
- 建 `AGENTS.md`（项目说明 + 红线 + 测试命令）。
- 建最小冒烟脚本 `scripts/smoke_cloak.py`：健康检查 → 派生 seed → 打开 about:blank → 回收。
- **验收**：`python scripts/smoke_cloak.py` 通过。

### 阶段 1：Cloak 后端抽象（1–2 天）✅ 2026-12-05

- 新增 `app/browser/cloak.py`（纯客户端，不改 manager）。
- `backends.py` 增加 `cloak_cdp` 类型与 `CdpConnectPlan`。
- `config.py` 增加 `engine.cloak_url` / `cloak_seed_prefix` / `cloak_warmup_timeout`。
- **验收**：单测 + 脚本能通过 `manager` 之外的直连打开页面。

### 阶段 2：登录态闭环（2–3 天）⚠️ 基本完成，IndexedDB 待逐平台验证

- `manager._launch_persistent` 分支：`cloak_cdp` → 预热 → `connect_over_cdp` → 注入 storage_state。
- `_close_key_unlocked`：断开前 `capture_context_storage_state` 回写。
- 登录流程（`interactive_login`）远程分支：无窗口，等待 `storage_state` 出现。
- **验收**：抖音/小红书账号在服务器上完成一次"注入 → 操作 → 回写 → 重连仍是登录态"。

### 阶段 3：服务器模式（1–2 天）✅ 2026-12-05

- `AccessControlMiddleware`（local/server）+ 登录页 + 会话 cookie（PBKDF2 + HMAC）。
- `server.host=0.0.0.0` + **tailscale serve** 反代（`--https=8000 http://127.0.0.1:8000`）。
- **验收**：tailnet 另一台设备用密码登录，所有页面可用。

### 阶段 4：远程登录可视化（3–5 天）✅ 2026-12-05

- `browser_stream.py`：`Page.startScreencast` → WebSocket 帧转发（4B 长度 + JSON meta + JPEG，
  `frame.ack` 背压；`/ws/browser/{account_id}` 与 `/ws/browser/task/{task_id}`）。
- 输入用 **Playwright 在 page 上执行**（`page.mouse` / `page.keyboard`），不是 CDP `Input.dispatch` 裸转发。
- 前端 `frontend/app/17-remote-browser.js`：canvas 渲染 + 输入转发；登录弹窗**自查
  `/api/auth/status` 的 `mode`** 后才挂预览（不是 `login_browser_start` 返回 `stream_url`）。
- **验收**：服务器上完成抖音扫码登录（全程不碰服务器桌面）——已实测（8s 114 帧）。

### 阶段 5：常驻/保活/回收（1–2 天）⬜ 待做（idle-timeout=900 兜底）

- 保活改成"连 seed + 刷新 storage_state"。
- 账号删除/停用时回收 seed（`POST /fingerprint/<seed>/close`）。
- **验收**：9 个账号 24h 运行，内存稳定。

### 阶段 6：部署与文档（1 天）✅ 2026-12-05

- `Dockerfile`（多阶段：Node 22 构建前端 + Python 3.12 运行时，**镜像不含浏览器**）+
  `deploy/docker-compose.yml`（只起 `creatorhub`，复用已有 `cloak-browser` 与 `browser-shared`
  网络，无额外 caddy）+ `deploy/README.md`（部署 / 升级 / 排障）。
- CI `.github/workflows/docker-image.yml`：push main 构建推送 `ghcr.io/guicaiyue/creatorhub:latest`
  （amd64 + arm64，gha 缓存）。
- **验收**：全新服务器从零到可用 < 30 分钟——NAS 实测：拉镜像 → compose up → healthy → 登录 + 推流通过。

**总计：约 10–15 人日**（不含平台逐个验收）。

---

## 6. 风险台账

| # | 风险 | 影响 | 缓解 | 2026-12-05 状态 |
| --- | --- | --- | --- | --- |
| R1 | storage_state 不覆盖 IndexedDB | 抖音等 SPA 重连掉登录态 | 阶段 2 逐平台验证；必要时用 CDP `Storage` 域导出 | ⚠️ **仍存在**：注入/回写链路已通，逐平台验证未做 |
| R2 | `launch_persistent_context` 与 `connect_over_cdp` 语义差异 | manager.py 大量假设（profile 锁、窗口、LRU） | 新增 backend 分支，不混用；保留 local 模式做回退 | ✅ **已解决**：加分支，local 全链路未改 |
| R3 | 登录可视化工作量 | 阶段 4 可能超期 | 先做"只读截图"再迭代"可交互" | ✅ **已解决**：照 geefox 实现，实测 8s 114 帧 |
| R4 | cloakserve 单点 | 挂了全部账号不可用 | 健康检查 + 反代重试；必要时双实例 | ⚠️ **部分**：启动时健康检查是**警告不阻断**（直连通道仍可用），无重试/双实例 |
| R5 | 无测试安全网 | 重构回归风险 | 每个阶段先补冒烟脚本；关键路径加 pytest | ⚠️ **部分**：3 个冒烟脚本（cloak / manager / 认证手工测试），无 pytest |
| R6 | SQLite 并发 | 多任务写锁 | 评估 WAL；必要时迁移 Postgres（大工程，先不做） | ⬜ 未变 |
| R7 | 平台风控（指纹/代理/时区） | 账号被封 | 复用现有 Identity 体系；seed 固定；代理出口验证逻辑保留 | ⬜ 未变（`identity.timezone_id`/`locale`/`proxy` 原样传给 cloak） |

---

## 7. 部署与现有 CloakBrowser 的关系

- **NAS（xrzNas）是部署目标**：`cloak-browser` 容器（`cloakhq/cloakbrowser:0.7.3`，
  `10.77.20.2:3000`，healthy）与 `browser-shared` 网络（`10.77.20.0/24`）已就绪，
  CreatorHub 容器加入同一网络即可，**不重复部署**。
- 本机（arch-desktop）：`~/Projects/cloak-browser`（`127.0.0.1:3000`），开发调试用。
- 同一台 cloakserve 上还跑着 `runner-captcha-prod`（seed 前缀 `rc-`）与 `geefox`
  （`geefox:0.0.4-web-r3`，同样外挂 `cloak-bin` 卷），**seed 前缀必须区分**（本项目用 `ch-`）。
- 访问入口：tailnet（`xrznas.tail1eeff.ts.net`），tailscale serve 暴露 CreatorHub 端口；
  不开公网，不接雷池。
- 参考文档：`~/Projects/cloak-browser/README.md`（compose 与 seed 契约）、
  `~/Projects/runner-captcha/docs/production-deployment.md`（容器网络与 NO_PROXY）、
  `gee-fox/geefox` 的 `preview.py` / `usePreviewStream.ts`（可视化参考实现）。

## 8. 已确认决策（2026-12-05）

| 项 | 决定 |
| --- | --- |
| 部署目标 | **NAS（xrzNas）上的 docker `cloak-browser` 外挂**，CreatorHub 加入 `browser-shared` 网络 |
| 访问范围 | **tailnet**（Tailscale serve），不开公网 |
| 账号规模 | 内存**按并发算**：活跃 seed × 300–400MB；闲置由 `--idle-timeout=900` 回收 |
| 登录可视化 | **CDP Screencast**，参考 GeeFox 的 `PreviewStream` + `usePreviewStream` 实现 |
| 仓库 | **fork** 到自己的 GitHub（`origin`=fork，`upstream`=3441293738/creatorhub） |
