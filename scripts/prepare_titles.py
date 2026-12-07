#!/usr/bin/env python3
"""
conversation-tidy 批量预生成标题候选。

只读 workbuddy.db 与会话 jsonl，按规则批量产出「YYMMDD｜类别｜内容」候选，
标记无争议/有争议两类，供 LLM 做最后一轮审核后并发写入。

本脚本不写数据库。所有标题写入必须由调用方走官方重命名接口。

用法：
  python scripts/prepare_titles.py            # 人读格式
  python scripts/prepare_titles.py --json     # 机器可读（stdout 纯 JSON，诊断走 stderr）
  python scripts/prepare_titles.py --doctor   # 运行前健康检查，不改任何东西
  python scripts/prepare_titles.py --limit 10 # 只处理前 10 条
  python scripts/prepare_titles.py --ar-days 0  # 不标 AR（0 表示关闭归档前缀）

注意：Windows 下用 `python` 而非 `python3`。
"""
import sqlite3, json, glob, os, re, sys, argparse, datetime

# Windows GBK 控制台保护：先尝试切 UTF-8，失败则降级为 ASCII 输出（见下方符号替换）
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

# WorkBuddy 数据目录：优先环境变量，其次家目录简写，跨用户可移植
WB_HOME = os.environ.get("WORKBUDDY_HOME") or os.path.join(os.path.expanduser("~"), ".workbuddy")
DB_PATH = os.path.join(WB_HOME, "workbuddy.db")
DB = "file:" + DB_PATH + "?mode=ro"
PROJECTS = os.path.join(WB_HOME, "projects")
SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 类别关键词：只放领域/强特征词，不放"安装/测试/审查"这类泛动词。
# 泛动词会让工作类会话被误判成研究类，且不带 doubt 标记，连复核机会都没有。
WORK_KW = ["问询函", "尽调", "诉讼", "定增", "募集说明书", "并购", "重组", "控股权", "摘牌", "退市",
           "IPO", "资本运作", "投资者关系", "招股书", "财报", "年报", "估值", "路演", "董秘",
           "投融资", "标的", "备忘录", "内核", "申报", "底稿", "承销", "保荐", "发行人", "上市公司"]
RESEARCH_KW = ["skill", "Skill", "MCP", "连接器", "存储分析", "运行时", "命令行", "编辑器", "转录",
               "语音模型", "抓取", "记忆文件", "配置目录", "垃圾文件", "选型", "session", "会话",
               "重命名", "备份", "脚本", "插件", "工具链", "PaddleOCR", "prompt", "提示词"]
PERSONAL_KW = ["保险", "面试", "求职", "简历", "生活", "工资", "健康", "家庭", "旅行", "网球",
               "健身", "娱乐", "体检", "房贷"]
STUDY_KW = ["学习", "笔记", "课程", "框架", "资料目录", "教程", "知识", "科普", "读书"]

FALLBACK_CATEGORY = "待定"  # 判不了时的出口，绝不默认塞进"研究"

IDEMPOTENT_RE = re.compile(r"^(AR｜)?\d{6}｜")


def ar_sql(days):
    """生成 21 天（或自定义天数）判定表达式。days<=0 表示永不标记。"""
    if days <= 0:
        return "0"
    return (f"CASE WHEN julianday('now') - julianday(last_activity_at/1000, 'unixepoch') > {int(days)} "
            f"THEN 1 ELSE 0 END")


def load_custom_keywords():
    """读取 skill 根目录可选的 keywords.json，合并用户自定义项目名。
    格式：{"工作": ["项目A"], "个人": [], "学习": [], "研究": []}
    文件不存在时静默跳过，不影响默认词表。"""
    path = os.path.join(SKILL_ROOT, "keywords.json")
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return {k: [str(x) for x in v] for k, v in data.items() if isinstance(v, list)}
    except Exception:
        return {}


def classify(text, title, extra=None):
    """返回 (类别, 是否需人工复核)。判不了返回 '待定' + True。"""
    extra = extra or {}
    t = title or ""
    low = t.lower()
    for kw in list(extra.get("工作", [])) + WORK_KW:
        if kw.lower() in low:
            return "工作", False
    for kw in list(extra.get("个人", [])) + PERSONAL_KW:
        if kw in t:
            return "个人", False
    for kw in list(extra.get("学习", [])) + STUDY_KW:
        if kw.lower() in low:
            return "学习", False
    for kw in list(extra.get("研究", [])) + RESEARCH_KW:
        if kw.lower() in low:
            return "研究", False
    return FALLBACK_CATEGORY, True


def find_jsonl(sid):
    """定位会话 jsonl。先按完整 ID 匹配，再退到前 8 位，兼容不同命名习惯。"""
    pats = [sid + "*.jsonl"]
    if len(sid) > 8:
        pats.append(sid[:8] + "*.jsonl")
    for pat in pats:
        files = glob.glob(os.path.join(PROJECTS, "**", pat), recursive=True)
        if files:
            return files[0]
    return None


