# -*- coding: utf-8 -*-
"""
Сборка ОДНОГО архива для проверки дообучения преподавателем: dist/career-agent.zip.

Внутри — всё для уровней проверки 1–3 (см. CHECKING.md): код, тесты, отчёт, итоговые
обучающие датасеты, отчёты прогонов, адаптеры gguf, базовая модель, llama.cpp, база вакансий.

Обезличивание: данные резюме тестового пользователя (имя, фамилия, работодатель, вуз,
ник GitHub) в копии для архива заменяются на вымышленные — во всех текстовых файлах,
включая JSON-экранированные строки датасетов. PDF отчёта пересобирается из обезличенного
markdown. Файлы на диске не меняются.

НЕ входят: .env и .env.example, скрипты сборки (этот файл, md_to_pdf.py), резюме PDF,
учётные записи и диалоги (users/sessions/tracker.db), письма, профили пользователей u*,
инструкции по запуску обучения на чужом ПК, HF-веса
адаптеров, промежуточные логи и файлы сбора данных, сырые датасеты (Raw_Jobs.csv и т.п.).

Запуск:  .venv\\Scripts\\python tools\\pack_for_review.py
"""
import glob
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import zipfile

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIST = os.path.join(PROJECT, "dist")
ARCHIVE = "career-agent.zip"
ROOT = "career-agent"

FILES = [
    "README.md", "CHECKING.md", "requirements.txt",
    "run_server.bat", "run_server_local.bat", "daily_collect.bat",
    "training/qwen35_chat_template.jinja",
    "training/local_cuda/train_lora.py", "training/local_cuda/run_train.bat",
    "training/local_cuda/run_train.sh", "training/local_cuda/requirements.txt",
    "training/output/train_log.csv", "training/output/loss.png",
    "training/output_iter2/train_log.csv", "training/output_iter2/loss.png",
    "training/output_iter2/trainer_state.json",
    "data/ft/sft.jsonl", "data/ft/sft_iter2.jsonl",
    # демо-профиль по умолчанию (на него ссылаются код и тесты) — уходит обезличенным
    "data/profiles/anastasia.json",
    "data/profiles/eval-user.json", "data/profiles/synthetic.json",
    "data/semantic_index.npz", "data/semantic_meta.json",
    "data/semantic_model.joblib", "data/semantic_tfidf.npz",
    "models/Qwen3.5-4B-Q4_K_M.gguf",
    "models/career-lora.gguf", "models/career-lora-iter1.gguf",
]
DIRS = ["app", "tools", "tests", "evals", "docs", "vendor/llama-cpp"]
GLOBS = ["data/profiles/ft-*.json", "data/reports/ft_*"]
EXCLUDE = {
    "tools/pack_for_review.py", "tools/md_to_pdf.py",   # сборка архива / PDF
    "docs/cleanup_audit.md",                            # внутренний аудит
    "docs/Отчёт о дообучении модели.pdf",               # заменяется обезличенной пересборкой
}
SKIP_DIRS = {"__pycache__", ".pytest_cache"}
PDF_REPORT = ("docs/report_finetune.md", "docs/Отчёт о дообучении модели.pdf")

# Обезличивание: таблица замен лежит ЛОКАЛЬНО в data/anon_map.json (data/ не в git) —
# сами персональные данные в коде не публикуются. Формат:
#   {"replace": [["что", "на что"], ...], "check": ["что не должно остаться", ...]}
# Порядок замен важен (длинные фразы раньше их частей); основы слов покрывают падежи,
# строчные варианты — profile_id вида «имя_фамилия».
ANON_MAP = os.path.join(PROJECT, "data", "anon_map.json")


def _load_anon_map():
    if not os.path.exists(ANON_MAP):
        sys.exit("нет %s — без таблицы обезличивания архив не собирается" % ANON_MAP)
    with open(ANON_MAP, encoding="utf-8") as f:
        m = json.load(f)
    return [tuple(p) for p in m["replace"]], list(m["check"])


REPLACE, PII_CHECK = _load_anon_map()
TEXT_EXT = {".py", ".md", ".json", ".jsonl", ".txt", ".csv", ".log", ".jinja", ".bat", ".sh",
            ".html", ".js", ".css"}
# уже сжатые/бинарные — без повторного сжатия
STORED_EXT = {".gguf", ".safetensors", ".npz", ".zip", ".png", ".pdf", ".dll", ".exe"}
# каталоги, где текст обезличивается (vendor и модели — бинарные/чужие)
ANON_PREFIXES = ("app/", "tools/", "tests/", "evals/", "docs/", "data/", "training/",
                 "README.md", "CHECKING.md")


def _esc(s):
    """Строка так, как её пишет json.dumps с ensure_ascii=True (без кавычек)."""
    return json.dumps(s)[1:-1]


