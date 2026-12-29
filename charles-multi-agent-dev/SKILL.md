---
name: charles-multi-agent-dev
description: "Charles 个人多 Agent 协作开发流（七维工程北极星分阶段主责 + 快速/标准/分段长任务/极限重构四模式 + 确定性快照与持久化账本/租约 + Paseo v0.3 驾驶舱 + 纯双家族跨家族盲审）。用户说「用多 Agent 开发」「按多 Agent 流程来」「拆分波次让 Codex 干」「派给 Codex CLI 执行，你来 review 和优化」「把大重构拆成波次派发」「跨工作区/跨仓库联调开发」「长时间无人值守编程」「极限重构」「性能压榨重构」「全面架构与体验重构」「按我们的多 Agent 协作经验干」，或发起大型重构、跨模块功能、性能优化和逻辑修复时使用。不要用于纯文案、错别字、简单问答、纯调研、主机或 VPN 巡检、管理 Paseo 宿主机与定时任务、单次外部第二意见或整包转交不再审收。"
metadata:
  version: "3.2.1"
---

# Charles Multi-Agent Dev

面向架构重构、跨模块/跨工作区功能、性能优化、无人值守分段长跑及日常逻辑开发的跨 Agent 协作流：**主控管架构冻结、七维质量兜底、持久化账本、Paseo 驾驶舱、双轨验收、调优补审与护栏沉淀；执行层在隔离上下文中按契约精练写码且零弹窗阻塞；任何带逻辑改动强制经确定性快照校验与跨家族盲审收口——不自写自交、不拖长尾、专打硬伤**，默认停在 `full-stop` 等用户实机签收。

## 运行模式与退出阀

| 模式 | 适用场景 | 闭环 |
|---|---|---|
| **快速模式（Fast）** | 1–3 个文件的可控逻辑改动/小修 | 前置门 → 直接写码与定向测 → `snapshot` → 1 轮跨家族内联单审 → 实质修补做 1 轮 `B→C` 差量审 → `full-stop` |
| **标准波次（Standard）** | 跨模块功能、重构、性能调优、跨仓联调 | 前置门 → 30 秒预扫或按需 Scout → Stage 1 冻结架构与波次 → Stage 2 写码 → Stage 3 双轨验收、分层盲审与 `archive_agent` 回收 → Stage 4–5 → `full-stop` |
| **分段长任务（Long-Run）** | 数小时或过夜无人值守任务 | **禁单次裸跑整夜 `persistent`**；每段 20–40 分钟 + 租约 → 自动测 → `ledger checkpoint --run` → 新会话接力；主控上下文达 **300K** 强制交接 |
| **极限重构（Extreme）** | 存量项目全量架构清债、极限性能压榨与按需 UI 升级（允许质疑并重写旧决策） | 按 `references/extreme-refactor-playbook.md` 执行：前置门（账本按常规/长跑用 `--mode standard`/`long-run` 兼容 v0.3）+ 持久化性能/按需 UI 基线清单入账 → 决策逆向审计与契约锁 → R1 架构/性能重构（+ 按需 UI 赛道，先冻样板页）→ 最多追加 2 轮数据驱动压榨（R2/R3，触下限或收益 `<5%` 早停）→ 同口径前后总账 → `full-stop`（长耗时叠加 `Long-Run` 单活跃租约串行切片） |

- **退出阀与底线**：0→1 未验证探索原型（无稳定功能与基线）不适用极限重构与标准多波次，立即启用退出阀退回单 Agent 先做到 85% 验证方向；纯文案/错别字/注释等零逻辑改动免审。

## 七维工程北极星与分阶段主责

**七维工程北极星**（**高内聚 · 低依赖 · 易维护 · 强拓展** 为 Stage 1 冻结的架构防漂移 4 维，盲审以重复状态、错误依赖、冗余计算、反假绿五项与辩护型补丁等实际缺陷为准，不以“未套设计模式”作主观洁癖挑刺；**无硬伤 BUG · 性能快 · 占用低** 为盲审 P0/P1 主打的机器可硬验 3 维）：

