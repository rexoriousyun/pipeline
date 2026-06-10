"""
SUA Development Pipeline Orchestrator

Usage:
    python -m workflow.run "feature description"
    python -m workflow.run --resume <feature-slug>
    python -m workflow.run --resume <feature-slug> --answer <yes|no|feedback>
    python -m workflow.run "feature description" --force

The orchestrator manages the four-role pipeline:
  spec writer → developer → test creator → tester

Each role runs as a separate claude -p invocation with controlled context.

Non-interactive environments (no terminal):
  The pipeline pauses at each human decision point and prints the exact command
  to resume. Use --answer to inject a response when resuming, and --force to
  skip the dirty working-tree check.
"""

import argparse
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from workflow.pipeline import Pipeline, ROOT, SPECS_DIR

WORKFLOW_DIR = ROOT / "workflow"


# ── Helpers ───────────────────────────────────────────────────────────────────

def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9-]", "-", text.lower().strip())[:48].strip("-")


def read(path: Path) -> str:
    return path.read_text() if path.exists() else ""


def _open_terminal(title: str, logfile: str) -> None:
    """Open a terminal window tailing logfile. No-op if no display or no terminal found."""
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return
    bash_cmd = f"echo '=== {title} ==='; tail -f {logfile}"
    for launcher in (
        ["x-terminal-emulator", "-e", "bash", "-c", bash_cmd],
        ["gnome-terminal", f"--title={title}", "--", "bash", "-c", bash_cmd],
        ["xterm", "-T", title, "-e", "bash", "-c", bash_cmd],
    ):
        try:
            subprocess.Popen(launcher, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            return
        except FileNotFoundError:
            continue


def run_claude(prompt: str, allowed_tools: str = "Read,Edit,Write,Bash",
               skip_permissions: bool = True, timeout: int = 1800,
               agent_name: str = "Agent") -> tuple[int, str]:
    """Run claude -p, streaming output live. Returns (returncode, full_output).

    Opens a terminal window showing live output so the operator can watch
    the agent work in real time. Full output is also returned for callers
    that need to parse it (spec writer, tester report).

    skip_permissions=True passes --dangerously-skip-permissions so the agent
    never pauses mid-execution waiting for tool approval.
    """
    cmd = ["claude", "-p", prompt]
    if allowed_tools:
        cmd += ["--allowedTools", allowed_tools]
    if skip_permissions:
        cmd += ["--dangerously-skip-permissions"]

    logfd, logpath = tempfile.mkstemp(prefix=f"sua-{agent_name.lower().replace(' ', '-')}-",
                                      suffix=".log")
    os.close(logfd)
    _open_terminal(f"SUA — {agent_name}", logpath)

    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, cwd=str(ROOT)
    )
    _SESSION_LIMIT_MARKER = "You've hit your session limit"

    lines: list[str] = []
    deadline = time.monotonic() + timeout
    hit_session_limit = False
    try:
        with open(logpath, "w") as lf:
            for line in proc.stdout:
                print(line, end="", flush=True)
                lf.write(line)
                lf.flush()
                lines.append(line)
                if _SESSION_LIMIT_MARKER in line:
                    hit_session_limit = True
                if time.monotonic() > deadline:
                    proc.kill()
                    raise subprocess.TimeoutExpired(cmd, timeout)
    finally:
        proc.wait()

    output = "".join(lines).strip()
    if hit_session_limit:
        raise RuntimeError(
            f"[{agent_name}] Hit Claude session limit. "
            "Wait for limit to reset, then resume with --resume."
        )
    return proc.returncode, output


_PIPELINE_META_SECTIONS = (
    "## Session start",
    "## Development workflow",
)

_RESPONSE_STYLE = """## RESPONSE STYLE — ACTIVE FOR ALL OUTPUTS

Respond concisely. No filler, no hedging, no pleasantries. Drop: articles (a/an/the), filler words (just/really/basically/actually/simply), phrases like "sure", "certainly", "I'd be happy to", "it might be worth considering". Fragments OK. Use short synonyms (big not extensive, fix not "implement a solution for"). Technical terms stay exact. Code blocks unchanged. Errors quoted exactly. Full sentences fine — just cut the fat.
"""

