# 任务：审查一个生产中的日志型增量同步器的业务逻辑

你是资深系统/数据库工程师，任务是**找缺陷**，不是做代码风格点评。

你要审的是一段正在本机生产运行、每天 24 小时跑的代码。它错一次，用户看到的就是**错误的聊天记录**——不是报错，是**静默的数据错误**，比崩溃更严重。

---

## 一、背景（你没有上下文，这里给全）

Windows 机器上，从微信 PC 客户端自己的本地数据库增量同步一份副本，再起一个只读 HTTP 服务给自研的聊天查看器用。

源目录（**只读，绝对不允许写**）：
`C:\Users\Administrator\Documents\WeChat Files\...\Msg\` 下的 11 个库：
session.db / contact.db / message_0..2.db / biz_message_0..1.db / media_0..1.db / hardlink.db / head_image.db

关键事实：

1. 微信的库是 **SQLCipher** 加密的，AES-256-CBC。每页 4096 字节，布局：
   `密文[0,4016) + IV[4016,4032) + 校验码[4032,4096)`；
   page 1 前面还有 16 字节 salt，所以 page 1 的密文是 `[16,4016)`。
2. 微信同时开着 **WAL** 模式。WAL 文件**永不截断**：checkpoint 之后只把头部 `salt1/salt2` 换一组、并把 `[12,16)` 的 checkpoint 序号自增 1，文件大小仍停在高水位（实测各库 8,272 ~ 4,194,304 不等）。
3. 缓存 = 主库全量解密后的副本 + 在它之上重放 WAL 里的帧。缓存里的库是明文 SQLite，供查看器直接只读查询。
4. 我们要的是**增量**：绝不能每 2 秒把几百 MB 重新解一遍。

---

## 二、被审文件（请逐个读完再下结论）

目录 `C:\Users\Administrator\.wechat_mcp\chatview\`

| 文件 | 行数 | 职责 |
|---|---|---|
| `sync.py` | 473 | **核心，重点审**。增量同步器 |
| `server.py` | 1003 | HTTP + 消息解析（XML/图片/语音） |
| `monitor.py` | 381 | 自监控（ctypes 直读进程，不用 WMI） |
| `scripts/supervisor.py` | 230 | 常驻托管：进程退出/假死检测，信号文件指挥重启 |
| `test_wal_sync.py` | 202 | 同步器集成测试（真起 SQLite 造 WAL） |

`sync.py` 关键函数行号（以此为准，不要按名字猜位置）：

- `PAGE=4096 / RESERVE=80 / SALT=16` 常量：27-31
- `NEEDED` 11 个库清单：37-49；`FROZEN` 4 个历史分片：51-52
- `DbState`（字段：src_size/src_mtime/wal_size/wal_mtime/salt/cp_seq/applied/pages/synced_at/rebuilds/note）：59-84
- `_decrypt_page()`：87-94
- `ensure()`：119-145
- `_event()` 写 events.jsonl：155-163
- `status()`：194-226
- `_tick_one()`：**227-296（最核心）**
- `_pages_lost()`：297-308
- `_wal_head()` 读 salt + cp_seq：309-328
- `_apply_wal()` 按帧 seek+read：329-379
- `_refresh_pages()`：380-393
- `_rebuild()` 整库重解：394-430

---

## 三、核心算法（我要你验的就是这几条推理）

**世代（generation）**：WAL 每被 reset 一次，`cp_seq`（头 `[12,16)`）加 1，`salt1/salt2` 换新。一个世代内我们记住自己写过哪些页号（`st.pages`）和消费到哪个字节偏移（`st.applied`）。

**换世代时的分支**（`_tick_one` 267-286）：

```
delta = (cp_seq - st.cp_seq) & 0xFFFFFFFF
if st.pages and delta == 1:   → _refresh_pages(st, st.pages)   # 只重读自己写过的那几页（通常 < 10 页）
else:                          → 标记"待重解"，放弃页号集
```

理由：delta==1 说明这中间只发生过一次整代 checkpoint，主库这次"变化"就是我们上一世代写过的那些页被回写，重读它们即可，不必整库重解。delta>1 说明中间有整代被 checkpoint 掉而我们没见过，必须整库重解。

**丢页判据**（`_pages_lost` 297-308）：主库比自己**上次观测的主库**小了一页以上 → 认为被截断，增量不可靠。**不能拿主库跟缓存比**（缓存本来就该比主库大，因为 WAL 的页先落缓存）。

**按帧读**（`_apply_wal`）：`frame = 4096+24`；循环 `seek(offset); read(24)` 读帧头，取 `pgno/db_size/frame_salt`，帧 salt 与头 salt 不符就 break。不整块读，避免 checkpoint 后当前世代 0 帧却白读 4MB。

---

## 四、基线数字（全部可复现，请拿去交叉核对，发现对不上直接报）

来源：`chatview/metrics.csv`（17 列 × 5,566 行）、`chatview/events.jsonl`（一行一事件）、`runtime/logs/supervisor.log`（可用性与重启事件）。

夜间不间断运行 7.7 小时（00:50 → 09:30，用户离机，无其他操作）：

- CPU：单核均值 **0.99%**，峰值 **5.00%**
- 私有内存：78.5MB 起步 → 105~107MB 后平台化，平台期 **+0.3MB/h**
- 读盘：均 **2.27MB/s**，峰 **22.08MB/s**；写盘：均 **14.92KB/s**，峰 **20,186KB/s**（瞬时）
- 句柄：均 **200**
- 同步延迟：均 **1.04s**，峰 **2.60s**
- 采样中断 **0** 次，同步异常 **0** 次
- 全程只整库重解 **2 次**：07:23 `biz_message_0.db` 25,287 页；09:53 `message_2.db` 19,172 页

解密吞吐实测：**145~195 MB/s**（74.9MB / 19,177 页 = 379~530ms；98.8MB / 25,287 页 ≈ 700ms）。

`events.jsonl` 当前 116 条：`apply` 75 条、`generation` 41 条（delta=1 共 40 条，delta=2 共 1 条），`rebuild` **0 条**，`pages_lost` **0 条**。

容量推算（请自己复核这个除法）：`biz_message_0.db` 的 WAL 只有 **512 个帧槽**（2,109,472 = 32 + 512×4120），一代最多装 512 页 → 25,287 页要倒 ≈**49 次 checkpoint** 才能全部落主库。这就是它"跨多代"的原因，属设计必然，不是 bug。

---

## 五、已经踩过的坑（不要重复报，但要质疑修法是否引入了新洞）

1. `pending` 曾永远 true：老判据 `wal_size > applied` 在 WAL 不截断 + 换世代后 `applied=32` 时恒成立。现改为实时比对 `(size, mtime_ns)`。
2. `age` 曾一直涨：`synced_at` 只在有变更时更新。现无变化分支也刷新。
3. 曾每次 checkpoint 整库重解（11 分钟 8 次）：换世代分支先 `_refresh_pages` 再 `st.pages=set()`，紧接着 `if main_changed and not st.pages: _rebuild()` 必然命中。现引入 `cp_seq` 判 delta，delta==1 时置 `explained = main_changed`。
4. `_pages_lost` 曾拿主库跟缓存比，12 分钟误判 3 次。现改成跟"自己上次观测的主库"比 + 250ms 后二次确认。

---

## 六、必须给出判断的 8 条（对/错/有条件成立，都要给依据）

1. **`delta == 1` 就只重读自己写过的页，这个推理有没有漏洞？**
   特别是：一次 checkpoint 是否可能只回写**部分**帧？若只回写了部分，`st.pages` 里未被回写的页我们重读了——无害；但**已被回写**的页，我们缓存里的版本与主库是否一定一致？重读主库页覆盖缓存，会不会反而用旧数据盖掉新数据？

2. **`delta > 1` 但 `main_changed == False`** 时，页号集被丢弃，靠 269 行 `if main_changed and not st.pages and not explained` 兜底重解。这个兜底**是否覆盖全部路径**？是否存在 delta>1 而主库 mtime/size 都没变（例如 WAL 空 reset）、从而静默跳过、缓存就此永久缺页的时序？

3. **`_pages_lost` 新判据会不会漏掉真丢页**？主库被 checkpoint 重写后**变大**是正常的，但如果微信做了 VACUUM/删表导致库缩小但仍在"上次观测 - 4096"以内，增量就不可靠了，我们却判不丢。这个 4096 容差该怎么定？

4. **`st.applied = 32` 与 `st.pages = set()` 在 284-285 行无条件执行**：如果这次 tick 同时发生了"换世代 + 新世代已有帧"，先重置再 `_apply_wal` 是否一定不重复、不遗漏？重放同一帧是否幂等？

5. **250ms 二次确认**（250-259 行）是不是引入了新竞态？`time.sleep` 在持有/不持有锁的位置是否安全（注意 262 行才 `with self.lock`）？两次 stat 之间主库又被 checkpoint，`src_stat` 被覆盖但 `st.src_size` 未更新，`_pages_lost` 的比较基准是否被污染？

6. **`_apply_wal` 的提交帧判定**：只应用到最后一个 commit 帧。请确认在"一个事务跨两次 tick 才写完"的情况下，未提交帧会不会被永久跳过（下次 tick `applied` 已越过它们）？

7. **`FROZEN` 4 个历史分片只解一次、之后只看 mtime**：微信会不会对历史分片做后台整理（改内容但 mtime 精度/时区导致未变）？这个假设的风险有多大？

8. **`server.py` 的消息解析边界**：`unpack_text` / `xml_root` / `message_body` / `ImageDecoder`。给了畸形 XML、超长属性、非 UTF-8 字节、`local_type` 越界、图片文件被截断，会不会抛未捕获异常把整个请求打挂（而不是降级成"这条消息显示不出"）？

---

## 七、我判断不了的开放问题（最想要你的答案）

1. **部分 checkpoint 的一致性有没有权威依据？** 我读 SQLite 文档得到的理解是 checkpoint 总是从 WAL 头顺序回写、且能安全中断。若为真，第 6.1 条就基本安全。**请给出可验证的结论或源码/文档出处**，别只说"一般来说"。
2. **`cp_seq` 是否真的每次 reset 必 +1、且只 +1？** 有没有可能一次 checkpoint 让它跳好几个数、或者被多进程同时 checkpoint 导致序号乱掉？微信自己也是这个 WAL 的写入者。
3. **微信的 WAL 会不会被它自己做 `wal_checkpoint(TRUNCATE)` 直接清零**（size 归 0 而 salt 不变）？若会，我们的 `_wal_head` 在 `wal_size < 32` 时返回 `(None, 0)`，会不会把 `st.salt` 置 None 从而丢掉世代跟踪？
4. **我们的缓存是"解密后的明文 SQLite"**，由我们手写页、从不执行 SQL。这个裸文件在被 `sqlite3` 以只读方式打开时，**页校验和 / freelist / header 里的 `change counter` 是否会被 SQLite 判为损坏**？有没有必要自己维护 `change counter`（header 偏移 24）？
5. **`_decrypt_page` 对 page 1 的处理**丢掉了原库 header 里的预留字段，直接把 `SQLite format 3\0` + 解密体 + 80 个零拼回去，并把 `[4016,4096)` 抹零。这会不会破坏 SQLite 依赖的页内结构（比如 page 1 的 `sqlite_master` 根页偏移）？我只验证了"能正常查询"，没验证"边界情况全部正确"。
6. **约 22% 图片不可达**（`/api/media/image` 返回失败），我怀疑是微信新版把部分图片挪到了别的存储、或 hardlink 索引里存的是相对路径需要重拼。**这条我没定位到根因**，请给排查路径。
7. **语音 silk 解码、表情包解密、`message_fts` 全文索引**这三块我直接跳过了（未实现）。请判断：跳过它们会不会让"消息列表"出现**结构性问题**（比如缺条、串行、时间轴错乱），还是只是"某类消息显示为空"这种局部缺陷？

---

## 八、输出格式（严格遵守）

按严重程度分四级，每级下逐条列：

- **[阻断]** 会导致静默数据错误 / 数据丢失 / 崩溃
- **[严重]** 特定时序下出错，或性能会随数据增长崩掉
- **[建议]** 可维护性、可观测性
- **[存疑]** 你也没把握、需要更多信息的——**请明确写出你需要什么信息才能定性**

每条必须包含：

1. **位置**：`文件:行号` + 函数名
2. **断言**：一句话说清错在哪
3. **判据**：怎么证明它错——能跑的命令、能构造的时序、或者文档/源码出处。**"这段代码看起来有问题"不算判据。**
4. **后果**：出错时用户看到什么现象
5. **修法**：给补丁级方案（改哪几行、改成什么），不要泛泛说"建议加锁/建议重构"

最后单独一节 **「我无法判断的部分」**，列出你确实给不出结论的问题 + 缺什么信息。

---

## 九、硬约束（你的方案必须在这个框里可行）

- 源目录**只读**，任何方案都不得写源库（微信正在用，写它会炸）。
- 单文件 Python，**不许引入 ORM / 数据库引擎 / 装包**（除了已有的 `pycryptodome`）。
- **不许用 WMI**：实测 `Win32_PerfFormattedData_PerfProc_Process` 常驻采样会把 `WmiPrvSE` 顶到 15~46%，污染被测对象本身。监控只能用 ctypes 调 kernel32/psapi。
- **`schtasks.exe` 在本机安全策略黑名单里**，不许用它做定时。
- 新增依赖、改表结构、加重型缓存的方案，一律先说明代价再给。
- 不许建议"改用 SQLite 官方 backup API / 换个同步框架"——源库是加密的且被独占，这条走不通。
