---
name: genius-flomo
description: "Genius flomo 笔记与思维外脑（基于 flomo MCP）：查看、检索与按标签浏览笔记；整理对话想法并按个人风格起草、确认后写入或修改/升维笔记（含长文防截断与双链规范）；基于指定日期笔记与相关旧笔记生成可讨论的「昨日回声」；维护本机私有表达画像与偏好（~/.config/genius-flomo/profile.md）。用户说「看看我的 flomo」「搜一下我记过的……」「记一下 / 存到 flomo」「扫描对话里值得存的内容」「更新/升维某条 flomo」「昨日回声 / 看看昨天的 flomo / 每日回顾」「初始化或刷新我的 flomo 画像」时使用。不要用于项目进度、开发任务与代码库工作记忆（用 genius-weplaning），不要用于飞书云文档与多维表格（用 genius-lark-use），不要用于普通聊天总结、本地 Markdown/Obsidian/Office 文档编辑，也不要在未获授权时擅自读取或写入 flomo。"
metadata:
  version: "1.0.0"
---

# Genius flomo

通过 flomo MCP 高效、克制地操作用户的 flomo 笔记库，兼顾「直连极速查询」与「按个人规范沉淀、修改与回顾」。

所有个人写作风格与偏好仅存于本机私有文件 `~/.config/genius-flomo/profile.md`（Windows：`%USERPROFILE%\.config\genius-flomo\profile.md`），不写入 skill 包本身。

## Start Here

先按用户意图路由到唯一主模式，再按需加载对应细则：

| 模式 | 典型触发 | 需要先读 | 核心动作 |
|:--|:--|:--|:--|
| **1. 查与读（Read / Search）** | 「看看我的 flomo」「搜一下……」「看某标签」「今日每日回顾」 | 无需读画像，直接调 MCP | `memo_search`、`tag_tree`、`tag_search`、`get_daily_review`；查看长文细节时补 `memo_batch_get` |
| **2. 记与存（Save / Draft）** | 「记一下」「存到 flomo」「扫描对话里值得存的」 | 本机 `profile.md` + `references/save-and-edit.md` | 按用户风格和现有标签起草，默认先确认再调用 `memo_create` |
| **3. 改与升维（Edit / Promote）** | 「把这条更新/补进母卡」「整理重命名标签」 | 本机 `profile.md` + `references/save-and-edit.md` | **先用 `memo_batch_get` 拉取完整原文**，展示改动范围并确认后再调用 `memo_update` 或 `tag_rename` |
| **4. 昨日回声（Daily Echo）** | 「昨日回声」「看看昨天的 flomo」「回顾昨天笔记」「基于某天出回声」 | 本机 `profile.md` + `references/daily-echo.md` | 拉取目标日 memo + 混合检索相关旧 memo，只输出 1 条聚焦新旧张力的可讨论回声，不写日报 |
| **5. 画像维护（Profile）** | 「初始化 / 刷新 / 迁移 flomo 画像」「为什么写得不像我」 | `references/profile-guide.md` | 按时间窗采样真实 memo，更新 `Expression Profile`，绝不擅自改动 `User Preferences` |

## Non-Negotiables

- **只读直通，不绕弯。** 单纯查询、浏览或搜笔记时直接调 MCP，不强行触发画像初始化或长流程。
- **修改长文前必拉全文（防截断覆写）。** `memo_search`、`get_daily_review`、`memo_recommended` 超过 500 字符会截断正文并标记 `content_truncated: true`。调用 `memo_update` 前，若目标笔记被截断或未读取过完整正文，必须先调用 `memo_batch_get` 获取全文。
- **写入默认先确认。** 除非用户本轮明确要求「直接写入 / 别确认了」或本机 `profile.md` 的 `User Preferences` 明确授权，`memo_create`、`memo_update`、`tag_rename` 前必须先展示草稿或变更摘要，获同意后再执行。
- **遵守 flomo 真实格式与标签克制。** 写入前核对 `get_format_guide`（仅支持 `**加粗**`、`<mark>高亮</mark>`、`<u>下划线</u>`、有序/无序列表，禁止 `# 标题`、`> 引用`、代码块与表格）。标签直接写在正文内；优先用 `tag_tree` / `profile.md` 复用已有标签，置信度不足时宁缺毋滥，不凭空创造新标签。双链使用 `https://v.flomoapp.com/mine/?memo_id={id}`。
- **两类画像严格分层。** `Expression Profile` 从真实样本学习；`User Preferences`（如提醒模式、自动保存范围、回声数量、无张力是否沉默）只能由用户明确确认后写入，严禁从笔记内容反推授权。
- **无证据不编造。** MCP 不可用、样本读取失败或找不到相关旧笔记时直说失败原因，不伪造回顾或假装已加载个人画像。

