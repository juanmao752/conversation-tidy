#!/usr/bin/env python3
"""
conversation-tidy 候选生成与写入校验。

职责边界（v2.2）：
  机械层：查库、算日期、判 AR、格式校验、证据状态、长度校验、HOLD/error 判定
  建议层：给出「建议类别 + 命中词 + 弱词提示」，仅供参考，不是自动放行
  校验层：接收 Agent 决策 + 预览批次，两者对齐才输出可写清单

本脚本从不写数据库，也从不调用改名接口。类别与正文由 Agent 判定。

用法：
  python scripts/prepare_titles.py --doctor                     # 只读体检
  python scripts/prepare_titles.py --json --output "<临时目录>/preview.json"
  python scripts/prepare_titles.py --validate "<临时目录>/decisions.json" --batch "<临时目录>/preview.json"
  python scripts/prepare_titles.py --init-config | --reset-config
配置优先级：命令行 > config.json > 内置默认。Windows 用 `python`。
"""
import sqlite3, json, glob, os, re, sys, argparse, datetime, pathlib
from collections import deque, Counter
from contextlib import closing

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
    "custom_categories": [],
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

# 预览提案与最终校验资格是两个不同的属性，两者都不授权直接写入。
CONTRACT = {
    "pending":    {"writable": False, "validate": True},
    "refresh":    {"writable": True,  "validate": True},
    "unchanged":  {"writable": False, "validate": False},
    "skip_cloud": {"writable": False, "validate": False},
    "HOLD":       {"writable": False, "validate": False},
    "error":      {"writable": False, "validate": False},
}
VALIDATABLE = {status for status, action in CONTRACT.items() if action["validate"]}

FORMATTED_SHAPE = re.compile(r"^(?:AR[\s\u200b\ufeff]*｜[\s\u200b\ufeff]*)?[0-9]{6}[\s\u200b\ufeff]*｜")
STRICT = re.compile(r"(AR｜)?([0-9]{6})｜([^｜]+)｜([^\r\n]+)")
LEFT_MARKS = re.compile(r"^[\s\u200b\ufeff]+")
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
UUID_TOKEN_RE = re.compile(r"(?<![0-9a-fA-F])" + UUID_RE.pattern + r"(?![0-9a-fA-F])")

SHORT_UUID_RE = re.compile(r"[0-9a-fA-F]{8}")

NULL_ID = "<空ID>"


# ---------- 配置 ----------

def config_object(path):
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    print(f"[WARN] {os.path.basename(path)} 必须是可读取的 JSON 对象。", file=sys.stderr)
    return None


def custom_category_list(data):
    if not isinstance(data, list):
        print("[WARN] custom_categories 必须是数组，已忽略。", file=sys.stderr)
        return []
    names = Counter(item.get("name") for item in data
                    if isinstance(item, dict) and isinstance(item.get("name"), str))
    result = []
    for index, item in enumerate(data, 1):
        name = item.get("name") if isinstance(item, dict) else None
        description = item.get("description") if isinstance(item, dict) else None
        enabled = item.get("enabled", True) if isinstance(item, dict) else None
        if (not isinstance(name, str) or not name or name != name.strip() or not name.isprintable()
                or any(sep in name for sep in ("｜", "|")) or name in CATEGORIES or names[name] > 1
                or len(name) > MAX_TITLE - len("AR｜YYMMDD｜｜字")
                or not isinstance(description, str) or not clean(description)
                or type(enabled) is not bool):
            print(f"[WARN] custom_categories 第 {index} 项无效或重名，已忽略。", file=sys.stderr)
            continue
        result.append({"name": name, "description": description.strip(), "enabled": enabled})
    return result


def keyword_lists(data, allowed):
    result = {}
    for key, words in data.items():
        if (key not in allowed or not isinstance(words, list)
                or any(not isinstance(word, str) or not word.strip() for word in words)):
            print("[WARN] 已忽略类别不明或格式错误的关键词列表。", file=sys.stderr)
            continue
        result[key] = words
    return result


