# -*- coding: utf-8 -*-
"""
Конфигурация приложения: пути проекта, загрузка .env, имя модели.

Правила секретов: значения из .env попадают только в os.environ и никогда не печатаются.
apply_env() вызывается ДО импорта litellm/ADK (см. agent.py).
"""
import os

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(PROJECT, "data")
APP_DB = os.path.join(DATA, "app.db")          # датасет вакансий (read-only для инструментов)
TRACKER_DB = os.path.join(DATA, "tracker.db")  # локальный трекер откликов (единственная запись)
OUTBOX_DIR = os.path.join(DATA, "outbox")      # локальные черновики писем (никогда не отправляются)
PROFILES_DIR = os.path.join(DATA, "profiles")

_QUOTE_CHARS = ("\"", "'")

PROVIDER_PREFIXES = ("openai/", "groq/", "anthropic/", "bedrock/", "vertex_ai/")

# --- локальный режим (без интернета): llama.cpp llama-server + gguf из models/ ---
LLM_MODE_CLOUD = "cloud"
LLM_MODE_LOCAL = "local"
LOCAL_MODEL_ID = "qwen3.5-4b-local"          # имя модели для litellm/ADK (llama-server не валидирует)
LOCAL_HOST = "127.0.0.1"
LOCAL_PORT = 8080
LOCAL_API_BASE = "http://%s:%d/v1" % (LOCAL_HOST, LOCAL_PORT)
LOCAL_API_KEY = "sk-local-offline"           # litellm требует непустой ключ; запросы идут на localhost
LOCAL_GGUF = os.path.join(PROJECT, "models", "Qwen3.5-4B-Q4_K_M.gguf")
# LoRA-адаптер дообучения (gguf, см. docs/finetune.md): подключается к llama-server
# флагом --lora, если файл есть. LLAMA_LORA=<путь> — другой адаптер, LLAMA_LORA=off — без него
LOCAL_LORA = os.path.join(PROJECT, "models", "career-lora.gguf")


def local_lora():
    """Путь к адаптеру для llama-server или '' (база без дообучения)."""
    v = os.environ.get("LLAMA_LORA", "").strip()
    if v.lower() == "off":
        return ""
    p = v or LOCAL_LORA
    return p if os.path.exists(p) else ""
LLAMA_CPP_DIR = os.path.join(PROJECT, "vendor", "llama-cpp")
_MODE_FILE = "llm_mode.json"                 # в DATA: выбор режима переживает перезапуск
_BASE_KEYS = ("OPENAI_API_BASE", "OPENAI_BASE_URL")  # litellm читает оба имени


def llm_mode():
    """cloud|local: LLM_MODE_FORCE (прогоны evals/сбор данных, не трогает выбор в UI) >
    выбор из UI (DATA/llm_mode.json) > LLM_MODE из окружения > cloud."""
    import json
    forced = os.environ.get("LLM_MODE_FORCE", "").strip().lower()
    if forced in (LLM_MODE_CLOUD, LLM_MODE_LOCAL):
        return forced
    try:
        with open(os.path.join(DATA, _MODE_FILE), encoding="utf-8") as f:
            m = (json.load(f).get("mode") or "").strip().lower()
            if m in (LLM_MODE_CLOUD, LLM_MODE_LOCAL):
                return m
    except Exception:
        pass
    m = os.environ.get("LLM_MODE", "").strip().lower()
    return LLM_MODE_LOCAL if m == LLM_MODE_LOCAL else LLM_MODE_CLOUD


def guards_enabled():
    """Внешние подпорки модели: guardrails-слои 1/1.5/3 и детерминированный роутер
    (app/router.py). Включены только для облачной модели. Локальная Qwen дообучена
    (docs/finetune.md) сама отказывать вне темы, не поддаваться инъекциям, выбирать
    суб-агента и инструмент — в local-режиме всё это делает модель, без фильтров.
    GUARDS=on|off — явное переопределение (эксперименты, сравнение)."""
    g = os.environ.get("GUARDS", "").strip().lower()
    if g in ("on", "off"):
        return g == "on"
    return llm_mode() == LLM_MODE_CLOUD


def set_llm_mode(mode):
    """Запомнить режим (DATA/llm_mode.json) и обновить окружение под него."""
    import json
    if mode not in (LLM_MODE_CLOUD, LLM_MODE_LOCAL):
        raise ValueError("режим должен быть 'cloud' или 'local'")
    os.makedirs(DATA, exist_ok=True)
    with open(os.path.join(DATA, _MODE_FILE), "w", encoding="utf-8") as f:
        json.dump({"mode": mode}, f)
    apply_env()


