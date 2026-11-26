# 聊天页

从本机微信**正在使用的**库增量同步到本地明文缓存，再用本地 HTTP 服务提供页面。
微信收到新消息，页面 2 秒内就能看到——不是"某次导出的快照"。

## 一图看懂

```
微信进程                     我们                    浏览器
─────────                   ─────                   ───────
源库(加密) ──只读──> sync.py ──解密──> cache/(明文) ──只读──> server.py ──HTTP──> 页面
（backend/）
   + WAL          │                        ↑
                  └── 重放 WAL 新帧 ───────┘
```

**本质只有三件事**：① 首次把主库解密一份（2.96s，一次性）② 每 2 秒把 WAL 里的新提交重放到这份副本上（毫秒级）③ 判断不出来时，整库重解那一个库。

其余所有代码，都在回答同一个问题：**"这次变化，我到底读全了没有？"** 复杂度的来源在这里，不在解密本身。

## 打开

~~~powershell
cd $env:USERPROFILE\.wechat_mcp\chatview
.\scripts\setup-env.bat     # 一次性：建 .venv、装依赖
.\scripts\start.bat         # 启动；已在运行会提示而不重复起
~~~

访问 <http://127.0.0.1:8899/>。服务只绑定 `127.0.0.1`。

改了代码要重启：`.\scripts\start.bat --restart`。
后台常驻：`.\scripts\start-bg.bat`，停止：`.\scripts\stop.bat`。

首次启动会解 11 个库（627MB，实测 2.96s），之后复用 `cache/`，启动 0.3s。
源库路径取自 `keys.json` 的 `_db_dir`，可用 `--source` 覆盖。

## 同步怎么工作

### 主干：三条路

每次 tick（2 秒）只可能走三条路之一：

| 路 | 条件 | 做什么 | 频率（实测） |
|---|---|---|---|
| **A 无事** | 源库和 WAL 的 `(size, mtime)` 都没变 | 只刷新 `synced_at`，立刻返回 | 99% |
| **B 增量** | WAL 有新帧 | 按帧 `seek+read`，解出页覆盖到缓存 | 每几秒 |
| **C 重解** | 说不清、或确认读不全 | 整库解密那一个库 | 应 < 2 次/天 |

### 支路：checkpoint 换世代（每天约 5,400 次，所以必须快）

微信每 **16 秒左右**就做一次 checkpoint（实测 32 秒内 `session.db`/`message_2.db` 各 +2）。

checkpoint 做两件事：把 WAL 里已提交的页写回主库，然后**重置 WAL**——只重写头部 32 字节（换 `salt1/salt2`、`cp_seq` +1），**文件长度不变**，帧区数据原地保留。

这意味着两件事必须分清：

- **主库变了**，但变化来源是我们上一世代写过的那些页 → **只重读那几页**（通常 < 10 页，几十 KB）
- 如果每代都整库重解：`message_2.db` 75MB × 5,400 次/天 = **401 GB/天读盘**，持续 4.6 MB/s。这正是早先那个 bug（11 分钟重解 8 次、读盘 1.93 MB/s）。**所以"换代只重读自写页"这条快路径是必须的，不是优化。**

### 判据：怎么算"读全了"

| 判断 | 用什么 | 为什么不能用别的 |
|---|---|---|
| 有没有新数据 | WAL `(size, mtime_ns)` | `wal_size > applied` 恒真（WAL 不截断、换世代后 applied 归 32） |
| 换了几代 | WAL 头 `[12,16)` 的 `cp_seq` 差值 | 只能比 salt 判断"变了"，判断"变了几次"必须用序号 |
| 丢了页没有 | 主库 vs **自己上次观测的主库** | 不能跟缓存比：WAL 的页先落缓存，缓存本来就该更大 |
| 重建读全了没有 | 页数 + page 1 的 **change counter** | 大小不够（提交通常不改大小）、mtime 不够（微信每 2s 改）、`cp_seq` 不够（TRUNCATE 后归 0 会撞上旧值） |
| 盘子变没变 | page 1 解密后的 `[24:28]` | change counter 是 SQLite 每次写事务必 +1 的字段，解密 4KB 就能读 |

