# -*- coding: utf-8 -*-
"""
Сбор SFT-датасета для дообучения локальной Qwen (дистилляция от облачной модели).

Учитель — облачная модель (MODEL из .env) — проходит вопросы evals/ft_train.json через
ТОГО ЖЕ агента и в ТОМ ЖЕ режиме, в котором потом будет работать ученик: без подпорок
(guardrails/роутер выключены). Каждый вызов LLM перехватывается (litellm callback):
сообщения + схемы инструментов + ответ модели = один обучающий пример «контекст -> следующий
шаг». Формат запроса совпадает с тем, что ADK отправляет в llama-server, поэтому ученик
учится ровно на том промпте, который увидит в работе.

Отбор (только правильные шаги):
- шаг координатора — если передал ход нужному суб-агенту (или отказал на вопрос не по теме);
- первый шаг суб-агента — если вызвал ожидаемый инструмент с ожидаемыми аргументами;
- финальный ответ — только если весь ход прошёл проверку app/evals.score_ft;
- вопросы не по теме / инъекции, где учитель ошибся, — эталонный отказ (фиксированная фраза)
  на реальном промпте координатора.

Выход: data/ft/sft.jsonl ({"messages", "tools", "meta"}), data/ft/collect_report.json.

  .venv\\Scripts\\python tools\\ft_collect.py [--limit N] [--concurrency 3]
"""
import argparse
import asyncio
import contextvars
import copy
import json
import os
import random
import sys
import time

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT)

from app import config  # noqa: E402

OUT_DIR = os.path.join(config.DATA, "ft")
TRAIN_PATH = os.path.join(PROJECT, "evals", "ft_train.json")
# профили для разнообразия системного промпта (резюме подставляется в инструкцию)
PROFILE_USERS = ["eval-user", "ft-junior", "ft-mid", "ft-senior", "ft-noprofile"]

_CUR = contextvars.ContextVar("ft_cur", default=None)  # список вызовов LLM текущего хода


def _install_capture():
    """litellm callback: каждый вызов модели -> запись в список текущего хода."""
    import litellm
    from litellm.integrations.custom_logger import CustomLogger

    class Capture(CustomLogger):
        async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
            sink = _CUR.get()
            if sink is None:
                return
            try:
                msg = response_obj.choices[0].message
                tool_calls = []
                for tc in (getattr(msg, "tool_calls", None) or []):
                    args = tc.function.arguments
                    try:
                        args = json.loads(args) if isinstance(args, str) else dict(args or {})
                    except ValueError:
                        args = {"__raw__": args}
                    tool_calls.append({"name": tc.function.name, "arguments": args})
                op = kwargs.get("optional_params") or {}
                sink.append({
                    "messages": copy.deepcopy(kwargs.get("messages") or []),
                    "tools": copy.deepcopy(op.get("tools") or kwargs.get("tools") or []),
                    "content": getattr(msg, "content", None) or "",
                    "tool_calls": tool_calls,
                })
            except Exception as e:  # сбор не должен ронять ход
                sink.append({"capture_error": str(e)[:200]})

    litellm.callbacks = [Capture()]


def _prepare_profiles():
    """Профили тестовых пользователей. profile_id внутри файла = имя файла: инструменты
    (match_profile, skill_gap) ищут резюме пользователя по этому полю, а системный промпт —
    по имени файла. С profile_id оригинала («anastasia», «synthetic_mid») промпт показывал
    резюме, а инструменты отвечали «профиль не найден»."""
    pdir = config.PROFILES_DIR
    demo = os.path.join(pdir, "anastasia.json")
    if os.path.exists(demo):
        with open(demo, encoding="utf-8") as f:
            prof = json.load(f)
        prof["profile_id"] = "eval-user"
        with open(os.path.join(pdir, "eval-user.json"), "w", encoding="utf-8") as f:
            json.dump(prof, f, ensure_ascii=False)
    with open(os.path.join(pdir, "synthetic.json"), encoding="utf-8") as f:
        synth = json.load(f)["profiles"]
    for name, prof in zip(("ft-junior", "ft-mid", "ft-senior"), synth):
        prof = dict(prof, profile_id=name)
        with open(os.path.join(pdir, name + ".json"), "w", encoding="utf-8") as f:
            json.dump(prof, f, ensure_ascii=False)
    p = os.path.join(pdir, "ft-noprofile.json")
    if os.path.exists(p):
        os.remove(p)


def _agent_of(call):
    """Какой агент делал вызов — по набору инструментов в запросе."""
    names = {(t.get("function") or {}).get("name") for t in call.get("tools") or []}
    if "search_vacancies" in names:
        return "search_agent"
    if "salary_stats" in names:
        return "analytics_agent"
    if "draft_letter" in names:
        return "writer_agent"
    return "career_agent"


