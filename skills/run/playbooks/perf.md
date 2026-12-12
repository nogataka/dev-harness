# perf

1. Define the scenario, the metric and the environment before measuring.
2. Measure the baseline several times; report the spread, not one number.
3. Find where the time goes with a profiler or timing logs before changing code.
4. Change the hot path only; keep behaviour identical and prove it with the existing tests.
5. Report before and after under the same conditions.

Apply the task contract scope, approval, time limits and evidence rules first. Do not publish, push, merge, delete or write to external systems without explicit approval. Record actual commands and results; stop and report when a prerequisite is missing.
