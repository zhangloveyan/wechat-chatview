# -*- coding: utf-8 -*-
"""项目自监控：只采自己的进程，不碰 WMI。

为什么不用 Get-CimInstance(WMI)：全进程扫描会把 WmiPrvSE 顶到 15~46%，
把要测的对象污染掉。这里全部走 kernel32/psapi 的 ctypes 调用，零第三方依赖：

    进程侧  GetProcessTimes / GetProcessMemoryInfo / GetProcessIoCounters / GetProcessHandleCount
    机器侧  GetSystemTimes（算整机 CPU）
    业务侧  GET /api/status（同步健康度，比进程指标更能说明问题）

两种用法：
    独立采样  python monitor.py --pid 1234 --port 8899
    汇总复盘  python monitor.py --summary
    嵌进服务  Sampler(pid=os.getpid(), port=8899).start()
"""

from __future__ import annotations

import argparse
import csv
import ctypes
import json
import os
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOGS = HERE.parent / "runtime" / "logs"     # 所有运行产物统一放这里
_CSV_MAX = 10 * 1024 * 1024                 # metrics.csv 单文件上限 10MB
_CSV_KEEP = 3                               # 保留 3 份（当前 + .1 + .2）
FIELDS = [
    "ts", "time", "pid", "cpu_pct_core", "cpu_pct_machine", "rss_mb", "private_mb",
    "read_mbs", "write_kbs", "read_ops", "handles", "machine_cpu_pct",
    "oldest_s", "pending", "rebuilds", "sync_error", "msg_lag_s",
]

# 判定阈值（按 2026-11-24 实测基线定的，见 README）
CPU_WARN = 10.0        # 单核百分比，持续超过就要查
RSS_GROW = 1.5         # 私有内存相对首次采样涨 50% 视为可疑泄漏
OLDEST_WARN = 10.0     # 秒
READ_WARN_MBS = 10.0   # MB/s，持续超过说明在整库重解

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
psapi = ctypes.WinDLL("psapi", use_last_error=True)


class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class PME(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


def _ft(ft: FILETIME) -> int:
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime


def _open(pid: int):
    for access in (0x1000 | 0x0400, 0x1000):
        h = k32.OpenProcess(access, False, pid)
        if h:
            return h
    return None


def cores() -> int:
    return os.cpu_count() or 1


def machine_times() -> tuple[int, int, int]:
    """返回 (idle, kernel, user)，单位 100ns。"""
    i, k, u = FILETIME(), FILETIME(), FILETIME()
    k32.GetSystemTimes(ctypes.byref(i), ctypes.byref(k), ctypes.byref(u))
    return _ft(i), _ft(k), _ft(u)


def process_times(pid: int) -> dict | None:
    h = _open(pid)
    if not h:
        return None
    try:
        c, e, kern, user = FILETIME(), FILETIME(), FILETIME(), FILETIME()
        if not k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e),
                                  ctypes.byref(kern), ctypes.byref(user)):
            return None
        cpu = (_ft(kern) + _ft(user)) / 1e7          # 秒
        pm = PME()
        pm.cb = ctypes.sizeof(PME)
        rss = priv = 0
        if psapi.GetProcessMemoryInfo(h, ctypes.byref(pm), pm.cb):
            rss, priv = pm.WorkingSetSize, pm.PrivateUsage
        io = IO_COUNTERS()
        ro = rt = wt = 0
        if k32.GetProcessIoCounters(h, ctypes.byref(io)):
            ro, rt, wt = io.ReadOperationCount, io.ReadTransferCount, io.WriteTransferCount
        handles = wintypes.DWORD()
        k32.GetProcessHandleCount(h, ctypes.byref(handles))
        return {"cpu_s": cpu, "rss": rss, "private": priv,
                "read_ops": ro, "read_b": rt, "write_b": wt,
                "handles": handles.value}
    finally:
        k32.CloseHandle(h)