### 换世代时补读旧尾巴

`checkpoint(RESTART)` 之后，旧 WAL 的帧区还在原地。如果旧世代末尾还有我们**没来得及消费**的已提交帧，光重读"自己写过的页"会漏掉它们。

修法：用**旧 salt** 从 `applied` 往后扫，读到 salt 不符就停。判据是「看游标处帧头的 salt」，不是「用 `wal_size` 推算新世代写到哪」——后者会被残留旧帧骗到，误判"已覆盖"。

> 这段（`_recover_tail`，89 行 / 13 分支）是**可以砍掉的**。砍掉的代价是：极端时序下（提交发生在两次 tick 之间、紧接着又 checkpoint）可能漏掉那一笔，靠下一轮 change counter 差异兜底重解。是否保留见 `TODO.md`。

### WAL 被清零

微信可能 `checkpoint(TRUNCATE)` 把 WAL 变成 0 字节。此时旧游标（比如 12392）对一张新 WAL 毫无意义，而新世代第一笔提交往往比它短，会被 `wal_size > applied` 判掉、永久漏掉。

修法：`wal_size < 32` 或 `wal_size < applied` 时，`applied` 归 32、`pages` 清空、`salt` 置 None。**只要三行，但真会漏消息，必须留。**

### 状态与崩溃自愈

状态存在 `cache/_sync_state.json`（源库 size/mtime、WAL salt、`cp_seq`、已消费偏移），重启秒开。
启动时把 `wal_mtime` 打脏强制重扫一次 WAL：万一上次是"WAL 应用完、状态还没落盘"就被杀，`applied` 会偏小，重扫时 `wal_size > applied` 成立，那几页会被幂等重放补回来（`test_wal_sync.py` 有对应用例）。

### 读写并发

缓存文件被逐页改写，所以**读端必须持同一把锁**（`syncer.lock`）。不持锁会读到"半个事务"（两页提交只落了第一页）；`reload()` 若不整段持锁，还会出现 `session_tables` 为空的窗口，把有消息的会话显示成 0 条。

`immutable=1` **不能去掉**：实测 `mode=ro` 会在缓存目录自己创建 `-wal`/`-shm` 并开始读它们，那是凭空多一层 WAL；`immutable=1` 才是真正的纯读。

## 接口

| 接口 | 说明 |
|---|---|
| `GET /api/sessions` | 会话列表（含置顶、草稿、未读、成员数、有无头像） |
| `GET /api/messages?session=<id>&limit=30` | 一页消息，带 `items/hasMore/total/nextBefore` |
| `GET /api/messages?...&before=<cursor>` | 用上一页的 `nextBefore` 翻更早的消息 |
| `GET /api/status` | 每个库的同步时间、重建次数、错误；`tickAt` 是心跳，`latestMessage` 是最新一条消息时间 |
| `GET /api/avatar?u=<username>` | 真头像（`head_image.db` 里的明文 JPEG） |
| `GET /api/media/image?md5=<32hex>&thumb=1` | 图片：V2 / V1 / 纯 XOR / 明文四种 `.dat` 统一解，返回原图字节 |
| `GET /api/media/video?md5=` / `cover?md5=` | 视频 mp4 / 封面 jpg |
| `GET /api/media/file?name=&size=` | 文件下载（文件消息的 XML 里没有 md5，只能按名字+大小找） |
| `GET /api/unread?session=<id>` | 未读消息（见下方「未读」说明） |
| `GET /api/health` | 自监控结论：`ok` + 告警原因 + 最新一条采样（CPU/内存/读写/句柄/同步延迟） |
| `GET /api/ai/config` | 模型配置（**不含明文密钥**，只回 `hasKey`）|
| `POST /api/ai/config` | 保存配置；`apiKey` 留空 = 保持原值 |
| `POST /api/ai/test` | 测试连通（发一句最短的话）|
| `POST /api/ai/summarize` | 转发给大模型，返回 `{text, model, usage, ms}` |

