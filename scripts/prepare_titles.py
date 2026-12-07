#!/usr/bin/env python3
"""
conversation-tidy 批量预生成标题候选。

只读 workbuddy.db 与会话 jsonl，按规则批量产出「YYMMDD｜类别｜内容」候选，
标记无争议/有争议两类，供 LLM 做最后一轮审核后并发写入。

本脚本不写数据库。所有标题写入必须由调用方走官方重命名接口。

用法：
  python scripts/prepare_titles.py --init-config    # 生成 config.json 模板
  python scripts/prepare_titles.py --reset-config   # 用内置默认值覆盖 config.json
  python scripts/prepare_titles.py --doctor         # 运行前健康检查，不改任何东西
  python scripts/prepare_titles.py --limit 10       # 只写前 10 条（覆盖 config）
  python scripts/prepare_titles.py                  # 按 config.json 运行
  python scripts/prepare_titles.py --json           # 机器可读（stdout 纯 JSON，诊断走 stderr）

幂等与防漂移：
  标题本身携带命名时的活跃日期，是判断「是否需要重新处理」的唯一依据。
  - 日期与当前活跃日一致、AR 状态一致 → 跳过（不读内容、不重新生成）
  - 日期一致但 AR 该补/该去 → 只重写前缀
  - 日期不一致（会话又有新对话）→ 只换日期前缀，类别与内容保持不变
  原则：内容一旦定稿即冻结，后续只动前缀，避免标题反复微调。

配置优先级：命令行参数 > config.json > 内置默认值。
注意：Windows 下用 `python` 而非 `python3`。
"""
import sqlite3, json, glob, os, re, sys, argparse, datetime

# Windows GBK 控制台保护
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
CONFIG_PATH = os.path.join(SKILL_ROOT, "config.json")

# 内置默认配置（config.json 缺字段时回落到这里）
DEFAULT_CONFIG = {
    "first_run": True,
    "ar_days": 21,
    "backup": True,
    "backup_keep": 10,
    "limit": 0,
    "keywords": {"工作": [], "个人": [], "学习": [], "研究": []},
}

# 类别关键词：只放领域/强特征词，不放"安装/测试/审查"这类泛动词。
WORK_KW = ["问询函", "尽调", "诉讼", "定增", "募集说明书", "并购", "重组", "控股权", "摘牌", "退市",
           "IPO", "资本运作", "投资者关系", "招股书", "财报", "年报", "估值", "路演", "董秘",
           "投融资", "标的", "备忘录", "内核", "申报", "底稿", "承销", "保荐", "发行人", "上市公司"]
RESEARCH_KW = ["skill", "Skill", "MCP", "连接器", "存储分析", "运行时", "命令行", "编辑器", "转录",
               "语音模型", "抓取", "记忆文件", "配置目录", "垃圾文件", "选型", "session", "会话",
               "重命名", "备份", "脚本", "插件", "工具链", "PaddleOCR", "prompt", "提示词",
               "技能", "调试", "部署", "自动化"]
PERSONAL_KW = ["保险", "面试", "求职", "简历", "生活", "工资", "健康", "家庭", "旅行", "网球",
               "健身", "娱乐", "体检", "房贷"]
STUDY_KW = ["学习", "笔记", "课程", "框架", "资料目录", "教程", "知识", "科普", "读书"]

FALLBACK_CATEGORY = "待定"
# 已命名标题的形状：(可选 AR｜) + 6 位日期 + ｜  + 其余（类别｜内容）
FORMATTED_RE = re.compile(r"^(AR｜)?(\d{6})｜(.+)$")


def parse_formatted(t):
    """解析已命名标题，返回 (是否 AR, 日期, 其余部分) 或 None。"""
    m = FORMATTED_RE.match(t or "")
    if not m:
        return None
    return bool(m.group(1)), m.group(2), m.group(3)


