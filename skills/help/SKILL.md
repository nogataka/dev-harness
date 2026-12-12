---
name: help
description: Show supported workflows
disable-model-invocation: true
---
Supported: feature, bugfix, refactor, investigation. Use `/dev-harness:request <natural-language request>` to draft a feature, bugfix, or refactor contract for explicit review and approval. Use `/dev-harness:setup` to initialize trusted configuration, or `/dev-harness:run <task JSON path>` for the existing manual path. Investigation uses the read-only investigator; it does not launch a mutation worker. Other playbooks are planned.