### 未读是怎么算的

`session.db` 里有 `unread_count` 和 `unread_first_pat_msg_sort_seq`（未读起点）。
但实测 74 个有未读的群/会话里，**多数起点是 0**——微信自己没记，只有条数可信。

所以 `GET /api/unread` 采用统一策略：**取最后 `unread_count` 条，最多 200 条**。
`hasMore=true` 表示超过上限、只给了最近 200 条。不做"精确/近似"两套逻辑，
因为对"总结最近没看的消息"这个用途，结果没有区别。

### 大模型

`backend/ai.py`，配置存 `chatview/config/ai_config.json`（含密钥，注意别提交到仓库）。

- 协议统一走 `/chat/completions`，兼容 DeepSeek / Kimi / OpenAI / 智谱 / Ollama
- 预设只是"选了服务商自动填 base+model"，用户可手改
- **不引入 SDK**：标准库 `urllib` 够用，避免装包拖慢启动
- 错误分 8 类（`no_key`/`bad_key`/`bad_url`/`rate_limit`/`timeout`/`unreachable`/`bad_response`/`empty`），
  前端拿到 `{error, message}` 后降级成本地摘要，不会白屏
- 系统提示词强制四段输出（结论/关键数据/待办/待确认），否则前端 `renderResult()` 会退化成一整段

Key 在页面「设置 → 大模型」里填，**接口永远不回明文**。

## 监控

服务启动时自动开一个自监控线程（`monitor.py`，`--no-metrics` 可关），每 5 秒往
`runtime/logs/metrics.csv` 写一行，越阈值写 `alerts.log`。全部走 `kernel32`/`psapi` 的 ctypes 调用，
**不用 WMI**——`Get-CimInstance` 扫全进程会把 `WmiPrvSE` 顶到 15~46%，把要测的对象污染掉。

```
python monitor.py --summary     # 读 CSV 出复盘报告（时长/平均/峰值/重建变化/采样中断）
python monitor.py --pid 1234    # 单独盯某个进程
curl http://127.0.0.1:8899/api/health    # 当前结论，ok/warns + 最新一条采样
```

判定基线（22 逻辑核，2026-11-24 实测）：

| 指标 | 正常 | 要查 |
|---|---|---|
| CPU 单核 | < 3%（实测 0.5~0.8%） | 持续 > 10%，多半在整库重解 |
| 私有内存 | 100~120 MB，平稳 | 较基线涨 50%，疑似泄漏 |
| 读盘 | < 3 MB/s | 持续 > 10 MB/s = 重解循环 |
| 写盘 | < 10 KB/s（只有状态文件） | 持续 > 1 MB/s |
| 句柄 | < 300 | 只增不减 |
| 同步延迟 `oldest` | ≤ 5s | > 10s |
| `rebuilds` | 不增长 | 一直涨 = 最严重 |

无人值守时由 `scripts/supervisor.py` 托管：它持有 server 子进程，进程退出就拉起；
端口通但连续 3 次拿不到 `/api/health` 判假死，杀掉重启（45s 冷启动宽限，避免误杀启动中的服务）。
事件写 `runtime/logs/supervisor.log`，可用性直接看这个文件即可。

（原 `backend/watchdog.py` 已删除 —— 它与 supervisor 职责重叠，且 supervisor 的
重启信号机制更适合开发期使用。watchdog 的假死检测逻辑已移植进 supervisor。）

同步的每次决策另外写 `runtime/logs/events.jsonl`（一行一条 JSON）。**这是复盘唯一的依据**（`note` 只在内存里）。

