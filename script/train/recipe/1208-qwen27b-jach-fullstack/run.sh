#!/usr/bin/env bash
# 1208: SFT on jach-fullstack (sft.yaml) -> merge the LoRA into the same bf16 base (merge rule: 16-bit LoRA into the
# 16-bit base, never into 4-bit) -> GGUF bf16 -> Q4_K_M for llama-server (validation in the Jach harness).
# Prerequisite (done 2026-12-08): the bf16 base output/model/JacLLM-1123-qwen27b-ckpt90-bf16:
#   python script/merge_lora_vlm.py --base <Qwen3.8-27B snapshot> --adapter <1123 checkpoint-90> \
#     --out output/model/JacLLM-1123-qwen27b-ckpt90-bf16
# Run from anywhere, log to logs/:
#   setsid nohup bash script/train/recipe/1208-qwen27b-jach-fullstack/run.sh > logs/1208-qwen27b-jach-fullstack.log 2>&1 < /dev/null &
# Watchdog (RAM > 90% or disk > 80% stops the run): watch.sh next to this file.
# Resume an interrupted training step: python script/train/train.py --resume output/adapter/1208-qwen27b-jach-fullstack/sft/checkpoint-N
set -euo pipefail
cd "$(dirname "$0")/../../../.."
PY=${PY:-$HOME/miniforge3/envs/jacllm-27b/bin/python}
R=script/train/recipe/1208-qwen27b-jach-fullstack
BASE=output/model/JacLLM-1123-qwen27b-ckpt90-bf16
OUT=output/adapter/1208-qwen27b-jach-fullstack/sft
NAME=JacLLM-1208-qwen27b-jach-fullstack
LLAMA_CPP=${LLAMA_CPP:-$HOME/llama.cpp}
CAP=(systemd-run --user --scope -q -p MemoryMax=16G -p MemorySwapMax=0)
stamp() { echo "===== $(date '+%m-%d %H:%M:%S') $*"; }

if [ ! -f "$OUT/adapter/adapter_model.safetensors" ]; then
  stamp "sft";       PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True "${CAP[@]}" $PY script/train/train.py --recipe $R/sft.yaml
fi
stamp "merge bf16";  "${CAP[@]}" $PY script/merge_lora_vlm.py --base $BASE --adapter $OUT/adapter --out output/model/$NAME-bf16
stamp "gguf bf16";   mkdir -p output/gguf/$NAME
PYTHONPATH="$LLAMA_CPP/gguf-py" "${CAP[@]}" $PY "$LLAMA_CPP/convert_hf_to_gguf.py" output/model/$NAME-bf16 \
    --outtype bf16 --outfile output/gguf/$NAME/$NAME-bf16.gguf > output/gguf/$NAME/convert_text.log 2>&1
stamp "q4_k_m";      "${CAP[@]}" "$LLAMA_CPP/build/bin/llama-quantize" output/gguf/$NAME/$NAME-bf16.gguf \
    output/gguf/$NAME/$NAME-Q4_K_M.gguf Q4_K_M > output/gguf/$NAME/quantize.log 2>&1
rm -f output/gguf/$NAME/$NAME-bf16.gguf      # intermediate; the bf16 HF model stays
stamp "ALL_DONE"
