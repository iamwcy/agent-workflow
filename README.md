# Agent Workflow Kit

把“需求 → 规格 → 方案 → 独立评审 → 实现 → 测试 → 报告”做成一条可恢复、可审计、有轮次上限的流水线。

配套的结论文档：[`docs/需求开发模式报告.md`](docs/需求开发模式报告.md)。

---

## 1. 它解决什么问题

手工在 Claude Code、Codex、pi 之间复制粘贴，有三个问题：

1. 上下文在每次转述中丢失；
2. “持续确认”没有终止条件；
3. 测试可能被实现者改弱，从而“通过”。

这套工具的做法：

- **文件是唯一事实源**：每个阶段只通过 `.agent-workflow/tasks/<task>/` 下的产物交接；
- **一个 orchestrator 驱动**：`pipeline.py` 负责调用 agent、等待、检查产物、控制轮次；
- **测试冻结**：测试文件在实现前生成并记录哈希，实现/修复阶段改动测试会直接失败；
- **人工 gate**：spec 和 plan review 后需要人工确认（可用 `--yes` 跳过）；
- **可恢复**：每阶段状态写入 `state.json`，失败后修好再 `run` 会从失败的阶段继续。

---

## 2. 目录结构

```
agent-workflow/
├── README.md
├── config.example.toml         # 配置示例（复制为 config.toml 后修改）
├── pipeline.py                 # 编排器
├── docs/
│   └── 需求开发模式报告.md
├── templates/                  # 人工可读的产物模板
│   ├── spec.md
│   ├── plan.md
│   ├── review.md
│   ├── test-report.md
│   └── report.md
├── prompts/                    # 发给各 agent 的指令
│   ├── _contract.md
│   ├── 01-spec.md
│   ├── 02-plan.md
│   ├── 03-review-plan.md
│   ├── 04-revise-plan.md
│   ├── 05-tests.md
│   ├── 06-implement.md
│   ├── 07-verify.md
│   ├── 08-fix.md
│   └── 09-report.md
├── examples/
│   └── request.example.md
└── tasks/                      # 运行时任务注册表（.gitignore，自动生成）
```

---

## 3. 快速开始

### 3.1 准备

需要：

- Python 3.11+（用到 `tomllib`）
- git
- 已安装并登录：`claude`、`codex`、`pi`
- 可选：Herdr（在 Herdr pane 内运行时自动使用）

先复制配置示例并按本机情况修改：

```bash
cp config.example.toml config.toml
```

然后改 `config.toml` 里的 `test_cmd`。默认模型配置是：planner / implementer / reporter 使用各自 CLI 的默认模型，reviewer 使用 Codex 并显式指定一个与 planner **不同家族**的模型。不同 CLI 对模型 ID 的接受格式不同：Claude Code 建议用 `sonnet`/`opus`/`haiku` 别名（或用 `ANTHROPIC_DEFAULT_*` 环境变量），部分第三方路由 ID 会被判为 `unrecognized_model`；pi 显式传某些第三方模型 ID 可能报无 API key，留空用默认即可。

### 3.2 在一个 git 仓库里启动

```bash
cd /path/to/your-repo
python3 /path/to/agent-workflow/pipeline.py init \
  --task add-login \
  --request ./request.md
```

`init` 会：

- 创建 git worktree：`../<repo>-agent-worktrees/add-login`
- 创建分支：`agent/add-login-<timestamp>`
- 创建任务目录：`<worktree>/.agent-workflow/tasks/add-login/`
- 把 `.agent-workflow/` 加入 git 本地 exclude（不污染 `git status`）
- 在工具包的 `tasks/add-login.json` 写一条注册记录，之后可以在任意目录用 `--task add-login` 定位；同名 slug 会覆盖，跨项目同名任务请用 `--task-dir`

然后运行：

```bash
python3 /path/to/agent-workflow/pipeline.py run --task add-login
```

