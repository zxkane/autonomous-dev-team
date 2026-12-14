#!/usr/bin/env python3
"""Run the llm-team review panel for the inspector's draft.

    python3 -I team_review.py <panel-config.json> <round>

The panel config is written by the inspector (mode 600) and names the working
directory, the llm-team script, the team, the timeout, the number of members
that must answer, the repository and the action. The draft is read from
<workdir>/draft/. The command prints a summary the session reads: the first
line says whether the panel is available, then one block per member. Exit 0
means the panel ran (even when it is unavailable); exit 2 means a usage or
draft error.

-I drops the script directory from sys.path, so the parent directory (the one
that contains the `inspector` package) is inserted explicitly.
"""
import os
import secrets
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from inspector import review  # noqa: E402
from inspector.runner import SubprocessRunner  # noqa: E402

ROUNDS = tuple(str(n) for n in range(1, review.MAX_ROUNDS + 1))
USAGE = "usage: team_review.py <panel-config.json> <round: %s>" % ", ".join(ROUNDS)


def main(argv, runner=None):
    if len(argv) != 2 or argv[1] not in ROUNDS:
        print(USAGE, file=sys.stderr)
        return 2
    try:
        cfg = review.load_panel_config(argv[0])
    except (OSError, ValueError) as exc:
        print("panel config: cannot use %s (%s)" % (argv[0], type(exc).__name__), file=sys.stderr)
        return 2
    if runner is None:
        runner = SubprocessRunner(kill_grace=10.0)
    try:
        panel = review.run_panel(runner, cfg, int(argv[1]), nonce=secrets.token_hex(8))
    except review.DraftError as exc:
        print("draft: %s" % exc)
        return 2
    except (OSError, ValueError) as exc:
        print("panel: %s" % exc)
        return 2
    print(review.summary_text(panel))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
