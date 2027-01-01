---
name: charles-multi-agent-dev
description: "Charles 个人多 Agent 协作开发流（七维工程北极星分阶段主责 + 快速/标准/分段长任务/极限重构四模式 + 并行模式与隔离 worktree 并行开发 + 确定性快照与持久化账本/租约 + Paseo 驾驶舱原生工具与护栏 + 纯双家族跨家族盲审）。用户说「用多 Agent 开发」「按多 Agent 流程来」「拆分波次让 Codex 干」「派给 Codex CLI 执行，你来 review 和优化」「把大重构拆成波次派发」「跨工作区/跨仓库联调开发」「长时间无人值守编程」「极限重构」「性能压榨重构」「全面架构与体验重构」「按我们的多 Agent 协作经验干」，或发起大型重构、跨模块功能、性能优化和逻辑修复时使用。不要用于纯文案、错别字、简单问答、纯调研、主机或 VPN 巡检、管理 Paseo 宿主机与定时任务、单次外部第二意见或整包转交不再审收。"
metadata:
  version: "3.8.1"
---

# Charles Multi-Agent Dev

面向架构重构、跨模块/跨工作区功能、性能优化、无人值守分段长跑及日常逻辑开发的跨 Agent 协作流：**主控管架构冻结、七维质量兜底、持久化账本、Paseo 驾驶舱、双轨验收、调优补审与护栏沉淀；执行层在隔离上下文中按契约精练写码且零弹窗阻塞；任何带逻辑改动强制经确定性快照校验与跨家族盲审收口——不自写自交、不拖长尾、专打硬伤**，默认停在 `full-stop` 等用户实机签收。

## 运行模式与退出阀

| 模式 | 适用场景 | 闭环 |
|---|---|---|
| **快速模式（Fast）** | 1–3 个文件的可控逻辑改动/小修（**硬升级阀**：改动 `>5` 文件、有效变动 `>300` 行，或同时跨核心引擎与 UI 边界时，必须提示用户升级为标准波次拆解，禁硬塞进单波 Fast） | 前置门 → 直接写码与定向测 → `snapshot` → 1 轮跨家族内联单审 → 实质修补做 1 轮 `B→C` 差量审 → `full-stop` |
| **标准波次（Standard）** | 跨模块功能、重构、性能调优、跨仓联调（**硬拆阀**：单波次 `>15` 文件或 `>1,000` 净行必须拆分波次，严禁巨石波次） | 前置门 → 30 秒预扫或按需 Scout → Stage 1 冻结架构与波次 → Stage 2 写码 → Stage 3 双轨验收、分层盲审与 `archive_agent` 回收 → Stage 4–5 → `full-stop` |
| **分段长任务（Long-Run）** | 数小时或过夜无人值守任务 | **禁单次裸跑整夜 `persistent`**；每段 20–40 分钟 + 软分片租约（`policy: "slice"`） → 到点经 `+5m` 收尾宽限温和切入 `slice_reached`（本段到点，**不标红 `blocked`**） → 自动测 → `checkpoint`（`--run` 或 `--verified-cmd --exit-code`） → 持续推进（上下文由 Agent 原生压缩机制自动管理） |
| **极限重构（Extreme）** | 存量项目全量架构清债、极限性能压榨与按需 UI 升级（允许质疑并重写旧决策） | 按 `references/extreme-refactor-playbook.md` 执行：前置门（Schema v3 原生 `--mode extreme`，旧 v2 驾驶舱可显式 `--schema-version 2` 兼容）+ 持久化性能/按需 UI 基线清单入账 → 决策逆向审计与契约锁 → R1 架构/性能重构（+ 按需 UI 赛道，先冻样板页）→ 最多追加 2 轮数据驱动压榨（R2/R3，触下限或收益 `<5%` 早停）→ 同口径前后总账 → `full-stop`（长耗时叠加 `Long-Run` 单活跃租约串行切片） |
| **并行模式（Parallel）** | 外显第 5 模式与底层正交能力。Standard、Long-Run、Extreme 均可经 `execution.maxConcurrency` 与 `worktree` 叠加并行。适合同项目 2–3 个文件边界不重叠的模块在隔离 worktree 中并行写码。硬准入是 W0 公共契约冻结、静态 `ownedPaths` 零重叠、DAG 无环。共享接口未定或单文件争用时退出阀退回串行 | 前置门 → W0 契约冻结 → `wave_worktree(create)` → `wave_spawn` 两阶段预留 → 各轨只读快照盲审 → 拓扑序 `wave_worktree(integrate)` → `checkpoint --integration` → 双围栏 `wave_worktree(remove)` → `full-stop` |

