"""Re-cut a built jach-fullstack set (dataset/sft/tool_use/jach-fullstack/) into shorter, overlapping windows.

For training a model whose GPU cannot take the set's 32k sequences (Qwen3.8-27B on a 48GB card trains up to about
24k) when the raw trajectories (dataset/raw/trajectory/jach.jsonl) are not at hand. Decided 2026-12-08: records
longer than `--max-token` are cut into windows of at most `--max-token`, with overlap, never inside a turn:
- a window ends right after an assistant reply (that reply's tool results open the next window);
- every window keeps the system prompt and the task card (the first user turn);
- a window after the first starts with the end of the window before it as context only (`weight: 0` on its
  assistant turns): at least the last reply and its tool results, up to `--overlap` tokens of whole turns;
- every assistant turn is trained in exactly one window, with its original weight.
Records that already fit are copied unchanged. Token counts use the chat template of `--tokenizer`.
A window still over `--max-token` (one reply whose needed context alone is too long, e.g. ten file reads) goes to
rejected.jsonl instead: the trainer would cut the end of its trained reply, and the GPU cannot take it whole.

    python script/dataset/sft/jach_fullstack_rewindow.py --tokenizer <27B dir> --max-token 22528 --out-dir <new dir>
"""

import argparse, json, sys
from collections import Counter
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent.parent.parent))

# Setting =================================================
DS_ROOT   = f"{Path(__file__).resolve().parent}/../../../dataset"
IN_FILE   = f"{DS_ROOT}/sft/tool_use/jach-fullstack/train.jsonl"
MAX_TOKENS = 22528                      # Qwen3.8-27B QLoRA r32 on 48GB trains up to ~24k (measured 2026-11-21)
OVERLAP    = 4096                       # most context tokens carried over from the window before
OUT_FORMAT = "jsonl"

# Functions ===============================================
def counter(tokenizer: str):
    from transformers import AutoTokenizer
    tok = AutoTokenizer.from_pretrained(tokenizer)
    def parsed(msgs):
        return [{**m, "tool_calls": [{**c, "function": {**c["function"], "arguments": json.loads(c["function"]["arguments"])
                                                         if isinstance(c["function"]["arguments"], str) else c["function"]["arguments"]}}
                                     for c in m["tool_calls"]]} if "tool_calls" in m else m for m in msgs]
    def n_tokens(msgs: list[dict], tools: list[dict]) -> int:
        return len(tok(tok.apply_chat_template(parsed(msgs), tools=tools, tokenize=False), add_special_tokens=False)["input_ids"])
    return n_tokens


def steps(msgs: list[dict]) -> list[list[dict]]:
    """Messages after the task card, grouped as [assistant reply, its tool results and harness notes ...]."""
    out = []
    for m in msgs[2:]:
        if m["role"] == "assistant" or not out:
            out.append([])
        out[-1].append(m)
    return out


def as_context(step: list[dict]) -> list[dict]:
    return [{**m, "weight": 0} if m["role"] == "assistant" else m for m in step]


