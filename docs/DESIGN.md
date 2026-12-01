# chatview 技术方案

本文档说明系统的设计与实现依据，面向维护和二次开发的人。使用方法见根目录 [README](../README.md)。

---

## 1. 概述

### 1.1 目标

| 目标 | 指标 |
|---|---|
| 实时 | 微信收到新消息后 2 秒内出现在页面上 |
| 只读 | 不写源库、不加锁、不发消息 |
| 本机 | 服务只绑定 `127.0.0.1`，数据不出本机（大模型调用除外，由用户配置） |
| 轻量 | 常态 CPU 单核 < 3%、私有内存 100~120MB、读盘 < 3MB/s |

### 1.2 约束

- 只支持 Windows：同步层依赖 win32 文件语义，监控用 `kernel32`/`psapi`。
- 微信版本：只在 Windows x64 **4.2.0.52** 上验证过。本文所有库名、表结构、页格式、图片 `.dat` 格式都以这个版本为准；3.x 的存储方式完全不同，不支持；4.x 其他版本可能有字段或格式差异。
- 微信在运行中持续写库，不能要求用户退出微信。
- 解密密钥由 `backend/wxkey.py` 首次启动时从微信进程内存**只读**提取（见 §2.4），不需要用户自备；密钥的内存位置随微信大版本变化，4.x 其他版本可能取不到。

### 1.3 非目标

- 不支持多用户、不做远程访问。
- 不回写微信、不自动回复。
- 不做全量导出工具（已有工具做一次性导出，本项目做"活镜像"）。

---

## 2. 总体架构

### 2.1 组件

```
                         ┌──────────────── server.py 进程 ────────────────┐
微信源库(加密)           │                                                │
  *.db + *.db-wal ─只读─▶│ sync 线程 ──▶ cache/(明文副本) ──持锁只读──▶ Viewer │──HTTP──▶ 浏览器(frontend/)
                         │  (sync.py)                          (server.py) │
                         │ scheduler 线程 ── 定时任务 ──▶ ai.py ──▶ 大模型 API│
                         │ monitor 线程 ── 采样 ──▶ runtime/logs/           │
                         └────────────────────────────────────────────────┘
                                          ▲ 托管、探活、重启
                                   supervisor.py 进程
```

| 组件 | 文件 | 职责 |
|---|---|---|
| 同步 | `backend/sync.py` | 解密主库、重放 WAL，维护明文副本 |
| 服务 | `backend/server.py` | 读副本、解析消息、提供 HTTP 接口和静态页面 |
| 密钥提取 | `backend/wxkey.py` | 数据库密钥从微信内存只读提取，图片密钥优先离线推导，写 `config/keys.json`（Windows，见 §2.4） |
| 大模型 | `backend/ai.py` `models.py` `prompts.py` | 模型库、提示词库、`/chat/completions` 调用 |
| 配置 | `backend/globalcfg.py` `groupcfg.py` | 全局默认与群配置 |
| 存储与调度 | `backend/store.py` | 总结结果、定时任务、折叠状态；定时调度 |
| 监控 | `backend/monitor.py` | 进程资源采样与告警 |
| 托管 | `scripts/supervisor.py` | 持有 server 子进程，退出或无响应时重启 |
| 前端 | `frontend/` | 原生 JS 单页，无构建步骤；数据全部来自本机 `/api/*` |

### 2.2 进程与线程

- **supervisor 进程**：常驻，持有 server 子进程；轮询 `runtime/control/` 下的信号文件执行重启、停止（`scripts/dev.py` 写信号）。
- **server 进程**：FastAPI + uvicorn。进程内三个后台线程：
  - `sync`：每 2 秒执行一次全部库的 tick，完成后调用 `Viewer.reload()`；
  - `scheduler`：每 30 秒检查定时任务；
  - `metrics`：每 5 秒采样一次。

### 2.3 数据存放

