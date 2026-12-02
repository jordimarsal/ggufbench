from typing import Any

import statistics
import sys
import urllib.error

from . import config
from . import agent as A, client as C, code_extract, executors, token_budget

SPEED_MAX_TOKENS = 128
# Samples per speed task: a discarded one (transient error) is compensated by another.
SPEED_SAMPLES = 3
# A single generous budget (ADR-0002; R3 thinking_batches: starts at 32768 by the
# reviewer's decision — the expert tasks need it). With fixed seed/temp, max_tokens is a
# ceiling, not a target: it does not penalize concise models (they stop at EOS anyway).
# Environment precondition: every model in the pool must have context for prompt + 32768.
# CONTEXT_FIXED is 32768 (the whole budget, no room for the prompt), so a profile without
# -c does NOT meet this precondition: it needs its own -c or the context audit (SPEC §2).
# Output tokens are recorded in the trace (out_tokens) as an efficiency
# metric, not a penalty.
CODE_MAX_TOKENS = 32768
CODE_LADDER = [CODE_MAX_TOKENS]

# Transient server/network errors (500, timeouts, dropped connection...).
# Isolate them per task: a 500 response must only fail that task, not abort the whole run.
_TRANSIENT = (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError)


def _set_run_index(client_mod, runs: int, run_idx: int) -> None:
    """Per-run seed injection; N==1 keeps `run_index` None (byte-compatible path)."""
    client_mod.run_index = run_idx if runs > 1 else None


def _receipt_rollup(values: list[int]) -> dict[str, float | None]:
    """Context receipts rollup: mean/median of the tokens SENT per call. None when no
    call reported usage (the row predates the field)."""
    return {"avg_in_tokens": round(statistics.mean(values), 1) if values else None,
            "median_in_tokens": round(statistics.median(values), 1) if values else None}


def _fold_task_runs(entries: list[dict | None], on_scored=None) -> tuple | None:
    """Fold one task's per-run entries into (trace entry, run outcomes, all excluded).

    'x' marks an excluded run (server error): it is not an attempt. `on_scored` sees
    every non-excluded entry, for the per-language/level breakdowns. None when no run
    produced an entry for the task."""
    run_outcomes: list = []
    all_excluded = True
    last: dict | None = None
    for entry in entries:
        if entry is None:
            continue
        last = entry
        if entry.pop("_excluded", False):
            run_outcomes.append("x")
            continue
        run_outcomes.append(1 if entry["passed"] else 0)
        all_excluded = False
        if on_scored is not None:
            on_scored(entry)
    if last is None or not run_outcomes:
        return None
    trace_entry = {k: v for k, v in last.items() if k != "_excluded"}
    trace_entry["runs"] = run_outcomes
    trace_entry["passed"] = all(o != 0 and o != "x" for o in run_outcomes)
    trace_entry["excluded"] = any(o == "x" for o in run_outcomes)
    return trace_entry, run_outcomes, all_excluded


def _aggregate_section(per_run, tasks, on_scored=None):
    """One trace row per task, folding the per-run entries; returns (trace, scored,
    all-excluded count). Index into the per-run results, never search by id: each run
    appends exactly one entry per task, in `tasks` order, and ids are unique per
    DIMENSION, not per language (`bubble_sort` exists in the four languages). Searching
    by id handed every shared id the outcome of the first language in loader order — a
    python task was graded as passed or failed on a bash task's outcome, and its receipt
    said `bash` (found 2026-10-14, fixed before the v5 re-measure)."""
    trace: list[dict] = []
    scored: list[dict] = []
    excluded_tasks = 0
    for i in range(len(tasks)):
        entries = [sr[i] if i < len(sr) else None for sr in per_run]
        folded = _fold_task_runs(entries, on_scored)
        if folded is None:
            continue
        trace_entry, _outcomes, all_excluded = folded
        trace.append(trace_entry)
        if all_excluded:
            excluded_tasks += 1
        else:
            scored.append(trace_entry)
    return trace, scored, excluded_tasks


def _task_score(trace_entry: dict) -> float:
    """Non-excluded passes / non-excluded attempts ('x' runs are not attempts)."""
    attempts = [o for o in trace_entry["runs"] if o != "x"]
    passed = sum(1 for o in attempts if o == 1)
    return passed / len(attempts) if attempts else 0.0


