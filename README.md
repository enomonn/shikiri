# Shikiri（仕切り）

[![test](https://github.com/enomonn/shikiri/actions/workflows/test.yml/badge.svg)](https://github.com/enomonn/shikiri/actions/workflows/test.yml)

**A tamper-evident record of what your AIs claimed — and a scorecard of whether they were right.**

Existing agent frameworks help AIs cooperate. Shikiri helps them *not*
trust each other.

It does not prove an AI really did the work. It records who claimed
what, when, and that the record was not edited afterwards — and it
keeps score. A reviewing AI registers "this PR is bug-free (80%)"
*before* merge; a week later another role records whether a bug
actually appeared. Keep doing that and you get a number no other tool
gives you: how often each AI's claims turn out to be right.

When the builder and the judge can collude — or are literally the same
model — the result means nothing. Research, evaluation, code review,
model validation: anywhere "who made it" and "who checks it" must be
separated, you need machinery for distrust, not just orchestration.

![Shikiri demo](assets/shikiri-demo.gif)

> **Status: experimental (0.2).** Tests (including crash-injection
> tests) pass on Linux, Windows and macOS in CI. Behaviour on real
> power loss is not verified. The GitHub automation is new: please
> report anything odd in an issue.

## Score your AI code reviewers automatically (GitHub)

Install once; a scorecard of your AI reviewers builds itself. No
manual bookkeeping.

**1. Ask each AI reviewer to end its review with one line.** Put this
in its instructions (most AI reviewers, such as CodeRabbit, Copilot,
Codex and Claude, accept repository-level review instructions):

```text
At the end of every review, on its own line, write
shikiri: bug_free=<probability from 0 to 1 that this PR introduces no bug>
```

**2. Add the config and two workflows** (copy from
[`examples/github/`](examples/github/)):

```text
.github/shikiri.json                    # reviewers' GitHub logins, e.g. coderabbitai[bot]
.github/workflows/shikiri-register.yml  # on push to main (= after a merge): record the claims
.github/workflows/shikiri-judge.yml     # daily: judge outcomes, update scorecard
```

Use each bot's exact login as shown on its reviews.

**3. Read the scorecard** in each daily run's summary, or in
`SCORECARD.md` on the `shikiri-ledger` branch:

| Reviewer | Claims | Missing | Judged | Brier | Skill vs base rate |
|---|---|---|---|---|---|
| `coderabbitai[bot]` | 41 | 3 | 35 | 0.142 | +0.210 |
| `copilot-…[bot]` | 38 | 6 | 33 | 0.181 | −0.040 |

*(illustrative numbers)*

**Works with habits you already have.** Shikiri learns what happened
from two things teams do anyway: reverting a bad merge, and filing a
bug. For bug reports to count, give them the `bug` label (or your own
label, set in the config) and mention the PR, e.g. "Regression from
#123". If your team already does that, there is nothing to change.

What happens:

- **After a merge** (on the push to your default branch), for each
  recently merged PR, every review and PR comment written *before the merge*
  is read; each reviewer's last `shikiri:` line becomes a claim in the
  ledger. Refused: claims made after the merge, comments edited after
  the merge, claims by the judge, and claims about code that later
  changed (a review of an older commit, or a comment made before the
  last push). The judging terms (window, label, prediction name, judge)
  and the list of expected reviewers are fixed per PR by the first run
  that records it; re-runs and resumed runs reuse them. Changing the
  config later only affects PRs merged later, and the scorecard keeps claims judged
  under different terms in separate tables instead of mixing them.
- **After the window** (default 7 days), a program — the judge, never a
  reviewer — records the outcome: *not bug-free* if the merge was
  reverted on its branch, or an issue labelled `bug` referencing the PR
  was opened in the window.
- **The scorecard** shows the Brier score, and **skill against simply
  predicting the base rate**: if 95% of your PRs are fine anyway,
  saying "95% bug-free" every time scores 0. It also shows calibration
  ("said 90% → right 70% of the time") and warns while there are fewer
  than 20 outcomes.

Built so a reviewer cannot flatter its own score:

- **No cherry-picking.** Every merged PR is a question. A listed
  reviewer that makes no claim on the final code gets a `Missing` mark
  instead of quietly skipping hard PRs, and that mark cannot be
  replaced by a claim later.
- **No easier questions.** Only the one prediction name in the config
  (`bug_free`) is read.
- **No self-grading.** The judge is a separate actor; the ledger
  refuses an outcome recorded by the claim's author.
- **History you can check.** The ledger lives on its own branch; every
  commit anchors its hash chain.

Honest limits: "no revert and no bug issue" is a signal, not proof that
a PR was bug-free. GitHub's API does not expose edit times of review
bodies, so a review edited after merge is not detected (GitHub's UI
marks it as edited). A comment names no commit, so "made after the
last push" uses the last commit's committer date, which a pusher can
set. Needs `contents: write` to push the ledger branch. It does not use
`pull_request_target` (GitHub blocks it on public repositories by
default) and never checks out or runs PR code.

## Roles at a glance

Role names are just labels you choose; these are the ones used in the
examples. What matters is that each role is played by a different
person, model, or process.

| Role | Does | Must not |
|---|---|---|
| **builder** | Makes the thing being judged (code, a model, a candidate). | Record outcomes, read the judgment criteria, or touch the vault. |
| **reviewer** / **strategy** | Registers claims with probabilities *before* the result is known ("PR #123 is bug-free: 80%"). | Record the outcome of its own claims. |
| **judge** | Records what actually happened, once per claim. | Change or delete earlier records. |
| **evaluator** | Fixes the candidate, draws the secret randomness, runs the formal evaluation. Owns the vault directory. | Share the vault directory with builders. |

The scorecard then shows, per role, how often its claims held up.

## The four mechanisms

1. **Information barriers** — Each role holds capability grants for
   compartments of information. A builder role cannot read judgment
   criteria; a judge cannot read design intent. This is enforced by
   the store, not by asking nicely in a prompt.
2. **Pre-registration ledger** — Hypotheses, strategies, and
   probabilistic predictions are fixed in an append-only, hash-chained
   ledger *before* outcomes are known. Predictions are scored with the
   Brier score, so every agent accumulates a track record of how
   accurate its claims actually were.
3. **Secret evaluation vault** — The candidate is fixed by hash first;
   only then is secret randomness drawn, exactly once. Redrawing is
   refused by the mechanism. After evaluation the seed is revealed so
   anyone can verify it matches the pre-run commitment.
4. **A recorder that is not an AI** — The ledger is a local program.
   Records are hash-chained so later edits are detectable, and no
   agent can quietly rewrite its own history.

## Quick start

```python
from shikiri import BarrierViolation, Ledger, Role, Store, Vault

store = Store()
builder = store.add_role(Role("builder", frozenset({"design"})))
judge   = store.add_role(Role("judge",   frozenset({"criteria"})))

store.put("criteria", "pass_threshold", 0.8)
store.get(builder, "criteria", "pass_threshold")
# -> BarrierViolation: role 'builder' may not read compartment 'criteria'

ledger = Ledger("ledger.jsonl")
reg = ledger.register("strategy", "candidate v1 passes", {"pass": 0.7})

vault = Vault(ledger)
vault.fix_candidate("candidate-v1")
commitment = vault.draw_seed()   # once. redraws are refused.

ledger.record_outcome("judge", reg["seq"], {"pass": True})
print(ledger.scorecard())        # {'strategy': {'n': 1, 'brier': 0.09}}
print(ledger.verify_chain())     # True
```

## MCP server (let the AI register its own claims)

```bash
# Claude Code: the reviewer AI registers claims as "reviewer", nothing else
claude mcp add shikiri-reviewer -- \
    python -m shikiri_mcp --ledger shikiri-ledger.jsonl --actor reviewer

# Codex: same server, same fixed role
codex mcp add shikiri-reviewer -- \
    python -m shikiri_mcp --ledger shikiri-ledger.jsonl --actor reviewer
```

Or write the Codex entry by hand in `~/.codex/config.toml`
(or a trusted project's `.codex/config.toml`):

```toml
[mcp_servers.shikiri-reviewer]
command = "python"
args = ["-m", "shikiri_mcp", "--ledger", "shikiri-ledger.jsonl", "--actor", "reviewer"]
```

- The actor is fixed when the server starts. Tools take no actor
  argument; any unexpected argument is refused.
- Only `register` and `scorecard` are exposed. There is deliberately no
  `outcome` tool: an AI must never grade its own claims. Record outcomes
  as another role, with `shikiri outcome ... --authorized judge`.
- Honest limit: the AI can still start a second server with another
  `--actor` if it can run shell commands. The fixed actor stops the AI
  from switching roles through the tool, not from editing your config.

## Trust boundaries (read this)

- A crash in the middle of a write can leave an incomplete last line.
  Shikiri refuses to load such a ledger rather than guess. `shikiri
  repair` sets only that torn last line aside (saved next to the
  ledger) and records a `repair` entry with its size and hash, so the
  removal is part of the history. Any other damage is treated as
  tampering and is not repairable. `repair` itself is crash-safe: if it
  is interrupted at any point, run it again and it finishes the job.
  While a repair is unfinished, appends are refused, `verify` reports
  the ledger as **not final** (non-zero exit), and `anchor` is refused.
- A ledger with more than one hard link is refused. Locks are per
  directory, so writers going through links in different directories
  could not exclude each other. Copy a ledger; do not hard-link it.
  (Symbolic links are fine: they are resolved to one path.)
- `draw` puts the seed on disk, complete and bound to the fixed
  candidate, *before* the ledger records its commitment. If it crashes
  after that, the next `draw` commits that same seed instead of drawing
  a new one, so crashing on purpose never buys a redraw. If it crashed
  while the seed was still being written, that file never held a usable
  seed: it is moved aside (not deleted), a fresh seed is drawn, and the
  ledger entry lists it (set-aside files are kept, so the record
  survives even a crash right after moving one aside). A complete
  pending seed for another candidate (or with no candidate, e.g.
  planted in advance) is refused.
- A whole `draw` — read the latest ledger, settle the seed on disk,
  record its commitment — runs under one exclusive lock on the vault
  directory. Parallel draws wait their turn; the first commits and the
  rest are refused, so the ledger's commitment and the vault's seed
  always match.
- The vault location is pinned in the ledger at `fix` (as a hash of
  the path, not the path itself). `draw` and `reveal` refuse any other
  `--vault-dir`, so pointing a retry at an empty directory cannot buy a
  fresh seed either. Ledgers fixed by older versions are pinned on
  their first `draw`.
- Keep the vault directory writable and readable **only by the
  evaluator role**. If a builder can write there, it can plant a seed;
  if it can read there, it can see the seed. No policy in Shikiri can
  protect a seed in a directory the builders can reach.
- An in-process `Store` cannot stop code in the same Python process
  from touching private attributes. `FileStore` + `run_role()` copy
  only the granted compartments into a fresh temporary directory and
  pass a minimal environment, so a role is never told where other
  compartments live. But it still runs as the same OS user: a
  determined script can search the filesystem. A real wall needs a
  separate OS user, a container, or a separate machine. Treat the
  subprocess as a convenience boundary, not a security boundary
  against hostile code.
- The hash chain detects partial edits, not a wholesale rewrite.
  Anchor `ledger.anchor()` externally — push it to a git remote,
  timestamp it (e.g. OpenTimestamps), or copy it to another machine.
  Only an external anchor proves a registration predates its outcome.
- **A scorecard is only as fair as who picks the questions.** With the
  GitHub automation, every merged PR is a question and missing claims
  are shown. With the bare CLI or MCP server, an AI that chooses what
  to register can stick to easy claims; the base-rate skill score
  blunts that, but treat such a scorecard with care.
- The vault's one-draw rule is reconstructed from the ledger, so
  recreating the `Vault` or restarting does not reset it. The seed
  itself is never written to the ledger.

## Command line

Install with `pip install .`, then:

```bash
# Before the experiment: fix the hypothesis and predictions
shikiri register --actor strategy \
    --hypothesis "candidate v3 passes the stage test" \
    --predict pass=0.7 --predict shortcut_found=0.3

# After: only the judge may record the outcome, and only once
shikiri outcome --actor judge --seq 0 \
    --result pass=true --result shortcut_found=false \
    --authorized judge

shikiri scorecard   # how accurate is each actor, really?
shikiri verify      # check the hash chain
shikiri anchor      # head hash to push to git / timestamp externally

# Formal evaluation: fix the candidate, then draw secret randomness once
shikiri fix --candidate ./candidate-v3/     # hashes the files, pins the vault location
shikiri draw --candidate ./candidate-v3/    # re-verifies contents, prints a commitment
shikiri reveal --candidate ./candidate-v3/  # after evaluation, reveal the seed
```

The ledger defaults to `shikiri-ledger.jsonl` in the current
directory (`--ledger` to change). The vault seed lives in
`~/.shikiri-vault/<ledger id>/`, outside the working directory, created
owner-only (`--vault-dir` to change). On Windows file modes are mostly
ignored, so for real secrecy keep the vault on a separate account or
machine, away from the builders. `--result` accepts only `true` or
`false`; anything else is refused rather than recorded.

Run the demo: `python3 examples/demo.py`
Run the tests: `python3 tests/test_shikiri.py && python3 tests/test_mcp.py && python3 tests/test_regressions.py && python3 tests/test_github.py`

Standard library only. Python 3.10+.

## Roadmap

Done in 0.2: automatic outcomes on GitHub, missing claims shown, one
fixed prediction name, base-rate skill score, calibration.

Next:

1. Detect review bodies edited after merge (GitHub GraphQL `lastEditedAt`).
2. More outcome signals: CI broken on the base branch right after merge.
3. `shikiri pending`: claims still waiting for an outcome, with due dates.
4. Japanese README.

Which AI reviewer would you want to score? Which signal matters most to
you? Please say so in an issue — that decides what gets built first.

## Why

This grew out of a research project whose constitution separates
building, judging, defect-hunting, strategy, progress management, and
recording into independent roles — because a result judged by its own
designer would prove nothing. The same separation problem appears
wherever AIs evaluate each other's work. Shikiri is that constitution's
enforcement layer, generalized.

## License

MIT

## Acknowledgements

Thanks to Claude (Anthropic) for adversarial review of the early
versions: the information-barrier holes, the wholesale-rewrite
problem, the redraw loophole, the Windows/UTF-8 fixes, and the
honest tagline all came from that defect-hunting pass. Fittingly,
this tool exists to make exactly that kind of review count.