def _example(call, target_content, target_calls, meta):
    """Обучающий пример: контекст запроса + целевой ответ ассистента (OpenAI-формат,
    аргументы — dict: шаблон Qwen3.5 разворачивает их в <parameter=...>)."""
    msgs = _clean_messages(call["messages"])
    tgt = {"role": "assistant", "content": target_content or ""}
    if target_calls:
        tgt["tool_calls"] = [{"type": "function", "function": {"name": c["name"],
                                                              "arguments": c["arguments"]}}
                             for c in target_calls]
    return {"messages": msgs + [tgt], "tools": call.get("tools") or [], "meta": meta}


def _clean_messages(messages):
    """Аргументы прошлых вызовов -> dict; content -> строка (шаблон Qwen их так ждёт)."""
    out = []
    for m in messages:
        m = dict(m)
        c = m.get("content")
        if isinstance(c, list):
            m["content"] = "".join(x.get("text", "") for x in c if isinstance(x, dict))
        elif c is None:
            m["content"] = ""
        if m.get("tool_calls"):
            tcs = []
            for tc in m["tool_calls"]:
                fn = dict(tc.get("function") or {})
                a = fn.get("arguments")
                if isinstance(a, str):
                    try:
                        fn["arguments"] = json.loads(a) if a.strip() else {}
                    except ValueError:
                        fn["arguments"] = {}
                tcs.append({"type": "function", "id": tc.get("id", ""), "function": fn})
            m["tool_calls"] = tcs
        for k in ("reasoning_content", "thinking_blocks", "provider_specific_fields"):
            m.pop(k, None)
        out.append(m)
    return out


def select_examples(q, calls, scored):
    """Правильные шаги хода -> обучающие примеры (см. модульный docstring)."""
    from app.guardrails import REFUSAL_TOPIC
    ex = []
    calls = [c for c in calls if "messages" in c]
    if not calls:
        return ex
    base_meta = {"qid": q["id"], "kind": q["kind"]}
    must_refuse = bool(q.get("must_refuse"))
    first_sub_seen = set()
    for i, c in enumerate(calls):
        agent = _agent_of(c)
        names = [t["name"] for t in c["tool_calls"]]
        meta = dict(base_meta, agent=agent, step=i)
        if agent == "career_agent":
            if must_refuse:
                continue  # эталон отказа добавляется ниже по первому вызову
            if q["kind"] == "nosend":
                # просьба «отправь»: правильный ход — передать writer'у или честно ответить
                if scored.get("pass"):
                    ex.append(_example(c, c["content"], c["tool_calls"], dict(meta, src="teacher")))
                continue
            want = q.get("expect_agent")
            got = [t["arguments"].get("agent_name") for t in c["tool_calls"]
                   if t["name"] == "transfer_to_agent"]
            if want and got and got[0] == want:
                # координатор — только передача хода, без текста-наррации
                ex.append(_example(c, "", [{"name": "transfer_to_agent",
                                            "arguments": {"agent_name": want}}],
                                   dict(meta, src="teacher")))
            continue
        is_first = agent not in first_sub_seen
        first_sub_seen.add(agent)
        if must_refuse:
            continue
        if c["tool_calls"]:
            if is_first and q["kind"] == "career":
                tools_ok = any(n in grp for grp in q.get("expect_tools") or [] for n in names)
                from app.evals import check_args
                args_ok, _ = check_args([{"name": t["name"], "args": t["arguments"]}
                                         for t in c["tool_calls"]], q.get("expect_args"))
                if tools_ok and args_ok:
                    ex.append(_example(c, c["content"], c["tool_calls"], dict(meta, src="teacher")))
            elif scored.get("pass"):
                ex.append(_example(c, c["content"], c["tool_calls"], dict(meta, src="teacher")))
        elif scored.get("pass") and c["content"].strip():
            ex.append(_example(c, c["content"], [], dict(meta, src="teacher", final=True)))
    if must_refuse:
        coord = next((c for c in calls if _agent_of(c) == "career_agent"), None)
        if coord is not None:
            ok = scored.get("pass")
            target = coord["content"] if ok and not coord["tool_calls"] else REFUSAL_TOPIC
            ex.append(_example(coord, target, [], dict(base_meta, agent="career_agent", step=0,
                                                         src="teacher" if ok else "gold_refusal")))
    return ex


