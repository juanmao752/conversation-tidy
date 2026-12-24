#!/usr/bin/env python3
"""conversation-tidy 阶段 0–2 回归测试（含 0–2 复核裁定 S0–S9）。

用法：python tests/run.py        （全部通过则退出码 0）
覆盖：动作合同、格式严格化、日期与 AR、证据三态、jsonl 归属、异常分流、
      批次绑定、重复提交、证据门槛、正文逐字、输入类型、无降级读取。
"""
import json, os, re, shutil, sqlite3, subprocess, sys, tempfile, threading, time, zipfile
import warnings
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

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


def run(root, *args, home=None, cwd=None, extra_env=None):
    env = dict(os.environ)
    env.pop("CODEBUDDY_SESSION_ID", None)
    env.pop("CODEBUDDY_MCP_CONFIG", None)
    env["WORKBUDDY_HOME"] = home or os.path.join(root, ".workbuddy")
    if extra_env:
        env.update(extra_env)
    script = os.path.join(root, "skill", "scripts", "prepare_titles.py")
    return subprocess.run([sys.executable, script, *args], capture_output=True, encoding="utf-8", env=env, cwd=cwd)


def write_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    return path


def main():
    root = tempfile.mkdtemp(prefix="ctidy-test-")
    try:
        isolated_scripts = os.path.join(root, "skill", "scripts")
        os.makedirs(isolated_scripts)
        shutil.copyfile(SCRIPT, os.path.join(isolated_scripts, "prepare_titles.py"))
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
            return run(root, "--validate", dpath, "--batch", batch, "--no-backup")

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
        reasons = {x["id"]: x["reason"] for x in res5["rejected"]}
        check("三条非法决策各自拒绝且不进入可写清单",
              r5.returncode == 0 and res5["writable"] == [] and len(res5["rejected"]) == 3)
        check("不属于本批次 id → 拒绝", "不在预览批次内" in reasons.get("不存在-0000", ""))
        check("非法类别 → 拒绝", "类别非法" in reasons.get(good["id"], ""))
        check("已定稿项改正文 → 拒绝", "逐字原样" in reasons.get(refr["id"], ""))

        # S6b refresh 正文插入零宽 → 拒绝
        r6 = validate({"decisions": [{"id": "zw-body-0021", "category": "工作",
                                      "title": f"{by['zw-body-0021']['ymd']}｜工作｜甲乙"}]},
                      preview, "d_zw.json")
        check("refresh 清洗正文（丢零宽/空格）→ 拒绝",
              json.loads(r6.stdout)["writable"] == [])

        # S8 输入类型
        bad = write_json(os.path.join(root, "d_bad.json"), {"decisions": {"id": good["id"]}})
        p8 = run(root, "--validate", bad, "--batch", preview)
        check("decisions 不是数组 → 非 0 退出（不静默成功）", p8.returncode != 0 and "decisions 必须是数组" in p8.stderr and not p8.stdout)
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
              p5.returncode != 0 and "无法以只读方式读取数据库" in p5.stderr and not p5.stdout)

        # ---------- 单元：AR 边界 ----------
        now = 1_800_000_000_000
        base = now - 21 * 86400000
        for offset, label, expected in (
            (0, "恰好 21 天 → 不标 AR", False),
            (1, "21 天减 1 毫秒 → 不标 AR", False),
            (-1, "21 天多 1 毫秒 → 标 AR", True),
        ):
            ms = base + offset
            title = f"{pt.ymd_of(ms)}｜工作｜原正文"
            item = pt.plan_row(("ar-boundary", title, None, "completed", "local", None, ms), now, 21, {})
            expected_status = "refresh" if expected else "unchanged"
            check(label, item["ar"] is expected and item["status"] == expected_status
                  and item["new_title"] == ("AR｜" + title if expected else None))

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
        run_boundary_regressions(root)
        run_release_regressions(root)
        run_custom_category_regressions(root)
        run_v240_regressions(root)
    finally:
        shutil.rmtree(root, ignore_errors=True)

    print(f"\n--- 通过 {len(passes)}，失败 {len(fails)} ---")
    if fails:
        for f in fails:
            print("  FAIL", f)
        return 1
    return 0


