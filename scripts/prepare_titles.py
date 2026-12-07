#!/usr/bin/env python3
"""
conversation-tidy 候选生成与写入校验。

职责边界（v2，对应整改计划阶段 0–2）：
  机械层：查库、算日期、判 AR、格式校验、证据状态、长度校验、HOLD/error 判定
  建议层：给出「建议类别 + 命中词 + 弱词提示」，仅供参考，不是自动放行
  校验层：接收 Agent 决策，校验通过才输出可写清单

本脚本从不写数据库，也从不调用改名接口。类别与正文由 Agent 判定。

用法：
  python scripts/prepare_titles.py --doctor              # 只读体检
  python scripts/prepare_titles.py --json                # 候选（stdout 纯 JSON）
  python scripts/prepare_titles.py --limit 10            # 最多产出 10 条可写项
  python scripts/prepare_titles.py --validate d.json     # 校验 Agent 决策 → 可写清单
  python scripts/prepare_titles.py --init-config | --reset-config
配置优先级：命令行 > config.json > 内置默认。Windows 用 `python`。
"""
import sqlite3, json, glob, os, re, sys, argparse, datetime, pathlib
from collections import deque

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

WB_HOME = os.environ.get("WORKBUDDY_HOME") or os.path.join(os.path.expanduser("~"), ".workbuddy")
DB_PATH = os.path.join(WB_HOME, "workbuddy.db")
PROJECTS = os.path.join(WB_HOME, "projects")
SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(SKILL_ROOT, "config.json")

DEFAULT_CONFIG = {
    "first_run": True, "ar_days": 21, "backup": True, "backup_keep": 10, "limit": 0,
    "keywords": {"工作": [], "个人": [], "学习": [], "研究": []},
}

CATEGORIES = ["工作", "研究", "个人", "学习", "待定"]
KNOWN_STATUS = {"active", "archived", "completed", "error", "pending", "terminated", "working"}
KNOWN_TRANSPORT = {"cloud", "local"}
MAX_TITLE = 200
DATE_MIN_MS = 1420070400000            # 2015-01-01
TZ_CN = datetime.timezone(datetime.timedelta(hours=8))

# 仅用于「建议」，不参与任何自动判定
SUGGEST = {
    "工作": ["问询函", "尽调", "诉讼", "定增", "募集说明书", "并购", "重组", "控股权", "摘牌", "退市",
             "招股书", "底稿", "保荐", "承销", "发行人", "路演", "申报", "备忘录", "董秘",
             "市值管理", "收购", "访谈"],
    "研究": ["插件", "调试", "脚本", "MCP", "连接器", "转录", "部署", "自动化", "重命名", "选型",
             "抓取", "技能", "安装", "验证", "修复", "配置", "重构", "记忆文件", "问卷", "PPT",
             "行情", "工具", "调研"],
    "学习": ["课程作业", "通识课", "教程", "学习计划", "方法论"],
    "个人": ["求职", "简历", "健身", "体检", "保险", "房贷", "旅行", "网球"],
}
WEAK = ["内核", "标的", "估值", "上市公司", "面试", "课程", "读书", "笔记", "财报", "年报",
        "投融资", "资本运作", "投资者关系", "知识", "科普", "框架"]

# 动作合同：每种状态是否产生拟写入项 / 是否读内容 / 是否允许自动写入
CONTRACT = {
    "pending":    {"writable": False, "reads": True,  "auto": False},
    "refresh":    {"writable": True,  "reads": False, "auto": True},
    "unchanged":  {"writable": False, "reads": False, "auto": False},
    "skip_cloud": {"writable": False, "reads": False, "auto": False},
    "HOLD":       {"writable": False, "reads": False, "auto": False},
    "error":      {"writable": False, "reads": False, "auto": False},
}

FORMATTED_SHAPE = re.compile(r"^(AR｜)?(\d{6})｜")
STRICT = re.compile(r"^(AR｜)?(\d{6})｜([^｜]+)｜(.+)$")


