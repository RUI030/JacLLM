import difflib, hashlib, json, random, re, sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent.parent.parent))
from utils                    import jac_cli
from utils.classifier         import classify_structural as classify
from dataset.pipeline         import chat_style, load_prompts, report, split_and_write, token_counter

# Setting =================================================
DS_FORMAT    = "jac"
DS_NAME      = "Nitin-osp-repair-traj"
SOURCE       = "agent"
TASK_TYPE    = "code_fix"

DS_ROOT = f"{Path(__file__).resolve().parent}/../../../dataset"
IN_FILE = f"{DS_ROOT}/raw/trajectory/osp_repair.jsonl"     # jac-data-gen data/osp_repair/trajectory.jsonl (3153bcf5)
RECHECK = f"{DS_ROOT}/raw/trajectory/osp_repair.recheck.jsonl"     # cache: `jac check` of every attempt, by code sha
OUT_DIR = f"{DS_ROOT}/sft/{TASK_TYPE}/{DS_NAME}"

PROMPT       = f"{Path(__file__).resolve().parent}/../template/prompt_template.json"
OUT_FORMAT   = "jsonl"
VALID_SIZE   = 0.1                      # held out by task (one record per task)
SEED         = 3407
MAX_TOKENS   = 16384                    # chat-template tokens of the whole conversation
MAX_ATTEMPTS = 4                        # failed attempts kept as history (the latest ones); older ones are dropped
MAX_ERRORS   = 3                        # `jac check` error blocks quoted per feedback turn
TOKENIZER    = "ornith-ai/Ornith-1.5-9B"
TIMEOUT      = 120
WORKERS      = 8

ERROR_CODE = re.compile(r"error\[(E\d+)\]")
ABILITY    = re.compile(r"can\s+\w+\s+with\s+(?:\w+|Root)\s+(?:entry|exit)\s*\{")

