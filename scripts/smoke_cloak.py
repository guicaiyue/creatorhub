#!/usr/bin/env python3
"""CloakBrowser 远程 CDP 冒烟测试。

验证 5 件事（与 ``app/browser/cloak.py`` 的契约一一对应）：

1. ``GET /`` 健康检查（只读进程表，不派生 Chrome）；
2. 账号 → 稳定 seed 映射（同一账号两次得到同一 seed）；
3. ``GET /json/version/?<query>`` 预热（502 是 Chrome 启动中，不是故障）；
4. ``connect_over_cdp`` 派生 Chrome 并打开页面；
5. 关闭 page + 断开连接（**不** ``browser.close()``）+ 回收 seed。

用法：

    # 本机（arch-desktop）
    .venv/bin/python scripts/smoke_cloak.py

    # NAS（容器内或宿主机）
    .venv/bin/python scripts/smoke_cloak.py --url http://cloak-browser:3000

    # 只做 HTTP 检查，不连 Playwright
    .venv/bin/python scripts/smoke_cloak.py --http-only
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 直接从文件加载 cloak.py：绕开 app.browser.__init__ 的重依赖链
# （它会把 curl_cffi 等全部平台依赖拉起来，冒烟脚本只需要 httpx）。
import importlib.util  # noqa: E402

_cloak_spec = importlib.util.spec_from_file_location(
    "creatorhub_cloak", ROOT / "app" / "browser" / "cloak.py"
)
if _cloak_spec is None or _cloak_spec.loader is None:
    raise SystemExit(f"找不到 app/browser/cloak.py: {ROOT}")
_cloak = importlib.util.module_from_spec(_cloak_spec)
sys.modules["creatorhub_cloak"] = _cloak
_cloak_spec.loader.exec_module(_cloak)

CloakCdpClient = _cloak.CloakCdpClient
CloakCdpError = _cloak.CloakCdpError
CloakCdpUnavailable = _cloak.CloakCdpUnavailable

DEFAULT_URL = "http://127.0.0.1:3000"
SMOKE_PLATFORM = "smoke"
SMOKE_ACCOUNT = "0001"


def _ok(label: str, detail: str = "") -> None:
    print(f"  ✓ {label}" + (f"  {detail}" if detail else ""))


def _fail(label: str, detail: str = "") -> None:
    print(f"  ✗ {label}" + (f"  {detail}" if detail else ""))


async def _run_http(client: CloakCdpClient) -> dict:
    print("[1/3] 健康检查（GET /，只读进程表）")
    health = await client.health()
    _ok("cloakserve 可达", json.dumps(health, ensure_ascii=False)[:120])

    print("[2/3] seed 映射（同账号两次必须一致）")
    seed_a = client.seed_for(SMOKE_PLATFORM, SMOKE_ACCOUNT, "fp-seed-demo")
    seed_b = client.seed_for(SMOKE_PLATFORM, SMOKE_ACCOUNT, "fp-seed-demo")
    seed_c = client.seed_for(SMOKE_PLATFORM, "0002", "fp-seed-demo")
    if seed_a != seed_b:
        raise AssertionError(f"seed 不稳定: {seed_a!r} != {seed_b!r}")
    if seed_a == seed_c:
        raise AssertionError("不同账号命中了同一 seed")
    _ok("seed 稳定且账号隔离", seed_a)

    print("[3/3] 预热（GET /json/version/?<query>）")
    endpoint = client.endpoint_for(
        SMOKE_PLATFORM, SMOKE_ACCOUNT,
        fp_seed="fp-seed-demo", timezone="Asia/Shanghai", locale="zh-CN",
    )
    elapsed = await client.prewarm(endpoint)
    _ok("预热完成", f"{elapsed:.2f}s  {endpoint.connect_url()}")
    return {"health": health, "seed": endpoint.seed}


async def _run_playwright(client: CloakCdpClient, *, close_browser: bool) -> None:
    from patchright.async_api import async_playwright

    endpoint = client.endpoint_for(
        SMOKE_PLATFORM, SMOKE_ACCOUNT,
        fp_seed="fp-seed-demo", timezone="Asia/Shanghai", locale="zh-CN",
    )
    print("[4/3] Playwright connect_over_cdp")
    async with async_playwright() as pw:
        browser = await client.connect(pw, endpoint)
        _ok("已连接", f"version={browser.version}")

        ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
        page = await ctx.new_page()
        try:
            await page.goto("about:blank", wait_until="domcontentloaded", timeout=15000)
            ua = await page.evaluate("navigator.userAgent")
            tz = await page.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone")
            _ok("页面可用", f"UA={ua[:80]}…  TZ={tz}")
        finally:
            await page.close()

        # 关键契约：远程连接**不** browser.close()（会杀共享 Chrome）。
        # 这里只断开驱动连接（close_browser=True 时保留给「真回收」路径）。
        if close_browser:
            print("  ! 跳过 browser.close()（远程共享 Chrome，不关闭）")

    print("[5/3] 回收 seed（POST /fingerprint/<seed>/close）")
    terminated = await client.reclaim(endpoint.seed)
    _ok("回收完成", f"terminated={terminated}")


async def main_async(args: argparse.Namespace) -> int:
    client = CloakCdpClient(
        args.url,
        seed_prefix=args.seed_prefix,
        warmup_timeout=args.warmup_timeout,
    )
    started = time.monotonic()
    try:
        await _run_http(client)
        if not args.http_only:
            await _run_playwright(client, close_browser=not args.keep_browser)
    except CloakCdpUnavailable as exc:
        _fail("cloakserve 不可达", str(exc))
        return 2
    except CloakCdpError as exc:
        _fail("cloak 契约失败", str(exc))
        return 3
    except Exception as exc:  # noqa: BLE001 - 冒烟脚本要给出完整失败原因
        _fail("意外错误", f"{type(exc).__name__}: {exc}")
        return 4
    print(f"\n全部通过（{time.monotonic() - started:.2f}s）")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="CloakBrowser 远程 CDP 冒烟测试")
    parser.add_argument("--url", default=DEFAULT_URL, help=f"cloakserve base URL（默认 {DEFAULT_URL}）")
    parser.add_argument("--seed-prefix", default="ch-", help="seed 前缀（默认 ch-）")
    parser.add_argument("--warmup-timeout", type=float, default=60.0, help="预热超时秒数")
    parser.add_argument("--http-only", action="store_true", help="只跑 HTTP 检查，不连 Playwright")
    parser.add_argument("--keep-browser", action="store_true", help="不回收 seed（留给下一次复用）")
    args = parser.parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