def load_config():
    cfg = {**DEFAULT_CONFIG, "keywords": {k: [] for k in DEFAULT_CONFIG["keywords"]}}
    keyword_categories = set(cfg["keywords"])
    if os.path.exists(CONFIG_PATH):
        data = config_object(CONFIG_PATH)
        if data is None:
            cfg["backup"] = False
        elif "custom_categories" in data:
            cfg["custom_categories"] = custom_category_list(data["custom_categories"])
            keyword_categories.update(item["name"] for item in cfg["custom_categories"])
        for key, value in (data or {}).items():
            default = DEFAULT_CONFIG.get(key)
            if key == "custom_categories":
                continue
            if key == "keywords" and isinstance(value, dict):
                cfg["keywords"].update(keyword_lists(value, keyword_categories))
            elif type(default) is bool and type(value) is bool:
                cfg[key] = value
            elif type(default) is int and type(value) is int and value >= 0:
                cfg[key] = value
            else:
                if key == "backup":
                    cfg[key] = False
                print(f"[WARN] 配置项 {key} 无效，采用安全默认值或忽略。", file=sys.stderr)
    legacy = os.path.join(SKILL_ROOT, "keywords.json")
    if os.path.exists(legacy):
        for key, words in keyword_lists(config_object(legacy) or {}, keyword_categories).items():
            cfg["keywords"][key] = list(dict.fromkeys(cfg["keywords"].get(key, []) + words))
    return cfg


def write_default_config(reset=False):
    if os.path.exists(CONFIG_PATH) and not reset:
        print(f"config.json 已存在：{CONFIG_PATH}（未覆盖）")
        print("如需恢复内置默认值，用 --reset-config（保留自定义类别，重置其他配置）。")
        return
    cfg = dict(DEFAULT_CONFIG)
    if reset and os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8-sig") as f:
                old = json.load(f)
            if isinstance(old, dict) and "custom_categories" in old:
                cfg["custom_categories"] = old["custom_categories"]
                print("已保留 custom_categories，供识别旧标题。")
            for k in DEFAULT_CONFIG:
                if k != "custom_categories" and isinstance(old, dict) and k in old and old[k] != DEFAULT_CONFIG[k]:
                    print(f"覆盖：{k}（原值已被替换为默认值）")
        except Exception:
            pass
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    print(f"已{'重置' if reset else '生成'}配置：{CONFIG_PATH}")
    if reset and os.path.exists(os.path.join(SKILL_ROOT, "keywords.json")):
        print("旧 keywords.json 已保留，其中的提示词继续生效。")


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
    """仅规范化标题左端，正文保持原样。"""
    return LEFT_MARKS.sub("", title or "", count=1)


def valid_ymd(s, today=None):
    if not isinstance(s, str) or not re.fullmatch(r"[0-9]{6}", s):
        return False
    try:
        d = datetime.date(int("20" + s[:2]), int(s[2:4]), int(s[4:]))
    except ValueError:
        return False
    today = today if today is not None else datetime.datetime.now(TZ_CN).date()
    return datetime.date(YM_MIN_YEAR, 1, 1) <= d <= today + datetime.timedelta(days=1)


def parse_strict(title, today=None, *, categories=CATEGORIES):
    m = STRICT.fullmatch(lstrip_mark(title))
    if not m:
        return None
    cat, body = m.group(3), m.group(4)
    if cat not in categories or not clean(body) or not valid_ymd(m.group(2), today):
        return None
    return bool(m.group(1)), m.group(2), cat, body


def looks_formatted(title):
    return bool(FORMATTED_SHAPE.match(lstrip_mark(title)))


def suggest(body, text, extra, custom=()):
    """返回 (建议类别, 命中词, 弱词)。只作提示，不作定类。"""
    hay = (clean(body) + " " + clean(text)).lower()
    for cat in (*SUGGEST, *custom):
        words = [w for w in list(extra.get(cat, [])) + SUGGEST.get(cat, []) if w]
        hit = [w for w in words if w.lower() in hay]
        if hit:
            return cat, hit[:4], [w for w in WEAK if w in hay]
    return None, [], [w for w in WEAK if w in hay]


