# -*- coding: utf-8 -*-
"""
Дообучение Qwen3.5-4B (LoRA) под карьерного агента на локальной видеокарте NVIDIA.

Сам подстраивается под карту:
- видеопамяти >= 20 ГБ -> LoRA поверх модели в bf16/fp16 (без квантования: точнее и быстрее);
- меньше -> QLoRA (модель в 4 бит);
- поддержка bf16 (RTX 30xx и новее) -> bf16, иначе fp16.

Вход (в этой же папке): sft.jsonl, qwen35_chat_template.jinja.
Выход (папка output/): career-lora.gguf (для llama-server), career-lora-hf.zip
(адаптер PEFT + train_log.csv + loss.png).
Чекпойнты — output/checkpoints каждые 25 шагов: после прерывания повторный запуск
продолжает с последнего.

  python train_lora.py                 # всё по умолчанию
  python train_lora.py --check         # только проверить окружение и данные, без обучения
  python train_lora.py --mode 4bit     # принудительно QLoRA (если не хватает памяти)
"""
import argparse
import glob
import inspect
import json
import math
import os
import random
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def find_init_adapter(path):
    """Папка адаптера итерации 1: по указанному пути, а если её там нет — поиск рядом
    (архив часто распаковывают с лишним уровнем папок: career_ft_iter2\\init_adapter,
    init_adapter\\init_adapter). Возвращает путь или ""."""
    if not path:
        return ""
    if os.path.exists(os.path.join(path, "adapter_config.json")):
        return path
    if os.path.abspath(path) != os.path.join(HERE, "init_adapter"):
        return ""  # путь задан явно — не угадываем
    for pat in ("*/init_adapter", "*/*/init_adapter", "init_adapter/*", "*/init_adapter/*"):
        for d in sorted(glob.glob(os.path.join(HERE, pat))):
            if os.path.exists(os.path.join(d, "adapter_config.json")) and \
                    os.path.exists(os.path.join(d, "adapter_model.safetensors")):
                return d
    return ""


def is_iter2_data(path):
    """Данные итерации 2 содержат примеры DAgger и «остановки» (meta.src)."""
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                if '"src": "dagger"' in line or '"src": "stop_aug"' in line:
                    return True
    except OSError:
        pass
    return False


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="Qwen/Qwen3.5-4B", help="базовая модель на Hugging Face")
    ap.add_argument("--data", default=os.path.join(HERE, "sft.jsonl"))
    ap.add_argument("--template", default=os.path.join(HERE, "qwen35_chat_template.jinja"))
    ap.add_argument("--out", default="",
                    help="папка результатов (по умолчанию output, при дообучении адаптера — output_iter2)")
    ap.add_argument("--init-adapter", default=os.path.join(HERE, "init_adapter"),
                    help="продолжить обучение готового адаптера PEFT (если папка есть)")
    ap.add_argument("--mode", default="auto", choices=["auto", "bf16", "4bit"])
    ap.add_argument("--epochs", type=float, default=0,
                    help="эпох (по умолчанию 2, при дообучении адаптера — 1)")
    ap.add_argument("--lr", type=float, default=0,
                    help="learning rate (по умолчанию 2e-4, при дообучении адаптера — 1e-4)")
    ap.add_argument("--max-len", type=int, default=0,
                    help="лимит токенов примера (по умолчанию 8192 при 20+ ГБ, иначе 6144)")
    ap.add_argument("--grad-accum", type=int, default=8)
    ap.add_argument("--lora-r", type=int, default=16)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--check", action="store_true", help="проверка окружения и данных без обучения")
    ap.add_argument("--skip-gguf", action="store_true", help="не конвертировать в gguf")
    ap.add_argument("--install-fast", action="store_true",
                    help="только поставить быстрые ядра (triton + flash-linear-attention) и выйти")
    args = ap.parse_args()
    # итерация 2: рядом лежит папка init_adapter (адаптер итерации 1) — продолжаем его
    # обучение на новых данных: 1 эпоха, lr ниже, отдельная папка результатов (в старой
    # output лежат чекпойнты итерации 1 — с них нельзя «продолжать»)
    args.init_adapter = find_init_adapter(args.init_adapter)
    cont = bool(args.init_adapter)
    if not cont and is_iter2_data(args.data):
        print("\nОШИБКА: это данные ИТЕРАЦИИ 2, но рядом нет папки init_adapter с файлом\n"
              "adapter_config.json (адаптер первой итерации). Без неё обучение пошло бы с нуля.\n"
              "Скопируйте папку init_adapter из архива career_ft_iter2.zip в папку\n  %s\n"
              "(рядом с run_train.bat) и запустите run_train.bat снова.\n" % HERE, flush=True)
        sys.exit(3)  # код 3 — ошибка настройки: run_train.bat не перезапускает обучение
    args.epochs = args.epochs or (1 if cont else 2)
    args.lr = args.lr or (1e-4 if cont else 2e-4)
    args.out = args.out or os.path.join(HERE, "output_iter2" if cont else "output")
    return args


