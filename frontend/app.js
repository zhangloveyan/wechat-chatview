/* chatview 前端：数据全部来自本机服务的 /api/*。 */
(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };

  var LS = {
    get: function (k, d) { try { var v = localStorage.getItem(k); return v === null ? d : v; } catch (e) { return d; } },
    set: function (k, v) { try { localStorage.setItem(k, v); } catch (e) {} }
  };

  /* ================= 状态 ================= */
  var st = {
    self: { name: "我", username: "" },
    sessions: [],
    hidden: [],        // 非聊天对象（公众号/系统号），接口层过滤，不显示
    collapsedIds: [],  // 用户手动折叠的会话 id（存后端，只影响列表显示）
    collapseOpen: false, // 折叠栏是否展开（刷新后回到收起）
    current: null,
    msgs: {},          // sid -> 已加载消息
    total: {},         // sid -> 该会话总消息数（来自 /api/messages 的 total）
    sel: {},           // sid -> Set(mid)
    range: {},         // sid -> {from,to,label,day}
    // 总结记录不在前端存全量：各区域进入时从接口取，翻页走接口（见 fetchResults）
    latest: { sid: null, rec: null, loading: false, error: false },       // 最近一次结果（当前会话）
    hist: { sid: null, kw: "", day: "", items: [], total: 0, page: 0, loading: false, error: false },
    histMode: false,   // 「汇总日报」这一屏是否切到了历史（不是 tab，是这一屏里的一个状态）
    sum: { q: "", items: [], total: 0, page: 0, loading: false, error: false },
    tasks: [],
    cfg: {},           // sid -> 本群配置
    gcfg: null,        // 全局配置
    loading: false,
    pageError: false,
    hasMore: false,
    nextBefore: null,
    view: "chat",
    tab: "pick",
    // 回复参考：结构常驻，生成过一次才发请求。
    // cands 是「每个方向已经生成过的那些条」，换一个就往里追加，一屏内可自由回看。
    // ts/total 会一起落到后端（/api/ref-state），切会话、刷新回来靠它恢复
    ref: { sid: null, data: null, dir: "base", sel: 0, ctx: 50, cands: {},
           ts: 0, total: 0, stateLoading: false,
           loading: false, partLoading: false, fresh: false, error: null, empty: false },
    ptab: "all",
    detail: null,
    histOpen: null,
    collapsed: LS.get("chatview.resultcollapsed", "0") === "1",
    genTimer: null,
    generating: false,   // 生成中：防重复点击 + 让 UI 显示忙碌态
    uiDefaults: null,    // 后端下发的默认配置（过滤词库/定时值等），null = 用最小兜底
    uiPrompt: "",        // 后端下发的默认提示词
    aiTestResult: null,   // 上次「测试连通」结果 {ok, ms}，存内存
    aiHasKey: false,      // 服务端是否已保存密钥（接口返回过之后记住）
    pollTimer: null,
    sessionStatus: "loading"
  };

  /* ================= 工具 ================= */
  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }
  function pad(n) { return n < 10 ? "0" + n : "" + n; }
  function dayKey(t) { var d = new Date(t); return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()); }
  function todayStart() { var d = new Date(); d.setHours(0, 0, 0, 0); return d.getTime(); }
  function fmtMD(t) { var d = new Date(t); return (d.getMonth() + 1) + "月" + d.getDate() + "日"; }
  /* "2026-12-02" → "12月2日"。历史筛选的 day 用 ISO 串存（跨年不会歧义），只在显示时转中文。
     不写成 new Date("2026-12-02") —— 那会按 UTC 解析，负时区会差一天。 */
  function fmtDayStr(s) {
    var p = String(s || "").split("-");
    return p.length === 3 ? (+p[1]) + "月" + (+p[2]) + "日" : String(s || "");
  }

  /* 头像底色：按 id 做 FNV-1a 哈希取色，同一个人每次颜色相同。 */
  var COLORS = [
    "#5b8ff9", "#61ddaa", "#65789b", "#f6bd16", "#7262fd",
    "#78d3f8", "#9661bc", "#f6903d", "#008685", "#f08bb4",
    "#3f7f5f", "#8d6e63", "#5c6bc0", "#26a69a", "#ef5350"
  ];
  function colorOf(k) {
    var s = String(k || ""), h = 2166136261;
    for (var i = 0; i < s.length; i++) {
      h ^= s.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return COLORS[Math.abs(h) % COLORS.length];
  }
  /* 头像文字：数字开头取前 3 位，中文取前 2 个字，其他取前 2 个字母大写。 */
  function initials(n) {
    var t = String(n || "").replace(/[\s\-_（）()]/g, "");
    if (!t) return "?";
    if (/^\d/.test(t)) return t.slice(0, 3);
    if (/[\u4e00-\u9fa5]/.test(t)) return t.slice(0, 2);
    return t.slice(0, 2).toUpperCase();
  }
  function avatarHTML(name, size, key, username, has, eager) {
    var cls = size ? " " + size : "";
    var label = String(name || "");
    var img = username && has
      ? '<img src="/api/avatar?u=' + encodeURIComponent(username) + '" alt=""' +
        (eager ? "" : ' loading="lazy"') + ' onerror="this.remove()">'
      : "";
    return '<div class="avatar' + cls + '" style="background:' + colorOf(String(key || label)) + '">' +
      "<span>" + esc(initials(label)) + "</span>" + img + "</div>";
  }

  var toastTimer = null;
  function toast(text) {
    var el = $("toast");
    if (!el) return;
    el.textContent = text;
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { el.classList.remove("show"); }, 1700);
  }

  /* ================= 通用对话框 =================
     替代 confirm() / prompt() —— 系统弹窗样式改不了，和界面风格不搭。
     两种用法：
       dlgConfirm({title, body, okText, danger})        → Promise<bool>
       dlgPrompt({title, body, placeholder, value})     → Promise<string|null>
     都用同一套样式，避免每个地方各写一份。 */
  var dlgResolve = null;

  function dlgOpen(opts) {
    var box = $("dlg");
    if (!box) return null;
    $("dlgTitle").textContent = opts.title || "";
    $("dlgBody").textContent = opts.body || "";
    $("dlgBody").hidden = !opts.body;
    var input = $("dlgInput");
    input.hidden = !opts.withInput;
    if (opts.withInput) {
      input.value = opts.value || "";
      input.placeholder = opts.placeholder || "";
    }
    $("dlgOk").textContent = opts.okText || "确认";
    $("dlgOk").classList.toggle("primary", true);
    // 危险操作用红色按钮
    $("dlgOk").classList.toggle("danger", !!opts.danger);
    $("dlgCancel").textContent = opts.cancelText || "取消";
    $("dlgCancel").hidden = opts.hideCancel === true;
    box.hidden = false;
    // 输入模式自动聚焦并全选，改名字时直接覆盖
    if (opts.withInput) {
      setTimeout(function () { input.focus(); input.select(); }, 30);
    } else {
      setTimeout(function () { $("dlgOk").focus(); }, 30);
    }
    return new Promise(function (resolve) { dlgResolve = resolve; });
  }

  function dlgClose(result) {
    var box = $("dlg");
    if (box) box.hidden = true;
    var r = dlgResolve;
    dlgResolve = null;
    if (r) r(result);
  }

  function dlgConfirm(opts) {
    if (typeof opts === "string") opts = { body: opts };
    return dlgOpen(Object.assign({ withInput: false }, opts)).then(function (ok) {
      return ok === true;
    });
  }

  function dlgPrompt(opts) {
    if (typeof opts === "string") opts = { title: opts };
    var merged = Object.assign({ withInput: true }, opts);
    return dlgOpen(merged).then(function (ok) {
      if (ok !== true) return null;
      var v = $("dlgInput").value.trim();
      return v || null;
    });
  }

  function dlgBind() {
    var box = $("dlg");
    if (!box) return;
    $("dlgOk").addEventListener("click", function () { dlgClose(true); });
    $("dlgCancel").addEventListener("click", function () { dlgClose(false); });
    $("dlgMask").addEventListener("click", function () { dlgClose(false); });
    // 输入框里回车=确认，Esc=取消；无输入时也支持这两个键
    document.addEventListener("keydown", function (e) {
      if (box.hidden) return;
      if (e.key === "Escape") { e.preventDefault(); dlgClose(false); }
      if (e.key === "Enter" && document.activeElement === $("dlgInput")) {
        e.preventDefault(); dlgClose(true);
      }
    });
  }

  /* ================= 数据层（逐条容错） ================= */
  async function readAPI(path, params) {
    var query = params ? "?" + params : "";
    var response = await fetch(path + query, { mode: "same-origin", cache: "no-store" });
    if (!response.ok) throw new Error("API returned " + response.status);
    return response.json();
  }

  function normalizeSession(s) {
    if (!s || typeof s !== "object") return null;
    var id = s.id != null ? String(s.id) : "";
    if (!id) return null;
    var type = (s.type === "room" || s.type === "c2c" || s.type === "official" || s.type === "self") ? s.type : "c2c";
    return {
      id: id,
      name: (typeof s.name === "string" && s.name) ? s.name : id,
      type: type,
      members: Number.isFinite(s.members) ? s.members : 0,
      pinned: !!s.pinned,
      muted: !!s.muted,
      unread: Number.isFinite(Number(s.unread)) ? Number(s.unread) : 0,
      lastTime: Number(s.lastTime) || 0,
      lastText: typeof s.lastText === "string" ? s.lastText : "",
      draft: typeof s.draft === "string" ? s.draft : "",
      // 用户给这个会话下的定性（客户 / 价格敏感 / 老客户），可多个，决定回复参考的语气
      tags: Array.isArray(s.tags) ? s.tags.filter(function (t) { return typeof t === "string" && t; }).slice(0, 8) : [],
      hasAvatar: !!s.hasAvatar
    };
  }

  var HIDDEN_IDS = ["weixin", "filehelper", "brandsessionholder", "weixinreminder", "notifymessage", "medianote", "weibo", "qqmail", "newsapp"];

  function isChatSession(s) {
    if (s.type !== "room" && s.type !== "c2c") return false;
    if (HIDDEN_IDS.indexOf(s.id) >= 0) return false;
    if (/^gh_/.test(s.id)) return false;
    return true;
  }

  async function fetchSessions() {
    var result = await readAPI("/api/sessions");
    if (!result || typeof result !== "object") throw new Error("Invalid session response");
    var self = result.self && typeof result.self === "object"
      ? { name: typeof result.self.name === "string" ? result.self.name : "我",
          username: typeof result.self.username === "string" ? result.self.username : "",
          avatar: !!result.self.avatar }
      : { name: "我", username: "", avatar: false };
    var list = Array.isArray(result.sessions) ? result.sessions : [];
    var keep = [], drop = [];
    list.forEach(function (raw) {
      var s = normalizeSession(raw);
      if (!s) return;                      // 脏数据直接丢弃，不拖垮整页
      if (isChatSession(s)) keep.push(s); else drop.push(s);
    });
    return { self: self, sessions: keep, hidden: drop };
  }

  function normalizeMsg(m, fallbackSeq) {
    if (!m || typeof m !== "object") return null;
    var id = m.id != null ? String(m.id) : "";
    if (!id) return null;
    var seq = Number(m.seq);
    if (!Number.isFinite(seq)) seq = Number(fallbackSeq) || Date.now();
    var kind = typeof m.kind === "string" && m.kind ? m.kind.toLowerCase() : "text";
    var sender = "?";
    if (m.isSelf) sender = st.self.name || "我";
    else if (typeof m.sender === "string") sender = m.sender || "?";
    else if (m.sender && typeof m.sender.name === "string") sender = m.sender.name || "?";
    var media = (m.media && typeof m.media === "object") ? m.media : {};
    return {
      id: id,
      seq: seq,
      kind: kind,
      isSelf: !!m.isSelf,
      sender: sender,
      senderUser: (m.sender && typeof m.sender.username === "string") ? m.sender.username : "",
      senderAvatar: !!(m.sender && m.sender.avatar),
      text: typeof m.text === "string" ? m.text : (media.title || media.filename || ""),
      media: media,
      quote: (m.quote && typeof m.quote === "object") ? m.quote : null
    };
  }

  async function fetchPage(sid, before) {
    var params = new URLSearchParams({ session: sid, limit: "30" });
    if (before !== null && before != null) params.set("before", before);
    var result = await readAPI("/api/messages", params);
    if (!result || typeof result !== "object") throw new Error("Invalid message response");
    var items = Array.isArray(result.items) ? result.items : [];
    var clean = [];
    var lastSeq = null;
    items.forEach(function (raw) {
      var m = normalizeMsg(raw, lastSeq);
      if (m) { clean.push(m); lastSeq = m.seq; }
    });
    return {
      items: clean,
      hasMore: !!result.hasMore,
      nextBefore: typeof result.nextBefore === "string" ? result.nextBefore : null,
      total: Number.isFinite(Number(result.total)) ? Number(result.total) : clean.length
    };
  }

  function sessionById(sid) {
    return st.sessions.find(function (s) { return s.id === sid; }) || null;
  }

  /* ================= 配置 ================= */
  /* 全局默认配置 = 后端下发的 UI_DEFAULTS。
     前端不再硬编码业务默认值（过滤词库、定时时间、噪音正则等），
     只保留一份"后端完全连不上时也能跑"的最小兜底。
     这样改默认值只需动 backend/ai.py 一处。 */
  var UI_FALLBACK = {
    sys: true, noise: true, words: true, non: false,
    wordList: [],
    schedTime: "23:30",
    schedRange: "当天 00:00 至今",
    noisePattern: "^(收到|好的|好|嗯+|哦+|在吗|ok|okay|1)$",
    schedRangeOptions: ["当天 00:00 至今", "昨天全天", "近三天"],
    prompt: "请总结以上聊天记录，输出简洁可读的中文要点。",
  };

  function defaultGlobalCfg() {
    var d = st.uiDefaults || {};
    var src = Object.keys(d).length ? d : UI_FALLBACK;
    return {
      sys: src.sys !== false,
      noise: src.noise !== false,
      words: src.words !== false,
      non: !!src.non,
      wordList: Array.isArray(src.wordList) ? src.wordList.slice() : [],
      noisePattern: src.noisePattern || UI_FALLBACK.noisePattern,
      schedTime: src.schedTime || "23:30",
      schedRange: src.schedRange || "当天 00:00 至今",
      schedRangeOptions: Array.isArray(src.schedRangeOptions)
        ? src.schedRangeOptions.slice() : UI_FALLBACK.schedRangeOptions.slice(),
      /* 提示词和模型改成存 id：
         原来 prompt 存的是整段正文，那样改模板就得改全局配置，
         现在只记"用哪一个"，正文归提示词库管。 */
      promptId: src.promptId || "filter",
      modelId: src.modelId || "",
    };
  }
  /* 全局配置落 localStorage。
     之前只存内存，刷新页面就回到后端默认值 —— 用户改的词库、定时时间、
     提示词全都白改。这里补上持久化。 */
  /* 全局配置存后端（config/global_config.json）。
     为什么搬后端：定时任务在服务端跑，它要读用户设的过滤条件和提示词，
     原来只存 localStorage，后端根本拿不到。
     localStorage 保留一份缓存，后端不可用时兜底。 */
  var gcfgSaveTimer = null;
  function persistGcfg() {
    try { LS.set("chatview.gcfg", JSON.stringify(st.gcfg || {})); } catch (e) {}
    clearTimeout(gcfgSaveTimer);
    gcfgSaveTimer = setTimeout(function () {
      fetch("/api/global-config", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(st.gcfg || {}),
      }).catch(function () {});
    }, 300);
  }

  function loadGcfg() {
    try {
      var raw = LS.get("chatview.gcfg", "");
      if (!raw) return null;
      var o = JSON.parse(raw);
      return (o && typeof o === "object") ? o : null;
    } catch (e) { return null; }
  }

  function gcfg() {
    if (!st.gcfg) {
      // 同步兜底：先给默认值，真正加载在 loadGlobalCfg() 里异步覆盖
      st.gcfg = defaultGlobalCfg();
    }
    return st.gcfg;
  }

  /* 启动时从后端拉全局配置。拉不到就用默认值（不读 localStorage 旧数据，
     因为结构变了 —— prompt 变成 promptId，旧的字段对不上）。 */
  async function loadGlobalCfg() {
    try {
      var resp = await fetch("/api/global-config", { cache: "no-store" });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      var d = await resp.json();
      st.gcfg = Object.assign(defaultGlobalCfg(), d || {});
    } catch (e) {
      st.gcfg = defaultGlobalCfg();
    }
    return st.gcfg;
  }
  function cfgOf(sid) {
    if (!st.cfg[sid]) {
      var g = gcfg();
      st.cfg[sid] = {
        sys: g.sys, noise: g.noise, words: g.words, non: g.non,
        /* 词库不再拷贝全局：留空数组 = 跟随全局，填了才覆盖。
           原来在新建群配置时 copy 一份，导致之后改全局词库对这些群无效。 */
        wordList: [],
        prompt: "",                       // 空 = 用全局
        schedOn: false,
        schedTime: g.schedTime,
        schedRange: g.schedRange,
        last: ""
      };
    }
    return st.cfg[sid];
  }

  /* 群配置存在后端（config/group_config.json），st.cfg 只是本地缓存。
     之前这份缓存从没从后端加载过，永远是 cfgOf 造的全局默认值，导致：
       - 生成时用的是全局提示词，群里选的提示词不生效
       - 群里的过滤开关 / 词库不生效
       - 保存面板后读到的 schedOn 永远是 false，定时任务建不起来
     现在：打开面板、保存面板、点生成前，都用后端算好的生效值覆盖缓存。 */
  function applyGroupCfg(sid, eff) {
    if (!sid || !eff) return cfgOf(sid);
    st.cfg[sid] = Object.assign(cfgOf(sid), eff, { fromServer: true });
    return st.cfg[sid];
  }

  async function loadGroupCfg(sid) {
    try {
      var resp = await fetch("/api/group-config?sid=" + encodeURIComponent(sid), { cache: "no-store" });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      var d = await resp.json();
      return applyGroupCfg(sid, d.effective);
    } catch (e) {
      return cfgOf(sid);   // 后端不可用：退回全局默认，不挡住生成
    }
  }
  /* 「过滤词」关掉时，词库框置灰 —— 否则用户以为填了就会生效。 */
  function syncWordsBox() {
    var on = $("gWords");
    var row = document.querySelector('.srow.wr');
    if (!on || !row) return;
    row.classList.toggle("off", !on.checked);
  }

  /* 实际生效的词库：群配置填了用自己的，留空则用全局。
     和 effectivePrompt 的做法一致，行为可预期。 */
  function effectiveWords(cfg) {
    // 后端给的生效值已经按「群 → 全局」算好；群里清空的词库就是空，不回落全局（与定时任务一致）
    if (cfg && cfg.fromServer) return Array.isArray(cfg.wordList) ? cfg.wordList : [];
    if (cfg && Array.isArray(cfg.wordList) && cfg.wordList.length) return cfg.wordList;
    return gcfg().wordList || [];
  }

  /* 某个群实际生效的提示词正文。
     先看群配置选的 promptId，没有就用全局的，再没有就用第一个内置模板。 */
  function effectivePrompt(sid) {
    var hit = effectivePromptItem(sid);
    return hit ? hit.text : (st.uiPrompt || UI_FALLBACK.prompt || "");
  }

  /* 生效的提示词条目（含 id 和段落标题 sections），找不到返回 null。 */
  /* 模板显示名：去掉「（推荐）」这类列表里才需要的后缀。后端 prompt_name 同一规则。 */
  function promptName(label) {
    return String(label || "").replace(/[（(][^）)]*[）)]\s*$/, "").trim();
  }

  function effectivePromptItem(sid) {
    var pid = "";
    var own = st.cfg[sid];
    if (own && own.promptId) pid = own.promptId;
    if (!pid) pid = (st.gcfg && st.gcfg.promptId) || "";
    var hit = pmState.items.find(function (x) { return x.id === pid; });
    if (!hit && pmState.items.length) hit = pmState.items[0];
    return hit || null;
  }

  /* ================= 会话列表 ================= */
  function renderSessions() {
    var searchEl = $("search");
    var q = searchEl ? searchEl.value.trim().toLowerCase() : "";
    if (st.sessionStatus === "loading") {
      $("sbList").innerHTML = '<div class="load-hint">正在加载会话…</div>';
      return;
    }
    if (st.sessionStatus === "error") {
      $("sbList").innerHTML = '<div class="load-hint" style="padding:20px 8px">会话加载失败 <button type="button" data-retry="sessions" style="text-decoration:underline">重试</button></div>';
      return;
    }
    var collapsedSet = {};
    st.collapsedIds.forEach(function (id) { collapsedSet[id] = 1; });
    var list = st.sessions.filter(function (s) {
      // 折叠的不进主列表（但会话本身还在 st.sessions 里，折叠页要能拿到）
      if (collapsedSet[s.id]) return false;
      return !q || (s.name + " " + (s.lastText || "")).toLowerCase().indexOf(q) >= 0;
    });
    if (!list.length) {
      $("sbList").innerHTML = '<div class="load-hint" style="padding:22px 0">' + (q ? "没有匹配的聊天" : "没有聊天") + "</div>";
    } else {
      $("sbList").innerHTML = list.map(function (s) {
        var on = (s.id === st.current && st.view === "chat") ? " active" : "";
        var pin = s.pinned ? " pinned" : "";
        var un = s.unread || 0;
        var mark = un > 0 ? '<span class="badge-unread">' + (un > 99 ? "99+" : un) + "</span>" : "";
        var tag = (s.type === "room" && !/群$/.test(s.name)) ? '<span class="badge-tag">群</span>' : "";
        // 会话标签只在「回复参考」顶部和群配置里出现。侧栏不展示：
        // 列表本来就密，再塞两个 chip 更挤，而且那是给自己看的定性，不是列表信息
        var draft = s.draft ? " draft" : "";
        var preview = s.draft ? s.draft : (s.lastText || "");
        return '<div class="session' + on + pin + '" data-sid="' + esc(s.id) + '" role="option" aria-selected="' + (on ? "true" : "false") + '">' +
          avatarHTML(s.name, "", s.id, s.id, s.hasAvatar) +
          '<div class="s-main">' +
            '<div class="s-row"><div class="s-name">' + esc(s.name) + tag + "</div>" +
            '<div class="s-time">' + (s.lastTime ? fmtListTime(s.lastTime) : "") + "</div></div>" +
            '<div class="s-row"><div class="s-prev' + draft + '">' + esc(preview) + "</div>" +
            '<div class="s-meta">' + mark + "</div></div>" +
          "</div></div>";
      }).join("");
    }
    $("footStat").textContent = st.sessions.length + " 个聊天";
    renderCollapseEntry();
  }

  /* ================= 折叠 =================
     只影响列表显示：同步照常跑、定时任务照常总结（用户明确要求）。
     状态存后端，换浏览器还在。 */

  function collapsedSessions() {
    var set = {};
    st.collapsedIds.forEach(function (id) { set[id] = 1; });
    return st.sessions.filter(function (s) { return set[s.id]; });
  }

  /* 侧栏底部的入口：折叠数 + 未读汇总。
     折叠数为 0 时也显示（用户要求），只是没有未读徽章。 */
  function renderCollapseEntry() {
    var box = $("collapseEntry");
    if (!box) return;
    var list = collapsedSessions();
    var unread = list.reduce(function (n, s) { return n + (s.unread || 0); }, 0);
    $("collapseCount").textContent = list.length;
    var cpCount = $("cpCount");
    if (cpCount) cpCount.textContent = list.length;
    var badge = $("collapseUnread");
    if (unread > 0) {
      badge.hidden = false;
      badge.textContent = unread > 99 ? "99+" : unread;
    } else {
      badge.hidden = true;
    }
  }

  /* 展开/收起折叠栏：只管显隐 + 入口高亮，聊天区和右侧不动。 */
  function applyCollapsePane() {
    var pane = $("collapsePane");
    if (!pane) return;
    pane.hidden = !st.collapseOpen;
    var entry = $("collapseEntry");
    if (entry) entry.classList.toggle("on", !!st.collapseOpen);
    if (st.collapseOpen) renderCollapsedPage();
  }

  function renderCollapsedPage() {
    var list = collapsedSessions();
    var body = $("collapsedBody");
    if (!list.length) {
      body.innerHTML = '<div class="load-hint" style="padding:24px 8px;line-height:1.8;font-size:var(--fs-sm)">' +
        '还没有折叠<br><span style="font-size:var(--fs-2xs)">在会话上右键<br>→ 折叠此聊天</span></div>';
      return;
    }
    body.innerHTML = list.map(function (s) {
      var un = s.unread || 0;
      var mark = un > 0 ? '<span class="badge-unread">' + (un > 99 ? "99+" : un) + "</span>" : "";
      var preview = s.draft ? s.draft : (s.lastText || "");
      return '<div class="citem" data-sid="' + esc(s.id) + '">' +
        avatarHTML(s.name, "", s.id, s.id, s.hasAvatar) +
        '<div class="s-main">' +
          '<div class="s-row"><div class="s-name">' + esc(s.name) + "</div>" +
          '<div class="s-time">' + (s.lastTime ? fmtListTime(s.lastTime) : "") + "</div></div>" +
          '<div class="s-row"><div class="s-prev">' + esc(preview) + "</div>" +
          '<div class="s-meta">' + mark + "</div></div>" +
        "</div></div>";
    }).join("") +
      '<div class="load-hint" style="padding:12px 8px;font-size:var(--fs-2xs);line-height:1.6">' +
      "右键可取消折叠</div>";
  }

  async function setSessionCollapsed(sid, on) {
    try {
      var resp = await fetch("/api/collapsed", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session: sid, on: !!on }),
      });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      var d = await resp.json();
      st.collapsedIds = (d && d.ids) || [];
      renderSessions();
      if (st.collapseOpen) renderCollapsedPage();
      toast(on ? "已折叠" : "已取消折叠");
    } catch (e) {
      toast("操作失败：" + e.message);
    }
  }

  /* 右键菜单：折叠 / 取消折叠。位置跟着鼠标，点别处就关。 */
  function showCtxMenu(x, y, items) {
    closeCtxMenu();
    var m = document.createElement("div");
    m.className = "ctx-menu";
    m.id = "ctxMenu";
    m.innerHTML = items.map(function (it, i) {
      return '<button class="ctx-item" data-i="' + i + '">' + esc(it.label) + "</button>";
    }).join("");
    document.body.appendChild(m);
    // 别超出窗口右边/下边
    var r = m.getBoundingClientRect();
    m.style.left = Math.min(x, window.innerWidth - r.width - 8) + "px";
    m.style.top = Math.min(y, window.innerHeight - r.height - 8) + "px";
    m.addEventListener("click", function (e) {
      e.stopPropagation();          // 别让 document 的关闭监听抢先把菜单移除
      var b = e.target.closest("[data-i]");
      if (!b) return;
      e.preventDefault();
      var it = items[Number(b.dataset.i)];
      // 先跑回调再关菜单：先 remove 菜单可能让事件处理提前中断
      if (it && typeof it.run === "function") {
        try { it.run(); } catch (err) { console.error("菜单项执行失败", err); }
      }
      closeCtxMenu();
    });
    // 用 setTimeout 而不是同步注册：当前这次右键事件还在冒泡，
    // 同步注册会被它自己触发，菜单刚出来就关。
    setTimeout(function () {
      document.addEventListener("click", closeCtxMenu, { once: true });
    }, 0);
  }

  function closeCtxMenu() {
    var m = document.getElementById("ctxMenu");
    if (m) m.remove();
  }

  function fmtListTime(ts) {
    var d = new Date(ts), now = new Date();
    if (d.toDateString() === now.toDateString()) return pad(d.getHours()) + ":" + pad(d.getMinutes());
    var y = new Date(now); y.setDate(y.getDate() - 1);
    if (d.toDateString() === y.toDateString()) return "昨天";
    var diff = (now - d) / 86400000;
    if (diff < 7) return "周" + "日一二三四五六"[d.getDay()];
    return (d.getMonth() + 1) + "/" + d.getDate();
  }
  function fmtSize(n) {
    if (!n) return "";
    if (n < 1024) return n + "B";
    if (n < 1048576) return (n / 1024).toFixed(1) + "KB";
    return (n / 1048576).toFixed(1) + "MB";
  }

  /* ================= 消息渲染（全部展示，不做过滤标记） ================= */
  var NON_TEXT = ["image", "voice", "video", "file", "emoticon", "link", "miniprogram", "location", "card", "chathistory", "channels", "pay"];

  var ICON = {
    image: '<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.7"><rect x="3" y="4" width="18" height="16" rx="3"/><circle cx="9" cy="10" r="1.6"/><path d="M4 18l5-5 4 4 3-3 4 4"/></svg>',
    voice: '<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M4 10v4M9 7v10M14 9v6M19 11v2"/></svg>',
    file: '<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/></svg>',
    emoticon: '<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.7"><circle cx="12" cy="12" r="9"/><path d="M8.5 14.5a4.2 4.2 0 0 0 7 0"/><circle cx="9" cy="10" r=".9" fill="currentColor"/><circle cx="15" cy="10" r=".9" fill="currentColor"/></svg>',
    other: '<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.7"><circle cx="12" cy="12" r="9"/><path d="M12 8v5M12 16h.01"/></svg>'
  };

  function placeholder(kind, text, meta) {
    var ic = ICON[kind] || ICON.other;
    var label = kind === "image" ? "图片" : kind === "voice" ? "语音" : kind === "file" ? "文件"
      : kind === "emoticon" ? "表情" : kind === "link" ? "链接" : "非文本";
    var detail = kind === "voice" ? (meta || "") : (text || "");
    var tail = (!detail || detail === label) ? "" : " · " + detail;
    return '<div class="ph">' + ic + "<span>" + esc(label) + esc(tail) + "</span></div>";
  }

  function realMsgs() { return st.msgs[st.current] || []; }
  function selSet() { if (!st.sel[st.current]) st.sel[st.current] = new Set(); return st.sel[st.current]; }

  function atMarkup(text) {
    return esc(text).replace(/@[^\s@,，。:：]{1,16}/g, function (m) {
      return '<span class="at">' + m + "</span>";
    }).replace(/(https?:\/\/[^\s<]+)/g, function (m) {
      return '<a href="' + m + '" target="_blank" rel="noopener">' + m + "</a>";
    });
  }

  function imgCard(md) {
    var w = Number(md.w) || 200, h = Number(md.h) || 150;
    if (!md.md5) return placeholder("image", md.filename || "");
    var dim = 'style="width:' + Math.min(200, w) + "px;aspect-ratio:" + w + "/" + h + '"';
    return '<div class="msg-image" data-w="' + w + '" data-h="' + h + '" ' + dim + ">" +
      '<img src="/api/media/image?thumb=1&md5=' + esc(md.md5) + '" loading="lazy" alt="" ' +
      'data-full="/api/media/image?md5=' + esc(md.md5) + '" ' +
      "onerror=\"this.closest('.msg-image').classList.add('failed')\">" +
      '<div class="img-fallback">图片不在本地</div></div>';
  }
  function renderMsg(m) {
    if (m.kind === "system") {
      return '<div class="sys-msg"><span>' + esc(m.text) + "</span></div>";
    }
    var self = !!m.isSelf;
    var on = selSet().has(m.id);
    var md = m.media || {};
    var body = "";

    switch (m.kind) {
      case "image":
        body = imgCard(md);
        break;
      case "voice": {
        var dur = Number(md.duration) || 0;
        body = '<div class="ph">' + ICON.voice + "<span>" + esc(dur ? "语音 · " + dur + '"' : "语音") + "</span></div>";
        break;
      }
      case "video": {
        if (md.md5) {
          var w = Number(md.w) || 220, h = Number(md.h) || 150;
          // 竖屏视频按 aspect-ratio 算会撑到 380px+（220 宽 × 16/9），
          // 一屏放不下两条，选中的消息全被挤出去。限制最大高度 240。
          var vh = Math.min(240, Math.round(Math.min(220, w) * h / Math.max(w, 1)));
          body = '<div class="msg-video" data-video="' + esc(md.md5) + '" style="width:' + Math.min(220, w) + "px;height:" + vh + 'px">' +
            '<img class="v-cover" src="/api/media/cover?md5=' + esc(md.md5) + '" loading="lazy" alt="" onerror="this.remove()">' +
            '<div class="play-badge"><span><svg viewBox="0 0 24 24" width="15" height="15" fill="#fff"><path d="M9 7l9 5-9 5z"/></svg></span></div>' +
            (md.duration ? '<div class="video-len">' + esc(md.duration) + '"</div>' : "") + "</div>";
        } else {
          body = placeholder("video", md.title || "", md.duration ? md.duration + '"' : "");
        }
        break;
      }
      case "file": {
        var ext = String(md.ext || "doc").toLowerCase();
        var href = "/api/media/file?name=" + encodeURIComponent(md.filename || "") + "&size=" + (md.size || 0);
        body = '<a class="file-card" href="' + href + '" download>' +
          '<div class="file-ico ' + esc(ext) + '">' + ICON.file + "</div>" +
          '<div class="file-info"><div class="file-name">' + esc(md.filename || "文件") + "</div>" +
          '<div class="file-size">' + esc(fmtSize(md.size) || ext.toUpperCase()) + "</div></div></a>";
        break;
      }
      case "emoticon": {
        if (md.md5) {
          body = '<div class="msg-emoticon"><img src="/api/media/image?md5=' + esc(md.md5) + '" alt="" loading="lazy" ' +
            "onerror=\"this.parentNode.classList.add('failed')\">" +
            '<span class="emo-fallback">表情</span></div>';
        } else {
          body = placeholder("emoticon", "表情");
        }
        break;
      }
      case "link": {
        var thumb = md.thumb && /^https?:/.test(md.thumb)
          ? '<div class="link-thumb"><img src="' + esc(md.thumb) + '" alt="" loading="lazy" onerror="this.parentNode.remove()"></div>'
          : "";
        body = '<a class="link-card" href="' + esc(md.url || "#") + '" target="_blank" rel="noopener">' +
          '<div class="link-body"><div class="link-title">' + esc(md.title || "链接") + "</div>" +
          (md.desc ? '<div class="link-desc">' + esc(md.desc) + "</div>" : "") +
          '<div class="link-src">' + esc(md.source || "链接") + "</div></div>" + thumb + "</a>";
        break;
      }
      case "miniprogram":
        body = '<div class="mini-card" data-toast="小程序：' + esc(md.app || "") + '">' +
          '<div class="mini-head">' + avatarHTML(md.app || "小程序", "", md.app || "mini", "", false) +
          "<span>" + esc(md.app || "小程序") + "</span></div>" +
          '<div class="mini-body"><div class="mini-title">' + esc(md.title || "") + "</div>" +
          '<div class="mini-foot"><span>小程序</span><span class="mini-logo">打开</span></div></div></div>';
        break;
      case "location":
        body = '<div class="bubble loc-card"><div class="loc-name">' + esc(md.label || md.poi || "位置") + "</div>" +
          '<div class="loc-sub">' + esc([md.poi, md.city].filter(Boolean).join(" · ")) + "</div></div>";
        break;
      case "card":
        body = '<div class="bubble card-card">' +
          avatarHTML(md.nickname || "名片", "sm", md.username || "card", "", false) +
          '<div><div class="card-name">' + esc(md.nickname || "名片") + "</div>" +
          '<div class="card-sub">个人名片</div></div></div>';
        break;
      case "chathistory":
        body = '<div class="bubble history-card">' +
          '<div class="h-title">' + esc(md.title || "聊天记录") + (md.count ? "（" + md.count + " 条）" : "") + "</div>" +
          (md.preview ? '<div class="h-preview">' + esc(md.preview) + "</div>" : "") + "</div>";
        break;
      case "channels":
        body = '<div class="bubble history-card"><div class="h-title">[视频号] ' + esc(md.title || "") + "</div>" +
          (md.desc ? '<div class="h-preview">' + esc(md.desc) + "</div>" : "") + "</div>";
        break;
      case "pay":
        body = '<div class="bubble pay-card"><span class="pay-ico">' + esc(md.pay === "红包" ? "🧧" : "💸") + "</span>" +
          "<span>" + esc(md.title || md.pay || "转账") + "</span></div>";
        break;
      case "note":
      case "solitaire":
        body = '<div class="bubble history-card"><div class="h-title">' + atMarkup(m.text || "") + "</div></div>";
        break;
      case "call":
        return '<div class="sys-msg"><span>' + esc(m.text || "[通话]") + "</span></div>";
      case "quote": {
        var q = m.quote || {};
        body = '<div class="bubble"><div class="quote-block"><div class="q-text">' +
          esc((q.author ? q.author + "：" : "") + (q.text || "")) + "</div></div>" +
          atMarkup(m.text || "") + "</div>";
        break;
      }
      default:
        body = NON_TEXT.indexOf(m.kind) >= 0
          ? placeholder(m.kind, m.text, "")
          : '<div class="bubble">' + atMarkup(m.text || "") + "</div>";
    }

    var cls = "msg" + (self ? " self" : "") + (on ? " sel" : "");
    return '<div class="' + cls + '" data-mid="' + esc(m.id) + '">' +
      '<button class="pick" data-pick="' + esc(m.id) + '" aria-label="选择">' + (on ? "✓" : "") + "</button>" +
      avatarHTML(self ? (st.self.name || "我") : m.sender, "sm",
        self ? st.self.username : m.sender, self ? st.self.username : m.senderUser,
        self ? !!st.self.avatar : m.senderAvatar, true) +
      '<div class="msg-body">' +
        (!self && m.kind !== "system" ? '<div class="msg-sender">' + esc(m.sender || "") + "</div>" : "") +
        body +
      "</div></div>";
  }

  function renderChat() {
    var body = $("chatBody");
    var list = realMsgs();
    if (!list.length) {
      body.innerHTML = '<div class="load-hint" style="padding:30px 0">' +
        (st.loading ? "加载中…" : "该聊天没有可显示的消息") + "</div>";
      updateStats();
      return;
    }
    /* 重建 innerHTML 会把 scrollTop 冲成 0，用户会突然跳回顶部，
       还容易误以为"刚点选中的效果没生效"。这里保存再恢复。 */
    var prevTop = body.scrollTop;
    var atBottom = body.scrollHeight - body.scrollTop - body.clientHeight < 8;

    var html = "";
    if (st.pageError) {
      html += '<div class="load-hint">更早消息加载失败 <button type="button" data-retry="older" style="text-decoration:underline">重试</button></div>';
    } else if (st.hasMore) {
      html += '<div class="load-hint">向上滚动加载更早消息</div>';
    }
    var prevDay = "";
    list.forEach(function (m) {
      var dk = dayKey(m.seq);
      if (dk !== prevDay) {
        var label = dk === dayKey(Date.now()) ? "今天 " + fmtMD(m.seq)
          : dk === dayKey(Date.now() - 86400000) ? "昨天 " + fmtMD(m.seq) : fmtMD(m.seq);
        html += '<div class="time-div"><span>' + esc(label) + "</span></div>";
        prevDay = dk;
      }
      html += renderMsg(m);
    });
    body.innerHTML = html;
    body.scrollTop = atBottom ? body.scrollHeight : prevTop;
    updateStats();
  }

  /* 把视图带到选中区域。
     之前"滚动不到位"的原因：
     1) 用 behavior:"smooth"，而 renderChat 刚重建完 DOM，高度还在变
        （图片/视频加载后撑开），目标位置算出来是旧的，滚到半路就停；
     2) 只滚一次，DOM 高度变化后就偏了。
     现在：先立刻滚（auto）到算好的位置，再用 rAF 校一次，
     最后再等图加载完补一次 —— 三步保证到位。 */
  async function scrollToSelectedRegion() {
    var body = $("chatBody");
    var sel = selSet();
    if (!sel.size) return;

    var rows = [];
    realMsgs().forEach(function (m) {
      if (!sel.has(m.id)) return;
      var el = body.querySelector('.msg[data-mid="' + m.id.replace(/"/g, '\\"') + '"]');
      if (el) rows.push(el);
    });
    if (!rows.length) return;

    function targetTop() {
      var bodyRect = body.getBoundingClientRect();
      return Math.max(0, rows[0].getBoundingClientRect().top - bodyRect.top + body.scrollTop - 8);
    }

    // 1. 立刻到位（不用 smooth，避免和布局变化抢时序）
    body.scrollTop = targetTop();

    // 2. 下一帧校准（此时首屏图片可能已撑开，高度变了）
    await new Promise(function (r) { requestAnimationFrame(function () { r(); }); });
    body.scrollTop = targetTop();

    // 3. 等图片/视频加载完再校准一次
    await new Promise(function (r) { setTimeout(r, 350); });
    body.scrollTop = targetTop();
  }

  // 兼容旧调用点
  function scrollToFirstSelected() { scrollToSelectedRegion(); }

  function updateStats() {
    var list = realMsgs();
    var sel = selSet();
    /* 「共 N 条」要的是这个会话的总消息数，不是已加载数。
       原来直接用 list.length（只有最近 30 条），显示"共 30 条"，
       而实际群里上万条 —— 会让人误判"这个群没什么内容"。 */
    var total = st.total[st.current];
    if (typeof total !== "number" || !isFinite(total)) total = list.length;

    /* 只显示总数。已选条数由左边那个大数字负责，不再重复。
       原来这里还拼了个「已选 N 条」，和左边的「N 条已选」说的是同一件事。 */
    $("selCount").textContent = sel.size;
    $("statSub").textContent = "共 " + total.toLocaleString("zh-CN") + " 条";
    $("genBtn").disabled = sel.size === 0;
    $("genBtn").textContent = sel.size === 0 ? "请先选择消息" : "生成总结 · " + sel.size + " 条";
  }

  /* ================= 时间范围 ================= */
  function rangeOf(kind) {
    var now = Date.now();
    if (kind === "today") return { kind: "today", from: todayStart(), to: now, label: "今日" };
    if (kind === "yesterday") { var y = todayStart() - 86400000; return { kind: "yesterday", from: y, to: todayStart() - 1, label: "昨日" }; }
    if (kind === "3d") return { kind: "3d", from: todayStart() - 2 * 86400000, to: now, label: "近三天" };
    // 「未读」也走同一套：它只是一个不同的取 id 来源，行为（选中/取消/滚动）完全一致
    if (kind === "unread") return { kind: "unread", from: 0, to: now, label: "未读" };
    return null;
  }
  function rangeLabel(r) { return r.day ? fmtMD(r.day) : (r.label || fmtMD(r.from)); }

  /* 按时间范围选中消息。
     不能只遍历 realMsgs()：页面只加载最近 30 条，群里几千条今日消息
     绝大多数不在内存里，用户必须一路往上滑才能选中——这就是"不滑就选不了"。
     改成问服务端要该范围的 id（/api/select，只回 id 不回正文）。 */
  /* 把消息加载到"能看见选中的那批"为止。
     为什么需要：页面只加载最近 28~30 条，而"昨日"选中的 53 条可能全在更早的页里
     —— 用户看到"已选 53 条"但聊天区一个高亮都没有，会以为没选中。
     这里向后翻页，直到某条选中消息进入已加载范围（最多 30 页，约 900 条，防止卡死）。 */
  async function loadUntilSelected() {
    var sid = st.current;
    if (!sid) return;
    var sel = selSet();
    if (!sel.size) return;
    for (var i = 0; i < 30; i++) {
      var hit = realMsgs().some(function (m) { return sel.has(m.id); });
      if (hit) return;
      if (!st.hasMore || st.loading) return;
      await loadMore();
      if (st.current !== sid) return;
    }
  }

  /* 统一的"按范围选中"：今日 / 昨日 / 近三天 / 未读 走同一条路。
     以前「未读」是另一段独立代码，切过去不清 st.range，于是「今日」按钮
     还亮着、选中数却被未读覆盖 —— 两个筛选器状态互相打架。
     现在只认 st.range 一个来源：换范围就替换，点同一个范围就取消。 */
  async function applyRange(r) {
    if (!r || !st.current) return;

    // 再点同一个范围 = 取消选中
    var already = st.range[st.current];
    if (already && already.kind === r.kind && selSet().size > 0) {
      selSet().clear();
      delete st.range[st.current];
      renderChat();
      renderTimeRow();
      toast("已取消选中");
      return;
    }

    st.range[st.current] = r;
    selSet().clear();
    renderTimeRow();

    // 取该范围的 id 列表
    var ids = [];
    try {
      ids = await fetchRangeIds(r);
    } catch (e) {
      toast("筛选失败：" + e.message);
      delete st.range[st.current];
      renderTimeRow();
      return;
    }
    if (!ids.length) {
      toast(r.kind === "unread" ? "这个聊天没有未读" : "该范围内没有消息");
      delete st.range[st.current];
      renderTimeRow();
      renderChat();
      return;
    }

    var set = selSet();
    ids.forEach(function (id) { set.add(id); });

    // 选中的可能在更早的页里，先翻出来，否则聊天区一个高亮都没有
    await loadUntilSelected();
    var loaded = realMsgs().filter(function (m) { return set.has(m.id); }).length;

    renderChat();
    renderTimeRow();
    await scrollToSelectedRegion();

    var msg = "已选中 " + set.size + " 条" + (r.kind === "unread" ? "未读" : "");
    if (loaded < ids.length) msg += "（其中 " + (ids.length - loaded) + " 条更早，未显示）";
    toast(msg);
  }

  /* 取某个范围对应的消息 id。未读走 /api/unread，时间范围走 /api/select。
     两者都优先用服务端全量结果 —— 前端内存里只有最近 30 条。 */
  async function fetchRangeIds(r) {
    if (r.kind === "unread") {
      var resp = await fetch("/api/unread?session=" + encodeURIComponent(st.current),
                             { cache: "no-store" });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      var d = await resp.json();
      return ((d && d.items) || []).map(function (m) { return m.id; });
    }
    var params = new URLSearchParams({
      session: st.current,
      since: String(Math.floor(r.from / 1000)),
      until: String(Math.floor(r.to / 1000)),
    });
    var res = await readAPI("/api/select", params);
    return (res && res.ids) || [];
  }

  function renderTimeRow() {
    var r = st.range[st.current];
    var btns = document.querySelectorAll(".tbtn[data-range]");
    Array.prototype.forEach.call(btns, function (b) {
      // 用 data-range 和 r.kind 对，不再靠按钮文字匹配 ——
      // 之前是 b.textContent === r.label，按钮文案一改（选未读→未读）就失效，
      // 表现为"选中了但按钮不亮"或"取消了按钮还亮"。
      var kind = b.dataset.range;
      var isCal = kind === "day";
      // 「日期」按钮特殊：选中某一天后要把按钮文字换成那天的日期，
      // 否则用户不知道现在筛的是哪一天（日历弹层已经关了）。
      var active = !!(r && (r.kind === kind || (isCal && String(r.kind).indexOf("day-") === 0)));
      b.classList.toggle("on", active);

      if (isCal) {
        var labelSpan = b.querySelector(".tbtn-label");
        if (!labelSpan) return;
        if (active && r.day) {
          labelSpan.textContent = fmtMD(r.day);
          b.title = "已选 " + fmtMD(r.day) + "，再点一次取消";
        } else {
          labelSpan.textContent = "日期";
          b.title = "按日期筛选";
        }
      }
    });
  }

  /* ================= 总结记录：数据都从接口取 =================
     前端不维护「全部结果」：定时任务在后端生成，前端的副本只会过时
     （页面开着过夜，早上看不到夜里跑完的日报，必须刷新）。
     最近一次结果 / 历史 / 汇总中心各自在进入时请求，翻页也走接口。 */
  var RESULT_PAGE = 20;

  async function fetchResults(opt) {
    var o = opt || {};
    var page = o.page || 1, size = o.size || RESULT_PAGE;
    var qs = "page=" + page + "&size=" + size +
      (o.sid ? "&sid=" + encodeURIComponent(o.sid) : "") +
      (o.q ? "&q=" + encodeURIComponent(o.q) : "") +
      (o.kw ? "&kw=" + encodeURIComponent(o.kw) : "") +
      (o.day ? "&day=" + encodeURIComponent(o.day) : "");
    var resp = await fetch("/api/results?" + qs, { cache: "no-store" });
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    return resp.json();
  }

  async function saveResult(rec) {
    var resp = await fetch("/api/results", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(rec)
    });
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    return resp.json();
  }

  async function removeResult(rid) {
    var resp = await fetch("/api/results/" + encodeURIComponent(rid), { method: "DELETE" });
    if (!resp.ok) throw new Error("HTTP " + resp.status);
  }

  /* 当前页面上已经取到的某条记录（导出、删除确认用）。 */
  function findLoaded(rid) {
    if (st.latest.rec && st.latest.rec.id === rid) return st.latest.rec;
    var pick = function (r) { return r.id === rid; };
    return st.hist.items.find(pick) || st.sum.items.find(pick) || null;
  }

  /* 正文：新记录存模型原文，显示时渲染；早期记录存的是渲染好的 HTML，原样用。
     渲染结果挂在取回的对象上（_html），不会写回后端。 */
  function recHtml(rec) {
    if (!rec) return "";
    if (rec._html == null) {
      var b = String(rec.body || "");
      rec._html = /^\s*</.test(b) ? b : normBody(b, rec.labels);
    }
    return rec._html;
  }

  /* 时间一律按 ts 算。存下来的 date 早期有「11月30日」「2026-11-30」两种写法，
     按它分组会把同一天拆成两组，所以不再用来显示。 */
  function recTs(rec) { return Number(rec && rec.ts) || 0; }
  function recDayKey(rec) { var t = recTs(rec); return t ? dayKey(t) : String(rec.date || ""); }
  function recDay(rec) {
    var t = recTs(rec);
    if (!t) return String(rec.date || "");
    var y = new Date(t).getFullYear();
    return (y === new Date().getFullYear() ? "" : y + "年") + fmtMD(t);
  }
  function recHM(rec) {
    var t = recTs(rec);
    if (!t) return String(rec.hm || "");
    var d = new Date(t);
    return pad(d.getHours()) + ":" + pad(d.getMinutes());
  }

  /* 最近一次结果：切换会话、生成、删除后各取一次。 */
  async function loadLatest(sid) {
    var keep = st.latest.sid === sid ? st.latest.rec : null;   // 同一会话重拉时先保留旧的，避免闪成「加载中」
    st.latest = { sid: sid, rec: keep, loading: true, error: false };
    renderResult();
    var got = null;
    try { got = await fetchResults({ sid: sid, size: 1 }); } catch (e) { got = null; }
    // 期间切了会话，或已被刚生成的结果覆盖（loading=false），就丢掉这次响应
    if (st.latest.sid !== sid || !st.latest.loading) return;
    st.latest = { sid: sid, rec: (got && got.items && got.items[0]) || null, loading: false, error: !got };
    renderResult();
  }

  /* 分页列表（历史、汇总中心共用）。reset=true 从第 1 页重拉，否则取下一页追加。
     total 来自接口，page * size < total 就还有下一页。
     翻页期间插入新记录会让下一页重复出现一条，按 id 去重。
     token：搜索时连续发请求，只认最后一次的响应。 */
  async function loadPaged(box, query, reset, render) {
    if (!reset && (box.loading || !hasNextPage(box))) return;
    var my = box.token = (box.token || 0) + 1;
    var page = reset ? 1 : box.page + 1;
    box.loading = true;
    box.resetting = !!reset;   // 从第 1 页重拉期间，旧的 total 不能当新结果显示
    render();
    var got;
    try {
      got = await fetchResults(Object.assign({ page: page, size: RESULT_PAGE }, query));
    } catch (e) {
      if (box.token !== my) return;
      box.loading = false;
      box.error = true;
      render();
      return;
    }
    if (box.token !== my) return;
    var items = reset ? [] : box.items.slice();
    var seen = {};
    items.forEach(function (r) { seen[r.id] = 1; });
    (got.items || []).forEach(function (r) {
      if (!seen[r.id]) { seen[r.id] = 1; items.push(r); }
    });
    box.items = items;
    box.total = got.total || 0;
    box.page = page;
    box.loading = false;
    box.error = false;
    render();
  }

  function hasNextPage(box) { return box.page * RESULT_PAGE < box.total; }

  function loadHist(reset) {
    if (!st.current) return;
    if (st.hist.sid !== st.current) {
      // 换群了，搜索词和日期跟着作废：上一个群的筛选条件留在这儿，新群里只会得到「没有匹配」
      st.hist = { sid: st.current, kw: "", day: "", items: [], total: 0, page: 0, loading: false, error: false };
    }
    /* kw / day 放进 query 而不是塞进 url —— loadPaged 每次翻页都用同一个 query，
       所以「加载更多」会自动带着筛选条件，不会把没命中的记录追到第二页来。 */
    return loadPaged(st.hist, { sid: st.current, kw: st.hist.kw, day: st.hist.day },
                     reset, renderHist);
  }

  function loadSummary(reset) {
    return loadPaged(st.sum, { q: st.sum.q }, reset, renderSummary);
  }

  /* 增删记录后，把当前看得见的区域按接口重拉一遍。 */
  function refreshResultViews() {
    if (st.current) loadLatest(st.current);
    if (st.histMode && st.current) loadHist(true);
    if (st.view === "summary" && st.ptab === "all") loadSummary(true);
  }

  /* 列表空状态：加载中 / 失败可重试 / 真的没有。 */
  function listHint(box, emptyHtml, pad) {
    var style = ' style="padding:' + pad + ' 0;line-height:1.9"';
    if (box.loading) return '<div class="load-hint"' + style + ">加载中…</div>";
    if (box.error) return '<div class="load-hint"' + style + '>加载失败 <button type="button" data-reload style="text-decoration:underline">重试</button></div>';
    return '<div class="load-hint"' + style + ">" + emptyHtml + "</div>";
  }

  /* ================= 结果的删除 =================
     历史、汇总中心共用（最近一次结果不提供删除）。 */

  /* 删除结果：先弹确认，确认后调 DELETE /api/results/{id}。
     后端接口早就有（store.delete_result），只是前端一直没接。 */
  function askDeleteResult(rid) {
    var rec = findLoaded(rid);
    if (!rec) { toast("找不到这条结果"); return; }
    showConfirm({
      title: "删除这条总结？",
      lines: [
        rec.name || "这条总结",
        recDay(rec) + " " + recHM(rec) + " · " + rec.count + " 条",
      ],
      note: "删除后无法恢复。",
      okText: "删除",
      onOk: function () { deleteResult(rid); }
    });
  }

  /* 通用确认弹窗。
     原来是 window.confirm —— 样式跟整个界面完全不搭（系统灰框、英文按钮、
     标题正文挤成一坨），而且不能改文案颜色。这里自绘一个：
     遮罩 + 卡片 + 危险色确认按钮，ESC / 点遮罩 / 取消 都能关。 */
  function showConfirm(opts) {
    var old = document.getElementById("cfMask");
    if (old) old.remove();

    var mask = document.createElement("div");
    mask.id = "cfMask";
    mask.className = "cf-mask";
    mask.innerHTML =
      '<div class="cf-card" role="dialog" aria-modal="true">' +
        '<div class="cf-title">' + esc(opts.title || "确认操作") + "</div>" +
        '<div class="cf-body">' +
          (opts.lines || []).map(function (t, i) {
            return '<div class="' + (i === 0 ? "cf-name" : "cf-meta") + '">' + esc(t) + "</div>";
          }).join("") +
          (opts.note ? '<div class="cf-note">' + esc(opts.note) + "</div>" : "") +
        "</div>" +
        '<div class="cf-acts">' +
          '<button class="cf-btn" data-cf="cancel">取消</button>' +
          '<button class="cf-btn danger" data-cf="ok">' + esc(opts.okText || "确定") + "</button>" +
        "</div>" +
      "</div>";

    document.body.appendChild(mask);
    // 下一帧加 in 类，触发淡入（直接加会和 append 同一帧，动画不生效）
    requestAnimationFrame(function () { mask.classList.add("in"); });

    var prevFocus = document.activeElement;
    var okBtn = mask.querySelector('[data-cf="ok"]');
    if (okBtn) okBtn.focus();

    function close(after) {
      mask.classList.remove("in");
      document.removeEventListener("keydown", onKey);
      setTimeout(function () {
        mask.remove();
        if (prevFocus && prevFocus.focus) { try { prevFocus.focus(); } catch (e) {} }
        if (after) after();
      }, 140);
    }
    function onKey(e) {
      if (e.key === "Escape") { e.preventDefault(); close(null); }
      if (e.key === "Enter" && document.activeElement === okBtn) { e.preventDefault(); close(opts.onOk); }
    }
    document.addEventListener("keydown", onKey);

    mask.addEventListener("click", function (e) {
      if (e.target === mask) { close(null); return; }   // 点遮罩关闭
      var b = e.target.closest("[data-cf]");
      if (!b) return;
      if (b.dataset.cf === "cancel") { close(null); return; }
      close(opts.onOk);
    });
  }

  async function deleteResult(rid) {
    try {
      await removeResult(rid);
    } catch (e) {
      toast("删除失败：" + e.message);
      return;
    }
    if (st.sumOpen === rid) st.sumOpen = null;
    if (st.histOpen === rid) st.histOpen = null;
    refreshResultViews();
    toast("已删除");
  }

  /* 调试用：把渲染函数挂到 window，方便在控制台/自动化里验证格式。
     只读，不改变任何状态。 */
  window.__chatviewDebug = {
    normBody: function (t) { return normBody(t); },
    renderGroups: function (lines) { return renderGroups(lines); },
    gcfg: function () { return gcfg(); },
    uiDefaults: function () { return st.uiDefaults; },
    dlgConfirm: function (o) { return dlgConfirm(o); },
    buildSummaryHtml: function (r) { return buildSummaryHtml(r); },
    normBody: function (t) { return normBody(t); },
    mdRender: function (t) { return mdRender(t); },
    mdParse: function (t) { return mdParse(t); },
    exportSummary: function (rid) { return exportSummary(rid); },
    dlgPrompt: function (o) { return dlgPrompt(o); },
  };

  /* ================= 总结记录：三处共用的卡片 =================
     「最近一次结果」「历史」「汇总中心」展示的是同一种东西，
     结构、按钮、信息行、展开逻辑都只在这里写一份；三处的差别全部放在 RESULT_AREAS 的配置里。
     以后改样式、加按钮，只改这一处，三处自动一致。 */

  /* 信息行：时间 · 条数 · 范围 · 模板 · 模型。三处字段和顺序完全一样。 */
  function resultMeta(rec) {
    return [
      (recDay(rec) + " " + recHM(rec)).trim(),
      rec.count != null ? rec.count + " 条" : "",
      rec.range || "",
      rec.promptLabel || "",
      rec.model || "",
    ].filter(Boolean);
  }

  /* 一句话概括这条总结：取正文里按顺序出现的第一句内容，用作历史的标题、汇总中心的副标题。
     去掉段落标题后逐行找，跳过早期格式里单独成行的小标题（「结论」「必须知道：」）；
     早期把 {"type":"json_object","content":…} 整串存成正文的，解析后再取。
     都取不到退回「时间 · 范围」。按记录缓存，不写回记录，避免随记录存到后端。 */
  var leadCache = {};
  var LEAD_HEAD = /^(一句话结论|结论|关键数据|待办|待确认|重点内容|总结|必须知道|需要我做|可以略过)[:：]?$/;

  function leadFromText(text, depth) {
    var lines = String(text || "").split(/\n/);
    for (var i = 0; i < lines.length; i++) {
      var t = lines[i].replace(/^[\s①②③④⑤⑥⑦⑧⑨⑩·•\-]+/, "").replace(/^\d+[.、)]\s+/, "").trim();
      if (!t || LEAD_HEAD.test(t) || (t.length <= 12 && /[:：]$/.test(t))) continue;
      if (t.charAt(0) === "{" && !depth) {
        var obj = parseSummaryJson(lines.slice(i).join("\n"));
        if (obj && obj.__raw) return leadFromText(obj.__raw, 1);
        if (obj && arr(obj.conclusion).length) return leadFromText(arr(obj.conclusion)[0], 1);
      }
      return t.replace(/^(一句话结论|结论)[:：]\s*/, "");
    }
    return "";
  }

  function resultLead(rec) {
    var body = recHtml(rec);
    var key = rec.id + ":" + body.length;
    if (leadCache[key] != null) return leadCache[key];
    var box = document.createElement("div");
    box.innerHTML = body;
    box.querySelectorAll(".sec-h, .blk-head, h1, h2, h3, h4, h5, h6, .grp-tog, .li-why, .dtag").forEach(function (n) { n.remove(); });
    // 块级元素和换行转成换行符，textContent 才能按行切开
    box.querySelectorAll("br").forEach(function (n) { n.replaceWith("\n"); });
    box.querySelectorAll("p, div, li, section, blockquote").forEach(function (n) { n.append("\n"); });
    var text = leadFromText(box.textContent, 0) ||
      ((rec.hm || "") + " · " + (rec.range || "总结")).replace(/^ · /, "");
    leadCache[key] = text;
    return text;
  }

  /* 一张记录卡片。
     rec 为空时是空状态（只有标题，正文放 extra.empty）；
     extra.stream 不为空时是生成中（打字机文本，没有按钮）。 */
  function resultCard(rec, area, extra) {
    var x = extra || {};
    var streaming = x.stream != null;
    var open = area.isOpen(rec);
    var meta = streaming ? ["生成中 · 正在整理 " + selSet().size + " 条"] : (rec ? resultMeta(rec) : []);
    var acts = "";
    if (rec && !streaming) {
      acts = '<div class="res-acts">' +
        '<button class="res-act" data-ract="export" title="把这份总结导出成 HTML 文件">导出</button>' +
        (area.canDelete ? '<button class="res-act danger" data-ract="del">删除</button>' : "") +
        "</div>";
    }
    var body = "";
    if (open) {
      body = streaming ? esc(x.stream) : (rec ? recHtml(rec) : (x.empty || ""));
      body = '<div class="rc-body res-body">' + body + "</div>";
    }
    // 按钮和展开收起：默认在标题行右侧；actsBelow 时单独放一行，标题能用满整行宽度
    var ctrl = acts + '<span class="rc-tog">' + (open ? "收起 ▴" : "展开 ▾") + "</span>";
    return '<div class="rc' + (open ? " open" : "") + (area.flat ? " rc-flat" : "") +
      (area.actsBelow ? " rc-below" : "") + '"' +
      (rec ? ' data-rid="' + esc(rec.id) + '"' : "") + ">" +
      '<div class="rc-head">' +
        '<div class="rc-main">' +
          '<div class="rc-title">' + area.title(rec) + "</div>" +
          (rec && area.lead && !streaming ? '<div class="rc-lead">' + esc(resultLead(rec)) + "</div>" : "") +
          (meta.length ? '<div class="rc-meta">' + meta.map(function (m) {
            return "<span>" + esc(m) + "</span>";
          }).join("") + "</div>" : "") +
        "</div>" +
        (area.actsBelow ? "" : ctrl) +
      "</div>" +
      (area.actsBelow ? '<div class="rc-foot">' + ctrl + "</div>" : "") +
      body + "</div>";
  }

  /* 按日期分组的记录列表（历史、汇总中心共用）。box 是分页状态，还有下一页时末尾放「加载更多」。 */
  function resultList(list, area, box) {
    var html = "", last = null;
    list.forEach(function (r) {
      var k = recDayKey(r);
      if (k !== last) { html += '<div class="rc-group">' + esc(recDay(r)) + "</div>"; last = k; }
      html += resultCard(r, area);
    });
    if (box && hasNextPage(box)) {
      html += '<button type="button" class="rc-more" data-more' + (box.loading ? " disabled" : "") + ">" +
        (box.loading ? "加载中…" : "加载更多（已显示 " + list.length + " / " + box.total + "）") + "</button>";
    } else if (box && box.error) {
      html += '<div class="load-hint">加载失败 <button type="button" data-reload style="text-decoration:underline">重试</button></div>';
    }
    return html;
  }

  /* 三处的差异只在这里：标题、副标题（lead）、能否删除、按钮位置、展开状态存在哪、外观。 */
  var RESULT_AREAS = {
    latest: {
      el: "resArea", flat: true, canDelete: false,
      title: function () { return "最近一次结果"; },
      isOpen: function () { return !st.collapsed; },
      toggle: function () { setCollapsed(!st.collapsed); },
      reload: function () { if (st.current) loadLatest(st.current); },
    },
    hist: {
      el: "histBody", canDelete: true, actsBelow: true,   // 侧栏窄，按钮放下面，标题最多显示两行
      // 标题用第一句结论，一眼分得出每条讲了什么；定时任务加标签
      title: function (r) {
        return '<span class="rc-ell">' + esc(resultLead(r)) + "</span>" +
          (r.task ? '<span class="tag-sess">定时</span>' : "");
      },
      isOpen: function (r) { return !!r && st.histOpen === r.id; },
      toggle: function (rid) { st.histOpen = st.histOpen === rid ? null : rid; renderHist(); },
      more: function () { loadHist(false); },
      reload: function () { loadHist(!st.hist.items.length); },
    },
    summary: {
      el: "summaryBody", canDelete: true, lead: true,   // 跨群列表：标题是群名，下面一行是第一句结论
      title: function (r) {
        return esc(r.name || "—") +
          (r.type === "room" ? '<span class="tag-sess">群</span>' : "") +
          (r.task ? '<span class="tag-sess">定时</span>' : "");
      },
      isOpen: function (r) { return !!r && st.sumOpen === r.id; },
      toggle: function (rid) { st.sumOpen = st.sumOpen === rid ? null : rid; renderSummary(); },
      more: function () { loadSummary(false); },
      reload: function () { loadSummary(!st.sum.items.length); },
    },
  };

  /* 「重点内容」分组卡片的展开收起。用 hidden 控制显隐，收起时不占高度。 */
  function toggleGroup(head) {
    var grp = head.parentElement;
    var body = grp.querySelector(".grp-body");
    var tog = grp.querySelector(".grp-tog");
    var open = grp.classList.toggle("open");
    if (body) body.hidden = !open;
    if (tog) tog.textContent = open ? "收起 ▴" : "展开 ▾";
    head.setAttribute("aria-expanded", open ? "true" : "false");
  }

  /* 三个区域共用一套点击处理，各绑一次。
     顺序：按钮 → 正文里的分组卡片 → 正文其他位置不响应 → 标题行展开收起。 */
  function bindResultArea(area) {
    var el = $(area.el);
    if (!el) return;
    el.addEventListener("click", function (e) {
      if (e.target.closest("[data-more]")) { if (area.more) area.more(); return; }
      if (e.target.closest("[data-reload]")) { if (area.reload) area.reload(); return; }
      var card = e.target.closest(".rc");
      if (!card || !el.contains(card)) return;
      var rid = card.dataset.rid;
      var act = e.target.closest("[data-ract]");
      if (act) {
        if (act.dataset.ract === "export") exportSummary(rid);
        else if (act.dataset.ract === "del") askDeleteResult(rid);
        return;
      }
      var grpHead = e.target.closest(".grp-head");
      if (grpHead) { toggleGroup(grpHead); return; }
      if (e.target.closest(".rc-body")) return;
      if (e.target.closest(".rc-head, .rc-foot")) area.toggle(rid);
    });
  }

  function renderResult(streamText) {
    if (!st.current) return;
    var L = st.latest;
    var mine = L.sid === st.current;
    var rec = streamText != null || !mine ? null : L.rec;
    var empty = (!mine || L.loading)
      ? '<div class="empty"><div>加载中…</div></div>'
      : L.error
        ? '<div class="empty"><div>加载失败 <button type="button" data-reload style="text-decoration:underline">重试</button></div></div>'
        : '<div class="empty"><div>这个群还没有总结</div><div style="font-size:var(--fs-sm)">勾选消息后点上方生成</div></div>';
    $("resArea").innerHTML = resultCard(rec, RESULT_AREAS.latest, { stream: streamText, empty: empty });
  }

  function setCollapsed(v) {
    st.collapsed = v;
    LS.set("chatview.resultcollapsed", v ? "1" : "0");
    renderResult();
  }

  /* ================= 回复参考 =================
     结构常驻：标题、字段名、回复卡的框先在，值的位置等生成后再填。
     进 tab 不发请求 —— 用户点「生成」才花钱。
     换一个 / 换方向只重写回复，上面的判断和拆解一动不动。 */

  /* 五个方向是一条梯度：哄一下 → 先稳住 → 高情商 → 通用 → 怼死人。
     删掉了「短一点」（所有回复都被字数限制压着，没有增量）和「客气点」
     （功能被高情商覆盖，还容易滑向卑微）。 */
  var REF_DIRS = [
    { key: "eq",     name: "高情商" },
    { key: "edge",   name: "怼死人" },
    { key: "hold",   name: "先稳住" },
    { key: "soothe", name: "哄一下" }
  ];
  /* 卡片左上角的标签。不能拿按钮名去拼，否则会拼出「短一版」这种话 */
  var REF_LABEL = { base: "通用回复", eq: "高情商", edge: "怼死人", hold: "先稳住", soothe: "哄一下" };

  async function refFetch(path, body) {
    var resp = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {})
    });
    if (!resp.ok) {
      var msg = "HTTP " + resp.status;
      try { var d = await resp.json(); msg = d.detail || d.message || msg; } catch (e) {}
      throw new Error(msg);
    }
    return resp.json();
  }

  /* 标签只读：来源是会话自身（/api/sessions 下发）。
     改标签只有一个入口——群配置，这里不再挂下拉和弹层。 */
  function refTags() {
    var s = sessionById(st.current);
    return (s && Array.isArray(s.tags)) ? s.tags : [];
  }

  function refReset(sid) {
    var R = st.ref;
    R.sid = sid;
    R.data = null;
    R.cands = {};         // 方向 -> [已生成的回复...]，点哪条切哪条
    R.dir = "base";
    R.sel = 0;
    R.ts = 0;             // 这批判断是什么时候生成的
    R.total = 0;          // 生成时这个会话有多少条，用来判断之后有没有新消息
    R.error = null;
    R.empty = false;
    R.loading = false;
    R.partLoading = false;
    R.fresh = false;
  }

  /* 某个方向已经生成过的那几条。没有就现建一个空数组 */
  function refCandArr(dir) {
    var R = st.ref;
    if (!R.cands[dir]) R.cands[dir] = [];
    return R.cands[dir];
  }

  function fmtAgo(ts) {
    var m = Math.round((Date.now() - ts) / 60000);
    if (m < 1) return "刚刚生成";
    if (m < 60) return m + " 分钟前生成";
    var h = Math.round(m / 60);
    if (h < 24) return h + " 小时前生成";
    return Math.round(h / 24) + " 天前生成";
  }

  function fmtAgoShort(ts) {
    var m = Math.round((Date.now() - ts) / 60000);
    if (m < 1) return "刚刚";
    if (m < 60) return m + " 分钟前";
    var h = Math.round(m / 60);
    if (h < 24) return h + " 小时前";
    return Math.round(h / 24) + " 天前";
  }

  /* 判断是不是过期了。两个信号：放太久、或者之后对方又发了消息。
     只提示不自动清 —— 用户要的是"还在"，不是"帮我删"。 */
  function refStaleReason() {
    var R = st.ref;
    if (!R.data || !R.ts) return "";
    var now = st.total[st.current] || 0;
    if (R.total && now > R.total) {
      return "这份判断生成于 " + fmtAgoShort(R.ts) + "，之后又来了 " + (now - R.total) + " 条新消息";
    }
    if (Date.now() - R.ts > 6 * 3600 * 1000) return "这份判断生成于 " + fmtAgoShort(R.ts);
    return "";
  }

  /* 从后端取回上次生成的那份。切会话、刷新页面都走这里 */
  async function loadRefState(sid) {
    var R = st.ref;
    if (R.stateLoading) return;
    R.stateLoading = true;
    try {
      var resp = await fetch("/api/ref-state?sid=" + encodeURIComponent(sid));
      if (!resp.ok) return;
      var d = await resp.json();
      // 这期间用户可能切走了，或者已经点了生成 —— 都不该被旧记录覆盖
      if (st.current !== sid || R.sid !== sid) return;
      if (R.data || R.loading || R.partLoading) return;
      if (!d || !d.has) return;
      var cands = (d.cands && typeof d.cands === "object") ? d.cands : {};
      // 旧版本存的 short / polite 已经没有按钮了，恢复时回落通用，别让方向键悬空
      var dir = (typeof d.dir === "string" && REF_LABEL[d.dir] && cands[d.dir]) ? d.dir : "base";
      var arr = Array.isArray(cands[dir]) ? cands[dir] : [];
      if (!arr.length) return;
      var sel = Math.min(Math.max(0, Number(d.sel) || 0), arr.length - 1);
      R.cands = cands;
      R.dir = dir;
      R.sel = sel;
      R.ctx = Number(d.ctx) || R.ctx || 50;
      R.ts = Number(d.ts) || 0;
      R.total = Number(d.total) || 0;
      R.data = {
        verdict: d.verdict || "",
        need: d.need || "",
        mood: Array.isArray(d.mood) ? d.mood : [],
        subtext: Array.isArray(d.subtext) ? d.subtext : [],
        to: (d.to && d.to.name) ? d.to : null,
        reply: arr[sel],
      };
    } catch (e) {
      /* 取不到就当没生成过，不打扰用户 */
    } finally {
      R.stateLoading = false;
      if (R.sid === sid) renderRef();
    }
  }

  /* 结果落盘。连点候选时不必每点一次都写盘，攒 250ms 再发 */
  var refSaveTimer = null;
  function saveRefState() {
    var R = st.ref;
    if (!R.sid || !R.data) return;
    clearTimeout(refSaveTimer);
    refSaveTimer = setTimeout(function () {
      var body = {
        sid: R.sid, ts: R.ts || Date.now(), ctx: R.ctx, dir: R.dir, sel: R.sel,
        total: R.total || st.total[R.sid] || 0,
        verdict: R.data.verdict || "", need: R.data.need || "",
        mood: R.data.mood || [], subtext: R.data.subtext || [],
        to: R.data.to || null, cands: R.cands,
      };
      fetch("/api/ref-state", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      }).catch(function () {});
    }, 250);
  }

  /* 参数变了（上下文条数、标签、模型），旧结果不成立，盘上那份也一起清。
     返回 promise：调用方要"清完再置空"，否则下次进入会把旧的读回来 */
  async function clearRefState(sid) {
    if (!sid) return;
    try {
      await fetch("/api/ref-state/clear", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sid: sid }),
      });
    } catch (e) { /* 清不掉也不影响当前这一屏 */ }
  }

  /* part="all"   完整生成：判断 + 拆解 + 回复（会清空候选，从通用那条重来）
     part="reply" 只重写回复：把已有的判断当既定前提带回去，新的一条追加进候选 */
  async function loadRef(opts) {
    opts = opts || {};
    var part = opts.part === "reply" ? "reply" : "all";
    var R = st.ref;
    if (!st.current) return;
    if (R.sid !== st.current) refReset(st.current);

    if (part === "reply") {
      if (R.loading || R.partLoading) return;
      // 换了方向但那个方向还没生成过时，data.reply 可能还是上一个方向的，
      // 请求失败就会「旧文案配新方向」，所以先清掉
      if (!R.data) return;
      R.partLoading = true;
    } else {
      if (R.loading) return;
      R.dir = "base";               // 重新生成 = 从通用那条重来
      R.sel = 0;
      R.loading = true;
      R.data = null;
      R.cands = {};
    }
    R.error = null;
    R.empty = false;
    renderRef();

    var arr = refCandArr(R.dir);
    var body = { session: st.current, ctx: R.ctx || 50, dir: R.dir,
                 // seed 往后推，提示词里那句「第 N 次改稿」才有意义
                 seed: part === "reply" ? arr.length : 0,
                 tags: refTags(), part: part };
    if (part === "reply") {
      body.analysis = { verdict: (R.data || {}).verdict || "", need: (R.data || {}).need || "" };
      // 已经给过的一起带回去，否则模型就在同一批说法里打转
      body.avoid = arr.map(function (c) { return c.text || ""; }).filter(Boolean);
    }
    try {
      var d = await refFetch("/api/reply-ref", body);
      if (R.sid !== st.current) return;
      if (d && d.empty) {
        R.data = null;
        R.empty = true;
      } else if (!d || !d.reply) {
        throw new Error("模型没有给出回复");
      } else if (part === "reply") {
        arr.push(d.reply);
        R.sel = arr.length - 1;
        R.data.reply = d.reply;
        R.fresh = "reply";          // 只让回复卡淡入，判断和拆解不动
        saveRefState();
      } else {
        R.data = d;
        R.cands = {};
        R.cands[R.dir] = [d.reply];
        R.sel = 0;
        R.fresh = "all";
        R.ts = Date.now();
        R.total = (typeof d.total === "number") ? d.total : (st.total[st.current] || 0);
        if (typeof d.ctx === "number") R.ctx = d.ctx;
        saveRefState();
      }
    } catch (e) {
      if (R.sid !== st.current) return;
      R.error = e.message || "生成失败";
    }
    R.loading = false;
    R.partLoading = false;
    renderRef();
  }

  /* 最新一条消息的时间，顶部一行要显示。
     只从已加载的消息里取（30 条够用），不为这个再发一次请求。 */
  function refLatest() {
    var list = st.msgs[st.current] || [];
    for (var i = list.length - 1; i >= 0; i--) {
      if (list[i] && list[i].seq) {
        var d = new Date(list[i].seq);
        var n = new Date();
        var hm = pad(d.getHours()) + ":" + pad(d.getMinutes());
        return d.toDateString() === n.toDateString()
          ? hm : (d.getMonth() + 1) + "-" + pad(d.getDate()) + " " + hm;
      }
    }
    return "";
  }

  function refTopHTML() {
    var R = st.ref;
    var tags = refTags();
    var chips = tags.length
      ? tags.map(function (t) { return '<span class="ref-tag">' + esc(t) + "</span>"; }).join("")
      : '<span class="ref-tag none">未打标签</span>';
    var bits = [];
    var t = refLatest();
    if (t) bits.push("最新 <b>" + esc(t) + "</b>");
    if (typeof st.total[st.current] === "number") bits.push("共 " + st.total[st.current] + " 条");
    // 恢复出来的结果不是刚生成的，得让人知道这是什么时候的判断
    if (R.ts) bits.push(esc(fmtAgo(R.ts)));
    var sel = '<select class="ref-sel" id="refCtx">' + [20, 50, 100].map(function (v) {
      return '<option value="' + v + '"' + ((R.ctx || 50) === v ? " selected" : "") + ">" + v + "</option>";
    }).join("") + "</select>";
    return '<span class="ref-tags">' + chips + "</span>" +
      '<span class="ref-meta">' + bits.join(" · ") + "</span>" +
      '<span class="ref-acts">读最近 ' + sel + " 条" +
      (R.data ? '<button class="ref-regen" id="refRegen" type="button">重新生成</button>' : "") +
      "</span>";
  }

  /* 具体事实留空的地方（[待填:明天上午]）高亮出来。
     复制时占位符保留，提醒用户自己填 —— 编一个时间发出去比不回复更糟。 */
  function fillize(t) {
    return esc(t).replace(/\[待填[:：]\s*([^\]]+)\]/g, function (m, p) {
      return '<span class="fill">' + p + "</span>";
    });
  }

  function refSk(w) { return '<i class="ref-line" style="width:' + (w || "100%") + '"></i>'; }
  function refWait(text) { return '<span class="ref-wait">' + esc(text) + "</span>"; }

  function refBodyHTML() {
    var R = st.ref;
    var d = R.data;
    var has = !!d;
    var busy = R.loading && !has;      // 整块还没有，正在生成
    var rbusy = R.partLoading && has;  // 只有回复在重写
    /* 淡入分两种。all = 刚生成一批，六块一起淡；reply = 只换了回复那条，
       上面的判断和拆解一个字都没动 —— 不能跟着闪，否则看着像重算了一遍。

       注意：这里返回的是整段 class 属性，必须把原类名一起带进去。
       以前写成 '<p class="verdict"' + fx() 会拼出两个 class 属性，
       浏览器只认第一个，动画从来没生效过；反而是没有原类名的 dd 在闪 ——
       用户看到的「拆解跟着刷新」就是这么来的。 */
    function fx(ms, base) {
      var on = R.fresh === "all";
      if (!on && !base) return "";
      return ' class="' + (base || "") + (on ? " fade" : "") + '"' +
        (on ? ' style="animation-delay:' + ms + 'ms"' : "");
    }
    function fxR(ms, base) {
      var on = !!R.fresh;
      if (!on && !base) return "";
      return ' class="' + (base || "") + (on ? " fade" : "") + '"' +
        (on ? ' style="animation-delay:' + ms + 'ms"' : "");
    }
    var idleHint = R.empty ? "—" : "待生成";
    var why = has ? refStaleReason() : "";
    var staleHTML = why
      ? '<div class="ref-stale">' + esc(why) + "，建议重新生成</div>"
      : "";

    /* 局面判断 */
    var verdict;
    if (has) {
      verdict = '<p' + fx(0, "verdict") + ">" + fillize(d.verdict || "—") + "</p>";
    } else if (busy) {
      verdict = '<p class="verdict">' + refSk("100%") + refSk("91%") + refSk("52%") + "</p>";
    } else if (R.error) {
      verdict = '<p class="verdict"><span class="ref-err">' + esc(R.error) + "</span></p>";
    } else if (R.empty) {
      verdict = '<p class="verdict">' + refWait("这个会话还没有对方发来的消息，等他开口再来") + "</p>";
    } else {
      verdict = '<p class="verdict">' + refWait("点下面的「生成」，先读最近 " + (R.ctx || 50) + " 条再判断") + "</p>";
    }

    /* 三行拆解 */
    var need = has ? esc(d.need || "—") : (busy ? refSk("76%") : refWait(idleHint));
    var moodHTML = (has && (d.mood || []).length)
      ? '<span class="mood">' + d.mood.map(function (m, i, a) {
          return '<i class="' + (i === a.length - 1 ? "cur" : "") + '">' + esc(m.label) + "</i>" +
            (i === a.length - 1 ? "" : "<s>›</s>");
        }).join("") + "</span>"
      : "—";
    var mood = has ? moodHTML : (busy ? refSk("58%") : refWait(idleHint));
    var subHTML = (has && (d.subtext || []).length)
      ? '<ul class="sub-list">' + d.subtext.map(function (x) {
          return "<li>" + esc(x) + "</li>";
        }).join("") + "</ul>"
      : (has ? '<span class="dim">无明显潜台词</span>' : "");
    var sub = has ? subHTML : (busy ? refSk("70%") : refWait(idleHint));

    /* 回复卡 */
    var reply = (d && d.reply) || {};
    var arr = refCandArr(R.dir);
    var to = (d && d.to && d.to.name)
      ? '<span class="ans-to">回 ' + (d.to.group ? "@" : "") + esc(d.to.name) + "</span>" : "";
    var ansBody;
    if (has && !rbusy) {
      ansBody = '<p' + fxR(200, "ans-text") + ">" + fillize(reply.text || "—") + "</p>" +
        '<div class="ans-foot">' +
          (arr.length > 1 ? '<span class="ans-idx">' + (R.sel + 1) + " / " + arr.length + "</span>" : "") +
          '<button class="ans-copy" type="button" data-refcopy>复制</button></div>';
    } else if (rbusy) {
      ansBody = '<p class="ans-text">' + refSk("100%") + refSk("84%") + "</p>" +
        '<div class="ans-foot"><button class="ans-copy" type="button" disabled>复制</button></div>';
    } else if (busy) {
      ansBody = '<p class="ans-text">' + refSk("100%") + refSk("88%") + "</p>" +
        '<div class="ans-foot"><button class="ans-copy" type="button" disabled>复制</button></div>';
    } else {
      ansBody = '<p class="ans-text">' + refWait(R.empty ? "—" : "待生成") + "</p>" +
        '<div class="ans-foot"><button class="ans-copy" type="button" disabled>复制</button></div>';
    }

    /* 生成过的都列在下面，最新的排最上面 —— 刚生成的那条就该在手边，
       不用滚到底去找。序号还是按生成顺序（① 最早），只是显示顺序倒过来 */
    var candsHTML = arr.length > 1
      ? '<div class="cands">' +
          '<div class="cands-h">已生成 ' + arr.length + " 条" + (rbusy ? "，正在生成下一条…" : "") + "</div>" +
          arr.map(function (c, i) { return i; }).reverse().map(function (i) {
            return '<button class="cand' + (i === R.sel ? " on" : "") + '" type="button" data-cand="' + i + '">' +
              "<i>" + (i + 1) + "</i><span>" + esc(arr[i].text || "") + "</span></button>";
          }).join("") +
        "</div>"
      : "";

    /* 还没生成：给一个主按钮；生成过：换成方向键 */
    var tail;
    if (!has) {
      tail = '<button class="ref-gen" type="button" data-refgen' + (busy ? " disabled" : "") + ">" +
        (busy ? "生成中…" : (R.error ? "重试生成" : "生成回复参考")) + "</button>";
    } else {
      tail = '<div class="dirs">' +
        '<button class="dir ghost" type="button" data-refagain' + (rbusy ? " disabled" : "") + ">↻ 换一个</button>" +
        '<span class="dir-sep"></span>' +
        // 指到别的方向之后还能退回最初那条，否则「通用」就成了回不去的地方
        '<button class="dir' + (R.dir === "base" ? " on" : "") + '" type="button" data-refdir="base"' + (rbusy ? " disabled" : "") + ">通用</button>" +
        REF_DIRS.map(function (x) {
          return '<button class="dir' + (R.dir === x.key ? " on" : "") + '" type="button" data-refdir="' + x.key + '"' +
            (rbusy ? " disabled" : "") + ">" + x.name + "</button>";
        }).join("") +
        "</div>";
    }

    return staleHTML +
      '<div class="an-title">局面判断</div>' + verdict +
      '<div class="an-title">拆解</div>' +
      '<dl class="kv">' +
        "<div><dt>对方诉求</dt><dd" + fx(80) + ">" + need + "</dd></div>" +
        "<div><dt>情绪走势</dt><dd" + fx(130) + ">" + mood + "</dd></div>" +
        "<div><dt>潜台词</dt><dd" + fx(180) + ">" + sub + "</dd></div>" +
      "</dl>" +
      '<div class="answer">' +
        '<div class="ans-head"><span class="ans-label">' + (REF_LABEL[R.dir] || "通用回复") + "</span>" + to + "</div>" +
        ansBody +
      "</div>" + tail + candsHTML;
  }

  function renderRef() {
    var top = $("refTop"), body = $("refBody");
    if (!top || !body) return;
    if (st.current && st.ref.sid !== st.current) {
      refReset(st.current);
      // 上次生成的那份从后端拿回来 —— 不然一切换会话就什么都没了
      loadRefState(st.current);
    }
    var keep = body.scrollTop;
    top.innerHTML = refTopHTML();
    body.innerHTML = refBodyHTML();
    body.scrollTop = keep;
    st.ref.fresh = false;    // 淡入只给刚到的这一批

    var sel = $("refCtx");
    if (sel) sel.addEventListener("change", function () {
      st.ref.ctx = Number(sel.value) || 50;
      // 参数变了，旧结果不成立：退回空态，等用户再点生成，不自动重跑
      refReset(st.current);
      clearRefState(st.current);   // 盘上那份也一起清，切回来不能又是旧的
      renderRef();
      toast("上下文改成 " + st.ref.ctx + " 条，点生成重新判断");
    });

    var gen = body.querySelector("[data-refgen]");
    if (gen) gen.addEventListener("click", function () { loadRef({ part: "all" }); });

    var regen = $("refRegen");
    if (regen) regen.addEventListener("click", function () { loadRef({ part: "all" }); });

    var copy = body.querySelector("[data-refcopy]");
    if (copy) copy.addEventListener("click", function () {
      var text = ((st.ref.data || {}).reply || {}).text || "";
      if (!text) return;
      refCopy(text.replace(/\[待填[:：]\s*([^\]]+)\]/g, "[$1]"));
      var n = (text.match(/\[待填[:：][^\]]*\]/g) || []).length;
      toast(n ? "已复制 · 还有 " + n + " 处待填，别忘了改" : "已复制，去微信粘贴");
    });

    var again = body.querySelector("[data-refagain]");
    if (again) again.addEventListener("click", function () {
      if (st.ref.loading || st.ref.partLoading) return;
      // 每次都真生成新的一条，追加进候选，旧的留在下面随时能点回去
      loadRef({ part: "reply" });
    });

    Array.prototype.forEach.call(body.querySelectorAll("[data-refdir]"), function (b) {
      b.addEventListener("click", function () {
        if (st.ref.loading || st.ref.partLoading) return;
        var d = b.dataset.refdir;
        if (d === st.ref.dir) return;
        st.ref.dir = d;
        var arr = st.ref.cands[d] || [];
        if (arr.length) {
          // 这个方向生成过：直接切回最后那条，不花钱
          st.ref.sel = arr.length - 1;
          st.ref.data.reply = arr[st.ref.sel];
          st.ref.fresh = "reply";
          saveRefState();
          renderRef();
        } else {
          st.ref.sel = 0;
          st.ref.data.reply = null;   // 别让上一个方向的话顶着新方向的名字
          loadRef({ part: "reply" });
        }
      });
    });

    Array.prototype.forEach.call(body.querySelectorAll("[data-cand]"), function (b) {
      b.addEventListener("click", function () {
        if (st.ref.loading || st.ref.partLoading) return;
        var i = Number(b.dataset.cand);
        var list = st.ref.cands[st.ref.dir] || [];
        if (!list[i] || i === st.ref.sel) return;
        st.ref.sel = i;
        st.ref.data.reply = list[i];
        st.ref.fresh = "reply";
        saveRefState();
        renderRef();
      });
    });
  }

  function refCopy(text) {
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).catch(function () { refCopyFallback(text); });
    } else {
      refCopyFallback(text);
    }
  }
  function refCopyFallback(text) {
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand("copy"); } catch (e) {}
    document.body.removeChild(ta);
  }

  /* ================= 标签词库 =================
     候选词是用户自己攒的，不是固定六选一。
     会话挂了哪几个标签看 s.tags，改只走群配置。 */

  var tagCache = null;

  async function loadTags(force) {
    if (tagCache && !force) return tagCache;
    try {
      var d = await readAPI("/api/tags");
      tagCache = Array.isArray(d.items) ? d.items : [];
    } catch (e) {
      tagCache = tagCache || [];
    }
    return tagCache;
  }

  /* ================= 标签 / 视图 ================= */
  /* 历史态：不是第三个 tab，是「汇总日报」这一屏的第二种样子。
     进：筛选行 / 已选统计 / 生成按钮 / 最近一次结果 全藏，露出「‹ 返回 + 历史记录 + 计数」；
     出：反过来。tab 栏的高亮始终停在「汇总日报」—— 用户没离开这一屏，只是点了行里的历史。
     force 用于换 tab / 换群时无条件回到默认视图（这两件事不该记住上次停在历史）。 */
  function setHistMode(on, force) {
    var v = !!on;
    if (st.histMode === v && !force) return;
    var entering = v && !st.histMode;   // 先从「不在历史」到「在历史」这一步，才需要重置
    st.histMode = v;
    $("timeRow").hidden = v;
    $("statRow").hidden = v;
    $("genBtn").hidden = v;
    $("resArea").hidden = v;
    $("histTop").hidden = !v;
    $("histSearch").hidden = !v;
    $("histBody").hidden = !v;
    /* 每次进历史都从干净状态开始：清掉上回的搜索词。
       这是用户确认过的「不记忆历史态」—— 上次搜了什么、翻到第几页都不带过来，
       免得进去看见只有两条、还以为是数据丢了。 */
    if (entering) {
      st.hist.kw = "";
      st.hist.day = "";
      var q = $("histQ");
      if (q) q.value = "";
      updateHistDay();
      closeHistCal();
    }
    if (v && st.current) loadHist(true);
  }

  function switchTab(name) {
    st.tab = name;
    var tabs = document.querySelectorAll(".ops-head .tab");
    Array.prototype.forEach.call(tabs, function (t) { t.classList.toggle("on", t.dataset.tab === name); });
    $("pickPane").hidden = name !== "pick";
    $("cfgPane").hidden = name !== "cfg";
    $("refPane").hidden = name !== "ref";
    var tabsBox = document.querySelector(".ops-head .tabs");
    if (tabsBox) tabsBox.style.visibility = name === "cfg" ? "hidden" : "visible";
    setHistMode(false, true);
    if (name === "cfg") fillCfg();
    // 切到回复参考只画骨架，不发请求 —— 用户点了「生成」才花钱
    if (name === "ref") renderRef();
  }

  /* 设置页里高亮当前选中的主题按钮。 */
  function markThemePick() {
    var cur = document.documentElement.dataset.theme === "dark" ? "dark" : "light";
    document.querySelectorAll("[data-theme-pick]").forEach(function (b) {
      b.classList.toggle("on", b.dataset.themePick === cur);
    });
  }

  /* ================= 提示词预制模板 =================
     两处输入框（全局 / 单群）共用一套浮层，选完直接填入当前编辑的那个。
     模板放后端 ai.PROMPT_PRESETS，前端只负责展示。 */

  var presetCache = null;

  async function loadPresets() {
    if (presetCache) return presetCache;
    try {
      presetCache = await readAPI("/api/ai/prompt-presets");
      return presetCache;
    } catch (e) {
      return [];
    }
  }

  async function showPresetPop(anchorBtn) {
    closePresetPop();
    var data = await loadPresets();
    var items = (data && data.items) || [];
    var targetId = anchorBtn.dataset.presetFor;
    if (!items.length) { toast("模板加载失败"); return; }

    var pop = document.createElement("div");
    pop.className = "preset-pop";
    pop.id = "presetPop";
    pop.innerHTML = '<div class="pp-head">预制模板 · 点一下套用</div>' +
      items.map(function (it, i) {
        return '<button class="pp-item" data-pi="' + i + '">' +
          '<span class="pp-label">' + esc(it.label) + "</span>" +
          '<span class="pp-desc">' + esc(it.desc) + "</span></button>";
      }).join("");

    document.body.appendChild(pop);
    // 贴着按钮下方，别越过窗口
    var r = anchorBtn.getBoundingClientRect();
    var pr = pop.getBoundingClientRect();
    var left = Math.min(r.left, window.innerWidth - pr.width - 12);
    var top = r.bottom + 6;
    if (top + pr.height > window.innerHeight - 12) top = r.top - pr.height - 6;
    pop.style.left = Math.max(12, left) + "px";
    pop.style.top = Math.max(12, top) + "px";

    pop.addEventListener("click", function (e) {
      e.stopPropagation();
      var b = e.target.closest("[data-pi]");
      if (!b) return;
      var it = items[Number(b.dataset.pi)];
      var ta = $(targetId);
      if (ta && it) {
        // 覆盖而不是追加 —— 模板是一整套写法，拼接会互相打架
        ta.value = it.text;
        ta.dispatchEvent(new Event("input", { bubbles: true }));
        toast("已套用「" + it.label + "」，原有内容已被替换");
      }
      closePresetPop();
    });

    setTimeout(function () {
      document.addEventListener("click", closePresetPop, { once: true });
    }, 0);
  }

  function closePresetPop() {
    var p = document.getElementById("presetPop");
    if (p) p.remove();
  }

  function setView(v) {
    st.view = v;
    $("workspace").hidden = v !== "chat";
    $("summaryPage").hidden = v !== "summary";
    $("settingsPage").hidden = v !== "settings";
    $("navSummary").classList.toggle("on", v === "summary");
    $("navSettings").classList.toggle("on", v === "settings");
    if (v === "summary") showSummaryTab();
    if (v === "settings") fillGlobalCfg();
    renderSessions();
  }

  async function selectSession(sid) {
    var session = sessionById(sid);
    if (!session) return;
    st.current = sid;
    st.sel[sid] = st.sel[sid] || new Set();
    st.range[sid] = st.range[sid] || null;
    st.loading = true;
    st.pageError = false;
    st.hasMore = false;
    st.nextBefore = null;
    st.histOpen = null;
    loadLatest(sid);

    $("chatTitle").textContent = session.name;
    $("chatSub").textContent = (session.type === "room" && session.members ? session.members + " 位成员 · " : "") + "只读";
    setView("chat");
    // 正在用回复参考的话，切会话后继续停在回复参考；否则回到「选择」
    switchTab(st.tab === "ref" ? "ref" : "pick");
    $("chatBody").innerHTML = '<div class="load-hint">加载中…</div>';
    renderSessions();

    var hash = "#session=" + encodeURIComponent(sid);
    if (location.hash !== hash) { try { history.replaceState(null, "", hash); } catch (e) {} }
    $("app").classList.add("mobile-chat");

    var res;
    try {
      res = await fetchPage(sid, null);
    } catch (error) {
      if (st.current !== sid) return;
      st.loading = false;
      $("chatBody").innerHTML = '<div class="load-hint">消息加载失败 <button type="button" data-retry="messages" style="text-decoration:underline">重试</button></div>';
      return;
    }
    if (st.current !== sid) return;
    st.msgs[sid] = res.items.slice();
    st.hasMore = res.hasMore;
    st.nextBefore = res.nextBefore;
    if (typeof res.total === "number") st.total[sid] = res.total;
    st.loading = false;
    renderChat();
    renderTimeRow();
    renderResult();
    // 消息到了才有「最新 xx:xx · 共 N 条」和过期判断，回复参考顶部要重画一次
    if (st.tab === "ref") renderRef();
    $("chatBody").scrollTop = $("chatBody").scrollHeight;
  }

  async function loadMore() {
    if (st.loading || !st.hasMore || !st.current) return;
    var sid = st.current;
    var before = st.nextBefore;
    if (before == null) return;
    st.loading = true;
    var res;
    try {
      res = await fetchPage(sid, before);
    } catch (error) {
      if (st.current !== sid) return;
      st.loading = false;
      st.pageError = true;
      renderChat();
      return;
    }
    if (st.current !== sid) return;
    var scrollEl = $("chatBody");
    var prevH = scrollEl.scrollHeight, prevTop = scrollEl.scrollTop;
    if (res.items.length) st.msgs[sid] = res.items.concat(st.msgs[sid]);
    st.hasMore = res.hasMore;
    st.nextBefore = res.nextBefore;
    if (typeof res.total === "number") st.total[sid] = res.total;
    st.loading = false;
    st.pageError = false;
    renderChat();
    scrollEl.scrollTop = scrollEl.scrollHeight - prevH + prevTop;
  }

  /* ================= 历史（就地展开） ================= */
  /* ===== 历史里的日期筛选 =====
     和消息那边的 drawCal 是两套，没有合并：
       - 那边点某天是「筛消息」，状态存 st.range[sid]；这边是「筛生成记录」，状态存 st.hist.day
       - 那边要问 /api/activedays 给有消息的天打圆点；历史记录没有这个接口，
         也没必要（用户确认过不标圆点），日历干净一点反而好选
     复用同一套 .cal-pop 样式，id 和数据各走各的。 */
  function closeHistCal() { var p = $("histCalPop"); if (p) p.remove(); }

  function updateHistDay() {
    var b = $("histDayBtn"), l = $("histDayLabel");
    if (!b || !l) return;
    var has = !!st.hist.day;
    b.classList.toggle("on", has);
    l.textContent = has ? fmtDayStr(st.hist.day) : "日期";
    b.title = has ? "已选 " + fmtDayStr(st.hist.day) + "，点开可换或清除" : "按日期筛选";
  }

  function drawHistCal(anchor) {
    closeHistCal();
    closeCal();   // 两个日历不会同时开
    var m = st.histCalMonth || new Date();
    var y = m.getFullYear(), mo = m.getMonth();
    var startPad = new Date(y, mo, 1).getDay();
    var days = new Date(y, mo + 1, 0).getDate();
    var cells = "", i;
    for (i = 0; i < startPad; i++) cells += '<div class="cal-d off"></div>';
    var now = new Date();
    for (var d = 1; d <= days; d++) {
      var dk = y + "-" + pad(mo + 1) + "-" + pad(d), cls = "cal-d";
      if (now.getFullYear() === y && now.getMonth() === mo && now.getDate() === d) cls += " today";
      if (st.hist.day === dk) cls += " sel";
      cells += '<div class="' + cls + '" data-hday="' + dk + '">' + d + "</div>";
    }
    var pop = document.createElement("div");
    pop.className = "cal-pop"; pop.id = "histCalPop";
    var opsRect = $("ops").getBoundingClientRect();
    pop.style.top = (anchor.getBoundingClientRect().bottom - opsRect.top + 6) + "px";
    pop.style.right = "14px";
    pop.innerHTML = '<div class="cal-head"><button class="cal-nav" data-hcal="-1">‹</button>' +
      '<div class="cal-title">' + y + " 年 " + (mo + 1) + " 月</div>" +
      '<button class="cal-nav" data-hcal="1">›</button></div>' +
      '<div class="cal-grid">' + ["日", "一", "二", "三", "四", "五", "六"].map(function (w) {
        return '<div class="cal-wd">' + w + "</div>";
      }).join("") + cells + "</div>" +
      (st.hist.day ? '<button class="cal-clear" data-hclear>清除日期</button>' : "");
    $("ops").appendChild(pop);
    pop.addEventListener("click", function (ev) {
      ev.stopPropagation();
      var nav = ev.target.closest("[data-hcal]");
      if (nav) { st.histCalMonth = new Date(y, mo + Number(nav.dataset.hcal), 1); drawHistCal(anchor); return; }
      if (ev.target.closest("[data-hclear]")) {
        st.hist.day = ""; updateHistDay(); closeHistCal(); loadHist(true); return;
      }
      var dn = ev.target.closest("[data-hday]");
      if (dn) { st.hist.day = dn.dataset.hday; updateHistDay(); closeHistCal(); loadHist(true); }
    });
  }

  function renderHist() {
    var h = st.hist;
    if (h.sid !== st.current) return;
    var filtering = !!(h.kw || h.day);
    var hint = h.loading && h.resetting ? "加载中…"
      : (filtering ? "命中 " + h.total + " 份" : "共 " + h.total + " 份");
    var cnt = $("histCount");
    if (cnt) cnt.textContent = hint;
    /* 搜索框写在 index.html 里（不随列表重绘），所以不再需要「接回焦点和光标」那一套。
       只有一种情况要主动同步：换群时 h.kw 被清空，框里还留着上个群的关键词 ——
       正在输入时不动它，否则刚敲的字会被抹掉。 */
    var q = $("histQ");
    if (q && document.activeElement !== q && q.value !== h.kw) q.value = h.kw;
    // 空态分三种：这天没有、词没有匹配、这个群还没有 —— 说清楚是哪一种，别都写「没有匹配」
    var empty = h.kw && h.day ? fmtDayStr(h.day) + " 里没有匹配的记录"
      : h.kw ? "没有匹配的记录"
        : h.day ? fmtDayStr(h.day) + " 没有生成记录"
          : '这个群还没有总结<br><span style="font-size:var(--fs-sm)">勾选消息后点上面的生成</span>';
    $("histBody").innerHTML = h.items.length
      ? resultList(h.items, RESULT_AREAS.hist, h)
      : listHint(h, empty, "34px");
  }

  /* ================= 汇总中心 ================= */
  /* 进入汇总中心 / 切换「全部结果」「定时任务」时调用：都从接口重新取。 */
  function showSummaryTab() {
    if (st.ptab === "tasks") {
      renderTasks();
      loadTasks().then(renderTasks, function (e) { toast("读取定时任务失败：" + e.message); });
      return;
    }
    loadSummary(true);
  }

  /* 汇总中心：卡片就地展开。卡片结构和交互见 resultCard / bindResultArea。
     总数来自分页接口的 total；搜索也走接口（按会话名）。 */
  function renderSummary() {
    if (st.view !== "summary") return;
    if (st.ptab === "tasks") { renderTasks(); return; }
    var s = st.sum;
    // 重绘会替换搜索框：保留正在输入的内容和光标
    var box = $("sumQ");
    var focused = !!box && document.activeElement === box;
    var typed = box ? box.value : s.q;
    var caret = focused ? box.selectionStart : null;
    var hint = s.loading && s.resetting ? "加载中…" : (s.q ? "搜到 " + s.total + " 份" : "共 " + s.total + " 份");
    var html = '<div class="sum-toolbar"><input class="sum-search" id="sumQ" placeholder="搜索会话名" maxlength="100" value="' + esc(typed) + '">' +
      '<span class="sum-hint">' + hint + "</span></div>";
    html += s.items.length
      ? resultList(s.items, RESULT_AREAS.summary, s)
      : listHint(s, s.q ? "没有匹配的结果"
        : '还没有生成结果<br><span style="font-size:var(--fs-sm)">在右侧勾选消息后点击生成</span>', "50px");
    $("summaryBody").innerHTML = html;
    if (focused) {
      var q = $("sumQ");
      q.focus();
      try { q.setSelectionRange(caret, caret); } catch (e) {}
    }
  }

  function renderTasks() {
    if (st.view !== "summary" || st.ptab !== "tasks") return;
    var html = '<div class="sum-toolbar"><span class="sum-hint">每个群一条任务。在会话右侧的「本群配置」里打开「每天自动整理」即可新建</span></div>';
    if (!st.tasks.length) {
      html += '<div class="load-hint" style="padding:30px 0;line-height:1.9">暂无定时任务<br>' +
        '<span style="font-size:var(--fs-sm)">打开一个群 → 右上角 ⚙ 本群配置 → 打开「每天自动整理」</span></div>';
    }
    st.tasks.forEach(function (t) {
      var running = st.taskRunning === t.id;
      html += '<div class="task"><div class="t-main">' +
        '<div class="t-t">' + esc(t.name) +
          '<span class="tag-sess">' + esc(t.time) + "</span>" +
          (t.on ? "" : '<span class="tag-sess">已暂停</span>') + "</div>" +
        '<div class="t-s">' + esc(t.range) + " · " + esc(lastRunText(t)) + "</div></div>" +
        '<div class="t-act"><button class="mini-btn" data-run="' + esc(t.id) + '"' +
          (st.taskRunning ? " disabled" : "") + ">" + (running ? "执行中…" : "立即执行") + "</button>" +
        '<label class="sw sm" title="' + (t.on ? "暂停" : "启用") + '"><input type="checkbox" data-tog="' + esc(t.id) + '"' +
          (t.on ? " checked" : "") + '><i></i></label></div></div>';
    });
    $("summaryBody").innerHTML = html;
  }

  /* ================= 配置页 ================= */
  /* ================= 群配置 =================
     语义：打开面板显示「实际生效值」（群配置有就用群的，没有就全局）。
     动了任何一项 → 整组固化成这个群的快照 → 之后改全局不影响它。
     用户不需要知道值从哪来，所以界面上不做任何「已自定义」提示。 */
  var gcfgState = { own: null, effective: null };

  async function cfgFetch(path, body) {
    var opt = body === undefined ? { cache: "no-store" } : {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    };
    var resp = await fetch(path, opt);
    if (!resp.ok) {
      var msg = "HTTP " + resp.status;
      try { var d = await resp.json(); msg = d.detail || d.message || msg; } catch (e) {}
      throw new Error(msg);
    }
    return resp.json();
  }

  /* 打开面板：拉生效值 + 填控件 */

  /* 标签：多选。写的是「这个会话是什么」（客户 + 价格敏感 + 老客户），
     不是单选的关系下拉，所以点一下加进去、再点一下拿掉。
     候选词来自用户自己的标签库（可加），已选但不在库里的也照样显示。 */
  var cfgTagsCur = [];

  async function renderCfgTags() {
    var box = $("cfgTags");
    if (!box) return;
    var items = await loadTags();
    var list = items.slice();
    cfgTagsCur.forEach(function (t) { if (list.indexOf(t) < 0) list.unshift(t); });
    box.innerHTML = list.map(function (t) {
      return '<button type="button" class="tg' + (cfgTagsCur.indexOf(t) >= 0 ? " on" : "") +
        '" data-cfgtag="' + esc(t) + '">' + esc(t) + "</button>";
    }).join("") + '<button type="button" class="tg tg-add" data-tagadd>＋ 新增</button>';

    Array.prototype.forEach.call(box.querySelectorAll("[data-cfgtag]"), function (b) {
      b.addEventListener("click", function () {
        var t = b.dataset.cfgtag;
        var i = cfgTagsCur.indexOf(t);
        if (i >= 0) cfgTagsCur.splice(i, 1);
        else {
          if (cfgTagsCur.length >= 8) { toast("最多 8 个标签"); return; }
          cfgTagsCur.push(t);
        }
        renderCfgTags();
      });
    });
    var add = box.querySelector("[data-tagadd]");
    if (add) add.addEventListener("click", async function () {
      var name = await dlgPrompt({
        title: "新建标签",
        body: "给这类人或群起个名字，比如「物业」「价格敏感」。以后所有会话都能用它。",
        placeholder: "标签名",
        okText: "添加"
      });
      if (!name) return;
      try {
        var d = await refFetch("/api/tags", { name: name });
        tagCache = Array.isArray(d.items) ? d.items : tagCache;
      } catch (e) { toast("添加失败：" + e.message); return; }
      if (cfgTagsCur.indexOf(name) < 0 && cfgTagsCur.length < 8) cfgTagsCur.push(name);
      renderCfgTags();
      toast("已加标签「" + name + "」，点保存生效");
    });
  }

  async function fillCfg() {
    if (!st.current) return;
    var s = sessionById(st.current);
    $("cfgTitle").textContent = s ? s.name : "本群配置";
    try {
      var d = await cfgFetch("/api/group-config?sid=" + encodeURIComponent(st.current));
      gcfgState.own = d.own;
      gcfgState.effective = d.effective;
      applyGroupCfg(st.current, d.effective);
    } catch (e) {
      toast("读配置失败：" + e.message);
      return;
    }
    var eff = gcfgState.effective;
    Array.prototype.forEach.call(document.querySelectorAll(".cfg-sw"), function (el) {
      el.checked = !!eff[el.dataset.k];
    });
    $("cfgWords").value = (eff.wordList || []).join(" ");
    $("cfgSchedOn").checked = !!eff.schedOn;
    $("cfgSchedTime").value = eff.schedTime || "23:30";
    $("cfgSchedRange").value = eff.schedRange || "当天 00:00 至今";
    cfgTagsCur = (eff.tags || []).slice();
    renderCfgTags();
    // 上次运行记在定时任务上（后端调度器写），不在群配置里，每次打开面板现取
    $("cfgSchedLast").textContent = "上次运行：…";
    var sidNow = st.current;
    loadTasks().then(function (list) {
      if (st.current !== sidNow) return;
      $("cfgSchedLast").textContent = lastRunText(list.find(function (t) { return t.id === "task_" + sidNow; }));
    }, function () {
      $("cfgSchedLast").textContent = "上次运行：读取失败";
    });
    cfgFillSelects(eff);
  }

  /* 提示词/模型下拉，用全局那两份列表填充 */
  async function cfgFillSelects(eff) {
    var ps = $("cfgPromptSel"), ms = $("cfgModelSel");
    if (ps) {
      try {
        var pd = await pmFetch("/api/prompts");
        ps.innerHTML = (pd.items || []).map(function (it) {
          var on = it.id === eff.promptId ? " selected" : "";
          return '<option value="' + esc(it.id) + '"' + on + ">" + esc(it.label) + "</option>";
        }).join("");
        if (!ps.options.length) ps.innerHTML = '<option value="">（无可用提示词）</option>';
      } catch (e) { ps.innerHTML = '<option value="">加载失败</option>'; }
    }
    if (ms) {
      try {
        var md = await mmFetch("/api/models");
        ms.innerHTML = (md.models || []).map(function (m) {
          var on = m.id === eff.modelId ? " selected" : "";
          return '<option value="' + esc(m.id) + '"' + on + ">" + esc(m.name) + "</option>";
        }).join("");
        if (!ms.options.length) ms.innerHTML = '<option value="">（无可用模型）</option>';
      } catch (e) { ms.innerHTML = '<option value="">加载失败</option>'; }
    }
  }

  /* 收集面板上的值 */
  function cfgValues() {
    var v = {
      schedOn: $("cfgSchedOn").checked,
      schedTime: $("cfgSchedTime").value,
      schedRange: $("cfgSchedRange").value,
      promptId: $("cfgPromptSel") ? $("cfgPromptSel").value : "",
      modelId: $("cfgModelSel") ? $("cfgModelSel").value : "",
      tags: cfgTagsCur.slice(),
      wordList: $("cfgWords").value.split(/[\s,，\n]+/).filter(Boolean),
    };
    Array.prototype.forEach.call(document.querySelectorAll(".cfg-sw"), function (el) {
      v[el.dataset.k] = el.checked;
    });
    return v;
  }

  async function cfgSaveAll(quiet) {
    if (!st.current) return false;
    try {
      var vals = cfgValues();
      var d = await cfgFetch("/api/group-config", Object.assign({ sid: st.current }, vals));
      gcfgState.own = d.own;
      applyGroupCfg(st.current, vals);   // 定时任务由后端在保存时同步，这里只更新本地缓存
      // 侧栏的标签跟着变，不用重新拉整个会话列表
      var cur = sessionById(st.current);
      if (cur) cur.tags = vals.tags.slice();
      renderSessions();
      // 标签/模型/提示词都可能变，缓存的回复参考已经不成立了，下次进 tab 重新生成
      // 标签/模型/提示词都可能变，缓存的回复参考已经不成立了；
      // 先等盘上那份清掉再置空，否则下次进入又会把旧的读回来
      await clearRefState(st.current);
      st.ref.cands = {};
      st.ref.sel = 0;
      st.ref.sid = null;
      if (!quiet) toast("本群配置已保存");
      return true;
    } catch (e) {
      toast("保存失败：" + e.message);
      return false;
    }
  }

  /* 重置：清掉本群所有配置，回到跟随全局 */
  async function cfgResetAll() {
    if (!st.current) return;
    var ok = await dlgConfirm({
      title: "重置这个群的设置",
      body: "所有设置会变回跟随全局，你自己调过的会丢掉。",
      okText: "重置",
      danger: true,
    });
    if (!ok) return;
    try {
      await cfgFetch("/api/group-config/reset", { sid: st.current });
      toast("已重置为跟随全局");
      // 标签/模型/提示词都可能变，缓存的回复参考已经不成立了；
      // 先等盘上那份清掉再置空，否则下次进入又会把旧的读回来
      await clearRefState(st.current);
      st.ref.cands = {};
      st.ref.sel = 0;
      st.ref.sid = null;
      await fillCfg();               // 后端重置时一并删掉了这个群的定时任务
    } catch (e) { toast("重置失败：" + e.message); }
  }

  /* ===== 提示词页：模板卡片与状态同步（外层层级，供 fillGlobalCfg 调用） ===== */
  /* ===== 提示词页（单选框版） =====
     两种点击分开：
       点圆点   → 启用这个模板（立即写进配置，不用再点保存）
       点正文   → 载入右侧编辑器，查看/修改
     这样"选择"和"查看"不混淆，也不会出现「我只想看看却提示未保存」。 */
  /* ================= 提示词库 =================
     数据全在后端（config/prompts.json），前端只做展示和操作调用。
     结构：
       items    [{id, label, desc, text, builtin, edited}]
       selected 当前选中的 id
     每条有自己独立的保存值，所以"未保存"只跟当前选中那一条比，
     不存在"看看别的模板就被判为脏"的问题。 */
  var pmState = { items: [], selected: "" };
  var pmDraft = "";        // 当前编辑器的内容（草稿）

  async function pmFetch(path, body) {
    var opt = body === undefined ? { cache: "no-store" } : {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    };
    var resp = await fetch(path, opt);
    if (!resp.ok) {
      var msg = "HTTP " + resp.status;
      try { var d = await resp.json(); msg = d.detail || d.message || msg; } catch (e) {}
      throw new Error(msg);
    }
    return resp.json();
  }

  function pmApply(data) {
    if (!data || !Array.isArray(data.items)) return;
    pmState.items = data.items;
    pmState.selected = data.selected || "";
    pmRenderCards();
    // 切换后编辑器载入该提示词自己的内容
    var cur = pmState.items.find(function (x) { return x.id === pmState.selected; });
    pmDraft = cur ? cur.text : "";
    var ta = $("gPrompt");
    if (ta) ta.value = pmDraft;
    pmSync();
  }

  function pmRenderCards() {
    var box = $("pmCards");
    if (!box) return;
    if (!pmState.items.length) {
      box.innerHTML = '<div class="empty-q">加载中…</div>';
      return;
    }
    box.innerHTML = pmState.items.map(function (it) {
      var first = String(it.text || "").split(/\n/).find(function (l) { return l.trim(); }) || "";
      var preview = first.trim().slice(0, 26);
      var tags = "";
      if (it.builtin) tags += '<span class="pm-tag">系统</span>';
      if (it.edited) tags += '<span class="pm-tag edited">已改</span>';
      if (!it.builtin) tags += '<span class="pm-tag custom">自定义</span>';
      return '<div class="pm-card" data-id="' + esc(it.id) + '">' +
        '<label class="pm-radio" title="切换到这套提示词">' +
          '<input type="radio" name="pmPick"><i></i></label>' +
        '<div class="pm-body">' +
          '<div class="pm-card-t">' + esc(it.label) + tags + "</div>" +
          '<div class="pm-card-d">' + esc(it.desc || "（无说明）") + "</div>" +
          (preview ? '<div class="pm-card-p">' + esc(preview) + "…</div>" : "") +
        "</div>" +
        (!it.builtin
          ? '<button class="pm-del" data-del="' + esc(it.id) + '" title="删除">×</button>'
          : "") +
        "</div>";
    }).join("");
  }

  /* 重算界面：选中态、脏标记、字数、恢复按钮 */
  function pmSync() {
    var ta = $("gPrompt");
    var val = ta ? ta.value : pmDraft;

    var lines = val ? val.split("\n").length : 0;
    var cnt = $("pmCount");
    if (cnt) cnt.textContent = val.length + " 字 · " + lines + " 行";

    var cur = pmState.items.find(function (x) { return x.id === pmState.selected; });
    var dirty = !!cur && val !== cur.text;

    document.querySelectorAll(".pm-card").forEach(function (c) {
      var on = c.dataset.id === pmState.selected;
      c.classList.toggle("on", on);
      var r = c.querySelector('input[type="radio"]');
      if (r) r.checked = on;
    });

    /*
      状态只看两件事：
        1. 当前编辑器内容有没有偏离该提示词的已存值（dirty）
        2. 没有任何提示词时才是异常
      不再用"编辑器内容 vs 全局唯一槽位"——那会把"看别的模板"误判为脏。
    */
    var stEl = $("pmState");
    if (stEl) {
      stEl.textContent = dirty ? "待保存" : "已保存";
      stEl.classList.toggle("dirty", dirty);
    }
    var src = $("pmSrc");
    if (src) {
      src.textContent = cur ? (cur.label + (dirty ? "（已修改）" : "")) : "—";
    }
    // 恢复：只有内置且被改过才可点
    var rp = $("resetPrompt");
    if (rp) {
      var canRestore = !!cur && cur.builtin && cur.edited;
      rp.disabled = !canRestore;
      rp.title = cur && !cur.builtin ? "自定义模板没有出厂内容可恢复" : "";
    }
  }

  async function pmLoadAll() {
    try {
      pmApply(await pmFetch("/api/prompts"));
    } catch (e) {
      var box = $("pmCards");
      if (box) box.innerHTML = '<div class="empty-q">加载失败：' + esc(e.message) + "</div>";
    }
  }

  /* 生成前只刷新提示词列表，不碰设置页的编辑器草稿。
     原来列表只在打开设置页时才加载，聊天页上 pmState.items 是空的，
     effectivePrompt 找不到群里选的提示词，一律退回默认模板。 */
  async function pmRefreshItems() {
    try {
      var d = await pmFetch("/api/prompts");
      if (d && Array.isArray(d.items)) pmState.items = d.items;
    } catch (e) { /* 拉不到就用已有列表 / 默认模板 */ }
  }

  async function pmSelect(id) {
    var ta = $("gPrompt");
    var cur = pmState.items.find(function (x) { return x.id === pmState.selected; });
    // 当前这条有未保存的改动，切走前问一句
    if (cur && ta && ta.value !== cur.text) {
      var go = await dlgConfirm({
        title: "切换提示词",
        body: "「" + cur.label + "」有未保存的修改，切换会丢掉。",
        okText: "继续切换",
        danger: true,
      });
      if (!go) return;
    }
    try {
      pmApply(await pmFetch("/api/prompts/select", { id: id }));
    } catch (e) { toast("切换失败：" + e.message); }
  }

  async function pmSave() {
    var ta = $("gPrompt");
    if (!ta || !pmState.selected) return;
    try {
      pmApply(await pmFetch("/api/prompts/save", { id: pmState.selected, text: ta.value }));
      toast("已保存");
    } catch (e) { toast("保存失败：" + e.message); }
  }

  async function pmRestore() {
    var cur = pmState.items.find(function (x) { return x.id === pmState.selected; });
    if (!cur || !cur.builtin) return;
    var goRestore = await dlgConfirm({
      title: "恢复出厂内容",
      body: "「" + cur.label + "」会变回系统原版，你改过的内容会丢掉。",
      okText: "恢复",
      danger: true,
    });
    if (!goRestore) return;
    try {
      pmApply(await pmFetch("/api/prompts/restore", { id: cur.id }));
      toast("已恢复出厂内容");
    } catch (e) { toast("恢复失败：" + e.message); }
  }

  /* 新建模板的骨架。
     【关注重点】留给用户改，其余是输出格式，不用动。
     字段与后端 renderJsonSummary 支持的字段对齐 —— 不要在这里发明新字段，
     否则渲染层还要跟着改。 */
  var PM_NEW_SKELETON = [
    "你在帮一个没时间爬楼的人读群消息。以下是「{name}」在 {date} 前后的 {count} 条消息，每条都带日期和发言人。",
    "",
    "【关注重点】",
    '（改这里：只写你真正关心的东西。比如「只看报价和交付时间，闲聊一律跳过」）',
    "",
    "【输出格式】",
    "只输出一个 JSON 对象，不要任何解释文字，不要 markdown 代码块。",
    "可选字段，没有内容的就留空数组或省略：",
    "  conclusion  字符串数组，最需要知道的 2~4 件事，每件一句话",
    "  groups      数组，按事件分组：[{title, summary, items:[{who, date, quote, why}]}]",
    "  facts       字符串数组，纯数据（价格、日期、名额、版本号）",
    "  actions     字符串数组，可以去做的事",
    "  tips        字符串数组，能直接照做的方法",
    "  risks       字符串数组，别人踩过的坑",
    "  doubts      字符串数组，没确认的说法",
    "  links       数组：[{url, what}]",
    "",
    "【绝对不要】",
    "编造记录里没出现的人名、数字、日期。",
  ].join("\n");

  /* 展开内嵌输入行（和模型页同一套交互），不用浏览器 prompt 弹窗 */
  function pmShowNew() {
    var box = $("pmNewBox");
    var input = $("pmNewName");
    if (!box || !input) return;
    box.hidden = false;
    input.value = "";
    input.focus();
  }

  function pmHideNew() {
    var box = $("pmNewBox");
    if (box) box.hidden = true;
  }

  async function pmCreate() {
    var input = $("pmNewName");
    var label = (input ? input.value : "").trim();
    if (!label) { if (input) input.focus(); return; }
    try {
      /* 预填骨架而不是空白。原因：输出必须是 JSON 才能走结构化渲染，
         但普通用户不知道要写"只输出 JSON 对象"这类约束，
         给个空白框大概率写出 Markdown，渲染出来就是旧样式。
         骨架里把格式部分写好，用户只改「关注重点」那几行即可。 */
      pmApply(await pmFetch("/api/prompts/create", {
        label: label, desc: "", text: PM_NEW_SKELETON,
      }));
      pmHideNew();
      toast("已新建「" + label + "」，点卡片切过去再编辑");
    } catch (e) { toast("新建失败：" + e.message); }
  }

  async function pmDelete(id) {
    var it = pmState.items.find(function (x) { return x.id === id; });
    if (!it || it.builtin) return;
    var goDel = await dlgConfirm({
      title: "删除提示词",
      body: "「" + it.label + "」删了就找不回来了。",
      okText: "删除",
      danger: true,
    });
    if (!goDel) return;
    try {
      pmApply(await pmFetch("/api/prompts/delete", { id: id }));
      toast("已删除");
    } catch (e) { toast("删除失败：" + e.message); }
  }

  /* ================= 模型库 =================
     和提示词页同一套结构：左列表 + 右编辑。
     区别是没有内置模板，全部用户自建；选中用 selected 一个值表示。 */
  var mmState = { selected: "", models: [], presets: {} };

  async function mmFetch(path, body) {
    var opt = body === undefined ? { cache: "no-store" } : {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    };
    var resp = await fetch(path, opt);
    if (!resp.ok) {
      var msg = "HTTP " + resp.status;
      try { var d = await resp.json(); msg = d.detail || d.message || msg; } catch (e) {}
      throw new Error(msg);
    }
    return resp.json();
  }

  function mmApply(data) {
    if (!data || !Array.isArray(data.models)) return;
    mmState = data;
    mmRenderCards();
    mmFillForm();
    mmSync();
  }

  function mmRenderCards() {
    var box = $("mmCards");
    if (!box) return;
    if (!mmState.models.length) {
      box.innerHTML = '<div class="empty-q">还没有模型，点右上角新增</div>';
      return;
    }
    box.innerHTML = mmState.models.map(function (m) {
      var host = (m.baseUrl || "").replace(/^https?:\/\//, "").replace(/\/.*$/, "");
      /* 测试结果不放卡片上。
         原来用绿色 ✓ 标"测试通过"，但绿色在这个界面里还有"正在使用"的含义，
         两个绿标记摆在一起，用户分不清哪个是选中、哪个是状态。
         现在卡片只负责"选哪个"，测试结果在右侧详情里看。 */
      /* 布局：圆点 | 内容（三行）| 删除
         测试状态从标题行挪走 —— 塞在标题旁边会把名字挤到换行。 */
      return '<div class="pm-card mm-card" data-mid="' + esc(m.id) + '">' +
        '<span class="pm-radio"><i></i></span>' +
        '<div class="pm-body">' +
          '<div class="mm-line1"><span class="mm-name">' + esc(m.name) + "</span></div>" +
          '<div class="mm-host">' + esc(host || "未填地址") + "</div>" +
          '<div class="mm-meta">' + esc(m.model || "未填模型名") +
            '<span class="mm-dot">·</span>温度 ' + m.temperature + "</div>" +
        "</div>" +
        '<button class="pm-del" data-md="' + esc(m.id) + '" title="删除">' +
          '<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2">' +
          '<path d="M18 6L6 18M6 6l12 12"/></svg></button>' +
        "</div>";
    }).join("");
  }

  function mmFillForm() {
    var m = mmState.models.find(function (x) { return x.id === mmState.selected; });
    if (!m) return;
    $("mmEditTitle").textContent = "编辑：" + m.name;
    $("mmName").value = m.name || "";
    $("mmProvider").value = m.provider || "custom";
    $("mmBase").value = m.baseUrl || "";
    $("mmModel").value = m.model || "";
    $("mmTemp").value = m.temperature;
    $("mmTempV").textContent = m.temperature;
    // 密钥不回明文，只给占位提示
    $("mmKey").value = "";
    $("mmKey").placeholder = m.hasKey ? "已保存（留空则不修改）" : "sk-...";
  }

  function mmSync() {
    var m = mmState.models.find(function (x) { return x.id === mmState.selected; });
    document.querySelectorAll("#mmCards .pm-card").forEach(function (c) {
      var on = c.dataset.mid === mmState.selected;
      c.classList.toggle("on", on);
      var i = c.querySelector(".pm-radio i");
      if (i) i.style.background = on ? "var(--accent)" : "";
    });
    var stEl = $("mmState");
    if (stEl && m) {
      var t = m.lastTest;
      var ok = t && t.ok;
      stEl.textContent = !t ? "未测试" : (ok ? "已连接" : "连接失败");
      stEl.classList.toggle("dirty", !ok);
    }
    var hint = $("mmHint");
    if (hint && m) {
      hint.textContent = m.lastTest
        ? "上次测试：" + m.lastTest.at + (m.lastTest.ok ? " 正常" : " 失败")
        : "还没测试过这个模型";
    }
  }

  async function mmLoad() {
    try {
      mmApply(await mmFetch("/api/models"));
    } catch (e) {
      var box = $("mmCards");
      if (box) box.innerHTML = '<div class="empty-q">加载失败：' + esc(e.message) + "</div>";
    }
  }

  async function mmSelect(mid) {
    try {
      mmApply(await mmFetch("/api/models/select", { id: mid }));
    } catch (e) { toast("切换失败：" + e.message); }
  }

  function mmFormValues() {
    return {
      name: $("mmName").value.trim(),
      provider: $("mmProvider").value,
      baseUrl: $("mmBase").value.trim(),
      apiKey: $("mmKey").value,
      model: $("mmModel").value.trim(),
      temperature: Number($("mmTemp").value),
    };
  }

  async function mmSave() {
    var v = mmFormValues();
    if (!v.model) { toast("模型名不能为空"); return; }
    try {
      mmApply(await mmFetch("/api/models/update",
        Object.assign({ id: mmState.selected }, v)));
      toast("已保存");
    } catch (e) { toast("保存失败：" + e.message); }
  }

  /* 展开内嵌输入行，不用浏览器 prompt 弹窗（那个太丑，也挡不住误触） */
  function mmShowNew() {
    var box = $("mmNewBox");
    var input = $("mmNewName");
    if (!box || !input) return;
    box.hidden = false;
    input.value = "";
    input.focus();
  }

  function mmHideNew() {
    var box = $("mmNewBox");
    if (box) box.hidden = true;
  }

  async function mmCreate() {
    var input = $("mmNewName");
    var name = (input ? input.value : "").trim();
    if (!name) { if (input) input.focus(); return; }
    try {
      /* 新建后不自动切过去 —— 空模型还要填地址密钥才能用，
         自动切走会让人离开当前正在编辑的那个。留在原处，用户自己点。 */
      mmApply(await mmFetch("/api/models/create", { name: name }));
      mmHideNew();
      toast("已新增「" + name + "」，点卡片切过去再填写");
    } catch (e) { toast("新增失败：" + e.message); }
  }

  async function mmDelete(mid) {
    var m = mmState.models.find(function (x) { return x.id === mid; });
    if (!m) return;
    if (mid === mmState.selected) { toast("这是正在用的模型，请先切到别的再删"); return; }
    var goDelModel = await dlgConfirm({
      title: "删除模型",
      body: "「" + m.name + "」删了就找不回来了。",
      okText: "删除",
      danger: true,
    });
    if (!goDelModel) return;
    try {
      mmApply(await mmFetch("/api/models/delete", { id: mid }));
      toast("已删除");
    } catch (e) { toast("删除失败：" + e.message); }
  }

  async function mmTest() {
    var btn = $("mmTest");
    if (btn) { btn.disabled = true; btn.textContent = "测试中…"; }
    try {
      var d = await mmFetch("/api/ai/test", { id: mmState.selected });
      toast("连接正常 · " + (d.model || "") + " · " + (d.ms || 0) + "ms");
      mmApply(await mmFetch("/api/models"));
    } catch (e) {
      toast("连接失败：" + e.message);
      try { mmApply(await mmFetch("/api/models")); } catch (e2) {}
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "测试连通"; }
    }
  }

  function mmBind() {
    var box = $("mmCards");
    if (box) {
      box.addEventListener("click", function (e) {
        var del = e.target.closest("[data-md]");
        if (del) { e.stopPropagation(); mmDelete(del.dataset.md); return; }
        var card = e.target.closest("[data-mid]");
        if (card) mmSelect(card.dataset.mid);
      });
    }
    var np = $("mmNew"); if (np) np.addEventListener("click", mmShowNew);
    var nok = $("mmNewOk"); if (nok) nok.addEventListener("click", mmCreate);
    var nx = $("mmNewCancel"); if (nx) nx.addEventListener("click", mmHideNew);
    var ninput = $("mmNewName");
    if (ninput) {
      ninput.addEventListener("keydown", function (e) {
        if (e.key === "Enter") { e.preventDefault(); mmCreate(); }
        if (e.key === "Escape") mmHideNew();
      });
    }
    var sp = $("mmSave"); if (sp) sp.addEventListener("click", mmSave);
    var tp = $("mmTest"); if (tp) tp.addEventListener("click", mmTest);
    var t = $("mmTemp");
    if (t) t.addEventListener("input", function () { $("mmTempV").textContent = t.value; });
    // 换服务商时自动填地址和模型名（用户改过就不覆盖）
    var pv = $("mmProvider");
    if (pv) pv.addEventListener("change", function () {
      var p = mmState.presets[pv.value];
      if (!p) return;
      if (p.base && !$("mmBase").value.trim()) $("mmBase").value = p.base;
      if (p.model && !$("mmModel").value.trim()) $("mmModel").value = p.model;
    });
  }

  function fillGlobalCfg() {
    var g = gcfg();
    $("gSys").checked = !!g.sys;
    $("gNoise").checked = !!g.noise;
    $("gWords").checked = !!g.words;
    $("gNon").checked = !!g.non;
    $("gWordsTa").value = g.wordList.join(" ");
    $("gPrompt").value = g.prompt;
    $("gSchedTime").value = g.schedTime;
    $("gSchedRange").value = g.schedRange;
    syncWordsBox();
    pmLoadAll();            // 提示词页：从后端拉列表
    mmLoad();               // 大模型页：从后端拉模型列表
    loadWechatInfo();
  }

  /* 「外观」里的只读信息：客户端版本、数据目录。
     取不到就留「—」，不报错、不阻塞页面。 */
  var wxInfoLoaded = false;
  async function loadWechatInfo() {
    if (wxInfoLoaded) return;
    try {
      var d = await readAPI("/api/wechat/info");
      $("wxVersion").textContent = (d && d.version) || "—";
      $("wxDataDir").textContent = (d && d.dataDir) || "—";
      wxInfoLoaded = true;
    } catch (e) {
      $("wxVersion").textContent = "—";
      $("wxDataDir").textContent = "—";
    }
  }

  /* ================= 日历 ================= */
  function closeCal() { var p = $("calPop"); if (p) p.remove(); }
  function drawCal(anchor) {
    closeCal();
    closeHistCal();   // 两个日历不会同时开
    var y = st.calMonth.getFullYear(), mo = st.calMonth.getMonth();
    var startPad = new Date(y, mo, 1).getDay();
    var days = new Date(y, mo + 1, 0).getDate();
    var hasSet = {};
    /* 哪些天有消息必须问服务端。原来遍历 realMsgs()（只有最近 30 条），
       导致日历上只有"最近看过的那天"有圆点，翻上个月全是空白。 */
    if (st.current) {
      var mFrom = new Date(y, mo, 1).getTime();
      var mTo = new Date(y, mo + 1, 0, 23, 59, 59).getTime();
      var p = new URLSearchParams({
        session: st.current,
        since: String(Math.floor(mFrom / 1000)),
        until: String(Math.floor(mTo / 1000)),
      });
      readAPI("/api/activedays", p).then(function (r) {
        var days = (r && r.days) || [];
        days.forEach(function (k) { hasSet[k] = true; });
        // 数据回来后再标一次圆点
        days.forEach(function (k) {
          var parts = k.split("-");
          var cell = document.querySelector('.cal-d[data-day="' + k + '"]');
          if (cell) cell.classList.add("has");
        });
      }).catch(function () {});
    } else {
      realMsgs().forEach(function (m) { hasSet[dayKey(m.seq)] = true; });
    }
    var cells = "", i;
    for (i = 0; i < startPad; i++) cells += '<div class="cal-d off"></div>';
    var nowD = new Date();
    for (var d = 1; d <= days; d++) {
      var dt = new Date(y, mo, d), dk = dayKey(dt.getTime()), cls = "cal-d";
      if (nowD.getFullYear() === y && nowD.getMonth() === mo && nowD.getDate() === d) cls += " today";
      if (hasSet[dk]) cls += " has";
      var r = st.range[st.current];
      if (r && r.day && dayKey(r.day) === dk) cls += " sel";
      cells += '<div class="' + cls + '" data-day="' + dk + '">' + d + "</div>";
    }
    var pop = document.createElement("div");
    pop.className = "cal-pop"; pop.id = "calPop";
    var opsRect = $("ops").getBoundingClientRect();
    pop.style.top = (anchor.getBoundingClientRect().bottom - opsRect.top + 6) + "px";
    pop.style.right = "14px";
    pop.innerHTML = '<div class="cal-head"><button class="cal-nav" data-cal="-1">‹</button>' +
      '<div class="cal-title">' + y + " 年 " + (mo + 1) + " 月</div>" +
      '<button class="cal-nav" data-cal="1">›</button></div>' +
      '<div class="cal-grid">' + ["日", "一", "二", "三", "四", "五", "六"].map(function (w) { return '<div class="cal-wd">' + w + "</div>"; }).join("") + cells + "</div>";
    $("ops").appendChild(pop);
    pop.addEventListener("click", function (ev) {
      ev.stopPropagation();
      var nav = ev.target.closest("[data-cal]");
      if (nav) { st.calMonth.setMonth(st.calMonth.getMonth() + Number(nav.dataset.cal)); drawCal(anchor); return; }
      var dnode = ev.target.closest("[data-day]");
      if (dnode) {
        var p = dnode.dataset.day.split("-");
        var dayStart = new Date(+p[0], +p[1] - 1, +p[2]).getTime();
        // kind 用 day-<日期>，这样「日期」按钮能正确高亮，也能二次点击取消
        applyRange({ kind: "day-" + (p[0] + p[1] + p[2]), day: dayStart,
                     from: dayStart, to: dayStart + 86400000 - 1,
                     label: fmtMD(dayStart) });
        closeCal();
      }
    });
  }

  /* ================= 生成 ================= */
  async function buildPayload() {
    var cfg = cfgOf(st.current);
    var sel = selSet();
    var out = [], dropped = { sys: 0, noise: 0, words: 0, non: 0 };

    /* 取消息源：必须走接口，不能用 realMsgs()。
       选中可能横跨几万条（"全选"能到 10369 条），而页面只加载最近 30 条，
       拿内存里的数据去拼 prompt 会静默丢掉绝大部分 —— 用户以为总结的是全部，
       实际只有几十条。 */
    var source = [];
    if (sel.size) {
      try {
        var resp = await fetch("/api/messages/byids", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ session: st.current, ids: Array.from(sel) }),
        });
        if (!resp.ok) throw new Error("HTTP " + resp.status);
        var d = await resp.json();
        source = (d.items || []).map(function (raw) {
          return normalizeMsg(raw, null);
        }).filter(Boolean);
      } catch (e) {
        source = realMsgs().filter(function (m) { return sel.has(m.id); });
        toast("取选中消息失败，改用当前页数据：" + e.message);
      }
    }

    source.forEach(function (m) {
      if (!m) return;
      if (!sel.has(m.id)) return;
      if (cfg.sys && m.kind === "system") { dropped.sys++; return; }
      if (cfg.non && NON_TEXT.indexOf(m.kind) >= 0) { dropped.non++; return; }
      if (m.kind === "system") { out.push(m); return; }
      var t = (m.text || "").trim();
      /* 噪音判定：正则来自配置（后端 UI_DEFAULTS.noisePattern），
         不再写死在前端 —— 之前用户改不了这条规则，只能改过滤词，
         两套逻辑不一致。 */
      if (cfg.noise && noiseRe(cfg).test(t)) { dropped.noise++; return; }
      var wl = effectiveWords(cfg);
      if (cfg.words && wl.length) {
        for (var i = 0; i < wl.length; i++) {
          if (wl[i] && (m.text || "").indexOf(wl[i]) >= 0) { dropped.words++; return; }
        }
      }
      out.push(m);
    });
    return { items: out, dropped: dropped };
  }

  function buildPromptText(items) {
    var s = sessionById(st.current);
    var lines = items.map(function (m) {
      var who = m.isSelf ? (st.self.name || "我") : (m.sender || "?");
      return "[" + new Date(m.seq).toLocaleString("zh-CN") + "] " + who + "：" + (m.text || "[" + m.kind + "]");
    });
    var p = effectivePrompt(st.current);
    return p.replace(/\{name\}/g, s ? s.name : "")
      .replace(/\{date\}/g, fmtMD(Date.now()))
      .replace(/\{count\}/g, String(items.length)) + "\n\n---\n" + lines.join("\n");
  }

  /* ================= 结构化总结（JSON） =================
     模型按字段输出，前端按字段渲染，不依赖文本解析。
     任何一步失败都返回 null，由调用方退回 Markdown 渲染。 */

  function parseSummaryJson(src) {
    var t = String(src || "").trim();
    if (!t) return null;
    // 剥掉 ```json ``` 包裹
    var fence = t.match(/^```(?:json)?\s*([\s\S]*?)\s*```$/i);
    if (fence) t = fence[1].trim();
    // 模型偶尔在前后加解释文字，取第一个 { 到最后一个 }
    var i = t.indexOf("{"), j = t.lastIndexOf("}");
    if (i < 0 || j <= i) return null;
    var body = t.slice(i, j + 1);
    var obj;
    try { obj = JSON.parse(body); } catch (e) { return null; }
    if (!obj || typeof obj !== "object") return null;

    /* 偶发：模型会把 response_format 参数本身当成内容返回，形如
         {"type": "json_object", "content": "一句话结论\n..."}
       content 里是 Markdown 文本而不是 JSON 结构。
       这是服务端的怪异行为，不是我们 prompt 的问题 —— 遇到就剥一层继续测。 */
    if (typeof obj.content === "string" && obj.content.trim()
        && !Array.isArray(obj.conclusion) && !Array.isArray(obj.groups)) {
      var inner = parseSummaryJson(obj.content);
      if (inner) return inner;
      // content 是 Markdown：包成 raw 交回 normBody 走 Markdown 渲染
      return { __raw: obj.content };
    }

    // 至少要有 conclusion 或 groups，否则不像我们的 schema，交回 Markdown 渲染
    var hasA = Array.isArray(obj.conclusion) && obj.conclusion.length;
    var hasB = Array.isArray(obj.groups) && obj.groups.length;
    if (!hasA && !hasB) return null;
    return obj;
  }

  function arr(v) {
    if (Array.isArray(v)) return v.filter(function (x) { return x != null && String(x).trim() !== ""; });
    if (typeof v === "string" && v.trim()) return [v.trim()];
    return [];
  }

  var NUM_MARK = ["①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧", "⑨", "⑩"];

  /* 段落默认标题（= 信息过滤模板的标题）。
     内置模板各自带一套 sections 覆盖它；自定义提示词、旧记录用默认。 */
  var SEC_TITLES = {
    conclusion: "一句话结论", groups: "重点内容", facts: "数字与事实",
    actions: "可以尝试", tips: "实用小技巧", risks: "避坑", links: "高价值链接",
  };

  function renderJsonSummary(o, labels) {
    var L = labels || {};
    function T(k) { return String(L[k] || "").trim() || SEC_TITLES[k]; }
    var out = "";

    /* 一句话结论：每条独立一行，前面加 ①②③。
       原来是挤成一整段，编号混在句子里不好扫读。 */
    var concl = arr(o.conclusion);
    if (concl.length) {
      out += '<div class="sec"><div class="sec-h">' + esc(T("conclusion")) + '</div><div class="concl">' +
        concl.map(function (t, i) {
          return '<div class="concl-row"><span class="concl-n">' +
            (NUM_MARK[i] || (i + 1) + ".") + '</span><span class="concl-t">' +
            esc(t) + "</span></div>";
        }).join("") + "</div></div>";
    }

    // 重点内容：按事件分组，可折叠
    var groups = Array.isArray(o.groups) ? o.groups : [];
    if (groups.length) {
      out += '<div class="sec"><div class="sec-h">' + esc(T("groups")) + "</div>" +
        groups.map(function (g) { return groupHtml(g); }).join("") + "</div>";
    }

    /* 段落顺序（用户指定）：
         一句话结论 → 重点内容 → 数字与事实 → 可以尝试
         → 实用小技巧 → 避坑 → 存疑 → 高价值链接
       存疑放靠后：它是"需要自己再确认"的补充，不该挡在主内容前面。
       链接放最后：通常只是备查，不是主干。 */
    /* 数字与事实 + 存疑合并成一段。
       两者本质是同一批信息的两个状态：确定的 / 还没确认的。
       分成两段会让同一个数字出现两次（facts 写"21 美元"、doubts 写
       "17.99 是否存在"），用户要来回对照。
       现在一段内先列确定的数据，未确认的跟在后面并标「存疑」。 */
    out += factsSec(arr(o.facts), arr(o.doubts), T("facts"));
    // 「机会与活动」已并入 actions（本质都是"可以做的事"，分两段必重复）
    out += listSec(T("actions"), arr(o.actions), "actions");
    out += listSec(T("tips"), arr(o.tips), "tips");
    out += listSec(T("risks"), arr(o.risks), "risks");

    var links = Array.isArray(o.links) ? o.links.filter(function (x) { return x && x.url; }) : [];
    if (links.length) {
      out += '<div class="sec"><div class="sec-h">' + esc(T("links")) + '</div><div class="linklist">' +
        links.map(function (l) {
          return '<div class="linkrow"><a class="lk" href="' + esc(l.url) + '" target="_blank" rel="noreferrer">' +
            esc(l.url) + "</a>" + (l.what ? '<span class="lkw">' + esc(l.what) + "</span>" : "") + "</div>";
        }).join("") + "</div></div>";
    }

    return out || '<div class="sec"><div class="sec-h">总结</div><div class="empty-q">这次没有可展示的内容</div></div>';
  }

  /* 数字与事实 + 存疑 合成一段。
     先列确定的数据，再列未确认的（带「存疑」小标签）。
     都为空时整段不显示。 */
  /* 数字与事实。
     facts 每条可以是字符串（旧格式）或 {text, doubt} 对象（新格式）。
     有 doubt 的，把 [存疑：…] 内联跟在数字后面 —— 这样读者看一行就知道
     「这个数是多少、哪里还没确认」，不用再跳到别处对照。
     挂不到具体数字上的争议仍走 doubts，跟在列表末尾。 */
  function factsSec(facts, doubts, title) {
    if (!facts.length && !doubts.length) return "";
    var li = facts.map(function (f) {
      var text, doubt;
      if (f && typeof f === "object") {
        text = String(f.text || "").trim();
        doubt = String(f.doubt || "").trim();
      } else {
        text = String(f || "").trim();
        doubt = "";
      }
      if (!text) return "";
      return "<li>" + esc(text) +
        (doubt ? '<span class="dtag">存疑：' + esc(doubt) + "</span>" : "") +
        "</li>";
    }).join("");
    li += doubts.map(function (t) {
      return '<li class="doubt-only"><span class="dtag">存疑</span>' + esc(t) + "</li>";
    }).join("");
    return '<div class="sec"><div class="sec-h">' + esc(title || SEC_TITLES.facts) + "</div>" +
      '<ul class="plain facts">' + li + "</ul></div>";
  }

  /* 普通列表段。没有内容就整段不显示（不输出「无」占位，省空间）。 */
  function listSec(title, items, cls) {
    if (!items.length) return "";
    return '<div class="sec"><div class="sec-h">' + esc(title) + "</div>" +
      '<ul class="plain ' + (cls || "") + '">' +
      items.map(function (t) { return "<li>" + esc(t) + "</li>"; }).join("") +
      "</ul></div>";
  }

  /* 一个事件分组：标题 + 一行摘要 + 可折叠的原话列表。 */
  function groupHtml(g) {
    if (!g || typeof g !== "object") return "";
    var title = String(g.title || "").trim();
    var sum = String(g.summary || "").trim();
    var items = Array.isArray(g.items) ? g.items.filter(function (x) { return x && (x.quote || x.who); }) : [];
    if (!title && !items.length) return "";
    var body = items.map(function (it) {
      var who = String(it.who || "发言人未标注").trim();
      var date = String(it.date || "").trim();
      var quote = String(it.quote || "").trim();
      var why = String(it.why || "").trim();
      return '<li class="qi">' +
        '<div class="qi-meta"><span class="qi-who">' + esc(who) + "</span>" +
        (date ? '<span class="qi-date">' + esc(date) + "</span>" : "") + "</div>" +
        '<div class="qi-quote">「' + esc(quote) + "」</div>" +
        (why ? '<div class="qi-why">' + esc(why) + "</div>" : "") +
        "</li>";
    }).join("");

    return '<div class="grp">' +
      '<button class="grp-head" type="button" aria-expanded="false">' +
        '<span class="grp-txt">' +
          '<span class="grp-title">' + esc(title) + "</span>" +
          (sum ? '<span class="grp-sum">' + esc(sum) + "</span>" : "") +
        "</span>" +
        '<span class="grp-tog">展开 ▾</span>' +
      "</button>" +
      '<div class="grp-body" hidden>' +
        (body ? '<ul class="qlist">' + body + "</ul>" : '<div class="empty-q">这组没有原话</div>') +
      "</div>" +
    "</div>";
  }

  /* ================= 通用 Markdown 渲染 =================
     为什么需要它：原来的 normBody 只认 26 个硬编码标题，自定义提示词
     产出「我今天要关注什么」「老板在等什么」这类标题时整段塌成纯文本，
     ## ** - > 这些标记原样露出来。

     现在的做法：按 Markdown 语法解析，不预设标题内容。
     标题是什么就渲染什么，模板只提供样式容器 —— 内容随便填。

     支持的语法：
       ## / ### 标题    → 区块
       1. 有序列表      → 带编号的条目
       - 无序列表       → 带圆点的条目
       **粗体**         → 强调
       > 引用           → 引用块
       ---             → 分隔线
       普通段落         → 正文
  */

  /* 把一个标题文本映射到配色类。认不出来就用中性灰 —— 不乱猜。 */
  function mdTone(title) {
    var t = String(title || "");
    if (/事实|数据|数字|报价|金额|价格|节点/.test(t)) return "k-amber";
    if (/避坑|风险|存疑|待确认|问题|卡住|坑/.test(t)) return "k-red";
    if (/技巧|方法|链接|经验|诀窍|工具/.test(t)) return "k-blue";
    if (/尝试|行动|待办|待回|该做|承诺|后续|跟进|决定|要做/.test(t)) return "k-green";
    return "k-gray";
  }

  /* 行内语法：粗体、行内代码、链接 */
  function mdInline(s) {
    var t = esc(String(s || ""));
    // 先处理链接，避免 URL 里的 ** 被误判
    t = t.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
      '<a href="$2" target="_blank" rel="noreferrer">$1</a>');
    t = t.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    t = t.replace(/`([^`]+)`/g, "<code>$1</code>");
    // 单个 *斜体*：只在没被粗体吃掉时处理
    t = t.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>");
    return t;
  }

  /* 把 Markdown 文本切成「块」。
     每块：{type:'h'|'ol'|'ul'|'p'|'quote'|'hr', ...}
     不猜语义，只按语法分类。 */
  function mdParse(src) {
    var lines = String(src || "").replace(/\r\n/g, "\n").split("\n");
    var blocks = [], cur = null;

    function flush() {
      if (cur) { blocks.push(cur); cur = null; }
    }

    for (var i = 0; i < lines.length; i++) {
      var raw = lines[i];
      var t = raw.trim();

      if (!t) { flush(); continue; }

      // 分隔线
      if (/^(-{3,}|\*{3,}|_{3,})$/.test(t)) {
        flush();
        blocks.push({ type: "hr" });
        continue;
      }

      // 标题：# ~ ####
      var h = t.match(/^(#{1,4})\s+(.+)$/);
      if (h) {
        flush();
        blocks.push({ type: "h", level: h[1].length, text: h[2].trim() });
        continue;
      }

      // 引用
      var q = t.match(/^>\s?(.*)$/);
      if (q) {
        if (cur && cur.type === "quote") {
          cur.lines.push(q[1]);
        } else {
          flush();
          cur = { type: "quote", lines: [q[1]] };
        }
        continue;
      }

      // 有序列表
      var ol = t.match(/^(\d+)[.、)]\s+(.*)$/);
      if (ol) {
        if (cur && cur.type === "ol") {
          cur.items.push(ol[2]);
        } else {
          flush();
          cur = { type: "ol", items: [ol[2]] };
        }
        continue;
      }

      // 无序列表
      var ul = t.match(/^[-*+·•]\s+(.*)$/);
      if (ul) {
        if (cur && cur.type === "ul") {
          cur.items.push(ul[1]);
        } else {
          flush();
          cur = { type: "ul", items: [ul[1]] };
        }
        continue;
      }

      // 普通段落：连续的非空行合并成一段
      if (cur && cur.type === "p") {
        cur.lines.push(t);
      } else {
        flush();
        cur = { type: "p", lines: [t] };
      }
    }
    flush();
    return blocks;
  }

  /* 渲染器：把块列表转成 HTML。样式类名和界面/导出共用一套。 */
  /* 把「像标题的短行」转成 ## 标题，让后面的 Markdown 渲染能分段。

     难点：没有 # 时判断哪行是标题全靠猜。第一版判据太松，
     把「报价还没回」这种正文也当成了标题，结果上一节变成空段。

     改为两轮：
       第一轮 先按形式挑候选（短、无标点、独立成行）
       第二轮 再按「后面的内容量」筛选 ——
              一个标题下面至少要有 1 行非候选正文，否则它大概率是正文。
              最后一个候选若后面没有正文，降级为正文。

     不判断具体文字，所以自定义标题（「老板在等什么」）也能认。 */
  /* 无 # 标记时的分段。

     关键认知：光看文本形式判断不出「短行是标题还是正文」——
     「老板在等什么」和「报价还没回」在形式上完全一样（7 字、无标点、独立成行），
     任何启发式都会误判。前两版就栽在这里。

     改用「空行分组」，这是模型输出里最可靠的结构信号：
       · 有空行 → 按空行切成段，每段第一行当标题
       · 没有空行 → 不猜，原样返回 null，交给纯 Markdown 渲染
                   （这时整段是连着的话，本来也不该硬拆）

     这样不会把正文误判成标题，代价是「没有空行的输出不分段」——
     但这本来就是没结构的输入，硬拆只会更糟。 */
  function guessHeadings(src) {
    var lines = String(src || "").replace(/\r\n/g, "\n").split("\n");

    // 已经有 # 就不插手
    for (var k = 0; k < lines.length; k++) {
      if (/^#{1,4}\s/.test(lines[k].trim())) return null;
    }

    // 按空行切成组
    var groups = [], cur = [];
    for (var i = 0; i < lines.length; i++) {
      if (lines[i].trim()) {
        cur.push(lines[i]);
      } else if (cur.length) {
        groups.push(cur);
        cur = [];
      }
    }
    if (cur.length) groups.push(cur);

    // 少于 2 组 = 没有分段信号，不猜
    if (groups.length < 2) return null;

    /* 每组第一行当标题，但要有基本约束：
       - 不超过 20 字（太长不像标题）
       - 不以句末标点结尾
       - 这一组至少 2 行（标题 + 内容），只有 1 行的组整体当正文 */
    var out = [], hits = 0;
    for (var g = 0; g < groups.length; g++) {
      var grp = groups[g];
      var head = grp[0].trim();
      var okHead = grp.length >= 2 && head.length <= 20 && !/[。！？.!?，,]$/.test(head)
                   && !/^(\d+[.、)]|[-*+·•]|>)/.test(head);

      if (okHead) {
        out.push("## " + head);
        for (var m = 1; m < grp.length; m++) out.push(grp[m]);
        hits++;
      } else {
        for (var n2 = 0; n2 < grp.length; n2++) out.push(grp[n2]);
      }
      out.push("");
    }
    return hits >= 2 ? out.join("\n") : null;
  }

  function mdRender(src, opts) {
    var blocks = mdParse(src);
    if (!blocks.length) return "";
    var o = opts || {};
    var ids = 0;
    var out = [], i = 0;

    while (i < blocks.length) {
      var b = blocks[i];

      if (b.type === "h") {
        // 标题：后面紧跟的块都归到它下面，直到下一个标题
        var title = b.text, kids = [];
        i++;
        while (i < blocks.length && blocks[i].type !== "h") {
          kids.push(blocks[i]);
          i++;
        }
        ids++;
        var aid = "md" + ids;
        var tone = mdTone(title);
        var inner = kids.map(renderBlock).join("") ||
          '<div class="lst-wrap"><ul class="lst"><li>（本节无内容）</li></ul></div>';
        out.push(
          '<section class="blk ' + tone + '" id="' + aid + '">' +
            '<div class="blk-head">' +
              '<span class="blk-num">' + String(ids).padStart(2, "0") + "</span>" +
              '<span class="blk-title">' + mdInline(title) + "</span>" +
              '<span class="blk-line"></span>' +
            "</div>" +
            '<div class="md-body">' + inner + "</div>" +
          "</section>"
        );
        continue;
      }

      // 标题之外的零散块（正文开头没有标题的情况）
      out.push('<section class="blk k-gray">' + renderBlock(b) + "</section>");
      i++;
    }
    return out.join("");
  }

  function renderBlock(b) {
    if (b.type === "ol") {
      return '<ol class="md-ol">' + b.items.map(function (x) {
        return "<li>" + mdInline(x) + "</li>";
      }).join("") + "</ol>";
    }
    if (b.type === "ul") {
      return '<div class="lst-wrap"><ul class="lst">' + b.items.map(function (x) {
        return "<li>" + mdInline(x) + "</li>";
      }).join("") + "</ul></div>";
    }
    if (b.type === "quote") {
      return '<blockquote class="md-q">' + b.lines.map(mdInline).join("<br>") + "</blockquote>";
    }
    if (b.type === "hr") {
      return '<hr class="md-hr">';
    }
    return '<p class="md-p">' + b.lines.map(mdInline).join("<br>") + "</p>";
  }

  function normBody(text, labels) {
    var src = String(text || "").trim();
    if (!src) return "";

    /* ① 首选：结构化 JSON。字段齐全时能渲染成卡片（带引文分层）。
       这是效果最好的路径，三个内置模板都走这条。 */
    var obj = parseSummaryJson(src);
    if (obj && obj.__raw) return normBody(obj.__raw, labels);
    if (obj) return renderJsonSummary(obj, labels);

    /* ② 旧版 HTML 片段：早期结果直接存了渲染好的 HTML，原样返回。
       不能重新解析，否则会把已渲染的结构搅乱。 */
    if (/^\s*<(div|h[1-6]|p|ul|ol|table)\b/i.test(src)) {
      return src;
    }

    /* ③ 无 # 标记的标题行：模型有时不写 ##，直接一行「一句话结论」。
       判据是"短、独立成行、不像正文"—— 不依赖具体文字，
       所以「老板在等什么」这种自定义标题也能认出。 */
    var guessed = guessHeadings(src);
    if (guessed) return mdRender(guessed);

    /* ④ 通用 Markdown：按语法解析，不预设标题内容。
       自定义提示词产出什么标题就渲染什么，模板只提供样式容器。
       这是「模板通用、内容随便填」的关键 —— 不再依赖 26 个硬编码标题。 */
    var md = mdRender(src);
    if (md) return md;

    /* ④ 真兜底：连 Markdown 结构都没有，老实显示原文。
       不做假结构，但保证内容完整、保留换行。 */
    var plain = src.split(/\n{2,}/).map(function (p) {
      return esc(p).replace(/\n/g, "<br>");
    }).join("<br><br>");
    return '<div class="sec"><div class="sec-h">原始输出</div>' +
      '<div class="rawtext">' + plain + "</div></div>";
  }

  /* 把配置里的噪音正则字符串编译成 RegExp，编译失败就退回默认。
     每次调用都建新对象不好，但 buildPayload 不是高频路径，够用且不会踩 lastIndex。 */
  function noiseRe(cfg) {
    var pat = (cfg && cfg.noisePattern) || UI_FALLBACK.noisePattern;
    try { return new RegExp(pat, "i"); }
    catch (e) { return new RegExp(UI_FALLBACK.noisePattern, "i"); }
  }

  /* 一个段落怎么渲染。「重点内容」走可折叠分组，其余保持平铺。 */
  function renderPart(title, lines) {
    if (title === "重点内容") return renderGroups(lines);
    return section(title, cleanLines(lines));
  }

  /* 去掉行首的项目符号 —— 模型有时会加 - 或 •，统一处理。 */
  function cleanLines(lines) {
    return (lines || []).map(function (l) {
      return String(l).replace(/^[-·•]\s*/, "").trim();
    }).filter(Boolean);
  }

  /* 「重点内容」的分组渲染，每组可折叠。
     模型输出格式：
         ### 小标题
         摘要：一句话
         发言人 · 日期：「原话」
         → 解读
     收起时只留标题 + 摘要，用户扫一眼就知道这组讲什么，想看细节再展开。 */
  function renderGroups(lines) {
    var groups = [], cur = null;
    cleanLines(lines).forEach(function (t) {
      // 小标题：### xxx 或 #### xxx；也兼容模型漏写 # 但带「小标题」三字的
      var h = t.match(/^#{2,4}\s*(.+)$/);
      if (h) {
        if (cur) groups.push(cur);
        cur = { title: h[1].trim(), sum: "", items: [] };
        return;
      }
      if (!cur) { cur = { title: "其他", sum: "", items: [] }; }
      // 摘要行
      var sm = t.match(/^摘要[：:]\s*(.*)$/);
      if (sm) { cur.sum = sm[1].trim(); return; }
      cur.items.push(t);
    });
    if (cur) groups.push(cur);

    // 没识别出任何分组（模型没按格式写），退回平铺，别让内容丢失
    if (!groups.length || (groups.length === 1 && groups[0].title === "其他")) {
      return section("重点内容", cleanLines(lines));
    }

    return "<h4>重点内容</h4>" + groups.map(function (g, i) {
      var open = false;   // 默认全收起
      var body = g.items.length
        ? itemList(g.items)
        : "";
      return '<div class="grp' + (open ? " open" : "") + '">' +
        '<button class="grp-head" type="button" aria-expanded="' + (open ? "true" : "false") + '">' +
          '<span class="grp-txt">' +
            '<span class="grp-title">' + esc(g.title) + "</span>" +
            (g.sum ? '<span class="grp-sum">' + esc(g.sum) + "</span>" : "") +
          "</span>" +
          '<span class="grp-tog">展开 ▾</span>' +
        "</button>" +
        '<div class="grp-body"' + (open ? "" : " hidden") + ">" + body + "</div>" +
        "</div>";
    }).join("");
  }

  /* 组内的原话条目：以「→」开头的行是上一条的解读，跟它绑在一起。 */
  function itemList(items) {
    var rows = [], buf = [];
    function flush() {
      if (!buf.length) return;
      rows.push('<li><div class="q">' + esc(buf[0]) + "</div>" +
        (buf.length > 1 ? '<div class="why">' + esc(buf.slice(1).join(" ")) + "</div>" : "") +
        "</li>");
      buf = [];
    }
    items.forEach(function (t) {
      if (/^[→>]/.test(t)) { buf.push(t); return; }
      flush();
      buf.push(t);
    });
    flush();
    return rows.length ? "<ul class=\"qlist\">" + rows.join("") + "</ul>" : "";
  }

  function section(title, lines) {
    if (!lines.length) return "";
    // 「→ 解读」这种续行跟前一条绑在一起显示，不要拆成独立条目
    if (lines.length === 1) return "<h4>" + esc(title) + "</h4>" + esc(lines[0]) + "\n";
    return "<h4>" + esc(title) + "</h4><ul>" +
      lines.map(function (l) { return "<li>" + esc(l) + "</li>"; }).join("") + "</ul>\n";
  }

  async function doGenerate() {
    if (!st.current) return;

    /* 防重复点击：生成要走网络 + 打字机动画，耗时几秒，
       期间再点会并发发多次请求、每次都 archiveResult 写一条结果，
       最后得到一堆重复记录。用 st.generating 整个流程互斥。 */
    if (st.generating) { toast("正在生成，请稍候…"); return; }
    st.generating = true;
    setGenBtnBusy(true);
    var handedOff = false;

    try {
      // 先取本群生效配置（提示词 / 模型 / 过滤）和最新的提示词列表，群面板改过的设置才会用上
      var got = await Promise.all([loadGroupCfg(st.current), pmRefreshItems()]);
      var gc = got[0];
      // 和 buildPromptText 取的是同一个模板；归档时按它的段落标题渲染
      var pitem = effectivePromptItem(st.current);
      var built = await buildPayload();
      if (!built.items.length) { toast("过滤后没有可发送的内容"); return; }

      setCollapsed(false);
      renderResult("");

    var txt, usedModel = "本地摘要";
    {
      try {
        var resp = await fetch("/api/ai/summarize", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            session: st.current,
            modelId: gc.modelId || "",
            prompt: buildPromptText(built.items),
            messages: built.items.map(function (m) {
              return { time: m.seq, sender: m.isSelf ? (st.self.name || "我") : m.sender, text: m.text, kind: m.kind };
            })
          })
        });
        if (!resp.ok) throw new Error("AI 接口返回 " + resp.status);
        var data = await resp.json();
        txt = data && typeof data.text === "string" ? data.text : "";
        if (!txt) throw new Error("AI 返回为空");
        usedModel = data.model || "未知模型";
      } catch (error) {
        txt = localFallback(built.items);
        toast("AI 接口不可用，已用本地摘要（" + error.message + "）");
      }
    }

      var plain = String(txt).replace(/<[^>]+>/g, "");
      var i = 0;
      clearInterval(st.genTimer);
      // handedOff 表示"打字机接管了收尾工作"，此时 finally 不该解锁
      handedOff = true;
      st.genTimer = setInterval(function () {
        i += 4;
        if (i >= plain.length) {
          clearInterval(st.genTimer);
          st.genTimer = null;
          archiveResult(built, plain, usedModel, pitem);
          // 打字机跑完才算真正结束，这时再解锁
          st.generating = false;
          setGenBtnBusy(false);
          return;
        }
        renderResult(plain.slice(0, i));
      }, 14);
    } finally {
      // 只有"没交给打字机"的路径（提前 return 或抛错）才在这里解锁，
      // 否则会在动画刚开始时就把按钮恢复可点。
      if (!handedOff) {
        st.generating = false;
        setGenBtnBusy(false);
      }
    }
  }

  /* 生成中把按钮变成不可点的「生成中…」，
     让"不能重复点"这件事在界面上也看得出来，而不只是点了没反应。 */
  function setGenBtnBusy(busy) {
    var b = $("genBtn");
    if (!b) return;
    b.classList.toggle("busy", !!busy);
    if (busy) {
      b.disabled = true;
      b.textContent = "生成中…";
    } else {
      b.disabled = selSet().size === 0;
      b.textContent = selSet().size === 0 ? "请先选择消息" : "生成总结 · " + selSet().size + " 条";
    }
  }

  function localFallback(items) {
    var senders = {};
    items.forEach(function (m) {
      if (m.kind === "system") return;
      var k = m.isSelf ? (st.self.name || "我") : (m.sender || "?");
      senders[k] = (senders[k] || 0) + 1;
    });
    var who = Object.keys(senders).sort(function (a, b) { return senders[b] - senders[a]; });
    var times = items.map(function (m) { return m.seq; }).sort(function (a, b) { return a - b; });
    var t0 = new Date(times[0]), t1 = new Date(times[times.length - 1]);
    var hm = function (d) { return pad(d.getHours()) + ":" + pad(d.getMinutes()); };
    var span = dayKey(times[0]) === dayKey(times[times.length - 1])
      ? fmtMD(times[0]) + " " + hm(t0) + " 至 " + hm(t1)
      : fmtMD(times[0]) + " " + hm(t0) + " 至 " + fmtMD(times[times.length - 1]) + " " + hm(t1);
    // 段与段之间空一行：guessHeadings 靠空行分组识别标题，不空行会塌成一整段
    return "结论\n本次共整理 " + items.length + " 条消息，覆盖 " + span + "。\n\n" +
      "关键数据\n主要发言人：" + who.slice(0, 6).map(function (n) { return n + "（" + senders[n] + " 条）"; }).join("、") + "\n\n" +
      "待办\n接入大模型后，此处将输出四段结构化总结。\n\n" +
      "待确认\n当前为本地降级结果，未调用任何模型。";
  }

  function archiveResult(built, plain, usedModel, pitem) {
    // 记下生成时用的模板和它的段落标题：之后换模板、改标题，旧记录都按当时的显示
    var labels = (pitem && pitem.sections) || {};
    var s = sessionById(st.current);
    var r = st.range[st.current];
    var ts = Date.now();
    var rec = {
      id: "r" + ts,
      ts: ts,              // 时间以 ts 为准；date / hm 由后端按 ts 统一写
      sid: st.current,
      name: s ? s.name : "—",
      type: s ? s.type : "c2c",
      count: built.items.length,
      // 记实际调用的模型（接口返回值）
      model: usedModel || "未知模型",
      range: r ? rangeLabel(r) : "手动选择",
      task: "",
      promptId: pitem ? pitem.id : "",
      promptLabel: pitem ? promptName(pitem.label) : "",
      labels: labels,
      body: plain          // 存模型原文，显示时再渲染（和定时任务一致）
    };
    // 刚生成的直接显示（打字机刚播完，不用等接口）；存好后历史按接口重拉
    st.latest = { sid: st.current, rec: Object.assign({}, rec), loading: false, error: false };
    renderResult();
    saveResult(rec).then(function () {
      /* 重拉前先清掉历史里的搜索词。否则刚生成完切去看历史，这条被搜索框
         挡在外面（列表里没有），表现就像「没保存」—— 这个误会比丢一次搜索词贵。 */
      st.hist.kw = "";
      if (st.histMode) loadHist(true);
    }, function (e) {
      toast("总结已生成，但保存失败：" + e.message);
    });
    var dsum = built.dropped.sys + built.dropped.noise + built.dropped.words + built.dropped.non;
    toast("已生成并归档 · " + built.items.length + " 条参与" + (dsum ? " · 过滤 " + dsum + " 条" : ""));
  }

  /* ================= 事件绑定 ================= */
  function bind() {
    $("sbList").addEventListener("click", function (e) {
      if (e.target.closest('[data-retry="sessions"]')) { loadSessions(); return; }
      var n = e.target.closest(".session");
      if (n) selectSession(n.dataset.sid);
    });
    $("search").addEventListener("input", renderSessions);
    /* 折叠入口：在群列表和聊天区之间展开/收起一栏。
       不是切换页面 —— 聊天区和右侧功能区始终在，只是被挤窄一点。
       展开状态不记住，刷新后回到收起（三栏）。 */
    $("collapseEntry").addEventListener("click", function () {
      st.collapseOpen = !st.collapseOpen;
      applyCollapsePane();
    });

    // 折叠栏内：左键点开该会话，右键取消折叠
    $("collapsedBody").addEventListener("click", function (e) {
      var n = e.target.closest(".citem");
      if (n) selectSession(n.dataset.sid);
    });
    $("collapsedBody").addEventListener("contextmenu", function (e) {
      var n = e.target.closest(".citem");
      if (!n) return;
      e.preventDefault();
      showCtxMenu(e.clientX, e.clientY, [
        { label: "打开聊天", run: function () { selectSession(n.dataset.sid); } },
        { label: "取消折叠", run: function () { setSessionCollapsed(n.dataset.sid, false); } },
      ]);
    });

    // 主列表：右键折叠
    $("sbList").addEventListener("contextmenu", function (e) {
      var n = e.target.closest(".session");
      if (!n) return;
      e.preventDefault();
      var sid = n.dataset.sid;
      showCtxMenu(e.clientX, e.clientY, [
        { label: "折叠此聊天", run: function () { setSessionCollapsed(sid, true); } },
      ]);
    });

    document.querySelector(".ops-head .tabs").addEventListener("click", function (e) {
      var t = e.target.closest(".tab");
      if (t) switchTab(t.dataset.tab);
    });

    $("chatBody").addEventListener("click", function (e) {
      var retry = e.target.closest("[data-retry]");
      if (retry) {
        if (retry.dataset.retry === "messages") selectSession(st.current);
        if (retry.dataset.retry === "older") loadMore();
        return;
      }
      var play = e.target.closest(".msg-video[data-video]");
      if (play) {
        var video = document.createElement("video");
        video.src = "/api/media/video?md5=" + encodeURIComponent(play.dataset.video);
        video.controls = true;
        video.autoplay = true;
        video.className = "v-player";
        play.innerHTML = "";
        play.appendChild(video);
        return;
      }
      var img = e.target.closest(".msg-image");
      if (img && !img.classList.contains("failed")) {
        var src = img.querySelector("img") && img.querySelector("img").dataset.full;
        if (src) { showLightbox(src); return; }
      }
      var t = e.target.closest("[data-pick]") || e.target.closest(".msg");
      if (t) {
        var id = t.dataset.pick || t.dataset.mid;
        if (id) {
          var set = selSet();
          if (set.has(id)) set.delete(id); else set.add(id);
          var row = t.closest(".msg");
          if (row) {
            row.classList.toggle("sel", set.has(id));
            var b = row.querySelector(".pick");
            if (b) b.textContent = set.has(id) ? "✓" : "";
          }
          updateStats();
          return;
        }
      }
      var tt = e.target.closest("[data-toast]");
      if (tt) toast(tt.dataset.toast);
    });

    $("chatBody").addEventListener("scroll", function () {
      if (!st.pageError && $("chatBody").scrollTop < 120) loadMore();
    });


    /* 筛选行按钮（未读/今日/昨日/近三天/日期/历史）共用一套点击处理。
       历史挂在同一行但语义不同：它不筛消息，而是把整屏换成历史列表，
       所以在 rangeOf 之前先拦下来 —— 交给 rangeOf 只会返回空、点了没反应。 */
    document.querySelector("#pickPane .time-row").addEventListener("click", function (e) {
      var b = e.target.closest("[data-range]");
      if (!b) return;
      if (b.dataset.range === "hist") { setHistMode(true); return; }
      var r = rangeOf(b.dataset.range);
      if (r) { applyRange(r); closeCal(); }
    });

    $("histBack").addEventListener("click", function () { setHistMode(false); });

    $("exportBtn").addEventListener("click", exportMarkdown);

    // 三处总结记录共用一套点击处理：导出、删除、展开收起、「重点内容」分组卡片
    bindResultArea(RESULT_AREAS.latest);
    bindResultArea(RESULT_AREAS.hist);
    bindResultArea(RESULT_AREAS.summary);

    document.querySelector("#pickPane .qa-row").addEventListener("click", function (e) {
      var b = e.target.closest("[data-qa]");
      if (!b) return;
      // 只剩下"清空"。「全选」已移除：它一次选上万条，实际用来生成总结
      // 既超出模型上下文、又不便于核对，价值不如按时间/未读精确选。
      if (b.dataset.qa === "none") {
        selSet().clear();
        delete st.range[st.current];
        renderChat(); renderTimeRow();
        toast("已清空");
      }
    });

    $("genBtn").addEventListener("click", doGenerate);

    $("cfgBtn").addEventListener("click", function () {
      if (st.tab === "cfg") { switchTab("pick"); return; }
      if (!st.current) { toast("先选一个聊天"); return; }
      switchTab("cfg");
    });
    $("cfgBack").addEventListener("click", function () { switchTab("pick"); });
    $("cfgSave").addEventListener("click", async function () {
      if (!st.current) return;
      if (await cfgSaveAll(false)) switchTab("pick");
    });
    var cr = $("cfgReset");
    if (cr) cr.addEventListener("click", cfgResetAll);

    /* 改动即固化：动任何一项立刻写成群的快照，不依赖用户点保存。
       这样"打开看到的就是生效值，改了就是改了"这个承诺才成立 ——
       否则用户改完没点保存就走了，下次打开又变回全局的值。 */
    function cfgAutoSave() {
      if (!st.current) return;
      cfgSaveAll(true);   // quiet：不弹 toast，避免每次切开关都提示
    }
    document.querySelectorAll(".cfg-sw").forEach(function (el) {
      el.addEventListener("change", cfgAutoSave);
    });
    var cw = $("cfgWords");
    if (cw) cw.addEventListener("change", cfgAutoSave);
    var cs = $("cfgPromptSel");
    if (cs) cs.addEventListener("change", cfgAutoSave);
    var cm = $("cfgModelSel");
    if (cm) cm.addEventListener("change", cfgAutoSave);
    var cso = $("cfgSchedOn");
    if (cso) cso.addEventListener("change", cfgAutoSave);
    var cst = $("cfgSchedTime");
    if (cst) cst.addEventListener("change", cfgAutoSave);
    var csr = $("cfgSchedRange");
    if (csr) csr.addEventListener("change", cfgAutoSave);

    $("calBtn").addEventListener("click", function (e) {
      e.stopPropagation();
      if ($("calPop")) { closeCal(); return; }
      st.calMonth = new Date(); st.calMonth.setDate(1); st.calMonth.setHours(0, 0, 0, 0);
      drawCal(e.currentTarget);
    });
    document.addEventListener("click", function (e) {
      if (!e.target.closest("#calPop") && !e.target.closest("#calBtn")) closeCal();
      if (!e.target.closest("#histCalPop") && !e.target.closest("#histDayBtn")) closeHistCal();
    });

    $("navSummary").addEventListener("click", function () { setView("summary"); });
    $("navSettings").addEventListener("click", function () { setView("settings"); });

    document.querySelector("#summaryPage .page-tabs").addEventListener("click", function (e) {
      var t = e.target.closest("[data-ptab]");
      if (!t) return;
      st.ptab = t.dataset.ptab;
      Array.prototype.forEach.call(document.querySelectorAll(".ptab"), function (x) { x.classList.toggle("on", x.dataset.ptab === st.ptab); });
      showSummaryTab();
    });

    $("summaryBody").addEventListener("click", function (e) {
      // 总结记录的点击由 bindResultArea 处理，这里只管定时任务页
      var run = e.target.closest("[data-run]");
      if (run) { runTaskNow(run.dataset.run); return; }
    });

    // 搜索走接口：停止输入 300ms 后再请求
    $("summaryBody").addEventListener("input", function (e) {
      if (e.target.id !== "sumQ") return;
      var v = e.target.value;
      clearTimeout(st.sumQTimer);
      st.sumQTimer = setTimeout(function () {
        if (v.trim() === st.sum.q) return;
        st.sum.q = v.trim();
        st.sumOpen = null;
        loadSummary(true);
      }, 300);
    });

    $("summaryBody").addEventListener("change", function (e) {
      var t = e.target.closest("[data-tog]");
      if (!t) return;
      toggleTask(t.dataset.tog, t.checked);
    });

    /* 历史搜索：跟汇总中心同一条路子，停手 300ms 再从第 1 页重拉。
       kw 必须存进 st.hist.kw，不能只读输入框的值 —— 删完记录会走
       refreshResultViews() → loadHist(true)，那时候从 DOM 读，搜索词就丢了，
       界面会莫名其妙变回「共 23 份」。
       这里不清 st.histOpen 会让展开的那条错位到另一条记录上，一并清掉。 */
    $("histSearch").addEventListener("input", function (e) {
      if (e.target.id !== "histQ") return;
      var v = e.target.value;
      clearTimeout(st.histQTimer);
      st.histQTimer = setTimeout(function () {
        if (v.trim() === st.hist.kw) return;
        st.hist.kw = v.trim();
        st.histOpen = null;
        loadHist(true);
      }, 300);
    });

    /* 历史的日期按钮：点开月历，再点一次关掉（跟消息那边的 #calBtn 一致）。
       有选中日期时从那个月翻开，否则从本月 —— 否则选了 11 月的日子，
       下次点开又跳回 12 月，想改还得自己往前翻。 */
    $("histDayBtn").addEventListener("click", function (e) {
      e.stopPropagation();
      if ($("histCalPop")) { closeHistCal(); return; }
      var d = st.hist.day
        ? new Date(+st.hist.day.slice(0, 4), +st.hist.day.slice(5, 7) - 1, +st.hist.day.slice(8, 10))
        : new Date();
      st.histCalMonth = new Date(d.getFullYear(), d.getMonth(), 1);
      drawHistCal(e.currentTarget);
    });

    /* 外观切换从顶部的月亮图标移到设置页 —— 这是个很少改的偏好，
       占着头部的黄金位置不值得。改成浅色/深色两个分段按钮。 */
    document.querySelectorAll("[data-theme-pick]").forEach(function (b) {
      b.addEventListener("click", function () {
        var n = b.dataset.themePick;
        document.documentElement.dataset.theme = n;
        LS.set("chatview.theme", n);
        markThemePick();
      });
    });

    // 「过滤词」开关联动词库置灰
    var gw = $("gWords");
    if (gw) gw.addEventListener("change", syncWordsBox);

    // 大模型页（左列表 + 右编辑）
    mmBind();

    // 通用对话框（替代 confirm / prompt）
    dlgBind();

    /* 设置页左导航切换。一次绑定管所有项，不依赖 DOM 顺序。 */
    document.querySelectorAll(".set-nav-item").forEach(function (b) {
      b.addEventListener("click", function () {
        document.querySelectorAll(".set-nav-item").forEach(function (x) { x.classList.remove("on"); });
        b.classList.add("on");
        document.querySelectorAll("#settingsPage .pane").forEach(function (p) { p.hidden = true; });
        var target = document.getElementById(b.dataset.pane);
        if (target) target.hidden = false;
        var body = $("setBody");
        if (body) body.scrollTop = 0;
        // 提示词页：切过来时刷新卡片与状态（模板可能还没加载完）
        if (b.dataset.pane === "pane-prompt") pmSync();
      });
    });
    markThemePick();

    /* ================= 提示词页：模板卡片 + 编辑器 =================
       点卡片把正文填进编辑器（此时未保存），点「保存」才真正生效。
       卡片三种状态：
         绿框+圆点  编辑器内容 === 该模板原文（正在使用）
         白底细边   可点击
         无高亮     编辑器内容不等于任何模板（已自定义）
       关键：只要手改一个字就不再声称"正在使用某模板"，否则会误导。 */

    (function bindPromptPage() {
      var box = $("pmCards");
      if (box) {
        box.addEventListener("click", function (e) {
          // 删除按钮优先，别被卡片点击吃掉
          var del = e.target.closest("[data-del]");
          if (del) { e.stopPropagation(); pmDelete(del.dataset.del); return; }
          var card = e.target.closest("[data-id]");
          if (!card) return;
          // 点卡片任意位置（含圆点）都是切换 —— 切换是唯一的"选中"动作，
          // 不再区分"点圆点启用"和"点正文查看"（那套会让人误以为看了就是改了）
          pmSelect(card.dataset.id);
        });
      }
      var ta = $("gPrompt");
      if (ta) ta.addEventListener("input", pmSync);

      var sp = $("savePrompt");
      if (sp) sp.addEventListener("click", pmSave);
      var rp = $("resetPrompt");
      if (rp) rp.addEventListener("click", pmRestore);
      var np = $("pmNew");
      if (np) np.addEventListener("click", pmShowNew);
      var pok = $("pmNewOk");
      if (pok) pok.addEventListener("click", pmCreate);
      var pcx = $("pmNewCancel");
      if (pcx) pcx.addEventListener("click", pmHideNew);
      var pinput = $("pmNewName");
      if (pinput) {
        pinput.addEventListener("keydown", function (e) {
          if (e.key === "Enter") { e.preventDefault(); pmCreate(); }
          if (e.key === "Escape") pmHideNew();
        });
      }
    })();


    $("jumpBtn").addEventListener("click", function () { $("chatBody").scrollTop = $("chatBody").scrollHeight; });

    var backBtn = $("backBtn");
    if (backBtn) backBtn.addEventListener("click", function () { $("app").classList.remove("mobile-chat"); });

    var sp = $("splitter"), drag = false;
    if (sp) {
      sp.addEventListener("mousedown", function (e) { drag = true; sp.classList.add("drag"); document.body.style.cursor = "col-resize"; e.preventDefault(); });
      document.addEventListener("mousemove", function (e) {
        if (!drag) return;
        var r = $("workspace").getBoundingClientRect();
        var w = Math.max(340, Math.min(r.width * 0.62, r.right - e.clientX - 2));
        $("ops").style.flex = "0 0 " + w + "px";
      });
      document.addEventListener("mouseup", function () { drag = false; sp.classList.remove("drag"); document.body.style.cursor = ""; });
    }

    /* 全局设置 */
    $("gSchedRange").addEventListener("change", function () { gcfg().schedRange = this.value; });
    $("gSchedTime").addEventListener("change", function () { gcfg().schedTime = this.value; });

    /* 键盘 */
    document.addEventListener("keydown", function (e) {
      var lb = $("lightbox");
      if (e.key === "Escape" && lb && !lb.hidden) { lb.hidden = true; return; }
      if (document.activeElement === $("search")) return;
      if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
      if (st.view !== "chat") return;
      var ids = st.sessions.map(function (s) { return s.id; });
      var i = ids.indexOf(st.current);
      var next = e.key === "ArrowDown" ? Math.min(ids.length - 1, i + 1) : Math.max(0, i - 1);
      if (next !== i && ids[next]) { e.preventDefault(); selectSession(ids[next]); }
    });

    if ($("lbClose")) $("lbClose").addEventListener("click", function () { $("lightbox").hidden = true; });
    if ($("lightbox")) $("lightbox").addEventListener("click", function (e) {
      if (e.target === $("lightbox")) $("lightbox").hidden = true;
    });

    $("search").addEventListener("input", function () {
      var c = document.getElementById("clearSearch");
      if (c) c.hidden = !$("search").value;
    });
  }

  function showLightbox(src) {
    var box = $("lightbox"), stage = $("lbStage");
    // DOM 被删过一版，这里防一手：宁可开新窗口看大图，也不要点了没反应
    if (!box || !stage) { window.open(src, "_blank"); return; }
    stage.innerHTML = '<img src="' + src + '" alt="">';
    box.hidden = false;
  }

  /* ================= 模型配置 ================= */
  /* 服务商预设由后端 /api/ai/config 下发（含 base 和 model）。
     前端只在"后端完全连不上"时用这一份最小兜底，避免白屏。
     加服务商只改 backend/models.py 的 PRESETS，前端不用动。 */
  /* ================= 导出 Markdown =================
     格式取向：能被 Obsidian / Typora / GitHub 直接渲染，也能丢给别的模型读。
     图片/语音/文件只写路径引用不嵌 base64——否则一个群几十张图就是几十 MB 的 md。
  */
  var KIND_LABEL = {
    image: "图片", voice: "语音", video: "视频", file: "文件",
    emoticon: "表情", link: "链接", miniprogram: "小程序",
    chathistory: "聊天记录", location: "位置", card: "名片",
    channels: "视频号", pay: "转账", note: "笔记", solitaire: "接龙",
    call: "通话", quote: "引用", system: "系统"
  };

  function mdEscape(s) {
    // 只转义真正会破坏 Markdown 结构的字符；连字符、句点、中文标点不动，
    // 否则"京东-五兴"会变成"京东\-五兴"，读起来很脏
    return String(s == null ? "" : s)
      .replace(/\\/g, "\\\\")
      .replace(/([`*_\[\]|])/g, "\\$1")
      .replace(/^(\s*)([#>+-])(\s)/gm, "$1\\$2$3");
  }

  function mdBody(m) {
    var md = m.media || {};
    var t = (m.text || "").trim();
    switch (m.kind) {
      case "image":
        return md.md5
          ? "![图片](media/" + md.md5 + ".dat)\n\n> 原图接口：`/api/media/image?md5=" + md.md5 + "`"
          : "![图片](" + (md.filename || "图片不在本地") + ")";
      case "voice":
        return "[语音" + (md.duration ? " · " + md.duration + '"' : "") + (md.md5 ? " · " + md.md5 : "") + "]";
      case "video":
        return "[视频" + (md.duration ? " · " + md.duration + '"' : "") + "]" +
          (md.md5 ? "\n\n> 播放接口：`/api/media/video?md5=" + md.md5 + "`" : "");
      case "file":
        return "[文件] " + (md.filename || t || "") + (md.size ? "（" + Math.round(md.size / 1024) + " KB）" : "");
      case "emoticon":
        return "[表情]";
      case "link":
        return (md.title ? "[" + md.title + "](" + (md.url || "#") + ")" : (t || "[链接]")) +
          (md.desc ? "\n\n> " + md.desc : "");
      case "miniprogram":
        return "[小程序] " + (md.title || t || "");
      case "chathistory":
        return "[聊天记录] " + (md.title || "") + (md.count ? "（" + md.count + " 条）" : "");
      case "quote":
        var q = md.quote || {};
        return "> " + (q.author ? "**" + q.author + "**：" : "") + (q.text || "") + "\n\n" + mdEscape(t);
      case "system":
        return "*" + (t || "[系统消息]") + "*";
      default:
        if (t) return mdEscape(t);
        return "[" + (KIND_LABEL[m.kind] || m.kind) + "]";
    }
  }

  function fmtFull(ms) {
    var d = new Date(ms);
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) +
      " " + pad(d.getHours()) + ":" + pad(d.getMinutes());
  }

  function buildMarkdown(items, session) {
    var s = session || sessionById(st.current) || { name: "聊天记录", type: "c2c" };
    var sorted = items.slice().sort(function (a, b) { return (a.seq || 0) - (b.seq || 0); });
    var t0 = sorted.length ? sorted[0].seq : Date.now();
    var t1 = sorted.length ? sorted[sorted.length - 1].seq : Date.now();
    var now = new Date();

    var L = [];
    L.push("# " + mdEscape(s.name));
    L.push("");
    L.push("| 项目 | 内容 |");
    L.push("| --- | --- |");
    L.push("| 会话 | " + mdEscape(s.name) + (s.type === "room" ? "（群聊）" : "") + " |");
    L.push("| 消息范围 | " + fmtFull(t0) + " ~ " + fmtFull(t1) + " |");
    L.push("| 消息条数 | " + sorted.length + " 条（已选） |");
    L.push("| 导出时间 | " + now.getFullYear() + "-" + pad(now.getMonth() + 1) + "-" +
      pad(now.getDate()) + " " + pad(now.getHours()) + ":" + pad(now.getMinutes()) + " |");
    L.push("");
    L.push("---");
    L.push("");

    // 同一个人连续发言合并成一块，避免几十个孤立小段
    var prevName = null, prevDay = null, buf = [];
    function flush() {
      if (!buf.length) return;
      L.push(buf.join("\n\n"));
      L.push("");
      buf = [];
    }
    sorted.forEach(function (m) {
      var day = new Date(m.seq || 0).toDateString();
      /* normalizeMsg 已经把 sender 拍平成字符串了（见 165~177 行），
         这里不能再当对象取 .name —— 对字符串取 .name 是 undefined，
         结果所有消息都导出成「未知」，看起来像数据缺失。
         这就是之前导出全是"未知"的原因。 */
      var who = m.isSelf ? (st.self.name || "我") : (m.sender || "未知");
      if (day !== prevDay) {
        flush();
        L.push("## " + fmtFull(m.seq).slice(0, 10));
        L.push("");
        prevDay = day;
        prevName = null;           // 换天不合并
      }
      if (who !== prevName) {
        flush();
        L.push("**" + mdEscape(who) + "** · " + fmtFull(m.seq).slice(11));
        L.push("");
        prevName = who;
      }
      buf.push(mdBody(m));
    });
    flush();

    L.push("---");
    L.push("");
    L.push("*由 chatview 导出，只读，未向微信发送任何数据。*");
    return L.join("\n");
  }

  /* ================= 导出总结为 HTML =================
     目标：双击就能打开的独立文件，不依赖任何外部资源。

     总结的来源形态很多，导出必须通用：
       JSON 模板（内置三个）  → <div class="sec">        renderJsonSummary
       Markdown / 自定义提示词 → <section class="blk">   mdRender
       早期结果               → <h4>标题</h4> + 列表 / 文字
       定时任务               → 存的是模型原文（JSON 或 Markdown），没渲染过
     做法：先把这些形态统一拆成「标题 + 内容」的段落列表，再套一份报告模板。
     模板只认段落，不认具体标题 —— 自定义提示词写什么标题都能正常排版。

     样式写死一份专供导出（不从界面样式表抽取：抽取版踩过 button 重置、
     白底白卡片、字号继承三次坑）。所有段落同一套中性样式，
     不按标题关键字猜颜色 —— 自定义标题猜不准，猜出来整页像彩虹。 */

  // 导出模板里用 escHtml，和界面里的 esc 是同一套转义
  function escHtml(s) { return esc(s); }

  function exportCss() {
    return `
:root{--page:#f7f5f0;--ink:#17181a;--ink2:#45484d;--muted:#8a8d92;--rule:#dcd8ce;--rule2:#e9e5dc;--red:#c8401a;--red-l:#f07a4a;--gold:#94600a;--gold-soft:#f8ecd2;--dark:#18191b;--num:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",sans-serif}
*{box-sizing:border-box;margin:0;padding:0}
html{scroll-behavior:smooth;-webkit-text-size-adjust:100%}
body{background:var(--page);color:var(--ink);font:15.5px/1.8 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;-webkit-font-smoothing:antialiased}

/* ---- 报头：深色通栏 ---- */
.mast{background:var(--dark);color:#fff}
.mast-in{max-width:1080px;margin:0 auto;padding:56px 32px 44px;display:flex;align-items:flex-end;justify-content:space-between;gap:40px}
.kicker{display:flex;align-items:center;gap:12px;font-size:12.5px;font-weight:600;letter-spacing:.28em;color:var(--red-l);margin-bottom:16px}
.kicker::before{content:"";width:24px;height:2px;background:currentColor}
.mast h1{font-size:38px;line-height:1.25;font-weight:700;letter-spacing:.01em}
.meta{display:flex;flex-wrap:wrap;margin-top:16px;font-size:13px;color:#9a9ea5}
.meta span+span::before{content:"/";margin:0 11px;color:#4a4d53}
.stats{flex:none;display:flex}
.stat{text-align:right;padding-left:28px}
.stat+.stat{margin-left:28px;border-left:1px solid #34363b}
.stat b{display:block;font-size:42px;line-height:1;font-weight:300;font-variant-numeric:tabular-nums}
.stat span{display:block;margin-top:10px;font-size:12px;letter-spacing:.14em;color:#9a9ea5}

/* ---- 版面：窄目录 + 正文 ---- */
.wrap{max-width:1080px;margin:0 auto;padding:52px 32px 96px;display:grid;grid-template-columns:128px minmax(0,1fr);gap:56px;align-items:start}
.wrap.no-toc{display:block;max-width:844px}
.toc{position:sticky;top:32px;font-size:13px}
.toc-h{font-size:11.5px;letter-spacing:.24em;color:var(--muted);margin-bottom:12px}
.toc nav{display:flex;flex-direction:column}
.toc a{display:flex;gap:9px;padding:5px 0;color:var(--muted);text-decoration:none;line-height:1.5}
.toc a:hover{color:var(--ink)}
.toc a.on{color:var(--ink);font-weight:600}
.toc a.on .toc-n{color:var(--red)}
.toc-n{flex:none;font-family:var(--num);font-variant-numeric:tabular-nums;font-size:11.5px;padding-top:1px}
.toc-t{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.doc{min-width:0;max-width:780px;overflow-wrap:anywhere}

/* ---- 段落：黑色粗线开头，编号 + 标题 ---- */
.intro{margin-bottom:44px;font-size:16.5px;color:var(--ink2)}
.part{border-top:2px solid var(--ink);padding-top:16px;margin-bottom:60px;scroll-margin-top:24px}
.part-hd{display:flex;align-items:baseline;gap:14px;margin-bottom:22px}
.part-n{flex:none;font-family:var(--num);font-variant-numeric:tabular-nums;font-size:14px;font-weight:700;color:var(--red)}
.part-title{flex:1;min-width:0;font-size:23px;line-height:1.35;font-weight:700}
.part-c{flex:none;font-size:12.5px;color:var(--muted)}

/* ---- 正文基础 ---- */
.doc p{margin:0 0 12px}
.doc p:last-child{margin-bottom:0}
.doc strong{font-weight:700}
.doc a{color:inherit;text-decoration:underline;text-decoration-color:var(--red);text-decoration-thickness:1px;text-underline-offset:3px}
.doc a:hover{color:var(--red)}
.doc code{font-family:Consolas,"Cascadia Mono",Menlo,monospace;font-size:.86em;background:#ece8df;padding:1px 5px;border-radius:3px}
.doc ul,.doc ol{list-style:none}
.doc ul:not(.qlist)>li{position:relative;padding:11px 0 11px 24px;border-bottom:1px solid var(--rule2)}
.doc ul:not(.qlist)>li:first-child{padding-top:0}
.doc ul:not(.qlist)>li:first-child::before{top:calc(.9em - 1px)}
.doc ul:not(.qlist)>li:last-child{border-bottom:0;padding-bottom:0}
.doc ul:not(.qlist)>li::before{content:"";position:absolute;left:0;top:calc(11px + .9em - 1px);width:10px;height:2px;background:var(--ink)}
.doc ul>li:has(+li.li-why){border-bottom:0;padding-bottom:4px}
.doc ul>li.li-why{padding-top:0;font-size:14px;color:var(--muted)}
.doc ul>li.li-why::before{display:none}
.doc ol{counter-reset:o}
.doc ol>li{position:relative;padding:11px 0 11px 36px;border-bottom:1px solid var(--rule2);counter-increment:o}
.doc ol>li:last-child{border-bottom:0}
.doc ol>li::before{content:counter(o,decimal-leading-zero);position:absolute;left:0;top:13px;font-family:var(--num);font-variant-numeric:tabular-nums;font-size:13px;font-weight:700;color:var(--red)}
.doc blockquote{margin:14px 0;padding:2px 0 2px 18px;border-left:2px solid var(--ink);color:var(--ink2)}
.doc hr{border:0;border-top:1px solid var(--rule);margin:24px 0}
.doc p+ul,.doc p+ol,.doc ul+p,.doc ol+p,.doc ul+ul{margin-top:14px}
.rawtext{color:var(--ink2)}

/* ---- 结论：大字号，编号统一成 01 02 ---- */
.concl{counter-reset:c}
.concl-row{display:grid;grid-template-columns:44px minmax(0,1fr);align-items:baseline;padding:14px 0;border-bottom:1px solid var(--rule2)}
.concl-row:first-child{padding-top:0}
.concl-row:last-child{border-bottom:0;padding-bottom:0}
.concl-n{font-size:0;counter-increment:c}
.concl-n::before{content:counter(c,decimal-leading-zero);font:700 14px var(--num);color:var(--red)}
.concl-t{font-size:18px;line-height:1.7;font-weight:500}

/* ---- 话题分组：标题 + 摘要 + 发言记录 ---- */
.grp{padding-bottom:30px;margin-bottom:30px;border-bottom:1px dashed var(--rule)}
.grp:last-child{padding-bottom:0;margin-bottom:0;border-bottom:0}
.grp-head{margin-bottom:12px}
.grp-title{display:block;font-size:18.5px;font-weight:700;line-height:1.5}
.grp-sum{display:block;margin-top:4px;font-size:14.5px;color:var(--ink2)}
.qlist>li{padding:13px 0;border-top:1px solid var(--rule2)}
.qlist>li:last-child{padding-bottom:0}
.qlist>li.qi{display:grid;grid-template-columns:132px minmax(0,1fr);column-gap:24px}
.qi-meta{grid-column:1;grid-row:1/span 2;display:flex;flex-direction:column;padding-top:3px;font-size:13px;line-height:1.5}
.qi-who{font-weight:600;color:var(--ink)}
.qi-date{margin-top:2px;font-family:var(--num);font-variant-numeric:tabular-nums;font-size:11.5px;color:var(--muted)}
.qi-quote{grid-column:2}
.qi-quote:first-child,.qi-quote:first-child~.qi-why{grid-column:1/-1}
.qi-why,.qlist .why{position:relative;grid-column:2;margin-top:6px;padding-left:20px;font-size:13.5px;line-height:1.7;color:var(--muted)}
.qi-why::before,.qlist .why::before{content:"↳";position:absolute;left:0;top:0;color:var(--red)}
.empty-q{font-size:14px;color:var(--muted)}

/* ---- 存疑标记 ---- */
.dtag{display:inline-block;margin-left:8px;padding:0 7px;border-radius:3px;background:var(--gold-soft);color:var(--gold);font-size:12.5px;line-height:1.8;vertical-align:1px}
.doubt-only .dtag{margin:0 8px 0 0}

/* ---- 链接：说明在上，地址在下 ---- */
.linkrow{display:flex;flex-direction:column-reverse;padding:12px 0;border-bottom:1px solid var(--rule2)}
.linkrow:first-child{padding-top:0}
.linkrow:last-child{border-bottom:0;padding-bottom:0}
.linkrow .lkw{font-weight:500}
.doc .linkrow .lk{margin-top:2px;font-family:var(--num);font-variant-numeric:tabular-nums;font-size:12px;color:var(--muted);text-decoration:none;word-break:break-all}
.doc .linkrow .lk:hover{color:var(--red)}

.ft{display:flex;justify-content:space-between;gap:12px;padding-top:14px;border-top:1px solid var(--rule);font-size:12px;color:var(--muted)}

@media (max-width:900px){
  body{font-size:15px}
  .mast-in{display:block;padding:36px 18px 30px}
  .mast h1{font-size:27px}
  .stats{margin-top:26px}
  .stat{text-align:left;padding-left:0}
  .stat+.stat{padding-left:24px;margin-left:24px}
  .stat b{font-size:30px}
  .wrap{display:block;padding:0 0 56px}
  .wrap.no-toc{padding-top:32px}
  .toc{position:sticky;top:0;z-index:5;margin-bottom:32px;padding:0 18px;background:rgba(247,245,240,.95);-webkit-backdrop-filter:blur(8px);backdrop-filter:blur(8px);border-bottom:1px solid var(--rule)}
  .toc-h{display:none}
  .toc nav{flex-direction:row;gap:20px;overflow-x:auto;scrollbar-width:none}
  .toc nav::-webkit-scrollbar{display:none}
  .toc a{flex:none;padding:12px 0 10px;border-bottom:2px solid transparent}
  .toc a.on{border-bottom-color:var(--red)}
  .toc-t{overflow:visible}
  .doc{padding:0 18px}
  .part{margin-bottom:48px;scroll-margin-top:60px}
  .part-title{font-size:20px}
  .concl-row{grid-template-columns:34px minmax(0,1fr)}
  .concl-t{font-size:16.5px}
  .qlist>li.qi{display:block}
  .qi-meta{flex-direction:row;align-items:baseline;gap:10px;padding:0;margin-bottom:4px}
  .qi-date{margin:0}
}
@media print{
  body{background:#fff;font-size:11.5pt}
  .mast{background:none;color:var(--ink);border-bottom:2px solid var(--ink)}
  .mast-in{padding:0 0 18px}
  .kicker{color:var(--red)}
  .meta,.stat span{color:var(--muted)}
  .stat+.stat{border-color:var(--rule)}
  .toc{display:none}
  .wrap,.wrap.no-toc{display:block;max-width:none;padding:24px 0 0}
  .doc{max-width:none}
  .grp,.concl-row,.qlist>li,.linkrow{break-inside:avoid}
  .part-hd{break-after:avoid}
}
`;
  }

  /* 导出页的小脚本：滚动时高亮当前段落的目录项。没有它页面也完整可读。 */
  function exportJs() {
    return "(function(){var l=document.querySelectorAll('.toc a');" +
      "if(!l.length||!('IntersectionObserver' in window))return;var m={};" +
      "l.forEach(function(a){m[a.getAttribute('href').slice(1)]=a});" +
      "function on(a){l.forEach(function(x){x.classList.toggle('on',x===a)});" +
      "if(window.innerWidth<=900){var n=a.parentNode;n.scrollLeft=a.offsetLeft-n.clientWidth/2+a.clientWidth/2}}" +
      "var o=new IntersectionObserver(function(es){es.forEach(function(e){if(e.isIntersecting&&m[e.target.id])on(m[e.target.id])})}," +
      "{rootMargin:'-15% 0px -75% 0px'});" +
      "document.querySelectorAll('.part').forEach(function(s){o.observe(s)});on(l[0])})();";
  }

  /* ---------- 第一步：把各种形态的正文统一成段落列表 ---------- */

  /* 正文转 DOM。定时任务存的是模型原文，先走一遍界面同款渲染。 */
  function exportSource(body, labels) {
    var src = String(body || "").trim();
    var box = document.createElement("div");
    box.innerHTML = /^</.test(src) ? src
      : (parseSummaryJson(src) ? normBody(src, labels) : (legacyText(src) || normBody(src, labels)));
    // 外面只包了一层无类名的 div：剥掉，否则整篇会被当成一个无标题段
    for (;;) {
      var kids = Array.prototype.filter.call(box.childNodes, function (n) {
        return n.nodeType === 1 || (n.nodeType === 3 && n.nodeValue.trim());
      });
      if (kids.length !== 1 || kids[0].tagName !== "DIV" || kids[0].className) break;
      box.innerHTML = kids[0].innerHTML;
    }
    return box;
  }

  /* 一段内容是否只有文字（没有列表、卡片等结构）。
     这种段落可能是没解析开的原文，值得再试着解析一次。 */
  function textOnly(nodes) {
    function flat(n) {
      return n.nodeType !== 1 || n.tagName === "BR" ||
        (/^(P|DIV)$/.test(n.tagName) && Array.prototype.every.call(n.childNodes, function (c) {
          return c.nodeType !== 1 || c.tagName === "BR";
        }));
    }
    return nodes.length > 0 && nodes.every(flat);
  }

  function nodesText(nodes) {
    return nodes.map(function (n) {
      if (n.nodeType === 3) return n.nodeValue;
      if (n.nodeType !== 1) return "";
      if (n.tagName === "BR") return "\n";
      var t = "";
      n.childNodes.forEach(function (c) {
        t += c.nodeType === 3 ? c.nodeValue : (c.tagName === "BR" ? "\n" : c.textContent);
      });
      return t + "\n\n";
    }).join("");
  }

  /* 早期纯文本模板的格式（没有 ## 标记，段与段之间空一行）：
         一句话结论
         正文……

         重点内容

         ### 小标题
         摘要：一句话
         发言人 · 11/27：「原话」
         → 解读
     顶层标题是「短、独立成行、后面跟内容或 ### 分组」的行；### 分组渲染成卡片。
     认出的标题少于 2 个就不算这种格式，返回 null。 */
  function legacyText(t) {
    if (/^#{1,2}\s/m.test(t)) return null;
    var groups = [], cur = [];
    t.replace(/\r\n/g, "\n").split("\n").forEach(function (l) {
      if (l.trim()) cur.push(l.trim());
      else if (cur.length) { groups.push(cur); cur = []; }
    });
    if (cur.length) groups.push(cur);

    function isHead(g, next) {
      var h = g[0];
      if (h.length > 20 || /[。！？.!?，,；;：:」]$/.test(h)) return false;
      if (/^(#|[-*+·•→>]|\d+[.、)]|https?:)/.test(h)) return false;
      return g.length >= 2 || !!(next && /^###\s/.test(next[0]));
    }
    function linkify(s) {
      return esc(s).replace(/https?:\/\/[^\s<>"'，。、；）)」]+/g, function (u) {
        return '<a href="' + u + '" target="_blank" rel="noreferrer">' + u + "</a>";
      });
    }
    function lines(ls) {
      if (!ls.length) return "";
      if (ls.length === 1 && !/^→/.test(ls[0])) return "<p>" + linkify(ls[0]) + "</p>";
      return "<ul>" + ls.map(function (l) {
        var why = /^(→|->)/.test(l);
        return "<li" + (why ? ' class="li-why"' : "") + ">" + linkify(l.replace(/^[-·•]\s*/, "")) + "</li>";
      }).join("") + "</ul>";
    }
    function card(g) {
      var title = g[0].replace(/^#+\s*/, ""), sum = "", items = [];
      g.slice(1).forEach(function (l) {
        var m = l.match(/^摘要[：:]\s*(.*)$/);
        if (m) { sum = m[1]; return; }
        if (/^(→|->)/.test(l) && items.length) {
          var last = items[items.length - 1];
          last.why += (last.why ? " " : "") + l.replace(/^(→|->)\s*/, "");
          return;
        }
        var q = l.match(/^(.{1,40}?)\s*[·|]\s*([^：:]{1,16})[：:]\s*(.+)$/);
        items.push(q ? { who: q[1], date: q[2], quote: q[3], why: "" } : { who: "", date: "", quote: l, why: "" });
      });
      return '<div class="grp"><div class="grp-head"><div class="grp-txt">' +
        '<span class="grp-title">' + esc(title) + "</span>" +
        (sum ? '<span class="grp-sum">' + esc(sum) + "</span>" : "") + "</div></div>" +
        (items.length ? '<div class="grp-body"><ul class="qlist">' + items.map(function (it) {
          return '<li class="qi">' +
            (it.who ? '<div class="qi-meta"><span class="qi-who">' + esc(it.who) + "</span>" +
              '<span class="qi-date">' + esc(it.date) + "</span></div>" : "") +
            '<div class="qi-quote">' + linkify(it.quote) + "</div>" +
            (it.why ? '<div class="qi-why">' + linkify(it.why) + "</div>" : "") + "</li>";
        }).join("") + "</ul></div>" : "") + "</div>";
    }

    var secs = [], heads = 0, sec = null;
    groups.forEach(function (g, i) {
      if (isHead(g, groups[i + 1])) {
        sec = { title: g[0], html: lines(g.slice(1)) };
        secs.push(sec);
        heads++;
        return;
      }
      if (!sec) { sec = { title: "", html: "" }; secs.push(sec); }
      sec.html += /^###\s/.test(g[0]) ? card(g) : lines(g);
    });
    if (heads < 2) return null;
    return secs.map(function (s) {
      return s.title ? '<div class="sec"><div class="sec-h">' + esc(s.title) + "</div>" + s.html + "</div>" : s.html;
    }).join("");
  }

  /* 把纯文字再解析一次，认不出结构返回 null（保持原样显示）。
     典型：早期结果把 {"type":"json_object","content":…} 整串当正文存了。 */
  function reparseText(text, labels) {
    var t = String(text || "").trim();
    if (!t) return null;
    var obj = parseSummaryJson(t);
    if (obj && obj.__raw) {
      return reparseText(obj.__raw, labels) || obj.__raw.split(/\n{2,}/).map(function (p) {
        return "<p>" + esc(p.trim()).replace(/\n/g, "<br>") + "</p>";
      }).join("");
    }
    if (obj) return renderJsonSummary(obj, labels);
    var lg = legacyText(t);
    if (lg) return lg;
    if (/^#{1,6}\s/m.test(t)) return mdRender(t);
    var g = guessHeadings(t);
    return g ? mdRender(g) : null;
  }

  /* 按标题切段。认三种标题：.sec-h（JSON）、.blk-head（Markdown）、<h1>~<h6>（早期）。
     标题之前的内容归入一个无标题段（导言）；中间的无标题块并入上一段。 */
  function splitSections(box, depth, labels) {
    var out = [], cur = null;
    function start(title) { cur = { title: title, nodes: [] }; out.push(cur); }
    function add(n) { if (!cur) start(""); cur.nodes.push(n); }

    Array.prototype.slice.call(box.childNodes).forEach(function (n) {
      if (n.nodeType === 8 || (n.nodeType === 3 && !n.nodeValue.trim())) return;
      if (n.nodeType === 1) {
        if (n.classList.contains("sec") || (n.tagName === "SECTION" && n.classList.contains("blk"))) {
          var h = n.querySelector(":scope > .sec-h, :scope > .blk-head");
          var title = h ? (h.querySelector(".blk-title") || h).textContent.trim() : "";
          if (h) h.remove();
          var inner = n.querySelector(":scope > .md-body") || n;
          if (title) start(title);
          Array.prototype.slice.call(inner.childNodes).forEach(add);
          return;
        }
        if (/^H[1-6]$/.test(n.tagName)) { start(n.textContent.trim()); return; }
      }
      add(n);
    });

    // 只有文字的段再解析一次（只做一层，避免反复套娃）
    var res = [];
    out.forEach(function (s) {
      if (!depth && textOnly(s.nodes)) {
        var html = reparseText(nodesText(s.nodes), labels);
        if (html) {
          var b = document.createElement("div");
          b.innerHTML = html;
          var subs = splitSections(b, 1, labels);
          if (subs.length) {
            if (!subs[0].title) subs[0].title = s.title;
            res.push.apply(res, subs);
            return;
          }
        }
      }
      res.push(s);
    });

    var merged = [];
    res.forEach(function (s) {
      var last = merged[merged.length - 1];
      if (!s.title && last) { last.nodes.push.apply(last.nodes, s.nodes); return; }
      merged.push(s);
    });
    return merged;
  }

  /* 把散落的文字和 <br> 收进 <p>；连续两个 <br> 视为分段。 */
  var EXPORT_BLOCK = /^(DIV|UL|OL|P|BLOCKQUOTE|HR|SECTION|TABLE|PRE|H[1-6])$/;
  function wrapLoose(el) {
    var run = [];
    function blank(n) { return n.nodeName === "BR" || (n.nodeType === 3 && !n.nodeValue.trim()); }
    function flush(before) {
      while (run.length && blank(run[0])) run.shift().remove();
      while (run.length && blank(run[run.length - 1])) run.pop().remove();
      if (run.length) {
        var tmp = document.createElement("div");
        run.forEach(function (n) { tmp.appendChild(n); });
        tmp.innerHTML.split(/(?:<br\s*\/?>\s*){2,}/i).forEach(function (part) {
          if (!part.trim()) return;
          var p = document.createElement("p");
          p.innerHTML = part;
          el.insertBefore(p, before);
        });
      }
      run = [];
    }
    Array.prototype.slice.call(el.childNodes).forEach(function (n) {
      if (n.nodeType === 8) { n.remove(); return; }
      if (n.nodeType === 1 && EXPORT_BLOCK.test(n.tagName)) { flush(n); return; }
      run.push(n);
    });
    flush(null);
  }

  /* 去掉界面专用的交互部件：导出是静态文件，内容全部展开。 */
  function tidyExport(el) {
    el.querySelectorAll(".grp-tog, .blk-line, .blk-num").forEach(function (n) { n.remove(); });
    el.querySelectorAll("[hidden]").forEach(function (n) { n.removeAttribute("hidden"); });
    el.querySelectorAll("button").forEach(function (b) {
      var d = document.createElement("div");
      d.className = b.className;
      while (b.firstChild) d.appendChild(b.firstChild);
      b.replaceWith(d);
    });
    // 早期结果把「→ 解读」拆成了独立条目，标出来缩进显示，挂在上一条下面
    el.querySelectorAll("li").forEach(function (li) {
      if (!li.closest(".qlist") && /^\s*(→|->)/.test(li.textContent)) li.classList.add("li-why");
    });
    wrapLoose(el);
  }

  /* 目录上的条目数：按这一段的主要单位数，数不出来就不显示。 */
  function exportCount(el) {
    var sels = [".grp", ".concl-row", ".linkrow", "li:not(.li-why)"];
    for (var i = 0; i < sels.length; i++) {
      var n = el.querySelectorAll(sels[i]).length;
      if (n) return n;
    }
    return 0;
  }

  function exportSections(body, labels) {
    return splitSections(exportSource(body, labels), 0, labels).map(function (s) {
      var c = document.createElement("div");
      s.nodes.forEach(function (n) { c.appendChild(n); });
      tidyExport(c);
      return { title: s.title, html: c.innerHTML.trim(), count: s.title ? exportCount(c) : 0 };
    }).filter(function (s) { return s.html; });
  }

  /* ---------- 第二步：套报告模板 ---------- */

  function buildSummaryHtml(rec) {
    var name = rec.name || "聊天总结";
    var date = recTs(rec) ? dayKey(recTs(rec)) : (rec.date || "");
    var hm = recHM(rec);
    var when = (date + " " + hm).trim();
    var secs = exportSections(rec.body, rec.labels);
    var intro = secs.length && !secs[0].title ? secs.shift() : null;

    var meta = [];
    if (when) meta.push(when);
    if (rec.range) meta.push("范围 " + rec.range);
    if (rec.task) meta.push(rec.task);
    if (rec.promptLabel) meta.push("模板 " + rec.promptLabel);
    if (rec.model) meta.push(rec.model);

    var stats = "";
    if (rec.count) stats += '<div class="stat"><b>' + escHtml(rec.count) + "</b><span>条消息</span></div>";
    if (secs.length) stats += '<div class="stat"><b>' + secs.length + "</b><span>个板块</span></div>";

    var toc = "", parts = "";
    secs.forEach(function (s, i) {
      var id = "s" + (i + 1);
      var no = String(i + 1).padStart(2, "0");
      toc += '<a href="#' + id + '" title="' + escHtml(s.title) + '">' +
        '<span class="toc-n">' + no + '</span><span class="toc-t">' + escHtml(s.title) + "</span></a>";
      parts += '<section class="part" id="' + id + '">' +
        '<div class="part-hd"><span class="part-n">' + no + "</span>" +
        '<h2 class="part-title">' + escHtml(s.title) + "</h2>" +
        (s.count ? '<span class="part-c">' + s.count + " 条</span>" : "") + "</div>" +
        '<div class="part-body">' + s.html + "</div></section>\n";
    });
    var withToc = secs.length >= 2;

    return '<!DOCTYPE html>\n<html lang="zh-CN">\n<head>\n' +
      '<meta charset="utf-8">\n' +
      '<meta name="viewport" content="width=device-width,initial-scale=1">\n' +
      "<title>" + escHtml(name) + (date ? " · " + escHtml(date) : "") + "</title>\n" +
      "<style>" + exportCss() + "</style>\n</head>\n<body>\n" +
      '<header class="mast"><div class="mast-in">' +
        '<div class="mast-l"><div class="kicker">聊天简报</div>' +
        "<h1>" + escHtml(name) + "</h1>" +
        (meta.length ? '<div class="meta">' + meta.map(function (m) {
          return "<span>" + escHtml(m) + "</span>";
        }).join("") + "</div>" : "") + "</div>" +
        (stats ? '<div class="stats">' + stats + "</div>" : "") +
      "</div></header>\n" +
      '<div class="wrap' + (withToc ? "" : " no-toc") + '">\n' +
      (withToc ? '<aside class="toc"><div class="toc-h">目录</div><nav>' + toc + "</nav></aside>\n" : "") +
      '<main class="doc">\n' +
        (intro ? '<div class="intro">' + intro.html + "</div>\n" : "") +
        parts +
        '<footer class="ft"><span>由 chatview 生成</span><span>' + escHtml(when) + "</span></footer>\n" +
      "</main>\n</div>\n" +
      (withToc ? "<script>" + exportJs() + "</script>\n" : "") +
      "</body>\n</html>";
  }

  /* 文件名里不能有 \ / : * ? " < > | */
  function safeFileName(s) {
    return String(s || "").replace(/[\\/:*?"<>|]/g, "-").replace(/\s+/g, " ").trim();
  }

  /* 按记录 id 导出，三处共用。 */
  function exportSummary(rid) {
    var rec = findLoaded(rid);
    if (!rec) { toast("找不到这条总结"); return; }
    if (!rec.body) { toast("这份总结是空的"); return; }

    var html = buildSummaryHtml(rec);
    var t = recTs(rec);
    var stamp = t ? dayKey(t).replace(/-/g, "") + "_" + recHM(rec).replace(":", "")
      : (rec.date || "").replace(/[^\d]/g, "") + "_" + (rec.hm || "").replace(/[^\d]/g, "");
    var fname = safeFileName(rec.name + "_" + stamp) + ".html";

    var blob = new Blob([html], { type: "text/html;charset=utf-8" });
    var url = URL.createObjectURL(blob);
    var a = document.createElement("a");
    a.href = url;
    a.download = fname;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
    toast("已导出 " + fname);
  }

  async function exportMarkdown() {
    var sel = selSet();
    if (!sel.size) { toast("先选择要导出的消息"); return; }

    /* 和生成总结同理：选中可能横跨几万条，页面只有最近 30 条。
       原来直接 realMsgs().filter()，选中的消息只要不在当前页就会提示
       "不在当前已加载范围"，等于导出功能对大多数选中无效。 */
    var items;
    {
      toast("正在取选中消息…");
      try {
        var resp = await fetch("/api/messages/byids", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ session: st.current, ids: Array.from(sel) }),
        });
        if (!resp.ok) throw new Error("HTTP " + resp.status);
        var d = await resp.json();
        items = (d.items || []).map(function (raw) {
          return normalizeMsg(raw, null);
        }).filter(Boolean);
      } catch (e) {
        toast("导出失败：" + e.message);
        return;
      }
    }
    if (!items.length) { toast("没有可导出的消息"); return; }

    var s = sessionById(st.current) || { name: "聊天记录" };
    var md = buildMarkdown(items, s);
    var d = new Date();
    var stamp = d.getFullYear() + pad(d.getMonth() + 1) + pad(d.getDate()) + "_" + pad(d.getHours()) + pad(d.getMinutes());
    var safe = String(s.name).replace(/[\\/:*?"<>|]/g, "_").slice(0, 40);
    var name = safe + "_" + stamp + ".md";

    var blob = new Blob([md], { type: "text/markdown;charset=utf-8" });
    var url = URL.createObjectURL(blob);
    var a = document.createElement("a");
    a.href = url;
    a.download = name;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
    toast("已导出 " + items.length + " 条 → " + name);
  }

  /* ================= 定时任务（本群配置 → 任务列表） ================= */
  /* 任务列表每次用到都从接口取，前端不写任务：
     任务由后端在保存群配置时派生，运行记录由调度器写。 */
  async function loadTasks() {
    var resp = await fetch("/api/tasks", { cache: "no-store" });
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    var d = await resp.json();
    st.tasks = (d && Array.isArray(d.items)) ? d.items : [];
    return st.tasks;
  }

  function lastRunText(task) {
    if (!task || !task.last) return "上次运行：暂无记录";
    return "上次运行：" + task.last +
      (task.lastOk === false ? "（失败" + (task.lastNote ? "：" + task.lastNote : "") + "）" : "");
  }

  /* 任务列表里的「立即执行」：同步执行，可能要几十秒，期间按钮显示执行中。 */
  async function runTaskNow(tid) {
    if (st.taskRunning) { toast("有任务正在执行，请稍候"); return; }
    st.taskRunning = tid;
    renderTasks();
    try {
      var resp = await fetch("/api/tasks/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id: tid })
      });
      var d = {};
      try { d = await resp.json(); } catch (e) {}
      if (!resp.ok || !d.ok) toast("执行失败：" + (d.message || d.note || "HTTP " + resp.status));
      else toast("执行完成：" + (d.note || "已生成"));
    } catch (e) {
      toast("执行失败：" + e.message);
    } finally {
      st.taskRunning = null;
    }
    refreshResultViews();
    try { await loadTasks(); } catch (e) {}
    renderTasks();
  }

  /* 任务列表里的开关：改的是这个群的「每天自动整理」，后端据此更新任务。
     和本群配置面板里的开关是同一个值，两边不会对不上。 */
  async function toggleTask(tid, on) {
    var task = st.tasks.find(function (t) { return t.id === tid; });
    var sid = task && task.sids && task.sids[0];
    if (!sid) { toast("这个任务没有绑定会话"); return; }
    try {
      var resp = await fetch("/api/group-config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sid: sid, schedOn: on })
      });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      if (st.cfg[sid]) st.cfg[sid].schedOn = on;
      toast(task.name + (on ? " 已启用" : " 已暂停"));
    } catch (e) {
      toast("保存失败：" + e.message);
    }
    try { await loadTasks(); } catch (e) {}
    renderTasks();
  }

  /* ================= 轮询：新消息自动出现 =================
     改版时把旧的 pollStatus/liveRefresh 删掉了，导致任何新消息都不会自己出现。
     这里的原则是"只更新数据，不打断浏览"：
       - 用户正在滚动看历史时，不往列表里插新消息（会把视线顶走）
       - 选中的消息、当前打开的会话、已加载的分页，全部保留
     有变化时只重绘会话列表；聊天区在"用户已滚到底部"时才追加新消息。
  */
  var POLL_MS = 3000;

  function nearBottom() {
    var b = $("chatBody");
    if (!b) return true;
    return b.scrollHeight - b.scrollTop - b.clientHeight < 80;
  }

  async function pollOnce() {
    if (document.hidden) return;
    if (st.loading || st.genTimer) return;      // 正在加载或生成时让路

    var res;
    try {
      res = await fetchSessions();
    } catch (e) { return; }                     // 网络抖动静默跳过，下一轮再试

    var fresh = res.sessions || [];
    // 会话列表有任何变化（时间/未读/顺序）就重绘列表
    var changed = fresh.length !== st.sessions.length;
    if (!changed) {
      for (var i = 0; i < fresh.length; i++) {
        var a = fresh[i], b = sessionById(a.id);
        if (!b || a.lastTime !== b.lastTime || a.unread !== b.unread ||
            a.lastText !== b.lastText || a.name !== b.name) { changed = true; break; }
      }
    }
    if (changed) {
      st.sessions = fresh;
      st.hidden = res.hidden || st.hidden;
      renderSessions();
    }

    // 当前会话：只比对最后一条消息的 seq
    if (!st.current) return;
    var cur = st.msgs[st.current];
    if (!cur || !cur.length) return;
    var lastSeq = cur[cur.length - 1].seq || 0;
    var head;
    try {
      head = await fetchPage(st.current, null);
    } catch (e) { return; }
    var items = (head && head.items) || [];
    if (!items.length) return;
    var newest = items[items.length - 1].seq || 0;
    if (newest <= lastSeq) return;              // 没有更新的

    // 有新消息：只有在"已经在底部"或"没选中任何消息"时才自动追加
    var stick = nearBottom() && selSet().size === 0;
    var added = items.filter(function (m) {
      return !cur.some(function (o) { return o.id === m.id; });
    });
    if (!added.length) return;
    st.msgs[st.current] = cur.concat(added);
    if (stick) {
      renderChat();
      $("chatBody").scrollTop = $("chatBody").scrollHeight;
    } else {
      // 用户在看历史：只提示，不动布局
      toast("有 " + added.length + " 条新消息");
    }
    renderSessions();
  }

  function startPolling() {
    if (st.pollTimer) clearInterval(st.pollTimer);
    st.pollTimer = setInterval(function () {
      pollOnce().catch(function () { /* 轮询永不影响页面 */ });
    }, POLL_MS);
  }

  /* ================= 启动 ================= */
  async function loadSessions() {
    st.sessionStatus = "loading";
    renderSessions();
    var result;
    try {
      result = await fetchSessions();
    } catch (error) {
      st.sessionStatus = "error";
      renderSessions();
      return;
    }
    st.self = result.self || st.self;
    st.sessions = result.sessions || [];
    st.hidden = result.hidden || [];
    st.sessionStatus = "ready";

    // 折叠状态存后端，加载一次；失败就当没折叠，不影响主流程
    try {
      var cd = await readAPI("/api/collapsed");
      st.collapsedIds = (cd && cd.ids) || [];
    } catch (e) {
      st.collapsedIds = [];
    }

    $("meAvatar").style.background = colorOf(st.self.username || st.self.name || "");
    $("meAvatar").innerHTML = "<span>" + esc(initials(st.self.name || "")) + "</span>" +
      (st.self.avatar ? '<img src="/api/avatar?u=' + encodeURIComponent(st.self.username) + '" alt="" onerror="this.remove()">' : "");
    $("meName").textContent = st.self.name || "本地记录";
    renderSessions();

    var initial = null;
    try { initial = new URLSearchParams(location.hash.slice(1)).get("session"); } catch (e) {}
    var target = sessionById(initial) || st.sessions[0];
    if (target) selectSession(target.id);
  }

  function boot() {
    var saved = LS.get("chatview.theme", null);
    if (!saved) {
      var dark = false;
      try { dark = matchMedia("(prefers-color-scheme: dark)").matches; } catch (e) {}
      document.documentElement.dataset.theme = dark ? "dark" : "light";
    }
    bind();
    // 先从后端拿提示词模板，再加载会话 —— 保证第一次生成就用对格式
    loadPresets().then(function (d) {
      if (!d) return;
      if (d["default"]) st.uiPrompt = d["default"];
      if (d.defaults && typeof d.defaults === "object") st.uiDefaults = d.defaults;
      // 重建全局配置：此时才拿到后端的默认值
      st.gcfg = null;
    }).catch(function () {}).then(function () {
      // 全局配置失败重试一次；无论成败都继续加载会话。
      // 原来写成 then(加载会话).catch(重试).then(加载会话)，成功路径也会走到第二个 then，
      // 每次打开页面会话、消息、模型列表都加载两遍。
      return loadGlobalCfg().catch(function () { return loadGlobalCfg(); }).catch(function () {});
    }).then(function () {
      mmLoad();
      return loadSessions();
    }).catch(function () {}).then(function () {
      startPolling();
    });
  }

  boot();
})();