def read_head_tail(sid):
    """读首条用户消息 + 末 3 条消息。返回 (head, tail, 是否命中文件)。"""
    f = find_jsonl(sid)
    if not f:
        return "", "", False
    msgs = []
    try:
        with open(f, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if d.get("type") != "message":
                    continue
                role = d.get("role")
                if role not in ("user", "assistant"):
                    continue
                c = d.get("content", [])
                if isinstance(c, str):
                    t = c
                else:
                    t = " ".join(str(x.get("text", "")) for x in c
                                 if isinstance(x, dict) and isinstance(x.get("text"), str))
                m = re.search(r"<user_query>(.*?)</user_query>", t, re.S)
                if m:
                    t = m.group(1)
                t = re.sub(r"<system-reminder.*?</system-reminder>", "", t, flags=re.S).strip()
                t = re.sub(r"^<[^>]+>", "", t).strip()
                if t:
                    msgs.append((role, t))
    except Exception:
        return "", "", True
    if not msgs:
        return "", "", True
    head = msgs[0][1][:120].replace("\n", " ")
    tail = " / ".join(m[1][:150].replace("\n", " ") for m in msgs[-3:])[:400]
    return head, tail, True


def connect():
    if not os.path.exists(DB_PATH):
        sys.exit(f"未找到 WorkBuddy 数据库：{DB_PATH}\n"
                 f"请确认 WorkBuddy 已安装并至少运行过一次；"
                 f"如数据目录不在默认位置，设置环境变量 WORKBUDDY_HOME 指向实际目录。")
    con = sqlite3.connect(DB, uri=True)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(sessions)").fetchall()}
    except sqlite3.DatabaseError as e:
        sys.exit(f"读取 sessions 表失败：{e}\n可能不是有效的 WorkBuddy 数据库，或版本不兼容。")
    need = {"id", "title", "custom_title", "status", "deleted_at", "last_activity_at", "transport"}
    missing = need - cols
    if missing:
        sys.exit(f"数据库表结构不匹配，缺少字段：{', '.join(sorted(missing))}\n"
                 f"当前 WorkBuddy 版本可能与 Skill 不兼容，请勿强行写入。")
    return con


def fetch_rows(con, ar_days):
    q = f"""
    SELECT id, title, custom_title,
      substr(strftime('%Y%m%d', last_activity_at/1000, 'unixepoch', '+8 hours'), 3) AS ymd,
      {ar_sql(ar_days)} AS over, transport
    FROM sessions
    WHERE (deleted_at IS NULL OR deleted_at = -1) AND status <> 'archived'
    ORDER BY over DESC, last_activity_at DESC
    """
    return con.execute(q).fetchall()


def build(con, ar_days, limit=None):
    """返回 (条目列表, 统计)。条目字段对 pending 与 skip 保持一致。"""
    rows = fetch_rows(con, ar_days)
    extra_kw = load_custom_keywords()
    out, stat = [], {"total_rows": len(rows), "skip_cloud": 0, "idempotent": 0,
                     "missing_jsonl": 0, "empty_head": 0, "empty_tail": 0}
    pending = 0
    for rid, title, custom, ymd, over, transport in rows:
        nm = custom or title or ""
        if IDEMPOTENT_RE.match(nm):
            stat["idempotent"] += 1
            continue
        if transport == "cloud":
            stat["skip_cloud"] += 1
            out.append({"id": rid, "status": "skip_cloud", "ymd": ymd, "ar": bool(over),
                        "category": None, "doubt": False,
                        "old_title": title, "new_title": None, "head": "", "tail": ""})
            continue
        if limit is not None and pending >= limit:
            continue
        pending += 1
        head, tail, found = read_head_tail(rid)
        if not found:
            stat["missing_jsonl"] += 1
        if not head:
            stat["empty_head"] += 1
        if not tail:
            stat["empty_tail"] += 1
        cat, doubt = classify(head + " " + title, title, extra_kw)
        prefix = "AR｜" if over else ""
        out.append({"id": rid, "status": "pending", "ymd": ymd, "ar": bool(over),
                    "category": cat, "doubt": doubt, "old_title": title,
                    "new_title": f"{prefix}{ymd}｜{cat}｜{title}", "head": head, "tail": tail})
    stat["pending"] = pending
    return out, stat


def write_backup(out, total_rows, ar_days, out_dir=None):
    """写入前导出旧标题快照。这是留痕，不是自动回滚。"""
    pend = [r for r in out if r["status"] == "pending"]
    if not pend:
        return None
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    d = out_dir or os.path.join(SKILL_ROOT, "backups")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"backup-{stamp}.json")
    payload = {
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "ar_days": ar_days,
        "total_scanned": total_rows,
        "pending_count": len(pend),
        "note": "改名会同时覆盖 title 与 custom_title，原值仅存于此文件。这不是自动回滚，需要时人工读回。",
        "items": [{"id": r["id"], "old_title": r["old_title"],
                   "planned_title": r["new_title"], "category": r["category"]} for r in pend],
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    return path


def doctor(con, ar_days):
    """运行前健康检查：只读，不产生任何修改。"""
    rows = fetch_rows(con, ar_days)
    extra_kw = load_custom_keywords()
    n = len(rows)
    print(f"数据库：{DB_PATH}")
    print(f"sessions 关键字段：完整 [OK]")
    print(f"未删除未归档会话：{n} 条")
    if n == 0:
        print("结论：没有待处理会话，无需运行。")
        return
    cloud = sum(1 for r in rows if r[5] == "cloud")
    idem = sum(1 for r in rows if IDEMPOTENT_RE.match(r[2] or r[1] or ""))
    over = sum(1 for r in rows if r[4])
    pending = [(r[0], r[1], r[2]) for r in rows
               if not IDEMPOTENT_RE.match(r[2] or r[1] or "") and r[5] != "cloud"]
    hit = empty_h = empty_t = 0
    cats = {}
    for rid, title, custom in pending:
        head, tail, found = read_head_tail(rid)
        hit += found
        empty_h += (not head)
        empty_t += (not tail)
        cat, _ = classify(head + " " + title, title, extra_kw)
        cats[cat] = cats.get(cat, 0) + 1
    p = len(pending)
    print(f"幂等跳过（已符合格式）：{idem} 条")
    print(f"待改名：{p} 条")
    print(f"cloud 跳过：{cloud} 条")
    if p == 0:
        print()
        print("建议：没有待改名会话，无需运行。如需重跑已改名的会话，先清理其标题前缀。")
        return
    print(f"jsonl 命中：{hit}/{p}（{hit/p*100:.0f}%）")
    print(f"首条消息为空：{empty_h} 条（{empty_h/p*100:.0f}%）")
    print(f"末段消息为空：{empty_t} 条（{empty_t/p*100:.0f}%）")
    print(f"AR 占比（>{ar_days} 天）：{over}/{n}（{over/n*100:.0f}%）")
    print(f"分类分布：{dict(sorted(cats.items(), key=lambda x: -x[1]))}")
    print()
    print("建议：")
    if hit / p < 0.8:
        print("  [WARN] jsonl 命中率偏低，分类可能退化成仅凭标题判断；"
              "可先确认会话记录目录结构（WORKBUDDY_HOME/projects）。")
    if ar_days > 0 and over / n > 0.5:
        print(f"  [WARN] AR 占比 {over/n*100:.0f}%，前缀区分度下降；"
              f"如确属长期历史库，可用 --ar-days 60 放宽。")
    if cats.get(FALLBACK_CATEGORY, 0) / p > 0.3:
        print(f"  [WARN] '{FALLBACK_CATEGORY}' 类占比偏高，建议在 keywords.json 补充你的项目名/公司名。")
    print("  首次使用建议加 --limit 10 先看效果，确认后再全量。")


def main():
    ap = argparse.ArgumentParser(description="conversation-tidy 批量预生成会话标题候选")
    ap.add_argument("--json", action="store_true", help="输出 JSON（stdout 纯 JSON，诊断进 stderr）")
    ap.add_argument("--doctor", action="store_true", help="只做健康检查，不产出改名清单")
    ap.add_argument("--limit", type=int, default=None, help="只处理前 N 条待改名会话")
    ap.add_argument("--ar-days", type=int, default=21,
                    help="超过多少天标记 AR｜前缀（默认 21，0 表示不标记）")
    ap.add_argument("--backup", dest="backup", action="store_true", default=True,
                    help="写入前导出旧标题快照（默认开启）")
    ap.add_argument("--no-backup", dest="backup", action="store_false", help="不生成快照")
    ap.add_argument("--backup-dir", default=None, help="快照输出目录（默认 Skill 根目录 backups/）")
    args = ap.parse_args()

    con = connect()
    if args.doctor:
        doctor(con, args.ar_days)
        return

    out, stat = build(con, args.ar_days, args.limit)

    if args.backup:
        path = write_backup(out, stat["total_rows"], args.ar_days, args.backup_dir)
        if path:
            print(f"已生成旧标题快照：{path}", file=sys.stderr)

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        for r in out:
            if r["status"] == "skip_cloud":
                print(f"SKIP[cloud] {r['old_title']}")
                continue
            flag = "?" if r["doubt"] else " "
            print(f"{flag} {r['new_title']}")
    pend = [r for r in out if r["status"] == "pending"]
    print(f"--- 共 {stat['total_rows']} 条；待改名 {len(pend)}；"
          f"cloud 跳过 {stat['skip_cloud']}；幂等跳过 {stat['idempotent']}；"
          f"争议 {sum(1 for r in pend if r['doubt'])}；"
          f"jsonl 未命中 {stat['missing_jsonl']} ---", file=sys.stderr)


if __name__ == "__main__":
    main()
