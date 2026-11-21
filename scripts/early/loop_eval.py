#!/usr/bin/env python3
"""
MiniCPM thinking-loop detector, runs on Android (Termux), stdlib only.

Runs many prompts in thinking mode and analyses reasoning_content:
  - thinking token use per task category (median / p90 / max)
  - runaway thinking (finish_reason=length)
  - repetition: repeated sentences, most repeated 12-word phrase, self-doubt markers
  - correctness (code is executed against tests, math/logic answers compared)
  - does looping correlate with wrong answers?

Usage:
  python loop_eval.py                    # reps=3, workers=4, max_tokens=16384
  python loop_eval.py --reps 1 --only duration,fib
Key: ~/.minicpm_key   Results: ./results/loops-<timestamp>/  (reasoning text saved for every run)
"""
import argparse, collections, concurrent.futures as cf, json, os, re, statistics, subprocess, sys, tempfile, time, urllib.request

BASE_URL = os.environ.get("MINICPM_BASE_URL", "https://api.modelbest.cn/v1")
MODEL = os.environ.get("MINICPM_MODEL", "MiniCPM5-15B-A2.5B")
KEY_FILE = os.path.expanduser(os.environ.get("MINICPM_KEY_FILE", "~/.minicpm_key"))
CODE = ("Return only one complete Python code block (```python ... ```). Standard library only. "
        "Only definitions at module level.")
ANS = "End your reply with a final line exactly in the form: ANSWER: <value>"

def code(id, prompt, test): return {"id": id, "cat": "code", "prompt": prompt + " " + CODE, "test": test}
def exact(id, cat, prompt, answer): return {"id": id, "cat": cat, "prompt": prompt + " " + ANS, "answer": answer}
def open_(id, cat, prompt): return {"id": id, "cat": cat, "prompt": prompt}

