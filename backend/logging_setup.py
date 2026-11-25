# -*- coding: utf-8 -*-
"""日志：统一格式 + 按大小轮转 + 请求记录。

为什么自己做轮转而不用 logging.handlers：
- 这里只有两三个文件，用 RotatingFileHandler 要接管全局 logging 配置，
  会跟 uvicorn 自己的 logger 打架
- 想同时打到控制台（前台调试看得到）和文件（后台查得到）

设计取向：
- **单条自包含**：一行里带时间、级别、来源、正文，grep 一个关键词就能定位
- **轮转保守**：单文件 5MB × 3 份，最多占 15MB，不会失控
- **请求日志只记慢的和出错的**：正常请求不记，否则 3 秒轮询会把日志刷爆
"""
from __future__ import annotations

import threading
import time
from datetime import datetime
from pathlib import Path

_MAX_BYTES = 5 * 1024 * 1024      # 单文件 5MB
_KEEP = 3                          # 保留 3 份
_LOCK = threading.Lock()


def _rotate(path: Path) -> None:
    """path.2 → path.3，path.1 → path.2，path → path.1，超出的删掉。"""
    try:
        oldest = path.with_suffix(path.suffix + f".{_KEEP}")
        if oldest.exists():
            oldest.unlink()
        for i in range(_KEEP - 1, 0, -1):
            src = path.with_suffix(path.suffix + f".{i}")
            if src.exists():
                src.replace(path.with_suffix(path.suffix + f".{i + 1}"))
        if path.exists():
            path.replace(path.with_suffix(path.suffix + ".1"))
    except OSError:
        pass


class Logger:
    """同时写文件和控制台。写失败绝不影响业务。"""

    def __init__(self, path: Path, echo: bool = True):
        self.path = Path(path)
        self.echo = echo
        self._ready = False

    def _ensure(self) -> None:
        if self._ready:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._ready = True
        except OSError:
            pass

    def __call__(self, msg: str, level: str = "INFO") -> None:
        stamp = datetime.now().strftime("%m-%d %H:%M:%S")
        line = f"[{stamp}] [{level}] {msg}"
        if self.echo:
            try:
                print(line, flush=True)
            except Exception:      # noqa: BLE001  控制台编码问题不能拖死服务
                pass
        with _LOCK:
            try:
                self._ensure()
                if self.path.exists() and self.path.stat().st_size > _MAX_BYTES:
                    _rotate(self.path)
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass

    def warn(self, msg: str) -> None:
        self(msg, "WARN")

    def error(self, msg: str) -> None:
        self(msg, "ERROR")


class RequestLogger:
    """ASGI 中间件：只记「慢请求」和「非 2xx」。

    为什么不记全部：前端 3 秒轮询 /api/sessions 和 /api/messages，
    全记的话一天就几十万行，真正有用的信息会被淹掉。
    """

    def __init__(self, app, log: Logger, slow_ms: int = 800):
        self.app = app
        self.log = log
        self.slow_ms = slow_ms

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        # 轮询/状态接口完全不记；媒体接口正常时不记，但出错了要记
        # （图片 404 是排查"图片点不开"的关键线索，不能一并静音）
        quiet = path in ("/api/status", "/api/health")
        media = path.startswith("/api/media/")

        t0 = time.time()
        status = {"code": 0}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:
            ms = int((time.time() - t0) * 1000)
            self.log.error(f"{scope.get('method')} {path} → {type(exc).__name__}: {exc} ({ms}ms)")
            raise
        finally:
            ms = int((time.time() - t0) * 1000)
            code = status["code"]
            if not quiet:
                if code >= 500:
                    self.log.error(f"{scope.get('method')} {path} → {code} ({ms}ms)")
                elif code >= 400:
                    q = scope.get("query_string", b"").decode("latin-1")
                    tail = f"?{q}" if (media and q) else ""
                    self.log.warn(f"{scope.get('method')} {path}{tail} → {code} ({ms}ms)")
                elif ms >= self.slow_ms:
                    self.log(f"{scope.get('method')} {path} → {code} ({ms}ms) 慢")
