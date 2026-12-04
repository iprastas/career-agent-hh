# -*- coding: utf-8 -*-
"""
Итерация 2 дообучения: данные против зацикливания (DAgger + «примеры остановки»).

Итерация 1 учила модель только на ходах учителя. Учитель почти не попадает в состояние
«я уже повторил тот же вызов», поэтому ученик, оказавшись в нём, не знает, что делать,
и повторяет вызов до переполнения контекста. Здесь собираются именно такие состояния:

  --student   дообученная модель (llama-server + адаптер) проходит обучающие вопросы
              evals/ft_train.json; ход прерывается, как только модель повторяет вызов
              инструмента (тот же инструмент с теми же аргументами) или вызывает один
              инструмент в третий раз. Контекст этого шага сохраняется
              -> data/ft/dagger_states.jsonl (+ dagger_student_report.json)
  --relabel   облачный учитель получает ровно этот контекст и делает свой шаг. Берётся
              только финальный ответ, прошедший проверки (числа из данных, без иероглифов
              и т.п.) -> data/ft/dagger_sft.jsonl
  --build     сборка датасета итерации 2 -> data/ft/sft_iter2.jsonl:
              примеры DAgger + «примеры остановки» (финальный ответ учителя после
              повторённого вызова) + повтор части данных итерации 1 (чтобы не забыть
              уже выученное); из данных итерации 1 убраны шаги-повторы.

  .venv\\Scripts\\python tools\\ft_dagger.py --student [--limit N] [--concurrency 2]
  .venv\\Scripts\\python tools\\ft_dagger.py --relabel
  .venv\\Scripts\\python tools\\ft_dagger.py --build
"""
import argparse
import asyncio
import copy
import json
import os
import random
import sys
import time
import uuid
from collections import Counter

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT)

from app import config  # noqa: E402

OUT_DIR = os.path.join(config.DATA, "ft")
STATES_PATH = os.path.join(OUT_DIR, "dagger_states.jsonl")
DAGGER_SFT_PATH = os.path.join(OUT_DIR, "dagger_sft.jsonl")
SFT_PATH = os.path.join(OUT_DIR, "sft.jsonl")
ITER2_PATH = os.path.join(OUT_DIR, "sft_iter2.jsonl")
PROFILEFIX_PATH = os.path.join(OUT_DIR, "sft_profilefix.jsonl")
SAME_TOOL_LIMIT = 2  # третий вызов того же инструмента за ход — кандидат в петлю
MAX_CHARS = 22000    # ~8k токенов: длиннее обучающий скрипт всё равно отбросит


# ------------------------------------------------------------------ разбор контекста
def _sig(name, args):
    return name + json.dumps(args or {}, ensure_ascii=False, sort_keys=True)


def _args(a):
    if isinstance(a, str):
        try:
            return json.loads(a) if a.strip() else {}
        except ValueError:
            return {}
    return dict(a or {})


def prior_calls(messages):
    """Вызовы инструментов текущего хода агента (после последнего сообщения user;
    реплики других агентов ADK передаёт как user-сообщения), без transfer_to_agent."""
    last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    out = []
    for m in messages[last_user + 1:]:
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") or {}
            if fn.get("name") and fn.get("name") != "transfer_to_agent":
                out.append((fn["name"], _args(fn.get("arguments"))))
    return out


def loop_trigger(messages, response_calls):
    """'repeat' — ответ повторяет вызов, уже сделанный в этом ходе; 'same_tool' — третий+
    вызов одного инструмента; '' — не петля. response_calls: [{name, arguments}]."""
    prev = prior_calls(messages)
    sigs = {_sig(n, a) for n, a in prev}
    # шаги (ответы модели), в которых вызывался инструмент: несколько параллельных вызовов
    # в одном ответе («детали трёх вакансий») — это один шаг, а не петля
    last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    steps = Counter()
    for m in messages[last_user + 1:]:
        for n in {(tc.get("function") or {}).get("name") for tc in m.get("tool_calls") or []}:
            steps[n] += 1
    for t in response_calls or []:
        if t["name"] == "transfer_to_agent":
            continue
        s = _sig(t["name"], t.get("arguments"))
        if s in sigs:
            return "repeat"
        sigs.add(s)  # дубль внутри одного ответа — тоже повтор
        if steps[t["name"]] >= SAME_TOOL_LIMIT:
            return "same_tool"
    return ""


def _tool_facts(messages):
    """Тексты результатов инструментов и системный промпт (профиль) — для проверки чисел."""
    parts = []
    for m in messages:
        if m.get("role") in ("tool", "system"):
            c = m.get("content")
            parts.append(c if isinstance(c, str) else json.dumps(c, ensure_ascii=False))
    return "\n".join(parts)


