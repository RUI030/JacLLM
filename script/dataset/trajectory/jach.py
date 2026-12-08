"""Jach harness runs (JacKnife `runs/<id>/`) -> trajectory JSONL (dataset/raw/trajectory/jach.jsonl).

A Jach run builds one full-stack Jac app in sessions (PLAN, TESTS, one per task, REVIEW). Each session is one
conversation; Jach logs the exact ChatML prompt of every request (`prompts.jsonl.gz`) and every reply
(`events.jsonl`). The last request of a session plus its reply is the whole conversation as the model last saw
it: Jach folds a failed reply and its results into a one-line note ("[m3.1] edit server.jac -> failed: ..."),
so failed replies are already out and the note stays as harness context.

Kept: sessions that passed, in runs whose app passed every check, from a non-Claude model (Claude runs are only
for comparison). A reply written by a teacher model (Jach takeover) keeps `weight: 0`.

Per conversation:
- the system prompt loses the preloaded `jac guide` reference (`<jac_reference>...</jac_reference>`, dropped at
  training time by design) and its rendered `# Tools` block, which the chat template renders again from `tools`;
- assistant text is split into the reply text and its `<tool_call>` blocks;
- a user turn is split into its `<tool_response>` blocks (tool results) and any other text (harness context);
  the first user turn is the task card (the prompt).

    python script/dataset/trajectory/jach.py <runs-dir>...   [--out dataset/raw/trajectory/jach.jsonl]
"""

import argparse, gzip, json, re, sys
from collections import Counter
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent.parent.parent))
from dataset.trajectory.common import mark_loops, write_trajectories

# Setting =================================================
DS_ROOT  = f"{Path(__file__).resolve().parent}/../../../dataset"
OUT_FILE = f"{DS_ROOT}/raw/trajectory/jach.jsonl"
CLAUDE   = ("claude",)                  # model specs that are comparison runs, not training data
# Runs checked by hand in a real browser (decided 2026-12-07): an app goes in only if using it shows no bugs (broken
# buttons, errors); a missing feature is fine. One entry per run: {"run": ..., "verdict": "ok" | "bug", "notes": ...}.
# A plan whose tasks are too big teaches the wrong cut (2026-12-07: a task that implements more than this many functions
# passed first try far less often; median 2 for first-try passes, 4 for retries and stalls). Such a PLAN session stays
# as context (weight 0); the task sessions that built it are kept.
MAX_TASK_IMPLEMENTS = 4
VERIFIED = f"{Path(__file__).resolve().parent}/jach_verified.json"

# Difficulty from the task level (decided 2026-12-07): the level is kept too.
#   easy   L1-2  one page, no login          medium L3-4  several components or richer interaction
#   hard   L5-6  several pages, login, per-user data     expert rebuilds (level 7): the 20 open-source app rebuilds
DIFFICULTY = {1: "easy", 2: "easy", 3: "medium", 4: "medium", 5: "hard", 6: "hard", 7: "expert"}

TURN      = re.compile(r"<\|im_start\|>(system|user|assistant)\n(.*?)(?:<\|im_end\|>\n?|$)", re.S)
CALL      = re.compile(r"<tool_call>\s*<function=([^>\s]+)>(.*?)</function>\s*</tool_call>", re.S)
PARAM     = re.compile(r"<parameter=([^>\s]+)>(.*?)</parameter>", re.S)
RESPONSE  = re.compile(r"<tool_response>\n(.*?)\n</tool_response>", re.S)
REFERENCE = re.compile(r"\s*<jac_reference>.*?</jac_reference>", re.S)
TOOLS_MD  = re.compile(r"\s*# Tools\n\nYou have access to the following functions:\n\n<tools>.*?</IMPORTANT>", re.S)
TOOL_XML  = re.compile(r"<function>\s*<name>(.*?)</name>\s*<description>(.*?)</description>\s*<parameters>(.*?)</parameters>\s*</function>", re.S)
PARAM_XML = re.compile(r"<parameter>\s*<name>(.*?)</name>\s*<type>(.*?)</type>\s*<description>(.*?)</description>\s*</parameter>", re.S)
REQUIRED  = re.compile(r"<required>(.*?)</required>", re.S)


# Functions ===============================================
def strip_nl(s: str) -> str:
    """A parameter or response value as the template wraps it: one newline before and after."""
    s = s[1:] if s.startswith("\n") else s
    return s[:-1] if s.endswith("\n") else s


def tool_schemas(system: str) -> list[dict]:
    """The `<tools>` block of the rendered system prompt -> OpenAI function schemas."""
    m = re.search(r"<tools>(.*?)</tools>", system, re.S)
    tools = []
    for name, desc, params in TOOL_XML.findall(m.group(1) if m else ""):
        props = {p: {"type": t.strip(), "description": d.strip()} for p, t, d in PARAM_XML.findall(params)}
        req   = REQUIRED.search(params)
        tools.append({"type": "function", "function": {
            "name": name.strip(), "description": desc.strip(),
            "parameters": {"type": "object", "properties": props, "required": json.loads(req.group(1)) if req else []}}})
    return tools


def assistant_rows(text: str, weight: int) -> list[dict]:
    """One reply -> reply row (text before the calls) + one tool_call row per call."""
    calls = list(CALL.finditer(text))
    head  = text[:calls[0].start()] if calls else text
    tail  = text[calls[-1].end():] if calls else ""
    rows  = []
    reply = (head + ("\n" + tail if tail.strip() else "")).strip()
    if reply:
        rows.append({"role": "assistant", "mode": "reply", "content": reply})
    for c in calls:
        args = {k: strip_nl(v) for k, v in PARAM.findall(c.group(2))}
        rows.append({"role": "assistant", "mode": "tool_call", "name": c.group(1), "args": args})
    if weight == 0:
        for r in rows:
            r.update(weight=0, masked="teacher")
    return rows


