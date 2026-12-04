# -*- coding: utf-8 -*-
"""
Сборка архивов для проверки дообучения преподавателем.

  dist/career-agent_finetune.zip  — проект: код, тесты, отчёт, датасеты дообучения,
                                    отчёты прогонов, адаптеры gguf (уровни проверки 1–2);
  dist/career-agent_runtime.zip   — тяжёлая часть для живого прогона: базовая модель,
                                    llama.cpp, база вакансий, HF-веса адаптеров (уровень 3).

Оба архива распаковываются в одну папку career-agent/ (см. CHECKING.md).

НЕ входят: .env (ключи), резюме PDF, users/sessions/tracker.db (учётные записи и диалоги),
outbox (письма), профили реальных пользователей u*, сырые датасеты Raw_Jobs.csv и т.п.

Запуск:  .venv\\Scripts\\python tools\\pack_for_review.py [--only finetune|runtime]
"""
import argparse
import glob
import os
import sqlite3
import sys
import tempfile
import time
import zipfile

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIST = os.path.join(PROJECT, "dist")
ROOT = "career-agent"          # папка верхнего уровня внутри архивов

SKIP_DIRS = {"__pycache__", ".pytest_cache"}
SKIP_FILES = {"docs/cleanup_audit.md"}   # внутренний аудит, к проверке не относится

# --- архив 1: проект + результаты дообучения ---
FINETUNE_FILES = [
    "README.md", "CHECKING.md", "requirements.txt", ".env.example",
    "run_server.bat", "run_server_local.bat",
    "training/qwen35_chat_template.jinja",
    "training/output/train_log.csv", "training/output/loss.png",
    "training/output_iter2/train_log.csv", "training/output_iter2/loss.png",
    "training/output_iter2/trainer_state.json",
    "data/profiles/anastasia.json", "data/profiles/eval-user.json",
    "data/profiles/synthetic.json",
    "models/career-lora.gguf", "models/career-lora-iter1.gguf",
]
FINETUNE_DIRS = ["app", "tools", "tests", "evals", "docs", "training/local_cuda", "data/ft"]
FINETUNE_GLOBS = ["data/profiles/ft-*.json", "data/reports/ft_*"]

# --- архив 2: рантайм локальной модели ---
RUNTIME_FILES = [
    "models/Qwen3.5-4B-Q4_K_M.gguf",
    "data/semantic_index.npz", "data/semantic_meta.json",
    "data/semantic_model.joblib", "data/semantic_tfidf.npz",
]
RUNTIME_DIRS = ["vendor/llama-cpp"]
RUNTIME_GLOBS = ["training/output/career-lora/*", "training/output_iter2/adapter_*",
                 "training/output_iter2/chat_template.jinja",
                 "training/output_iter2/tokenizer_config.json",
                 "training/output_iter2/README.md"]

# уже сжатые/бинарные — без повторного сжатия (быстрее, размер тот же)
STORED_EXT = {".gguf", ".safetensors", ".npz", ".zip", ".png", ".pdf", ".dll", ".exe"}


def _rel(path):
    return os.path.relpath(path, PROJECT).replace("\\", "/")


def _walk(d):
    for base, dirs, files in os.walk(os.path.join(PROJECT, d)):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        for f in files:
            if not f.endswith(".pyc"):
                yield _rel(os.path.join(base, f))


def collect(files, dirs, globs):
    out = []
    for f in files:
        if not os.path.isfile(os.path.join(PROJECT, f)):
            sys.exit("нет файла: " + f)
        out.append(f)
    for d in dirs:
        out.extend(_walk(d))
    for g in globs:
        hits = [_rel(p) for p in glob.glob(os.path.join(PROJECT, g)) if os.path.isfile(p)]
        if not hits:
            sys.exit("ничего не найдено по шаблону: " + g)
        out.extend(hits)
    return sorted(set(out) - SKIP_FILES)


def snapshot_db(name):
    """Согласованный снимок SQLite (работает и при запущенном сервере)."""
    tmp = os.path.join(tempfile.mkdtemp(prefix="pack_"), name)
    src = sqlite3.connect(os.path.join(PROJECT, "data", name))
    dst = sqlite3.connect(tmp)
    src.backup(dst)
    dst.close()
    src.close()
    return tmp


def write_zip(name, rels, extra=()):
    os.makedirs(DIST, exist_ok=True)
    path = os.path.join(DIST, name)
    t0 = time.time()
    with zipfile.ZipFile(path, "w", allowZip64=True) as z:
        items = [(os.path.join(PROJECT, r), r) for r in rels] + list(extra)
        for i, (src, rel) in enumerate(items, 1):
            ext = os.path.splitext(rel)[1].lower()
            comp = zipfile.ZIP_STORED if ext in STORED_EXT else zipfile.ZIP_DEFLATED
            z.write(src, ROOT + "/" + rel, compress_type=comp)
            if i % 200 == 0:
                print("  %s: %d/%d" % (name, i, len(items)), flush=True)
    size = os.path.getsize(path) / 2**20
    print("%s — %d файлов, %.0f МБ, %.0f с" % (name, len(items), size, time.time() - t0))
    return path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=["finetune", "runtime"])
    args = ap.parse_args()
    if args.only != "runtime":
        write_zip("career-agent_finetune.zip", collect(FINETUNE_FILES, FINETUNE_DIRS, FINETUNE_GLOBS))
    if args.only != "finetune":
        db = snapshot_db("app.db")
        write_zip("career-agent_runtime.zip", collect(RUNTIME_FILES, RUNTIME_DIRS, RUNTIME_GLOBS),
                  extra=[(db, "data/app.db")])
        os.remove(db)


if __name__ == "__main__":
    main()