_COMPONENT_MD: dict[str, Path] = {
    "core": ROOT / "core" / "CORE.md",
    "providers": ROOT / "core" / "providers" / "PROVIDERS.md",
    "gateway": ROOT / "gateway" / "GATEWAY.md",
    "clients": ROOT / "clients" / "CLIENTS.md",
    "desktop": ROOT / "desktop" / "DESKTOP.md",
    "services": ROOT / "services" / "SERVICES.md",
    "config": ROOT / "config" / "CONFIG.md",
    "tests": ROOT / "tests" / "TESTING.md",
    "workflow": ROOT / "workflow" / "WORKFLOW.md",
}


def _strip_pipeline_meta(text: str) -> str:
    """Remove Claude Code operator sections agents don't need."""
    lines = text.splitlines(keepends=True)
    out, skip = [], False
    for line in lines:
        if any(line.startswith(sec) for sec in _PIPELINE_META_SECTIONS):
            skip = True
        elif skip and line.startswith("## "):
            skip = False
        if not skip:
            out.append(line)
    return "".join(out)


def build_project_rules(include_testing: bool = True) -> str:
    """Inject stripped CLAUDE.md + optional TESTING.md + response style.

    include_testing=False for agents that must not touch tests (developer,
    spec writer) — saves ~1000 tokens and avoids confusing instruction scope.
    """
    claude_md = _strip_pipeline_meta(read(ROOT / "CLAUDE.md"))
    base = f"""## PROJECT RULES (from CLAUDE.md — follow these without exception)

{claude_md}

{_RESPONSE_STYLE}"""
    if not include_testing:
        return base
    testing_md = read(ROOT / "tests" / "TESTING.md")
    return base + f"""
## TEST RULES (from tests/TESTING.md)

{testing_md}
"""


def _components_from_spec(spec: str) -> list[str]:
    """Parse 'Which components are affected' section to pick relevant docs."""
    known = set(_COMPONENT_MD)
    found = []
    in_section = False
    for line in spec.splitlines():
        if "which components are affected" in line.lower():
            in_section = True
            continue
        if in_section:
            if line.startswith("## "):
                break
            low = line.lower()
            for name in known:
                if name not in found and name in low:
                    found.append(name)
    return found or list(known)  # fallback: all


def build_component_context(components: list[str]) -> str:
    docs = []
    for name in components:
        path = _COMPONENT_MD.get(name)
        if path and path.exists():
            docs.append(f"### {name}/\n{path.read_text()}")
    return "\n\n".join(docs)


def run_pytest() -> tuple[bool, str]:
    result = subprocess.run(
        ["python", "-m", "pytest", "tests/unit", "tests/integration",
         "tests/system", "-v", "--tb=short"],
        capture_output=True, text=True, cwd=str(ROOT)
    )
    return result.returncode == 0, result.stdout + result.stderr


def git_current_branch() -> str:
    r = subprocess.run(["git", "branch", "--show-current"], capture_output=True, text=True, cwd=str(ROOT))
    return r.stdout.strip() or "main"


def git_branch_exists(name: str) -> bool:
    r = subprocess.run(["git", "branch", "--list", name], capture_output=True, text=True, cwd=str(ROOT))
    return bool(r.stdout.strip())


def git_checkout(branch: str, create: bool = False) -> bool:
    cmd = ["git", "checkout", "-b", branch] if create else ["git", "checkout", branch]
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=str(ROOT))
    return r.returncode == 0


def git_is_clean() -> bool:
    r = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True, cwd=str(ROOT))
    return not r.stdout.strip()


def git_commit_all(message: str) -> bool:
    subprocess.run(["git", "add", "-A"], cwd=str(ROOT))
    r = subprocess.run(["git", "commit", "-m", message], capture_output=True, text=True, cwd=str(ROOT))
    return r.returncode == 0