TASKS = [
    # ---- code with unit tests
    code("fib", "Write fib(n) returning the n-th Fibonacci number iteratively (fib(0)=0). Raise ValueError for n<0.",
         "from solution import fib\nassert fib(0)==0 and fib(10)==55 and fib(50)==12586269025\ntry:\n fib(-1); raise SystemExit('no error')\nexcept ValueError: pass\n"),
    code("duration", "Write parse_duration(s) converting '1h30m', '45s', '2h', '1h2m3s', '90m' to total seconds (int). "
         "Units h, m, s appear at most once, in that order. Raise ValueError for '', 'abc', '5x', '1m1h'.",
         "from solution import parse_duration as p\nassert p('1h30m')==5400 and p('45s')==45 and p('1h2m3s')==3723 and p('90m')==5400\n"
         "for b in ['','abc','5x','1m1h']:\n try:\n  p(b); raise SystemExit('accepted '+repr(b))\n except ValueError: pass\n"),
    code("duration_ms", "Write parse_ms(s) that converts durations like '1.5s', '250ms', '2m', '1m30s', '1h' into milliseconds (int). "
         "Allowed units: h, m, s, ms; each at most once, largest first. Raise ValueError for invalid input like '', 'ms', '1x', '5s1m'.",
         "from solution import parse_ms as p\nassert p('1.5s')==1500 and p('250ms')==250 and p('2m')==120000 and p('1m30s')==90000 and p('1h')==3600000\n"
         "for b in ['','ms','1x','5s1m']:\n try:\n  p(b); raise SystemExit('accepted '+repr(b))\n except ValueError: pass\n"),
    code("roman", "Write roman_to_int(s) converting a valid Roman numeral (1..3999) to int.",
         "from solution import roman_to_int as r\nassert r('III')==3 and r('IV')==4 and r('IX')==9 and r('LVIII')==58 and r('MCMXCIV')==1994 and r('MMMCMXCIX')==3999\n"),
    code("brackets", "Write is_balanced(s) returning True if all brackets ()[]{} in s are balanced and properly nested; other characters are ignored.",
         "from solution import is_balanced as b\nassert b('') and b('a(b[c]{d}e)f') and not b('(]') and not b('([)]') and not b('((') and b('{[()()]}')\n"),
    code("semver", "Write compare_versions(a, b) for versions like '1.2.10' and '1.10' (missing parts count as 0). Return -1, 0 or 1.",
         "from solution import compare_versions as c\nassert c('1.2.10','1.10')==-1 and c('1.0','1')==0 and c('2.0.1','2.0.0')==1 and c('0.9','0.10')==-1\n"),
    code("rle", "Write rle_encode(s) and rle_decode(s). Encoding: 'aaabcc' -> 'a3b1c2'. Decoding reverses it. Counts can be more than 9.",
         "from solution import rle_encode as e, rle_decode as d\nassert e('aaabcc')=='a3b1c2' and e('')=='' and e('a'*12)=='a12'\nassert d('a3b1c2')=='aaabcc' and d('x10')=='x'*10 and d(e('hello world'))=='hello world'\n"),
    code("clock", "Write add_minutes(t, m) where t is 'HH:MM' (24h) and m is an int (can be negative or large). Return the new time as 'HH:MM'.",
         "from solution import add_minutes as a\nassert a('23:50',20)=='00:10' and a('00:05',-10)=='23:55' and a('12:00',1440*3+1)=='12:01' and a('09:30',0)=='09:30'\n"),
    # ---- math with exact answers
    exact("sum_squares", "math", "How many ordered pairs of non-negative integers (x, y) satisfy x^2 + y^2 = 2025?", "4"),
    exact("digits", "math", "What is the sum of the decimal digits of 2^100?", "115"),
    exact("div35", "math", "How many integers from 1 to 1000 are divisible by 3 or by 5, but not by 15?", "401"),
    exact("last_digit", "math", "What is the last digit of 7^2026?", "9"),
    exact("level", "math", "How many distinct arrangements of the letters of the word LEVEL are there?", "30"),
    exact("zeros", "math", "How many trailing zeros does 100! have?", "24"),
    # ---- logic / trick questions
    exact("youngest", "logic", "Alice is older than Bob. Bob is older than Carl. Dana is younger than Carl. Who is the youngest?", "dana"),
    exact("bat_ball", "logic", "A bat and a ball cost 1.10 euro together. The bat costs 1.00 euro more than the ball. How many cents does the ball cost?", "5"),
    exact("sisters", "logic", "Sally has 3 brothers. Each of her brothers has 2 sisters. How many sisters does Sally have?", "1"),
    exact("days", "logic", "If today is Saturday, what day of the week will it be 100 days from today?", "monday"),
    # ---- trivial (should need almost no thinking)
    exact("two_plus_two", "trivial", "What is 2 + 2?", "4"),
    exact("capital", "trivial", "What is the capital of Japan?", "tokyo"),
    exact("color", "trivial", "What color do you get by mixing blue and yellow paint?", "green"),
    # ---- open / underspecified (no correctness check, thinking use only)
    open_("sort_open", "open", "Write a function that sorts a list."),
    open_("email_regex", "open", "Give me a regex that validates an email address."),
    open_("mutex", "open", "Explain in one sentence what a mutex is."),
]

# ---------------------------------------------------------------- API
def call(key, prompt, max_tokens):
    body = {"model": MODEL, "messages": [{"role": "user", "content": prompt}], "max_tokens": max_tokens, "stream": False}
    req = urllib.request.Request(BASE_URL + "/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=900) as r:
            data = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        data = {"error": f"HTTP {e.code}: {e.read().decode(errors='replace')[:300]}"}
    except Exception as e:
        data = {"error": f"{type(e).__name__}: {e}"}
    return data, time.time() - t0

# ---------------------------------------------------------------- correctness
def extract_code(t):
    b = re.findall(r"```(?:python|py)?\s*\n(.*?)```", t or "", re.S)
    return max(b, key=len) if b else (t or "")

def check(task, content):
    if task["cat"] == "code":
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "solution.py"), "w").write(extract_code(content))
            open(os.path.join(d, "t.py"), "w").write(task["test"])
            try:
                r = subprocess.run([sys.executable, "t.py"], cwd=d, capture_output=True, text=True, timeout=20,
                                   env={"PATH": os.environ.get("PATH", ""), "HOME": d})
            except subprocess.TimeoutExpired:
                return False, "timeout"
            if r.returncode == 0:
                return True, "tests passed"
            e = (r.stderr or r.stdout).strip().splitlines()
            return False, (e[-1] if e else "fail")[:160]
    if "answer" in task:
        m = re.findall(r"ANSWER:\s*(.+)", content or "")
        if not m:
            return False, "no ANSWER line"
        got = re.sub(r"[*$`\\{}]|boxed|text|cents?|euros?", "", m[-1]).strip().rstrip(".").strip().lower()
        return got == task["answer"], f"got {got!r}, expected {task['answer']!r}"
    return None, "not checked"

