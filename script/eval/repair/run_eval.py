"""OSP repair eval on the held-out trajectories of code_fix/Nitin-osp-repair-traj.

Each valid record is replayed up to its last user turn and the model writes the program; the reply is
graded like the upstream harvest (jac-data-gen osp_repair): `jac check` on main.jac, then the task's
hidden tests as the main.test.jac annex. Two prompt modes:

  first  task prompt only (a first attempt, no feedback)
  traj   task + failed attempts + their errors (what the trajectory SFT trains)

Output: output/eval/code_fix/<ds>/<tag>_<mode>_<stamp>/{predictions,results}.jsonl + summary.json.
"""

import argparse, json, random, sys, time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.append(str(_HERE.parent.parent))                 # script/
from utils import jac_cli
from utils.jac_block import extract_code
from utils.model import generate_batched, load_model
from rl.graders.functions import hidden_names

# Setting =================================================
ROOT           = _HERE.parents[2]
DS             = "Nitin-osp-repair-traj"
VALID          = ROOT / "dataset" / "sft" / "code_fix" / DS / "valid.jsonl"
RAW            = ROOT / "dataset" / "raw" / "trajectory" / "osp_repair.jsonl"       # hidden tests (final.jac_tests)
OUT_ROOT       = ROOT / "output" / "eval" / "code_fix" / DS
MAX_SEQ_LENGTH = 16384
MAX_NEW_TOKENS = 6144                     # longest reference fix is ~4k tokens
TIMEOUT        = 300
MEM_GB         = 6.0


# Functions ===============================================
def prompt_of(rec: dict, mode: str) -> list[dict]:
    """Messages up to the turn the model writes; `weight` is a training key, not part of the chat."""
    msgs = rec["messages"][:2] if mode == "first" else rec["messages"][:-1]
    return [{k: v for k, v in m.items() if k != "weight"} for m in msgs]


def grade(code: str | None, tests: str) -> dict:
    """check → hidden tests (annex); status pass | test_fail | api_mismatch | check_fail | no_code | timeout | memory_cap | infra_error.

    `jac check main.jac` also checks a main.test.jac annex, so the program is checked alone first: a
    program that compiles but lacks names the hidden tests use is `api_mismatch` (0 tests passed), not
    a check failure.
    """
    names = hidden_names(tests)
    row = {"status": None, "passed": 0, "total": len(names), "detail": ""}
    if not code:
        return {**row, "status": "no_code"}
    with jac_cli.jac_workspace({"main.jac": code, "jac.toml": jac_cli.SERVER_TOML}) as ws:
        ok, text = jac_cli.check_path("main.jac", ws, TIMEOUT)
    if not ok:
        return {**row, "status": "check_fail", "detail": text[-600:]}
    files = {"main.jac": code, "main.test.jac": tests, "jac.toml": jac_cli.SERVER_TOML}
    with jac_cli.jac_workspace(files) as ws:
        ok, text = jac_cli.check_path("main.jac", ws, TIMEOUT)
        if not ok:
            return {**row, "status": "api_mismatch", "detail": text[-600:]}
        res, verdicts = jac_cli.test("main.jac", ws, TIMEOUT, int(MEM_GB * 2**30))
    passed = sum(verdicts.get(n, False) for n in names)
    status = ("timeout" if res.timed_out else "memory_cap" if res.mem_capped
              else "infra_error" if res.infra_error and passed < len(names)
              else "pass" if passed == len(names) else "test_fail")
    return {**row, "status": status, "passed": passed, "detail": (res.stdout + res.stderr)[-600:]}


def summarize(results: list[dict]) -> dict:
    n = len(results)
    status = Counter(r["status"] for r in results)
    graded = [r for r in results if r["status"] != "infra_error"]
    return {
        "n":            n,
        "pass_rate":    round(status["pass"] / len(graded), 4) if graded else None,
        "check_rate":   round(sum(r["status"] not in ("check_fail", "no_code") for r in graded) / len(graded), 4) if graded else None,
        "test_frac":    round(sum(r["passed"] / r["total"] for r in graded if r["total"]) / len(graded), 4) if graded else None,
        "status":       dict(status.most_common()),
        "by_n_history": {k: f'{sum(r["status"] == "pass" for r in results if r["n_history"] == k)}/'
                            f'{sum(r["n_history"] == k for r in results)}'
                         for k in sorted({r["n_history"] for r in results})},
    }


