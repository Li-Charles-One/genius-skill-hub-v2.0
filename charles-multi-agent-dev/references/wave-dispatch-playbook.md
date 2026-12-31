# 波次切分、纯双家族路由、Brief 模板、长跑接力与 Paseo 驾驶舱

本文件是 **Stage 0.5 预扫与按需 Scout、脏工作树隔离、纯双家族路由、Paseo 原生工具/驾驶舱协作、6 段执行 Brief 模板（含六大红线）与返工熔断** 的操作真源。双轨验收与盲审见 `references/review-and-perf-checklist.md`，无插件/纯 CLI 命令拼接见 `references/standalone-cli-fallback.md`，音视频任务再加载 `references/domain-media-perf.md`。

## 1. Stage 0.5 预扫、按需 Scout 与隔离边界

1. **主控先做 30 秒确定性预扫**：用 `codegraph` / `rg` 扫清拟删改符号的全仓引用（含 `docs/`、测试辅助与打包脚本）、全局硬编码计数/Schema 断言、可复用原语与精确 `file:line` 签名。
2. **按需启用只读 Scout**：仅在多子系统复杂调用链、疑难性能/并发、陌生目录或跨仓协议时派 1–2 路只读 Scout（预算 3–6 分钟；支持 Wave N 期间流水线预跑 Wave N+1 Scout；全员 `modeId: "full-access"`，只读由 Prompt 与 `verify` 保障）。Scout 固定交付 4 项：① `file:line` 实证符号与最小复现；② 全仓关联断言/`docs` 断链清单；③ 可复用原语清单；④ 建议读写白名单与风险边界。
3. **脏工作树安全闸门**：先调 `wave_review_ops(action:"snapshot")`（无插件跑 `scripts/wave_ops.py snapshot`）。脏工作树严禁在主目录派发写码：无关 WIP 留在原目录另开隔离 worktree；相关前置草稿先用 `dirty-pack` 无损冻结 `wip.patch` 与 `manifest.json` 再导入隔离 worktree。并行 worktree 的 `baseBranch` 必须是完整 `refs/heads/<feature-branch>`（配独立构建缓存与测试目录）。
4. **单波次控宽、Fast 升级阀与架构冻结**：Stage 1 冻结架构防漂移 4 维（高内聚 `SSOT`/低依赖窄接口/易维护零告警/强拓展 `YAGNI`）与 `R1..Rn`；单波次控在 1–3 个核心目录、约 300–500 行有效变动、单会话 **`≤180K–200K`**（Codex 窗口 `258.4K`）。**快速模式硬升级阀**：当预期改动 `>5` 个文件或 `>300` 行有效变动，或同时跨越核心引擎与 UI 层时，立即向用户提示升级为标准波次拆解（禁把整批大规模改动硬塞进单波 Fast）。返工时若原会话 `>150K` 或已 `closed` 直接开干净 Repair 会话。跨仓任务在 Wave 1 冻结上游契约，每会话只写单一工作区。

## 2. 纯双家族模型档位与派发规则

| 场景 | 路由 | 参数与约束 |
|---|---|---|
| **主控** | `Gemini 4 Neon` | 管架构、账本、验收、调优补审与归档（上下文由 Agent 原生压缩机制自动管理） |
| **执行主力（80%）** | `codex/gpt-6.3-astra` | `{ thinkingOptionId: "high", modeId: "full-access" }`，隔离 worktree，禁交互提问 |
| **高耦合攻坚（15%）** | `codex/gpt-6.3-astra` | `{ thinkingOptionId: "max", modeId: "full-access" }`，动笔前 3 句自核目标/不变量/假设 + 属性测试 |
| **轻波次或静态摸底** | `opencode` | 仅限契约锁死轻任务（`build`）或摸底（`plan`）；Stage 0 须先确认零弹窗否则直接退回 Codex `full-access`；禁主控或盲审 |
| **普通单审（80%）** | Codex 写 → `antigravity/gemini-4-neon`<br>Neon 自写/调优 → `codex/gpt-6.3-astra` | Neon `xhigh` / Codex `high`（复杂升 `max`），均 `modeId: "full-access"`；内联变更包优先 1 轮直审，紧凑 P0/P1 输出 |
| **高危并行双审（Top 20%）** | Neon `xhigh` + Codex `high`（极深并发/锁升 `max`） | 双方均 `modeId: "full-access"`；仅限并发锁/状态机、异步取消、安全权限/沙箱、持久化/迁移、跨仓破坏性协议 5 类白名单；账本记一句依据；用 `--readonly-snapshot` 物理隔离 |
| **差量复审 / `BLOCKED` 会诊 / Scout** | 按作者跨家族单路（Scout 优先 Neon/Codex） | 均 `modeId: "full-access"`；差量审喂 `B→C` 只验原清单；会诊只喂现场与契约、不喂辩解、只出最小方案 |

