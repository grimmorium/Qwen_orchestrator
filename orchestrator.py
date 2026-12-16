#!/usr/bin/env python3
"""
Qwen Code session orchestrator (Windows, Python 3.10+).

Usage:
  python orchestrator.py D:\\project --task-file task.md     # new task
  python orchestrator.py D:\\project                         # resume plan
  python orchestrator.py D:\\project --hard-limit 30000      # test the kill path
  python orchestrator.py D:\\project -m me@example.com       # + e-mail progress reports
  python orchestrator.py --test-mail -m me@example.com       # check SMTP settings and exit

Idea: every subtask is a separate `qwen` session with a fresh context. State lives in
.agent/ and in git. The orchestrator measures context from the stream-json stream
(usage.input_tokens), kills the session once the threshold is exceeded and starts a short
emergency session that saves the state. The subtask status is determined by the orchestrator
(acceptance tests), not by the agent's own declaration.

Configuration: orchestrator.json (next to this script), optionally overridden per project by
<project>/.agent/config.json and by command-line options. Prompts live in prompts/*.md.
See README.md for the full description.
"""
import argparse
import json
import os
import pathlib
import shutil
import smtplib
import string
import subprocess
import sys
import time
import traceback
from collections import Counter
from email.message import EmailMessage

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
DEFAULT_CONFIG = SCRIPT_DIR / "orchestrator.json"
QWEN = shutil.which("qwen")
START = time.time()

NOTIFY_EVENTS = ("plan", "task_done", "task_blocked", "final", "crash")
PROMPT_NAMES = ("rules", "plan", "work", "resume", "fix", "handoff")

# Every placeholder a prompt template may use (${name}). Used to validate templates at startup.
PROMPT_VARS = ("hard_limit", "session_budget", "max_reads_per_turn", "subtask_files",
               "notes_max_lines", "task_id", "task_title", "task_json", "state",
               "journal_tail", "diff_stat", "acceptance_output")

# Required config keys (the config file is the single source of truth - no defaults in code).
REQUIRED_KEYS = {
    "context": ("hard_limit", "drop_ratio"),
    "qwen": ("wall_time",),
    "limits": ("max_sessions_per_task", "planner_attempts", "stall_sessions", "acceptance_timeout_s"),
    "prompts": ("dir", "max_reads_per_turn", "session_budget_ratio", "subtask_files", "notes_max_lines"),
    "commits": ("plan", "base", "session", "done", "handoff"),
    "notify": ("enabled", "to", "smtp_host", "smtp_port", "timeout_s", "subject_prefix", "events"),
}

# Fields available in each commit message template (used to validate the templates).
COMMIT_FIELDS = {
    "plan": {},
    "base": {"tid": 1},
    "session": {"tid": 1, "n": 1, "status": "DONE"},
    "done": {"tid": 1},
    "handoff": {"tid": 1, "status": "DONE"},
}


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def sh(cmd, cwd, timeout=None):
    return subprocess.run(cmd, cwd=cwd, shell=True, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def git(root, *args):
    """Runs git without a shell, so commit messages from the config need no quoting."""
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


def git_commit(root, msg):
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", msg, "--allow-empty")
    return git(root, "rev-parse", "HEAD").stdout.strip()


def diff_stat(root, base):
    return sh(f"git diff --stat {base} HEAD", root).stdout.strip() or "(no changes)"


def read(path, default=""):
    return path.read_text(encoding="utf-8", errors="replace") if path.exists() else default


def tail_lines(path, n):
    return "\n".join(read(path).splitlines()[-n:])


def kill(p):
    subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)


# ---------------------------------------------------------------- config

