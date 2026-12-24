#!/usr/bin/env python3
"""
conversation-tidy 候选生成、写入校验与可选批量执行。

职责边界（v2.4）：
  机械层：查库、算日期、判 AR、格式校验、证据状态、UTF-16 长度校验、HOLD/error 判定
  建议层：给出「建议类别 + 命中词 + 弱词提示」，仅供参考，不是自动放行
  校验层：接收 Agent 决策（精简 body/短 ID 或完整 title）+ 预览批次，两者对齐才输出可写清单
  执行层：仅在显式传 --execute 时调用 WorkBuddy 本地官方改名接口，不可用时自动输出工具补写清单

本脚本从不直接写数据库。类别与正文由 Agent 判定。

用法：
  python scripts/prepare_titles.py --doctor                     # 只读体检
  python scripts/prepare_titles.py --json --output "<临时目录>/preview.json"
  python scripts/prepare_titles.py --validate "<临时目录>/decisions.json" --batch "<临时目录>/preview.json" --output "<临时目录>/verdict.json" --execute --exec-report "<临时目录>/exec.json"
  python scripts/prepare_titles.py --init-config | --reset-config
配置优先级：命令行 > config.json > 内置默认。Windows 用 `python`。
"""
import argparse, concurrent.futures, datetime, glob, http.client, itertools, json, os, pathlib, re, socket, sqlite3, sys, threading, time, urllib.parse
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
SHORT_HEX_PREFIX_RE = re.compile(r"[0-9a-fA-F]{4,35}")
TINY_HEX_PREFIX_RE = re.compile(r"[0-9a-fA-F]{1,3}")

LINE_SEPARATORS = ("\r", "\n", "\u0085", "\u2028", "\u2029")
UNICODE_LINE_SEPS = ("\u0085", "\u2028", "\u2029")
MCP_TOOL_NAME = "workbuddy_app_set_conversation_title"
MCP_VERSION = "2.4.0"
MCP_PROTOCOL_VERSION = "2025-03-26"
MCP_SYS_FAIL_KEYWORDS = (
    "tool not found",
    "unknown tool",
    "not a valid tool",
    "tool is not allowed",
    "not in allowed",
    "unauthorized",
    "invalid token",
    "signature",
    "context verification",
    "mcp context",
)
MCP_INIT_KEYWORDS = ("initialize", "session")
MCP_RETRYABLE_KEYWORDS = ("conflict", "timeout", "retryable")
_REQ_ID_COUNTER = itertools.count(1)
_REQ_ID_LOCK = threading.Lock()

NULL_ID = "<空ID>"


def utf16_len(s):
    """对齐 JavaScript String.length（UTF-16 码元数）。"""
    return len(s.encode("utf-16-le", errors="surrogatepass")) // 2


def has_line_separator(s):
    return any(ch in s for ch in LINE_SEPARATORS)


def _next_req_id():
    with _REQ_ID_LOCK:
        return next(_REQ_ID_COUNTER)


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
                or utf16_len(name) > MAX_TITLE - utf16_len("AR｜YYMMDD｜｜字")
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


def read_current_account_uid(wb_home=None):
    """只读取 WB_HOME/auth/workbuddy-desktop.info 的 $.account.uid，失败静默返回 None。"""
    info_path = os.path.join(wb_home or WB_HOME, "auth", "workbuddy-desktop.info")
    try:
        with open(info_path, encoding="utf-8-sig") as f:
            data = json.load(f)
        uid = data["account"]["uid"]
        if isinstance(uid, str) and uid.strip():
            return uid.strip()
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def fetch_owner_map(con):
    """独立读取 id -> user_id 映射，不动 fetch_rows 的 7 列契约。"""
    try:
        return dict(con.execute("SELECT id, user_id FROM sessions").fetchall())
    except sqlite3.OperationalError:
        return None


