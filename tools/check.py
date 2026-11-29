# -*- coding: utf-8 -*-
"""检查真实数据页面的 DOM：图片是否真的加载、卡片是否成型、控制台有无报错。"""
import json
import os
import sys

from playwright.sync_api import sync_playwright

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8899/"
OUT = sys.argv[2] if len(sys.argv) > 2 else "shot-check.png"
# 优先用环境变量指定的浏览器；否则用 playwright 自带的 chromium（本机装了才走固定路径）
CHROME = os.environ.get("CHATVIEW_CHROME") or os.path.expandvars(
    r"%LOCALAPPDATA%\ms-playwright\chromium-1234\chrome-win64\chrome.exe"
)
LAUNCH = {"executable_path": CHROME} if CHROME and os.path.exists(CHROME) else {}

with sync_playwright() as p:
    b = p.chromium.launch(**LAUNCH)
    pg = b.new_page(viewport={"width": 1400, "height": 900}, device_scale_factor=1.5)
    logs = []
    pg.on("console", lambda m: logs.append(f"{m.type}: {m.text}"))
    pg.on("pageerror", lambda e: logs.append(f"pageerror: {e}"))
    pg.goto(URL, wait_until="networkidle")
    pg.wait_for_timeout(1200)
    pg.evaluate("() => { const e = document.getElementById('msgScroll'); e.scrollTop = 0; }")
    pg.wait_for_timeout(1500)
    pg.evaluate("() => { const e = document.getElementById('msgScroll'); e.scrollTop = e.scrollHeight; }")
    pg.wait_for_timeout(1500)

    info = pg.evaluate("""() => {
      const imgs = [...document.querySelectorAll('.msg-image img')].map(i => ({
        ok: i.complete && i.naturalWidth > 0, w: i.naturalWidth, h: i.naturalHeight,
        failed: i.closest('.msg-image').classList.contains('failed')
      }));
      const emo = [...document.querySelectorAll('.msg-emoticon')].map(e => ({
        failed: e.classList.contains('failed'),
        hasImg: !!e.querySelector('img'),
        imgOk: (() => { const i = e.querySelector('img'); return i ? (i.complete && i.naturalWidth > 0) : false; })(),
        text: e.textContent.trim(),
        box: (({width,height}) => width + 'x' + height)(e.getBoundingClientRect())
      }));
      const links = [...document.querySelectorAll('.link-card')].length;
      const files = [...document.querySelectorAll('.file-card')].length;
      const vids = [...document.querySelectorAll('.msg-video')].length;
      const avatars = [...document.querySelectorAll('.avatar img')].map(i => i.complete && i.naturalWidth > 0);
      return {
        images: imgs, emoticons: emo, links, files, vids,
        avatars: {total: avatars.length, ok: avatars.filter(Boolean).length},
        sessions: document.querySelectorAll('.session').length,
        badge: document.querySelector('.badge-mock')?.textContent,
        foot: document.getElementById('footStat')?.textContent
      };
    }""")
    print(json.dumps(info, ensure_ascii=False, indent=1))
    if logs:
        print("\n控制台：")
        for line in logs[:12]:
            print(" ", line)
    pg.screenshot(path=OUT, animations="disabled")
    b.close()
print("saved", OUT)
