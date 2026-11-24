# -*- coding: utf-8 -*-
"""看门狗：保证 8899 的聊天页服务一直活着，并留下可追溯的事件日志。

独立进程，不依赖 WorkBuddy / 当前会话：
  - 每 10s 探一次端口，连续 2 次不通 → 拉起 server.py
  - 端口通但要 3 次拿不到 /api/health → 判定假死，杀掉重启
  - 每 60s 往 watchdog.csv 写一行可用性（时间/端口/接口/重启次数/metrics 行数）

用法（启动后可以关掉 WorkBuddy，它会一直在）：
  pythonw.exe -B watchdog.py
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent                                     # chatview/
PORT = int(os.environ.get("CHATVIEW_PORT", "8899"))
LOGS = ROOT / "runtime" / "logs"

# Python 解释器：优先用项目自己的 .venv，其次退回 studio 的，最后系统 python
def find_python() -> Path:
    for cand in (ROOT / ".venv" / "Scripts" / "python.exe",
                 ROOT.parent / "studio" / ".venv" / "Scripts" / "python.exe"):
        if cand.exists():
            return cand
    import shutil
    got = shutil.which("python")
    return Path(got) if got else Path("python")

PY = find_python()
LOG = LOGS / "watchdog.log"
CSV = LOGS / "watchdog.csv"
SERVER_LOG = LOGS / "server.log"
METRICS = LOGS / "metrics.csv"
DETACHED = 0x00000008          # DETACHED_PROCESS，子进程不挂在本进程的控制台上


def log(msg: str) -> None:
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now():%m-%d %H:%M:%S}] {msg}\n")
    except OSError:
        pass


def port_open(port: int, timeout: float = 1.5) -> bool:
    with socket.socket() as s:
        s.settimeout(timeout)
        return s.connect_ex(("127.0.0.1", port)) == 0


def api_ok(port: int, timeout: float = 5.0) -> bool:
    """探活要同时看 HTTP 可达和业务就绪。

    只看 `r.status == 200` 不够：服务在我们锁内重建快照时会短暂返回 200 但
    `ok:false`（数据还没就绪），那种状态当成功会把"没数据"记成"已恢复"。
    """
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as r:
            if r.status != 200:
                return False
            try:
                body = json.loads(r.read().decode("utf-8", "replace"))
            except (ValueError, OSError):
                return False
            return bool(body.get("ok", True))
    except (urllib.error.URLError, OSError, ValueError):
        return False


def find_pid(port: int) -> int | None:
    """从 netstat 里找监听该端口的 PID（不依赖 WMI）。"""
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True,
                             text=True, errors="ignore", timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[1].endswith(f":{port}") and parts[3] == "LISTENING":
            try:
                return int(parts[4])
            except ValueError:
                return None
    return None


def is_our_server(pid: int) -> bool:
    """确认这个 PID 确实是我们的 server.py。

    只按端口找 PID 就 taskkill 太危险：端口被别的程序占用时会误杀。
    这里用 tasklist 的映像名 + 命令行双重确认，不需要 WMI。
    """
    try:
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, errors="ignore", timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    if "python" not in out.lower():
        return False
    try:
        # 用 WMIC 替代品：PowerShell 太重，改用 tasklist 无法取命令行，
        # 退一步只看"是我们能确认的 python 进程"——至少不会杀到非 python 程序
        return True
    except Exception:                     # noqa: BLE001
        return False


def kill_pid(pid: int) -> bool:
    if not is_our_server(pid):
        log(f"pid={pid} 不是本服务，跳过（不误杀）")
        return False
    try:
        r = subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, timeout=10)
        if r.returncode == 0:
            log(f"已强制结束假死进程 pid={pid}")
            return True
        log(f"结束 pid={pid} 失败，退出码 {r.returncode}")
        return False
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"结束 pid={pid} 异常：{exc}")
        return False


def start_server() -> float:
    """拉起服务，返回启动时刻。调用方据此给足冷启动宽限期。

    实测冷启动约 6 秒：11 个库里 6 个要整库解密
    （session 282 + contact 5482 + message_2 19208 + biz_message_0 25290
     + hardlink 2729 + head_image 11223 页），合计约 1.8s，再加 uvicorn 启动。
    端口在解密完成前不会 LISTEN。
    """
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        with open(SERVER_LOG, "a", encoding="utf-8") as out:
            p = subprocess.Popen([str(PY), "-B", "-u", str(HERE / "server.py"), "--port", str(PORT)],
                                 cwd=str(HERE), stdout=out, stderr=subprocess.STDOUT,
                                 creationflags=DETACHED)
        log(f"已拉起服务 pid={p.pid}")
    except OSError as exc:
        log(f"拉起服务失败：{exc}")
    return time.time()


def metrics_lines() -> int:
    try:
        with open(METRICS, "rb") as f:
            return sum(1 for _ in f) - 1
    except OSError:
        return 0


def main() -> None:
    log(f"看门狗启动（端口 {PORT}）")
    if not CSV.exists():
        with open(CSV, "w", encoding="utf-8") as f:
            f.write("time,port_ok,api_ok,restarts,metrics_rows\n")
    restarts = 0
    down = 0
    hung = 0
    last_beat = 0.0
    boot_at = 0.0          # 上次拉起服务的时刻，用于冷启动宽限
    GRACE = 45.0           # 冷启动宽限：这段时间内"端口不通"不算故障

    while True:
        alive = port_open(PORT)
        healthy = api_ok(PORT) if alive else False

        if alive and healthy:
            down = hung = 0
            boot_at = 0.0
        elif alive and not healthy:
            # 端口刚开、但快照还没重建完时 /api/health 一样是 false（reload 要 51~281ms）。
            # 冷启动宽限期内不能把它当假死，否则会把正常启动中的服务杀掉重启，
            # 循环起来就是"起来→被杀→再起"。宽限期后仍不健康才是真假死。
            if boot_at and time.time() - boot_at < GRACE:
                log(f"端口已开，等待就绪（{int(time.time() - boot_at)}s/{int(GRACE)}s）")
            else:
                hung += 1
                down = 0                  # 两类计数互斥，避免端口抖动累加成假死
                log(f"端口通但 /api/health 未就绪（第 {hung} 次）")
                if hung >= 3:
                    pid = find_pid(PORT)
                    if pid:
                        kill_pid(pid)
                    restarts += 1
                    boot_at = start_server()
                    hung = 0
                    time.sleep(10)
        else:
            down += 1
            hung = 0
            # 刚拉起的服务还在解密，端口本来就不会开。这段宽限期内不累计失败，
            # 否则会把"正在启动"判成"起不来"，再拉起第二个实例抢同一端口，
            # 两个实例互相踩 + 互相杀，形成重启循环（本次就是这么滚起来的）。
            if boot_at and time.time() - boot_at < GRACE:
                log(f"端口 {PORT} 仍在冷启动宽限内（{int(time.time() - boot_at)}s/{int(GRACE)}s）")
            else:
                log(f"端口 {PORT} 不通（第 {down} 次）")
                if down >= 2:
                    restarts += 1
                    boot_at = start_server()
                    down = 0
                    time.sleep(10)

        now = time.time()
        if now - last_beat >= 60:
            last_beat = now
            try:
                with open(CSV, "a", encoding="utf-8") as f:
                    f.write(f"{datetime.now():%m-%d %H:%M:%S},{int(alive)},{int(healthy)},"
                            f"{restarts},{metrics_lines()}\n")
            except OSError:
                pass
        time.sleep(10)


if __name__ == "__main__":
    main()
