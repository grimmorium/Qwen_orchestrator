#!/usr/bin/env python3
"""
Orkiestrator sesji Qwen Code (Windows, Python 3.10+).

Użycie:
  python orchestrator.py D:\\projekt --task-file zadanie.md   # nowe zadanie
  python orchestrator.py D:\\projekt                          # wznowienie planu
  python orchestrator.py D:\\projekt --hard-limit 30000       # test ścieżki ubijania

Idea: każde podzadanie to osobna sesja `qwen` ze świeżym kontekstem. Stan żyje w
.agent/ i w git. Orkiestrator mierzy kontekst ze strumienia stream-json
(usage.input_tokens), ubija sesję po przekroczeniu progu i uruchamia krótką sesję
awaryjną, która zapisuje stan. Status podzadania ustala orkiestrator (testy
akceptacyjne), nie deklaracja agenta.
"""
import argparse
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

HARD_LIMIT = 110_000        # twardy próg kontekstu; musi leżeć poniżej progu kompresji Qwena
DROP_RATIO = 0.85           # spadek ctx poniżej tego ułamka poprzedniej wartości = kompresja
WALL = "40m"                # --max-wall-time pojedynczej sesji (przekroczenie = kod 55)
MAX_SESSIONS_PER_TASK = 8
ACCEPT_TIMEOUT = 900        # s, limit czasu komendy akceptacyjnej
QWEN = shutil.which("qwen")

RULES = """# ZASADY SESJI (obowiązkowe)
Pracujesz w jednej z wielu krótkich sesji nad większym zadaniem. Realizujesz WYŁĄCZNIE bieżące
podzadanie opisane niżej. Nie pamiętasz poprzednich sesji: stan jest w plikach.
1. Oszczędzaj kontekst: w jednej turze wywołuj najwyżej 3 narzędzia odczytu; duże pliki czytaj
   fragmentami (grep, zakresy linii); duże wyniki poleceń kieruj do pliku i czytaj tylko ogon;
   nie czytaj ponownie plików, które już widziałeś i nie zmieniałeś.
2. Po każdym zakończonym kroku zaktualizuj .agent/state.json (pola: completed_steps, current_step,
   files_modified, decisions, next_actions, pitfalls) i dopisz jedną linię do .agent/journal.md.
   Rób to od razu, nie na końcu: sesja może zostać przerwana w każdej chwili.
3. Nie używaj git (commity robi orkiestrator). Nie edytuj .agent/plan.json.
4. Zmieniaj tylko pliki potrzebne do bieżącego podzadania.
5. Gdy kryterium akceptacji jest spełnione, zakończ ostatnią odpowiedź słowem DONE. Jeśli nie da się
   go spełnić, zakończ słowem BLOCKED i podaj powód w jednym zdaniu.
"""

