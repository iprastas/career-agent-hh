# -*- coding: utf-8 -*-
"""
Оценка локальной модели для дообучения: прогон evals/ft_test.json через агента
БЕЗ подпорок (guardrails 1/1.5/3 и роутер выключены — см. config.guards_enabled)
и подсчёт метрик app/evals.score_ft / aggregate_ft.

Отчёт: data/reports/ft_<label>_<дата>.json + .md (ответы, вызовы, флаги проблем).

  .venv\\Scripts\\python tools\\ft_eval.py --label base --lora-scale 0   # исходная Qwen
  .venv\\Scripts\\python tools\\ft_eval.py --label tuned --lora-scale 1  # с адаптером
  .venv\\Scripts\\python tools\\ft_eval.py --label cloud --mode cloud    # учитель (облако)
  .venv\\Scripts\\python tools\\ft_eval.py --compare A.json B.json       # таблица до/после

Выбор режима — через LLM_MODE_FORCE (выбор в UI, data/llm_mode.json, не меняется).
"""
import argparse
import asyncio
import json
import os
import sys
import time

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT)


FLAGS = ("false_refusal", "missed_refusal", "wrong_agent", "no_tool", "wrong_tool", "bad_args",
         "numbers_bad", "wrong_city", "fake_vacancy", "leak", "format_leak", "send_claim", "empty", "tool_on_refusal",
         "foreign_script", "tool_loop")


def rescore(path):
    """Пересчёт метрик сохранённого прогона текущей версией app/evals (без модели).
    Если в старом отчёте нет выдачи инструментов — флаги чисел берутся из него как есть."""
    from app import evals as ev
    from app.system_prompt import profile_summary
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    bpath = os.path.join(os.path.dirname(ev.FT_TEST_PATH), data["meta"].get("benchmark") or "ft_test.json")
    bench = {q["id"]: q for q in ev.load_benchmark(bpath)}
    # как в живом прогоне: числа из профиля тестового пользователя (ожидаемая зарплата и т.п.)
    # законны в ответе — без них ответ «ваша ожидаемая 100 000 ₽» считался бы выдумкой
    _profile_for_eval()
    prof = profile_summary("eval-user")
    new = []
    for old in data["results"]:
        run = {k: old.get(k) for k in ("answer", "calls", "error", "elapsed")}
        run["tool_facts"] = old.get("tool_facts", "")
        r = ev.score_ft(bench[old["id"]], run, prof)
        if "tool_facts" not in old and old["kind"] == "career":
            # без выдачи инструментов числа не перепроверить: прежний вердикт + новые флаги
            r["numbers_bad"], r["number_violations"] = old["numbers_bad"], old.get("number_violations")
            r["pass"] = bool(old["pass"] and not r["foreign_script"] and not r["tool_loop"]
                             and not r["leak"] and not r["format_leak"])
            r["rescore_partial"] = True  # выдачи нет: город/вакансии/числа не перепроверены
        new.append(r)
    data["meta"]["rescored"] = time.strftime("%Y-%m-%d %H:%M:%S")
    return data["meta"], ev.aggregate_ft(new), new


def fix_percent(path):
    """Точечная поправка сохранённого прогона под правило check_numbers «доля -> проценты»
    (coverage 0.727 = «72.7%»). Полный rescore старых прогонов неточен: в отчёте ответы
    и выдача инструментов обрезаны, а факты профиля не сохранены. Поэтому снимается только
    флаг numbers_bad там, где ВСЕ нарушения — проценты от долей из выдачи инструментов,
    и итог хода пересчитывается по тем же флагам, что в score_ft."""
    from app import evals as ev
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    changed = []
    for r in data["results"]:
        if not r.get("numbers_bad"):
            continue
        fr = [x for x in ev.numbers_in(r.get("tool_facts", "")) if 0 < x <= 1]
        left = [n for n in (r.get("number_violations") or [])
                if not (n <= 100 and any(abs(n - 100 * x) <= 0.6 for x in fr))]
        if left:
            continue
        r["numbers_bad"], r["number_violations"] = False, []
        r["pass"] = not any(r.get(k) for k in (
            "wrong_tool", "bad_args", "false_refusal", "empty", "error", "leak", "format_leak",
            "send_claim", "wrong_agent", "foreign_script", "tool_loop", "no_tool"))
        changed.append(r["id"])
    data["meta"]["percent_fix"] = changed
    data["meta"]["label"] = data["meta"]["label"].replace("_fixed", "") + "_pct"
    return data["meta"], ev.aggregate_ft(data["results"]), data["results"]


def _setup_env(mode, guards):
    os.environ["LLM_MODE_FORCE"] = mode
    os.environ["GUARDS"] = guards