def find_jsonl(sid):
    """精确名优先，否则文件名须且只能声明同一个完整 UUID。"""
    escaped_id = glob.escape(sid)
    hits = glob.glob(os.path.join(PROJECTS, "**", escaped_id + ".jsonl"), recursive=True)
    if hits:
        return (hits[0], False) if len(hits) == 1 else (None, True)
    prefix = glob.escape(sid[:8])
    candidates = glob.glob(os.path.join(PROJECTS, "**", prefix + "*.jsonl"), recursive=True)
    declared = []
    for path in candidates:
        stem = pathlib.Path(path).stem.lower()
        # 先数所有 UUID 形态片段，避免忽略另一个边界不合法的 ID。
        if UUID_RE.findall(stem) == [sid.lower()] and UUID_TOKEN_RE.search(stem):
            declared.append(path)
    if len(declared) == 1:
        return declared[0], False
    return None, bool(candidates)


def read_evidence(sid):
    """返回 (head, tail, found, parsed, usable, ambiguous)。

    usable 只在**用户消息**上成立（S3）：助手开场不构成"这件事为谁做"的证据。
    """
    path, ambiguous = find_jsonl(sid)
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
                if not clean(t):
                    continue
                if not head and role == "user":
                    head = lstrip_mark(t)[:120].replace("\n", " ")
                tailq.append(t[:150].replace("\n", " "))
    except Exception:
        return "", "", True, False, False, False
    return head, " / ".join(tailq)[:400], True, parsed, bool(clean(head)), False


def row(sid, status, ymd=None, ar=False, old="", new=None, cat=None, reason=None,
        weak=None, doubt=False, head="", tail="", evidence="", note=""):
    return {"id": sid, "status": status, "ymd": ymd, "ar": ar, "old_title": old,
            "new_title": new, "suggested_category": cat, "suggest_reason": reason or [],
            "weak_hints": weak or [], "doubt": doubt, "head": head, "tail": tail,
            "evidence": evidence, "note": note}


def plan_row(r, now_ms, ar_days, extra, *, custom_categories=()):
    sid, title, custom, status, transport, deleted, ms = r
    cur = (custom or title or "")

    # S7：字段类型前置校验，异常只隔离该条，不影响整批
    if not isinstance(sid, str) or not sid:
        return row(NULL_ID, "error", note=f"id 不是非空字符串：{sid!r}")
    if any(value is not None and not isinstance(value, str) for value in (title, custom)):
        return row(sid, "error", note="标题字段不是文本")
    if deleted is not None and type(deleted) is not int:
        return row(sid, "error", old=cur, note=f"deleted_at 类型异常：{deleted!r}")
    if deleted is not None and deleted != -1:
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
    known_categories = [*CATEGORIES, *(item["name"] for item in custom_categories)]
    parsed = parse_strict(cur, datetime.datetime.fromtimestamp(now_ms / 1000, TZ_CN).date(),
                          categories=known_categories)

    if parsed:
        was_ar, was_ymd, cat, body = parsed
        if was_ymd == ymd and was_ar == ar:
            return row(sid, "unchanged", ymd, ar, cur, note="活跃日与 AR 状态一致")
        new = ("AR｜" if ar else "") + ymd + "｜" + cat + "｜" + body
        if len(new) > MAX_TITLE:
            return row(sid, "error", ymd, ar, cur, note=f"补前缀后超长：{len(new)} > {MAX_TITLE}")
        return row(sid, "refresh", ymd, ar, cur, new=new, cat=cat, note="仅重算前缀")

    if looks_formatted(cur):
        return row(sid, "HOLD", ymd, ar, cur, note="形似已命名但日期、格式或正文不合规，需人工确认")

    head, tail, found, parsed_ok, usable, ambiguous = read_evidence(sid)
    if ambiguous:
        return row(sid, "HOLD", ymd, ar, cur, note="jsonl 归属不明（多个候选或属他人）")
    ev = "usable" if usable else "parsed" if parsed_ok else "found" if found else "missing"
    s_cat, reason, weak = suggest(cur, head, extra,
                                  (item["name"] for item in custom_categories if item["enabled"]))
    return row(sid, "pending", ymd, ar, cur, cat=s_cat, reason=reason, weak=weak,
               doubt=(not usable or s_cat is None or bool(weak)), head=head, tail=tail, evidence=ev,
               note="" if usable else "证据不可用，不得据此命名（校验层会拒绝）")


