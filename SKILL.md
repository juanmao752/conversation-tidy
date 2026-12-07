---
name: conversation-tidy
version: 1.4.0
description: 批量重命名 WorkBuddy 侧边栏会话标题，按「YYMMDD｜事项类别｜主要内容」格式统一，超期会话加「AR｜」前缀标记归档。适用于用户说「整理会话标题」「批量重命名会话」「会话改名」「会话归档标记」「tidy conversations」等需求。只读数据库取清单，写入必须走官方重命名接口，不直接改数据库。带 config.json 集中配置（归档阈值/快照开关/自定义词表）、首次运行引导、运行前健康检查（--doctor）、限量试跑（--limit）与幂等保护。
agent_created: true
---

# WorkBuddy 会话批量重命名与归档标记

> **路径基准**：文中所有文件引用一律相对本 Skill 根目录解析，与 Agent 当前工作目录无关。
>
> **适用前提**：本机已安装 WorkBuddy 且至少运行过一次；WorkBuddy 内置 `workbuddy_app_set_conversation_title` 工具（用于改会话标题）。数据目录默认 `~/.workbuddy`，如自定义过位置，设置环境变量 `WORKBUDDY_HOME` 指向实际目录。
>
> **核心约束**：读数据库只读（`mode=ro`），写标题只走官方接口。**严禁**用 `UPDATE` 直接改 `workbuddy.db`——应用有内存缓存和 WAL，直接写可能被覆盖或导致同步冲突。
>
> **快照留痕**：写入前自动导出旧标题快照（`backups/backup-*.json`），体积很小（100 条约 24 KB），可通过 `config.json` 的 `backup: false` 关闭，或 `backup_keep` 限制保留份数。这只用于事后追溯，**不提供自动回滚**。

---

## 一、时间口径（最容易错）

数据库 `last_activity_at` 是 **UTC 毫秒时间戳**。`YYMMDD` 必须换算成北京时间（UTC+8），否则当天会话会被写成前一天。

```sqlite
-- 正确的北京时间日期
substr(strftime('%Y%m%d', last_activity_at/1000, 'unixepoch', '+8 hours'), 3)

-- 超期判定（同一口径，从当前时刻算起；天数由 --ar-days 控制，默认 21）
julianday('now') - julianday(last_activity_at/1000, 'unixepoch') > 21
```

- `YYMMDD`：六位，如 `261207`
- 判定阈值：**严格大于 N 天**，恰好 N 天不算。`--ar-days 0` 表示不标 AR
- 字段只用 `last_activity_at`（最后对话时间）。**禁用** `updated_at`——它会被后台同步刷新，不代表有对话

---

## 二、扫描范围（必须锁死）

```sqlite
SELECT id, title, custom_title, status, transport, last_activity_at
FROM sessions
WHERE (deleted_at IS NULL OR deleted_at = -1)
  AND status <> 'archived'
ORDER BY last_activity_at DESC;
```

| 范围 | 处理 |
| :--- | :--- |
| 未删除且未归档 | **处理** |
| `status = 'archived'`（原生归档） | **跳过**，不改名、不加 `AR｜` |
| `deleted_at` 有值（已删除） | **跳过** |
| 标题已以 `AR｜` 开头 | **跳过**（幂等） |
| 标题已匹配 `YYMMDD｜` 六位日期格式 | **跳过**（幂等） |

**规模以实查为准**，不同用户历史量差异很大（几十到数百条），不要假设固定条数。

---

## 三、命名格式

| 情形 | 格式 |
| :--- | :--- |
| 未超期 | `YYMMDD｜事项类别｜主要内容` |
| 超期 | `AR｜YYMMDD｜事项类别｜主要内容` |

- 分隔符：**中文全角竖线 `｜`**（U+FF5C），不用半角 `|`
- `AR｜` 放在**最前面**，不在日期之后
- 完整示例：`AR｜261023｜工作｜某项目市值管理报告`

### 事项类别词表

五类：`工作`｜`研究`｜`个人`｜`学习`｜`待定`

| 类别 | 判定线索 |
| :--- | :--- |
| 工作 | 具体项目/公司、尽调、问询函、并购重组、再融资、招股书、估值等业务事项 |
| 研究 | Skill 开发、工具/系统类（MCP、PaddleOCR、转录、脚本）、技术调研 |
| 个人 | 面试、生活事务、健康、读书笔记 |
| 学习 | 课程学习、系统知识梳理（与具体工作/项目无关） |
| **待定** | **规则判不出来时的出口**，必然标 `doubt=true` 交 LLM 复核。绝不默认塞进"研究" |

