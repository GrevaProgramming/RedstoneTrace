import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRIPTS_DIR = os.path.join(_REPO_ROOT, "scripts")
for _p in (_REPO_ROOT, _SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from report_summary import (  # noqa: E402
    build_summary_lines,
    classify_hitches,
    classify_render_thread_time,
    format_duration_short,
    format_suspect_row,
    pick_primary_bottleneck,
    short_bottleneck_label,
)
from autonomous_investigator import AutonomousPerformanceInvestigator  # noqa: E402


def _spark():
    return {
        "total_samples": 263,
        "caller_chains": [
            {"chain": "opengl.GL32C.nglClientWaitSync <- opengl.GL32C.glClientWaitSync <- minecraft.class_310.handler$gch000$sodium$preRender", "mod": "sodium", "total_pct": 17.5},
            {"chain": "minecraft.class_310.handler$fgc000$paramax$throttleUnfocused", "mod": "paramax", "total_pct": 13.7},
            {"chain": "minecraft.class_310.paramax$preciseWait", "mod": "paramax", "total_pct": 8.4},
            {"chain": "system.JNI.invokeV <- glfw.GLFW.glfwPollEvents", "mod": "opengl_lwjgl", "total_pct": 6.5},
            {"chain": "system.JNI.invokePV <- glfw.GLFW.glfwSwapBuffers", "mod": "opengl_lwjgl", "total_pct": 4.2},
            {"chain": "mca.MCAClient.isPlayerRendererAllowed", "mod": "mod:net.conczin.mca", "total_pct": 2.3},
        ],
        "hitch_snapshots": [
            {"phase": "swap", "frames": ["system.JNI.invokeV", "glfw.GLFW.glfwPollEvents", "systems.RenderSystem.flipFrame"]},
            {"phase": "swap", "frames": ["system.JNI.invokeV", "glfw.GLFW.glfwPollEvents", "systems.RenderSystem.flipFrame"]},
        ],
        "phase_hotspots": {
            "tick": {
                "total_samples": 40,
                "mods": [{"mod": "mod:net.conczin.mca", "samples": 20, "pct": 50.0}],
                "methods": [{"method": "mca.MCAClient.tick", "mod": "mod:net.conczin.mca", "total": 20, "pct": 50.0, "hitch": 0}],
            }
        },
    }


def _probe(with_boundary=False):
    rows = [
        {"ts_mono_s": 110.0, "render_ms": 290.0, "swap_ms": 271.0, "frame_other_ms": 2.0, "tick_ms": 1.0, "world_ms": 5.0},
        {"ts_mono_s": 120.0, "render_ms": 260.0, "swap_ms": 241.0, "frame_other_ms": 2.0, "tick_ms": 1.0, "world_ms": 5.0},
        {"ts_mono_s": 130.0, "render_ms": 215.0, "swap_ms": 5.0, "frame_other_ms": 118.0, "tick_ms": 1.0, "world_ms": 20.0, "hud_ms": 1.0},
    ]
    if with_boundary:
        rows.append({"ts_mono_s": 199.5, "render_ms": 280.0, "swap_ms": 270.0})
    return {
        "probe_status": "RECORDED",
        "render_ms": {"p50": 18.1, "p95": 29.8},
        "gl_gpu_ms": {"p50": 24.1, "p95": 27.2},
        "clock_anchor": {"ts_mono_s": 100.0},
        "last_ts_mono_s": 200.0 if with_boundary else None,
        "worst_frames": rows,
        "phase_breakdown": {
            "tick": {"label": "Client Tick", "p50": 0.0, "p95": 8.4, "max": 44.5, "pct_of_frame_p50": 0.0},
            "swap": {"label": "SwapBuffers / Flip", "p50": 0.55, "p95": 6.4, "max": 271.9, "pct_of_frame_p50": 3.0},
            "particles": {"label": "Particles", "p50": 0.06, "p95": 0.4, "max": 1.4, "pct_of_frame_p50": 0.3},
        },
        "tick_detail": {"pct_of_frames": 36.0, "when_ticking": {"p50": 6.1, "p95": 9.0}, "mean_ms_per_frame": 2.3},
        "gpu_phase_breakdown": {
            "composite": {"label": "Iris Composite/Shaders GPU", "p50": 7.75, "pct_of_gpu_p50": 32.2},
            "dh": {"label": "Distant Horizons GPU", "p50": 5.03, "pct_of_gpu_p50": 20.9},
        },
        "spark_profile": _spark(),
    }


def _suspects():
    return [
        {"suspect": "In-Game Spark Profiler Hotspot: `sodium` (23.6% total)", "severity": "MODERATE",
         "evidence": "attributed 23.6% to `sodium` primarily during `idle` phase.", "actionable_fix": "A/B disable sodium", "issue_id": "ISSUE_PROBE_MOD_HITCH_HOTSPOT"},
        {"suspect": "In-Game GPU Pass Bottleneck: Iris Composite/Shaders GPU", "severity": "HIGH",
         "evidence": "GPU p50=24.1 ms", "actionable_fix": "Lower shader quality", "issue_id": "A"},
        {"suspect": "Chronic GPU 3D Saturation (94.4%)", "severity": "HIGH",
         "evidence": "GPU saturated", "actionable_fix": "Reduce GPU workload", "issue_id": "B"},
        {"suspect": "In-Game GPU / Swap Bottleneck (GL GPU p95=48.5 ms)", "severity": "HIGH",
         "evidence": "swap spikes", "actionable_fix": "Check VSync", "issue_id": "C"},
    ]


def _report(ps, suspects=None, discovery=None):
    return SimpleNamespace(
        session_id="sess_x", overall_status="SEVERE_HITCHING", p50_ms=22.8, p95_ms=48.1, max_hitch_ms=290.9,
        hitch_clusters=[1, 2, 3, 4], total_frames_observed=868, gameplay_frames_analyzed=868,
        capture_warmup_s=0.0, warmup_frames_excluded=0, warmup_hitch_count=0,
        enhanced_analysis={"probe_summary": ps}, top_suspects_and_fixes=suspects or [], discovery=discovery,
    )


class TestRenderThreadWaitClassification(unittest.TestCase):
    def test_waiting_vs_working_split(self):
        res = classify_render_thread_time(_spark())
        kinds = {w["kind"]: w["pct"] for w in res["waiting"]}
        self.assertAlmostEqual(kinds["gpu_fence"], 17.5, places=1)
        self.assertAlmostEqual(kinds["frame_limiter"], 22.1, places=1)
        self.assertAlmostEqual(kinds["window_events"], 6.5, places=1)
        self.assertAlmostEqual(kinds["swap"], 4.2, places=1)
        self.assertAlmostEqual(res["waiting_pct"], 50.3, places=1)
        self.assertAlmostEqual(res["working_pct"], 49.7, places=1)

    def test_empty_spark_is_safe(self):
        res = classify_render_thread_time({})
        self.assertEqual(res["samples"], 0)
        self.assertEqual(res["waiting"], [])


class TestHitchGrouping(unittest.TestCase):
    def test_groups_by_cause_and_detects_poll_events(self):
        hs = classify_hitches(_probe())
        kinds = {g["kind"]: g for g in hs["groups"]}
        self.assertEqual(kinds["window_events"]["count"], 2)
        self.assertEqual(kinds["frame_other"]["count"], 1)
        self.assertEqual(hs["boundary"], [])
        self.assertAlmostEqual(kinds["window_events"]["times"][0], 10.0, places=1)

    def test_capture_boundary_hitches_are_separated(self):
        hs = classify_hitches(_probe(with_boundary=True))
        self.assertEqual(len(hs["boundary"]), 1)
        self.assertEqual(sum(g["count"] for g in hs["groups"]), 3)


class TestSummaryRendering(unittest.TestCase):
    def test_summary_sections_dedup_and_drilldown(self):
        disc = {
            "suspect_assessments": [
                {"subsystem": "GPU 3D Engine Saturation", "verdict": "REJECTED",
                 "rationale": "GPU 3D Engine activity was moderate/flat (94.4% during hitches vs 94.4%, delta +0.0%)."},
                {"subsystem": "Java Monitor Contention", "verdict": "REJECTED",
                 "rationale": "Asynchronous JFR recorded 0 monitor contention events above its configured threshold."},
            ]
        }
        txt = "\n".join(build_summary_lines(_report(_probe(), _suspects(), discovery=disc)))
        for heading in ("## Verdict", "## Where Frame Time Goes", "## Render Thread: Working vs Waiting",
                        "## Freezes & Stutters (frames >= 100 ms)", "## Top Suspects & Actionable Fixes (Mods / Config / Runtime)",
                        "## Checked And Cleared"):
            self.assertIn(heading, txt)
        self.assertIn("| CPU Phase", txt)
        self.assertIn("| GPU Pass", txt)
        self.assertIn("|---", txt)
        self.assertIn("Limiting factor: GPU", txt)
        self.assertIn("Biggest tunable cost: Shader Post-Processing (Iris)", txt)
        # idle-phase wait is not reported as a mod hotspot, and the 3 GPU findings merge into one item
        self.assertNotIn("Spark Profiler Hotspot", txt)
        self.assertIn("(+2 related finding(s) merged)", txt)
        # 94.4% GPU usage must NOT appear under Checked And Cleared
        self.assertNotIn("94.4%", txt)
        self.assertIn("No Java thread-lock freezes detected.", txt)
        # tick is explained per-tick instead of a misleading 0.0 median, with a mod drill-down
        self.assertIn("only 36% of frames contain one", txt)
        self.assertIn("mod:net.conczin.mca 50%", txt)
        self.assertIn("2x Windows paused the game window", txt)

    def test_summary_degrades_without_probe(self):
        txt = "\n".join(build_summary_lines(_report(None, [])))
        self.assertIn("## Verdict", txt)
        self.assertNotIn("## Where Frame Time Goes", txt)

    def test_tick_spike_drilldown_and_config_aware_candidates(self):
        from issue_candidate_engine import IssueCandidateEngine
        ps = _probe()
        ps["tick_ms"] = {"p50": 6.1, "p95": 17.9, "p99": 45.0, "max": 83.0}
        ps["gpu_phase_breakdown"]["dh"]["p50"] = 12.6
        ps["gpu_phase_breakdown"]["dh"]["pct_of_gpu_p50"] = 29.0
        ps["spark_profile"]["tick_spike_hotspots"] = {
            "threshold_ms": 10.0,
            "total_samples": 18,
            "mods": [{"mod": "entityculling", "samples": 10, "pct": 55.6}],
            "methods": [{"method": "class_638.handler$cdg000$entityculling$tickEntity", "mod": "entityculling", "total": 10, "pct": 55.6, "hitch": 2}],
            "caller_chains": [{"chain": "entityculling.tickEntity <- ClientWorld.tickEntities", "mod": "entityculling", "total": 10, "pct": 55.6}],
        }
        ps["spark_profile"]["mod_hotspots"] = [
            {"mod": "iris", "total": 168, "total_pct": 18.5, "baseline_pct": 19.6, "hitch": 9, "hitch_pct": 9.2, "hitch_enrichment": 0.47, "dominant_phase": "world", "top_methods": [{"method": "GlStateManager.redirect$dkf000$iris$modify", "count": 35}]},
        ]
        summary_txt = "\n".join(build_summary_lines(_report(ps, [])))
        self.assertIn("slow ticks (>=10ms, n=18): entityculling 56%", summary_txt)

        rep = IssueCandidateEngine.evaluate_investigation(
            investigation_report={"session_id": "s", "p50_ms": 35.3, "p95_ms": 79.3, "p99_ms": 175.5, "max_hitch_ms": 395.7, "gameplay_frames_analyzed": 1200, "overall_status": "SEVERE_HITCHING"},
            metadata={"shaders": "Newer Bliss SR.zip"},
            shader_config={"VL_RENDERING_RESOLUTION_SCALE": "0.25", "SHADOW_FILTER_SAMPLE_COUNT": "4", "shadowDistance": "32.0", "shadowMapResolution": "1024", "RENDER_ENTITY_SHADOWS": False, "ENTITY_SHADOW_AMOUNT": "0"},
            game_options={"entityDistanceScaling": "1.75", "maxFps": "60", "enableVsync": "false"},
            mod_configs={"distant_horizons": {"maxHorizontalResolution": "BLOCK", "verticalQuality": "HIGH", "lodChunkRenderDistanceRadius": 96, "transparency": "COMPLETE"}},
            enhanced_analysis={"probe_summary": ps, "jfr_highlights": {"render_stack_analysis": {"hitch_window": {"sample_count": 18, "gl_waits": {"glfw_poll_events": 8, "gl_client_wait_sync": 0, "glfw_swap_buffers": 0, "gl_finish_flush": 0}}}}},
        )
        by_id = {c.issue_id: c for c in rep.all_issues}
        self.assertNotIn("ISSUE_PROBE_MOD_HITCH_HOTSPOT", by_id)  # baseline iris wrapper suppressed
        self.assertIn("ISSUE_INGAME_TICK_SPIKE", by_id)
        self.assertNotIn("/sparkc profiler", by_id["ISSUE_INGAME_TICK_SPIKE"].recommended_fix)
        self.assertIn("entityDistanceScaling", by_id["ISSUE_INGAME_TICK_SPIKE"].recommended_fix)
        self.assertIn("maxHorizontalResolution=BLOCK", by_id["ISSUE_PROBE_GPU_PASS_BOTTLENECK"].recommended_fix)
        self.assertIn("glfwPollEvents", by_id["ISSUE_JFR_GL_FENCE_OR_SWAP_STALL"].recommended_fix)


class TestFormatHumanReportLayout(unittest.TestCase):
    def test_summary_precedes_full_evidence(self):
        with tempfile.TemporaryDirectory() as tmpd:
            with open(os.path.join(tmpd, "metadata.json"), "w", encoding="utf-8") as mf:
                json.dump({"session_id": "layout_test"}, mf)
            with open(os.path.join(tmpd, "valinor_probe.jsonl"), "w", encoding="utf-8") as pf:
                t = 1000.0
                pf.write(json.dumps({"type": "meta", "ts_mono_s": t}) + "\n")
                for i in range(1, 220):
                    t += 0.025
                    pf.write(json.dumps({"ts_mono_s": round(t, 6), "frame": i, "render_ms": 22.0, "swap_ms": 1.0, "gl_gpu_ms": 20.0}) + "\n")
            report = AutonomousPerformanceInvestigator.investigate_session(tmpd, ruled_out_map={})
            txt = report.format_human_report()
            self.assertIn("# RedstoneTrace Performance Report", txt)
            self.assertIn("FULL EVIDENCE (reference)", txt)
            self.assertLess(txt.index("## Verdict"), txt.index("FULL EVIDENCE (reference)"))
            self.assertEqual(txt.count("## Overall Result"), 0)


class TestCardHelpers(unittest.TestCase):
    def test_format_duration_short(self):
        self.assertEqual(format_duration_short(None), "--")
        self.assertEqual(format_duration_short(0), "--")
        self.assertEqual(format_duration_short(42.4), "42s")
        self.assertEqual(format_duration_short(223.2), "3m 43s")

    def test_short_bottleneck_labels(self):
        self.assertEqual(
            short_bottleneck_label({"suspect": "In-Game GPU Pass Bottleneck: Iris Composite/Shaders GPU (p50=7.8 ms / 32%, GL GPU p95=27.2 ms)"}),
            ("Shaders GPU", "7.8 ms (32% of GPU)"),
        )
        self.assertEqual(
            short_bottleneck_label({"suspect": "In-Game GPU Pass Bottleneck: Distant Horizons GPU (p50=5.0 ms / 21%, GL GPU p95=27.2 ms)"}),
            ("Distant Horizons GPU", "5.0 ms (21% of GPU)"),
        )
        self.assertEqual(
            short_bottleneck_label({"suspect": "Render Thread Blocked on Window Event Poll (`glfwPollEvents` in `flipFrame`) (11/20 samples, 55.0%)"}),
            ("Windows Freeze", "window/input pause"),
        )
        self.assertEqual(
            short_bottleneck_label({"suspect": "In-Game Spark Profiler Hotspot: `iris` (17.7% total, 9.2% during hitches)"}),
            ("Mod: iris", "17.7% of render thread"),
        )
        self.assertEqual(
            short_bottleneck_label(None, overall_status="SMOOTH_PERFORMANCE"),
            ("None", "running smoothly"),
        )

    def test_pick_primary_bottleneck_skips_idle_wait_hotspot(self):
        title, sub = pick_primary_bottleneck(_suspects(), overall_status="SEVERE_HITCHING")
        self.assertEqual(title, "Shaders GPU")
        self.assertEqual(sub, "heaviest GPU pass")

    def test_format_suspect_row_active_assessment_and_ruled_out(self):
        r_active = format_suspect_row("active_issue", {
            "suspect": "In-Game GPU Pass Bottleneck: Iris Composite/Shaders GPU (p50=7.8 ms / 32%, GL GPU p95=27.2 ms)",
            "severity": "HIGH",
            "evidence": "Top GPU passes...",
            "actionable_fix": "Lower Bliss quality.",
        })
        self.assertEqual(r_active["name"], "Shaders GPU")
        self.assertEqual(r_active["status"], "HIGH")
        self.assertEqual(r_active["finding"], "Heaviest GPU pass")
        self.assertIn("Fix: Lower Bliss quality.", r_active["detail"])

        r_cleared = format_suspect_row("assessment", {
            "subsystem": "Render Thread CPU Saturation",
            "verdict": "REJECTED",
            "rationale": "Render Thread CPU remained moderate/flat during hitches (63.1%).",
        })
        self.assertEqual(r_cleared["name"], "Main CPU")
        self.assertEqual(r_cleared["status"], "CLEARED")
        self.assertEqual(r_cleared["finding"], "Not CPU-maxed")

        r_pos = format_suspect_row("assessment", {
            "subsystem": "Iris Shader Pipeline (Bliss_v2.1.2.zip)",
            "verdict": "POSSIBLE_CONTRIBUTOR",
            "rationale": "Active shaderpack detected.",
        })
        self.assertEqual(r_pos["name"], "Shader Pack")
        self.assertEqual(r_pos["status"], "POSSIBLE")
        self.assertEqual(r_pos["finding"], "Active shaderpack")

        r_out = format_suspect_row("ruled_out", {
            "title": "ParaMax Frame Pacing (`paramax$preciseWait`)",
            "issue_id": "ISSUE_MOD_PARAMAX_FRAME_PACING",
            "user_note": "Tested & ruled out by user",
        })
        self.assertEqual(r_out["status"], "RULED OUT")
        self.assertEqual(r_out["finding"], "Dismissed by you")
        self.assertNotIn("(", r_out["name"])


if __name__ == "__main__":
    unittest.main()
