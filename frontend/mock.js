/* 假数据源。接口形状与真实后端一致，后面把 MockSource 换成 ApiSource 即可。 */
window.MockSource = (function () {
  "use strict";

  const SELF = { username: "wxid_self", name: "我" };
  const NOW = new Date();

  function at(dayOffset, hh, mm) {
    const d = new Date(NOW);
    d.setDate(d.getDate() - dayOffset);
    d.setHours(hh, mm, 0, 0);
    return d.getTime();
  }

  /* ---------- 头像 ---------- */
  const PALETTE = [
    "#5b8ff9", "#61ddaa", "#65789b", "#f6bd16", "#7262fd",
    "#78d3f8", "#9661bc", "#f6903d", "#008685", "#f08bb4",
    "#3f7f5f", "#8d6e63", "#5c6bc0", "#26a69a", "#ef5350"
  ];

  function hash(str) {
    let h = 2166136261;
    for (let i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return Math.abs(h);
  }

  function avatarColor(key) {
    return PALETTE[hash(key) % PALETTE.length];
  }

  function initials(name) {
    if (!name) return "?";
    const t = name.replace(/[\s\-_（）()]/g, "");
    if (/^\d/.test(t)) return t.slice(0, 3);
    if (/[\u4e00-\u9fa5]/.test(t)) return t.slice(0, 2);
    return t.slice(0, 2).toUpperCase();
  }

  /* ---------- 假"照片"（内联 SVG，避免外链资源） ---------- */
  const PHOTO_RECIPES = {
    sunrise: [["#c8d9ea", "#f3c98b"], "#7c8fa3", "#4f6478", "#2f4557"],
    sea: [["#a8d4e6", "#dff0f5"], "#5fa8c4", "#3d7f9c", "#2a6280"],
    food: [["#e8d9c5", "#d9bfa3"], "#b98a5e", "#8d6540", "#5f4530"],
    desk: [["#dfe3e6", "#cdd3d8"], "#9aa4ad", "#78838d", "#565f68"],
    street: [["#cfd6dd", "#e8dcd0"], "#8e9aa6", "#6b7885", "#4a5561"],
    plant: [["#dbe8d5", "#f0efe2"], "#7fa06b", "#5c7d4b", "#3f5c33"],
    night: [["#243447", "#3d5875"], "#1a2733", "#0f1922", "#080d13"]
  };

  function photo(seed, variant, w, h) {
    const r = PHOTO_RECIPES[variant] || PHOTO_RECIPES.street;
    const id = "pg" + (hash(seed) % 99999) + w;
    const sunX = 40 + (hash(seed) % 60);
    const ridge = 0.55 + ((hash(seed + "r") % 20) / 100);
    const y1 = h * ridge;
    const c1 = 18 + (hash(seed + "c") % 46);
    const c2 = 54 + (hash(seed + "d") % 34);
    const clouds =
      `<ellipse cx="${w * c1 / 100}" cy="${h * 0.13}" rx="${w * 0.13}" ry="${h * 0.032}" fill="#fff" opacity=".34"/>` +
      `<ellipse cx="${w * (c1 + 9) / 100}" cy="${h * 0.16}" rx="${w * 0.08}" ry="${h * 0.024}" fill="#fff" opacity=".26"/>` +
      `<ellipse cx="${w * c2 / 100}" cy="${h * 0.24}" rx="${w * 0.1}" ry="${h * 0.026}" fill="#fff" opacity=".2"/>`;
    return `<svg viewBox="0 0 ${w} ${h}" width="${w}" height="${h}" preserveAspectRatio="xMidYMid slice" role="img" aria-label="图片消息">
<defs><linearGradient id="${id}" x1="0" y1="0" x2="0.2" y2="1">
<stop offset="0" stop-color="${r[0][0]}"/><stop offset="1" stop-color="${r[0][1]}"/></linearGradient></defs>
<rect width="${w}" height="${h}" fill="url(#${id})"/>
<circle cx="${w * sunX / 100}" cy="${h * 0.3}" r="${h * 0.085}" fill="#fff" opacity=".78"/>
<circle cx="${w * sunX / 100}" cy="${h * 0.3}" r="${h * 0.16}" fill="#fff" opacity=".1"/>
${clouds}
<path d="M0 ${y1} L${w * 0.22} ${y1 - h * 0.13} L${w * 0.44} ${y1 - h * 0.02} L${w * 0.68} ${y1 - h * 0.17} L${w} ${y1 - h * 0.04} L${w} ${h} L0 ${h}Z" fill="${r[1]}"/>
<path d="M0 ${y1 + h * 0.14} L${w * 0.3} ${y1 + h * 0.05} L${w * 0.58} ${y1 + h * 0.16} L${w * 0.82} ${y1 + h * 0.08} L${w} ${y1 + h * 0.15} L${w} ${h} L0 ${h}Z" fill="${r[2]}"/>
<rect y="${h * 0.87}" width="${w}" height="${h * 0.13}" fill="${r[3]}" opacity=".6"/>
<rect y="${h * 0.865}" width="${w}" height="${h * 0.014}" fill="#fff" opacity=".16"/>
</svg>`;
  }

  /* ---------- 假表情 ---------- */
  function emoticon(kind) {
    const face = `<ellipse cx="60" cy="61" rx="52" ry="49" fill="#f9ce4b"/>` +
      `<ellipse cx="60" cy="61" rx="52" ry="49" fill="none" stroke="#e0ac2b" stroke-width="2.5"/>` +
      `<ellipse cx="41" cy="34" rx="14" ry="8" fill="#fff" opacity=".25" transform="rotate(-18 41 34)"/>`;
    const roundEyes = `<ellipse cx="43" cy="52" rx="7.5" ry="9.5" fill="#3b2d13"/>` +
      `<ellipse cx="77" cy="52" rx="7.5" ry="9.5" fill="#3b2d13"/>` +
      `<circle cx="41" cy="48" r="2.4" fill="#fff" opacity=".9"/>` +
      `<circle cx="75" cy="48" r="2.4" fill="#fff" opacity=".9"/>`;
    const happyEyes = `<path d="M34 55 q9 -11 18 -1" stroke="#3b2d13" stroke-width="5.5" fill="none" stroke-linecap="round"/>` +
      `<path d="M68 54 q9 -10 18 1" stroke="#3b2d13" stroke-width="5.5" fill="none" stroke-linecap="round"/>`;
    const eyes = kind === "laugh" ? happyEyes : roundEyes;
    const cheeks = `<ellipse cx="30" cy="68" rx="8" ry="5" fill="#ef7d6b" opacity=".35"/>` +
      `<ellipse cx="90" cy="68" rx="8" ry="5" fill="#ef7d6b" opacity=".35"/>`;
    const mouths = {
      laugh: `<path d="M40 72 Q60 84 80 72 Q78 94 60 94 Q42 94 40 72 Z" fill="#8c2f22"/>` +
        `<path d="M44 74 Q60 80 76 74 Q74 79 60 79 Q46 79 44 74 Z" fill="#fff" opacity=".9"/>` +
        `<path d="M60 84 Q66 92 60 93 Q54 92 60 84 Z" fill="#d9636a"/>`,
      smirk: `<path d="M42 76 Q60 90 79 73" stroke="#3b2d13" stroke-width="5" fill="none" stroke-linecap="round"/>`,
      wow: `<ellipse cx="60" cy="80" rx="11" ry="14" fill="#8c2f22"/>` +
        `<ellipse cx="60" cy="86" rx="6" ry="6" fill="#d9636a" opacity=".8"/>`,
      cry: `<path d="M42 82 Q60 66 78 82" stroke="#3b2d13" stroke-width="5" fill="none" stroke-linecap="round"/>` +
        `<path d="M37 58 q-4 12 0 17 q4 -5 0 -17" fill="#5aa7dd"/>` +
        `<path d="M83 58 q-4 12 0 17 q4 -5 0 -17" fill="#5aa7dd"/>`
    };
    return `<svg viewBox="0 0 120 120" width="112" height="112" role="img" aria-label="表情">${face}${cheeks}${eyes}${mouths[kind] || mouths.smirk}</svg>`;
  }

  /* ---------- 会话定义 ---------- */
  const RAW_SESSIONS = [
    { id: "runchat", name: "深圳湾跑步团", type: "room", members: 12, pinned: true, unread: 3 },
    { id: "product2", name: "产品二期需求群", type: "room", members: 8, pinned: true, unread: 12 },
    { id: "zhangsan", name: "张三", type: "c2c", unread: 0 },
    { id: "family", name: "相亲相爱一家人", type: "room", members: 9, unread: 5 },
    { id: "filehelper", name: "文件传输助手", type: "self", unread: 0 },
    { id: "libai", name: "李四", type: "c2c", unread: 2, muted: true },
    { id: "mom", name: "妈", type: "c2c", unread: 0 },
    { id: "roommates", name: "508 宿舍", type: "room", members: 6, unread: 0 },
    { id: "wangwu", name: "王五（客户）", type: "c2c", unread: 0 },
    { id: "fruit", name: "楼下水果店", type: "c2c", unread: 1 },
    { id: "chengong", name: "陈工", type: "c2c", unread: 0 },
    { id: "bookclub", name: "南山读书会", type: "room", members: 56, unread: 0, muted: true },
    { id: "aitools", name: "AI 工具交流群", type: "room", members: 218, unread: 37, muted: true },
    { id: "zhaoliu", name: "赵六", type: "c2c", unread: 0 },
    { id: "sf", name: "顺丰速运", type: "official", unread: 0 },
    { id: "projectA", name: "项目 A 上线保障", type: "room", members: 15, unread: 0 },
    { id: "liuyang", name: "刘洋", type: "c2c", unread: 0 },
    { id: "owners", name: "XX 花园业主群", type: "room", members: 486, unread: 0, muted: true },
    { id: "finance", name: "财务小周", type: "c2c", unread: 0 },
    { id: "photo", name: "摄影爱好者", type: "room", members: 132, unread: 0, muted: true },
    { id: "gzh_tech", name: "技术沉思录", type: "official", unread: 3 },
    { id: "shop", name: "山姆会员商店", type: "official", unread: 0 }
  ];

  /* ---------- 消息 ---------- */
  const M = {};
  let uid = 1000;
  function msg(o) {
    uid += 1;
    return Object.assign({ id: uid, kind: "text", isSelf: false }, o);
  }

  /* 1. 深圳湾跑步团 */
  M.runchat = [
    msg({ seq: at(1, 21, 8), kind: "system", text: '你邀请"阿May"加入了群聊' }),
    msg({ seq: at(1, 21, 10), sender: "阿May", text: "大家好，我是新来的，平时跑 5 公里左右" }),
    msg({ seq: at(1, 21, 12), sender: "老周", text: "欢迎欢迎，明早一起来" }),
    msg({ seq: at(0, 6, 42), sender: "阿May", text: "明早还跑吗？天气预报说有小雨" }),
    msg({ seq: at(0, 6, 51), sender: "老周", text: "@阿May 小雨照跑，我带了雨衣", at: ["阿May"] }),
    msg({ seq: at(0, 7, 3), isSelf: true, text: "我七点到，还是老地方？" }),
    msg({ seq: at(0, 7, 5), sender: "老周", text: "对，人才公园东门，那个蓝色亭子旁边" }),
    msg({
      seq: at(0, 7, 18), sender: "老周", kind: "image",
      media: { w: 220, h: 165, variant: "sunrise", alt: "海边的日出" }
    }),
    msg({ seq: at(0, 7, 19), sender: "老周", text: "这是上周拍的，今天云更厚，估计看不到" }),
    msg({ seq: at(0, 7, 26), sender: "阿May", kind: "voice", media: { duration: 12 } }),
    msg({ seq: at(0, 7, 31), isSelf: true, text: "挺好，下雨人少，跑起来凉快" }),
    msg({ seq: at(0, 7, 40), sender: "老周", kind: "emoticon", media: { variant: "laugh" } }),
    msg({
      seq: at(0, 8, 12), isSelf: true, kind: "quote",
      quote: { author: "老周", text: "对，人才公园东门，那个蓝色亭子旁边" },
      text: "行，我从地铁 A 口过去，大概 15 分钟"
    }),
    msg({ seq: at(0, 8, 15), sender: "小陈", text: "我也去，等我一下" }),
    msg({ seq: at(0, 9, 2), kind: "system", text: '"阿May"撤回了一条消息' })
  ];

  /* 2. 产品二期需求群 */
  M.product2 = [
    msg({ seq: at(1, 14, 20), sender: "陈工", text: "需求文档更新了，第 3 章改了筛选逻辑" }),
    msg({
      seq: at(1, 14, 21), sender: "陈工", kind: "file",
      media: { filename: "产品需求文档_v2.3.docx", size: "2.4 MB", ext: "doc" }
    }),
    msg({ seq: at(1, 15, 2), isSelf: true, text: "我看看" }),
    msg({ seq: at(1, 15, 40), isSelf: true, text: "这个筛选条件组合有冲突，A 和 C 不能同时选，勾了 A 之后 C 应该是灰的" }),
    msg({ seq: at(1, 15, 44), sender: "陈工", text: "对，我漏了，改成互斥" }),
    msg({ seq: at(1, 15, 52), sender: "张三", text: "那排序规则呢？还是按更新时间倒序吗" }),
    msg({ seq: at(1, 16, 1), isSelf: true, text: "建议加一个手动排序，不然运营每次都要重新排" }),
    msg({
      seq: at(1, 16, 30), sender: "陈工", kind: "link",
      media: {
        title: "二期列表页 - 交互原型 v2",
        desc: "包含筛选、排序、批量操作三个状态",
        source: "Figma",
        thumb: { w: 290, h: 96, variant: "desk" }
      }
    }),
    msg({
      seq: at(1, 16, 45), sender: "张三", kind: "miniprogram",
      media: { app: "腾讯文档", title: "二期开发排期表", tag: "小程序" }
    }),
    msg({ seq: at(0, 9, 10), sender: "陈工", text: "明天上午十点过一遍这个，大家有空吗" }),
    msg({ seq: at(0, 9, 12), isSelf: true, text: "可以" }),
    msg({ seq: at(0, 9, 13), sender: "张三", text: "可以" }),
    msg({ seq: at(0, 9, 20), sender: "陈工", kind: "file", media: { filename: "排期_v3.xlsx", size: "48 KB", ext: "xls" } }),
    msg({ seq: at(0, 9, 21), sender: "陈工", text: "排期更新了，后端比原计划多两天" }),
    msg({ seq: at(0, 10, 5), isSelf: true, text: "多两天是因为要补历史数据迁移吧" }),
    msg({ seq: at(0, 10, 8), sender: "陈工", text: "对，老数据有 30 万条，字段对不上，要写脚本" }),
    msg({ seq: at(0, 10, 12), sender: "李四", kind: "voice", media: { duration: 34 } }),
    msg({ seq: at(0, 10, 15), sender: "李四", text: "我刚说了，迁移脚本我可以帮忙写，但是要先给我一份字段映射表" }),
    msg({ seq: at(0, 10, 18), isSelf: true, text: "映射表我今天整理出来发群里" }),
    msg({
      seq: at(0, 10, 20), sender: "李四", kind: "quote",
      quote: { author: "我", text: "映射表我今天整理出来发群里" },
      text: "好，那我明天就能开工"
    })
  ];

  /* 3. 张三（单聊） */
  M.zhangsan = [
    msg({ seq: at(2, 11, 2), sender: "张三", text: "在吗" }),
    msg({ seq: at(2, 11, 8), isSelf: true, text: "在" }),
    msg({ seq: at(2, 11, 9), sender: "张三", text: "那个接口的返回能不能加个字段" }),
    msg({ seq: at(2, 11, 10), isSelf: true, text: "加什么" }),
    msg({ seq: at(2, 11, 12), sender: "张三", text: "想加个 updated_at，前端要做列表排序，现在只能按创建时间排" }),
    msg({ seq: at(2, 11, 20), isSelf: true, text: "可以，我下午改，顺带把 created_at 也统一成 ISO 格式" }),
    msg({ seq: at(2, 11, 21), sender: "张三", text: "谢了" }),
    msg({
      seq: at(1, 18, 30), sender: "张三", kind: "image",
      media: { w: 200, h: 240, variant: "street", alt: "路上的照片" }
    }),
    msg({ seq: at(1, 18, 31), sender: "张三", text: "今天下班路上拍的，这个天色还行吧" }),
    msg({ seq: at(1, 18, 40), isSelf: true, text: "不错，什么手机" }),
    msg({ seq: at(1, 18, 41), sender: "张三", text: "就普通安卓，后期拉了下对比度" }),
    msg({ seq: at(0, 12, 5), sender: "张三", kind: "voice", media: { duration: 8 } }),
    msg({ seq: at(0, 12, 30), isSelf: true, text: "听不清，你再说一遍" }),
    msg({ seq: at(0, 12, 31), sender: "张三", text: "我说下午那个评审取消了" }),
    msg({ seq: at(0, 12, 32), isSelf: true, text: "那就好，我正好把接口改完" }),
    msg({ seq: at(0, 13, 10), sender: "张三", kind: "file", media: { filename: "接口返回示例.json", size: "3 KB", ext: "doc" } }),
    msg({ seq: at(0, 13, 11), sender: "张三", text: "按这个格式来就行" }),
    msg({ seq: at(0, 14, 2), isSelf: true, text: "改好了，你拉一下 dev 分支" }),
    msg({ seq: at(0, 14, 20), sender: "张三", kind: "emoticon", media: { variant: "smirk" } })
  ];

  /* 4. 家族群 */
  M.family = [
    msg({ seq: at(3, 19, 0), kind: "system", text: '"姐姐"修改群名为"相亲相爱一家人"' }),
    msg({ seq: at(2, 9, 30), sender: "妈", text: "周末回来吃饭吗" }),
    msg({ seq: at(2, 9, 45), isSelf: true, text: "回" }),
    msg({ seq: at(2, 9, 46), sender: "妈", text: "想吃什么" }),
    msg({ seq: at(2, 9, 50), isSelf: true, text: "都行，你做什么我吃什么" }),
    msg({ seq: at(2, 10, 2), sender: "姐姐", text: "我带螃蟹回去，上次那家不错" }),
    msg({ seq: at(2, 10, 5), sender: "妈", text: "那再炖个汤，你爸最近咳嗽" }),
    msg({
      seq: at(1, 12, 20), sender: "姐姐", kind: "image",
      media: { w: 210, h: 160, variant: "food", alt: "一桌菜" }
    }),
    msg({ seq: at(1, 12, 21), sender: "姐姐", text: "上次做的，这次照这个来" }),
    msg({ seq: at(1, 12, 40), sender: "爸", kind: "link", media: { title: "秋天干燥，这几样东西要多吃", desc: "梨、银耳、百合，润肺效果好", source: "健康时报", thumb: { w: 290, h: 90, variant: "plant" } } }),
    msg({ seq: at(1, 12, 45), isSelf: true, text: "爸你少看这些，十个里面九个是广告" }),
    msg({ seq: at(1, 12, 50), sender: "爸", text: "这个不是广告，是正规报纸" }),
    msg({ seq: at(1, 13, 0), sender: "姐姐", kind: "emoticon", media: { variant: "laugh" } }),
    msg({ seq: at(0, 8, 0), sender: "妈", text: "记得带件外套，这两天降温" }),
    msg({ seq: at(0, 8, 30), isSelf: true, text: "知道了" }),
    msg({ seq: at(0, 8, 31), sender: "妈", kind: "voice", media: { duration: 21 } }),
    msg({ seq: at(0, 8, 40), isSelf: true, text: "语音听不到，你打字" }),
    msg({ seq: at(0, 8, 42), sender: "妈", text: "我说你表弟下个月结婚，你要不要回来" }),
    msg({ seq: at(0, 8, 50), isSelf: true, text: "看情况，到时候再说" })
  ];

  /* 5. 文件传输助手 */
  M.filehelper = [
    msg({ seq: at(4, 10, 0), isSelf: true, text: "临时记一下：周五之前把报销单交了" }),
    msg({ seq: at(4, 10, 2), isSelf: true, kind: "file", media: { filename: "报销明细.xlsx", size: "26 KB", ext: "xls" } }),
    msg({ seq: at(2, 15, 30), isSelf: true, kind: "image", media: { w: 200, h: 150, variant: "desk", alt: "白板" } }),
    msg({ seq: at(2, 15, 31), isSelf: true, text: "白板上记的架构图，别忘了" }),
    msg({ seq: at(0, 11, 0), isSelf: true, text: "https://example.com/docs/api" })
  ];

  /* 6. 李四 */
  M.libai = [
    msg({ seq: at(2, 16, 0), sender: "李四", text: "那个迁移脚本我先写了个草稿" }),
    msg({ seq: at(2, 16, 1), sender: "李四", kind: "file", media: { filename: "migrate_draft.py", size: "12 KB", ext: "zip" } }),
    msg({ seq: at(2, 17, 20), isSelf: true, text: "看了，逻辑没问题，但是批量插入建议用 executemany" }),
    msg({ seq: at(2, 17, 30), sender: "李四", text: "好，我改" }),
    msg({ seq: at(0, 11, 40), sender: "李四", text: "改完了，本地跑了 30 万条，8 分钟" }),
    msg({ seq: at(0, 11, 45), isSelf: true, text: "8 分钟可以接受" })
  ];

  /* 7. 妈 */
  M.mom = [
    msg({ seq: at(3, 20, 10), sender: "妈", text: "钱收到了吗" }),
    msg({ seq: at(3, 20, 30), isSelf: true, text: "收到了，你不用给我转" }),
    msg({ seq: at(3, 20, 31), sender: "妈", text: "拿着，别省" }),
    msg({ seq: at(1, 9, 0), sender: "妈", kind: "image", media: { w: 190, h: 250, variant: "plant", alt: "阳台的花" } }),
    msg({ seq: at(1, 9, 1), sender: "妈", text: "你看我养的兰花开了" }),
    msg({ seq: at(1, 9, 20), isSelf: true, text: "开得挺好" })
  ];

  /* 8. 宿舍群 */
  M.roommates = [
    msg({ seq: at(5, 21, 0), sender: "老大", text: "十一有谁回学校吗" }),
    msg({ seq: at(5, 21, 30), sender: "老四", text: "我回，顺便把宿舍那堆书搬走" }),
    msg({ seq: at(5, 21, 40), isSelf: true, text: "我可能回不去，你们聚" }),
    msg({ seq: at(5, 21, 45), sender: "老大", kind: "emoticon", media: { variant: "cry" } }),
    msg({ seq: at(4, 12, 0), sender: "老四", kind: "image", media: { w: 210, h: 140, variant: "street", alt: "校门口" } }),
    msg({ seq: at(4, 12, 1), sender: "老四", text: "校门口那家面馆还在" })
  ];

  /* 9. 王五（客户） */
  M.wangwu = [
    msg({ seq: at(2, 10, 0), sender: "王五", text: "你好，上次说的方案什么时候能给个初稿" }),
    msg({ seq: at(2, 10, 30), isSelf: true, text: "这周五之前给您" }),
    msg({ seq: at(2, 10, 31), sender: "王五", text: "好的，麻烦尽快，我们这边月底要上会" }),
    msg({ seq: at(1, 15, 0), isSelf: true, kind: "file", media: { filename: "方案初稿_v0.9.pdf", size: "3.8 MB", ext: "pdf" } }),
    msg({ seq: at(1, 15, 1), isSelf: true, text: "初稿在这，标黄的部分还需要跟您确认" }),
    msg({ seq: at(1, 18, 20), sender: "王五", text: "收到，我看看，明天回复" })
  ];

  /* 10. 水果店 */
  M.fruit = [
    msg({ seq: at(3, 9, 0), sender: "楼下水果店", text: "今天的阳光玫瑰到了，很甜，要吗" }),
    msg({ seq: at(3, 9, 30), isSelf: true, text: "来两斤" }),
    msg({ seq: at(0, 10, 0), sender: "楼下水果店", kind: "image", media: { w: 180, h: 180, variant: "food", alt: "水果" } }),
    msg({ seq: at(0, 10, 1), sender: "楼下水果店", text: "新到的石榴，一箱 8 个 45" }),
    msg({ seq: at(0, 10, 30), isSelf: true, text: "来一箱，下班去拿" })
  ];

  /* 11. 陈工 */
  M.chengong = [
    msg({ seq: at(1, 20, 0), sender: "陈工", text: "迁移脚本的字段映射表好了吗" }),
    msg({ seq: at(1, 20, 30), isSelf: true, text: "在整理，明早发" }),
    msg({ seq: at(0, 9, 0), isSelf: true, kind: "file", media: { filename: "字段映射表.xlsx", size: "62 KB", ext: "xls" } }),
    msg({ seq: at(0, 9, 1), isSelf: true, text: "有三列对不上，标红了，需要业务确认" }),
    msg({ seq: at(0, 9, 10), sender: "陈工", text: "收到" })
  ];

  /* 12. 读书会 */
  M.bookclub = [
    msg({ seq: at(6, 20, 0), sender: "组织者", text: "本周读书会主题：《置身事内》，周六下午三点老地方" }),
    msg({ seq: at(6, 20, 30), sender: "小林", text: "报名" }),
    msg({ seq: at(6, 21, 0), sender: "阿May", text: "我也去" }),
    msg({ seq: at(5, 10, 0), sender: "组织者", kind: "file", media: { filename: "读书会_第12期_提纲.pdf", size: "1.2 MB", ext: "pdf" } }),
    msg({ seq: at(5, 10, 1), sender: "组织者", text: "提纲先发大家，提前看看" })
  ];

  /* 13. AI 工具交流群（长会话，用于验证分页与滚动加载） */
  M.aitools = (function () {
    const out = [];
    const people = ["阿强", "小林", "老麦", "豆子", "Tony", "王工"];
    const lines = [
      "这个模型的上下文还是太短，长文档切分很麻烦",
      "我试了下，中文效果比上一版好不少",
      "显存占用多少",
      "24G 够跑 7B 的量化版，再大就得 offload",
      "本地跑最大的问题是风扇太吵",
      "有没有人试过用 CPU 推理，速度能接受吗",
      "慢十倍，但是应急够用",
      "我觉得还不如直接调 API，算下来电费更贵",
      "关键是有时候数据不能出内网",
      "这个说到点子上了，合规才是硬约束",
      "那你们是怎么解决数据脱敏的",
      "规则 + 模型双跑，规则先过一遍",
      "文档解析那块用什么，pdf 表格经常错位",
      "mineru 还行，复杂表格还是会乱",
      "表格我都是先转 html 再解析",
      "这个思路好，我试试",
      "顺便问下，有人做本地知识库吗",
      "在做，检索效果一般，召回还行，排序差",
      "加个 rerank 模型会好很多",
      "rerank 太慢了，几百毫秒",
      "那就先粗排再精排，只对 top50 做",
      "有道理",
      "我发现长文本切分按语义切比按字数切好很多",
      "语义切分实现成本高",
      "其实按段落切 + 滑动窗口就够了",
      "重叠多少合适",
      "我用的 20%，重叠太多会重复检索",
      "重复检索可以用去重解决",
      "你们用的向量模型是哪个",
      "bge 系列，中文还行"
    ];
    let t = at(0, 13, 40);
    for (let i = 0; i < 92; i++) {
      t += 1000 * (25 + ((i * 37) % 260));
      out.push(msg({
        seq: t,
        sender: people[i % people.length],
        text: lines[i % lines.length]
      }));
    }
    return out;
  })();

  /* 14. 赵六 */
  M.zhaoliu = [
    msg({ seq: at(7, 14, 0), sender: "赵六", text: "上次说的那个相机还要吗" }),
    msg({ seq: at(7, 14, 30), isSelf: true, text: "要，多少钱" }),
    msg({ seq: at(7, 14, 31), sender: "赵六", text: "2500，带一个定焦" }),
    msg({ seq: at(7, 15, 0), isSelf: true, text: "行，周末看货" })
  ];

  /* 15. 顺丰 */
  M.sf = [
    msg({ seq: at(2, 8, 0), sender: "顺丰速运", kind: "miniprogram", media: { app: "顺丰速运", title: "您的快件已派送，快递员正在为您派件", tag: "小程序" } }),
    msg({ seq: at(2, 8, 1), sender: "顺丰速运", text: "运单号 SF1234567890，预计今日送达" }),
    msg({ seq: at(1, 19, 30), sender: "顺丰速运", kind: "link", media: { title: "快件已签收", desc: "签收人：本人。感谢使用顺丰速运", source: "顺丰速运", thumb: { w: 290, h: 82, variant: "desk" } } })
  ];

  /* 16. 项目 A 上线保障 */
  M.projectA = [
    msg({ seq: at(1, 22, 0), sender: "运维", text: "今晚 11 点开始灰度，第一批 5%" }),
    msg({ seq: at(1, 22, 10), isSelf: true, text: "监控面板我盯着，有异常群里喊" }),
    msg({ seq: at(1, 23, 40), sender: "运维", text: "5% 灰度 40 分钟，错误率 0.02%，正常" }),
    msg({ seq: at(0, 0, 30), sender: "运维", text: "放到 50% 了，继续观察" }),
    msg({ seq: at(0, 1, 20), isSelf: true, text: "有两条慢查询告警，但不是新接口，老问题" }),
    msg({ seq: at(0, 1, 40), sender: "运维", text: "全量了，稳定" }),
    msg({ seq: at(0, 1, 41), kind: "system", text: '"运维"撤回了一条消息' }),
    msg({ seq: at(0, 2, 0), sender: "运维", text: "收工，明天补复盘" })
  ];

  /* 17. 刘洋 */
  M.liuyang = [
    msg({ seq: at(8, 19, 0), sender: "刘洋", text: "老同学，最近在深圳还好吧" }),
    msg({ seq: at(8, 19, 30), isSelf: true, text: "挺好的，你呢" }),
    msg({ seq: at(8, 19, 40), sender: "刘洋", text: "我下个月去深圳出差，有空吃个饭" }),
    msg({ seq: at(8, 19, 50), isSelf: true, text: "必须的，到时候联系" })
  ];

  /* 18. 业主群 */
  M.owners = [
    msg({ seq: at(0, 18, 0), sender: "3栋业主", text: "谁知道物业电话，电梯又坏了" }),
    msg({ seq: at(0, 18, 5), sender: "物业管家", text: "已经在修了，预计一小时恢复" }),
    msg({ seq: at(0, 18, 10), sender: "5栋业主", text: "地下车库的灯也该换了，太暗" }),
    msg({ seq: at(0, 18, 20), sender: "物业管家", text: "收到，本周内安排" })
  ];

  /* 19. 财务小周 */
  M.finance = [
    msg({ seq: at(4, 10, 0), sender: "财务小周", text: "你的报销单还差一张发票" }),
    msg({ seq: at(4, 10, 30), isSelf: true, text: "补上了，重新提交了" }),
    msg({ seq: at(4, 11, 0), sender: "财务小周", text: "好的，这周走流程" })
  ];

  /* 20. 摄影爱好者 */
  M.photo = [
    msg({ seq: at(9, 21, 0), sender: "群主", text: "周日去红树林拍鸟，有一起的吗" }),
    msg({ seq: at(9, 21, 20), sender: "老张", kind: "image", media: { w: 210, h: 140, variant: "night", alt: "夜景" } }),
    msg({ seq: at(9, 21, 21), sender: "老张", text: "上次拍的，长焦 600" })
  ];

  /* 21. 技术号 */
  M.gzh_tech = [
    msg({ seq: at(1, 8, 0), sender: "技术沉思录", kind: "link", media: { title: "为什么你的分布式锁总是失效", desc: "从 Redis 主从切换讲到租约续期，三个真实故障复盘", source: "技术沉思录", thumb: { w: 290, h: 94, variant: "desk" } } }),
    msg({ seq: at(0, 8, 0), sender: "技术沉思录", kind: "link", media: { title: "一次数据库迁移踩过的七个坑", desc: "30 万条数据、字段不匹配、锁表、回滚失败", source: "技术沉思录", thumb: { w: 290, h: 94, variant: "night" } } })
  ];

  /* 22. 山姆 */
  M.shop = [
    msg({ seq: at(3, 12, 0), sender: "山姆会员商店", kind: "miniprogram", media: { app: "山姆会员商店", title: "本周新品：澳洲谷饲牛排，会员价 199", tag: "小程序" } })
  ];

  /* ---------- 组装会话列表 ---------- */
  const SESSIONS = RAW_SESSIONS.map(function (s) {
    const list = M[s.id] || [];
    const last = list.length ? list[list.length - 1] : null;
    let preview = "";
    if (last) {
      if (last.kind === "system") preview = last.text;
      else {
        const who = last.isSelf ? "" : (last.sender ? last.sender + ": " : "");
        preview = who + previewText(last);
      }
    }
    return Object.assign({}, s, {
      lastTime: last ? last.seq : 0,
      lastText: preview,
      avatarColor: avatarColor(s.id),
      initials: initials(s.name),
      unread: s.unread || 0
    });
  }).sort(function (a, b) {
    if (!!b.pinned !== !!a.pinned) return (b.pinned ? 1 : 0) - (a.pinned ? 1 : 0);
    return b.lastTime - a.lastTime;
  });

  function previewText(m) {
    switch (m.kind) {
      case "image": return "[图片]";
      case "voice": return "[语音] " + (m.media && m.media.duration ? m.media.duration + '"' : "");
      case "video": return "[视频]";
      case "file": return "[文件] " + (m.media ? m.media.filename : "");
      case "emoticon": return "[表情]";
      case "link": return "[链接] " + (m.media ? m.media.title : "");
      case "miniprogram": return "[小程序] " + (m.media ? m.media.title : "");
      case "quote": return m.text;
      default: return m.text || "";
    }
  }

  /* ---------- 对外接口（与真实 API 同形） ---------- */
  return {
    self: SELF,
    photo: photo,
    emoticon: emoticon,
    avatarColor: avatarColor,
    initials: initials,

    listSessions: function () {
      return new Promise(function (r) { setTimeout(function () { r(SESSIONS.slice()); }, 60); });
    },

    /** 返回 { items, hasMore }，items 按时间升序 */
    fetchMessages: function (sid, before, limit) {
      limit = limit || 30;
      return new Promise(function (resolve) {
        setTimeout(function () {
          const all = M[sid] || [];
          let end = all.length;
          if (before != null) {
            const i = all.findIndex(function (m) { return m.seq >= before; });
            end = i < 0 ? all.length : i;
          }
          const start = Math.max(0, end - limit);
          resolve({ items: all.slice(start, end), hasMore: start > 0, total: all.length });
        }, 120);
      });
    },

    sessionById: function (sid) {
      return SESSIONS.filter(function (s) { return s.id === sid; })[0] || null;
    }
  };
})();
