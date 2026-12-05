---
name: creatorhub-release
description: CreatorHub 的发布轮：合入 main 并推，让 CI 出产物；上线事件由 CI 发。
---

# CreatorHub：发布

通用流程见 skill `pipeline-release`。**这里只写差异。**

## 本项目的值

- 发布通道：
  - **服务形态（本流水线主路径）**：推 main → CI `docker-image.yml` 建并推 `ghcr.io/guicaiyue/creatorhub:latest` 与 `sha-<短 sha>`（多架构 amd64 + arm64）→ 镜像就绪后由 notify job 发 `creatorhub.release` → NAS 换 tag、拉镜像、起容器、`/health` 验收。
  - **桌面形态**：`python desktop/release.py <版本> --check` 校验 CHANGELOG、工作区和远端 tag，再推 `v*` tag；tag 触发 Windows / macOS 安装包与 Release 资产。日常服务发布不 bump 版本、不打 tag。
- 版本：版本号只认 `CHANGELOG.md` 里唯一一个 `## [x.y.z]` 段；`desktop/release.py` 会校验格式、工作区干净、远端没有同名 tag、版本必须更高。只改文档/服务代码、不发桌面版，就不动版本。
- 核产物：
  - 服务：镜像 tag `sha-<本次 sha 前 7 位>` 真存在、`docker manifest inspect` 能拉到；需要时拉下来核 label `org.opencontainers.image.revision` 等于本次 sha（tag 只是名字，label 才是构建来源）。CI 绿勾不算，必须看到 tag。
  - 桌面：`v*` tag 对应的 Windows / macOS 产物或 Release 资产真出现；安装包大小在预算内；Release 不是 draft。
- 上线事件：由 CI 的 notify job 发（`creatorhub.release`，detail 带 sha），发布轮不要自己发；同一版本发两次，NAS 侧按 sha 幂等，不会重复装。
- 回滚：NAS 的 `.env.local` 把 `CREATORHUB_IMAGE` 写回上一个 `sha-*`，再 `docker compose up -d`；数据卷不动。回执写清上一个 tag。
