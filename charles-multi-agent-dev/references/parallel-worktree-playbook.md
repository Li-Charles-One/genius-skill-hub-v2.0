# Parallel Worktree Playbook

本手册把 Parallel 作为外显第 5 模式，并把 `execution.maxConcurrency`、隔离 worktree、路径所有权和事务合流组合成一个可恢复闭环。命令参数以当前 `wave_ops.py` 和 Paseo `wave_worktree` 工具声明为准。

## 1. 准入与退出阀

- 只在同一项目能切出 2–3 个边界清晰、文件集合互不重叠的模块时启用。
- 每个波次必须声明静态 `ownedPaths`。路径按 `/` 规范化，不能是绝对路径、空串、`.`、`..`、`.git` 或通配符。
- `ownedPaths` 按段前缀比较。`src/api` 与 `src/api-v2` 不重叠，`src/api` 与 `src/api/routes` 重叠。
- 各轨 worktree 物理路径必须不同。主仓和 lane 不能被同一个物理目录复用。
- 所有 `dependsOn` 必须存在，依赖图必须无环。活动轨的依赖必须已集成。
- 公共 Schema、类型、路由和跨模块接口必须在 W0 冻结。未冻结时退回串行。
- 同文件争用、零到一探索、单轨收益不足、公共契约频繁变化时退回串行。
- 发现 symlink 越出 worktree 或越出所属路径、gitlink `160000`、rename 任一端越界时立即停止。
- 发现单文件争用或 DAG 成环时不强行拆分。先做 W0 或恢复单主线。

## 2. W0 契约冻结清单

1. 在集成主分支完成公共类型、接口、Schema、事件格式和路由契约。
2. 运行定向编译与契约测试，确认主仓工作树干净。
3. 记录 `HEAD` 作为 `baseSha`，并记录集成分支名。
4. 初始化 parallel 账本，设置 `maxConcurrency` 与 `integrationBranch`。
5. 为每个 lane 写入唯一 `waveId`、`dependsOn`、`ownedPaths` 和目标分支。
6. 不要在 lane 中重复修改 W0 契约。契约变化必须暂停并回到集成主线重冻。
7. 仅从同一个 `baseSha` 创建 worktree。不要用当前脏树作为隐含基线。

示例

```text
python3 scripts/wave_ops.py ledger init --repo <repo> --goal "parallel delivery" --mode parallel --max-concurrency 3 --integration-branch main --workspace-id <owner>
python3 scripts/wave_ops.py ledger upsert-wave --repo <repo> --wave-id W1 --owned-paths src/api,tests/api --depends-on ""
python3 scripts/wave_ops.py ledger upsert-wave --repo <repo> --wave-id W2 --owned-paths src/jobs,tests/jobs --depends-on "W1"
python3 scripts/wave_ops.py worktree create --repo <repo> --wave-id W1 --base <baseSha> --branch wave/W1 --path <lane-path> --owned-paths src/api,tests/api
```

- `ledger init` 的真实参数是 `--mode parallel`、`--max-concurrency` 和 `--integration-branch`。
- `upsert-wave` 使用逗号分隔的 `--owned-paths`，依赖使用逗号分隔的 `--depends-on`。
- Paseo 工具对应 `wave_ledger` 的 `action: "init"` 与 `action: "upsert-wave"`。

## 3. Paseo 原生 worktree 与依赖环境

- Paseo 轨道使用 `isolation: "worktree"` 和 `mode: "branch-off"` 从 W0 基线建出分支。
- `wave_worktree(action: "create")` 负责记录分支、`baseSha`、worktree、`ownedPaths` 和 sentinel。
- `wave_worktree(action: "bind")` 用于把已经由 Paseo 建好的 worktree 绑定到账本。`origin: "paseo"` 时必须提供非空 `waveWorkspaceId` 或工具声明对应的工作区字段。
- `wave_worktree` 的真实输入字段是 `action`、`workspaceId`、`ledgerPath`、`repoPath`、`waveId`、`baseBranch`、`branch`、`worktree`、`waveWorkspaceId`、`origin`、`baseSha`、`ownedPaths`、`mode`、`dryRun`、`force`、`deleteBranch` 和 `overrideReason`。
- `create` 使用 `waveId`、`baseBranch`、`branch`、`ownedPaths`，`bind` 使用 `waveId`、`worktree`、`waveWorkspaceId`、`origin`、`baseSha`、`ownedPaths`，`integrate` 使用 `waveId`、`mode`、`dryRun`，`remove` 使用 `waveId`、`force`、`deleteBranch`。`check-overlap` 可只传定位字段。
- 创建与绑定都校验幂等键、HEAD、共同 Git 目录和 sentinel。失败时执行补偿，不留下半绑定波次。
- 受管 sentinel 写在 worktree 的 Git 元数据目录中，不污染工作树状态。
- 当前分支必须等于 lane 分支，且不能等于 `integrationBranch`。Paseo workspace 不能等于 owner workspace，也不能被另一个活动波次复用。
- 复用原生 Paseo workspace 时保留 `workspaceId`、分支和账本路径的对应关系。不要手工写入假的归档确认。
- 多 worktree 的 `node_modules`、`.venv`、`target` 和构建缓存要评估磁盘与锁竞争。优先每轨独立依赖目录或受控缓存。
- 严禁仓外符号链接。全树 symlink 扫描会检查 ignored、untracked、tracked 和 `node_modules`，仓外目标一律拒绝。
- 指向同一 worktree 内部的相对依赖链接可以保留，前提是不会从 `ownedPaths` 子树跳到其他所有权区域。
- 不要用仓外符号链接替代依赖目录。需要共享依赖时使用包管理器缓存或复制可验证的构建产物。

