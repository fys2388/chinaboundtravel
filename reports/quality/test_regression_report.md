# 测试回归报告

生成时间: 2026-12-15T02:26:49

- 本次运行: 1347 collected, 7 failed
- 基线存量失败: 0
- **新增失败: 7**（阻断条件）
- 已修复的基线失败: 0（建议 --update-baseline 收敛）

## 新增失败（需要处理）

- `tests.test_brand_legacy_pilot::test_internal_links_audit_clean_for_pilots`

- `tests.test_internal_links::test_markdown_audit_clean`

- `tests.test_okr_and_experiment_semantics.TestExperimentPhantom::test_registry_age_days_detects_stale`

- `tests.test_workflow_names::test_error_alert_covers_critical_workflows`

- `tests.test_workflow_names::test_monitored_names_exist_in_repo`

- `tests.test_workflow_names::test_retry_failed_matches_real_names`

- `tests.test_workflow_yaml::test_all_workflows_parse`
