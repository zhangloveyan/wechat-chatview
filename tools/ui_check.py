# -*- coding: utf-8 -*-
"""交互检查：搜索过滤、图片放大、会话切换。"""
import os
import sys
from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8899/index.html"
CHROME = os.path.expandvars(
    r"%LOCALAPPDATA%\ms-playwright\chromium-1234\chrome-win64\chrome.exe"
)

with sync_playwright() as p:
    b = p.chromium.launch(executable_path=CHROME)
    pg = b.new_page(viewport={"width": 1200, "height": 800}, device_scale_factor=2)
    pg.goto(BASE + "?v=20", wait_until="networkidle")
    pg.wait_for_timeout(500)

    pg.fill("#search", "群")
    pg.wait_for_timeout(350)
    n = pg.eval_on_selector_all(".session", "els => els.length")
    print("搜索『群』命中会话数:", n)
    pg.screenshot(path="shot-search.png", animations="disabled")

    pg.fill("#search", "")
    pg.dispatch_event("#search", "input")
    pg.wait_for_timeout(250)
    pg.click('.session[data-sid="runchat"]')
    pg.wait_for_timeout(700)
    title = pg.inner_text("#chatTitle")
    print("切换到:", title)

    pg.evaluate("document.getElementById('msgScroll').scrollTop = 380")
    pg.wait_for_timeout(300)
    pg.click(".msg-image")
    pg.wait_for_timeout(450)
    visible = pg.eval_on_selector("#lightbox", "e => !e.hidden")
    print("大图遮罩打开:", visible)
    pg.screenshot(path="shot-lightbox.png", animations="disabled")

    pg.keyboard.press("Escape")
    pg.wait_for_timeout(250)
    print("Esc 关闭后:", pg.eval_on_selector("#lightbox", "e => e.hidden"))

    b.close()
print("done")