PLAN_PROMPT = """Jesteś planistą. NIE implementuj niczego i NIE zmieniaj kodu projektu.
Przeanalizuj repozytorium (czytaj oszczędnie) i podziel zadanie na podzadania wykonywane kolejno,
każde w osobnej sesji z własnym kontekstem (ok. 100 tys. tokenów, wliczając czytanie kodu).

1) Zapisz plik .agent/plan.json: tablica JSON obiektów o polach:
   {"id": 1, "title": "krótki tytuł", "goal": "konkretny opis co zmienić i dlaczego",
    "files": ["ścieżki"], "acceptance": "komenda powłoki Windows zwracająca kod 0, gdy podzadanie
    jest gotowe (np. python -m pytest tests/test_x.py -q) albo pusty string", "depends_on": []}
   Zasady: podzadanie = 1-3 pliki i jedno wyraźne kryterium; cele opisz tak, by sesja bez pamięci
   zrozumiała je z samego opisu; id to kolejne liczby całkowite od 1.
2) Zapisz .agent/notes.md: architektura, konwencje i decyzje ważne dla wszystkich podzadań (max 60 linii).
Na końcu odpowiedz słowem DONE.

ZADANIE:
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
    return sh(f"git diff --stat {base} HEAD", root).stdout.strip() or "(brak zmian)"


def read(path, default=""):
    return path.read_text(encoding="utf-8", errors="replace") if path.exists() else default


def tail_lines(path, n):
    return "\n".join(read(path).splitlines()[-n:])


def kill(p):
    subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)


# ---------------------------------------------------------------- sesja qwen

def run_session(root, prompt, tag):
    """Uruchamia jedną sesję. Zwraca dict(status, ctx, text).
    status: DONE | BLOCKED | KILLED | COMPACTED | TIMEOUT | ERROR | CRASHED"""
    ag = root / ".agent"
    (ag / "logs").mkdir(parents=True, exist_ok=True)
    # Prompt idzie przez plik: qwen to qwen.cmd, a cmd.exe psuje wielolinijkowe argumenty.
    (ag / "session_prompt.md").write_text(prompt, encoding="utf-8")
    cmd = [QWEN, "--yolo", "-o", "stream-json", "--max-wall-time", WALL,
           "Przeczytaj plik .agent/session_prompt.md i wykonaj zadanie, które w nim opisano."]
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
        return "plan.json musi być niepustą tablicą"
    ids = set()
    for t in plan:
        if not isinstance(t, dict):
            return "element planu nie jest obiektem"
        for k in ("id", "title", "goal", "files", "acceptance", "depends_on"):
            if k not in t:
                return f"brak pola '{k}' w podzadaniu {t.get('id')}"
        if t["id"] in ids:
            return f"powtórzone id {t['id']}"
        ids.add(t["id"])
    for t in plan:
        if not set(t["depends_on"]) <= ids:
            return f"podzadanie {t['id']} zależy od nieistniejącego id"
    return None


def make_plan(root, task_text):
    err = ""
    for n in range(1, 4):
        (root / ".agent" / "plan.json").unlink(missing_ok=True)
        prompt = PLAN_PROMPT + task_text
        if err:
            prompt += f"\n\nPoprzednia próba dała błędny plik planu: {err}. Popraw."
        res = run_session(root, prompt, f"plan_{n}")
        log(f"planista: {res['status']} (ctx {res['ctx']})")
        try:
            plan = load_plan(root)
            err = validate_plan(plan)
        except Exception as e:  # brak pliku albo zły JSON
            plan, err = None, f"nie da się wczytać: {e}"
        if not err:
            for t in plan:
                t.setdefault("status", "todo")
                t.setdefault("attempts", 0)
            save_plan(root, plan)
            git_commit(root, "plan")
            return plan
    sys.exit(f"Planista nie wytworzył poprawnego planu: {err}")


def set_status(root, tid, status, note=""):
    plan = load_plan(root)
    for t in plan:
        if t["id"] == tid:
            t["status"] = status
            t["note"] = note
            t["attempts"] = t.get("attempts", 0) + 1
    save_plan(root, plan)


# ---------------------------------------------------------------- prompty

def build_prompt(root, task_text, task, mode, extra, base):
    ag = root / ".agent"
    plan = load_plan(root)
    overview = "\n".join(f"- [{t['status']}] {t['id']}: {t['title']}" for t in plan)
    parts = [RULES,
             f"## Całe zadanie (kontekst ogólny)\n{task_text[:6000]}",
             f"## Plan\n{overview}",
             f"## BIEŻĄCE PODZADANIE\n{json.dumps(task, ensure_ascii=False, indent=1)}",
             f"## Wiedza o projekcie (.agent/notes.md)\n{read(ag / 'notes.md', '(brak)')}"]
    if mode == "work":
        parts.append("## Instrukcja\nZacznij od przeczytania plików z pola `files` (oszczędnie), "
                     "potem zaimplementuj podzadanie.")
    else:
        parts.append(f"## Stan z poprzedniej sesji (.agent/state.json)\n{read(ag / 'state.json', '(brak)')}")
        parts.append(f"## Ogon dziennika\n{tail_lines(ag / 'journal.md', 40) or '(pusty)'}")
        parts.append(f"## Zmiany od początku podzadania (git diff --stat)\n{diff_stat(root, base)}")
        if mode == "resume":
            parts.append("## Instrukcja\nWZNAWIASZ pracę po przerwaniu. Sprawdź stan plików z listy zmian, "
                         "kontynuuj od next_actions i nie powtarzaj zrobionych kroków.")
        elif mode == "fix":
            parts.append("## Instrukcja\nKryterium akceptacji NIE przeszło. Napraw przyczynę.\n"
                         f"Wynik komendy akceptacyjnej (ogon):\n{extra}")
    return "\n\n".join(parts)


def handoff_prompt(root, task, base):
    ag = root / ".agent"
    return (f"Sesja nad podzadaniem {task['id']} ({task['title']}) została PRZERWANA przez orkiestrator "
            "(limit kontekstu). Ostatnia seria operacji mogła być zastosowana tylko częściowo.\n"
            "NIE pisz nowego kodu. Zadanie: odtworzyć wiarygodny stan pracy.\n"
            "1) Zobacz .agent/state.json, .agent/journal.md i zmiany poniżej.\n"
            "2) Sprawdź (czytaj fragmentami), czy edycje w zmienionych plikach są kompletne i spójne.\n"
            "3) Zapisz poprawny .agent/state.json: completed_steps, current_step, files_modified, "
            "decisions, next_actions, pitfalls (w tym które edycje są niepełne).\n"
            "Zakończ słowem DONE.\n\n"
            f"## Podzadanie\n{json.dumps(task, ensure_ascii=False)}\n\n"
            f"## state.json\n{read(ag / 'state.json', '(brak)')}\n\n"
            f"## Ogon dziennika\n{tail_lines(ag / 'journal.md', 40) or '(pusty)'}\n\n"
            f"## git diff --stat\n{diff_stat(root, base)}\n")


# ---------------------------------------------------------------- podzadanie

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
        log(f"podzadanie {tid}, sesja {n}: {res['status']}, ctx={res['ctx']}, zmiany={'tak' if changed else 'nie'}")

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
                    ok, extra = False, "komenda akceptacyjna przekroczyła limit czasu"
                log(f"akceptacja: {'OK' if ok else 'NIE PRZESZŁA'}")
            if ok:
                set_status(root, tid, "done")
                git_commit(root, f"task {tid} done")
                return True
            mode = "fix"
        else:
            if st in ("KILLED", "COMPACTED", "TIMEOUT"):
                h = run_session(root, handoff_prompt(root, task, base), f"{tag}_handoff")
                git_commit(root, f"task {tid} handoff {h['status']}")
            else:                       # ERROR / CRASHED: np. serwer niedostępny
                log("błąd sesji; czekam 30 s (sprawdź llama-server i logi w .agent/logs)")
                time.sleep(30)
            mode = "resume"

        stalls = 0 if changed else stalls + 1
        if stalls >= 2:
            set_status(root, tid, "blocked", "brak postępu w 2 kolejnych sesjach")
            log(f"podzadanie {tid}: brak postępu, zatrzymuję")
            return False
    set_status(root, tid, "blocked", f"przekroczono {MAX_SESSIONS_PER_TASK} sesji")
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
        sys.exit("Nie znaleziono polecenia 'qwen' w PATH")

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
        sys.exit("Brak opisu zadania: podaj --task-file")

    try:
        plan = load_plan(root)
        if validate_plan(plan):
            raise ValueError
        log("wznawiam istniejący plan")
    except Exception:
        log("tworzę plan")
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
    log("PODSUMOWANIE")
    for t in plan:
        print(f"  [{t['status']:>7}] {t['id']}: {t['title']} {t.get('note', '')}")
    sys.exit(0 if all(t["status"] == "done" for t in plan) else 1)


if __name__ == "__main__":
    main()