# ---------- 配置 ----------

def load_config():
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULT_CONFIG.items()}
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8-sig") as f:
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
    legacy = os.path.join(SKILL_ROOT, "keywords.json")
    if os.path.exists(legacy):
        try:
            with open(legacy, encoding="utf-8-sig") as f:
                d = json.load(f)
            if isinstance(d, dict):
                for k, v in d.items():
                    if k in cfg["keywords"] and isinstance(v, list):
                        cfg["keywords"][k] = [str(x) for x in v] + cfg["keywords"][k]
        except Exception:
            pass
    return cfg


def write_default_config(reset=False):
    if os.path.exists(CONFIG_PATH) and not reset:
        print(f"config.json 已存在：{CONFIG_PATH}（未覆盖）")
        print("如需恢复内置默认值，用 --reset-config（会覆盖当前个人配置）。")
        return
    if reset and os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8-sig") as f:
                old = json.load(f)
            for k in DEFAULT_CONFIG:
                if isinstance(old, dict) and k in old and old[k] != DEFAULT_CONFIG[k]:
                    print(f"覆盖：{k}（原值已被替换为默认值）")
        except Exception:
            pass
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULT_CONFIG.items()}
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    print(f"已{'重置' if reset else '生成'}配置：{CONFIG_PATH}")


# ---------- 连接与读取 ----------

def db_uri(immutable=False):
    """用 Path.as_uri() 做百分号编码，避免 `#` 被当成片段、`?` 被当成参数起点。"""
    uri = pathlib.Path(os.path.abspath(DB_PATH)).as_uri() + "?mode=ro"
    return uri + ("&immutable=1" if immutable else "")


def connect():
    if not os.path.exists(DB_PATH):
        sys.exit(f"未找到 WorkBuddy 数据库：{DB_PATH}\n"
                 f"请确认 WorkBuddy 已安装并至少运行过一次；"
                 f"如数据目录不在默认位置，设置环境变量 WORKBUDDY_HOME 指向实际目录。")
    try:
        con = sqlite3.connect(db_uri(), uri=True)
        con.execute("PRAGMA schema_version").fetchone()
    except sqlite3.Error as e:
        # WAL 辅助文件不可用时退到 immutable 只读（不会创建 -wal/-shm）
        try:
            con = sqlite3.connect(db_uri(immutable=True), uri=True)
            print(f"[WARN] 以 immutable 模式打开（{e}）", file=sys.stderr)
        except sqlite3.Error as e2:
            sys.exit(f"无法打开数据库：{e2}\n路径：{DB_PATH}")
    try:
        opened = [r[2] for r in con.execute("PRAGMA database_list").fetchall() if r[1] == "main"][0]
    except Exception:
        opened = ""
    if opened and os.path.realpath(opened) != os.path.realpath(DB_PATH):
        sys.exit(f"打开的数据库与预期不一致：\n  预期 {DB_PATH}\n  实际 {opened}\n"
                 f"请检查 WORKBUDDY_HOME 是否含 `#`、`?` 等特殊字符。")
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(sessions)").fetchall()}
    except sqlite3.Error as e:
        sys.exit(f"读取 sessions 表失败：{e}\n可能不是有效的 WorkBuddy 数据库，或版本不兼容。")
    need = {"id", "title", "custom_title", "status", "deleted_at", "last_activity_at", "transport"}
    missing = need - cols
    if missing:
        sys.exit(f"数据库表结构不匹配，缺少字段：{', '.join(sorted(missing))}\n"
                 f"当前 WorkBuddy 版本可能与 Skill 不兼容，请勿强行写入。")
    return con


def fetch_rows(con):
    """不做 SQL 过滤：状态、删除标记、传输方式一律取回后在 Python 侧校验分流。"""
    return con.execute(
        "SELECT id, title, custom_title, status, transport, deleted_at, last_activity_at "
        "FROM sessions").fetchall()


# ---------- 机械层 ----------

