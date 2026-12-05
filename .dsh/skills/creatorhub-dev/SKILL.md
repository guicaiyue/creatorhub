---
name: creatorhub-dev
description: CreatorHub 的开发轮：分析 → 开发自测 → 交棒给检查。中台把「CreatorHub：开发」派过来时使用。
---

# CreatorHub：开发

通用流程见 skill `pipeline-dev`（母本在 ~/work/dotfiles/ai/pipeline/pipeline-dev）。**这里只写本项目与母本不一样的地方。**

## 本项目的值

- 门禁：见 `pipeline.conf` 的 `gate`（现跑，不看记忆里的数字）。
- 仓库红线（AGENTS.md，2026-12-05 起）：
  - **不碰 `app/platforms/`**：11 平台 108 个文件，Playwright API 不变就一行不改；要改先证明现有 API 不够用，并在 AGENTS.md 记理由。
  - **`app/web/` 是产物**：只改 `frontend/`，跑 `npm run build:ui` 重新生成；不要手改 `app/web/` 里的 HTML/JS/CSS。
  - **`local` 模式必须保持可用**：`cloak_cdp` 是加分支不是替换；本机开发仍走本地 Chrome / Patchright。
  - **seed 一旦分配永不改**：`ch-{platform}-{account_id}-{hash12}`；同一台 cloakserve 上必须与 runner-captcha 的 `rc-` 前缀区分。
  - **健康检查只用根路径 `/`**：`/json/version` 不带 fingerprint 会派生 `__default__` Chrome，污染 first-launch-wins。
- 条件门禁：`scripts/smoke_cloak.py`、`scripts/test_cloak_manager.py` 依赖 cloak-browser / 本机浏览器，不进每轮 gate；动了浏览器层（`app/browser/`、`app/platforms/`）才按需跑。
- 仓库没有 tests 目录：回归证据用 gate + 条件门禁 + CI 镜像；不要现编一套单测框架。
- 交棒：回执第一行写「CreatorHub 这次改 <什么>，检查见下」；事件由规则发，不要自己发。
