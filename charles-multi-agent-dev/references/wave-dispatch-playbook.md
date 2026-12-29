# 波次切分、纯双家族路由、Brief 模板、长跑接力与 Paseo v0.3

本文件是 **30 秒静态预扫与按需 Scout、脏工作树隔离、纯双家族模型路由、Paseo v0.3 驾驶舱与 MCP ↔ CLI 对照、6 段执行 Brief 模板（含六大红线）、长跑租约与安全熔断** 的操作真源。双轨验收、七维质检与盲审裁决见 `references/review-and-perf-checklist.md`，音视频任务再加载 `references/domain-media-perf.md`。

## 1. Stage 0.5 预扫、按需 Scout 与隔离边界

1. **主控先做 30 秒确定性预扫**：用 `codegraph` / `rg` 扫清拟删改符号的全仓引用（含 `docs/`、测试辅助与打包脚本）、全局硬编码计数/Schema 断言、可复用原语与精确 `file:line` 签名。
2. **按需启用只读 Scout**：仅在多子系统复杂调用链、疑难性能/并发、陌生目录或跨仓协议时派 1–2 路只读 Scout（预算 3–6 分钟；支持 Wave N 期间流水线预跑 Wave N+1 Scout；派发 `antigravity` / `codex` 一律显式 `modeId: "full-access"` 防查码或跨目录读取触发权限审批卡死，只读由 Prompt 与 `verify` 保障）。Scout 固定交付 4 项：① `file:line` 实证符号与最小复现；② 全仓关联断言/`docs` 断链清单；③ 可复用原语清单；④ 建议读写白名单与风险边界。
3. **脏工作树安全闸门**（下文 `scripts/wave_ops.py` 均指本 skill 目录内的 `<skill-dir>/scripts/wave_ops.py`，非目标仓路径）：

   ```text
   python3 scripts/wave_ops.py snapshot
   ```

   脏工作树严禁在主目录派发写码：无关 WIP 留在原目录另开隔离 worktree；相关前置草稿先用 `dirty-pack --out <dir>` 无损冻结 `wip.patch` 与 `manifest.json` 再导入隔离 worktree。并行 worktree 的 `baseBranch` 必须是完整 `refs/heads/<feature-branch>`（配独立构建缓存与测试目录）。
4. **单波次控宽与架构冻结**：Stage 1 冻结架构防漂移 4 维（高内聚 `SSOT`/低依赖窄接口/易维护零告警/强拓展 `YAGNI`）与 `R1..Rn`；单波次控在 1–3 个核心目录、约 300–500 行有效变动、单会话 **`≤180K–200K`**（Codex 实测窗口 `258.4K`）。返工时若原会话 `>150K` 或已 `closed` 直接开干净 Repair 会话。跨仓任务在 Wave 1 冻结上游契约，每会话只写单一工作区。

## 2. 纯双家族路由与 Paseo MCP ↔ CLI 对照

### 2.1 纯双家族模型档位表

| 场景 | 路由 | 参数与约束 |
|---|---|---|
| **主控** | `Gemini 4 Neon` | 上下文上限 **300K** 强制交接；管架构、账本、验收、调优补审与归档 |
| **执行主力（80%）** | `codex/gpt-6.3-astra` | `{ thinkingOptionId: "high", modeId: "full-access" }`，隔离 worktree，禁交互提问 |
| **高耦合攻坚（15%）** | `codex/gpt-6.3-astra` | `{ thinkingOptionId: "max", modeId: "full-access" }`，动笔前 3 句自核目标/不变量/假设 + 属性测试 |
| **轻波次或静态摸底** | `opencode` | 仅限契约锁死、边界极清的轻任务（`modeId: "build"`）或静态摸底（`modeId: "plan"`）；因 `opencode` 无 `full-access`（`isUnattended`）模式，Stage 0 须确认其本机权限配置不会弹审批，否则直接退回 `codex/gpt-6.3-astra`（`modeId: "full-access"`）；禁主控或盲审 |
| **普通单审（80%）** | Codex 写 → `antigravity/gemini-4-neon`<br>Neon 自写/调优 → `codex/gpt-6.3-astra` | Neon `{ thinkingOptionId: "xhigh", modeId: "full-access" }` / Codex `{ thinkingOptionId: "high", modeId: "full-access" }`（复杂升 `max`）；内联变更包优先 1 轮直审，紧凑 P0/P1 输出 |
| **高危并行双审（Top 20%）** | Neon `xhigh` + Codex `high`（极深底层并发/锁升 `max`） | 双方均显式 `modeId: "full-access"`；仅限 5 类白名单：并发锁或状态机、异步取消、安全权限或沙箱、持久化或迁移、跨仓破坏性协议；账本写一行依据；用 `--readonly-snapshot` 物理隔离 |
| **差量复审 / `BLOCKED` 会诊 / Scout** | 按作者跨家族单路（Scout 优先 Neon/Codex） | 一律显式 `modeId: "full-access"`；差量审喂 `B→C` 只验原清单；会诊只喂现场与契约、不喂辩解、只出最小方案 |