def ymd_of(ms):
    return datetime.datetime.fromtimestamp(ms / 1000.0, TZ_CN).strftime("%y%m%d")


def age_days(ms, now_ms):
    return (now_ms - ms) / 86400000.0


def clean(s):
    """清掉普通空白与零宽字符（U+200B/U+FEFF）——str.strip() 不处理后者。"""
    return (s or "").replace("\u200b", "").replace("\ufeff", "").strip()


def parse_strict(title):
    """严格解析：三段齐全、类别合法、正文非空。返回 (ar, ymd, category, body) 或 None。"""
    m = STRICT.match(clean(title))
    if not m:
        return None
    cat, body = m.group(3).strip(), m.group(4).strip()
    if cat not in CATEGORIES or not body:
        return None
    return bool(m.group(1)), m.group(2), cat, body


def looks_formatted(title):
    return bool(FORMATTED_SHAPE.match(clean(title)))


def suggest(body, text, extra):
    """返回 (建议类别, 命中词, 弱词)。只作提示，不作定类。"""
    hay = ((body or "") + " " + (text or "")).lower()
    for cat in ("工作", "研究", "学习", "个人"):
        words = [w for w in list(extra.get(cat, [])) + SUGGEST[cat] if w]
        hit = [w for w in words if w.lower() in hay]
        if hit:
            return cat, hit[:4], [w for w in WEAK if w in hay]
    return None, [], [w for w in WEAK if w in hay]


def find_jsonl(sid, all_ids):
    """四条确定条件：精确名 → 前缀匹配且剔除他人完整 ID → 唯一才用 → 否则歧义。"""
    hits = glob.glob(os.path.join(PROJECTS, "**", sid + ".jsonl"), recursive=True)
    if len(hits) == 1:
        return hits[0], False
    if len(hits) > 1:
        return None, True
    if len(sid) <= 8:
        return None, False
    prefix = sid[:8]
    others = {i for i in all_ids if i != sid and i[:8] == prefix}
    keep = []
    for f in glob.glob(os.path.join(PROJECTS, "**", prefix + "*.jsonl"), recursive=True):
        stem = os.path.basename(f)[:-len(".jsonl")]
        if stem in others:          # 文件名本身是另一个完整 ID → 不是本会话的证据
            continue
        keep.append(f)
    if len(keep) == 1:
        return keep[0], False
    return None, bool(keep) or bool(others)


def read_evidence(sid, all_ids):
    """返回 (head, tail, found, parsed, usable, ambiguous)。head 取首条用户消息。"""
    path, ambiguous = find_jsonl(sid, all_ids)
    if ambiguous:
        return "", "", False, False, False, True
    if not path:
        return "", "", False, False, False, False
    head, tailq, parsed = "", deque(maxlen=3), False
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if not isinstance(d, dict) or d.get("type") != "message":
                    continue
                role = d.get("role")
                if role not in ("user", "assistant"):
                    continue
                parsed = True
                c = d.get("content", [])
                if isinstance(c, str):
                    t = c
                elif isinstance(c, list):
                    t = " ".join(str(x.get("text", "")) for x in c
                                 if isinstance(x, dict) and isinstance(x.get("text"), str))
                else:
                    t = ""
                m = re.search(r"<user_query>(.*?)</user_query>", t, re.S)
                if m:
                    t = m.group(1)
                t = re.sub(r"<system-reminder.*?</system-reminder>", "", t, flags=re.S).strip()
                t = re.sub(r"^<[^>]+>", "", t).strip()
                if not t:
                    continue
                if not head and role == "user":
                    head = t[:120].replace("\n", " ")
                tailq.append(t[:150].replace("\n", " "))
    except Exception:
        return "", "", True, False, False, False
    return head, " / ".join(tailq)[:400], True, parsed, bool(head or tailq), False