def llm_timeout(base=60):
    """Таймаут запроса к LLM: локальная CPU-модель медленнее облачной."""
    return max(base * 2, 300) if llm_mode() == LLM_MODE_LOCAL else base


def load_env(path=None):
    """Парсинг .env: split по первому '=', кавычки снимаются. Не source-ить в bash!"""
    env = {}
    p = path or os.path.join(PROJECT, ".env")
    if not os.path.exists(p):
        return env
    for line in open(p, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in _QUOTE_CHARS:
            v = v[1:-1]
        env[k.strip()] = v
    return env


def apply_env():
    """Экспорт ключей провайдера в окружение (idempotent). Ничего не печатает.

    В local-режиме вместо провайдера подставляется локальный llama-server:
    ключ и интернет не нужны. Свои же локальные override'ы при возврате в
    облако снимаются, чтобы не перекрыть настройки .env."""
    env = load_env()
    # litellm при импорте качает карту цен моделей из интернета (офлайн — таймаут,
    # при системном socks-прокси — падение импорта); берём встроенную копию
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    if llm_mode() == LLM_MODE_LOCAL:
        # litellm сам подгружает .env (load_dotenv) и берёт OPENAI_BASE_URL РАНЬШЕ
        # OPENAI_API_BASE: без перекрытия обоих имён запрос с локальным ключом уходил
        # в облачный шлюз (aitunnel: «Недействительный токен»)
        for key in _BASE_KEYS:
            os.environ[key] = LOCAL_API_BASE
        os.environ["OPENAI_API_KEY"] = LOCAL_API_KEY
        # localhost не должен ходить через прокси: на части машин системный прокси
        # (реестр Windows) перехватывает запросы к llama-server и ломает httpx
        for key in ("NO_PROXY", "no_proxy"):
            hosts = [h.strip() for h in os.environ.get(key, "").split(",") if h.strip()]
            for host in (LOCAL_HOST, "localhost"):
                if host not in hosts:
                    hosts.append(host)
            os.environ[key] = ",".join(hosts)
        return env
    for key, ours in [(k, LOCAL_API_BASE) for k in _BASE_KEYS] + [("OPENAI_API_KEY", LOCAL_API_KEY)]:
        if os.environ.get(key) == ours:
            del os.environ[key]
    for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL"):
        if env.get(key):
            os.environ.setdefault(key, env[key])
    if env.get("OPENAI_BASE_URL"):
        # litellm читает OPENAI_API_BASE; оба имени не взаимозаменяемы между версиями
        os.environ.setdefault("OPENAI_API_BASE", env["OPENAI_BASE_URL"])
    return env


def llm_kwargs():
    """Явные endpoint/ключ для litellm/ADK: в local-режиме запрос гарантированно идёт
    в llama-server, что бы ни лежало в окружении и .env. В облаке — пусто
    (провайдер из окружения)."""
    if llm_mode() == LLM_MODE_LOCAL:
        return {"api_base": LOCAL_API_BASE, "api_key": LOCAL_API_KEY}
    return {}


def agent_gen_kwargs():
    """Параметры генерации агентов ADK. Лимит токенов — всегда: без него маленькая
    модель при обязательном вызове инструмента могла генерировать бесконечно
    (замечено: 14 000+ токенов на одном шаге). Для локальной модели — ниже температура
    (у llama-server по умолчанию 0.8 — 4B-модель сбивается в вызовах инструментов)."""
    kw = {"max_tokens": 2048}
    if llm_mode() == LLM_MODE_LOCAL:
        kw.update({"temperature": 0.3, "max_tokens": 1536})
    return kw


def model_name():
    """Имя модели с префиксом провайдера: реестр ADK резолвит по префиксу,
    'голое' имя падает с 'Model <name> not found'."""
    if llm_mode() == LLM_MODE_LOCAL:
        return "openai/" + LOCAL_MODEL_ID
    env = load_env()
    m = os.environ.get("MODEL") or env.get("MODEL", "")
    if not m:
        raise RuntimeError("MODEL не задан в .env")
    if not m.startswith(PROVIDER_PREFIXES):
        m = "openai/" + m
    return m
