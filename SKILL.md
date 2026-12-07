---
name: conversation-tidy
version: 2.0.0
description: 批量重命名 WorkBuddy 侧边栏会话标题，按「YYMMDD｜事项类别｜主要内容」格式统一，超期会话加「AR｜」前缀标记归档。适用于用户说「整理会话标题」「批量重命名会话」「会话改名」「会话归档标记」「tidy conversations」等需求。只读数据库取清单，写入必须走官方重命名接口，不直接改数据库。脚本只做机械层（日期/AR/格式/长度/证据状态/异常分流）并给出建议，类别与正文由 Agent 判定，写入前必须过 `--validate` 校验入口；带 config.json 集中配置、首次运行引导、健康检查（--doctor）、限量（--limit）与防漂移幂等（无新对话的会话连内容都不读，只重算日期前缀）。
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
| 标题已符合格式，且日期与当前活跃日一致、AR 状态也一致 | **跳过**（幂等，不读内容） |
| 标题已符合格式，但日期或 AR 已过时 | **只重算前缀**，类别与内容冻结（详见第五节步骤 0） |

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

**词表只用于"建议"，不决定最终类别**：脚本给出 `suggested_category` 与命中词，供 Agent 参考；最终类别由 Agent 判定并经 `--validate` 校验。所以词表不再需要追求"覆盖全部情况"——它的作用是让 Agent 少走神，而不是替 Agent 下判断。

**词表维护两种方式**：

1. **加类别**：改本文件词表段落 + `scripts/prepare_titles.py` 的对应 `*_KW` 常量。
2. **加自己的项目名/公司名**（推荐，无需改代码）：写入 `config.json` 的 `keywords` 字段（可参考 `config.example.json`）：

```json
{
  "keywords": { "工作": ["你的项目A", "你的公司B"], "个人": [], "学习": [], "研究": [] }
}
```

脚本启动时自动读取并合并，用于生成建议。未配置则只用内置词表，不影响运行。（旧版独立 `keywords.json` 仍兼容，会并入。）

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

### 升级与恢复默认值

`config.json` 是**个人文件，不随包分发**：`.gitignore` 已排除，打包脚本也不会把它打进 zip。升级只覆盖代码与 SKILL.md，个人配置原地保留。

版本升级后字段变化的处理：

| 情形 | 行为 |
| :--- | :--- |
| 新版本新增字段，你的 config 没有 | 读取时按内置默认值补齐，无需手动迁移 |
| 新版本废弃字段，你的 config 还留着 | 忽略并使用默认值，`--doctor` 会告警列出这些键 |
| 想整体回到出厂值 | `--reset-config`：覆盖为内置默认值，并逐项打印"旧值 → 新值" |
| 只想改一两项 | 直接编辑 `config.json`，或命令行临时覆盖（`--ar-days 60`） |

注意默认值变更不会自动影响已存在的 config：**你显式写过的值永远优先**。如果某版本调整了默认值而想跟随，用 `--reset-config` 后重新填个人项。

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

## 五、执行流程（机械层 + Agent 判定 + 校验层）

> **分工原则**：脚本不做语义判断，Agent 不做机械计算。脚本负责日期、AR、格式、长度、证据状态；Agent 负责类别与正文；脚本再校验 Agent 的产出。
> 这样分工的理由：标题只有十几字，靠关键词猜类别必然错分，而错分会随标题冻结而永久存在（实测 47 条里 8 条错分、全部 `doubt=false`）。Agent 本来就持有首尾证据，让它判、让脚本校验，比让脚本猜更可靠。

### 步骤 0：六种状态的动作合同（Agent 必须遵守）

| status | 产生拟写入项 | 读内容 | Agent 该做什么 |
| :--- | :--- | :--- | :--- |
| `unchanged` | 否 | 否 | **什么都不做**。不读内容、不重新生成。这类条目不会出现在输出里 |
| `refresh` | 是（`new_title` 已给） | 否 | **直接按 `new_title` 写入**。类别与正文由脚本原样保留，**禁止重新判断** |
| `pending` | 否（只有建议） | 是 | 读首尾证据，自行定类别与正文，然后过校验入口 |
| `HOLD` | 否 | 否 | **不写**。形似已命名但结构不合规 / jsonl 归属不明，列给用户确认 |
| `error` | 否 | 否 | **不写**。字段异常（未知枚举、时间不可用、补前缀后超长），报告原因 |
| `skip_cloud` | 否 | 否 | 不写，记录跳过 |