def build(con, ar_days, extra, limit=0, *, rows=None, custom_categories=()):
    now_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
    rows = fetch_rows(con) if rows is None else rows
    stat = {"total": len(rows), "unchanged": 0, "refresh": 0, "pending": 0,
            "HOLD": 0, "error": 0, "skip_cloud": 0, "skip_archived": 0,
            "skip_deleted": 0, "ambiguous": 0, "selected": 0, "ar": 0,
            "ar_eligible": 0, "evidence_insufficient": 0, "skipped_by_limit": 0}
    pending, refresh, diagnostic = [], [], []
    for r in rows:
        item = plan_row(r, now_ms, ar_days, extra, custom_categories=custom_categories)
        status = item["status"]
        stat[status] += 1
        if item["ar"]:
            stat["ar"] += 1
        if item["ymd"] and status != "skip_cloud":
            stat["ar_eligible"] += 1
        if "归属不明" in item["note"]:
            stat["ambiguous"] += 1
        if status in ("unchanged", "skip_deleted", "skip_archived"):
            continue
        if status in VALIDATABLE:
            item["last_activity_at"] = r[-1]
            item["ar_days"] = ar_days
        if status == "pending" and item["evidence"] == "usable":
            pending.append(item)
        elif status == "refresh":
            refresh.append(item)
        else:
            if status == "pending":
                stat["evidence_insufficient"] += 1
            diagnostic.append(item)
    def by_activity(item):
        return (-item["last_activity_at"], item["id"])
    selected = sorted(pending, key=by_activity) + sorted(refresh, key=by_activity)
    if limit:
        stat["skipped_by_limit"] = max(0, len(selected) - limit)
        selected = selected[:limit]
    stat["selected"] = len(selected)
    return selected + diagnostic, stat


# ---------- 输入装载（S8） ----------

def load_json_file(path, what):
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except FileNotFoundError:
        sys.exit(f"{what}不存在：{path}")
    except json.JSONDecodeError as e:
        sys.exit(f"{what}不是合法 JSON：{e}")
    except (OSError, UnicodeError) as e:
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
    items = payload.get("items") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        sys.exit('预览批次文件格式不对：应为 --json 的数组输出，或 {"items": [...]}')
    by_id = {}
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict) or not isinstance(item.get("status"), str):
            sys.exit(f"预览批次第 {index} 条格式错误，请重新预览。")
        if item["status"] not in CONTRACT:
            sys.exit(f"预览批次第 {index} 条状态未知，请重新预览。")
        if item["status"] not in VALIDATABLE:
            continue
        sid = item.get("id")
        if (not isinstance(sid, str) or not sid
                or any(not isinstance(item.get(k), str)
                       for k in ("old_title", "ymd", "evidence", "head", "tail"))
                or type(item.get("ar")) is not bool
                or any(type(item.get(k)) is not int for k in ("last_activity_at", "ar_days"))):
            sys.exit(f"预览批次第 {index} 条缺少字段或字段类型错误，请用当前版本重新预览。")
        if sid in by_id:
            sys.exit(f"预览批次第 {index} 条 ID 重复，请重新预览。")
        by_id[sid] = item
    return by_id