## MCP Tools Map

- **检索与浏览**：`memo_search`（支持 `keywords` 空格 AND、`start_date`/`end_date`、`tag`、`has_tag`、`from`、`limit`≤50）、`memo_batch_get`（按 `id` 列表拉完整全文）、`memo_recommended`（按笔记 `id` 找语义相关旧笔记）、`get_daily_review`（今日每日回顾）。
- **标签与规范**：`tag_tree`（查层级标签树）、`tag_search`（模糊查标签）、`get_format_guide`（官方格式规范）、`get_tag_guide`（官方标签规范）。
- **记忆上下文**：`memory_user`（稳定身份与偏好）、`memory_context`（近期项目与关注）——仅用于避免误解背景，不替代真实 memo 风格样本或证据。
- **写入与变更**：`memo_create`、`memo_update`（支持 `local_updated_at` 防并发冲突）、`tag_rename`。

## Gotchas

- **不要把相对时间写进 `keywords`。** `memo_search` 的 `keywords` 是多词 AND 全文检索；筛昨天或近期必须用 `start_date` / `end_date`（ISO 日期，如 `2026-12-02`），否则结果为空或错漏。
- **相关笔记靠 `id` 不是旧版文档里的 `slug`。** 拉相关旧笔记应直接把 `memo_search` 返回的 `id` 传给 `memo_recommended`。
- **防误覆写截断正文。** 对任何返回 `content_truncated: true` 的笔记直接拼一段文字然后 `memo_update`，会把省略掉的中间几百上千字永久抹掉；先 `memo_batch_get` 是不可跳过的硬门禁。
- **宽标签噪声高。** 在昨日回声检索旧笔记时，单个宽泛总标签会带回大量无关记录；优先用 `memo_recommended` 和窄子标签，避免把同词无关系当成「来自过去的呼应」。
- **个人隐私与仓库分离。** 不要把用户的真实标签、笔记原文或个人画像写进本 skill 目录；所有用户私有数据只落在 `~/.config/genius-flomo/profile.md`。

## Resource Map

- `references/save-and-edit.md`：保存提醒判断标准、草稿风格规范、标签优先级、长文修改/升维流程与双链写法。
- `references/daily-echo.md`：昨日回声完整流程（时间窗过滤、混合检索预算、关系质量排序、降级规则与自检）。
- `references/profile-guide.md`：本机私有画像状态检查、初始化/刷新采样规则、旧版 `flomo-shared/profile.md` 迁移说明与标准模板。
- `evals/evals.json`：触发边界与行为回归测试用例。
- `agents/openai.yaml`：Codex / UI 元数据配置。

## Output Standard

- **查与读**：按时间或主题简明呈现命中笔记（保留关键原话、标签、日期与原文链接），不赘述无关规则。
- **记与改**：写入前展示完整草稿（含目标标签）或变更对比；写入后仅返回 memo `id` / 链接与实际结果，不额外扩写。
- **昨日回声**：聚焦 1 条新旧张力，必须给出昨日依据、旧笔记依据、两者关系与唯一的收尾问题；缺旧证据时明示为「昨日观察」，无张力时简短说明或沉默。
- **画像维护**：报告 `updated_at`、采样时间窗、样本数与本次更新的维度；若因权限或 MCP 问题走降级路径，明确说明未使用个性化画像。
