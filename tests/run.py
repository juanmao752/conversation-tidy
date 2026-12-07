#!/usr/bin/env python3
"""conversation-tidy 阶段 0–2 回归测试。

用法：python tests/run.py        （全部通过则退出码 0）
覆盖：动作合同、格式严格化、日期与 AR、证据三态、jsonl 归属、异常分流、写入校验。
"""
import json, os, shutil, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
SCRIPT = os.path.join(SKILL, "scripts", "prepare_titles.py")
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(SKILL, "scripts"))

import fixture  # noqa: E402
import prepare_titles as pt  # noqa: E402

fails, passes = [], []


def check(name, cond, detail=""):
    (passes if cond else fails).append(name)
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  ← {detail}" if not cond and detail else ""))


def run(root, *args):
    env = dict(os.environ, WORKBUDDY_HOME=os.path.join(root, ".workbuddy"))
    p = subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, text=True, env=env)
    return p


def main():
    root = tempfile.mkdtemp(prefix="ctidy-test-")
    try:
        fixture.build(root)
        env_home = os.path.join(root, ".workbuddy")

        # ---------- 集成：候选生成 ----------
        p = run(root, "--json", "--no-backup")
        check("脚本正常退出", p.returncode == 0, p.stderr[-300:])
        items = json.loads(p.stdout)
        by = {x["id"]: x for x in items}

        def st(sid):
            return by.get(sid, {}).get("status", "<未输出>")

        check("严格合规且日期/AR 一致 → 不输出（unchanged）", "ok-unchanged-0001" not in by)
        check("日期变更 → refresh 且正文原样含｜",
              st("ok-refresh-0002") == "refresh"
              and by["ok-refresh-0002"]["new_title"].endswith("方案｜复盘"))
        check("老化 → refresh 补 AR 前缀",
              by.get("ok-ar-0003", {}).get("new_title", "").startswith("AR｜"))
        check("缺第二段 → HOLD（不冻结、不重包）", st("hold-noseg-0004") == "HOLD")
        check("非法类别 → HOLD", st("hold-badcat-0005") == "HOLD")
        check("前导空格 → 识别为已命名，不产生双前缀",
              "space-ok-0006" not in by)
        check("零宽空格 → 识别为已命名", "zw-ok-0007" not in by)
        check("空标题 → pending", st("empty-title-0008") == "pending")
        check("空标题首尾取自首条用户消息",
              "申报材料" in by.get("empty-title-0008", {}).get("head", ""))
        check("补 AR 后超 200 → error（不截断）", st("long-ar-0009") == "error")
        check("秒级时间戳 → error 且不崩", st("sec-ts-0010") == "error")
        check("NULL 时间 → error 且不崩", st("null-ts-0011") == "error")
        check("NULL status → error（未被静默过滤）", st("null-status-0012") == "error")
        check("未知 status → error", st("weird-status-0013") == "error")
        check("cloud → skip_cloud", st("cloud-0014") == "skip_cloud")
        check("archived → 只计数、不出现在输出", "archived-0015" not in by)
        check("deleted → 不出现在输出", "deleted-0016" not in by)
        check("同前缀但文件属他人 → HOLD 且无 head",
              st("abcdef12-0000-0000-0000-000000000001") == "HOLD"
              and not by.get("abcdef12-0000-0000-0000-000000000001", {}).get("head"))
        check("head 取首条用户消息，不是助手开场",
              by.get("head-user-0019", {}).get("head", "").startswith("问询函回复"))
        check("jsonl 损坏 → 证据非 usable",
              by.get("corrupt-0020", {}).get("evidence") != "usable")

        # ---------- 动作合同 ----------
        contract_ok = all(x["status"] not in ("HOLD", "error", "skip_cloud")
                          or not x.get("new_title") for x in items)
        check("HOLD/error/skip 不产生拟写入项", contract_ok)
        check("pending 不产生拟写入标题",
              all(not x.get("new_title") for x in items if x["status"] == "pending"))

        # ---------- 集成：写入校验 ----------
        good = [x for x in items if x["status"] == "pending"][0]
        refr = [x for x in items if x["status"] == "refresh"][0]
        verdicts = [
            {"id": good["id"], "category": "工作",
             "title": f"{good['ymd']}｜工作｜整理材料"},
            {"id": good["id"], "category": "工作", "title": f"{good['ymd']}｜工作｜重复"},
            {"id": "不存在-0000", "category": "工作", "title": "x｜y｜z"},
            {"id": refr["id"], "category": refr["suggested_category"] or "工作",
             "title": f"{refr['ymd']}｜{refr['suggested_category'] or '工作'}｜被改掉的正文"},
            {"id": by["corrupt-0020"]["id"], "category": "杂项",
             "title": f"{by['corrupt-0020']['ymd']}｜杂项｜x"},
        ]
        dpath = os.path.join(root, "decisions.json")
        with open(dpath, "w", encoding="utf-8") as f:
            json.dump({"decisions": verdicts}, f, ensure_ascii=False)
        p2 = run(root, "--validate", dpath, "--no-backup")
        check("校验入口正常退出", p2.returncode == 0, p2.stderr[-300:])
        res = json.loads(p2.stdout)
        rej = {r["id"] for r in res["rejected"]}
        check("同批次重复 id → 拒绝", good["id"] in rej)
        check("不属于本批次的 id → 拒绝", "不存在-0000" in rej)
        check("非法类别 → 拒绝", any("类别非法" in r["reason"] for r in res["rejected"]))
        check("已定稿项改正文 → 拒绝",
              any("只能改前缀" in r["reason"] for r in res["rejected"]))
        check("合法项进入可写清单",
              sum(1 for w in res["writable"] if w["id"] == good["id"]) == 1)

        # ---------- 单元：AR 边界（固定 now，避免时钟抖动） ----------
        now = 1_800_000_000_000
        base = now - 21 * 86400000
        check("恰好 21 天 → 不标 AR", pt.age_days(base, now) == 21)
        check("21 天减 1 毫秒 → 不标 AR", not (pt.age_days(base + 1, now) > 21))
        check("21 天多 1 毫秒 → 标 AR", pt.age_days(base - 1, now) > 21)

        # ---------- 单元：严格解析 ----------
        check("合法三段通过", pt.parse_strict("261207｜工作｜方案") is not None)
        check("缺段不通过", pt.parse_strict("261207｜阶段验收") is None)
        check("非法类别不通过", pt.parse_strict("261207｜杂项｜x") is None)
        check("空正文不通过", pt.parse_strict("261207｜工作｜ ") is None)
        check("AR 前缀可解析", pt.parse_strict("AR｜261207｜工作｜方案")[0] is True)

        # ---------- 单元：URI 编码 ----------
        special = os.path.join(root, "h#me", "workbuddy.db")
        old = pt.DB_PATH
        try:
            pt.DB_PATH = special
            check("含 # 的路径被编码，不当作片段", "%23" in pt.db_uri())
            check("含 # 的路径仍带 mode=ro", pt.db_uri().endswith("?mode=ro"))
        finally:
            pt.DB_PATH = old
    finally:
        shutil.rmtree(root, ignore_errors=True)

    print(f"\n--- 通过 {len(passes)}，失败 {len(fails)} ---")
    if fails:
        for f in fails:
            print("  ✗", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
