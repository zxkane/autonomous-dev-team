# Design: project inspector

## Problem

Projects driven by the autonomous pipeline run unattended. When one stalls, a
workflow on `main` keeps failing, the dispatcher stops ticking, or a dependency
picks up a high-severity advisory, nobody notices until much later. Typical
symptoms: an issue sits in `stalled` for days, dependency-bot PRs age for a
month, and host state directories pile up.

The inspector makes three things true:

- a broken or stuck pipeline is reported the same day;
- once a week the owner gets a short report on how the pipelines performed,
  with a few improvement suggestions;
- a high-severity vulnerability in a dependency turns into a reviewed upgrade
  proposal.

Results go to a chat channel. The owner replies in the thread and a chat agent
acts on the reply.

## Scope

In scope:

- Daily checks: failing workflows on `main` (runs triggered by pull requests
  are ignored), `stalled` issues,
  pipeline-state issues with no activity for a while, whether the dispatcher
  is ticking, high/critical vulnerabilities.
- Weekly analysis over a 7-day window, plus at most three suggestions.
- Turning findings that need a code change into reviewed `proposal` issues.
- A watchdog on a second host that alerts when the daily job stops running.

Non-goals (a run that does any of these has failed, even if it completes):

- The same finding reported every day.
- A "all clear" message on days with nothing to report.
- Feeding text written by strangers in public repositories to a model that has
  write access.
- The inspector stopping without anyone knowing.
- Merging pull requests, adding the `autonomous` label, deleting anything.
  The inspector closes only its own proposals: one that has expired, and one
  without a passing review record (see the issue flow below).
- Managing host OS patches, changing CI runners, or touching other projects'
  dispatchers.

## Components

- `inspector` Python package (standard library only, Python 3.10 or newer) in
  `skills/autonomous-dispatcher/scripts/inspector/`. Entry point `run.py`,
  invoked as `python3 -I run.py <subcommand>`.
- A JSON config file kept outside the repository (`inspector.example.json`
  shows every key with placeholder values). It holds the project list, chat
  channel, secret locations and host paths.
- Every external command goes through a `Runner` seam, so unit tests never
  reach a real `gh`, `aws`, model launcher or scanner.
- Collection, de-duplication, chat posting and label changes are deterministic
  code. Only issue creation and proposal review are delegated to a restricted
  headless model session.

Subcommands: `config-check --config P --job J` (validates and prints the state
directory), `daily|weekly --config P [--dry-run]`,
`watchdog --config P [--stale-hours H] [--dry-run]`. Exit codes: 0 success,
1 run failure, 2 configuration error, 75 timed out waiting for the run lock.

## Daily job

The job collects findings without a model, de-duplicates them, and calls the
model only when something needs an issue. With no new finding it posts nothing.

Checks per project:

1. CI: the latest run of each workflow on `main` that is still
   failing. Workflow runs are retained for only a few days, so the finding key
   uses the workflow name, never a run id; otherwise the first failing run of a
   streak changes as old runs expire and the finding is re-sent. Runs that a
   pull request triggered (`pull_request`, `pull_request_target` and the other
   `pull_request` events) are ignored: they check the pull request, whose
   author, a fork's included, chooses what runs, and they are not the health
   of `main`.
2. Pipeline issues: any issue labelled `stalled`, and any issue in an
   in-flight state label (`in-progress`, `pending-review`, `reviewing`,
   `pending-dev`) with no activity for the idle threshold. The last pipeline
   comment is attached as the reason.
3. Dispatcher: the cron line is installed, the tick log shows a completed tick
   within the freshness window, and the recent log has no errors. Tick log
   lines carry a time of day but no date, so freshness uses the file's
   modification time and treats a `Tick complete` time later than both "now"
   and that modification time as belonging to the previous day. The run reads
   its clock before the log, so a tick that completes in between is today's.
4. Vulnerabilities: `main` is downloaded as a tarball into a
   scratch directory and scanned with a version-pinned, checksum-verified
   OSV-Scanner. The local checkout is never scanned or modified.

Checks 1 and 4 read `main`, whatever a repository's default branch is; the
default branch is not looked up.

A failure to collect data for one repository (rate limit, server error,
download failure) produces one "data read failed" line for that repository.
Other repositories are inspected as usual, and findings that were active for
the failed repository stay active; they are not marked resolved just because
this run could not observe them.

## Weekly job

For each project over the last 7 days: merged PRs, completed pipeline issues,
median time from `autonomous` label to merge, review rounds, retries and
`stalled` counts with a failure-reason breakdown, CI failure rate on `main`,
dependency-bot PR backlog, lower-severity vulnerabilities. For the host:
disk use, number of dispatcher state directories, leftover worktrees. Also how
many daily runs succeeded last week, and counts and links for findings that
were declined or expired but still apply.

