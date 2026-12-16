# Qwen Code Session Orchestrator

Runs a large coding task as a sequence of short, independent [Qwen Code](https://github.com/QwenLM/qwen-code)
(`qwen`) sessions, each with a fresh context. It is meant for a local model with a limited context window
(e.g. Qwen served by `llama-server`), where one long session would eventually overflow or get compressed.

## How it works

1. **Planning.** A planner session reads the repository and the task description and writes
   `.agent/plan.json` (a list of subtasks, each with a goal, files, an acceptance command and dependencies)
   and `.agent/notes.md` (architecture notes shared by all subtasks). The plan is validated; an invalid plan is
   retried up to `limits.planner_attempts` times.
2. **Execution.** Subtasks run one after another (respecting `depends_on`). Every subtask is one or more `qwen`
   sessions. The agent keeps its state in `.agent/state.json` and `.agent/journal.md`; the orchestrator makes all
   git commits.
3. **Context watchdog.** The orchestrator reads the `stream-json` output of `qwen` and tracks
   `usage.input_tokens`. If it reaches `context.hard_limit`, or drops sharply (Qwen compressed the context),
   the session is killed and a short *handoff* session reconstructs a reliable `state.json`. A new session then
   resumes the subtask from that state.
4. **Acceptance.** When the agent says `DONE`, the orchestrator runs the subtask's acceptance command itself. The
   subtask is `done` only if the command exits with code 0; otherwise a *fix* session gets the command's output.
   (The agent's own claim is never trusted.)
5. **Notifications.** Optionally the orchestrator e-mails you when the plan is ready, when a subtask finishes or
   gets blocked, when the whole run ends, and when it crashes.

## Requirements

- Windows (the process-tree kill uses `taskkill`; the prompts also assume a Windows shell for acceptance commands)
- Python 3.10+ (standard library only, no `pip install` needed)
- `git` in `PATH`
- `qwen` (Qwen Code CLI) in `PATH`, configured to talk to your model server
- For e-mail: an SMTP account (e.g. Gmail with an app password)

## Files

```
orchestrator.py        the program
orchestrator.json      default configuration (single source of truth - the code has no built-in defaults)
prompts/
  rules.md             session rules, prepended to every working session
  plan.md              planner prompt (the task text is appended after "TASK:")
  work.md              instructions for the first session of a subtask
  resume.md            instructions after an interruption / error
  fix.md               instructions after a failed acceptance command
  handoff.md           emergency session that saves the state after a kill
README.md              this file
```

## Quick start

```bat
:: 1. (optional) tune orchestrator.json and prompts\*.md
:: 2. new task:
python orchestrator.py D:\project --task-file task.md

:: 3. the same command without --task-file resumes an existing plan
python orchestrator.py D:\project
```

The project directory is created as a git repository (`git init`) if it is not one already, and a `.agent`
folder is created inside it.

## Command line

```
python orchestrator.py [root] [--task-file FILE] [--config FILE] [--hard-limit N]
                       [-m ADDRESS | --no-mail] [--test-mail]
```

| Option | Description |
|---|---|
| `root` | Project directory. Required, except with `--test-mail`. |
| `--task-file FILE` | Task description. Copied to `.agent/task.md`. Omit it to continue with the stored task. |
| `--config FILE` | Use this file instead of `orchestrator.json` next to the script as the base configuration. |
| `--hard-limit N` | Override `context.hard_limit` for this run. Handy for testing the kill/handoff path, e.g. `--hard-limit 30000`. Note that the planner's token budget in the prompt follows it (see below). |
| `-m`, `--mail ADDRESS` | Enable e-mail notifications and send them to `ADDRESS` (overrides `notify.enabled` and `notify.to`). |
| `--no-mail` | Disable e-mail notifications for this run, whatever the config says. |
| `--test-mail` | Send a test message using the current SMTP settings and exit (no `root` needed). |

Examples:

```bat
:: new task with e-mail reports
python orchestrator.py D:\project --task-file task.md -m me@example.com

:: resume, but without any mail
python orchestrator.py D:\project --no-mail

:: test the kill + handoff + resume path with a tiny context limit
python orchestrator.py D:\project --task-file task.md --hard-limit 30000

:: use a different base config (e.g. for another model)
python orchestrator.py D:\project --config D:\configs\qwen-small.json

:: check the SMTP setup
python orchestrator.py --test-mail -m me@example.com
```

## Configuration

### Where settings come from

From lowest to highest priority:

1. `orchestrator.json` next to `orchestrator.py` (or the file given with `--config`)
2. `<project>\.agent\config.json` - optional, per-project; **merged key by key** into the base file, so it only
   needs to contain the values that differ
3. Command-line options (`--hard-limit`, `-m`, `--no-mail`)

The base file must contain every key listed below; there are no defaults hidden in the code. The configuration is
validated at startup (types, ranges, commit templates, event names), and a clear error is printed if something is
wrong. A UTF-8 BOM in the JSON files is tolerated.

Per-project override example (`D:\project\.agent\config.json`):

```json
{
  "context": { "hard_limit": 100000 },
  "limits":  { "max_sessions_per_task": 30 }
}
```

> `.agent/config.json` is committed to the project's git repository together with the rest of `.agent`
> (only `logs/`, `session_prompt.md` and `ctx.txt` are ignored). **Never put passwords in it** - SMTP credentials
> come exclusively from environment variables.

### Reference

#### `context` - context-window watchdog

| Key | Default | Description |
|---|---|---|
| `hard_limit` | `140000` | Context size in tokens (`usage.input_tokens`) at which a session is killed. Must stay **below Qwen's own compression threshold**, otherwise Qwen compresses first and the orchestrator only sees the context shrink. |
| `drop_ratio` | `0.85` | If the context falls below this fraction of its previous value, the orchestrator concludes that Qwen compressed it and treats the session as `COMPACTED` (kill + handoff). Lower = less sensitive. Must be between 0 and 1. |

#### `qwen` - session settings

| Key | Default | Description |
|---|---|---|
| `wall_time` | `"90m"` | Passed to `qwen --max-wall-time`. A session that exceeds it ends with exit code 55, which the orchestrator reports as `TIMEOUT` (followed by a handoff). |

#### `limits` - retries and timeouts

| Key | Default | Description |
|---|---|---|
| `max_sessions_per_task` | `20` | Maximum number of working sessions for one subtask. When exceeded, the subtask becomes `blocked`. |
| `planner_attempts` | `3` | How many times the planner is run until it produces a valid `plan.json`. After the last failed attempt the orchestrator stops. |
| `stall_sessions` | `2` | A subtask is `blocked` after this many consecutive sessions that changed nothing in git ("no progress"). |
| `acceptance_timeout_s` | `900` | Time limit (seconds) of a subtask's acceptance command. Exceeding it counts as a failed acceptance. |

#### `prompts` - prompt templates and the numbers inside them

| Key | Default | Description |
|---|---|---|
| `dir` | `"prompts"` | Directory with the `*.md` templates. A relative path is resolved against the directory of `orchestrator.py`; an absolute path is used as is. |
| `max_reads_per_turn` | `3` | Fills `${max_reads_per_turn}` ("call at most N read tools per turn"). |
| `session_budget_ratio` | `0.72` | The planner is told to size subtasks to about `hard_limit x ratio` tokens. Rendered as `${session_budget}` rounded to 10k (or to 1k for budgets under 50k). With `140000 x 0.72` this gives `100k`; with `--hard-limit 30000` it gives `22k`. Between 0 and 1. |
| `subtask_files` | `"1-3"` | Fills `${subtask_files}` ("a subtask = 1-3 files"). A string, so ranges are fine. |
| `notes_max_lines` | `60` | Fills `${notes_max_lines}` (maximum length of `.agent/notes.md`). |

#### `commits` - git commit message templates

Commits are made by the orchestrator, never by the agent. Templates use Python `str.format` fields:

| Key | Default | Fields | Made when |
|---|---|---|---|
| `plan` | `plan` | - | the plan has been created and saved |
| `base` | `base task {tid}` | `tid` | before the first session of a subtask (the baseline for `git diff --stat`) |
| `session` | `task {tid} session {n} {status}` | `tid`, `n`, `status` | after every working session |
| `done` | `task {tid} done` | `tid` | the acceptance criterion passed |
| `handoff` | `task {tid} handoff {status}` | `tid`, `status` | after a handoff session |

`tid` is the subtask id, `n` the session number within the subtask, `status` the session result
(`DONE`, `BLOCKED`, `KILLED`, `COMPACTED`, `TIMEOUT`, `ERROR`, `CRASHED`). Quotes and other special characters are
safe: git is invoked without a shell. Unknown fields are rejected at startup.

#### `notify` - e-mail notifications

| Key | Default | Description |
|---|---|---|
| `enabled` | `false` | Master switch. `-m ADDRESS` turns it on, `--no-mail` turns it off for one run. |
| `to` | `""` | Recipient address. |
| `smtp_host` | `"smtp.gmail.com"` | SMTP server. |
| `smtp_port` | `587` | `587` = STARTTLS (as in `agent.py`), `465` = implicit TLS (`SMTP_SSL`). |
| `timeout_s` | `20` | Network timeout for sending. Kept short on purpose: a hanging SMTP server must not stall a run that lasts hours. |
| `subject_prefix` | `"[orchestrator]"` | Prepended to every subject, handy for mail filters. |
| `events` | all five | Which events send mail (see below). Remove entries to silence them. |

## Prompt templates

All text sent to the model lives in `prompts/*.md` and can be edited without touching the code. Templates use
Python's [`string.Template`](https://docs.python.org/3/library/string.html#template-strings) syntax:
`${name}` is replaced by a value; a literal dollar sign must be written `$$`. Curly braces are **not** special, so
JSON examples (as in `plan.md`) can be written verbatim.

| File | Used for | Notes |
|---|---|---|
| `rules.md` | Start of every working prompt | |
| `plan.md` | Planner session | The task text is appended after the template, so it should end with `TASK:` and a newline. |
| `work.md` | First session of a subtask | Inserted under `## Instructions`. |
| `resume.md` | After a kill / timeout / error | Inserted under `## Instructions`. |
| `fix.md` | After a failed acceptance command | Inserted under `## Instructions`. |
| `handoff.md` | Emergency state-saving session | Gets the subtask, `state.json`, journal tail and diff. |

The prompts of working sessions are assembled as: rules, whole task (first 6000 characters), plan overview,
current subtask, `.agent/notes.md`, then (for `resume`/`fix`) the previous state, journal tail and
`git diff --stat`, and finally the mode instructions.

Available placeholders:

| Placeholder | Available in | Value |
|---|---|---|
| `${hard_limit}` | all | `context.hard_limit` |
| `${session_budget}` | all | `hard_limit x prompts.session_budget_ratio`, e.g. `100k` |
| `${max_reads_per_turn}` | all | `prompts.max_reads_per_turn` |
| `${subtask_files}` | all | `prompts.subtask_files` |
| `${notes_max_lines}` | all | `prompts.notes_max_lines` |
| `${acceptance_output}` | all (meaningful in `fix.md`) | tail (4000 characters) of the failed acceptance command's output |
| `${task_id}`, `${task_title}` | `handoff.md` | id and title of the interrupted subtask |
| `${task_json}` | `handoff.md` | the subtask as compact JSON |
| `${state}` | `handoff.md` | contents of `.agent/state.json` (or `(none)`) |
| `${journal_tail}` | `handoff.md` | last 40 lines of `.agent/journal.md` |
| `${diff_stat}` | `handoff.md` | `git diff --stat` since the start of the subtask |

At startup every template is rendered once, so an unknown placeholder or a stray `$` is reported immediately
instead of hours into a run.

To use a different set of prompts (e.g. for another model or language) copy the folder and point `prompts.dir`
at it, either in `--config` or in `<project>\.agent\config.json`.

## E-mail notifications

### Setup

1. Create SMTP credentials. For Gmail: enable 2-step verification, then create an **app password**
   (Google Account -> Security -> App passwords). Use the app password, not your normal one.
2. Provide the credentials through environment variables (they are deliberately not part of the config file):

   ```bat
   :: cmd.exe - current window only
   set SMTP_USER=you@gmail.com
   set SMTP_PASS=abcdefghijklmnop

   :: PowerShell - current window only
   $env:SMTP_USER = "you@gmail.com"
   $env:SMTP_PASS = "abcdefghijklmnop"

   :: permanent (new terminals only)
   setx SMTP_USER "you@gmail.com"
   setx SMTP_PASS "abcdefghijklmnop"
   ```
   `SMTP_USER` is also used as the `From` address.
3. Set the recipient and enable notifications, either in the config (`notify.enabled`, `notify.to`) or per run
   with `-m me@example.com`.
4. Verify: `python orchestrator.py --test-mail -m me@example.com`. It prints the reason if sending fails.

At the start of every run the orchestrator logs whether notifications are active, and warns if credentials or the
recipient are missing.

### Events

| Event | When | Content |
|---|---|---|
| `plan` | A **new** plan was created (not sent when an existing plan is resumed) | list of subtasks |
| `task_done` | A subtask passed its acceptance criterion | subtask, sessions used, progress, `git diff --stat` of the subtask |
| `task_blocked` | A subtask became `blocked` (agent said BLOCKED, no progress, or too many sessions) | as above plus the reason and how to retry |
| `final` | The run ended (all done, or stopped because of a blocked subtask) | summary of every subtask |
| `crash` | Fatal error with a message (e.g. planner failed, no task), unhandled exception, or Ctrl+C | the error / traceback |

Every mail also contains the project name and path, the elapsed time and the overall progress
(`3/7 subtasks done`). Prompts and logs are never sent.

Intermediate session events (`KILLED`, `COMPACTED`, handoffs) are deliberately **not** mailed - they are routine
and would be noise.

### Failure behaviour

Sending is *best effort*: any SMTP problem (wrong password, no network, timeout) is logged as
`[mail] could not send ...` and the orchestrator carries on. A mail problem can never stop or fail a run.
Crashes that kill the process outright (power loss, `taskkill` of the orchestrator itself) cannot be reported.

## Session statuses

| Status | Meaning | Orchestrator reaction |
|---|---|---|
| `DONE` | Agent finished and did not say BLOCKED | Run acceptance; on failure a `fix` session |
| `BLOCKED` | The last 400 characters of the reply contain `BLOCKED` | Subtask `blocked`, run stops |
| `KILLED` | Context reached `hard_limit` | Handoff session, then `resume` |
| `COMPACTED` | Context dropped below `drop_ratio` x previous value | Handoff session, then `resume` |
| `TIMEOUT` | `--max-wall-time` exceeded (exit code 55) | Handoff session, then `resume` |
| `ERROR` / `CRASHED` | `qwen` failed or produced no result (e.g. model server down) | Wait 30 s, then `resume` |

## Token statistics

The orchestrator parses the `stream-json` output of every session and splits token usage into two
categories (llama.cpp terminology):

- **PROMPT EVALUATION** - sum of `usage.input_tokens`, i.e. everything that was fed to the model as prompt/context.
- **TOKEN GENERATION** - sum of `usage.output_tokens`, i.e. what the model generated in reply.

Every session log line (planner, work and handoff) ends with both totals plus an average rate over the
wall time the session took, printed in `0.00` format:

```
... | PROMPT EVALUATION: 123456 tok @ 87.42 tok/s | TOKEN GENERATION: 2345 tok @ 9.87 tok/s
```

At the end of a run, the SUMMARY repeats these numbers as run-wide totals (planner, work and handoff
sessions all count):

```
Tokens this run: PROMPT EVALUATION 1234567 tok @ 90.13 tok/s | TOKEN GENERATION 23456 tok @ 10.02 tok/s (avg over session wall time)
```

The `task_done`, `task_blocked` and `final` e-mails carry the same run-to-date numbers:

```
Prompt evaluation: 1234567 tok (90.13 tok/s avg)
Token generation: 23456 tok (10.02 tok/s avg)
```

Notes:

- The rates are averages over the measured wall time, so they include tool execution and model-server
  pauses - treat them as a rough throughput indicator rather than pure inference speed.
- Stream events that report zero usage are skipped when summing.
- Totals live in memory only and reset every time the orchestrator starts; nothing is persisted between runs.

## What is written to the project

```
<project>\.agent\
  task.md            copy of the task description
  plan.json          the plan with per-subtask status (todo | done | blocked), attempts and note
  notes.md           architecture notes written by the planner
  state.json         the current agent state (reset at the start of every subtask)
  journal.md         one line per completed step, written by the agent
  config.json        optional per-project configuration override (you create it)
  .gitignore         ignores logs/, session_prompt.md, ctx.txt
  logs\<tag>.jsonl   raw stream-json of every session   (git-ignored)
  logs\<tag>.err     stderr of every session            (git-ignored)
  session_prompt.md  the prompt of the current session  (git-ignored)
  ctx.txt            last measured context size         (git-ignored)
```

## Resuming and retrying

- Running the orchestrator again on the same project **resumes** the existing plan: `done` subtasks are skipped and
  the next `todo` subtask whose dependencies are done is started.
- A `blocked` subtask stays blocked. To retry it, fix the cause (or edit the subtask's `goal` in
  `.agent/plan.json`), set its `"status"` back to `"todo"`, and start the orchestrator again.
- To plan from scratch, delete `.agent/plan.json` (and, if you like, reset the repository to the `plan` commit).

## Exit codes

| Code | Meaning |
|---|---|
| `0` | All subtasks are `done` |
| `1` | The run ended with `blocked` or unstarted subtasks |
| other / message | Fatal error (invalid config, `qwen` not found, planner failed, ...) - the message is printed to stderr |

## Troubleshooting

- **`Command 'qwen' not found in PATH`** - install Qwen Code or fix `PATH`; open a new terminal afterwards.
- **`Config error: missing key ...`** - your config file lacks a required key. Compare with the reference above;
  there are no built-in defaults.
- **`Prompt template ...: unknown placeholder`** - a `${...}` in a template is misspelled, or a literal `$` needs
  to be written as `$$`.
- **Sessions are killed again and again** - `context.hard_limit` is too high for the model's real window, or the
  subtasks are too big. Lower `hard_limit` (the planner then sizes subtasks smaller automatically via
  `session_budget_ratio`) or `prompts.subtask_files`.
- **Constant `COMPACTED`** - `hard_limit` is above Qwen's own compression threshold; lower it.
- **`no progress in N consecutive sessions`** - the agent is not changing any files. Read
  `.agent/logs/<tag>.jsonl` and `.agent/journal.md`.
- **No mails arrive** - run `--test-mail`; check `SMTP_USER`/`SMTP_PASS` (open a new terminal after `setx`),
  the app password, and the spam folder. The orchestrator log shows `[mail] ...` lines for every attempt.
