#!/usr/bin/env python3
"""生成隔离测试库。用法：python tests/fixture.py  → 打印临时目录路径。

夹具覆盖整改计划阶段 0–2 的全部分支：格式、日期、AR、证据、归属、异常、cloud/归档/删除。
"""
import json, os, sqlite3, sys, tempfile, time
from datetime import datetime, timedelta, timezone

CN = timezone(timedelta(hours=8))


def ymd(days_ago=0):
    return (datetime.now(CN) - timedelta(days=days_ago)).strftime("%y%m%d")


SCHEMA = """CREATE TABLE sessions(
 id TEXT PRIMARY KEY, title TEXT, custom_title TEXT, status TEXT,
 created_at INTEGER, updated_at INTEGER, deleted_at INTEGER,
 last_activity_at INTEGER, transport TEXT)"""

ROWS = []          # (id, title, custom_title, status, days_ago, transport, deleted_at)


def add(sid, title, days=0, custom=None, status="completed", transport="local",
        deleted=None, ms=None, null_la=False):
    ROWS.append((sid, title, custom, status, days, transport, deleted,
                 ("NULL_TIME" if null_la else ms)))


def build(root):
    db = os.path.join(root, ".workbuddy", "workbuddy.db")
    os.makedirs(os.path.dirname(db), exist_ok=True)
    ws = os.path.join(root, ".workbuddy", "projects", "ws1")
    os.makedirs(ws, exist_ok=True)
    con = sqlite3.connect(db)
    con.executescript(SCHEMA)

    now = int(time.time() * 1000)
    add("ok-unchanged-0001", f"{ymd()}｜工作｜某项目尽调清单")                    # 不变
    add("ok-refresh-0002", f"{ymd(5)}｜工作｜方案｜复盘", days=0)                  # 换日期，正文含｜
    add("ok-ar-0003", f"{ymd(40)}｜研究｜插件调试", days=40)                      # 补 AR
    add("hold-noseg-0004", f"{ymd()}｜阶段验收")                                  # 缺段 → HOLD
    add("hold-badcat-0005", f"{ymd()}｜杂项｜接力计划")                            # 非法类别 → HOLD
    add("space-ok-0006", f" {ymd()}｜工作｜方案")                                   # 前导空格
    add("zw-ok-0007", f"\u200b{ymd()}｜工作｜方案")                                 # 零宽空格
    add("empty-title-0008", "")                                                   # 空标题 → pending
    add("long-ar-0009", "250101｜工作｜" + "乙" * 190, days=40)                     # 补 AR 超长 → error
    add("sec-ts-0010", "秒级时间戳", ms=int(now / 1000))                            # error
    add("null-ts-0011", "空时间", null_la=True)                                     # error
    add("null-status-0012", "空状态", status=None)                                  # error
    add("weird-status-0013", "未知状态", status="weird")                            # error
    add("cloud-0014", "云端会话", transport="cloud")                                # skip_cloud
    add("archived-0015", "已归档会话", status="archived")                           # skip_archived
    add("deleted-0016", "已删除会话", deleted=1234567890)                           # skip_deleted
    add("abcdef12-0000-0000-0000-000000000001", "歧义会话A")                        # HOLD 归属不明
    add("abcdef12-9999-9999-9999-000000000002", "歧义会话B")
    add("head-user-0019", "问询函回复", days=1)                                     # head 取首条用户
    add("corrupt-0020", "损坏会话", days=2)                                         # 证据不可用
    add("zw-body-0021", "250101｜工作｜甲\u200b乙 ", days=3)                          # 正文须逐字保留
    add("bad-date-0022", "261399｜工作｜方案")                                        # 非法日期 → HOLD
    add("null-id-0023", "空ID会话", days=1)                                          # id 为 NULL → error
    add("weird-del-0024", "非法删除标记", days=1, deleted="unknown")                  # error
    add("only-asst-0025", "只有助手开场", days=1)                                     # evidence=parsed
    add("miss-ev-0026", "无会话文件", days=1)                                         # evidence=missing
    add("abc00002-0000-0000-0000-000000000028", "他人bak文件")                        # HOLD 归属不明
    add("abc00003-0000-0000-0000-000000000029", "同前缀A")                            # HOLD 归属不明
    add("abc00003-9999-0000-0000-000000000030", "同前缀B")                            # HOLD 归属不明

    for sid, title, custom, status, days, transport, deleted, ms in ROWS:
        la = int((time.time() - days * 86400) * 1000)
        if ms == "NULL_TIME":
            la = None
        elif ms is not None:
            la = ms
        if sid == "null-id-0023":
            sid = None
        con.execute("INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?)",
                    (sid, title, custom, status, la, la, deleted, la, transport))
    con.commit()

    def dump(name, msgs):
        with open(os.path.join(ws, name), "w", encoding="utf-8") as f:
            for role, text in msgs:
                f.write(json.dumps({"type": "message", "role": role,
                                    "content": [{"type": "input_text", "text": text}]},
                                   ensure_ascii=False) + "\n")

    dump("empty-title-0008.jsonl", [("user", "<user_query>替某项目X整理申报材料</user_query>"),
                                    ("assistant", "好的")])
    dump("head-user-0019.jsonl", [("assistant", "你好，我是助手"),
                                  ("user", "<user_query>问询函回复怎么写</user_query>"),
                                  ("assistant", "这样写")])
    # 只放 B 的文件，A 缺失；B 与 A 前 8 位相同
    dump("abcdef12-9999-9999-9999-000000000002.jsonl",
         [("user", "<user_query>这是B会话的内容</user_query>")])
    with open(os.path.join(ws, "corrupt-0020.jsonl"), "w", encoding="utf-8") as f:
        f.write("{不是合法 JSON\n")
    # 只有助手开场，没有用户消息
    dump("only-asst-0025.jsonl", [("assistant", "你好，我是助手")])
    # 前缀命中，但文件名声明的是另一个完整 ID（库中不存在）
    dump("abc00002-7777-0000-0000-000000000099-bak.jsonl",
         [("user", "<user_query>这是别人会话的内容</user_query>")])
    # A、B 同前缀，只剩一份纯短名 → 归属不明
    dump("abc00003.jsonl", [("user", "<user_query>分不清是谁的内容</user_query>")])
    return root


if __name__ == "__main__":
    root = tempfile.mkdtemp(prefix="ctidy-fixture-")
    build(root)
    print(root)
