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
| TC-INS-015 | `test_ci_ignores_pull_request_runs` | A run that a pull request triggered (`pull_request`, `pull_request_target`, `pull_request_review`) neither reports a CI failure on `main` nor clears one, whatever its workflow is named |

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

## Review before filing

| ID | Test | Expected |
|---|---|---|
| TC-INS-033 | `test_parse_answer_takes_last_whole_line_verdict`, `test_parse_answer_decorations_and_full_width_colon`, `test_parse_answer_mid_line_verdict_is_not_a_verdict` | A panel member's answer is judged by its last whole-line VERDICT, also with decorations or a full-width colon; a VERDICT in the middle of a sentence counts for nothing |
| TC-INS-034 | `test_verify_bad_result_files`, `test_verify_missing_panel`, `test_verify_unavailable_last_round`, `test_verify_draft_changed_after_last_round` | The review files are checked: an incomplete or missing file, a panel with too few answers and a draft edited after the last round all mean the draft is not reviewed |
| TC-INS-035 | `test_session_token_read_only`, `test_guard_config_has_no_write_repos`, `test_issue_writes_denied_without_write_repos`, `test_background_bash_denied` | The session's token is read-only and minted before the session; the write token comes after it; the guard has no writable repo, so `gh issue create/comment/edit` are denied; background commands are denied |
| TC-INS-036 | `test_create_after_pass_files_issue_and_comments`, `test_apply_review_both_pass_swaps_labels` | After a passing review the program creates the issue, posts one comment per round and then swaps the label to `proposal-reviewed` |
| TC-INS-037 | `test_failed_draft_files_nothing`, `test_thread_notes_posted`, `test_review_note_in_weekly_thread` | A draft that fails review writes nothing to GitHub; Slack gets one line with the reason and the review points go in the thread (the daily job posts an update's note in that issue's thread, a new proposal's in the root message's thread; the weekly job posts it after the details reply) |
| TC-INS-038 | `test_unavailable_panel_retries_then_stuck` | An unavailable panel is retried the next day and reported as stuck after two attempts |
| TC-INS-039 | `test_check_blocks_every_write`, `test_check_refuses_a_draft_that_writes_a_program_marker`, `test_check_post` | The content check stops every write: private project names, credentials and the program's own markers in model text mean nothing reaches GitHub |
| TC-INS-040 | `test_comment_failure_closes_new_issue` | If posting the review comment fails, the new issue is closed as not planned, unbound from its finding, and the finding is proposed again later |
| TC-INS-041 | `test_update_after_pass`, `test_update_fail_leaves_issue`, `test_update_issue_changed_during_review` | A CVE update is reviewed before it is written; a failed review leaves the issue as it is; an issue edited during the review is not written back |
| TC-INS-042 | `test_rereview_pass_edits_then_comments`, `test_rereview_fail_writes_nothing` | A re-review writes only after it passes; a failed one changes nothing |
| TC-INS-043 | `test_unreviewed_issue_closed_and_detached` | A proposal with no passing review marker is closed as not planned, with a comment, and its finding is unbound |
| TC-INS-044 | `test_review_waiting_rules`, `test_review_waiting_edit_after_the_failure_ends_the_wait`, `test_failed_draft_waits_with_same_evidence`, `test_new_advisory_retries_next_day`, `test_waiting_suggestion_not_proposed` | After a failed review the same evidence waits 7 days; a new advisory ID or an edited issue body ends the wait on the next day; a waiting finding opens no session (a waiting weekly suggestion still shows in the message) |
| TC-INS-045 | `test_cap_counts_create_sessions`, `test_cap_exhausted_defers_all_creates_but_not_updates` | The daily limit counts only new-proposal sessions, taken before the session starts; updates and re-reviews do not use a slot |
| TC-INS-046 | `test_public_ci_key_with_private_name_writes_nothing` | In a public repository, a CI key whose workflow name holds a private project's name is refused before the session: no token, no session, no daily slot and nothing on GitHub; one failed attempt, the content-check note, and the finding is reported |
| TC-INS-047 | `test_ci_key_with_comment_delimiter_writes_nothing` | A key that could end its HTML comment (`-->`) is refused the same way, in a private repository too |
| TC-INS-048 | `test_key_refusal_refuses_what_breaks_the_key_line` | A key with a control character (newline included), a line separator, `--`, `<` or `>`, surrounding spaces or the `inspector-key` marker is refused |
| TC-INS-049 | `test_key_refusal_accepts_the_keys_the_inspector_makes` | CI, CVE and suggestion keys, with spaces, `&`, parentheses or Chinese text, pass in a public repository |
| TC-INS-050 | `test_key_refusal_applies_the_checks_of_every_posted_text` | The key gets `check_post`'s checks: deny patterns in a public repository only, registered secrets and token shapes, with no token in the reason |
| TC-INS-051 | `test_close_skips_issue_moved_into_pipeline_after_planning` | A proposal planned for closing is read again first; one the owner moved into the pipeline meanwhile gets no close, no comment and no failed attempt, and stays bound |
| TC-INS-052 | `test_failed_close_posts_no_close_comment` | A close that fails posts no comment and changes nothing; the next run tries again |
| TC-INS-053 | `test_comment_failure_after_close_still_detaches` | A comment that fails after the close is only logged: the issue is unbound and counted, and the next run does not take it for a decline |
| TC-INS-054 | `test_close_that_reports_an_error_but_took_effect_counts_as_closed` | A close that reports an error although the issue is closed counts as a close: unbound, counted and commented |
| TC-INS-055 | `test_unreviewed_cve_proposal_closed_when_its_update_fails_review` | An unreviewed CVE proposal whose planned update fails its review is closed after the update's session |
| TC-INS-056 | `test_unreviewed_cve_proposal_kept_when_its_update_passes` | An unreviewed CVE proposal whose update passes its review is kept: the close finds the passing review and leaves it alone |
| TC-INS-057 | `test_find_rereviews_closes_unreviewed_duplicate` | Every open issue of a key is checked for a passing review, and one without it is closed (as a duplicate when the key has several); promote and re-review stay with the key's first issue |
| TC-INS-058 | `test_unreviewed_duplicate_is_closed_without_counting_against_the_key` | A duplicate that is not the ledger's issue for its key is closed without touching the key's attempts or its record |
| TC-INS-059 | `test_closing_unreviewed_suggestion_says_it_is_not_reproposed` | Closing an unreviewed weekly suggestion says, in its comment and its Slack line, that it is not proposed again and how the owner goes ahead with it anyway |
| TC-INS-060 | `test_new_suggestion_closed_after_a_failed_review_comment_says_it_is_not_reproposed` | A new suggestion issue closed because its review comment could not be posted gets the same comment |