def git_merge_feature(feature_branch: str, base: str) -> bool:
    """Merge feature branch into base, delete feature branch on success."""
    if subprocess.run(["git", "checkout", base], cwd=str(ROOT)).returncode != 0:
        return False
    r = subprocess.run(
        ["git", "merge", "--no-ff", feature_branch, "-m", f"feat: merge {feature_branch}"],
        capture_output=True, text=True, cwd=str(ROOT)
    )
    if r.returncode == 0:
        subprocess.run(["git", "branch", "-d", feature_branch], cwd=str(ROOT))
        return True
    # Conflict — abort and return to feature branch for human inspection
    subprocess.run(["git", "merge", "--abort"], cwd=str(ROOT))
    subprocess.run(["git", "checkout", feature_branch], cwd=str(ROOT))
    return False


def git_changed_files(base: str = "HEAD~1") -> list[str]:
    """Files changed on current branch relative to base (three-dot diff)."""
    r = subprocess.run(
        ["git", "diff", "--name-only", f"{base}...HEAD"],
        capture_output=True, text=True, cwd=str(ROOT)
    )
    if r.returncode != 0 or not r.stdout.strip():
        # Fallback: staged-only (initial commit or detached HEAD)
        r = subprocess.run(
            ["git", "diff", "--name-only", "--cached"],
            capture_output=True, text=True, cwd=str(ROOT)
        )
    return [f for f in r.stdout.strip().splitlines() if f and "tests/" not in f]


def header(title: str):
    print(f"\n{'='*60}\n{title}\n{'='*60}")


_pending_answer: str | None = None
_current_slug: str = ""


def ask(prompt: str) -> str:
    global _pending_answer
    # Injected answer (--answer flag or piped input in tests)
    if _pending_answer is not None:
        answer = _pending_answer
        _pending_answer = None
        print(f"\n{prompt} {answer}")
        return answer
    # Try /dev/tty (works when stdin is redirected but a terminal exists)
    try:
        with open("/dev/tty", "r") as tty:
            print(f"\n{prompt} ", end="", flush=True)
            return tty.readline().strip()
    except OSError:
        pass
    # Try stdin (piped input)
    try:
        return input(f"\n{prompt} ").strip()
    except EOFError:
        pass
    # No input source — pause cleanly and tell the user what to do
    print(f"\n[PIPELINE PAUSED]")
    print(f"Prompt: {prompt}")
    if _current_slug:
        print(f"\nReview the spec at: specs/{_current_slug}.md")
        print(f"Then resume with:")
        print(f"  python -m workflow.run --resume {_current_slug} --answer yes")
        print(f"  python -m workflow.run --resume {_current_slug} --answer no")
        print(f"  python -m workflow.run --resume {_current_slug} --answer 'your feedback'")
    sys.exit(0)


# ── Phase 1: Spec writer ──────────────────────────────────────────────────────

def phase_spec(feature: str, pipeline: Pipeline) -> bool:
    """Write spec, present to human, get approval. Returns True if approved."""
    header("ORCHESTRATOR → SPEC WRITER")

    template = read(SPECS_DIR / "SPEC_TEMPLATE.md")
    orchestrator_role = read(WORKFLOW_DIR / "ORCHESTRATOR.md")
    core_md = read(ROOT / "core" / "CORE.md")
    gateway_md = read(ROOT / "gateway" / "GATEWAY.md")

    project_rules = build_project_rules(include_testing=False)

    prompt = f"""{orchestrator_role}

{project_rules}

You are writing a feature spec. Turn the plain-language request below into a complete
spec using the template. Be specific enough that a developer and test creator can work
independently without asking each other anything.

FEATURE REQUEST:
{feature}

TEMPLATE:
{template}

EXISTING ARCHITECTURE (context only — do not modify):
### core/CORE.md
{core_md}

### gateway/GATEWAY.md
{gateway_md}

Output only the completed spec markdown. No preamble, no explanation, no summary, no approval question.
You have no file-writing tools. Do NOT attempt to write files. Output the spec markdown directly in your response — the orchestrator saves it."""

    spec_path = pipeline.spec_path()
    if spec_path.exists():
        # Resume: spec already written — don't re-invoke writer, just re-present it
        spec_content = spec_path.read_text()
        print(f"\nSpec already exists at: {spec_path}\n")
    else:
        print("Writing spec...")
        _, spec_content = run_claude(prompt, allowed_tools="", skip_permissions=False, agent_name="Spec Writer")
        spec_path.write_text(spec_content)
        print(f"\nSpec written to: {spec_path}\n")
    print(spec_content)

    while True:
        response = ask("Approve spec? [yes / no / <feedback to revise>]:")
        if response.lower() == "yes":
            pipeline.record("spec", "approved")
            return True
        elif response.lower() == "no":
            pipeline.record("spec", "rejected")
            return False
        else:
            # Revise with feedback
            header("ORCHESTRATOR → SPEC WRITER (revision)")
            print(f"Revising based on: {response}")
            revise_prompt = f"""{orchestrator_role}

Revise this feature spec based on the feedback.

CURRENT SPEC:
{spec_content}

FEEDBACK:
{response}

Output only the revised spec markdown. No preamble, no summary, no approval question.
You have no file-writing tools. Output the markdown directly in your response."""
            _, spec_content = run_claude(revise_prompt, allowed_tools="", skip_permissions=False, agent_name="Spec Writer (revision)")
            pipeline.spec_path().write_text(spec_content)
            print(f"\n{spec_content}")


