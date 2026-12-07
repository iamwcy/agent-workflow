# 阶段：根据测试报告修复（第 {{ROUND}} 轮）

1. 阅读 `{{TASK_DIR}}/test-report-round{{ROUND}}.md`、`{{SPEC_FILE}}`、`{{PLAN_FILE}}` 和相关代码。
2. 只修复报告中归类为 `implementation` 的问题。
3. 运行 `{{TEST_CMD}}` 验证。
4. 写 `{{TASK_DIR}}/fix-notes-round{{ROUND}}.md`：
   - 修了哪些文件
   - 对应哪个失败用例
   - 测试结果
   - 仍未解决的问题

硬性约束：

- **不得修改测试文件**（`{{TEST_PATHS}}` 匹配到的文件），不得删除/跳过/弱化测试。
- 如果报告把问题归为 `test` / `spec` / `environment`，不要改实现来绕过；输出 `ESCALATE`。
- 如果修复需要偏离 `plan.md` 的设计，在 notes 里说明原因；不要悄悄改架构。
- 不要修改 review / test-report 文件。

最后一行：

- 正常完成：`FIX_DONE`
- 需要人工：`ESCALATE`
