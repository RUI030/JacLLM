"""Jach full-stack trajectories (dataset/raw/trajectory/jach.jsonl, from trajectory/jach.py) -> tool-use SFT records.

Same records as tool_use.py (chat messages + tool schemas; only assistant turns carry loss, `weight: 0` turns stay
context), with the app, its level and difficulty kept in `meta` so a recipe can filter or order by them.
Each Jach session is one trajectory; a session longer than MAX_TOKENS is cut into consecutive windows.
Everything goes to train (decided 2026-12-07): validation is done by building apps the set does not hold (rebuild
specs not in it yet, or a known app given a new skin) in the Jach harness, not by held-out sessions. `--valid-size`
still splits by app run (`split_group`) when a held-out split is wanted.
"""

import argparse, json, random, sys
from collections import Counter
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent.parent.parent))
try:                                    # token_counter moved from sft/tool_use.py to pipeline.py on later branches
    from dataset.pipeline import token_counter
except ImportError:
    from dataset.sft.tool_use import token_counter
from dataset.sft import tool_use
from dataset.sft.tool_use import build_record, fit, windows

# Setting =================================================
DS_FORMAT = "chat"
DS_NAME   = "jach-fullstack"
SOURCE    = "jach"
TASK_TYPE = "tool_use"

DS_ROOT  = f"{Path(__file__).resolve().parent}/../../../dataset"
IN_FILE  = f"{DS_ROOT}/raw/trajectory/jach.jsonl"
OUT_DIR  = f"{DS_ROOT}/sft/{TASK_TYPE}/{DS_NAME}"

OUT_FORMAT = "jsonl"
VALID_SIZE = 0.0                        # share of app runs held out as valid (0: all train, see the docstring)
SEED       = 3407
MAX_TOKENS = 32768                      # chat-template tokens incl. system prompt + tool schemas (Jach's task budget is 32k)
TOKENIZER  = tool_use.TOKENIZER

# Functions ===============================================
def record(traj: dict, msgs: list[dict], tools: list[dict], n: int, dropped: int) -> dict:
    rec  = build_record(traj, msgs, tools, n, dropped)
    meta = traj["meta"]
    rec["meta"].update(source=SOURCE, fp=meta["split_group"], app=meta["app"], level=meta["level"],
                       difficulty=meta["difficulty"], session=meta["session"], model=meta["model"], run=meta["run"])
    return rec


def jach2sft(in_file=IN_FILE, out_dir=OUT_DIR, max_tokens=MAX_TOKENS, window=True, valid_size=VALID_SIZE):
    out_dir  = Path(out_dir)
    trajs    = [json.loads(l) for l in open(in_file, encoding="utf-8")]
    n_tokens = token_counter(TOKENIZER)
    records, rejected, count = [], [], Counter()
    for traj in trajs:
        tools = traj["tools"]
        if window:
            got = list(windows(traj, None, tools, n_tokens, max_tokens))
            count["windowed"] += len(got) > 1
            records += [record(part, msgs, tools, n, 0) for part, msgs, n in got]
        else:
            got = fit(traj, None, tools, n_tokens, max_tokens)
            got = [got] if got else []
            records += [record(g[0], g[1], tools, g[2], g[3]) for g in got]
        if not got:
            rejected.append({"fp": traj["meta"]["session_id"], "reason": f"nothing within {max_tokens} tokens to train on"})
    # Split by app run: every record of one run goes to the same side.
    groups = sorted({r["meta"]["fp"] for r in records})
    random.Random(SEED).shuffle(groups)
    n_valid = max(1, round(len(groups) * valid_size)) if valid_size > 0 and len(groups) > 1 else 0
    valid   = set(groups[:n_valid])
    out_dir.mkdir(parents=True, exist_ok=True)
    counts = {}
    splits = [("train", [r for r in records if r["meta"]["fp"] not in valid])]
    if valid:
        splits.append(("valid", [r for r in records if r["meta"]["fp"] in valid]))
    (out_dir / f"valid.{OUT_FORMAT}").unlink(missing_ok=True)
    for split, rows in splits:
        random.Random(SEED).shuffle(rows)
        with (out_dir / f"{split}.{OUT_FORMAT}").open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        counts[split] = len(rows)
    with (out_dir / "rejected.jsonl").open("w", encoding="utf-8") as f:
        for row in rejected:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    tokens = sorted(r["meta"]["tokens"] for r in records)
    stat = {"records": counts, "trajectories": len(trajs), "windowed_sessions": count["windowed"], "rejected": len(rejected),
            "valid_runs": sorted(valid), "max_tokens": max_tokens,
            "tokens": {"total": sum(tokens), "median": tokens[len(tokens) // 2] if tokens else 0, "max": tokens[-1] if tokens else 0},
            "by_difficulty": dict(Counter(r["meta"]["difficulty"] for r in records)),
            "by_app": dict(Counter(r["meta"]["app"] for r in records)),
            "trained_calls": sum(r["meta"]["trained_calls"] for r in records)}
    (out_dir / "statistic.json").write_text(json.dumps(stat, indent=2) + "\n")
    print(json.dumps(stat, indent=2))


# Run =====================================================
if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--in-file", default=IN_FILE)
    cli.add_argument("--out-dir", default=OUT_DIR)
    cli.add_argument("--max-token", dest="max_tokens", type=int, default=MAX_TOKENS)
    cli.add_argument("--valid-size", type=float, default=VALID_SIZE, help="share of app runs held out as valid (default 0: all train)")
    cli.add_argument("--no-window", action="store_true", help="keep one record per session (longest whole-turn prefix) instead of windows")
    args = cli.parse_args()
    jach2sft(args.in_file, args.out_dir, args.max_tokens, window=not args.no_window, valid_size=args.valid_size)
