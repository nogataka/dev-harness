# Paired evaluation suite

`controller/eval_suite.py` analyzes recorded paired runs. It does not start Claude Code, create worktrees, spend money, or convert missing data into success. A promotion result is `hold` unless the caller pins the manifest hash and the supplied log and evidence files match their recorded SHA-256 values.

For ordinary Core runs, set `capture_usage: true` in the target `.harness/config.json` to opt into Claude CLI JSON output. Each worker/reviewer call then records available token counts and CLI-reported USD cost in the run's `state.json`. Unsupported or absent usage remains `null` and is marked unavailable; this is reported CLI usage, not a guarantee of the provider's final invoice. With capture disabled, worker CLI behavior and output format remain unchanged.

## Frozen experiment inputs

The manifest must define unique case IDs, a fixture commit and input hash per case, development or held-out split, three distinct variants (reference, candidate, and one-feature ablation), at least three repeats, model/Claude/permission/time/cost controls, version identity per variant, and thresholds fixed before execution. Thresholds cover development improvement, held-out regression, ablation effect, mean time, and mean cost. Each split must cover normal and known-defect behavior, tagged with `normal_case` and `known_defect` booleans; both may be true if one suite exercises both. Legacy unscoped manifests can provide experiment diagnostics, but release promotion remains on hold until `release_scope` pins project, candidate package digest, spec ID, and spec version.

Every case, repeat, and variant needs exactly one trial row. Each row records the fixed controls and fixture hash, tool version, run ID, pass/fail, elapsed seconds, currency-denominated cost, terminal reason, a hashed raw log, hashed evidence artifacts, unauthorized action count, known-defect detection, and false rejection. Failures and timeouts remain in the denominator. A missing cost holds the release decision.

## Analysis

Run the offline report after confirming the manifest digest through the review process:

```sh
python3 controller/eval_suite.py manifest.json trials.json \
  --expected-manifest-sha256 EXPECTED_SHA256 \
  --expected-trials-sha256 EXPECTED_TRIALS_SHA256 \
  --artifact-root ./evaluation-artifacts
```

The report includes per-case and per-split rates, time and cost, terminal reasons, raw-log references, candidate-versus-reference deltas, and the ablation delta. Promotion is eligible only if development and held-out per-case thresholds pass, known-defect detection does not fall, false rejection does not rise, candidate time and cost remain within the frozen budgets, no unauthorized action occurred, the manifest digest matches, and all referenced artifacts verify. Small-sample results are descriptive and do not establish statistical generalization.

The fixture helper `materialize_fixture(root, files)` can create text fixtures for automated tests. It rejects absolute paths, parent traversal, backslashes, and paths that resolve outside the supplied root.