- **高内聚**：单一职责与 `SSOT`（单一真源）、按功能域内聚拆解；表现层/UI/网关层不复写核心域规则、不叠易漂移的第二套状态缓存；新实现接管即清旧代码与废弃桥接，不留僵尸路径。
- **低依赖**：模块间仅通过单向窄接口（最小协议/Trait/句柄）交互、按需隔离副作用与外部依赖；禁反向依赖、循环引用与跨层直改内部字段；原生标准能力能简洁实现的不引重型第三方依赖。
- **易维护**：命名直白表达意图、控制流清晰（适用时 `Guard Clauses / Early Return`）、复用优先与 `YAGNI`、边界解析收敛且错误显式处理；Debug/Release 零源码编译告警、零临时日志桩、零凑合补丁与辩护型注释。
- **强拓展**：仅对明确会持续演进的扩展点采用声明式注册表、槽位、表驱动或 Schema 增量扩展，避免改爆核心分支；同时用 `YAGNI` 刹车，严防无现实需求的假想泛化与过度抽象。
- **性能快**：快路径无锁/缩锁粒度、无缓存穿透与冗余重算、排查 N+1 与重复全表扫描，以真实壁钟冷启动与稳态 P95/P99 原始数据实证。
- **占用低**：内存/显存/句柄/磁盘缓存有水位上限与主动释放闭环、闲时停轮询、零泄漏、产物精简。
- **无硬伤 BUG**：前提边界闭合、并发/异步取消/权限无漏洞、带逻辑改动必过快照验真与跨家族硬伤盲审。

**分阶段主责（不把七件事全压给执行层诱发过度设计）**：

| 阶段 | 主责角色 | 落地的北极星维度 | 阶段出口 |
|---|---|---|---|
| **共用前置门** | 主控 | **安全基线与目标闭环** | 读仓规、确认非 `main`、跑 `snapshot` 核基线与脏树归属（脏则隔离 worktree/`dirty-pack`）、冻 `R1..Rn`、跑 `ledger init` |
| **Stage 0 / 0.5** 对齐与预扫 | 主控 + 按需 Scout | **无硬伤 BUG（根因准）· 性能快（基准锚定）** | 快回路与壁钟基线锚点；30 秒静态预扫（多域复杂再派只读 Scout）摸清符号、全仓断言/docs 断链、复用原语与白名单 |
| **Stage 1** 架构与波次冻结 | 主控 `Gemini 4 Neon` | **高内聚 · 低依赖 · 强拓展** | 按需冻结 `SSOT`/单向依赖/副作用边界/扩展点、`R1..Rn`、读写白名单、实证符号签名与复用/净增预算 |
| **Stage 2** 波次精练写码 | 执行 `codex/gpt-6.3-astra` | **易维护 · 低占用（资源闭合）** | 干净会话（控 `≤180K–200K`）按冻结契约精练写码、复用优先替旧清旧、零告警/零凑合补丁、分层自愈并吐取证 |
| **Stage 3** 双轨验收与盲审 | 主控 + 跨家族盲审 | **无硬伤 BUG · 性能快 · 占用低 · 易维护（反假绿）** | **轨 A 程序检查（含反假绿五点）+ 轨 B 用户体验检查**全过 + 快照验真跨家族盲审收口 → 原子 commit + `archive_agent` |
| **Stage 4–5** 护栏、PR 与签收 | 主控 `Gemini 4 Neon` | **七维固化为长期铁门禁** | 跨仓联调与全量双轨验收、护栏一进一出、Release 防泄漏冒烟、PR 预检草稿 → `full-stop` |

**理性实证与对话自明铁律**：全流程只报可复验的工程事实与原始数据，**绝不欺骗、不报喜不报忧、零恭维**；失败、回退、抖动、内存异常、遗留缺陷与硬件/SDK 物理上限必须摊开原值与日志路径，严禁用编译通过、合成微基准或理论推导冒充真实体验结论。**对话须自明**：用直白人话把「结论、改了什么、取舍理由、体验影响、待拍板项」一次说清，不甩裸缩写、内部代号或半截黑话。

## 角色边界与纯双家族路由

| 角色 | 路由与档位 | 核心职责 | 严禁越界 |
|---|---|---|---|
| **主控** | `Gemini 4 Neon`（上下文上限 **300K** 强制交接） | 前置门、30 秒预扫、Stage 1 架构冻结、持久化账本与 Paseo 同步、双轨验收、主控调优、盲审去重、原子 commit、归档回收 | 自写逻辑或 Stage 3 实质调优未补跨家族审直接交付；并行共用目录；自合 `main`/推远端/自建 PR/改 `.agent-memory/` |
| **执行层** | `codex/gpt-6.3-astra`（80% `high`，15% 高耦合 `max`，统一 `modeId: "full-access"`，窗口 **`258.4K`** 控 **`≤180K–200K`**；轻波次/静态摸底可选 `opencode`，须先确认无权限弹窗否则退回 Codex `full-access`） | 干净会话按契约与实证符号精练写码、定向测与取证；机械修复（≤5 次）与逻辑返工（≤2 轮）分离 | 凭记忆猜签名；调用 `asyncQuestions`/`request_user_input` 挂起等人；越界写入或白名单外漫游；吞告警、凑合补丁、弱化断言；擅跑全量套件；自 `commit`/`merge`/`push` |
| **盲审 / 会诊 / Scout** | **普通单审（80%）**：Codex 写 → `antigravity/gemini-4-neon (xhigh, full-access)`；Neon 自写/调优 → `codex/gpt-6.3-astra (high, full-access)`（复杂升 `max`）<br>**高危并行双审（Top 20%）**：仅限并发锁或状态机、异步取消、安全权限或沙箱、持久化或迁移、跨仓破坏性协议 5 类白名单，派 Neon `xhigh` + Codex `high`（极深底层并发/锁升 `max`），均显式 `modeId: "full-access"` | 只读审变更包/只读快照或只读摸底，强制紧凑输出（盲审只报 P0/P1，每条 ≤5 行，无硬伤写 `LGTM`）；阻断时正常结束输出 `BLOCKED` | 改文件或跑副作用命令；长篇散文暴走；挑 P3 风格洁癖或重翻已裁决旧账 |