def compute_exclusions(rows, owner_map, account_uid, self_sid=None):
    """返回 (excluded_ids, self_count, other_user_count)。

    跨账号过滤须同时满足三条安全前提：
      1) account_uid 为非空字符串；
      2) owner_map 非 None 且 rows 中当前账号至少命中 1 条（证明口径一致）；
      3) 仅排除 user_id 为非空字符串且不等于 account_uid 的行（保留 None 和 ''）。
    """
    self_norm = self_sid.strip().lower() if isinstance(self_sid, str) and self_sid.strip() else None
    self_ids = {
        r[0] for r in rows
        if self_norm and isinstance(r[0], str) and r[0].lower() == self_norm
    }
    other_ids = set()
    if (isinstance(account_uid, str) and account_uid and owner_map is not None
            and any(owner_map.get(r[0]) == account_uid for r in rows)):
        for r in rows:
            owner = owner_map.get(r[0])
            if isinstance(owner, str) and owner not in ("", account_uid):
                other_ids.add(r[0])
    return self_ids | other_ids, len(self_ids), len(other_ids - self_ids)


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
        if utf16_len(new) > MAX_TITLE:
            return row(sid, "error", ymd, ar, cur, note=f"补前缀后超长：{utf16_len(new)} > {MAX_TITLE}")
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
    if utf16_len(title) > MAX_TITLE:
        return f"标题超长：{utf16_len(title)} > {MAX_TITLE}"
    if current["status"] == "refresh":
        if title != current["new_title"] or cat != current["suggested_category"]:
            return "已定稿项只能改前缀，类别与正文须逐字原样"
        return None
    if cat not in categories:
        return f"类别非法或已停用：{cat!r}"
    if title != title.strip() or title[:1] in ("\u200b", "\ufeff") or title[-1:] in ("\u200b", "\ufeff"):
        return "标题首尾含空白或零宽字符"
    if any(ch in title for ch in UNICODE_LINE_SEPS):
        return "标题含行分隔符（U+0085/U+2028/U+2029），官方接口会改写为空格，请去除后重试"
    p = parse_strict(title, categories=categories)
    if not p:
        return "标题结构不合规，须为合法日期、类别与非空单行正文"
    was_ar, ymd, pcat, _ = p
    if pcat != cat:
        return "标题类别与 category 字段不一致"
    if ymd != current["ymd"] or was_ar != current["ar"]:
        return "日期或 AR 与当前候选不符"
    return None


def resolve_id(raw_id, candidate_ids, self_sid=None):
    """将完整 ID 或 ≥4 位唯一十六进制短前缀解析为完整 ID。

    非十六进制字符串（如测试中的“不存在-0000”）原样透传给 decision_error，
    以保持既有报错口径与回归测试兼容。
    """
    if not isinstance(raw_id, str) or not raw_id:
        return None, "缺少 id 或 id 不是非空字符串"
    if raw_id in candidate_ids:
        return raw_id, None
    self_norm = self_sid.strip() if isinstance(self_sid, str) and self_sid.strip() else None
    if self_norm and raw_id.lower() == self_norm.lower():
        return self_norm, None
    if TINY_HEX_PREFIX_RE.fullmatch(raw_id):
        return None, f"id 前缀过短（至少 4 位十六进制），或直接填完整 UUID：{raw_id}"
    if SHORT_HEX_PREFIX_RE.fullmatch(raw_id):
        low = raw_id.lower()
        hits = [k for k in candidate_ids if isinstance(k, str) and k.lower().startswith(low)]
        if self_norm and self_norm.lower().startswith(low) and self_norm not in hits:
            hits.append(self_norm)
        if len(hits) == 1:
            return hits[0], None
        if len(hits) > 1:
            return None, f"id 前缀不唯一（命中 {len(hits)} 条），请写完整 UUID：{raw_id}"
        return None, f"id 未命中本批可校验候选：{raw_id}"
    return raw_id, None


def expand_one_decision(full_sid, d, current):
    """支持旧 title 格式与新 body/refresh 极简格式，统一展开为 {id, category, title}。"""
    has_title = "title" in d
    has_body = "body" in d
    if has_title and has_body:
        return None, "title 与 body 不能同时提供"
    if has_title:
        return {"id": full_sid, "category": d.get("category"), "title": d.get("title")}, None
    if current is None:
        return {"id": full_sid, "category": d.get("category"), "title": d.get("body")}, None
    if current["status"] == "refresh" and not has_body and "category" not in d:
        return {
            "id": full_sid,
            "category": current["suggested_category"],
            "title": current["new_title"],
        }, None
    body = d.get("body")
    if not isinstance(body, str):
        return None, "body 必须是字符串"
    if not body:
        return None, "正文不能为空"
    if body != body.strip() or body[:1] in ("\u200b", "\ufeff") or body[-1:] in ("\u200b", "\ufeff"):
        return None, "正文首尾含空白或零宽字符"
    if has_line_separator(body):
        return None, "正文含换行或行分隔符（U+0085/U+2028/U+2029）"
    cat = d.get("category")
    if not isinstance(cat, str):
        return None, "category 必须是字符串"
    title = ("AR｜" if current["ar"] else "") + current["ymd"] + "｜" + cat + "｜" + body
    return {"id": full_sid, "category": cat, "title": title}, None