# ── Phase 2: Developer ────────────────────────────────────────────────────────

def phase_develop(pipeline: Pipeline) -> bool:
    """Invoke developer agent. Returns True if succeeded (no blocker)."""
    header(f"ORCHESTRATOR → DEVELOPER (cycle {pipeline.dev_cycles + 1})")
    pipeline.increment_dev_cycles()

    spec = read(pipeline.spec_path())
    dev_role = read(WORKFLOW_DIR / "DEVELOPER.md")
    blocker_path = pipeline.blocker_path()

    if blocker_path.exists():
        blocker_path.unlink()

    project_rules = build_project_rules(include_testing=False)
    spec_text = read(pipeline.spec_path())
    component_docs = build_component_context(_components_from_spec(spec_text))

    prompt = f"""{dev_role}

{project_rules}

COMPONENT DOCS FOR AFFECTED AREAS:
{component_docs}

SPEC TO IMPLEMENT:
{spec}

CRITICAL RULES:
- Do NOT read or write anything inside the tests/ directory.
- Implement exactly what the spec describes — nothing more.
- After implementing, update the .md file in every folder you changed (see cascade table above).
- If you encounter a blocker (architectural conflict, missing dependency, impossible
  constraint, spec ambiguity), write a clear description to:
  {blocker_path}
  Then stop immediately. Do not guess or work around.

Begin implementation now."""

    print("Developer agent running...")
    code, output = run_claude(prompt, agent_name=f"Developer (cycle {pipeline.dev_cycles})")

    if blocker_path.exists():
        blocker = blocker_path.read_text()
        blocker_path.unlink()
        header("DEVELOPER BLOCKED — ESCALATING TO HUMAN")
        print(blocker)
        pipeline.record("develop", "blocked", blocker)
        return False

    pipeline.record("develop", "done")
    print("Committing implementation...")
    git_commit_all(f"feat({pipeline.slug}): implementation (cycle {pipeline.dev_cycles})")
    return True


# ── Phase 3: Test creator ─────────────────────────────────────────────────────

def phase_test_create(pipeline: Pipeline):
    """Invoke test creator agent with spec + architecture docs only."""
    header("ORCHESTRATOR → TEST CREATOR")

    spec = read(pipeline.spec_path())
    tc_role = read(WORKFLOW_DIR / "TEST_CREATOR.md")

    # Architecture docs — spec-relevant components only, no TESTING.md (already in project_rules)
    arch_docs = build_component_context(_components_from_spec(spec))
    conftest = read(ROOT / "tests" / "conftest.py")

    # Explicitly name files the developer changed so test creator avoids them.
    # Use three-dot diff against the base branch so multi-commit developer runs are covered.
    base = pipeline.base_branch or "HEAD~1"
    changed = git_changed_files(base)
    exclusion = "\n".join(f"  - {f}" for f in changed) if changed else "  (none identified)"

    project_rules = build_project_rules()

    prompt = f"""{tc_role}

{project_rules}

SPEC (your only source of truth for behavior):
{spec}

ARCHITECTURE DOCS (existing interfaces and contracts — NOT the new implementation):
{arch_docs}

CONFTEST FIXTURES (available test fixtures):
{conftest}

FILES CHANGED BY DEVELOPER — DO NOT READ THESE:
{exclusion}

Derive all tests from the spec's success criteria and edge cases.
Tests must fail on an empty or naive implementation.
Write tests now."""

    print("Test creator agent running...")
    run_claude(prompt, agent_name="Test Creator")
    print("Committing tests...")
    git_commit_all(f"test({pipeline.slug}): test suite")
    pipeline.record("test_create", "done")


