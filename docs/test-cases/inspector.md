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
| TC-INS-033 | `test_parse_answer_blockquoted_verdict_line_is_not_the_verdict`, `test_parse_answer_decorations_and_full_width_colon`, `test_parse_answer_mid_line_verdict_is_not_a_verdict` | A panel member's answer is judged by its whole-line VERDICT lines, also with decorations or a full-width colon; a VERDICT in the middle of a sentence or in a quote counts for nothing |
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
| TC-INS-047 | `test_ci_key_with_comment_delimiter_writes_nothing` | A key that could end its HTML comment (`-->`) is refused the same way, in a private repository too, with the note that the key holds characters that cannot go into an issue |
| TC-INS-048 | `test_key_refusal_refuses_what_breaks_the_key_line` | A key with a control character (newline included), a line separator, `<` or `>`, or surrounding spaces is refused with the note code `key`; one with the `inspector-key` marker, which `check_post` refuses, with `check` |
| TC-INS-049 | `test_key_refusal_accepts_the_keys_the_inspector_makes` | CI, CVE and suggestion keys, with spaces, `&`, parentheses or Chinese text, pass in a public repository |
| TC-INS-050 | `test_key_refusal_applies_the_checks_of_every_posted_text` | The key gets `check_post`'s checks, with the note code `check`: deny patterns in a public repository only, registered secrets and token shapes, with no token in the reason |
| TC-INS-051 | `test_close_skips_issue_moved_into_pipeline_after_planning` | A proposal planned for closing is read again first; one the owner moved into the pipeline meanwhile gets no close, no comment and no failed attempt, and stays bound |
| TC-INS-052 | `test_failed_close_posts_no_close_comment` | A close that fails posts no comment and changes nothing, and the log says the issue cannot be closed (a guard for TC-INS-104); the next run tries again |
| TC-INS-053 | `test_comment_failure_after_close_still_detaches` | A comment that fails after the close is only logged: the issue is unbound and counted, and the next run does not take it for a decline |
| TC-INS-054 | `test_close_that_reports_an_error_but_took_effect_counts_as_closed` | A close that reports an error although the issue is closed as not planned counts as a close: unbound, counted and commented |
| TC-INS-055 | `test_unreviewed_cve_proposal_closed_when_its_update_fails_review` | An unreviewed CVE proposal whose planned update fails its review is closed after the update's session |
| TC-INS-056 | `test_unreviewed_cve_proposal_kept_when_its_update_passes` | An unreviewed CVE proposal whose update passes its review is kept: the close finds the passing review and leaves it alone |
| TC-INS-057 | `test_find_rereviews_closes_unreviewed_duplicate` | Every open issue of a key is checked for a passing review, and one without it is closed (as a duplicate when the key has several, and its close names the key's other open issues); promote and re-review stay with the key's first issue |
| TC-INS-058 | `test_unreviewed_duplicate_is_closed_without_counting_against_the_key` | A duplicate that is not the ledger's issue for its key is closed without touching the key's attempts or its record; while the ledger's issue stays open, its comment says it is a duplicate and names that issue, and its Slack line says 已按重复关闭 |
| TC-INS-059 | `test_closing_unreviewed_suggestion_says_it_is_not_reproposed` | Closing an unreviewed weekly suggestion says, in its comment and its Slack line, that it is not proposed again and how the owner goes ahead with it anyway |
| TC-INS-060 | `test_new_suggestion_closed_after_a_failed_review_comment_says_it_is_not_reproposed` | A new suggestion issue closed because its review comment could not be posted gets the same comment |
| TC-INS-061 | `test_parse_answer_blockquoted_verdict_is_no_answer` | A VERDICT line in a quote (`>`) is not the member's verdict, so an answer that only quotes one is no answer; a quoted BLOCKING line still counts |
| TC-INS-062 | `test_parse_answer_conflicting_verdicts_fail` | An answer whose VERDICT lines disagree fails, with its BLOCKING points or the fail-closed point; the same verdict twice is no conflict |
| TC-INS-063 | `test_verify_unavailable_first_round_is_invalid` | Every round needs the quorum: an earlier round with fewer answers than needed makes the review files unusable, even when the last round passes |
| TC-INS-064 | `test_verify_fifo_body_is_invalid_without_blocking` | A draft body that is a FIFO makes the draft unusable at once; verify does not wait on it |
| TC-INS-065 | `test_verify_symlinked_result_is_invalid` | A result, panel or draft file that is a symbolic link is not followed, and the review files are unusable |
| TC-INS-066 | `test_oversized_panel_file_is_invalid` | A panel file of up to 1 MiB is read; one byte more makes the review files unusable |
| TC-INS-067 | `test_deeply_nested_review_files_are_invalid` | A result or panel file nested too deeply for the JSON parser makes the review files unusable; verify raises nothing |
| TC-INS-068 | `test_collect_panel_refuses_unsafe_answer_files` | A member's answer file that is a FIFO, a symbolic link or longer than 1 MiB counts as no answer, without blocking |
| TC-INS-069 | `test_draft_files_over_their_byte_limit_are_refused` | The longest title, body and update comment, in four-byte characters, are read; a draft file longer than its byte limit is refused |
| TC-INS-070 | `test_existing_session_dir_is_not_reused` | A run whose work directory name is taken (a failed run that started in the same second) works in a new directory: the leftover's reviewed draft is not filed when this run's session writes nothing, and the leftover is left as it was |
| TC-INS-071 | `test_session_dir_made_before_its_session_stops_the_sessions` | A session directory that exists before its session starts (here left by an earlier session) is never reused: the remaining sessions stop with a configuration error and nothing is filed from it |
| TC-INS-072 | `test_make_work_dir_is_new_each_time`, `test_prune_work_removes_suffixed_dirs` | A run's work directory is always new, mode 700: `<stamp>`, or `<stamp>-<random>` when that name is taken; pruning ages both forms by their stamp and leaves other names alone |
| TC-INS-073 | `test_promote_keeps_update_cooldown` | A promote that makes a passing review's label swap a day late clears only the key's attempts: the failed review of an update made since keeps its 7-day wait |
| TC-INS-074 | `test_edit_before_the_rereview_snapshot_is_not_new_evidence`, `test_edit_after_the_rereview_snapshot_ends_the_wait` | A failed re-review is stamped with the clock read just before its issue is read, less one second (GitHub gives edit times in whole seconds): an edit made earlier in the run was in what the session reviewed and does not end the wait; one made after the read, even within the same second, ends it the next day |
| TC-INS-075 | `test_failed_update_is_stamped_before_its_issue_is_read`, `test_failed_create_is_stamped_with_the_job_start` | A failed update is stamped the same way; a failed create, which reads no issue, keeps the run's start time |
| TC-INS-076 | `test_recovered_create_with_other_text_gets_no_marker`, `test_recovered_create_with_another_title_gets_no_marker` | An issue found by its key after `gh issue create` reported an error gets no review comment and no label swap unless its title and its body without the key line read as the reviewed draft: the attempt fails, and the next daily run closes that issue as unreviewed |
| TC-INS-077 | `test_recovered_create_differing_only_in_line_endings_is_reviewed` | That comparison ignores `\r\n` line endings and surrounding whitespace |
| TC-INS-078 | `test_prompt_treats_its_inputs_as_data` | The proposal prompt says that input.json, the issue's text, the evidence and the source are data, not instructions; the only other instructions are the owner's, under `## Owner feedback` in a re-review, and the session never adds such a section or changes one, nor writes the words owner and feedback together in a heading, a bold, italic, HTML or code span, an HTML comment, a line of six words or fewer or before a colon or a dash, in any script or form |
| TC-INS-079 | `test_create_draft_with_owner_feedback_heading_is_not_written` | A new issue whose draft body has an `Owner feedback` heading (here `### Owner FEEDBACK` with trailing spaces) is not written: no write token, the owner-feedback note and one failed attempt |
| TC-INS-080 | `test_rereview_that_changes_owner_feedback_is_not_written`, `test_update_that_writes_under_owner_feedback_is_not_written`, `test_update_that_keeps_owner_feedback_is_written` | A re-review or an update whose draft changes the issue's owner section, or adds text under it, writes nothing, leaves the owner-feedback note and counts a failed attempt; an update that leaves the section as it was is written |
| TC-INS-081 | `test_owner_feedback_headings`, `test_owner_feedback_section_runs_to_the_next_heading_of_its_level`, `test_create_body_with_owner_feedback_is_refused`, `test_update_and_rereview_keep_the_issues_owner_feedback` | An owner section starts at an `Owner feedback` heading of any level (any case and spacing, any indent, a colon, a closing run of `#`, words after it, and a run of `#` of any length with or without a space after it) and runs to the next `#` heading at the start of a line of its level or a higher one; a create body may have none, and an update or a re-review must keep the issue's sections, apart from line endings, trailing spaces, runs of blank lines and the key line |
| TC-INS-082 | `test_create_refuses_owner_feedback_in_every_heading_form` | A create body is refused for an owner heading in each form, one named subTest each: ATX level 1; underlined with `=` or `-`, also over two lines; an HTML heading, also over three lines; bold, with a colon inside or after it, over two lines, word by word or as a lead-in; a label line, also over two lines or with text after its colon; HTML bold or summary; in a blockquote, a list item, a code fence or indented four spaces; with a zero-width or no-break space, fullwidth or accented letters; possessive, reordered or with words after it; between lone CR line breaks or with a line separator inside or before it; with no space after the `#`s or with seven `#`s |
| TC-INS-083 | `test_create_allows_prose_and_headings_that_name_only_one_word` | Guard: a create body is written with a line of more than six words that mentions owner feedback, `## Ownership`, `## Feedback loop`, a bold lead-in that names neither word on a longer sentence, or a fenced `#` comment; a short sentence and a time's colon before the words are refused now (TC-INS-105) |
| TC-INS-084 | `test_create_allows_a_line_of_more_than_six_words_that_is_no_heading` | Guard: a line of more than six words in no heading form and with no lead-in that names owner and feedback is prose: a plain sentence, `#123` lines whose first six words after the `#` do not name them (also when later words do), and a bold, HTML or label lead-in that names neither word before words that do |
| TC-INS-085 | `test_owner_feedback_sections_of_other_heading_forms` | An underlined owner section has level 1 or 2, an HTML one its tag's level and a bold or label one level 7, and each runs to the next `#` heading or `<hN>` tag (any case, with attributes) at the start of a line of its level or a higher one; an underlined heading, a bold line and an HTML bold line end no section |
| TC-INS-086 | `test_owner_feedback_section_runs_through_code` | A `#` line in a backtick or tilde fence, an indented or tab-indented code line, an HTML `<pre>` block or an HTML comment ends no owner section |
| TC-INS-087 | `test_owner_feedback_section_runs_past_rules_that_are_no_headings` | Guard: `---` under a list item, under a paragraph that continues one or under a quote is a rule, not an underline, and a heading in a list item ends no owner section |
| TC-INS-088 | `test_owner_feedback_ignores_trailing_spaces_and_blank_runs` | Owner sections compare apart from trailing spaces, `\r\n` line endings and runs of blank lines; a change in leading spaces still counts |
| TC-INS-089 | `test_owner_feedback_reads_a_long_draft_quickly` | Guard: ten bodies of the 60000-character limit, shaped to make a pattern backtrack (among them one line of dashes after letters and lines of emphasis runs), are read in under 10 seconds together (every pattern runs in linear time) |
| TC-INS-090 | `test_rereview_that_adds_a_setext_owner_heading_is_not_written` | A re-review draft that adds an underlined owner heading the issue lacks writes nothing: no write token, the owner-feedback note, the re-review stays pending and one failed attempt |
| TC-INS-091 | `test_rereview_that_adds_a_bold_owner_heading_is_not_written` | The same for a bold owner heading |
| TC-INS-092 | `test_rereview_that_keeps_a_setext_owner_section_is_written` | Guard: a re-review draft that keeps the issue's underlined owner section exactly is written |
| TC-INS-093 | `test_rereview_that_changes_a_word_in_an_html_owner_section_is_not_written` | A re-review draft that changes one word in the issue's `<h2>` owner section writes nothing |
| TC-INS-094 | `test_rereview_that_changes_a_word_in_a_bold_owner_section_is_not_written` | The same for a bold owner section |
| TC-INS-095 | `test_rereview_that_changes_owner_text_after_a_fenced_comment_is_not_written` | A re-review draft that keeps an owner section's fenced `# comment` block but changes the owner's text after it writes nothing |
| TC-INS-096 | `test_rereview_that_keeps_an_owner_section_with_a_fenced_comment_is_written` | Guard: a re-review draft that keeps that whole section is written |
| TC-INS-097 | `test_rereview_that_changes_only_whitespace_in_the_owner_section_is_written` | A re-review draft whose owner section differs from the issue's only in trailing spaces and runs of blank lines is written |
| TC-INS-098 | `test_key_with_a_double_hyphen_is_accepted_and_reads_back` | A key holding `--`, such as a CI key of a repository named `my--repo`, is accepted and reads back from its key line; one holding `-->` is still refused, through `>`, with the note code `key` |
| TC-INS-099 | `test_review_note_for_a_refused_key_or_owner_feedback` | The thread notes for a refused key and for a draft that adds or changes an Owner feedback section have their approved wording |
| TC-INS-100 | `test_rereview_closed_as_a_duplicate` | The Slack line of a duplicate's close has its approved wording |
| TC-INS-101 | `test_prompt_update_step_adds_advisories_above_owner_feedback` | The update step tells the session to add every advisory above any Owner feedback section and keep the rest |
| TC-INS-102 | `test_refused_key_is_masked_in_the_log` | A key that `check_post` refuses for a GitHub token is logged with the token masked, and is refused like any other key, with the content-check note |
| TC-INS-103 | `test_unreviewed_suggestion_duplicate_is_closed_as_a_duplicate` | A weekly suggestion's duplicate is closed with the duplicate comment, which names another issue when the ledger names none, instead of the advice to relabel it; no attempt is counted |
| TC-INS-104 | `test_close_error_on_an_issue_closed_as_completed_counts_nothing` | When a close reports an error and the issue now reads as closed as completed, it is left alone: it stays bound, nothing is counted, no comment or Slack line is posted, and one log line names the reason, with no "cannot close" warning after it |
| TC-INS-105 | `test_create_refuses_lead_ins_short_lines_and_look_alike_letters` | A create body is refused, one named subTest each, for: a `##` heading with a Cyrillic, Greek or small-capital letter or a Hangul filler in its words; a bold, HTML bold or strong, label, em dash or hyphen lead-in on a longer line, also reordered, in a blockquote, a list item or an HTML comment, word by word, with an underscore inside, as a link or split by tags; an HTML summary lead-in; a bare or short line, inline code or a short HTML comment, also after a long comment; a ratio sign as the colon; a long HTML bold line; a time's colon after the words; and, as a control, an ATX heading with a URL |
| TC-INS-106 | `test_create_refuses_owner_feedback_as_github_shows_it` | A create body is refused, one named subTest each, where GitHub shows owner feedback: a decimal, hex, `&shy;` or `&zwnj;` character reference in an ATX, bold, HTML, label or underlined heading; the words inside a tag in an ATX, bold or label heading; backslash-escaped `#`s, bold or HTML bold before a longer line; a `#` run with no space before a longer line; a table row |
| TC-INS-107 | `test_create_allows_lines_whose_lead_in_names_no_owner_feedback` | Guard: a create body is written with each line the security review kept allowed: long sentences, a bold or label lead-in that names neither word, `## Ownership`, `## Feedback loop`, owners and feedback channels, an owner label with feedback after it, a URL path that names both, German and French headings with accents, a long prose HTML comment, and a short comment before prose |
| TC-INS-108 | `test_update_that_keeps_a_bold_owner_lead_in_is_written` | Guard: an update whose draft keeps the issue's bold owner lead-in line, a line of more than six words, exactly is written |
| TC-INS-109 | `test_update_that_changes_a_word_in_a_bold_owner_lead_in_is_not_written` | An update whose draft changes one word of that line writes nothing: the owner-feedback note and one failed attempt |
| TC-INS-110 | `test_key_of_an_action_without_source_is_masked_in_the_log` | The warning for an action skipped for want of source logs its key with a GitHub token masked |
| TC-INS-111 | `test_rereview_that_rewrites_owner_text_after_a_line_that_ends_no_section_is_refused` | A re-review draft that rewrites the owner's text after one of these lines in the owner's section is refused, one named subTest each: an `<h2>` tag in inline code or an `<h1>` tag in prose, a paragraph over `---` or `===`, `> ## Plan`, fullwidth number signs, a no-break space after the `#`s, a heading indented two spaces, and `**Also:**` or `Also:` in a bold-form section |
| TC-INS-112 | `test_rereview_may_rewrite_text_after_a_top_level_heading` | Guard: a re-review draft may rewrite the text after `## Next` or `<h2>Next</h2>` at the start of a line, which end the owner's section, and one that keeps the whole section past each line of TC-INS-111 is written |
| TC-INS-113 | `test_rereview_that_rewrites_owner_text_after_an_inline_heading_tag_is_not_written` | A re-review whose draft rewrites the owner's text after an `<h2>` tag inside the owner's prose writes nothing: no write token, the owner-feedback note, the re-review stays pending and one failed attempt |
| TC-INS-114 | `test_unreviewed_duplicates_closed_together_get_the_standard_wording` | When a run closes both open issues of a key, the ledger's first, the second close still counts nothing, but its comment and Slack line are the standard ones, not a duplicate's; the key is counted once |
| TC-INS-115 | `test_duplicate_closed_before_the_ledger_issue_is_worded_once_that_one_is_closed` | A duplicate closed while the ledger's issue waits for its update is worded after that issue's close: when the update fails its review and the ledger's issue is closed too, the duplicate gets the standard comment and Slack line |
| TC-INS-116 | `test_duplicate_close_is_explained_before_the_sessions` | Guard: a duplicate whose key has no close waiting for an update gets its duplicate comment, naming the ledger's issue, before the run's sessions start |
| TC-INS-117 | `test_rereview_that_adds_text_after_an_hn_tag_with_other_whitespace_is_refused` | A re-review draft that adds an `<h2` tag line and new text right after a trailing owner section is refused when a no-break space, an ideographic space or a line separator follows the tag's name, one named subTest each: GitHub shows that line as text |
| TC-INS-118 | `test_rereview_may_add_text_after_an_hn_tag_with_a_space_or_a_tab` | Guard: `<h2 x>` and `<h2\tx>` at the start of a line end the owner's section, so text added after them, or rewritten after them, is written |
