# -*- coding: utf-8 -*-
"""开发期工具：指挥常驻监管进程 + 页面验证。

架构（只有一个常驻进程，任务列表里只占一条）：
    supervisor.py  常驻，被后台任务托着
      └ server.py  真正的服务

  dev.py 不自己起服务，只往 runtime/control/ 写信号文件：
      restart → 监管进程重启 server
      stop    → 监管进程退出

  这样改多少次代码都不会在任务列表里堆积新任务。

用法：
  python scripts/dev.py status          看监管进程 / 服务 / 会话数
  python scripts/dev.py restart         重启服务（写信号，等就绪）
  python scripts/dev.py stop            停掉监管进程与服务
  python scripts/dev.py verify [png]    接口断言 + 页面体检 + 截图
  python scripts/dev.py shot out.png    只截图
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
RUNTIME = ROOT / "runtime"
LOGS = RUNTIME / "logs"
CONTROL = RUNTIME / "control"
SUP_PID = RUNTIME / "supervisor.pid"

DEFAULT_PORT = int(os.environ.get("CHATVIEW_PORT", "8899"))


# ------------------------------------------------------------------ 基础
def port_pid(port: int) -> int | None:
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"],
                             capture_output=True, text=True,
                             errors="ignore").stdout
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
        return subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}' "
             f"-ErrorAction SilentlyContinue).CommandLine"],
            capture_output=True, text=True, errors="ignore").stdout.strip()
    except OSError:
        return ""


def supervisor_pid() -> int | None:
    """从 pid 文件读，并校验那个进程确实是 supervisor.py。"""
    if not SUP_PID.exists():
        return None
    try:
        pid = int(SUP_PID.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    if "supervisor.py" in cmdline_of(pid):
        return pid
    return None


def api(path: str, port: int, timeout: float = 30) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}",
                                    timeout=timeout) as r:
            return json.loads(r.read())
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        return None


def wait_ready(port: int, timeout: float = 90) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if api("/api/sessions", port, timeout=5) is not None:
            print(f"[就绪] {time.time() - t0:.1f}s")
            return True
        time.sleep(1.2)
    return False


# ------------------------------------------------------------------ 命令
def cmd_status(port: int) -> int:
    sup = supervisor_pid()
    print(f"监管进程: " + (f"运行中 PID {sup}" if sup else "未运行"))
    pid = port_pid(port)
    print(f"服务端口 {port}: " + (f"LISTENING PID {pid}" if pid else "未监听"))
    d = api("/api/sessions", port, timeout=8)
    if d:
        print(f"  会话数: {d.get('total')}")
        print(f"  自身:   {d.get('self', {}).get('name')}")
    else:
        print("  接口不可达")
    return 0 if (d and sup) else 1


def cmd_restart(port: int) -> int:
    sup = supervisor_pid()
    if not sup:
        print("[错误] 监管进程没在跑。请先启动：scripts\\start.bat")
        return 1
    CONTROL.mkdir(parents=True, exist_ok=True)
    (CONTROL / "restart").write_text(str(time.time()), encoding="utf-8")
    print(f"[已通知] 监管进程 PID {sup} 重启服务")
    # 等端口释放再等就绪
    t0 = time.time()
    while time.time() - t0 < 20 and port_pid(port):
        time.sleep(0.5)
    if not wait_ready(port):
        print(f"[失败] 重启后服务没就绪，看 {LOGS / 'supervisor.log'}")
        return 1
    return cmd_status(port)


def cmd_stop(port: int) -> int:
    sup = supervisor_pid()
    if not sup:
        print("[提示] 监管进程没在跑")
        pid = port_pid(port)
        if pid and "server.py" in cmdline_of(pid):
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
            print(f"[已停止] 孤立 server PID {pid}")
        return 0
    CONTROL.mkdir(parents=True, exist_ok=True)
    (CONTROL / "stop").write_text(str(time.time()), encoding="utf-8")
    print(f"[已通知] 监管进程 PID {sup} 退出")
    for _ in range(30):
        time.sleep(0.5)
        if not supervisor_pid():
            print("[已停止] 监管进程与服务都已退出")
            return 0
    print("[警告] 监管进程 15s 内没退出")
    return 1


# ------------------------------------------------------------------ 页面验证
def find_chrome() -> str | None:
    """用本地已有的 chromium（不触发 playwright 下载）。
    playwright 1.65 期望 chromium-1255，本地只到 1234，指定路径即可。"""
    base = Path(os.path.expandvars(r"%LOCALAPPDATA%\ms-playwright"))
    if base.exists():
        dirs = sorted(base.glob("chromium-*"),
                      key=lambda d: (int(d.name.split("-")[-1])
                                     if d.name.split("-")[-1].isdigit() else 0),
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
            page.screenshot(path=str(out_path))
            print(f"[截图] {out_path}")
        finally:
            browser.close()
    return 0


def cmd_check(url: str, out: str, width: int, height: int) -> int:
    """页面体检。只报事实，好看不好看由我人眼看截图判断。"""
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    warns: list[str] = []
    failed: list[str] = []
    bad_resp: list[str] = []

    with sync_playwright() as pw:
        browser, page = _launch(pw, width, height)
        try:
            page.on("console", lambda m: (
                errors.append(f"{m.type}: {m.text}") if m.type == "error"
                else warns.append(f"{m.type}: {m.text}") if m.type == "warning" else None))
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.on("requestfailed",
                    lambda r: failed.append(f"{r.method} {r.url} {r.failure}"))
            page.on("response", lambda r: bad_resp.append(
                f"{r.status} {r.url}") if r.status >= 400 else None)

            page.goto(url, wait_until="networkidle", timeout=60000)
            page.wait_for_timeout(3000)

            probe = page.evaluate("""() => {
                const q = s => document.querySelector(s);
                const items = document.querySelectorAll('.s-item, .session, [data-sid]');
                return {
                    title: document.title,
                    sessions: items.length,
                    chatBody: !!q('#chatBody'),
                    search: !!q('#search'),
                    exportBtn: !!q('#exportBtn'),
                    lightbox: !!q('#lightbox'),
                    meName: (q('#meName') || {}).textContent || '',
                };
            }""")

            imgs = page.evaluate("""() => {
                const all = [...document.images];
                return {
                    total: all.length,
                    broken: all.filter(i => i.complete && i.naturalWidth === 0).length,
                };
            }""")

            shot = Path(out)
            if not shot.is_absolute():
                shot = ROOT / shot
            shot.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(shot))

            print("=== 页面体检 ===")
            print(f"  标题         {probe['title']}")
            print(f"  会话条目     {probe['sessions']}")
            print(f"  自身名       {probe['meName']}")
            print(f"  chatBody     {'有' if probe['chatBody'] else '★缺'}")
            print(f"  搜索框       {'有' if probe['search'] else '★缺'}")
            print(f"  导出按钮     {'有' if probe['exportBtn'] else '★缺'}")
            print(f"  lightbox     {'有' if probe['lightbox'] else '★缺'}")
            print(f"  图片         {imgs['total']} 个，加载失败 {imgs['broken']} 个")
            print(f"  console错误  {len(errors)}")
            for e in errors[:8]:
                print(f"    - {e[:150]}")
            print(f"  console警告  {len(warns)}")
            for w in warns[:4]:
                print(f"    - {w[:130]}")
            print(f"  失败请求     {len(failed)}")
            for f in failed[:6]:
                print(f"    - {f[:150]}")
            print(f"  4xx/5xx      {len(bad_resp)}")
            seen = set()
            for b in bad_resp:
                key = b.split("?")[0]
                if key in seen:
                    continue
                seen.add(key)
                print(f"    - {b[:130]}")
            print(f"  截图         {shot}")

            # 缺图是"图片从没在微信里点开过、未下载到本地"，前端会降级显示
            # "图片不在本地"，这是正确行为而非故障，单独归类、不计入失败。
            missing = [b for b in bad_resp if "/api/media/" in b]
            other_bad = [b for b in bad_resp if "/api/media/" not in b]
            if missing:
                md5s = set()
                for b in missing:
                    if "md5=" in b:
                        md5s.add(b.split("md5=")[-1].split("&")[0])
                print(f"  缺图         {len(md5s)} 张（{len(missing)} 次请求，未下载到本地，正常降级）")

            real = len(errors) - len(missing)
            ok = (real <= 0 and not failed and not other_bad)
            print(f"\n结论: {'未发现异常' if ok else '★有问题（见上）'}")
            return 0 if ok else 2
        finally:
            browser.close()


def cmd_verify(port: int, out: str, width: int, height: int) -> int:
    sup = supervisor_pid()
    pid = port_pid(port)
    if not pid:
        print(f"[错误] 端口 {port} 没有服务。请先启动：scripts\\start.bat")
        return 1
    if "server.py" not in cmdline_of(pid):
        print(f"[错误] 端口 {port} 被其他程序占用（PID {pid}）")
        return 1
    who = f"监管进程 PID {sup}" if sup else "独立启动"
    print(f"[验证] 端口 {port}  PID {pid}（{who}）")

    if not wait_ready(port):
        print(f"[失败] 服务没就绪，看 {LOGS / 'server.log'}")
        return 1

    rc = 0
    print("\n=== 接口 ===")
    s = api("/api/sessions", port, timeout=20)
    if s:
        print(f"  /api/sessions   {s.get('total')} 个会话")
        print(f"  自身            {s.get('self', {}).get('name')}")
        if not s.get("total"):
            print("  ★ 会话数为 0")
            rc = 2
    else:
        print("  ★ /api/sessions 不可达")
        rc = 2

    cfg = api("/api/ai/config", port, timeout=10)
    if cfg:
        print(f"  /api/ai/config  provider={cfg.get('provider')} "
              f"hasKey={cfg.get('hasKey')}")
    else:
        print("  ★ /api/ai/config 不可达")
        rc = 2

    print("\n=== 页面 ===")
    if cmd_check(f"http://127.0.0.1:{port}/", out, width, height):
        rc = 2
    return rc


# ------------------------------------------------------------------ main
def main() -> int:
    ap = argparse.ArgumentParser(description="chatview dev helper")
    ap.add_argument("cmd", choices=["status", "restart", "stop", "verify", "shot"])
    ap.add_argument("target", nargs="?", default="")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--url", default=None)
    ap.add_argument("--width", type=int, default=1440)
    ap.add_argument("--height", type=int, default=900)
    ap.add_argument("--wait", type=int, default=1500)
    args = ap.parse_args()

    port = args.port
    url = args.url or f"http://127.0.0.1:{port}/"

    if args.cmd == "status":
        return cmd_status(port)
    if args.cmd == "restart":
        return cmd_restart(port)
    if args.cmd == "stop":
        return cmd_stop(port)
    if args.cmd == "verify":
        return cmd_verify(port, args.target or "runtime/verify.png",
                          args.width, args.height)
    if args.cmd == "shot":
        return cmd_shot(url, args.target or "runtime/shot.png",
                        args.width, args.height, args.wait)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
