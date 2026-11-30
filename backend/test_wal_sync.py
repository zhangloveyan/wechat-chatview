# -*- coding: utf-8 -*-
"""端到端验证 WAL 增量：造一个真实加密的 WAL 帧，看它能不能覆盖到缓存里。

做法：复制源库 → 取第 5 页解密 → 改几个字节 → 用同一把密钥重新加密成 WAL 帧
→ 交给 Syncer → 断言缓存库第 5 页变成了改过的内容。
"""

import json
import os
import shutil
import struct
import time
from pathlib import Path

from Crypto.Cipher import AES

import sync
from sync import PAGE, RESERVE, IV_LEN, Syncer

KEYS_PATH = sync.KEYS_PATH               # config/keys.json（或兼容的历史位置）
REL = r"message\message_2.db"

if not KEYS_PATH.exists():
    raise SystemExit(
        f"[skip] 找不到 {KEYS_PATH}\n"
        f"       本测试需要真实密钥与源库。先启动一次 chatview 让它提取密钥，"
        f"或用环境变量 CHATVIEW_KEYS 指向 keys.json。"
    )

KEYS = json.loads(KEYS_PATH.read_text(encoding="utf-8"))
if not KEYS.get(REL, {}).get("enc_key") or not KEYS.get("_db_dir"):
    raise SystemExit(f"[skip] keys.json 缺少 {REL} 的 enc_key 或 _db_dir 条目")

SRC = Path(KEYS["_db_dir"]) / REL
if not SRC.exists():
    raise SystemExit(f"[skip] 源库不存在：{SRC}")

TMP = sync.ROOT / "_synctest"       # 仓库内临时目录，已在 .gitignore 排除
KEY = bytes.fromhex(KEYS[REL]["enc_key"])


def settle() -> None:
    """改完文件后等一下再 tick。

    tick 用 (size, mtime_ns) 判断文件有没有变；Windows 时钟粒度约 15.6ms，
    同一时间片里连写两次，mtime 不变、大小也不变（WAL 帧长固定），tick 就会认为
    「没变化」直接跳过。实测原来跨代 checkpoint 一步稳定失败，加 50ms 后 3/3 通过。
    """
    time.sleep(0.05)


def decrypt_page(blob, pgno):
    iv = blob[PAGE - RESERVE:PAGE - RESERVE + IV_LEN]
    if pgno == 1:
        plain = sync.HDR + AES.new(KEY, AES.MODE_CBC, iv).decrypt(blob[16:PAGE - RESERVE])
    else:
        plain = AES.new(KEY, AES.MODE_CBC, iv).decrypt(blob[:PAGE - RESERVE])
    return plain + b"\x00" * RESERVE


def encrypt_page(plain, iv):
    return AES.new(KEY, AES.MODE_CBC, iv).encrypt(plain[:PAGE - RESERVE]) + iv + b"\x00" * 64