## 4. 并行派发与所有权防踩踏

### 4.1 两阶段预留

1. 插件模式由 `wave_spawn`（`recordInLedger: true`、`leaseTimeoutSec`）内部在账本锁内执行 `run reserve → agents.create(reservationId) → run commit-reservation`。
2. 插件会把代理绑定到 lane `workspaceId`，创建失败、崩溃或 TTL 到期时自动 `release-reservation`，并执行停机与归档补偿。
3. `wave_run_ops` 不暴露 `reserve` 动作。只有无插件 CLI 兜底时，主控才手工调用 `wave_ops.py run reserve`、`commit-reservation` 和 `release-reservation`。
4. CLI 预留成功后才创建代理，提交时传入 `reservationId` 与 `agentId`。禁止先创建代理再检查并发槽位，禁止覆盖其他活动的 `agentId` 或 lease。

CLI 形状

```text
python3 scripts/wave_ops.py run reserve --repo <repo> --wave-id W1 --timeout-sec 1800 --ttl-sec 120 --policy liveness
python3 scripts/wave_ops.py run commit-reservation --repo <repo> --reservation-id <R> --agent-id <A> --workspace-id <lane-wks>
python3 scripts/wave_ops.py run release-reservation --repo <repo> --reservation-id <R> --reason "spawn failed"
```

`wave_spawn` 仍要求 `provider: "provider/model"`、`waveId`、角色和 prompt。原生工具负责把 reservation 关联到 lane workspace，CLI 兜底由主控显式传入 workspace。

### 4.2 所有权检查

- 预留、启动、绑定、合流和提交完成门禁都要重新检查 `ownedPaths`。
- 检查 Git 工作树和 `baseSha..HEAD` 的双端变化。rename 或 copy 的旧路径和新路径都算触及。
- `git diff --name-status -z -M` 与 `git diff --raw -z` 结果必须都落在所属路径内。
- `git status --porcelain=v2 -z` 的 rename type 2 记录必须同时校验 `path` 与 `orig_path`。
- 全树 `git ls-files --stage -z` 检查 mode `120000` 和 `160000`。子模块 gitlink 在并行轨中拒绝。
- `-uall` 语义下的 untracked 文件、ignored 文件和隐藏目录也必须纳入扫描。
- 任何物理路径同一、路径前缀重叠、gitlink、symlink escape 或越界变更都返回失败并保留现场。
- 依赖图检查使用 `dependsOn` 的拓扑序。依赖波次必须处于 `committed` 或 `done`，有 worktree 的依赖还必须 `integrationStatus: "integrated"`。

## 5. 各轨独立只读快照盲审

- 每条赛道在自己的 worktree 完成写码、测试和提交，先冻结 `TREE_B`。
- 用 `wave_ops.py export-review --repo <lane-path> --baseline <sha> --out <tmp>/review-AB.md --readonly-snapshot <dir>` 导出审查包。
- 高风险轨使用 `--readonly-snapshot` 产生独立临时目录。盲审者不得进入可写 lane 目录。
- 盲审输入包含基线、变更、`ownedPaths`、命令结果和依赖状态。审查者只报 P0/P1，干净时写 `LGTM`。
- 审后在 lane 中执行 `verify --expected-tree <TREE_B>`，检查没有二次改动或漏暂存。
- 审查发现越界或路径污染时，不在盲审目录修文件。回到 lane 修复，再冻结新的快照并重新审查。
- 每轨的 `laneCommitSha`、`snapshotTreeB` 和 `lastVerifiedTree` 保留为不可变审查证据。

