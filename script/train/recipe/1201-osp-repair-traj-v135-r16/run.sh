# OSP repair-trajectory SFT on the bf16 v1.35 base.
# Data first: python script/dataset/sft/code_fix_traj.py   (raw: dataset/raw/trajectory/osp_repair.jsonl)
# Log to logs/:
#   setsid nohup bash script/train/recipe/1201-osp-repair-traj-v135-r16/run.sh \
#     > logs/1201-osp-repair-traj-v135-r16.log 2>&1 < /dev/null &
# An interrupted run resumes with `train.py --resume output/adapter/1201-osp-repair-traj-v135-r16/sft/checkpoint-N`.
set -euo pipefail
cd "$(dirname "$0")/../../../.."
PY=/home/imrui/miniforge3/envs/tornith/bin/python
R=script/train/recipe/1201-osp-repair-traj-v135-r16
stamp() { echo "===== $(date '+%m-%d %H:%M:%S') $*"; }

stamp "sft"; $PY script/train/train.py --recipe $R/sft.yaml
stamp "ALL_DONE"