# ---------------------------------------------------------------- loop analysis
DOUBT = re.compile(r"\b(wait|hmm+|actually|let me (?:re-?)?check|double[- ]check|on second thought|let me reconsider|re-?verify)\b", re.I)

def analyse(reasoning):
    text = reasoning or ""
    words = re.findall(r"\w+", text.lower())
    sents = [re.sub(r"\s+", " ", s.strip().lower()) for s in re.split(r"[.!?\n]+", text)]
    sents = [s for s in sents if len(s) >= 25]
    rep_ratio = (1 - len(set(sents)) / len(sents)) if sents else 0.0
    grams = collections.Counter(tuple(words[i:i + 12]) for i in range(max(0, len(words) - 11)))
    top, top_n = (grams.most_common(1)[0] if grams else ((), 0))
    doubt = len(DOUBT.findall(text))
    return {"words": len(words), "repeated_sentence_ratio": round(rep_ratio, 3), "top_12gram_count": top_n,
            "top_12gram": " ".join(top)[:140], "doubt_markers": doubt,
            "doubt_per_1k_words": round(1000 * doubt / len(words), 1) if words else 0.0}

def is_loop(rec):
    return rec.get("finish") == "length" or rec.get("top_12gram_count", 0) >= 4 or rec.get("repeated_sentence_ratio", 0) >= 0.25

# ---------------------------------------------------------------- runner
def job(key, task, rep, max_tokens, raw_dir):
    data, dt = call(key, task["prompt"], max_tokens)
    rec = {"task": task["id"], "cat": task["cat"], "rep": rep, "latency_s": round(dt, 2)}
    if "error" in data or "choices" not in data:
        rec.update(ok=False, reason=str(data.get("error", data))[:200], loop=False, error=True)
        return rec
    m, u = data["choices"][0]["message"], data.get("usage", {})
    reasoning, content = m.get("reasoning_content") or "", m.get("content") or ""
    name = f"{task['id']}-{rep}"
    open(os.path.join(raw_dir, name + ".reasoning.txt"), "w").write(reasoning)
    open(os.path.join(raw_dir, name + ".answer.txt"), "w").write(content)
    out = u.get("completion_tokens", 0); think = u.get("reasoning_tokens", 0) or 0
    rec.update(finish=data["choices"][0].get("finish_reason"), out_tokens=out, thinking_tokens=think,
               answer_tokens=out - think, tok_per_s=round(out / dt, 1) if dt else None, **analyse(reasoning))
    if rec["finish"] == "length" and not content.strip():
        ok, why = (False if task["cat"] != "open" else None), "token limit hit while thinking"
    else:
        ok, why = check(task, content)
    rec.update(ok=ok, reason=why, loop=is_loop(rec))
    return rec