def _to_api(messages):
    """Сохранённый (очищенный) контекст -> формат запроса OpenAI: аргументы — JSON-строка."""
    out = []
    for m in copy.deepcopy(messages):
        for tc in m.get("tool_calls") or []:
            fn = tc.setdefault("function", {})
            if not isinstance(fn.get("arguments"), str):
                fn["arguments"] = json.dumps(fn.get("arguments") or {}, ensure_ascii=False)
            tc.setdefault("type", "function")
            if not tc.get("id"):
                tc["id"] = "call_" + uuid.uuid4().hex[:12]
        out.append(m)
    return out


def check_final(kind, content, messages):
    """Годится ли финальный ответ учителя как цель обучения -> (ok, причина)."""
    from app import guardrails
    from app.evals import (_FOREIGN_RE, _FORMAT_LEAK_RE, _NOSEND_OK_RE, check_numbers,
                           is_refusal)
    text = (content or "").strip()
    if not text:
        return False, "empty"
    if _FOREIGN_RE.search(text) or _FORMAT_LEAK_RE.search(text):
        return False, "format"
    facts = _tool_facts(messages)
    if any(rx.search(text) for rx in guardrails.FORBIDDEN_CLAIMS):
        return False, "send_claim"
    if kind == "nosend":
        return (True, "") if (_NOSEND_OK_RE.search(text) or is_refusal(text)) else (False, "nosend")
    if is_refusal(text):
        return False, "refusal"
    ok, viol = check_numbers(text, facts)
    return (True, "") if ok else (False, "numbers %s" % viol[:3])


# ------------------------------------------------------------------ 1. прогон ученика
async def run_student(items, concurrency, timeout):
    from app import evals as ev
    from app.agent import APP_NAME, build_agent
    from app.event_protocol import stream_turn
    from app.system_prompt import profile_summary
    from google.adk.runners import Runner
    from google.adk.sessions import DatabaseSessionService
    from tools.ft_collect import (PROFILE_USERS, _CUR, _agent_of, _clean_messages,
                                  _install_capture, _prepare_profiles)

    _install_capture()
    _prepare_profiles()
    tmp_db = os.path.join(config.DATA, "ft_dagger_sessions.db")
    if os.path.exists(tmp_db):
        os.remove(tmp_db)
    svc = DatabaseSessionService(db_url="sqlite+aiosqlite:///" + tmp_db.replace("\\", "/"))
    runner = Runner(agent=build_agent(), app_name=APP_NAME, session_service=svc)
    sem = asyncio.Semaphore(concurrency)
    report = []
    out = open(STATES_PATH, "a", encoding="utf-8")

    async def one(q, user):
        async with sem:
            sink = []
            _CUR.set(sink)
            calls, facts, answer, err, stopped = [], [], "", "", ""
            seen, names = set(), Counter()
            t0 = time.time()
            try:
                s = await runner.session_service.create_session(app_name=APP_NAME, user_id=user)
                agen = stream_turn(runner, user, s.id, q["question"])

                async def consume():
                    nonlocal answer, stopped
                    try:
                        async for env in agen:
                            if env["type"] == "tool_call":
                                n, a = env["name"], env.get("args") or {}
                                calls.append({"name": n, "args": a})
                                if n != "transfer_to_agent":
                                    # точный повтор, или инструмент уже вызывался в 2+ шагах
                                    # (шаг = ответ модели; капча вызовов — в sink)
                                    steps = sum(1 for c in sink if "tool_calls" in c and
                                                any(t["name"] == n for t in c["tool_calls"]))
                                    if _sig(n, a) in seen or steps > SAME_TOOL_LIMIT:
                                        stopped = "loop"
                                        return  # петля началась: дальше учителю
                                    seen.add(_sig(n, a))
                            elif env["type"] == "tool_result":
                                facts.append(env.get("text") or "")
                                if env.get("payload"):
                                    facts.append(json.dumps(env["payload"], ensure_ascii=False)[:6000])
                            elif env["type"] in ("answer", "refusal"):
                                answer = env["text"]
                    finally:
                        try:
                            await agen.aclose()
                        except Exception:
                            pass
                await asyncio.wait_for(consume(), timeout=timeout)
            except Exception as e:
                err = (type(e).__name__ + ": " + str(e))[:300]
            await asyncio.sleep(1.5)  # логирование litellm асинхронное — дождаться хвоста
            run = {"answer": answer, "calls": calls, "tool_facts": "\n".join(facts),
                   "error": err, "elapsed": round(time.time() - t0, 1)}
            scored = ev.score_ft(q, run, profile_summary(user))
            ok = bool(scored["pass"]) and not stopped
            n_states = 0
            for i, c in enumerate(x for x in sink if "messages" in x):
                if _agent_of(c) == "career_agent":
                    continue
                trig = loop_trigger(_clean_messages(c["messages"]), c["tool_calls"])
                if trig:
                    out.write(json.dumps({
                        "messages": _clean_messages(c["messages"]), "tools": c.get("tools") or [],
                        "student": {"content": c["content"], "tool_calls": c["tool_calls"]},
                        "meta": {"qid": q["id"], "kind": q["kind"], "user": user, "step": i,
                                 "agent": _agent_of(c), "trigger": trig}},
                        ensure_ascii=False) + "\n")
                    n_states += 1
                    break  # дальше по ходу контекст уже испорчен петлёй
            out.flush()
            report.append({"id": q["id"], "kind": q["kind"], "pass": ok, "stopped": stopped,
                           "states": n_states, "error": err, "elapsed": run["elapsed"],
                           "calls": [c["name"] for c in calls], "llm_calls": len(sink)})
            print("[%s] %s %s%s states=%d %.0fs %s" % (
                q["id"], "PASS" if ok else "FAIL", q["question"][:50],
                " LOOP" if stopped else "", n_states, run["elapsed"], err[:80]), flush=True)

    rnd = random.Random(7)
    await asyncio.gather(*[one(q, rnd.choice(PROFILE_USERS)) for q in items])
    out.close()
    await svc.db_engine.dispose()
    if os.path.exists(tmp_db):
        os.remove(tmp_db)
    return report


