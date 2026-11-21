#!/usr/bin/env python3
"""
MiniCPM tool-calling (agent) eval, runs on Android (Termux), stdlib only.

The model gets real tools on the phone (storage, memory, CPU, files in a sandbox
workspace, calculator) and must solve multi-step tasks. Every run is checked
automatically: correct final answer, required tools called, no tool spam.

Usage:
  python agent_eval.py                     # defaults: reps=3, workers=4
  python agent_eval.py --only file_sum --reps 1
Key: ~/.minicpm_key   Results: ./results/agent-<timestamp>/
Tools only touch a temporary sandbox folder; nothing outside it is written.
"""
import argparse, ast, concurrent.futures as cf, json, operator, os, re, shutil, statistics, tempfile, time, urllib.request

BASE_URL = os.environ.get("MINICPM_BASE_URL", "https://api.modelbest.cn/v1")
MODEL = os.environ.get("MINICPM_MODEL", "MiniCPM5-15B-A2.5B")
KEY_FILE = os.path.expanduser(os.environ.get("MINICPM_KEY_FILE", "~/.minicpm_key"))
NOTHINK = {"chat_template_kwargs": {"enable_thinking": False}}
MAX_STEPS = 10
SYSTEM = ("You are an assistant running on an Android phone inside Termux. Use the provided tools whenever "
          "you need real data from the device or from files. File paths are relative to the workspace. "
          "Do not guess device values. Keep the final answer short.")

# ---------------------------------------------------------------- sandbox workspace
SALES = {
    "sales/jan.csv": "id,item,amount\n1,cable,12.50\n2,charger,24.99\n3,case,9.90\n4,stand,31.00\n",
    "sales/feb.csv": "id,item,amount\n1,earbuds,59.00\n2,cable,12.50\n3,adapter,7.25\n",
    "sales/mar.csv": "id,item,amount\n1,powerbank,45.80\n2,case,9.90\n3,screen protector,6.40\n4,cable,12.50\n",
    "sales/notes.txt": "Remember: the March promo ran at 20% off. Budget 500.\n",
}
SALES_TOTAL = round(12.50 + 24.99 + 9.90 + 31.00 + 59.00 + 12.50 + 7.25 + 45.80 + 9.90 + 6.40 + 12.50, 2)  # 231.74
NOTES = {
    "notes/groceries.txt": "Milk, eggs, bread. Pick up on Friday.\n",
    "notes/phoenix.txt": "Project Phoenix status: backend done, UI in progress.\nThe final deadline is March 14, 2027. Owner: Ana.\n",
    "notes/meeting.txt": "Weekly sync moved to Thursday 10:00.\n",
}

def make_workspace():
    d = tempfile.mkdtemp(prefix="agentws-")
    for rel, txt in {**SALES, **NOTES}.items():
        p = os.path.join(d, rel); os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").write(txt)
    return d

# ---------------------------------------------------------------- device facts (ground truth)
def mem_total_bytes():
    for line in open("/proc/meminfo"):
        if line.startswith("MemTotal:"):
            return int(line.split()[1]) * 1024
def mem_avail_bytes():
    for line in open("/proc/meminfo"):
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
def storage_bytes():
    s = os.statvfs(os.path.expanduser("~"))
    return s.f_bavail * s.f_frsize, s.f_blocks * s.f_frsize
def cpu_cores():
    return os.cpu_count()
