---
name: run
description: Execute a task contract
disable-model-invocation: true
---
Read `$ARGUMENTS` as one task JSON path. Validate it against `${CLAUDE_PLUGIN_ROOT}/schemas/task.schema.json`; require non-empty `id`, `goal`, and acceptance strings, a supported `type`, and a boolean `requires_approval` when present (missing means approval is required). Reject malformed input. For investigation, use only the read-only investigator and do not start the controller. For feature, bugfix, and refactor, read only `${CLAUDE_PLUGIN_ROOT}/skills/run/playbooks/<type>.md`, repository rules, and `${CLAUDE_PLUGIN_ROOT}/principles/core.md`. Stop before any worker starts unless approval is explicitly false and trusted project configuration is valid.

Launch exactly once with `python3 "${CLAUDE_PLUGIN_ROOT}/controller/run.py" run "$ARGUMENTS"`. Do not add shell commands, rewrite the task path, or invoke this Skill recursively. Do not claim DONE without verified acceptance and CI evidence. Invalid tasks and failed gates must leave their reason and logs under `.harness/runs/<run_id>/`.
