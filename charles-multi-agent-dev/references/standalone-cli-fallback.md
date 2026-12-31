# 独立 CLI 与无插件兜底手册（Standalone Fallback）

当当前宿主**未安装 `paseo-wave-cockpit` 插件**（会话工具列表里没有 `wave_spawn` / `wave_status` / `wave_ledger` / `wave_review_ops` / `wave_run_ops`）或处于纯 CLI 环境时，按本手册使用 `scripts/wave_ops.py` 与 `paseo` CLI 完成同等闭环。

> 下文 `scripts/wave_ops.py` 均指本 skill 目录内的 `<skill-dir>/scripts/wave_ops.py`（非目标仓路径）。`ledger` 与 `run` 均支持在子动作前后传 `--repo` 或 `--file`；仅传 `--file` 时自动反推账本所属仓库。

## 1. Paseo MCP ↔ CLI 动作对照

| 动作 | Paseo MCP 工具（无插件时首选） | Paseo CLI 降级命令 |
|---|---|---|
| 创建隔离 worktree | `create_workspace(isolation:"worktree", mode:"branch-off", branchName, baseBranch:"refs/heads/...")` | `paseo workspace create --isolation worktree --mode branch-off --new-branch <b1> --base refs/heads/<b0>` |
| 派发干净子代理 | `create_agent(title, provider, initialPrompt, workspaceId?, labels?, settings:{modeId:"full-access", thinkingOptionId})` | `paseo run --provider <p/m> --mode full-access --workspace <wks> "<prompt>"` |
| 查询状态与 Token | `get_agent_status(agentId)` | `paseo inspect <agent-id> --json` |
| 硬停止运行中代理 | `cancel_agent(agentId)` | `paseo agent stop <agent-id>` |
| 归档已完结子代理 | `archive_agent(agentId)` | `paseo archive <agent-id>` |
| 更新工作区元数据 | `update_workspace(workspaceId?, title?, metadata?)` | MCP 优先 |
| 定时唤醒当前主控 | `create_heartbeat(cron, prompt, maxRuns:1)` / `delete_heartbeat` | `paseo heartbeat create --cron "..." "<prompt>"` |
| 独立外置定时代理 | `create_schedule(cron, prompt, provider?, maxRuns:1)` | `paseo schedule create --cron "..." "<prompt>"` |

- `create_agent` 必传 `title`（≤60 字符）、`provider`、`initialPrompt`（非 `prompt`）、`labels`（`wave`/`role`/`tier`）与 `settings`（`antigravity`/`codex` 必传 `modeId: "full-access"`）。
- 收到 Paseo restart notice 后，先查 `list_agents` 与 `list_agent_subscriptions`，缺订阅补 `subscribe_agent`，对未完成但已 `idle`/`closed` 的代理发恢复提示；`create_heartbeat` 落盘到 `$PASEO_HOME/schedules/*.json`，本地 Timer 不承担订阅恢复。

## 2. `wave_ops.py` 账本、检查点与租约命令

### 初始化与元数据同步兜底
```text
python3 scripts/wave_ops.py snapshot --repo <repo>
python3 scripts/wave_ops.py ledger init --repo <repo> --goal "<goal>" --mode standard|fast|long-run|extreme --workspace-id <wks-id> [--orchestrator-id <id>] [--schema-version 3]
python3 scripts/wave_ops.py ledger migrate --repo <repo> --to-version 3|2 [--force] [--override-actor "<actor>" --override-reason "<reason>"]
python3 scripts/wave_ops.py ledger approve --repo <repo> --decision approved|rejected|changes_requested --actor "<actor>" --reason "<reason>" [--scope full-stop|wave|override] [--expected-revision <rev>]
python3 scripts/wave_ops.py ledger emit-paseo-metadata --repo <repo>
```
- `ledger init` 默认拒绝覆盖已有账本（重置须加 `--force`）；接入驾驶舱时必须传 `--workspace-id`，跨仓场景保留显式 `--file`。
- 未安装 `paseo-wave-cockpit` 时，关键节点跑 `emit-paseo-metadata` 并调用 `update_workspace(title, metadata)` 同步 `workspace.metadata.waveCockpit`（保留显式 `git.error`，Git 失败不伪装成干净）。

