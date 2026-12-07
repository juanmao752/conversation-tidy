#!/usr/bin/env python3
"""conversation-tidy 阶段 0–2 回归测试（含 0–2 复核裁定 S0–S9）。

用法：python tests/run.py        （全部通过则退出码 0）
覆盖：动作合同、格式严格化、日期与 AR、证据三态、jsonl 归属、异常分流、
      批次绑定、重复提交、证据门槛、正文逐字、输入类型、无降级读取。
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


def run(root, *args, home=None):
    env = dict(os.environ, WORKBUDDY_HOME=home or os.path.join(root, ".workbuddy"))
    return subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, text=True, env=env)


def write_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    return path


def main():
    root = tempfile.mkdtemp(prefix="ctidy-test-")
    try:
        fixture.build(root)
        preview = os.path.join(root, "preview.json")

        # ---------- 集成：候选生成 ----------
        p = run(root, "--json", "--no-backup")
        check("脚本正常退出", p.returncode == 0, p.stderr[-300:])
        items = json.loads(p.stdout)
        with open(preview, "w", encoding="utf-8") as f:
            f.write(p.stdout)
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
        check("前导空格 → 识别为已命名，不产生双前缀", "space-ok-0006" not in by)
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
        check("head 取首条用户消息，不是助手开场",
              by.get("head-user-0019", {}).get("head", "").startswith("问询函回复"))
        check("jsonl 损坏 → 证据非 usable",
              by.get("corrupt-0020", {}).get("evidence") != "usable")

        # ---------- S4 归属 ----------
        check("文件名声明他人完整 ID（库内）→ HOLD 且无 head",
              st("abcdef12-0000-0000-0000-000000000001") == "HOLD"
              and not by["abcdef12-0000-0000-0000-000000000001"]["head"])
        check("文件名声明他人完整 ID（库外）→ HOLD 且无 head",
              st("abc00002-0000-0000-0000-000000000028") == "HOLD"
              and not by["abc00002-0000-0000-0000-000000000028"]["head"])
        check("同前缀只剩纯短名 → 两条都 HOLD（不共用同一份正文）",
              st("abc00003-0000-0000-0000-000000000029") == "HOLD"
              and st("abc00003-9999-0000-0000-000000000030") == "HOLD"
              and not by["abc00003-0000-0000-0000-000000000029"]["head"]
              and not by["abc00003-9999-0000-0000-000000000030"]["head"])

        # ---------- S3 证据 ----------
        check("只有助手开场 → evidence 非 usable",
              st("only-asst-0025") == "pending"
              and by["only-asst-0025"]["evidence"] == "parsed"
              and not by["only-asst-0025"]["head"])
        check("无会话文件 → evidence=missing",
              by.get("miss-ev-0026", {}).get("evidence") == "missing")

        # ---------- S6 正文逐字 / 非法日期 ----------
        check("正文零宽与尾空格在 refresh 中原样保留",
              st("zw-body-0021") == "refresh"
              and by["zw-body-0021"]["new_title"].endswith("甲\u200b乙 "))
        check("六位非法日期 → HOLD（不当定稿刷新）", st("bad-date-0022") == "HOLD")

        # ---------- S7 字段类型 ----------
        check("NULL id → error（不崩、整批仍在）",
              by.get(pt.NULL_ID, {}).get("status") == "error" and len(items) > 10)
        check("deleted_at 非法类型 → error（不被当已删除丢弃）",
              st("weird-del-0024") == "error")

        # ---------- S0/S9 动作合同（直接读 CONTRACT 交叉校验） ----------
        mismatch = [x["id"] for x in items
                    if (x.get("new_title") is not None) != pt.CONTRACT[x["status"]]["writable"]]
        check("每种状态的 new_title 有无与 CONTRACT 完全一致", not mismatch, str(mismatch[:3]))

        # ---------- 集成：写入校验 ----------
        good = by["empty-title-0008"]          # 证据可用
        refr = by["ok-refresh-0002"]
        base_title = f"{good['ymd']}｜工作｜整理材料"

        def validate(decisions, batch=preview, name="d.json"):
            dpath = write_json(os.path.join(root, name),
                               decisions if isinstance(decisions, dict) else
                               {"decisions": decisions})
            return run(root, "--validate", dpath, "--batch", batch)

        # S1 前置：缺 --batch 必须拒绝
        d1 = write_json(os.path.join(root, "d_nobatch.json"),
                        {"decisions": [{"id": good["id"], "category": "工作", "title": base_title}]})
        p1 = run(root, "--validate", d1)
        check("--validate 缺 --batch → 非 0 退出并说明",
              p1.returncode != 0 and "--batch" in (p1.stderr + p1.stdout))

        # S1a 批次绑定：限量之外不得写入
        lim = os.path.join(root, "lim.json")
        plim = run(root, "--json", "--no-backup", "--limit", "1")
        with open(lim, "w", encoding="utf-8") as f:
            f.write(plim.stdout)
        lim_ids = {x["id"] for x in json.loads(plim.stdout)}
        outside = [s for s in by if by[s]["status"] == "pending"
                   and by[s]["evidence"] == "usable" and s not in lim_ids][0]
        f_out = f"{by[outside]['ymd']}｜工作｜批次之外的标题"
        r1 = validate({"decisions": [{"id": outside, "category": "工作", "title": f_out}]}, lim, "d_lim.json")
        check("限量之外的条目 → 拒绝（不在预览批次内）",
              json.loads(r1.stdout)["writable"] == []
              and any("不在预览批次内" in x["reason"] for x in json.loads(r1.stdout)["rejected"]),
              r1.stdout[:200])

        # S1b 预览后标题变化 → 拒绝
        alt = os.path.join(root, "altered.json")
        clone = json.loads(json.dumps(items))
        for x in clone:
            if x["id"] == good["id"]:
                x["old_title"] = "被改过的手工标题"
        write_json(alt, clone)
        r2 = validate({"decisions": [{"id": good["id"], "category": "工作", "title": base_title}]}, alt, "d_alt.json")
        check("预览后原标题被改 → 拒绝并提示重新预览",
              any("重新预览" in x["reason"] for x in json.loads(r2.stdout)["rejected"]),
              r2.stdout[:200])

        # S2 重复提交 → 全组拒绝
        r3 = validate({"decisions": [
            {"id": good["id"], "category": "工作", "title": base_title},
            {"id": good["id"], "category": "工作", "title": f"{good['ymd']}｜工作｜第二份"},
        ]}, preview, "d_dup.json")
        res3 = json.loads(r3.stdout)
        check("同一 id 提交两次 → 可写 0 条、拒绝 1 条",
              sum(1 for w in res3["writable"] if w["id"] == good["id"]) == 0
              and sum(1 for x in res3["rejected"] if x["id"] == good["id"]) == 1)

        # S3 证据不足 → 校验层拒绝
        r4 = validate({"decisions": [
            {"id": "only-asst-0025", "category": "工作",
             "title": f"{by['only-asst-0025']['ymd']}｜工作｜编一个"},
            {"id": "miss-ev-0026", "category": "工作",
             "title": f"{by['miss-ev-0026']['ymd']}｜工作｜再编一个"},
        ]}, preview, "d_ev.json")
        res4 = json.loads(r4.stdout)
        check("证据不足的 pending → 校验层拒绝、零写入",
              res4["writable"] == []
              and sum(1 for x in res4["rejected"] if "证据不足" in x["reason"]) == 2,
              r4.stdout[:200])

        # 其余约束
        r5 = validate({"decisions": [
            {"id": "不存在-0000", "category": "工作", "title": base_title},
            {"id": good["id"], "category": "杂项", "title": f"{good['ymd']}｜杂项｜x"},
            {"id": refr["id"], "category": "工作",
             "title": f"{refr['ymd']}｜工作｜被改掉的正文"},
        ]}, preview, "d_misc.json")
        res5 = json.loads(r5.stdout)
        reasons = " | ".join(x["reason"] for x in res5["rejected"])
        check("不属于本批次 id → 拒绝", "不存在-0000" in {x["id"] for x in res5["rejected"]})
        check("非法类别 → 拒绝", "类别非法" in reasons)
        check("已定稿项改正文 → 拒绝", "逐字原样" in reasons)

        # S6b refresh 正文插入零宽 → 拒绝
        r6 = validate({"decisions": [{"id": "zw-body-0021", "category": "工作",
                                      "title": f"{by['zw-body-0021']['ymd']}｜工作｜甲乙"}]},
                      preview, "d_zw.json")
        check("refresh 清洗正文（丢零宽/空格）→ 拒绝",
              json.loads(r6.stdout)["writable"] == [])

        # S8 输入类型
        bad = write_json(os.path.join(root, "d_bad.json"), {"decisions": {"id": good["id"]}})
        p8 = run(root, "--validate", bad, "--batch", preview)
        check("decisions 不是数组 → 非 0 退出（不静默成功）", p8.returncode != 0)
        r9 = validate({"decisions": [{"id": good["id"], "category": "工作", "title": 123}]},
                      preview, "d_type.json")
        check("title 不是字符串 → 该条被拒（不抛异常）",
              r9.returncode == 0
              and any("必须是字符串" in x["reason"] for x in json.loads(r9.stdout)["rejected"]))

        # ---------- S5 无降级读取 ----------
        bad_home = os.path.join(root, "badhome")
        os.makedirs(bad_home, exist_ok=True)
        with open(os.path.join(bad_home, "workbuddy.db"), "w", encoding="utf-8") as f:
            f.write("这不是数据库" * 20)
        p5 = run(root, "--json", "--no-backup", home=bad_home)
        check("库文件损坏 → 非 0 退出，不静默降级读旧状态",
              p5.returncode != 0 and not p5.stdout.strip().startswith("["))

        # ---------- 单元：AR 边界 ----------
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
        check("非法日历日期不通过", pt.parse_strict("261399｜工作｜方案") is None)
        check("正文内部零宽与尾空格被保留",
              pt.parse_strict("261207｜工作｜甲\u200b乙 ")[3] == "甲\u200b乙 ")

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
            print("  FAIL", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