def row(sid, status, ymd=None, ar=False, old="", new=None, cat=None, reason=None,
        weak=None, doubt=False, head="", tail="", evidence="", note=""):
    return {"id": sid, "status": status, "ymd": ymd, "ar": ar, "old_title": old,
            "new_title": new, "suggested_category": cat, "suggest_reason": reason or [],
            "weak_hints": weak or [], "doubt": doubt, "head": head, "tail": tail,
            "evidence": evidence, "note": note}


def plan_row(r, now_ms, ar_days, extra, all_ids):
    sid, title, custom, status, transport, deleted, ms = r
    cur = (custom or title or "")

    if deleted not in (None, -1):
        return row(sid, "skip_deleted", old=cur, note="已删除")
    if status == "archived":
        return row(sid, "skip_archived", old=cur, note="原生归档")
    if status not in KNOWN_STATUS:
        return row(sid, "error", old=cur, note=f"未知 status：{status!r}")
    if transport not in KNOWN_TRANSPORT:
        return row(sid, "error", old=cur, note=f"未知 transport：{transport!r}")
    if not isinstance(ms, int) or ms < DATE_MIN_MS or ms > now_ms + 86400000:
        return row(sid, "error", old=cur, note=f"last_activity_at 不可用：{ms!r}")
    if transport == "cloud":
        return row(sid, "skip_cloud", ymd_of(ms), old=cur, note="cloud 会话")

    ymd = ymd_of(ms)
    ar = bool(ar_days > 0 and age_days(ms, now_ms) > ar_days)
    parsed = parse_strict(cur)

    if parsed:
        was_ar, was_ymd, cat, body = parsed
        if was_ymd == ymd and was_ar == ar:
            return row(sid, "unchanged", ymd, ar, cur, note="活跃日与 AR 状态一致")
        new = ("AR｜" if ar else "") + ymd + "｜" + cat + "｜" + body
        if len(new) > MAX_TITLE:
            return row(sid, "error", ymd, ar, cur, note=f"补前缀后超长：{len(new)} > {MAX_TITLE}")
        return row(sid, "refresh", ymd, ar, cur, new=new, cat=cat, note="仅重算前缀")

    if looks_formatted(cur):
        return row(sid, "HOLD", ymd, ar, cur, note="形似已命名但结构不合规，需人工确认")

    head, tail, found, parsed_ok, usable, ambiguous = read_evidence(sid, all_ids)
    if ambiguous:
        return row(sid, "HOLD", ymd, ar, cur, note="jsonl 归属不明（多个候选或属他人）")
    ev = "usable" if usable else "parsed" if parsed_ok else "found" if found else "missing"
    s_cat, reason, weak = suggest(cur, head, extra)
    return row(sid, "pending", ymd, ar, cur, cat=s_cat, reason=reason, weak=weak,
               doubt=(s_cat is None or bool(weak)), head=head, tail=tail, evidence=ev,
               note="" if usable else "证据不可用，Agent 需谨慎或暂缓")


def build(con, ar_days, extra, limit=None):
    now_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
    rows = fetch_rows(con)
    all_ids = [r[0] for r in rows]
    out, stat = [], {"total": len(rows), "unchanged": 0, "refresh": 0, "pending": 0,
                     "HOLD": 0, "error": 0, "skip_cloud": 0, "skip_archived": 0,
                     "skip_deleted": 0, "ambiguous": 0, "selected": 0, "ar": 0}
    budget = 0
    for r in rows:
        item = plan_row(r, now_ms, ar_days, extra, all_ids)
        stat[item["status"]] = stat.get(item["status"], 0) + 1
        if item["ar"]:
            stat["ar"] += 1
        if "归属不明" in (item["note"] or ""):
            stat["ambiguous"] += 1
        if item["status"] in ("unchanged", "skip_deleted", "skip_archived"):
            continue
        if limit and item["status"] in ("pending", "refresh") and budget >= limit:
            continue
        if item["status"] in ("pending", "refresh"):
            budget += 1
            stat["selected"] += 1
        out.append(item)
    return out, stat


# ---------- 校验层 ----------

