"""CloakBrowser 共享渲染服务的远程 CDP 客户端。

服务器 Web 版的核心接入层：把「本地启动 Chromium」换成「连接 cloakserve 的
per-seed 远程 Chrome」。每个账号一个稳定 seed，cloakserve 按 seed 派生独立
Chrome 进程（时区/语言/代理/指纹各自独立），Playwright 通过
``connect_over_cdp`` 接管。

时序契约（来自 runner-captcha 的实测，2026-12-03）：

1. **健康检查只用根路径** ``GET /``：只读进程表，**不派生** Chrome。
   ``/json/version`` 不带 fingerprint 会走 ``get_or_launch(seed=None)`` 派生
   ``__default__``，first-launch-wins 会污染后续所有 seed 的 proxy/timezone。
2. **预热**：Chrome 未就绪时 ``/json/version/`` 返回 **502**，而
   ``connect_over_cdp`` **不重试**（直接抛 "does not look like a DevTools
   server"）。所以先轮询 ``/json/version/?<与正式连接完全相同的 query>`` 到 200。
   预热 URL 的 query 必须与正式连接**一字不差**，只换路径（用 urlsplit 结构化
   替换，不要字符串拼接）。
3. **关闭**：只关本会话创建的 page + 断开 Playwright 连接；**绝不**
   ``browser.close()`` —— 那是共享 Chrome，会杀掉其他租户的会话。
4. **回收**：``POST /fingerprint/<seed>/close`` 终止指定 seed 的 Chrome。
   ``terminated=false`` 不是失败（可能已 idle 清理中）。

网络约束：容器内 ``HTTP(S)_PROXY`` 会吞内网请求，HTTP 客户端必须
``trust_env=False``（直连 cloak-browser）。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import urllib.parse
from dataclasses import dataclass
from typing import Any, Optional

import httpx

_LOGGER = logging.getLogger("creatorhub.cloak")

#: 默认 seed 前缀。同一台 cloakserve 上必须与 runner-captcha（rc-）区分。
DEFAULT_SEED_PREFIX = "ch-"

#: 预热轮询间隔（秒）。
_WARMUP_POLL_SECONDS = 0.25

#: cloakserve 在 Chrome 启动中返回的「正常」状态码。
_HTTP_RELAUNCHING = 502


class CloakCdpError(RuntimeError):
    """CloakBrowser 接入层错误基类。"""


class CloakCdpUnavailable(CloakCdpError):
    """cloakserve 不可达（未部署 / 网络不通 / 容器挂了）。"""


class CloakCdpTimeout(CloakCdpError):
    """seed 的 Chrome 在预热超时内没有就绪。"""


def _direct_http_client(timeout: float) -> httpx.AsyncClient:
    """直连 HTTP 客户端：**不走**容器代理（否则内网 cloak 调用会被代理吞掉）。"""
    return httpx.AsyncClient(
        timeout=timeout,
        trust_env=False,
        follow_redirects=False,
    )


@dataclass(frozen=True)
class CloakCdpEndpoint:
    """一次远程连接的完整端点描述（base + per-connection 参数）。"""

    base_url: str
    seed: str
    timezone: str = ""
    locale: str = ""
    proxy: str = ""

    def __post_init__(self) -> None:
        base = str(self.base_url or "").strip().rstrip("/")
        if not base:
            raise CloakCdpError("cloak base_url 不能为空")
        if not base.startswith(("http://", "https://")):
            raise CloakCdpError(f"cloak base_url 必须是 http(s) 绝对地址: {base!r}")
        object.__setattr__(self, "base_url", base)
        seed = str(self.seed or "").strip()
        if not seed:
            raise CloakCdpError("cloak seed 不能为空")
        object.__setattr__(self, "seed", seed)

    def query_pairs(self) -> list[tuple[str, str]]:
        """cloakserve 认的 per-connection 参数（顺序固定，便于日志比对）。"""
        pairs: list[tuple[str, str]] = [("fingerprint", self.seed)]
        if self.timezone:
            pairs.append(("timezone", self.timezone))
        if self.locale:
            pairs.append(("locale", self.locale))
        if self.proxy:
            pairs.append(("proxy", self.proxy))
        return pairs

    def connect_url(self) -> str:
        """正式连接的 CDP URL（Playwright ``connect_over_cdp`` 用）。"""
        pairs = self.query_pairs()
        if not pairs:
            return self.base_url
        return f"{self.base_url}?{urllib.parse.urlencode(pairs)}"

    def warmup_url(self) -> str:
        """``/json/version/`` 预热 URL：query 与正式连接完全一致，只换路径。"""
        parts = urllib.parse.urlsplit(self.connect_url())
        path = parts.path.rstrip("/") + "/json/version/"
        return urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, path, parts.query, parts.fragment)
        )

    def close_url(self) -> str:
        """``POST /fingerprint/<seed>/close``（不带 query，按 seed 定位）。"""
        seed = urllib.parse.quote(self.seed, safe="")
        return f"{self.base_url}/fingerprint/{seed}/close"


class CloakCdpClient:
    """cloakserve 的异步客户端：健康检查 / 预热 / 连接 / 回收。

    一个进程一个实例即可（无状态，除了配置）。所有方法都是协程，
    线程安全由调用方（asyncio 事件循环）保证。
    """

    def __init__(
        self,
        base_url: str,
        *,
        seed_prefix: str = DEFAULT_SEED_PREFIX,
        warmup_timeout: float = 60.0,
        http_timeout: float = 5.0,
        reclaim_timeout: float = 15.0,
    ) -> None:
        base = str(base_url or "").strip().rstrip("/")
        if not base:
            raise CloakCdpError("cloak base_url 不能为空")
        self.base_url = base
        self.seed_prefix = str(seed_prefix or DEFAULT_SEED_PREFIX)
        self.warmup_timeout = float(warmup_timeout)
        self.http_timeout = float(http_timeout)
        self.reclaim_timeout = float(reclaim_timeout)

    # ── seed ──────────────────────────────────────────────────────────

    def seed_for(self, platform: str, account_id: int | str, fp_seed: str = "") -> str:
        """账号 → 稳定 seed。

        规则：``ch-{platform}-{account_id}-{sha256(...)[:12]}``。
        - 一旦分配**永不改变**（等于现有 fp_seed 的「画像固定」原则）；
        - 只用 ``[A-Za-z0-9_-]``，满足 cloakserve 白名单 ``[A-Za-z0-9_-]{1,128}``；
        - 同一账号在不同进程/重启后得到同一 seed，Chrome 复用同一「电脑」。
        """
        pf = str(platform or "").strip().lower().replace("-", "_") or "unknown"
        aid = str(account_id if account_id is not None else "").strip() or "0"
        raw = f"{self.seed_prefix}|{pf}|{aid}|{str(fp_seed or '').strip()}"
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
        seed = f"{self.seed_prefix}{pf}-{aid}-{digest}"
        # cloakserve 白名单兜底（理论上不会触发，规则已限制字符集）。
        return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in seed)[:128]

    def endpoint_for(
        self,
        platform: str,
        account_id: int | str,
        *,
        fp_seed: str = "",
        timezone: str = "",
        locale: str = "",
        proxy: str = "",
    ) -> CloakCdpEndpoint:
        """按账号构造完整端点；调用方一般只传 platform/account_id/画像字段。"""
        return CloakCdpEndpoint(
            base_url=self.base_url,
            seed=self.seed_for(platform, account_id, fp_seed),
            timezone=str(timezone or "").strip(),
            locale=str(locale or "").strip(),
            proxy=str(proxy or "").strip(),
        )

    # ── HTTP 面 ───────────────────────────────────────────────────────

    async def health(self) -> dict[str, Any]:
        """``GET /`` —— 只读进程表，**不派生** Chrome。

        返回 cloakserve 的状态 JSON（``{"status": "ok", "active": n, ...}``）。
        不可达时抛 :class:`CloakCdpUnavailable`。
        """
        url = f"{self.base_url}/"
        try:
            async with _direct_http_client(self.http_timeout) as client:
                resp = await client.get(url)
        except httpx.HTTPError as exc:
            raise CloakCdpUnavailable(
                f"cloakserve 不可达: {self.base_url!r} ({type(exc).__name__}: {exc})"
            ) from exc
        if resp.status_code != 200:
            raise CloakCdpUnavailable(
                f"cloakserve 健康检查返回 HTTP {resp.status_code}: {self.base_url!r}"
            )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise CloakCdpUnavailable(
                f"cloakserve 健康检查返回非 JSON: {resp.text[:200]!r}"
            ) from exc
        if not isinstance(payload, dict):
            raise CloakCdpUnavailable(f"cloakserve 健康检查返回异常: {payload!r}")
        return payload

    async def prewarm(self, endpoint: CloakCdpEndpoint) -> float:
        """轮询 ``/json/version/?<query>`` 直到 200，返回耗时（秒）。

        502 是 Chrome 启动中的**正常**状态（不是故障）；超时抛
        :class:`CloakCdpTimeout`，网络错误抛 :class:`CloakCdpUnavailable`。
        """
        probe = endpoint.warmup_url()
        deadline = asyncio.get_running_loop().time() + self.warmup_timeout
        started = asyncio.get_running_loop().time()
        last_error = "no response"
        async with _direct_http_client(self.http_timeout) as client:
            while True:
                try:
                    resp = await client.get(probe)
                    if resp.status_code == 200:
                        return asyncio.get_running_loop().time() - started
                    last_error = f"HTTP {resp.status_code}"
                except httpx.HTTPError as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                if asyncio.get_running_loop().time() >= deadline:
                    raise CloakCdpTimeout(
                        f"seed {endpoint.seed!r} 的 Chrome 在 {self.warmup_timeout}s 内未就绪"
                        f"（{last_error}）；检查 cloak-browser 容器与 per-seed 启动参数"
                    )
                await asyncio.sleep(_WARMUP_POLL_SECONDS)

    async def reclaim(self, seed: str) -> bool:
        """``POST /fingerprint/<seed>/close``：只终止该 seed 的 Chrome。

        ``terminated=false`` 不算失败（可能已在 idle 清理中）；网络错误抛
        :class:`CloakCdpUnavailable`。
        """
        if not str(seed or "").strip():
            return False
        endpoint = CloakCdpEndpoint(base_url=self.base_url, seed=seed)
        url = endpoint.close_url()
        try:
            async with _direct_http_client(self.reclaim_timeout) as client:
                resp = await client.post(url)
        except httpx.HTTPError as exc:
            raise CloakCdpUnavailable(
                f"回收 seed {seed!r} 失败: {type(exc).__name__}: {exc}"
            ) from exc
        if resp.status_code != 200:
            raise CloakCdpUnavailable(
                f"回收 seed {seed!r} 返回 HTTP {resp.status_code}: {resp.text[:200]!r}"
            )
        try:
            payload = resp.json()
        except ValueError:
            return False
        terminated = bool(payload.get("terminated"))
        if not terminated:
            _LOGGER.info("cloak seed %s 未终止（可能已 idle 清理中）", seed)
        return terminated

    # ── Playwright 面 ─────────────────────────────────────────────────

    async def connect(self, playwright: Any, endpoint: CloakCdpEndpoint) -> Any:
        """预热后 ``connect_over_cdp``，返回 Playwright ``Browser``。

        调用方**不得** ``browser.close()``；只关闭自己创建的 page 并
        ``await browser.close()`` 也不对——远程连接用 ``browser.close()`` 会
        断掉共享 Chrome。正确释放：``page.close()`` + ``browser.contexts``
        里的 page 关完后让对象被 GC（或显式 ``await browser._connection.close()``
        视 Playwright 版本而定；本项目的 manager 层统一处理）。
        """
        elapsed = await self.prewarm(endpoint)
        _LOGGER.info(
            "cloak seed %s 预热完成（%.2fs），连接 %s",
            endpoint.seed, elapsed, endpoint.connect_url(),
        )
        try:
            return await playwright.chromium.connect_over_cdp(endpoint.connect_url())
        except Exception as exc:  # playwright.Error 在无 playwright 环境也可捕获
            raise CloakCdpUnavailable(
                f"连接 cloak seed {endpoint.seed!r} 失败: {type(exc).__name__}: {exc}"
            ) from exc

    # ── 便捷 ──────────────────────────────────────────────────────────

    async def probe_seed(self, platform: str, account_id: int | str, **kwargs: Any) -> dict[str, Any]:
        """诊断用：health + seed 端点 + 预热结果（不建立 Playwright 连接）。"""
        health = await self.health()
        endpoint = self.endpoint_for(platform, account_id, **kwargs)
        elapsed = await self.prewarm(endpoint)
        return {
            "health": health,
            "seed": endpoint.seed,
            "connect_url": endpoint.connect_url(),
            "warmup_seconds": round(elapsed, 3),
        }


def client_from_config(cfg: Any) -> CloakCdpClient:
    """从全局配置构造客户端（``app.config.EngineConfig`` 的 cloak_* 字段）。

    兼容字段缺失（老配置）：全部走默认值，base_url 为空时抛
    :class:`CloakCdpUnavailable`，由调用方决定是否降级到本地 backend。
    """
    base_url = str(getattr(cfg, "cloak_url", "") or "").strip()
    if not base_url:
        raise CloakCdpUnavailable(
            "未配置 engine.cloak_url（例如 http://cloak-browser:3000）"
        )
    return CloakCdpClient(
        base_url,
        seed_prefix=str(getattr(cfg, "cloak_seed_prefix", DEFAULT_SEED_PREFIX) or DEFAULT_SEED_PREFIX),
        warmup_timeout=float(getattr(cfg, "cloak_warmup_timeout", 60.0) or 60.0),
        http_timeout=float(getattr(cfg, "cloak_http_timeout", 5.0) or 5.0),
        reclaim_timeout=float(getattr(cfg, "cloak_reclaim_timeout", 15.0) or 15.0),
    )
