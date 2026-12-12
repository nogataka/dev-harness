---
name: formal-verification
description: DevHarness formal-verification workflow
disable-model-invocation: true
---

Specify invariants as forbidden states, legal transitions, and explicit state/event exploration bounds. Use `${CLAUDE_PLUGIN_ROOT}/controller/verification_factory.py` to enumerate positive and negative traces and run them against the target adapter; pin the source contract hash independently and retain suite hashes, tool identity, exploration bounds, invariant violations, and counterexample logs. The runner regenerates witnesses and rejects changed suites. If a caller-provided output schema cannot express both witness types, stop as blocked. If a separate model checker is available, record its exact tool/version and bounds as separate evidence. Do not claim proof beyond the explored bound or from ordinary tests.