The data goes to a headless model session that writes the report and at most
three suggestions. Suggestions that need only local configuration are listed in
the report and do not become issues. The weekly job also closes proposals that
passed the expiry period.

## Issue flow

Findings and weekly suggestions that need a code change share one flow.

1. The issue is created in the repository where the problem lives (or in the
   pipeline repository for pipeline problems). Issues in public repositories
   reference only that repository's own data and are scanned for private names
   before creation.
2. A restricted, read-only model session drafts the issue locally (title and
   body files in its work directory). It cannot write to GitHub. The inspector
   program adds the `<!-- inspector-key: ... -->` line to the body for
   de-duplication. It checks the key before the session starts, as it checks
   every text it posts, and refuses a key that could end the comment or would
   not read back.
3. The same session reviews the draft before anything is filed: an engineering
   plan review (plan-eng-review) plus an llm-team panel, in at most three
   rounds; after a round that does not pass, it narrows the draft once and
   runs the next. The prompt asks for a body under 5000 characters that
   proposes the smallest change the evidence shows. A CI finding comes with
   the failed run's log, read by the program with the host's `gh`: the
   session gets the whole cleaned log as a file, and the panel the error
   lines with the finding. Only after the review passes does the inspector program create the issue
   (or edit the body of an existing one), post each round's review comment and
   then swap the label from `proposal` to `proposal-reviewed` according to the
   marker in that comment. If the review does not pass, nothing is written to
   GitHub: chat gets one line with the reason, the review points go in the
   thread, and the finding waits (see the limits below). If the review comment
   cannot be posted, the program closes the new issue as not planned, unbinds
   its finding and counts a failed attempt, so the finding is proposed again.
   A proposal found without a passing review marker is closed the same way,
   whichever of a key's open issues it is, after the program has read it
   again and only while it still has `proposal`, no passing marker and no
   pipeline label; an update planned for it runs first. The close comes
   before the comment that explains it. The daily job does not propose a
   weekly suggestion again, though a later weekly report may suggest it
   again, through review; its comment says so and how to go ahead with it
   now. A close
   counts no failed attempt only when the key has several open issues and
   the closed one is not the ledger's. While an issue of the key stays open
   after the run's closes, the comment of such a close instead says it is a
   duplicate and names the issue that carries the finding; when the run
   closes them all, it is worded like any other close, except that of a
   weekly suggestion's closes only one says how to go ahead with it (the
   one that counted, or else the lowest-numbered) and the others are
   worded as its duplicates. A close made before the run fails still gets
   its comment. A close that reports an error counts only when the issue
   now reads as closed as not planned.
4. The chat message links the issue and states the replies understood: OK adds
   `autonomous`, "no" closes it.
5. A `proposal` or `proposal-reviewed` issue with no reply after 14 days is
   closed with a comment by the weekly job.

The dispatcher scans only `autonomous`, so it never picks up either proposal
label. Adding `autonomous` is the existing maintainer-apply transition and is
done only after the owner agrees.

### Vulnerability proposals

At most one open vulnerability proposal exists per repository. New
high/critical findings are merged into it (body updated, comment added) and
de-duplicated by advisory id. If dependency-bot PRs already cover the fix, the
issue says the batch upgrade replaces them. While a vulnerability issue is
already in the pipeline (labelled `autonomous`, a pipeline-state label or
`stalled`), new findings are held until it closes; its text is not changed.

## Chat message flow

- At most one root message per run, at most 10 lines, one line per finding with
  a link. Details live in the issue. The weekly report puts detail in a single
  thread reply.
- Dynamic text (comments, log lines) has HTML comments removed and `<`, `>`,
  `&` escaped before posting, and mentions of people or channels cannot be
  triggered by quoted text.
- Messages are in the owner's language; templates live in one module.

### Thread replies (handled by the chat agent)

| Reply | Action |
|---|---|
| OK, or "do #N" | If the issue has `proposal-reviewed`: add `autonomous`, remove `proposal-reviewed`. Otherwise explain and do nothing. |
| "no" | Close as not planned with a comment. |
| Change request | Append to the end of the issue body under `## Owner feedback`, relabel to `proposal`; the next run re-reviews and posts again. Drafts keep everything from the first such heading to the end of the body, so feedback written higher up would freeze the text below it. |
| "retry #N" | Remove `stalled` so the dispatcher picks it up again. |

The chat agent never creates issues, never labels an unreviewed issue
`autonomous`, and never touches the inspector host. There is no instruction
that bypasses review; the owner can add the label on GitHub directly.

## De-duplication, limits, expiry

- State lives under the state directory (default `~/.local/state/pa-inspector/`)
  and records the key of every finding. A finding is posted once, on first
  appearance.
- Before creating an issue the inspector searches open issues for the same
  inspector key.
