import unittest, json, tempfile, shutil
from pathlib import Path
from ggufbench import report, config

W = {"tools": 0.30, "code": 0.30, "agent": 0.25, "speed": 0.15}


def mk(model, speed_ms=None, gen_tps=None, prompt_tps=None,
       tools=1.0, code=1.0, agent=1.0, code_lang=None, agent_lang=None,
       thinking=None, code_excluded=0):
    # thinking=None -> no key (legacy row, pre-thinking era); "on"/"off" -> new
    r = {"model": model, "context_mode": "fixed", "ts": "2026-08-03T00:00:00",
            "tasks_version": "x", "server_build": "10250",
            "speed": {"passed": True, "turns": 0, "trace": [],
                      "speed_ms": speed_ms, "gen_tps": gen_tps or 0, "prompt_tps": prompt_tps or 0},
            "tools": {"passed": True, "turns": 0, "trace": [], "score": tools, "by_lang": {}, "tasks": []},
            "code": {"passed": True, "turns": 0, "trace": [], "score": code, "by_lang": code_lang or {}, "tasks": [],
                     "excluded": code_excluded},
            "agent": {"passed": True, "turns": 0, "trace": [], "score": agent, "by_lang": agent_lang or {}, "tasks": []}}
    if thinking is not None:
        r["thinking"] = thinking
    return r