def validate_decisions(con, decisions, batch, ar_days, extra, *, rows=None, custom_categories=(), self_sid=None):
    out, _ = build(con, ar_days, extra, rows=rows, custom_categories=custom_categories)
    categories = [*CATEGORIES, *(item["name"] for item in custom_categories if item["enabled"])]
    by_id = {x["id"]: x for x in out if x["status"] in VALIDATABLE}
    candidate_ids = set(by_id) | set(batch)
    self_norm = self_sid.strip().lower() if isinstance(self_sid, str) and self_sid.strip() else None

    # 阶段 1：全量解析 ID
    resolved = []
    for d in decisions:
        raw_id = d.get("id")
        full_sid, err = resolve_id(raw_id, candidate_ids, self_sid=self_sid)
        resolved.append((d, raw_id, full_sid, err))

    # 阶段 2：在展开/校验 body 前统一做重复计数，杜绝同 ID 一合法一非法绕过整组拒绝
    counts = Counter(full_sid for _, _, full_sid, err in resolved if err is None and full_sid is not None)

    writable, rejected, duplicates = [], [], set()
    # 阶段 3：按优先级逐条裁定
    for d, raw_id, full_sid, err in resolved:
        if err:
            shown = raw_id if isinstance(raw_id, str) and raw_id else NULL_ID
            rejected.append({"id": shown, "reason": err})
            continue
        if counts[full_sid] > 1:
            if full_sid not in duplicates:
                rejected.append({"id": full_sid, "reason": f"重复提交同一 id（{counts[full_sid]} 次），本组全部拒绝"})
                duplicates.add(full_sid)
            continue
        if self_norm and full_sid.lower() == self_norm:
            rejected.append({"id": full_sid, "reason": "当前运行会话不参与本次自动改名，请留到下次整理"})
            continue
        item = by_id.get(full_sid)
        nd, exp_err = expand_one_decision(full_sid, d, item)
        if exp_err:
            rejected.append({"id": full_sid, "reason": exp_err})
            continue
        reason = decision_error(batch.get(full_sid), item, nd, categories)
        if reason:
            rejected.append({"id": full_sid, "reason": reason})
        else:
            writable.append({"id": full_sid, "title": nd["title"], "status": item["status"]})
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


# ---------- 本地官方 MCP 直连执行器（可选快路径，自动降级） ----------

def find_local_mcp_server(raw_config):
    """从 CODEBUDDY_MCP_CONFIG 中寻找合规的本机回环 MCP 端点，失败返回 None。"""
    if not isinstance(raw_config, str) or not raw_config.strip():
        return None
    try:
        cfg = json.loads(raw_config)
    except ValueError:
        return None
    if not isinstance(cfg, dict):
        return None
    servers = cfg.get("mcpServers")
    if not isinstance(servers, dict):
        if any(isinstance(v, dict) and isinstance(v.get("url"), str) for v in cfg.values()):
            servers = cfg
        else:
            return None

    ordered_keys = []
    if "connector-proxy" in servers:
        ordered_keys.append("connector-proxy")
    for k in servers:
        if k != "connector-proxy":
            ordered_keys.append(k)

    for key in ordered_keys:
        srv = servers.get(key)
        if not isinstance(srv, dict):
            continue
        url = srv.get("url")
        headers = srv.get("headers")
        if not isinstance(url, str) or not isinstance(headers, dict):
            continue
        try:
            u = urllib.parse.urlsplit(url)
            port = u.port if u.port is not None else 80
        except ValueError:
            continue
        if u.scheme != "http" or u.hostname not in ("127.0.0.1", "localhost"):
            continue
        clean_headers = {
            k: v for k, v in headers.items()
            if isinstance(k, str) and isinstance(v, str) and v
        }
        lower_map = {k.lower(): v for k, v in clean_headers.items()}
        if not (lower_map.get("authorization") and lower_map.get("x-workbuddy-mcp-context")):
            continue
        path = (u.path or "/mcp") + (("?" + u.query) if u.query else "")
        return {
            "host": u.hostname,
            "port": port,
            "path": path,
            "headers": clean_headers,
        }
    return None


