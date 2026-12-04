#!/usr/bin/env bash
# Дообучение Qwen3.5-4B (LoRA) на видеокарте NVIDIA — Linux.
# Повторный запуск продолжает с последнего чекпойнта. Аргументы — в скрипт: ./run_train.sh --check
set -e
cd "$(dirname "$0")"
PYBIN=${PYTHON:-python3}
[ -x .venv/bin/python ] || "$PYBIN" -m venv .venv
PY=.venv/bin/python
$PY -m pip install -U pip
$PY -m pip install torch --index-url https://download.pytorch.org/whl/cu128
$PY -m pip install -r requirements.txt
# ускоренные ядра линейного внимания Qwen3.5 (Linux + Triton); без них медленнее, но работает
$PY -m pip install flash-linear-attention || echo "flash-linear-attention не установлен — медленный путь"
$PY train_lora.py "$@" 2>&1 | tee -a output_train.log