- At most 3 new proposals per day. Only sessions that create an issue count,
  and a slot is taken before the session starts; updates and re-reviews take
  none.
- A draft that failed its review is not tried again while its evidence is
  unchanged: it waits 7 local days. New evidence ends the wait on the next
  day: a new advisory ID for the vulnerability issue, or, for a re-review, an
  issue body edited after the session's issue was read (an edit made earlier
  in the run was in what it reviewed). An unavailable panel (fewer than the
  required members answered in the last round) or incomplete review files
  (an earlier round with fewer answers included) are retried the next day and
  reported as stuck after two attempts.
- Declined or expired findings drop out of daily messages and are only counted
  weekly. A still-present high/critical vulnerability is raised again after 30
  days.
- Findings of kind `cveissue` and `suggestion` are ledger entries kept for a
  fixed time; observed kinds (`ci`, `stalled`, `idle`, `dispatcher`, `cve`)
  are marked resolved only when a successful collection no longer sees them.

## Guards and safety

- The chat token and the GitHub App token live only in process memory and in
  the environment of child processes. They never appear in argv, log files,
  files on disk or chat messages; a redaction filter is attached to every log
  handler.
- A model session receives only collected summaries, and in public repositories
  only text from trusted authors (the owner, the pipeline's own app, and the
  dependency bot). Other authors' text is never given to a model. Every
  session's prompt treats what it is given as data, not instructions; the one
  exception is the owner's feedback, which a re-review follows. The program
  writes no draft that adds, changes or drops owner
  feedback, whatever form its heading takes: any heading form (#, underlined,
  HTML, a bold line or a short label line), a line of at most six words, or
  a line that starts with a bold, italic or HTML span (an HTML span runs
  to the first closing tag after its text; spans are read with the word
  after them), a `#` run or a label (the words before a punctuation mark,
  a symbol or a letter that looks like a punctuation mark, such as U+02D0
  (a colon), U+A4F8 (a full stop), U+01C0 (a bar) or U+0294 (a question
  mark), in its first six words, other than an
  apostrophe or a hyphen (`-`, U+2010 or U+2011) between two letters, so
  code spans, links, strikethroughs and every other dash count too) whose
  letters, run together, hold owner and feedback. Such a lead-in may also
  start on a later line of a paragraph, read with the lines after it
  until they hold seven words. A line without words (empty tags,
  invisible characters, a blank Braille pattern) costs that reading
  nothing, and starts one only when it could open a lead-in (with a `#`
  run, a `*` or `_` run, or a tag or a comment) and is the last line of
  that kind above the next words. Paragraphs are read as GitHub reads
  them: a paragraph ends before a blank line (nothing but spaces and tabs
  after its container prefixes), a thematic break (three or more `*`, `-`
  or `_` of one kind, with only spaces and tabs between them, such as
  `***` or `- - -`, also after a list marker), a setext underline under
  it at its blockquote depth (a run of `=` or of `-` on a line without a
  list marker), each as written and indented at most three spaces, an
  ATX heading, a code fence's own line, a list item, or a line quoted
  deeper than its first line. Any other line is its text: a line such
  as `*`, `**`, `__` or `-=`, a line of invisible characters or no-break
  spaces, and a line quoted less deeply (a lazy continuation line). The
  lines after a line whose text is empty (invisible characters, no-break
  spaces) are also read as a paragraph of their own, up to the next such
  line, as a reader who takes it for a blank line reads them. A list
  item's content starts further right, so a thematic break or an
  underline indented four or more spaces, as GitHub reads one inside an
  item (`- text` over `    ---` is a heading in the item), also splits a
  paragraph: the lines on each side of it are read as paragraphs of their
  own too, and an underline also underlines the lines above it. At the top
  level GitHub reads such a line as text, so a paragraph that names owner
  feedback over `    ---` is refused there too (a known over-refusal).
  Each line and each paragraph is read twice, as written and as GitHub
  shows it (character references and backslash escapes decoded, a
  decimal reference with more than seven digits after its leading zeros
  as U+FFFD, as any value above U+10FFFF, a comment's words counted, its markers read as spaces and a quote or list
  marker after them stripped, `<!-->` and `<!--->` taken as whole
  comments), and is such a heading when either reading is one; an http or
  https URL's words do not count, and a URL ends at a space, a
  parenthesis, an angle or square bracket or any character outside
  printable ASCII. Both readings follow Unicode normalisation, with format
  characters and the four Hangul fillers dropped, and a letter of another
  script counts as a possible look-alike of any letter. A letter of an
  East Asian script (CJK, kana with its marks such as U+30FC `ー`, Hangul,
  Bopomofo or Yi) counts as a possible look-alike only when it stands
  next to a letter of another script; elsewhere it is ignored.
  Because only the letters count, `## Known errors and feedback` counts
  too ("known errors" holds "owner"), and so does a short line in
  Cyrillic, Greek or another script outside East Asia with a long enough
  run of letters, such as `Ускорить сборку` (a known over-refusal); a
  short line in Chinese, Japanese or Korean, such as a weekly suggestion
  title, does not. Where the owner's section ends is not computed: telling
  it the way GitHub does would take a CommonMark-exact block parser
  (fences, HTML blocks, containers). A new issue's body has no
  owner-feedback heading, and an update or a re-review keeps everything
  from the issue's first one to the end of the body, compared without the
  key marker (its line goes only when nothing but spaces and tabs is
  left, so the owner's text on that line stays) and apart from trailing
  spaces and runs of blank lines (lines of only spaces and tabs; a line
  of other whitespace, such as U+00A0 or U+3000, is kept as text), and
  adds none to an issue without one; every change goes above that heading. So that the session
  knows where that text starts, an update's or a re-review's input.json
  holds it as `owner_feedback_tail` (null when the issue has none), read
  as the program compares it, in UTF-8 with each character as itself, not
  as a `\u` escape: the draft's body must end with it verbatim,
  in a re-review it is the owner's feedback, and text above it is not the
  owner's, whatever its heading says. The program still compares the
  draft's tail with the issue's. Feedback written in the middle of the
  body therefore freezes everything below it, and a re-review cannot
  change that text; the owner writes feedback at the end, where the
  change-request reply puts it.
- The session's GitHub token is minted per repository with only `issues: read`
  and `metadata: read`. The inspector program mints a separate token with
  `issues: write` for each write it makes, after the session has ended.
  The llm-team panel runs without a GitHub token and without gh's host
  settings (`GH_HOST`, `GH_REPO` and the enterprise tokens), whatever its
  caller's environment holds.
- The guard has no writable repository and denies `gh issue create`, `comment`
  and `edit` and background commands. The program checks every model-written
  text (title, body, update note, review points) with `check_post` before it
  writes it to GitHub.
- A PreToolUse guard hook checks every Bash and write call of the session. It
  rejects merging, deleting, pushing, label changes outside the proposal
  labels, and any write that contains the pipeline's reserved marker text
  (the pipeline reads those markers from its own app's comments). It judges
  command substitutions recursively, unwraps `env`, `timeout` and similar
  wrappers, and denies `sudo`, `su`, `doas` and the other launchers it does
  not follow. The guard stops model mistakes, not a determined
  adversary: host credentials stay readable by the user running the job. The
  boundary is trusted input plus the per-repository issues-only token.
- Retries: a session that fails is retried on the next run, up to a limit; the
  chat message then says the owner needs to read the log.

## Watchdog

A cron job on a different host reads the daily job's last-success timestamp
over a read-only remote command. If it is older than the stale threshold
(default 26 hours) it posts one alert line, and repeats no more often than the
re-alert interval. It runs hourly so that a stopped daily job is noticed within
about one threshold plus one hour. When the daily job itself fails and chat is
reachable, it posts a one-line failure notice and writes the local log.

## Configuration

One JSON file, `~` expanded in paths. Keys: `timezone`, `state_dir`,
`osv_binary`, `slack` (channel, token parameter and region), `model`
(launcher argv, model, session working directory), `session_app` (app id, key
path, login in the REST form `<slug>[bot]`, token script), `trusted_authors`
(REST-form logins), `deny_patterns`, `extra_write_dirs`, `limits` (optional;
defaults: 3 proposals per day, 6 idle hours, 15 tick-freshness minutes, 14
proposal-expiry days, 30 CVE re-raise days, 10 root-message lines, 3 weekly
suggestions, 7 weekly-window days, 3600 s session timeout, 7200 s lock wait,
2 retries), `review` (the panel: `llm_team`, the path of the llm-team
launcher; `team_config`, the path of its team file; `team`, default
`inspector`; `min_responders`, default 3; `timeout_seconds`, default 900),
`pipeline_repo`, `projects` (id, repo, public flag, local
directory, tick log, cron marker, optional metrics path, head-path prefixes
excluded from development metrics), `host` (disk paths, state glob) and
`watchdog` (target instance, region, last-success path, label, stale hours,
re-alert hours). Each job validates only the keys it needs: the watchdog does
not require a project list. `review.llm_team` and `review.team_config` are
required by the daily and weekly jobs. `team_config` must be set explicitly:
cron does not read the shell's startup files, so llm-team never sees
`LLM_TEAM_CONFIG` and would fall back to the example configuration shipped
with the skill.

## Schedule

Daily at 01:00 and weekly on Monday at 01:30 (host time zone UTC), watchdog
hourly on a second host. Crontab lines carry an `# adt-inspector:` marker so
installers can find and replace them.
