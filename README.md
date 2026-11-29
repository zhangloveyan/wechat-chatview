# chatview

**微信聊天记录的本地只读查看器 + AI 汇总工作台**

从微信 PC 端**正在使用**的数据库增量同步到本地明文副本——微信用着的时候也能看，新消息 **2 秒内**出现在页面上。全程只读，不向微信写任何东西，也不发任何消息。

> A read-only, local-first viewer and AI summarization workbench for WeChat chat history.
> Incrementally mirrors the live WeChat database; new messages show up within ~2s. Read-only by design.

---

## 它解决什么问题

常见的聊天记录工具是**一次性导出**：导出那一刻的全量快照，之后再也不更新，要看新消息得再导一次。

chatview 做的是**活镜像**：

- 微信照常使用，页面跟着更新，不需要退出微信、不需要重登；
- 走 WAL 增量重放，正常状态下每 2 秒只重读几 KB，不是每轮全量解密；
- 源库只以只读方式打开，解密结果落在本地副本上，微信那边一个字节都不会被改。

## 特性

**同步**

- 首次解密 11 个库、约 627 MB，实测 2.96 s；之后复用 `cache/`，冷启动约 0.3 s
- 每 2 秒一次 tick，走「无变化 / WAL 增量 / 整库重解」三条路之一，正常运行 99% 落在第一条
- 处理 WAL 换代（微信约每 16 秒 checkpoint 一次）、WAL 清零、崩溃后状态回滚等时序问题
- 状态存 `cache/_sync_state.json`，重启秒开；重启时主动重扫 WAL 一次，修掉「应用完但状态没落盘」的脏页

**查看**

- 会话列表：置顶、未读、草稿、成员数
- 消息分页：向上翻历史，游标由服务端给，前端不猜
- 消息类型全覆盖：文本、图片、语音、视频、文件、表情、链接、小程序、聊天记录、位置、名片、视频号、转账、引用、合并转发、系统消息
- 媒体：真头像；图片统一解 V2 / V1 / 纯 XOR / 明文四种 `.dat`；视频与封面；文件按名字+大小定位下载
- 拿不到的内容一律降级成一行占位文字（`[图片]`、`[语音]`…），不报错、不白屏

**AI 汇总**

- 走 OpenAI 兼容的 `/chat/completions`，可接 DeepSeek / Kimi / OpenAI / 智谱 / Ollama
- 不引入 SDK，标准库 `urllib` 直连，不为一个功能拖慢启动
- 错误分 8 类（无 Key / Key 错 / 地址错 / 限流 / 超时 / 不可达 / 响应异常 / 空结果），前端拿到后降级成本地摘要
- 汇总结果与定时任务落库，可导出为独立 HTML

**自监控**

- 每 5 秒采一次 CPU / 私有内存 / 读写字节 / 句柄 / 同步延迟，越阈值记告警
- 走 `kernel32`/`psapi` 的 ctypes 调用，不用 WMI（WMI 扫全进程会把 `WmiPrvSE` 顶到 15~46%，污染被测对象）
- `scripts/supervisor.py` 托管服务：进程退出拉起，端口通但连续 3 次拿不到 `/api/health` 判假死重启

## 架构

```
微信 PC 端（使用中）
  ├─ *.db        加密库
  └─ *.db-wal    预写日志
        │ 只读打开
        ▼
  backend/sync.py ── 解密首帧 / 重放 WAL 新帧 ──▶ cache/  明文副本（仅本机）
                                                    │ 持锁只读（immutable=1）
                                                    ▼
                                            backend/server.py ── HTTP 127.0.0.1:8899 ──▶ 浏览器
```

复杂度的来源不在解密，而在回答一个问题：**「这次变化，我到底读全了没有？」**

## 快速开始

### 前置条件

- Windows 10 / 11（同步层用到 win32 文件语义与 ctypes 采样）
- Python 3.10+
- 微信 PC 端已安装并登录

### 安装与启动