def rewindow(rec: dict, n_tokens, max_tokens: int, overlap: int) -> list[dict]:
    msgs, tools = rec["messages"], json.loads(rec["tools"])
    n = n_tokens(msgs, tools)
    if n <= max_tokens:
        return [{**rec, "meta": {**rec["meta"], "rewindow": {"of_window": rec["meta"].get("window") or 0, "part": 0,
                                                             "of_tokens": n, "context_turns": 0}}}]
    assert msgs[0]["role"] == "system" and msgs[1]["role"] == "user", "expects system prompt + task card first"
    head, st = msgs[:2], steps(msgs)
    out, start, k = [], 0, 0
    while start < len(st):
        ctx = []
        if start > 0:                   # whole steps before `start`, newest first, within `overlap` (at least one)
            for j in range(start - 1, -1, -1):
                cand = as_context(st[j]) + ctx
                if ctx and n_tokens(head + cand, tools) - n_tokens(head, tools) > overlap:
                    break
                ctx = cand
        end, best = start, None
        while end < len(st):
            body = [m for s in st[start:end + 1] for m in s]
            last = end + 1 == len(st)
            if not last:                # end right after the reply: its tool results open the next window
                body = body[: len(body) - len(st[end]) + 1]
            msgs_w = head + ctx + body
            t = n_tokens(msgs_w, tools)
            if t > max_tokens and best:
                break
            best = (end, msgs_w, t)
            end += 1
            if t > max_tokens:          # a single reply over the limit: keep it, the trainer truncates
                break
        end, msgs_w, t = best
        if any(m["role"] == "assistant" and m.get("weight", 1) != 0 for m in msgs_w):
            meta = {**rec["meta"], "tokens": t,       # same keys and types in every record (Arrow infers one schema)
                    "trained_calls": sum(len(m.get("tool_calls", [])) for m in msgs_w
                                         if m["role"] == "assistant" and m.get("weight", 1) != 0),
                    "rewindow": {"of_window": rec["meta"].get("window") or 0, "part": k, "of_tokens": n,
                                 "context_turns": sum(m["role"] == "assistant" for m in ctx)}}
            out.append({**rec, "messages": msgs_w, "meta": meta})
        start, k = end + 1, k + 1
    return out


def main(in_file: str, out_dir: str, tokenizer: str, max_tokens: int, overlap: int) -> None:
    n_tokens = counter(tokenizer)
    recs = [json.loads(l) for l in open(in_file, encoding="utf-8")]
    out, cut = [], Counter()
    for r in recs:
        got = rewindow(r, n_tokens, max_tokens, overlap)
        cut["cut"] += len(got) > 1
        out += got
    # every trained assistant turn of the input is trained exactly once in the output
    key = lambda m: json.dumps([m.get("content"), m.get("tool_calls")], sort_keys=True)
    want = Counter(key(m) for r in recs for m in r["messages"] if m["role"] == "assistant" and m.get("weight", 1) != 0)
    got  = Counter(key(m) for r in out for m in r["messages"] if m["role"] == "assistant" and m.get("weight", 1) != 0)
    assert want == got, "trained turns changed while re-windowing"
    rejected = [r for r in out if r["meta"]["tokens"] > max_tokens]
    out = [r for r in out if r["meta"]["tokens"] <= max_tokens]
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / f"train.{OUT_FORMAT}").open("w", encoding="utf-8") as f:
        for r in out:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    with (out_dir / "rejected.jsonl").open("w", encoding="utf-8") as f:
        for r in rejected:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    tokens = sorted(r["meta"]["tokens"] for r in out)
    stat = {"records": {"train": len(out)}, "from": str(Path(in_file).resolve()), "input_records": len(recs),
            "cut_records": cut["cut"], "max_tokens": max_tokens, "overlap": overlap, "tokenizer": tokenizer,
            "tokens": {"total": sum(tokens), "median": tokens[len(tokens) // 2], "max": tokens[-1]},
            "rejected_over_max": [{"app": r["meta"]["app"], "fp": r["meta"]["fp"], "window": r["meta"]["window"], "part": r["meta"]["rewindow"]["part"],
                                   "tokens": r["meta"]["tokens"], "trained_calls": r["meta"]["trained_calls"]} for r in rejected],
            "by_difficulty": dict(Counter(r["meta"]["difficulty"] for r in out)),
            "by_app": dict(Counter(r["meta"]["app"] for r in out)),
            "trained_calls": sum(r["meta"]["trained_calls"] for r in out)}
    (out_dir / "statistic.json").write_text(json.dumps(stat, indent=2) + "\n")
    print(json.dumps(stat, indent=2))


# Run =====================================================
if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--in-file", default=IN_FILE)
    cli.add_argument("--out-dir", required=True)
    cli.add_argument("--tokenizer", required=True, help="tokenizer dir or hub id of the model to train")
    cli.add_argument("--max-token", dest="max_tokens", type=int, default=MAX_TOKENS)
    cli.add_argument("--overlap", type=int, default=OVERLAP)
    a = cli.parse_args()
    main(a.in_file, a.out_dir, a.tokenizer, a.max_tokens, a.overlap)
