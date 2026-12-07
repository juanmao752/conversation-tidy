#!/usr/bin/env python3
"""
conversation-tidy 候选生成与写入校验。

职责边界（v2.1，对应整改计划阶段 0–2 与阶段 0–2 复核裁定 S0–S9）：
  机械层：查库、算日期、判 AR、格式校验、证据状态、长度校验、HOLD/error 判定
  建议层：给出「建议类别 + 命中词 + 弱词提示」，仅供参考，不是自动放行
  校验层：接收 Agent 决策 + 预览批次，两者对齐才输出可写清单

本脚本从不写数据库，也从不调用改名接口。类别与正文由 Agent 判定。

用法：
  python scripts/prepare_titles.py --doctor                     # 只读体检
  python scripts/prepare_titles.py --json > preview.json         # 候选（stdout 纯 JSON）
  python scripts/prepare_titles.py --validate d.json --batch preview.json
  python scripts/prepare_titles.py --init-config | --reset-config
配置优先级：命令行 > config.json > 内置默认。Windows 用 `python`。
"""
import sqlite3, json, glob, os, re, sys, argparse, datetime, pathlib
from collections import deque, Counter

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
YM_MIN_YEAR = 2015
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
# 这是全部断言的来源——tests/run.py 直接读它做交叉校验，不要只当注释。
CONTRACT = {
    "pending":    {"writable": False, "reads": True,  "auto": False},
    "refresh":    {"writable": True,  "reads": False, "auto": True},
    "unchanged":  {"writable": False, "reads": False, "auto": False},
    "skip_cloud": {"writable": False, "reads": False, "auto": False},
    "HOLD":       {"writable": False, "reads": False, "auto": False},
    "error":      {"writable": False, "reads": False, "auto": False},
}
# 校验层接受的状态（pending 需 Agent 定类，refresh 仅重算前缀）
VALIDATABLE = {"pending", "refresh"}

FORMATTED_SHAPE = re.compile(r"^(AR｜)?(\d{6})｜")
STRICT = re.compile(r"^(AR｜)?(\d{6})｜([^｜]+)｜(.+)$")
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

NULL_ID = "<空ID>"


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


def connect(immutable=False):
    """只读连接。

    immutable 读不到 WAL 里的最新提交，因此**不再自动降级**（S5）：
    活库普通只读失败就退出；immutable 只保留为显式开关。
    """
    if not os.path.exists(DB_PATH):
        sys.exit(f"未找到 WorkBuddy 数据库：{DB_PATH}\n"
                 f"请确认 WorkBuddy 已安装并至少运行过一次；"
                 f"如数据目录不在默认位置，设置环境变量 WORKBUDDY_HOME 指向实际目录。")
    if immutable:
        print("[WARN] 以 immutable 快照模式打开：可能读到 -wal 中最新提交之前的旧状态，"
              "仅限已确认稳定的快照，不得用于写入判定。", file=sys.stderr)
        try:
            con = sqlite3.connect(db_uri(immutable=True), uri=True)
            con.execute("PRAGMA schema_version").fetchone()
        except sqlite3.Error as e:
            sys.exit(f"无法以 immutable 模式打开数据库：{e}\n路径：{DB_PATH}")
    else:
        try:
            con = sqlite3.connect(db_uri(), uri=True)
            con.execute("PRAGMA schema_version").fetchone()
        except sqlite3.Error as e:
            sys.exit(f"无法以只读方式读取数据库：{e}\n路径：{DB_PATH}\n"
                     f"常见原因：WorkBuddy 正在写入、-wal/-shm 不可读、或目录权限不足。\n"
                     f"请关闭 WorkBuddy 后重试。不要用 --immutable-snapshot 绕过——"
                     f"该模式会读到旧状态，可能把用户手改过的标题改回原值。")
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
    """非结构性文本（建议用的 haystack）的清洗。**不要用于解析标题正文**。"""
    return (s or "").replace("\u200b", "").replace("\ufeff", "").strip()


def lstrip_mark(title):
    """只剥左端的空白与零宽字符；右端与正文内部一个字节都不动（S6）。"""
    return (title or "").lstrip(" \t\r\n\u200b\ufeff")


