# -*- coding: utf-8 -*-
"""开发期服务管理 + 页面验证。

为什么单独写一个而不是直接用 .bat：
  bat 里的 `start /b` 拉起的进程会挂在调用者的控制台上，调用者一退出就被
  回收。这里用 DETACHED_PROCESS（和 watchdog.py 拉起 server 时同一个标志），
  子进程完全脱离父进程，命令返回后服务照样活着。

用法：
  python scripts/dev.py start     启动（立即返回）
  python scripts/dev.py stop      停止（校验 PID 确实是 server.py）
  python scripts/dev.py restart   重启（改完代码用这个）
  python scripts/dev.py status    看进程/端口/会话数
  python scripts/dev.py wait      等到服务可用（最多 90s）
  python scripts/dev.py check     页面体检：截图 + console 报错 + 关键元素
  python scripts/dev.py shot out.png [--url /] [--width 1440] [--height 900]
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
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
LOGS = ROOT / "runtime" / "logs"
VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
DETACHED = 0x00000008          # DETACHED_PROCESS

DEFAULT_PORT = int(os.environ.get("CHATVIEW_PORT", "8899"))

# 本地已有的 chromium 内核（playwright 1.65 期望 1255，但我们不下载，
# 直接用最新可用的那个。指定 executable_path 就不触发安装检查。）
PW_CANDIDATES = [
    Path(os.path.expandvars(r"%LOCALAPPDATA%\ms-playwright")),
]


def find_chrome() -> str | None:
    """找一个能用的 chromium：优先 ms-playwright 里版本号最大的，
    退回系统 Chrome。"""
    for base in PW_CANDIDATES:
        if not base.exists():
            continue
        dirs = sorted(base.glob("chromium-*"),
                      key=lambda d: int(d.name.split("-")[-1]) if d.name.split("-")[-1].isdigit() else 0,
                      reverse=True)
        for d in dirs:
            exe = d / "chrome-win64" / "chrome.exe"
            if exe.exists():
                return str(exe)
    for cand in (r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                 r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"):
        if Path(cand).exists():
            return cand
    return None


# ------------------------------------------------------------------ 进程
def port_pid(port: int) -> int | None:
    """谁在 LISTEN 这个端口。"""
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"],
                             capture_output=True, text=True, errors="ignore").stdout
    except OSError:
        return None
    for line in out.splitlines():
        if f":{port}" in line and "LISTENING" in line:
            parts = line.split()
            if parts and parts[-1].isdigit():
                return int(parts[-1])
    return None


def cmdline_of(pid: int) -> str:
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}' "
             f"-ErrorAction SilentlyContinue).CommandLine"],
            capture_output=True, text=True, errors="ignore").stdout
        return out.strip()
    except OSError:
        return ""


def is_our_server(pid: int) -> bool:
    cl = cmdline_of(pid)
    return "server.py" in cl and "chatview" in cl.lower()


def our_pids() -> list[int]:
    """本项目所有 server 进程（不管端口）。"""
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
             "Where-Object { $_.CommandLine -match 'server\\.py' } | "
             "ForEach-Object { $_.ProcessId }"],
            capture_output=True, text=True, errors="ignore").stdout
        return [int(x) for x in out.split() if x.strip().isdigit()]
    except OSError:
        return []


# ------------------------------------------------------------------ HTTP
def api(path: str, port: int, timeout: float = 30) -> dict | None:
    url = f"http://127.0.0.1:{port}{path}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read())
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        return None


# ------------------------------------------------------------------ 命令
def cmd_start(port: int) -> int:
    pid = port_pid(port)
    if pid:
        if is_our_server(pid):
            print(f"[已运行] 端口 {port} PID {pid}，不重复启动")
            return 0
        print(f"[错误] 端口 {port} 被其他程序占用（PID {pid}）")
        return 1

    LOGS.mkdir(parents=True, exist_ok=True)
    py = VENV_PY if VENV_PY.exists() else Path(sys.executable)
    out_path = LOGS / "server.log"
    with open(out_path, "a", encoding="utf-8") as out:
        p = subprocess.Popen(
            [str(py), "-B", "-u", str(BACKEND / "server.py"), "--port", str(port)],
            cwd=str(BACKEND), stdout=out, stderr=subprocess.STDOUT,
            creationflags=DETACHED)
    print(f"[已启动] PID {p.pid}  端口 {port}  日志 {out_path}")
    return 0


def cmd_stop(port: int) -> int:
    killed = 0
    pid = port_pid(port)
    if pid and is_our_server(pid):
        subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                       capture_output=True)
        print(f"[已停止] server.py PID {pid}")
        killed += 1
    for pid in our_pids():
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
        print(f"[已停止] server.py PID {pid}")
        killed += 1
    if not killed:
        print(f"[提示] 没有运行中的服务（端口 {port}）")
    return 0


def cmd_wait(port: int, timeout: float = 90) -> int:
    t0 = time.time()
    last = 0
    while time.time() - t0 < timeout:
        d = api("/api/sessions", port, timeout=5)
        if d is not None:
            print(f"[就绪] {time.time() - t0:.1f}s  {d.get('total')} 个会话")
            return 0
        el = int(time.time() - t0)
        if el and el % 15 == 0 and el != last:
            last = el
            print(f"  ...等待中 {el}s（服务正在解密库里，属于正常）")
        time.sleep(1)
    print(f"[超时] {timeout}s 内服务没就绪，看 {LOGS / 'server.log'}")
    return 1


def cmd_restart(port: int) -> int:
    cmd_stop(port)
    time.sleep(2)
    rc = cmd_start(port)
    if rc:
        return rc
    return cmd_wait(port)


def cmd_status(port: int) -> int:
    pid = port_pid(port)
    print(f"端口 {port}: " + (f"LISTENING PID {pid}" if pid else "未监听"))
    if pid:
        print(f"  是本项目服务: {is_our_server(pid)}")
    pids = our_pids()
    if pids:
        print(f"  本项目 server 进程: {pids}")
    d = api("/api/sessions", port, timeout=8)
    if d:
        print(f"  会话数: {d.get('total')}")
        print(f"  自身: {d.get('self', {}).get('name')}")
    else:
        print("  接口不可达")
    return 0 if d else 1


# ------------------------------------------------------------------ 页面验证
def _launch(pw, width: int, height: int):
    exe = find_chrome()
    kwargs = {"headless": True}
    if exe:
        kwargs["executable_path"] = exe
    browser = pw.chromium.launch(**kwargs)
    page = browser.new_page(viewport={"width": width, "height": height})
    return browser, page


def cmd_shot(url: str, out: str, width: int, height: int, wait: int) -> int:
    from playwright.sync_api import sync_playwright
    out_path = Path(out)
    if not out_path.is_absolute():
        out_path = ROOT / out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser, page = _launch(pw, width, height)
        try:
            page.goto(url, wait_until="networkidle", timeout=60000)
            page.wait_for_timeout(wait)
            page.screenshot(path=str(out_path), full_page=False)
            print(f"[截图] {out_path}")
        finally:
            browser.close()
    return 0


def cmd_check(url: str, out: str, width: int, height: int) -> int:
    """页面体检：console 报错、失败请求、关键 DOM、图片加载情况。

    只报事实，不下"好看不好看"的结论——那要我人眼看截图判断。
    """
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    console_warns: list[str] = []
    failed: list[str] = []

    with sync_playwright() as pw:
        browser, page = _launch(pw, width, height)
        try:
            page.on("console", lambda m: (
                errors.append(f"{m.type}: {m.text}") if m.type == "error"
                else console_warns.append(f"{m.type}: {m.text}") if m.type == "warning" else None))
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.on("requestfailed",
                    lambda r: failed.append(f"{r.method} {r.url} {r.failure}"))

            page.goto(url, wait_until="networkidle", timeout=60000)
            page.wait_for_timeout(3000)

            # ---- 关键 DOM ----
            probe = page.evaluate("""() => {
                const q = s => document.querySelector(s);
                const sessions = document.querySelectorAll('.s-item, .session, [data-sid]');
                return {
                    title: document.title,
                    hasSessionList: sessions.length,
                    hasChatBody: !!q('#chatBody'),
                    hasSearch: !!q('#search'),
                    hasExportBtn: !!q('#exportBtn'),
                    hasLightbox: !!q('#lightbox'),
                    sessionCountText: (q('#sessionCount') || {}).textContent || '',
                    meName: (q('#meName') || {}).textContent || '',
                };
            }""")

            # ---- 图片加载情况 ----
            imgs = page.evaluate("""() => {
                const all = [...document.images];
                return {
                    total: all.length,
                    broken: all.filter(i => i.complete && i.naturalWidth === 0).length,
                    srcs: all.slice(0, 4).map(i => i.currentSrc || i.src),
                };
            }""")

            # 截图（另外存一份，方便人眼复核）
            shot = Path(out)
            if not shot.is_absolute():
                shot = ROOT / shot
            shot.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(shot))

            print("=== 页面体检 ===")
            print(f"  URL          {url}")
            print(f"  标题         {probe['title']}")
            print(f"  会话条目     {probe['hasSessionList']}")
            print(f"  自身名       {probe['meName']}")
            print(f"  chatBody     {'有' if probe['hasChatBody'] else '★缺'}")
            print(f"  搜索框       {'有' if probe['hasSearch'] else '★缺'}")
            print(f"  导出按钮     {'有' if probe['hasExportBtn'] else '★缺'}")
            print(f"  lightbox     {'有' if probe['hasLightbox'] else '★缺'}")
            print(f"  图片         {imgs['total']} 个，加载失败 {imgs['broken']} 个")
            if imgs["srcs"]:
                print(f"  图片样例     {imgs['srcs'][0][:80]}")
            print(f"  console错误  {len(errors)}")
            for e in errors[:8]:
                print(f"    - {e[:160]}")
            print(f"  console警告  {len(console_warns)}")
            for w in console_warns[:4]:
                print(f"    - {w[:140]}")
            print(f"  失败请求     {len(failed)}")
            for f in failed[:6]:
                print(f"    - {f[:160]}")
            print(f"  截图         {shot}")

            bad = len(errors) + len(failed) + imgs["broken"]
            print(f"\n结论: {'★有问题（见上）' if bad else '未发现异常'}")
            return 0 if bad == 0 else 2
        finally:
            browser.close()


def cmd_verify(port: int, out: str, width: int, height: int,
               keep: bool = False, wait_ready: float = 90) -> int:
    """一条命令内跑完「起服务 → 等就绪 → 接口断言 → 页面体检 → 截图 → 收尾」。

    为什么必须在一个进程里做完：执行环境会在命令结束时回收所有后代进程，
    detached / breakaway / Start-Process 都留不住。所以把验证闭环压进单次调用，
    测试实例用完即杀，不影响你自己正在跑的服务。

    `keep=True` 时不杀（只能在同一进程内继续用，命令结束still会被回收，
    仅用于调试本函数）。
    """
    started_here = False
    py = VENV_PY if VENV_PY.exists() else Path(sys.executable)

    pid = port_pid(port)
    if pid:
        if is_our_server(pid):
            print(f"[复用] 端口 {port} 已有本项目服务 PID {pid}，直接验证")
        else:
            print(f"[错误] 端口 {port} 被其他程序占用（PID {pid}），换端口: --port 8900")
            return 1
    else:
        LOGS.mkdir(parents=True, exist_ok=True)
        out_log = LOGS / "server.log"
        f = open(out_log, "a", encoding="utf-8")
        proc = subprocess.Popen(
            [str(py), "-B", "-u", str(BACKEND / "server.py"), "--port", str(port)],
            cwd=str(BACKEND), stdout=f, stderr=subprocess.STDOUT,
            creationflags=DETACHED)
        started_here = True
        print(f"[启动] PID {proc.pid}  端口 {port}")

    rc = 0
    try:
        # ---- 等就绪（服务要解密库，约 12~20s）----
        t0 = time.time()
        ready = False
        while time.time() - t0 < wait_ready:
            if api("/api/sessions", port, timeout=5) is not None:
                ready = True
                break
            time.sleep(1.5)
        if not ready:
            print(f"[失败] {wait_ready:.0f}s 内没就绪，看 {LOGS / 'server.log'}")
            return 1
        print(f"[就绪] {(time.time() - t0):.1f}s")

        # ---- 接口断言 ----
        print("\n=== 接口 ===")
        s = api("/api/sessions", port, timeout=20)
        if s:
            print(f"  /api/sessions   {s.get('total')} 个会话")
            print(f"  自身            {s.get('self', {}).get('name')}")
            if not s.get("total"):
                print("  ★ 会话数为 0，异常")
                rc = 2
        else:
            print("  ★ /api/sessions 不可达")
            rc = 2

        cfg = api("/api/ai/config", port, timeout=10)
        if cfg:
            print(f"  /api/ai/config  provider={cfg.get('provider')} hasKey={cfg.get('hasKey')}")
        else:
            print("  ★ /api/ai/config 不可达")
            rc = 2

        # ---- 页面体检 ----
        print("\n=== 页面 ===")
        page_rc = cmd_check(f"http://127.0.0.1:{port}/", out, width, height)
        if page_rc:
            rc = 2
    finally:
        if started_here and not keep:
            cmd_stop(port)
            print("\n[收尾] 测试实例已停止（不影响你自己的服务）")
    return rc


# ------------------------------------------------------------------ main
def main() -> int:
    ap = argparse.ArgumentParser(description="chatview dev helper")
    ap.add_argument("cmd", choices=["start", "stop", "restart", "status", "wait",
                                    "check", "shot", "verify"])
    ap.add_argument("target", nargs="?", default="", help="out.png for shot/check")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--url", default=None)
    ap.add_argument("--width", type=int, default=1440)
    ap.add_argument("--height", type=int, default=900)
    ap.add_argument("--wait", type=int, default=1500, help="截图前额外等待毫秒")
    ap.add_argument("--keep", action="store_true", help="verify 结束时保留进程")
    args = ap.parse_args()

    port = args.port
    url = args.url or f"http://127.0.0.1:{port}/"

    if args.cmd == "start":
        return cmd_start(port)
    if args.cmd == "stop":
        return cmd_stop(port)
    if args.cmd == "restart":
        return cmd_restart(port)
    if args.cmd == "status":
        return cmd_status(port)
    if args.cmd == "wait":
        return cmd_wait(port)
    if args.cmd == "shot":
        out = args.target or "runtime/shot.png"
        return cmd_shot(url, out, args.width, args.height, args.wait)
    if args.cmd == "check":
        out = args.target or "runtime/check.png"
        return cmd_check(url, out, args.width, args.height)
    if args.cmd == "verify":
        out = args.target or "runtime/verify.png"
        return cmd_verify(port, out, args.width, args.height, keep=args.keep)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