def redact_secrets(text, server=None, max_len=200):
    """遮蔽鉴权头原值、去 Bearer 前缀值及长 token 首尾片段，并截断长度。"""
    s = "" if text is None else str(text)
    if server and isinstance(server.get("headers"), dict):
        secrets = set()
        for val in server["headers"].values():
            if not isinstance(val, str):
                continue
            candidates = [val]
            if val.lower().startswith("bearer "):
                candidates.append(val[7:].strip())
            for c in candidates:
                if len(c) >= 8:
                    secrets.add(c)
                if len(c) >= 24:
                    secrets.add(c[:16])
                    secrets.add(c[-16:])
        for secret in sorted(secrets, key=len, reverse=True):
            if secret in s:
                s = s.replace(secret, "***")
    s = s.replace("\r", " ").replace("\n", " ").strip()
    if len(s) > max_len:
        s = s[:max_len] + "…"
    return s


def _parse_mcp_body(raw_text, content_type, req_id):
    """解析 JSON 或 SSE（按空行分事件，拼接多行 data:）响应。"""
    ct = (content_type or "").lower()
    if "text/event-stream" in ct:
        last_obj = None
        for event in re.split(r"\r?\n\r?\n", raw_text):
            data_lines = []
            for line in event.splitlines():
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip(" "))
            if not data_lines:
                continue
            chunk = "\n".join(data_lines).strip()
            if not chunk or chunk == "[DONE]":
                continue
            try:
                obj = json.loads(chunk)
            except ValueError:
                continue
            if isinstance(obj, dict):
                last_obj = obj
                if obj.get("id") == req_id:
                    return obj
        return last_obj
    try:
        obj = json.loads(raw_text)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _post_mcp_json(server, payload, timeout=10.0, session_id=None):
    """单次短连接 POST（不走系统代理，每次新建连接保证线程安全）。"""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Connection": "close",
    }
    req_headers.update(server["headers"])
    if session_id:
        req_headers["mcp-session-id"] = session_id
    conn = http.client.HTTPConnection(server["host"], server["port"], timeout=timeout)
    try:
        conn.request("POST", server["path"], body=body, headers=req_headers)
        resp = conn.getresponse()
        raw_bytes = resp.read()
        content_type = resp.getheader("Content-Type") or ""
        resp_session_id = resp.getheader("mcp-session-id")
        return resp.status, content_type, resp_session_id, raw_bytes.decode("utf-8", errors="replace")
    finally:
        conn.close()


def _mcp_initialize(server, timeout=10.0):
    """仅在单线程探针阶段作为握手兜底调用，返回 session_id（可为 None）。"""
    init_id = _next_req_id()
    init_payload = {
        "jsonrpc": "2.0",
        "id": init_id,
        "method": "initialize",
        "params": {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "conversation-tidy", "version": MCP_VERSION},
        },
    }
    try:
        status, ct, resp_sid, raw_text = _post_mcp_json(server, init_payload, timeout=timeout)
    except (OSError, http.client.HTTPException):
        return False, None
    if status != 200:
        return False, None
    obj = _parse_mcp_body(raw_text, ct, init_id)
    if not isinstance(obj, dict) or "error" in obj or not isinstance(obj.get("result"), dict):
        return False, None
    notify_payload = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    try:
        _post_mcp_json(server, notify_payload, timeout=timeout, session_id=resp_sid)
    except (OSError, http.client.HTTPException):
        return False, resp_sid
    return True, resp_sid


def _extract_result_text(result):
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                return item["text"]
    return ""


def _is_init_hint(text):
    low = (text or "").lower()
    if any(kw in low for kw in MCP_SYS_FAIL_KEYWORDS):
        return False
    return any(kw in low for kw in MCP_INIT_KEYWORDS)


