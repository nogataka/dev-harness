---
name: swarm
description: DevHarness swarm workflow
disable-model-invocation: true
---

Partition work into disjoint ownership and dependency order. Give each worker a separate worktree and explicit contract. Integrate sequentially, stop on conflicts, rerun all gates.

Use a `swarm` plan with `owns` and `depends_on` in `docs/ORCHESTRATION.md`. Start through `python3 "${CLAUDE_PLUGIN_ROOT}/controller/orchestrate.py" start PLAN.json` from the target repository. Check the recorded paths and collision result; a failed job leaves all worktrees for inspection and never removes a user's worktree.

When the operator prepared worktrees, use the declared owner paths, dependencies, and approved commands directly. Use Read or Glob for scoped inspection. Execute each approved command alone in its supplied working directory, without `cd`, `ls`, discovery prefixes, or shell chaining. A denied broader discovery command does not authorize a workaround; proceed only with authorized scoped operations. Sequential local patch integration does not authorize a remote merge.

When the user explicitly invokes this workflow, execute it directly; do not invoke this same Skill again from inside the workflow. An operator-provided command takes precedence over the example above. Preserve its entire approved argv, including interpreter flags such as `python -I`, without substitution or added flags.