也可以只跑一个阶段：

```bash
python3 .../pipeline.py stage spec --task add-login
python3 .../pipeline.py stage review --task add-login
python3 .../pipeline.py stage verify --task add-login
```

查看状态：

```bash
python3 .../pipeline.py status --task add-login
```

### 3.3 在 Herdr 里运行

在 Herdr 的一个 pane 里执行同样的命令。Herdr 服务器运行时会自动使用 pane：

```bash
cd /path/to/your-repo
python3 /path/to/agent-workflow/pipeline.py run --task add-login
```

脚本会：

- 为 planner、reviewer、verifier、implementer 各开一个 pane（`herdr pane split`）；verifier 只在 verify 阶段需要时创建；
- 用 `herdr agent start` 启动对应 CLI；
- 用 `herdr agent prompt ... --wait` 提交任务；
- 用 `herdr agent read` 把终端输出落到 `logs/`；
- 遇到 `blocked` 时发 Herdr 通知并退出，等你处理后再 `run`。

reporter 默认走 headless（不额外占 pane）；需要的话改 `config.toml` 的 `herdr.report_in_pane`。

### 3.4 无 Herdr / headless

直接运行即可。每个阶段用 `claude -p` / `codex exec` / `pi -p`，日志在任务目录的 `logs/` 下。

适合 CI、远程机器、或不想占用 pane 的场景。

### 3.5 自检

```bash
python3 /path/to/agent-workflow/pipeline.py selftest
```

会在临时 git 仓库里用 `--dry-run` 跑完整流程，验证状态机、worktree、产物和报告生成，不调用真实模型。

---

## 4. 阶段与产物

| 阶段 | 角色 | 产物 | 说明 |
|---|---|---|---|
| `spec` | planner | `spec.md` | 问题、目标/非目标、验收标准、约束、风险 |
| `plan` | planner | `plan.md` | 文件级改动、接口、测试计划、回滚 |
| `review` | reviewer + planner | `review-plan-roundN.md`、`review-response-roundN.md` | 最多 `plan_review_rounds` 轮；blocking 未决升级人工 |
| `tests` | planner | `tests.md`、`tests-initial.log` | 从 spec 写验收测试；记录基线失败；冻结测试文件 |
| `implement` | implementer | `implement-notes.md` | 只改实现，不改测试 |
| `verify` | CI + reviewer + implementer | `test-report-roundN.md`、`fix-notes-roundN.md`、`test-report-final.md` | 最多 `fix_rounds` 轮；测试命令是唯一 oracle |
| `report` | reporter | `report.md`、`evidence.md` | 从 diff、日志、评审产物生成 |

人工 gate 默认在 `spec` 和 `review` 之后；`merge` 永远需要人工。`--yes` 跳过交互提示，但**不会豁免未决 blocking**；要强制豁免需要显式设置 `auto_approve = true`（不推荐）。

---

## 5. 配置说明

```toml
[project]
root = ""                  # 空 = init 时的当前目录
worktree = true            # 是否创建 git worktree
branch_prefix = "agent/"
test_cmd = "npm test"      # 必须是可重复执行的命令
lint_cmd = ""              # 可选
lint_required = false
test_paths = [...]         # 冻结哪些文件（glob）
agent_timeout = 1800       # 单次 agent 调用超时（秒）
shell_timeout = 1800       # 测试命令超时（秒）

[loop]
plan_review_rounds = 2
fix_rounds = 3
human_gates = ["spec", "review"]
auto_approve = false

[agents.planner]
kind = "claude"            # claude | codex | pi
model = "..."
args = []

[agents.reviewer]
kind = "codex"
model = "..."
args = ["--sandbox", "workspace-write"]

[agents.implementer]
kind = "pi"
model = "..."
args = []

[agents.reporter]
kind = "claude"
model = "..."
args = []

[herdr]
mode = "auto"              # auto | on | off
pane_directions = ["right", "down", "down"]
report_in_pane = false
```

