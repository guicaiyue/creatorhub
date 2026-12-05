# 服务器部署（NAS / Docker）

> 目标：在 NAS（xrzNas）上用 Docker 跑 CreatorHub 服务器 Web 版，浏览器内核复用
> 现有的 **CloakBrowser 共享渲染服务**（`cloak-browser` 容器）。

## 前置条件

| 依赖 | 检查命令 | 说明 |
| --- | --- | --- |
| docker + compose 插件 | `docker compose version` | NAS 上已有 |
| 网络 `browser-shared` | `docker network inspect browser-shared --format '{{range .IPAM.Config}}{{.Subnet}}{{end}}'` | 应输出 `10.77.20.0/24` |
| `cloak-browser` 容器 | `docker ps --filter name=cloak-browser` | 应 `Up (healthy)`，端口 `3000` |
| tailscale serve | `tailscale serve status` | 用于 tailnet 访问（可选） |

## 部署步骤

### 1. 准备环境变量

```bash
cd ~/Projects/creatorhub
cp deploy/.env.example deploy/.env.local
# 编辑 deploy/.env.local：
#   CREATORHUB_AUTH_PASSWORD=你的密码          # 或
#   CREATORHUB_AUTH_PASSWORD_HASH=$(python scripts/hash_password.py --password '你的密码' | head -1)
```

### 2. 拉取镜像并启动

```bash
docker compose -f deploy/docker-compose.yml --env-file deploy/.env.local up -d
```

### 3. 验证

```bash
# 容器健康
docker ps --filter name=creatorhub
docker logs -f creatorhub

# 健康检查（公开，不需要认证）
curl -s http://127.0.0.1:8000/health

# 登录页（未认证时返回登录 HTML）
curl -s http://127.0.0.1:8000/ | head -20

# 登录（拿 cookie）
curl -s -c /tmp/ch.cookie -X POST http://127.0.0.1:8000/api/auth/login \
  -H 'Content-Type: application/json' -d '{"password":"你的密码"}'
curl -s -b /tmp/ch.cookie http://127.0.0.1:8000/api/auth/status
```

### 4. tailnet 访问（可选）

```bash
# NAS 上（root）
tailscale serve --bg 8000
# 或指定端口：tailscale serve --bg --https=8443 http://127.0.0.1:8000
```

访问 `https://xrznas.tail1eeff.ts.net/`（或对应端口）。

## 架构说明

```
浏览器（tailnet）→ tailscale serve → 127.0.0.1:8000（creatorhub 容器）
                                      └─ browser-shared 网络 → cloak-browser:3000
```

- **CreatorHub 容器不含浏览器**：所有平台操作通过 `connect_over_cdp` 连
  `cloak-browser:3000`，按账号 seed 派生独立 Chrome（内存记在 cloak-browser 容器头上）。
- **数据卷** `creatorhub-data`：SQLite（`data/creatorhub.db`）、媒体、日志、会话密钥。
  备份只需备份这个卷。
- **认证**：`server.mode=server` 时所有页面/接口都要登录（`ch_session` cookie，
  HMAC 签名，默认 7 天）；`local` 模式保持桌面版行为（仅回环）。

## 升级

```bash
docker compose -f deploy/docker-compose.yml --env-file deploy/.env.local pull
docker compose -f deploy/docker-compose.yml --env-file deploy/.env.local up -d
```

CI 会在 push 到 `main` 时自动构建推送 `ghcr.io/guicaiyue/creatorhub:latest` 与
`sha-<commit>` 标签（`.github/workflows/docker-image.yml`）。

## 排障

| 现象 | 检查 |
| --- | --- |
| 容器起来但 502 | `docker logs creatorhub`；确认 `browser-shared` 网络存在 |
| 登录后仍 401 | 检查 `CREATORHUB_SESSION_SECRET` 是否在重启后变化（应留空，自动持久化到卷） |
| 远程画面黑屏 | 浏览器 DevTools → Network → WS，看 `/ws/browser/task/<id>` 是否收到 `{"type":"ready"}` 与二进制帧；再用 `docker exec creatorhub curl -s http://cloak-browser:3000/` 确认进程表里有该 seed（`curl` 本身不能测 WebSocket） |
| cloak 不可达 | `docker exec creatorhub curl -s http://cloak-browser:3000/` |
| 代理吞内网 | 确认容器 `NO_PROXY` 含 `cloak-browser`（compose 已配） |