def valid_ymd(s):
    """六位必须是真实日历日期，且不早于 2015 年（S6）。"""
    try:
        d = datetime.datetime.strptime(s, "%y%m%d")
    except ValueError:
        return False
    return d.year >= YM_MIN_YEAR


def parse_strict(title):
    """严格解析：三段齐全、类别合法、正文非空、日期合法。

    返回 (ar, ymd, category, body)，其中 category 与 body 取自原文，逐字保留。
    """
    m = STRICT.match(lstrip_mark(title))
    if not m:
        return None
    cat, body = m.group(3), m.group(4)
    if cat not in CATEGORIES or not body.strip():
        return None
    if not valid_ymd(m.group(2)):
        return None
    return bool(m.group(1)), m.group(2), cat, body


def looks_formatted(title):
    return bool(FORMATTED_SHAPE.match(lstrip_mark(title)))


def suggest(body, text, extra):
    """返回 (建议类别, 命中词, 弱词)。只作提示，不作定类。"""
    hay = (clean(body) + " " + clean(text)).lower()
    for cat in ("工作", "研究", "学习", "个人"):
        words = [w for w in list(extra.get(cat, [])) + SUGGEST[cat] if w]
        hit = [w for w in words if w.lower() in hay]
        if hit:
            return cat, hit[:4], [w for w in WEAK if w in hay]
    return None, [], [w for w in WEAK if w in hay]


def find_jsonl(sid, all_ids):
    """归属判定（S4）：以文件名自己声明的 ID 为准，不靠"唯一性"推断。

    1. 精确名命中：唯一 → 采用；多份 → 歧义
    2. 前缀候选：文件名里若含完整 UUID，必须等于 sid，否则丢弃（声明了别人的 ID 一律不采用）
    3. 纯短名：只有「短名恰等于前缀」且「该前缀在库内唯一归属本会话」才采用
    4. 其余 → 歧义
    """
    hits = glob.glob(os.path.join(PROJECTS, "**", sid + ".jsonl"), recursive=True)
    if len(hits) == 1:
        return hits[0], False
    if len(hits) > 1:
        return None, True
    if len(sid) <= 8:
        return None, False

    prefix = sid[:8]
    declared, short, dropped = [], [], 0
    for f in glob.glob(os.path.join(PROJECTS, "**", prefix + "*.jsonl"), recursive=True):
        stem = os.path.basename(f)[:-len(".jsonl")]
        ids = UUID_RE.findall(stem)
        if ids:
            if any(i.lower() == sid.lower() for i in ids):
                declared.append(f)
            else:
                dropped += 1              # 声明了别人的 ID → 与本会话无关，但要记下来
            continue
        short.append((f, stem))

    if declared:
        return (declared[0], False) if len(declared) == 1 else (None, True)
    if len(short) == 1 and short[0][1] == prefix:
        same = [i for i in all_ids if isinstance(i, str) and i[:8].lower() == prefix.lower()]
        if len(same) == 1 and same[0].lower() == sid.lower():
            return short[0][0], False
    return None, bool(short) or bool(dropped)


def read_evidence(sid, all_ids):
    """返回 (head, tail, found, parsed, usable, ambiguous)。

    usable 只在**用户消息**上成立（S3）：助手开场不构成"这件事为谁做"的证据。
    """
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
    return head, " / ".join(tailq)[:400], True, parsed, bool(head), False


def row(sid, status, ymd=None, ar=False, old="", new=None, cat=None, reason=None,
        weak=None, doubt=False, head="", tail="", evidence="", note=""):
    return {"id": sid, "status": status, "ymd": ymd, "ar": ar, "old_title": old,
            "new_title": new, "suggested_category": cat, "suggest_reason": reason or [],
            "weak_hints": weak or [], "doubt": doubt, "head": head, "tail": tail,
            "evidence": evidence, "note": note}


