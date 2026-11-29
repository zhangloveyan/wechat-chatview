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
        self._adopted_pid = None  # 已废弃：不再做 PID 比对，保留字段兼容
        self._fail_streak = 0   # 连续重启次数，用于退避
        self._last_restart = 0.0  # 上次重启时刻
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
                                 errors="ignore", timeout=10).stdout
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
            # 端口被人占着也算"本次启动尝试结束"，重置宽限避免下一轮立刻又判不健康
            self._boot_at = time.time()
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
                    capture_output=True, text=True, errors="ignore",
                    timeout=15).stdout
            except (OSError, subprocess.TimeoutExpired):
                out = ""
            if "server.py" in out:
                try:
                    subprocess.run(["taskkill", "/PID", str(busy), "/F"],
                                   capture_output=True, timeout=15)
                    self.log(f"兜底清掉端口占用 PID {busy}")
                except (OSError, subprocess.TimeoutExpired):
                    self.log(f"清理端口占用 PID {busy} 失败（超时或权限）")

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
        """兜底自愈。判据只认"服务能不能用"，不认 PID。

        为什么不做 PID 比对：原设计想检测"监管盯的进程 ≠ 实际监听进程"，
        但实际上 server 启动要 6~8 秒才接管端口，而 Popen 返回的 pid 在
        端口冲突时会立刻退出 —— 期间 port_busy() 拿到的是别的进程，
        比对必然不一致，于是杀掉重启、又撞端口、再杀掉，形成死循环
        （11-27 10:48 实测：30 秒内重启 6 次，日志刷屏）。

        正确做法是只看结果：
        1. /api/health 通 → 服务可用，什么都不用做
        2. 不通 → 重启，但要有退避（连续失败就拉长间隔），避免打转
        """
        now = time.time()

        # 启动宽限期：解密 11 个库约 6~8s，这期间 health 必然不通
        if now - self._boot_at < GRACE:
            return

        # 服务可用就什么都不做（这是唯一的健康判据）
        if self._health_ok():
            self._hung = 0
            self._fail_streak = 0
            return

        # 不可用：累计失败次数，达到阈值才动手，避免一次抖动就重启
        self._hung += 1
        self.log(f"/api/health 不通（第 {self._hung} 次）")
        if self._hung < 3:
            return

        # 连续 3 次不通 → 重启。退避从 5s 起、翻倍到最多 60s：
        # 本地单用户服务，挂了几秒就该恢复，间隔太长反而是故障。
        # 只在"连续崩了很多次"时才拉长，避免真出死循环时打爆日志。
        wait = min(60, 5 * (2 ** max(0, self._fail_streak - 1)))
        if now - self._last_restart < wait:
            return
        self._fail_streak += 1
        self._last_restart = now
        self.log(f"连续 {self._hung} 次不健康，重启（第 {self._fail_streak} 次，下次至少间隔 {wait}s）")
        self.kill_server()
        time.sleep(1)
        self.start_server()
        self._hung = 0

    def _pid_alive(self, pid: int) -> bool:
        """进程还在不在。用 tasklist 而不是 os.kill，避免误判。"""
        try:
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                                 capture_output=True, text=True, errors="ignore",
                                 timeout=10).stdout
            return str(pid) in out and "INFO" not in out
        except (OSError, subprocess.TimeoutExpired):
            return False

    def _kill_pid(self, pid: int) -> None:
        """只杀掉确认是本项目 server.py 的进程，别误伤。"""
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}' "
                 f"-ErrorAction SilentlyContinue).CommandLine"],
                capture_output=True, text=True, errors="ignore", timeout=15).stdout
        except (OSError, subprocess.TimeoutExpired):
            return
        if "server.py" not in out:
            return
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                           capture_output=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def _health_ok(self) -> bool:
        """问 /api/health：能连上、能在 5 秒内返回 JSON，就算活着。

        不看 ok 字段：ok=false 表示「有性能告警」（CPU 峰值、同步延迟、内存涨），
        服务本身是好的。原来把它当成假死，CPU 一过 10% 就杀进程重启，
        正在进行的 AI 总结请求被一起杀掉，前端只能退回本地摘要
        （11-29 20:50 实测：生成到一半，CPU 告警触发重启）。
        重启治不了性能告警，只会制造故障，所以这里只判断进程是否还能响应。

        捕获面要足够宽 —— 这里抛任何未捕获异常都会顺着 watchdog_tick
        冒到主循环，而主循环只拦 KeyboardInterrupt，整个监管线程就死了
        （11-26 18:54 就发生过一次：监管进程还在，但循环早停了）。
        """
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}/api/health", timeout=5) as r:
                d = json.loads(r.read())
            return isinstance(d, dict)
        except Exception:      # noqa: BLE001  监控探活绝不能因为异常把循环打死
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
                try:
                    sig = self.take_signal()
                    if sig == "stop":
                        self.log("收到停止信号，退出")
                        self.kill_server()
                        break
                    if sig == "restart":
                        self.restart()
                    self.watchdog_tick()
                except KeyboardInterrupt:
                    raise
                except Exception as exc:      # noqa: BLE001
                    # 单轮出错不能让监管线程死掉 —— 死了之后服务再崩就没人管，
                    # 而且进程还在、看起来像"监管正常"，更难发现。
                    self.log(f"本轮巡检异常（继续）：{type(exc).__name__}: {exc}")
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