**内容冻结原则**：一条会话的"类别｜正文"一旦定稿，之后只允许改前缀（日期、AR）。用户靠标题建立记忆，反复微调等于让记忆错位。只有用户明确说"这条重新命名"，才对那一条走完整流程。

**`refresh` 为什么不能重判**：它的日期变了只说明会话又有新对话，不说明主题变了。重判会让同一条标题在几周内反复变脸。

### 步骤 1：脚本生成候选（0 次 LLM 往返）

```bash
python scripts/prepare_titles.py --json          # 在 Skill 根目录执行
python scripts/prepare_titles.py --json --no-backup   # 纯 JSON 管道，不写快照
```

脚本一次完成：只读查库 → 逐行校验字段 → 分流状态 → 读 pending 的首尾证据 → 给出建议 → 输出 JSON。
**禁止**在 LLM 里逐条手写 SQL、逐条读 jsonl。

**JSON 结构**（六种状态字段完全一致）：

```json
{
  "id": "完整UUID", "status": "pending / refresh / HOLD / error / skip_cloud",
  "ymd": "261207", "ar": false,
  "old_title": "原标题",
  "new_title": "仅 refresh 有值，其余为 null",
  "suggested_category": "工作 或 null", "suggest_reason": ["命中词"],
  "weak_hints": ["弱词"], "doubt": false,
  "head": "首条用户消息", "tail": "末 3 条消息",
  "evidence": "usable / parsed / found / missing",
  "note": "该状态的原因"
}
```

- `suggested_category` **只是提示**，脚本不会把它当作最终类别。
- `doubt=true` 表示建议不可靠（无建议或仅弱词命中），Agent 须自行判断。
- `evidence` 是证据三态：只有 `usable` 才可直接定类；`parsed`/`found` 但无正文时须谨慎或暂缓；`missing` 一律暂缓。
- 汇总与诊断走 stderr，stdout 是纯 JSON。

### 步骤 2：Agent 判定 `pending`（全部，不是只审争议）

对每条 `pending`：

1. 读 `head`（首条用户消息）与 `tail`（末 3 条消息），判断**这件事为谁做、为什么做**，而不是"用了什么工具"。
2. 定一个类别（`工作/研究/个人/学习/待定`）与正文（项目名 + 主要事项，10–20 字为宜）。
3. `evidence != usable` → **暂缓该条**，连同原因列给用户，不得凭标题硬猜。
4. 你的判断与 `suggested_category` 不一致时，一句话说明依据（用户会看）。

**给用户看多少**：只列"你拿不准的"与"证据不足的"，其余直接进入校验。这是用户既定的偏好（B 模式）。

### 步骤 3：写入前必须过校验入口

把决策写成文件，交给脚本校验，**只写 `writable` 里的条目**：

```bash
# decisions.json
# {"decisions":[{"id":"...","category":"工作","title":"261207｜工作｜某项目尽调清单"}]}
python scripts/prepare_titles.py --validate decisions.json > verdict.json
```

脚本校验七项：id 属于本批次、同批次不重复、类别∈五类、标题结构完整、标题内类别与 `category` 一致、日期与 AR 与数据库一致、总长 ≤200；`refresh` 另校验类别与正文与原题逐字相同。

被 `rejected` 的条目**逐条看原因再修**，不得绕过校验器直接调用接口。

### 步骤 4：并发批量写入（关键提速点）

**同一轮消息里并发发多个 `DeferExecuteTool`**，不要一条一条等返回。

- 工具：`workbuddy_app_set_conversation_title`
- 参数：`conversationId`（完整 UUID）+ `title`（**必须来自 `writable`**）
- 每轮并发 10–15 条，避免单轮过多超时
- `changed=false` 计入"无需变更"；工具报错则跳过记录，不中断整批
- 接口限制：1–200 字符，换行会被转成空格

### 步骤 5：汇总