| 事件 | 含义 | 何时该关注 |
|---|---|---|
| `apply` | WAL 应用了几帧（`frames`/`at`/`size`） | 正常出口，量最大 |
| `generation` | 换世代（`delta`/`pages`/`refreshed`/`recovered`/`complete`） | `delta>1` 或 `complete=false` 说明退化了 |
| `rebuild` | 整库重解（`reason`/`pages`/`mb`/`ms`） | 应 < 2 次/天，多了就是判据有问题 |
| `tail` | 补读旧世代尾巴（`from_offset`/`frames`/`scanned`） | 看 `scanned` 是否远大于 `frames` |
| `wal_reset` / `wal_shrink` | WAL 清零或缩短，游标回落 | 频繁出现说明微信确实会 TRUNCATE |
| `rebuild_retry` | 重建期间源库变了、重来 | 应接近 0 |
| `pages_lost` | 主库缩了（`src_pages`/`cache_pages`/`still_lost`） | 出现即查是否真被截断 |

**已知的复杂点**：`tail` / `wal_reset` / `wal_shrink` / `rebuild_retry` 这四个是本轮为应对极端时序新增的，加上原有 4 个，事件类型共 8 种。若嫌杂，可以合并成 `ev=annotate` + `kind` 字段，见 `TODO.md`。