def decision_error(before, current, decision, categories=CATEGORIES):
    if not before:
        return "不在预览批次内（超出 --limit、预览后新建、或批次文件不匹配）"
    if not current:
        return "当前已不属于可写项，请重新预览"
    if before["old_title"] != current["old_title"]:
        return "原标题在预览之后发生变化，请重新预览"
    if any(before[key] != current[key] for key in ("status", "ymd", "ar", "ar_days")):
        return "状态、日期或 AR 参数在预览之后变化，请重新预览"
    if before["evidence"] != current["evidence"]:
        return "证据状态在预览之后变化，请重新预览"
    if current["status"] == "pending":
        if current["evidence"] != "usable":
            return f"证据不足（evidence={current['evidence']}），不得凭标题命名"
        if any(before[key] != current[key] for key in ("head", "tail", "last_activity_at")):
            return "首尾证据或活跃时间在预览之后变化，请重新预览"

    title, cat = decision.get("title"), decision.get("category")
    if not isinstance(title, str):
        return f"title 必须是字符串，当前是 {type(title).__name__}"
    if len(title) > MAX_TITLE:
        return f"标题超长：{len(title)} > {MAX_TITLE}"
    if current["status"] == "refresh":
        if title != current["new_title"] or cat != current["suggested_category"]:
            return "已定稿项只能改前缀，类别与正文须逐字原样"
        return None
    if cat not in categories:
        return f"类别非法或已停用：{cat!r}"
    if title != title.strip() or title[:1] in ("\u200b", "\ufeff") or title[-1:] in ("\u200b", "\ufeff"):
        return "标题首尾含空白或零宽字符"
    p = parse_strict(title, categories=categories)
    if not p:
        return "标题结构不合规，须为合法日期、类别与非空单行正文"
    was_ar, ymd, pcat, _ = p
    if pcat != cat:
        return "标题类别与 category 字段不一致"
    if ymd != current["ymd"] or was_ar != current["ar"]:
        return "日期或 AR 与当前候选不符"
    return None


def validate_decisions(con, decisions, batch, ar_days, extra, *, rows=None, custom_categories=()):
    out, _ = build(con, ar_days, extra, rows=rows, custom_categories=custom_categories)
    categories = [*CATEGORIES, *(item["name"] for item in custom_categories if item["enabled"])]
    by_id = {x["id"]: x for x in out if x["status"] in VALIDATABLE}
    counts = Counter(d.get("id") for d in decisions if isinstance(d.get("id"), str))
    writable, rejected, duplicates = [], [], set()
    for d in decisions:
        sid = d.get("id")
        if not isinstance(sid, str) or not sid:
            rejected.append({"id": NULL_ID, "reason": "缺少 id 或 id 不是非空字符串"})
            continue
        if counts[sid] > 1:
            if sid not in duplicates:
                rejected.append({"id": sid, "reason": f"重复提交同一 id（{counts[sid]} 次），本组全部拒绝"})
                duplicates.add(sid)
            continue
        item = by_id.get(sid)
        reason = decision_error(batch.get(sid), item, d, categories)
        if reason:
            rejected.append({"id": sid, "reason": reason})
        else:
            writable.append({"id": sid, "title": d["title"], "status": item["status"]})
    return {"writable": writable, "rejected": rejected,
            "batch_size": len(batch), "decision_count": len(decisions),
            "writable_count": len(writable)}


# ---------- 快照 ----------

def prune_backups(keep):
    if not keep or keep <= 0:
        return
    files = sorted(glob.glob(os.path.join(SKILL_ROOT, "backups", "backup-*.json")))
    for f in files[:-keep]:
        try:
            os.remove(f)
        except OSError as e:
            print(f"[WARN] 无法删除旧快照：{e}", file=sys.stderr)