def grade_and_write(out: Path, recs: list[dict], replies: list[str], mode: str, tests: dict, model: str, workers: int):
    codes = [extract_code(rep) for rep in replies]
    with ThreadPoolExecutor(workers) as pool:
        graded = list(pool.map(lambda rc: grade(rc[1], tests[rc[0]["meta"]["fp"]]), zip(recs, codes)))
    results = [{"fp": r["meta"]["fp"], "n_history": r["meta"]["n_history"] if mode == "traj" else 0, **g}
               for r, g in zip(recs, graded)]
    with (out / "results.jsonl").open("w") as f:
        f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in results)
    summary = {"model": model, "mode": mode, **summarize(results)}
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary), flush=True)


def regrade(run_dir: Path, recs: list[dict], tests: dict, workers: int):
    """Re-grade a run's saved predictions (no GPU); the previous results are kept as results.prev.jsonl."""
    by_fp   = {json.loads(l)["fp"]: json.loads(l) for l in (run_dir / "predictions.jsonl").read_text().splitlines()}
    recs    = [r for r in recs if r["meta"]["fp"] in by_fp]
    mode    = next(iter(by_fp.values()))["mode"]
    model   = json.loads((run_dir / "summary.json").read_text())["model"] if (run_dir / "summary.json").is_file() else ""
    if (run_dir / "results.jsonl").is_file():
        (run_dir / "results.jsonl").replace(run_dir / "results.prev.jsonl")
    grade_and_write(run_dir, recs, [by_fp[r["meta"]["fp"]]["reply"] for r in recs], mode, tests, model, workers)


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--adapter", help="adapter dir or merged model dir")
    cli.add_argument("--regrade", type=Path, nargs="+", help="run dirs whose predictions to re-grade (no model load)")
    cli.add_argument("--tag", default=None, help="output tag (default: adapter run name)")
    cli.add_argument("--modes", default="first,traj", help="comma list of first,traj")
    cli.add_argument("--limit", type=int, default=0)
    cli.add_argument("--data", type=Path, default=VALID, help="records to replay (default: the valid split); a train split checks what was learned")
    cli.add_argument("--sample", type=int, default=0, help="random subset of this many records (seeded), 0 = all")
    cli.add_argument("--seed", type=int, default=0)
    cli.add_argument("--batch-size", type=int, default=4)
    cli.add_argument("--workers", type=int, default=4, help="grader workers")
    args = cli.parse_args()

    recs  = [json.loads(l) for l in args.data.read_text().splitlines() if l.strip()]
    if args.sample:
        recs = random.Random(args.seed).sample(recs, min(args.sample, len(recs)))
    recs  = recs[: args.limit or None]
    tests = {}
    for l in RAW.read_text().splitlines():
        r = json.loads(l)
        tests[r["id"]] = r["final"]["jac_tests"]
    if args.regrade:
        jac_cli.purge_pg()
        jac_cli.start_pg()
        for d in args.regrade:
            regrade(d, recs, tests, args.workers)
        jac_cli.purge_pg()
        return
    if not args.adapter:
        cli.error("pass --adapter or --regrade")
    tag = args.tag or Path(args.adapter).parent.parent.name
    if args.data != VALID:
        tag += f"_{args.data.stem}{args.sample or ''}"

    model, tokenizer = load_model(args.adapter, MAX_SEQ_LENGTH)
    jac_cli.purge_pg()
    jac_cli.start_pg()                    # postgres outside any per-test cgroup scope
    for mode in args.modes.split(","):
        out = OUT_ROOT / f"{tag}_{mode}_{datetime.now():%m-%d_%H-%M}"
        out.mkdir(parents=True, exist_ok=True)
        prompts = [prompt_of(r, mode) for r in recs]
        order   = sorted(range(len(recs)), key=lambda i: sum(len(m["content"]) for m in prompts[i]))
        replies = [None] * len(recs)
        t0 = time.time()
        for s in range(0, len(order), args.batch_size):
            idx = order[s : s + args.batch_size]
            for i, rep in zip(idx, generate_batched(model, tokenizer, [prompts[i] for i in idx], max_new_tokens=MAX_NEW_TOKENS)):
                replies[i] = rep
            print(f"[{mode}] generated {min(s + args.batch_size, len(order))}/{len(order)}  {time.time() - t0:.0f}s", flush=True)

        with (out / "predictions.jsonl").open("w") as f:
            for r, rep in zip(recs, replies):
                f.write(json.dumps({"fp": r["meta"]["fp"], "mode": mode, "reply": rep}, ensure_ascii=False) + "\n")

        grade_and_write(out, recs, replies, mode, tests, args.adapter, args.workers)
        jac_cli.purge_pg()
        jac_cli.start_pg()
    jac_cli.purge_pg()


if __name__ == "__main__":
    main()