### 模型分配原则

- **planner**：最强的长上下文/规划模型；
- **reviewer**：与 planner **不同家族**，偏严格、偏挑错；
- **implementer**：工具调用稳定、代码能力强；可以与 planner 同家族（保持计划连续性），但不要与 reviewer 同家族；
- **reporter**：便宜模型即可，输入是文件，不是记忆。

如果 `model = ""`，脚本不传 `--model`，使用该 CLI 的默认模型。

### 换实现者

- 想保留计划连续性：`[agents.implementer] kind = "claude"`，`args = []`。
- 想要更强的代码/sandbox 能力：`kind = "codex"`，`args = ["--sandbox", "workspace-write"]`。
- 继续保持 PI：`kind = "pi"`，给 PI 精确的 `plan.md` + 冻结测试；它是薄壳，能力取决于模型。

reviewer 默认用 Codex + `workspace-write`，因为它要在 verify 阶段跑测试。改成 `read-only` 更安全，但 verify 阶段无法执行测试命令。

---

## 6. 关键机制

### 6.1 一个任务一个 worktree

所有 agent 在同一个 worktree 里工作，避免环境漂移。任务产物在 `.agent-workflow/tasks/<task>/`，已从 git 排除。

`init --no-worktree` 可直接在当前目录跑；适合非 git 项目或临时验证。

### 6.2 测试冻结

`tests` 阶段结束后，脚本会对 `test_paths` 匹配到的文件计算 SHA-256。之后：

- `implement` 前后校验；
- 每轮 `fix` 前后校验；
- 测试文件新增、删除、修改都会触发退出码 6，并列出变化。

这是为了防止 agent 通过“改测试”来通过。

评审/验证者的只读保护：`review`、`review-revise`、`verify-triage` 前后会对比 `git status`；如果 reviewer/verifier 修改了仓库文件，直接以退出码 7 失败，并列出改动。

### 6.3 结构化标记
agent 必须在产物最后一行输出约定标记，脚本据此判断阶段结果：

| 阶段 | 标记 |
|---|---|
| spec | `SPEC_DONE` |
| plan | `PLAN_DONE` |
| review | `BLOCKING: <n>` |
| revise | `OPEN_BLOCKING: <n>` |
| tests | `TESTS_READY: <n>` |
| implement | `IMPLEMENT_DONE` |
| verify | `RESULT: PASS|FAIL|NEEDS_HUMAN` |
| fix | `FIX_DONE` 或 `ESCALATE` |
| report | `REPORT_DONE` |

review 的 `BLOCKING`、`OPEN_BLOCKING`，verify 的 `RESULT`，以及 fix 的 `ESCALATE` 是硬性检查；其他阶段以产物存在为主，标记缺失只警告。

### 6.4 轮次与升级

- plan review 最多 `plan_review_rounds` 轮；每轮修订后**必须再评审一次**，planner 自报 `OPEN_BLOCKING: 0` 不算通过；仍 open blocking → `needs_human`，gate 会要求显式批准；
- test fix 最多 `fix_rounds` 轮；仍失败 → 阶段失败，保留日志和 pane；
- 任何 `NEEDS_HUMAN` / `ESCALATE` 都会停止自动流程。

### 6.5 恢复

失败后修好环境或代码，再运行：

```bash
python3 .../pipeline.py run --task add-login
```

已完成的阶段会跳过。要从某个阶段重跑：

```bash
python3 .../pipeline.py run --task add-login --from verify
```

---

## 7. 安全注意