def _path_forms():
    """Абсолютный путь проекта во всех встречающихся в отчётах видах: обычный,
    экранированный JSON (\\\\), дважды экранированный (repr внутри JSON) и с «/».
    Заменяется на имя корня архива — локальные пути машины в архив не попадают."""
    parts = [p for p in PROJECT.replace("/", "\\").split("\\") if p]
    forms = []
    for n in (8, 4, 2, 1):           # сначала длинные экранирования
        forms.append(("\\" * n).join(parts))
    forms.append("/".join(parts))
    return forms


PATH_FORMS = _path_forms()


def anonymize(text):
    for old, new in REPLACE:
        text = text.replace(old, new).replace(_esc(old), _esc(new))
    for form in PATH_FORMS:
        text = text.replace(form, ROOT)
    return text


def pii_left(text):
    left = [t for t in PII_CHECK if t in text or _esc(t) in text]
    parent = os.path.basename(os.path.dirname(PROJECT))   # папка, где лежит проект
    if parent and parent in text:
        left.append("локальный путь")
    return left


def _rel(path):
    return os.path.relpath(path, PROJECT).replace("\\", "/")


def _walk(d):
    for base, dirs, files in os.walk(os.path.join(PROJECT, d)):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        for f in files:
            if not f.endswith(".pyc"):
                yield _rel(os.path.join(base, f))


def collect():
    out = []
    for f in FILES:
        if not os.path.isfile(os.path.join(PROJECT, f)):
            sys.exit("нет файла: " + f)
        out.append(f)
    for d in DIRS:
        out.extend(_walk(d))
    for g in GLOBS:
        hits = [_rel(p) for p in glob.glob(os.path.join(PROJECT, g)) if os.path.isfile(p)]
        if not hits:
            sys.exit("ничего не найдено по шаблону: " + g)
        out.extend(hits)
    return sorted(r for r in set(out) - EXCLUDE if not r.endswith(".log"))  # сырые логи


def snapshot_db(tmp, name):
    """Согласованный снимок SQLite (работает и при запущенном сервере)."""
    path = os.path.join(tmp, name)
    src = sqlite3.connect(os.path.join(PROJECT, "data", name))
    dst = sqlite3.connect(path)
    src.backup(dst)
    dst.close()
    src.close()
    return path


def build_pdf(tmp):
    """PDF отчёта из обезличенного markdown (картинки — рядом, как в docs/)."""
    sys.path.insert(0, os.path.join(PROJECT, "tools"))
    import md_to_pdf
    ddir = os.path.join(tmp, "docs")
    os.makedirs(ddir, exist_ok=True)
    shutil.copytree(os.path.join(PROJECT, "docs", "img"), os.path.join(ddir, "img"))
    md = os.path.join(ddir, "report_finetune.md")
    with open(os.path.join(PROJECT, PDF_REPORT[0]), encoding="utf-8") as f:
        text = anonymize(f.read())
    with open(md, "w", encoding="utf-8") as f:
        f.write(text)
    return md_to_pdf.convert(md, os.path.join(ddir, "report.pdf"))


def main():
    rels = collect()
    os.makedirs(DIST, exist_ok=True)
    path = os.path.join(DIST, ARCHIVE)
    tmp = tempfile.mkdtemp(prefix="pack_")
    t0 = time.time()
    anonymized, leaks = 0, []
    try:
        extra = [(snapshot_db(tmp, "app.db"), "data/app.db"), (build_pdf(tmp), PDF_REPORT[1])]
        with zipfile.ZipFile(path, "w", allowZip64=True) as z:
            for i, rel in enumerate(rels, 1):
                src = os.path.join(PROJECT, rel)
                ext = os.path.splitext(rel)[1].lower()
                arc = ROOT + "/" + rel
                if ext in TEXT_EXT and rel.startswith(ANON_PREFIXES):
                    with open(src, encoding="utf-8", errors="surrogateescape") as f:
                        raw = f.read()
                    text = anonymize(raw)
                    anonymized += text != raw
                    left = pii_left(text)
                    if left:
                        leaks.append((rel, left))
                    z.writestr(arc, text.encode("utf-8", errors="surrogateescape"),
                               compress_type=zipfile.ZIP_DEFLATED)
                else:
                    comp = zipfile.ZIP_STORED if ext in STORED_EXT else zipfile.ZIP_DEFLATED
                    z.write(src, arc, compress_type=comp)
                if i % 200 == 0:
                    print("  %d/%d" % (i, len(rels)), flush=True)
            for src, rel in extra:
                comp = zipfile.ZIP_STORED if rel.endswith(".pdf") else zipfile.ZIP_DEFLATED
                z.write(src, ROOT + "/" + rel, compress_type=comp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if leaks:
        os.remove(path)
        sys.exit("остались персональные данные, архив удалён: %s" % leaks)
    size = os.path.getsize(path) / 2**20
    print("%s — %d файлов (обезличено %d), %.0f МБ, %.0f с"
          % (ARCHIVE, len(rels) + 2, anonymized, size, time.time() - t0))


if __name__ == "__main__":
    main()
