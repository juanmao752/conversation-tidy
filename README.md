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
- **批量高效**：脚本一次算出全部候选，LLM 只审有争议的，其余并发写入。百条量级一分钟内完成
- **首尾取证**：判断类别时读会话的首条用户消息 + 末 3 条消息，避免"只看开头"的误判
- **幂等**：已改过名的会话自动跳过，重复运行不会破坏结果
- **可回溯**：写入前自动导出旧标题快照，出问题能查
- **可配置**：归档阈值、快照开关、自定义词表都放在 `config.json`
- **零依赖**：只用 Python 3.9+ 标准库

---

## 安装

### 前置条件

- 已安装 WorkBuddy，且至少运行过一次（生成 `~/.workbuddy/workbuddy.db`）
- Python 3.9 或更高版本

> Windows 用户：下文命令中的 `python3` 请替换为 `python`。

### 步骤

1. 下载本仓库，把整个 `conversation-tidy` 目录放到 WorkBuddy 的 skills 目录：

   ```
   ~/.workbuddy/skills/conversation-tidy/
   ```

2. 重启 WorkBuddy，让它识别新 Skill。

3. 在 WorkBuddy 里说"整理会话标题"，或直接运行脚本（见下）。

---

## 快速开始

**第一次用，先体检，再试跑，最后才全量。** 不要一上来就改几百条。

```bash
cd ~/.workbuddy/skills/conversation-tidy

# 1. 生成配置文件
python3 scripts/prepare_titles.py --init-config

# 2. 体检：检查库路径、字段、数据可读性，不改任何东西
python3 scripts/prepare_titles.py --doctor

# 3. 试跑 10 条，看看分类合不合理
python3 scripts/prepare_titles.py --limit 10

# 4. 确认没问题后再全量
python3 scripts/prepare_titles.py --json
```

第 4 步输出 JSON 给 Agent 消费；如果你只想人眼看，去掉 `--json`。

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
| `keywords` | 你自己的项目名/公司名，用于分类 | 空 |

**优先级**：命令行参数 > `config.json` > 内置默认值。

`config.json` 含个人偏好，已被 `.gitignore` 排除，不会进版本库。

### 关于归档阈值

`ar_days` 默认 21 天。如果你的历史跨度很大、几乎所有会话都会被标 `AR｜`，建议调高到 60：

```json
{ "ar_days": 60 }
```

`--doctor` 在 `AR` 占比超过 50% 时会提示这一点。

### 自定义分类词表

内置词表只认通用行业词。你自己的项目代号、公司简称，写进 `keywords`：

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
- **事项类别**：`工作` / `研究` / `个人` / `学习` / `待定`
  - `待定` 是规则判不出来时的出口，会交给 Agent 复核，不会硬塞进某一类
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
- 会话记录（`projects/*.jsonl`）找不到时，分类退化为只凭标题判断，准确性下降
- 判断"主要内容"需要读会话正文，涉及隐私：脚本本地读取，不上传任何数据
- `待定` 类需要 Agent 人工复核，不能全自动

---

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