def _section_score(scored: list[dict]) -> float:
    """Mean of the per-task scores; 0.0 when no task was scored at all."""
    scores = [_task_score(te) for te in scored]
    return statistics.mean(scores) if scores else 0.0


def _collect_speed_samples(client_mod, task) -> dict[str, list]:
    """SPEED_SAMPLES chat samples of one speed task: the timings each one reported.

    A transient error discards the sample, never the task: every mean below is taken
    over the samples that actually arrived."""
    samples: dict[str, list] = {"ms": [], "gen_tps": [], "prompt_tps": [], "in_tokens": []}
    for _ in range(SPEED_SAMPLES):
        try:
            resp = client_mod.chat([{"role": "user", "content": task["prompt"]}],
                                   max_tokens=SPEED_MAX_TOKENS)
            t = C.parse_timings(resp)
            if not t:
                continue
            if t.get("completion_ms"):
                samples["ms"].append(t["completion_ms"])
            if t.get("gen_tps"):
                samples["gen_tps"].append(t["gen_tps"])
            if t.get("prompt_tps"):
                samples["prompt_tps"].append(t["prompt_tps"])
            u = C.parse_usage(resp)
            if u is not None:
                samples["in_tokens"].append(u)
        except _TRANSIENT:
            pass  # sample discarded; another one can compensate
    return samples


def _mean(xs) -> float:
    """Mean of the values that arrived (0 when none did)."""
    return statistics.mean(xs) if xs else 0


def _speed_entry(samples: dict[str, list]) -> dict:
    """One speed task's row: the means of its samples (latency as int, the rest 1 decimal)."""
    return {
        "passed": True,
        "turns": 0,
        "trace": [],
        "speed_ms": int(_mean(samples["ms"])) if samples["ms"] else 0,
        "gen_tps": round(_mean(samples["gen_tps"]), 1) if samples["gen_tps"] else 0,
        "prompt_tps": round(_mean(samples["prompt_tps"]), 1) if samples["prompt_tps"] else 0,
        # context receipts: tokens sent per call, averaged like the tps figures
        "in_tokens": round(_mean(samples["in_tokens"]), 1) if samples["in_tokens"] else 0,
    }


def _mean_field(results: list[dict], field: str):
    """Mean of a per-task field over the rows that carry it (0 when none does)."""
    vals = [r[field] for r in results if r.get(field)]
    return round(statistics.mean(vals), 1) if vals else 0


def grade_speed(client_mod, tasks, on_task=None):
    """Grade the speed tasks: SPEED_SAMPLES calls per task, averaged into one row each.

    The section figure is the mean over the tasks (a task with no timing at all still
    counts as 0, so a dead server cannot improve the average)."""
    results = []
    for task in tasks:
        entry = _speed_entry(_collect_speed_samples(client_mod, task))
        results.append(entry)
        if on_task:
            on_task("speed", {"id": task["id"], "ms": entry["speed_ms"],
                              "gen_tps": entry["gen_tps"]})
    ms_vals = [r["speed_ms"] for r in results if r["speed_ms"]]
    total_speed_ms = statistics.mean(ms_vals) if ms_vals else 0
    return {"passed": True, "turns": 0, "trace": results,
            "speed_ms": int(total_speed_ms) if total_speed_ms else 0,
            "gen_tps": _mean_field(results, "gen_tps"),
            "prompt_tps": _mean_field(results, "prompt_tps")}


def _args_equal(got: Any, expected: Any) -> bool:
    """Compare two JSON-parsed arguments for equality.

    Both ``got`` and ``expected`` are values extracted from parsed JSON
    (strings, numbers, lists, dicts, booleans, or ``None``). The function
    returns ``True`` when they match via Python's ``==``, handling the
    common case where one side is ``None`` (no argument present) and the
    other is not.
    """
    if expected is None:
        return got is None
    if got is None:
        return False
    return got == expected