- 默认不自动 commit、不自动 merge。`report.md` 生成后由人检查 `git diff` 再决定。
- Claude Code 的 headless 默认用 `--permission-mode acceptEdits`；如果它仍被 bash 权限卡住，可在隔离 worktree/容器里给 `agents.planner.args` 加 `--dangerously-skip-permissions`。**不要在日常主目录直接这么用。**
- Codex reviewer 默认 `--sandbox workspace-write`（为了能跑测试）；脚本会在 review 前后检查 `git status`，但真正的隔离依赖 worktree。更严格可改成 `read-only`，代价是 verify 阶段不能跑测试。
- 不要把这套工具指向生产环境或未备份的目录。

---

## 8. 常见问题

**Q: `agent_prompt_stalled` / `timeout` 怎么办？**

先 `status` 看阶段，再 `herdr agent list` 看 agent 状态。如果是 `blocked`，去对应 pane 回答审批/问题，然后重新 `run`。如果是超时但 agent 还在工作，等它结束或 `herdr agent wait <name> --until idle`。日志在 `logs/`。

**Q: 阶段显示 `needs_human`，怎么继续？**

处理完问题后，用 `run --from <stage>` 重跑该阶段及后续；例如 `run --task add-login --from review`。如果 `review` 在 `human_gates` 里，也可以直接 `run`，通过交互 gate 批准。

**Q: reviewer 说 blocking，但 planner 认为不需要改？**

看 `review-response-roundN.md`。`gate` 会显示 open blocking 数量；需要你显式批准或要求继续改。不要用 `--yes` 掩盖未决项。

**Q: 测试在实现前就通过了？**

说明测试没有覆盖新行为。回到 `spec` 检查验收标准，或让 planner 重写 `tests` 阶段（`run --from tests`）。脚本会警告但不会自动失败，因为有些任务是“为已有行为补测试”。

**Q: 实现阶段改了测试文件，退出码 6。**

这是预期行为。检查 `fix-notes` 和 `test-report`：如果确实需要改测试，说明规格或测试写错了，应该回到 `tests`/`spec` 阶段并由人确认，而不是让实现者改。

**Q: Claude Code 打印 `[claude-code:unrecognized_model]` 警告？**

这是默认路由的模型 ID 不被 Claude Code harness 识别导致的；CLI 仍会回退并正常输出。只要退出码为 0、产物正常，可以忽略。不要给 Claude Code 传原始路由 ID；用别名（`sonnet` 等）或改 `ANTHROPIC_DEFAULT_*`。

**Q: 模型 ID 不存在 / 403。**

改 `config.toml` 的 `model`，或留空用 CLI 默认。先单独验证：
```bash
claude -p --model "<id>" "say ok"
codex exec --model "<id>" "say ok"
pi -p --model "<id>" "say ok"
```

**Q: 非 git 项目能用吗？**

可以，`init --no-worktree`；但测试冻结、diff 证据、worktree 隔离会弱一些。强烈建议在 git 仓库里用。

### 退出码

| 码 | 含义 |
|---|---|
| 0 | 成功 |
| 2 | 用法/配置错误 |
| 3 | 需要人工处理（blocked / needs_human / 人工拒绝） |
| 4 | agent 超时 |
| 5 | 阶段失败（产物缺失、agent 非零退出等） |
| 6 | 测试文件被修改（冻结违规） |
| 7 | reviewer/verifier 修改了仓库 |

---

## 9. 设计取舍

- **为什么不是 5 个平等阶段？** 因为总结不创造新信息，实现和规划共享上下文更省 handoff；真正需要独立的是 review 和 test。
- **为什么 reviewer 也要读 repo？** 否则它只能评审文字，无法发现“计划引用了不存在的 API”。
- **为什么测试要冻结？** 否则“让测试通过”的最短路径是改测试。
- **为什么保留人工 gate？** 因为 agent 的“通过”不是正确性证明；不可逆节点必须有人签字。
- **为什么轮次这么少？** 两轮 review、三轮 fix 已经能覆盖大多数分歧；再多通常是规格不清，应该回到 spec，而不是继续聊。

更完整的论证见 [`docs/需求开发模式报告.md`](docs/需求开发模式报告.md)。
