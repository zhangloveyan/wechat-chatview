# -*- coding: utf-8 -*-
"""常驻监管进程：只跑一个后台任务，通过信号文件指挥它重启服务。

为什么要这个：
  每次用后台任务跑 start.bat，都会在任务列表里新增一条；改几次代码就堆一串，
  看着很乱。这个进程起来一次就一直在，之后所有「重启」都靠写信号文件通知它，
  不再新增任务。

  另一层原因：直接 Popen(DETACHED) 起的子进程会随父命令的作业对象被回收
  （实测过，DETACHED / BREAKAWAY / Start-Process 都留不住）。而这个进程自己
  是被后台任务托着的，它的子进程因此能活得下来。

信号文件（runtime/control/ 下）：
  restart      存在 → 重启 server
  stop         存在 → 退出本进程（并停掉 server）
  （读完即删，避免重复触发）

用法（用户不需要直接调）：
  python scripts/supervisor.py --port 8899
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
RUNTIME = ROOT / "runtime"
LOGS = RUNTIME / "logs"
CONTROL = RUNTIME / "control"
VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
SUP_PID = RUNTIME / "supervisor.pid"

POLL = 1.0            # 信号轮询间隔（秒）
GRACE = 45.0          # 服务启动宽限：这么久还不通就认定起不来


def now() -> str:
    return datetime.now().strftime("%m-%d %H:%M:%S")


class Sup:
    def __init__(self, port: int):
        self.port = port
        self.proc: subprocess.Popen | None = None
        self._boot_at = 0.0     # 上次拉起服务的时刻，用于冷启动宽限
        self._hung = 0          # 连续 /api/health 失败次数
        self.log_path = LOGS / "supervisor.log"
        LOGS.mkdir(parents=True, exist_ok=True)
        CONTROL.mkdir(parents=True, exist_ok=True)

    # ---------- 日志 ----------
    def log(self, msg: str) -> None:
        line = f"[{now()}] {msg}"
        print(line, flush=True)
        try:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    # ---------- 端口 ----------
    def port_busy(self) -> int | None:
        try:
            out = subprocess.run(["netstat", "-ano", "-p", "TCP"],
                                 capture_output=True, text=True,
                                 errors="ignore").stdout
        except OSError:
            return None
        for line in out.splitlines():
            if f":{self.port}" in line and "LISTENING" in line:
                parts = line.split()
                if parts and parts[-1].isdigit():
                    return int(parts[-1])
        return None

    # ---------- 服务 ----------
    def start_server(self) -> None:
        busy = self.port_busy()
        if busy:
            self.log(f"端口 {self.port} 已被 PID {busy} 占用，跳过启动")
            return
        py = VENV_PY if VENV_PY.exists() else Path(sys.executable)
        out = open(LOGS / "server.log", "a", encoding="utf-8")
        try:
            self.proc = subprocess.Popen(
                [str(py), "-B", "-u", str(BACKEND / "server.py"),
                 "--port", str(self.port)],
                cwd=str(BACKEND), stdout=out, stderr=subprocess.STDOUT)
            # 记下启动时刻：假死检测要靠它做冷启动宽限
            self._boot_at = time.time()
            self._hung = 0
            self.log(f"server 已启动 PID {self.proc.pid}")
        except OSError as exc:
            self.log(f"server 启动失败：{exc}")
            self.proc = None

    def kill_server(self) -> None:
        # 先杀自己起的子进程
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=6)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            except OSError:
                pass
            self.log(f"server 已停止 PID {self.proc.pid}")
        self.proc = None
        # 再兜底：端口上如果还有本项目进程，清掉
        busy = self.port_busy()
        if busy:
            try:
                out = subprocess.run(
                    ["powershell", "-NoProfile", "-Command",
                     f"(Get-CimInstance Win32_Process -Filter 'ProcessId={busy}' "
                     f"-ErrorAction SilentlyContinue).CommandLine"],
                    capture_output=True, text=True, errors="ignore").stdout
            except OSError:
                out = ""
            if "server.py" in out:
                subprocess.run(["taskkill", "/PID", str(busy), "/F"],
                               capture_output=True)
                self.log(f"兜底清掉端口占用 PID {busy}")

    def restart(self) -> None:
        self.log("收到重启信号")
        self.kill_server()
        time.sleep(1.5)
        self.start_server()

    # ---------- 信号 ----------
    def take_signal(self) -> str | None:
        for name in ("restart", "stop"):
            f = CONTROL / name
            if f.exists():
                try:
                    f.unlink()
                except OSError:
                    pass
                return name
        return None

    def watchdog_tick(self) -> None:
        """兜底自愈，两种情况：

        1. 进程没了 → 直接拉起
        2. 进程在、端口也通，但 /api/health 连续失败 → 判定假死，杀掉重启

        第 2 条是从原 backend/watchdog.py 移植过来的。少了它，服务卡在
        "进程活着但处理不了请求"时不会自愈 —— 端口还开着，父进程也看不出异常。

        冷启动宽限必须保留：服务启动后要解密 11 个库（约 6s），这段时间
        端口可能已开但 /api/health 还没就绪。没有宽限会误判假死，
        变成"起来→被杀→再起"的循环（原 watchdog 踩过这个坑）。
        """
        if self.proc is None:
            # 自己没持有子进程时也不能撒手不管：可能是上次拉起失败、
            # 或者端口被别人占了。这里尝试接管 —— 端口上若已有 server.py
            # 在跑就不用动，否则拉起一个。
            if self.port_busy():
                return                  # 有人在跑，等下一轮看健康度
            self.log("未持有服务进程，尝试拉起")
            self.start_server()
            return

        # --- 情况 1：进程退出 ---
        if self.proc.poll() is not None:
            self.log(f"server 进程退出（code={self.proc.returncode}），重新拉起")
            self.proc = None
            time.sleep(1)
            self.start_server()
            return

        # --- 情况 2：进程在但假死 ---
        gone = time.time() - self._boot_at
        if gone < GRACE:
            return                      # 冷启动宽限期内不判假死
        if self._health_ok():
            self._hung = 0
            return
        self._hung += 1
        self.log(f"端口通但 /api/health 未就绪（第 {self._hung} 次）")
        if self._hung >= 3:
            self.log("判定假死，杀掉重启")
            self.kill_server()
            time.sleep(1)
            self.start_server()
            if self.proc is None:
                # 端口被别的进程占着，start_server 跳过了。
                # 不能就这么把 proc 留空 —— 留空后 watchdog_tick 第一行
                # 就 return，会永久失去自愈能力。
                self.log("重启失败（端口仍被占用），下一轮重试")
                self._hung = 0

    def _health_ok(self) -> bool:
        """问 /api/health：能连上、能返回 JSON、ok 字段为真。"""
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}/api/health", timeout=5) as r:
                d = json.loads(r.read())
            return bool(d.get("ok"))
        except (urllib.error.URLError, OSError, json.JSONDecodeError, ValueError):
            return False

    # ---------- 主循环 ----------
    def run(self) -> int:
        SUP_PID.parent.mkdir(parents=True, exist_ok=True)
        SUP_PID.write_text(str(os.getpid()), encoding="utf-8")
        self.log(f"监管进程启动 PID {os.getpid()}  端口 {self.port}")

        # 清掉可能残留的信号文件，避免一启动就误触发
        for name in ("restart", "stop"):
            try:
                (CONTROL / name).unlink()
            except OSError:
                pass

        self.start_server()
        try:
            while True:
                sig = self.take_signal()
                if sig == "stop":
                    self.log("收到停止信号，退出")
                    self.kill_server()
                    break
                if sig == "restart":
                    self.restart()
                self.watchdog_tick()
                time.sleep(POLL)
        except KeyboardInterrupt:
            self.log("被中断，退出")
            self.kill_server()
        finally:
            try:
                SUP_PID.unlink()
            except OSError:
                pass
            self.log("监管进程已退出")
        return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="chatview supervisor")
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("CHATVIEW_PORT", "8899")))
    args = ap.parse_args()
    return Sup(args.port).run()


if __name__ == "__main__":
    raise SystemExit(main())