| 位置 | 内容 | 入库 |
|---|---|---|
| `config/keys.json` | 每个库的密钥、源目录（`_db_dir`）、图片 AES 密钥 | 否 |
| `cache/` | 明文副本 + `_sync_state.json` 同步状态 + wxgf 转码缓存 | 否 |
| `config/` | 模型库（含 API Key）、提示词、全局配置、群配置、定时任务 | 否 |
| `runtime/data/` | 总结结果、折叠状态 | 否 |
| `runtime/logs/` | 服务日志、事件流水、监控指标、告警 | 否 |

密钥和明文缓存都放在仓库内（都在 `.gitignore` 排除），项目自包含：
- `config/keys.json`：唯一默认位置，自动提取也写到这里；`CHATVIEW_KEYS` 环境变量可显式指向别的文件。**不回落**到仓库根、仓库上级等历史位置——否则删掉 `config/keys.json` 想触发重新提取时，会被仓库旁边的旧密钥悄悄挡掉（仓库放在 `.wechat_mcp/` 内时就会发生）。
- `cache/`：固定在仓库根的 `cache/`。
- 源库目录（`db_storage`）来自 `keys.json` 的 `_db_dir`，或 `--source` / `WECHAT_DB`，或 `wxkey.auto_detect_db_dir()` 探测。

---

### 2.4 密钥提取（`backend/wxkey.py`，Windows，只读）

微信 4.x 的数据库密钥不在磁盘上，只在运行时缓存于 `Weixin.exe` 进程内存。首次启动时
`config/keys.json` 不存在，`create_app` 调用 `wxkey.build_keys()` 提取：

1. `OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION)` 打开微信进程 —— 只能读内存、查信息，不能写、不能注入，不需要管理员权限；
2. `VirtualQueryEx` 枚举已提交可读区域，`ReadProcessMemory` 读出；
3. 两条路径取候选密钥：
   - **Config.Cipher**（4.1/4.2 主路径）：找 `com.Tencent.WCDB.Config.Cipher` 字符串对象 → 顺指针（偏移 `0x10/0x18/0x28`，再 `+0x88 → +0x8/+0x10`）取出密钥 blob → 用固定 32 字节掩码异或还原 → 正则取 `x'<64hex>…'`；
   - **原始 hex 兜底**（旧版）：内存里直接出现的 `x'<64 enc_key><32 salt>'`。
4. 每个候选用库首页的 HMAC 校验（`verify_enc_key`：`PBKDF2-SHA512` 派生 mac_key 后比对 page1 尾部 64 字节），通过才采用。

图片密钥优先离线推导。读取 `%APPDATA%\Tencent\xwechat\net\kvcomm` 下 `key_<code>_*.statistic` 文件名中的十进制 `code`，并从 `db_storage` 上一级账号目录名去掉末尾的四位十六进制后缀得到 `wxid`。优先验证 `md5(str(code))` 的前四位与该后缀相同的候选。将 `md5(f"{code}{wxid}")` 的 32 字符十六进制串写为 `image_aes_key`，解码时用前 16 个 ASCII 字节。将 `code & 0xff` 写为 `image_xor_key`，旧配置缺少该字段时使用兼容默认值。

推导结果须用 AES-ECB 解出两个不同 V2 密文首块的图片魔数。只有一个不同首块时用单样本校验，并记录日志。首次生成配置时，离线推导失败则只读扫描一轮微信进程内存，校验命中的 AES 候选。已有配置则每次启动用当前 V2 样本校验（`wxkey.ensure_image_key`）：缺 AES、AES 解不开当前图片、或缺 `image_xor_key`（旧配置）时离线重推导并写回。因此不提供运行期刷新接口，重启即重读；图片密钥缺失时部分图片显示占位。

全程只读微信本地数据、不联网。数据库扫描偏移量按 4.1/4.2 x64 写死，大版本变化后主路径可能失效，兜底仍可能命中；都失败则提示用户确认微信已登录 / 升级后重试。数据库密钥提取失败时无法解密聊天库。

