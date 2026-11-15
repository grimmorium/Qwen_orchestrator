The session on subtask ${task_id} (${task_title}) was INTERRUPTED by the orchestrator (context limit). The last batch of operations may have been applied only partially.
Do NOT write new code. Your task: reconstruct a reliable state of the work.
1) Look at .agent/state.json, .agent/journal.md and the changes below.
2) Check (reading in fragments) whether the edits in the changed files are complete and consistent.
3) Write a correct .agent/state.json: completed_steps, current_step, files_modified, decisions, next_actions, pitfalls (including which edits are incomplete).
End with the word DONE.

## Subtask
${task_json}

## state.json
${state}

## Journal tail
${journal_tail}

## git diff --stat
${diff_stat}