def plan_row(r, now_ms, ar_days, extra, all_ids):
    sid, title, custom, status, transport, deleted, ms = r
    cur = (custom or title or "")

    # S7：字段类型前置校验，异常只隔离该条，不影响整批
    if not isinstance(sid, str) or not sid:
        return row(NULL_ID, "error", note=f"id 不是非空字符串：{sid!r}")
    if deleted is not None and deleted != -1:
        if not isinstance(deleted, int):
            return row(sid, "error", old=cur, note=f"deleted_at 类型异常：{deleted!r}")
        if deleted <= 0:
            return row(sid, "error", old=cur, note=f"deleted_at 取值异常：{deleted!r}")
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
        why = "日期非法" if STRICT.match(lstrip_mark(cur)) else "缺段或类别非法"
        return row(sid, "HOLD", ymd, ar, cur, note=f"形似已命名但{why}，需人工确认")

    head, tail, found, parsed_ok, usable, ambiguous = read_evidence(sid, all_ids)
    if ambiguous:
        return row(sid, "HOLD", ymd, ar, cur, note="jsonl 归属不明（多个候选或属他人）")
    ev = "usable" if usable else "parsed" if parsed_ok else "found" if found else "missing"
    s_cat, reason, weak = suggest(cur, head, extra)
    return row(sid, "pending", ymd, ar, cur, cat=s_cat, reason=reason, weak=weak,
               doubt=(s_cat is None or bool(weak)), head=head, tail=tail, evidence=ev,
               note="" if usable else "证据不可用，不得据此命名（校验层会拒绝）")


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
        if limit and item["status"] in VALIDATABLE and budget >= limit:
            continue
        if item["status"] in VALIDATABLE:
            budget += 1
            stat["selected"] += 1
        out.append(item)
    return out, stat


# ---------- 输入装载（S8） ----------

def load_json_file(path, what):
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except FileNotFoundError:
        sys.exit(f"{what}不存在：{path}")
    except json.JSONDecodeError as e:
        sys.exit(f"{what}不是合法 JSON：{e}")
    except OSError as e:
        sys.exit(f"{what}无法读取：{e}")


def load_decisions(path):
    payload = load_json_file(path, "决策文件")
    if isinstance(payload, dict):
        if "decisions" not in payload:
            sys.exit('决策文件缺少 decisions 字段：顶层应为 {"decisions": [...]} 或直接是数组')
        decisions = payload["decisions"]
    elif isinstance(payload, list):
        decisions = payload
    else:
        sys.exit(f"决策文件顶层类型错误：{type(payload).__name__}，应为对象或数组")
    if not isinstance(decisions, list):
        sys.exit(f"decisions 必须是数组，当前是 {type(decisions).__name__}")
    for i, d in enumerate(decisions, 1):
        if not isinstance(d, dict):
            sys.exit(f"第 {i} 条决策不是对象（{type(d).__name__}）")
    return decisions


def load_batch(path):
    payload = load_json_file(path, "预览批次文件")
    if isinstance(payload, dict):
        items = payload.get("items")
        if not isinstance(items, list):
            sys.exit('预览批次文件格式不对：应为 --json 的数组输出，或 {"items": [...]}')
    elif isinstance(payload, list):
        items = payload
    else:
        sys.exit(f"预览批次文件顶层类型错误：{type(payload).__name__}")
    return [x for x in items if isinstance(x, dict)]


# ---------- 校验层 ----------