格式与偏移量参考 im-mcp，图片密钥推导方法参考 ChatTrace，代码为独立实现。见 [README 致谢](../README.md#致谢)。

## 3. 数据源

### 3.1 库清单

| 库 | 用途 |
|---|---|
| `session/session.db` | 会话列表、未读、草稿、置顶 |
| `contact/contact.db` | 联系人、群成员、群昵称 |
| `message/message_0..2.db` | 消息，按时间分片；`message_0/1` 是历史分片，基本不再变化 |
| `message/biz_message_0..1.db` | 公众号消息 |
| `message/media_0..1.db` | 语音数据 |
| `hardlink/hardlink.db` | 图片、视频、文件的本地路径索引 |
| `head_image/head_image.db` | 头像（明文 JPEG） |

清单是静态的（`sync.NEEDED`），共 11 个库、约 627MB。

### 3.2 SQLCipher 页格式

每页 4096 字节，AES-256-CBC：

```
[0, 4016)      密文
[4016, 4032)   IV
[4032, 4096)   校验码（解密时丢弃）
```

第 1 页的前 16 字节是 salt，不参与解密；解出后补回 `SQLite format 3\0` 头。解出的页尾部填 80 字节零，使副本是合法的普通 SQLite 文件。

### 3.3 WAL 结构

```
WAL 头（32 字节）： magic | version | page_size | cp_seq[12,16) | salt1 | salt2 | checksum
帧（24 + 4096）：   页号 | 提交后库大小(db_size, 非 0 表示事务提交帧) | salt1 | salt2 | checksum | 页内容
```

帧的 salt 与 WAL 头一致才属于当前世代。

### 3.4 微信的 checkpoint 行为

- 频率：每 10~30 秒一次，一天约 5,400 次。
- 做法：把 WAL 中已提交的页写回主库，然后**只重写 WAL 头**（换 salt、`cp_seq` +1），文件长度不变，旧帧原地保留。
- 偶尔 TRUNCATE：WAL 变成 0 字节。

这三点决定了同步层的主要复杂度。

---

## 4. 同步设计

### 4.1 状态模型

每个库一个 `DbState`：

| 字段 | 含义 |
|---|---|
| `src_size` / `src_mtime` | 上次观测到的主库大小、修改时间 |
| `wal_size` / `wal_mtime` | 上次观测到的 WAL 大小、修改时间 |
| `salt` / `cp_seq` | 当前世代的 salt 和 checkpoint 序号 |
| `applied` | 当前世代已消费到的 WAL 字节偏移（初始 32） |
| `pages` | 当前世代已写入副本的页号 |
| `just_rebuilt` | 上一轮刚整库重解过 |
| `rebuilds` / `synced_at` / `error` | 统计与状态 |

状态持久化到 `cache/_sync_state.json`，重启时读回，冷启动约 0.3 秒。

### 4.2 tick 决策

每 2 秒对每个库执行一次，只走三条路之一：

| 路 | 条件 | 动作 | 频率 |
|---|---|---|---|
| A 无事 | 主库与 WAL 的 `(size, mtime)` 均未变 | 只刷新 `synced_at` | 约 99% |
| B 增量 | WAL 有新帧 | 从 `applied` 起按帧 `seek + read`，解密后覆盖副本对应页 | 每几秒 |
| C 重解 | 副本缺失，或无法证明读全 | 整库解密这一个库 | 每天几次 |

增量路径只应用到最后一个提交帧（`db_size != 0`）为止，未提交的尾部不消费；提交帧带的 `db_size` 用来截断副本。

### 4.3 换世代

通过 WAL 头 `cp_seq` 的差值 `delta` 判断跨了几代：

- **delta = 1（常态）**：主库的变化来自上一代已提交的页，其中我们写过的页记录在 `pages` 里，**只从主库重读这些页**（通常不到 10 页）。若每次换代都整库重解，`message_2.db` 75MB × 5,400 次 = 每天 401GB 读盘，所以这条快路径是必须的。
- **补读旧尾巴**（`_recover_tail`）：checkpoint 只重写头部，旧帧还在原地。用**旧 salt** 从 `applied` 往后扫，salt 不符即停，把上一代末尾没来得及消费的提交补上。
- **豁免条件**：补读完整（`complete`）、主库与副本对齐（`aligned`）、有自写页记录（`pages_ok`）三者任一成立就不重解。`pages_ok` 成立的依据是 checkpoint 会把旧世代全部已提交页写回主库，重读自写页即可覆盖。
- **delta > 1**：中间有没见过的世代，只能整库重解。实测 4 天 1 次。

### 4.4 判据

| 判断 | 用什么 | 为什么不能用别的 |
|---|---|---|
| 有没有新数据 | WAL `(size, mtime_ns)` | `wal_size > applied` 恒真：WAL 不截断，换代后 `applied` 归 32 |
| 换了几代 | WAL 头 `cp_seq` 差值 | 比 salt 只能判断"变了"，判断不了"变了几次" |
| 丢页没有 | 主库 vs 上次观测的主库 | 不能跟副本比：WAL 的页先落副本，副本本来就更大 |
| 重建读全没有 | 页数 + 第 1 页 change counter（`[24,28)`） | 大小不够：提交通常不改大小；mtime 不够：微信每 2 秒改；`cp_seq` 不够：TRUNCATE 后归 0 |

### 4.5 整库重解

1. 复制前记基线：主库页数、change counter、WAL 状态；
2. 逐页解密写入临时文件，再补应用当前 WAL；
3. 复制完复查页数和 change counter，与基线不一致说明复制期间有提交，重来，最多 3 次；
4. 状态记录为**复制前**的基线（"实际消费到的地方"），保证复制期间的新提交下一轮还能看到；
5. 置 `just_rebuilt`，下一轮换代豁免一次重解。

第 4 点和第 5 点都对应过真实故障：基线取在复制之后会永久掩盖复制期间的提交；没有 `just_rebuilt` 会形成"重解 → 换代补不到尾巴 → 重解"的死循环（实测一天 745 次）。

### 4.6 异常场景

| 场景 | 检测 | 处理 |
|---|---|---|
| WAL 清零 / 消失 | `wal_size < 32` | `applied` 归 32、清 `pages`、`salt` 置空，记 `wal_reset` |
| WAL 缩短 | `wal_size < applied` | 同上，记 `wal_shrink` |
| 主库缩页 | 比上次观测少一页以上 | 记 `pages_lost`，整库重解 |
| 崩溃后状态落后 | — | 启动时把 `wal_mtime` 置脏，强制重扫一次 WAL，帧重放是幂等的 |
| 副本缺失 | 文件不存在或为空 | 整库重解 |

---

## 5. 读取与并发

- 副本用 `file:...?immutable=1` 打开。不能用 `mode=ro`：它会在缓存目录创建 `-wal`/`-shm` 并读取，凭空多一层 WAL。
- 所有库共用一把 `syncer.lock`（RLock）。同步写页、`Viewer` 读 SQL、`reload()` 都在锁内，读一次几十毫秒。不持锁会读到半个事务（两页的提交只落了一页）。
- `reload()` 先在局部变量里建好新快照（分片、会话表映射、联系人、媒体索引、头像），再一次性替换。原来先替换分片再重建会话映射，中间会把有消息的会话查成 0 条。实测耗时 51~281ms。

---

## 6. 消息解析

### 6.1 存储与分页

- 每个会话的消息在每个分片里一张表：`Msg_<md5(username)>`。一个会话可能分布在多个分片。
- 排序键 `(sort_seq, shard, local_id)`。分页游标是这三项加会话 ID 的 base64url JSON，服务端生成、服务端校验，前端不解析。
- 消息正文可能是 zstd 压缩，发送者前缀 `wxid:\n` 在群消息里剥掉。

### 6.2 类型映射

按 `local_type` 的低 32 位（基本类型）：

| 类型 | kind |
|---|---|
| 1 | text |
| 3 | image |
| 34 | voice |
| 42 | card |
| 43 | video |
| 47 | emoticon |
| 48 | location |
| 50 | call |
| 10000 / 10002 | system |
| 49（按 `local_type` 高 32 位的子类型） | link、file、quote、chathistory、miniprogram、channels、note、solitaire、pay、拍一拍 等 |

### 6.3 媒体

| 媒体 | 来源 | 处理 |
|---|---|---|
| 图片 | `hardlink.db` 按 md5 找 `.dat` | 识别 V2 / V1 / 纯 XOR / 明文四种格式统一解码；wxgf（HEVC）用 ffmpeg 转 JPEG 并缓存 |
| 视频 / 封面 | `hardlink.db` 按 md5 | 直接返回 mp4 / jpg |
| 文件 | 按文件名 + 大小定位 | 文件消息的 XML 里没有 md5 |
| 头像 | `head_image.db` | 明文 JPEG |
| 语音 | `media_*.db` | silk v3，浏览器不支持，暂不播放 |

### 6.4 降级

任何拿不到的内容（文件不在本地、解码失败、类型未知）都降级成一行占位文字，如 `[图片]`、`[语音]`，不报错、不白屏。

---

## 7. 总结链路

### 7.1 配置分层

| 层 | 存储 | 内容 |
|---|---|---|
| 模型库 | `config/ai_config.json` | 多个模型（baseUrl、model、temperature、apiKey），一个为当前选中 |
| 提示词库 | 代码内置 + `config/prompts.json` | 内置 3 个模板只读，用户修改存 overrides；另可新建自定义提示词 |
| 全局配置 | `config/global_config.json` | 过滤开关、过滤词、噪音正则、默认提示词和模型、默认定时 |
| 群配置 | `config/group_config.json` | 按群覆盖全部上述项，另加定时开关 |

生效规则：群配置有值用群的，否则用全局的，再否则用库里选中的。`/api/group-config` 由后端算好生效值返回，手动生成和定时任务走同一套规则。

### 7.2 生成流程

**手动生成**（前端发起）：

1. 从后端取本群生效配置和最新提示词列表；
2. 按选中的消息 ID 从后端取全文（选中可达上万条，不能用页面已加载的部分）；
3. 按过滤规则去掉系统消息、噪音、命中过滤词、非文本消息；
4. 用模板拼出提示词（替换 `{name}` `{date}` `{count}`），消息逐行追加；
5. `POST /api/ai/summarize`，带上群选的 `modelId`；
6. 渲染并归档到 `/api/results`。接口失败时退回本地摘要（只统计发言人和时间范围）。

**定时任务**（后端发起）：`scheduler` 每 30 秒检查一次，到点按任务的时间范围取消息，走同样的过滤和模板，结果直接写入结果库。任务串行执行，同一分钟不重复；任务页的「立即执行」和定时执行共用一把锁。

任务不单独编辑，由群配置派生：保存群配置时，后端按这个群的「每天自动整理」开关、时间和范围更新 `task_<sid>`（关掉只标记暂停，重置群配置时删除），运行记录（`last` `lastOk` `lastNote`）由调度器写，保存配置时保留。

前端不缓存总结记录：最近一次结果、历史、汇总中心在进入时各自请求 `/api/results`，历史和汇总中心分页加载。后端生成的新结果不刷新页面也能看到。

### 7.3 模板与段落标题

- 内置模板要求模型只输出一个 JSON 对象，字段：`conclusion` `groups` `facts` `doubts` `actions` `tips` `risks` `links`。
- 每个内置模板带一套 `sections`（字段 → 段落标题）。三个模板字段相同、含义不同，例如 `actions` 在「信息过滤」里是「可以尝试」，在「要事追踪」里是「待跟进」。
- 自定义提示词不受 JSON 约束，可以输出任意 Markdown。

### 7.4 模型调用

- 统一走 OpenAI 兼容的 `/chat/completions`，标准库 `urllib` 直连，不引入 SDK。
- 不发送 `response_format`：部分服务商开启后会把参数本身当内容返回。改为提示词约束，非 JSON 时追加一次加强语气的重试。
- 错误分类：`no_key` `no_base` `no_model` `bad_key` `bad_url` `rate_limit` `timeout` `unreachable` `http_error` `bad_response` `empty`。
- 配置接口不回明文密钥，只回 `hasKey`。

### 7.5 结果存储

`runtime/data/results.json`，最多保留 2000 条：

| 字段 | 含义 |
|---|---|
| `id` `sid` `name` `type` | 记录与会话 |
| `ts` | 生成时间（毫秒），排序、分页、日期显示都以它为准 |
| `date` `hm` | 由 `ts` 推出（`2026-12-01`、`08:00`），只为直接看文件时好读；早期记录有「11月30日」写法 |
| `count` `range` `task` | 消息数、时间范围、定时任务名 |
| `model` | 接口实际返回的模型名 |
| `promptId` `promptLabel` `labels` | 使用的模板及当时的段落标题，之后改模板不影响旧记录 |
| `body` | 模型原文，前端显示时再渲染；早期手动生成的记录存的是渲染后的 HTML，原样显示 |

### 7.6 渲染与导出

前端 `normBody` 按顺序尝试：JSON → 早期 HTML 片段 → 无标记标题行 → Markdown → 原文。

导出页（`buildSummaryHtml`）先把各种形态统一拆成「标题 + 内容」的段落列表，再套一份独立样式的报告模板，生成可离线打开的单个 HTML 文件。模板不依赖具体标题，自定义提示词的任意标题都能排版。

---

## 8. 接口

所有接口只监听 `127.0.0.1:8899`，响应带 `no-store`。

| 分组 | 接口 |
|---|---|
| 会话与消息 | `GET /api/sessions` `/api/messages` `/api/unread` `/api/select` `/api/activedays`，`POST /api/messages/byids` |
| 媒体 | `GET /api/avatar` `/api/media/image` `/api/media/video` `/api/media/cover` `/api/media/file` |
| 配置 | `GET/POST /api/global-config`，`GET/POST /api/group-config`，`POST /api/group-config/reset` |
| 模型库 | `GET /api/models`，`POST /api/models/select` `create` `update` `delete`，`POST /api/ai/test` |
| 提示词库 | `GET /api/prompts`，`POST /api/prompts/select` `save` `restore` `create` `delete` |
| 总结 | `POST /api/ai/summarize`，`GET /api/results?sid=&q=&page=&size=`（分页，返回 `total`），`POST /api/results`，`DELETE /api/results/{rid}` |
| 定时与界面状态 | `GET /api/tasks`，`POST /api/tasks/run`，`GET/POST /api/collapsed` |
| 运行状态 | `GET /api/status` `/api/health` `/api/wechat/info` |

口径说明：

- `/api/messages` 返回 `items / hasMore / total / nextBefore`，翻页把 `nextBefore` 作为 `before` 传回。
- `/api/unread`：微信的未读起点多数为 0，只有条数可信，所以统一取最后 `unread_count` 条，最多 200 条。
- `/api/status` 的 `age` 是上次确认距今（每 tick 刷新，正常 ≤ 2 秒），不是上次变更距今；`pending` 表示 WAL 相对上次 tick 有新内容。页面"实时"徽标看 `tickAt`。

---

## 9. 运行与可靠性

### 9.1 托管

- supervisor 启动 server 后有 45 秒宽限期（冷启动解密需要时间）。
- 之后每秒探活：`/api/health` 5 秒内返回 JSON 即视为存活。**只看是否响应，不看 `ok` 字段**：`ok=false` 表示有性能告警，服务本身正常，重启只会杀掉进行中的请求（曾导致 AI 总结中途失败）。
- 连续 3 次无响应才重启，重启间隔从 5 秒起指数退避，最长 60 秒。
- 杀进程前用命令行校验是本项目的 `server.py`，避免误杀。

### 9.2 监控

`monitor.py` 用 ctypes 调用 `kernel32`/`psapi` 读本进程的 CPU、私有内存、读写字节、句柄数，再拉 `/api/status` 取同步延迟，每 5 秒写一行 `metrics.csv`。不用 WMI：扫描全进程会把 `WmiPrvSE` 顶到 15~46% CPU，污染被测对象。

| 指标 | 正常 | 告警阈值 |
|---|---|---|
| CPU 单核 | < 3% | 近 6 次采样峰值 > 10% |
| 私有内存 | 100~120MB | 较首次采样涨 50% |
| 读盘 | < 3MB/s | > 10MB/s（多半是重解循环） |
| 同步延迟 | ≤ 5 秒 | > 10 秒 |

`python backend/monitor.py --summary` 读 CSV 出复盘报告。

### 9.3 日志

| 文件 | 内容 | 轮转 |
|---|---|---|
| `server.log` | 服务日志；请求只记慢请求（≥ 800ms）和非 2xx，媒体与状态接口静默 | 5MB × 3 |
| `events.jsonl` | 同步决策流水，复盘的唯一依据 | 10MB × 3 |
| `metrics.csv` / `alerts.log` | 监控采样与告警 | 10MB × 3 |
| `supervisor.log` | 启停与重启记录 | — |

`events.jsonl` 的事件类型：

| 事件 | 含义 | 何时关注 |
|---|---|---|
| `apply` | WAL 应用了几帧 | 正常 |
| `generation` | 换世代（`delta` `complete` `pagesOk`） | `delta > 1` |
| `rebuild` | 整库重解（`reason` `ms`） | 运行中频繁出现，或 `ms > 2000` |
| `pages_lost` | 主库缩页 | 出现即查 |
| `annotate` | 边角情况，`kind` 为 `tail` `wal_reset` `wal_shrink` `rebuild_retry` `skip_rebuild` | `rebuild_retry` 持续出现 |

---

## 10. 安全与隐私

1. **只读**：源库只读打开，不写、不锁、不发消息；提取密钥时只读微信进程内存（`PROCESS_VM_READ`），不写、不注入、无需管理员权限。
2. **只监听本机**：服务绑定 `127.0.0.1`。
3. **密钥不回显**：模型 API Key 只写不读，接口只回 `hasKey`。
4. **敏感文件不入库**：`config/keys.json`、`cache/`、`config/`、`runtime/` 全部在 `.gitignore` 中。
5. **对外只有大模型调用**：发送的是用户选中并过滤后的消息文本，发往用户自己配置的服务商。

---

## 11. 测试与验证

`python backend/test_wal_sync.py`：用标准 SQLite 生成真实 WAL、加密后驱动真实的 `Syncer`，覆盖：

- 增量应用、按 `db_size` 截断、重复 tick 幂等；
- 单代 checkpoint 只重读不重解，跨代必须重解；
- 崩溃后重放修回脏页；
- 换代补读尾巴且不触发重解；
- WAL 清零后游标回落；
- 死循环回归：连续 3 次 tick 累计重解 ≤ 1。

修改同步逻辑时的验证要求：

- 至少观察一个完整 checkpoint 周期（30 秒以上），只看几分钟不够，最好跑一夜；
- 对比修改前后各库的消息条数，确认没有丢失；
- 看 `events.jsonl` 的 `rebuild` 频率有没有异常。

前端改动用 `python scripts/dev.py verify`：接口断言 + 页面检查 + 截图。

---

## 12. 已知问题与演进方向

| 问题 | 影响 | 方案 |
|---|---|---|
| WAL 帧 checksum 未校验 | 磁盘位翻转时会写入坏页，概率极低 | 应用帧前校验头部 checksum |
| 截断的 zstd 静默返回半截 | 极少数消息显示不全 | 换 `decompress()` 并限长 |
| 库清单是静态的 | 微信新增 `message_3.db` 时发现不了 | 按目录动态发现分片 |
| `_pages_lost` 有 4096 字节容差 | 库缩小不足一页时漏判 | 改成页对齐判据 |
| 跨多代时整库重写 | 每次写盘约 100MB，实测极少 | 逐页比对，只写差异页 |
| 语音不能播放 | silk 格式浏览器不支持 | 服务端转码 |
| 表情多为占位 | `emoticon/Persist` 的加密方式未验证 | 逆向适配 |
| 约 22% 图片不可达 | 原文件不在本机 | 按失败原因分类统计后再定 |