def _tool_verdict(got, exp) -> tuple[bool, str]:
    """Expected call vs the one the model made: (passed, detail).

    'arguments' absent in EXPECTED -> only the tool name is checked: the task author does
    not fix them (get_env asks for 'any variable'). Requiring them absent was impossible
    when the schema marks them required and no model had ever passed it. 'arguments': {}
    does require a call with no arguments."""
    if exp is None:
        passed = got is None
        return passed, ("correctly did not call a tool" if passed
                        else f"unexpected call: {got}")
    passed = (got is not None and got.get("name") == exp.get("name")
              and ("arguments" not in exp
                   or _args_equal(got.get("arguments"), exp["arguments"])))
    return passed, f"got={got} expected={exp}"


def _grade_tool_task(client_mod, t, max_tokens) -> tuple[dict, bool]:
    """One tool-call attempt: (trace entry, whether the reply hit the token cap).

    Transient server errors propagate: the caller marks the run excluded."""
    resp = client_mod.chat([{"role": "user", "content": t["prompt"]}],
                           tools=t.get("tools", []),
                           max_tokens=max_tokens or config.TOOLS_MAX_TOKENS)
    capped = (resp.get("choices", [{}])[0]).get("finish_reason") == "length"
    if capped:
        print(f"    ⚠️  cap: tool call for '{t['id']}' hit the "
              f"{max_tokens or config.TOOLS_MAX_TOKENS}-token limit",
              file=sys.stderr, flush=True)
    passed, detail = _tool_verdict(C.extract_tool_call(resp), t.get("expected"))
    return {"id": t["id"], "passed": passed, "detail": detail[:160],
            "_excluded": False, "in_tokens": C.parse_usage(resp)}, capped


def _grade_tools_single(section_runs, capped, in_tokens_all, max_tokens) -> dict:
    """N==1: byte-compatible — the original trace, without aggregation."""
    trace = [dict(e) for e in section_runs[0]]
    total_excluded_tasks = sum(1 for e in trace if e.pop("_excluded", False))
    score = statistics.mean([e["passed"] for e in trace]) if trace else 0.0
    result = {"passed": score >= 1.0, "turns": len(trace), "trace": trace,
              "score": score, "by_lang": {}, **_receipt_rollup(in_tokens_all)}
    if total_excluded_tasks:
        result["excluded"] = total_excluded_tasks
    result["tools_max_tokens"] = max_tokens or config.TOOLS_MAX_TOKENS
    result["tools_capped"] = capped
    return result


def _tool_attempt(client_mod, t, max_tokens) -> tuple[dict, int]:
    """One task's trace entry plus whether the reply hit the cap.

    A transient server error becomes an excluded entry, never an aborted run.
    """
    try:
        entry, hit_cap = _grade_tool_task(client_mod, t, max_tokens)
        return entry, int(hit_cap)
    except _TRANSIENT as e:
        return {"id": t["id"], "passed": False, "detail": f"server error: {e}"[:160],
                "_excluded": True}, 0


def _report_tool_task(on_task, entry) -> None:
    """The live progress line of one tool task (excluded runs say so and do not score)."""
    if entry["_excluded"]:
        on_task("tools", {"id": entry["id"], "passed": False, "excluded": True})
    else:
        on_task("tools", {"id": entry["id"], "passed": entry["passed"]})


def _collect_tool_runs(client_mod, tasks, *, runs, max_tokens, on_task,
                       in_tokens_all) -> tuple[list, int]:
    """Every tool task of every run: (per-run results, capped replies total).

    `in_tokens_all` is filled in place: it is the section-level context receipt.
    """
    section_runs = []
    capped = 0
    for run_idx in range(runs):
        _set_run_index(client_mod, runs, run_idx)
        results = []
        for t in tasks:
            entry, hit_cap = _tool_attempt(client_mod, t, max_tokens)
            capped += hit_cap
            results.append(entry)
            if not entry["_excluded"] and entry["in_tokens"] is not None:
                in_tokens_all.append(entry["in_tokens"])
            if on_task:
                _report_tool_task(on_task, entry)
        section_runs.append(results)
    return section_runs, capped