报告六项计数：**新命名**（`pending` 已写）、**重算前缀**（`refresh`）、**不变**、**HOLD**、**异常**、**cloud 跳过**，以及校验被拒数与原因。改写列表按状态分组，便于用户核对"内容有没有被动过"。

### 性能说明

| 环节 | 成本 |
| :--- | :--- |
| 脚本生成候选 | 与条数线性，本地毫秒级 |
| Agent 判定 | 每条 `pending` 都要看首尾；10–20 条通常 1 轮，积压 40–50 条 2–3 轮 |
| 写入 | 每轮 10–15 条并发，往返次数 ≈ 条数 / 12 |

**关于轮数的说明**：以上是估算，不是实测结论。真实轮数取决于单轮能稳定处理多少条，实施后应连续记录两周（待命名条数 / 轮数 / 实际纠正条数）再校准。

## 六、边界情况

| 情况 | 处理 |
| :--- | :--- |
| 标题已完全合规且日期/AR 一致 | `unchanged`，不输出、不读内容 |
| 标题**形似**已命名但缺段或类别非法 | `HOLD`：不冻结、不重包，列给用户确认 |
| 会话标题过长 | 新命名由 Agent 控制正文长度；`refresh` 补前缀后超 200 → `error`，不截断 |
| 标题为空 | 脚本给出 `head`（首条用户消息），由 Agent 提炼正文；无 `head` 则暂缓 |
| jsonl 找不到或解析失败 | `evidence != usable`，该条**暂缓**，不得凭标题硬猜 |
| jsonl 多个候选或属他人 | `HOLD`，`note` 标"归属不明"，不采用任何一份内容 |
| 用户要求改类别词表 | 改 `config.json` 的 `keywords`（影响**建议**与别名提示）或本文件第三节（影响判据定义） |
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
- 2026-12-07 v1.5.1：修正第二节幂等表残留的旧语义（原写"日期格式匹配即跳过"，与步骤 0 的三态判定矛盾）。
- 2026-12-07 v2.0.0（行为变更）：脚本不再定类。六种状态动作合同（unchanged/refresh/pending/HOLD/error/skip_cloud）；格式严格化，缺段或非法类别一律 `HOLD` 不重包；证据三态 `usable/parsed/found/missing`；jsonl 归属四条确定条件；新增 `--validate` 写入校验入口（七项校验）；AR 改浮点比较；未知枚举不再静默过滤；新增 `tests/` 回归夹具（39 条断言）。
- 2026-12-07 v1.5.0（防漂移）：标题自带日期成为唯一判定依据，输出 `pending/refresh/skip_cloud` 三态；命名后无新对话的会话硬跳过，不读内容也不重新生成；有新对话只重算日期与 AR 前缀，类别与内容冻结；新增 `--reset-config` 恢复出厂值并列出覆盖项、未知配置键告警；`--limit` 改为限制总写入条数（含 refresh）。
- 2026-12-07 v1.4.0（配置层）：新增 `config.json` 集中配置（`first_run/ar_days/backup/backup_keep/limit/keywords`），优先级为 命令行 > config > 默认；新增 `--init-config` 与首次运行引导（脚本打 `[FIRST_RUN]` 标记、Agent 一次问完三个问题后写入并置 false）；快照按 `backup_keep` 自动清理、文件名精确到秒；配置损坏自动回落默认值并告警；`config.json` 不入库，仓库只带 `config.example.json`。
- 2026-12-07 v1.3.0（同事反馈修订）：① `--json` 的 skip 条目补齐 `status/category/doubt/old_title/new_title/head/tail` 全字段；② jsonl 匹配改为完整 ID 优先 + 前 8 位兜底，并计入未命中统计；③ 末段取证由代码实现补齐为 3 条（此前文档写 3 条、代码只取 1 条）；④ 词表移除泛动词，兜底改"待定"并强制 `doubt=true`；⑤ 新增 `--doctor` 体检、`--limit N` 限量、`--backup` 旧标题快照、`--ar-days` 可调阈值；⑥ 补"首次运行"章节（Windows `python`、勿写 `/tmp`、先预览后写入）；⑦ 删除分发版中的个人库规模数字。
