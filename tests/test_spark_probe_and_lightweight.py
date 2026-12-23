import json
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch, MagicMock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(REPO_ROOT, "scripts")
for p in (REPO_ROOT, SCRIPTS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import etw_engine
from asynchronous_jfr_engine import AsynchronousJfrController, JfrProfileMode
from telemetry_engine import (
    _harvest_valinor_probe,
    _probe_jsonl_path,
    _probe_spark_path,
    GpuSampler,
)
from issue_candidate_engine import IssueCandidateEngine
from autonomous_investigator import AutonomousPerformanceInvestigator


class TestSparkProbeAndLightweight(unittest.TestCase):

    def test_etw_profile_is_lightweight_in_memory(self):
        xml = etw_engine._VALINOR_WPRP_XML
        self.assertIn('LoggingMode="Memory"', xml)
        self.assertNotIn('LoggingMode="File"', xml)
        self.assertNotIn("SampledProfile", xml)
        self.assertNotIn("<Stacks>", xml)
        self.assertIn('BufferSize Value="512"', xml)

    def test_jfr_lightweight_profile_uses_memory_and_25ms(self):
        with tempfile.TemporaryDirectory() as tmpd:
            ctrl = AsynchronousJfrController(target_pid=99999, output_dir=tmpd)
            ctrl.jcmd_path = "jcmd.exe"
            ctrl.jfr_path = "jfr.exe"
            jfc_path, req = ctrl._write_profile_jfc(JfrProfileMode.LIGHTWEIGHT, 10, 20)
            self.assertIsNotNone(jfc_path)
            with open(jfc_path, "r", encoding="utf-8") as f:
                xml = f.read()
            self.assertIn("50 ms", xml)
            self.assertIn("1/s", xml)
            # ObjectAllocationSample stackTrace should be false in LIGHTWEIGHT mode
            self.assertIn('name="jdk.ObjectAllocationSample"', xml)
            idx = xml.index('name="jdk.ObjectAllocationSample"')
            chunk = xml[idx:idx + 220]
            self.assertIn(">false<", chunk)

            captured_cmds = []
            def fake_run(cmd, **kwargs):
                captured_cmds.append(cmd)
                m = MagicMock()
                m.returncode = 0
                m.stdout = "Started recording 1"
                m.stderr = ""
                return m

            with patch("asynchronous_jfr_engine.os.path.exists", return_value=True), \
                 patch("asynchronous_jfr_engine.subprocess.run", side_effect=fake_run):
                ok = ctrl.start_recording(mode=JfrProfileMode.LIGHTWEIGHT)
                self.assertTrue(ok)
                start_cmds = [c for c in captured_cmds if "JFR.start" in c]
                self.assertEqual(len(start_cmds), 1)
                self.assertIn("disk=false", start_cmds[0])

    def test_gpu_sampler_capturing_freshness_window(self):
        sampler = GpuSampler(target_pid=12345)
        sampler._latest_snapshot = {
            "gpu_3d_raw_pct": 82.0,
            "gpu_compute_raw_pct": 0.0,
            "gpu_copy_raw_pct": 1.0,
            "gpu_engine_activity_sum_pct": 83.0,
            "shared_mem_mb": 1200.0,
            "dedicated_mem_mb": 0.0,
            "status": "VALID",
            "t_mono": time.monotonic() - 8.5,
            "age_s": 0.0,
            "duration_ms": 120.0,
        }
        # Idle mode: 8.5s > 6.5s => STALE
        sampler.set_capturing(False)
        self.assertEqual(sampler.get_metrics()["status"], "STALE")
        # Capturing mode: 8.5s <= 10.5s => stays VALID with throttled 8s cadence
        sampler.set_capturing(True)
        self.assertEqual(sampler.get_metrics()["status"], "VALID")

    def test_harvest_phase_breakdown_spark_and_candidates_and_report(self):
        fake_pid = 876543
        probe_jsonl = _probe_jsonl_path(fake_pid)
        spark_json = _probe_spark_path(fake_pid)
        with tempfile.TemporaryDirectory() as tmpd:
            try:
                # Write 40 synthetic frames with clear Shadow + Composite phase costs
                with open(probe_jsonl, "w", encoding="utf-8") as f:
                    for i in range(40):
                        hitch = (i in (25, 32, 38))
                        row = {
                            "ts_mono_s": 100.0 + i * 0.5,
                            "frame": i + 1,
                            "render_ms": 95.0 if hitch else 28.0,
                            "tick_ms": 2.0,
                            "world_ms": 80.0 if hitch else 21.0,
                            "shadow_ms": 48.0 if hitch else 11.5,
                            "terrain_ms": 3.5,
                            "entities_ms": 2.1,
                            "particles_ms": 0.8,
                            "dh_ms": 2.4,
                            "composite_ms": 16.0 if hitch else 5.2,
                            "sr_upscale_ms": 1.4,
                            "gui_ms": 1.2,
                            "swap_ms": 12.0 if hitch else 3.8,
                            "gl_gpu_ms": 29.0 if hitch else 22.0,
                            "heap_used_mb": 4200.0 + i,
                        }
                        f.write(json.dumps(row) + "\n")

                spark_payload = {
                    "sample_interval_ms": 10,
                    "hitch_threshold_ms": 40.0,
                    "total_samples": 120,
                    "baseline_samples": 90,
                    "hitch_samples": 30,
                    "state_breakdown": {"native_gl_wait": 24, "java_park_wait": 6, "java_cpu": 90},
                    "phase_samples": {
                        "shadow": {"total": 52, "pct": 43.3, "hitch": 21, "hitch_pct": 70.0},
                        "composite": {"total": 30, "pct": 25.0, "hitch": 5, "hitch_pct": 16.7},
                    },
                    "mod_hotspots": [
                        {
                            "mod": "iris",
                            "total": 46,
                            "total_pct": 38.3,
                            "baseline": 26,
                            "baseline_pct": 28.9,
                            "hitch": 20,
                            "hitch_pct": 66.7,
                            "hitch_enrichment": 2.31,
                            "dominant_phase": "shadow",
                            "top_methods": [
                                {"method": "shadows.ShadowRenderer.renderShadows", "count": 29},
                                {"method": "pipeline.CompositeRenderer.renderAll", "count": 12},
                            ],
                        },
                        {
                            "mod": "minecraft_vanilla",
                            "total": 40,
                            "total_pct": 33.3,
                            "baseline": 34,
                            "baseline_pct": 37.8,
                            "hitch": 6,
                            "hitch_pct": 20.0,
                            "hitch_enrichment": 0.53,
                            "dominant_phase": "world",
                            "top_methods": [{"method": "minecraft.class_761.method_22710", "count": 18}],
                        },
                    ],
                    "top_methods": [
                        {"method": "shadows.ShadowRenderer.renderShadows", "mod": "iris", "total": 29, "total_pct": 24.2, "baseline": 12, "hitch": 17}
                    ],
                    "hitch_snapshots": [
                        {
                            "ts_mono_s": 112.5,
                            "elapsed_ms": 91.4,
                            "phase": "shadow",
                            "mod": "iris",
                            "state": "java_cpu",
                            "frames": [
                                "shadows.ShadowRenderer.renderShadows",
                                "pipeline.IrisRenderingPipeline.renderShadows",
                                "minecraft.class_761.method_22710",
                            ],
                        }
                    ],
                }
                with open(spark_json, "w", encoding="utf-8") as sf:
                    json.dump(spark_payload, sf)

                summary = _harvest_valinor_probe(fake_pid, tmpd)
                self.assertIsNotNone(summary)
                self.assertEqual(summary["probe_status"], "RECORDED")
                self.assertIn("phase_breakdown", summary)
                self.assertIn("shadow", summary["phase_breakdown"])
                self.assertIn("sr_upscale", summary["phase_breakdown"])
                self.assertIn("heap_used_mb", summary)
                self.assertIn("spark_profile", summary)
                self.assertTrue(os.path.isfile(os.path.join(tmpd, "valinor_probe_spark.json")))
                self.assertGreater(summary["phase_breakdown"]["shadow"]["p95"], 40.0)

                # Feed into IssueCandidateEngine
                inv_dict = {
                    "overall_status": "SEVERE_HITCHING",
                    "total_frames_observed": 1000,
                    "gameplay_frames_analyzed": 1000,
                    "severe_hitch_count": 12,
                    "p50_ms": 28.0,
                    "p95_ms": 48.0,
                    "p99_ms": 110.0,
                    "max_hitch_ms": 145.0,
                    "hitch_clusters": [{"start_ts": 100.0}],
                    "signal_comparisons": [],
                }
                disc = IssueCandidateEngine.evaluate_investigation(
                    investigation_report=inv_dict,
                    metadata={"metadata": {"shaders": "Bliss_SR.zip"}},
                    thread_snapshots=[],
                    budget_summary=None,
                    jfr_summary=None,
                    enhanced_analysis={"probe_summary": summary},
                    ruled_out_map={},
                )
                disc_dict = disc.to_dict()
                cand_ids = {c.get("issue_id") for c in (disc_dict.get("all_issues") or [])}
                self.assertIn("ISSUE_PROBE_PHASE_BOTTLENECK", cand_ids)
                self.assertIn("ISSUE_PROBE_MOD_HITCH_HOTSPOT", cand_ids)
                self.assertNotIn("ISSUE_UNATTRIBUTED_WAIT_OR_DRIVER_STALL", cand_ids)

                # Verify human report renders phase breakdown & Spark profiler section
                from autonomous_investigator import AutonomousInvestigationReport, CandidateHypothesis
                real_report = AutonomousInvestigationReport(
                    session_id="test_sess",
                    timestamp_generated="2026-11-21T08:00:00",
                    overall_status="SEVERE_HITCHING",
                    overall_summary="Hitches detected",
                    context_breakdown_pct={"ACTIVE_GAMEPLAY (FOREGROUND)": 100.0},
                    context_segments=[],
                    total_frames_observed=1000,
                    gameplay_frames_analyzed=1000,
                    excluded_unfocused_frames=0,
                    p50_ms=28.0,
                    p95_ms=48.0,
                    p99_ms=110.0,
                    p99_9_ms=135.0,
                    p99_99_ms=None,
                    max_hitch_ms=145.0,
                    severe_hitch_count=12,
                    hitch_clusters=[],
                    worst_event=None,
                    signal_comparisons=[],
                    primary_hypothesis=CandidateHypothesis(
                        category="GRAPHICS_PIPELINE",
                        confidence="HIGH",
                        evidence_tier=1,
                        evidence_points=["Iris Shadows p95=48.0 ms"],
                        limitations=[],
                        recommended_confirmation_test=None,
                    ),
                    other_candidates=[],
                    what_we_dont_know=[],
                    remote_multiplayer_limitations=[],
                    recommended_next_step="",
                    discovery=disc_dict,
                    enhanced_analysis={"probe_summary": summary, "jfr_instrumentation": {"state": "ABSENT"}},
                )
                txt = real_report.format_human_report()
                self.assertIn("## In-Game Frame Phase Breakdown & Spark-Style Profiler", txt)
                self.assertIn("Iris Shadows", txt)
                self.assertIn("SuperResolution Upscale", txt)
                self.assertIn("shadows.ShadowRenderer.renderShadows", txt)
                self.assertIn("Worst In-Game Hitch Stack Snapshots:", txt)
            finally:
                for p in (probe_jsonl, spark_json):
                    if os.path.isfile(p):
                        os.remove(p)


if __name__ == "__main__":
    unittest.main()