class TestReport(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        # RESULTS_RUNS too: save_result writes the receipt (and the agent sidecar)
        # there, and overriding only POOL_FILE dropped junk receipts into the real
        # results/runs/ (docs/conventions.md §Testing). DEBRIEF_DIR as well: the
        # evidence export rides the same save_result call.
        self.enterContext(config.override(POOL_FILE=self.tmpdir / "pool.jsonl",
                                          RESULTS_RUNS=self.tmpdir / "runs",
                                          DEBRIEF_DIR=self.tmpdir / "debrief"))

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def test_receipts_land_in_the_isolated_results_dir(self):
        """The isolation contract (docs/conventions.md §Testing): POOL_FILE alone is not
        enough — save_result also writes the receipt under RESULTS_RUNS."""
        report.save_result(mk("m", thinking="off"))
        self.assertEqual(len(list((self.tmpdir / "runs").glob("*-m-off.json"))), 1)

    def test_save_result_does_not_touch_the_real_results_dir(self):
        """Regression guard: the suite used to drop junk receipts (m-na.json,
        solo-na.json…) into the real results/runs/, because those tests overrode
        POOL_FILE but not RESULTS_RUNS. This is the test that would have caught it."""
        real = config.RESULTS_DIR / "runs"
        before = sorted(p.name for p in real.glob("*.json")) if real.is_dir() else []
        report.save_result(mk("m", thinking="off"))
        report.save_result(mk("multi", thinking="on"))
        after = sorted(p.name for p in real.glob("*.json")) if real.is_dir() else []
        self.assertEqual(before, after)

    def test_save_and_load(self):
        r = mk("m", speed_ms=100)
        report.save_result(r)
        pool = report.load_pool()
        self.assertEqual(len(pool), 1)
        self.assertEqual(pool[0]["model"], "m")

    def test_upsert_replaces_same_model(self):
        report.save_result(mk("m", speed_ms=50, tools=0.4))
        report.save_result(mk("m", speed_ms=99, tools=0.8))  # re-run -> upsert
        pool = report.load_pool()
        self.assertEqual(len(pool), 1)
        self.assertEqual(pool[0]["speed"]["speed_ms"], 99)

    def test_load_pool_dedups_stale_duplicates(self):
        # Entries inherited from the append-only era: several lines with the same slug.
        path = config.POOL_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w") as f:
            f.write(json.dumps(mk("m", speed_ms=10, tools=0.1)) + "\n")
            f.write(json.dumps(mk("m", speed_ms=20, tools=0.2)) + "\n")
            f.write(json.dumps(mk("m", speed_ms=30, tools=0.3)) + "\n")  # last one -> wins
        pool = report.load_pool()
        self.assertEqual(len(pool), 1)              # collapsed into one
        self.assertEqual(pool[0]["speed"]["speed_ms"], 30)  # the last one (most recent)

    def test_render_shows_per_model_scores(self):
        report.save_result(mk("alpha", speed_ms=100, tools=0.5, code=1.0, agent=0.0))
        out = report.render(report.load_pool(), W)
        self.assertIn("MODEL", out)
        self.assertIn("GLOBAL", out)
        self.assertIn("alpha", out)
        self.assertIn("50%", out)   # tools
        self.assertIn("100%", out)  # code

    def test_global_score_weighted(self):
        r = mk("m", gen_tps=100, tools=1.0, code=1.0, agent=1.0)
        # single model -> max_tps = its own -> speed_score = 1.0 -> global = 1.0
        g = report._global_score(r, W, 100)
        self.assertAlmostEqual(g, 1.0)

    def test_global_score_missing_speed(self):
        r = mk("m", gen_tps=None, tools=1.0, code=1.0, agent=1.0)
        # without a recorded throughput -> speed_score = 0; the rest adds up to 0.85
        g = report._global_score(r, W, 100)
        self.assertAlmostEqual(g, 0.85)

    def test_speed_normalization_fastest_is_best(self):
        a = mk("a", gen_tps=100, tools=1.0, code=1.0, agent=1.0)  # 100 t/s
        b = mk("b", gen_tps=50, tools=1.0, code=1.0, agent=1.0)   # 50 t/s
        report.save_result(a)
        report.save_result(b)
        ga = report._global_score(a, W, 100)
        gb = report._global_score(b, W, 100)
        self.assertAlmostEqual(ga, 1.0)     # the fastest -> speed_score 1.0
        self.assertAlmostEqual(gb, 0.925)   # speed_score 0.5
        self.assertGreater(ga, gb)

    def test_unmeasured_throughput_never_wins_speed(self):
        """A 1 ms reply with 0 t/s is a missing measurement, not the fastest model.
        Normalizing latency used to hand it the full 0.15 of the weight (SPEC §5:
        speed normalizes against the best tps)."""
        blank = mk("blank", speed_ms=1, gen_tps=None, tools=1.0, code=1.0, agent=1.0)
        real = mk("real", speed_ms=100, gen_tps=100, tools=1.0, code=1.0, agent=1.0)
        self.assertGreater(report._global_score(real, W, 100),
                           report._global_score(blank, W, 100))

    def test_render_sorted_by_global_desc(self):
        report.save_result(mk("slow", speed_ms=300, tools=0.2, code=0.2, agent=0.2))
        report.save_result(mk("fast", speed_ms=50, tools=1.0, code=1.0, agent=1.0))
        out = report.render(report.load_pool(), W)
        i_fast = out.index("fast")
        i_slow = out.index("slow")
        self.assertLess(i_fast, i_slow)  # fast (best global) comes first

    def test_render_has_tokens_per_second_section(self):
        report.save_result(mk("alpha", speed_ms=100, gen_tps=48.5, prompt_tps=2600.0))
        out = report.render(report.load_pool(), W)
        self.assertIn("Tokens per second", out)
        self.assertIn("gen (out)", out)
        self.assertIn("prompt (in)", out)
        self.assertIn("48.5", out)     # gen_tps
        self.assertIn("2600.0", out)   # prompt_tps

    def test_receipts_helper_reads_the_rollups(self):
        r = mk("m")
        r["tools"]["avg_in_tokens"] = 10.0
        r["code"]["median_in_tokens"] = 99.0
        r["agent"]["avg_session_in_tokens"] = 1000.0
        rc = report.receipts(r)
        self.assertEqual(rc["tools_in_tokens"], 10.0)
        self.assertIsNone(rc["code_in_tokens"])         # the board shows the AVG, not the median
        self.assertEqual(rc["agent_session_in_tokens"], 1000.0)

    def test_render_has_context_receipts_section(self):
        r = mk("alpha", speed_ms=100)
        r["tools"]["avg_in_tokens"] = 412.5
        r["code"]["avg_in_tokens"] = 9988.0
        r["agent"]["avg_session_in_tokens"] = 20711.0
        report.save_result(r)
        out = report.render(report.load_pool(), W)
        self.assertIn("Context receipts (tokens sent)", out)
        self.assertIn("tools in/call", out)
        self.assertIn("agent in/session", out)
        self.assertIn("412.5", out)
        self.assertIn("9988.0", out)
        self.assertIn("20711.0", out)

    def test_render_receipts_mark_legacy_rows_with_a_question_mark(self):
        # A row that predates the field renders '?' (R5): no crash, no invented 0.
        report.save_result(mk("old", speed_ms=100))
        out = report.render(report.load_pool(), W)
        self.assertIn("Context receipts (tokens sent)", out)
        self.assertIn("?", out)
        self.assertIsNone(report.receipts(report.load_pool()[0])["code_in_tokens"])

    def test_lang_profile(self):
        r = mk("m", code_lang={"python": 1.0, "java": 0.0}, agent_lang={"python": 0.5})
        prof = report.lang_profile(pool=[r], lang="python")
        self.assertEqual(prof["speed"], {})
        self.assertEqual(prof["tools"], {})
        self.assertIn("python", prof["code"])
        self.assertIn("python", prof["agent"])

    def test_forget(self):
        r = mk("m")
        report.save_result(r)
        self.assertEqual(len(report.load_pool()), 1)
        report.forget("m")
        self.assertEqual(len(report.load_pool()), 0)

    def test_upsert_keeps_both_thinking_modes(self):
        # R2 thinking_batches: the key is (slug, thinking); both modes coexist
        report.save_result(mk("m", speed_ms=50, thinking="off"))
        report.save_result(mk("m", speed_ms=60, thinking="on"))
        self.assertEqual(len(report.load_pool()), 2)
        report.save_result(mk("m", speed_ms=99, thinking="off"))  # re-run off -> upsert
        pool = report.load_pool()
        self.assertEqual(len(pool), 2)
        off = [r for r in pool if r.get("thinking") == "off"][0]
        self.assertEqual(off["speed"]["speed_ms"], 99)

    def test_legacy_row_without_thinking_coexists_with_off(self):
        # (m, None) does not collide with (m, 'off'): the legacy one survives until re-measured
        report.save_result(mk("m", speed_ms=10))
        report.save_result(mk("m", speed_ms=20, thinking="off"))
        self.assertEqual(len(report.load_pool()), 2)

    def test_key_ignores_the_shape_of_the_model_path(self):
        # Regression (qwen36, 2026-10-13): one model lived twice in the pool because
        # --models globs the models directory (absolute path) while a hand-passed
        # 'models/x.gguf' stays relative. Same model -> same key; the mode still splits it.
        rel = mk("models/foo.gguf", thinking="off")
        self.assertEqual(report._key_of(rel),
                         report._key_of(mk("/home/jordi/ia/llama/models/foo.gguf", thinking="off")))
        self.assertNotEqual(report._key_of(rel), report._key_of(mk("models/foo.gguf", thinking="on")))

    def test_absolute_path_row_does_not_twin_the_relative_one(self):
        report.save_result(mk("models/foo.gguf", speed_ms=10, thinking="off"))
        report.save_result(mk(str(config.BASE_DIR / "models" / "foo.gguf"), speed_ms=20, thinking="off"))
        pool = report.load_pool()
        self.assertEqual(len(pool), 1)
        self.assertEqual(pool[0]["speed"]["speed_ms"], 20)  # the most recent one wins

    # --- Task set signature: the pool must be able to tell sets apart (§C9) -----------
    def test_task_signature_derives_from_the_traces(self):
        r = mk("m")
        r["tools"]["trace"] = [{"id": f"t{i}"} for i in range(16)]
        r["code"]["trace"] = [{"id": f"c{i}"} for i in range(60)]
        r["agent"]["trace"] = [{"id": f"a{i}"} for i in range(60)]
        self.assertEqual(report.task_signature(r), "16/60/60")

    def test_task_signature_marks_missing_dimensions(self):
        # A partial run must not read as a full set: '?' for what was not measured.
        r = mk("m")
        r["code"]["trace"] = [{"id": "c"}]
        self.assertEqual(report.task_signature(r), "?/1/?")

    def test_stored_signature_wins_over_the_traces(self):
        # The row keeps the set it was measured with even if traces are re-derived later.
        r = mk("m")
        r["task_signature"] = "12/60/28"
        r["code"]["trace"] = [{"id": "c"}]
        self.assertEqual(report.task_signature(r), "12/60/28")

    def test_save_result_records_the_signature(self):
        r = mk("m")
        r["tools"]["trace"] = [{"id": "t"}]
        report.save_result(r)
        self.assertEqual(report.load_pool()[0]["task_signature"], "1/?/?")

    def test_signature_counts_orders_by_frequency(self):
        pool = [mk("a"), mk("b"), mk("c")]
        pool[0]["task_signature"] = "16/60/60"
        pool[1]["task_signature"] = "12/60/28"
        pool[2]["task_signature"] = "12/60/28"
        self.assertEqual(list(report.signature_counts(pool)), ["12/60/28", "16/60/60"])

    def test_scoreboard_notes_mixed_task_sets(self):
        # The version label hid three sets; a score is only comparable inside a set.
        report.save_result(mk("a", thinking="off"))
        report.save_result(mk("b", thinking="off"))
        pool = report.load_pool()
        pool[0]["task_signature"] = "16/60/60"
        pool[1]["task_signature"] = "12/60/28"
        out = report.render(pool, W)
        self.assertIn("mixes conditions", out)
        self.assertIn("task set   16/60/60 tasks — 1 row", out)
        self.assertIn("12/60/28 tasks — 1 row", out)
        # The axes that do NOT differ are not printed: the note names the mix, not the menu.
        self.assertNotIn("baseline", out.split("NOTE:")[1])
        self.assertNotIn("engine", out.split("NOTE:")[1])

    def test_ordered_signatures_is_biggest_first(self):
        # One order for every artefact that groups by set (--sort version, the report
        # blocks, the chip, the notes): biggest set first, so they never disagree.
        pool = [mk("a"), mk("b"), mk("c")]
        pool[0]["task_signature"] = "12/60/28"
        pool[1]["task_signature"] = "16/60/60"
        pool[2]["task_signature"] = "8/60/24"
        self.assertEqual(report.ordered_signatures(pool), ["16/60/60", "12/60/28", "8/60/24"])

    def test_scoreboard_stays_quiet_when_the_set_is_uniform(self):
        report.save_result(mk("a", thinking="off"))
        report.save_result(mk("b", thinking="off"))
        out = report.render(report.load_pool(), W)
        self.assertNotIn("mixes conditions", out)

    # --- Baseline + engine: the other two condition axes (§C10) ------------------------
    def test_baseline_flags_is_the_common_baseline(self):
        """What the harness gives every model before its profile — the KV type is the part
        ADR-0008 changed, so it has to be inside the value the digest is taken of."""
        flags = report.baseline_flags()
        self.assertIsInstance(flags, str)
        self.assertTrue(flags.startswith(" ".join(config.SERVER_FLAGS)))
        self.assertIn("--cache-type-k q8_0", flags)

    def test_baseline_id_is_stable_and_unknown_when_unrecorded(self):
        r = mk("m")
        self.assertEqual(report.baseline_id(r), "?")        # legacy row: never invent one
        r["baseline_flags"] = report.baseline_flags()
        same = report.baseline_id(r)
        self.assertNotEqual(same, "?")
        self.assertEqual(len(same), 8)
        self.assertEqual(report.baseline_id(r), same)       # same flags -> same id
        r["baseline_flags"] = "--cache-type-k q4_0 --cache-type-v q4_0"
        self.assertNotEqual(report.baseline_id(r), same)    # another baseline -> another id

    def test_save_result_records_the_baseline(self):
        """§C10: the baseline travels with the row exactly like the task set does (§C9)."""
        report.save_result(mk("m"))
        self.assertEqual(report.load_pool()[0]["baseline_flags"], report.baseline_flags())

    def test_condition_axes_counts_every_axis_in_a_fixed_order(self):
        pool = [mk("a"), mk("b"), mk("c")]
        pool[0]["task_signature"] = "16/60/60"
        pool[1]["task_signature"] = pool[2]["task_signature"] = "12/60/28"
        pool[2]["server_build"] = "0.4.0-dev"
        axes = report.condition_axes(pool)
        self.assertEqual(list(axes), ["task set", "engine", "baseline", "caps"])
        self.assertEqual(list(axes["task set"]), ["12/60/28", "16/60/60"])   # most first
        self.assertEqual(axes["task set"], {"12/60/28": 2, "16/60/60": 1})
        self.assertEqual(axes["engine"], {"llama 10250": 2, "llama 0.4.0-dev": 1})
        self.assertEqual(axes["baseline"], {"?": 3})        # no row recorded one
        self.assertEqual(axes["caps"], {"?": 3})            # nor the per-call caps

    def test_caps_axis_tells_a_raised_cap_apart(self):
        """2026-10-15: the ON batch runs at 512/4096 and gemma was measured at 256/2048 in
        the same pass. Without this axis the board would read them as one experiment, and a
        row clipped by a small cap looks exactly like a weak model."""
        clipped, roomy = mk("a"), mk("b")
        clipped["tools"]["tools_max_tokens"] = 256
        clipped["agent"]["agent_max_tokens"] = 2048
        roomy["tools"]["tools_max_tokens"] = 512
        roomy["agent"]["agent_max_tokens"] = 4096
        self.assertEqual(report.caps_label(clipped), "tools 256/agent 2048")
        self.assertEqual(report.caps_label(mk("c")), "?")
        self.assertEqual(report.condition_axes([clipped, roomy])["caps"],
                         {"tools 256/agent 2048": 1, "tools 512/agent 4096": 1})
        self.assertIn("caps", report.mixed_axes([clipped, roomy]))

    def test_mixed_axes_is_empty_for_a_homogeneous_pool(self):
        pool = [mk("a"), mk("b")]
        for r in pool:
            r["task_signature"] = "16/60/60"
            r["baseline_flags"] = report.baseline_flags()
        self.assertEqual(report.mixed_axes(pool), [])

    def test_mixed_axes_names_only_the_axis_that_differs(self):
        """The ADR-0008 case: same tasks, same build, a different KV baseline. Nothing else
        in the data says those two rows are not comparable."""
        pool = [mk("a"), mk("b")]
        for r in pool:
            r["task_signature"] = "16/60/60"
            r["baseline_flags"] = report.baseline_flags()
        pool[1]["baseline_flags"] = "--cache-type-k q4_0 --cache-type-v q4_0"
        self.assertEqual(report.mixed_axes(pool), ["baseline"])

    def test_mixed_axes_names_the_task_set(self):
        pool = [mk("a"), mk("b")]
        pool[0]["task_signature"] = "16/60/60"
        pool[1]["task_signature"] = "12/60/28"
        self.assertEqual(report.mixed_axes(pool), ["task set"])

    def test_mixed_axes_names_the_engine_build(self):
        """§C10: llama 0.4.0-dev and 0.6.0-dev live inside the SAME task set today."""
        pool = [mk("a"), mk("b")]
        for r in pool:
            r["task_signature"] = "16/60/60"
            r["baseline_flags"] = report.baseline_flags()
        pool[1]["server_build"] = "0.4.0-dev+b31b71f"
        self.assertEqual(report.mixed_axes(pool), ["engine"])

    def test_scoreboard_notes_a_baseline_only_mix(self):
        pool = [mk("a"), mk("b")]
        for r in pool:
            r["task_signature"] = "16/60/60"
            r["baseline_flags"] = report.baseline_flags()
        pool[1]["baseline_flags"] = "--cache-type-k q4_0 --cache-type-v q4_0"
        out = report.render(pool, W)
        self.assertIn("mixes conditions", out)
        # values sort by row count, then by value — both have 1 row here
        first, second = sorted(report.baseline_id(r) for r in pool)
        self.assertIn(f"baseline   {first} — 1 row", out)
        self.assertIn(f"{second} — 1 row", out)
        self.assertNotIn("task set", out.split("NOTE:")[1])

    def test_scoreboard_lists_every_mixed_axis(self):
        pool = [mk("a"), mk("b"), mk("c")]
        pool[0]["task_signature"] = "16/60/60"
        pool[1]["task_signature"] = pool[2]["task_signature"] = "12/60/28"
        pool[0]["baseline_flags"] = report.baseline_flags()   # the other two predate it
        out = report.render(pool, W)
        self.assertIn("task set   16/60/60 tasks — 1 row", out)
        self.assertIn("12/60/28 tasks — 2 rows", out)
        self.assertIn("baseline   ? — 2 rows", out)
        self.assertIn(f"{report.baseline_id(pool[0])} — 1 row", out)

    # --- Set label + --sort orderings (§C9 follow-up) ---------------------------------
    def test_set_label_carries_version_and_task_set(self):
        r = mk("m")
        r["tasks_version"] = "v3"
        r["task_signature"] = "16/60/60"
        self.assertEqual(report.set_label(r), "v3·16/60/60")

    def test_set_label_tolerates_a_row_without_version(self):
        r = mk("m")
        r.pop("tasks_version", None)
        self.assertEqual(report.set_label(r), "?·?/?/?")

    def test_set_size_sums_the_counts_and_flags_incomplete_rows(self):
        self.assertEqual(report._set_size("16/60/60"), 136)
        self.assertEqual(report._set_size("8/60/24"), 92)
        self.assertEqual(report._set_size("?/60/60"), -1)   # a dimension not measured

    def _pool_for_sorting(self):
        a = mk("a", speed_ms=100, gen_tps=100, tools=0.5, code=1.0, agent=0.5)
        b = mk("b", speed_ms=10, gen_tps=300, tools=1.0, code=0.5, agent=1.0)
        c = mk("c", speed_ms=50, gen_tps=200, tools=0.9, code=0.9, agent=0.9)
        a["task_signature"], b["task_signature"], c["task_signature"] = "16/60/60", "12/60/28", "16/60/60"
        return [a, b, c]

    def test_sort_by_each_key(self):
        pool = self._pool_for_sorting()

        def first(sort):
            return next(n.split()[0] for n in report.render(pool, W, sort=sort).splitlines()
                        if n and n[0] in "abc" and " " in n[:4])

        self.assertEqual(first("tools"), "b")     # tools 1.0
        self.assertEqual(first("code"), "a")      # code 1.0
        self.assertEqual(first("agent"), "b")     # agent 1.0
        self.assertEqual(first("speed"), "b")     # 300 t/s (throughput, SPEC §5)
        self.assertEqual(first("global"), "c")    # 0.87 (b 0.85, a 0.63)

    def test_sort_by_version_groups_the_sets(self):
        # 'version' is not a metric: the biggest set comes first and the global orders
        # inside each group (a/c = 16/60/60 with global 0.63/0.87, b = 12/60/28 at 0.85).
        pool = self._pool_for_sorting()
        table1 = report.render(pool, W, sort="version").split("=== Tokens per second")[0]
        rows = [n for n in table1.splitlines() if n and n[0] in "abc" and " " in n[:4]]
        self.assertEqual([r.split()[0] for r in rows], ["c", "a", "b"])
        self.assertIn("16/60/60", rows[0])
        self.assertIn("16/60/60", rows[1])
        self.assertIn("12/60/28", rows[2])

    def test_sort_falls_back_to_global_on_an_unknown_key(self):
        pool = self._pool_for_sorting()
        self.assertEqual(report.render(pool, W, sort="nope"),
                         report.render(pool, W, sort="global"))

    def test_table1_shows_the_set_column(self):
        r = mk("m", thinking="off")
        r["tasks_version"] = "v4"
        r["task_signature"] = "16/60/60"
        out = report.render([r], W)
        self.assertIn("SET", out)
        self.assertIn("v4·16/60/60", out)

    def test_runs_filenames_distinguish_mode(self):
        runs = self.tmpdir / "runs"
        with config.override(RESULTS_RUNS=runs):
            report.save_result(mk("m", thinking="off"))
            report.save_result(mk("m", thinking="on"))
            names = sorted(p.name for p in runs.glob("*.json"))
        self.assertEqual(len(names), 2)
        self.assertTrue(any(n.endswith("-m-off.json") for n in names), names)
        self.assertTrue(any(n.endswith("-m-on.json") for n in names), names)

    def test_forget_removes_both_modes(self):
        report.save_result(mk("m", thinking="off"))
        report.save_result(mk("m", thinking="on"))
        report.save_result(mk("other", thinking="off"))
        self.assertEqual(report.forget("m"), 2)
        self.assertEqual(len(report.load_pool()), 1)

    def test_render_tolerates_rows_without_thinking(self):
        report.save_result(mk("m", thinking="off"))
        report.save_result(mk("m2"))  # legacy: no key
        out = report.render(report.load_pool(), W)
        self.assertIn("m", out)
        self.assertIn("m2", out)

    def test_table1_labels_think_and_excluded(self):
        # R4+R5 thinking_batches: THINK column + count of excluded in the score
        # (per-row asserts: "on"/"—" would only show up from other columns)
        report.save_result(mk("m", code=1.0, code_excluded=2, thinking="off"))
        report.save_result(mk("n", code=0.5, thinking="on"))
        report.save_result(mk("o", speed_ms=100))  # legacy (speed amb valor)
        out = report.render(report.load_pool(), W)
        self.assertIn("THINK", out)
        block = out.split("\n\n")[0].splitlines()  # Table 1 (before the tokens block)
        rows = {l.split()[0]: l for l in block if l[:1].isalpha()}
        self.assertIn("off", rows["m"])
        self.assertIn("on", rows["n"])
        self.assertIn("100% (2 excl.)", rows["m"])
        self.assertIn("50%", rows["n"])
        self.assertIn("—", rows["o"])  # legacy: mode — (speed shows 100ms)

    def test_table2_labels_rows_with_mode(self):
        report.save_result(mk("m", thinking="off"))
        out = report.render(report.load_pool(), W, level="verbose")
        self.assertIn("THINK", out)
        self.assertIn("off", out)

    def test_table3_marks_mode(self):
        r = mk("m", thinking="on")
        r["code"]["trace"] = [{"id": "t1", "lang": "python", "passed": True,
                               "detail": "OK"}]
        report.save_result(r)
        out = report.render(report.load_pool(), W, show_tasks=True)
        self.assertIn("THINK", out)
        self.assertIn("on", out)

    def test_forget_by_bare_name_when_stored_as_relative_path(self):
        # The 'model' field is stored as a relative path; forgetting by bare name must work.
        report.save_result(mk("models/foo.gguf"))
        self.assertEqual(len(report.load_pool()), 1)
        report.forget("foo")
        self.assertEqual(len(report.load_pool()), 0)

    def test_forget_by_absolute_path_when_stored_as_relative_path(self):
        report.save_result(mk("models/bar.gguf"))
        report.forget("/home/jordi/ia/llama/models/bar.gguf")
        self.assertEqual(len(report.load_pool()), 0)

    def test_forget_by_full_relative_path(self):
        report.save_result(mk("models/baz.gguf"))
        report.forget("models/baz.gguf")
        self.assertEqual(len(report.load_pool()), 0)

    def test_forget_bare_name_when_model_name_has_dots(self):
        # Regression: names with internal dots ('Qwen3.8', 'Ornith-1.5') must work.
        # _model_stem must strip ONLY the .gguf extension, never a dot from the name.
        report.save_result(mk("models/Qwen3.8-27B-Heretic-Q4_K_M.gguf"))
        self.assertEqual(len(report.load_pool()), 1)
        report.forget("Qwen3.8-27B-Heretic-Q4_K_M")   # bare file name
        self.assertEqual(len(report.load_pool()), 0)

    def test_forget_returns_removed_count(self):
        # The caller must know whether anything was removed: it returns the number of
        # deleted entries (0 when nothing matches). Avoids the CLI's false "removed".
        report.save_result(mk("m"))
        report.save_result(mk("other"))
        self.assertEqual(len(report.load_pool()), 2)
        self.assertEqual(report.forget("m"), 1)          # borra 1
        self.assertEqual(len(report.load_pool()), 1)     # en queda un altre
        self.assertEqual(report.forget("noexistent"), 0)  # no coincideix -> 0
        self.assertEqual(len(report.load_pool()), 1)      # no canvia

    # --- Granularity: --info (per-task) / --verbose (+per-language) ----------
    def _with_traces(self, model="m", tools=True, code=True, agent=True):
        r = mk(model, speed_ms=100, tools=1.0 if tools else 0.5,
               code=1.0 if code else 0.5, agent=1.0 if agent else 0.0)
        if tools:
            r["tools"]["trace"] = [{"id": "multi-arg", "passed": True,
                                    "detail": "got=get_weather expected=get_weather"}]
        if code:
            r["code"]["trace"] = [{"id": "stack", "lang": "java", "passed": False,
                                   "detail": "AssertionError line 12"},
                                  {"id": "func", "lang": "python", "passed": True,
                                   "detail": "ok"}]
            r["code"]["by_lang"] = {"java": 0.0, "python": 1.0}
        if agent:
            r["agent"]["trace"] = [{"id": "fix-fib", "lang": "python", "passed": True,
                                    "turns": 3}]
            r["agent"]["by_lang"] = {"python": 1.0}
        return r

    def test_info_shows_per_task_detail(self):
        report.save_result(self._with_traces())
        out = report.render(report.load_pool(), W, level="info")
        self.assertIn("Per-task detail", out)
        self.assertIn("✓", out)   # fix-fib / func passed
        self.assertIn("✗", out)   # stack fails
        self.assertIn("multi-arg", out)

    def test_default_level_has_no_task_detail(self):
        report.save_result(self._with_traces())
        out = report.render(report.load_pool(), W)  # level default
        self.assertNotIn("Per-task detail", out)

    def test_verbose_adds_by_lang_table(self):
        report.save_result(self._with_traces())
        out_info = report.render(report.load_pool(), W, level="info")
        out_verbose = report.render(report.load_pool(), W, level="verbose")
        # verbose includes Table 2 (per language), info does not have it
        self.assertIn("By language", out_verbose)
        self.assertNotIn("By language", out_info)
        # verbose NO LONGER includes the task detail; show_tasks=True is needed to see it.
        self.assertNotIn("Per-task detail", out_verbose)
        out_verbose_task = report.render(report.load_pool(), W, level="verbose",
                                         show_tasks=True)
        self.assertIn("Per-task detail", out_verbose_task)

    def test_render_robust_to_missing_granularity(self):
        # Partial model: without dimensions/code/agent, or with no trace at all.
        report.save_result({"model": "partial1"})                       # almost nothing
        report.save_result(mk("partial2", tools=0.0))                   # without code/agent
        report.save_result(mk("partial3", tools=1.0, code=1.0, agent=1.0,
                              code_lang={}, agent_lang={}))              # empty traces
        # Neither --info nor --verbose may fail.
        for lvl in ("info", "verbose"):
            out = report.render(report.load_pool(), W, level=lvl)
            self.assertIn("MODEL", out)


class TestRunSpread(unittest.TestCase):
    """--runs N (graders): a row whose trace carries the per-run outcomes ([1, 0, 'x'])
    renders the spread of the mean next to it. Single-run rows — every row of a pool
    measured without --runs — render exactly as before."""

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        # RESULTS_RUNS too: save_result writes the receipt (and the agent sidecar)
        # there, and overriding only POOL_FILE dropped junk receipts into the real
        # results/runs/ (docs/conventions.md §Testing). DEBRIEF_DIR as well: the
        # evidence export rides the same save_result call.
        self.enterContext(config.override(POOL_FILE=self.tmpdir / "pool.jsonl",
                                          RESULTS_RUNS=self.tmpdir / "runs",
                                          DEBRIEF_DIR=self.tmpdir / "debrief"))

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    @staticmethod
    def multi_row(model="multi"):
        """3 runs per dimension. Section scores = what graders aggregate: mean over
        tasks of (non-excluded passes / non-excluded attempts)."""
        r = mk(model, speed_ms=100, gen_tps=10.0, prompt_tps=100.0,
               tools=5 / 6, code=7 / 9, agent=5 / 6)
        r["tools"]["runs"] = 3
        r["tools"]["trace"] = [{"id": "t1", "passed": True, "runs": [1, 1, 1]},
                               {"id": "t2", "passed": False, "runs": [1, 1, 0]}]
        r["code"]["runs"] = 3
        r["code"]["trace"] = [{"id": "c1", "lang": "python", "passed": True, "runs": [1, 1, 1]},
                              {"id": "c2", "lang": "python", "passed": True, "runs": [1, 1, 1]},
                              {"id": "c3", "lang": "python", "passed": False, "runs": [1, 0, 0]}]
        r["agent"]["runs"] = 3
        r["agent"]["trace"] = [{"id": "a1", "lang": "python", "passed": True, "runs": [1, 1, "x"]},
                               {"id": "a2", "lang": "python", "passed": False, "runs": [1, 1, 0]}]
        return r

    def test_run_spread_per_dimension_and_global(self):
        """Per run index: mean over the tasks not excluded in that run; spread = sample
        stddev of those index scores. Hand-computed for this fixture:
        tools [1, 1, .5] -> .2887 · code [1, 2/3, 2/3] -> .1925 · agent [1, 1, 0] -> .5774
        (the 'x' of a1 leaves run 3 measured by a2 alone) · globals [1, .9, .5] -> .2646."""
        sp = report.run_spread(self.multi_row(), W, 100)
        self.assertAlmostEqual(sp["tools"], 0.2886751345948129, places=10)
        self.assertAlmostEqual(sp["code"], 0.1924500897298753, places=10)
        self.assertAlmostEqual(sp["agent"], 0.5773502691896257, places=10)
        self.assertAlmostEqual(sp["global"], 0.2645751311064590, places=10)

    def test_render_shows_mean_plus_spread(self):
        report.save_result(self.multi_row())
        out = report.render(report.load_pool(), W)
        row = [l for l in out.splitlines() if l.startswith("multi")][0]
        self.assertIn("83% ±29", row)    # tools: mean 5/6
        self.assertIn("78% ±19", row)    # code: mean 7/9
        self.assertIn("83% ±58", row)    # agent: mean 5/6
        self.assertIn("0.84 ±26", row)   # weighted global, per-index globals
        # SET column (§C9 follow-up): label·task-set, right after THINK. The exact
        # alignment is pinned by test_mixed_pool_keeps_the_columns_aligned.
        self.assertIn("— x·2/3/2 ", row)
        self.assertIn("10 t/s", row)          # the speed column is throughput
        self.assertTrue(row.endswith("0.84 ±26"), row)

    def test_single_run_row_has_no_spread(self):
        # Today's pool: no section carries 'runs' -> run_spread is None and no cell changes.
        r = mk("solo", speed_ms=100, gen_tps=10.0, prompt_tps=100.0, tools=0.5, code=0.5, agent=0.5)
        self.assertIsNone(report.run_spread(r, W, 100))
        report.save_result(r)
        out = report.render(report.load_pool(), W)
        self.assertNotIn("±", out)
        solo = [l for l in out.splitlines() if l.startswith("solo")][0]
        self.assertIn("x·?/?/?", solo)
        self.assertIn("50%", solo)
        self.assertIn("0.57", solo)

    def test_mixed_pool_keeps_the_columns_aligned(self):
        # A single-run row in the same table keeps its own text; only the columns widen.
        report.save_result(self.multi_row())
        report.save_result(mk("solo", speed_ms=100, tools=0.5, code=0.5, agent=0.5))
        out = report.render(report.load_pool(), W)
        lines = out.splitlines()
        self.assertIn("83% ±29", out)
        self.assertIn("50%", out)
        self.assertNotIn("50% ±", out)
        multi = next(l for l in lines if l.startswith("multi"))
        row = next(l for l in lines if l.startswith("solo"))
        self.assertEqual(len(multi), len(row))   # both rows share the widened columns

    def test_partial_multi_run_row_gets_no_invented_spread(self):
        # Only one run index has valid attempts -> no stddev, no ± anywhere.
        r = self.multi_row()
        r["tools"]["trace"] = [{"id": "t1", "passed": True, "runs": [1, "x", "x"]}]
        r["code"]["trace"] = [{"id": "c1", "lang": "python", "passed": True, "runs": ["x", "x", "x"]}]
        r["agent"]["trace"] = [{"id": "a1", "lang": "python", "passed": True, "runs": ["x", "x", 1]}]
        self.assertIsNone(report.run_spread(r, W, 100))

    def test_stable_multi_run_row_shows_a_zero_spread(self):
        # Measured three times and identical every time: the honest answer is ±0.
        r = self.multi_row()
        for d in ("tools", "code", "agent"):
            for t in r[d]["trace"]:
                t["runs"] = [1, 1, 1]
        sp = report.run_spread(r, W, 100)
        self.assertEqual({k: round(v) for k, v in sp.items()},
                         {"tools": 0, "code": 0, "agent": 0, "global": 0})
        report.save_result(r)
        out = report.render(report.load_pool(), W)
        self.assertIn("83% ±0", out)
        self.assertIn("0.84 ±0", out)


class TestOptimalMode(unittest.TestCase):
    """C8: one thinking mode dominates when it is not quality-worse (tools/
    code/agent, speed excluded) AND finishes in no more wall time. Both rows
    need wall_time_s; pre-C8 rows get no verdict."""

    @staticmethod
    def row(mode, wall, code=0.9, tools=1.0, agent=1.0, ms=100):
        return {"model": "models/foo.gguf", "thinking": mode, "wall_time_s": wall,
                "speed": {"speed_ms": ms, "gen_tps": 100.0, "prompt_tps": 100.0},
                "tools": {"score": tools}, "agent": {"score": agent},
                "code": {"score": code, "excluded": 0}}

    def test_off_dominates_equal_quality_cheaper(self):
        rows = [self.row("off", 450, code=0.917), self.row("on", 2100, code=0.933)]
        self.assertEqual(report.optimal_mode(rows), "off")
        self.assertEqual(report.optimal_by_slug(rows), {"models_foo": "off"})

    def test_on_dominates_when_cheaper(self):
        rows = [self.row("off", 2100, code=0.90), self.row("on", 450, code=0.917)]
        self.assertEqual(report.optimal_mode(rows), "on")

    def test_quality_collapse_blocks_even_when_faster(self):
        rows = [self.row("off", 450, code=0.70), self.row("on", 2100, code=0.933)]
        self.assertIsNone(report.optimal_mode(rows))

    def test_missing_wall_no_verdict(self):
        rows = [self.row("off", None), self.row("on", 500)]
        self.assertIsNone(report.optimal_mode(rows))
        self.assertEqual(report.optimal_by_slug(rows), {})

    def test_single_mode_no_verdict(self):
        self.assertIsNone(report.optimal_mode([self.row("off", 450)]))

    def test_exact_tie_resolves_off(self):
        rows = [self.row("off", 500, 0.9), self.row("on", 500, 0.9)]
        self.assertEqual(report.optimal_mode(rows), "off")

    def test_star_in_scoreboard_render(self):
        pool = [self.row("off", 450, code=0.917), self.row("on", 2100, code=0.933)]
        out = "\n".join(report._render_global_rows(pool, config.WEIGHTS, "Global"))
        self.assertIn("off ★", out)
        self.assertNotIn("on ★", out)


class TestAgentConvoSidecar(unittest.TestCase):
    """Agent conversations ride out-of-band: the pool row stays lean with only
    a pointer, the full episodes live in a sidecar file next to the receipt."""

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.enterContext(config.override(POOL_FILE=self.tmpdir / "pool.jsonl",
                                          RESULTS_MODELS=self.tmpdir / "models",
                                          RESULTS_RUNS=self.tmpdir / "runs"))

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def test_conversations_go_to_sidecar(self):
        r = mk("m", speed_ms=50)
        r["thinking"] = "off"
        r["agent"]["conversations"] = {"a": [[{"role": "user", "content": "hi"}]]}
        report.save_result(r)
        pool = report.load_pool()
        self.assertEqual(len(pool), 1)
        self.assertNotIn("conversations", pool[0]["agent"])
        self.assertIn("conversations_file", pool[0]["agent"])
        sidecar = self.tmpdir / "runs" / pool[0]["agent"]["conversations_file"]
        self.assertTrue(sidecar.is_file())
        self.assertEqual(json.loads(sidecar.read_text()),
                         {"a": [[{"role": "user", "content": "hi"}]]})

    def test_no_conversations_no_sidecar(self):
        r = mk("m", speed_ms=50)
        r["thinking"] = "off"
        report.save_result(r)
        self.assertNotIn("conversations_file", report.load_pool()[0]["agent"])
        self.assertEqual(list((self.tmpdir / "runs").glob("*-agent-convos.json")), [])


if __name__ == "__main__":
    unittest.main()