- **退出阀与底线**：0→1 未验证探索原型（无稳定功能与基线）不适用极限重构与标准多波次，立即启用退出阀退回单 Agent 先做到 85% 验证方向；纯文案/错别字/注释等零逻辑改动免审。

## 双环境工具路由（Paseo 插件 vs 独立 CLI）

- **双环境工具路由**：懒加载 MCP 宿主（如 Antigravity CLI）经 `call_mcp_tool(ServerName: "paseo", ToolName: "wave_*", ...)` 调用原生驾驶舱工具，原生工具宿主直接调用 `wave_spawn`、`wave_status`、`wave_ledger`、`wave_review_ops`、`wave_run_ops`、`wave_worktree`（由插件 `agent.open.before` 注入，受管子代理不暴露）。
- **`wave_spawn` 闭环**：强制 `provider` 为 `provider/model`，绑定可信 `parent` 与 `metadata.waveCockpit`；自动为受管子代理关闭 GenUI 注入（`[paseo-plugin-genui:off]` + `PASEO_PLUGIN_GENUI_OFF=1`），并在安全校验过期租约后接管，绝不覆写活代理；结束/异常自动 `queue` 唤醒主控。唤醒摘要为盲审/Scout/顾问 12,000 字、执行层 4,000 字，并写入私有 `0o600` `wakeup-*.md` spill（最多 24 个）。`onCloseAfter` 异常关闭前自动收口匹配活跃租约。
- **编排护栏与看门狗**：`agent.permission.before` 拒绝受管无人值守子代理交互提问并引导 `BLOCKED`；`workspace.archive.before` 警告活跃租约与未推送交付；截止前对已确认完全空闲/报错的子代理提前温和收口，留 15s 静默期并守卫 `activeTurn`/`nextTurnPending`/`waitingOn`/`backgroundWork`，`error` 落 `failed`，不落 `timed_out`；活跃租约仍按 `liveness`/`slice` 规则处理。原生取消优先 `handle.cancel()`，真实失败才降级 CLI；`stop` 兼容 `done → completed`。
- **事件同步、状态与校验**：`wave_status` 返回真实 `ledgerRevision`，账本损坏或解析失败必须显式报错；`export-review` 的 `readonlySnapshot: true` 使用唯一临时目录并设 sentinel 防误删，`checkpoint --run` 运行后重采样防树漂移并驱逐验证缓存；账本顶层状态走锁内确定性归约。接续旧任务仍按 `schemaVersion` 迁移 v3。
- **并行账本路由**：`wave_ledger`/`wave_run_ops` 记录 `maxConcurrency`、`ownedPaths` 与 `integration` checkpoint。`checkpoint --integration` 绑定当前 HEAD、TREE 与 revision。跨仓非 Git 用 `ledgerPath`（CLI 用 `--file`）自举。
- **无插件 / 独立 CLI 环境时**：按需读取 `references/standalone-cli-fallback.md`，用 `<skill-dir>/scripts/wave_ops.py`、`create_agent`（`--workspace-id` 必填）与 `paseo` CLI 完成同等闭环。波次可用 `superseded` 收口，必须提供 `--next-action` 原因，且不得有活跃租约或 worktree；`upsert-wave --stage` 在同一锁内同步顶层阶段。
- **Parallel 工具闭环**：`wave_worktree` 提供 `create`/`bind`/`check-overlap`/`integrate`/`remove`。插件 `wave_spawn` 对 `role: "executor"` 传入 `recordInLedger: true` 与 `leaseTimeoutSec` 时，自动执行 `run reserve → agents.create(reservationId) → commit-reservation`，失败时 `release-reservation` 并停机归档。

## 七维工程北极星与分阶段主责