> **Stage 0 能力门与派发收口**：一次性查 `list_hosts`、`list_profiles`、`inspect_provider` 缓存本轮。**有插件时优先调 `wave_spawn`**（自动传可信 `parent`、写 `metadata.waveCockpit` 与 `labels`、对 Codex/Antigravity 补齐 `full-access`，并在子代理结束或异常关闭时自动 `queue` 唤醒主控）；无插件时按 `references/standalone-cli-fallback.md` 调 `create_agent` 或 `paseo` CLI。派发后主控立即 `idle` 等通知（禁挂本地 `schedule` 或长后台进程），禁止执行层用 `send_agent_prompt` 发常规交接。

## 3. Paseo 驾驶舱、看板卫生与长跑租约

- **实时可视化与归档**：每次 Stage/Wave 切换调 `update_steps`；波次拓扑用 `mermaid` 直绘；子代理规范短标题（`[W1·Exec]` / `[W1·Review·Neon]`）与 `labels`（`wave`/`role`/`tier`）。账本必须绑定 `--workspace-id`（`wave_ledger(action:"init")` 自动补齐），跨仓保留显式 `ledgerPath`。原子提交后立即 `archive_agent` 清理看板，面板「一键清理归档」会先保护运行中/主控/当前会话。
- **插件工具与护栏闭环（`paseo-wave-cockpit` v0.5+）**：
  - 5 个原生工具：`wave_spawn`（受管派发 + 自动唤醒；强制 `provider` 为 `provider/model`，`tier` 仅盲审档位 `single|dual`，可选 `recordInLedger: true` + `leaseTimeoutSec`/`leasePolicy` 合批落盘盲审者/执行者与租约）、`wave_status`（账本/Git/返工预算 + `schemaVersion`/`upgradeRecommended` 升级提示 + 只读交接包）、`wave_ledger`（`init`/`set-state`/`upsert-wave`/`add-reviewer`/`migrate`/`approve`；`set-state`/`upsert-wave` 强校合法状态枚举 `pending|scouting|executing|reviewing|repairing|awaiting_user|slice_reached|committed|done|blocked|full-stop`，等用户拍板用 `awaiting_user`、长跑切片到点用 `slice_reached`、严禁混入 `blocked`；`upsert-wave` 用 `workspaceId` 定位账本、用可选 `waveWorkspaceId` 记录隔离 worktree，波次置为 `committed`/`done` 自动收口未结束盲审者；`add-reviewer` 支持 `p0`/`p1`/`p2` 且带终态 `verdict` 时自动置 `status: "done"`，不适用参数在返回 `ignoredFields` 中显式提示）、`wave_review_ops`（`snapshot`/`verify`/`dirty-pack`/`export-review`）、`wave_run_ops`（`checkpoint` 支持 `expectedTree` 执行前防漂移、`runCmd` 短测缓存或 `verifiedCmd` + `exitCode` 补录流式验证，以及 `run start/heartbeat/reconcile/stop`，`start` 支持 `policy: "auto"|"liveness"|"slice"` 自动保留波次 `repairing` 状态并按 `agentId` 解析真实 `workspaceId`，`stop` 支持 `slice_reached`，`heartbeat` 支持 `extendSec` 延长租约）。插件 `agent.open.before` 同时向主控会话注入紧凑参数速查（非磁盘 `mcp/paseo/wave_*.json`），写操作成功后立即刷新 `workspace.metadata.waveCockpit` 并确认 watcher 签名避免重复扫描。
  - 双策略看门狗、自动收口与两道护栏：受管子代理在 `turn.after` 正常完成/失败时，插件**自动把绑定的 `activeRun` 收口为 `completed`/`failed`** 并刷新投影（杜绝干完活忘关租约导致的幽灵超时）。看门狗严格区分两种策略：① **`liveness`（Fast/Standard/短时 Extreme 默认）**：按连续无进展时长（默认 15 分钟 `stallInactivitySec`）判断——只要子代理仍在推进就**不限次数自动滑窗续期、绝不按总时长误杀**；若子代理已 `idle` 且无待决权限（如重启错过 `turn.after`），温和收口为 `completed` 不标 `blocked`；只有连续无进展超过阈值、卡权限或异常报错才硬停落盘 `timed_out` → `blocked`。② **`slice`（`Long-Run` 默认，或 `Extreme` 过夜切片显式指定）**：时间片到点若仍在收尾先给 1 次 `+5m` 宽限；宽限后仍活跃则温和暂停落盘 **`slice_reached`**（波次进入「本段到点」，不标红「卡住了」），发温和提醒唤醒主控落盘 `checkpoint` 接续下一段；仅已无进展卡死时落盘 `timed_out` → `blocked`。`agent.permission.before` 自动拦截受管无人值守子代理的 `request_user_input_async` 等交互提问；`workspace.archive.before` 对活跃租约与未推送 `full-stop` 交付弹出归档警告。唤醒摘要按角色分级（盲审/Scout/顾问 5,000 字，执行层 2,500 字），减少额外 `get_agent_activity` 拉取。
  - 无插件环境使用 `references/standalone-cli-fallback.md` 中的 `emit-paseo-metadata` + `update_workspace`、`create_heartbeat` 与 `wave_ops.py` CLI 兜底。