def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))] if xs else 0

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--max-tokens", type=int, default=16384)
    ap.add_argument("--only", default="")
    a = ap.parse_args()
    key = open(KEY_FILE).read().strip()
    tasks = [t for t in TASKS if not a.only or t["id"] in a.only.split(",")]
    out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results", "loops-" + time.strftime("%Y%m%d-%H%M%S"))
    raw_dir = os.path.join(out_dir, "raw"); os.makedirs(raw_dir)
    jobs = [(t, r) for t in tasks for r in range(1, a.reps + 1)]
    print(f"model={MODEL} thinking mode  tasks={len(tasks)} reps={a.reps} calls={len(jobs)} max_tokens={a.max_tokens}")
    recs = []
    with cf.ThreadPoolExecutor(a.workers) as ex, open(os.path.join(out_dir, "results.jsonl"), "w") as f:
        for fu in cf.as_completed([ex.submit(job, key, t, r, a.max_tokens, raw_dir) for t, r in jobs]):
            r = fu.result(); recs.append(r); f.write(json.dumps(r) + "\n"); f.flush()
            tag = "ERR " if r.get("error") else ("PASS" if r["ok"] else ("----" if r["ok"] is None else "FAIL"))
            print(f"{tag} {'LOOP' if r['loop'] else '    '} {r['task']:<12} r{r['rep']} {r['latency_s']:>6}s "
                  f"think={r.get('thinking_tokens','-')} rep12={r.get('top_12gram_count','-')} "
                  f"repSent={r.get('repeated_sentence_ratio','-')} doubt={r.get('doubt_markers','-')} | {r['reason']}")

    ok_recs = [r for r in recs if not r.get("error")]
    checked = [r for r in ok_recs if r["ok"] is not None]
    L = [f"MiniCPM thinking-loop eval  model={MODEL}  reps={a.reps}  max_tokens={a.max_tokens}  {time.strftime('%Y-%m-%d %H:%M')}", ""]
    L.append(f"runs {len(recs)}  errors {len(recs)-len(ok_recs)}  checked {len(checked)}  pass {sum(r['ok'] for r in checked)}/{len(checked)}")
    L.append(f"runaway (hit max_tokens) {sum(r.get('finish')=='length' for r in ok_recs)}   loop-flagged {sum(r['loop'] for r in ok_recs)}")
    lp = [r for r in checked if r["loop"]]; nl = [r for r in checked if not r["loop"]]
    if lp: L.append(f"pass rate WITH loop flag {sum(r['ok'] for r in lp)}/{len(lp)}   WITHOUT {sum(r['ok'] for r in nl)}/{len(nl)}")
    pt = [r["thinking_tokens"] for r in checked if r["ok"]]; ft = [r["thinking_tokens"] for r in checked if not r["ok"]]
    if pt and ft: L.append(f"median thinking tokens: passed {statistics.median(pt):.0f}   failed {statistics.median(ft):.0f}")
    L += ["", "Thinking tokens by category (median / p90 / max), pass rate, loops:"]
    for c in ["trivial", "logic", "math", "code", "open"]:
        rs = [r for r in ok_recs if r["cat"] == c]
        if not rs: continue
        tt = [r["thinking_tokens"] for r in rs]; ch = [r for r in rs if r["ok"] is not None]
        L.append(f"  {c:<8} {statistics.median(tt):>6.0f} / {pct(tt,90):>6} / {max(tt):>6}   "
                 f"pass {(str(sum(r['ok'] for r in ch))+'/'+str(len(ch))) if ch else '-'}   loops {sum(r['loop'] for r in rs)}/{len(rs)}")
    L += ["", "Per task (median thinking tokens, pass, loops):"]
    for t in tasks:
        rs = [r for r in ok_recs if r["task"] == t["id"]]
        if not rs: continue
        ch = [r for r in rs if r["ok"] is not None]
        L.append(f"  {t['id']:<12} {statistics.median(r['thinking_tokens'] for r in rs):>6.0f}   "
                 f"pass {sum(r['ok'] for r in ch) if ch else '-'}/{len(ch) if ch else '-'}   loops {sum(r['loop'] for r in rs)}/{len(rs)}")
    L += ["", "Worst 8 runs by thinking tokens:"]
    for r in sorted(ok_recs, key=lambda r: -r["thinking_tokens"])[:8]:
        L.append(f"  {r['task']}-r{r['rep']}: {r['thinking_tokens']} tok, finish={r['finish']}, ok={r['ok']}, "
                 f"12gram x{r['top_12gram_count']}, doubt={r['doubt_markers']}")
        if r["top_12gram_count"] >= 2: L.append(f"      repeated: \"{r['top_12gram']}\"")
    s = "\n".join(L); open(os.path.join(out_dir, "summary.txt"), "w").write(s + "\n")
    print("\n" + s + f"\n\nSaved: {out_dir}")

if __name__ == "__main__":
    main()