开机自启（当前用户，不需要管理员）：写在 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`
的 `WechatChatview`。不想要了：

```powershell
Remove-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' -Name 'WechatChatview'
```

注意：看门狗和服务都是 WorkBuddy 的后台任务，**WorkBuddy 退出（不重启电脑）会一起停**。
这台机器上 `schtasks` 被安全策略拉黑，做不了真正的计划任务，所以只能靠登录自启 + 会话内后台任务。
想看它跑起来，在普通终端执行：

```powershell
cd $env:USERPROFILE\.wechat_mcp\chatview
.\scripts\start-bg.bat
```

`/api/status` 里每个库的字段口径（都有坑，别按字面猜）：

- `age` —— **上次确认这个库的时刻距今**，每 tick 都会刷新（没变化也刷新），正常恒 ≤ 2s。不是"上次有变更距今"，否则会被误读成同步断了。
- `pending` —— **WAL 相对上次 tick 有新内容**。不能写成 `wal_size > applied`：checkpoint 只换 header salt、不截断文件，WAL 停在高水位（活跃库常见 4,194,304），换世代后 `applied` 又回落到 32，那判据会让每个库永远 `pending: true`。
- `walSize` / `appliedOffset` —— 当前 WAL 文件长度、当前世代已消费到的字节偏移。`walSize` 很大而 `appliedOffset == 32` 是正常状态，表示这个世代 0 帧（数据都在主库里）。
- 页面徽标不看 `age`，看 `tickAt`（服务心跳），lag < 10s 显示「实时」。

消息 `kind` 与字段：`text`（`text`）、`image`（`media.md5/w/h`）、`voice`（`media.duration`）、
`video`（`media.md5/duration/w/h`）、`file`（`media.filename/size/ext`）、`emoticon`（`media.md5`）、
`link`（`media.title/desc/url/source/thumb`）、`miniprogram`（`media.title/app`）、
`chathistory`（`media.title/count/preview`）、`location`、`card`、`channels`、`pay`、`note`、
`solitaire`、`call`、`quote`（`quote.author/text`）、`system`。

拿不到的内容一律**降级成一行文字**（`[图片]`、`[语音]`…），不报错、不空白。

## 文件

目录已按职责分层，下面路径都相对 `chatview/`。

| 文件 | 作用 |
|---|---|
| `backend/sync.py` | 源库 → `cache/` 的增量同步，可单独跑：`python sync.py --once` / `--interval 2` |
| `backend/server.py` | 读 `cache/` 提供接口与页面，后台线程每 2s 同步一次 |
| `frontend/index.html` `style.css` `app.js` | 页面。`app.js` 里 `const snapshot = document.body.dataset.source === "snapshot"` 决定走真实数据还是演示 |
| `frontend/mock.js` | 演示数据；真实模式下只用它的头像配色和首字母兜底 |
| `backend/test_wal_sync.py` | WAL 增量端到端自测：造真实加密帧，断言缓存页被覆盖、按 `db_size` 截断、重复 tick 幂等、单代 checkpoint 只重读不重解、跨代必须重解、崩溃后重放修回脏页、**换代补读尾巴不触发重解**、**WAL 清零后游标回落** |
| `backend/monitor.py` | 自监控：ctypes 读自己的 CPU/私有内存/读写字节/句柄 + 拉 `/api/status`，写 `runtime/logs/metrics.csv`、`alerts.log` |
| `scripts/supervisor.py` | 常驻托管：持有 server 子进程；进程退出或假死（端口通但 `/api/health` 连失 3 次）就重启；接受 `runtime/control/` 下的 restart/stop 信号文件指挥 |
| `backend/ai.py` | 大模型接入：配置读写、`/chat/completions` 调用、错误分类 |
| `backend/store.py` | 汇总结果与定时任务持久化 + 服务端调度 |
| `scripts/` | `setup-env.bat` 建环境、`start.bat` 启动、`start-bg.bat` 后台、`stop.bat` 停止 |
| `tools/` | `check.py` `ui_check.py` `shot.py`，playwright 自检与截图 |
| `runtime/logs/events.jsonl` | 同步决策流水，重解带 `ms` 耗时，复盘看这个 |
| `config/ai_config.json` | 模型配置（**含 API Key**，别外传）。首次保存时自动创建 |
| `ai_config.json` | 模型配置（**含 API Key**，别外传）。首次保存时自动创建 |
| `TODO.md` | 待解决问题（P2/P3）、已修项、有意搁置项、待观察清单 |
| `REVIEW_PROMPT.md` | 给外部审查模型的提示词（坐标、基线数字、必答问题、输出契约） |
| `check.py` `shot.py` | 页面自检与截图（playwright，需指定 `chromium-1234` 可执行文件） |

## 复杂度现状（2026-11-24）

如实记录，避免下次误判"这份代码很轻"：

| 指标 | 数值 | 说明 |
|---|---|---|
| `sync.py` | 671 行（原 473，+42%） | 增量在 `_recover_tail`（89 行）与 `_rebuild` 的三段重试 |
| `_tick_one` | 99 行 / 15 分支 | 主干三条路，其余是防御 |
| 整库重解出口 | 3 个 | 缩页 / 主库变但无 WAL 解释 / 补尾巴失败 |
| 事件类型 | 8 种 | 4 种是本轮新增 |

**必要的复杂度**：换代只重读自写页（不然 401 GB/天）、change counter 判重建完整性、读路径持锁、WAL 清零归游标。这些删了会真出错。

**可以砍的复杂度**：`_recover_tail` 的精确补读（可退化成"换代就重读自写页 + 靠 change counter 兜底"）、`_rebuild` 的三次重试（可简化成一次复查）、`sleep(0.25)` 二次确认（可改用 change counter）、4 种新事件名合并。

砍与不砍的取舍写在 `TODO.md` 的「简化候选」一节。

## 已知边界

- **图片约 22% 显示不出来**：这些消息的 md5 不在 `hardlink.db` 里（对方发了但本机没落地，或已被回收）。页面显示"图片不在本地"。
- **语音不播**：`media_*.db` 里的 931 条 silk v3 blob 都在（100%），但浏览器不认 silk，需要外挂解码器。
- **表情多半显示不出来**：表情包在 `emoticon/Persist`，本机未验证其加密方式，目前显示"表情"占位。
- **不改源库**：只读拷贝，绝不向微信写任何东西，也不发消息。