# ------------------------------------------------------------------ быстрые ядра
# Qwen3.5 — гибрид: часть слоёв — линейное внимание Gated DeltaNet. Без пакета
# flash-linear-attention (fla, ядра на Triton) transformers считает их медленным путём на
# чистом PyTorch, и обучение идёт в разы дольше. На Windows fla работает через triton-windows,
# но это не гарантировано (версия, путь кэша, карта) — поэтому перед обучением ядро
# проверяется в отдельном процессе на прямом и обратном проходе. Не прошло — fla отключается
# и обучение идёт прежним (медленным, но проверенным) путём. NO_FLA=1 — отключить сразу.
FLA_TEST = r"""
import torch
from fla.ops.gated_delta_rule import chunk_gated_delta_rule
torch.manual_seed(0)
dev, dt = "cuda", torch.bfloat16
B, T, H, D = 1, 1999, 16, 128
q = torch.randn(B, T, H, D, device=dev, dtype=dt, requires_grad=True)
k = torch.randn(B, T, H, D, device=dev, dtype=dt, requires_grad=True)
v = torch.randn(B, T, H, D, device=dev, dtype=dt, requires_grad=True)
g = (-torch.rand(B, T, H, device=dev, dtype=torch.float32)).requires_grad_()
beta = torch.rand(B, T, H, device=dev, dtype=dt).requires_grad_()
o, _ = chunk_gated_delta_rule(q, k, v, g=g, beta=beta, use_qk_l2norm_in_kernel=True)
o.float().pow(2).mean().backward()
torch.cuda.synchronize()
ok = all(t.grad is not None and torch.isfinite(t.grad).all().item() for t in (q, k, v, g, beta))
assert ok and torch.isfinite(o).all().item(), "NaN/Inf"
print("FLA_OK")
"""


def install_fast_kernels():
    """Ставит triton(-windows) и fla. Ничего не ломает: ошибки только печатаются, а пакеты
    ставятся без зависимостей, чтобы pip не поменял уже стоящие torch/transformers."""
    import importlib.util
    if importlib.util.find_spec("fla") is not None and importlib.util.find_spec("triton") is not None:
        log("быстрые ядра уже установлены")
        return

    def pip(*pkgs):
        cmd = [sys.executable, "-m", "pip", "install", "-q"] + list(pkgs)
        r = subprocess.run(cmd)
        log("pip install %s -> %s" % (" ".join(pkgs), "ок" if r.returncode == 0 else "не удалось"))
        return r.returncode == 0

    if importlib.util.find_spec("triton") is None:
        if sys.platform == "win32":
            # версия triton-windows должна соответствовать torch (таблица из README triton-windows)
            import torch
            v = tuple(int(x) for x in torch.__version__.split("+")[0].split(".")[:2])
            pins = {(2, 6): "<3.3", (2, 7): "<3.4", (2, 8): "<3.5", (2, 9): "<3.6", (2, 10): "<3.7",
                    (2, 11): "<3.8"}
            pip("triton-windows" + pins.get(v, ""))
        else:
            pip("triton")
    pip("einops")
    pip("--no-deps", "fla-core")
    pip("--no-deps", "flash-linear-attention")


