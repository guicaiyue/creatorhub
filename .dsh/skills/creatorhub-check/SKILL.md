---
name: creatorhub-check
description: CreatorHub 的检查轮：新会话核上一环交来的改动，过则交发布、不过退回开发。
---

# CreatorHub：检查

通用流程见 skill `pipeline-check`。**这里只写差异：具体门禁命令与基线。**

## 本项目的值

- 门禁：`pipeline.conf` 的 `gate`；基线是上一次 `gate_base` 的输出，不是记忆里的数字。
  - 现跑 `npm run build:ui && .venv/bin/python -m compileall -q app`，两条都 exit 0 才算过。npm 只打印 run 提示、compileall 无输出是正常的；出现报错或非 0 就退回开发。
  - 前端改动要核 `app/web/` 是否由 `frontend/` 重新生成：`git status` 里源码与产物应成对出现，不允许手改 `app/web/`。
- 本机跑不了的：
  - 多架构镜像构建（amd64 + arm64）与容器内运行：只在 CI / NAS 验；本机 `docker build` 单架构不算过。
  - Windows / macOS 安装包：只在 CI 打 `v*` tag 时验（`windows-installer.yml` / `macos-installer.yml`）。
  - server 模式登录与 tailnet 访问：本机可起 `CREATORHUB_SERVER_MODE=server` 验回环；tailnet 反代与容器内 `/health` 需 NAS 验。
  - `scripts/smoke_cloak.py` / `scripts/test_cloak_manager.py`：要 cloak-browser 在跑；本机可对 `~/Projects/cloak-browser` 跑，跑不了就标未验，不要写成通过。
- 额外检查项（按改动面选）：
  - 动了 `app/browser/`：先确认没有碰 `app/platforms/`（红线），再跑两个 cloak 冒烟；跑不了就明说未验。
  - 改了 `app/platforms/`：默认就是退回——AGENTS.md 要求先证明 API 不够用并记理由，没有这条不走发布。
  - 动了 `app/api/auth.py` / `app/local_access.py` / `deploy/`：同时验 local 与 server 两种模式、未认证访问被挡、登录后 200；发布链路改动还要看 compose 的 `CREATORHUB_IMAGE` 与 `/health`。
  - 动了 `frontend/`：`npm run build:ui` 后 `app/web/` 与源码一致；抽查 1440 与 390 两档没有明显回归。
  - 动了数据模型 / 迁移：确认 `data/` 卷不被提交，回滚方案写在回执里。
- 仓库没有 tests 目录：别等单测；证据是 gate 输出、条件门禁、CI 产物，三者都现跑。
- 结论三档：通过 → 交发布；可修 → 退回开发（写清哪一条、怎么验）；说不清 → 停下来问人。
