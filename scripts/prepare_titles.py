#!/usr/bin/env python3
"""
conversation-tidy 批量预生成标题候选。

只读 workbuddy.db 与会话 jsonl，按规则批量产出「YYMMDD｜类别｜内容」候选，
标记无争议/有争议两类，供 LLM 做最后一轮审核后并发写入。

不写任何数据。任何写操作必须由调用方走官方重命名接口。
"""
import sqlite3, json, glob, os, re, sys, argparse

# WorkBuddy 数据目录：优先环境变量，其次家目录简写，跨用户可移植
WB_HOME = os.environ.get("WORKBUDDY_HOME") or os.path.join(os.path.expanduser("~"), ".workbuddy")
DB = "file:" + os.path.join(WB_HOME, "workbuddy.db") + "?mode=ro"
PROJECTS = os.path.join(WB_HOME, "projects")

# 类别关键词（通用行业/工具词，命中即定；事迹性项目名请按下方说明自行补充）
WORK_KW = ["问询函","尽调","诉讼","定增","募集说明书","并购","重组","控股权","摘牌","退市",
           "IPO","资本运作","投资者关系","招股书","财报","年报","估值","路演","董秘","投融资",
           "标的","尽调清单","备忘录","内核","申报","审核"]
RESEARCH_KW = ["skill","Skill","MCP","连接器","存储分析","运行时","命令行","编辑器","转录",
               "语音模型","抓取","记忆文件","配置目录","垃圾文件","工具","选型","安装","验证",
               "审查","升级","改造","测试","session","会话","重命名","备份","脚本"]
PERSONAL_KW = ["保险","面试","求职","简历","生活","工资","健康","家庭","旅行","网球","健身","娱乐"]
STUDY_KW = ["学习","笔记","课程","框架","资料目录","教程","知识","科普"]

OVER21_SQL = "CASE WHEN julianday('now') - julianday(last_activity_at/1000, 'unixepoch') > 21 THEN 1 ELSE 0 END"


def load_custom_keywords():
    """读取 skill 根目录可选的 keywords.json，合并用户自定义项目名。
    格式：{"工作": ["项目A","项目B"], "个人": [...], "学习": [...], "研究": [...]}
    文件不存在时静默跳过，不影响默认词表。"""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "keywords.json")
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return {k: [str(x) for x in v] for k, v in data.items() if isinstance(v, list)}
    except Exception:
        return {}


def classify(text, title, extra=None):
    extra = extra or {}
    t = (title or "")
    low = t.lower()
    # 工作优先：项目名强特征（含用户自定义）
    for kw in list(extra.get("工作", [])) + WORK_KW:
        if kw.lower() in low:
            return "工作", False
    # 个人
    for kw in list(extra.get("个人", [])) + PERSONAL_KW:
        if kw in t:
            return "个人", False
    # 学习
    for kw in list(extra.get("学习", [])) + STUDY_KW:
        if kw.lower() in low:
            return "学习", False
    # 研究（工具/系统类）
    for kw in list(extra.get("研究", [])) + RESEARCH_KW:
        if kw.lower() in low:
            return "研究", False
    return "研究", True  # 兜底研究，标记争议


def read_head_tail(sid):
    files = glob.glob(os.path.join(PROJECTS, "**", sid + "*.jsonl"), recursive=True)
    if not files:
        return "", ""
    f = files[0]
    msgs = []
    try:
        for line in open(f, encoding="utf-8", errors="replace"):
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
                t = " ".join(str(x.get("text", "")) for x in c if isinstance(x, dict) and isinstance(x.get("text"), str))
            m = re.search(r"<user_query>(.*?)</user_query>", t, re.S)
            if m:
                t = m.group(1)
            t = re.sub(r"<system-reminder.*?</system-reminder>", "", t, flags=re.S).strip()
            t = re.sub(r"^<[^>]+>", "", t).strip()
            if t:
                msgs.append((role, t))
    except Exception:
        return "", ""
    head = msgs[0][1][:120].replace("\n", " ") if msgs else ""
    tail = msgs[-1][1][:150].replace("\n", " ") if msgs else ""
    return head, tail


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args()
    if not os.path.exists(os.path.join(WB_HOME, "workbuddy.db")):
        sys.exit(f"未找到 WorkBuddy 数据库：{os.path.join(WB_HOME, 'workbuddy.db')}\n"
                 f"请确认 WorkBuddy 已安装并至少运行过一次；如数据目录不在默认位置，设置环境变量 WORKBUDDY_HOME 指向实际目录。")
    con = sqlite3.connect(DB, uri=True)
    # 库结构容错：不同 WorkBuddy 版本字段可能缺失，提前给出清晰提示
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(sessions)").fetchall()}
    except sqlite3.DatabaseError as e:
        sys.exit(f"读取 sessions 表失败：{e}\n可能不是有效的 WorkBuddy 数据库，或版本不兼容。")
    need = {"id", "title", "custom_title", "status", "deleted_at", "last_activity_at", "transport"}
    missing = need - cols
    if missing:
        sys.exit(f"数据库表结构不匹配，缺少字段：{', '.join(sorted(missing))}\n"
                 f"当前 WorkBuddy 版本可能与 Skill 不兼容，请勿强行写入。")
    q = f"""
    SELECT id, title, custom_title,
      substr(strftime('%Y%m%d', last_activity_at/1000, 'unixepoch', '+8 hours'), 3) AS ymd,
      {OVER21_SQL} AS over21, transport
    FROM sessions
    WHERE (deleted_at IS NULL OR deleted_at = -1) AND status <> 'archived'
    ORDER BY over21 DESC, last_activity_at DESC
    """
    rows = con.execute(q).fetchall()
    extra_kw = load_custom_keywords()
    out = []
    for rid, title, custom, ymd, over, transport in rows:
        # 幂等跳过：已带 AR｜ 或已符合 YYMMDD｜
        nm = custom or title or ""
        if nm.startswith("AR｜") or re.match(r"^\d{6}｜", nm):
            continue
        if transport == "cloud":
            out.append({"id": rid, "skip": "cloud", "title": title, "ymd": ymd, "ar": bool(over)})
            continue
        head, tail = read_head_tail(rid)
        cat, doubt = classify(head + " " + title, title, extra_kw)
        prefix = "AR｜" if over else ""
        new = f"{prefix}{ymd}｜{cat}｜{title}"
        out.append({
            "id": rid, "ymd": ymd, "ar": bool(over), "category": cat,
            "new_title": new, "old_title": title, "doubt": doubt,
            "head": head, "tail": tail,
        })
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        for r in out:
            if r.get("skip"):
                print(f"SKIP[{r['skip']}] {r['title']}")
                continue
            flag = "?" if r["doubt"] else " "
            print(f"{flag} {r['new_title']}")
    print(f"--- 共 {len(out)} 条，跳过 {sum(1 for r in out if r.get('skip'))}，争议 {sum(1 for r in out if r.get('doubt'))} ---", file=sys.stderr)


if __name__ == "__main__":
    main()