- **租约分层与长跑切片基线**：**Fast / Standard / 有人值守短时 Extreme 默认不强制挂定时租约**（仅在需要活性看护时挂 `policy: "liveness"`，不会按总时长误杀活跃执行）；**Long-Run（及过夜 Extreme）必挂 `policy: "slice"` 软分片租约**，严禁单次裸跑整夜 `persistent`，拆成 20–40 分钟小段并挂 `wave_run_ops(action:"start", policy:"slice")`（必填 `agentId`，插件自动解析真实 `workspaceId`）。**重编译/混合语言仓库（Rust / Swift / C++ / Xcode）切片时长下限 `≥1800s`（30m），严禁设 `900s` 触发构建中途切片**。段末按耗时选择 `checkpoint`：`<30s` 可缓存快测用 `runCmd`（独立进程组超时保护 + 12 类锁文件递归扫描含 Monorepo 子目录，失败清旧缓存），重型/流式测试跑完后 1 秒用 `verifiedCmd + exitCode` 补录（均支持 `expectedTree` 防漂移）。上下文由各 Agent 原生压缩管理，无需人为按 300K 强切主控会话。`reconcile` 遇超时或树漂移返回退出码 `2` 并置波次 `blocked`。

## 4. 波次下发 Brief 6 段标准模板（含六大红线）