```bat
git clone git@github.com:zhangloveyan/wechat-chatview.git
cd wechat-chatview
scripts\setup-env.bat
scripts\start.bat
```

浏览器打开 <http://127.0.0.1:8899/>。服务只绑定 `127.0.0.1`，不对外网开放。

日常命令：

| 命令 | 用途 |
|---|---|
| `scripts\start.bat` | 启动；已在运行只提示，不重复起 |
| `scripts\start.bat --restart` | 改了代码后重启 |
| `scripts\start-bg.bat` | 后台常驻（关掉终端也在） |
| `scripts\stop.bat` | 停止，会先校验进程身份再杀 |

### 配置 keys.json

解密需要每个库的密钥。`keys.json` **不在版本库里**（已在 `.gitignore` 排除），需自行准备。按以下顺序查找：

1. 环境变量 `CHATVIEW_DATA` 指向的目录
2. 仓库根目录下的 `keys.json`
3. 仓库的上级目录（把仓库放在微信数据目录旁的部署方式）

也可以显式指定：

```bat
python backend\sync.py --keys D:\path\to\keys.json --source "D:\path\to\db_storage"
```

格式：

```json
{
  "_db_dir": "D:/path/to/xwechat_files/wxid_xxxx/db_storage",
  "image_aes_key": "<32 位密钥>",
  "session\\session.db": {
    "enc_key": "<64 hex>",
    "salt": "<16 hex>",
    "size_mb": 1.2
  }
}
```

> 本项目**不包含密钥提取工具**。密钥需由使用者自行获取，缺失对应条目时该库会被跳过。

## 同步是怎么做的

每次 tick 只走三条路之一：

| 路 | 条件 | 动作 | 实测频率 |
|---|---|---|---|
| A 无事 | 源库与 WAL 的 `(size, mtime)` 均未变 | 只刷新 `synced_at` | 99% |
| B 增量 | WAL 有新帧 | 按帧 `seek+read`，解出页覆盖到副本 | 每几秒 |
| C 重解 | 判定读不全 | 整库重解那一个库 | 应 < 2 次/天 |

关键判据（每一条都是踩过坑换来的）：

| 要判断什么 | 用什么 | 为什么不能用别的 |
|---|---|---|
| 有没有新数据 | WAL `(size, mtime_ns)` | `wal_size > applied` 恒真：checkpoint 只换 salt、不截断文件 |
| 换了几代 | WAL 头 `[12,16)` 的 `cp_seq` 差值 | 比 salt 只能判「变了」，判不了「变了几次」 |
| 丢页没有 | 主库 vs 上次观测的主库 | 不能跟缓存比，WAL 的页本来就先落缓存 |
| 重建读全没有 | 页数 + page 1 的 change counter | size 不够（提交不改大小）、mtime 不够（微信每 2 秒改） |

checkpoint 约每 16 秒一次，一天约 5,400 次。若每次都整库重解，`message_2.db` 75 MB × 5,400 = **401 GB/天**读盘。所以「换代只重读自写页」是必须的快路径，不是可选优化。

完整推导、事件流水字段、8 类同步事件的判定标准见 [docs/README.md](docs/README.md)。

## 接口

服务端只暴露本机接口，主要几个：

| 接口 | 说明 |
|---|---|
| `GET /api/sessions` | 会话列表 |
| `GET /api/messages?session=<id>&limit=30` | 一页消息，带 `hasMore/total/nextBefore` |
| `GET /api/status` | 每个库的同步时间、重建次数、错误；`tickAt` 为心跳 |
| `GET /api/avatar?u=<username>` | 头像 |
| `GET /api/media/image?md5=<32hex>` | 图片原图 |
| `GET /api/health` | 自监控结论与最新采样 |
| `POST /api/ai/summarize` | 转发大模型，返回 `{text, model, usage, ms}` |

AI 配置接口**永不回明文密钥**，只回 `hasKey`。

## 监控

```bat
python backend\monitor.py --summary      :: 读 CSV 出复盘报告
curl http://127.0.0.1:8899/api/health    :: 当前结论
```

