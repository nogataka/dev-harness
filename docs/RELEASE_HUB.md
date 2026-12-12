# Local Release Hub (v0.7)

The Hub stores approved policy packages and immutable Claude Plugin ZIPs outside target repositories. Deployments write a versioned generation below `.harness/hub`, an active pointer, a private target binding, and an application ledger row. Plugin files install under the Hub's managed `installs/` tree, outside `.harness/tasks` and `.harness/runs`.

## Build and pin a Plugin

```sh
python3 controller/release_hub.py --hub /path/to/internal-hub init internal
python3 controller/release_hub.py --hub /path/to/internal-hub build-plugin . /tmp/dev-harness-preview-3.zip
python3 controller/release_hub.py --hub /path/to/internal-hub publish 0.5.0-preview.3 policies/internal.json --plugin-zip /tmp/dev-harness-preview-3.zip
python3 controller/release_hub.py --hub /path/to/internal-hub verify 0.5.0-preview.3
```

The ZIP builder is deterministic. It includes `.claude-plugin/plugin.json`, rejects symbolic links, and excludes `.git`, `.harness`, caches, and local work files. Publishing records the exact ZIP and policy SHA-256 digests, plugin name/version, policy schema, and supported controller schemas. Reusing a version with different bytes fails. A package edit or ZIP identity mismatch fails verification before deployment.

The policy JSON has `schema_version: "1.0"`, the Hub's `org_id`, an `organization` constraint object, a `projects` map, and optional `controller_schemas`. Organization limits flow into each project's effective policy. Project policy can add required gates and narrow allowed task types, wall time, and cost caps; a setting that widens an organization cap or allowlist is rejected. Zero cost is a valid ceiling; non-finite numbers are rejected. `.harness/project-policy.json` can narrow project settings further.

## Prepare and deploy

```sh
python3 controller/release_hub.py --hub /path/to/internal-hub target-id /path/to/capacity-python
python3 controller/release_hub.py --hub /path/to/internal-hub preflight /path/to/capacity-python 0.5.0-preview.3 capacity-python
python3 controller/release_hub.py --hub /path/to/internal-hub deploy /path/to/capacity-python 0.5.0-preview.3 capacity-python "Capacity pilot owner" --approval-id APPROVAL-123 --target-id <sha256-from-target-id> --operation-id OP-123 --trust-dir /path/to/trust --checkpoint /path/to/checkpoint.json --evidence /path/to/approval-evidence.json
python3 controller/release_hub.py --hub /path/to/internal-hub launch /path/to/capacity-python capacity-python
```

`preflight` verifies the package, target controller schema, and inherited policy without writing files. `deploy` passes one effect callback to Governance; Governance validates a separately approved operation and writes its durable audit record before the callback switches the release. The request binds the organization, project, operation, version, zero budgets, package digest, approval ID, operation ID, and SHA-256 of the resolved target path. The executor identity comes from the process UID. The supplied target ID must equal the computed target path digest. Set `DEVHARNESS_GOVERNANCE_KEY` only in the trusted local environment; the Hub never prints it.

`run-managed` validates the active package and protected external binding, then starts Claude with the managed Plugin path and `DEVHARNESS_MANAGED_POLICY_BINDING` set. It removes Governance and release keys from the child environment and does not invoke a shell:

```sh
python3 controller/release_hub.py --hub /path/to/internal-hub run-managed /path/to/capacity-python capacity-python -- /dev-harness:setup
```

Do not launch the Plugin directly with `claude --plugin-dir`; that bypasses Hub's managed binding check. Managed Runtime also verifies the binding against the active pointer, generation, and effective policy before applying it. Deploy and rollback write a durable receipt under `hub_root/receipts/<operation_id>.json` with the approval, target, version, package digest, generation, install, and the HMAC audit checkpoint reference. The receipt is evidence for later verification; the approval and audit chain authorize the effect. A copied repository without its matching Hub and binding fails closed in managed mode.

The Hub marks a Plugin `managed-policy-binding-v1` only when its pinned ZIP contains the policy loader and the Core and orchestration entrypoints call it. Older ZIPs can be published, deployed as `deployed_inert`, and restored with `rolled_back_inert`; `run-managed` refuses to execute them. A capable rollback target returns `rolled_back` and can launch.

## Rollback and recovery

```sh
python3 controller/release_hub.py --hub /path/to/internal-hub rollback /path/to/capacity-python capacity-python "Capacity pilot owner" --approval-id APPROVAL-124 --target-id <sha256-from-target-id> --operation-id OP-124 --trust-dir /path/to/trust --checkpoint /path/to/checkpoint.json --evidence /path/to/rollback-evidence.json
```

Rollback is a distinct governed operation. It verifies the previous package and immutable managed install, creates a new generation pointing to that prior release, and updates the target pointer, external binding, receipt, and ledger in one authorized callback. The previous generation remains available. Staging is separate from the active pointer; simulated interruption before pointer switch leaves the active version and `.harness/tasks` / `.harness/runs` unchanged. One protected Hub lock serializes package publication, deploy, rollback, and recovery across projects. `reconcile` repairs the ledger when the active pointer matches its protected binding. If the binding is missing or differs, it requires a durable intent that matches an authorized, HMAC-verified pre-effect audit event; otherwise it blocks and requires a new governed action. Recovered effects receive a terminal `recovered` audit result, and the receipt records its digest before the binding and ledger are repaired.

## Scope and limits

This implementation uses a local trust directory and the current OS UID; it has not exercised isolation across separate OS accounts. The external Hub binding and governed approval path are required for managed launch. Repository-local pointers and runtime receipts alone do not authorize a release. This is not enterprise-wide distribution, remote signing, or a general-purpose software update service.
