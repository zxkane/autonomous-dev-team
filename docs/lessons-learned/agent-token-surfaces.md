<!-- knowledge:agent-token-cannot-comment-on-prs:start -->
## Scoped agent tokens cannot comment on a pull request

The dev and review agents run with a scoped token that has `issues: write` and `pull_requests: read`. It can comment on the issue, but `gh pr comment` fails with `Resource not accessible by integration (addComment)`.

An acceptance criterion that asks for evidence "as a PR comment" therefore cannot be met by either agent. Ask for the evidence as a comment on the issue instead.

<!-- knowledge:agent-token-cannot-comment-on-prs:end -->
