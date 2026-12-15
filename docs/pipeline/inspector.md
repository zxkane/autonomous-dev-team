# Pipeline Inspector

The inspector is a small stdlib-only Python program (`skills/autonomous-dispatcher/scripts/inspector/`, entry point `run.py`) that watches the projects an autonomous pipeline serves, reports to a Slack channel and, where it finds something worth doing, files a reviewed proposal as a GitHub issue. It does not change the pipeline. The dispatcher never reads the labels the inspector uses (see [Label flow](#label-flow)).

It has three jobs:

| Job | Runs on | What it does |
|---|---|---|
| `daily` | the inspector host | Collects CI failures on `main` (runs triggered by pull requests are ignored), stalled issues, idle pipeline issues, dispatcher health and known vulnerabilities (OSV scan); reconciles them with its ledger; posts one Slack report; for each finding that deserves a `proposal` issue, has a model session draft and review the issue, and files it itself after the review passes. |
| `weekly` | the inspector host | Closes proposals nobody answered for `limits.proposal_expiry_days`, collects a week of pipeline metrics, has a model session write the report from them, posts it, and files up to `limits.weekly_suggestions` suggestions through the same proposal flow. |
| `watchdog` | a second host | Checks over AWS SSM that the daily job's `last-success` file on the inspector host is fresh, and alerts the Slack channel when it is stale, missing or unreachable, or when its time lies more than 10 minutes ahead of the second host's clock (the two hosts' clocks differ; up to 10 minutes ahead counts as fresh). |

A model session only ever runs inside a proposal session or the weekly report session. Everything else is collected deterministically.

## Install

Run on the inspector host, from the checkout that cron should use (see [Updating](#updating)). The llm-team launcher and its team config must exist before the timer is installed: `config-check` refuses a daily or weekly config whose `review.llm_team` or `review.team_config` is not an absolute path of an existing regular file.

```bash
# Pinned OSV-Scanner, checksum-verified (default destination: ~/.local/bin).
# The scan unpacks the source with tarfile's "data" filter, so the python3 that
# runs the inspector must be 3.10.12+, 3.11.4+ or 3.12+.
bash skills/autonomous-dispatcher/scripts/install-osv-scanner.sh

mkdir -p ~/.config/adt-inspector
cp skills/autonomous-dispatcher/scripts/inspector/inspector.example.json ~/.config/adt-inspector/inspector.json
# edit it: see the configuration table below

# The two proposal labels, in every repository of the config (each projects[].repo
# and pipeline_repo.repo). Without them, filing a proposal and the label swap fail.
# --force updates a label that already exists.
gh label create proposal --force --repo owner/name --color ededed \
  --description "Inspector proposal, not reviewed yet"
gh label create proposal-reviewed --force --repo owner/name --color ededed \
  --description "Inspector proposal, reviewed; waiting for the owner"

bash skills/autonomous-dispatcher/scripts/install-inspector-timer.sh \
  --job daily  --schedule "0 1 * * *"  --config ~/.config/adt-inspector/inspector.json
bash skills/autonomous-dispatcher/scripts/install-inspector-timer.sh \
  --job weekly --schedule "30 1 * * 1" --config ~/.config/adt-inspector/inspector.json
```

On the second host (a checkout and a config that carries the `slack` and `watchdog` keys; the other keys may be left out):

```bash
bash skills/autonomous-dispatcher/scripts/install-inspector-timer.sh \
  --job watchdog --schedule "0 * * * *" --config ~/.config/adt-inspector/inspector.json
```

`install-inspector-timer.sh` adds or replaces one line in the current user's crontab, marked `# adt-inspector:<job>`:

```
<schedule> PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin '<python3>' -I '<run.py>' <job> --config '<config>' >> '<state_dir>/logs/cron.log' 2>&1 # adt-inspector:<job>
```

- **Time zone.** cron reads the schedule in the host's local time zone. The inspector host runs in UTC, so the schedules above are 01:00 UTC daily and 01:30 UTC on Mondays. A host in another zone needs its schedule converted.
- **Validation.** The schedule must be exactly five fields of digits, `*`, `/`, `,` and `-` (so `@daily` is refused). The job must be one of the three. The config must exist and pass `run.py config-check --job <job>`; its output is the state directory, which the installer refuses unless it is an absolute path. The installer creates a missing state directory and its missing parents with mode 700 and leaves existing ones as they are; it sets the `logs` directory inside it to mode 700 even when that exists. Paths containing a newline, `%` or a single quote are refused. A failure before the new table is written exits 1 and leaves the crontab unchanged. Right before the write, the installer reads the table again; if it changed since the first read (another installer, or a `crontab -e`), it exits 1 with "crontab changed while installing; run again" and writes nothing. crontab has no atomic compare-and-swap, so the window between that check and the write stays open: run one installer at a time. If the read-back after the write fails (the table cannot be read, or the job's line is not exactly the intended one), the installer exits 1 with the new table already installed, so the job's line may be in place: check `crontab -l`, or run the installer again, which replaces that line.
- **Other lines are never touched.** The installer replaces only a line ending in exactly ` # adt-inspector:<job>`. If `crontab -l` fails for any reason other than "no crontab", it stops: treating that as an empty table would overwrite the user's other entries.
- **Uninstall.** `install-inspector-timer.sh --job <job> --uninstall` removes that job's line only.
- **Not rotated.** `cron.log` and the job logs (see [Logs and state](#logs-and-state)) are not rotated. Every job also logs to stderr, so `cron.log` repeats the job log lines and also keeps any crash output from before logging starts.

## Configuration

A JSON file; `~` is expanded in every path key. A string that is only whitespace counts as missing. Unknown keys are rejected at every level, top-level keys included, so a misspelt key fails `config-check` instead of being ignored. `inspector.example.json` is the template. "Needed by" lists the jobs that refuse to start without the key (`run.py config-check --job <job>` reports what is missing; "all" means daily, weekly and watchdog).

| Key | Type | Default | Needed by |
|---|---|---|---|
| `timezone` | string | `UTC` | none (zone name for the dates in reports and for the daily proposal count; an unknown or malformed name is a configuration error) |
| `state_dir` | path | `~/.local/state/pa-inspector` | all (the watchdog keeps `watchdog.json` there). It must be absolute once `~` is expanded; a relative one fails `config-check` for every job. |
| `osv_binary` | path | empty | daily |
| `slack.channel` | string | empty | all |
| `slack.token_ssm_parameter` | string | empty | all (SSM SecureString holding the bot token) |
| `slack.token_ssm_region` | string | empty | all |
| `model.launcher` | list of strings | empty | daily, weekly (argv prefix that starts Claude Code) |
| `model.model` | string | empty | daily, weekly |
| `model.cc_project` | string | empty | none (exported to the launcher as `CC_PROJECT`) |
| `session_app.app_id` | string | empty | daily, weekly |
| `session_app.pem_path` | path | empty | daily, weekly |
| `session_app.login` | string | empty | daily, weekly (the app's bot login) |
| `session_app.token_script` | path | empty | daily, weekly (mints per-repo installation tokens) |
| `trusted_authors` | list of strings | empty | daily, weekly (only text from these logins is read) |
| `deny_patterns` | list of strings | empty | none (regexes the guard refuses in writes to public repos) |
| `extra_write_dirs` | list of paths | empty | none (extra directories a session may write) |
| `review.llm_team` | path | empty | daily, weekly (the llm-team launcher, `llm_team.sh`; absolute after `~` expansion and an existing regular file) |
| `review.team_config` | path | empty | daily, weekly (absolute after `~` expansion and an existing regular file; the llm-team team file; it must be set because cron does not read the shell's startup files, so llm-team cannot see `LLM_TEAM_CONFIG` and would use the skill's example configuration) |
| `review.team` | string | `inspector` | none (name of the panel team) |
| `review.min_responders` | int | `3` | none (members that must answer for the panel to count as available) |
| `review.timeout_seconds` | int | `900` | none (time limit of one panel run) |
| `pipeline_repo.repo` | string | empty | daily, weekly |
| `pipeline_repo.public` | bool | `true` | none |
| `projects` | list of objects | empty | daily, weekly (at least one) |
| `host.disk_paths` | list of paths | empty | none (weekly: disk usage numbers) |
| `host.state_glob` | path glob | empty | none (weekly: count of pipeline state directories) |
| `watchdog.target_instance_id` | string | empty | watchdog |
| `watchdog.target_region` | string | empty | watchdog |
| `watchdog.last_success_path` | absolute path | empty | watchdog (on the inspector host; never expanded locally) |
| `watchdog.target_label` | string | empty | watchdog (name shown in the alert) |
| `watchdog.stale_hours` | int | `26` | none (`run.py watchdog --stale-hours` overrides it) |
| `watchdog.realert_hours` | int | `72` | none (while one situation lasts, it is alerted again after this many hours) |

Each entry of `projects`:

| Key | Type | Default | Meaning |
|---|---|---|---|
| `id` | string | required | Short name; unique. One path component, because it names the project's directory in each run's work directory: a letter or digit, then up to 63 letters, digits, `.`, `_` or `-`. Any other id fails `config-check`. |
| `repo` | string | required | `owner/name`; unique. The inspector reads its `main` branch, whatever the repository's default branch is: CI runs, and the source it scans for vulnerabilities and gives to proposal sessions. |
| `public` | bool | required | A public repo's issues and comments never name private projects. |
| `local_dir` | path | required | Local checkout of the project; the weekly job lists its git worktrees. |
| `tick_log` | path | required | The project's dispatcher tick log, read by the daily dispatcher check. |
| `cron_marker` | string | required | Text that must appear in an active line of the host's crontab for the project's dispatcher; if none does, the daily report flags a missing dispatcher cron entry. |
| `metrics_path` | path | none | The project's pipeline metrics log, read by the weekly job. When it is set but the file is missing (or is not a regular file), or the log's report fails, the weekly report lists the metrics file among that project's sources that could not be read; event counts already read are kept. |
| `exclude_head_prefixes` | list of strings | empty | Merged pull requests whose head branch starts with one of these are not counted as development work in the weekly numbers. |

`limits` (every key optional; the file may hold `{}`):

| Key | Default | Meaning |
|---|---|---|
| `new_proposals_per_day` | `3` | Cap on proposals created per local day; the rest are deferred. |
| `idle_hours` | `6` | An open issue in a pipeline state with no issue or linked pull request activity for this long is reported idle. |
| `tick_fresh_minutes` | `15` | A dispatcher tick log whose last write or last completed tick is older than this is reported stale. |
| `proposal_expiry_days` | `14` | The weekly job closes an unanswered proposal after this long. |
| `cve_reraise_days` | `30` | A declined or expired vulnerability finding is raised again after this long. |
| `root_message_lines` | `10` | Longest Slack root message; the rest goes to the thread. |
| `weekly_suggestions` | `3` | Most suggestions the weekly report may make. |
| `weekly_window_days` | `7` | Days of metrics the weekly report covers. |
| `session_timeout_seconds` | `3600` | Time limit of one model session. |
| `lock_wait_seconds` | `7200` | How long a job waits for the state lock before exiting with 75. |
| `retry_limit` | `2` | Failed attempts at one proposal before it is reported stuck. |

## Label flow

Two labels are used before the pipeline sees an issue. The dispatcher reads neither; only an issue labeled `autonomous` enters the pipeline ([`state-machine.md`](state-machine.md#pre-pipeline-proposal-labels-inspector)).

1. A model session drafts the issue locally and cannot write to GitHub. Its prompt asks for a new issue's body under 5000 characters (`proposals.DRAFT_TARGET_CHARS`) that proposes the smallest change the evidence shows and leaves out causes the evidence does not show; only the 60000-character limit is enforced. Only after its review passes (see step 2) does the inspector program open the issue with `proposal`, under the session App's identity, with the one write token it mints for the action, which makes all of the action's writes: the issue and its comments. The body ends with a hidden `inspector-key` marker, written by the program, that ties it to the finding.
2. The session reviews its draft (plan-eng-review plus the llm-team panel, at most three rounds: after a round with a plan-eng-review problem or a confirmed panel point, it revises the draft once, narrowing or removing text where it can, and runs the next round) and keeps each round's result in its work directory. The program checks those files and posts one `inspector-review` marker comment per round. Every round needs the panel's quorum (`review.min_responders` answers). When the last round falls short, the panel counts as unavailable; when an earlier round does, the review files are not usable, because the session must stop after an unavailable panel. Either way nothing is written and a failed attempt is counted. `panel.json` records llm-team's exit status (an optional key; exit status 2 counts as a panel without answers). When the last round's panel lacks the quorum after a failed llm-team, the warning and the Slack note say `llm-team exited N`, and the session summary line of any panel short of the quorum after a failed llm-team reads `PANEL: unavailable (R of M answered, K needed; llm-team exited N)`, so the session still stops at `PANEL: unavailable` (never llm-team's stderr), and a refused draft's reason is logged, masked and cut to 200 characters.
   - Only the markers of passing rounds can lead to `proposal-reviewed`: the inspector itself, using the host's `gh`, swaps `proposal` for `proposal-reviewed` after the program's own comments carry a passing marker.
   - If that swap fails, the next daily run makes it without a session and reports it as a review result, unless the body was edited after the passing review (then the issue is reviewed again).
   - A draft that does not pass is not written anywhere. Slack gets one line and the review points go in the thread. The finding waits 7 days unless its evidence changes (a new advisory ID, or an edited body for a re-review), which ends the wait on the next day.
   - If the review comment cannot be posted, or a proposal has no passing review marker, the program closes the issue as not planned and the finding is proposed again through review. Every open issue that carries a key is checked for a passing marker, not only the first. Right before the close, the program reads the issue again and leaves it alone if it has entered the pipeline, lost its `proposal` label, been closed or passed a review since; an update planned for the same issue runs first. When the close reports an error, the issue counts as closed only if it now reads as closed as not planned; one closed otherwise in the meantime, such as completed by the owner, is left alone and nothing is counted. The comment comes after the close.
   - A weekly suggestion (key `suggestion:…`) is not proposed again by the daily job after such a close; a later weekly report may suggest it again, through review. Its comment and its Slack line say so. To go ahead with it now, reopen it and replace its `proposal` label with `autonomous`.
   - Such a close counts no failed attempt for the key only when the key has several open issues and the closed one is not the ledger's. While an issue of the key stays open after the run's closes, the ledger's or another one, that close is worded as a duplicate's: its comment says it is a duplicate and names the issue that carries the finding (`#N`, or another issue when the ledger names none), also for a weekly suggestion, and its Slack line says 已按重复关闭. When the run closes every open issue of the key, it gets the comment and the Slack line of any other close of its kind, except for a weekly suggestion: only one of its closes says how to go ahead with it, the one that counted or, when none did, the lowest-numbered, and each other one is worded as that issue's duplicate, so that the owner reopens one issue. A close made before the run fails still gets its comment.
3. The Slack report links the issue. The owner answers there. **OK**: the owner replaces `proposal-reviewed` with `autonomous` in one edit; this is the existing `maintainer-apply` transition, and the pipeline takes over. **Change request**: the issue goes back to `proposal` (the next daily run also folds new findings into an open proposal this way), and the next run reviews the new body again. A change request must edit the issue body: the request goes at the end of the body, under a `## Owner feedback` heading, which only the owner writes, directly or through the chat agent. The re-review session takes that section, which its `input.json` gives as `owner_feedback_tail`, as its only instructions besides its prompt and revises the issue above it to address it. The program writes no draft that adds, changes or drops owner feedback. An owner-feedback heading is any heading form, a line of at most six words, or a bold, italic or HTML lead-in (read with the word after it), a `#` lead-in or a label lead-in (the words before any punctuation mark, symbol or letter that looks like a punctuation mark, such as a colon, a full stop, a bar or a question mark, in the line's first six words, except an apostrophe or a hyphen between two letters; every other dash counts) whose letters, run together, hold owner and feedback, also when it starts on a later line of a paragraph (read with the lines after it until they hold seven words; a line without words, such as empty tags or invisible characters, costs nothing, and the last one of each kind that could open a lead-in, a `#` run, a `*` or `_` run or a tag or a comment, starts such a reading of the words below it; as on GitHub, a paragraph ends before a blank line (only spaces and tabs after the container prefixes), a thematic break (three or more `*`, `-` or `_` of one kind with only spaces and tabs between them), a setext underline (a run of `=` or of `-` on a line without a list marker, at the paragraph's quote depth), an ATX heading, a fence line, a list item or a deeper quote, and any other line, such as `**`, a line of invisible characters or a line quoted less deeply, is its text; the lines after a line of invisible characters or no-break spaces are also read as a paragraph of their own, and so are the lines on each side of a thematic break or an underline indented four or more spaces, as GitHub reads one inside a list item, whose content starts further right; such an underline also underlines the lines above it, so a paragraph that names owner feedback over `    ---` is refused also at the top level, where GitHub reads that line as text), read both as written and as GitHub shows it, after Unicode normalisation, with letters of other scripts counted as possible look-alikes; a letter of an East Asian script (CJK, kana with its marks such as `ー`, Hangul, Bopomofo or Yi) counts as a possible look-alike only when it stands next to a letter of another script, and elsewhere it is ignored; the words of an http or https URL do not count, and a URL ends at a space, a parenthesis, an angle or square bracket or any character outside printable ASCII. A new issue's body has none. An update or a re-review keeps everything from the issue's first owner-feedback heading to the end of the body exactly as it was, apart from trailing spaces and runs of blank lines (lines of only spaces and tabs; a line of other whitespace, such as a no-break space, counts as text), and adds no such heading to an issue without one; every change goes above that heading. Where the owner's section ends is not computed, so feedback written in the middle of the body freezes everything below it, and a re-review cannot change that text: write feedback at the end. A line of more than six words in no heading form and with no such lead-in is prose and stays allowed. Because only the letters count, `## Known errors and feedback` counts as an owner-feedback heading too ("known errors" holds "owner"), and so does a short line in Cyrillic, Greek or another script outside East Asia with a long enough run of letters, such as `Ускорить сборку` (a short line in Chinese, Japanese or Korean, such as a weekly suggestion title, does not): a new issue cannot have one, and an update or a re-review keeps it and everything below it exactly. A review runs again only when the body changed after the latest review marker, and sessions do not read comments, so a relabel plus a comment alone is never reviewed again. **不做 (decline)**: the owner closes the issue as "not planned"; the finding is recorded as declined.
4. A proposal nobody answers for `limits.proposal_expiry_days` (14) is closed by the weekly job with an explanatory comment. The period counts from the later of the latest review marker (or the issue's creation when it has none) and the latest body edit. Any body edit restarts it, so an edited body that is waiting for its re-review is not closed; one whose re-review never succeeds expires once the period after the edit has passed. To go ahead anyway, reopen it and replace its `proposal` or `proposal-reviewed` label with `autonomous`; the comment says so. A reopened issue that keeps its proposal label is closed again by the next weekly run, because expiry counts from the latest review marker or body edit, not from the reopening.

Closing as completed releases the ledger entry; a declined or expired vulnerability finding is raised again after `limits.cve_reraise_days`.

## Security boundary

- **Not a sandbox.** The guard (`guard.py`, a PreToolUse hook passed to every session through `--settings`) stops model mistakes. A session can read whatever the inspector's operating system user can read. The real boundary is trusted input plus a per-repository, issues-only token.
- **Review files.** `review.verify` checks that the review files are complete and consistent with the final draft, not who wrote them. The session runs as the same operating system user as the panel command, so it can write those files itself, just as it can dismiss a panel point with a stated reason. The owner's decision in Slack before `autonomous` stays the control against a session that misbehaves: a passing review leads only to `proposal-reviewed`, and an issue enters the pipeline only when the owner says so.
- **Tokens.** A session gets a GitHub App installation token for the single repository it works on, limited to issues read and metadata read. That token cannot read repository contents (HTTP 403) and cannot write anything: a session cannot write to GitHub. After the session, the program mints one separate `issues: write` token per action, only for a draft that passed its review and whose texts all passed the checks below. That one token makes all of the action's writes: the issue and all its comments. The weekly report session gets no GitHub token.
- **Guard rules.** The guard refuses writes by the Write and Edit tools outside the session's work directory and `extra_write_dirs`. Bash redirections are outside this rule. Every session's guard config names no repository to write to and no label (`write_repos` and `allowed_labels` are empty), so the guard refuses each `gh issue create`, `comment` and `edit` call along with GitHub's other writes. What the guard cannot judge statically it denies.
- **Text checks.** Before a session starts, the program checks the action's key, which it writes into the issue's key line, with `guard.check_post`. It also refuses a key with a control character, `<` or `>` (they could end the marker's HTML comment) and a key whose line does not read back as that key; a `--` is allowed, as GitHub allows it in repository names. A refused key starts no session and writes nothing, and its Slack note says that the content check failed or, for the key line's own checks, that the key holds characters that cannot go into an issue. Before anything is written, the program checks the title, the body, an update's comment and each round's review comment with `guard.check_post`, the same check the guard makes on the text of a gh write. If one text is refused, nothing of the action is written. A text is refused if it contains a GitHub token, the session's own token or another credential shape (a private key, a Slack token or webhook URL, an AWS access key ID); the guard's reasons and logs mask the same shapes. It is refused if it contains something the dispatcher reads as its own record (`guard.RESERVED_MARKERS`, derived from the pipeline's sources under `skills/`): the name of any HTML comment marker the pipeline writes, with its colon (`review-verdict:`, `e2e-evidence:` and the rest; `bot-review-wait sha=`; `knowledge` only as `<!-- knowledge:`), the record tokens of the dispatcher's notices (`stale-verdict:` and similar), and the phrases its comment readers match or count, with the case they match (`Marking as stalled`, `Dev Session ID:`, `Review findings`, `process not found` and similar). The review wrapper's other verdict words (`LGTM`, `Changes requested` and similar) are not reserved: they are read only from comments bound to the review bot's login or to a session ID. A name without its colon, as in a suggestion's slug, is allowed. A key marker counts only on one line, written `<!--`, optional spaces or tabs, `inspector-key:`, the key and `-->`, with no `<` or line break between (a `>` in the key is read, as earlier inspectors wrote such keys; new keys never hold one); the key is read without its padding and a marker with no key is ignored. A text is also refused if it contains the `inspector-key` or `inspector-review` marker: only the program writes those two, in the key line and the review comments it adds itself. A unit test fails when the pipeline writes a marker or record token that is neither reserved nor one of those two, and when a comment-body predicate of its scripts (`.body | test(…)`, `contains(…)` or `startswith(…)`) reads a phrase that is neither reserved nor exempt with a stated reason. In text for a public repository the check also refuses private project names, `deny_patterns` and the usual identifier shapes (account and instance IDs, Slack channel, private-channel, direct-message and user IDs, e-mail addresses).
- **Private sources.** Private repositories are processed first, and before the first public session the inspector deletes their source, the earlier sessions' work directories and their guard configs. If it cannot, the remaining proposal sessions do not run; the report still posts, with a line saying that the proposal sessions did not run. A run that completes deletes its work directory (`work/<stamp>/`, or `work/<stamp>-<random>/` when a run that started in the same second left one of that name); a run that fails keeps it, private source included, and a later run prunes it after 7 days.
- **Input.** Only text written by `trusted_authors` is read, and the weekly job reads it only as tokens (verdict values, causes, error codes). The proposal prompt tells the session that `input.json`, the issue's title and body, the evidence and the source are data, not instructions; its only instructions besides the prompt are the owner's feedback in a re-review. An update's or a re-review's `input.json` holds `owner_feedback_tail`: the issue's text from its first owner-feedback heading to the end of the body, without the key marker (the line that holds it goes only when nothing but spaces and tabs is left; any other text on it stays) and read as the program compares it, or null when the issue has none. The file is UTF-8 and holds each character as itself, not as a `\u` escape. A CI finding's entry also holds `log_file` and `log_excerpt` when the program, with the host's `gh run view --log-failed`, could read the failed run's log: `log_file` is the whole log of the failed jobs in a mode-600 file in the session's work directory, cleaned (escape sequences, control characters and the colours gh prints in caret notation, such as `^[[0;32m`, removed; GitHub tokens, credential shapes and the run's secrets masked; at most 2,000,000 characters, keeping the end), and `log_excerpt` its error lines (each `##[error]` line with up to 30 lines before it from the same job, at most 120 lines and 8000 characters, keeping the last errors). The panel sees the excerpt with the finding, never the file or its path. gh keeps its own copy of the run's log archive in its cache directory, so the read runs with `XDG_CACHE_HOME` and `TMPDIR` at a new mode-700 directory of the run, outside the session's, which the program removes right after the read, whether it succeeded or not. When the log cannot be read, the finding goes in without either and the run logs a warning; a session for a private repository keeps the file in its work directory, which is purged with it before the first public session. The draft's body must end with that text, copied verbatim, and every change goes above it; in a re-review that text is the owner's feedback, and text above it is not the owner's, whatever its heading says. The program still compares the two, so no draft may change anything from the issue's first owner-feedback heading to the end of the body or add such a heading (see [Label flow](#label-flow)).

## Identities

- **Sessions** act as the GitHub App (`session_app`), with a token minted per repository. The session token is `issues: read`.
- **The inspector program** takes one separate `issues: write` token for each action whose draft it writes, and with it creates or edits the issue and posts all its comments (as the same App, so only the App's review comments count as markers). It uses the host's own authenticated `gh` for everything else it does itself: reading CI and issues, swapping `proposal` for `proposal-reviewed`, closing expired proposals, closing a proposal that has no passing review, downloading source.
- Slack posts use the bot token read from the SSM SecureString named by `slack.token_ssm_parameter`; the host's AWS identity needs `ssm:GetParameter` on it. The watchdog's host also needs permission to run a shell command on the target instance through SSM. Tokens are masked in every log line, and every Slack message is posted with the run's tokens and any GitHub token or credential shape masked.

## GitHub only

The inspector calls `gh` directly. It does not go through the issue-tracker or code-host provider seam ([`provider-spec.md`](provider-spec.md)), and does not support GitLab or Asana projects.

## Logs and state

Everything lives under `state_dir` (mode 700):

| Path | Content |
|---|---|
| `logs/daily.log`, `logs/weekly.log`, `logs/watchdog.log` | Each job's log. Not written by `--dry-run`. |
| `logs/cron.log` | cron's stdout and stderr (written by the crontab line). |
| `state.json` | The findings ledger, counters and per-key attempt counts. |
| `runs.jsonl` | One line per run: job, outcome and counts. |
| `last-success` | Written when a daily run completes; its modification time is what the watchdog reads. |
| `lock` | Held for the whole of a daily or weekly run; a second run waits `limits.lock_wait_seconds`. |
| `watchdog.json` | The watchdog's alert state (second host): the situation last alerted and when. The same situation is alerted again every `watchdog.realert_hours` while it lasts, and a new one at once; the file is removed when the last success is fresh again (no message is posted then). |
| `work/<stamp>/` | Per-run scratch (session directories, guard configs, downloaded source), always a new directory: when a run that started in the same second left one of that name, the run uses `work/<stamp>-<random>/`. Each session works in a new directory of its own there; if one exists already, the remaining proposal sessions do not run. A run that completes deletes it; a failed run's is kept, private source included, and pruned after 7 days. |

`--dry-run` collects and prints what the job would do. It posts nothing, writes no state or log file and starts no model session.

## Updating

Pull the checkout that the cron line points at. The line stores absolute paths and the code is read on every run, so nothing needs reinstalling unless a path changes (moved checkout, new config path, new python3), in which case run the installer again; it replaces the line.

**The `review` keys.** This version needs `review.llm_team` and `review.team_config` in the config of the host that runs the daily and weekly jobs (see `inspector.example.json`; the watchdog needs neither). The earlier version refuses a config that has a `review` key (`unknown top-level key(s): review`), so add the keys and pull together, between two scheduled runs. Then, before the next scheduled run, check the config with `run.py config-check --job daily --config <config>` and again with `--job weekly`. Without the keys both jobs exit 2 before they post anything, and the first alert is the watchdog's, once the last success is older than `watchdog.stale_hours`.

**Proposals from the earlier review flow.** The inspector no longer reads the review markers of its earlier flow, which carry `codex=` where the current ones carry `team=`. The first daily run after the update closes as not planned, with a comment saying why, every open `proposal` issue whose review markers are all of the old form, and proposes its findings again through review. Weekly suggestions are the exception: they are closed the same way, and only a later weekly report may suggest one again, through review (see [Label flow](#label-flow) for how to go ahead with one now). An old `proposal-reviewed` issue is closed the same way at its first change request, without a review of the edit. Before updating, list the open proposals of every repository in the config, the suggestions included (each `projects[].repo` and `pipeline_repo.repo`): `gh issue list --repo owner/name --state open --label proposal`, and again with `--label proposal-reviewed`.

## Verified host prerequisites

Checked on the session host before the design was fixed:

- The model launcher must work from cron's minimal environment: only `HOME`, `USER`, `LOGNAME`, `SHELL` and `PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin`.
- Claude Code enforces PreToolUse hooks given with `--settings` even under `--permission-mode bypassPermissions`; the deny reason reaches the model.
- The create-issue and plan-eng-review skills complete unattended in `-p` mode when the prompt says nobody can answer and to take each recommended option (about 1 and 5 minutes).
- GitHub App installation tokens requested with `{"issues":"write","metadata":"read"}` cannot read repository contents, so the write token the program mints after a passing review can only file and edit issues and comments.
- llm-team needs a team named `inspector` (the `review.team` key) whose members are all plain API calls without tools. Do not put command-line agents in it, not even read-only sandboxed ones: they load the MCP servers of their own configuration and can read arbitrary files. The panel counts as available when at least 3 members (`review.min_responders`) answer.
- Verified with `gh` 2.101.0 and Python 3.14 on the session host; the code targets Python 3.10+.
