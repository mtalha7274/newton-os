# Working rules

## 1. No comments unless absolutely necessary

Write code that explains itself through naming and structure. A comment is
justified only when the code cannot carry the information: a non-obvious
constraint, a workaround for external behaviour, or a decision whose reasoning
would otherwise be lost.

Never write a comment that restates the line below it.

## 2. Every response lists the files it touched

End every response with the files created, modified, or deleted. No exceptions,
including for one-line changes.

One path per line, nothing else. Write each one as a markdown link so it opens
on click — `[path](path)`, relative to the repo root, never in a code fence and
never in backticks. Deleted files are marked `❌`.

[daemon/thing.py](daemon/thing.py)
[daemon/main.py](daemon/main.py)
[daemon/old.py](daemon/old.py) ❌

## 3. Everything must be test verified

No change is done until a test proves it. This applies to bug fixes (a test
that fails before the fix and passes after), new behaviour, and edge cases.

- Run the full suite before reporting anything as complete.
- Report the actual result. "202 passed" or the failure output — never an
  assumption that it probably passes.
- If something genuinely cannot be tested, say so explicitly and why.

```sh
.venv/bin/pytest -q
```