> **零权限弹窗铁律**：经 Paseo 派发任何 `antigravity` 或 `codex` 子代理（执行、Scout、盲审、会诊）**一律显式传 `settings.modeId: "full-access"`**（CLI 传 `--mode full-access`），严禁省略或选 `default`/`accept-edits`/`auto`/`plan`（均非 `isUnattended: true`，读变更包/快照外目录或跑只读命令极易弹权限审批把后台卡死）。若调用其他 provider，Stage 0 须先调 `inspect_provider` 选其 `isUnattended: true` 模式或确认零弹窗，否则回退双家族 `full-access`。审查与 Scout 会话只读、只报紧凑 P0/P1（每条 ≤5 行，无硬伤写 `LGTM`），防误改由 Prompt 禁令 + `wave_ops.py verify` + 高危 `--readonly-snapshot` 物理隔离保障，**绝不靠权限弹窗做只读拦截**。

### 2.2 Stage 0 能力门与 MCP ↔ CLI 对照

Stage 0 一次性查 `list_hosts`、`list_profiles`、`inspect_provider` 缓存本轮（核实各目标 provider 的 `isUnattended: true` 模式，确认 `antigravity`/`codex` 均用 `modeId: "full-access"`）。`create_agent` 必传 `title`（≤60 字符）、`provider`、`initialPrompt`（非 `prompt`），并传 `labels` 与 `settings`（含 `modeId` 与 `thinkingOptionId`）。派发后主控立即 `idle` 等通知（禁挂本地 `schedule` 或长后台进程，防阻塞 Paseo 通知队列）；禁止执行层用 `send_agent_prompt` 发常规交接。

若收到 Paseo restart notice，先查 `list_agents` 和 `list_agent_subscriptions`。缺订阅时补 `subscribe_agent`，对重启后显示 `idle`/`closed` 且未完成的代理显式发送恢复提示。Paseo 原生 `create_heartbeat` 已落盘到 `$PASEO_HOME/schedules/*.json`，可作为巡检兜底；本地 Timer 不承担订阅恢复。

| 动作 | Paseo MCP 工具（首选） | Paseo CLI 降级命令 |
|---|---|---|
| 创建隔离 worktree | `create_workspace(isolation:"worktree", mode:"branch-off", branchName, baseBranch:"refs/heads/...")` | `paseo workspace create --isolation worktree --mode branch-off --new-branch <b1> --base refs/heads/<b0>` |
| 派发干净子代理 | `create_agent(title, provider, initialPrompt, workspaceId?, labels?, settings:{modeId:"full-access", thinkingOptionId})` | `paseo run --provider <p/m> --mode full-access --workspace <wks> "<prompt>"` |
| 查询状态与 Token | `get_agent_status(agentId)` | `paseo inspect <agent-id> --json` |
| 硬停止运行中代理 | `cancel_agent(agentId)` | `paseo agent stop <agent-id>` |
| 归档已完结子代理 | `archive_agent(agentId)` | `paseo archive <agent-id>` |
| 更新工作区元数据 | `update_workspace(workspaceId?, title?, metadata?)` | `paseo workspace` / MCP 优先 |
| 定时唤醒当前主控 | `create_heartbeat(cron, prompt, maxRuns:1)` / `delete_heartbeat` | `paseo heartbeat create --cron "..." "<prompt>"` |
| 独立外置定时代理 | `create_schedule(cron, prompt, provider?, maxRuns:1)` | `paseo schedule create --cron "..." "<prompt>"` |

## 3. Paseo v0.3 驾驶舱、看板卫生与长跑租约

