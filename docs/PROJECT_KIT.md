# Local Project Kit (v0.6)

`controller/project_kit.py` provides local specification, task, sprint, and run-evidence links. It uses only Python's standard library and stores state beneath `.harness/kit/`. Task contracts remain compatible with the existing controller schema and are created beneath `.harness/tasks/` with approval required.

## Commands

Run commands from the target repository:

```sh
python3 /path/to/dev-harness/controller/project_kit.py init
python3 /path/to/dev-harness/controller/project_kit.py import spec.json
python3 /path/to/dev-harness/controller/project_kit.py trace
python3 /path/to/dev-harness/controller/project_kit.py trace AC-1
python3 /path/to/dev-harness/controller/project_kit.py evidence RUN_ID
python3 /path/to/dev-harness/controller/project_kit.py transition STORY-1 planned
python3 /path/to/dev-harness/controller/project_kit.py task-status TASK-1 done
python3 /path/to/dev-harness/controller/project_kit.py carryover
python3 /path/to/dev-harness/controller/project_kit.py retrospective --notes "Keep the acceptance replay linked."
```

`init` detects a few repository markers and creates only missing files. It preserves an existing controller config, generated task, project record, and sprint. Repeating the same `import` is idempotent. Reusing a task ID or story ID across separate specifications is rejected.

## Specification format

Import a JSON object with a specification ID and version, stories, requirements, acceptance criteria, test paths, and one or more tasks per requirement:

```json
{
  "spec_id": "SPEC-1",
  "version": "1.0",
  "stories": [{
    "story_id": "STORY-1",
    "title": "Example story",
    "requirements": [{
      "requirement_id": "REQ-1",
      "text": "Describe the required behavior",
      "acceptance": [{
        "id": "AC-1",
        "description": "Expected behavior is observable",
        "tests": ["tests/test_example.py"]
      }],
      "tasks": [{
        "task_id": "TASK-1",
        "type": "feature",
        "goal": "Implement the behavior",
        "acceptance": ["AC-1"]
      }]
    }]
  }]
}
```

Each generated task contains the exact criterion text (`AC-1: Expected behavior is observable`) expected by Core. A task-link sidecar pins the spec version and digest, AC signatures, and a canonical semantic task digest over `id`, `type`, `goal`, and `acceptance`. Operator approval fields such as `requires_approval` and `max_attempts` can change without breaking that link. Edited task goals, types, or acceptance text cannot.

An unchanged generated contract is refreshed when a new spec version changes its AC text; hand-edited task files are preserved and must still match the imported semantic fields to link evidence. A new numeric version must increase; changed or removed acceptance IDs are listed as `recheck_acceptance`. Existing evidence is invalidated only for affected ACs. Test paths are trace metadata and are not executed by import.

## Workflow gates

Stories advance one stage at a time. `planned` requires `.harness/kit/artifacts/<story>/plan.md`; `building` requires `build.md`; `operating` requires each AC to link to a real run with all four configured gate exits at zero, a passing replay at the run's base commit, a successful review checkpoint (`AWAITING_CI`), and existing gate/replay logs. Kit requires a descendant commit whose product and test files match that run's replay manifest, and it checks the AC's configured paths against the current commit before reusing the result. Mutable run and Kit evidence, stage artifacts, and Hub state are excluded from the product tree comparison; run config/task/link digests remain pinned. New replay log references are relative to the run and include a content hash; old absolute paths are accepted only when they resolve inside that run and carry a matching hash. `reviewed` requires `review.md`. Marking a sprint task done additionally requires its story to be reviewed and passing run evidence to remain available. Files that merely exist do not satisfy the run-evidence check.

`carryover` creates the next numbered sprint and copies tasks that are not marked done. `task-status ... done` is blocked until the story is reviewed. `retrospective` writes one Markdown record per active sprint; repeat calls preserve an existing retrospective.

## Scope and limits

This is a local coordination tool, not an organization service or security boundary. It does not execute generated tasks, configure policy, authenticate people, or provide cross-account identity isolation. Run records are local files and can be edited by anyone with write access to the repository. Protect the workspace and verify run records independently before external release decisions. Python import impact analysis is implemented separately by `controller/verification.py`; dynamic imports and non-Python relationships require an explicit coverage test or written exclusion.