# Functions ===============================================
def sha(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def recheck(codes: list[str]) -> dict[str, dict]:
    """{sha: {ok, text}} of `jac check` on each attempt (server codespace, as the graders run it), cached in RECHECK."""
    cache = {}
    if Path(RECHECK).is_file():
        cache = {r["sha"]: r for r in map(json.loads, Path(RECHECK).read_text().splitlines())}
    todo = list({sha(c): c for c in codes if sha(c) not in cache}.items())

    def check(item):
        h, code = item
        with jac_cli.jac_workspace({"main.jac": code, "jac.toml": jac_cli.SERVER_TOML}) as ws:
            ok, text = jac_cli.check_path("main.jac", ws, TIMEOUT)
        return {"sha": h, "ok": ok, "text": text}

    with ThreadPoolExecutor(WORKERS) as pool, Path(RECHECK).open("a") as f:
        for i, r in enumerate(pool.map(check, todo), 1):
            cache[r["sha"]] = r
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
            if i % 200 == 0:
                print(f"jac check {i}/{len(todo)}", flush=True)
    return cache


def diagnostics(text: str) -> str:
    """First MAX_ERRORS error blocks of `jac check` output (location + snippet + help); warnings dropped."""
    blocks, cur = [], None
    for line in text.splitlines():
        if line.startswith(("✖", "⚠")):
            cur = [line] if line.startswith("✖") else None
            if cur:
                blocks.append(cur)
        elif cur is not None and line.strip():
            cur.append(line)
    if not blocks:
        return text.strip()
    more = f"\n(+{len(blocks) - MAX_ERRORS} more errors)" if len(blocks) > MAX_ERRORS else ""
    return "\n".join("\n".join(b) for b in blocks[:MAX_ERRORS]) + more


def lint_false_positive(error: str, code: str) -> bool:
    """The harvest's two regex lints that rejected valid programs (see jac-data-gen osp_contract).

    "visit references undefined name `T`": T is a declared edge archetype (`visit [->:T:->]`).
    "walker ability does not `visit`": a lazy `[^}]*` stopped at the first `}` (an `if { }` or an
    f-string `{x}`) before the visit; here the ability body is matched by brace depth.
    """
    if m := re.match(r"visit references undefined name `(\w+)`", error):
        return bool(re.search(rf"\bedge\s+{m.group(1)}\b", code))
    if "does not `visit` after a typed entry" in error:
        for a in ABILITY.finditer(code):
            depth, end = 1, a.end()
            while end < len(code) and depth:
                depth += {"{": 1, "}": -1}.get(code[end], 0)
                end += 1
            if re.search(r"\bvisit\s*\[", code[a.end():end]):
                return True
    return False


def attempts(traj: dict, checks: dict, dropped: Counter) -> list[tuple[str, str]]:
    """(code, error) of each real failure that carries code, oldest first; the error is re-derived where it can be.

    A program `jac check` rejects gets the full diagnostics (the harvest kept one line, no location).
    One it accepts keeps the harvest's runtime/timeout/style error, except when that error is a lint
    false positive, a postgres/initdb failure, or a compiler error that no longer reproduces: then the
    program never failed and the step is dropped. Steps without code (test-stage failures, whose
    program was not logged) are skipped: their error belongs to a program we do not have.
    """
    out = []
    for s in traj["steps"]:
        if not (s.get("code") and s.get("error")):
            continue
        code, error = s["code"].strip(), s["error"].strip()
        chk = checks[sha(code)]
        if not chk["ok"]:
            out.append((code, diagnostics(chk["text"])))
        elif ERROR_CODE.search(error):
            dropped["compiles_now"] += 1
        elif lint_false_positive(error, code):
            dropped["lint_false_positive"] += 1
        elif "initdb" in error or "postgres" in error:
            dropped["infra"] += 1
        else:
            out.append((code, error))
    return out


def messages(traj: dict, history: list[tuple[str, str]], prompts: dict, rng: random.Random) -> list[dict]:
    """Task → failed attempt → its error → ... → verified fix.

    Failed attempts are context only (`weight: 0`, see train/sft.py:tokenize_with_assistant_mask); only
    the final, test-passing program is trained.
    """
    system, wrap = chat_style(traj["id"], prompts)
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": traj["prompt"].strip()}]
    for code, error in history:
        feedback = rng.choice(prompts["code_fix_feedback"]).format(error=f"```\n{error}\n```")
        msgs += [{"role": "assistant", "content": wrap(code), "weight": 0},
                 {"role": "user",      "content": feedback}]
    msgs.append({"role": "assistant", "content": wrap(traj["final"]["code"].strip())})
    return msgs


def build_record(traj: dict, hist: list[tuple[str, str]], prompts: dict, rng: random.Random, n_tokens) -> tuple[dict | None, str]:
    """Longest history (latest attempts, at most MAX_ATTEMPTS) that fits MAX_TOKENS; (None, reason) if none does."""
    final = traj["final"]["code"].strip()
    if not hist:
        return None, "no_real_failure"
    if any(code == final for code, _ in hist):
        return None, "final_is_a_failed_attempt"
    for k in range(min(len(hist), MAX_ATTEMPTS), 0, -1):
        state = rng.getstate()
        msgs  = messages(traj, hist[-k:], prompts, rng)
        n     = n_tokens(msgs)
        if n <= MAX_TOKENS:
            break
        rng.setstate(state)                 # same feedback draws however many tries it takes
    else:
        return None, f"too_long>{MAX_TOKENS}"
    return {
        "messages": msgs,
        "meta": {
            "source":           SOURCE,
            "format":           DS_FORMAT,
            "class":            classify(final),
            "task_type":        TASK_TYPE,
            "fp":               traj["id"],
            "target_id":        traj["target_id"],
            "origin_file":      "osp_repair/trajectory.jsonl",
            "n_attempts":       traj["n_attempts"],
            "n_history":        k,
            "error_codes":      [(ERROR_CODE.search(e) or [None, "?"])[1] for _, e in hist[-k:]],   # strings: nulls break the arrow load
            "final_similarity": round(difflib.SequenceMatcher(None, hist[-1][0], final).ratio(), 3),  # < ~0.5: a rewrite, not an edit
            "fix_generator":    traj["final"]["generator"],
            "verification":     "jac_check_gate+jac_test_pass",
            "n_tokens":         n,
        },
    }, ""


def traj2code_fix(in_file=IN_FILE, out_dir=OUT_DIR, format=OUT_FORMAT):
    """One multi-turn repair conversation per task; the verified fix is the only trained turn."""
    trajs = [json.loads(l) for l in Path(in_file).read_text(encoding="utf-8").splitlines() if l.strip()]
    trajs = [t for t in trajs if t["final"].get("test_verdict") == "PASS" and t["final"].get("code")]
    if not trajs:
        raise FileNotFoundError(f"No passing trajectories in: {in_file}")

    checks   = recheck([s["code"].strip() for t in trajs for s in t["steps"] if s.get("code") and s.get("error")])
    prompts  = load_prompts(PROMPT, "system", "system_chat", "code_fix_feedback")
    n_tokens = token_counter(TOKENIZER)
    rng      = random.Random(SEED)
    rng.shuffle(trajs)

    records, rejected, dropped = [], [], Counter()
    for t in trajs:
        rec, reason = build_record(t, attempts(t, checks, dropped), prompts, rng, n_tokens)
        if rec:
            records.append(rec)
        else:
            rejected.append({"origin_file": "osp_repair/trajectory.jsonl", "origin_id": t["id"], "reason": reason})

    counts = split_and_write(records, out_dir, VALID_SIZE, format)
    with (Path(out_dir) / "rejected.jsonl").open("w", encoding="utf-8") as f:
        f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rejected)
    print("dropped steps (never failed):", dict(dropped))
    print("history attempts:", dict(sorted(Counter(r["meta"]["n_history"] for r in records).items())))
    print("rewrites (final_similarity < 0.5):", sum(r["meta"]["final_similarity"] < 0.5 for r in records))
    print("rejected:", dict(Counter(r["reason"] for r in rejected)))
    report(counts, out_dir)

# Run =====================================================
if __name__ == "__main__":
    traj2code_fix()