- **实时可视化与归档**：每次 Stage/Wave 切换调用 `update_steps`；波次拓扑用 `mermaid` 围栏直绘；`create_agent` 必传规范 `title`（`[W1·Exec]` / `[W1·Review·Neon]`）与 `labels`（`wave`、`role`、`tier`）。接入驾驶舱的账本必须传 `--workspace-id <wks-id>` 绑定主工作区，跨仓场景还要保留显式账本路径，避免同目录多会话串台。
- **Paseo v0.3 事件同步与兜底**：安装 `paseo-wave-cockpit` v0.3 后，服务端钩子、账本文件监听和定期看门狗会同步 `.git/wave-cockpit-ledger.json`、Git 提交/推送状态和主控 `contextWindowUsedTokens` 到 `workspace.metadata.waveCockpit`（RPC：`wave-cockpit.sync`、`wave-cockpit.archive-finished`、`wave-cockpit.stop-agent`）。Git 手动变更会在下一次事件、看门狗扫描或手动刷新后体现。未安装时在关键节点运行 `python3 scripts/wave_ops.py ledger emit-paseo-metadata` 并调 `update_workspace(title, metadata)` 兜底。原子提交后主控立即归档本波已结束且待处理的子代理，面板会先展示保护说明并要求确认。
- **过夜看门狗与长跑硬边界**：看门狗盯紧 `activeRun.deadlineAt`，超时硬停 `running` 或解除 `request_user_input_async` 阻塞，向主控发 `queue` 提醒并推桌面/手机通知；`BLOCKED`、上下文 ≥90% 与 `full-stop` 自动通知。长跑严禁单次裸跑整夜 `persistent`，拆成 20–40 分钟小段，段末真实执行：

```text
python3 scripts/wave_ops.py ledger checkpoint --wave-id W1 --run "<cmd>" --note "<summary>"
```

`checkpoint --run` 记录退出码、耗时、摘要并按 `(tree, cmd, lockfiles)` 缓存成功结果（`--no-cache` 强制重跑，失败清旧成功缓存）。主控上下文到 300K 时落盘 checkpoint、同步工作区并换新主控。

看门狗租约使用。`ledger` 与 `run` 均支持在子动作前后传 `--repo` 或 `--file`；仅传 `--file` 时自动反推账本所属仓库。

```text
python3 scripts/wave_ops.py run start --wave-id W1 --agent-id <agent-id> [--workspace-id <wks-id>] --timeout-sec 1800
python3 scripts/wave_ops.py run heartbeat --run-id <id>
python3 scripts/wave_ops.py run reconcile --run-id <id> [--expected-tree <sha>]
python3 scripts/wave_ops.py run stop --run-id <id> --state completed
```

`--agent-id` 是必填项（供看门狗硬停与面板「停止当前段」使用）；跨 worktree 时 `--workspace-id` 必填。`reconcile` 省略 `--expected-tree` 默认比对 `startTree`。超时或树漂移返回退出码 `2` 并把波次置为 `blocked`；已有运行时需 `run start --force` 接管，旧运行按 `runId` 去重归档到 `runHistory`。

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

## 5. 导出审查、返工熔断与自测

- **返工硬上限（绑定波次，换会话不重置）**：同波次逻辑返工最多 **2 轮**，单作者修补，Repair Brief 只列聚焦 P0/P1（≤6 条）并禁重构已通过部分。安全回退仅允许初始干净且独占的 worktree，否则完整保留现场标 `BLOCKED` 转跨家族只读会诊。
- **导出与截断保护**：派审前冻 `TREE_B` 导出 `A→B`（高危双审加 `--readonly-snapshot`），修补后只导 `B→C`；`--max-bytes N` 超限默认退出码 `3` 并输出 `filesBySize`，仅显式 `--allow-truncate` 截断；审后与提交前均跑 `verify --expected-tree <TREE_B> [--check-staged]`。
- **账本与自测**：账本默认写入 `.git/wave-cockpit-ledger.json`（`init` 防误覆盖，跨平台排他锁 + 孤儿锁/`.reclaim` 回收 + 单调 `revision`，`emit-paseo-metadata` 保留显式 `git.error`）。交付前运行：

```text
python3 scripts/wave_ops.py selftest
```

该自测包含 16 项故障注入，覆盖快照、只读导出与软链安全、脏包、账本覆盖保护、并发写与 `.reclaim` 回收、checkpoint 缓存、跨仓 `--file` 定位、租约生命周期、漂移或过期和截断拒绝。
