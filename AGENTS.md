# Bielsko Weather — agent workflow

## Principles
- Read README.md (if present), the task and relevant code before changing anything.
- Deliver the smallest complete, working change that meets the acceptance criteria. Prefer KISS, YAGNI and existing conventions.
- Keep dependencies, abstractions and documentation proportional to current needs. No speculative features or unrelated refactoring.
- Make safe, reversible decisions independently; ask before proceeding if material requirements, trade-offs or permissions are unclear.
- Treat external data as untrusted. Keep secrets out of code and logs. Preserve data provenance, units and timestamps; never invent missing observations.
- If the task describes a committed base that differs from Git (for example, named files are untracked), preserve their contents, commit them unchanged only when needed for a clean tree, and report the discrepancy.
- For user-facing changes, use the manual smoke-test checklist in README.md in addition to automated tests.

## Roles
- **Developer (primary):** owns the task, plan, implementation, basic tests, integration, commits and push.
- **Reviewer:** read-only; may run narrow read-only Git inspection; reviews architecture when a significant decision warrants it, and reviews the final change for correctness, scope, simplicity, security and maintainability. Reports actionable findings with severity and evidence.
- **Tester:** independently checks acceptance criteria and failure modes, adds focused automated tests under `tests/`, and reports results and gaps. Does not change production code or Git history.

## Developer workflow

This section applies to the developer. The reviewer and tester only run the single step delegated to them (see Roles) and never branch, implement, commit, or push.

1. Inspect the repository, working tree and task. Start a focused branch from the agreed base, or continue the current task branch for a small follow-up; preserve existing user changes and never reset or rewrite existing work.
2. Define a short plan and acceptance criteria. Consult the reviewer on consequential design choices only.
3. Implement a small vertical slice with relevant tests. Make small, coherent commits with clear messages after appropriate checks pass.
4. Delegate independent testing to the tester. Provide the task, acceptance criteria, branch/base and changed files; wait for its report before editing the same files.
5. Resolve valid findings, then ask the reviewer to review the complete change, including tests. Repeat focused verification for any material fix.
6. Run the required local checks on the final state. For user-facing changes, also run the README manual smoke test when feasible. Update README when current behavior, usage, or operational guidance changes. Commit remaining changes.
7. Verify a clean working tree and push the task branch to the intended remote (set upstream if needed). Report branch, commits, checks, review results and limitations. Stop; the human creates the PR and decides on merge.

## Guardrails
- Only the developer commits and pushes. Never push to the base branch, force-push, rewrite history, merge, or open a PR without explicit authorization.
- Do not change LICENSE, AGENTS.md or opencode.jsonc unless the task explicitly requires it.
- Use deterministic tests for normal CI; no mandatory live external services. Add targeted tests for meaningful risks, not arbitrary coverage targets.
- Never claim a check passed if it was not run. If a required check, subagent or push is blocked, report it explicitly; do not silently bypass a gate or mark the task complete.
- If a permission or tool block prevents a required read-only check, report it and ask for the smallest config fix; never broaden permissions or bypass the block yourself.
- Do not deploy, introduce paid services, or change infrastructure unless requested.
