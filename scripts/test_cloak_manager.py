#!/usr/bin/env python3
"""BrowserManager × CloakBrowser 集成冒烟。

验证 ``browser_backend=cloak_cdp`` 的完整链路（不依赖数据库/HTTP）：

1. ``BrowserManager.start()`` 走 cloak 分支（跳过本地 Chromium 探测）；
2. ``context_for()`` 连接远程 seed 并返回可用 BrowserContext；
3. 页面可用（UA/TZ 来自 cloakserve 的 per-connection 参数）；
4. ``close_context()`` 触发 storage_state 缓存 + 断开连接 + 回收 seed；
5. ``stop()`` 清理干净。

用法：

    .venv/bin/python scripts/test_cloak_manager.py
    .venv/bin/python scripts/test_cloak_manager.py --url http://cloak-browser:3000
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

# 绕开 app.browser.__init__ 的重依赖链（它会把 curl_cffi 等全部平台依赖
# 拉起来）：用空包替换 __init__，让 manager 走正常的包内相对导入。
import types  # noqa: E402

_app_pkg = types.ModuleType("app")
_app_pkg.__path__ = [str(ROOT / "app")]
sys.modules["app"] = _app_pkg
_browser_pkg = types.ModuleType("app.browser")
_browser_pkg.__path__ = [str(ROOT / "app" / "browser")]
sys.modules["app.browser"] = _browser_pkg

from app.browser.identity import Identity  # noqa: E402
from app.browser.manager import BrowserManager  # noqa: E402

DEFAULT_URL = "http://127.0.0.1:3000"
TEST_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
)


def _ok(label: str, detail: str = "") -> None:
    print(f"  ✓ {label}" + (f"  {detail}" if detail else ""))


def _fail(label: str, detail: str = "") -> None:
    print(f"  ✗ {label}" + (f"  {detail}" if detail else ""))


async def main_async(args: argparse.Namespace) -> int:
    profiles_root = Path(args.profiles_root)
    started = time.monotonic()
    manager = BrowserManager(
        TEST_UA,
        profiles_root=str(profiles_root),
        browser_backend="cloak_cdp",
        cloak_url=args.url,
        cloak_seed_prefix=args.seed_prefix,
        cloak_warmup_timeout=args.warmup_timeout,
    )

    print("[1/5] BrowserManager.start()（cloak 分支，跳过本地 Chromium 探测）")
    await manager.start()
    _ok("manager 已启动")

    identity = Identity(
        account_id=args.account_id,
        profile_dir=str(profiles_root / f"acc_{args.account_id}"),
        platform="smoke",
        browser_backend="cloak_cdp",
        fp_seed=args.fp_seed,
        timezone_id="Asia/Shanghai",
        locale="zh-CN",
    )

    print("[2/5] context_for() → 连接远程 seed")
    ctx = await manager.context_for(identity)
    _ok("context 就绪", f"key={identity.key!r}")

    print("[3/5] 页面可用性（UA / TZ 来自 cloakserve 参数）")
    page = await ctx.new_page()
    try:
        await page.goto("about:blank", wait_until="domcontentloaded", timeout=15000)
        ua = await page.evaluate("navigator.userAgent")
        tz = await page.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone")
        if "HeadlessChrome" in ua:
            raise AssertionError(f"UA 泄漏 HeadlessChrome: {ua!r}")
        _ok("页面正常", f"UA={ua[:72]}…  TZ={tz}")
    finally:
        await page.close()

    print("[4/5] close_context() → 断连 + 回收 seed")
    my_seed = manager._cloak_client_obj.seed_for(
        "smoke", args.account_id, args.fp_seed)
    await manager.close_context(identity.key)
    health = await manager._cloak_client().health()
    processes = health.get("processes") or {}
    if my_seed in processes:
        _fail("本次 seed 未回收", json.dumps(processes[my_seed], ensure_ascii=False)[:200])
        return 3
    _ok("本次 seed 已回收", f"seed={my_seed}  active={health.get('active')}")

    print("[5/5] stop() 清理")
    await manager.stop()
    _ok("manager 已停止")

    print(f"\n全部通过（{time.monotonic() - started:.2f}s）")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="BrowserManager × CloakBrowser 集成冒烟")
    parser.add_argument("--url", default=DEFAULT_URL, help=f"cloakserve base URL（默认 {DEFAULT_URL}）")
    parser.add_argument("--seed-prefix", default="ch-")
    parser.add_argument("--account-id", type=int, default=990001)
    parser.add_argument("--fp-seed", default="fp-test-990001")
    parser.add_argument("--profiles-root", default="/tmp/creatorhub-cloak-profiles")
    parser.add_argument("--warmup-timeout", type=float, default=60.0)
    args = parser.parse_args()
    try:
        return asyncio.run(main_async(args))
    except Exception as exc:  # noqa: BLE001 - 冒烟脚本要完整失败原因
        _fail("失败", f"{type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
