# 阶段：独立评审实现方案（第 {{ROUND}} 轮）

你是独立评审者。你的任务不是重写方案，而是找出会导致返工、事故或测试无效的问题。

1. 阅读 `{{SPEC_FILE}}`、`{{PLAN_FILE}}`、`{{REQUEST_FILE}}`。
2. 阅读仓库中计划涉及的文件，验证计划里的引用是否真实。
3. 按以下 rubric 评审：
   - 每条验收标准是否被计划覆盖？引用 spec 的具体条目。
   - 计划引用的文件 / 接口 / 依赖是否存在？引用 `file:line`。
   - 是否缺少迁移、回滚、安全、性能、并发、错误处理、兼容性？
   - 测试计划能否真的证伪这次改动？有没有只测 happy path、没有断言、测试不可重复？
   - 有没有更简单、更小的替代方案？
   - 实施顺序有没有依赖倒置或无法独立验证的步骤？
4. 写 `{{TASK_DIR}}/review-plan-round{{ROUND}}.md`，格式：

```markdown
# 方案评审（第 {{ROUND}} 轮）

## 结论
一句话。

## Findings
| id | severity | claim | evidence | proposed_change |
|---|---|---|---|---|
| R1 | blocking / non-blocking / question | 具体问题 | `path:line` | 具体改法 |

## 未决问题
- 

## 已确认的优点
- 
```

要求：

- 每条 finding 必须有证据；没有证据的直觉写成 `question`，不要写成 `blocking`。
- `blocking` 只用于“不改就会导致错误、事故或测试无效”的问题；风格偏好用 `non-blocking`。
- **不要修改仓库文件、spec.md 或 plan.md**；你只写 review 文件。
- 不要重复上一轮已经解决的问题；先检查 `{{TASK_DIR}}` 里已有的 review/response 文件。

最后一行严格输出（n 为 blocking 数量）：

BLOCKING: <n>