def mcp_rename_once(server, conversation_id, title, timeout=10.0,
                    allow_init_fallback=False, session_id=None):
    """单次调用官方 MCP 工具，严格区分业务失败与系统降级。"""
    req_id = _next_req_id()
    payload = {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "tools/call",
        "params": {
            "name": MCP_TOOL_NAME,
            "arguments": {"conversationId": conversation_id, "title": title},
        },
    }
    try:
        status, ct, resp_sid, raw_text = _post_mcp_json(
            server, payload, timeout=timeout, session_id=session_id
        )
    except (ConnectionError, TimeoutError, socket.timeout, http.client.HTTPException, OSError) as e:
        return {
            "outcome": "retryable",
            "reason": f"连接失败：{type(e).__name__}",
            "sys_on_exhaust": True,
            "session_id": session_id,
        }

    eff_sid = resp_sid or session_id
    if status in (502, 503, 504):
        return {
            "outcome": "retryable",
            "reason": f"HTTP {status}",
            "sys_on_exhaust": True,
            "session_id": eff_sid,
        }
    if status in (401, 403):
        return {
            "outcome": "sys_fail",
            "reason": f"HTTP {status} 鉴权失败",
            "sys_on_exhaust": True,
            "session_id": eff_sid,
        }
    if status != 200:
        if allow_init_fallback and _is_init_hint(raw_text):
            ok, new_sid = _mcp_initialize(server, timeout=timeout)
            if ok:
                return mcp_rename_once(
                    server, conversation_id, title,
                    timeout=timeout, allow_init_fallback=False,
                    session_id=new_sid or eff_sid,
                )
        return {
            "outcome": "sys_fail",
            "reason": f"HTTP {status}",
            "sys_on_exhaust": True,
            "session_id": eff_sid,
        }

    obj = _parse_mcp_body(raw_text, ct, req_id)
    if not isinstance(obj, dict):
        return {
            "outcome": "sys_fail",
            "reason": "MCP 响应非合法 JSON",
            "sys_on_exhaust": True,
            "session_id": eff_sid,
        }

    if "error" in obj:
        err = obj.get("error")
        err_msg = err.get("message", "") if isinstance(err, dict) else str(err)
        if allow_init_fallback and _is_init_hint(err_msg):
            ok, new_sid = _mcp_initialize(server, timeout=timeout)
            if ok:
                return mcp_rename_once(
                    server, conversation_id, title,
                    timeout=timeout, allow_init_fallback=False,
                    session_id=new_sid or eff_sid,
                )
        return {
            "outcome": "sys_fail",
            "reason": redact_secrets(err_msg or "MCP JSON-RPC error", server),
            "sys_on_exhaust": True,
            "session_id": eff_sid,
        }

    result = obj.get("result")
    if not isinstance(result, dict):
        return {
            "outcome": "sys_fail",
            "reason": "MCP 响应缺少 result 对象",
            "sys_on_exhaust": True,
            "session_id": eff_sid,
        }

    text = _extract_result_text(result)
    if result.get("isError"):
        low = text.lower()
        if any(kw in low for kw in MCP_SYS_FAIL_KEYWORDS):
            return {
                "outcome": "sys_fail",
                "reason": redact_secrets(text or "MCP 工具拒绝或未授权", server),
                "sys_on_exhaust": True,
                "session_id": eff_sid,
            }
        if allow_init_fallback and _is_init_hint(text):
            ok, new_sid = _mcp_initialize(server, timeout=timeout)
            if ok:
                return mcp_rename_once(
                    server, conversation_id, title,
                    timeout=timeout, allow_init_fallback=False,
                    session_id=new_sid or eff_sid,
                )
        if any(kw in low for kw in MCP_RETRYABLE_KEYWORDS):
            return {
                "outcome": "retryable",
                "reason": redact_secrets(text or "临时冲突或超时", server),
                "sys_on_exhaust": False,
                "session_id": eff_sid,
            }
        return {
            "outcome": "biz_fail",
            "reason": redact_secrets(text or "工具返回业务错误", server),
            "sys_on_exhaust": False,
            "session_id": eff_sid,
        }

    parsed = None
    if isinstance(result.get("structuredContent"), dict):
        parsed = result["structuredContent"]
    elif text:
        try:
            cand = json.loads(text)
            if isinstance(cand, dict):
                parsed = cand
        except ValueError:
            parsed = None
    if isinstance(parsed, dict) and parsed.get("changed") is False:
        return {"outcome": "unchanged", "reason": "", "sys_on_exhaust": False, "session_id": eff_sid}
    return {"outcome": "changed", "reason": "", "sys_on_exhaust": False, "session_id": eff_sid}