def validate_decisions(con, decisions, batch, ar_days, extra):
    """决策与预览批次必须对齐（S1），并对重复提交与证据不足设硬门槛（S2/S3）。"""
    out, _ = build(con, ar_days, extra)
    by_id = {x["id"]: x for x in out if x["status"] in VALIDATABLE}
    batch_by_id = {x["id"]: x for x in batch
                   if isinstance(x.get("id"), str) and x.get("status") in VALIDATABLE}
    counts = Counter(d.get("id") for d in decisions if isinstance(d.get("id"), str))

    writable, rejected = [], []
    dups = {k for k, c in counts.items() if c > 1}
    for sid in sorted(dups):          # 重复提交：整组拒绝，只报一次
        rejected.append({"id": sid,
                         "reason": f"重复提交同一 id（{counts[sid]} 次），本组全部拒绝"})
    for d in decisions:
        sid = d.get("id")
        if not isinstance(sid, str) or not sid:
            rejected.append({"id": NULL_ID, "reason": "缺少 id 或 id 不是非空字符串"})
            continue
        if sid in dups:
            continue
        b = batch_by_id.get(sid)
        if not b:
            rejected.append({"id": sid,
                             "reason": "不在预览批次内（超出 --limit、预览后新建、或批次文件不匹配）"})
            continue
        item = by_id.get(sid)
        if not item:
            rejected.append({"id": sid, "reason": "不属于本批次可写项"})
            continue
        if b.get("old_title") != item["old_title"]:
            rejected.append({"id": sid, "reason": "原标题在预览之后发生变化，请重新预览"})
            continue
        if b.get("ymd") != item["ymd"] or bool(b.get("ar")) != bool(item["ar"]):
            rejected.append({"id": sid, "reason": "日期或 AR 在预览之后变化，请重新预览"})
            continue
        if b.get("evidence") != item["evidence"]:
            rejected.append({"id": sid, "reason": "证据状态在预览之后变化，请重新预览"})
            continue
        if item["status"] == "pending" and item["evidence"] != "usable":
            rejected.append({"id": sid,
                             "reason": f"证据不足（evidence={item['evidence']}），不得凭标题命名"})
            continue

        title = d.get("title")
        if not isinstance(title, str):
            rejected.append({"id": sid,
                             "reason": f"title 必须是字符串，当前是 {type(title).__name__}"})
            continue
        if title != title.strip() or title[:1] in ("\u200b", "\ufeff") \
                or title[-1:] in ("\u200b", "\ufeff"):
            rejected.append({"id": sid, "reason": "标题首尾含空白或零宽字符"})
            continue
        cat = d.get("category")
        if cat not in CATEGORIES:
            rejected.append({"id": sid, "reason": f"类别非法：{cat!r}"})
            continue
        p = parse_strict(title)
        if not p:
            rejected.append({"id": sid, "reason": "标题结构不合规（AR?｜日期｜类别｜正文，日期须合法）"})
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
                rejected.append({"id": sid, "reason": "已定稿项只能改前缀，类别与正文须逐字原样"})
                continue
        writable.append({"id": sid, "title": title, "status": item["status"]})
    return {"writable": writable, "rejected": rejected,
            "batch_size": len(batch_by_id), "decision_count": len(decisions),
            "writable_count": len(writable)}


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
    todo = [r for r in out if r["status"] in VALIDATABLE]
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
        print(f"待命名中证据可用：{n}/{st['pending']}（其余不可命名，需人工确认）")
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
    ap.add_argument("--batch", metavar="PREVIEW_JSON", default=None,
                    help="预览批次文件（--json 的输出）；--validate 必填")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--ar-days", type=int, default=None)
    ap.add_argument("--backup", dest="backup", action="store_true", default=None)
    ap.add_argument("--no-backup", dest="backup", action="store_false")
    ap.add_argument("--backup-dir", default=None)
    ap.add_argument("--immutable-snapshot", action="store_true",
                    help="显式以 immutable 模式读已稳定的快照（可能读到旧状态，不得用于写入判定）")
    args = ap.parse_args()

    if args.init_config or args.reset_config:
        write_default_config(reset=args.reset_config)
        return

    cfg = load_config()
    ar_days = args.ar_days if args.ar_days is not None else int(cfg["ar_days"])
    backup = args.backup if args.backup is not None else bool(cfg["backup"])
    limit = args.limit if args.limit is not None else int(cfg["limit"])

    con = connect(immutable=args.immutable_snapshot)
    if args.doctor:
        doctor(con, ar_days, cfg["keywords"], cfg)
        return

    if args.validate:
        if not args.batch:
            sys.exit("--validate 需要同时提供 --batch <预览JSON>。\n"
                     "做法：先 `--json > preview.json`，再 "
                     "`--validate decisions.json --batch preview.json`。\n"
                     "没有批次文件就无法证明要写的是你审过的那一批。")
        decisions = load_decisions(args.validate)
        batch = load_batch(args.batch)
        if not decisions:
            print("决策文件里 0 条决策，无需写入。", file=sys.stderr)
        res = validate_decisions(con, decisions, batch, ar_days, cfg["keywords"])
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
