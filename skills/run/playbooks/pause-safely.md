# pause-safely

1. Stop starting new steps; let the current command finish or cancel it through the controller.
2. Record the last verified state, the open failure, the next step and the command to resume.
3. Leave worktrees and logs in place for inspection.
4. Note any external call whose result is uncertain so it is not repeated blindly.
5. Confirm the record is written before reporting that work is paused.

Apply the task contract scope, approval, time limits and evidence rules first. Do not publish, push, merge, delete or write to external systems without explicit approval. Record actual commands and results; stop and report when a prerequisite is missing.