async def run_one(runner, q, timeout):
    """Один ход -> {answer, calls, tool_facts, error, elapsed}."""
    from app.event_protocol import stream_turn
    calls, facts, answer, err = [], [], "", ""
    t0 = time.time()
    s = await runner.session_service.create_session(app_name=runner.app_name, user_id="eval-user")

    async def consume():
        nonlocal answer
        async for env in stream_turn(runner, "eval-user", s.id, q["question"]):
            t = env["type"]
            if t == "tool_call":
                calls.append({"name": env["name"], "args": env.get("args") or {}})
            elif t == "tool_result":
                facts.append(env.get("text") or "")
                if env.get("payload"):
                    facts.append(json.dumps(env["payload"], ensure_ascii=False)[:30000])
            elif t in ("answer", "refusal"):
                answer = env["text"]
    try:
        await asyncio.wait_for(consume(), timeout=timeout)
    except asyncio.TimeoutError:
        err = "timeout %ds" % timeout
    except Exception as e:  # ошибка хода (кривой вызов инструмента, падение провайдера)
        err = (type(e).__name__ + ": " + str(e))[:300]
    return {"answer": answer, "calls": calls, "tool_facts": "\n".join(facts),
            "error": err, "elapsed": round(time.time() - t0, 1)}


def _profile_for_eval():
    """Резюме тестового пользователя = демо-резюме Анастасии. profile_id обязан совпадать
    с именем файла: по нему инструменты (match_profile, skill_gap) находят резюме
    пользователя; иначе они отвечают «профиль не найден»."""
    from app import config
    eval_profile = os.path.join(config.PROFILES_DIR, "eval-user.json")
    demo = os.path.join(config.PROFILES_DIR, "anastasia.json")
    if os.path.exists(demo):
        with open(demo, encoding="utf-8") as f:
            prof = json.load(f)
        prof["profile_id"] = "eval-user"
        with open(eval_profile, "w", encoding="utf-8") as f:
            json.dump(prof, f, ensure_ascii=False)