**为什么必须有"待定"**：若兜底落到"研究"，而"研究"本身又装"工具操作"和"技术调研"两类，边界会更模糊，误判无处可纠。宁可多一个待定出口，不让兜底污染最模糊的类。

**词表里不放泛动词**：`安装`/`测试`/`审查`/`升级`/`改造` 这类是动作词不是领域词，会让工作类会话被误判成研究类，且不触发 `doubt`，连复核机会都没有。

**词表维护两种方式**：

1. **加类别**：改本文件词表段落 + `scripts/prepare_titles.py` 的对应 `*_KW` 常量。
2. **加自己的项目名/公司名**（推荐，无需改代码）：写入 `config.json` 的 `keywords` 字段（可参考 `config.example.json`）：

```json
{
  "keywords": { "工作": ["你的项目A", "你的公司B"], "个人": [], "学习": [], "研究": [] }
}
```

脚本启动时自动读取并合并，优先于内置通用词。未配置则只用内置词表，不影响运行。（旧版独立 `keywords.json` 仍兼容，会并入。）

### 主要内容与类别的取证规则（首尾结合，禁止读全文）

**每条会话只读两处**：首条用户消息 + **最后 3 条**消息。会话正文在 `~/.workbuddy/projects/<工作区>/<会话ID>.jsonl`。

**文件匹配**：先按完整 UUID 匹配 `<完整ID>*.jsonl`，未命中再退到前 8 位 `<前8位>*.jsonl`，兼容不同命名习惯。两轮都未命中时脚本计入"jsonl 未命中"统计并在汇总行提示，不会静默当作正常。

| 位置 | 提供什么 | 盲区 |
| :--- | :--- | :--- |
| 首条用户消息 | 任务起点、项目名、目录路径 | 长会话中任务会转向（如"回顾项目"实际在查 A 股行情） |
| 最后 3 条消息 | 实际产出、落盘文件、最终归属目录 | 看不到任务全貌，可能只是收尾客套 |

**两者结合判定**，禁止只读一处。实测案例：
- 「回顾项目相关情况」→ 结尾是 A 股行情查询，只看开头必然误判
- 「进入某项目目录」→ 结尾是岗位职责分析，只看开头漏掉事项
- 「整理某主题 PDF」→ 结尾归入个人目录，影响类别判定

JSONL 解析要点：消息行为 `{"type":"message","role":"user|assistant","content":[{"type":"input_text","text":"..."}]}`；首条用户消息含大段 `<system-reminder>`，用正则取 `<user_query>...</user_query>`；结尾消息需剥离 XML 标签后判断。

- 从首尾证据提炼，**项目名 + 主要事项**，如 `某项目市值管理报告`
- 保持精简，10–20 字为宜
- Agent 自身所在的会话也按规则改名

---

## 四、配置与首次运行

### 配置文件 config.json

放在 Skill 根目录。仓库只提供 `config.example.json` 模板，**实际 `config.json` 不入库**（含个人偏好）。

```json
{
  "first_run": true,
  "ar_days": 21,
  "backup": true,
  "backup_keep": 10,
  "limit": 0,
  "keywords": { "工作": [], "个人": [], "学习": [], "研究": [] }
}
```

| 字段 | 含义 | 默认 |
| :--- | :--- | :--- |
| `first_run` | 首次运行标记，引导完成后改 `false` | `true` |
| `ar_days` | 超过多少天标 `AR｜`；`0` 表示不标 | 21 |
| `backup` | 是否生成旧标题快照 | `true` |
| `backup_keep` | 保留最近几份快照；`0` 表示全留 | 10 |
| `limit` | 默认处理条数；`0` 表示不限 | 0 |
| `keywords` | 自定义项目名/公司名 | 空 |

**优先级**：命令行参数 > `config.json` > 内置默认值。命令行适合临时覆盖（`--limit 5` 只跑一次），`config.json` 适合长期固化。

**容错**：`config.json` 缺失或 JSON 损坏时，自动回落内置默认值并在 stderr 告警，不会中断运行。所有字段均可省略。

### 首次运行引导（Agent 必读）

脚本检测到 `first_run: true` 时，会在 stderr 输出 `[FIRST_RUN]` 标记。**Agent 看到该标记后，先引导用户配置，不要直接全量写入。**

流程：

