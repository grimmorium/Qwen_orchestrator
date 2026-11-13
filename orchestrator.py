#!/usr/bin/env python3
"""
Qwen Code session orchestrator (Windows, Python 3.10+).

Usage:
  python orchestrator.py D:\\project --task-file task.md     # new task
  python orchestrator.py D:\\project                         # resume plan
  python orchestrator.py D:\\project --hard-limit 30000      # test the kill path

Idea: every subtask is a separate `qwen` session with a fresh context. State lives in
.agent/ and in git. The orchestrator measures context from the stream-json stream
(usage.input_tokens), kills the session once the threshold is exceeded and starts a short
emergency session that saves the state. The subtask status is determined by the orchestrator
(acceptance tests), not by the agent's own declaration.
"""
import argparse
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

HARD_LIMIT = 110_000        # hard context threshold; must stay below Qwen's compression threshold
DROP_RATIO = 0.85           # ctx dropping below this fraction of the previous value = compression
WALL = "40m"                # --max-wall-time of a single session (exceeding it = exit code 55)
MAX_SESSIONS_PER_TASK = 8
ACCEPT_TIMEOUT = 900        # s, time limit of the acceptance command
QWEN = shutil.which("qwen")

RULES = """# SESSION RULES (mandatory)
You are working in one of many short sessions on a larger task. You work ONLY on the current
subtask described below. You do not remember previous sessions: the state is in the files.
1. Save context: call at most 3 read tools per turn; read large files in fragments (grep, line
   ranges); redirect large command output to a file and read only the tail; do not re-read files
   you have already seen and have not changed.
2. After every completed step update .agent/state.json (fields: completed_steps, current_step,
   files_modified, decisions, next_actions, pitfalls) and append one line to .agent/journal.md.
   Do it immediately, not at the end: the session can be interrupted at any moment.
3. Do not use git (commits are made by the orchestrator). Do not edit .agent/plan.json.
4. Change only the files needed for the current subtask.
5. When the acceptance criterion is met, end your last reply with the word DONE. If it cannot
   be met, end with the word BLOCKED and give the reason in one sentence.
"""

PLAN_PROMPT = """You are a planner. Do NOT implement anything and do NOT change the project code.
Analyze the repository (read sparingly) and split the task into subtasks executed one after
another, each in a separate session with its own context (about 100k tokens, including reading code).

1) Write the file .agent/plan.json: a JSON array of objects with the fields:
   {"id": 1, "title": "short title", "goal": "concrete description of what to change and why",
    "files": ["paths"], "acceptance": "Windows shell command returning exit code 0 when the
    subtask is done (e.g. python -m pytest tests/test_x.py -q) or an empty string", "depends_on": []}
   Rules: a subtask = 1-3 files and one clear criterion; describe goals so that a session with no
   memory can understand them from the description alone; ids are consecutive integers starting from 1.
2) Write .agent/notes.md: architecture, conventions and decisions important for all subtasks (max 60 lines).
At the end reply with the word DONE.

TASK:
"""


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def sh(cmd, cwd, timeout=None):
    return subprocess.run(cmd, cwd=cwd, shell=True, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def git_commit(root, msg):
    sh("git add -A", root)
    sh(f'git commit -q -m "{msg}" --allow-empty', root)
    return sh("git rev-parse HEAD", root).stdout.strip()


def diff_stat(root, base):
    return sh(f"git diff --stat {base} HEAD", root).stdout.strip() or "(no changes)"


def read(path, default=""):
    return path.read_text(encoding="utf-8", errors="replace") if path.exists() else default


def tail_lines(path, n):
    return "\n".join(read(path).splitlines()[-n:])


def kill(p):
    subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)


# ---------------------------------------------------------------- qwen session

def run_session(root, prompt, tag):
    """Runs a single session. Returns dict(status, ctx, text).
    status: DONE | BLOCKED | KILLED | COMPACTED | TIMEOUT | ERROR | CRASHED"""
    ag = root / ".agent"
    (ag / "logs").mkdir(parents=True, exist_ok=True)
    # The prompt goes through a file: qwen is qwen.cmd, and cmd.exe mangles multi-line arguments.
    (ag / "session_prompt.md").write_text(prompt, encoding="utf-8")
    cmd = [QWEN, "--yolo", "-o", "stream-json", "--max-wall-time", WALL,
           "Read the file .agent/session_prompt.md and carry out the task described in it."]
    env = dict(os.environ, QWEN_CODE_SUPPRESS_YOLO_WARNING="1")
    out_log = open(ag / "logs" / f"{tag}.jsonl", "w", encoding="utf-8")
    err_log = open(ag / "logs" / f"{tag}.err", "w", encoding="utf-8")
    p = subprocess.Popen(cmd, cwd=root, env=env, stdout=subprocess.PIPE, stderr=err_log,
                         text=True, encoding="utf-8", errors="replace")
    ctx = prev = 0
    result = None
    status = None
    for line in p.stdout:
        out_log.write(line)
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        t = ev.get("type")
        if t == "assistant":
            n = (ev.get("message", {}).get("usage") or {}).get("input_tokens") or 0
            if n:
                if prev and n < prev * DROP_RATIO:
                    status = "COMPACTED"
                elif n >= HARD_LIMIT:
                    status = "KILLED"
                ctx = prev = n
                (ag / "ctx.txt").write_text(str(n))
                print(f"    [{tag}] ctx={n}", flush=True)
                if status:
                    kill(p)
                    break
        elif t == "result":
            result = ev
    p.wait()
    out_log.close()
    err_log.close()
    text = ""
    if status is None:
        if result is None:
            status = "CRASHED"
        elif result.get("is_error"):
            status = "TIMEOUT" if p.returncode == 55 else "ERROR"
        else:
            text = result.get("result") or ""
            status = "BLOCKED" if "BLOCKED" in text[-400:] else "DONE"
    return {"status": status, "ctx": ctx, "text": text}


