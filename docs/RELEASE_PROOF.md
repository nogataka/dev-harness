# Read-only release proof

`controller/release_proof.py` joins the local Kit trace, accepted Core run, operator-supplied CI result, Hub package/receipt, Governance audit, and pinned evaluation. It does not deploy, reconcile, approve, update a pointer, or change any files.

```sh
python3 controller/release_proof.py \
  --repo /path/to/project --hub /path/to/internal-hub \
  --project-id PROJECT-ID \
  --ci-result ci-result.json --ci-sha256 PINNED_CI_FILE_SHA256 \
  --run-id CORE_RUN_ID --operation-id HUB_OPERATION_ID \
  --trust-dir /path/to/trust --checkpoint /path/to/checkpoint.json \
  --evidence /path/to/approval-evidence.json \
  --manifest evaluation-manifest.json --trials evaluation-trials.json \
  --manifest-sha256 PINNED_MANIFEST_SHA256 \
  --trials-sha256 PINNED_TRIAL_BUNDLE_SHA256 \
  --artifact-root evaluation-artifacts
```

The CI JSON must bind the same Core `run_id`, `task_id`, and `spec_id`, report success, and name the current committed SHA. The Kit evidence must still pass its snapshot, gate, replay, task-link, log-hash, and AC-signature checks. The Hub receipt, installed package, active pointer, binding, ledger, and HMAC audit must all agree on the exact project, operation, target, version, package digest, and generation. A recovered release needs a matching terminal `recovered` audit record and receipt hash.

An evaluation can support release promotion only when its separately pinned manifest and trial bundle pass the held-out gates and `release_scope` matches the Hub package digest, project, spec ID, and version. An unscoped legacy evaluation remains useful for diagnostics but yields a release `hold`. Any missing or mismatched link returns `hold`.