**七维工程北极星**（**高内聚 · 低依赖 · 易维护 · 强拓展** 为 Stage 1 冻结的架构防漂移 4 维，盲审以重复状态、错误依赖、冗余计算、反假绿五项与辩护型补丁等实际缺陷为准，不以“未套设计模式”作主观洁癖挑刺；**无硬伤 BUG · 性能快 · 占用低** 为盲审 P0/P1 主打的机器可硬验 3 维）：

- **高内聚**：单一职责与 `SSOT`、按功能域内聚拆解；表现层不复写核心域规则、不叠易漂移的第二套状态缓存；新实现接管即清旧代码与废弃桥接。
- **低依赖**：模块间仅通过单向窄接口交互、按需隔离副作用与外部依赖；禁反向依赖、循环引用与跨层直改内部字段；原生标准能力能简洁实现的不引重型依赖。
- **易维护**：命名直白、控制流清晰（`Guard Clauses / Early Return`）、复用优先与 `YAGNI`、边界显式失败或恢复；零源码编译告警、零临时日志桩、零凑合补丁与辩护注释。
- **强拓展**：仅对明确演进的扩展点用声明式注册表/槽位/表驱动/增量 Schema；用 `YAGNI` 刹车严防假想泛化。
- **性能快 · 占用低 · 无硬伤 BUG**：快路径无锁/缩锁粒度、消 N+1 与重复扫描、用真实壁钟 P95/P99 原值实证；内存/显存/句柄/缓存有水位上限与主动释放、闲时停轮询；前提边界与并发/取消/权限闭合，带逻辑改动必过快照验真与跨家族硬伤盲审。

**分阶段主责**：前置门（主控定安全基线、`snapshot`/脏树隔离、冻 `R1..Rn`、`ledger init --workspace-id`；接续旧 v2 账本先评估迁移至 v3）→ Stage 0/0.5（主控 30 秒预扫/按需 Scout，找根因与基准锚点）→ Stage 1（主控 Neon 冻结高内聚/低依赖/强拓展与波次）→ Stage 2（执行层干净会话控 `≤180K–200K` 按契约精练写码，机械修复 ≤5 次与逻辑返工 ≤2 轮分离）→ Stage 3（双轨验收含反假绿五点 + `TREE_B` 快照验真 + 跨家族盲审 + 普通波次最多 1 轮 `B→C` 差量审，仅 `B→C` 检出确认 P0 时可经 v3 `overrideReason` 审计触发至多 1 次定向 `C→D` 核验、严禁 `D→E` + `findings.{p0,p1}` 仅记未清硬伤、提交前清零，历史拦截由 `add-reviewer` `p0/p1/p2` 与 `verdict` 留痕 + 每波提交前用 `checkpoint` 落盘真实命令验证 + 原子 commit + `archive_agent` 回收）→ Stage 4–5（跨仓联调、护栏一进一出、Release 防泄漏冒烟、PR 预检草稿 → `full-stop`）。

**理性实证与对话自明铁律**：全流程只报可复验的工程事实与原始数据，**绝不欺骗、不报喜不报忧、零恭维**；失败、回退、抖动、异常、遗留缺陷与物理上限必须摊开原值与日志路径，严禁用编译通过、微基准或理论推导冒充真实体验结论。**对话须自明**：用直白人话把「结论、改了什么、取舍理由、体验影响、待拍板项」一次说清。

## 角色边界与纯双家族路由

| 角色 | 路由与档位 | 核心职责 | 严禁越界 |
|---|---|---|---|
| **主控** | `Gemini 4 Neon` | 前置门、预扫、Stage 1 冻结、账本与看板同步（`update_steps` / `mermaid`）、双轨验收、调优补审、去重、原子 commit、归档回收 | 跳过跨家族审直接自改/调优交付；并行共用目录；自合 `main`/推远端/自建 PR/改 `.agent-memory/` |
| **执行层** | `codex/gpt-6.3-astra`（80% `high`，15% 高耦合 `max`，`modeId: "full-access"`，窗口 `258.4K` 控 `≤180K–200K`；轻任务可按需评估 `opencode` 无弹窗否则退回 Codex） | 干净会话按 6 段 Brief 与实证符号写码、定向测与取证；机械修复 ≤5 次、同波次逻辑返工 ≤2 轮 | 凭记忆猜签名；调用 `asyncQuestions`/`request_user_input` 挂起等人；越界写入；吞告警、凑合补丁、弱化断言；擅跑全量套件；自 `commit`/`merge`/`push` |
| **盲审 / 会诊 / Scout** | **普通单审（80%）**：Codex 写 → `antigravity/gemini-4-neon (xhigh)`；Neon 写/调优 → `codex/gpt-6.3-astra (high/max)`<br>**高危并行双审（Top 20%）**：仅限并发锁/状态机、异步取消、安全权限/沙箱、持久化/迁移、跨仓破坏性协议 5 类白名单（Neon `xhigh` + Codex `high`/`max` + `--readonly-snapshot`）<br>**全员显式 `modeId: "full-access"`** | 只读审变更包/快照或摸底，紧凑输出（盲审只报 P0/P1 每条 ≤5 行，无硬伤写 `LGTM`）；阻断正常结束输出 `BLOCKED` | 改文件或跑副作用命令；长篇散文暴走；挑 P3 风格洁癖或重翻旧账 |

