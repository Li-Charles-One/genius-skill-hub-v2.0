# 本机私有画像指南（Profile Guide）

本文件管理 `genius-flomo` 的用户私有画像文件，路径固定在用户本机配置目录下，与 skill 源码仓库隔离：

- macOS / Linux：`~/.config/genius-flomo/profile.md`
- Windows：`%USERPROFILE%\.config\genius-flomo\profile.md`

## 1. 状态判定与处理

读取画像前先判断状态：

| 状态 | 判定条件 | 处理策略 |
|:--|:--|:--|
| `fresh` | `profile_status: generated`、`updated_at: YYYY-MM-DD` 距今 ≤ 30 天、无占位文本 | 直接使用 |
| `stale` | 结构有效，但 `updated_at` 距今 > 30 天 | 当前任务照常使用不阻塞；完成后轻提示可刷新 |
| `missing` | 文件不存在 | 若本机存在旧版 `~/.agents/skills/flomo-shared/profile.md` 可询问迁移；否则征得同意后初始化；拒绝则降级保守模式 |
| `empty` / `invalid` | 仍有待填充占位、字段损坏或日期无法解析 | 不可信；征得同意后修复/重建，或降级保守模式并明说 |

## 2. 初始化与刷新采样规则

刷新 `Expression Profile` 时，按顺序采样真实 flomo 数据（**不要只读最近几条**，避免被短期项目或临时情绪带偏）：

1. **标签全景**：调用 `tag_tree(limit=200)` 掌握现有标签层级与命名习惯。
2. **近期与跨期真实 memo**：
   - 调用 `memo_search(limit=50)`（若全库 ≤ 50 条即覆盖全量；若库较大，则分别按最近 7–14 天取 5–10 条、最近 3–6 个月分窗取 20–40 条）。
   - 调用 `get_daily_review()` 补充 3–5 条历史回顾样本。
   - 若正在处理某个特定话题，可再按话题补查 3–5 条。
3. **背景校准（辅助）**：可读取 `memory_user` / `memory_context` 避免误读背景，但**标签与写法必须来自真实 memo 样本**。

提炼维度（写入 `Expression Profile`）：
- **Save Tendencies**：用户常记哪几类主题，哪些只做临时孵化、哪些会沉淀为长期母卡。
- **Format Habits**：标签在首行还是文末、标题与高亮（`<mark>` / `**粗体**`）用法、列表与段落习惯、出处格式、常见字数区间。
- **Tag Habits**：核心标签体系、层级命名格式、单条通常挂几个标签、新想法默认落点、哪些宽标签不滥用。
- **Draft Style**：口语/冷静/思辨/口播等语气边界，是否保留原话、具体数字或流程箭头。
- **Save Value Judgment**：什么值得存、什么属于噪音不该存。

## 3. 写入边界与安全

- **绝不覆盖 `User Preferences`**：刷新 `Expression Profile` 时原样保留已有 `User Preferences`，除非用户明确要求修改某项偏好。
- **绝不存原始 dump**：只记录提炼后的模式与规则，不把大段笔记原文或敏感隐私照搬进画像。
- **绝不写入 skill 仓库**：始终写到 `~/.config/genius-flomo/profile.md`（Windows：`%USERPROFILE%\.config\genius-flomo\profile.md`）。
- 刷新完成后，简短汇报：`updated_at`、采样时间窗、样本数，以及本次新增或变化的维度。

## 4. 旧版迁移

如果用户从旧版 `flomo-shared/profile.md` 迁移：
- 保留 `Expression Profile` 和用户明确确认过的 `User Preferences`；
- 丢弃任何一次性运行状态（如上次提醒时间、临时计数器）；
- 若目标 `profile.md` 已存在，先征得确认再合并，不静默覆盖。

## 5. 标准模板

首次初始化时按以下结构创建 `~/.config/genius-flomo/profile.md`：

```markdown
# flomo 个人画像

profile_status: generated
profile_kind: genius_flomo_profile
schema_version: 4
updated_at: YYYY-MM-DD
sample_window: YYYY-MM-DD ~ YYYY-MM-DD
sample_count: 0

## Expression Profile

### Save Tendencies
- （按真实样本总结常记的主题与卡片流向）

### Format Habits
- （标签位置、高亮/粗体、列表、出处与长度习惯）

### Tag Habits
- （现有标签体系、层级命名、复用意愿与默认落点）

### Draft Style
- （语气、信息密度、原话保留习惯）

### Save Value Judgment
- 值得保存：……
- 不适合保存：……

## User Preferences

这些字段只能在用户明确确认后修改，禁止从 memo 样本反推。

### Save Reminder

- reminder_mode: confirm_before_save
- auto_save_scope: none

### Daily Echo

- default_target_date: yesterday
- max_echo_count: 1
- silence_when_no_tension: true
```