判定基线（22 逻辑核实测）：

| 指标 | 正常 | 需要查 |
|---|---|---|
| CPU 单核 | < 3%（实测 0.5~0.8%） | 持续 > 10%，多半在整库重解 |
| 私有内存 | 100~120 MB | 较基线涨 50%，疑似泄漏 |
| 读盘 | < 3 MB/s | 持续 > 10 MB/s = 重解循环 |
| 同步延迟 | ≤ 5 s | > 10 s |

同步决策逐条写 `runtime/logs/events.jsonl`，重解带耗时——这是复盘唯一依据。

## 已知边界

- **图片约 22% 显示不出来**：这些消息的 md5 不在 `hardlink.db` 里（对方发了但本机没落地，或已被回收），页面显示「图片不在本地」
- **语音不播**：silk v3 数据完整（931 条全在），但浏览器不认，需外挂解码器
- **表情多为占位**：表情包存放在 `emoticon/Persist`，加密方式未验证
- **只读**：不改源库、不发消息，也不做任何写回微信的操作
- **Windows 专用**：同步层依赖 win32 文件语义，暂不适配 macOS / Linux

## 目录

```
chatview/
├── backend/     同步、HTTP 服务、AI 接入、调度、监控、守护
├── frontend/    页面：index.html / app.js / style.css / mock.js
├── scripts/     环境与启动脚本、supervisor
├── tools/       playwright 自检与截图
├── docs/        技术详版、TODO、审查提示词
├── prototype/   页面原型（只留最新版）
├── config/      ai_config.json 等（含密钥，不入库）
└── runtime/     运行产物：logs/ 与 data/（不入库）
```

## 安全与隐私

这个项目处理的是本机最私密的数据，几条硬约束：

1. **只读**。源库以只读方式打开，不写、不锁、不发消息。
2. **只监听本机**。服务绑定 `127.0.0.1`，不做局域网共享。
3. **敏感文件不入库**。`cache/`（明文库副本）、`config/ai_config.json`（含 API Key）、`runtime/`（含汇总正文）、`keys.json` 全部在 `.gitignore` 中。提交前请再确认一次 `git status`。
4. **密钥自己保管**。`keys.json` 泄漏等同于聊天记录明文泄漏，不要上传、不要截图、不要贴进 issue。

## 免责声明

本项目仅用于**个人本机聊天记录的查看与备份**。微信数据库属于个人数据，使用时请遵守当地法律法规及软件服务条款。请勿用于获取他人数据、商业转售或任何侵犯隐私的用途。使用者自行承担全部风险，作者不对数据丢失、账号异常或合规问题负责。

## 许可

本项目采用 [PolyForm Noncommercial License 1.0.0](LICENSE)。这是**非商业许可**，不属于 OSI 认可的开源许可——源码可见、可修改，但不许商用。

**允许**

- 个人学习、研究、实验、自用、私人娱乐、业余项目
- 慈善机构、教育机构、公共科研机构、公共安全与卫生机构、环保组织、政府部门使用
- 修改源码、分发副本（须遵守下述标注要求）

**禁止**

- 任何商业用途：直接售卖、集成进付费产品、作为商业服务的基础设施、以商业获利为目的的内部部署
- 再授权（sublicense）或转让许可

**二次开发须标注**

依据许可的 Notices 条款，分发本项目或其修改版时必须：

1. 附带许可条款全文，或指向 <https://polyformproject.org/licenses/noncommercial/1.0.0/> 的链接；
2. 保留仓库根目录的 `NOTICE` 文件，其中含 `Required Notice: Copyright (c) 2026 zhangloveyan`；
3. 在 README 或产品说明中注明「本项目基于 chatview 二次开发」，并给出原仓库地址。

**商业授权**：确需商用请联系作者单独授权。

## 文档

- [docs/README.md](docs/README.md) —— 完整技术说明：同步原理、判据、接口、字段口径、复杂度现状
- [docs/TODO.md](docs/TODO.md) —— 待解决项、简化候选、待观察清单