def _call_with_retry(server, conversation_id, title, *, timeout=10.0,
                     retry_delay=0.3, allow_init_fallback=False, session_id=None):
    res = mcp_rename_once(
        server, conversation_id, title,
        timeout=timeout, allow_init_fallback=allow_init_fallback, session_id=session_id,
    )
    if res["outcome"] != "retryable":
        return res
    if retry_delay > 0:
        time.sleep(retry_delay)
    res2 = mcp_rename_once(
        server, conversation_id, title,
        timeout=timeout, allow_init_fallback=False, session_id=res.get("session_id") or session_id,
    )
    if res2["outcome"] == "retryable":
        final_outcome = "sys_fail" if res2.get("sys_on_exhaust", res.get("sys_on_exhaust")) else "biz_fail"
        return {
            "outcome": final_outcome,
            "reason": res2["reason"],
            "sys_on_exhaust": res2.get("sys_on_exhaust", True),
            "session_id": res2.get("session_id") or session_id,
        }
    return res2


def execute_renames(writable, transport="auto", workers=4, mcp_config_raw=None, *,
                    wave_size=None, retry_delay=0.3, timeout=10.0):
    """按探针 + 分波并发执行批量改名，任何系统故障精确降级为 pending_tool_calls。"""
    t0 = time.monotonic()
    changed, unchanged, failed, pending_tool_calls = [], [], [], []
    server = find_local_mcp_server(mcp_config_raw) if transport == "auto" else None

    def to_tool_call(item):
        return {"conversationId": item["id"], "title": item["title"]}

    def finish(used):
        return {
            "transport_used": used,
            "total": len(writable),
            "changed": changed,
            "unchanged": unchanged,
            "failed": failed,
            "pending_tool_calls": pending_tool_calls,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
        }

    if not writable:
        return finish("mcp" if (transport == "auto" and server is not None) else "tool_fallback")

    if transport == "tool" or server is None:
        pending_tool_calls.extend(to_tool_call(item) for item in writable)
        return finish("tool_fallback")

    # 第 1 步：单线程探针（允许在此阶段做一次 initialize 兜底并捕获 session_id）
    first = writable[0]
    probe = _call_with_retry(
        server, first["id"], first["title"],
        timeout=timeout, retry_delay=retry_delay, allow_init_fallback=True, session_id=None,
    )
    if probe["outcome"] == "sys_fail":
        pending_tool_calls.extend(to_tool_call(item) for item in writable)
        return finish("tool_fallback")

    session_id = probe.get("session_id")
    if probe["outcome"] == "changed":
        changed.append({"id": first["id"], "title": first["title"]})
    elif probe["outcome"] == "unchanged":
        unchanged.append({"id": first["id"], "title": first["title"]})
    else:
        failed.append({"id": first["id"], "title": first["title"], "reason": probe["reason"]})

    # 第 2 步：分波并发跑剩余项（并发阶段只读 server 与 session_id）
    rest = writable[1:]
    wsize = wave_size if wave_size is not None else max(1, workers * 4)
    idx = 0
    while idx < len(rest):
        wave = rest[idx:idx + wsize]
        idx += len(wave)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(
                    _call_with_retry, server, item["id"], item["title"],
                    timeout=timeout, retry_delay=retry_delay,
                    allow_init_fallback=False, session_id=session_id,
                )
                for item in wave
            ]
            wave_results = [f.result() for f in futs]

        saw_sys_fail = False
        for item, res in zip(wave, wave_results):
            outcome = res["outcome"]
            if outcome == "changed":
                changed.append({"id": item["id"], "title": item["title"]})
            elif outcome == "unchanged":
                unchanged.append({"id": item["id"], "title": item["title"]})
            elif outcome == "sys_fail":
                saw_sys_fail = True
                pending_tool_calls.append(to_tool_call(item))
            else:
                failed.append({"id": item["id"], "title": item["title"], "reason": res["reason"]})
        if saw_sys_fail:
            pending_tool_calls.extend(to_tool_call(item) for item in rest[idx:])
            break

    if not pending_tool_calls:
        used = "mcp"
    elif changed or unchanged or failed:
        used = "mcp+tool_fallback"
    else:
        used = "tool_fallback"
    return finish(used)


# ---------- 体检 ----------

