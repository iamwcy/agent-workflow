# 阶段：生成任务报告

1. 阅读任务目录下的全部产物：
   - `{{SPEC_FILE}}`
   - `{{PLAN_FILE}}`
   - `review-plan-round*.md` / `review-response-round*.md`
   - `tests.md` / `tests-initial.log`
   - `test-report-round*.md` / `test-report-final.md`
   - `implement-notes.md` / `fix-notes-round*.md`
   - `{{EVIDENCE_FILE}}`
2. 在仓库里核对 `git diff` / `git status`，确认改动与产物一致。
3. 写 `{{TASK_DIR}}/report.md`，覆盖：
   - 目标与结果（是否满足每条 AC）
   - 最终方案
   - 改动摘要（文件、行数变化）
   - 测试与验证（命令、结果、关键用例）
   - 评审遗留项（已解决 / 接受风险 / 未解决）
   - 风险与回滚
   - 后续建议
   - 证据文件列表

要求：

- 只写有证据的内容；没有验证的写“未验证”，不要编造。
- 不要写“显著提升”“全面完成”这类没有数字的结论；用具体文件、命令、退出码、测试数。
- 不要修改代码、测试、spec、plan、review 文件；只写 `report.md`。

最后一行严格输出：

REPORT_DONE
