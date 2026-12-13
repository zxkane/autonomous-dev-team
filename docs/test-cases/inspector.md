# Test Cases — project inspector

Design: [docs/designs/inspector.md](../designs/inspector.md). Unit tests run
through `tests/unit/test-inspector.sh` (stdlib `unittest`, hermetic: no
network, no real `gh`, `aws`, model launcher or scanner). Each ID names the
test that covers it. Module files are under `tests/unit/inspector/`.

E2E: manual acceptance on the target hosts (dry run, then a live run with a
test channel); not part of CI.

## Skeleton (config, runner, CLI)

| ID | Test | Expected |
|---|---|---|
| TC-INS-001 | `test_config.test_example_config_loads` | Example config loads; all default limits and `watchdog.stale_hours == 26` match the design |
| TC-INS-002 | `test_config.test_limits_omitted_uses_defaults` | Omitting `limits` yields defaults |
| TC-INS-003 | `test_config.test_missing_projects_rejected_for_daily_but_ok_for_watchdog` | `require` rejects an empty project list for daily/weekly, accepts it for watchdog |
| TC-INS-004 | `test_config.test_tilde_paths_expand` | Every path key has `~` expanded |
| TC-INS-005 | `test_config.test_bad_values_rejected` | Wrong types, unknown keys and unreadable files raise `ConfigError` |
| TC-INS-006 | `test_config.test_config_check_prints_state_dir` | `config-check` prints the expanded state dir and exits 0; bad JSON exits 2 |
| TC-INS-007 | `test_config.test_every_job_has_a_handler` | Every job in `config.JOBS` has a CLI handler; a config error (weekly with no projects) exits 2 before any job runs |
| TC-INS-008 | `test_config.test_subprocess_runner_timeout_kills_group` | Timeout terminates the process group and returns rc 124 |
| TC-INS-009 | `test_config.test_fake_runner_prefix_match_and_records` | Fake runner matches the longest argv prefix and records calls |

## Collection (later tasks add the listed tests)

| ID | Test | Expected |
|---|---|---|
| TC-INS-010 | `test_ci_failure_key_survives_run_retention` | CI finding key depends on the workflow name, not a run id |
| TC-INS-011 | `test_tick_freshness_uses_mtime_and_wraps_midnight` | Tick freshness uses file mtime and handles a midnight wrap |
| TC-INS-012 | `test_failed_collection_keeps_findings_active` | A failed read does not mark existing findings resolved |
| TC-INS-013 | `test_one_repo_failure_reports_and_continues` | One repository failing yields a "data read failed" line; the others proceed |
| TC-INS-014 | `test_tick_completed_after_the_run_clock_is_fresh` | A tick that completes after the run read its clock, before it read the log, is today's; a complete line later than the log's last write is still a day old |

## Messages and issues

| ID | Test | Expected |
|---|---|---|
| TC-INS-020 | `test_dynamic_text_is_stripped_and_escaped` | HTML comments removed; `<`, `>`, `&` escaped; no mentions triggered |
| TC-INS-021 | `test_new_cve_held_while_cve_issue_in_pipeline` | A new vulnerability is held while the CVE issue is in the pipeline; its body is not edited |

## Session guard

| ID | Test | Expected |
|---|---|---|
| TC-INS-030 | `test_command_substitution_is_checked` | Commands inside `$(...)`, backticks and process substitution are judged |
| TC-INS-031 | `test_wrappers_and_paths_are_unwrapped` | `env`, `timeout`, `nohup` and similar wrappers and path-qualified commands are judged by the real command |
| TC-INS-032 | `test_sudo_denied` | `sudo`, `su` and `doas` are denied, also behind `env` or as a path; the word `sudo` as an argument passes |