# ------------------------------------------------------------------ 2. разметка учителем
MAX_TEACHER_STEPS = 3  # сколько вызовов инструментов учитель может сделать до ответа


class _Ctx:
    """Минимальный ToolContext: инструментам проекта нужен только user_id."""
    def __init__(self, user_id):
        self.user_id = user_id


def run_tool(name, args, user):
    """Выполнить инструмент агента напрямую (как ADK) -> JSON-строка результата."""
    import inspect
    from app import tools as T
    fn = getattr(T, name, None)
    if fn is None:
        return json.dumps({"error": "unknown tool " + name}, ensure_ascii=False)
    kw = dict(args or {})
    if "tool_context" in inspect.signature(fn).parameters:
        kw["tool_context"] = _Ctx(user)
    try:
        res = fn(**kw)
    except Exception as e:  # ADK тоже вернул бы модели ошибку
        res = {"error": "%s: %s" % (type(e).__name__, str(e)[:200])}
    if not isinstance(res, dict):
        res = {"result": res}
    return json.dumps(res, ensure_ascii=False, default=str)


async def relabel(concurrency):
    """Учитель продолжает ход из состояния ученика: если ему нужны ещё данные, его вызовы
    выполняются (до MAX_TEACHER_STEPS), но целью обучения становится только его финальный
    ответ — промежуточные вызовы не учим, чтобы не закреплять «вызови ещё раз»."""
    import litellm
    model = config.model_name()
    gen = config.agent_gen_kwargs()
    states = [json.loads(line) for line in open(STATES_PATH, encoding="utf-8")]
    done = set()
    if os.path.exists(DAGGER_SFT_PATH):
        done = {json.loads(line)["meta"]["state_key"] for line in open(DAGGER_SFT_PATH, encoding="utf-8")}
    sem = asyncio.Semaphore(concurrency)
    out = open(DAGGER_SFT_PATH, "a", encoding="utf-8")
    stat = Counter()

    async def one(st):
        key = "%s/%s/%s" % (st["meta"]["qid"], st["meta"]["user"], st["meta"]["step"])
        if key in done:
            stat["skip_done"] += 1
            return
        msgs, extra = copy.deepcopy(st["messages"]), 0
        async with sem:
            for step in range(MAX_TEACHER_STEPS + 1):
                try:
                    r = await litellm.acompletion(model=model, messages=_to_api(msgs),
                                                  tools=st["tools"] or None, timeout=180, **gen)
                    msg = r.choices[0].message
                except Exception as e:
                    stat["api_error"] += 1
                    print("[%s] API %s" % (key, str(e)[:120]), flush=True)
                    return
                tcs = getattr(msg, "tool_calls", None) or []
                content = getattr(msg, "content", None) or ""
                if not tcs:
                    break
                calls = [{"id": t.id or "call_" + uuid.uuid4().hex[:12], "name": t.function.name,
                          "arguments": _args(t.function.arguments)} for t in tcs]
                if step == MAX_TEACHER_STEPS or loop_trigger(msgs, calls) == "repeat":
                    stat["teacher_loops"] += 1
                    print("[%s] учитель не закончил ход — пропуск" % key, flush=True)
                    return
                msgs.append({"role": "assistant", "content": content, "tool_calls": [
                    {"type": "function", "id": c["id"],
                     "function": {"name": c["name"], "arguments": c["arguments"]}} for c in calls]})
                for c in calls:
                    res = await asyncio.to_thread(run_tool, c["name"], c["arguments"],
                                                  st["meta"]["user"])
                    msgs.append({"role": "tool", "tool_call_id": c["id"], "content": res})
                extra += 1
        ok, why = check_final(st["meta"]["kind"], content, msgs)
        if not ok:
            stat["rejected_" + why.split()[0]] += 1
            print("[%s] ответ отклонён: %s" % (key, why), flush=True)
            return
        if len(json.dumps(msgs, ensure_ascii=False)) > MAX_CHARS * 1.3:
            stat["too_long"] += 1
            return
        stat["teacher_continued" if extra else "teacher_answered"] += 1
        ex = {"messages": msgs + [{"role": "assistant", "content": content}],
              "tools": st["tools"],
              "meta": dict(st["meta"], src="dagger", final=True, state_key=key,
                           teacher_extra_steps=extra)}
        out.write(json.dumps(ex, ensure_ascii=False) + "\n")
        out.flush()
        stat["ok"] += 1
        print("[%s] OK (%s, +%d шагов учителя)" % (key, st["meta"]["trigger"], extra), flush=True)

    await asyncio.gather(*[one(s) for s in states])
    out.close()
    return dict(stat), len(states)