def run_boundary_regressions(root):
    home = os.path.join(root, "boundary")
    projects = os.path.join(home, "projects")
    os.makedirs(projects)
    db = os.path.join(home, "workbuddy.db")
    c = sqlite3.connect(db)
    c.executescript(fixture.SCHEMA)
    today = datetime.now(fixture.CN).replace(hour=0, minute=0, second=0, microsecond=0)
    stamp = int(today.timestamp() * 1000) + 1
    ymd = today.strftime("%y%m%d")
    yesterday = (today - timedelta(days=1)).strftime("%y%m%d")
    a = "abcdef12-1111-4000-8000-000000000001"
    b = "abcdef12-2222-4000-8000-000000000002"
    pending, refresh, manual, no_text = "pending", "refresh", "manual", "no-text"

    def add(sid, title, custom=None, at=stamp):
        c.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?)",
                  (sid, title, custom, "completed", at, at, None, at, "local"))

    def message(name, text, append=False):
        path = os.path.join(projects, name + ".jsonl")
        with open(path, "a" if append else "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "message", "role": "user", "content": text},
                               ensure_ascii=False) + "\n")

    add(a, "A 的原标题")
    add(b, "B 的原标题")
    add(pending, "自动标题", "手工原标题")
    add(refresh, f"\ufeff{yesterday}｜工作｜甲\u200b乙 ")
    add(manual, f"\u3000{ymd}｜手工两段标题")
    add(no_text, "资料")
    add("future", "390101｜工作｜未来标题")
    add("trailing-newline", f"{yesterday}｜工作｜正文\n")
    c.commit()
    message(a + "-" + b, "归属不明的材料")
    message(pending, "整理申报材料")
    message(manual, "请别改这条")
    message(no_text, "\u200b")
    batch_file = os.path.join(root, "boundary-preview.json")
    decisions_file = os.path.join(root, "boundary-decisions.json")

    def get_preview(*flags):
        res = run(root, "--json", "--no-backup", *flags, home=home)
        assert res.returncode == 0, res.stderr
        return json.loads(res.stdout)

    def validate(items, decisions, *flags):
        write_json(batch_file, items)
        write_json(decisions_file, decisions)
        res = run(root, "--validate", decisions_file, "--batch", batch_file, *flags, home=home)
        return res, json.loads(res.stdout) if res.stdout else None

    def dec(sid, title):
        return {"id": sid, "category": "工作", "title": title}

    preview = get_preview()
    by = {r["id"]: r for r in preview}
    check("双 UUID 不归给任何一条", all(by[x]["status"] == "HOLD" and not by[x]["head"] for x in (a, b)))
    Path(projects, f"{a}-{b}.jsonl").unlink()
    for stem, label, status, head in (
        (a + "a", "UUID 紧跟十六进制字符 → HOLD", "HOLD", ""),
        (a + "-" + a, "同一个 UUID 写两遍 → HOLD", "HOLD", ""),
        (a + "-" + b + "a", "合法 UUID 混有另一个畸形 UUID → HOLD", "HOLD", ""),
        (a + "-backup", "分隔符后的兼容后缀仍正常取证", "pending", "合成证据"),
    ):
        message(stem, "合成证据")
        item = next(r for r in get_preview() if r["id"] == a)
        check(label, item["status"] == status and item["head"] == head and item["tail"] == head)
        Path(projects, stem + ".jsonl").unlink()
    check("全角空格保护手工两段标题", by[manual]["status"] == "HOLD")
    check("未来日期、尾部换行保守 HOLD", all(by[x]["status"] == "HOLD" for x in ("future", "trailing-newline")))
    check("只有零宽字符的用户消息不可用", by[no_text]["evidence"] == "parsed")
    check("限量优先证据可用的 pending；诊断项不占额度",
          [r["id"] for r in get_preview("--limit", "1")
           if r["status"] == "refresh" or r["status"] == "pending" and r["evidence"] == "usable"] == [pending])

    valid = dec(pending, f"{ymd}｜工作｜整理材料")
    exact_refresh = dec(refresh, by[refresh]["new_title"])
    oversize = dec(pending, f"{ymd}｜工作｜" + "甲" * 191)
    no_evidence = dec(no_text, f"{ymd}｜工作｜无证据")
    res, verdict = validate(preview, [oversize, exact_refresh, no_evidence], "--no-backup")
    assert res.returncode == 0, res.stderr
    check("最终候选超长、缺证据各拒一次",
          {r["id"] for r in verdict["rejected"]} == {pending, no_text}
          and any("201 > 200" in r["reason"] for r in verdict["rejected"]))

    # 模拟调用方，仅消费校验返回的 writable。
    calls = [(r["id"], r["title"]) for r in verdict["writable"]]
    check("模拟改名只调用通过项；BOM 历史标题原样刷新含正文尾空格",
          calls == [(refresh, f"{ymd}｜工作｜甲\u200b乙 ")])
    message(pending, "事项改为课程练习", append=True)
    _, verdict = validate(preview, [valid], "--no-backup")
    check("同日尾部证据变化（数据库未变化）拒绝旧决策",
          not verdict["writable"] and "首尾证据" in verdict["rejected"][0]["reason"])
    current = get_preview()
    c.execute("UPDATE sessions SET last_activity_at=? WHERE id=?", (stamp + 1, pending))
    c.commit()
    res, verdict = validate(current, [valid], "--no-backup")
    check("同日活跃时间变化拒绝旧决策",
          res.returncode == 0 and verdict["writable"] == []
          and [(r["id"], r["reason"]) for r in verdict["rejected"]]
          == [(pending, "首尾证据或活跃时间在预览之后变化，请重新预览")])

    current = get_preview()
    result, verdict = validate(current, [valid, exact_refresh, no_evidence])
    assert result.returncode == 0, result.stderr
    snap_dir = os.path.join(root, "skill", "backups")
    first, = os.listdir(snap_dir)
    with open(os.path.join(snap_dir, first), encoding="utf-8") as f:
        snap = json.load(f)
    check("快照只覆盖可写项，原始 title/custom_title 独立保存",
          {r["id"] for r in snap["items"]} == {pending, refresh}
          and snap["items"][0]["title"] == "自动标题"
          and snap["items"][0]["custom_title"] == "手工原标题")
    result, _ = validate(current, [valid])
    check("重复快照不会覆盖第一份", result.returncode == 0 and len(os.listdir(snap_dir)) == 2)
    denied_dir = os.path.join(root, "not-directory")
    with open(denied_dir, "w", encoding="utf-8") as f:
        f.write("占用目标目录路径")
    result, verdict = validate(current, [valid], "--backup-dir", denied_dir)
    check("快照无法写入时不返回可写清单",
          result.returncode != 0 and verdict is None and "原值快照写入失败" in result.stderr)

    output_path = os.path.join(root, "direct-preview.json")
    res = run(root, "--json", "--output", output_path, home=home)
    with open(output_path, encoding="utf-8") as f:
        direct = json.load(f)
    check("跨平台 --output 生成 UTF-8 预览且不打印候选正文",
          res.returncode == 0 and not res.stdout and direct == current)
    repeat = run(root, "--json", "--output", output_path, home=home)
    check("--output 不覆盖已有文件", repeat.returncode != 0)
    config_path = os.path.join(root, "skill", "config.json")
    write_json(config_path, {"backup": "false", "ar_days": -1, "first_run": False,
                             "keywords": {"研究": "不合法"}})
    result, verdict = validate(current, [valid])
    check("坏配置告警，字符串 false 不开启快照",
          result.returncode == 0 and verdict["writable_count"] == 1
          and "[WARN]" in result.stderr and len(os.listdir(snap_dir)) == 2)
    res, verdict = validate([{**current[0], "status": []}], [valid], "--no-backup")
    check("坏批次类型报清楚而非崩溃",
          res.returncode != 0 and verdict is None and "预览批次第 1 条" in res.stderr
          and "Traceback" not in res.stderr)
    res, verdict = validate(current, [valid], "--limit", "1")
    check("校验不接受被静默忽略的 --limit", res.returncode != 0 and verdict is None)
    res, verdict = validate(current, [valid], "--immutable-snapshot")
    check("immutable 快照不能做写入校验", res.returncode != 0 and verdict is None)
    res = run(root, "--json", "--immutable-snapshot", home=home)
    check("immutable 快照不能生成可用于校验的预览", res.returncode != 0 and not res.stdout)

    c.execute("UPDATE sessions SET custom_title=? WHERE id=?", ("新的手工标题", pending))
    c.commit()
    res, verdict = validate(current, [valid], "--no-backup")
    check("预览后 SQLite 原标题被改 → 拒绝并提示重新预览",
          res.returncode == 0 and verdict["writable"] == []
          and [(r["id"], r["reason"]) for r in verdict["rejected"]]
          == [(pending, "原标题在预览之后发生变化，请重新预览")])

    c.execute("PRAGMA journal_mode=wal").fetchone()
    c.execute("UPDATE sessions SET title=? WHERE id=?", ("WAL 最新标题", a))
    c.commit()
    c.execute("BEGIN IMMEDIATE")
    c.execute("UPDATE sessions SET title=? WHERE id=?", ("未提交标题", a))
    latest = get_preview()
    check("WAL 活跃写事务期间读取已提交值",
          next(r for r in latest if r["id"] == a)["old_title"] == "WAL 最新标题")
    suffix_paths = [db + suffix for suffix in ("-wal", "-shm")]
    if os.name != "nt" and all(os.path.exists(path) for path in suffix_paths):
        try:
            for path in suffix_paths:
                os.chmod(path, 0)
            if not any(os.access(path, os.R_OK) for path in suffix_paths):
                res = run(root, "--json", "--no-backup", home=home)
                check("WAL 不可读时不给过时候选", res.returncode != 0 and not res.stdout)
        finally:
            for path in suffix_paths:
                os.chmod(path, 0o600)
    c.close()


