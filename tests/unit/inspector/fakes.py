"""Test doubles for the inspector package."""
from inspector.runner import Result, Runner


class FakeRunner(Runner):
    """Returns canned results keyed by argv prefix; records every call.

    The longest matching prefix wins. An unmatched argv returns rc 127 so a
    test never silently reaches a real binary.
    """

    def __init__(self, responses=None):
        self.responses = dict(responses or {})
        self.calls = []

    def run(self, argv, *, input=None, timeout=None, env=None, cwd=None,
            stdout_path=None):
        self.calls.append({
            "argv": list(argv), "input": input, "timeout": timeout,
            "env": env, "cwd": cwd, "stdout_path": stdout_path,
        })
        best = None
        for prefix in self.responses:
            if tuple(argv[:len(prefix)]) == tuple(prefix):
                if best is None or len(prefix) > len(best):
                    best = prefix
        if best is None:
            return Result(127, "", "no fake response for %r" % (list(argv),))
        return self.responses[best]