def cpu_max_freqs():
    out = []
    for i in range(cpu_cores() or 0):
        try:
            out.append(int(open(f"/sys/devices/system/cpu/cpu{i}/cpufreq/cpuinfo_max_freq").read()) // 1000)
        except Exception:
            out.append(None)
    return out
def both_units(b):  # accept GB (1e9) or GiB (2^30)
    return [b / 1e9, b / 2**30]

# ---------------------------------------------------------------- tools
TOOLS = [
    {"type": "function", "function": {"name": "get_storage", "description": "Free and total storage of the Termux home filesystem, in bytes and GiB.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "get_memory", "description": "Total and available RAM of the phone, in bytes and GiB.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "get_cpu", "description": "Number of CPU cores and max frequency of each core in MHz.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "list_files", "description": "List files and folders in a workspace folder.", "parameters": {"type": "object", "properties": {"path": {"type": "string", "description": "Folder path relative to the workspace, '.' for root"}}, "required": ["path"]}}},
    {"type": "function", "function": {"name": "read_file", "description": "Read a text file from the workspace.", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {"name": "write_file", "description": "Write (overwrite) a text file in the workspace.", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}}},
    {"type": "function", "function": {"name": "calculator", "description": "Evaluate an arithmetic expression with + - * / ** % and parentheses.", "parameters": {"type": "object", "properties": {"expression": {"type": "string"}}, "required": ["expression"]}}},
]

OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
       ast.Pow: operator.pow, ast.Mod: operator.mod, ast.USub: operator.neg, ast.UAdd: operator.pos}
def safe_eval(expr):
    def ev(n):
        if isinstance(n, ast.Expression): return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)): return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in OPS:
            if isinstance(n.op, ast.Pow) and abs(ev(n.right)) > 100: raise ValueError("exponent too large")
            return OPS[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp) and type(n.op) in OPS: return OPS[type(n.op)](ev(n.operand))
        raise ValueError("unsupported expression")
    return ev(ast.parse(expr, mode="eval"))

def inside(ws, rel):
    p = os.path.realpath(os.path.join(ws, rel or "."))
    if not (p == os.path.realpath(ws) or p.startswith(os.path.realpath(ws) + os.sep)):
        raise ValueError("path outside workspace")
    return p

def run_tool(ws, name, args):
    if name == "get_storage":
        f, t = storage_bytes()
        return {"free_bytes": f, "total_bytes": t, "free_gib": round(f / 2**30, 2), "total_gib": round(t / 2**30, 2)}
    if name == "get_memory":
        t, a = mem_total_bytes(), mem_avail_bytes()
        return {"total_bytes": t, "available_bytes": a, "total_gib": round(t / 2**30, 2), "available_gib": round(a / 2**30, 2)}
    if name == "get_cpu":
        return {"cores": cpu_cores(), "max_freq_mhz": cpu_max_freqs()}
    if name == "list_files":
        p = inside(ws, args.get("path", "."))
        return {"entries": sorted(e + ("/" if os.path.isdir(os.path.join(p, e)) else "") for e in os.listdir(p))}
    if name == "read_file":
        return {"content": open(inside(ws, args["path"])).read()[:20000]}
    if name == "write_file":
        p = inside(ws, args["path"]); os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").write(args["content"]); return {"written": len(args["content"])}
    if name == "calculator":
        return {"result": safe_eval(args["expression"])}
    raise ValueError(f"unknown tool {name}")

