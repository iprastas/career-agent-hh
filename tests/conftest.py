# -*- coding: utf-8 -*-
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# guardrails-слои и роутер зависят от режима (облако — включены, локальная дообученная
# модель — выключены). Тесты guardrails не должны зависеть от того, какой режим выбран
# в UI (data/llm_mode.json): по умолчанию — включены; тесты режимов снимают переменную.
os.environ.setdefault("GUARDS", "on")

# Серверные тесты собирают агента облачного режима, но к модели не обращаются (отказы
# пред-фильтра, сессии). Без .env (чистая копия проекта у проверяющего) имя модели
# не задано и сборка агента падает — подставляем заглушку, если MODEL нет ни в окружении,
# ни в .env. Настоящее имя из .env имеет приоритет.
from app import config as _config  # noqa: E402

if not (os.environ.get("MODEL") or _config.load_env().get("MODEL")):
    os.environ["MODEL"] = "test-model-not-called"