## 关键红线与 Gotchas

- **全员零权限弹窗**：派发 `antigravity` / `codex` 子代理一律显式 `modeId: "full-access"`（`wave_spawn` 自动补齐）；只读防误改靠 Prompt 禁令 + `verify` + `--readonly-snapshot`，绝不靠权限弹窗。
- **快照与截断门禁**：派审前 `snapshot` 冻 `TREE_B` 并 `export-review`（`--max-bytes` 超限默认退出码 `3` 返回 `filesBySize`，禁静默截断）；审后与提交前双验 `verify --expected-tree <TREE_B> [--check-staged]`。
- **长跑与调度边界**：禁止单次裸跑整夜 `persistent`，禁止本地长后台任务或 `asyncQuestions` 阻塞通知队列；`create_heartbeat` 落盘 `$PASEO_HOME/schedules/*.json` 唤醒当前主控（`create_schedule` 起独立代理不唤醒当前主控）。安全回退仅限初始干净且独占的 worktree。

## Resource Map

- `references/parallel-worktree-playbook.md`：Parallel 准入、W0 契约、worktree、预留、盲审、事务合流和双围栏。
- `references/wave-dispatch-playbook.md`：预扫/Scout、隔离、纯双家族路由、6 段 Brief 模板（含六大红线）、长跑租约与返工熔断。
- `references/review-and-perf-checklist.md`：双轨验收、七维质检与反假绿五点、快照盲审、四档分流、调优补审与护栏一进一出。
- `references/standalone-cli-fallback.md`：无插件 / 独立 CLI 环境下的 `wave_ops.py` 与 `paseo` CLI 完整命令兜底。
- `references/domain-media-perf.md`：音视频、实时渲染、GPU 与 `.app` 量化判据（按需加载）。
- `references/extreme-refactor-playbook.md`：极限重构模式专属手册（按需加载）。
- `scripts/wave_ops.py`：`snapshot`、`verify`、`export-review`、`dirty-pack`、`ledger`（含 Schema v3 `extreme`/`migrate`/`approve`、`awaiting_user`/`slice_reached` 非故障状态与审计门禁、`add-reviewer` 自动 `done` 与 `p0/p1/p2`、`checkpoint --expected-tree` / `--run` / `--verified-cmd --exit-code` 与 Monorepo 锁文件缓存、`upsert-wave --stage` 与 `superseded` 波次终态）、`run`（含 `--policy liveness|slice`、`--state slice_reached` 与 `heartbeat --extend-sec`）、`worktree`、`run reserve`/`commit-reservation`/`release-reservation`、`selftest`（91 项）。
- `evals/evals.json`：模式、账本、租约、双环境工具/兜底、驾驶舱与负触发评测集。

## Output Standard

交接严守**理性实证与对话自明铁律**，固定报告：① 分支、基线、原子提交链与账本/子代理回收状态；② 同口径性能前后原始数据（极限重构按 `Baseline → R1 → R2 → R3` 附表，UI 赛道附同视口前后对比图）；③ `R1..Rn`、反假绿修复、审查轮次与护栏增删；④ 全量门禁（含压力/异常/回归测试）与真实入口体验证据（含需用户实机确认项）；⑤ 可试用产物、运行方式与 PR 预检草稿；⑥ `full-stop` 状态（确认未合 `main`、未推远端、未自建 PR、未改 `.agent-memory/`）。
