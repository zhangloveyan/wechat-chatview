# -*- coding: utf-8 -*-
"""生成 README 用的截图。只用 mock.js 假数据，不连后端、不碰真实聊天记录。

用法：python tools/readme_shots.py          输出到 docs/images/

演示模式没有大模型，生成的是本地降级摘要。为了让截图展示真实用法，
这里把降级摘要替换成一份手写的日报 —— 走页面自己的渲染函数（normBody），
样式和真实结果一致，内容对应 mock.js 里「产品二期需求群」的假消息。
"""
import os
from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "images"
URL = (ROOT / "frontend" / "index.html").as_uri()

# 与 shot.py 一致：优先用本机已装的 Chromium，省得 playwright 版本一升级就要重新下载
CHROME = os.path.expandvars(
    r"%LOCALAPPDATA%\ms-playwright\chromium-1234\chrome-win64\chrome.exe"
)
LAUNCH = {"executable_path": CHROME} if os.path.exists(CHROME) else {}

REPORT = """## 一句话结论
二期列表页的筛选逻辑已定为互斥，排期因历史数据迁移后延两天，明天上午 10 点过一遍排期。

## 关键信息
- 需求文档更新到 v2.3，第 3 章改了筛选逻辑：A 和 C 改成互斥
- 后端比原计划多两天，原因是 30 万条老数据字段对不上，要写迁移脚本
- 建议给列表加手动排序，省得运营每次重排（待确认）

## 待办
- 我：今天整理字段映射表发到群里
- 李四：拿到映射表后明天开始写迁移脚本
- 全员：明天上午 10:00 过排期 v3

## 待确认
- 排序规则是否仍按更新时间倒序，还是加手动排序
"""

# 演示模式没有后端，提示词 / 模型下拉是空的，开关也是默认值，这里填成典型配置
CFG_JS = """() => {
  ['cfgSys', 'cfgNoise', 'cfgWords2', 'cfgSchedOn'].forEach(id => {
    const n = document.getElementById(id);
    if (n && !n.checked) { n.checked = true; n.dispatchEvent(new Event('change', {bubbles:true})); }
  });
  document.querySelectorAll('#cfgPane input[type=checkbox]').forEach(n => {
    const label = n.closest('label'); const t = label ? label.textContent : '';
    if (/系统消息|广告划水|过滤词|每天自动整理/.test(t) && !n.checked) n.checked = true;
  });
  const w = document.getElementById('cfgWords'); if (w) w.value = '限时 扫码 优惠券 代购 砍一刀';
  const fill = (id, label) => { const s = document.getElementById(id); if (s) s.innerHTML = '<option>' + label + '</option>'; };
  fill('cfgPromptSel', '信息过滤（推荐）');
  fill('cfgModelSel', 'DeepSeek');
  const r = document.getElementById('cfgSchedRange');
  if (r) [...r.options].forEach(o => { if (o.text.indexOf('昨天') >= 0) r.value = o.value; });
  const t = document.getElementById('cfgSchedTime'); if (t) t.value = '08:00';
}"""

# mock.js 的文件大小是字符串，页面按数字格式化成了 NaNMB；截图里换回原文
FIX_JS = """() => {
  document.querySelectorAll('.toast').forEach(n => n.remove());
  const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let n; while ((n = walk.nextNode())) {
    if (n.nodeValue.indexOf('NaNMB') >= 0) n.nodeValue = n.nodeValue.replace('NaNMB', '48 KB');
    if (n.nodeValue === '未配置') n.nodeValue = 'DeepSeek';
  }
}"""


def put_report(pg, sel):
    pg.evaluate(
        """([sel, txt]) => {
          const html = window.__chatviewDebug.normBody(txt);
          document.querySelectorAll(sel).forEach(n => { n.innerHTML = html; });
        }""",
        [sel, REPORT],
    )


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        b = p.chromium.launch(**LAUNCH)
        pg = b.new_page(viewport={"width": 1440, "height": 880}, device_scale_factor=2)
        pg.add_init_script("try{localStorage.setItem('chatview.theme','light')}catch(e){}")
        pg.goto(URL, wait_until="networkidle")
        pg.wait_for_timeout(500)

        # 1. 主图：群聊 + 右侧日报
        pg.click('.session[data-sid="product2"]')
        pg.wait_for_timeout(300)
        pg.click('.tbtn[data-range="3d"]')
        pg.wait_for_timeout(200)
        pg.click("#genBtn")
        pg.wait_for_function("!document.getElementById('genBtn').classList.contains('busy')", timeout=20000)
        pg.wait_for_timeout(300)
        put_report(pg, "#resBody")
        pg.evaluate(FIX_JS)
        pg.wait_for_timeout(200)
        pg.screenshot(path=str(OUT / "daily-report.png"))

        # 2. 本群配置：过滤 + 模板 + 每天自动整理（只截到说明文字为止，下面是空白）
        pg.click("#cfgBtn")
        pg.wait_for_timeout(300)
        pg.evaluate(CFG_JS)
        pg.wait_for_timeout(200)
        box = pg.locator("#ops").bounding_box()
        note = pg.locator("#cfgNote").bounding_box()
        pg.screenshot(path=str(OUT / "group-config.png"), clip={
            "x": box["x"], "y": box["y"], "width": box["width"],
            "height": note["y"] + note["height"] + 24 - box["y"],
        })
        pg.click("#cfgBack")

        # 3. 设置页：过滤规则
        pg.click("#navSettings")
        pg.wait_for_timeout(300)
        pg.click('.set-nav-item[data-pane="pane-filter"]')
        pg.wait_for_timeout(400)
        pg.fill("#gWordsTa", "限时 扫码 优惠券 代购 砍一刀 拼单")
        pg.screenshot(path=str(OUT / "filter-rules.png"))

        # 4. 汇总中心：历史日报
        pg.click("#navSummary")
        pg.wait_for_timeout(300)
        pg.click(".ritem .hitem-top")
        pg.wait_for_timeout(300)
        put_report(pg, "#summaryBody .res-body")
        pg.evaluate(FIX_JS)
        pg.screenshot(path=str(OUT / "summary-center.png"))

        # 5. 聊天查看
        pg.click('.session[data-sid="runchat"]')
        pg.wait_for_timeout(500)
        pg.evaluate(FIX_JS)
        pg.screenshot(path=str(OUT / "chat-view.png"))
        b.close()
    for f in sorted(OUT.glob("*.png")):
        print("saved", f.relative_to(ROOT), f.stat().st_size // 1024, "KB")


if __name__ == "__main__":
    main()