```markdown
# Wave <编号> · <一句话目标>

## 1. 工作区、环境与零弹窗纪律
- 唯一写入工作区与分支：`<绝对路径>`，分支 `<branch>`，基线 `<baseline-sha>`（禁切分支、禁 commit/merge/push）
- 工具链与缓存：`<精确环境变量与构建目录>`（禁在仓内建脏缓存）
- 零弹窗硬规则：严禁调用 `request_user_input` / `asyncQuestions` 挂起等人；真实阻断直接输出结构化 `BLOCKED` 正常结束本轮。

## 2. 计划条目、架构锚点与预算
- `R1..Rn` 量化目标与 Stage 1 冻结的架构边界（高内聚 `SSOT`/替旧清旧、单向窄接口/禁反向与循环依赖、仅按已冻结扩展点增量扩展、用 `YAGNI` 禁契约外抽象）
- 实证符号锚点（`file:line` → 精确签名/错误码/Schema）与优先复用原语清单
- 变动体量与净增方向；上下文控 `≤180K–200K`（窗口 `258.4K`）；明确不做项（高耦合先用 3 句自核目标/不变量/假设）

## 3. 文件读写边界
- 允许写入（新增/修改/删除）：`<精确文件列表>`（含预扫确认的 docs 链接或计数断言）
- 允许只读白名单：`<精确路径>`；严禁改写白名单外文件（含 `.agent-memory/`）

## 4. 分层内环验证（机械修复 vs 逻辑返工分离）
- 核心测试（3–5 项不变量/边界测；修 Bug 先写失败测；高耦合补属性/模糊测）+ 零告警构建 + 定向快测 + 运行时取证
- 自愈预算解耦：机械修复（编译/lint/格式/夹具笔误/白名单断链）最多 **5 次**；同一逻辑卡壳最多 **2 轮**即报 `BLOCKED`；全绿即停，禁擅跑全量套件。

## 5. 六大红线
1. 不做契约外抽象或优化，不无闭环开 `persistent`。
2. 严禁调交互提问挂起等人，严禁擅跑全量回归。
3. 不改白名单外文件（含 `.agent-memory/`），不猜写未核实签名。
4. 不 `git commit`、不合 `main`、不推远端。
5. 不吞编译告警、不留调试桩、不写凑合补丁加辩护注释。
6. 不弱化断言、不 mock 敷衍、不跳过测试、不隐瞒阻塞或漏报副作用。

## 6. 交接清单格式
仅作本轮最终正常回复输出（禁 `send_agent_prompt`）：① `R1..Rn` 对照、完整变更清单、复用原语与清理旧路径；② 最终一次构建/快测/取证真实输出摘要、产物路径与修复轮次；③ 留给主控的 2–4 个风险关注点（或 `BLOCKED` 阻塞点与备选方案）。
```

### Repair Brief 精简模板（≤10 行 · 专防修补发散与次生回归）

```markdown
# Repair <Wave-ID> · Round <1|2>（基线 TREE_B=<sha>）
- 工作区与分支：`<绝对路径>` / `<branch>`（禁 commit/push/交互提问；只改下方白名单）
- 聚焦硬伤（≤6 条，仅 P0/P1）：
  1. `[P0/P1] file:line · 根因 · 最小修复动作`
- 明确不动（Deferred P2 / 防发散红线）：`<列出延后的 P2 与已通过模块>` — 严禁顺手捎带 P2、重构已通过代码或新抽共享抽象。
- 必跑验证：`<仅指定定向回归测试 + 零告警编译命令>`；全绿即停，回复逐条对照与命令原值摘要。
```

## 5. 导出审查、返工熔断与自测

- **返工硬上限与 Repair 降噪（绑定波次，换会话不重置）**：同波次逻辑返工最多 **2 轮**，单作者修补，使用上方 Repair Brief 只列聚焦 P0/P1（≤6 条）并禁重构已通过部分；**单轮 `>4` 项或跨模块高耦合 Repair 严禁捎带 P2 或顺手新抽共享抽象**。普通波次限 1 轮 `B→C` 差量审，仅 `B→C` 检出确认 P0 时允许通过 v3 `overrideReason` 审计触发至多 1 次定向 `C→D` 核验（禁 `D→E`）。安全回退仅允许初始干净且独占的 worktree，否则完整保留现场标 `BLOCKED` 转跨家族只读会诊。
- **快照与截断保护**：派审前 `snapshot` 冻 `TREE_B` 并 `export-review`（高危双审加 `readonlySnapshot`），修补后只导 `fromTree: TREE_B` 的 `B→C` 差量；`maxBytes` 超限默认退出码 `3` 并返回 `filesBySize`，仅显式 `allowTruncate` 截断；审后与提交前均验 `verify(expectedTree: TREE_B, checkStaged: true)`，且提交前用 `checkpoint`（带 `expectedTree` 防漂移，`runCmd` 或 `verifiedCmd` + `exitCode`）落盘验证证据。
- **自测**：改动 `scripts/wave_ops.py` 后必跑 `python3 scripts/wave_ops.py selftest`（31 项故障注入与评测清单校验全绿）。