def setup_fast_kernels():
    """True — быстрые ядра fla работают и будут использованы; False — медленный путь."""
    # кэш Triton — в папке скрипта (путь без русских букв; в профиле пользователя они бывают)
    os.environ.setdefault("TRITON_CACHE_DIR", os.path.join(HERE, ".triton_cache"))
    reason = ""
    if os.environ.get("NO_FLA") == "1":
        reason = "отключены (NO_FLA=1, после повторных сбоев)"
    else:
        try:
            import importlib.util
            if importlib.util.find_spec("fla") is None:
                reason = "пакет flash-linear-attention не установлен"
        except Exception as e:
            reason = "ошибка поиска fla: %s" % e
    if not reason:
        log("проверяю быстрые ядра линейного внимания (первый раз — компиляция, до ~5 мин)…")
        try:
            r = subprocess.run([sys.executable, "-c", FLA_TEST], capture_output=True, text=True,
                               timeout=900, encoding="utf-8", errors="replace")
            if "FLA_OK" not in r.stdout:
                tail = (r.stderr or r.stdout).strip().splitlines()[-3:]
                reason = "проверка не прошла: %s" % " | ".join(tail)
        except subprocess.TimeoutExpired:
            reason = "проверка зависла (>15 мин)"
    if reason:
        sys.modules["fla"] = None  # transformers не найдёт fla и возьмёт путь на PyTorch
        log("быстрые ядра: НЕТ —", reason[:400])
        log("обучение пойдёт медленным путём (как в итерации 1) — это не ошибка")
        return False
    log("быстрые ядра: ДА (flash-linear-attention) — обучение будет быстрее")
    return True


# ------------------------------------------------------------------ окружение
def check_env(args):
    import torch
    log("Python", sys.version.split()[0], "| torch", torch.__version__)
    if not torch.cuda.is_available():
        sys.exit("ОШИБКА: PyTorch не видит видеокарту NVIDIA (torch %s). Установите сборку с CUDA: "
                 "pip install torch --index-url https://download.pytorch.org/whl/cu128 "
                 "(драйвер NVIDIA 570+)." % torch.__version__)
    p = torch.cuda.get_device_properties(0)
    vram = p.total_memory / 2 ** 30
    cap = torch.cuda.get_device_capability(0)
    bf16 = torch.cuda.is_bf16_supported()
    mode = args.mode
    if mode == "auto":
        mode = "bf16" if vram >= 20 else "4bit"
    log("GPU: %s, %.1f ГБ, compute %d.%d, bf16=%s -> режим %s"
        % (p.name, vram, cap[0], cap[1], bf16, "LoRA (без квантования)" if mode == "bf16" else "QLoRA 4-bit"))
    if not args.max_len:
        args.max_len = 8192 if vram >= 20 else 6144
    log("лимит длины примера:", args.max_len, "токенов")
    if vram < 11 and mode == "4bit":
        log("ВНИМАНИЕ: мало видеопамяти — при нехватке запустите с --max-len 4096")
    for name in ("transformers", "peft", "accelerate", "datasets"):
        mod = __import__(name)
        log(name, mod.__version__)
    if mode == "4bit":
        import bitsandbytes
        log("bitsandbytes", bitsandbytes.__version__)
    free = shutil.disk_usage(HERE).free / 2 ** 30
    log("свободно на диске: %.0f ГБ" % free)
    if free < 25:
        log("ВНИМАНИЕ: нужно ~25 ГБ (модель ~9 ГБ в кэше Hugging Face + чекпойнты)")
    return mode, (torch.bfloat16 if bf16 else torch.float16), bf16