def grade_tools(client_mod, tasks, on_task=None, runs=1, max_tokens=None):
    """Grade tool-call tasks across N independent runs.

    Each run makes a fresh model call and grades the result independently.
    Per-task trace entry gains ``runs``: [1, 0, x] where 1=pass, 0=fail, x=excluded.
    Excluded runs (server errors) do NOT count as attempts.
    Aggregate ``passed`` is True only when all non-excluded runs pass AND at least one
    non-excluded run exists.
    Section score = mean over tasks of (non-excluded passes / non-excluded attempts);
    a task with ALL runs excluded is excluded from the mean entirely.
    """
    in_tokens_all = []  # context receipts: every call that produced a response, across runs
    section_runs, capped = _collect_tool_runs(client_mod, tasks, runs=runs,
                                              max_tokens=max_tokens, on_task=on_task,
                                              in_tokens_all=in_tokens_all)
    if runs == 1:
        return _grade_tools_single(section_runs, capped, in_tokens_all, max_tokens)

    # Aggregate per-task across runs (N>1). tools has no by_lang; {} is kept for API compat.
    trace, scored, total_excluded_tasks = _aggregate_section(section_runs, tasks)
    score = _section_score(scored)
    result = {"passed": score >= 1.0, "turns": len(section_runs[-1]), "trace": trace,
              "score": score, "by_lang": {}, "runs": runs,
              **_receipt_rollup(in_tokens_all)}
    if total_excluded_tasks:
        result["excluded"] = total_excluded_tasks
    # §C13: this branch rebuilds the result dict, and used to drop the probes the N==1
    # branch sets — so every `--runs 3` row (the pool protocol) lost `tools_capped`
    # silently: the finding was on stderr and nowhere else, and a capped row would have
    # looked exactly like an uncapped one on the board.
    result["tools_max_tokens"] = max_tokens or config.TOOLS_MAX_TOKENS
    result["tools_capped"] = capped
    return result


def _code_system_prompt(lang):
    """Format instruction shared by all code tasks. Centralized here
    so it does not have to be repeated in every task file and to give all models
    the same conditions (we test 'can implement the function?', not 'guesses
    our extraction format')."""
    extra = ""
    if lang == "typescript":
        extra = " You MUST export it (e.g. `export function add(...)`)."
    elif lang == "java":
        extra = " Provide the full class with the required method."
    return ("Reply with ONLY a single fenced ```{l} code block implementing the requested "
            "function. No prose, no explanation, no text outside the code block.{e}"
            ).format(l=lang, e=extra)


def code_timeout(budget, gen_tps):
    """Max time (s) for one code chat attempt: the real budget is in tokens
    (same for all models) and the clock is only kept as an anti-hang guard, derived
    from the model's measured speed (ADR-0001). Without gen_tps -> fixed 90 s.
    The ceiling covers 32768 tokens at the slowest model observed (44 t/s -> 991 s)."""
    if not gen_tps:
        return 90
    return int(min(1000, max(90, 60 + (budget / gen_tps) * 1.25)))


def _chat_code(client_mod, t, budgets, gen_tps) -> tuple:
    """Walk the budget ladder until a code block comes back.

    Returns (resp, text, code, budget, server error): a transient error stops the ladder
    (more tokens do not fix the transport) and leaves `resp` as the last answer."""
    resp, text, code, budget = None, "", None, budgets[-1]
    msgs = [{"role": "system", "content": _code_system_prompt(t["lang"])},
            {"role": "user", "content": t["prompt"]}]
    for budget in budgets:
        try:
            resp = client_mod.chat(msgs, max_tokens=budget,
                                   timeout=code_timeout(budget, gen_tps))
        except _TRANSIENT as e:
            return resp, text, code, budget, str(e)
        text = C.first_text(resp)
        code = code_extract.extract(text, t["lang"])
        if code is not None:
            break
    return resp, text, code, budget, None