@dataclass
class Sampler:
    pid: int
    port: int = 8899
    csv_path: Path = field(default_factory=lambda: LOGS / "metrics.csv")
    interval: float = 5.0
    alert_path: Path = field(default_factory=lambda: LOGS / "alerts.log")
    log: object = print
    last: dict = field(default_factory=dict)
    history: deque = field(default_factory=lambda: deque(maxlen=60))
    baseline_priv: float = 0.0
    _prev: dict = field(default_factory=dict)
    _prev_ts: float = 0.0
    _prev_mtimes: tuple = ()
    _stop: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None

    # ---------- 采样 ----------
    def _proc_delta(self) -> dict:
        now = time.time()
        cur = process_times(self.pid)
        if cur is None:
            return {"alive": False}
        dt = now - self._prev_ts if self._prev_ts else 0.0
        d = {"alive": True}
        if self._prev and dt > 0:
            d["cpu_pct_core"] = (cur["cpu_s"] - self._prev["cpu_s"]) / dt * 100
            d["read_mbs"] = max(0.0, cur["read_b"] - self._prev["read_b"]) / dt / 1048576
            d["write_kbs"] = max(0.0, cur["write_b"] - self._prev["write_b"]) / dt / 1024
            d["read_ops"] = max(0, cur["read_ops"] - self._prev["read_ops"])
        else:
            d.update(cpu_pct_core=0.0, read_mbs=0.0, write_kbs=0.0, read_ops=0)
        d.update(rss_mb=cur["rss"] / 1048576, private_mb=cur["private"] / 1048576,
                 handles=cur["handles"])
        # 整机 CPU
        i2, k2, u2 = machine_times()
        dt2 = now - self._prev_mtimes[3] if self._prev_mtimes else 0
        if self._prev_mtimes and dt2 > 0:
            d_idle = i2 - self._prev_mtimes[0]
            d_busy = (k2 - self._prev_mtimes[1]) + (u2 - self._prev_mtimes[2])
            d["machine_cpu_pct"] = max(0.0, (1 - d_idle / d_busy) * 100) if d_busy else 0.0
        else:
            d["machine_cpu_pct"] = 0.0
        self._prev_mtimes = (i2, k2, u2, now)
        self._prev, self._prev_ts = cur, now
        return d

    def _business(self) -> dict:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/status",
                                        timeout=3) as r:
                info = json.load(r)
        except (urllib.error.URLError, OSError, ValueError):
            return {"api": False}
        dbs = info.get("dbs") or []
        latest = info.get("latestMessage") or 0
        return {
            "api": True,
            "oldest_s": info.get("oldest"),
            "pending": sum(1 for x in dbs if x.get("pending")),
            "rebuilds": sum(int(x.get("rebuilds") or 0) for x in dbs),
            "sync_error": info.get("syncError"),
            "msg_lag_s": round(info["now"] - latest / 1000, 1) if latest else None,
        }

    def sample_once(self) -> dict:
        row = {"ts": time.time(), "time": datetime.now().strftime("%m-%d %H:%M:%S"),
               "pid": self.pid}
        row.update(self._proc_delta())
        row.update(self._business())
        if not row.get("alive"):
            row.setdefault("cpu_pct_core", 0.0)
        row.setdefault("cpu_pct_machine", row.get("cpu_pct_core", 0.0) / cores())
        if not self.baseline_priv and row.get("private_mb"):
            self.baseline_priv = row["private_mb"]
        self.last = row
        self.history.append(row)
        self._check(row)
        return row

    # ---------- 告警 ----------
    def _alert(self, kind: str, msg: str) -> None:
        line = f"[{datetime.now():%m-%d %H:%M:%S}] {kind}: {msg}"
        try:
            with open(self.alert_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
        self.log(line)

    def _check(self, row: dict) -> None:
        if not row.get("alive"):
            self._alert("DOWN", f"进程 {self.pid} 不在了（服务挂掉或被重启）")
            return
        if not row.get("api"):
            self._alert("API", f":{self.port} 的 /api/status 没响应")
            return
        if row.get("sync_error"):
            self._alert("SYNC", str(row["sync_error"]))
        if (row.get("oldest_s") or 0) > OLDEST_WARN:
            self._alert("LAG", f"oldest {row['oldest_s']}s > {OLDEST_WARN}s")
        prev = self.history[-2] if len(self.history) > 1 else None
        if prev and row.get("rebuilds", 0) > prev.get("rebuilds", 0):
            self._alert("REBUILD", f"重建次数 {prev['rebuilds']} -> {row['rebuilds']}"
                                   f"（主库有变化，走了整库重解）")
        peak = max((h.get("cpu_pct_core") or 0) for h in list(self.history)[-3:])
        if len(self.history) >= 3 and peak > CPU_WARN:
            self._alert("CPU", f"连续 3 次采样 CPU 峰值 {peak:.1f}% 单核 > {CPU_WARN}%")
        if self.baseline_priv and row.get("private_mb", 0) > self.baseline_priv * RSS_GROW:
            self._alert("MEM", f"私有内存 {row['private_mb']:.1f}MB 比基线 "
                               f"{self.baseline_priv:.1f}MB 涨超 50%")
            self.baseline_priv = row["private_mb"]      # 避免刷屏
        if (row.get("read_mbs") or 0) > READ_WARN_MBS:
            self._alert("IO", f"读盘 {row['read_mbs']:.1f}MB/s > {READ_WARN_MBS}MB/s")

    # ---------- 落盘 ----------
    def _write(self, row: dict) -> None:
        # 每 5 秒一行，一天约 2.4MB，长期跑会一直涨。超过 10MB 就轮转，
        # 保留 3 份（当前 + .1 + .2），最多占 40MB。
        try:
            if self.csv_path.exists() and self.csv_path.stat().st_size > _CSV_MAX:
                self._rotate_csv()
        except OSError:
            pass
        new = not self.csv_path.exists() or self.csv_path.stat().st_size == 0
        with open(self.csv_path, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerow({k: (round(v, 2) if isinstance(v, float) else v)
                        for k, v in row.items()})

    def _rotate_csv(self) -> None:
        """metrics.csv → .2，.1 → .2，当前 → .1。"""
        try:
            oldest = self.csv_path.with_name(self.csv_path.name + f".{_CSV_KEEP}")
            if oldest.exists():
                oldest.unlink()
            for i in range(_CSV_KEEP - 1, 0, -1):
                src = self.csv_path.with_name(self.csv_path.name + f".{i}")
                if src.exists():
                    src.replace(self.csv_path.with_name(self.csv_path.name + f".{i + 1}"))
            self.csv_path.replace(self.csv_path.with_name(self.csv_path.name + ".1"))
        except OSError:
            pass

    def start(self) -> "Sampler":
        def loop():
            while not self._stop.is_set():
                t0 = time.time()
                try:
                    self._write(self.sample_once())
                except Exception as exc:  # noqa: BLE001
                    self._alert("ERR", f"采样异常 {type(exc).__name__}: {exc}")
                self._stop.wait(max(1.0, self.interval - (time.time() - t0)))
        self._thread = threading.Thread(target=loop, name="metrics", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    # ---------- 给 /api/health 用 ----------
    def health(self) -> dict:
        row = self.last or {}
        warns = []
        if row and not row.get("alive"):
            warns.append("进程不在了")
        if row.get("sync_error"):
            warns.append(f"同步异常 {row['sync_error']}")
        if (row.get("oldest_s") or 0) > OLDEST_WARN:
            warns.append(f"同步延迟 {row['oldest_s']}s")
        peak = max((h.get("cpu_pct_core") or 0) for h in list(self.history)[-6:] or [{}])
        if peak > CPU_WARN:
            warns.append(f"CPU 峰值 {peak:.1f}% 单核")
        if self.baseline_priv and row.get("private_mb", 0) > self.baseline_priv * RSS_GROW:
            warns.append("内存较基线增长超 50%")
        return {"ok": not warns, "warns": warns, "now": row,
                "baseline_private_mb": round(self.baseline_priv, 1),
                "samples": len(self.history)}


def summary(path: Path) -> None:
    if not path.exists():
        print(f"{path} 不存在")
        return
    with open(path, encoding="utf-8") as f:
        rows = [r for r in csv.DictReader(f) if r.get("cpu_pct_core")]
    if not rows:
        print("没有有效样本")
        return

    def col(name, cast=float):
        out = []
        for r in rows:
            try:
                out.append(cast(r[name]))
            except (KeyError, TypeError, ValueError):
                pass
        return out

    span = (float(rows[-1]["ts"]) - float(rows[0]["ts"])) / 3600
    print(f"样本 {len(rows)} 条，覆盖 {span:.1f} 小时"
          f"（{rows[0]['time']} → {rows[-1]['time']}）")
    print(f"{'指标':<18}{'平均':>9}{'峰值':>9}{'最小':>9}")
    for name, label, unit in [
        ("cpu_pct_core", "CPU 单核%", "%"), ("cpu_pct_machine", "CPU 整机%", "%"),
        ("private_mb", "私有内存MB", ""), ("read_mbs", "读盘 MB/s", ""),
        ("write_kbs", "写盘 KB/s", ""), ("handles", "句柄", ""),
        ("oldest_s", "同步延迟s", ""), ("machine_cpu_pct", "整机CPU%", ""),
    ]:
        v = col(name)
        if not v:
            continue
        print(f"{label:<18}{sum(v)/len(v):>9.2f}{max(v):>9.2f}{min(v):>9.2f}")
    rb = col("rebuilds", int)
    pend = sum(1 for r in rows if r.get("pending") not in ("", "0", 0))
    err = [r for r in rows if r.get("sync_error")]
    print(f"\n重建次数: {rb[0] if rb else 0} → {rb[-1] if rb else 0}（累计变化 "
          f"{(rb[-1]-rb[0]) if len(rb) > 1 else 0}）")
    print(f"pending 为真的采样: {pend}/{len(rows)}")
    print(f"同步异常采样: {len(err)}")
    gaps = []
    for a, b in zip(rows, rows[1:]):
        d = float(b["ts"]) - float(a["ts"])
        if d > 30:
            gaps.append((a["time"], b["time"], round(d)))
    print(f"采样中断（>30s）: {len(gaps)} 次" + (f"，最长为 {max(g[2] for g in gaps)}s" if gaps else ""))


def main() -> None:
    ap = argparse.ArgumentParser(description="聊天页项目自监控")
    ap.add_argument("--pid", type=int, default=0, help="目标进程 PID，默认自动探测 8899 端口")
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--csv", type=Path, default=HERE / "metrics.csv")
    ap.add_argument("--interval", type=float, default=5.0)
    ap.add_argument("--summary", action="store_true", help="只读 CSV 出复盘报告")
    args = ap.parse_args()

    if args.summary:
        summary(args.csv)
        return

    pid = args.pid
    if not pid:
        import subprocess
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True,
                             text=True, errors="ignore").stdout
        for line in out.splitlines():
            if f":{args.port}" in line and "LISTENING" in line:
                pid = int(line.split()[-1])
                break
    if not pid:
        raise SystemExit(f"没找到监听 {args.port} 的进程，请用 --pid 指定")

    s = Sampler(pid=pid, port=args.port, csv_path=args.csv, interval=args.interval).start()
    print(f"[monitor] 监控 PID {pid}，每 {args.interval}s 一次 → {args.csv}（Ctrl+C 结束）")
    try:
        while True:
            time.sleep(30)
            r = s.last or {}
            print(f"[{r.get('time')}] CPU {r.get('cpu_pct_core', 0):>5.1f}%单核  "
                  f"内存 {r.get('private_mb', 0):>6.1f}MB  读 {r.get('read_mbs', 0):>5.2f}MB/s  "
                  f"延迟 {r.get('oldest_s')}s  重建 {r.get('rebuilds')}")
    except KeyboardInterrupt:
        s.stop()


if __name__ == "__main__":
    main()