# ── Phase 4: Tester ───────────────────────────────────────────────────────────

def phase_test_run(pipeline: Pipeline) -> bool:
    """Run test suite, print structured report. Returns True if all pass."""
    header("ORCHESTRATOR → TESTER")

    passed, output = run_pytest()
    spec = read(pipeline.spec_path())
    tester_role = read(WORKFLOW_DIR / "TESTER.md")

    project_rules = build_project_rules()

    report_prompt = f"""{tester_role}

{project_rules}

PYTEST OUTPUT (verbatim):
{output}

SPEC (check that all success criteria have test coverage):
{spec}

Write your structured report now."""

    print("Generating tester report...")
    _, report = run_claude(report_prompt, allowed_tools="", skip_permissions=False, agent_name="Tester")

    header("TESTER REPORT")
    print(report)

    pipeline.record("test_run", "passed" if passed else "failed", report)
    return passed


# ── Main pipeline ─────────────────────────────────────────────────────────────

def run_pipeline(feature: str, slug: str, force: bool = False):
    global _current_slug
    _current_slug = slug

    pipeline = Pipeline(slug)
    MAX_DEV_CYCLES = int(os.environ.get("SUA_MAX_DEV_CYCLES", 5))
    feature_branch = f"feature/{slug}"

    print(f"\nSUA PIPELINE  ›  {feature}")
    print(f"Slug: {slug}  |  Step: {pipeline.step}")

    # ── Branch setup ──
    # base_branch is only set on the first entry into the spec step —
    # never on resume, to prevent overwriting the recorded base with the
    # feature branch itself if the pipeline is resumed mid-spec.
    if pipeline.step == "spec" and not pipeline.base_branch:
        if not git_is_clean() and not force:
            response = ask("Working tree has uncommitted changes. Continue? [yes/no]:")
            if response.lower() != "yes":
                print("Aborted.")
                print(f"Tip: use --force to skip this check.")
                return
        base = git_current_branch()
        pipeline.base_branch = base
        if git_branch_exists(feature_branch):
            print(f"Branch {feature_branch} already exists — checking it out.")
            git_checkout(feature_branch)
        else:
            print(f"Creating branch: {feature_branch} (from {base})")
            git_checkout(feature_branch, create=True)
    elif pipeline.base_branch:
        # Resuming — get back onto the feature branch
        if git_branch_exists(feature_branch):
            git_checkout(feature_branch)
        else:
            print(f"Warning: {feature_branch} not found. Continuing on current branch.")

    # ── Spec ──
    if pipeline.step == "spec":
        approved = phase_spec(feature, pipeline)
        if not approved:
            print(f"\nSpec not approved. Pipeline aborted. Branch {feature_branch} preserved.")
            return
        pipeline.step = "develop"

    # ── Develop → test_create → test_run loop ──
    while pipeline.step != "done":

        if pipeline.step == "develop":
            success = phase_develop(pipeline)
            if not success:
                if pipeline.dev_cycles >= MAX_DEV_CYCLES:
                    header("PIPELINE STUCK — HUMAN INTERVENTION REQUIRED")
                    print(f"Developer blocked after {pipeline.dev_cycles} cycles.")
                    print(f"Review: {pipeline.spec_path()}")
                    print(f"Branch preserved: {feature_branch}")
                    print("Resolve the constraint then: python -m workflow.run --resume " + slug)
                    return
                ask("Resolve the blocker then press Enter to retry developer:")
                continue
            pipeline.step = "test_create"

        if pipeline.step == "test_create":
            phase_test_create(pipeline)
            pipeline.step = "test_run"

        if pipeline.step == "test_run":
            passed = phase_test_run(pipeline)
            if passed:
                pipeline.step = "done"
            else:
                if pipeline.dev_cycles >= MAX_DEV_CYCLES:
                    header("PIPELINE STUCK — HUMAN INTERVENTION REQUIRED")
                    print(f"Tests still failing after {pipeline.dev_cycles} dev cycles.")
                    print(f"Branch preserved: {feature_branch}")
                    print("Check the tester report above. Manual fix required.")
                    print("Then: python -m workflow.run --resume " + slug)
                    return
                print(f"\nSending failures back to developer (cycle {pipeline.dev_cycles + 1})...")
                pipeline.step = "develop"

    # ── Merge ──
    # The tester phase updates pipeline.json after the last test_create commit.
    # Commit those remaining changes before switching branches, otherwise
    # git checkout base will refuse to proceed.
    git_commit_all(f"chore({slug}): pipeline state")
    base = pipeline.base_branch or git_current_branch()
    if base != feature_branch:
        print(f"\nMerging {feature_branch} → {base} ...")
        if git_merge_feature(feature_branch, base):
            header("PIPELINE COMPLETE")
            print(f"Feature : {feature}")
            print(f"Spec    : {pipeline.spec_path()}")
            print(f"Cycles  : {pipeline.dev_cycles}")
            print(f"Merged  : {feature_branch} → {base}")
        else:
            header("MERGE CONFLICT — HUMAN INTERVENTION REQUIRED")
            print(f"Tests passed but merge into '{base}' failed.")
            print(f"You are on branch: {feature_branch}")
            print("Resolve conflicts manually then: git checkout main && git merge --no-ff " + feature_branch)
    else:
        header("PIPELINE COMPLETE")
        print(f"Feature : {feature}")
        print(f"Spec    : {pipeline.spec_path()}")
        print(f"Cycles  : {pipeline.dev_cycles}")


