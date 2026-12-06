#!/usr/bin/env python3
"""浏览器后端可用性判定冒烟（不连网、不碰数据库）。

复现 2026-12-05 NAS 上的故障：容器版镜像里没有 Chromium，小红书扫码却带着
显式 ``browser_backend=local`` 进来，Patchright 拖到启动时才抛

    BrowserType.launch_persistent_context: Executable doesn't exist at
    /root/.cache/ms-playwright/chromium-1228/chrome-linux64/chrome

这里锁住三件事：

1. 服务器版（default=cloak_cdp）没有本地 Chromium 时，``backend_status('local')``
   报不可用，``backend_catalog()`` 不能把 local 摆成可选项，并把 cloak 一起列出来；
2. 同一环境里，账号上存的显式 ``local`` 解析成 ``cloak_cdp``（后端兜底），
   桌面版（default=local）保持原语义不受影响；
3. 本地 Chromium 路径真的存在时，local 重新变成可用。

用法：

    .venv/bin/python scripts/check_browser_backends.py
"""
from __future__ import annotations

import sys
import tempfile
import types
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 绕开 app.browser.__init__ 的重依赖链：用空包替换 __init__，让 manager 走
# 包内相对导入（与 scripts/test_cloak_manager.py 同一手法）。
_app_pkg = types.ModuleType("app")
_app_pkg.__path__ = [str(ROOT / "app")]
sys.modules["app"] = _app_pkg
_browser_pkg = types.ModuleType("app.browser")
_browser_pkg.__path__ = [str(ROOT / "app" / "browser")]
sys.modules["app.browser"] = _browser_pkg

from app.browser.identity import Identity  # noqa: E402
from app.browser.manager import BrowserManager  # noqa: E402

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
)
CLOAK_URL = "http://127.0.0.1:3000"

_failures = 0


def check(label: str, ok: bool, detail: str = "") -> None:
    global _failures
    mark = "✓" if ok else "✗"
    print(f"  {mark} {label}" + (f"  {detail}" if detail else ""))
    if not ok:
        _failures += 1


def manager(*, backend: str, cloak_url: str, profiles: Path) -> BrowserManager:
    return BrowserManager(
        UA, profiles_root=str(profiles), browser_backend=backend,
        cloak_url=cloak_url,
    )


def identity(backend: str, profiles: Path) -> Identity:
    return Identity(
        account_id=7,
        profile_dir=str(profiles / "acct-7"),
        identity_mode="native",
        proxy="",
        ua="",
        platform="xhs",
        timezone_id="Asia/Shanghai",
        locale="zh-CN",
        fp_seed="0123456789abcdef",
        browser_backend=backend,
    )


def fake_browser(executable: str) -> SimpleNamespace:
    return SimpleNamespace(chromium=SimpleNamespace(executable_path=executable))


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        profiles = Path(tmp) / "profiles"
        missing = Path(tmp) / "ms-playwright" / "chromium-1228" / "chrome-linux64" / "chrome"

        print("服务器版（default=cloak_cdp，镜像内没有 Chromium）")
        server = manager(backend="cloak_cdp", cloak_url=CLOAK_URL, profiles=profiles)
        server._pw = fake_browser(str(missing))
        status = server.backend_status("local")
        check("backend_status('local') 报不可用", not status["available"], status["detail"])
        check("detail 指向 cloak 而不是让人去 patchright install",
              "cloak" in status["detail"])
        catalog = server.backend_catalog()
        rows = {row["name"]: row for row in catalog["backends"]}
        check("目录里 local 不可用", not rows["local"]["available"])
        check("目录里列出 cloak_cdp 且可用", rows.get("cloak_cdp", {}).get("available") is True)
        check("default 解析到 cloak", server.backend_status("default")["name"] == "cloak_cdp")
        check("显式 local 的账号落到 cloak",
              server.effective_browser_backend(identity("local", profiles)) == "cloak_cdp")
        check("default 的账号落到 cloak",
              server.effective_browser_backend(identity("default", profiles)) == "cloak_cdp")

        print("服务器版 + 本地 Chromium 确实存在（自建镜像装了浏览器）")
        missing.parent.mkdir(parents=True, exist_ok=True)
        missing.write_bytes(b"")
        check("local 重新可用", server.backend_status("local")["available"] is True)
        check("显式 local 的账号按 local 走",
              server.effective_browser_backend(identity("local", profiles)) == "local")
        missing.unlink()

        print("桌面版（default=local，组件缺失时由启动路径按需安装）")
        desktop = manager(backend="local", cloak_url="", profiles=profiles)
        desktop._pw = fake_browser(str(missing))
        check("local 仍报可用（保持原语义）", desktop.backend_status("local")["available"] is True)
        check("目录里 cloak 报未配置",
              any(row["name"] == "cloak_cdp" and not row["available"]
                  for row in desktop.backend_catalog()["backends"]))

    print()
    if _failures:
        print(f"失败 {_failures} 项")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
