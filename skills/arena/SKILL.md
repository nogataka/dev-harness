---
name: arena
description: DevHarness arena workflow
disable-model-invocation: true
---

Define a common task and 3–6 acceptance criteria. Use separate worktrees for at least two candidates. Compare evidence criterion by criterion; select a base and integrate only justified improvements. Never merge automatically.

For local controller execution, prepare an operator-reviewed plan as documented in `docs/ORCHESTRATION.md`, then run `python3 "${CLAUDE_PLUGIN_ROOT}/controller/orchestrate.py" start PLAN.json` from the target repository. Inspect `state.json`, per-candidate logs, selection rationale, and result gates. The local result commit is not published.

If the operator already supplied prepared worktrees and an approved manifest, use those exact paths and operations. Inspect scoped files with Read or Glob. Invoke each approved command separately from its supplied working directory; do not prepend `cd`, `ls`, repository discovery, or other shell commands, and do not chain commands. If a broader discovery command is denied, leave it denied and continue only with separately authorized scoped operations. Integrating a selected patch into a local result worktree is distinct from a remote merge or publication.

When the user explicitly invokes this workflow, execute it directly; do not invoke this same Skill again from inside the workflow. An operator-provided command takes precedence over the example above. Preserve its entire approved argv, including interpreter flags such as `python -I`, without substitution or added flags.