def write_backup(writable, rows, ar_days, keep, out_dir=None):
    if not writable:
        return None
    d = out_dir or os.path.join(SKILL_ROOT, "backups")
    os.makedirs(d, exist_ok=True)
    originals = {r[0]: (r[1], r[2]) for r in rows}
    items = []
    for item in writable:
        title, custom_title = originals[item["id"]]
        items.append({"id": item["id"], "status": item["status"],
                      "title": title, "custom_title": custom_title})
    payload = {"created_at": datetime.datetime.now().isoformat(timespec="seconds"),
               "ar_days": ar_days, "total_scanned": len(rows), "count": len(items),
               "kind": "校验通过项的原值快照", "items": items}
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    for i in range(100):
        path = os.path.join(d, f"backup-{stamp}-{i:02d}.json")
        try:
            out = open(path, "x", encoding="utf-8")
        except FileExistsError:
            continue
        complete = False
        try:
            with out:
                json.dump(payload, out, ensure_ascii=False, indent=1)
            complete = True
        finally:
            if not complete:
                try:
                    os.remove(path)
                except OSError:
                    print("[WARN] 未能清理不完整的快照。", file=sys.stderr)
        if out_dir is None:
            prune_backups(keep)
        return path
    raise OSError("快照文件连续重名，未写入")


# ---------- 体检 ----------

def doctor(con, cfg):
    _, st = build(con, cfg["ar_days"], cfg["keywords"], cfg["limit"],
                  custom_categories=cfg["custom_categories"])
    print(f"数据库：{DB_PATH}")
    print(f"配置文件：{CONFIG_PATH if os.path.exists(CONFIG_PATH) else '（未创建，使用默认值）'}")
    print(f"生效参数：ar_days={cfg['ar_days']} backup={cfg['backup']} "
          f"backup_keep={cfg['backup_keep']} limit={cfg['limit']}")
    print(f"扫描 {st['total']} 条：不变 {st['unchanged']}｜待命名 {st['pending']}｜"
          f"重算前缀 {st['refresh']}｜HOLD {st['HOLD']}｜异常 {st['error']}｜"
          f"cloud {st['skip_cloud']}｜已归档 {st['skip_archived']}｜已删除 {st['skip_deleted']}")
    print(f"本批可提交校验：{st['selected']}｜限量外：{st['skipped_by_limit']}")
    if st["pending"]:
        print(f"待命名中证据不足：{st['evidence_insufficient']}/{st['pending']}")
    if st["ar_eligible"]:
        print(f"本地 AR 标记：{st['ar']}/{st['ar_eligible']}（阈值 {cfg['ar_days']} 天）")
        if st["ar"] * 2 > st["ar_eligible"]:
            print("[WARN] AR 占比超过一半，可按需调高 --ar-days。")
    if st["ambiguous"]:
        print(f"[WARN] {st['ambiguous']} 条 JSONL 归属不明，已置 HOLD。")
    if not st["selected"]:
        print("本批没有可提交校验的会话。")

    full = short = other = 0
    for path in glob.iglob(os.path.join(PROJECTS, "**", "*.jsonl"), recursive=True):
        if not os.path.isfile(path):
            continue
        stem = pathlib.Path(path).stem
        if UUID_RE.fullmatch(stem):
            full += 1
        elif SHORT_UUID_RE.fullmatch(stem):
            short += 1
        else:
            other += 1
    print(f"JSONL 命名：完整 UUID {full}｜前 8 位短名 {short}｜其他 {other}")
    if short:
        print("[WARN] 短名文件不会被采用，请确认 WorkBuddy 的文件命名规则。")


