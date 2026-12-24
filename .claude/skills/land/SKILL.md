---
name: land
description: >
  Take a change in this repository all the way to a pull request that is ready
  to merge: branch, implement, commit, review each change once at an effort set
  by its size and risk, open the PR as a draft, watch CI and GHAS until green,
  then mark it ready for review. Stops before merging — the merge is always the
  user's. Use when asked to implement a non-trivial change, or when asked to
  take a change through the full branch-review-PR workflow ("land", "ship",
  "take this to a PR").
---

# Land a change

The standard workflow for non-trivial work in this repository. Every stage is
mandatory unless the user says otherwise, and the last one is a hard stop.

```
branch → (implement → commit → review that change)* → final pass (if needed)
       → draft PR → CI/GHAS green → ready for review → STOP
```

**Never merge.** The user merges. Do not run `gh pr merge`, do not enable
auto-merge, and do not ask to. Hand over a green PR and stop.

Skip this skill for genuinely trivial work — a typo, a one-line fix the user
dictated, a dependency bump. Say you're skipping it and why.

## 1. Branch, in a worktree

Never work on `main`, and never in the primary checkout — it is shared, and a
`git pull` there moves HEAD out from under uncommitted work. Call
`EnterWorktree` with a `name`, which lands it in `.claude/worktrees/<name>` on
a branch of that name; skip this if the session is in a worktree already.

A session landing several branches at once does not enter one, because that
stops its subagents from running git in any other worktree. It creates each with
`git worktree add -b <type>/<short-slug> .claude/worktrees/<name> origin/main`
and runs the steps below by absolute path. To start a subagent on another
worktree from inside one, call `ExitWorktree` with `keep` first.

Then, from the worktree, confirm the branch and give it an environment of its
own:

```bash
git fetch -q origin
git rev-parse --abbrev-ref HEAD   # not <type>/<short-slug>? then:
git checkout -q -b <type>/<short-slug> origin/main
env -u VIRTUAL_ENV UV_PROJECT_ENVIRONMENT="$PWD/.venv" uv sync --all-extras
```

`<type>` is `feat`, `fix`, `refactor`, `docs`, `test`, or `chore`. If the user
is already on a feature branch with related work, stay on it.

**Pass that environment to everything after this.** `make` takes it as an
argument; git reads a trailing `VAR=value` as a pathspec and needs it as a
prefix instead:

```bash
make check UV_PROJECT_ENVIRONMENT=<worktree>/.venv
UV_PROJECT_ENVIRONMENT=<worktree>/.venv git commit -F <message-file>
```

`git commit` needs it because its hooks run `pyright` and the suite through
`uv`. A shell exporting the primary checkout's `.venv` otherwise has every `uv`
command here reinstall this source into that environment, and the gate you just
ran graded a tree nothing uses. `make venv-check` is the guard that catches it.

## 2. Implement

Follow [CLAUDE.md](../../../CLAUDE.md). The rules that bite hardest here, because
they are enforced by tests that fail late:

- **Read the architecture section for a module before changing it**, and update
  it in the same change set. [docs/architecture.md](../../../docs/architecture.md)
  routes a module to its notes. This is a stated project rule, so a change that
  skips it is a review finding, not a nitpick.
- **American English everywhere** — prose, identifiers, log messages, commit
  messages. Three deliberate exceptions are listed in CLAUDE.md.
- **A test run prints only pass/fail/skip.** Wrap every by-product where it
  fires: `assertRaises`, `assertLogs`, `redirect_stdout`, or `quiet_logging()`.
  `quiet_logging` and `assertLogs` must never nest.
- **Prove a test can fail before claiming it pins anything.** Mutate the line it
  covers, watch a *named* assertion go red, revert, re-run green. "Tests cover
  this" is an argument; a named victim is evidence. Run `make mutation-ready`
  first — CPython validates bytecode against the source mtime in whole seconds,
  so a same-length edit applied and reverted inside one second silently runs
  stale bytecode and reports a false result. `PYTHONDONTWRITEBYTECODE=1` does
  not fix that, and neither does `touch`. Arming does not stay done, and every
  way it lapses is silent: a fresh worktree has no bytecode at all, `make clean`
  deletes it, and a `uv sync` that moves the Python minor invalidates it.
  `make mutation-check` verifies the state — run it before believing a proof
  whose arming happened earlier in the session or in another directory.
