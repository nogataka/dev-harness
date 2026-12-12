# eval

1. Fix the task set, base commits and model before comparing anything.
2. Run each variant the same number of times on the same tasks.
3. Record pass rate, elapsed time, cost when known and human interventions per trial.
4. Treat a missing measurement as missing; never fill it in.
5. Adopt a change only when it is better on the fixed set and not worse on held-out cases.

Apply the task contract scope, approval, time limits and evidence rules first. Do not publish, push, merge, delete or write to external systems without explicit approval. Record actual commands and results; stop and report when a prerequisite is missing.
