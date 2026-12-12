# autopilot-stack

1. Order the changes so each one builds on a verified predecessor.
2. Keep one contract and one commit per layer; do not mix layers.
3. Verify each layer on its own base before starting the next.
4. If a lower layer changes, re-verify every layer above it.
5. Report the stack in order with the evidence for each layer.

Apply the task contract scope, approval, time limits and evidence rules first. Do not publish, push, merge, delete or write to external systems without explicit approval. Record actual commands and results; stop and report when a prerequisite is missing.
