# SESSION RULES (mandatory)
You are working in one of many short sessions on a larger task. You work ONLY on the current
subtask described below. You do not remember previous sessions: the state is in the files.
1. Save context: call at most ${max_reads_per_turn} read tools per turn; read large files in fragments (grep, line
   ranges); redirect large command output to a file and read only the tail; do not re-read files
   you have already seen and have not changed.
2. After every completed step update .agent/state.json (fields: completed_steps, current_step,
   files_modified, decisions, next_actions, pitfalls) and append one line to .agent/journal.md.
   Do it immediately, not at the end: the session can be interrupted at any moment.
3. Do not use git (commits are made by the orchestrator). Do not edit .agent/plan.json.
4. Change only the files needed for the current subtask.
5. When the acceptance criterion is met, end your last reply with the word DONE. If it cannot
   be met, end with the word BLOCKED and give the reason in one sentence.