1. **一次问完三个问题**（不要逐条追问）：
   - 归档阈值：超过多少天算不活跃？（默认 21；历史跨度大建议 60；填 0 表示不标 `AR｜`）
   - 是否保留改名前的旧标题快照？（默认保留；体积极小，100 条约 24 KB）
   - 有没有常用项目名/公司名要加入识别词表？
2. **按回答写 `config.json`，把 `first_run` 改为 `false`**（可先跑 `--init-config` 生成模板再改）。
3. **跑 `--doctor`** 把体检结果给用户看。
4. **用 `--limit 10` 试跑**，用户确认分类合理后再全量。

之后再运行：脚本直接读 `config.json`，**不再打扰用户**。只有用户明确要改参数时才动它。

### 三档运行节奏

```bash
python scripts/prepare_titles.py --doctor     # 第 1 步：体检，只读
python scripts/prepare_titles.py --limit 10   # 第 2 步：试跑 10 条
python scripts/prepare_titles.py              # 第 3 步：按 config 全量
```

**三个必读提醒**：

1. **Windows 用 `python`，不是 `python3`**。文中示例写 `python3` 是 Unix 习惯，Windows 替换即可。
2. **临时文件别写 `/tmp`**。Windows 下 Git Bash 的 `/tmp` 不落盘，会白跑。快照默认写 Skill 根目录 `backups/`。
3. **写入不可逆**。改名同时覆盖自动标题和自定义标题，预览确认后再执行。快照只用于事后追溯，不会自动回滚。

---

## 五、执行流程（三段式加速版）

> **性能原则**：慢的根源不是改名动作，是"每次 tool call 一轮 LLM 往返"。串行 N 条 = N 轮往返。
> 加速核心是**把往返次数从 N 压到个位数**：脚本一次算完 → LLM 只审一轮 → 并发批量写。

### 步骤 1：脚本一次生成全部候选（0 次 LLM 往返）

```bash
python3 scripts/prepare_titles.py --json   # 在 Skill 根目录执行
```

脚本一次性完成：只读查库 → 幂等过滤 → 读每条会话首尾 → 关键词分类 → 生成候选 → 输出 JSON。
**禁止**在 LLM 里逐条手写 SQL、逐条读 jsonl——那正是旧版慢的原因。

**JSON 输出结构**（`pending` 与 `skip_cloud` 字段完全一致，消费方不必分支处理）：

```json
{
  "id": "完整UUID", "status": "pending 或 skip_cloud",
  "ymd": "261207", "ar": false,
  "category": "工作 或 null", "doubt": false,
  "old_title": "原标题", "new_title": "新标题 或 null",
  "head": "首条用户消息", "tail": "末 3 条消息合并"
}
```

`doubt=true` 表示规则判断不了（含"待定"类），需 LLM 复核。诊断与汇总走 stderr，stdout 是纯 JSON，可直接管道消费。

**写入前自动生成旧标题快照**（`backups/backup-*.json`，含 `id/old_title/planned_title`）。需要纯 JSON 管道时加 `--no-backup`。

### 步骤 2：LLM 只审争议项（1 次 LLM 往返）

**只对 `doubt=true` 的条目**用首尾证据复核类别与内容。

**同时必须警惕：规则判"无争议"也可能错**。以下情况即使 `doubt=false` 也要人工复核：

- 标题是泛词（"回顾项目相关情况""开始新会话""进入XX开始工作"）
- 标题关键词与实际内容矛盾（实测：标题带项目名但正文在做别的事）

把需要改的条目一次性列出让用户确认，其余直接进入写入。

输出格式：

```
以下 N 条判断有争议/需复核，请确认（其余 M 条直接改名）：
| 会话 | 原标题 | 建议新标题 | 争议点 |
```

### 步骤 3：并发批量写入（关键提速点）

**同一轮消息里并发发多个 `DeferExecuteTool` 调用**，不要一条一条等返回。

- 工具名：`workbuddy_app_set_conversation_title`
- 参数：`conversationId`（完整 UUID，36 位）+ `title`（新标题）
- 每轮并发 **10–15 条**，避免单轮过多导致超时
- cloud 会话（`transport='cloud'`）报错则跳过记录，不中断
- 幂等：`changed=false` 说明标题已是目标值，正常计入"无需变更"

### 步骤 4：汇总

报告改名条数、跳过条数（幂等/原生归档/cloud/jsonl 未命中），以及本次改名的会话列表。

### 性能对照（实测口径）

| 版本 | 往返次数 | 百条量级耗时 |
| :--- | :--- | :--- |
| 串行逐条（v1.0.2） | ~N 次 | 分钟级 |
| 脚本预生成 + 并发写（v1.1.0+） | ~N/12 次 | 十秒到一分钟级 |

