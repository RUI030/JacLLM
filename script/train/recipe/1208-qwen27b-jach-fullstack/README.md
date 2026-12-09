# 1208-qwen27b-jach-fullstack

Qwen3.8-27B, trained further on the Jach full-stack agent trajectories (`dataset/sft/tool_use/jach-fullstack`), then
validated by building apps in the Jach harness ([RUI030/Jach](https://github.com/RUI030/Jach) main 84a2413) and
checking each app end to end in a browser, with a screenshot after every step. Run on 2026-12-08.

## What was trained

| | |
|---|---|
| Start model | 1123 SFT checkpoint 90 (`1123-qwen27b-r32`), merged into the bf16 Qwen3.8-27B base with `script/merge_lora_vlm.py`: `output/model/JacLLM-1123-qwen27b-ckpt90-bf16`. The merge fit in RAM (shard by shard), so this run trains a fresh LoRA rather than continuing the r32 adapter. |
| LoRA | r32, alpha 23, rslora, 7 target modules, QLoRA on the 4-bit load, `text_only: true` |
| Data | `jach-fullstack-q27b-22k` only (no older SFT sets, no held-out split) |
| Schedule | 2 epochs, 22 optimizer steps (41 packed sequences, batch 1 x grad_acc 4), lr 1e-4 linear, warmup 2, checkpoint every 5 steps |
| Time | 21:20–21:56 (about 36 min); peak RAM 53%, disk at most 62%, VRAM about 46 GB of 48 |
| Adapter | `output/adapter/1208-qwen27b-jach-fullstack/sft/adapter` (+ `checkpoint-{5,10,15,20,22}`) |
| Merged model | `output/model/JacLLM-1208-qwen27b-jach-fullstack-bf16` (16-bit LoRA merged into the 16-bit base) |
| Served | `output/gguf/JacLLM-1208-qwen27b-jach-fullstack/JacLLM-1208-qwen27b-jach-fullstack-Q4_K_M.gguf` with llama-server `--jinja -c 65536` |

Files: `sft.yaml` (recipe), `run.sh` (SFT → merge → GGUF → Q4_K_M), `watch.sh` (stops the run if RAM > 90% or disk
> 80%, and at a set time if there is no adapter yet).

### Why the data was re-windowed

The committed set is built for 32k sequences; 19 of its 78 records are over 16k and 11 are over 22.5k. Qwen3.8-27B
QLoRA r32 on the 48 GB card trains up to about 24k (26624 runs out of memory), and offloading to host RAM is not
possible on the shared 32 GB box. So `script/dataset/sft/jach_fullstack_rewindow.py` re-cut the set at 22528 tokens
into `dataset/sft/tool_use/jach-fullstack-q27b-22k` (the committed set is unchanged):

- a window ends right after an assistant reply, never inside a turn;
- every window keeps the system prompt and the task card;
- a later window starts with up to 4096 tokens of the steps before it as context only (weight 0);
- every trained assistant turn is trained in exactly one window (asserted).

One window (rebuild-planner, 26,817 tokens, 6 trained calls, whose needed context is 10 file reads) still did not fit
and is in `rejected.jsonl`, not truncated.

### Data checks

- Every record renders with the Qwen3.8 chat template, tool calls in Qwen's XML form (`<tool_call><function=…><parameter=…>`).
- `sft.py:tokenize_with_assistant_mask` ran on all records without raising; labels cover only weight-1 assistant
  turns (weight-0 turns and all non-assistant turns are -100).
- The 1123 adapter's template and the base template render all 78 records identically.
- History assistant turns render with an empty `<think>\n\n</think>` block, so this model is served with thinking off
  (Jach `JACH_THINK=0`).

### Token counts (27B tokenizer)

| | Committed set (32k) | Trained set (22k windows) |
|---|---|---|
| Records | 78 | 89 (11 records cut, 1 window rejected) |
| Tokens seen | 826,589 | 877,174 |
| Trained (unmasked) tokens | 104,115 (12.6%) | 103,080 (11.8%) |
| Masked context tokens | 722,474 | 774,094 (88.2%) |
| Trained tool calls | – | 840 |

10 apps: level1-like, level2-todo, level3-booking, level4-kanban, level5-notes-pages, level6-private-todo,
rebuild-sketchpad, liveboard, coderoom, planner. By difficulty: easy 12, medium 15, hard 15, expert 47.
100% of the set was trained, twice (2 epochs).

### Loss

| Step | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10 | 11 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Epoch 1 | 0.152 | 0.196 | 0.156 | 0.144 | 0.193 | 0.207 | 0.104 | 0.161 | 0.152 | 0.141 | 0.103 |
| Epoch 2 | 0.125 | 0.105 | 0.090 | 0.093 | 0.131 | 0.125 | 0.104 | 0.063 | 0.113 | 0.076 | 0.069 |

Mean about 0.15 in epoch 1 and 0.10 in epoch 2; grad norm 0.22–1.98. The start model already sits low on this data
(it is Jac-trained), so the drop is small; the change that matters is the tool-call format (below).

### Sample (served GGUF)

A level3-booking PLAN prompt, rendered by the served template, gets the teacher's first call:

```
<tool_call>
<function=list>
</function>
</tool_call>
```

## Validation: building apps in Jach

Nine apps, from Jach's own task specs (`jach/tasks/`) and two of the 20 hard rebuilds
(`pilot040/rebuild/`), chosen so their features are in the training data (CRUD lists, modals, pages and routing,
per-user data with login, a kanban-style board, live updates). The training apps themselves were not used.
Each app ran once per model in Jach with `JACH_PLAN=1 JACH_TUNED=1 JACH_THINK=0`, apps on Jac 0.40.2,
40 turns / 5 failures / 1 h (rebuilds 80 / 8 / 2 h). Then an independent Playwright check (`e2e` column) started a fresh copy of the
project, signed up the spec's accounts, ran every spec action with Jach's step meanings, restarted the server before
the last action, and took a screenshot after every step. The checker passed 3/3 on Jach's reference shopping app.

| App (level) | ckpt90 (before) | ckpt90 e2e | jach-fullstack (after) | after e2e |
|---|---|---|---|---|
| shopping (L2) | stalled:plan, 3 turns | 0/3 | stalled:T01,T02, 35 turns | 1/3 |
| guestbook (L2) | stalled:plan, 3 turns | 0/2 | stalled:T01, 30 turns | app does not start |
| notes-modal (L3) | stalled:plan, 3 turns | 0/3 | **passed**, tests 2/2, 23 turns | **3/3** |
| pantry (L4) | stalled:plan, 3 turns | 0/4 | stalled:T02, browser passed, 40 turns | **4/4** |
| forum (L5) | stalled:plan, 3 turns | 0/4 | **passed**, tests 6/6, 37 turns | **4/4** |
| shop-pages (L5) | stalled:plan, 3 turns | 0/3 | stalled:plan, 10 turns | app does not start |
| private-bookmarks (L6) | stalled:plan, 3 turns | 0/3 | stalled:T01, 31 turns | 0/3 |
| TaskBoard (rebuild) | stalled:plan, 3 turns | 0/5 | stalled:plan, 14 turns | 0/5 (scaffold only) |
| LivePoll (rebuild) | stalled:plan, 3 turns | 0/3 | stalled:plan, 15 turns | app does not start |
| **Total** | | **0/30** | | **12/30**, 3 apps fully working |

**Before:** ckpt90 never made a tool call in Jach. Every reply was code as plain text with no `<tool_call>`, so every
run stopped after 3 turns ("no tool call in the reply").

**After:** every reply is a proper tool call. The model works in small steps and uses `guide` / `guide_search`.
Three medium apps work end to end (notes-modal, pantry, forum). Where it fails, the cause is Jac knowledge, not
the agent loop:

- node identity: `item.id` instead of `jid(item)` (shopping, private-bookmarks);
- `entry` and `can` used as variable names (guestbook);
- Jac 0.40 typed edges without endpoints, and walker triggers other than `Root` (TaskBoard, LivePoll);
- the client auth API: `signup` is not in `@jac/runtime`, and `.success` on its result (private-bookmarks);
- the plan imports and adds tasks for names before they are declared (shop-pages);
- an `edit` whose old text is not in the file, repeated to the failure limit (LivePoll).

None of the training apps cover a Jac 0.40 typed-edge app or Jach's planning rules for declarations, so these are
data gaps for the next set.

Evidence: `Jach/runs/jf27/<arm>-<app>/` (`jach.log`, `run_dir.txt`, `e2e/results.json`, `e2e/shots/*.png`), the
driver `Jach/runs/jf27/drive.sh` and the checker `Jach/runs/jf27/e2e_check.py`.

## Follow-up runs (2026-12-09)

Two checks of whether the result above is about Jach rather than the model: the same model (epoch 2) in the pi harness
on the apps it failed in Jach, and the same 9 apps in Jach with thinking on (`JACH_THINK=1`). Same e2e checker.

| App (level) | Jach, thinking off (above) | e2e | pi (Jac 0.40, uplift) | e2e | Jach, thinking on | e2e |
|---|---|---|---|---|---|---|
| shopping (L2) | stalled:T01,T02 | 1/3 | 115 s | **3/3** | stalled:T01,T02, 41 turns | app does not start |
| guestbook (L2) | stalled:T01 | app does not start | 145 s | **2/2** | stalled:plan, 9 turns | 0/2 |
| notes-modal (L3) | **passed** | **3/3** | – | – | **passed**, 23 turns | **3/3** |
| pantry (L4) | stalled:T02 | **4/4** | – | – | stalled:T01–T03, 31 turns | app does not start |
| forum (L5) | **passed** | **4/4** | – | – | stalled:plan, 9 turns | 0/4 |
| shop-pages (L5) | stalled:plan | app does not start | 1480 s | 0/3 | stalled:T01,T02, 44 turns | app does not start |
| private-bookmarks (L6) | stalled:T01 | 0/3 | 95 s | **3/3** | stalled:T01, 59 turns | app does not start |
| TaskBoard (rebuild) | stalled:plan | 0/5 | 1 h timeout | 0/5 | stalled:plan, 20 turns | 0/5 |
| LivePoll (rebuild) | stalled:plan | app does not start | 1 h timeout | app does not start | stalled:T03,T04, tests 11/11, 240 turns | 0/3 |
| **Total** | | **12/30** | | **8/21** | | **3/30** |

**pi passes three apps that Jach stalls on** (shopping, guestbook, private-bookmarks). pi only gates on the browser;
Jach also refuses code at every write and submit (compile, wiring, descriptions, conventions such as an endpoint
returning a node, tests). The pi shopping app returns `list[Item]` nodes, which Jach's convention check refuses. The
Jach refusals checked here were real faults (a wrong id that the model's own tests caught, compile errors), so the
fix is in the data, not in Jach: regenerate the set with current Jach (34 of 78 records predate the convention rule)
and add view-object / `jid()` examples.

**Thinking on is worse in Jach (3/30 against 12/30).** It added Jac mistakes not seen with thinking off: client calls
to server functions without `await` (shopping, pantry: E1042), an unquoted `@jac/runtime` import (private-bookmarks),
`product.id` (shop-pages). Its larger first writes also fail more checks early, and in the plan phase each failure
counts toward the 5-failure limit (forum stopped after 9 turns with five real, fixed-one-at-a-time faults). The one
gain is LivePoll: thinking on finished T01 and T02 (11/11 tests) where every other run stalled at plan, but the
host console it then needed was never built. The model was trained with empty think blocks, so thinking off is the
right setting for it.

Evidence: `Jach/runs/jf27/{pi-<app>, jft-<app>}/`, the pi runs in `Jach/runs/jf27/pi/`, the driver
`Jach/runs/jf27/pi_then_think.sh` and `timing.txt`.