def load_json(path):
    try:
        # utf-8-sig: tolerate a BOM added by some Windows editors
        return json.loads(pathlib.Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        sys.exit(f"Cannot load config file {path}: {exc}")


def deep_merge(base, override):
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def validate_config(cfg):
    for section, keys in REQUIRED_KEYS.items():
        if not isinstance(cfg.get(section), dict):
            sys.exit(f"Config error: missing section '{section}'")
        for k in keys:
            if k not in cfg[section]:
                sys.exit(f"Config error: missing key '{section}.{k}'")

    def num(path, v, lo=None, hi=None, integer=False):
        ok = isinstance(v, (int, float)) and not isinstance(v, bool)
        if integer:
            ok = ok and isinstance(v, int)
        if ok and lo is not None:
            ok = v > lo if lo == 0 and not integer else v >= lo
        if ok and hi is not None:
            ok = v <= hi
        if not ok:
            sys.exit(f"Config error: '{path}' has an invalid value: {v!r}")

    c, lim, p, n = cfg["context"], cfg["limits"], cfg["prompts"], cfg["notify"]
    num("context.hard_limit", c["hard_limit"], 1, integer=True)
    if not (isinstance(c["drop_ratio"], (int, float)) and 0 < c["drop_ratio"] < 1):
        sys.exit(f"Config error: 'context.drop_ratio' must be between 0 and 1: {c['drop_ratio']!r}")
    for k in ("max_sessions_per_task", "planner_attempts", "stall_sessions"):
        num(f"limits.{k}", lim[k], 1, integer=True)
    num("limits.acceptance_timeout_s", lim["acceptance_timeout_s"], 0)
    num("prompts.max_reads_per_turn", p["max_reads_per_turn"], 1, integer=True)
    num("prompts.notes_max_lines", p["notes_max_lines"], 1, integer=True)
    num("prompts.session_budget_ratio", p["session_budget_ratio"], 0, 1)
    if not isinstance(cfg["qwen"]["wall_time"], str) or not cfg["qwen"]["wall_time"]:
        sys.exit("Config error: 'qwen.wall_time' must be a non-empty string, e.g. \"90m\"")
    for key, fields in COMMIT_FIELDS.items():
        try:
            cfg["commits"][key].format(**fields)
        except (KeyError, IndexError, ValueError, AttributeError) as exc:
            sys.exit(f"Config error: commits.{key} is not a valid template "
                     f"(allowed fields: {', '.join(fields) or 'none'}): {exc!r}")
    num("notify.smtp_port", n["smtp_port"], 1, integer=True)
    num("notify.timeout_s", n["timeout_s"], 0)
    if not isinstance(n["events"], list) or not set(n["events"]) <= set(NOTIFY_EVENTS):
        sys.exit(f"Config error: 'notify.events' must be a list drawn from {list(NOTIFY_EVENTS)}")


def load_config(root, explicit):
    """Base file (--config or orchestrator.json next to the script) + <root>/.agent/config.json."""
    base_path = pathlib.Path(explicit) if explicit else DEFAULT_CONFIG
    if not base_path.exists():
        sys.exit(f"Config file not found: {base_path}")
    cfg = load_json(base_path)
    if root is not None:
        project_cfg = root / ".agent" / "config.json"
        if project_cfg.exists():
            cfg = deep_merge(cfg, load_json(project_cfg))
            log(f"project config applied: {project_cfg}")
    validate_config(cfg)
    return cfg


def commit_msg(cfg, key, **fields):
    return cfg["commits"][key].format(**fields)


# ---------------------------------------------------------------- prompt templates

def fmt_tokens(tokens):
    """100800 -> '100k' (nearest 10k for large budgets, nearest 1k for small ones)."""
    step = 10_000 if tokens >= 50_000 else 1_000
    return f"{max(1, round(tokens / step) * step // 1000)}k"


def fmt_rate(tokens, seconds):
    """Average tokens per second in '0.00' format; never divides by zero."""
    if seconds <= 0:
        return "0.00"
    return f"{tokens / seconds:.2f}"


def fmt_usage(res):
    """Shared one-line token split for console output (planner, work and handoff sessions)."""
    return (f"PROMPT EVALUATION: {res['prompt']} tok @ "
            f"{fmt_rate(res['prompt'], res['seconds'])} tok/s | "
            f"TOKEN GENERATION: {res['gen']} tok @ "
            f"{fmt_rate(res['gen'], res['seconds'])} tok/s")


def new_usage_totals():
    """Run-wide token accumulator: prompt-evaluated, generated tokens and wall time."""
    return {"prompt": 0, "gen": 0, "seconds": 0.0}


def add_usage(totals, res):
    """Add one session's token stats (prompt/gen/wall seconds) into the run-wide totals."""
    totals["prompt"] += res["prompt"]
    totals["gen"] += res["gen"]
    totals["seconds"] += res["seconds"]


def common_vars(cfg):
    p, hard_limit = cfg["prompts"], cfg["context"]["hard_limit"]
    return {
        "hard_limit": hard_limit,
        # planning budget per subtask derives from the hard limit, not from a separate magic number
        "session_budget": fmt_tokens(hard_limit * p["session_budget_ratio"]),
        "max_reads_per_turn": p["max_reads_per_turn"],
        "subtask_files": p["subtask_files"],
        "notes_max_lines": p["notes_max_lines"],
    }


def prompts_dir(cfg):
    d = pathlib.Path(cfg["prompts"]["dir"])
    return d if d.is_absolute() else SCRIPT_DIR / d


def load_prompt(cfg, name, **extra):
    path = prompts_dir(cfg) / f"{name}.md"
    if not path.exists():
        sys.exit(f"Prompt template not found: {path}")
    template = string.Template(path.read_text(encoding="utf-8-sig"))
    try:
        return template.substitute({**common_vars(cfg), **extra})
    except KeyError as exc:
        sys.exit(f"Prompt template {path}: unknown placeholder ${{{exc.args[0]}}} "
                 f"(allowed: {', '.join(PROMPT_VARS)})")
    except ValueError as exc:
        sys.exit(f"Prompt template {path}: {exc} (write a literal $ as $$)")


def check_prompts(cfg):
    """Render every template once at startup so a typo fails now, not hours into a run."""
    dummy = {k: "" for k in PROMPT_VARS}
    for name in PROMPT_NAMES:
        load_prompt(cfg, name, **dummy)


# ---------------------------------------------------------------- e-mail notifications

def send_mail(cfg, subject, body):
    """Sends one message through SMTP. Raises on any problem (used directly by --test-mail)."""
    n = cfg["notify"]
    user, pwd = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASS")
    
    if not (user and pwd):
        raise RuntimeError("environment variables SMTP_USER / SMTP_PASS are not set")
    if not n["to"]:
        raise RuntimeError("no recipient: set notify.to in the config or use -m/--mail ADDRESS")
    msg = EmailMessage()
    msg["From"] = user
    msg["To"] = n["to"]
    msg["Subject"] = f"{n['subject_prefix']} {subject}".strip()
    msg.set_content(body)
    host, port, timeout = n["smtp_host"], int(n["smtp_port"]), n["timeout_s"]
    
    print(host)
    print(port)
    print(timeout)
    
    if port == 465:                       # implicit TLS
        with smtplib.SMTP_SSL(host, port, timeout=timeout,local_hostname="localhost") as server:
            server.login(user, pwd)
            server.send_message(msg)
    else:                                 # STARTTLS (587), as in agent.py
        with smtplib.SMTP(host, port, timeout=timeout,local_hostname="localhost") as server:
            server.starttls()
            server.login(user, pwd)
            server.send_message(msg)


def notify(cfg, event, subject, body):
    """Best effort: a failed mail is logged and never interrupts the orchestrator."""
    n = cfg["notify"]
    if not n["enabled"] or event not in n["events"]:
        return
    try:
        send_mail(cfg, subject, body)
        log(f"[mail] sent ({event}) to {n['to']}")
    except Exception as exc:  # noqa: BLE001
        log(f"[mail] could not send ({event}): {exc}")


def check_notify_ready(cfg):
    n = cfg["notify"]
    if not n["enabled"]:
        return
    if not (os.environ.get("SMTP_USER") and os.environ.get("SMTP_PASS")):
        log("[mail] WARNING: notifications are enabled but SMTP_USER / SMTP_PASS are not set - "
            "no mail will be sent")
    elif not n["to"]:
        log("[mail] WARNING: notifications are enabled but there is no recipient (notify.to / -m)")
    else:
        log(f"[mail] notifications enabled -> {n['to']} (events: {', '.join(n['events'])})")


def elapsed():
    h, m = divmod(int((time.time() - START) // 60), 60)
    return f"{h}h {m:02d}m"


def safe_plan(root):
    try:
        return load_plan(root)
    except Exception:  # noqa: BLE001 - missing file or bad JSON
        return []


def mail_header(root):
    plan = safe_plan(root)
    lines = [f"Project:  {root.name} ({root})", f"Elapsed:  {elapsed()}"]
    if plan:
        done = sum(1 for t in plan if t.get("status") == "done")
        lines.append(f"Progress: {done}/{len(plan)} subtasks done")
    return "\n".join(lines)


def plan_lines(plan):
    return [f"[{t.get('status', '?'):>7}] {t['id']}: {t['title']} {t.get('note', '')}".rstrip()
            for t in plan]


# ---------------------------------------------------------------- qwen session

def run_session(cfg, root, prompt, tag):
    """Runs a single session. Returns dict(status, ctx, text, prompt, gen, seconds).
    status: DONE | BLOCKED | KILLED | COMPACTED | TIMEOUT | ERROR | CRASHED"""
    hard_limit = cfg["context"]["hard_limit"]
    drop_ratio = cfg["context"]["drop_ratio"]
    ag = root / ".agent"
    (ag / "logs").mkdir(parents=True, exist_ok=True)
    # The prompt goes through a file: qwen is qwen.cmd, and cmd.exe mangles multi-line arguments.
    (ag / "session_prompt.md").write_text(prompt, encoding="utf-8")
    cmd = [QWEN, "--yolo", "-o", "stream-json", "--max-wall-time", cfg["qwen"]["wall_time"],
           "Read the file .agent/session_prompt.md and carry out the task described in it."]
    env = dict(os.environ, QWEN_CODE_SUPPRESS_YOLO_WARNING="1")
    out_log = open(ag / "logs" / f"{tag}.jsonl", "w", encoding="utf-8")
    err_log = open(ag / "logs" / f"{tag}.err", "w", encoding="utf-8")
    t0 = time.time()
    p = subprocess.Popen(cmd, cwd=root, env=env, stdout=subprocess.PIPE, stderr=err_log,
                         text=True, encoding="utf-8", errors="replace")
    ctx = prev = 0
    prompt = gen = 0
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
            usage = ev.get("message", {}).get("usage") or {}
            n = usage.get("input_tokens") or 0
            g = usage.get("output_tokens") or 0
            # many assistant events report all-zero usage; count only real ones
            if n or g:
                prompt += n
                gen += g
            if n:
                if prev and n < prev * drop_ratio:
                    status = "COMPACTED"
                elif n >= hard_limit:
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
    elapsed = time.time() - t0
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
    return {"status": status, "ctx": ctx, "text": text,
            "prompt": prompt, "gen": gen, "seconds": elapsed}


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


def make_plan(cfg, root, task_text, totals):
    err = ""
    for n in range(1, cfg["limits"]["planner_attempts"] + 1):
        (root / ".agent" / "plan.json").unlink(missing_ok=True)
        prompt = load_prompt(cfg, "plan") + task_text
        if err:
            prompt += f"\n\nThe previous attempt produced an invalid plan file: {err}. Fix it."
        res = run_session(cfg, root, prompt, f"plan_{n}")
        add_usage(totals, res)
        log(f"planner: {res['status']} (ctx {res['ctx']}) | {fmt_usage(res)}")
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
            git_commit(root, commit_msg(cfg, "plan"))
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

def build_prompt(cfg, root, task_text, task, mode, extra, base):
    ag = root / ".agent"
    plan = load_plan(root)
    overview = "\n".join(f"- [{t['status']}] {t['id']}: {t['title']}" for t in plan)
    parts = [load_prompt(cfg, "rules"),
             f"## Whole task (general context)\n{task_text[:6000]}",
             f"## Plan\n{overview}",
             f"## CURRENT SUBTASK\n{json.dumps(task, ensure_ascii=False, indent=1)}",
             f"## Project knowledge (.agent/notes.md)\n{read(ag / 'notes.md', '(none)')}"]
    if mode != "work":
        parts.append(f"## State from the previous session (.agent/state.json)\n{read(ag / 'state.json', '(none)')}")
        parts.append(f"## Journal tail\n{tail_lines(ag / 'journal.md', 40) or '(empty)'}")
        parts.append(f"## Changes since the start of the subtask (git diff --stat)\n{diff_stat(root, base)}")
    # mode is one of: work | resume | fix  (prompts/<mode>.md)
    instructions = load_prompt(cfg, mode, acceptance_output=extra).strip()
    parts.append(f"## Instructions\n{instructions}")
    return "\n\n".join(parts)


def handoff_prompt(cfg, root, task, base):
    ag = root / ".agent"
    return load_prompt(
        cfg, "handoff",
        task_id=task["id"],
        task_title=task["title"],
        task_json=json.dumps(task, ensure_ascii=False),
        state=read(ag / "state.json", "(none)"),
        journal_tail=tail_lines(ag / "journal.md", 40) or "(empty)",
        diff_stat=diff_stat(root, base))


# ---------------------------------------------------------------- subtask

def finish_task(cfg, root, task, status, note, sessions, base, totals):
    """Records the final status of a subtask (done | blocked) and sends the e-mail."""
    tid = task["id"]
    set_status(root, tid, status, note)
    if status == "done":
        git_commit(root, commit_msg(cfg, "done", tid=tid))
    plan = load_plan(root)
    done = sum(1 for t in plan if t["status"] == "done")
    if status == "done":
        subject = f"{root.name}: subtask {tid} done ({done}/{len(plan)})"
    else:
        subject = f"{root.name}: subtask {tid} BLOCKED ({done}/{len(plan)} done)"
    lines = [mail_header(root), "",
             f"Subtask {tid}: {task['title']}",
             f"Status:   {status}",
             f"Sessions: {sessions}"]
    if note:
        lines.append(f"Reason:   {note}")
    lines += [f"Prompt evaluation: {totals['prompt']} tok "
              f"({fmt_rate(totals['prompt'], totals['seconds'])} tok/s avg)",
              f"Token generation: {totals['gen']} tok "
              f"({fmt_rate(totals['gen'], totals['seconds'])} tok/s avg)"]
    lines += ["", "Changes in this subtask (git diff --stat):", diff_stat(root, base)]
    if status != "done":
        lines += ["", "The run stops here. To retry: fix the cause, set this subtask's \"status\" "
                      "back to \"todo\" in .agent/plan.json and start the orchestrator again."]
    notify(cfg, f"task_{status}", subject, "\n".join(lines))


def run_task(cfg, root, task_text, task, totals):
    ag = root / ".agent"
    lim = cfg["limits"]
    tid = task["id"]
    base = git_commit(root, commit_msg(cfg, "base", tid=tid))
    (ag / "state.json").unlink(missing_ok=True)
    mode, extra = "work", ""
    stalls = 0
    last_sha = base
    n = 0
    for n in range(1, lim["max_sessions_per_task"] + 1):
        tag = f"t{tid}_s{n}"
        res = run_session(cfg, root, build_prompt(cfg, root, task_text, task, mode, extra, base), tag)
        add_usage(totals, res)
        sha = git_commit(root, commit_msg(cfg, "session", tid=tid, n=n, status=res["status"]))
        changed = sh(f"git diff --stat {last_sha} {sha}", root).stdout.strip()
        last_sha = sha
        log(f"subtask {tid}, session {n}: {res['status']}, ctx={res['ctx']}, "
            f"changes={'yes' if changed else 'no'} | {fmt_usage(res)}")

        st = res["status"]
        if st == "BLOCKED":
            finish_task(cfg, root, task, "blocked", res["text"][-300:], n, base, totals)
            return False
        if st == "DONE":
            ok = True
            if task["acceptance"].strip():
                try:
                    r = sh(task["acceptance"], root, timeout=lim["acceptance_timeout_s"])
                    ok = r.returncode == 0
                    extra = (r.stdout + "\n" + r.stderr)[-4000:]
                except subprocess.TimeoutExpired:
                    ok, extra = False, "the acceptance command exceeded its time limit"
                log(f"acceptance: {'OK' if ok else 'FAILED'}")
            if ok:
                finish_task(cfg, root, task, "done", "", n, base, totals)
                return True
            mode = "fix"
        else:
            if st in ("KILLED", "COMPACTED", "TIMEOUT"):
                h = run_session(cfg, root, handoff_prompt(cfg, root, task, base), f"{tag}_handoff")
                add_usage(totals, h)
                log(f"subtask {tid}, handoff session: {h['status']} | {fmt_usage(h)}")
                git_commit(root, commit_msg(cfg, "handoff", tid=tid, status=h["status"]))
            else:                       # ERROR / CRASHED: e.g. server unavailable
                log("session error; waiting 30 s (check llama-server and the logs in .agent/logs)")
                time.sleep(30)
            mode = "resume"

        stalls = 0 if changed else stalls + 1
        if stalls >= lim["stall_sessions"]:
            finish_task(cfg, root, task, "blocked",
                        f"no progress in {lim['stall_sessions']} consecutive sessions", n, base, totals)
            log(f"subtask {tid}: no progress, stopping")
            return False
    finish_task(cfg, root, task, "blocked", f"exceeded {lim['max_sessions_per_task']} sessions", n, base, totals)
    return False


# ---------------------------------------------------------------- main

def build_parser():
    ap = argparse.ArgumentParser(
        description="Qwen Code session orchestrator. See README.md for configuration details.")
    ap.add_argument("root", nargs="?", help="project directory (not needed with --test-mail)")
    ap.add_argument("--task-file", help="task description (markdown/text); saved to .agent/task.md")
    ap.add_argument("--config", help="base config file (default: orchestrator.json next to the script)")
    ap.add_argument("--hard-limit", type=int, default=None,
                    help="override context.hard_limit from the config (e.g. 30000 to test the kill path)")
    ap.add_argument("-m", "--mail", metavar="ADDRESS",
                    help="enable e-mail notifications and send them to ADDRESS (overrides notify.to)")
    ap.add_argument("--no-mail", action="store_true", help="disable e-mail notifications for this run")
    ap.add_argument("--test-mail", action="store_true",
                    help="send a test message with the current SMTP settings and exit")
    return ap


def test_mail(cfg):
    try:
        send_mail(cfg, "test message",
                  "This is a test message from the Qwen Code orchestrator.\n"
                  "If you can read it, the SMTP settings are correct.")
    except Exception as exc:  # noqa: BLE001
        print(f"Test mail FAILED: {exc}", file=sys.stderr)
        return 1
    print(f"Test mail sent to {cfg['notify']['to']}")
    return 0


def run(cfg, root, a):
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

    totals = new_usage_totals()  # run-wide token stats; intentionally not persisted across runs
    plan = None
    try:
        plan = load_plan(root)
        if validate_plan(plan):
            plan = None
    except Exception:  # missing file or bad JSON
        plan = None
    if plan:
        log("resuming existing plan")
    else:
        log("creating plan")
        plan = make_plan(cfg, root, task_text, totals)
        notify(cfg, "plan", f"{root.name}: plan ready ({len(plan)} subtasks)",
               "\n".join([mail_header(root), "", "Subtasks:"] + plan_lines(plan)))

    while True:
        plan = load_plan(root)
        done = {t["id"] for t in plan if t["status"] == "done"}
        todo = [t for t in plan if t["status"] == "todo" and set(t["depends_on"]) <= done]
        if not todo:
            break
        if not run_task(cfg, root, task_text, todo[0], totals):
            break

    plan = load_plan(root)
    log("SUMMARY")
    lines = plan_lines(plan)
    for ln in lines:
        print("  " + ln)
    print(f"Tokens this run: PROMPT EVALUATION {totals['prompt']} tok @ "
          f"{fmt_rate(totals['prompt'], totals['seconds'])} tok/s | "
          f"TOKEN GENERATION {totals['gen']} tok @ "
          f"{fmt_rate(totals['gen'], totals['seconds'])} tok/s (avg over session wall time)")
    counts = Counter(t["status"] for t in plan)
    all_done = counts["done"] == len(plan)
    if all_done:
        subject = f"{root.name}: FINISHED - all {len(plan)} subtasks done"
    else:
        subject = (f"{root.name}: finished with problems ({counts['done']}/{len(plan)} done, "
                   f"{counts['blocked']} blocked, {counts['todo']} not started)")
    notify(cfg, "final", subject, "\n".join(
        [mail_header(root), "", "SUMMARY"] + lines +
        ["", f"Prompt evaluation: {totals['prompt']} tok "
             f"({fmt_rate(totals['prompt'], totals['seconds'])} tok/s avg)",
         f"Token generation: {totals['gen']} tok "
         f"({fmt_rate(totals['gen'], totals['seconds'])} tok/s avg)"]))
    sys.exit(0 if all_done else 1)


def main():
    ap = build_parser()
    a = ap.parse_args()
    if a.mail and a.no_mail:
        ap.error("-m/--mail and --no-mail are mutually exclusive")
    if a.root is None and not a.test_mail:
        ap.error("the following arguments are required: root")

    root = pathlib.Path(a.root).resolve() if a.root else None
    cfg = load_config(root, a.config)
    if a.hard_limit is not None:
        if a.hard_limit <= 0:
            ap.error("--hard-limit must be a positive integer")
        cfg["context"]["hard_limit"] = a.hard_limit
    if a.mail:
        cfg["notify"]["to"] = a.mail
        cfg["notify"]["enabled"] = True
    if a.no_mail:
        cfg["notify"]["enabled"] = False

    if a.test_mail:
        sys.exit(test_mail(cfg))
    if not QWEN:
        sys.exit("Command 'qwen' not found in PATH")
    check_prompts(cfg)
    check_notify_ready(cfg)

    try:
        run(cfg, root, a)
    except SystemExit as exc:
        if isinstance(exc.code, str):          # fatal error with a message (not a normal exit code)
            notify(cfg, "crash", f"{root.name}: STOPPED - fatal error",
                   f"{mail_header(root)}\n\n{exc.code}")
        raise
    except KeyboardInterrupt:
        notify(cfg, "crash", f"{root.name}: interrupted (Ctrl+C)",
               f"{mail_header(root)}\n\nThe orchestrator was interrupted by the user.")
        raise
    except Exception:  # noqa: BLE001
        notify(cfg, "crash", f"{root.name}: CRASHED",
               f"{mail_header(root)}\n\n{traceback.format_exc()}")
        raise


if __name__ == "__main__":
    main()