**提速来源**：① 判断环节从 LLM 逐条推理改为脚本批量规则；② 写入环节从串行改并发。**不碰数据库、不走内部接口**，安全边界不变。

---

## 六、边界情况

| 情况 | 处理 |
| :--- | :--- |
| 标题已含中文 `｜` 分段 | 按幂等跳过 |
| 会话标题过长 | 压缩主要内容，总长控制在 200 字符内 |
| 标题为空 | 用会话首条用户消息提炼；仍为空则记入统计 |
| jsonl 文件找不到 | 计入"jsonl 未命中"，退化为仅凭标题分类，汇总时提示 |
| 用户要求改类别词表 | 改本文件第三节 + 脚本常量，或建 `keywords.json` |
| 用户要求创建定时任务 | 另行配置 automation，本 Skill 默认手动触发 |
| 用户要求回退 | 无自动回滚；可读 `backups/` 快照，按需逐条改回 |
| AR 占比过高（>50%） | `--doctor` 会提示；可调 `--ar-days 60` 放宽阈值 |

---

## 七、同事使用须知（分发版）

| 事项 | 说明 |
| :--- | :--- |
| 前置条件 | WorkBuddy 已安装并运行过至少一次；内置 `workbuddy_app_set_conversation_title` 工具可用 |
| 数据目录 | 默认 `~/.workbuddy`；自定义过位置则设 `WORKBUDDY_HOME` 环境变量 |
| 首次使用 | 首次运行会提示 `[FIRST_RUN]`，按第四节引导配置 `config.json`；先 `--doctor` 体检，再 `--limit 10` 试跑 |
| 参数调整 | 改 `config.json`（阈值、快照开关、保留份数、默认条数），或命令行临时覆盖 |
| 自定义项目名 | 写入 `config.json` 的 `keywords` 字段，无需改代码 |
| 配置文件 | 仓库只带 `config.example.json`；`config.json` 含个人偏好，已被 `.gitignore` 排除 |
| 标题不可恢复 | 改名同时覆盖自动标题与自定义标题；有 `backups/` 快照可追溯，但无自动回滚 |
| 已知不支持 | cloud / Genie app / cloud assistant 类型会话，脚本自动跳过 |
| 依赖 | 仅 Python 3.9+ 标准库，无需 pip 安装 |

---

## 八、变更记录

- 2026-12-07 v1.0.0：初版。确立 `YYMMDD｜类别｜主要内容` 格式、`AR｜` 超期前缀、B 模式预览、只读数据库+官方接口写入。
- 2026-12-07 v1.0.1：修正 `YYMMDD` 表达式——SQLite `strftime` 不支持 `%y`，返回 NULL；改用 `%Y%m%d` 后 `substr(...,3)` 取六位。
- 2026-12-07 v1.0.2：取证规则改为首尾结合，禁止读全文；实测证明单看首尾各有盲区。
- 2026-12-07 v1.1.0：三段式加速——脚本预生成候选、LLM 只审争议、同轮并发写入。
- 2026-12-07 v1.2.0（分发版）：路径改 `~` 展开 + `WORKBUDDY_HOME`；词表去个人实名；新增 `keywords.json`；补路径基准声明与使用须知。
- 2026-12-07 v1.4.0（配置层）：新增 `config.json` 集中配置（`first_run/ar_days/backup/backup_keep/limit/keywords`），优先级为 命令行 > config > 默认；新增 `--init-config` 与首次运行引导（脚本打 `[FIRST_RUN]` 标记、Agent 一次问完三个问题后写入并置 false）；快照按 `backup_keep` 自动清理、文件名精确到秒；配置损坏自动回落默认值并告警；`config.json` 不入库，仓库只带 `config.example.json`。
- 2026-12-07 v1.3.0（同事反馈修订）：① `--json` 的 skip 条目补齐 `status/category/doubt/old_title/new_title/head/tail` 全字段；② jsonl 匹配改为完整 ID 优先 + 前 8 位兜底，并计入未命中统计；③ 末段取证由代码实现补齐为 3 条（此前文档写 3 条、代码只取 1 条）；④ 词表移除泛动词，兜底改"待定"并强制 `doubt=true`；⑤ 新增 `--doctor` 体检、`--limit N` 限量、`--backup` 旧标题快照、`--ar-days` 可调阈值；⑥ 补"首次运行"章节（Windows `python`、勿写 `/tmp`、先预览后写入）；⑦ 删除分发版中的个人库规模数字。