def load_config():
    """读 config.json，缺失或损坏时回落到内置默认值，绝不因配置崩掉。"""
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULT_CONFIG.items()}
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k in DEFAULT_CONFIG:
                    if k in data:
                        cfg[k] = data[k]
                kw = data.get("keywords")
                if isinstance(kw, dict):
                    for k in DEFAULT_CONFIG["keywords"]:
                        if isinstance(kw.get(k), list):
                            cfg["keywords"][k] = [str(x) for x in kw[k]]
        except Exception as e:
            print(f"[WARN] config.json 解析失败，改用内置默认值：{e}", file=sys.stderr)
    # 向后兼容：旧版独立 keywords.json（若存在则并入）
    legacy = os.path.join(SKILL_ROOT, "keywords.json")
    if os.path.exists(legacy):
        try:
            with open(legacy, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                for k, v in d.items():
                    if k in cfg["keywords"] and isinstance(v, list):
                        cfg["keywords"][k] = [str(x) for x in v] + cfg["keywords"][k]
        except Exception:
            pass
    return cfg


def unknown_config_keys():
    """config.json 里不属于内置 schema 的键（版本升级后已废弃或写错），供 doctor 提示。"""
    if not os.path.exists(CONFIG_PATH):
        return []
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return []
        return sorted(k for k in data if k not in DEFAULT_CONFIG)
    except Exception:
        return []


def write_default_config(reset=False):
    """生成 config.json；已存在时默认不覆盖，reset=True 则用内置默认值覆盖。"""
    if os.path.exists(CONFIG_PATH) and not reset:
        print(f"config.json 已存在：{CONFIG_PATH}（未覆盖）")
        print("如需恢复内置默认值，用 --reset-config（会覆盖当前个人配置）。")
        return
    if reset and os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                old = json.load(f)
        except Exception:
            old = {}
        for k in DEFAULT_CONFIG:
            if k in old and old[k] != DEFAULT_CONFIG[k]:
                print(f"覆盖：{k} = {json.dumps(old[k], ensure_ascii=False)} -> "
                      f"{json.dumps(DEFAULT_CONFIG[k], ensure_ascii=False)}")
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULT_CONFIG.items()}
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    print(f"已{'重置' if reset else '生成'}配置：{CONFIG_PATH}")
    print("可直接编辑该文件调整参数；首次运行前请先跑 --doctor 和 --limit 10。")


def ar_sql(days):
    if days <= 0:
        return "0"
    return (f"CASE WHEN julianday('now') - julianday(last_activity_at/1000, 'unixepoch') > {int(days)} "
            f"THEN 1 ELSE 0 END")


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


def skip_row(rid, ymd, over, title):
    return {"id": rid, "status": "skip_cloud", "ymd": ymd, "ar": bool(over),
            "category": None, "doubt": False, "old_title": title,
            "new_title": None, "head": "", "tail": ""}


def build(con, ar_days, pos_kw, limit=None):
    """产出三类条目：pending（需完整判断）/ refresh（仅重算前缀）/ skip_cloud。"""
    rows = fetch_rows(con, ar_days)
    out, stat = [], {"total_rows": len(rows), "skip_cloud": 0, "unchanged": 0,
                     "refresh": 0, "missing_jsonl": 0, "empty_head": 0, "empty_tail": 0}
    writes = 0
    for rid, title, custom, ymd, over, transport in rows:
        cur = custom or title or ""
        over = bool(over)
        parsed = parse_formatted(cur)
        if parsed:
            was_ar, was_ymd, rest = parsed
            if was_ymd == ymd and was_ar == over:
                # 命名后无新对话、AR 状态也未变：整体跳过，不读内容、不重新生成
                stat["unchanged"] += 1
                continue
            if transport == "cloud":
                stat["skip_cloud"] += 1
                out.append(skip_row(rid, ymd, over, cur))
                continue
            if limit and writes >= limit:
                continue
            writes += 1
            stat["refresh"] += 1
            # 只重写前缀：日期 / AR 可能变，类别与内容原样保留
            out.append({"id": rid, "status": "refresh", "ymd": ymd, "ar": over,
                        "category": rest.split("｜", 1)[0], "doubt": False,
                        "old_title": cur,
                        "new_title": ("AR｜" if over else "") + ymd + "｜" + rest,
                        "head": "", "tail": ""})
            continue
        if transport == "cloud":
            stat["skip_cloud"] += 1
            out.append(skip_row(rid, ymd, over, cur))
            continue
        if limit and writes >= limit:
            continue
        writes += 1
        head, tail, found = read_head_tail(rid)
        if not found:
            stat["missing_jsonl"] += 1
        if not head:
            stat["empty_head"] += 1
        if not tail:
            stat["empty_tail"] += 1
        body = re.sub(r"\s+", " ", cur).strip()
        cat, doubt = classify(head + " " + body, body, pos_kw)
        out.append({"id": rid, "status": "pending", "ymd": ymd, "ar": over,
                    "category": cat, "doubt": doubt, "old_title": cur,
                    "new_title": ("AR｜" if over else "") + ymd + "｜" + cat + "｜" + body,
                    "head": head, "tail": tail})
    stat["pending"] = sum(1 for r in out if r["status"] == "pending")
    stat["writes"] = writes
    return out, stat