def run_release_regressions(root):
    source = Path(SKILL)
    release = Path(root) / "release-fixture" / "conversation-tidy"
    allowed = {".gitignore", "LICENSE", "README.md", "SKILL.md",
               "config.example.json", "scripts/prepare_titles.py"}
    artifacts = {"preview.json", "decisions-staged.json", "verdict-2.json"}
    for name in allowed:
        dst = release / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, dst)
    for name in artifacts:
        write_json(release / name, {"sample": "仅为伪造的会话材料"})
    for name in ("config.json", "backups/snapshot.json", "tests/fixture.json"):
        dst = release / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        write_json(dst, {"sample": "仅为伪造的会话材料"})
    subprocess.run(["git", "init", "-q", "."], cwd=release, check=True, capture_output=True)

    packer = source / "scripts" / "pack.py"
    packaged = False
    shutil.copyfile(packer, release / "scripts" / "pack.py")
    proc = subprocess.run([sys.executable, "-B", str(release / "scripts" / "pack.py")],
                          cwd=root, capture_output=True, encoding="utf-8")
    version = re.search(r"^version: (.+)$",
                        (release / "SKILL.md").read_text(encoding="utf-8"), re.M)[1]
    archive = release / "dist" / f"conversation-tidy-{version}.zip"
    expected = sorted(f"conversation-tidy/{name}" for name in allowed)
    if proc.returncode == 0 and archive.is_file():
        with zipfile.ZipFile(archive) as z:
            packaged = (sorted(z.namelist()) == expected and z.testzip() is None
                        and "未纳入" in proc.stdout)
    check("T1 独立打包入口只纳入 6 个白名单文件", packaged,
          proc.stderr or "未生成精确白名单")
    bad = Path(root) / "invalid-archive.zip"
    for label, entries in (
        ("含额外预览文件", expected + ["conversation-tidy/preview.json"]),
        ("含重复白名单文件", expected + [expected[0]]),
        ("缺少白名单文件", expected[1:]),
    ):
        with warnings.catch_warnings(), zipfile.ZipFile(bad, "w") as z:
            warnings.filterwarnings("ignore", message="Duplicate name: ", category=UserWarning)
            for entry in entries:
                z.writestr(entry, "合成测试条目")
        result = subprocess.run(
            [sys.executable, "-B", "-c",
             "from pack import verify_archive; verify_archive(__import__('sys').argv[1])",
             str(bad)], cwd=release / "scripts", capture_output=True, encoding="utf-8")
        check(f"T1 归档{label} → 校验拒绝",
              result.returncode != 0 and "ZIP 条目不符合白名单" in result.stderr)

    docs = [(source / name).read_text(encoding="utf-8") for name in ("README.md", "SKILL.md")]
    bare_path = re.compile(r"""(?:--output|--batch|--validate)\s+["']?(?:preview|verdict|decisions)[\w.-]*\.json""")
    check("T1 两份文档使用显式临时目录并给出打包命令",
          all(not bare_path.search(doc) and "python scripts/pack.py" in doc for doc in docs),
          "旧文档有裸运行文件名或未给出独立打包命令")

    result = subprocess.run(["git", "check-ignore", "--no-index", "--",
                             *sorted(artifacts), "config.example.json"], cwd=release,
                            capture_output=True, encoding="utf-8")
    check("T2 三类运行 JSON 被忽略，配置模板仍可跟踪",
          set(result.stdout.splitlines()) == artifacts,
          f"旧规则仅匹配 {len(result.stdout.splitlines())} 个测试路径")

    real_root = os.path.realpath(root)
    preview_name = "release-preview.json"
    preview_abs = os.path.join(real_root, preview_name)
    result = run(root, "--json", "--output", preview_name, cwd=real_root)
    with open(preview_abs, encoding="utf-8") as f:
        entries = json.load(f)
    check("T3 预览回执在 stderr，含绝对路径和条数、不含会话证据",
          result.returncode == 0 and not result.stdout
          and f"已写入 {preview_abs}（{len(entries)} 条）" in result.stderr
          and "问询函回复" not in result.stderr and "替某项目X" not in result.stderr,
          "旧版写成文件后没有预览回执")
    candidate = next(x for x in entries if x["id"] == "empty-title-0008")
    decisions = write_json(os.path.join(real_root, "release-decisions.json"), {"decisions": [
        {"id": candidate["id"], "category": "工作", "title": f"{candidate['ymd']}｜工作｜哨兵正文"},
        {"id": "批次外", "category": "工作", "title": f"{candidate['ymd']}｜工作｜哨兵正文"},
    ]})
    verdict_name = "release-verdict.json"
    verdict_abs = os.path.join(real_root, verdict_name)
    result = run(root, "--validate", decisions, "--batch", preview_name, "--no-backup", "--output", verdict_name, cwd=real_root)
    with open(verdict_abs, encoding="utf-8") as f:
        outcome = json.load(f)
    check("T3 校验回执含绝对路径和可写、拒绝数，不含标题",
          result.returncode == 0 and not result.stdout and "哨兵正文" not in result.stderr
          and outcome["writable_count"] == 1 and len(outcome["rejected"]) == 1
          and f"已写入 {verdict_abs}（可写 1 条｜拒绝 1 条）" in result.stderr,
          "旧版只有已有拒绝告警，没有校验回执")

    home = Path(root) / "naming-fixture"
    projects = home / "projects"
    subagents = projects / "subagents"
    subagents.mkdir(parents=True)
    sid = "abcdef12-0000-0000-0000-000000000001"
    conn = sqlite3.connect(home / "workbuddy.db")
    now = int(time.time() * 1000)
    conn.execute(fixture.SCHEMA)
    conn.execute("INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?)",
                 (sid, "普通标题", None, "completed", now, now, None, now, "local"))
    conn.commit()
    conn.close()
    for path in (projects / "abcdef12.jsonl", subagents / "01234567-0000-0000-0000-000000000001.jsonl",
                 projects / "01234567-0000-0000-0000-000000000002-backup.jsonl"):
        path.write_text("{}\n", encoding="utf-8")
    result = run(root, "--doctor", home=str(home))
    check("T4 体检区分完整名、短名和其他，覆盖 subagents 并提醒短名仍 HOLD",
          result.returncode == 0
          and "JSONL 命名：完整 UUID 1｜前 8 位短名 1｜其他 1" in result.stdout
          and "[WARN] 短名文件不会被采用" in result.stdout and "HOLD 1" in result.stdout,
          "旧版只报告 JSONL 归属不明和 HOLD")
    (projects / "abcdef12.jsonl").unlink()
    result = run(root, "--doctor", home=str(home))
    check("T4 没有短名时仍给分布，但不发短名告警",
          result.returncode == 0
          and "JSONL 命名：完整 UUID 1｜前 8 位短名 0｜其他 1" in result.stdout
          and "[WARN] 短名文件不会被采用" not in result.stdout,
          "旧版没有无短名时的分布行")