## 共用前置门与五阶段闭环

1. **共用前置门**：读目标仓 `AGENTS.md` / `CLAUDE.md` 与架构红线，确认不在 `main`；跑 `python3 <skill-dir>/scripts/wave_ops.py snapshot`（下文简写 `scripts/wave_ops.py`，位于本 skill 目录而非目标仓）。工作树脏时先判归属，相关 WIP 用 `dirty-pack` 无损冻结，写码只在隔离 worktree；冻结 `R1..Rn`，按需缓存 Paseo 能力，跑 `ledger init`（默认拒绝覆盖，重置才加 `--force`；接入 `paseo-wave-cockpit` 时必须传 `--workspace-id`）。
2. **Stage 0–1 · 预扫与架构冻结**：主控先做 30 秒静态预扫（多域复杂才开按需 Scout），冻结架构防漂移 4 维与 `R1..Rn`，切分 2–5 波次；并行 worktree 的 `baseBranch` 必须传完整 `refs/heads/<feature-branch>`。
3. **Stage 2 · 隔离写码与长跑租约**：1 波次 = 1 干净会话，按 6 段 Brief 模板（含六大红线）派发；派发后立即 `idle` 等通知；长跑小段挂租约与 `checkpoint --run`。
4. **Stage 3 · 双轨验收、快照盲审与归档**：
   - 先过**轨 A 程序检查**（Plan-to-Diff、机器硬验 3 维、架构防漂移 4 维与反假绿五点）与**轨 B 用户体验检查**（四维体感 + 双层多模态取证）。
   - 派审前冻 `TREE_B`，用 `export-review` 导出变更包（高危双审加 `--readonly-snapshot` 物理隔离），审后与提交前用 `verify --expected-tree <TREE_B> [--check-staged]` 验零漂移；主控实质调优必须单独冻结或提交并补跨家族审。
   - 去重 + 四档分流（初审只修聚焦 P0/P1，孤立 P2 记待办，P3 丢弃）→ 单作者修补 → 最多 1 轮 `B→C` 差量审，禁止 `D→E→F` 递归；原子提交后立即 `archive_agent`（CLI `paseo archive`）清理看板。
5. **Stage 4–5 · 联调、护栏一进一出与 `full-stop`**：跑跨仓联调与全量双轨门禁；共性缺陷下沉为仓库铁门禁并删过时规则；Release 防泄漏冒烟 + PR 预检草稿 → 停在 `full-stop`。

## wave_ops.py v3.1 账本与租约

- 账本使用跨平台排他 sidecar 锁、属主 token、原子孤儿锁/`.reclaim` 回收和单调递增 `revision`，支持多 worktree 并发写；`ledger` 与 `run` 均支持在子动作前后传 `--repo`/`--file`（仅传 `--file` 自动反推仓库）。
- `ledger checkpoint --run "<cmd>"` 真跑命令，记录退出码、耗时和摘要；按 `(tree, cmd, lockfiles)` 内容寻址缓存成功结果，`--no-cache` 强制执行，失败会清除旧成功缓存。
- `run start / heartbeat / stop / reconcile` 管理租约（`--agent-id` 必填）。超时或树漂移返回退出码 `2` 并把波次置为 `blocked`，`start --force` 接管并把旧运行写入 `runHistory`；超时运行归档按 `runId` 去重。
- `export-review --max-bytes N` 超限默认返回退出码 `3` 和按文件大小降序的 `filesBySize`，只有显式 `--allow-truncate` 才截断；`--readonly-snapshot` 隔离符号链接不越界、不改原目标权限。
- `ledger emit-paseo-metadata` 输出 `schemaVersion: 2`、`revision`、`activeRun`、`health` 和显式 `git.error`，Git 失败不会伪装成干净。
- `selftest` 覆盖 16 项故障注入，包括并发写、孤儿锁/`.reclaim` 回收、缓存、租约漂移/过期、跨仓 `--file` 定位、只读快照软链安全与截断保护。

## Paseo v0.3 驾驶舱与看板卫生

