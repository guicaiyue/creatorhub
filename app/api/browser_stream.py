"""远程浏览器画面推流（CDP Screencast）+ 输入转发。

服务器模式下用户看不到服务器桌面：登录扫码 / 手动操作必须把浏览器画面推到
web。本模块提供：

- ``GET /api/browser/{account_id}/state``：当前页面 URL / 视口；
- ``POST /api/browser/{account_id}/navigate``：导航到指定 URL；
- ``POST /api/browser/{account_id}/input``：点击 / 移动 / 输入 / 后退等
  （Playwright 在 page 上执行，不是 CDP 裸转发）；
- ``WS /ws/browser/{account_id}``：账号手动窗口的 JPEG 帧流；
- ``WS /ws/browser/task/{task_id}``：**登录任务**的 JPEG 帧流
  （登录时账号尚未创建，按 task 定位 anon context）。

二进制协议：``4B 大端长度 + JSON meta + JPEG``；文本 ``frame.ack`` 做背压。

参考实现：``gee-fox/geefox`` 的
``geefox-actuator/src/geefox_actuator/server/preview.py``
与 ``geefox-orchestrator/src/components/debugger/usePreviewStream.ts``
（CDP ``Page.startScreencast`` + ``Page.screencastFrameAck`` 逐帧确认，
交互 24fps / 预览 8fps，screencast 异常自动降级 ``page.screenshot``）。
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Any, Callable, Optional

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from app import runtime as app_runtime

router = APIRouter()
log = logging.getLogger("creatorhub.browser_stream")

#: 交互帧率（有订阅者且非 mini）。
_INTERACTIVE_FPS = 24
#: 预览帧率（mini 或无交互）。
_PREVIEW_FPS = 8
#: screencast 无帧时的心跳（秒），超时降级为截图。
_FRAME_TIMEOUT = 0.08
#: 单帧 JPEG 质量与最大尺寸（平衡带宽与可读性）。
_JPEG_QUALITY = 70
_MAX_WIDTH = 1280
_MAX_HEIGHT = 1000


# ── 页面定位 ──────────────────────────────────────────────────────────


def _account_page(account_id: int) -> Any | None:
    """返回该账号当前可推流的 Page（没有打开的浏览器窗口时返回 None）。"""
    lease = app_runtime.open_browsers.get(account_id)
    page = getattr(lease, "page", None) if lease is not None else None
    if page is not None and not page.is_closed():
        return page
    # 兜底：常驻 context 的第一个非空白页（例如登录任务自己开的窗口）。
    browser = app_runtime.browser
    contexts = getattr(browser, "_contexts", {}) if browser is not None else {}
    ctx = contexts.get(account_id)
    if ctx is None:
        return None
    pages = [p for p in (getattr(ctx, "pages", ()) or []) if not p.is_closed()]
    for page in pages:
        if str(getattr(page, "url", "") or "") not in {"", "about:blank"}:
            return page
    return pages[0] if pages else None


def _login_task_page(task_id: str) -> Any | None:
    """登录任务的页面。

    登录时账号尚未创建（``account_id=None``），context 是 ``_anon:<hash>``；
    ``_reuse_or_reject_interactive_login`` 保证同一时刻只有一个交互式登录，
    所以取最近的 anon context 的最后一个 page 即可。
    """
    task = app_runtime.login_tasks.get(task_id)
    if task is None:
        return None
    browser = app_runtime.browser
    contexts = getattr(browser, "_contexts", {}) if browser is not None else {}
    for key, ctx in list(contexts.items()):
        if not (isinstance(key, str) and key.startswith("_anon:")):
            continue
        pages = [p for p in (getattr(ctx, "pages", ()) or []) if not p.is_closed()]
        if pages:
            return pages[-1]
    return None


def _page_meta(page: Any) -> dict[str, Any]:
    try:
        url = str(getattr(page, "url", "") or "")
    except Exception:  # noqa: BLE001 - page 可能已关闭
        url = ""
    return {"url": url}


# ── 帧流 ─────────────────────────────────────────────────────────────


class _Subscriber:
    """单个 WebSocket 订阅者（帧队列 + 背压确认）。"""

    def __init__(self, *, mini: bool = False) -> None:
        self.mini = bool(mini)
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=2)
        self.ack = asyncio.Event()

    def offer(self, packet: bytes | None) -> None:
        if self.queue.full():
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        self.queue.put_nowait(packet)


class PreviewStream:
    """一个推流目标（账号/登录任务）的帧流：screencast 循环 + 订阅者广播。"""

    def __init__(
        self,
        key: Any,
        page_getter: Callable[[], Any | None],
    ) -> None:
        self.key = key
        self._page_getter = page_getter
        self.subscribers: dict[_Subscriber, None] = {}
        self.sequence = 0
        self.task: asyncio.Task | None = None
        self._closed = False

    # ── 订阅 ─────────────────────────────────────────────────────────

    def subscribe(self, *, mini: bool = False) -> _Subscriber:
        subscriber = _Subscriber(mini=mini)
        self.subscribers[subscriber] = None
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(
                self._run(), name=f"preview-{self.key}")
        return subscriber

    def unsubscribe(self, subscriber: _Subscriber) -> None:
        self.subscribers.pop(subscriber, None)
        if not self.subscribers and self.task is not None:
            task, self.task = self.task, None
            task.cancel()

    def close(self) -> None:
        """停止推流（所有订阅者断开后由 hub 调用）。"""
        self._closed = True
        if self.task is not None:
            self.task.cancel()
            self.task = None

    @property
    def active(self) -> bool:
        return bool(self.subscribers) and not self._closed

    # ── 广播 ─────────────────────────────────────────────────────────

    def _publish(self, page: Any, jpeg: bytes, viewport: dict[str, Any]) -> None:
        self.sequence += 1
        meta = json.dumps(
            {
                "sequence": self.sequence,
                "url": str(getattr(page, "url", "") or ""),
                "viewport": viewport,
                "source": "screencast",
            },
            separators=(",", ":"),
        ).encode("utf-8")
        packet = len(meta).to_bytes(4, "big") + meta + jpeg
        for subscriber in list(self.subscribers):
            subscriber.offer(packet)

    def _empty(self) -> None:
        for subscriber in list(self.subscribers):
            subscriber.offer(None)

    # ── 循环 ─────────────────────────────────────────────────────────

    async def _run(self) -> None:
        while not self._closed and self.subscribers:
            page = self._page_getter()
            if page is None:
                self._empty()
                await asyncio.sleep(0.25)
                continue
            try:
                await self._screencast(page)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 降级到截图
                log.debug("screencast 降级为截图 key=%s err=%s",
                          self.key, type(exc).__name__)
                try:
                    await self._snapshot(page)
                except Exception:  # noqa: BLE001
                    pass
                await asyncio.sleep(0.5)

    async def _screencast(self, page: Any) -> None:
        cdp = await page.context.new_cdp_session(page)
        frames: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1)
        acknowledgements: set[asyncio.Task] = set()

        async def ack(frame_id: int) -> None:
            try:
                await cdp.send("Page.screencastFrameAck", {"sessionId": frame_id})
            except Exception:  # noqa: BLE001 - ack 失败说明连接已断
                pass

        def receive(event: dict[str, Any]) -> None:
            task = asyncio.create_task(ack(event["sessionId"]))
            acknowledgements.add(task)
            task.add_done_callback(acknowledgements.discard)
            if frames.full():
                try:
                    frames.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            frames.put_nowait(event)

        cdp.on("Page.screencastFrame", receive)
        try:
            await asyncio.wait_for(
                cdp.send("Page.startScreencast", {
                    "format": "jpeg",
                    "quality": _JPEG_QUALITY,
                    "maxWidth": _MAX_WIDTH,
                    "maxHeight": _MAX_HEIGHT,
                }),
                timeout=2,
            )
            while self.active and not page.is_closed():
                try:
                    event = await asyncio.wait_for(frames.get(), timeout=_FRAME_TIMEOUT)
                except asyncio.TimeoutError:
                    # 无新帧：定期发一张截图兜底（页面静止时也能刷新）。
                    await self._snapshot(page)
                    await asyncio.sleep(1 / _PREVIEW_FPS)
                    continue
                metadata = event.get("metadata") or {}
                viewport = {
                    "width": metadata.get("deviceWidth"),
                    "height": metadata.get("deviceHeight"),
                    "scrollX": metadata.get("scrollOffsetX"),
                    "scrollY": metadata.get("scrollOffsetY"),
                }
                self._publish(page, base64.b64decode(event["data"]), viewport)
                interactive = any(not sub.mini for sub in self.subscribers)
                await asyncio.sleep(1 / (_INTERACTIVE_FPS if interactive else _PREVIEW_FPS))
        finally:
            try:
                cdp.remove_listener("Page.screencastFrame", receive)
            except Exception:  # noqa: BLE001 - 连接已断
                pass
            for task in acknowledgements:
                task.cancel()
            try:
                await asyncio.wait_for(cdp.send("Page.stopScreencast"), timeout=0.5)
            except Exception:  # noqa: BLE001
                pass
            try:
                await asyncio.wait_for(cdp.detach(), timeout=1)
            except Exception:  # noqa: BLE001
                pass

    async def _snapshot(self, page: Any) -> None:
        viewport = await page.evaluate(
            "() => ({width: innerWidth, height: innerHeight, scrollX, scrollY})")
        jpeg = await page.screenshot(type="jpeg", quality=_JPEG_QUALITY, timeout=3000)
        if jpeg:
            self._publish(page, jpeg, viewport or {})


class PreviewHub:
    """推流目标的全局注册表（进程内单例）。"""

    def __init__(self) -> None:
        self._streams: dict[Any, PreviewStream] = {}

    def _get(self, key: Any, getter: Callable[[], Any | None]) -> PreviewStream:
        stream = self._streams.get(key)
        if stream is None:
            stream = PreviewStream(key, getter)
            self._streams[key] = stream
        return stream

    def for_account(self, account_id: int) -> PreviewStream:
        return self._get(("acc", account_id), lambda: _account_page(account_id))

    def for_task(self, task_id: str) -> PreviewStream:
        return self._get(("task", task_id), lambda: _login_task_page(task_id))

    def drop(self, key: Any) -> None:
        stream = self._streams.pop(key, None)
        if stream is not None:
            stream.close()


preview_hub = PreviewHub()


# ── 请求模型 ─────────────────────────────────────────────────────────


class InputAction(BaseModel):
    action: str  # click | move | down | up | type | press | scroll | back | forward | reload
    x: float = 0.0
    y: float = 0.0
    delta_x: float = 0.0
    delta_y: float = 0.0
    text: str = ""
    key: str = ""


class NavigateRequest(BaseModel):
    url: str


# ── 路由 ─────────────────────────────────────────────────────────────


def _require_page(account_id: int) -> Any:
    page = _account_page(account_id)
    if page is None:
        raise HTTPException(409, "该账号没有打开的浏览器窗口（先打开浏览器或开始登录）")
    return page


@router.get("/api/browser/{account_id}/state")
async def browser_state(account_id: int):
    page = _account_page(account_id)
    if page is None:
        return {"open": False}
    return {
        "open": True,
        "url": str(getattr(page, "url", "") or ""),
        "viewport": await page.evaluate(
            "() => ({width: innerWidth, height: innerHeight, scrollX, scrollY})"),
    }


@router.post("/api/browser/{account_id}/navigate")
async def browser_navigate(account_id: int, body: NavigateRequest):
    target = str(body.url or "").strip()
    if not target.startswith(("http://", "https://")):
        raise HTTPException(422, "请输入完整的网页地址")
    page = _require_page(account_id)
    try:
        await page.goto(target, wait_until="commit", timeout=15000)
    except Exception as exc:  # noqa: BLE001 - 页面跳转错误回给前端
        raise HTTPException(422, f"无法打开网页：{str(exc).splitlines()[0]}") from exc
    return {"url": str(getattr(page, "url", "") or "")}


@router.post("/api/browser/{account_id}/input")
async def browser_input(account_id: int, body: InputAction):
    page = _require_page(account_id)
    action = str(body.action or "").strip().lower()
    try:
        if action == "click":
            await page.mouse.click(body.x, body.y)
        elif action == "down":
            await page.mouse.down()
        elif action == "up":
            await page.mouse.up()
        elif action == "move":
            await page.mouse.move(body.x, body.y)
        elif action == "type":
            await page.keyboard.type(body.text)
        elif action == "press":
            await page.keyboard.press(body.key or "Enter")
        elif action == "scroll":
            await page.mouse.wheel(body.delta_x, body.delta_y)
        elif action == "back":
            await page.go_back(wait_until="commit", timeout=10000)
        elif action == "forward":
            await page.go_forward(wait_until="commit", timeout=10000)
        elif action == "reload":
            await page.reload(wait_until="commit", timeout=10000)
        else:
            raise HTTPException(422, f"不支持的操作：{action!r}")
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - 输入失败回给前端
        raise HTTPException(422, f"网页操作失败：{str(exc).splitlines()[0]}") from exc
    return {"ok": True, "url": str(getattr(page, "url", "") or "")}


async def _serve_preview(websocket: WebSocket, stream: PreviewStream, key: Any) -> None:
    """把 PreviewStream 的帧泵到 WebSocket（含背压与清理）。"""
    await websocket.accept()
    subscriber = stream.subscribe(mini=bool(websocket.query_params.get("mini")))
    acknowledged = asyncio.Event()

    async def receive() -> None:
        while True:
            message = await websocket.receive_text()
            if message == "frame.ack":
                acknowledged.set()

    async def send() -> None:
        await websocket.send_json({"type": "ready"})
        while True:
            packet = await subscriber.queue.get()
            if packet is None:
                await websocket.send_json({"type": "empty"})
                continue
            acknowledged.clear()
            await websocket.send_bytes(packet)
            try:
                await asyncio.wait_for(acknowledged.wait(), timeout=6)
            except asyncio.TimeoutError:
                # 前端卡住/不可见：放弃等待，继续推下一帧（队列会丢旧帧）。
                continue

    tasks = [asyncio.create_task(receive()), asyncio.create_task(send())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except WebSocketDisconnect:
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        stream.unsubscribe(subscriber)
        if not stream.subscribers:
            preview_hub.drop(key)
        try:
            await websocket.close()
        except Exception:  # noqa: BLE001 - 已断开
            pass


@router.websocket("/ws/browser/{account_id}")
async def browser_preview_ws(websocket: WebSocket, account_id: int):
    await _serve_preview(websocket, preview_hub.for_account(account_id), ("acc", account_id))


@router.websocket("/ws/browser/task/{task_id}")
async def browser_task_preview_ws(websocket: WebSocket, task_id: str):
    await _serve_preview(websocket, preview_hub.for_task(task_id), ("task", task_id))