- **Findings are fixed or dropped by [CLAUDE.md](../../../CLAUDE.md) →
  "Findings"**, and so is every subagent this run starts: its prompt says
  "follow CLAUDE.md → Findings" rather than restating the rules. The ones that
  bite hardest:
  - **Grep for every other site before committing.** The finding reviews raise
    most often is a fix that covered the cited site and missed its sibling.
    Fix the other sites in the same commit.
  - **Fix the defect, don't file it.** One met along the way is fixed on this
    branch as its own commit with its own failing-first test, related to the
    change or not. No issue is filed unless Kelly said to.
  - **No guard without the input that reaches it** — an observed failure, an
    external contract or a trust boundary, and a test that fails without the
    guard. A guard for a failure never seen is neither committed nor filed.
- **Check a claim before writing it.** A docstring, comment or doc sentence
  that names code is checked against the code first. A sentence whose job is
  reassurance or exhaustiveness ("no other caller", "the only site") is not
  written at all unless a search you ran backs it.
- **The suite cannot touch files outside the checkout**, and an audit hook
  enforces it. When a test trips the sandbox, point the code under test at a
  temp fixture — never widen the sandbox.
- **Config metadata is the single source of truth.** A new config field means
  filling in its `help`/`choices`/`applies_to`, then `make schema`.
- **A changelog fragment** (`changelog.d/<slug>.<category>.md`, format in
  `changelog.d/README.md`) for anything a user would notice. Never edit
  `CHANGELOG.md` for it.

## 3. Commit, then review the change

Commit related changes together, with a message that explains *why*. Separate
commits for separable concerns. Write the message carefully once: it is not
review surface, and it is not reworded after review unless it misstates what
the code does — and never after the push.

Run the gate before committing:

```bash
# each also takes UV_PROJECT_ENVIRONMENT=<worktree>/.venv, per step 1
make check        # lint + typecheck + test
make schema       # only if you touched config metadata; CI fails on drift
make site-check   # only if you touched docs/
```

**Review each change once, at the effort its size and risk call for.** A
*change* is one logical concern: usually one commit, sometimes a short run of
commits that only make sense together, reviewed as one `BASE..TIP` range.

| Change | Review |
|---|---|
| Prose-only: `git diff <base> <tip> -- ':!*.md'` is empty | none |
| Trivial: ≤10 changed code lines, mechanical (rename, typo, a line the user dictated, a dependency bump), no pinned path | none — the gate covers it, and the final pass sees it if one runs |
| ≤50 changed code lines, a merge or conflict resolution, or a reviewer's fix commit, no pinned path | `low` |
| Anything else | `medium` |
| Touches a pinned path ([CLAUDE.md](../../../CLAUDE.md) → High-risk paths), a reviewer's fix commit included; the Dependabot exception is stated there | `high` |
| Eligible for a panel by the thresholds in `/panel-review`'s "When a panel is an option" (50+ changed code lines plus a trust boundary, contract, concurrency or pinned-path behavior change; or an unsplittable 400+) | optionally `/panel-review <sha>` *instead of* the reviewer at `high`, never in addition |

**A change that turns a feature on by default is reviewed one level above what
the table gives it**: none becomes `low`, `low` becomes `medium`, and `medium`
becomes `high`. Its target is the whole path the feature takes once it is on,
not only the diff of the flip, so name that path in the prompt. A flip is small,
but it sends every run through code that until then ran only when someone asked
for it.

Run it with the project's `reviewer` agent, which works directly in the
worktree you give it:

    Agent(subagent_type="reviewer", description="<short-sha>",
          prompt="Worktree: <absolute worktree path>\nTarget: <sha or BASE..TIP>\nEffort: <level>")

