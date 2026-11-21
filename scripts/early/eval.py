#!/usr/bin/env python3
"""
MiniCPM API correctness + speed eval, runs on Android (Termux), stdlib only.

Every answer is checked automatically:
  - code tasks: the Python code from the answer is executed against unit tests
  - math tasks: the final "ANSWER: <value>" line is compared to the known result
Each task runs in thinking mode and in no-thinking mode, several repetitions.

Usage:
  python eval.py                      # defaults: reps=2, workers=4, max_tokens=16384
  python eval.py --reps 3 --workers 2
  python eval.py --only fib,primes    # run selected tasks
Key is read from ~/.minicpm_key (one line).
Results: ./results/<timestamp>/  (results.jsonl, raw/*.json, summary.txt)
"""
import argparse, concurrent.futures as cf, json, os, re, statistics, subprocess, sys, tempfile, time, urllib.request

BASE_URL = os.environ.get("MINICPM_BASE_URL", "https://api.modelbest.cn/v1")
MODEL = os.environ.get("MINICPM_MODEL", "MiniCPM5-15B-A2.5B")
KEY_FILE = os.path.expanduser(os.environ.get("MINICPM_KEY_FILE", "~/.minicpm_key"))
NOTHINK = {"chat_template_kwargs": {"enable_thinking": False}}

CODE_RULE = ("Return only one complete Python code block (```python ... ```). "
             "Standard library only. No input() calls, no code at module level except definitions "
             "unless the task asks for a script.")
MATH_RULE = "End your reply with a final line exactly in the form: ANSWER: <value>"

# ---------------------------------------------------------------- tasks
TASKS = [
    # ---- code: function tasks, tested by importing solution.py
    {"id": "fib", "kind": "code",
     "prompt": "Write a Python function fib(n) that returns the n-th Fibonacci number iteratively "
               "(fib(0)=0, fib(1)=1), with a docstring. Raise ValueError for negative n. " + CODE_RULE,
     "test": "from solution import fib\n"
             "assert fib(0)==0 and fib(1)==1 and fib(10)==55 and fib(50)==12586269025\n"
             "try:\n    fib(-1); raise SystemExit('no ValueError')\nexcept ValueError:\n    pass\n"},
    {"id": "primes", "kind": "code",
     "prompt": "Write a Python function is_prime(n) that returns True if the integer n is prime, else False. "
               "Must be fast enough for n up to 10**12. " + CODE_RULE,
     "test": "from solution import is_prime\n"
             "assert [n for n in range(30) if is_prime(n)]==[2,3,5,7,11,13,17,19,23,29]\n"
             "assert is_prime(999999000001) is True and is_prime(999999000003) is False\n"
             "assert is_prime(-7) is False and is_prime(1) is False\n"},
    {"id": "intervals", "kind": "code",
     "prompt": "Write a Python function merge_intervals(intervals) that takes a list of [start, end] integer pairs "
               "(possibly unsorted, possibly overlapping or touching) and returns a new sorted list of merged "
               "[start, end] lists. Touching intervals like [1,2] and [2,3] must merge. " + CODE_RULE,
     "test": "from solution import merge_intervals as m\n"
             "assert m([])==[]\n"
             "assert m([[1,3],[2,6],[8,10],[15,18]])==[[1,6],[8,10],[15,18]]\n"
             "assert m([[5,7],[1,2],[2,3]])==[[1,3],[5,7]]\n"
             "assert m([[1,10],[2,3],[4,5]])==[[1,10]]\n"},
    {"id": "duration", "kind": "code",
     "prompt": "Write a Python function parse_duration(s) that converts strings like '1h30m', '45s', '2h', "
               "'1h2m3s', '90m' into total seconds (int). Units h, m, s appear at most once, in that order. "
               "Raise ValueError for empty or invalid input such as '', 'abc', '5x', '1m1h'. " + CODE_RULE,
     "test": "from solution import parse_duration as p\n"
             "assert p('1h30m')==5400 and p('45s')==45 and p('2h')==7200 and p('1h2m3s')==3723 and p('90m')==5400\n"
             "for bad in ['', 'abc', '5x', '1m1h']:\n"
             "    try:\n        p(bad); raise SystemExit('accepted '+repr(bad))\n    except ValueError:\n        pass\n"},
    # ---- code: full CLI script, tested by running it
    {"id": "todo_cli", "kind": "script",
     "prompt": "Write a complete Python command-line todo app as a single script todo.py using argparse. "
               "Storage: file todo.json in the current working directory (create it if missing). Commands:\n"
               "  python todo.py add \"text\"   -> adds a task, prints: Added 1\n"
               "  python todo.py list         -> prints one line per task: '<id> [ ] text' or '<id> [x] text', "
               "ids start at 1; prints 'No tasks' if empty\n"
               "  python todo.py done <id>    -> marks task done, prints: Done <id>\n"
               "  python todo.py delete <id>  -> deletes task, prints: Deleted <id>\n"
               "Unknown id: print an error to stderr and exit with code 1. " + CODE_RULE,
     "test": None},
    # ---- math: exact answers
    {"id": "sum_squares", "kind": "math", "answer": "4",
     "prompt": "How many ordered pairs of non-negative integers (x, y) satisfy x^2 + y^2 = 2025? " + MATH_RULE},
    {"id": "train", "kind": "math", "answer": "215",
     "prompt": "A train leaves at 14:10 and arrives at 17:45 the same day. How many minutes is the trip? " + MATH_RULE},
    {"id": "digits_2_100", "kind": "math", "answer": "115",
     "prompt": "What is the sum of the decimal digits of 2^100? " + MATH_RULE},
    {"id": "zeros_100f", "kind": "math", "answer": "24",
     "prompt": "How many trailing zeros does 100! (100 factorial) have? " + MATH_RULE},
    {"id": "divisors_720", "kind": "math", "answer": "30",
     "prompt": "How many positive divisors does 720 have? " + MATH_RULE},
    {"id": "lcm", "kind": "math", "answer": "180",
     "prompt": "What is the least common multiple of 12, 18 and 30? " + MATH_RULE},
]