def doctor(con, cfg, rows=None, skipped=(0, 0)):
    _, st = build(con, cfg["ar_days"], cfg["keywords"], cfg["limit"],
                  rows=rows, custom_categories=cfg["custom_categories"])
    print(f"数据库：{DB_PATH}")
    print(f"配置文件：{CONFIG_PATH if os.path.exists(CONFIG_PATH) else '（未创建，使用默认值）'}")
    print(f"生效参数：ar_days={cfg['ar_days']} backup={cfg['backup']} "
          f"backup_keep={cfg['backup_keep']} limit={cfg['limit']}")
    print(f"扫描 {st['total']} 条：不变 {st['unchanged']}｜待命名 {st['pending']}｜"
          f"重算前缀 {st['refresh']}｜HOLD {st['HOLD']}｜异常 {st['error']}｜"
          f"cloud {st['skip_cloud']}｜已归档 {st['skip_archived']}｜已删除 {st['skip_deleted']}")
    if skipped[0] or skipped[1]:
        print(f"已跳过：当前运行会话 {skipped[0]} 条｜其他账号残留记录 {skipped[1]} 条")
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


def write_new_json(path, data):
    """以不可覆盖的排他方式写 UTF-8 JSON 文件。"""
    with open(path, "x", encoding="utf-8") as out:
        json.dump(data, out, ensure_ascii=False, indent=1)
        out.write("\n")


def precheck_new_output_path(path, conflict_path=None):
    """在执行改名之前预校验 --exec-report 路径，避免改完名才因重名/不可写丢报告。"""
    abs_target = os.path.abspath(path)
    real_target = os.path.realpath(path)
    if conflict_path is not None:
        if abs_target == os.path.abspath(conflict_path) or real_target == os.path.realpath(conflict_path):
            sys.exit("--exec-report 不能与 --output 指向同一文件，请指定不同的输出路径。")
    if os.path.exists(abs_target):
        sys.exit(f"--exec-report 目标文件已存在，请换一个未使用的文件名：{abs_target}")
    parent = os.path.dirname(abs_target) or "."
    if not os.path.isdir(parent):
        sys.exit(f"--exec-report 父目录不存在：{parent}")
    if not os.access(parent, os.W_OK):
        sys.exit(f"--exec-report 父目录不可写：{parent}")