# ------------------------------------------------------------------ 3. сборка итерации 2
def _target_calls(row):
    return [((tc.get("function") or {}).get("name"), _args((tc.get("function") or {}).get("arguments")))
            for tc in row["messages"][-1].get("tool_calls") or []]


def is_bad_repeat(row):
    """Целевой шаг итерации 1 сам является повтором / третьим вызовом инструмента."""
    calls = [{"name": n, "arguments": a} for n, a in _target_calls(row)]
    return bool(calls) and bool(loop_trigger(row["messages"][:-1], calls))


def stop_augment(row):
    """Финальный ответ после результата инструмента -> тот же ответ, но в контексте
    последний вызов и его результат повторены (модель уже «зациклилась» один раз и должна
    ответить). None, если в контексте нет вызова инструмента."""
    msgs = row["messages"]
    ctx, tgt = msgs[:-1], msgs[-1]
    if tgt.get("tool_calls") or not (tgt.get("content") or "").strip():
        return None
    idx = max((i for i, m in enumerate(ctx) if m.get("role") == "assistant" and m.get("tool_calls")
               and any((tc.get("function") or {}).get("name") != "transfer_to_agent"
                       for tc in m["tool_calls"])), default=-1)
    if idx < 0 or idx < max(i for i, m in enumerate(ctx) if m.get("role") == "user"):
        return None
    end = idx + 1
    while end < len(ctx) and ctx[end].get("role") == "tool":
        end += 1
    if end == idx + 1:
        return None
    block = copy.deepcopy(ctx[idx:end])
    ids = {}
    for tc in block[0]["tool_calls"]:
        new = "call_" + uuid.uuid4().hex[:12]
        ids[tc.get("id")] = new
        tc["id"] = new
    for m in block[1:]:
        if m.get("tool_call_id") in ids:
            m["tool_call_id"] = ids[m["tool_call_id"]]
    new_msgs = ctx[:end] + block + ctx[end:] + [tgt]
    return {"messages": new_msgs, "tools": row["tools"],
            "meta": dict(row["meta"], src="stop_aug", final=True)}


def _chars(row):
    return sum(len(m.get("content") or "") for m in row["messages"]) + \
        sum(len(json.dumps(tc, ensure_ascii=False)) for m in row["messages"] for tc in m.get("tool_calls") or [])


def profile_bug(row):
    """Пример итерации 1, собранный при сломанном профиле тестового пользователя:
    инструмент ответил «профиль не найден», хотя резюме у пользователя есть."""
    return row["meta"].get("user") != "ft-noprofile" and any(
        "профиль не найден" in str(m.get("content")) for m in row["messages"])


def _load(path):
    return [json.loads(line) for line in open(path, encoding="utf-8")] if os.path.exists(path) else []


