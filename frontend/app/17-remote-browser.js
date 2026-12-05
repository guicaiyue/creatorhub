// 17-remote-browser.js — 服务器模式远程浏览器画面（CDP Screencast 帧流）
//
// 桌面版浏览器窗口在服务器上不存在；本模块把服务器上的浏览器画面推到
// <canvas>，输入（点击/键盘/滚轮）通过 HTTP API 转发到 Playwright。
//
// 协议（与 app/api/browser_stream.py 对应）：
//   WS 二进制帧 = 4B 大端长度 + JSON meta（sequence/url/viewport/source）+ JPEG
//   文本消息  = {"type": "ready"} / {"type": "empty"}
//   客户端每渲染完一帧回 "frame.ack"（背压）
//
// 用法：
//   attachRemotePreview({ taskId: "xxx" })     // 登录任务
//   attachRemotePreview({ accountId: 3 })      // 账号手动窗口
//   detachRemotePreview()                       // 关闭弹窗/切换账号时清理

const remotePreview = {
  key: null,          // "task:<id>" | "acc:<id>"
  socket: null,
  canvas: null,
  retryTimer: null,
  disposed: false,
  lastMeta: null,
};

function _rpCanvas() {
  return document.getElementById("remote-browser-canvas");
}

function _rpWrap() {
  return document.getElementById("remote-browser");
}

function _rpEndpoint(key) {
  const scheme = location.protocol === "https:" ? "wss:" : "ws:";
  const [kind, id] = String(key).split(":", 2);
  return `${scheme}//${location.host}/ws/browser/${kind === "task" ? "task/" : ""}${encodeURIComponent(id)}`;
}

function _rpInputUrl(key) {
  const [kind, id] = String(key).split(":", 2);
  return kind === "acc" ? `/api/browser/${encodeURIComponent(id)}/input` : "";
}

function _rpSetStatus(text) {
  const el = document.getElementById("remote-browser-status");
  if (el) el.textContent = text || "";
}

function _rpShow(show) {
  const wrap = _rpWrap();
  if (wrap) wrap.hidden = !show;
}

function _rpReset() {
  if (remotePreview.socket) {
    try { remotePreview.socket.close(); } catch (_) { /* 已断开 */ }
  }
  remotePreview.socket = null;
  remotePreview.key = null;
  remotePreview.lastMeta = null;
  remotePreview.disposed = true;
  if (remotePreview.retryTimer) {
    clearTimeout(remotePreview.retryTimer);
    remotePreview.retryTimer = null;
  }
  _rpShow(false);
}

function detachRemotePreview() {
  _rpReset();
}

function attachRemotePreview({ taskId = "", accountId = null } = {}) {
  const key = taskId ? `task:${taskId}` : (accountId != null ? `acc:${accountId}` : "");
  if (!key) return;
  if (remotePreview.key === key && remotePreview.socket &&
      remotePreview.socket.readyState === WebSocket.OPEN) {
    _rpShow(true);
    return;
  }
  _rpReset();
  remotePreview.key = key;
  remotePreview.disposed = false;
  const canvas = _rpCanvas();
  if (!canvas) return;
  remotePreview.canvas = canvas;
  _rpShow(true);
  _rpSetStatus("正在连接远程浏览器…");
  _rpConnect();
}

function _rpConnect() {
  const key = remotePreview.key;
  if (!key || remotePreview.disposed) return;
  const socket = new WebSocket(_rpEndpoint(key));
  socket.binaryType = "arraybuffer";
  remotePreview.socket = socket;

  socket.onmessage = async (event) => {
    if (socket !== remotePreview.socket) return;
    if (typeof event.data === "string") {
      let message = null;
      try { message = JSON.parse(event.data); } catch (_) { return; }
      if (message.type === "ready") _rpSetStatus("");
      else if (message.type === "empty") _rpSetStatus("等待浏览器窗口…");
      return;
    }
    try {
      const data = event.data;
      const length = new DataView(data).getUint32(0, false);
      const meta = JSON.parse(new TextDecoder().decode(new Uint8Array(data, 4, length)));
      const bitmap = await createImageBitmap(new Blob([data.slice(4 + length)], { type: "image/jpeg" }));
      try {
        const canvas = remotePreview.canvas;
        if (socket !== remotePreview.socket || !canvas) return;
        if (canvas.width !== bitmap.width) canvas.width = bitmap.width;
        if (canvas.height !== bitmap.height) canvas.height = bitmap.height;
        const ctx = canvas.getContext("2d", { alpha: false });
        if (ctx) ctx.drawImage(bitmap, 0, 0);
        remotePreview.lastMeta = meta;
        const urlEl = document.getElementById("remote-browser-url");
        if (urlEl && meta.url) urlEl.textContent = meta.url;
      } finally {
        bitmap.close();
      }
    } catch (_) {
      socket.close();
    } finally {
      if (socket === remotePreview.socket && socket.readyState === WebSocket.OPEN) {
        socket.send("frame.ack");
      }
    }
  };

  socket.onclose = () => {
    if (socket !== remotePreview.socket || remotePreview.disposed) return;
    _rpSetStatus("连接中断，正在重连…");
    remotePreview.retryTimer = setTimeout(_rpConnect, 1800);
  };
}

// ── 输入转发 ───────────────────────────────────────────────────────

async function _rpPostInput(payload) {
  const key = remotePreview.key;
  if (!key || !key.startsWith("acc:")) return;
  const url = _rpInputUrl(key);
  if (!url) return;
  try {
    const response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      toast(data.detail || "远程操作失败", "err");
    }
  } catch (error) {
    toast("远程操作失败: " + error.message, "err");
  }
}

function _rpPoint(canvas, event) {
  const meta = remotePreview.lastMeta;
  const viewport = meta && meta.viewport ? meta.viewport : null;
  const rect = canvas.getBoundingClientRect();
  const scaleX = viewport && viewport.width ? viewport.width / rect.width : 1;
  const scaleY = viewport && viewport.height ? viewport.height / rect.height : 1;
  return {
    x: Math.round((event.clientX - rect.left) * scaleX),
    y: Math.round((event.clientY - rect.top) * scaleY),
  };
}

function _rpInstallInputHandlers() {
  const canvas = _rpCanvas();
  if (!canvas || canvas.dataset.bound === "1") return;
  canvas.dataset.bound = "1";
  canvas.tabIndex = 0;
  canvas.addEventListener("click", (event) => {
    const { x, y } = _rpPoint(canvas, event);
    _rpPostInput({ action: "click", x, y });
    canvas.focus();
  });
  canvas.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === "Backspace" || event.key === "Escape") {
      event.preventDefault();
      _rpPostInput({ action: "press", key: event.key });
      return;
    }
    if (event.key.length === 1 && !event.ctrlKey && !event.metaKey) {
      event.preventDefault();
      _rpPostInput({ action: "type", text: event.key });
    }
  });
  canvas.addEventListener("wheel", (event) => {
    event.preventDefault();
    _rpPostInput({ action: "scroll", delta_x: event.deltaX, delta_y: event.deltaY });
  }, { passive: false });
}

function remoteBrowserBack() {
  _rpPostInput({ action: "back" });
}

function remoteBrowserReload() {
  _rpPostInput({ action: "reload" });
}

document.addEventListener("DOMContentLoaded", _rpInstallInputHandlers);