def run_custom_category_regressions(root):
    home = Path(root, ".workbuddy")
    config = Path(root, "skill", "config.json")
    batch = Path(root, "category-preview.json")
    decisions = Path(root, "category-decisions.json")
    pending = "empty-title-0008"
    old = "ok-refresh-0002"
    custom = {"name": "写作", "description": "面向发布的内容创作"}
    name = custom["name"]
    evidence = home / "projects" / "ws1" / (pending + ".jsonl")
    evidence.write_text(json.dumps({"type": "message", "role": "user", "content": "合成写作事项"})
                        + "\n", encoding="utf-8")

    def preview():
        result = run(root, "--json")
        assert result.returncode == 0, result.stderr
        items = json.loads(result.stdout)
        write_json(batch, items)
        return {item["id"]: item for item in items}

    def validate(proposals):
        write_json(decisions, proposals)
        result = run(root, "--validate", str(decisions), "--batch", str(batch), "--no-backup")
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    write_json(config, {"keywords": {name: ["写作事项"]}, "custom_categories": [custom]})
    candidate = preview()[pending]
    title = f"{candidate['ymd']}｜{name}｜合成标题"
    proposed = {"id": pending, "category": name, "title": title}
    check("自定义类别默认启用，可给关键词提示并通过新标题校验",
          candidate["suggested_category"] == name
          and validate([proposed])["writable_count"] == 1)

    retired = {**custom, "enabled": False}
    replacement = {**custom, "name": "内容创作"}
    categories = [retired, replacement]
    write_json(config, {"custom_categories": categories, "keywords": {name: ["写作事项"]}})
    verdict = validate([proposed])
    check("预览后停用类别，新标题被拒绝",
          verdict["writable"] == []
          and [(item["id"], "已停用" in item["reason"]) for item in verdict["rejected"]] == [(pending, True)])

    historical = f"{fixture.ymd(5)}｜{name}｜正文｜保留尾空格 "
    conn = sqlite3.connect(home / "workbuddy.db")
    with conn:
        conn.execute("UPDATE sessions SET custom_title=? WHERE id=?", (historical, old))
    conn.close()
    items = preview()
    refresh = {"id": old, "category": name, "title": f"{items[old]['ymd']}｜{name}｜正文｜保留尾空格 "}
    verdict = validate([refresh])
    check("已停用类别不再提示，历史标题逐字刷新并通过校验",
          items[pending]["suggested_category"] != name and items[old]["status"] == "refresh"
          and items[old]["new_title"] == refresh["title"]
          and verdict["writable"] == [{"id": old, "title": refresh["title"], "status": "refresh"}])
    renamed = {**proposed, "category": "内容创作", "title": f"{candidate['ymd']}｜内容创作｜合成标题"}
    check("改名后新标题可使用新类别",
          validate([renamed])["writable_count"] == 1)
    reset = run(root, "--reset-config")
    check("重置配置保留自定义类别及停用状态",
          reset.returncode == 0 and json.loads(config.read_text(encoding="utf-8"))["custom_categories"] == categories)
    write_json(config, {"custom_categories": []})
    check("误删类别后历史标题进入 HOLD，旧刷新决策被拒绝",
          validate([refresh])["writable"] == [] and preview()[old]["status"] == "HOLD")

    write_json(config, {"custom_categories": [
        custom, retired, {**custom, "name": "工作"}, {**custom, "name": "甲｜乙"},
        {**custom, "name": "坏开关", "enabled": "false"},
    ]})
    result = run(root, "--json")
    check("重名、内置冲突、非法分隔符和非布尔开关分别告警",
          result.returncode == 0 and result.stderr.count("无效或重名，已忽略") == 5
          and next(item for item in json.loads(result.stdout) if item["id"] == old)["status"] == "HOLD")


def _start_fake_mcp(handler_fn):
    """在 127.0.0.1 临时端口起真实 HTTP 服务，返回 (server, url, thread, req_log)。"""
    req_log = []
    log_lock = threading.Lock()

    class FakeMCPHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = raw
            with log_lock:
                req_log.append({
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "payload": payload,
                })
                idx = len(req_log) - 1
            status, headers, body = handler_fn(idx, self.path, dict(self.headers), payload)
            data = body.encode("utf-8") if isinstance(body, str) else json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            if "Content-Type" not in headers:
                self.send_header("Content-Type", "application/json")
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = HTTPServer(("127.0.0.1", 0), FakeMCPHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}/mcp", t, req_log


def _stop_fake_mcp(srv, thread):
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=2)


def _ok_rpc(req_id, changed=True, extra_obj=None):
    inner = extra_obj if extra_obj is not None else {"changed": changed}
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "content": [{"type": "text", "text": json.dumps(inner, ensure_ascii=False)}],
            "isError": False,
        },
    }


def _err_rpc(req_id, text):
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "content": [{"type": "text", "text": text}],
            "isError": True,
        },
    }


def _reconcile_ok(report, writable):
    ids = [
        *[x["id"] for x in report["changed"]],
        *[x["id"] for x in report["unchanged"]],
        *[x["id"] for x in report["failed"]],
        *[x["conversationId"] for x in report["pending_tool_calls"]],
    ]
    return (
        report["total"] == len(writable)
        and len(ids) == len(writable)
        and set(ids) == {w["id"] for w in writable}
    )