def _code_entry(t, resp, text, code, budget):
    """Trace entry of one code attempt plus the two things the caller accumulates:
    whether the reply hit the cap and whether the sandbox ran (and what it printed)."""
    base = {"id": t["id"], "lang": t["lang"], "level": t.get("level", "easy")}
    out_tokens = (resp.get("usage") or {}).get("completion_tokens")
    # context receipts: tokens SENT by this call, next to the output tokens
    in_tokens = C.parse_usage(resp)
    # Probe (2026-10-14): a task that ends within a stone's throw of the cap is a
    # measurement of the cap, not of the model — say it live, not in a post-mortem.
    capped = bool(out_tokens and out_tokens >= budget - 64)
    if capped:
        print(f"    ⚠️  cap: {t['lang']}/{t['id']} used {out_tokens}/{budget} tokens",
              file=sys.stderr, flush=True)
    if code is None:
        snippet = " ".join(text.split())[:120]
        detail = (f"[cap {out_tokens}/{budget}] " if capped else "") \
            + f"no code block ({t['lang']}, not counted); reply: {snippet}"[:160]
        return ({"entry": {**base, "passed": False, "_excluded": True, "detail": detail,
                           "out_tokens": out_tokens, "in_tokens": in_tokens},
                 "capped": capped, "in_tokens": in_tokens, "output": None})
    r = executors.run(t["lang"], code, t.get("test_code"), extra_files=t.get("extra_files"))
    return ({"entry": {**base, "passed": r["passed"], "_excluded": False,
                       "detail": r["output"][:160],
                       "out_tokens": out_tokens, "in_tokens": in_tokens},
             "capped": capped, "in_tokens": in_tokens, "output": r["output"]})


def _grade_code_task(client_mod, t, *, model_slug, gen_tps, thinking, stored_caps) -> dict:
    """One code task of one run: the trace entry plus its cap/receipt bookkeeping.

    `stored_caps` is updated in place: it maps the cap a task ran under (and the task's
    (lang, id)) when that cap came from the token_budgets artifact instead of the ladder."""
    stored = token_budget.get("code", model_slug, thinking, t["lang"], t["id"])
    budgets = [stored] if stored else CODE_LADDER
    if stored:
        stored_caps.setdefault(stored, set()).add((t["lang"], t["id"]))
    resp, text, code, budget, server_err = _chat_code(client_mod, t, budgets, gen_tps)
    if server_err:
        return {"entry": {"id": t["id"], "lang": t["lang"], "level": t.get("level", "easy"),
                          "passed": False, "_excluded": True,
                          "detail": f"server error: {server_err}"[:160]},
                "capped": False, "in_tokens": None, "output": None}
    # Calibration (once only): if there was no stored budget and no server error, we
    # persist the resolved one — as long as it differs from the default (if it resolves
    # with the default, nothing to record).
    if not stored:
        resolved = budget if code is not None else budgets[-1]
        if resolved != CODE_MAX_TOKENS:
            token_budget.put("code", model_slug, thinking, t["lang"], t["id"], resolved)
    return _code_entry(t, resp, text, code, budget)


def grade_code(client_mod, tasks, on_task=None, model_slug=None, gen_tps=None,
               thinking=None, runs=1):
    """Grade code tasks across N independent runs.

    Each run makes fresh model calls and grades independently. Per-task trace entry gains
    ``runs``: [1, 0, x] where 1=pass, 0=fail, x=excluded (server error or truncation).
    Excluded runs do NOT count as attempts. Aggregate ``passed`` is True only when all
    non-excluded runs pass AND at least one non-excluded run exists.
    Section score = mean over tasks of (non-excluded passes / non-excluded attempts);
    a task with ALL runs excluded is excluded from the mean entirely.
    """
    section_runs = []
    # The cap is a CONDITION and it travels with the row: `code_budget` is the ladder value
    # this run used, `code_budget_stored` lists the tasks that ran under a cap recorded in the
    # token_budgets artifact instead (legacy calibrations from the ladder era, honoured since
    # — MILLORA §C12). Before this, a row could not say what budget its tasks had.
    stored_caps = {}
    budget_hits = 0
    in_tokens_all = []  # context receipts: every call that produced a response, across runs
    for run_idx in range(runs):
        _set_run_index(client_mod, runs, run_idx)
        results = []
        for t in tasks:
            graded = _grade_code_task(client_mod, t, model_slug=model_slug, gen_tps=gen_tps,
                                      thinking=thinking, stored_caps=stored_caps)
            entry = graded["entry"]
            budget_hits += 1 if graded["capped"] else 0
            if graded["in_tokens"] is not None:
                in_tokens_all.append(graded["in_tokens"])
            results.append(entry)
            if on_task:
                on_task("code", {"id": t["id"], "lang": t["lang"],
                                 "passed": entry["passed"],
                                 "excluded": entry["_excluded"],
                                 "detail": graded["output"] or entry["detail"]})
        section_runs.append(results)

    by_level: dict[str, list] = {}
    by_lang: dict[str, list] = {}

    def _collect(entry):
        """Per-language and per-level tallies, over graded (non-excluded) entries."""
        by_level.setdefault(entry.get("level", "easy"), []).append(entry["passed"])
        by_lang.setdefault(entry.get("lang", "unknown"), []).append(entry["passed"])

    # Aggregate per-task across runs.
    trace, scored, total_excluded_tasks = _aggregate_section(section_runs, tasks, _collect)
    score = _section_score(scored)
    result = {"passed": score >= 1.0, "turns": len(results), "trace": trace,
              "by_lang": {l: round(sum(ps)/len(ps), 2) for l, ps in by_lang.items()},
              "by_level": {l: round(sum(ps)/len(ps), 2) for l, ps in by_level.items()},
              "score": score, "excluded": total_excluded_tasks,
              "code_budget": CODE_MAX_TOKENS,
              "code_budget_hits": budget_hits,
              "code_budget_stored": {cap: len(ts) for cap, ts in sorted(stored_caps.items())},
              **_receipt_rollup(in_tokens_all)}
    if runs > 1:
        result["runs"] = runs
    return result