Do not wrap `/code-review` in a general-purpose agent: the wrapper repeats the
setup and the gate, and costs most of what the review it runs does. The
`/code-review` fork also resolves the session's primary checkout rather than
your worktree, so from a worktree it can review a different branch and report
it as yours. The agent's definition carries the scope rules and the report
format, and it reads the gates and the pinned paths from CLAUDE.md. So its
prompt needs only those three lines, plus any machine-local rule from
`CLAUDE.local.md`. Add context only when the change needs it.

When the user has authorized hardware for this work, add a fourth line, for
example `Hardware: authorized; target <url>; capture: yes`. The reviewer then
settles hardware claims itself, under
[.claude/skills/hw-visual-verify/hardware-runs.md](../hw-visual-verify/hardware-runs.md), rather than handing them back. Pass the target in the prompt and
never commit it.

**A small branch gets one review.** When the whole branch is one change under
about 300 changed code lines, review it once as `origin/main..HEAD` when it is
done. That review is the final pass too, and step 4 is skipped.

**The reviewer's fix commit gets one review, and that ends the chain:** `low`,
or `high` when it touches a pinned path.
That second reviewer fixes what it finds, and its fixes are not reviewed again;
commits waiting for a review at the same time share one, as a single range. Reviews deeper
than two links in a chain found less than one finding per pass.

**Do not commit or edit in the worktree while a reviewer runs**, and run one
reviewer per worktree at a time. It verifies findings by mutating the tree and
running the suite, so a concurrent commit fails its pre-commit hook on a
mutation you never made.

When it reports, confirm its fix commit is on your branch
(`git -C <worktree> branch --contains <fix-sha>`), run `make check`, and route
what it handed back:

- **Needs a decision** — make the call and fix it here when it is yours to
  make. One that is Kelly's is asked now, with a recommendation, not saved for
  the step 7 report.
- **Open questions** — run the check the reviewer names, then fix or decline.
- **A commit-message finding** — the reviewer is told not to raise one; if one
  arrives anyway, drop it.

Put everything this produces into the one review the reviewer's fix commit is
due, as a single range. Don't start a second review or a second PR for it.

## 4. Final pass

Run it only when the branch had **two or more** reviewed changes. It looks for
what a single-change review cannot see — how the changes interact, a guarantee
one made and a later one dropped — not for a second reading of each diff.

    Agent(subagent_type="reviewer", description="<branch-slug> final",
          prompt="Worktree: <absolute worktree path>\nTarget: origin/main..HEAD\nEffort: low\nEvery change on this branch has had its own review. Look for interactions between them, not for defects inside one diff.")

`low` is the level. Raise it to `high` only when a pinned path changed after
its own review, and say why.

This reviewer has the whole-branch view, so editorial calls across the branch
are its to make. Its fix commit gets one review, by step 3's rule, and
nothing after that. A defect still open when it is done is fixed
before the PR opens, or asked about if it needs Kelly's decision.

## 5. Open the PR

Have the pre-PR gate green first. Step 3's `make check` is the per-commit one;
`preflight` is what CONTRIBUTING.md asks for before a PR, and it is what covers
the `pre-commit`, `docs` and `web` jobs that `check` never reaches. It needs
Node; without it, CONTRIBUTING.md says to run `check` and leave the rest to
CI.

```bash
make preflight UV_PROJECT_ENVIRONMENT=<worktree>/.venv \
  && gh pr create --draft --title "<type>: <what changed>" --body-file <body.md>
```

Write `<body.md>` from `.github/PULL_REQUEST_TEMPLATE.md`, filling its three
sections and adding none. The `check-pr-body.py` hook denies a `gh pr create`
or `gh pr edit` whose body breaks the template, or whose body it cannot read,
and the `pr-body` workflow refuses the same bodies on GitHub.

The body should say what the change does, why, and anything a reviewer should
look at closely — and nothing else. Not the findings the review declined, not
which review passes ran, not what this branch left for later: the declines
go to the user in the step 7 report, and nothing is left for later.

## 6. Watch until green

Watch the PR's event stream and fix what breaks. Arm it under the `Monitor`
tool once the PR exists, at its 30-minute maximum, and re-arm it when it
expires:

