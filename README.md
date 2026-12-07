# conversation-tidy

批量重命名 WorkBuddy 侧边栏的会话标题，把几百条"进入XX文件夹开始工作""添加结论与建议摘要"这类流水账，整理成可检索、可归档的统一格式。

> 面向 [WorkBuddy](https://www.workbuddy.cn/docs/workbuddy/Overview) 用户。不是通用改名工具。

---

## 它解决什么问题

WorkBuddy 会自动给每个会话生成标题，取的是你第一句话的截断。用久了你会发现侧边栏变成这样：

```
进入某项目现场核查文件夹开始工作
生成市值管理Word汇报文档
添加结论与建议摘要
了解微博抓取工具运行方式
```

标题里没有日期，没有项目归属，看不出这件事属于工作还是个人。项目一多，找一条两周前的记录就得挨个点进去翻。

这个 Skill 把标题统一成：

```
YYMMDD｜事项类别｜主要内容
```

超期未活跃的会话额外加 `AR｜` 前缀标记归档：

```
AR｜260807｜工作｜某项目现场核查-访谈
261130｜研究｜微博数据抓取与验收
261204｜工作｜某项目定增汇报稿
```

**效果**：按日期排序、按项目检索、一眼看出哪些该归档。

---

## 特性

- **只读数据库**：清单从 `workbuddy.db` 以只读模式读取，不写数据库
- **写入走官方接口**：标题修改全部通过 WorkBuddy 内置的 `workbuddy_app_set_conversation_title`，不直接改库
- **批量校验**：脚本生成候选，Agent 复核新命名，只按当前校验通过的清单调用官方接口
- **首尾取证**：判断类别时读会话的首条用户消息 + 末 3 条消息，避免"只看开头"的误判
- **幂等且防漂移**：活跃日和 AR 状态一致时跳过。前缀需要更新时保留原类别和正文
- **可回溯**：写入前自动导出旧标题快照，出问题能查
- **可配置**：归档阈值、快照开关、自定义类别和提示词放在 `config.json`
- **零依赖**：只用 Python 3.9+ 标准库

---

## 安装

### 前置条件

- 已安装 WorkBuddy，且至少运行过一次（生成 `~/.workbuddy/workbuddy.db`）
- Python 3.9 或更高版本

> 下文以 `python` 为例。如果本机的命令名是 `python3`，用它替换。

### 步骤

1. 下载本仓库，把整个 `conversation-tidy` 目录放到 WorkBuddy 的 skills 目录：

   ```
   ~/.workbuddy/skills/conversation-tidy/
   ```

2. 重启 WorkBuddy，让它识别新 Skill。

3. 在 WorkBuddy 里说"整理会话标题"，或直接运行脚本（见下）。

---

## 快速开始

在 WorkBuddy 中说「整理会话标题，先试跑 10 条」。Agent 会根据 [SKILL.md](SKILL.md) 生成预览、拟定新标题并校验，然后用官方接口写入通过项。首次运行会先确认归档和快照设置。

维护时可在 Skill 根目录执行：

```bash
python scripts/prepare_titles.py --init-config
python scripts/prepare_titles.py --doctor
python scripts/prepare_titles.py --json --limit 10 --output "<临时目录>/preview.json"
```

`--output` 直接创建 UTF-8 文件，适用于 PowerShell。PowerShell 中如需设置数据目录，可用 `$env:WORKBUDDY_HOME = Join-Path $HOME '.workbuddy'`，或将表达式换成实际目录。将示例中的 `<临时目录>` 替换成本次任务的实际临时目录，Windows 可用 `$env:TEMP` 下的独立目录。

Agent 在同一临时目录生成决策文件后，使用同一份预览校验：

```bash
python scripts/prepare_titles.py --validate "<临时目录>/decisions.json" --batch "<临时目录>/preview.json" --output "<临时目录>/verdict.json"
```

终端命令只提供预览和可写清单。实际改名由 WorkBuddy 内的 Agent 调用官方接口。预览中仅选部分会话时，决策只填写所选 ID。用 `--limit 0` 生成全量预览。待命名会话的标题、活动时间或首尾证据发生变化后，需要重新预览并判断。

---

## 配置

复制 `config.example.json` 为 `config.json` 后修改。所有字段可省略，省略时用内置默认值。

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
| `first_run` | 首次运行标记，引导完成后改 `false` | `true` |
| `ar_days` | 超过多少天标记 `AR｜`，`0` 表示不标记 | 21 |
| `backup` | 是否生成旧标题快照 | `true` |
| `backup_keep` | 保留最近几份快照，`0` 表示全留 | 10 |
| `limit` | 默认处理条数，`0` 表示不限 | 0 |
| `custom_categories` | 自定义事项类别，支持启用和停用 | 空 |
| `keywords` | 你自己的项目名/公司名，用于分类 | 空 |

**优先级**：命令行参数 > `config.json` > 内置默认值。

`config.json` 含个人偏好，已被 `.gitignore` 排除，不会进版本库。

### 关于归档阈值

`ar_days` 默认 21 天。如果你的历史跨度很大、几乎所有会话都会被标 `AR｜`，建议调高到 60：

```json
{ "ar_days": 60 }
```

`--doctor` 在 `AR` 占比超过 50% 时会提示这一点。

### 新增或停用类别

在现有的 `config.json` 中加入 `custom_categories`。每个类别填写名称和一句判定说明，`enabled` 省略时默认为 `true`。

```json
{
  "custom_categories": [
    {"name": "写作", "description": "公众号文章、视频脚本等面向发布的创作", "enabled": true}
  ],
  "keywords": {"写作": ["公众号初稿"]}
}
```

停用时把 `enabled` 改为 `false`。旧标题仍可更新日期和 `AR｜`，新标题只使用启用的类别。要改名，就新增新名称、停用旧名称。直接删除旧条目后，相关旧标题会暂缓处理，补回条目即可继续刷新。运行 `--reset-config` 会保留自定义类别及其启停状态。

### 自定义分类词表

项目代号和公司简称可放进 `keywords` 作为 Agent 的分类提示：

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

## 命名规则

| 情形 | 格式 |
| :--- | :--- |
| 未超期 | `YYMMDD｜事项类别｜主要内容` |
| 超期 | `AR｜YYMMDD｜事项类别｜主要内容` |

- **`YYMMDD`**：最后活跃日期（北京时间）
- **分隔符**：中文全角竖线 `｜`
- **事项类别**：`工作` / `研究` / `个人` / `学习` / `待定`，以及配置中的自定义类别
  - 历史标题中的 `待定` 仍是合法类别
- **主要内容**：项目名 + 主要事项

---

## 安全边界

| 项 | 说明 |
| :--- | :--- |
| 数据库 | 只读打开（`mode=ro`），不做任何写入 |
| 标题写入 | 只走 WorkBuddy 官方接口，不 `UPDATE` 数据库 |
| 快照 | 写入前导出旧标题到 `backups/`，仅供追溯 |
| 不可逆 | 改名会覆盖自动标题和自定义标题，**没有自动回滚** |
| 不支持的会话 | cloud / Genie app / cloud assistant 类型自动跳过 |

**为什么要走官方接口**：WorkBuddy 有内存缓存和 WAL，直接改库可能被覆盖或导致多端同步冲突。

---

## 已知限制

- 依赖 WorkBuddy 的内部表结构（`sessions` 表），版本大改可能失效——只会失效，不会损坏数据
- 会话记录缺失、归属不明或无可见的用户正文时，暂停新命名。仅有短 ID 的文件也会暂缓
- 脚本本地读取证据，预览包含原标题及首尾片段，会由 Agent 消费。预览和决策文件都应留在本次任务的临时目录
- 待命名会话由 Agent 结合首尾证据判定类别。事项仍不明确时暂缓命名，交用户确认
- 活库读取失败时先检查 WorkBuddy 与 WAL 权限。`--doctor --immutable-snapshot` 只用于已确认静止的数据库快照
- 从源码根目录运行 `python scripts/pack.py`，生成 `dist/conversation-tidy-<版本>.zip` 并校验条目。运行包仅包含 `SKILL.md`、`README.md`、`LICENSE`、`.gitignore`、`config.example.json` 和 `scripts/prepare_titles.py`。个人配置、快照、运行 JSON、测试、Git 元数据和打包工具留在包外

---

## 重复运行会改乱标题吗

不会。判定依据写在标题里：那 6 位日期就是命名当时的活跃日。

| 你这一周做了什么 | 下次运行的结果 |
| :--- | :--- |
| 只开新会话，没碰旧会话 | 旧会话**全部跳过**，不读内容、不重新生成 |
| 旧会话的活跃日变了 | 只把日期前缀换成新的，类别和内容一个字不动 |
| 什么都没做，但有会话自然老化超过阈值 | 只补一个 `AR｜` 前缀 |
| 新建的会话 | 走完整命名流程 |

设计上刻意不建"已处理清单"这类状态文件——状态文件会和数据库脱节，脱节就会误判。数据库本身是唯一真相源。

## 目录结构

```
conversation-tidy/
├── SKILL.md                  # Skill 定义（给 Agent 读）
├── README.md                 # 本文件（给人读）
├── LICENSE
├── config.example.json       # 配置模板
├── scripts/
│   └── prepare_titles.py     # 批量预生成候选标题
└── backups/                  # 运行时生成，不入库
```

---

## License

[MIT](LICENSE)