# ------------------------------------------------------------------ данные
def load_data(args, tok):
    for p in (args.data, args.template):
        if not os.path.exists(p):
            sys.exit("ОШИБКА: не найден файл " + p + " — положите его рядом со скриптом")
    template = open(args.template, encoding="utf-8").read()
    if (tok.chat_template or "").strip() != template.strip():
        log("шаблон токенайзера отличается от шаблона gguf — используется шаблон gguf "
            "(его применяет llama-server в приложении)")
    tok.chat_template = template
    rows = [json.loads(line) for line in open(args.data, encoding="utf-8")]
    log("примеров:", len(rows))

    def encode(row):
        msgs, tools = row["messages"], row["tools"] or None
        # промпт = всё до последнего ответа + заголовок ассистента (как у llama-server)
        prompt = tok.apply_chat_template(msgs[:-1], tools=tools, tokenize=False,
                                         add_generation_prompt=True, enable_thinking=False)
        full = tok.apply_chat_template(msgs, tools=tools, tokenize=False, enable_thinking=False)
        if not full.startswith(prompt):
            return None, "prefix"
        p_ids = tok(prompt, add_special_tokens=False)["input_ids"]
        f_ids = tok(full, add_special_tokens=False)["input_ids"]
        if f_ids[:len(p_ids)] != p_ids:
            return None, "tokens"
        if len(f_ids) > args.max_len:
            return None, "too_long"
        return {"input_ids": f_ids, "labels": [-100] * len(p_ids) + f_ids[len(p_ids):],
                "attention_mask": [1] * len(f_ids)}, "ok"

    enc, stat = [], Counter()
    for r in rows:
        e, s = encode(r)
        stat[s] += 1
        if e:
            enc.append(e)
    log("разметка:", dict(stat))
    if stat["prefix"] + stat["tokens"] > len(rows) * 0.05:
        sys.exit("ОШИБКА: шаблон чата не совпал с данными (prefix/tokens) — сообщите автору")
    lens = sorted(len(e["input_ids"]) for e in enc)
    log("токенов в примере: медиана %d, максимум %d" % (lens[len(lens) // 2], lens[-1]))
    e0 = enc[0]
    log("пример цели обучения:", tok.decode([t for t, l in zip(e0["input_ids"], e0["labels"])
                                              if l != -100])[:300].replace("\n", " "))
    random.Random(args.seed).shuffle(enc)
    n_val = max(8, int(len(enc) * 0.05))
    return enc[n_val:], enc[:n_val], rows


# ------------------------------------------------------------------ модель
def load_model(args, mode, dtype):
    import torch
    from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
    from transformers import AutoModelForCausalLM, BitsAndBytesConfig
    kw = dict(dtype=dtype, device_map={"": 0})
    if mode == "4bit":
        kw["quantization_config"] = BitsAndBytesConfig(
            load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_compute_dtype=dtype,
            bnb_4bit_use_double_quant=True)
    log("загрузка модели", args.base, "(первый раз скачивается ~9 ГБ)")
    model = AutoModelForCausalLM.from_pretrained(args.base, **kw)
    model.config.use_cache = False
    if mode == "4bit":
        model = prepare_model_for_kbit_training(model, use_gradient_checkpointing=True)
    else:
        model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
        model.enable_input_require_grads()
    if args.init_adapter:
        from peft import PeftModel
        log("продолжаю обучение адаптера:", args.init_adapter)
        model = PeftModel.from_pretrained(model, args.init_adapter, is_trainable=True)
    else:
        lora = LoraConfig(r=args.lora_r, lora_alpha=args.lora_r * 2, lora_dropout=0.05,
                          bias="none", task_type="CAUSAL_LM", target_modules="all-linear")
        model = get_peft_model(model, lora)
    model.print_trainable_parameters()
    return model


def make_trainer(args, model, tok, train, val, mode, bf16, ckpt_dir):
    import torch
    from datasets import Dataset
    from transformers import DataCollatorForSeq2Seq, Trainer, TrainingArguments

    class TargetOnlyTrainer(Trainer):
        """Loss только на токенах ответа ассистента; логиты по словарю (~250k) считаются
        только для этих позиций — иначе на длинных примерах уходят гигабайты памяти."""
        def compute_loss(self, model, inputs, return_outputs=False, **kwargs):
            labels = inputs.pop("labels")
            ids = inputs["input_ids"]
            # batch=1 без паддинга: маска не нужна; без неё SDPA берёт экономное причинное
            # внимание, с ней — путь с матрицей N×N на голову (лишние гигабайты)
            mask = None
            pos = (labels[0, 1:] != -100).nonzero(as_tuple=True)[0]
            try:
                out = model(input_ids=ids, attention_mask=mask, logits_to_keep=pos, use_cache=False)
                logits = out.logits[0]
                if logits.shape[0] != pos.shape[0]:
                    raise TypeError("logits_to_keep не поддержан")
            except TypeError:
                base = model.get_base_model() if hasattr(model, "get_base_model") else model
                h = base.model(input_ids=ids, attention_mask=mask, use_cache=False).last_hidden_state
                logits = base.lm_head(h[0, pos])
                out = {"logits": logits}
            loss = torch.nn.functional.cross_entropy(logits.float(), labels[0, pos + 1])
            return (loss, out) if return_outputs else loss

    total = math.ceil(len(train) / args.grad_accum * args.epochs)
    kw = dict(
        output_dir=ckpt_dir, num_train_epochs=args.epochs, per_device_train_batch_size=1,
        per_device_eval_batch_size=1, gradient_accumulation_steps=args.grad_accum,
        learning_rate=args.lr, lr_scheduler_type="cosine", warmup_steps=max(1, int(0.05 * total)),
        weight_decay=0.0, bf16=bf16, fp16=not bf16, logging_steps=5,
        eval_strategy="steps", eval_steps=25, save_strategy="steps", save_steps=25,
        save_total_limit=2, load_best_model_at_end=True, metric_for_best_model="eval_loss",
        gradient_checkpointing=True, gradient_checkpointing_kwargs={"use_reentrant": False},
        optim="paged_adamw_8bit" if mode == "4bit" else "adamw_torch",
        report_to="none", seed=args.seed, prediction_loss_only=True, dataloader_num_workers=0)
    known = set(inspect.signature(TrainingArguments.__init__).parameters)
    dropped = [k for k in kw if k not in known]
    if dropped:
        log("параметры не поддерживаются этой версией transformers, пропущены:", dropped)
    targs = TrainingArguments(**{k: v for k, v in kw.items() if k in known})
    log("шагов оптимизации:", total)
    trainer = TargetOnlyTrainer(model=model, args=targs, train_dataset=Dataset.from_list(train),
                                eval_dataset=Dataset.from_list(val),
                                data_collator=DataCollatorForSeq2Seq(tok, padding=True,
                                                                     label_pad_token_id=-100))
    # compute_loss возвращает среднее по примеру; без этого флага transformers считает, что
    # loss уже нормирован на токены всего шага, и не делит на grad_accum (в логе — сумма x8)
    trainer.model_accepts_loss_kwargs = False
    return trainer


def save_log(trainer, out):
    hist = trainer.state.log_history
    with open(os.path.join(out, "train_log.csv"), "w", encoding="utf-8") as f:
        f.write("step,loss,eval_loss,learning_rate\n")
        for h in hist:
            f.write("%s,%s,%s,%s\n" % (h.get("step", ""), h.get("loss", ""), h.get("eval_loss", ""),
                                      h.get("learning_rate", "")))
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        tr = [(h["step"], h["loss"]) for h in hist if "loss" in h]
        ev = [(h["step"], h["eval_loss"]) for h in hist if "eval_loss" in h]
        plt.figure(figsize=(7, 4))
        if tr:
            plt.plot(*zip(*tr), label="train loss")
        if ev:
            plt.plot(*zip(*ev), marker="o", label="val loss")
        plt.xlabel("шаг"); plt.ylabel("loss"); plt.title("LoRA Qwen3.5-4B: loss")
        plt.legend(); plt.grid(alpha=.3)
        plt.savefig(os.path.join(out, "loss.png"), dpi=150, bbox_inches="tight")
    except Exception as e:
        log("график не построен:", e)


def probe(model, tok, rows):
    try:
        model.eval()
        model.config.use_cache = True
        for r in [r for r in rows if r["meta"].get("agent") == "career_agent"][:3]:
            p = tok.apply_chat_template(r["messages"][:-1], tools=r["tools"] or None, tokenize=False,
                                        add_generation_prompt=True, enable_thinking=False)
            ids = tok(p, return_tensors="pt", add_special_tokens=False).to(0)
            out = model.generate(**ids, max_new_tokens=60, do_sample=False)
            log("вопрос:", r["messages"][-2]["content"][:80])
            log("ответ :", tok.decode(out[0][ids["input_ids"].shape[1]:])[:200].replace("\n", " "))
    except Exception as e:
        log("проверка генерации пропущена:", type(e).__name__, str(e)[:200])


# ------------------------------------------------------------------ gguf
def to_gguf(args, adapter_dir, out_file):
    """Адаптер PEFT -> gguf для llama-server (скрипт convert_lora_to_gguf.py из llama.cpp)."""
    from huggingface_hub import snapshot_download
    lc = os.path.join(HERE, "llama.cpp")
    if not os.path.exists(os.path.join(lc, "convert_lora_to_gguf.py")):
        log("скачивание llama.cpp (скрипт конвертации)")
        zpath = os.path.join(HERE, "llama.cpp.zip")
        urllib.request.urlretrieve(
            "https://github.com/ggml-org/llama.cpp/archive/refs/heads/master.zip", zpath)
        with zipfile.ZipFile(zpath) as z:
            z.extractall(HERE)
        os.remove(zpath)
        shutil.move(os.path.join(HERE, "llama.cpp-master"), lc)
    base_dir = snapshot_download(args.base)
    # gguf-py берётся из папки llama.cpp (скрипт сам добавляет её в путь); torch уже стоит
    cmd = [sys.executable, os.path.join(lc, "convert_lora_to_gguf.py"), adapter_dir,
           "--base", base_dir, "--outtype", "f16", "--outfile", out_file]
    log("конвертация:", " ".join(os.path.basename(c) for c in cmd[1:3]))
    r = subprocess.run(cmd)
    return r.returncode == 0 and os.path.exists(out_file)


def main():
    args = parse_args()
    if args.install_fast:
        try:
            install_fast_kernels()
        except Exception as e:  # установка ускорения не должна мешать обучению
            log("быстрые ядра не установились:", e)
        return
    os.makedirs(args.out, exist_ok=True)
    setup_fast_kernels()  # до первого импорта transformers
    mode, dtype, bf16 = check_env(args)
    if args.init_adapter:
        log("ИТЕРАЦИЯ 2: дообучение готового адаптера (%s), эпох %g, lr %g -> %s"
            % (args.init_adapter, args.epochs, args.lr, args.out))
    from transformers import AutoTokenizer
    tok = AutoTokenizer.from_pretrained(args.base)
    train, val, rows = load_data(args, tok)
    log("train %d / val %d" % (len(train), len(val)))
    if args.check:
        log("ПРОВЕРКА ПРОЙДЕНА: окружение и данные в порядке, можно запускать обучение")
        return
    model = load_model(args, mode, dtype)
    ckpt_dir = os.path.join(args.out, "checkpoints")
    trainer = make_trainer(args, model, tok, train, val, mode, bf16, ckpt_dir)
    ckpts = glob.glob(os.path.join(ckpt_dir, "checkpoint-*"))
    if ckpts:
        log("продолжаю с чекпойнта", max(ckpts, key=lambda p: int(p.rsplit("-", 1)[1])))
    t0 = time.time()
    trainer.train(resume_from_checkpoint=bool(ckpts))
    log("обучение заняло %.1f мин" % ((time.time() - t0) / 60))
    log("валидация:", trainer.evaluate())
    save_log(trainer, args.out)
    adapter = os.path.join(args.out, "career-lora")
    model.save_pretrained(adapter)
    tok.save_pretrained(adapter)
    zpath = os.path.join(args.out, "career-lora-hf.zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for root, _, files in os.walk(adapter):
            for f in files:
                p = os.path.join(root, f)
                z.write(p, os.path.relpath(p, args.out))
        for f in ("train_log.csv", "loss.png"):
            if os.path.exists(os.path.join(args.out, f)):
                z.write(os.path.join(args.out, f), f)
    log("адаптер сохранён:", zpath)
    probe(model, tok, rows)
    if not args.skip_gguf:
        gguf = os.path.join(args.out, "career-lora.gguf")
        if to_gguf(args, adapter, gguf):
            log("ГОТОВО:", gguf)
        else:
            log("конвертация в gguf не удалась — отправьте career-lora-hf.zip, "
                "конвертацию сделаем на другом компьютере")
    log("Отправьте обратно файлы из папки %s: career-lora.gguf и career-lora-hf.zip"
        % os.path.basename(args.out))


if __name__ == "__main__":
    main()
