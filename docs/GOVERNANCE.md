# Local release authorization boundary

`controller/governance.py` is a local acceptance gate for internal release effects. It has no network dependency. It is not a production identity provider, billing limit, remote trust service, or tamper-proof audit system.

## Operating assumptions

- The executor is the effective POSIX UID of the process (`os.geteuid()`); callers cannot choose this identity. `policy.json` must bind `executor_uid` and `executor_id` (`uid:<uid>`).
- The approvals directory and the selected approval file must be owned by a distinct `authorized_approver_uid`. The policy, trust root, checkpoint, and audit log are owned by the executor. Trust files and directories cannot be group or world writable.
- The HMAC key is supplied in `DEVHARNESS_GOVERNANCE_KEY` or directly to the Python API. It must have at least 32 bytes. It is never stored in the policy, checkpoint, audit, or return value.
- External evidence is a file outside the trust directory; its SHA-256 must match the approval. The approved target and artifact digest must also match the policy allowlists and approval record.
- The checkpoint and chained audit are stored outside the trust directory. Their parent is operator-owned and not group/world writable. Local administrators who control the executor account, checkpoint key, and filesystem remain inside the trust boundary.

## Trust records

`policy.json` contains `schema_version: 1`, `org_id`, `project_id`, `version`, `cost_currency`, `allowed_operations`, `allowed_targets`, `allowed_artifact_sha256s`, `executor_id`, `executor_uid`, `approver_id`, `authorized_approver_uid`, finite `max_budget_seconds` and `max_budget_cost`, `expires_at`, `revoked`, and `revoked_approval_ids`.

`approvals/<approval_id>.json` is owned by the distinct approver UID and contains `approval_id`, `approved_by`, `approver_uid`, exact scope fields (`org_id`, `project_id`, `operation`, `version`, `cost_currency`, `target_id`, `artifact_sha256`, `operation_id`), `budget_seconds`, `budget_cost`, `expires_at`, and `evidence_sha256`.

The request supplies those exact scope and budget values plus `approval_id`. The operation ID is single-use. A failed or interrupted effect consumes the ID; create a new approval and operation ID after investigating uncertain outcomes.

## Bootstrap, use, and change

After an authorized operator prepares policy and approver-owned records, call `bootstrap_checkpoint(trust_dir, checkpoint_path, operator_id=...)`. Keep `checkpoint_path` outside the trust directory. This records the initial trust digest and creates an HMAC audit chain.

The Hub calls `authorize_effect(trust_dir, checkpoint_path, request, effect, evidence_path=...)` immediately around a local deploy or rollback callback. A POSIX file lock serializes callers. The function verifies the checkpoint, policy, approval, evidence, expiry, revocation, scope, target digest, and budgets; it appends and fsyncs a pre-effect audit event before invoking the callback. Authorized events include timestamp and SHA-256 digests of the trust snapshot, policy, approval, and external evidence. It returns only status and the final audit count/head, never the callback result. Integrity, audit, or scope failures do not invoke the callback.

To revoke or change trusted records, the executor edits the policy or approvals and then uses `refresh_checkpoint(...)` with the original operator ID and a reason. That writes a digest-only refresh event and updates the separate checkpoint. Unrefreshed modifications fail closed. Audit truncation, edits, or an inconsistent checkpoint are integrity failures.

These controls rely on local filesystem ownership and an operator-managed HMAC key. They do not establish two-person control across untrusted administrators, prevent a privileged user from changing files and keys, isolate effect callbacks from the host, or guarantee provider charges. Tests only establish the local POSIX behavior exercised by the test environment.
