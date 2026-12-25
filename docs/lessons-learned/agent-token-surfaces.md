<!-- knowledge:agent-token-cannot-comment-on-prs:start -->
## Scoped agent tokens cannot comment on a pull request

The dev and review agents run with a scoped token that has `issues: write` and `pull_requests: read`. It can comment on the issue, but `gh pr comment` fails with `Resource not accessible by integration (addComment)`.

An acceptance criterion that asks for evidence "as a PR comment" therefore cannot be met by either agent. Ask for the evidence as a comment on the issue instead.

The `create-issue` skill (`SKILL.md` and `references/ac-verification.md`) still names PR comments as an agent-writable surface. Correct that text when you next change the skill.
<!-- knowledge:agent-token-cannot-comment-on-prs:end -->
