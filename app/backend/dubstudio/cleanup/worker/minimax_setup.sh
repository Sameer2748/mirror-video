#!/usr/bin/env bash
set -euo pipefail
workdir="${STILLS_WORKDIR:-/workspace/stills_batch}"
mkdir -p "$workdir"
cd "$workdir"
if ! test -d model/.git; then git clone https://github.com/zibojia/MiniMax-Remover.git model; fi
git -C model fetch --depth 1 origin 28e12b450d8a72a7547b86940a4985e6ad90d75b
git -C model checkout --detach 28e12b450d8a72a7547b86940a4985e6ad90d75b
python -m venv --system-site-packages env
env/bin/python -m pip install 'numpy==1.26.4' 'opencv-python-headless<4.12' diffusers==0.33.1 huggingface-hub==0.32.4 accelerate==0.30.1 einops scipy pillow safetensors google-auth openpyxl
env/bin/python -m pip install --no-deps torchvision==0.24.1
PYTHONPATH=model env/bin/python -c 'import torch; from pipeline_minimax_remover import Minimax_Remover_Pipeline; assert torch.cuda.is_available(); print(torch.cuda.get_device_name())'
export HF_HUB_DOWNLOAD_TIMEOUT=90
env/bin/python -c 'from huggingface_hub import snapshot_download; snapshot_download("zibojia/minimax-remover", allow_patterns=["transformer/*","vae/*","scheduler/*"], local_dir="weights", max_workers=3)'
touch ready