def output_json(data, path):
    if path is None:
        print(json.dumps(data, ensure_ascii=False, indent=1))
        return
    try:
        write_new_json(path, data)
    except OSError as e:
        sys.exit(f"无法创建 JSON 输出文件，请检查目录或换一个未使用的文件名：{e}")
    if isinstance(data, list):
        count = f"{len(data)} 条"
    else:
        count = f"可写 {data['writable_count']} 条｜拒绝 {len(data['rejected'])} 条"
    print(f"已写入 {os.path.abspath(path)}（{count}）", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(description="conversation-tidy 候选生成、写入校验与可选批量执行")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--init-config", action="store_true")
    mode.add_argument("--reset-config", action="store_true")
    mode.add_argument("--json", action="store_true")
    mode.add_argument("--doctor", action="store_true")
    mode.add_argument("--validate", metavar="DECISIONS_JSON")
    ap.add_argument("--batch", metavar="PREVIEW_JSON", help="--validate 必填")
    ap.add_argument("--output", metavar="JSON_FILE", help="将预览或校验结果写入新的 UTF-8 文件")
    ap.add_argument("--execute", action="store_true",
                    help="仅与 --validate 同用：校验并快照后立即批量调用官方工具改名，支持自动降级")
    ap.add_argument("--exec-report", metavar="JSON_FILE",
                    help="仅与 --execute 同用：将执行报告写入新的 UTF-8 文件（不覆盖已有文件）")
    ap.add_argument("--transport", choices=("auto", "tool"), default=None,
                    help="仅与 --execute 同用：auto=优先直连本地官方 MCP、失败自动降级（默认）；tool=直接输出 DeferExecuteTool 清单")
    ap.add_argument("--mcp-workers", type=int, default=None,
                    help="仅与 --execute 同用：直连并发线程数，1–8，默认 4")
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
    if args.execute and not args.validate:
        ap.error("--execute 仅可与 --validate 一起使用。")
    if args.execute and args.output is None:
        ap.error("--execute 必须同时提供 --output <校验清单JSON>，避免执行结果与校验输出混在同一 stdout。")
    if args.exec_report is not None and not args.execute:
        ap.error("--exec-report 仅可与 --execute 一起使用。")
    if args.transport is not None and not args.execute:
        ap.error("--transport 仅可与 --execute 一起使用。")
    if args.mcp_workers is not None and not args.execute:
        ap.error("--mcp-workers 仅可与 --execute 一起使用。")
    if args.mcp_workers is not None and not (1 <= args.mcp_workers <= 8):
        ap.error("--mcp-workers 必须是 1–8 的整数。")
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

    transport = args.transport or "auto"
    mcp_workers = 4 if args.mcp_workers is None else args.mcp_workers
    self_sid = (os.environ.get("CODEBUDDY_SESSION_ID") or "").strip() or None

    cfg = load_config()
    for key in ("limit", "ar_days", "backup"):
        value = getattr(args, key)
        if value is not None:
            cfg[key] = value
    if cfg["first_run"]:
        print("[FIRST_RUN] 首次运行：确认参数后写入 config.json 并置 first_run=false。", file=sys.stderr)

    if args.validate:
        if args.execute and args.exec_report is not None:
            precheck_new_output_path(args.exec_report, args.output)
        decisions = load_decisions(args.validate)
        batch = load_batch(args.batch)
        if not decisions:
            print("决策文件里 0 条决策，无需写入。", file=sys.stderr)

    with closing(connect(immutable=args.immutable_snapshot)) as con:
        all_rows = fetch_rows(con)
        excluded_ids, self_count, other_count = compute_exclusions(
            all_rows, fetch_owner_map(con), read_current_account_uid(), self_sid
        )
        visible_rows = [r for r in all_rows if r[0] not in excluded_ids]
        if args.doctor:
            doctor(con, cfg, rows=visible_rows, skipped=(self_count, other_count))
            return
        if args.validate:
            res = validate_decisions(con, decisions, batch, cfg["ar_days"], cfg["keywords"],
                                     rows=visible_rows, custom_categories=cfg["custom_categories"],
                                     self_sid=self_sid)
            if cfg["backup"]:
                try:
                    path = write_backup(res["writable"], visible_rows, cfg["ar_days"],
                                        cfg["backup_keep"], args.backup_dir)
                except (OSError, ValueError) as e:
                    sys.exit(f"[ERROR] 原值快照写入失败，未输出可写清单：{e}")
                if path:
                    print(f"已生成原值快照：{path}", file=sys.stderr)
            output_json(res, args.output)
            if res["rejected"]:
                print(f"[WARN] {len(res['rejected'])} 条被拒绝", file=sys.stderr)
            if args.execute:
                mcp_raw = os.environ.get("CODEBUDDY_MCP_CONFIG") if transport == "auto" else None
                exec_report = execute_renames(
                    res["writable"],
                    transport=transport,
                    workers=mcp_workers,
                    mcp_config_raw=mcp_raw,
                )
                if args.exec_report is not None:
                    try:
                        write_new_json(args.exec_report, exec_report)
                    except OSError as e:
                        print(f"[WARN] 执行报告落盘失败（{e}），改为 stdout 输出，避免丢失执行结果。",
                              file=sys.stderr)
                        print(json.dumps(exec_report, ensure_ascii=False, indent=1))
                else:
                    print(json.dumps(exec_report, ensure_ascii=False, indent=1))
                print(
                    f"执行完成：直连改名 {len(exec_report['changed'])}｜"
                    f"直连已相同 {len(exec_report['unchanged'])}｜"
                    f"失败 {len(exec_report['failed'])}｜"
                    f"待 DeferExecuteTool 补写 {len(exec_report['pending_tool_calls'])}｜"
                    f"通道 {exec_report['transport_used']}｜"
                    f"耗时 {exec_report['elapsed_ms']} ms",
                    file=sys.stderr,
                )
            if self_count or other_count:
                print(f"已跳过：当前运行会话 {self_count} 条｜其他账号残留记录 {other_count} 条",
                      file=sys.stderr)
            return
        out, st = build(con, cfg["ar_days"], cfg["keywords"], cfg["limit"],
                        rows=visible_rows, custom_categories=cfg["custom_categories"])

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
    if self_count or other_count:
        print(f"已跳过：当前运行会话 {self_count} 条｜其他账号残留记录 {other_count} 条",
              file=sys.stderr)


if __name__ == "__main__":
    main()
