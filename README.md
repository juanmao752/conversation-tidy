<div align="center">

# conversation-tidy

**批量重命名与自动归档 [WorkBuddy](https://www.workbuddy.cn/docs/workbuddy/Overview) 侧边栏会话的开源 Agent Skill**

[![Version](https://img.shields.io/badge/version-v2.4.0-2563EB?style=flat-square)](SKILL.md)
[![Python](https://img.shields.io/badge/Python-3.9%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS-10B981?style=flat-square)](#)
[![Dependencies](https://img.shields.io/badge/Dependencies-Zero%20(Stdlib%20Only)-059669?style=flat-square)](#)
[![CI](https://github.com/juanmao752/conversation-tidy/actions/workflows/ci.yml/badge.svg)](https://github.com/juanmao752/conversation-tidy/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/License-MIT-6B7280?style=flat-square)](LICENSE)

把几百条「进入某文件夹开始工作」「帮我改一下这个」流水账标题，一键整理成 **`YYMMDD｜事项类别｜核心内容`**，超期未聊自动加 **`AR｜`** 归档标记 —— 面向所有 WorkBuddy 用户与全行业白领，只读查库、官方接口改名、防漂移不乱改正文。

</div>

---

![WorkBuddy 会话智能重命名效果对比](https://raw.githubusercontent.com/juanmao752/skill-assets/main/conversation-tidy/01-cover.jpg)

## 它解决什么问题

WorkBuddy 会自动给每个会话生成标题，取的是你第一句话的截断。用久了侧边栏就会变成这样：

```text
进入某项目现场核查文件夹开始工作
生成汇报文档并调整格式
添加结论与建议摘要
继续上次的内容
```

标题里没有日期，没有事项归属，也看不出哪些已经过期可以归档。项目一多，找一条两周前的记录就得逐条点进去翻。

这个 Skill 把标题统一成可排序、可检索、可归档的标准格式：

| 情形 | 格式 | 示例 |
| :--- | :--- | :--- |
| 未超期 | `YYMMDD｜事项类别｜主要内容` | `261205｜写作｜公众号选题大纲` |
| 超期未聊 | `AR｜YYMMDD｜事项类别｜主要内容` | `AR｜260807｜工作｜季度复盘汇报稿` |

- **`YYMMDD`**：最后活跃日期（北京时间）
- **分隔符**：中文全角竖线 `｜`
- **事项类别**：内置 `工作` / `研究` / `个人` / `学习` / `待定`（历史标题中的 `待定` 仍是合法类别），以及你在 `config.json` 中自行新增的自定义类别
- **主要内容**：结合首尾上下文提炼的项目/主题 + 核心事项

---

## 核心特性

- **新手 3 问引导**：首次运行一次性问清归档天数、是否备份旧标题和常用词表，先体检再默认试跑 10 条，绝不一上来乱改几百条历史记录
- **全行业自由定制**：除内置类别外，支持在 `config.json` 中自由新增、随时停用自定义类别（如 `写作`、`设计`、`育儿`、`副业`），停用后旧标题依然正常刷新日期
- **首尾结合取证**：判断类别时同时读取首条用户消息 + 末 3 条消息，避免「只看开头一句」误判
- **内容冻结防漂移**：活跃日和 AR 状态一致时跳过；有新对话时只更新日期和 `AR｜` 前缀，原类别和正文一字不动
- **只读查库 + 官方接口写入**：从 `workbuddy.db` 以只读模式读取清单，经 `--validate` 批量校验后通过 WorkBuddy 内置 `workbuddy_app_set_conversation_title` 写入（`--execute` 支持优先直连本机官方 MCP 批量加速，不可用时自动回退标准工具调用），不直接改库
- **改前留快照**：写入前自动导出原始自动标题与手改标题到 `backups/`，出问题有据可查
- **零依赖跨平台**：仅使用 Python 3.9+ 标准库，已通过 Windows / macOS 双端自动化测试

---

## 第一次用也不怕改乱：新手 3 问引导

![第一次用也不怕改乱：新手 3 问引导](https://raw.githubusercontent.com/juanmao752/skill-assets/main/conversation-tidy/02-onboarding.jpg)

`config.example.json` 默认带有 `"first_run": true`。首次触发整理时，Agent 会按 [SKILL.md](SKILL.md) 走完 4 步轻引导：

1. **一次问完 3 个偏好**（不逐条打扰）：多少天算不活跃归档（默认 21 天；历史多建议 60 天；填 0 关闭 `AR｜`）、是否保留旧标题快照（默认保留）、有没有常用项目名/栏目名要加入识别词表；
2. **自动写入 `config.json` 并标记 `first_run: false`**，后续运行不再打扰；
3. **先跑 `--doctor` 只读体检**，让你看到总会话数、待命名数、超期占比与异常分布；
4. **默认用 `--limit 10` 先试跑 10 条**，确认命名与分类满意后再全量处理。

---

## 配置与自定义分类

![全行业自定义分类与灵活配置](https://raw.githubusercontent.com/juanmao752/skill-assets/main/conversation-tidy/03-customization.jpg)

复制 `config.example.json` 为 `config.json` 后修改（首次引导也会自动生成）。所有字段均可省略，省略时使用内置默认值。`config.json` 含个人偏好，已被 `.gitignore` 排除，不会进入版本库。

```json
{
  "first_run": true,
  "ar_days": 21,
  "backup": true,
  "backup_keep": 10,
  "limit": 0,
  "custom_categories": [],
  "keywords": { "工作": [], "个人": [], "学习": [], "研究": [] }
}
```

| 字段 | 含义 | 默认 |
| :--- | :--- | :--- |
| `first_run` | 首次运行标记，引导完成后改为 `false` | `true` |
| `ar_days` | 超过多少天标记 `AR｜`，`0` 表示不标记 | `21` |
| `backup` | 校验通过后是否生成旧标题快照 | `true` |
| `backup_keep` | 保留最近几份快照，`0` 表示全部保留 | `10` |
| `limit` | 默认每次处理条数，`0` 表示不限 | `0` |
| `custom_categories` | 自定义事项类别，支持单独启用和停用 | 空 |
| `keywords` | 你自己的项目名/公司名/栏目名，辅助 Agent 分类 | 空 |

**配置优先级**：命令行参数 > `config.json` > 内置默认值。

### 关于归档阈值

`ar_days` 默认 21 天。如果你的历史跨度较大、超半数会话都会被标 `AR｜`，`--doctor` 体检会主动提示，建议在 `config.json` 调高到 60（或设为 `0` 关闭并移除已有 `AR｜`）：

```json
{ "ar_days": 60 }
```

### 新增或停用自定义类别（v2.3.0+）

在 `config.json` 中添加 `custom_categories`。每个类别填写 `name`（名称）和 `description`（一句判定说明），`enabled` 省略时默认为 `true`：

```json
{
  "custom_categories": [
    {"name": "写作", "description": "公众号文章、视频脚本等面向发布的创作", "enabled": true}
  ],
  "keywords": {"写作": ["公众号初稿"]}
}
```

- **停用不伤旧标题**：将 `enabled` 设为 `false` 后，新标题不能再选该类别，但历史标题依然可以正常更新日期和 `AR｜`；
- **改名推荐做法**：新增新名称并停用旧名称；若直接删除旧条目，相关旧标题会暂缓进入 `HOLD`，补回条目即可继续刷新；
- **放心重置**：运行 `--reset-config` 恢复其他默认配置时，会保留 `custom_categories` 及启停状态。

### 自定义分类词表

可把项目代号、客户简称或常用主题放进 `keywords` 作为 Agent 的分类提示：

```json
{
  "keywords": {
    "工作": ["你的项目A", "你的公司B"],
    "个人": [],
    "学习": [],
    "研究": []
  }
}
```

---

## 安全边界与防漂移机制

![4 道安全护栏](https://raw.githubusercontent.com/juanmao752/skill-assets/main/conversation-tidy/04-safety.jpg)

### 安全边界

| 项 | 说明 |
| :--- | :--- |
| 数据库 | 只读打开（`mode=ro`），不做任何写入 |
| 标题写入 | 只走 WorkBuddy 官方接口 `workbuddy_app_set_conversation_title`，不 `UPDATE` 数据库 |
| 快照 | 写入前导出原始 `title` 与 `custom_title` 到 `backups/`，写快照失败则停止输出可写清单 |
| 不可逆 | 改名会覆盖自动标题和自定义标题，**没有自动回滚**（可对照快照逐条恢复） |
| 不支持的会话 | `transport='cloud'` 会话自动跳过（避免改动手机 App / 小程序的远端云任务标题）；已归档、已删除、当前运行会话及其他账号残留记录跳过并计数 |
| 隐私与权限 | 直连模式仅连接本机 `127.0.0.1` / `localhost` 官方 MCP 端点（不走系统代理），不打印、不落盘任何鉴权凭证，也不绕过官方工具权限；环境不支持时自动回退标准工具调用 |

**为什么要走官方接口**：WorkBuddy 有内存缓存和 WAL，直接改库可能被应用覆盖或导致多端同步冲突。

### 重复运行会改乱标题吗？

不会。判定依据写在标题里：那 6 位日期就是命名当时的最后活跃日。设计上刻意不建「已处理清单」这类状态文件——数据库本身就是唯一真相源。

| 你这一周做了什么 | 下次运行的结果 |
| :--- | :--- |
| 只开新会话，没碰旧会话 | 旧会话**全部跳过**，不读内容、不重新生成 |
| 旧会话的活跃日变了 | 只把日期前缀换成新的，类别和正文一个字不动 |
| 什么都没做，但有会话自然老化超过阈值 | 只补一个 `AR｜` 前缀 |
| 新建的会话 | 走完整首尾取证、拟定标题、校验与改名流程 |

### 已知限制

- 依赖 WorkBuddy 的内部表结构（`sessions` 表），版本大改可能失效——只会失效报错退出，不会损坏数据
- 会话记录缺失、归属不明（如多 UUID、他人 UUID 或仅有 8 位短 ID 的文件）或无可见用户正文时，暂停新命名
- 脚本本地读取证据，预览包含原标题及首尾片段，供 Agent 消费；预览和决策文件应留在本次任务的临时目录
- 待命名会话由 Agent 结合首尾证据判定类别，事项仍不明确时暂缓命名并交用户确认
- 活库读取失败时先检查 WorkBuddy 与 WAL 权限；`--doctor --immutable-snapshot` 只用于已确认静止的数据库快照
- 从源码根目录运行 `python scripts/pack.py`，生成 `dist/conversation-tidy-<版本>.zip` 并校验条目。运行包仅包含 `SKILL.md`、`README.md`、`LICENSE`、`.gitignore`、`config.example.json` 和 `scripts/prepare_titles.py`；个人配置、快照、运行 JSON、测试、文档配图、Git 元数据和打包工具留在包外

---

## 快速开始

![3 步开箱上手](https://raw.githubusercontent.com/juanmao752/skill-assets/main/conversation-tidy/05-quickstart.jpg)

### 前置条件

- 已安装 WorkBuddy，且至少运行过一次（生成 `~/.workbuddy/workbuddy.db`）
- Python 3.9 或更高版本（纯标准库，无需 `pip install` 任何第三方依赖）

> 下文以 `python` 为例。如果本机命令名为 `python3`，直接替换即可。

### 方式一：一句话让 WorkBuddy 自动安装（推荐）

直接把下面这段话发给 WorkBuddy：

> 请帮我从 https://github.com/juanmao752/conversation-tidy 下载并安装这个 Skill（如果本机没有 git，请下载最新 Release 或仓库源码 zip 包解压到我的 skills 目录）。安装完成后，引导我完成首次偏好设置，并帮我整理会话标题，先试跑 10 条。

### 方式二：手动安装

1. 克隆本仓库或下载运行包，将 `conversation-tidy` 目录放到 WorkBuddy 的 skills 目录：

   ```text
   ~/.workbuddy/skills/conversation-tidy/
   ```

2. 重启 WorkBuddy，让它识别新 Skill。
3. 在 WorkBuddy 中说「整理会话标题，先试跑 10 条」，Agent 会根据 [SKILL.md](SKILL.md) 引导配置并执行预览、校验和官方接口写入。

### 维护与校验命令行参考

在 Skill 根目录执行：

```bash
python scripts/prepare_titles.py --init-config
python scripts/prepare_titles.py --doctor
python scripts/prepare_titles.py --json --limit 10 --output "<临时目录>/preview.json"
```

`--output` 直接创建 UTF-8 文件，适用于 PowerShell。PowerShell 中如需指定非默认数据目录，可设 `$env:WORKBUDDY_HOME = Join-Path $HOME '.workbuddy'`，或将表达式换成实际目录。将示例中的 `<临时目录>` 替换成本次任务的实际临时目录，Windows 可用 `$env:TEMP` 下的独立目录。

Agent 在同一临时目录生成精简决策文件（`pending` 可只写 `{"id": "前8位唯一前缀", "category": "工作", "body": "正文"}`，`refresh` 可只写 `{"id": "前8位唯一前缀"}`，旧写法带完整 `title` 仍兼容）后，一次完成校验、快照与批量执行：

```bash
python scripts/prepare_titles.py --validate "<临时目录>/decisions.json" --batch "<临时目录>/preview.json" --output "<临时目录>/verdict.json" --execute --exec-report "<临时目录>/exec.json"
```

在 WorkBuddy 会话内运行时，`--execute` 会优先通过本机官方 MCP 批量调用改名接口；如果环境不支持、无凭证、或检测到权限/协议异常，会自动把未完成的项写入 `exec.json` 的 `pending_tool_calls`，由 Agent 逐批调用 `DeferExecuteTool` 原样补写（也可显式传 `--transport tool` 强制走工具调用模式）。预览中仅选部分会话时，决策只填写所选 ID；用 `--limit 0` 生成全量预览。待命名会话的标题、活动时间或首尾证据发生变化后，需要重新预览并校验。

---

## 目录结构

```text
conversation-tidy/
├── SKILL.md                  # Skill 定义（给 Agent 读）
├── README.md                 # 本文件（给人读）
├── LICENSE
├── config.example.json       # 配置模板
├── scripts/
│   ├── prepare_titles.py     # 候选生成与写入校验
│   └── pack.py               # 六文件运行包打包与校验入口
├── tests/                    # 跨平台自动化回归测试
└── backups/                  # 运行时生成，不入库
```

---

## License

[MIT](LICENSE)