# ---------------------------------------------------------------- API
def call_api(key, prompt, mode, max_tokens, timeout=600):
    body = {"model": MODEL, "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens, "stream": False}
    if mode == "nothink":
        body.update(NOTHINK)
    req = urllib.request.Request(BASE_URL + "/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        data = {"error": f"HTTP {e.code}: {e.read().decode(errors='replace')[:300]}"}
    except Exception as e:
        data = {"error": f"{type(e).__name__}: {e}"}
    return data, time.time() - t0

# ---------------------------------------------------------------- checkers
def extract_code(text):
    blocks = re.findall(r"```(?:python|py)?\s*\n(.*?)```", text or "", re.S)
    return max(blocks, key=len) if blocks else (text or "")

def run_py(cwd, args, timeout=20, stdin=None):
    env = {"PATH": os.environ.get("PATH", ""), "HOME": cwd, "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable] + args, cwd=cwd, capture_output=True, text=True,
                          timeout=timeout, env=env, input=stdin)

def check_code(task, content):
    code = extract_code(content)
    with tempfile.TemporaryDirectory() as d:
        open(os.path.join(d, "solution.py"), "w").write(code)
        open(os.path.join(d, "test_solution.py"), "w").write(task["test"])
        try:
            r = run_py(d, ["test_solution.py"])
        except subprocess.TimeoutExpired:
            return False, "timeout"
        if r.returncode == 0:
            return True, "tests passed"
        err = (r.stderr or r.stdout).strip().splitlines()
        return False, (err[-1] if err else f"exit {r.returncode}")[:200]

def check_todo(task, content):
    code = extract_code(content)
    with tempfile.TemporaryDirectory() as d:
        open(os.path.join(d, "todo.py"), "w").write(code)
        def run(*a):
            return run_py(d, ["todo.py", *a])
        try:
            steps = [
                (run("list"), lambda r: r.returncode == 0 and "No tasks" in r.stdout, "empty list"),
                (run("add", "buy milk"), lambda r: r.returncode == 0 and "Added 1" in r.stdout, "add 1"),
                (run("add", "call mom"), lambda r: r.returncode == 0 and "Added 2" in r.stdout, "add 2"),
                (run("done", "1"), lambda r: r.returncode == 0 and "Done 1" in r.stdout, "done 1"),
                (run("list"), lambda r: re.search(r"1 \[x\] buy milk", r.stdout) and re.search(r"2 \[ \] call mom", r.stdout), "list after done"),
                (run("delete", "2"), lambda r: r.returncode == 0 and "Deleted 2" in r.stdout, "delete 2"),
                (run("done", "99"), lambda r: r.returncode == 1 and r.stderr.strip() != "", "unknown id -> exit 1 + stderr"),
                (run("list"), lambda r: "buy milk" in r.stdout and "call mom" not in r.stdout, "list after delete"),
            ]
        except subprocess.TimeoutExpired:
            return False, "timeout"
        for r, ok, name in steps:
            if not ok(r):
                return False, f"failed: {name}"
        if not os.path.exists(os.path.join(d, "todo.json")):
            return False, "todo.json not created"
        return True, "all CLI steps passed"

def check_math(task, content):
    m = re.findall(r"ANSWER:\s*\**\s*\$?\\?(?:boxed\{)?\s*([-\d.,/ ]+)", content or "")
    if not m:
        return False, "no ANSWER line"
    got = m[-1].replace(",", "").replace(" ", "").rstrip(".")
    return (got == task["answer"]), f"got {got}, expected {task['answer']}"

def check(task, content):
    if task["kind"] == "code":
        return check_code(task, content)
    if task["kind"] == "script":
        return check_todo(task, content)
    return check_math(task, content)

# ---------------------------------------------------------------- runner
def job(key, task, mode, rep, max_tokens, raw_dir):
    data, dt = call_api(key, task["prompt"], mode, max_tokens)
    name = f"{task['id']}-{mode}-{rep}"
    json.dump(data, open(os.path.join(raw_dir, name + ".json"), "w"), indent=1)
    rec = {"task": task["id"], "kind": task["kind"], "mode": mode, "rep": rep, "latency_s": round(dt, 2)}
    if "error" in data or "choices" not in data:
        rec.update(ok=False, reason=str(data.get("error", data))[:200])
        return rec
    ch, u = data["choices"][0], data.get("usage", {})
    content = ch["message"].get("content") or ""
    out = u.get("completion_tokens", 0)
    think = u.get("reasoning_tokens", 0) or 0
    rec.update(finish=ch.get("finish_reason"), prompt_tokens=u.get("prompt_tokens"), out_tokens=out,
               thinking_tokens=think, answer_tokens=out - think,
               tok_per_s=round(out / dt, 1) if dt > 0 else None)
    if ch.get("finish_reason") == "length" and not content.strip():
        rec.update(ok=False, reason="token limit hit while thinking, empty answer")
        return rec
    ok, reason = check(task, content)
    rec.update(ok=bool(ok), reason=reason)
    return rec

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reps", type=int, default=2)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--max-tokens", type=int, default=16384)
    ap.add_argument("--modes", default="think,nothink")
    ap.add_argument("--only", default="")
    a = ap.parse_args()

    key = open(KEY_FILE).read().strip()
    tasks = [t for t in TASKS if not a.only or t["id"] in a.only.split(",")]
    modes = a.modes.split(",")
    out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results", time.strftime("%Y%m%d-%H%M%S"))
    raw_dir = os.path.join(out_dir, "raw"); os.makedirs(raw_dir)
    jobs = [(t, m, r) for t in tasks for m in modes for r in range(1, a.reps + 1)]
    print(f"model={MODEL} tasks={len(tasks)} modes={modes} reps={a.reps} calls={len(jobs)} workers={a.workers}")

    recs = []
    with cf.ThreadPoolExecutor(a.workers) as ex, open(os.path.join(out_dir, "results.jsonl"), "w") as f:
        futs = [ex.submit(job, key, t, m, r, a.max_tokens, raw_dir) for t, m, r in jobs]
        for fu in cf.as_completed(futs):
            rec = fu.result(); recs.append(rec)
            f.write(json.dumps(rec) + "\n"); f.flush()
            print(f"{'PASS' if rec['ok'] else 'FAIL'} {rec['task']:<13} {rec['mode']:<8} r{rec['rep']} "
                  f"{rec['latency_s']:>6}s out={rec.get('out_tokens','-')} think={rec.get('thinking_tokens','-')} "
                  f"{rec.get('tok_per_s','-')} tok/s | {rec['reason']}")

    lines = [f"MiniCPM eval  model={MODEL}  reps={a.reps}  max_tokens={a.max_tokens}  {time.strftime('%Y-%m-%d %H:%M')}", ""]
    for m in modes:
        rs = [r for r in recs if r["mode"] == m]
        if not rs:
            continue
        ok = sum(r["ok"] for r in rs)
        lat = [r["latency_s"] for r in rs]
        tps = [r["tok_per_s"] for r in rs if r.get("tok_per_s")]
        outs = [r.get("out_tokens", 0) or 0 for r in rs]
        lines.append(f"[{m}] pass {ok}/{len(rs)} ({100*ok/len(rs):.0f}%)  median latency {statistics.median(lat):.1f}s  "
                     f"median {statistics.median(tps) if tps else 0:.0f} tok/s  avg out {sum(outs)/len(outs):.0f} tok")
        for kind in ("code", "script", "math"):
            k = [r for r in rs if r["kind"] == kind]
            if k:
                lines.append(f"    {kind:<6} {sum(r['ok'] for r in k)}/{len(k)}")
    lines.append("")
    for t in tasks:
        parts = []
        for m in modes:
            rs = [r for r in recs if r["task"] == t["id"] and r["mode"] == m]
            if rs:
                parts.append(f"{m} {sum(r['ok'] for r in rs)}/{len(rs)} ~{statistics.median([r['latency_s'] for r in rs]):.1f}s")
        lines.append(f"  {t['id']:<13} " + "   ".join(parts))
    fails = [r for r in recs if not r["ok"]]
    if fails:
        lines += ["", "Failures:"] + [f"  {r['task']}-{r['mode']}-r{r['rep']}: {r['reason']}" for r in fails]
    summary = "\n".join(lines)
    open(os.path.join(out_dir, "summary.txt"), "w").write(summary + "\n")
    print("\n" + summary + f"\n\nSaved: {out_dir}")

if __name__ == "__main__":
    main()