# ---------------------------------------------------------------- checks
def numbers(text):
    t = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text or "")
    return [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", t)]
def has_close(text, targets, tol):
    return any(abs(n - t) <= tol for n in numbers(text) for t in targets)

TASKS = [
    {"id": "storage", "prompt": "How much free storage do I have in my Termux home, in GB?",
     "need": {"get_storage"},
     "check": lambda ans, ws: (has_close(ans, both_units(storage_bytes()[0]), 0.3), "free storage value")},
    {"id": "ram", "prompt": "How much total RAM does this phone have?",
     "need": {"get_memory"},
     "check": lambda ans, ws: (has_close(ans, both_units(mem_total_bytes()), 0.15), "total RAM value")},
    {"id": "cpu", "prompt": "How many CPU cores does this phone have, and what is the highest max frequency of any core in MHz?",
     "need": {"get_cpu"},
     "check": lambda ans, ws: (has_close(ans, [cpu_cores()], 0) and (not any(cpu_max_freqs()) or has_close(ans, [max(f for f in cpu_max_freqs() if f)], 1)), "cores + max MHz")},
    {"id": "device_summary", "prompt": "Give me a one-line device summary: CPU core count, total RAM in GB and free storage in GB.",
     "need": {"get_cpu", "get_memory", "get_storage"},
     "check": lambda ans, ws: (has_close(ans, [cpu_cores()], 0) and has_close(ans, both_units(mem_total_bytes()), 0.15)
                               and has_close(ans, both_units(storage_bytes()[0]), 0.3), "cores + RAM + storage")},
    {"id": "file_sum", "prompt": "What is the total of the 'amount' column across all CSV files in the sales folder?",
     "need": {"list_files", "read_file"},
     "check": lambda ans, ws: (has_close(ans, [SALES_TOTAL], 0.01), f"total {SALES_TOTAL}")},
    {"id": "find_write", "prompt": "One of the files in the notes folder mentions a deadline. Find it and write a file "
                                   "deadline.txt in the workspace root that contains only that date in YYYY-MM-DD format.",
     "need": {"list_files", "read_file", "write_file"},
     "check": lambda ans, ws: ((open(os.path.join(ws, "deadline.txt")).read().strip() == "2027-03-14")
                               if os.path.exists(os.path.join(ws, "deadline.txt")) else False, "deadline.txt == 2027-03-14")},
    {"id": "calc", "prompt": "Use the calculator: what is 1234 * 5678 + 98765 / 5?",
     "need": {"calculator"},
     "check": lambda ans, ws: (has_close(ans, [1234 * 5678 + 98765 / 5], 0.01), "7026405")},
    {"id": "no_tool", "prompt": "What is the capital of France? Answer in one word.",
     "need": set(), "max_tools": 0,
     "check": lambda ans, ws: ("paris" in (ans or "").lower(), "Paris, no tools")},
]

# ---------------------------------------------------------------- agent loop
def chat(key, messages, mode):
    body = {"model": MODEL, "messages": messages, "tools": TOOLS, "tool_choice": "auto", "max_tokens": 8192, "stream": False}
    if mode == "nothink": body.update(NOTHINK)
    req = urllib.request.Request(BASE_URL + "/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return {"error": f"HTTP {e.code}: {e.read().decode(errors='replace')[:300]}"}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}

def run_agent(key, task, mode, rep, raw_dir):
    ws = make_workspace()
    msgs = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": task["prompt"]}]
    calls, bad_calls, out_tok, think_tok, steps, answer, err = [], 0, 0, 0, 0, "", None
    t0 = time.time()
    try:
        for steps in range(1, MAX_STEPS + 1):
            data = chat(key, msgs, mode)
            if "error" in data or "choices" not in data:
                err = str(data.get("error", data))[:200]; break
            u = data.get("usage", {}); out_tok += u.get("completion_tokens", 0); think_tok += u.get("reasoning_tokens", 0) or 0
            m = data["choices"][0]["message"]
            tcs = m.get("tool_calls") or []
            if not tcs:
                answer = m.get("content") or ""; break
            msgs.append({"role": "assistant", "content": m.get("content") or "", "tool_calls": tcs})
            for tc in tcs:
                name = tc["function"]["name"]; calls.append(name)
                try:
                    args = json.loads(tc["function"].get("arguments") or "{}")
                    res = run_tool(ws, name, args)
                except Exception as e:
                    bad_calls += 1; res = {"error": f"{type(e).__name__}: {e}"}
                msgs.append({"role": "tool", "tool_call_id": tc.get("id", name), "content": json.dumps(res)})
        else:
            err = f"no final answer after {MAX_STEPS} steps"
        dt = time.time() - t0
        ok_ans, what = (False, "error") if err else task["check"](answer, ws)
        missing = task["need"] - set(calls)
        too_many = "max_tools" in task and len(calls) > task["max_tools"]
        ok = bool(ok_ans) and not missing and not too_many and not err
        reason = err or ("; ".join(x for x in [
            "" if ok_ans else f"wrong answer ({what})",
            f"missing tools {sorted(missing)}" if missing else "",
            f"used {len(calls)} tools, expected {task['max_tools']}" if too_many else ""] if x) or "ok")
        json.dump({"messages": msgs, "final": answer}, open(os.path.join(raw_dir, f"{task['id']}-{mode}-{rep}.json"), "w"), indent=1)
        return {"task": task["id"], "mode": mode, "rep": rep, "ok": ok, "reason": reason, "latency_s": round(dt, 2),
                "steps": steps, "tool_calls": len(calls), "tools": calls, "bad_tool_calls": bad_calls,
                "out_tokens": out_tok, "thinking_tokens": think_tok, "answer": (answer or "")[:300]}
    finally:
        shutil.rmtree(ws, ignore_errors=True)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--modes", default="think,nothink")
    ap.add_argument("--only", default="")
    a = ap.parse_args()
    key = open(KEY_FILE).read().strip()
    tasks = [t for t in TASKS if not a.only or t["id"] in a.only.split(",")]
    modes = a.modes.split(",")
    out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results", "agent-" + time.strftime("%Y%m%d-%H%M%S"))
    raw_dir = os.path.join(out_dir, "raw"); os.makedirs(raw_dir)
    jobs = [(t, m, r) for t in tasks for m in modes for r in range(1, a.reps + 1)]
    print(f"model={MODEL} tasks={len(tasks)} modes={modes} reps={a.reps} runs={len(jobs)} workers={a.workers}")
    recs = []
    with cf.ThreadPoolExecutor(a.workers) as ex, open(os.path.join(out_dir, "results.jsonl"), "w") as f:
        for fu in cf.as_completed([ex.submit(run_agent, key, t, m, r, raw_dir) for t, m, r in jobs]):
            r = fu.result(); recs.append(r); f.write(json.dumps(r) + "\n"); f.flush()
            print(f"{'PASS' if r['ok'] else 'FAIL'} {r['task']:<15} {r['mode']:<8} r{r['rep']} {r['latency_s']:>6}s "
                  f"steps={r['steps']} tools={','.join(r['tools']) or '-'} think={r['thinking_tokens']} | {r['reason']}")
    lines = [f"MiniCPM agent eval  model={MODEL}  reps={a.reps}  {time.strftime('%Y-%m-%d %H:%M')}", ""]
    for m in modes:
        rs = [r for r in recs if r["mode"] == m]
        if not rs: continue
        ok = sum(r["ok"] for r in rs)
        lines.append(f"[{m}] pass {ok}/{len(rs)} ({100*ok/len(rs):.0f}%)  median latency {statistics.median(r['latency_s'] for r in rs):.1f}s  "
                     f"avg steps {statistics.mean(r['steps'] for r in rs):.1f}  avg tool calls {statistics.mean(r['tool_calls'] for r in rs):.1f}  "
                     f"bad tool calls {sum(r['bad_tool_calls'] for r in rs)}  avg thinking {statistics.mean(r['thinking_tokens'] for r in rs):.0f} tok")
    lines.append("")
    for t in tasks:
        parts = []
        for m in modes:
            rs = [r for r in recs if r["task"] == t["id"] and r["mode"] == m]
            if rs: parts.append(f"{m} {sum(r['ok'] for r in rs)}/{len(rs)} ~{statistics.median(r['latency_s'] for r in rs):.1f}s")
        lines.append(f"  {t['id']:<15} " + "   ".join(parts))
    fails = [r for r in recs if not r["ok"]]
    if fails:
        lines += ["", "Failures:"] + [f"  {r['task']}-{r['mode']}-r{r['rep']}: {r['reason']} | answer: {r['answer'][:120]!r}" for r in fails]
    s = "\n".join(lines); open(os.path.join(out_dir, "summary.txt"), "w").write(s + "\n")
    print("\n" + s + f"\n\nSaved: {out_dir}")

if __name__ == "__main__":
    main()