## 6. 拓扑序事务合流与集成门禁

- 先运行 `worktree check-overlap`，再按 `dependsOn` 拓扑序调用 `wave_worktree(action: "integrate")`。
- 合流支持 `mode: "ff"` 或 `mode: "rebase"`。CLI 对应 `worktree integrate --mode ff|rebase`。
- 每次合流使用四阶段 journal，阶段是 `started`、`rebased`、`landed`、`ledger_recorded`。
- journal 写入 Git common dir，主仓 Git 锁先于账本锁，恢复时不能 `git reset --hard`。
- `ff` 快路径只在集成 HEAD 等于 lane 的 `baseSha` 时执行 `merge --ff-only`。
- `rebase` 路径冲突时无损 `rebase --abort`，记录 `integrationStatus: "conflict"`，保留 lane 现场并阻断后续轨。
- 发生变基时保留 `laneCommitSha`。写入新的 `integratedCommitSha`，并置 `requiresPostIntegrationVerify: true`。
- 只要 `integratedCommitSha !== laneCommitSha`，就必须在干净主集成仓先做联合回归。
- 运行 `ledger checkpoint --integration --run <cmd>`，或使用 `--verified-cmd <cmd> --exit-code 0`。
- 集成 checkpoint 绑定当前 HEAD、TREE 和账本 revision。验证前后树漂移或工作树脏时失败。
- 只有 `integrationVerification` 与当前干净主仓的 HEAD、TREE 一致且 `requiresPostIntegrationVerify` 为 `false`，才允许 `full-stop`。`ledgerRevision` 仅作验证时留痕，不阻断后续 `worktree remove`。

合流命令示例

```text
python3 scripts/wave_ops.py worktree check-overlap --repo <repo>
python3 scripts/wave_ops.py worktree integrate --repo <repo> --wave-id W1 --mode rebase
python3 scripts/wave_ops.py ledger checkpoint --repo <repo> --integration --run "make test"
```

### 双围栏拆除

1. 先确认没有 running 或 reserving 的 active run，波次已 `integrated` 或明确 `abandoned`，worktree 干净。
2. 调用 `wave_worktree(action: "remove")`，服务端先进入 `archive_pending`，再等待 Paseo 归档确认。
3. Paseo 返回非空 `archivedAt` 且 refresh 确认后，服务端写入 `workspace_archived` 和 confirmation。
4. CLI 可分两步执行 `worktree prepare-remove` 与 `worktree finalize-remove --removal-token <tok>`。
5. `finalize-remove` 校验 token、sentinel 和 Paseo confirmation，再执行 `git worktree remove`、`prune` 与可选删分支。
6. 双围栏完成后置 `worktreeState: "removed"`，清掉路径与 workspace 绑定，保留归档审计记录。
7. 任一门禁失败时不强制删除。保留 journal、worktree 和账本现场供恢复。

## 7. 正交叠加模式

- **Standard + Parallel**：标准波次按模块分轨。公共契约冻结后以 2–3 条 lane 写码，拓扑合流后统一回归。
- **Long-Run + Parallel**：每条 lane 使用 `policy: "slice"` 的软切片租约。切片到点写 `slice_reached`，交接后继续同一波次或安全释放槽位。
- **Extreme + Parallel**：R1 架构与性能重构可按模块并行，R2/R3 只在主集成线按同口径基准回归与压榨。
- 任一叠加模式都共享 `maxConcurrency`、`ownedPaths`、DAG、symlink 安全边界、快照审查、集成 checkpoint 和双围栏。
- `fast` 模式并发上限固定为 1。`parallel` 默认 3，其余模式默认 1，显式配置只能在真实槽位范围内增加。

## 恢复速查

- 预留中断：用 `ledger status`（或 `wave_status`）查 `activeRuns` 中的 `reservationId`。未过期崩溃预留用 `run release-reservation --reservation-id <R>` 释放，过期预留会在下次锁内写入自动回收。
- 合流中断：重新执行 `worktree integrate`，先让 journal 恢复器判定阶段，不手工 reset。
- 归档中断：保留 `removalToken`，先让 Paseo 完成 archive confirmation，再续跑 `finalize-remove`。
- 集成验证失败：保持 `requiresPostIntegrationVerify`，修复主线后重新执行 `checkpoint --integration`。
- 任何无法证明 HEAD、TREE、所有权或 journal 状态的情况都停在 blocked，禁止宣称 full-stop。