def _grade_agent_task(client_mod, t, *, max_turns, max_tokens) -> tuple[dict, list]:
    """One agent episode: (trace entry, episode history). Transient errors propagate."""
    r = A.run_agent(client_mod, t, max_turns=t.get("max_turns", max_turns),
                    max_tokens=max_tokens or config.AGENT_MAX_TOKENS)
    empty = r.get("empty_replies") or 0
    if empty:
        # The LFM2.5-24B-A2B signature (2026-10-14): the model reasons past the whole
        # turn budget and answers nothing, so the episode dies without touching a tool.
        print(f"    ⚠️  cap: {t['lang']}/{t['id']} answered empty in {empty} turn(s) "
              f"(likely the {max_tokens or config.AGENT_MAX_TOKENS}-token turn budget)",
              file=sys.stderr, flush=True)
    # `lang` travels in the trace: Table 3 prints it, and a receipt that does not say
    # which language produced it is half a receipt (missing since the multi-run
    # refactor, found 2026-10-14).
    entry = {"id": t["id"], "lang": t["lang"], "passed": r["success"],
             "turns": r["turns"], "_excluded": False,
             "empty_replies": empty,
             "in_tokens": r["turn_in_tokens"],
             "session_in_tokens": r["session_in_tokens"],
             "detail": f"turns={r['turns']} tool_calls={r['tool_calls']}"
                       + (f" empty={empty}" if empty else "")}
    return entry, r["history"]


def _total_turns(section_runs) -> int:
    """Turns spent across every run (0 when nothing ran)."""
    return (sum(sum(r["turns"] for r in sr_results)
                for sr_results, _sr_by_lang in section_runs)
            if section_runs else 0)


def _merge_by_lang(section_runs) -> dict[str, list]:
    """Average the per-run by_lang dictionaries, the same rule grade_code uses: a language
    with no graded task in a run simply contributes fewer outcomes.

    The multi-run refactor returned a hardcoded {} here, so the agent columns of the
    report went empty from 2026-10-12 until this fix (found 2026-10-14)."""
    merged: dict[str, list] = {}
    for _sr_results, sr_by_lang in section_runs:
        for lang, outcomes in sr_by_lang.items():
            merged.setdefault(lang, []).extend(outcomes)
    return merged


def _agent_attempt(client_mod, t, *, max_turns, max_tokens) -> tuple[dict, list | None]:
    """One agent task's entry plus its episode history.

    A transient server error becomes an excluded entry (with no history): the run
    continues, the exclusion is recorded.
    """
    try:
        return _grade_agent_task(client_mod, t, max_turns=max_turns, max_tokens=max_tokens)
    except _TRANSIENT as e:
        return {"id": t["id"], "lang": t["lang"], "passed": False, "turns": 0,
                "_excluded": True, "detail": f"server error: {e}"[:160]}, None


