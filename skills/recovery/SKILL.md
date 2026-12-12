---
name: recovery
description: DevHarness recovery workflow
disable-model-invocation: true
---

Read the persisted run state and logs. Check task, configuration and repository fingerprint before resuming. Do not replay external side effects. If state differs, stop for review.

For orchestration runs use `python3 "${CLAUDE_PLUGIN_ROOT}/controller/orchestrate.py" status RUN_ID` and `resume RUN_ID` from the target repository. Inspect `events.jsonl`, `state.json`, and the owned worktrees if the run reports an uncertain worker or integration. Repeated resume must not replay a started call; do not manually erase intent or reservation records to force it.

If the operator supplied a run ID, worktree paths, and approved recovery commands, use those directly. Read scoped state files with Read or Glob, and invoke each approved command separately from the supplied working directory. Do not add `cd`, `ls`, broad repository discovery, or chained shell steps. If discovery is denied, preserve the denial and use only separately authorized scoped reads. An uncertain effect remains held until reconciled from recorded evidence.

When the user explicitly invokes this workflow, execute it directly; do not invoke this same Skill again from inside the workflow. An operator-provided command takes precedence over the example above. Preserve its entire approved argv, including interpreter flags such as `python -I`, without substitution or added flags.