### 验证检查点与长跑租约
```text
python3 scripts/wave_ops.py ledger add-reviewer --repo <repo> --wave-id W1 --agent-id <rev-id> --model <p/m> [--p0 0 --p1 0 --p2 0] --verdict "LGTM"
python3 scripts/wave_ops.py ledger checkpoint --repo <repo> --wave-id W1 [--expected-tree <TREE_B>] --run "<cmd>" [--timeout-sec 600] [--no-cache] --note "<summary>"
python3 scripts/wave_ops.py ledger checkpoint --repo <repo> --wave-id W1 [--expected-tree <TREE_B>] --verified-cmd "<cmd>" --exit-code 0 --note "<summary>"
python3 scripts/wave_ops.py run start --repo <repo> --wave-id W1 --agent-id <agent-id> [--workspace-id <wks-id>] --timeout-sec 1800 [--policy auto|liveness|slice] [--force]
python3 scripts/wave_ops.py run heartbeat --repo <repo> --run-id <id> [--extend-sec 300]
python3 scripts/wave_ops.py run reconcile --repo <repo> --run-id <id> [--expected-tree <sha>]
python3 scripts/wave_ops.py run stop --repo <repo> --run-id <id> --state completed|stopped|slice_reached|failed|timed_out
```
- `add-reviewer` 支持 `--p0/--p1/--p2` 留痕；未显式传 `--status` 且带有终态 `--verdict`（非 `pending`）时自动置为 `done`。
- `checkpoint` 支持 `--expected-tree` 在执行/落盘前校验工作树零漂移（漂移返回退出码 `2` 且不误跑命令）；`--run` 在独立进程组中执行并支持 `--timeout-sec`（默认 600s，严拒 `<=0`，超时 `os.killpg` 清理整棵进程树返回 `124`），按 `(tree, cmd, 12类锁文件含 Monorepo 子目录)` 缓存成功结果，失败清旧缓存；重型/流式验证完成后可用 `--verified-cmd "<cmd>" --exit-code <N>` 补录真实退出码（禁与 `--run` 混用）。
- `run start` 必填 `--agent-id`（跨 worktree 必填 `--workspace-id`，重编译仓切片建议 `≥1800s`），`--policy` 默认 `auto`（`long-run` 模式自动设为 `slice` 软分片，其余模式自动设为 `liveness` 滑动活性）；`run heartbeat --extend-sec N` 支持活跃进展持续顺延租约；`reconcile` 遇超时或树漂移返回退出码 `2` 并把波次置为 `blocked`；`run stop --state slice_reached` 将波次温和置为 `slice_reached`（不标 `blocked`），对同终态重复停机幂等成功，冲突终态明确报错（含 `runId` 与当前态）；旧运行按 `runId` 去重写入 `runHistory`。

## 3. 快照、脏包、盲审导出与自测

```text
python3 scripts/wave_ops.py dirty-pack --repo <repo> --out <dir>
python3 scripts/wave_ops.py export-review --repo <repo> --baseline <sha> --out <tmp>/review-AB.md [--readonly-snapshot <tmp>/ro-B] [--max-bytes N]
python3 scripts/wave_ops.py export-review --repo <repo> --from-tree <TREE_B> --out <tmp>/review-BC.md
python3 scripts/wave_ops.py verify --repo <repo> --expected-tree <TREE_B> [--check-staged]
python3 scripts/wave_ops.py selftest
```
- `--max-bytes N` 超限默认返回退出码 `3` 并输出按大小降序的 `filesBySize`，只有显式 `--allow-truncate` 才截断（截断包不得作为完整审查证据）。
- `--readonly-snapshot` 隔离符号链接不越界、不改外部目标权限。
- `selftest` 含 39 项故障注入、差分等价与并发压测，覆盖快照（含 porcelain v2 -z 与 temp-index 差分等价）、只读导出与 sentinel/链式软链安全、16 并发写与 `.reclaim` 回收、缓存、`checkpoint --expected-tree`（含运行后重采样防漂移与防缓存污染）与 `--verified-cmd --exit-code`、12 类锁文件（含 Monorepo 子目录）失效、`add-reviewer`（含 `--round {initial,delta}`、自动 `done` 与 `p0/p1/p2` 留痕）、确定性顶层状态归约、损坏账本结构校验、合法状态报错枚举、幂等 `run stop`、`run heartbeat --extend-sec` 滑动活性续期、`policy: liveness|slice` 双策略与 `slice_reached`/`awaiting_user` 非阻塞状态、`repairing` 租约状态保留与完成自动收口盲审者、进程组超时清理、Schema v1/v2/v3 版本保留与未知字段透传、迁移/回滚、原生 `extreme` 与审计门禁/审批及 `evals.json` 结构完整性。
