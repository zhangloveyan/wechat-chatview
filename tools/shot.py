# -*- coding: utf-8 -*-
"""快速截图工具：python shot.py <url> <out.png> [w] [h]"""
import os
import sys
from playwright.sync_api import sync_playwright

url = sys.argv[1]
out = sys.argv[2]
w = int(sys.argv[3]) if len(sys.argv) > 3 else 1200
h = int(sys.argv[4]) if len(sys.argv) > 4 else 800
scale = float(sys.argv[5]) if len(sys.argv) > 5 else 2.0
scroll = sys.argv[6] if len(sys.argv) > 6 else "bottom"
theme = sys.argv[7] if len(sys.argv) > 7 else ""

CHROME = os.path.expandvars(
    r"%LOCALAPPDATA%\ms-playwright\chromium-1234\chrome-win64\chrome.exe"
)
launch = {"executable_path": CHROME} if os.path.exists(CHROME) else {}

with sync_playwright() as p:
    b = p.chromium.launch(**launch)
    pg = b.new_page(viewport={"width": w, "height": h}, device_scale_factor=scale)
    if theme:
        pg.add_init_script(
            "try{localStorage.setItem('chatview.theme','%s')}catch(e){}" % theme
        )
    pg.goto(url, wait_until="networkidle")
    pg.wait_for_timeout(600)
    if scroll in ("top", "bottom"):
        pg.evaluate(
            """(pos) => { const e = document.getElementById('msgScroll');
                 if (!e) return; e.scrollTop = pos === 'top' ? 0 : e.scrollHeight; }""",
            scroll,
        )
        pg.wait_for_timeout(400)
    pg.screenshot(path=out, animations="disabled")
    b.close()
print("saved", out)
