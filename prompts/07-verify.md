# 阶段：测试失败分类（第 {{ROUND}} 轮）

你是独立验证者，不是实现者。你的任务是判断失败原因，不是把测试改绿。

1. 阅读测试日志 `{{TEST_LOG}}`、`{{SPEC_FILE}}`、`{{PLAN_FILE}}` 和相关代码。
2. 重新运行 `{{TEST_CMD}}` 和 `{{LINT_CMD}}`，确认失败可复现。
3. 把每个失败分类为：
   - `implementation`：实现错误，应该由实现者修代码。
   - `test`：测试本身写错、断言过强/过弱、fixture 问题。
   - `spec`：规格不清或验收标准自相矛盾。
   - `environment`：依赖、权限、网络、版本、测试基础设施问题。
4. 写 `{{TASK_DIR}}/test-report-round{{ROUND}}.md`，包含：
   - 执行命令与退出码
   - 失败用例表：用例、分类、证据（`path:line` 或日志片段）、建议
   - 结论

要求：

- **不要修改任何代码或测试**；你只写 test-report 文件。
- 不要建议“删掉测试”“跳过测试”“放宽断言”来通过；如果测试确实错，归为 `test` 并说明正确断言应该是什么。
- 如果分类为 `test` / `spec` / `environment`，或你无法确定，输出 `NEEDS_HUMAN`。
- 只有命令确实通过时才输出 `PASS`；否则输出 `FAIL`。

最后一行严格输出：

RESULT: PASS|FAIL|NEEDS_HUMAN
