#!/usr/bin/env python3
"""conversation-tidy 阶段 0–2 回归测试（含 0–2 复核裁定 S0–S9）。

用法：python tests/run.py        （全部通过则退出码 0）
覆盖：动作合同、格式严格化、日期与 AR、证据三态、jsonl 归属、异常分流、
      批次绑定、重复提交、证据门槛、正文逐字、输入类型、无降级读取。
"""
import json, os, re, shutil, sqlite3, subprocess, sys, tempfile, time, zipfile
import warnings
from datetime import datetime, timedelta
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


def run(root, *args, home=None, cwd=None):
    env = dict(os.environ, WORKBUDDY_HOME=home or os.path.join(root, ".workbuddy"))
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


if __name__ == "__main__":
    sys.exit(main())
