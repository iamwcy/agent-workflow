# 阶段：回应评审并修订方案（第 {{ROUND}} 轮）

1. 阅读 `{{TASK_DIR}}/review-plan-round{{ROUND}}.md`、`{{SPEC_FILE}}`、`{{PLAN_FILE}}`。
2. 逐条回应每个 finding：
   - `accept`：修改 `plan.md`（必要时修改 `spec.md`），并在 response 里写明改了哪里。
   - `reject`：给出具体理由和证据，不能只写“不需要”。
   - `defer`：说明为什么可以后续处理，并记录为遗留项。
3. 写 `{{TASK_DIR}}/review-response-round{{ROUND}}.md`，格式：

```markdown
# 评审回应（第 {{ROUND}} 轮）

| id | decision | reason | change_ref |
|---|---|---|---|
| R1 | accept / reject / defer | 理由 + 证据 | `plan.md#section` / `path:line` |

## 未决 blocking
- 
```

要求：

- `blocking` 项要么真正解决，要么给出需要人工批准的豁免理由；不允许静默忽略。
- 如果仍有未决 blocking，`OPEN_BLOCKING` 必须大于 0，让 gate 拦截。
- 只修改 `spec.md` / `plan.md` 和 response 文件，不要改 review 文件，不要写代码。

最后一行严格输出（n 为仍未决的 blocking 数量）：

OPEN_BLOCKING: <n>