# ---------------------------------------------------------------- plan

def load_plan(root):
    return json.loads(read(root / ".agent" / "plan.json"))


def save_plan(root, plan):
    (root / ".agent" / "plan.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")


def validate_plan(plan):
    if not isinstance(plan, list) or not plan:
        return "plan.json must be a non-empty array"
    ids = set()
    for t in plan:
        if not isinstance(t, dict):
            return "plan element is not an object"
        for k in ("id", "title", "goal", "files", "acceptance", "depends_on"):
            if k not in t:
                return f"missing field '{k}' in subtask {t.get('id')}"
        if t["id"] in ids:
            return f"duplicate id {t['id']}"
        ids.add(t["id"])
    for t in plan:
        if not set(t["depends_on"]) <= ids:
            return f"subtask {t['id']} depends on a non-existent id"
    return None


def make_plan(root, task_text):
    err = ""
    for n in range(1, 4):
        (root / ".agent" / "plan.json").unlink(missing_ok=True)
        prompt = PLAN_PROMPT + task_text
        if err:
            prompt += f"\n\nThe previous attempt produced an invalid plan file: {err}. Fix it."
        res = run_session(root, prompt, f"plan_{n}")
        log(f"planner: {res['status']} (ctx {res['ctx']})")
        try:
            plan = load_plan(root)
            err = validate_plan(plan)
        except Exception as e:  # missing file or bad JSON
            plan, err = None, f"cannot load: {e}"
        if not err:
            for t in plan:
                t.setdefault("status", "todo")
                t.setdefault("attempts", 0)
            save_plan(root, plan)
            git_commit(root, "plan")
            return plan
    sys.exit(f"The planner did not produce a valid plan: {err}")


def set_status(root, tid, status, note=""):
    plan = load_plan(root)
    for t in plan:
        if t["id"] == tid:
            t["status"] = status
            t["note"] = note
            t["attempts"] = t.get("attempts", 0) + 1
    save_plan(root, plan)


# ---------------------------------------------------------------- prompts

def build_prompt(root, task_text, task, mode, extra, base):
    ag = root / ".agent"
    plan = load_plan(root)
    overview = "\n".join(f"- [{t['status']}] {t['id']}: {t['title']}" for t in plan)
    parts = [RULES,
             f"## Whole task (general context)\n{task_text[:6000]}",
             f"## Plan\n{overview}",
             f"## CURRENT SUBTASK\n{json.dumps(task, ensure_ascii=False, indent=1)}",
             f"## Project knowledge (.agent/notes.md)\n{read(ag / 'notes.md', '(none)')}"]
    if mode == "work":
        parts.append("## Instructions\nStart by reading the files from the `files` field (sparingly), "
                     "then implement the subtask.")
    else:
        parts.append(f"## State from the previous session (.agent/state.json)\n{read(ag / 'state.json', '(none)')}")
        parts.append(f"## Journal tail\n{tail_lines(ag / 'journal.md', 40) or '(empty)'}")
        parts.append(f"## Changes since the start of the subtask (git diff --stat)\n{diff_stat(root, base)}")
        if mode == "resume":
            parts.append("## Instructions\nYou are RESUMING work after an interruption. Check the state of the files "
                         "from the change list, continue from next_actions and do not repeat completed steps.")
        elif mode == "fix":
            parts.append("## Instructions\nThe acceptance criterion did NOT pass. Fix the cause.\n"
                         f"Acceptance command output (tail):\n{extra}")
    return "\n\n".join(parts)


