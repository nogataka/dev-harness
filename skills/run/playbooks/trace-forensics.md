# trace-forensics

1. Gather state.json, events.jsonl and per-step logs for the run.
2. Rebuild the timeline: which step started, what it returned, where it stopped.
3. Find the first step whose output differs from what the contract expected.
4. Distinguish a failed step from a missing measurement.
5. Report the failing step, the evidence and a concrete next action.

Apply the task contract scope, approval, time limits and evidence rules first. Do not publish, push, merge, delete or write to external systems without explicit approval. Record actual commands and results; stop and report when a prerequisite is missing.
