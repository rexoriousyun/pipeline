# Development Workflow Simulation

A multi-agent AI development pipeline that simulates a structured engineering team. Four specialized Claude agents — spec writer, developer, test creator, tester — work in strict sequence with enforced context isolation, so each agent operates only on what it should know.

The pipeline replaces the typical "ask AI to do everything" pattern with role separation that mirrors how real software teams work: requirements locked before implementation, tests written independently of the implementation, verification before merge.

---

## How it works

```
Human: "I want X"
       ↓
[SPEC WRITER]    Formalizes intent into a spec → human approves
       ↓
[DEVELOPER]      Implements exactly the spec → commits implementation
       ↓
[TEST CREATOR]   Writes tests from the spec (never sees implementation)
       ↓
[TESTER]         Runs suite → writes report, touches nothing
       ↓
[ORCHESTRATOR]   All pass → merge | failures → back to developer
```

Each agent runs as a separate `claude -p` subprocess. The orchestrator (`run.py`) constructs each agent's prompt with exactly the right context — no more, no less — and manages all branching, state, and escalation.

**Context isolation** — what each agent sees:

| Agent | Receives | Withheld |
|---|---|---|
| Spec writer | Feature description + component docs | Implementation files |
| Developer | Spec + full codebase | `tests/` (by instruction) |
| Test creator | Spec + component docs + conftest | New implementation files (**enforced** — runs in a worktree at the pre-developer commit) |
| Tester | Full codebase | Write access (read-only: `Read` tool only) |

The test creator cannot read the developer's new code — tests must be derived from the spec. This is the key structural guarantee: tests reflect intended behavior, not implementation accidents. It is enforced, not just requested: the test creator runs in a detached git worktree checked out at the feature branch point (before any developer commit), so the new implementation files are physically absent from its working tree, and `Bash` is withheld so it cannot `git show` them either. If git worktrees are unavailable the orchestrator falls back to instruction-based isolation and warns.

---

## Quick start

**Prerequisites:** Python 3.10+, [Claude Code CLI](https://claude.ai/code) (`claude`) in `$PATH`.

```bash
git clone https://github.corp.ebay.com/honyun/Development-Workflow-Simulation
cd Development-Workflow-Simulation

# Start a new feature
python -m workflow.run "describe what you want in plain language"

# Resume a paused pipeline
python -m workflow.run --resume <feature-slug>

# Check for paused pipelines
python -m workflow.run --status
```

---

## Project conventions

Files the pipeline looks for — all optional except `CLAUDE.md`:

| File | Required | Purpose |
|---|---|---|
| `CLAUDE.md` | **Required** | Project rules injected into every agent prompt |
| `{dir}/{DIR.upper()}.md` | Optional | Component docs — auto-discovered from top-level dirs |
| `tests/TESTING.md` | Optional | Test conventions injected into test creator and tester |
| `tests/conftest.py` | Optional | Pytest fixtures passed to test creator |
| `specs/SPEC_TEMPLATE.md` | Optional | Template for the spec writer to fill in |

**Component auto-discovery:** any top-level directory containing `{DIR.upper()}.md` is treated as a component (e.g. `core/CORE.md`, `auth/AUTH.md`). The `specs/` and `workflow/` dirs are excluded.

---

## Configuration

| Env var | Default | Description |
|---|---|---|
| `WORKFLOW_MAX_DEV_CYCLES` | `5` | Max developer retry cycles before hard escalation |
| `WORKFLOW_MAX_TESTGEN_ATTEMPTS` | `3` | Max test-creator retries when it produces no test files before escalation |
| `WORKFLOW_MAX_NOPROGRESS` | `1` | Max consecutive fix cycles where the developer changes nothing before escalating (a no-op can't make failing tests pass) |
| `WORKFLOW_TOKENS` | `on` | Capture per-call token usage and cost via `--output-format stream-json` and print a usage summary. Set `off`/`0`/`false`/`no` for plain-text streaming |
| `WORKFLOW_TEST_PATHS` | `tests` | Test paths passed to the runner — comma or space separated |
| `WORKFLOW_TEST_COMMAND` | _(unset)_ | Override the test runner for non-pytest projects. `{paths}` expands to the test paths. Defaults to `python -m pytest {paths} -v --tb=short` |
| `WORKFLOW_MODEL` | _(unset)_ | Default model for every phase (else the `claude` CLI default) |
| `WORKFLOW_MODEL_{PHASE}` | _(unset)_ | Per-phase model override. `{PHASE}` ∈ `SPEC`, `DEVELOPER`, `TEST_CREATOR`, `TESTER`. Overrides `WORKFLOW_MODEL` |
| `WORKFLOW_CAVEMAN` | `on` | Caveman response style (~75% fewer output tokens). Set `off`/`0`/`false`/`no` to disable for very weak models that follow terse rules poorly |

```bash
WORKFLOW_TEST_PATHS="tests/unit tests/integration" python -m workflow.run "add login"
```

---

## CLI flags

| Flag | Description |
|---|---|
| `--resume <slug>` | Resume a paused or interrupted pipeline |
| `--answer <text>` | Inject a response to the next interactive prompt (useful in CI) |
| `--force` | Skip the dirty working-tree check at pipeline start |
| `--status` | List all paused pipelines with their resume commands |

---

## Pipeline state

State is persisted to `specs/{slug}-pipeline.json` after every step. Any interruption — crash, session limit, manual abort — is resumable with `--resume`. Git branching is also managed automatically: each feature gets a `feature/{slug}` branch, committed to at each phase, and merged back on success. A failed or stuck pipeline never touches the base branch.

A **merge gate** guards the base branch: a feature is never merged unless the test creator actually produced test files for it (verified against the branch's git diff, not the agent's self-report) **and** the suite passes. A weak model that describes tests without writing them is caught — the test creator is retried, and if it still produces nothing the pipeline escalates instead of shipping untested code.

On every fix cycle the failing test output is fed back to the developer, who must either change the implementation or file a blocker (when a test contradicts the spec) — a no-op response is rejected. If the developer changes nothing while tests still fail, the **no-progress guard** escalates early instead of burning all retry cycles. When `WORKFLOW_TOKENS` is on, a per-agent token/cost/time summary is printed on every exit.

---

## Agent design notes

- **Anti-rationalization tables** in each role file preempt the most common agent shortcuts (peeking at tests, inferring from ambiguous specs, skipping edge cases).
- **Caveman mode** is active on all agent outputs — drops filler, keeps substance, ~75% token reduction. Tester uses ultra mode (arrows for causality, maximum compression).
- **Escalation is always up, never sideways** — developer → orchestrator → human. Agents never resolve ambiguity by guessing.
