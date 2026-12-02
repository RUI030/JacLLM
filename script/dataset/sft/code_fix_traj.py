import json, random, sys
from collections import Counter
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent.parent.parent))
from utils.classifier import classify_structural as classify
from dataset.pipeline import chat_style, load_prompts, report, split_and_write, token_counter

# Setting =================================================
DS_FORMAT    = "jac"
DS_NAME      = "Nitin-osp-repair-traj"
SOURCE       = "agent"
TASK_TYPE    = "code_fix"

DS_ROOT = f"{Path(__file__).resolve().parent}/../../../dataset"
IN_FILE = f"{DS_ROOT}/raw/trajectory/osp_repair.jsonl"     # jac-data-gen data/osp_repair/trajectory.jsonl (3153bcf5)
OUT_DIR = f"{DS_ROOT}/sft/{TASK_TYPE}/{DS_NAME}"

PROMPT       = f"{Path(__file__).resolve().parent}/../template/prompt_template.json"
OUT_FORMAT   = "jsonl"
VALID_SIZE   = 0.1                      # held out by task (one record per task)
SEED         = 3407
MAX_TOKENS   = 16384                    # chat-template tokens of the whole conversation
MAX_ATTEMPTS = 4                        # failed attempts kept as history (the latest ones); older ones are dropped
TOKENIZER    = "ornith-ai/Ornith-1.5-9B"

# Functions ===============================================
def attempts(traj: dict) -> list[tuple[str, str]]:
    """(code, error) of each failed attempt that carries code, oldest first.

    Steps without code (test-stage failures, whose program was not logged) are skipped: their error
    belongs to a program we do not have.
    """
    return [(s["code"].strip(), s["error"].strip()) for s in traj["steps"] if s.get("code") and s.get("error")]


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


def build_record(traj: dict, prompts: dict, rng: random.Random, n_tokens) -> tuple[dict | None, str]:
    """Longest history (latest attempts, at most MAX_ATTEMPTS) that fits MAX_TOKENS; (None, reason) if none does."""
    hist = attempts(traj)
    if not hist:
        return None, "no_attempt_with_code"
    for k in range(min(len(hist), MAX_ATTEMPTS), 0, -1):
        state = rng.getstate()
        msgs  = messages(traj, hist[-k:], prompts, rng)
        n     = n_tokens(msgs)
        if n <= MAX_TOKENS:
            break
        rng.setstate(state)                 # same feedback draws however many tries it takes
    else:
        return None, f"too_long>{MAX_TOKENS}"
    final = traj["final"]["code"]
    return {
        "messages": msgs,
        "meta": {
            "source":        SOURCE,
            "format":        DS_FORMAT,
            "class":         classify(final),
            "task_type":     TASK_TYPE,
            "fp":            traj["id"],
            "target_id":     traj["target_id"],
            "origin_file":   "osp_repair/trajectory.jsonl",
            "n_attempts":    traj["n_attempts"],
            "n_history":     k,
            "error_codes":   ",".join(s.get("error_code") or "?" for s in traj["steps"] if s.get("code") and s.get("error")).split(",")[-k:],
                             # list of strings, "?" for no code: a list with nulls breaks the arrow load
            "fix_generator": traj["final"]["generator"],
            "verification":  "jac_check_gate+jac_test_pass",
            "n_tokens":      n,
        },
    }, ""


def traj2code_fix(in_file=IN_FILE, out_dir=OUT_DIR, format=OUT_FORMAT):
    """One multi-turn repair conversation per task; the verified fix is the only trained turn."""
    trajs = [json.loads(l) for l in Path(in_file).read_text(encoding="utf-8").splitlines() if l.strip()]
    trajs = [t for t in trajs if t["final"].get("test_verdict") == "PASS" and t["final"].get("code")]
    if not trajs:
        raise FileNotFoundError(f"No passing trajectories in: {in_file}")

    prompts  = load_prompts(PROMPT, "system", "system_chat", "code_fix_feedback")
    n_tokens = token_counter(TOKENIZER)
    rng      = random.Random(SEED)
    rng.shuffle(trajs)

    records, rejected = [], []
    for t in trajs:
        rec, reason = build_record(t, prompts, rng, n_tokens)
        if rec:
            records.append(rec)
        else:
            rejected.append({"origin_file": "osp_repair/trajectory.jsonl", "origin_id": t["id"], "reason": reason})

    counts = split_and_write(records, out_dir, VALID_SIZE, format)
    with (Path(out_dir) / "rejected.jsonl").open("w", encoding="utf-8") as f:
        f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rejected)
    print("history attempts:", dict(sorted(Counter(r["meta"]["n_history"] for r in records).items())))
    print("rejected:", dict(Counter(r["reason"] for r in rejected)))
    report(counts, out_dir)

# Run =====================================================
if __name__ == "__main__":
    traj2code_fix()