def validate_decisions(con, decisions, ar_days, extra):
    out, _ = build(con, ar_days, extra)
    by_id = {x["id"]: x for x in out if x["status"] in ("pending", "refresh")}
    writable, rejected, seen = [], [], set()
    for d in decisions if isinstance(decisions, list) else []:
        sid = d.get("id") if isinstance(d, dict) else None
        if not isinstance(sid, str) or not sid:
            rejected.append({"id": sid, "reason": "缺少 id"})
            continue
        if sid in seen:
            rejected.append({"id": sid, "reason": "同批次内重复 id"})
            continue
        seen.add(sid)
        item = by_id.get(sid)
        if not item:
            rejected.append({"id": sid, "reason": "不属于本批次可写项"})
            continue
        title = (d.get("title") or "").strip()
        cat = d.get("category")
        if cat not in CATEGORIES:
            rejected.append({"id": sid, "reason": f"类别非法：{cat!r}"})
            continue
        p = parse_strict(title)
        if not p:
            rejected.append({"id": sid, "reason": "标题结构不合规（AR?｜日期｜类别｜正文）"})
            continue
        was_ar, ymd, pcat, body = p
        if pcat != cat:
            rejected.append({"id": sid, "reason": "标题类别与 category 字段不一致"})
            continue
        if ymd != item["ymd"] or was_ar != item["ar"]:
            rejected.append({"id": sid, "reason": "日期或 AR 与数据库不符（应为 "
                                                   f"{item['ymd']}{'/AR' if item['ar'] else ''}）"})
            continue
        if len(title) > MAX_TITLE:
            rejected.append({"id": sid, "reason": f"标题超长：{len(title)} > {MAX_TITLE}"})
            continue
        if item["status"] == "refresh":
            _, _, cat_p, body_p = parse_strict(item["old_title"])
            if (cat_p, body_p) != (pcat, body):
                rejected.append({"id": sid, "reason": "已定稿项只能改前缀，类别与正文须原样"})
                continue
        writable.append({"id": sid, "title": title, "status": item["status"]})
    return {"writable": writable, "rejected": rejected,
            "selected": len(by_id), "writable_count": len(writable)}


# ---------- 快照 ----------

def prune_backups(keep):
    if not keep or keep <= 0:
        return
    files = sorted(glob.glob(os.path.join(SKILL_ROOT, "backups", "backup-*.json")))
    for f in files[:-keep]:
        try:
            os.remove(f)
        except Exception:
            pass


def write_backup(out, stat, ar_days, keep, out_dir=None):
    todo = [r for r in out if r["status"] in ("pending", "refresh")]
    if not todo:
        return None
    d = out_dir or os.path.join(SKILL_ROOT, "backups")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception as e:
        raise RuntimeError(f"快照目录不可写：{d}（{e}）")
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    for i in range(100):
        path = os.path.join(d, f"backup-{stamp}-{i:02d}.json")
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            break
        except FileExistsError:
            continue
    else:
        raise RuntimeError("快照文件连续重名，未写入")
    payload = {"created_at": datetime.datetime.now().isoformat(timespec="seconds"),
               "ar_days": ar_days, "total_scanned": stat["total"], "count": len(todo),
               "kind": "原值快照（写入前留痕，不提供自动回滚）",
               "items": [{"id": r["id"], "status": r["status"], "title": r["old_title"]}
                         for r in todo]}
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    if out_dir is None:
        prune_backups(keep)
    return path


# ---------- 体检 ----------

