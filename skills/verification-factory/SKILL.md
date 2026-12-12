---
name: verification-factory
description: DevHarness verification-factory workflow
disable-model-invocation: true
---

Translate the contract into `${CLAUDE_PLUGIN_ROOT}/controller/verification_factory.py` input containing the initial state, declared events, transitions, invariants with forbidden states, and explicit `bounds.max_depth` and `bounds.max_cases`. Include a caller-provided `output_schema` when the target adapter has a schema. Generate positive and invalid-event traces with `python3 "${CLAUDE_PLUGIN_ROOT}/controller/verification_factory.py" generate CONTRACT.json --output SUITE.json`. Pin the reported `contract_sha256` independently. If either witness class is empty or the output schema cannot express all required witnesses, report blocked and revise the contract. Run the suite against the implementation adapter using its reviewed argv array: `python3 "${CLAUDE_PLUGIN_ROOT}/controller/verification_factory.py" run SUITE.json --adapter-command-json '["python3","adapter.py"]' --expected-contract-sha256 PINNED_SHA256 --output-dir ARTIFACTS`. The adapter receives `{initial, events}` on stdin. Require a complete bounded exploration, zero invariant violations, passing positive traces, rejected negative traces, and retained per-trace logs. The runner regenerates cases from the pinned source contract and rejects edited or hand-authored witnesses. Do not describe bounded exploration as an unbounded proof. Propose a repository-local skill for human review; never modify trusted gates automatically.