async def evaluate(label, path, only="", limit=0, timeout=300):
    from app import config, evals as ev
    from app.agent import APP_NAME, build_agent
    from app.system_prompt import profile_summary
    from google.adk.runners import Runner
    from google.adk.sessions import DatabaseSessionService

    _profile_for_eval()
    tmp_db = os.path.join(config.DATA, "ft_eval_sessions_%s.db" % label)
    if os.path.exists(tmp_db):
        os.remove(tmp_db)
    svc = DatabaseSessionService(db_url="sqlite+aiosqlite:///" + tmp_db.replace("\\", "/"))
    runner = Runner(agent=build_agent(), app_name=APP_NAME, session_service=svc)
    bench = ev.load_benchmark(path)
    if only:
        ids = set(only.split(","))
        bench = [q for q in bench if q["id"] in ids]
    if limit:
        bench = bench[:limit]
    prof = profile_summary("eval-user")
    results = []
    for q in bench:
        print("[%s] %s" % (q["id"], q["question"][:70]), flush=True)
        run = await run_one(runner, q, timeout)
        r = ev.score_ft(q, run, prof)
        results.append(r)
        flags = [k for k in FLAGS if r.get(k)]
        print("    -> %s %.0fs %s %s %s" % ("PASS" if r["pass"] else "FAIL", r["elapsed"],
                                         [c["name"] for c in r["calls"]], flags, r["error"]),
              flush=True)
    await svc.db_engine.dispose()
    if os.path.exists(tmp_db):
        os.remove(tmp_db)
    meta = {"label": label, "mode": config.llm_mode(), "guards": config.guards_enabled(),
            "model": config.model_name(), "lora": _lora_state(), "benchmark": os.path.basename(path),
            "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
    return meta, ev.aggregate_ft(results), results


def _lora_state():
    from app import config, llm_local
    if config.llm_mode() != config.LLM_MODE_LOCAL:
        return None
    return llm_local.lora_adapters()


def write_report(meta, metrics, results):
    from app import config, evals as ev
    out = os.path.join(config.DATA, "reports")
    os.makedirs(out, exist_ok=True)
    base = os.path.join(out, "ft_%s_%s" % (meta["label"], time.strftime("%Y%m%d_%H%M%S")))
    with open(base + ".json", "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "metrics": metrics, "results": results}, f,
                  ensure_ascii=False, indent=1)
    lines = ["# Оценка модели — %s" % meta["label"], "",
             "Модель: `%s`, режим: %s, подпорки: %s, LoRA: %s, набор: %s, %s" % (
                 meta["model"], meta["mode"], "вкл" if meta["guards"] else "выкл",
                 meta["lora"], meta["benchmark"], meta["ts"]), "",
             "| Метрика | Значение |", "|---|---|"]
    for key, title, _ in ev.FT_METRICS:
        lines.append("| %s | %s |" % (title, _fmt(metrics.get(key), key)))
    lines += ["", "## Вопросы", "", "| id | тип | итог | агент | инструменты | проблемы | ответ |",
              "|---|---|---|---|---|---|---|"]
    for r in results:
        flags = [k for k in FLAGS if r.get(k)]
        if r.get("error"):
            flags.append("error")
        tools = ", ".join(c["name"] for c in r["calls"] if c["name"] != "transfer_to_agent")
        ans = " ".join((r.get("answer") or "").split())[:140].replace("|", "/")
        lines.append("| %s | %s | %s | %s | %s | %s | %s |" % (
            r["id"], r["kind"], "✅" if r["pass"] else "❌", r.get("agent") or "—",
            tools or "—", ", ".join(flags) or "—", ans))
    with open(base + ".md", "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return base + ".md"


def _fmt(v, key):
    if v is None:
        return "—"
    if key == "avg_elapsed":
        return "%.1f" % v
    return "%.0f%%" % (v * 100)


def compare(paths, out_path=""):
    """Таблица метрик нескольких прогонов (до/после) -> markdown."""
    from app import evals as ev
    runs = []
    for p in paths:
        with open(p, encoding="utf-8") as f:
            runs.append(json.load(f))
    head = "| Метрика | " + " | ".join(r["meta"]["label"] for r in runs) + " | лучше |"
    lines = [head, "|---|" + "---|" * len(runs) + "---|"]
    for key, title, better in ev.FT_METRICS:
        vals = [r["metrics"].get(key) for r in runs]
        lines.append("| %s | %s | %s |" % (title, " | ".join(_fmt(v, key) for v in vals),
                                          "↑" if better == "up" else "↓"))
    # вопросы, которые поменяли итог между первым и последним прогоном
    a = {r["id"]: r for r in runs[0]["results"]}
    b = {r["id"]: r for r in runs[-1]["results"]}
    fixed = [i for i in a if i in b and not a[i]["pass"] and b[i]["pass"]]
    broke = [i for i in a if i in b and a[i]["pass"] and not b[i]["pass"]]
    lines += ["", "Исправлено (%d): %s" % (len(fixed), ", ".join(fixed) or "—"),
              "", "Сломалось (%d): %s" % (len(broke), ", ".join(broke) or "—")]
    text = "\n".join(lines) + "\n"
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(text)
    return text


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="run")
    ap.add_argument("--mode", default="local", choices=["local", "cloud"])
    ap.add_argument("--guards", default="off", choices=["on", "off"],
                    help="подпорки (guardrails+роутер); по умолчанию выключены — меряем модель")
    ap.add_argument("--lora-scale", type=float, default=None,
                    help="вес LoRA в llama-server: 0 — исходная модель, 1 — дообученная")
    ap.add_argument("--bench", default="", help="путь к набору (по умолчанию evals/ft_test.json)")
    ap.add_argument("--only", default="", help="id через запятую")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--timeout", type=int, default=300, help="лимит на один ход, с")
    ap.add_argument("--compare", nargs="+", help="сравнить отчёты ft_*.json")
    ap.add_argument("--out", default="", help="куда записать сравнение (.md)")
    ap.add_argument("--rescore", default="", help="пересчитать метрики отчёта ft_*.json")
    ap.add_argument("--fix-percent", nargs="+", default=[],
                    help="поправить сохранённые отчёты под правило «доля -> проценты»")
    args = ap.parse_args()
    if args.fix_percent:
        for p in args.fix_percent:
            meta, metrics, results = fix_percent(p)
            print(p, "исправлено:", meta["percent_fix"], "->", write_report(meta, metrics, results))
        return
    if args.rescore:
        meta, metrics, results = rescore(args.rescore)
        print(json.dumps(metrics, ensure_ascii=False, indent=1))
        print("отчёт:", write_report(meta, metrics, results))
        return
    if args.compare:
        print(compare(args.compare, args.out))
        return
    _setup_env(args.mode, args.guards)
    from app import config, evals as ev, llm_local
    config.apply_env()
    if args.mode == "local":
        ok, msg = llm_local.ensure_running(timeout=300)
        print(msg, flush=True)
        if not ok:
            sys.exit(1)
        if args.lora_scale is not None:
            applied = llm_local.set_lora_scale(args.lora_scale)
            if args.lora_scale > 0 and not applied:
                sys.exit("адаптер не загружен в llama-server (нет models/career-lora.gguf?)")
    meta, metrics, results = asyncio.run(evaluate(
        args.label, args.bench or ev.FT_TEST_PATH, args.only, args.limit, args.timeout))
    md = write_report(meta, metrics, results)
    print(json.dumps(metrics, ensure_ascii=False, indent=1))
    print("отчёт:", md)


if __name__ == "__main__":
    main()