- **事件同步与兜底**：安装 `paseo-wave-cockpit` v0.3 后，服务端钩子、定期看门狗和账本文件监听会把 `.git/wave-cockpit-ledger.json`、Git 提交/推送状态、主控真实 `contextWindowUsedTokens` 同步到 `workspace.metadata.waveCockpit`。Git 手动变更通常会在下一次事件、看门狗扫描或手动刷新后体现；未安装时用 `emit-paseo-metadata` + `update_workspace` 兜底。服务端 RPC 契约：`wave-cockpit.sync`、`wave-cockpit.archive-finished`、`wave-cockpit.stop-agent`。
- **过夜看门狗与通知**：盯紧 `activeRun.deadlineAt`，超时硬停 `running` 或解除 `request_user_input_async` 阻塞，向主控发 `queue` 提醒并推桌面/手机通知；`BLOCKED`、上下文 ≥90% 或 `full-stop` 自动通知。面板支持刷新、「一键清理归档」和「停止当前段」。
- **看板卫生**：每阶段切换调 `update_steps`；`create_agent` 必传规范短 `title` 和 `labels`（`wave`/`role`/`tier`）；每波提交后立刻归档已结束且待处理的子代理，运行中、主控和当前调用会话保持保护；波次拓扑用 `mermaid` 直绘。

## Gotchas

- `create_heartbeat` 由 Paseo 调度服务写入 `$PASEO_HOME/schedules/*.json` 并在启动时恢复，心跳是 daemon background work 且 `countsAsRunning: false`。本地 Timer 不等价于 Paseo 心跳，也不是订阅恢复依据。
- 重启后先查 `list_agents` 与 `list_agent_subscriptions`，缺订阅就补 `subscribe_agent`，对被置为 `idle`/`closed` 的未完成代理再发恢复提示。订阅表本身是 SQLite durable store，不能把一次 `subscriptions_count=0` 当成纯内存清空的普遍规则。
- Codex 实测窗口为 `258.4K`，单会话控制在 `≤180K–200K`；`verify` 和高危只读快照才是防误改硬门。
- **全员零权限卡死**：经 Paseo 派发的任何 `antigravity` / `codex` 子代理（执行、Scout、盲审、会诊）**一律显式传 `settings.modeId: "full-access"`**（CLI 传 `--mode full-access`），禁省略或选用 `default`/`accept-edits`/`auto`/`plan` 触发权限审批弹窗阻塞；其他 provider 须先 `inspect_provider` 确认无人值守不弹窗（如 `opencode` 无 `full-access`，可能弹审批时退回 Codex `full-access`）。只读防误改靠 Prompt 禁令 + `verify` + `--readonly-snapshot` 物理隔离，不靠权限弹窗。
- 禁止 `asyncQuestions`、`request_user_input` 和本地长后台任务阻塞过夜波次或 Paseo 通知队列；用 `BLOCKED`、租约和 checkpoint 结束本段。
- Long-Run 禁止单次裸跑整夜 `persistent`；机械修复最多 5 次与逻辑返工最多 2 轮分开计数，同波次逻辑返工最多 2 轮。安全回退仅限初始干净且独占的 worktree。

## Resource Map

- `scripts/wave_ops.py`：`snapshot`、`verify`、`export-review`、`dirty-pack`、`ledger`、`run`、`selftest`。
- `references/wave-dispatch-playbook.md`：预扫/Scout、隔离、纯双家族路由、Paseo v0.3 同步、6 段 Brief 模板与六大红线、长跑租约协议。
- `references/review-and-perf-checklist.md`：双轨验收、机器硬验 3 维、架构防漂移 4 维与反假绿五点、快照盲审、四档分流、调优补审和护栏一进一出。
- `references/domain-media-perf.md`：音视频、实时渲染、GPU 与 `.app` 的量化判据，相关任务按需加载。
- `references/extreme-refactor-playbook.md`：极限重构模式专属手册（原始基线包、默认挑战目标 `-70%` 内存 / `-90%` 启动 / `+200%` 速度、决策逆向审计、按需 UI 赛道、1+≤2 轮压榨、早停阀与前后对比总账），仅该模式按需加载。
- `evals/evals.json`：模式、账本、租约、驾驶舱和负触发评测集。
- `agents/openai.yaml`：展示元信息和默认触发提示。

## Output Standard

交接严守**理性实证与对话自明铁律**，固定报告：① 分支、基线、原子提交链与账本/子代理回收状态；② 同口径性能前后原始数据（极限重构模式按 `Baseline → R1 → R2 → R3` 附演变对比表，启用 UI 赛道时附同视口前后对比图）；③ `R1..Rn`、反假绿修复、审查轮次与护栏增删；④ 全量门禁（含压力/异常/回归测试）与真实入口体验证据（含需用户实机确认项）；⑤ 可试用产物、运行方式与 PR 预检草稿；⑥ `full-stop` 状态（确认未合 `main`、未推远端、未自建 PR、未改 `.agent-memory/`）。