```bash
gh event listen --resource <PR url> --follow \
  --event com.github.pull_request.check_suite.status.changed.v1,com.github.pull_request.merge_conflict.v1,com.github.pull_request.review.submitted.v1,com.github.pull_request.state.changed.v1 \
  --jq '"\(.type) \(.data.conclusion // "") \(.data.api_url)"' 2>&1
```

`2>&1` is what makes the stream complete. The stream replays nothing — events
before it attaches, and while it reconnects, are lost — and gh prints
`Listening for events.` to stderr each time it attaches. Merged into stdout,
that line becomes an event too. **On every event, read the current state
rather than trusting the event:** `gh pr checks` (without `--watch`) after a
`Listening` line or a check-suite event, the review or PR at `api_url` after the
others. A check suite sends one event when it completes and none says "all
checks are done", so `gh pr checks` decides that; events can also arrive twice
or out of order, which reading the state makes harmless. The session is free
for other work while it waits.

Event streams are a GitHub preview. If `gh event listen` is missing or refused
(a `403` "not enabled" or an unknown command), fall back to the polling
watch, which blocks the session until the checks finish:

```bash
gh pr checks --watch
```

CI runs the tests on Linux under Python 3.12–3.15, on Windows under 3.12 and
3.15 and on macOS under 3.14,
`.pre-commit-config.yaml`'s hooks in the `pre-commit` job — bar `pyright`,
`unittest` and `commit-message-shape`, which other gates own — the type checks
once per target platform in the `types` job, the book and site renders and the
docs search test in `docs`, and the bundle rebuild in `web`. GHAS code
scanning runs too, and its findings are frequently regex-flavored false
positives on this codebase — read each one before changing code to satisfy
it, and say so if you think it is wrong rather than contorting the code
around it. That leeway ends
at the pinned paths listed in CLAUDE.md: a GHAS finding on any of them, or on anything
touching `dma_password` or the `[web]`/`[control]` tokens, must be fixed or
explicitly escalated to Kelly — never self-dismissed as a false positive.

A CI failure that is a real defect gets its fix reviewed by step 3's table,
rather than quietly patched.

The macOS test job does not block the merge. When it is cancelled without ever
getting a runner, name that in the step 7 report and carry on; when it runs and
fails, treat it like any other failure.

Once every other check is green, the macOS job has finished or been cancelled,
and nothing is left to commit — no unrouted finding,
no verification still to run — mark the PR ready:

```bash
gh pr ready
```

Ready for review tells Kelly the next step is the merge. If more work turns up
after that, `gh pr ready --undo` puts it back to a draft until it is done.

## 7. Stop, and stay reachable

Report to the user:

- The PR URL, its check status, and that it is marked ready for review.
- Each review that ran: its target, its effort, and what it fixed and declined
  — with reasons for the declines.
- Anything waiting on Kelly's decision, each already asked as a question.

Then stop working, and leave step 6's monitor armed, re-arming it when it
expires, for as long as the session is open. The merge is the user's, and they
squash-merge from the GitHub UI. What wakes the session then:

- **A review** — read it at the event's `api_url`, with its comments. Anything
  it asks for is handled as a finding under CLAUDE.md → "Findings": run
  `gh pr ready --undo`, fix and review it by step 3's table, push, and go
  back to step 6. Comments on the PR's Conversation tab send no event; only a
  review, or a comment made in a review, reaches the session.
- **A merge conflict** — `gh pr ready --undo`, merge `origin/main` into the
  branch (a merge is a `low` review by step 3's table), push, and go back to
  step 6.
- **A state change** — read the PR. Merged or closed ends the watch: stop the
  monitor, then delete the subscription and tell the user in one line.
  Converted to a draft by someone else means more work is wanted; ask the user
  what.

Delete the subscription after the stream is closed, since deleting it does not
close a stream already open, and because `gh event listen` never deletes one
itself. An account holds at most 100 at a time; one left behind by a session
that ended expires 24 hours after it was made:

```bash
gh event subscription list --json id,resourceUrl \
  --jq '.[] | select(.resourceUrl == "<PR url>") | .id' \
  | xargs -n1 gh event subscription delete
```