def _record_agent_episode(entry, history, *, conversations, session_vals, by_lang) -> None:
    """Keep an episode's history, its session receipt and its language outcome."""
    conversations.setdefault(entry["id"], []).append(_trunc_history(history))
    if entry["session_in_tokens"] is not None:
        session_vals.append(entry["session_in_tokens"])
    by_lang.setdefault(entry["lang"], []).append(entry["passed"])


def _report_agent_task(on_task, entry) -> None:
    """The live progress line of one agent task."""
    if entry["_excluded"]:
        on_task("agent", {"id": entry["id"], "lang": entry["lang"],
                          "passed": False, "turns": 0, "excluded": True})
    else:
        on_task("agent", {"id": entry["id"], "lang": entry["lang"],
                          "passed": entry["passed"], "turns": entry["turns"]})


def _collect_agent_runs(client_mod, tasks, *, runs, max_turns, max_tokens, on_task,
                        conversations, session_vals) -> tuple[list, int]:
    """Run every episode of every run: (per-run (results, by_lang), empty replies total).

    `conversations` and `session_vals` are filled in place: they are episode-level
    receipts, not per-run aggregates."""
    section_runs = []
    empty_total = 0
    for run_idx in range(runs):
        _set_run_index(client_mod, runs, run_idx)
        results, by_lang = [], {}
        for t in tasks:
            entry, history = _agent_attempt(client_mod, t, max_turns=max_turns,
                                            max_tokens=max_tokens)
            results.append(entry)
            # no by_lang entry for an excluded run: it is not an attempt (rule shared
            # with grade_code) — counting it here would report a server error as a
            # language weakness.
            if history is not None:
                _record_agent_episode(entry, history, conversations=conversations,
                                      session_vals=session_vals, by_lang=by_lang)
                empty_total += entry["empty_replies"]
            if on_task:
                _report_agent_task(on_task, entry)
        section_runs.append((results, dict(by_lang)))
    return section_runs, empty_total


def grade_agent(client_mod, tasks, max_turns=8, on_task=None, runs=1,
                max_tokens=None):
    """Grade agent tasks across N independent runs.

    Each run makes fresh model calls and grades independently. Per-task trace entry gains
    ``runs``: [1, 0, x] where 1=pass, 0=fail, x=excluded (server error).
    Excluded runs do NOT count as attempts. Aggregate ``passed`` is True only when all
    non-excluded runs pass AND at least one non-excluded run exists.
    Section score = mean over tasks of (non-excluded passes / non-excluded attempts);
    a task with ALL runs excluded is excluded from the mean entirely.
    """
    conversations = {}
    session_vals = []  # context receipts: one tokens-per-episode figure per graded session
    section_runs, empty_total = _collect_agent_runs(
        client_mod, tasks, runs=runs, max_turns=max_turns, max_tokens=max_tokens,
        on_task=on_task, conversations=conversations, session_vals=session_vals)

    # Aggregate per-task across runs.
    trace, scored, _excluded_tasks = _aggregate_section(
        [sr_results for sr_results, _sr_by_lang in section_runs], tasks)
    score = _section_score(scored)
    merged = _merge_by_lang(section_runs)
    result = {"passed": score >= 1.0, "turns": _total_turns(section_runs),
              "trace": trace, "score": score,
              "by_lang": {l: round(sum(v) / len(v), 2) for l, v in merged.items()},
              "agent_max_tokens": max_tokens or config.AGENT_MAX_TOKENS,
              "agent_empty_replies": empty_total,
              "avg_session_in_tokens": round(statistics.mean(session_vals), 1) if session_vals else None,
              "median_session_in_tokens": round(statistics.median(session_vals), 1) if session_vals else None,
              "conversations": conversations}
    if runs > 1:
        result["runs"] = runs
    return result


_CONVO_TRUNC = 4000


def _trunc_history(hist):
    """Bounded copy of an agent episode: message contents over the cap are cut
    with a marker (receipts stay complete enough to debug, never unbounded)."""
    out = []
    for m in hist:
        m = dict(m)
        c = m.get("content")
        if isinstance(c, str) and len(c) > _CONVO_TRUNC:
            m["content"] = c[:_CONVO_TRUNC] + f"\n[...truncated {len(c) - _CONVO_TRUNC} chars]"
        out.append(m)
    return out