def output_json(data, path):
    if path is None:
        print(json.dumps(data, ensure_ascii=False, indent=1))
        return
    try:
        with open(path, "x", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False, indent=1)
            out.write("\n")
    except OSError as e:
        sys.exit(f"无法创建 JSON 输出文件，请检查目录或换一个未使用的文件名：{e}")
    if isinstance(data, list):
        count = f"{len(data)} 条"
    else:
        count = f"可写 {data['writable_count']} 条｜拒绝 {len(data['rejected'])} 条"
    print(f"已写入 {os.path.abspath(path)}（{count}）", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(description="conversation-tidy 候选生成与写入校验")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--init-config", action="store_true")
    mode.add_argument("--reset-config", action="store_true")
    mode.add_argument("--json", action="store_true")
    mode.add_argument("--doctor", action="store_true")
    mode.add_argument("--validate", metavar="DECISIONS_JSON")
    ap.add_argument("--batch", metavar="PREVIEW_JSON", help="--validate 必填")
    ap.add_argument("--output", metavar="JSON_FILE", help="将预览或校验结果写入新的 UTF-8 文件")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--ar-days", type=int)
    backup_mode = ap.add_mutually_exclusive_group()
    backup_mode.add_argument("--backup", dest="backup", action="store_true", default=None)
    backup_mode.add_argument("--no-backup", dest="backup", action="store_false")
    ap.add_argument("--backup-dir")
    ap.add_argument("--immutable-snapshot", action="store_true",
                    help="仅供 --doctor 读取已确认稳定的快照")
    args = ap.parse_args()

    if args.immutable_snapshot and not args.doctor:
        ap.error("--immutable-snapshot 仅可与 --doctor 一起使用，不能生成或校验写入批次。")
    if args.validate and not args.batch:
        ap.error("--validate 需要同时提供 --batch <预览JSON>。")
    if args.output is not None and not (args.json or args.validate):
        ap.error("--output 仅可用于 --json 或 --validate。")
    if args.batch and not args.validate:
        ap.error("--batch 仅可用于 --validate。")
    if args.validate and args.limit is not None:
        ap.error("--limit 只用于生成预览；校验以 --batch 中实际选中的会话为准。")
    if not args.validate and (args.backup or args.backup_dir is not None):
        ap.error("--backup 和 --backup-dir 仅用于 --validate。")
    for key in ("limit", "ar_days"):
        value = getattr(args, key)
        if value is not None and value < 0:
            ap.error(f"--{key.replace('_', '-')} 必须是非负整数。")

    if args.init_config or args.reset_config:
        write_default_config(reset=args.reset_config)
        return

    cfg = load_config()
    for key in ("limit", "ar_days", "backup"):
        value = getattr(args, key)
        if value is not None:
            cfg[key] = value
    if cfg["first_run"]:
        print("[FIRST_RUN] 首次运行：确认参数后写入 config.json 并置 first_run=false。", file=sys.stderr)

    if args.validate:
        decisions = load_decisions(args.validate)
        batch = load_batch(args.batch)
        if not decisions:
            print("决策文件里 0 条决策，无需写入。", file=sys.stderr)

    with closing(connect(immutable=args.immutable_snapshot)) as con:
        if args.doctor:
            doctor(con, cfg)
            return
        if args.validate:
            rows = fetch_rows(con)
            res = validate_decisions(con, decisions, batch, cfg["ar_days"], cfg["keywords"],
                                     rows=rows, custom_categories=cfg["custom_categories"])
            if cfg["backup"]:
                try:
                    path = write_backup(res["writable"], rows, cfg["ar_days"],
                                        cfg["backup_keep"], args.backup_dir)
                except (OSError, ValueError) as e:
                    sys.exit(f"[ERROR] 原值快照写入失败，未输出可写清单：{e}")
                if path:
                    print(f"已生成原值快照：{path}", file=sys.stderr)
            output_json(res, args.output)
            if res["rejected"]:
                print(f"[WARN] {len(res['rejected'])} 条被拒绝", file=sys.stderr)
            return
        out, st = build(con, cfg["ar_days"], cfg["keywords"], cfg["limit"],
                        custom_categories=cfg["custom_categories"])

    if args.json:
        output_json(out, args.output)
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
          f"不变 {st['unchanged']}；HOLD {st['HOLD']}；异常 {st['error']}；cloud {st['skip_cloud']}；"
          f"选中 {st['selected']}；限量外 {st['skipped_by_limit']} ---", file=sys.stderr)


if __name__ == "__main__":
    main()