def prune_backups(keep):
    """只保留最近 keep 份快照；keep<=0 表示不清理。"""
    if not keep or keep <= 0:
        return 0
    d = os.path.join(SKILL_ROOT, "backups")
    files = sorted(glob.glob(os.path.join(d, "backup-*.json")))
    removed = 0
    for f in files[:-keep]:
        try:
            os.remove(f)
            removed += 1
        except Exception:
            pass
    return removed


def write_backup(out, total_rows, ar_days, keep, out_dir=None):
    todo = [r for r in out if r["status"] in ("pending", "refresh")]
    if not todo:
        return None
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    d = out_dir or os.path.join(SKILL_ROOT, "backups")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"backup-{stamp}.json")
    payload = {
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "ar_days": ar_days,
        "total_scanned": total_rows,
        "pending_count": len(todo),
        "note": "改名会同时覆盖 title 与 custom_title，原值仅存于此文件。这不是自动回滚，需要时人工读回。",
        "items": [{"id": r["id"], "status": r["status"], "old_title": r["old_title"],
                   "planned_title": r["new_title"], "category": r["category"]} for r in todo],
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    if out_dir is None:
        prune_backups(keep)
    return path


def doctor(con, ar_days, pos_kw, cfg):
    rows = fetch_rows(con, ar_days)
    n = len(rows)
    print(f"数据库：{DB_PATH}")
    print(f"配置文件：{CONFIG_PATH if os.path.exists(CONFIG_PATH) else '（未创建，使用内置默认值）'}")
    if cfg.get("first_run"):
        print("[FIRST_RUN] 首次运行：参数确认后写入 config.json 并置 first_run=false。")
    stale = unknown_config_keys()
    if stale:
        print(f"[WARN] config.json 含当前版本不认识的键：{', '.join(stale)}（已忽略，可删）")
    print(f"生效参数：ar_days={ar_days} backup={cfg['backup']} "
          f"backup_keep={cfg['backup_keep']} limit={cfg['limit']}")
    print(f"sessions 关键字段：完整 [OK]")
    print(f"未删除未归档会话：{n} 条")
    if n == 0:
        print("结论：没有待处理会话，无需运行。")
        return

    unchanged = refresh = cloud = 0
    pending = []
    for rid, title, custom, ymd, over, transport in rows:
        cur = custom or title or ""
        parsed = parse_formatted(cur)
        over = bool(over)
        if parsed:
            was_ar, was_ymd, _ = parsed
            if was_ymd == ymd and was_ar == over:
                unchanged += 1
                continue
            if transport == "cloud":
                cloud += 1
                continue
            refresh += 1
            continue
        if transport == "cloud":
            cloud += 1
            continue
        pending.append((rid, cur))

    hit = empty_h = empty_t = 0
    cats = {}
    for rid, title in pending:
        head, tail, found = read_head_tail(rid)
        hit += found
        empty_h += (not head)
        empty_t += (not tail)
        cat, _ = classify(head + " " + title, title, pos_kw)
        cats[cat] = cats.get(cat, 0) + 1
    p = len(pending)
    over = sum(1 for r in rows if r[4])
    print(f"已完成、无新对话（跳过）：{unchanged} 条")
    print(f"需重算前缀（有新对话或 AR 变化）：{refresh} 条")
    print(f"待完整处理（新会话/未命名）：{p} 条")
    print(f"cloud 跳过：{cloud} 条")
    if p == 0 and refresh == 0:
        print()
        print("建议：没有需要改动的会话，无需运行。")
        return
    if p:
        print(f"jsonl 命中：{hit}/{p}（{hit/p*100:.0f}%）")
        print(f"首条消息为空：{empty_h} 条（{empty_h/p*100:.0f}%）")
        print(f"末段消息为空：{empty_t} 条（{empty_t/p*100:.0f}%）")
        print(f"分类分布：{dict(sorted(cats.items(), key=lambda x: -x[1]))}")
    print(f"AR 占比（>{ar_days} 天）：{over}/{n}（{over/n*100:.0f}%）")
    print()
    print("建议：")
    if p and hit / p < 0.8:
        print("  [WARN] jsonl 命中率偏低，分类可能退化成仅凭标题判断；"
              "可确认会话记录目录结构（WORKBUDDY_HOME/projects）。")
    if ar_days > 0 and over / n > 0.5:
        print(f"  [WARN] AR 占比 {over/n*100:.0f}%，前缀区分度下降；如确属长期历史库，可调高 ar_days。")
    if p and cats.get(FALLBACK_CATEGORY, 0) / p > 0.3:
        print(f"  [WARN] '{FALLBACK_CATEGORY}' 类占比偏高，建议在 config.json 的 keywords 补充项目名/公司名。")
    print("  首次使用建议 --limit 10 先看效果，确认后再全量。")


def main():
    ap = argparse.ArgumentParser(description="conversation-tidy 批量预生成会话标题候选")
    ap.add_argument("--init-config", action="store_true", help="生成 config.json 模板后退出（已存在不覆盖）")
    ap.add_argument("--reset-config", action="store_true", help="用内置默认值覆盖 config.json（列出被覆盖的项）")
    ap.add_argument("--json", action="store_true", help="输出 JSON（stdout 纯 JSON，诊断进 stderr）")
    ap.add_argument("--doctor", action="store_true", help="只做健康检查，不产出改名清单")
    ap.add_argument("--limit", type=int, default=None, help="最多写入 N 条（覆盖 config；含新建与重算前缀）")
    ap.add_argument("--ar-days", type=int, default=None, help="超期天数阈值（覆盖 config；0=不标记）")
    ap.add_argument("--backup", dest="backup", action="store_true", default=None, help="强制开启快照")
    ap.add_argument("--no-backup", dest="backup", action="store_false", help="强制关闭快照")
    ap.add_argument("--backup-dir", default=None, help="快照输出目录（默认 Skill 根目录 backups/）")
    args = ap.parse_args()

    if args.init_config or args.reset_config:
        write_default_config(reset=args.reset_config)
        return

    cfg = load_config()
    # 优先级：命令行 > config > 默认
    ar_days = args.ar_days if args.ar_days is not None else int(cfg["ar_days"])
    backup = args.backup if args.backup is not None else bool(cfg["backup"])
    keep = int(cfg["backup_keep"])
    limit = args.limit if args.limit is not None else int(cfg["limit"])

    # 首次运行引导标记：不阻塞、不提问，由 Agent 读 SKILL.md 后与用户确认
    if cfg.get("first_run"):
        print("[FIRST_RUN] 检测到首次运行。当前使用默认值："
              f"ar_days={ar_days}, backup={backup}, backup_keep={keep}, limit={limit}。", file=sys.stderr)
        print("[FIRST_RUN] 建议先 --doctor 体检、--limit 10 试跑；"
              "参数确认后可写入 config.json 并把 first_run 改为 false。", file=sys.stderr)

    if not args.json:
        print(f"[配置] ar_days={ar_days} backup={backup} backup_keep={keep} "
              f"limit={limit or '不限'} source="
              f"{'config.json' if os.path.exists(CONFIG_PATH) else '默认'}", file=sys.stderr)

    con = connect()
    if args.doctor:
        doctor(con, ar_days, cfg["keywords"], cfg)
        return

    out, stat = build(con, ar_days, cfg["keywords"], limit)

    if backup:
        path = write_backup(out, stat["total_rows"], ar_days, keep, args.backup_dir)
        if path:
            print(f"已生成旧标题快照：{path}", file=sys.stderr)

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        for r in out:
            if r["status"] == "skip_cloud":
                print(f"SKIP[cloud] {r['old_title']}")
            elif r["status"] == "refresh":
                print(f"REFRESH    {r['old_title']}\n       ->  {r['new_title']}")
            else:
                flag = "?" if r["doubt"] else " "
                print(f"{flag} {r['new_title']}")
    print(f"--- 共 {stat['total_rows']} 条；新命名 {stat['pending']}；"
          f"重算前缀 {stat['refresh']}；cloud 跳过 {stat['skip_cloud']}；"
          f"无新对话跳过 {stat['unchanged']}；"
          f"争议 {sum(1 for r in out if r['status'] == 'pending' and r['doubt'])}；"
          f"jsonl 未命中 {stat['missing_jsonl']} ---", file=sys.stderr)


if __name__ == "__main__":
    main()