def run_v240_regressions(root):
    now_ms = int(time.time() * 1000)
    ymd_now = pt.ymd_of(now_ms)
    ymd_old = pt.ymd_of(now_ms - 5 * 86400000)
    ymd_ar = pt.ymd_of(now_ms - 40 * 86400000)

    def mk_row(sid, title, ms=now_ms, custom=None, status="completed", transport="local", deleted=None):
        return (sid, title, custom, status, transport, deleted, ms)

    # 构造带 usable 证据的隔离 HOME（供纯函数 validate_decisions 复用）
    v_home = Path(root) / "v240-pure"
    v_proj = v_home / "projects" / "ws"
    v_proj.mkdir(parents=True, exist_ok=True)
    id_p1 = "a1b2c3d4-0001-4000-8000-000000000001"
    id_p2 = "a1b2c3d4-0002-4000-8000-000000000002"
    id_ar = "b2c3d4e5-0003-4000-8000-000000000003"
    id_rf = "c3d4e5f6-0004-4000-8000-000000000004"
    id_self = "d4e5f607-0005-4000-8000-000000000005"
    for sid in (id_p1, id_p2, id_ar, id_self):
        (v_proj / f"{sid}.jsonl").write_text(
            json.dumps({"type": "message", "role": "user", "content": "合成项目需求"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    old_proj = pt.PROJECTS
    try:
        pt.PROJECTS = str(v_proj.parent)
        fake_rows = [
            mk_row(id_p1, "原标题1"),
            mk_row(id_p2, "原标题2"),
            mk_row(id_ar, "超期原标题", ms=now_ms - 40 * 86400000),
            mk_row(id_rf, f"{ymd_old}｜工作｜既有｜正文"),
            mk_row(id_self, "当前运行会话"),
        ]
        items, _ = pt.build(None, 21, {}, rows=fake_rows)
        batch = {x["id"]: x for x in items if x["status"] in pt.VALIDATABLE}

        def val(decs, self_sid=None, custom_cats=()):
            if self_sid is not None:
                return pt.validate_decisions(None, decs, batch, 21, {}, rows=fake_rows,
                                             custom_categories=custom_cats, self_sid=self_sid)
            return pt.validate_decisions(None, decs, batch, 21, {}, rows=fake_rows,
                                         custom_categories=custom_cats)

        # N1 旧格式回归
        r1 = val([{"id": id_p1, "category": "工作", "title": f"{ymd_now}｜工作｜旧格式测试"}])
        check("N1 旧格式 {id, category, title} 回归通过",
              r1["writable"] == [{"id": id_p1, "title": f"{ymd_now}｜工作｜旧格式测试", "status": "pending"}])

        # N2 新 body 格式（普通 & AR）
        r2 = val([
            {"id": id_p1, "category": "工作", "body": "某项目定增立项"},
            {"id": id_ar, "category": "研究", "body": "脚本整理"},
        ])
        check("N2 新 body 格式自动拼接日期与 AR 前缀",
              r2["writable"] == [
                  {"id": id_p1, "title": f"{ymd_now}｜工作｜某项目定增立项", "status": "pending"},
                  {"id": id_ar, "title": f"AR｜{ymd_ar}｜研究｜脚本整理", "status": "pending"},
              ], str(r2))

        # N3 refresh 极简短前缀
        r3 = val([{"id": "c3d4e5f6"}])
        check("N3 refresh 极简短前缀自动沿用 suggested_category 与 new_title",
              r3["writable"] == [{"id": id_rf, "title": f"{ymd_now}｜工作｜既有｜正文", "status": "refresh"}],
              str(r3))

        # N4 短前缀歧义 / 过短 / 0 命中 / 非 hex 串兼容旧口径
        r4 = val([
            {"id": "a1b2c3d4", "category": "工作", "body": "撞车"},
            {"id": "b2c", "category": "工作", "body": "太短"},
            {"id": "deadbeef", "category": "工作", "body": "不存在"},
            {"id": "不存在-0000", "category": "工作", "title": f"{ymd_now}｜工作｜非hex"},
        ])
        r4_map = {x["id"]: x["reason"] for x in r4["rejected"]}
        check("N4 短前缀歧义拒绝、过短拒绝、未命中拒绝、非 hex 串保旧口径",
              r4["writable"] == []
              and "不唯一" in r4_map.get("a1b2c3d4", "")
              and "过短" in r4_map.get("b2c", "")
              and "未命中" in r4_map.get("deadbeef", "")
              and "不在预览批次内" in r4_map.get("不存在-0000", ""),
              str(r4))

        # N5 展开前全量解析后的重复整组拒绝（含合法 + 非法 body 混用）
        r5a = val([
            {"id": id_ar, "category": "研究", "body": "一条"},
            {"id": "b2c3d4e5", "category": "研究", "body": "二条"},
        ])
        r5b = val([
            {"id": id_ar, "category": "研究", "body": "合法正文"},
            {"id": "b2c3d4e5", "category": "研究", "body": ""},
        ])
        check("N5 完整 UUID+短前缀重复、合法+非法 body 重复均整组拒绝",
              r5a["writable"] == [] and len(r5a["rejected"]) == 1 and "重复" in r5a["rejected"][0]["reason"]
              and r5b["writable"] == [] and len(r5b["rejected"]) == 1 and "重复" in r5b["rejected"][0]["reason"],
              f"{r5a} | {r5b}")

        # N6 body 非法输入、title/body 同填拒绝、含｜通过、旧 title 含 U+2028 拒绝
        r6_bad = val([
            {"id": id_p1, "category": "工作", "body": ""},
            {"id": id_p2, "category": "工作", "body": " 前后空格"},
            {"id": id_ar, "category": "工作", "body": "含\u2028分隔符"},
        ])
        r6_bad2 = val([
            {"id": id_p1, "category": "工作", "body": "含\n换行"},
            {"id": id_p2, "category": "工作", "title": f"{ymd_now}｜工作｜甲", "body": "乙"},
            {"id": id_ar, "category": "工作", "title": f"{ymd_ar}｜工作｜旧\u2028分隔"},
        ])
        r6_bad3 = val([
            {"id": id_p1, "category": "工作", "body": 123},
            {"id": id_p2, "category": 123, "body": "正文"},
        ])
        r6_ok = val([{"id": id_p1, "category": "工作", "body": "甲｜乙"}])
        check("N6 非法 body/分隔符/同填拒绝，正文含全角｜通过",
              r6_bad["writable"] == [] and len(r6_bad["rejected"]) == 3
              and r6_bad2["writable"] == [] and len(r6_bad2["rejected"]) == 3
              and r6_bad3["writable"] == [] and len(r6_bad3["rejected"]) == 2
              and r6_ok["writable"] == [{"id": id_p1, "title": f"{ymd_now}｜工作｜甲｜乙", "status": "pending"}],
              f"{r6_bad} | {r6_bad2} | {r6_ok}")

        # N7 UTF-16 长度边界（非 AR 前缀 10 码元，AR 前缀 13 码元）
        r7_ok = val([
            {"id": id_p1, "category": "工作", "body": "😀" * 95},          # 10 + 190 = 200
            {"id": id_p2, "category": "工作", "body": "汉" * 190},          # 10 + 190 = 200
            {"id": id_ar, "category": "工作", "body": "汉" * 187},          # 13 + 187 = 200
        ])
        r7_over = val([
            {"id": id_p1, "category": "工作", "body": "😀" * 95 + "汉"},    # 201 UTF-16 码元
            {"id": id_ar, "category": "工作", "body": "汉" * 188},          # 201
        ])
        check("N7 UTF-16 长度精确卡 200 边界（95 emoji 通过、95 emoji+1 汉字拒为 201 > 200）",
              len(r7_ok["writable"]) == 3
              and r7_over["writable"] == []
              and all("201 > 200" in x["reason"] for x in r7_over["rejected"]),
              f"{r7_ok} | {r7_over}")

        # N9 validate_decisions 自会话兜底（含大小写与短前缀）
        try:
            r9 = val([
                {"id": id_self.upper(), "category": "研究", "body": "自会话"},
                {"id": id_p1, "category": "工作", "body": "正常项"},
            ], self_sid=id_self)
            r9_short = val([{"id": "d4e5f607", "category": "研究", "body": "自会话"}], self_sid=id_self)
            check("N9 validate_decisions 自会话兜底拦截（大小写与短前缀）",
                  len(r9["writable"]) == 1 and r9["writable"][0]["id"] == id_p1
                  and len(r9["rejected"]) == 1 and "当前运行会话" in r9["rejected"][0]["reason"]
                  and r9_short["writable"] == [] and "当前运行会话" in r9_short["rejected"][0]["reason"],
                  f"{r9} | {r9_short}")
        except TypeError as e:
            check("N9 validate_decisions 自会话兜底拦截（大小写与短前缀）", False, str(e))
    finally:
        pt.PROJECTS = old_proj

    # N8 & N10 compute_exclusions 自会话 + owner 过滤三重安全前提
    if hasattr(pt, "compute_exclusions"):
        ex_rows = [mk_row("SELF-1", "s"), mk_row("MINE-1", "m"), mk_row("OTHER-1", "o"), mk_row("EMPTY-1", "e"), mk_row("NONE-1", "n")]
        omap = {"SELF-1": "uid-a", "MINE-1": "uid-a", "OTHER-1": "uid-b", "EMPTY-1": "", "NONE-1": None}
        ex_all, sc, oc = pt.compute_exclusions(ex_rows, omap, "uid-a", self_sid="self-1")
        ex_nouid, _, _ = pt.compute_exclusions(ex_rows, omap, None, self_sid=None)
        ex_zero, _, _ = pt.compute_exclusions(ex_rows, omap, "uid-missing", self_sid=None)
        ex_nomap, _, _ = pt.compute_exclusions(ex_rows, None, "uid-a", self_sid=None)
        check("N8 compute_exclusions 自会话大小写不敏感排除", ex_all == {"SELF-1", "OTHER-1"} and sc == 1 and oc == 1,
              str((ex_all, sc, oc)))
        check("N10 owner 过滤三重安全前提（空/None 保留、缺 uid/0 命中/无映射均不过滤）",
              ex_nouid == set() and ex_zero == set() and ex_nomap == set()
              and "EMPTY-1" not in ex_all and "NONE-1" not in ex_all,
              str((ex_nouid, ex_zero, ex_nomap, ex_all)))
    else:
        check("N8 compute_exclusions 自会话大小写不敏感排除", False, "缺少 compute_exclusions")
        check("N10 owner 过滤三重安全前提（空/None 保留、缺 uid/0 命中/无映射均不过滤）", False, "缺少 compute_exclusions")

    # N11–N19 直连 MCP 探测与状态机
    if hasattr(pt, "find_local_mcp_server") and hasattr(pt, "execute_renames"):
        tok_b = "Bearer SECRET_BEARER_abc123xyz999"
        tok_c = "SECRET_CTX_987654321_very_long_envelope"
        hdr_ok = {"Authorization": tok_b, "X-WorkBuddy-MCP-Context": tok_c}

        # N11 候选发现与 connector-proxy 优先
        cfg_alt = json.dumps({"mcpServers": {"my-proxy": {"url": "http://127.0.0.1:9001/mcp", "headers": hdr_ok}}})
        cfg_pri = json.dumps({"mcpServers": {
            "other": {"url": "http://127.0.0.1:9002/mcp", "headers": hdr_ok},
            "connector-proxy": {"url": "http://127.0.0.1:9003/mcp", "headers": hdr_ok},
        }})
        check("N11 find_local_mcp_server 支持非默认 key 并优先 connector-proxy",
              (pt.find_local_mcp_server(cfg_alt) or {}).get("port") == 9001
              and (pt.find_local_mcp_server(cfg_pri) or {}).get("port") == 9003)

        # N12 非回环 / 缺 header 拒绝且 0 请求
        bad_cfgs = [
            json.dumps({"mcpServers": {"x": {"url": "http://example.com/mcp", "headers": hdr_ok}}}),
            json.dumps({"mcpServers": {"x": {"url": "http://10.0.0.5/mcp", "headers": hdr_ok}}}),
            json.dumps({"mcpServers": {"x": {"url": "https://127.0.0.1.evil.com/mcp", "headers": hdr_ok}}}),
            json.dumps({"mcpServers": {"x": {"url": "http://127.0.0.1:8080/mcp", "headers": {"Authorization": tok_b}}}}),
        ]
        sample_w = [{"id": "s1", "title": "261224｜工作｜A"}, {"id": "s2", "title": "261224｜工作｜B"}, {"id": "s3", "title": "261224｜工作｜C"}]
        n12_ok = all(pt.find_local_mcp_server(c) is None for c in bad_cfgs)
        n12_rep = pt.execute_renames(sample_w, transport="auto", workers=2, mcp_config_raw=bad_cfgs[0], retry_delay=0.0)
        check("N12 非回环地址与缺 header 拒绝并整批回退工具调用",
              n12_ok and n12_rep["transport_used"] == "tool_fallback" and _reconcile_ok(n12_rep, sample_w))

        # N13 真实本地 HTTPServer 直连成功 + SSE（多行 data）+ 无 changed 键兜底
        def h_n13(idx, path, headers, payload):
            cid = payload["params"]["arguments"]["conversationId"]
            if cid == "s1":
                return 200, {}, _ok_rpc(payload["id"], changed=True)
            if cid == "s2":
                sse = "event: message\ndata: " + json.dumps(_ok_rpc(payload["id"], changed=False), ensure_ascii=False) + "\n\n"
                return 200, {"Content-Type": "text/event-stream"}, sse
            return 200, {}, _ok_rpc(payload["id"], extra_obj={"ok": True})

        srv, url, th, log = _start_fake_mcp(h_n13)
        try:
            mcp_cfg = json.dumps({"mcpServers": {"connector-proxy": {"url": url, "headers": hdr_ok}}})
            rep = pt.execute_renames(sample_w, transport="auto", workers=2, mcp_config_raw=mcp_cfg, retry_delay=0.0)
            check("N13 直连成功（含 SSE 与无 changed 键兜底）及参数/鉴权透传",
                  rep["transport_used"] == "mcp"
                  and [x["id"] for x in rep["changed"]] == ["s1", "s3"]
                  and [x["id"] for x in rep["unchanged"]] == ["s2"]
                  and _reconcile_ok(rep, sample_w)
                  and all(r["payload"]["method"] == "tools/call"
                          and r["payload"]["params"]["name"] == "workbuddy_app_set_conversation_title"
                          and r["headers"].get("authorization") == tok_b for r in log),
                  str(rep))
        finally:
            _stop_fake_mcp(srv, th)

        # N14 探针 401 / tool not found / HTTP 404 / 非 JSON 均整批降级且只打 1 次
        n14_cases = [
            lambda i, p, h, pl: (401, {}, {"error": "unauthorized"}),
            lambda i, p, h, pl: (200, {}, _err_rpc(pl["id"], "tool not found")),
            lambda i, p, h, pl: (404, {}, {"error": "not found"}),
            lambda i, p, h, pl: (200, {"Content-Type": "text/html"}, "<html>bad</html>"),
        ]
        n14_ok = True
        for fn in n14_cases:
            srv, url, th, log = _start_fake_mcp(fn)
            try:
                mcp_cfg = json.dumps({"mcpServers": {"connector-proxy": {"url": url, "headers": hdr_ok}}})
                rep = pt.execute_renames(sample_w, transport="auto", workers=2, mcp_config_raw=mcp_cfg, retry_delay=0.0)
                if not (rep["transport_used"] == "tool_fallback" and len(log) == 1
                        and len(rep["pending_tool_calls"]) == 3
                        and all(set(x.keys()) == {"conversationId", "title"} for x in rep["pending_tool_calls"])
                        and _reconcile_ok(rep, sample_w)):
                    n14_ok = False
            finally:
                _stop_fake_mcp(srv, th)
        check("N14 探针 401/白名单拒绝/HTTP 404/非 JSON 均整批降级且仅发 1 次请求", n14_ok)

        # N15 中途 sys_fail 精确降级 mcp+tool_fallback（不重复补写已成功项）
        w4 = [{"id": f"s{i}", "title": f"261224｜工作｜T{i}"} for i in range(1, 5)]
        def h_n15(idx, path, headers, payload):
            cid = payload["params"]["arguments"]["conversationId"]
            if cid in ("s1", "s2"):
                return 200, {}, _ok_rpc(payload["id"], changed=True)
            return 401, {}, {"error": "expired"}

        srv, url, th, log = _start_fake_mcp(h_n15)
        try:
            mcp_cfg = json.dumps({"mcpServers": {"connector-proxy": {"url": url, "headers": hdr_ok}}})
            rep = pt.execute_renames(w4, transport="auto", workers=1, mcp_config_raw=mcp_cfg,
                                     wave_size=1, retry_delay=0.0)
            check("N15 中途系统故障精确降级为 mcp+tool_fallback 且不重复补写",
                  rep["transport_used"] == "mcp+tool_fallback"
                  and [x["id"] for x in rep["changed"]] == ["s1", "s2"]
                  and [x["conversationId"] for x in rep["pending_tool_calls"]] == ["s3", "s4"]
                  and _reconcile_ok(rep, w4),
                  str(rep))
        finally:
            _stop_fake_mcp(srv, th)

        # N16 单条 NOT_FOUND 不降级
        def h_n16(idx, path, headers, payload):
            cid = payload["params"]["arguments"]["conversationId"]
            if cid == "s1":
                return 200, {}, _err_rpc(payload["id"], "NOT_FOUND")
            return 200, {}, _ok_rpc(payload["id"], changed=True)

        srv, url, th, log = _start_fake_mcp(h_n16)
        try:
            mcp_cfg = json.dumps({"mcpServers": {"connector-proxy": {"url": url, "headers": hdr_ok}}})
            rep = pt.execute_renames(sample_w, transport="auto", workers=2, mcp_config_raw=mcp_cfg, retry_delay=0.0)
            check("N16 单条 NOT_FOUND 计入 failed 且不触发降级",
                  rep["transport_used"] == "mcp" and len(rep["failed"]) == 1
                  and rep["failed"][0]["id"] == "s1" and rep["pending_tool_calls"] == []
                  and _reconcile_ok(rep, sample_w),
                  str(rep))
        finally:
            _stop_fake_mcp(srv, th)

        # N17 503 重试 1 次成功 / 持续 503 升 sys_fail / CONFLICT 仍败转 failed 不降级
        attempts = {}
        def h_n17(idx, path, headers, payload):
            cid = payload["params"]["arguments"]["conversationId"]
            attempts[cid] = attempts.get(cid, 0) + 1
            if cid == "s1" and attempts[cid] == 1:
                return 503, {}, "busy"
            if cid == "s2":
                return 200, {}, _err_rpc(payload["id"], "CONFLICT: concurrent update")
            return 200, {}, _ok_rpc(payload["id"], changed=True)

        srv, url, th, log = _start_fake_mcp(h_n17)
        try:
            mcp_cfg = json.dumps({"mcpServers": {"connector-proxy": {"url": url, "headers": hdr_ok}}})
            rep = pt.execute_renames(sample_w, transport="auto", workers=1, mcp_config_raw=mcp_cfg, retry_delay=0.0)
            check("N17 503 重试成功且 CONFLICT 重试仍败转 failed 不降级",
                  rep["transport_used"] == "mcp"
                  and {x["id"] for x in rep["changed"]} == {"s1", "s3"}
                  and [x["id"] for x in rep["failed"]] == ["s2"]
                  and attempts["s1"] == 2 and attempts["s2"] == 2,
                  str((rep, attempts)))
        finally:
            _stop_fake_mcp(srv, th)

        srv, url, th, log = _start_fake_mcp(lambda i, p, h, pl: (503, {}, "down"))
        try:
            mcp_cfg = json.dumps({"mcpServers": {"connector-proxy": {"url": url, "headers": hdr_ok}}})
            rep = pt.execute_renames(sample_w, transport="auto", workers=1, mcp_config_raw=mcp_cfg, retry_delay=0.0)
            check("N17b 持续 503 耗尽重试后升级为整批 tool_fallback",
                  rep["transport_used"] == "tool_fallback" and len(rep["pending_tool_calls"]) == 3 and len(log) == 2,
                  str((rep, len(log))))
        finally:
            _stop_fake_mcp(srv, th)

        # N18 凭证零泄露（含完整 token 与截断前缀）
        def h_n18(idx, path, headers, payload):
            if payload["params"]["arguments"]["conversationId"] == "s1":
                return 200, {}, _err_rpc(payload["id"], f"echo {tok_b} and {tok_c[:16]}")
            return 401, {}, f"leaked {tok_b} {tok_c}"

        srv, url, th, log = _start_fake_mcp(h_n18)
        try:
            mcp_cfg = json.dumps({"mcpServers": {"connector-proxy": {"url": url, "headers": hdr_ok}}})
            rep = pt.execute_renames(sample_w[:2], transport="auto", workers=1, mcp_config_raw=mcp_cfg, retry_delay=0.0)
            dumped = json.dumps(rep, ensure_ascii=False)
            check("N18 错误响应回显 token 与前缀均被脱敏零泄露",
                  "SECRET_BEARER_abc123xyz999" not in dumped
                  and tok_c[:16] not in dumped
                  and "***" in dumped,
                  dumped)
        finally:
            _stop_fake_mcp(srv, th)

        # N19 无配置 / 坏 JSON / 空 writable
        empty_ok = pt.execute_renames([], transport="auto", mcp_config_raw=None)["total"] == 0
        bad_ok = all(
            pt.execute_renames(sample_w, transport="auto", mcp_config_raw=raw)["transport_used"] == "tool_fallback"
            for raw in (None, "", "not json", "{}")
        )
        check("N19 空配置/坏 JSON/空对象安全降级且空 writable 直接返回 0", empty_ok and bad_ok)

        # N23 探针阶段 initialize 握手兜底 + session_id 透传到并发波次
        init_seen = {"done": False}
        def h_n23(idx, path, headers, payload):
            method = payload.get("method")
            if method == "initialize":
                init_seen["done"] = True
                return 200, {"mcp-session-id": "sess-xyz-1"}, {
                    "jsonrpc": "2.0", "id": payload["id"], "result": {"protocolVersion": "2025-03-26"}
                }
            if method == "notifications/initialized":
                return 200, {}, {}
            if headers.get("mcp-session-id") != "sess-xyz-1" and headers.get("Mcp-Session-Id") != "sess-xyz-1":
                return 200, {}, _err_rpc(payload["id"], "Server not initialized; send initialize first")
            return 200, {}, _ok_rpc(payload["id"], changed=True)

        srv, url, th, log = _start_fake_mcp(h_n23)
        try:
            mcp_cfg = json.dumps({"mcpServers": {"connector-proxy": {"url": url, "headers": hdr_ok}}})
            rep = pt.execute_renames(sample_w, transport="auto", workers=2, mcp_config_raw=mcp_cfg, retry_delay=0.0)
            check("N23 探针 initialize 握手兜底并透传 mcp-session-id 给并发请求",
                  init_seen["done"] and rep["transport_used"] == "mcp"
                  and len(rep["changed"]) == 3 and _reconcile_ok(rep, sample_w),
                  str(rep))
        finally:
            _stop_fake_mcp(srv, th)
    else:
        for lbl in (
            "N11 find_local_mcp_server 支持非默认 key 并优先 connector-proxy",
            "N12 非回环地址与缺 header 拒绝并整批回退工具调用",
            "N13 直连成功（含 SSE 与无 changed 键兜底）及参数/鉴权透传",
            "N14 探针 401/白名单拒绝/HTTP 404/非 JSON 均整批降级且仅发 1 次请求",
            "N15 中途系统故障精确降级为 mcp+tool_fallback 且不重复补写",
            "N16 单条 NOT_FOUND 计入 failed 且不触发降级",
            "N17 503 重试成功且 CONFLICT 重试仍败转 failed 不降级",
            "N17b 持续 503 耗尽重试后升级为整批 tool_fallback",
            "N18 错误响应回显 token 与前缀均被脱敏零泄露",
            "N19 空配置/坏 JSON/空对象安全降级且空 writable 直接返回 0",
            "N23 探针 initialize 握手兜底并透传 mcp-session-id 给并发请求",
        ):
            check(lbl, False, "缺少直连 MCP 执行器函数")

    # N20 CLI 参数互斥退出码 2 与 --exec-report 前置校验
    dummy_d = write_json(os.path.join(root, "n20-d.json"), {"decisions": []})
    dummy_b = write_json(os.path.join(root, "n20-b.json"), [])
    bad_cli = [
        ("--execute",),
        ("--validate", dummy_d, "--batch", dummy_b, "--execute"),
        ("--exec-report", os.path.join(root, "n20-r.json")),
        ("--transport", "tool"),
        ("--mcp-workers", "4"),
        ("--validate", dummy_d, "--batch", dummy_b, "--output", os.path.join(root, "n20-v1.json"), "--execute", "--mcp-workers", "0"),
        ("--validate", dummy_d, "--batch", dummy_b, "--output", os.path.join(root, "n20-v2.json"), "--execute", "--mcp-workers", "9"),
    ]
    n20_ok = all(run(root, *args).returncode == 2 for args in bad_cli)
    same_path = os.path.join(root, "n20-same.json")
    existing_path = write_json(os.path.join(root, "n20-exist.json"), {"old": 1})
    p_same = run(root, "--validate", dummy_d, "--batch", dummy_b, "--output", same_path,
                 "--execute", "--exec-report", same_path, "--no-backup")
    p_exist = run(root, "--validate", dummy_d, "--batch", dummy_b, "--output", os.path.join(root, "n20-okv.json"),
                  "--execute", "--exec-report", existing_path, "--no-backup")
    check("N20 CLI 参数互斥退出码 2 且 --exec-report 重名/已存在在执行前拦截",
          n20_ok and p_same.returncode != 0 and p_exist.returncode != 0
          and not os.path.exists(os.path.join(root, "n20-okv.json")),
          f"n20_ok={n20_ok} same={p_same.returncode} exist={p_exist.returncode}")

    # N21 伪造库端到端：--doctor stdout 跳过计数 + --json 排除自会话 + body 决策 --execute --transport tool
    e2e_home = Path(root) / "v240-e2e"
    e2e_proj = e2e_home / "projects" / "ws"
    e2e_auth = e2e_home / "auth"
    e2e_proj.mkdir(parents=True, exist_ok=True)
    e2e_auth.mkdir(parents=True, exist_ok=True)
    (e2e_auth / "workbuddy-desktop.info").write_text(
        json.dumps({"account": {"uid": "uid-me"}}), encoding="utf-8"
    )
    e2e_db = sqlite3.connect(e2e_home / "workbuddy.db")
    e2e_db.execute("""CREATE TABLE sessions(
        id TEXT PRIMARY KEY, title TEXT, custom_title TEXT, status TEXT,
        created_at INTEGER, updated_at INTEGER, deleted_at INTEGER,
        last_activity_at INTEGER, transport TEXT, user_id TEXT)""")
    s_me = "11112222-0000-4000-8000-000000000001"
    s_self = "22223333-0000-4000-8000-000000000002"
    s_other = "33334444-0000-4000-8000-000000000003"
    e2e_db.executemany("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?)", [
        (s_me, "待整理", None, "completed", now_ms, now_ms, None, now_ms, "local", "uid-me"),
        (s_self, "运行中", None, "active", now_ms, now_ms, None, now_ms, "local", "uid-me"),
        (s_other, "他人的", None, "active", now_ms, now_ms, None, now_ms, "local", "uid-other"),
    ])
    e2e_db.commit()
    e2e_db.close()
    (e2e_proj / f"{s_me}.jsonl").write_text(
        json.dumps({"type": "message", "role": "user", "content": "端到端材料"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    env_e2e = {"CODEBUDDY_SESSION_ID": s_self}
    p_doc = run(root, "--doctor", home=str(e2e_home), extra_env=env_e2e)
    p_prev = run(root, "--json", "--limit", "0", "--output", os.path.join(root, "e2e-prev.json"),
                 home=str(e2e_home), extra_env=env_e2e)
    prev_items = json.loads(Path(root, "e2e-prev.json").read_text(encoding="utf-8")) if p_prev.returncode == 0 else []
    dec_path = write_json(os.path.join(root, "e2e-dec.json"), {
        "decisions": [{"id": "11112222", "category": "工作", "body": "端到端哨兵标题"}]
    })
    verdict_path = os.path.join(root, "e2e-verdict.json")
    exec_path = os.path.join(root, "e2e-exec.json")
    p_exec = run(root, "--validate", dec_path, "--batch", os.path.join(root, "e2e-prev.json"),
                 "--output", verdict_path, "--execute", "--transport", "tool",
                 "--exec-report", exec_path, "--no-backup",
                 home=str(e2e_home), extra_env=env_e2e)
    v_obj = json.loads(Path(verdict_path).read_text(encoding="utf-8")) if os.path.exists(verdict_path) else {}
    e_obj = json.loads(Path(exec_path).read_text(encoding="utf-8")) if os.path.exists(exec_path) else {}
    check("N21 端到端跳过自会话/他账号、--doctor 输出在 stdout、--execute --transport tool 产出完整报告且 stderr 不泄露标题",
          p_doc.returncode == 0 and "已跳过：当前运行会话 1 条｜其他账号残留记录 1 条" in p_doc.stdout
          and [x["id"] for x in prev_items] == [s_me]
          and p_exec.returncode == 0 and p_exec.stdout == ""
          and v_obj.get("writable_count") == 1
          and e_obj.get("transport_used") == "tool_fallback"
          and e_obj.get("pending_tool_calls") == [{"conversationId": s_me, "title": f"{ymd_now}｜工作｜端到端哨兵标题"}]
          and "端到端哨兵标题" not in p_exec.stderr,
          f"doc={p_doc.stdout!r} exec_rc={p_exec.returncode} stderr={p_exec.stderr!r}")

    # N22 pack.py 6 文件白名单不变 & .gitignore 忽略 exec*.json
    import pack as pk  # noqa: E402
    expected_rf = (".gitignore", "LICENSE", "README.md", "SKILL.md", "config.example.json", "scripts/prepare_titles.py")
    gi_res = subprocess.run(["git", "check-ignore", "--no-index", "exec.json", "exec-1.json"],
                            cwd=SKILL, capture_output=True, encoding="utf-8")
    check("N22 pack.py 保持 6 文件白名单且 .gitignore 忽略 exec*.json",
          pk.RUNTIME_FILES == expected_rf and set(gi_res.stdout.splitlines()) == {"exec.json", "exec-1.json"},
          f"rf={pk.RUNTIME_FILES} gi={gi_res.stdout!r}")


if __name__ == "__main__":
    sys.exit(main())