def main() -> None:
    if TMP.exists():
        shutil.rmtree(TMP)
    (TMP / "message").mkdir(parents=True)
    dst_src = TMP / REL
    print("复制源库 ...", end=" ", flush=True)
    shutil.copy2(SRC, dst_src)
    print("ok", dst_src.stat().st_size, "字节")

    total = dst_src.stat().st_size // PAGE
    with open(dst_src, "rb") as f:
        f.seek(4 * PAGE)
        raw5 = f.read(PAGE)
    plain5 = decrypt_page(raw5, 5)
    print("第 5 页解密头:", plain5[:8].hex(), "类型:", plain5[0])

    # 只在页尾空闲区改字节，保证 SQLite 结构不被破坏
    patched = bytearray(plain5)
    patched[PAGE - RESERVE - 8:PAGE - RESERVE] = b"WALSYNCT"
    changed = bytes(patched)
    assert changed != plain5

    iv = bytes(range(16))
    frame = encrypt_page(changed, iv)
    salt = (0x1234ABCD, 0x9876FEDC)
    header = struct.pack(">8I", 0x377F0682, 3007000, PAGE, 1, salt[0], salt[1], 0, 0)
    frame_head = struct.pack(">6I", 5, total, salt[0], salt[1], 0, 0)
    wal = header + frame_head + frame
    (TMP / (REL + "-wal")).write_bytes(wal)
    print(f"造好 WAL：{len(wal)} 字节，1 帧（页 5，db_size={total}）")

    sync.EVENTS = TMP / "events.jsonl"      # 别把测试事件写进真实的事件流水
    syncer = Syncer(TMP, TMP / "_cache", KEYS_PATH, logger=lambda m: None)
    syncer.ensure()
    st = syncer.state[REL]
    print("首次解密后 applied =", st.applied, " notes =", st.note)

    # 主库复制时 WAL 已存在，ensure→_rebuild 会顺带应用；若没应用再 tick 一次
    if st.applied == 32:
        print("rebuild 未消费 WAL，走 tick 快路径 ...")
        settle()
        syncer.tick()
        print("tick 后 applied =", st.applied, " note =", st.note)

    with open(TMP / "_cache" / REL, "rb") as f:
        f.seek(4 * PAGE)
        got = f.read(PAGE)
    print("缓存第 5 页是否等于打过补丁的内容:", got == changed)
    print("补丁位置是否命中 'WALSYNCT':", got[PAGE - RESERVE - 8:PAGE - RESERVE] == b"WALSYNCT")
    print("缓存文件页数:", (TMP / "_cache" / REL).stat().st_size // PAGE, "期望", total)

    # 幂等：再 tick 两次不应重复应用
    for _ in range(2):
        settle()
        syncer.tick()
    with open(TMP / "_cache" / REL, "rb") as f:
        f.seek(4 * PAGE)
        again = f.read(PAGE)
    print("重复 tick 后仍然一致:", again == changed, " rebuilds =", st.rebuilds)

    # status 口径：WAL 没动 → pending False；WAL 动过 → 下一次 tick 前 pending True
    # （老判据 wal_size > applied 会永远 True，因为 WAL 长度恒 4MB、换世代后 applied=32）
    def row():
        return next(d for d in syncer.status()["dbs"] if d["name"] == "message_2.db")

    quiet = row()
    print("静默时 pending:", quiet["pending"], "age:", quiet["age"], "wal:", quiet["walSize"])
    (TMP / (REL + "-wal")).touch()
    dirty = row()
    print("WAL 动过 pending:", dirty["pending"])
    settle()
    syncer.tick()
    after = row()
    print("tick 后 pending:", after["pending"], "age:", after["age"])
    assert quiet["pending"] is False and dirty["pending"] is True and after["pending"] is False

    # ---- checkpoint 单代：主库被写回、cp_seq +1 ----
    # 期望"只重读那几页"，不整库重解。先把缓存第 5 页弄脏，再把打好补丁的页写进主库，
    # 然后把 WAL 头换成新 salt、cp_seq 从 1 变 2（帧还是旧 salt，属于上一代残留）。
    with open(TMP / "_cache" / REL, "r+b") as f:
        f.seek(4 * PAGE)
        f.write(b"\x00" * PAGE)
    with open(dst_src, "r+b") as f:
        f.seek(4 * PAGE)
        f.write(encrypt_page(changed, bytes(range(16, 32))))
    salt2 = (0xAAAA1111, 0xBBBB2222)
    head2 = struct.pack(">8I", 0x377F0682, 3007000, PAGE, 2, salt2[0], salt2[1], 0, 0)
    (TMP / (REL + "-wal")).write_bytes(head2 + frame_head + frame)
    before = st.rebuilds
    settle()
    syncer.tick()
    with open(TMP / "_cache" / REL, "rb") as f:
        f.seek(4 * PAGE)
        fixed = f.read(PAGE)
    print("单代 checkpoint: rebuilds 增量", st.rebuilds - before,
          "| 缓存页从主库重读修回", fixed == changed, "| note:", st.note)
    assert st.rebuilds == before and fixed == changed

    # ---- checkpoint 跨两代：cp_seq 从 2 跳到 4 ----
    # 说明中间有一整代被 checkpoint 进主库而我们从没见过，必须整库重解。
    with open(dst_src, "rb") as f:
        f.seek(5 * PAGE)
        raw6 = f.read(PAGE)
    p6 = bytearray(decrypt_page(raw6, 6))
    p6[PAGE - RESERVE - 8:PAGE - RESERVE] = b"XGEN0001"
    with open(dst_src, "r+b") as f:
        f.seek(5 * PAGE)
        f.write(encrypt_page(bytes(p6), bytes(range(32, 48))))
    head3 = struct.pack(">8I", 0x377F0682, 3007000, PAGE, 4, 0xCCCC3333, 0xDDDD4444, 0, 0)
    (TMP / (REL + "-wal")).write_bytes(head3 + frame_head + frame)
    before = st.rebuilds
    settle()
    syncer.tick()
    with open(TMP / "_cache" / REL, "rb") as f:
        f.seek(5 * PAGE)
        page6 = f.read(PAGE)
    print("跨代 checkpoint: rebuilds 增量", st.rebuilds - before,
          "(期望 1) | 新页内容进来了", page6[PAGE - RESERVE - 8:PAGE - RESERVE] == b"XGEN0001")
    assert st.rebuilds == before + 1

    # 模拟"WAL 已应用、状态还没落盘就被杀"：把 applied 退回 32，并把缓存第 5 页弄脏，
    # 重启后第一次 tick 必须从 WAL 重放这一帧把脏页修回来。
    # 先把 WAL 还原成"第 1 代、帧有效"的样子，否则上一段换过 salt，帧已经不属于当前世代。
    (TMP / (REL + "-wal")).write_bytes(header + frame_head + frame)
    state_path = TMP / "_cache" / "_sync_state.json"
    data = json.loads(state_path.read_text(encoding="utf-8"))
    data[REL]["applied"] = 32
    data[REL]["salt"] = [salt[0], salt[1]]
    data[REL]["cp_seq"] = 1
    data[REL]["wal_size"] = len(header) + len(frame_head) + len(frame)
    state_path.write_text(json.dumps(data), encoding="utf-8")
    with open(TMP / "_cache" / REL, "r+b") as f:
        f.seek(4 * PAGE)
        f.write(b"\x00" * PAGE)
    s2 = Syncer(TMP, TMP / "_cache", KEYS_PATH, logger=lambda m: None)
    s2.ensure()
    s2.tick()
    with open(TMP / "_cache" / REL, "rb") as f:
        f.seek(4 * PAGE)
        heal = f.read(PAGE)
    print("崩溃重启后是否重放 WAL 修回脏页:", heal == changed,
          " applied =", s2.state[REL].applied)
    assert heal == changed

    # 事件流水（P0）：每次换世代/重读/重解都要留痕
    events = TMP / "events.jsonl"
    kinds = []
    if events.exists():
        kinds = [json.loads(line)["ev"] for line in events.read_text(encoding="utf-8").splitlines() if line.strip()]
    print("events.jsonl 事件序列:", " ".join(kinds))
    assert "rebuild" in kinds and "generation" in kinds, "事件流水缺失"
    rebuilds = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()
                if '"rebuild"' in line]
    print("重解事件带耗时:", all("ms" in r for r in rebuilds), "| 示例:", rebuilds[-1] if rebuilds else None)

    # _pages_lost 判据：只有"主库比自己上次观测小"才算丢页。
    # 缓存比主库大是正常状态（WAL 的页先落缓存），不能据此重解。
    st.src_size = total * PAGE
    print("主库没变小（缓存更大）→ lost:", syncer._pages_lost(st, total * PAGE))
    print("主库真缩 5 页 → lost:", syncer._pages_lost(st, (total - 5) * PAGE))
    assert syncer._pages_lost(st, total * PAGE) is False
    assert syncer._pages_lost(st, (total - 5) * PAGE) is True

    # ---- 换世代时补读旧世代尾巴（本轮新增的核心用例）----
    # 场景：旧世代里有一笔已提交、我们还没消费的帧（页 6），随后 checkpoint(RESTART)
    # 换世代。旧 WAL 的帧区在 reset 后原地保留，必须用旧 salt 把尾巴读出来；
    # 只重读"自己写过的页"会漏掉它，而且 pending 还会是 False。
    with open(dst_src, "rb") as f:
        f.seek(6 * PAGE)
        tail_raw = f.read(PAGE)
    tail_plain = bytearray(decrypt_page(tail_raw, 7))
    tail_plain[PAGE - RESERVE - 8:PAGE - RESERVE] = b"TAILPAGE"
    tail_frame = encrypt_page(bytes(tail_plain), bytes(range(48, 64)))
    salt_old = (0x5555AAAA, 0x6666BBBB)
    salt_new = (0x7777CCCC, 0x8888DDDD)
    head_old = struct.pack(">8I", 0x377F0682, 3007000, PAGE, 5, salt_old[0], salt_old[1], 0, 0)
    head_new = struct.pack(">8I", 0x377F0682, 3007000, PAGE, 6, salt_new[0], salt_new[1], 0, 0)
    fh_old = struct.pack(">6I", 5, total, salt_old[0], salt_old[1], 0, 0)
    fh_tail = struct.pack(">6I", 7, total, salt_old[0], salt_old[1], 0, 0)
    # 旧世代：帧1 = 已消费的页5；帧2 = 未消费的页6（就是这个用例要救的）
    old_wal = head_old + fh_old + frame + fh_tail + tail_frame
    (TMP / (REL + "-wal")).write_bytes(old_wal)

    st2 = syncer.state[REL]
    st2.salt, st2.cp_seq = salt_old, 5
    st2.applied = len(head_old) + len(fh_old) + len(frame)   # 只消费了第一帧
    st2.pages = {5}
    st2.wal_size, st2.wal_mtime = len(old_wal), -1
    st2.src_mtime = -1                                       # 强制认定主库"变了"，走真实分支
    # 模拟 checkpoint 已经把页 5/6 写回主库，只把 WAL 头换成新世代（帧区原地不动）
    with open(dst_src, "r+b") as f:
        f.seek(4 * PAGE)
        f.write(encrypt_page(changed, bytes(range(16, 32))))
        f.seek(6 * PAGE)
        f.write(encrypt_page(bytes(tail_plain), bytes(range(48, 64))))
    (TMP / (REL + "-wal")).write_bytes(head_new + old_wal[32:])   # 只换头，帧区保留
    before = st2.rebuilds
    settle()
    syncer.tick()
    with open(TMP / "_cache" / REL, "rb") as f:
        f.seek(6 * PAGE)
        tail_got = f.read(PAGE)
    tail_ok = tail_got[PAGE - RESERVE - 8:PAGE - RESERVE] == b"TAILPAGE"
    print("换世代补读尾巴: rebuilds 增量", st2.rebuilds - before,
          "(期望 0) | 未消费帧已补上", tail_ok, "| note:", st2.note)
    assert st2.rebuilds == before, "补读尾巴不该触发整库重解"
    assert tail_ok, "旧世代未消费的已提交帧被漏掉了"

    # ---- WAL 被清零：游标必须回落，否则新世代第一笔提交会被跳过 ----
    (TMP / (REL + "-wal")).write_bytes(b"")
    st3 = syncer.state[REL]
    st3.applied = 999999          # 故意留一个大游标
    st3.salt = salt_new
    st3.wal_size, st3.wal_mtime = 0, -1
    settle()
    syncer.tick()
    print("WAL 清零后 applied 回落到:", st3.applied, "salt:", st3.salt)
    assert st3.applied == 32 and st3.salt is None, "WAL 清零后游标没回落"

    # ---- 回归：重解后不该连续重解（曾经 8 分钟 35 次）----
    # 场景复现：整库重解把 applied 设回 32 → 下一轮换代时
    # _recover_tail 因 applied<=32 返回 complete=False → 又判"无法证明完整"
    # → 再次重解 → applied 又是 32 …… 死循环。
    # 判据：重解后，即使主库继续变化（WAL 空），也只允许跳过，不许立刻再重解。
    print("\n-- 死循环回归 --")
    st4 = syncer.state[REL]
    (TMP / (REL + "-wal")).write_bytes(b"")     # WAL 空 = checkpoint 已清
    base_rebuilds = st4.rebuilds

    # 人为改主库 mtime+size，模拟 checkpoint 后直接落盘
    with open(TMP / REL, "r+b") as f:
        f.seek(4 * PAGE)
        f.write(b"\x11" * 8)
    os.utime(TMP / REL, None)

    st4.just_rebuilt = True                      # 等价于"上一轮刚重解过"
    for i in range(3):
        with open(TMP / REL, "r+b") as f:        # 每轮都再动一下主库
            f.seek(4 * PAGE + 16 + i)
            f.write(b"\x22")
        os.utime(TMP / REL, None)
        settle()
        syncer.tick()
        print(f"  第 {i + 1} 次 tick 后 rebuilds 增量 = {st4.rebuilds - base_rebuilds}")

    grew = st4.rebuilds - base_rebuilds
    print("  连续 tick 后累计重解:", grew, "次（豁免只用一次，因此应为 1）")
    assert grew <= 1, f"仍然在死循环：3 次 tick 触发 {grew} 次重解"

    shutil.rmtree(TMP, ignore_errors=True)
    print("\n已清理临时目录", TMP)


if __name__ == "__main__":
    main()