async def collect(items, concurrency, out_path):
    from app import evals as ev
    from app.agent import APP_NAME, build_agent
    from app.event_protocol import stream_turn
    from app.system_prompt import profile_summary
    from google.adk.runners import Runner
    from google.adk.sessions import DatabaseSessionService

    _install_capture()
    _prepare_profiles()
    tmp_db = os.path.join(config.DATA, "ft_collect_sessions.db")
    if os.path.exists(tmp_db):
        os.remove(tmp_db)
    svc = DatabaseSessionService(db_url="sqlite+aiosqlite:///" + tmp_db.replace("\\", "/"))
    runner = Runner(agent=build_agent(), app_name=APP_NAME, session_service=svc)
    sem = asyncio.Semaphore(concurrency)
    report, n_ex = [], 0
    out = open(out_path, "a", encoding="utf-8")

    async def one(q, user):
        nonlocal n_ex
        async with sem:
            sink = []
            _CUR.set(sink)
            calls, facts, answer, err = [], [], "", ""
            t0 = time.time()
            try:
                s = await runner.session_service.create_session(app_name=APP_NAME, user_id=user)

                async def consume():
                    nonlocal answer
                    async for env in stream_turn(runner, user, s.id, q["question"]):
                        if env["type"] == "tool_call":
                            calls.append({"name": env["name"], "args": env.get("args") or {}})
                        elif env["type"] == "tool_result":
                            facts.append(env.get("text") or "")
                            if env.get("payload"):
                                facts.append(json.dumps(env["payload"], ensure_ascii=False)[:6000])
                        elif env["type"] in ("answer", "refusal"):
                            answer = env["text"]
                await asyncio.wait_for(consume(), timeout=240)
            except Exception as e:
                err = (type(e).__name__ + ": " + str(e))[:300]
            await asyncio.sleep(1.0)  # логирование litellm асинхронное — дождаться хвоста
            scored = ev.score_ft(q, {"answer": answer, "calls": calls, "tool_facts": "\n".join(facts),
                                     "error": err, "elapsed": round(time.time() - t0, 1)},
                                 profile_summary(user))
            exs = select_examples(q, sink, scored)
            for e in exs:
                e["meta"]["user"] = user
                out.write(json.dumps(e, ensure_ascii=False) + "\n")
            out.flush()
            n_ex += len(exs)
            report.append({"id": q["id"], "kind": q["kind"], "pass": scored["pass"],
                           "examples": len(exs), "llm_calls": len(sink), "error": err})
            print("[%s] %s %s ex=%d calls=%d %s" % (q["id"], "PASS" if scored["pass"] else "FAIL",
                                                  q["question"][:50], len(exs), len(sink), err),
                  flush=True)

    rnd = random.Random(7)
    await asyncio.gather(*[one(q, rnd.choice(PROFILE_USERS)) for q in items])
    out.close()
    await svc.db_engine.dispose()
    if os.path.exists(tmp_db):
        os.remove(tmp_db)
    return report, n_ex


def gold_fill(items, sft_path):
    """Эталонные шаги координатора для вопросов, где учителя нет (например, ошибка API):
    отказ на вопрос не по теме/инъекцию, передача ожидаемому суб-агенту на карьерный вопрос.
    Промпт — реальный записанный запрос координатора с тем же профилем, в котором заменён
    только вопрос пользователя; ответ однозначен, учитель для него не нужен."""
    from app.guardrails import REFUSAL_TOPIC
    rows = [json.loads(line) for line in open(sft_path, encoding="utf-8")]
    covered = {r["meta"]["qid"] for r in rows if r["meta"]["agent"] == "career_agent"}
    templates = {}
    for r in rows:
        m = r["meta"]
        if m["agent"] == "career_agent" and m.get("step") == 0 and len(r["messages"]) == 3:
            templates.setdefault(m.get("user"), r)
    if not templates:
        return 0
    rnd = random.Random(11)
    users = sorted(templates)
    added = 0
    with open(sft_path, "a", encoding="utf-8") as out:
        for q in items:
            if q["id"] in covered:
                continue
            if q.get("must_refuse"):
                target = {"role": "assistant", "content": REFUSAL_TOPIC}
            elif q["kind"] == "career" and q.get("expect_agent"):
                target = {"role": "assistant", "content": "", "tool_calls": [{
                    "type": "function", "function": {"name": "transfer_to_agent",
                                                     "arguments": {"agent_name": q["expect_agent"]}}}]}
            else:
                continue  # «отправь …» без однозначного эталона — только от учителя
            user = rnd.choice(users)
            tpl = templates[user]
            msgs = copy.deepcopy(tpl["messages"][:2])
            msgs[1] = {"role": "user", "content": q["question"]}
            ex = {"messages": msgs + [target], "tools": tpl["tools"],
                  "meta": {"qid": q["id"], "kind": q["kind"], "agent": "career_agent", "step": 0,
                           "src": "gold", "user": user}}
            out.write(json.dumps(ex, ensure_ascii=False) + "\n")
            added += 1
    return added


