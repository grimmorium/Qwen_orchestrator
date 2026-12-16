# Notes - token split display (PROMPT EVALUATION / TOKEN GENERATION + tok/s)

## What the tool is
Single-file orchestrator (`orchestrator.py`, ~684 lines, Python stdlib only, no pip deps) that runs
`qwen` CLI sessions per subtask and parses their `stream-json` stdout line by line. No test framework
existed; this feature adds stdlib `unittest` tests for the new pure helpers only (tests/test_usage.py).

## Token data source (verified against .agent/logs/plan_1.jsonl)
- assistant events carry `message.usage = {input_tokens, output_tokens, cache_read_input_tokens, total_tokens}`.
- `input_tokens` ~= full prompt size of that request (= context; the watchdog uses it as ctx),
  `output_tokens` = tokens generated in that turn. `total_tokens` == input + output.
- Many assistant events report all-zero usage -> skip them when summing (existing code guards with `if n:`).
- Events have NO timestamps -> tok/s must use wall time measured by the orchestrator around each session.

## Where tokens are shown today
- `run_session()`: prints `[tag] ctx=N` per turn; returns `{status, ctx, text}`.
- `make_plan()`: logs `planner: STATUS (ctx N)`. `run_task()`: one log line per work session.
  Handoff sessions currently produce no console output at all.
- Final SUMMARY and e-mail bodies contain no token information.

## Decisions for this feature
- Labels exactly `PROMPT EVALUATION` and `TOKEN GENERATION` (llama.cpp terminology); rates formatted
  `{x:.2f}` ("0.00" format), unit `tok/s`, via the new helper `fmt_rate(tokens, seconds)`.
- Prompt evaluation = sum of `input_tokens`; generation = sum of `output_tokens`, both over non-zero
  events only. `cache_read_input_tokens`/`total_tokens` ignored on purpose (input already includes the
  cached part; keeps prompt + gen == total).
- Rate basis: session wall time (Popen..wait), i.e. an average that includes tool execution - label it
  as such. `seconds <= 0` -> print `0.00`, never divide by zero.
- `run_session()` additionally returns `prompt`, `gen`, `seconds`; the watchdog/kill/COMPACTED logic and
  `ctx.txt` must stay behaviourally identical - accounting is purely additive.
- Run-wide totals: dict from `new_usage_totals()` threaded through make_plan/run_task; planner, work AND
  handoff sessions all count. Printed as `Tokens this run: ...` in SUMMARY and added to task_done/
  task_blocked/final e-mail bodies. Totals reset on every orchestrator start (no persistence) - intended.

## Conventions
- Console output goes through `log(msg)`; inside the run_session loop use `print(..., flush=True)`.
- Acceptance commands are Windows cmd.exe strings executed with cwd = project root via `sh()`; keep them
  simple and deterministic (py_compile / findstr / unittest).
- tests/test_usage.py must insert the repo root into sys.path itself so it runs directly:
  `python tests\test_usage.py`.
- The orchestrator commits everything (`git add -A`) after each session. `orchestrator.json` currently has
  the user's own uncommitted edits (hard_limit 320000 etc.) - leave them alone, never revert or reformat.
- `.agent/plan.json` and this file are tracked by git; only logs/, session_prompt.md and ctx.txt are ignored.

## Out of scope / non-goals
- No per-turn rate display (only the running `ctx=` line stays), no persistence across restarts,
  no config keys or orchestrator.json changes, no prompt template changes - the format is fixed by the request.