def check_paused_pipelines():
    """Scan specs/ for any pipeline not in 'done' state and print resume commands."""
    paused = []
    for p in sorted(SPECS_DIR.glob("*-pipeline.json")):
        try:
            import json
            data = json.loads(p.read_text())
            if data.get("step") != "done":
                paused.append(data)
        except Exception:
            continue
    if not paused:
        print("No paused pipelines.")
        return
    print(f"\n{'='*60}")
    print(f"PAUSED PIPELINES ({len(paused)} found)")
    print(f"{'='*60}")
    for data in paused:
        slug = data.get("slug", "?")
        step = data.get("step", "?")
        cycles = data.get("dev_cycles", 0)
        print(f"\n  Slug  : {slug}")
        print(f"  Step  : {step}  |  Dev cycles: {cycles}")
        print(f"  Resume: python -m workflow.run --resume {slug}")
        spec = SPECS_DIR / f"{slug}.md"
        if spec.exists():
            print(f"  Spec  : specs/{slug}.md")


def main():
    parser = argparse.ArgumentParser(description="SUA development pipeline orchestrator")
    parser.add_argument("feature", nargs="?", help="Plain-language feature description")
    parser.add_argument("--resume", metavar="SLUG", help="Resume a pipeline by slug")
    parser.add_argument("--answer", metavar="TEXT",
                        help="Answer to inject for the next interactive prompt")
    parser.add_argument("--force", action="store_true",
                        help="Skip the dirty working-tree check")
    parser.add_argument("--status", action="store_true",
                        help="Show all paused pipelines and their resume commands")
    args = parser.parse_args()

    if args.status:
        check_paused_pipelines()
        return

    global _pending_answer
    if args.answer:
        _pending_answer = args.answer

    if args.resume:
        slug = args.resume
        pipeline = Pipeline(slug)
        spec_content = read(pipeline.spec_path())
        feature = spec_content.split("\n")[0].lstrip("# ").strip() if spec_content else slug
        run_pipeline(feature, slug, force=args.force)
    elif args.feature:
        slug = slugify(args.feature)
        run_pipeline(args.feature, slug, force=args.force)
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
