# Development Workflow

Every feature goes through four independent roles before it ships.
The orchestrator manages the pipeline and is the only agent with full visibility.
All other roles have a deliberately narrow view.

---

## How to run

```bash
# Start a new feature (human provides plain-language intent)
python -m workflow.run "what you want"

# Resume a pipeline that was interrupted or escalated
python -m workflow.run --resume <feature-slug>
```

Pipeline state is saved to `specs/{slug}-pipeline.json` after every step.
The slug is derived from the feature description (lowercased, hyphenated, max 48 chars).

### Git branching

The orchestrator manages a dedicated feature branch for each pipeline run:

- At start: `git checkout -b feature/{slug}` from the current branch (base is stored in pipeline state)
- Developer phase: implementation committed to feature branch after success
- Test creator phase: tests committed to feature branch after creation
- Tests pass: `git merge --no-ff feature/{slug}` into base, feature branch deleted
- Abort / max cycles: feature branch left intact for inspection; resume with `--resume {slug}`
- Merge conflict: orchestrator aborts merge, stays on feature branch, prints manual resolution instructions

This means a failed or stuck pipeline never pollutes the base branch.

### Implementation files

| File | What it does |
|---|---|
| `workflow/run.py` | Orchestrator entry point — all four phases, escalation logic |
| `workflow/pipeline.py` | State management — step, dev cycles, history, persisted to JSON |

---

## Escalation and retry rules

- **Developer blocked:** developer writes `specs/{slug}-blocker.md` and stops.
  Orchestrator surfaces the blocker to human. Human resolves, then pipeline retries.
- **Tests failing:** orchestrator sends tester report back to developer. Developer
  fixes implementation only — test creator's tests are never changed.
- **Max cycles:** after 3 developer cycles with no passing tests, pipeline hard-escalates
  to human. Use `--resume` after manual resolution.
- **Spec changes mid-pipeline:** update `specs/{slug}.md`, re-approve with human,
  pipeline restarts from the develop step.

---

## Context isolation — how it is enforced

| Role | What the orchestrator passes | What is withheld |
|---|---|---|
| Spec writer | Feature description + architecture `.md` files | Implementation files |
| Developer | Spec + full codebase | `tests/` (instruction-based) |
| Test creator | Spec + architecture `.md` files + conftest + list of files changed by developer | New implementation files (instruction + explicit exclusion list from `git diff`) |
| Tester | Full codebase | Nothing (read-only by instruction) |

**Note:** isolation for developer and test creator is instruction-based, not a hard file lock.
The exclusion list given to the test creator is generated from `git diff` immediately before
the test creator is invoked, listing the exact files the developer touched.

---

## The four roles

| Role | Input | Output | Cannot see |
|---|---|---|---|
| Orchestrator | Human intent + full pipeline state | Coordination, spec, escalations | — |
| Developer | Spec + codebase (no tests/) | Implementation only | `tests/`, implementation of other agents |
| Test Creator | Spec + architecture docs (no impl) | Tests only | New implementation files |
| Tester | Full codebase + tests | Written report only | — (read-only) |

---

## The pipeline

```
Human: "I want X"
       ↓
[ORCHESTRATOR] writes spec → presents to human for approval
       ↓ (human approves — spec is now locked)
[ORCHESTRATOR] invokes DEVELOPER with: spec + codebase (tests/ excluded)
       ↓
[DEVELOPER] implements → commits implementation only
       ↓  (or escalates to orchestrator if blocked)
[ORCHESTRATOR] invokes TEST CREATOR with: spec + architecture .md files only
       ↓
[TEST CREATOR] writes tests → commits test files only
       ↓
[ORCHESTRATOR] invokes TESTER
       ↓
[TESTER] runs suite → writes report, touches nothing
       ↓
[ORCHESTRATOR] reads report:
   all pass  → presents to human → merge
   failures  → sends report back to DEVELOPER (not test creator)
   blocked   → escalates to human
```

---

## Step 0 — Human provides intent

Human says what they want in plain language. No spec, no format required.
Example: *"I want SUA to remember that I prefer short answers and apply it in future sessions."*

If the request is about something broken or not working, the orchestrator diagnoses
the root cause first — confirms services are running, env vars are set, failure is
reproducible — before writing any spec.

---

## Step 1 — Orchestrator writes the spec

Orchestrator formalises the intent into `specs/[feature-name].md` using the template.
The spec includes: behavior, inputs/outputs, edge cases, success criteria, a
**"How to verify"** section, and affected components.

The **"How to verify"** section describes the exact steps the human runs in their real
system to confirm the feature works — specific commands, expected output, and at least
one check that would catch the failure the feature is meant to prevent.

Orchestrator presents the spec to human. **Human must approve both the success criteria
and the "How to verify" steps.** If the verification steps don't match how the human
would actually check the feature, they are revised before the spec is locked.

**Spec is locked on approval. It does not change after this point.**
If requirements change mid-pipeline, the spec is updated and the pipeline restarts from step 2.

See `workflow/ORCHESTRATOR.md` for full instructions.

---

## Step 2 — Developer

Orchestrator invokes the developer with:
- The approved spec
- The full codebase **excluding `tests/`**

Developer implements exactly what the spec describes. If blocked at any point —
architectural conflict, missing dependency, spec ambiguity, impossible constraint —
developer escalates to orchestrator immediately. Does not guess. Does not work around.

Escalation goes: developer → orchestrator → human if needed.

Output: implementation commit, updated component `.md` files.

See `workflow/DEVELOPER.md` for full instructions.

---

## Step 3 — Test creator

Orchestrator invokes the test creator with:
- The approved spec
- The component `.md` files (`core/CORE.md`, `gateway/GATEWAY.md`, etc.) — these describe
  existing interfaces and contracts, which is enough to write concrete tests
- `tests/TESTING.md` and `tests/conftest.py` — how to write tests for this codebase
- Existing tests — as style reference only

**The test creator does not see the new implementation files.**
The orchestrator explicitly excludes the developer's commits from the test creator's context.

The test creator writes tests from the spec's success criteria and edge cases.
Tests must be written to fail on an empty or naive implementation.

Output: test commit, test files only.

See `workflow/TEST_CREATOR.md` for full instructions.

---

## Step 4 — Tester

Orchestrator invokes the tester with the full codebase.

Tester runs the full suite, captures output verbatim, cross-references failures against the spec,
checks that every success criterion has test coverage, and writes a report.

The tester's report ends with the **"How to verify"** section copied verbatim from the spec,
so the human has the exact verification steps in front of them when deciding whether to merge.

Tester touches nothing.

See `workflow/TESTER.md` for full instructions.

---

## Step 5 — Orchestrator reviews tester report

- **All pass, full spec coverage** → present report to human → merge
- **Failures** → send tester report to developer → restart from step 2
- **Tests pass but spec gaps found** → send gap list to test creator → restart from step 3
- **Blocked / unresolvable** → escalate full context to human

---

## Step 6 — Merge

Human approves. Orchestrator merges feature branch.
Spec file stays in `specs/` permanently as the record of what was built and why.

---

## What the orchestrator controls that others don't

- What context each agent receives (enforces role boundaries)
- Whether the spec is locked
- Pipeline state (which step, which iteration)
- Escalation to human
- Whether to retry or abort

No other agent makes pipeline decisions.