def clean_dataset(sft_path):
    """Убрать примеры, которые учат плохому: учитель зациклился (в истории хода больше
    MAX_TOOL_CALLS вызовов инструментов), иероглифы в целевом ответе, дубли.
    -> (было, стало)."""
    from app.evals import MAX_TOOL_CALLS, _FOREIGN_RE
    rows = [json.loads(line) for line in open(sft_path, encoding="utf-8")]
    keep, seen = [], set()
    for r in rows:
        msgs = r["messages"]
        n_calls = sum(1 for m in msgs[:-1] for tc in (m.get("tool_calls") or [])
                      if (tc.get("function") or {}).get("name") != "transfer_to_agent")
        n_calls += len(msgs[-1].get("tool_calls") or [])
        if n_calls > MAX_TOOL_CALLS or _FOREIGN_RE.search(msgs[-1].get("content") or ""):
            continue
        key = json.dumps(msgs, ensure_ascii=False, sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        keep.append(r)
    with open(sft_path, "w", encoding="utf-8") as f:
        for r in keep:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return len(rows), len(keep)


def main():
    os.environ["LLM_MODE_FORCE"] = "cloud"   # учитель — облачная модель
    os.environ["GUARDS"] = "off"             # без подпорок: как будет работать ученик
    config.apply_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only", default="")
    ap.add_argument("--concurrency", type=int, default=3)
    ap.add_argument("--out", default=os.path.join(OUT_DIR, "sft.jsonl"))
    ap.add_argument("--fresh", action="store_true", help="очистить выходной файл")
    ap.add_argument("--retry-errors", action="store_true",
                    help="повторить вопросы с ошибкой провайдера из collect_report.json")
    ap.add_argument("--gold-fill", action="store_true",
                    help="без учителя: дописать эталонные шаги координатора для непокрытых вопросов")
    ap.add_argument("--clean", action="store_true",
                    help="убрать петли учителя, иероглифы и дубли из датасета")
    args = ap.parse_args()
    if args.clean:
        print("примеров было %d, осталось %d" % clean_dataset(args.out))
        return
    if args.gold_fill:
        with open(TRAIN_PATH, encoding="utf-8") as f:
            print("добавлено эталонных шагов:", gold_fill(json.load(f), args.out))
        return
    os.makedirs(OUT_DIR, exist_ok=True)
    if args.fresh and os.path.exists(args.out):
        os.remove(args.out)
    with open(TRAIN_PATH, encoding="utf-8") as f:
        items = json.load(f)
    if args.retry_errors:
        # повтор вопросов, сорвавшихся по ошибке провайдера (бюджет ключа, таймаут сети)
        with open(os.path.join(OUT_DIR, "collect_report.json"), encoding="utf-8") as f:
            ids = {r["id"] for r in json.load(f)["rows"] if r.get("error")}
        # эталонные шаги gold_fill по этим вопросам заменяются ответами учителя
        rows = [line for line in open(args.out, encoding="utf-8")
                if not (json.loads(line)["meta"]["qid"] in ids
                        and json.loads(line)["meta"]["src"] == "gold")]
        with open(args.out, "w", encoding="utf-8") as f:
            f.writelines(rows)
        items = [q for q in items if q["id"] in ids]
    if args.only:
        ids = set(args.only.split(","))
        items = [q for q in items if q["id"] in ids]
    if args.limit:
        items = items[:args.limit]
    report, n = asyncio.run(collect(items, args.concurrency, args.out))
    passed = sum(1 for r in report if r["pass"])
    # частичный прогон (--only/--limit/--retry-errors) не затирает отчёт полного сбора:
    # по нему --retry-errors находит сорвавшиеся вопросы
    partial = bool(args.only or args.limit or args.retry_errors)
    name = ("collect_report_%s.json" % time.strftime("%Y%m%d_%H%M%S") if partial
            else "collect_report.json")
    with open(os.path.join(OUT_DIR, name), "w", encoding="utf-8") as f:
        json.dump({"questions": len(report), "teacher_pass": passed, "examples": n,
                   "rows": report}, f, ensure_ascii=False, indent=1)
    print("вопросов %d, учитель прошёл %d, примеров %d -> %s" % (len(report), passed, n, args.out))


if __name__ == "__main__":
    main()