def user_rows(text: str, first: bool) -> list[dict]:
    """One user turn -> tool_result rows, then the rest as harness context (the first turn is the task card)."""
    if first:
        return [{"role": "user", "mode": "prompt", "content": text.strip()}]
    rows = [{"role": "harness", "mode": "tool_result", "content": r, "status": "ok"} for r in RESPONSE.findall(text)]
    rest = RESPONSE.sub("", text).strip()
    if rest:
        rows.append({"role": "harness", "mode": "context", "content": rest})
    return rows


def conversation(prompt: str, reply: str, teacher_texts: set[str]) -> tuple[str, list[dict], list[dict]]:
    """Last prompt of a session + its reply -> (system prompt, tool schemas, rows)."""
    turns  = TURN.findall(prompt)
    system = turns[0][1] if turns and turns[0][0] == "system" else ""
    tools  = tool_schemas(system)
    clean  = TOOLS_MD.sub("", REFERENCE.sub("", system)).strip()
    rows   = [{"role": "harness", "mode": "system", "content": clean}]
    body   = turns[1:] + [("assistant", reply)]
    first  = True
    for role, text in body:
        if role == "user":
            rows += user_rows(text, first)
            first = False
        elif role == "assistant":
            rows += assistant_rows(text.strip(), 0 if text.strip() in teacher_texts else 1)
    return clean, tools, rows


def read_run(run: Path, count: Counter, verified: dict | None = None):
    """Yield one trajectory per passed session of a passed, non-Claude run (and, given `verified`, one checked "ok")."""
    if verified is not None and verified.get(run.name, {}).get("verdict") != "ok":
        count["run_not_verified"] += 1
        return
    meta  = json.loads((run / "meta.json").read_text())
    model = meta.get("model_server", "")
    if any(c in model for c in CLAUDE):
        count["run_claude"] += 1
        return
    spec  = json.loads((run / "spec.json").read_text())
    level = int(spec.get("level", 0))
    lines = [json.loads(l) for l in open(run / "events.jsonl")]
    final = [e for e in lines if e["type"] == "run" and e.get("outcome")]
    if not final or final[-1]["outcome"] != "passed" or not any(e.get("e2e") == "passed" for e in lines if e["type"] == "run"):
        count["run_not_passed"] += 1
        return
    tasks     = json.loads((run / "tasks.json").read_text()) if (run / "tasks.json").exists() else []
    big_tasks = [f"{t['id']}: {len(t.get('implements', []))}" for t in tasks if len(t.get("implements", [])) > MAX_TASK_IMPLEMENTS]
    with gzip.open(run / "prompts.jsonl.gz", "rt") as f:
        prompts = [json.loads(l)["prompt"] for l in f]
    # Requests pair with prompts by order (a resumed run restarts seq numbers); each reply follows its request.
    seg, sessions, status, n_req, teacher = 0, {}, {}, 0, set()
    pending = None
    for e in lines:
        if e["type"] == "resume":
            seg += 1
        key = (seg, e.get("session", ""))
        if e["type"] == "request":
            if n_req >= len(prompts):
                count["prompt_missing"] += 1
                return
            if e.get("prompt_chars") not in (None, len(prompts[n_req])):
                count["prompt_mismatch"] += 1
                return
            pending = (key, prompts[n_req])
            n_req += 1
        elif e["type"] == "reply" and pending:
            sessions.setdefault(pending[0], []).append((pending[1], e.get("raw", "")))
            if e.get("actor") not in ("model", None):
                teacher.add(e.get("raw", "").strip())
            pending = None
        elif e["type"] == "step" and e.get("session"):
            status[key] = e.get("status")
    for key, turns in sessions.items():
        if status.get(key) != "passed":
            count["session_not_passed"] += 1
            continue
        prompt, reply = turns[-1]
        system, tools, rows = conversation(prompt, reply, teacher)
        if key[1] == "PLAN" and big_tasks:
            for r in rows:
                if r["role"] == "assistant":
                    r.update(weight=0, masked=f"plan: task over {MAX_TASK_IMPLEMENTS} implements ({', '.join(big_tasks)})")
            count["plan_masked_big_tasks"] += 1
        count["sessions"] += 1
        count["loop_responses_masked"] += mark_loops(rows)
        yield {
            "meta": {"harness": "jach", "model": model, "session_id": f"{run.name}/{key[1]}", "segment": key[0], "parent": None,
                     "split_group": f"{spec.get('id')}/{run.name}", "run": run.name, "app": spec.get("id"), "title": spec.get("title"),
                     "level": level, "difficulty": DIFFICULTY.get(level, "unknown"), "session": key[1], "jac": meta.get("jac"),
                     "fold": meta.get("fold")},
            "tools": tools,
            "rows":  rows,
        }


# Run =====================================================
if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("runs", nargs="+", help="Jach runs folders (each holding <run-id>/ dirs) or single run dirs")
    cli.add_argument("--out", default=OUT_FILE)
    cli.add_argument("--verified", default=VERIFIED, help="JSON list of hand-checked runs; only verdict ok is kept ('' = no gate)")
    args  = cli.parse_args()
    verified = {v["run"]: v for v in json.loads(Path(args.verified).read_text())} if args.verified else None
    count = Counter()
    trajs = []
    for p in map(Path, args.runs):
        for run in ([p] if (p / "events.jsonl").exists() else sorted(d for d in p.iterdir() if (d / "events.jsonl").exists())):
            trajs += list(read_run(run, count, verified))
    print(dict(count))
    print(f"apps: {dict(Counter(t['meta']['app'] for t in trajs))}")
    write_trajectories(trajs, args.out, {"counts": dict(count)})