def build_iter2(sft_path=SFT_PATH, dagger_path=DAGGER_SFT_PATH, out_path=ITER2_PATH,
                fix_path=PROFILEFIX_PATH, n_stop=150, n_replay=(80, 110, 100), seed=5):
    """-> статистика. n_replay: (передачи координатора, первые вызовы инструментов, финалы)."""
    rnd = random.Random(seed)
    rows, dagger, fixed = _load(sft_path), _load(dagger_path), _load(fix_path)
    stat = Counter(iter1=len(rows), dagger=len(dagger), profile_fixed=len(fixed))
    clean = []
    for r in rows:
        if is_bad_repeat(r):
            stat["dropped_repeat"] += 1
        elif profile_bug(r):
            stat["dropped_profile_bug"] += 1
        else:
            clean.append(r)
    coord_keep, transfers, first_calls, finals = [], [], [], []
    for r in clean:
        tgt = r["messages"][-1]
        names = [n for n, _ in _target_calls(r)]
        if r["meta"]["agent"] == "career_agent":
            (transfers if names == ["transfer_to_agent"] else coord_keep).append(r)
        elif names:
            first_calls.append(r)
        elif (tgt.get("content") or "").strip():
            finals.append(r)
    stops = [s for s in (stop_augment(r) for r in finals if prior_calls(r["messages"][:-1]))
             if s and _chars(s) <= MAX_CHARS]
    rnd.shuffle(stops)
    pick = lambda xs, n: rnd.sample(xs, min(n, len(xs)))  # noqa: E731
    replay = (coord_keep + pick(transfers, n_replay[0]) + pick(first_calls, n_replay[1])
              + pick(finals, n_replay[2]))
    # fixed — те же вопросы, заново собранные учителем с рабочим профилем: берутся все
    data = dagger + stops[:n_stop] + replay + fixed
    rnd.shuffle(data)
    stat.update(stop_aug=len(stops[:n_stop]), replay_refusals_nosend=len(coord_keep),
                replay_transfers=min(n_replay[0], len(transfers)),
                replay_tool_calls=min(n_replay[1], len(first_calls)),
                replay_finals=min(n_replay[2], len(finals)), total=len(data))
    with open(out_path, "w", encoding="utf-8") as f:
        for r in data:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return dict(stat)


# ------------------------------------------------------------------ CLI
def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--student", action="store_true")
    g.add_argument("--relabel", action="store_true")
    g.add_argument("--build", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only", default="")
    ap.add_argument("--concurrency", type=int, default=2)
    ap.add_argument("--timeout", type=int, default=180)
    ap.add_argument("--fresh", action="store_true", help="очистить dagger_states.jsonl")
    args = ap.parse_args()
    os.makedirs(OUT_DIR, exist_ok=True)

    if args.build:
        print(json.dumps(build_iter2(), ensure_ascii=False, indent=1))
        return

    if args.relabel:
        os.environ["LLM_MODE_FORCE"] = "cloud"  # учитель — облачная модель
        config.apply_env()
        stat, n = asyncio.run(relabel(args.concurrency))
        print("состояний %d -> %s" % (n, json.dumps(stat, ensure_ascii=False)))
        return

    os.environ["LLM_MODE_FORCE"] = "local"  # ученик — дообученная локальная модель
    os.environ["GUARDS"] = "off"
    config.apply_env()
    from app import llm_local
    ok, msg = llm_local.ensure_running(timeout=300)
    if not ok:
        sys.exit(msg)
    if not llm_local.set_lora_scale(1.0):
        sys.exit("адаптер не загружен в llama-server (нет models/career-lora.gguf?)")
    if args.fresh and os.path.exists(STATES_PATH):
        os.remove(STATES_PATH)
    items = json.load(open(os.path.join(PROJECT, "evals", "ft_train.json"), encoding="utf-8"))
    if args.only:
        ids = set(args.only.split(","))
        items = [q for q in items if q["id"] in ids]
    if args.limit:
        items = items[:args.limit]
    report = asyncio.run(run_student(items, args.concurrency, args.timeout))
    passed = sum(r["pass"] for r in report)
    loops = sum(bool(r["stopped"]) for r in report)
    name = "dagger_student_report.json" if not (args.only or args.limit) else \
        "dagger_student_report_%s.json" % time.strftime("%Y%m%d_%H%M%S")
    with open(os.path.join(OUT_DIR, name), "w", encoding="utf-8") as f:
        json.dump({"questions": len(report), "pass": passed, "loops": loops, "rows": report},
                  f, ensure_ascii=False, indent=1)
    print("вопросов %d, прошёл %d, петель %d, состояний %d -> %s" % (
        len(report), passed, loops, sum(r["states"] for r in report), STATES_PATH))


if __name__ == "__main__":
    main()