def doctor(con, ar_days, extra, cfg):
    out, st = build(con, ar_days, extra)
    print(f"数据库：{DB_PATH}")
    print(f"配置文件：{CONFIG_PATH if os.path.exists(CONFIG_PATH) else '（未创建，使用默认值）'}")
    if cfg.get("first_run"):
        print("[FIRST_RUN] 首次运行：参数确认后写入 config.json 并置 first_run=false。")
    print(f"生效参数：ar_days={ar_days} backup={cfg['backup']} backup_keep={cfg['backup_keep']}")
    print(f"扫描 {st['total']} 条：不变 {st['unchanged']}｜待命名 {st['pending']}｜"
          f"重算前缀 {st['refresh']}｜HOLD {st['HOLD']}｜异常 {st['error']}｜"
          f"cloud {st['skip_cloud']}｜已归档 {st['skip_archived']}｜已删除 {st['skip_deleted']}")
    if st["pending"]:
        n = sum(1 for x in out if x["status"] == "pending" and x["evidence"] == "usable")
        print(f"待命名中证据可用：{n}/{st['pending']}")
    total_live = st["total"] - st["skip_deleted"] - st["skip_archived"]
    if total_live:
        print(f"AR 标记：{st['ar']}/{total_live}（阈值 {ar_days} 天；占比过高可调 --ar-days）")
    for k, msg in (("ambiguous", "条 jsonl 归属不明，已置 HOLD"),
                   ("error", "条字段异常，已置 error（不进入写入）"),
                   ("HOLD", "条形似已命名但不合规，已置 HOLD（不自动改写）")):
        if st[k]:
            print(f"[WARN] {st[k]} {msg}")
    if not st["pending"] and not st["refresh"]:
        print("建议：没有需要改动的会话。")


def main():
    ap = argparse.ArgumentParser(description="conversation-tidy 候选生成与写入校验")
    ap.add_argument("--init-config", action="store_true")
    ap.add_argument("--reset-config", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--doctor", action="store_true")
    ap.add_argument("--validate", metavar="DECISIONS_JSON", default=None)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--ar-days", type=int, default=None)
    ap.add_argument("--backup", dest="backup", action="store_true", default=None)
    ap.add_argument("--no-backup", dest="backup", action="store_false")
    ap.add_argument("--backup-dir", default=None)
    args = ap.parse_args()

    if args.init_config or args.reset_config:
        write_default_config(reset=args.reset_config)
        return

    cfg = load_config()
    ar_days = args.ar_days if args.ar_days is not None else int(cfg["ar_days"])
    backup = args.backup if args.backup is not None else bool(cfg["backup"])
    limit = args.limit if args.limit is not None else int(cfg["limit"])

    con = connect()
    if args.doctor:
        doctor(con, ar_days, cfg["keywords"], cfg)
        return

    if args.validate:
        with open(args.validate, encoding="utf-8-sig") as f:
            payload = json.load(f)
        decisions = payload if isinstance(payload, list) else payload.get("decisions", [])
        res = validate_decisions(con, decisions, ar_days, cfg["keywords"])
        print(json.dumps(res, ensure_ascii=False, indent=1))
        if res["rejected"]:
            print(f"[WARN] {len(res['rejected'])} 条被拒绝", file=sys.stderr)
        return

    out, st = build(con, ar_days, cfg["keywords"], limit)
    if backup:
        try:
            p = write_backup(out, st, ar_days, int(cfg["backup_keep"]), args.backup_dir)
            if p:
                print(f"已生成原值快照：{p}", file=sys.stderr)
        except RuntimeError as e:
            sys.exit(f"[ERROR] {e}")

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        for r in out:
            if r["status"] == "pending":
                print(f"? {r['ymd']}｜{r['suggested_category'] or '待定'}｜{r['old_title']}"
                      f"  [{r['evidence']}]")
            elif r["status"] == "refresh":
                print(f"REFRESH {r['old_title']} -> {r['new_title']}")
            else:
                print(f"{r['status'].upper()} {r['note']}｜{r['old_title'][:40]}")
    print(f"--- 扫描 {st['total']}；待命名 {st['pending']}；重算前缀 {st['refresh']}；"
          f"不变 {st['unchanged']}；HOLD {st['HOLD']}；异常 {st['error']}；"
          f"cloud {st['skip_cloud']} ---", file=sys.stderr)


if __name__ == "__main__":
    main()
