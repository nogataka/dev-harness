---
name: delivery
description: DevHarness delivery workflow
disable-model-invocation: true
---

Inspect the exact commit and CI checks using gh. Draft a PR only with explicit authorization. Never merge automatically; report missing checks as blocked.

The local orchestration result has an exact `result_commit`. `python3 "${CLAUDE_PLUGIN_ROOT}/controller/orchestrate.py" ci RUN_ID --evidence FILE` only accepts success for that SHA. Verify the evidence source separately; the local JSON is not an authenticated CI feed. The orchestration controller never creates a PR or merges remotely.

When the operator provides a prepared result worktree, exact SHA, and approved checks, inspect those specific records with Read or Glob and run each approved command alone from its supplied working directory. Do not prepend `cd`, `ls`, or repository discovery, and do not chain commands. A denied broader command must remain denied; continue only with an authorized scoped operation. Local result integration or a local delivery receipt is not permission to push, create a PR, or merge remotely.

When the user explicitly invokes this workflow, execute it directly; do not invoke this same Skill again from inside the workflow. An operator-provided command takes precedence over the example above. Preserve its entire approved argv, including interpreter flags such as `python -I`, without substitution or added flags.

