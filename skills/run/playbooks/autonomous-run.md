# autonomous-run

1. Confirm the task contract is approved, with acceptance criteria and max_attempts.
2. Set time, trial and cost limits before starting; unattended work must have an end.
3. Run through the controller so state, logs and gate results are written under .harness/runs/.
4. On a failed gate, retry with the recorded failure only; on an exhausted limit, stop as BLOCKED.
5. Leave a summary of the last success, the open failure and the next step.

Apply the task contract scope, approval, time limits and evidence rules first. Do not publish, push, merge, delete or write to external systems without explicit approval. Record actual commands and results; stop and report when a prerequisite is missing.