def handoff_prompt(root, task, base):
    ag = root / ".agent"
    return (f"The session on subtask {task['id']} ({task['title']}) was INTERRUPTED by the orchestrator "
            "(context limit). The last batch of operations may have been applied only partially.\n"
            "Do NOT write new code. Your task: reconstruct a reliable state of the work.\n"
            "1) Look at .agent/state.json, .agent/journal.md and the changes below.\n"
            "2) Check (reading in fragments) whether the edits in the changed files are complete and consistent.\n"
            "3) Write a correct .agent/state.json: completed_steps, current_step, files_modified, "
            "decisions, next_actions, pitfalls (including which edits are incomplete).\n"
            "End with the word DONE.\n\n"
            f"## Subtask\n{json.dumps(task, ensure_ascii=False)}\n\n"
            f"## state.json\n{read(ag / 'state.json', '(none)')}\n\n"
            f"## Journal tail\n{tail_lines(ag / 'journal.md', 40) or '(empty)'}\n\n"
            f"## git diff --stat\n{diff_stat(root, base)}\n")


# ---------------------------------------------------------------- subtask

def run_task(root, task_text, task):
    ag = root / ".agent"
    tid = task["id"]
    base = git_commit(root, f"base task {tid}")
    (ag / "state.json").unlink(missing_ok=True)
    mode, extra = "work", ""
    stalls = 0
    last_sha = base
    for n in range(1, MAX_SESSIONS_PER_TASK + 1):
        tag = f"t{tid}_s{n}"
        res = run_session(root, build_prompt(root, task_text, task, mode, extra, base), tag)
        sha = git_commit(root, f"task {tid} session {n} {res['status']}")
        changed = sh(f"git diff --stat {last_sha} {sha}", root).stdout.strip()
        last_sha = sha
        log(f"subtask {tid}, session {n}: {res['status']}, ctx={res['ctx']}, changes={'yes' if changed else 'no'}")

        st = res["status"]
        if st == "BLOCKED":
            set_status(root, tid, "blocked", res["text"][-300:])
            return False
        if st == "DONE":
            ok = True
            if task["acceptance"].strip():
                try:
                    r = sh(task["acceptance"], root, timeout=ACCEPT_TIMEOUT)
                    ok = r.returncode == 0
                    extra = (r.stdout + "\n" + r.stderr)[-4000:]
                except subprocess.TimeoutExpired:
                    ok, extra = False, "the acceptance command exceeded its time limit"
                log(f"acceptance: {'OK' if ok else 'FAILED'}")
            if ok:
                set_status(root, tid, "done")
                git_commit(root, f"task {tid} done")
                return True
            mode = "fix"
        else:
            if st in ("KILLED", "COMPACTED", "TIMEOUT"):
                h = run_session(root, handoff_prompt(root, task, base), f"{tag}_handoff")
                git_commit(root, f"task {tid} handoff {h['status']}")
            else:                       # ERROR / CRASHED: e.g. server unavailable
                log("session error; waiting 30 s (check llama-server and the logs in .agent/logs)")
                time.sleep(30)
            mode = "resume"

        stalls = 0 if changed else stalls + 1
        if stalls >= 2:
            set_status(root, tid, "blocked", "no progress in 2 consecutive sessions")
            log(f"subtask {tid}: no progress, stopping")
            return False
    set_status(root, tid, "blocked", f"exceeded {MAX_SESSIONS_PER_TASK} sessions")
    return False


# ---------------------------------------------------------------- main

def main():
    global HARD_LIMIT
    ap = argparse.ArgumentParser()
    ap.add_argument("root")
    ap.add_argument("--task-file")
    ap.add_argument("--hard-limit", type=int, default=HARD_LIMIT)
    a = ap.parse_args()
    HARD_LIMIT = a.hard_limit
    if not QWEN:
        sys.exit("Command 'qwen' not found in PATH")

    root = pathlib.Path(a.root).resolve()
    ag = root / ".agent"
    ag.mkdir(exist_ok=True)
    (ag / ".gitignore").write_text("logs/\nsession_prompt.md\nctx.txt\n", encoding="utf-8")
    if not (root / ".git").exists():
        sh("git init", root)

    if a.task_file:
        (ag / "task.md").write_text(read(pathlib.Path(a.task_file)), encoding="utf-8")
    task_text = read(ag / "task.md")
    if not task_text:
        sys.exit("No task description: provide --task-file")

    try:
        plan = load_plan(root)
        if validate_plan(plan):
            raise ValueError
        log("resuming existing plan")
    except Exception:
        log("creating plan")
        plan = make_plan(root, task_text)

    while True:
        plan = load_plan(root)
        done = {t["id"] for t in plan if t["status"] == "done"}
        todo = [t for t in plan if t["status"] == "todo" and set(t["depends_on"]) <= done]
        if not todo:
            break
        if not run_task(root, task_text, todo[0]):
            break

    plan = load_plan(root)
    log("SUMMARY")
    for t in plan:
        print(f"  [{t['status']:>7}] {t['id']}: {t['title']} {t.get('note', '')}")
    sys.exit(0 if all(t["status"] == "done" for t in plan) else 1)


if __name__ == "__main__":
    main()