import json
import os
import sys
import tempfile
import unittest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRIPTS_DIR = os.path.join(_REPO_ROOT, "scripts")
for _p in (_REPO_ROOT, _SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from telemetry_engine import (
    TelemetryCollector,
    _harvest_valinor_probe,
    _probe_hud_path,
    _probe_jsonl_path,
    _probe_spark_path,
)
from etw_engine import parse_xperf_cswitch_and_ready_text
from temporal_correlation_engine import TemporalCorrelationEngine, _deobfuscate_mc_symbol


class TestProbeGpuTimestampAndHitchJoin(unittest.TestCase):
    def test_gl_timestamp_delag_scene_summary_and_hitch_join(self):
        fake_pid = 777666
        jsonl_p = _probe_jsonl_path(fake_pid)
        spark_p = _probe_spark_path(fake_pid)

        with tempfile.TemporaryDirectory() as tmpd:
            # Write synthetic meta + 30 frames (3-frame GPU ring lag) + 2 scene rows
            with open(jsonl_p, "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "type": "meta", "pid": fake_pid, "ts_mono_s": 500.0,
                    "ts_wall_s": 1700000000.0, "gpu_method": "GL_TIMESTAMP", "ring_size": 4,
                }) + "\n")
                for i in range(1, 31):
                    # Frame 15 is a big hitch (185ms render, 140ms swap); its GPU timings arrive at frame 18!
                    is_hitch = (i == 15)
                    gpu_from_hitch = (i == 18)
                    row = {
                        "ts_mono_s": 500.0 + i * 0.05 + (0.15 if i >= 15 else 0.0),
                        "frame": i,
                        "render_ms": 185.0 if is_hitch else 24.0,
                        "tick_ms": 12.0 if is_hitch else 3.0,
                        "world_ms": 28.0,
                        "shadow_ms": 5.0,
                        "terrain_ms": 2.0,
                        "entities_ms": 1.5,
                        "particles_ms": 0.4,
                        "dh_ms": 2.5,
                        "composite_ms": 2.0,
                        "sr_upscale_ms": 1.0,
                        "gui_ms": 5.0,
                        "swap_ms": 140.0 if is_hitch else 1.5,
                        "gpu_for_frame": (i - 3) if i >= 4 else -1,
                        "gl_gpu_ms": 48.0 if gpu_from_hitch else (22.0 if i >= 4 else -1.0),
                        "gpu_shadow_ms": 9.0 if gpu_from_hitch else (4.0 if i >= 4 else -1.0),
                        "gpu_terrain_ms": 3.0 if i >= 4 else -1.0,
                        "gpu_entities_ms": 1.5 if i >= 4 else -1.0,
                        "gpu_particles_ms": 0.5 if i >= 4 else -1.0,
                        "gpu_dh_ms": 4.5 if i >= 4 else -1.0,
                        "gpu_composite_ms": 21.0 if gpu_from_hitch else (6.0 if i >= 4 else -1.0),
                        "gpu_sr_ms": 5.5 if gpu_from_hitch else (2.5 if i >= 4 else -1.0),
                        "heap_used_mb": 3500.0,
                    }
                    f.write(json.dumps(row) + "\n")
                f.write(json.dumps({
                    "type": "scene", "ts_mono_s": 500.5, "frame": 10,
                    "dim": "minecraft:overworld", "biome": "minecraft:forest",
                    "cx": 10, "y": 72, "cz": -4, "rain": False, "thunder": False,
                    "entities_dbg": "E: 45/190, B: 0, SD: 12",
                    "chunks_dbg": "C: 240/4624 (s) D: 12",
                    "particles_dbg": "P: 88",
                }) + "\n")
                f.write(json.dumps({
                    "type": "scene", "ts_mono_s": 501.5, "frame": 25,
                    "dim": "minecraft:overworld", "biome": "minecraft:forest",
                    "cx": 11, "y": 72, "cz": -4, "rain": True, "thunder": False,
                    "entities_dbg": "E: 55/210, B: 0, SD: 12",
                    "chunks_dbg": "C: 260/4624 (s) D: 12",
                    "particles_dbg": "P: 140",
                }) + "\n")

            with open(spark_p, "w", encoding="utf-8") as sf:
                json.dump({
                    "sample_interval_ms": 10,
                    "adaptive_baseline_interval_ms": 20,
                    "raw_handshakes": 40,
                    "hitch_threshold_ms": 40.0,
                    "total_samples": 70,
                    "baseline_samples": 60,
                    "hitch_samples": 10,
                    "state_breakdown": {"native_gl_wait": 12, "java_park_wait": 2, "java_cpu": 56},
                    "phase_samples": {"swap": {"total": 12, "pct": 17.1, "hitch": 8, "hitch_pct": 80.0}},
                    "mod_hotspots": [],
                    "top_methods": [],
                    "caller_chains": [
                        {"chain": "class_2841.method_12331 <- dsurround.FogScanner.tick", "mod": "dynamicsurroundings", "total": 14, "total_pct": 20.0, "hitch": 2}
                    ],
                    "hitch_snapshots": [
                        {
                            "ts_mono_s": 500.85,
                            "frame": 15,
                            "elapsed_ms": 142.0,
                            "phase": "swap",
                            "mod": "opengl_lwjgl",
                            "state": "native_gl_wait",
                            "frames": ["glfw.GLFW.nglfwSwapBuffers", "systems.RenderSystem.flipFrame"],
                        }
                    ],
                }, sf)

            summary = _harvest_valinor_probe(fake_pid, tmpd)
            self.assertIsNotNone(summary)
            self.assertTrue(os.path.isfile(os.path.join(tmpd, "valinor_probe.jsonl")))
            self.assertEqual(summary["clock_anchor"]["gpu_method"], "GL_TIMESTAMP")
            self.assertIn("gpu_phase_breakdown", summary)
            self.assertIn("composite", summary["gpu_phase_breakdown"])
            self.assertIn("sr_upscale", summary["gpu_phase_breakdown"])
            # Verify de-lagging moved frame 18's GPU timings (48ms / 21ms composite) onto frame 15!
            wf_15 = next(r for r in summary["worst_frames"] if r.get("frame") == 15)
            self.assertAlmostEqual(wf_15["gl_gpu_ms"], 48.0, places=1)
            self.assertAlmostEqual(wf_15["gpu_composite_ms"], 21.0, places=1)
            self.assertAlmostEqual(wf_15["gpu_sr_ms"], 5.5, places=1)
            # Verify scene summary
            sc = summary["scene_summary"]
            self.assertEqual(sc["samples"], 2)
            self.assertEqual(sc["top_biomes"][0]["biome"], "minecraft:forest")
            self.assertAlmostEqual(sc["rain_pct"], 50.0, places=1)

            # Write matching PresentMon frames + ETW summary and verify TemporalCorrelationEngine joins all 3
            with open(os.path.join(tmpd, "metadata.json"), "w", encoding="utf-8") as mf:
                json.dump({"session_id": "test_join", "mode": "Deep", "target_pid": fake_pid}, mf)
            with open(os.path.join(tmpd, "frame_events.jsonl"), "w", encoding="utf-8") as ff:
                for i in range(1, 31):
                    is_hitch = (i == 15)
                    t_end = 500.0 + i * 0.05 + (0.15 if i >= 15 else 0.0)
                    ft = 185.0 if is_hitch else 24.0
                    t_start = t_end - (ft / 1000.0)
                    rec = {
                        "sequence_id": i,
                        "timestamp": t_start,
                        "frame_time_ms": ft,
                        "quality": "VALID",
                        "context": {"game_state": "ACTIVE_GAMEPLAY", "window_state": "FOREGROUND"},
                        "raw": {
                            "MsBetweenPresents": ft,
                            "MsGPUBusy": 48.0 if is_hitch else 22.0,
                            "MsGPUTime": ft,
                            "MsGPUWait": ft - (48.0 if is_hitch else 22.0),
                            "MsGPULatency": 1.0,
                            "MsRenderPresentLatency": 1.0,
                            "MsCPUBusy": ft,
                            "MsCPUWait": 0.0,
                            "MsInPresentAPI": 0.0,
                            "PresentMode": "Hardware: Legacy Flip",
                        },
                    }
                    ff.write(json.dumps(rec) + "\n")

            etw_sched = parse_xperf_cswitch_and_ready_text(
                "CSwitch, 850000, javaw.exe (777666), 55, 132000\n",
                "ReadyThread, 860000, javaw.exe (777666), 55, 19000\n",
                fake_pid,
                etw_start_mono_s=500.0,
            )
            with open(os.path.join(tmpd, "etw_analysis_summary.json"), "w", encoding="utf-8") as ef:
                json.dump({"etw_status": "RECORDED", "scheduler_stats": etw_sched}, ef)

            eng = TemporalCorrelationEngine(session_dir=tmpd)
            tls = eng.extract_hitch_timelines(threshold_ms=100.0)
            self.assertEqual(len(tls), 1)
            h = tls[0]
            self.assertEqual(h.probe_frame, 15)
            self.assertEqual(h.probe_dominant_cpu_phase, "swap=140.0ms")
            self.assertEqual(h.probe_dominant_gpu_pass, "composite=21.0ms")
            self.assertIsNotNone(h.probe_spark_snapshot)
            self.assertAlmostEqual(h.etw_off_cpu_wait_ms, 132.0, places=1)
            self.assertAlmostEqual(h.etw_preempt_ms, 19.0, places=1)

            md = eng.generate_enhanced_report()
            self.assertIn("GL_TIMESTAMP", md)
            self.assertIn("CPU:swap=140.0ms", md)
            self.assertIn("GPU:composite=21.0ms", md)
            self.assertIn("ETWWait:132.0ms", md)
            self.assertIn("F07_INGAME_PROBE_PHASE_AND_GPU_ATTRIBUTION", md)
            self.assertIn("minecraft:forest", md)

    def test_expanded_intermediary_deobfuscation(self):
        self.assertIn("BlockPos$Iterate", _deobfuscate_mc_symbol("net.minecraft.class_5329.computeNext"))
        self.assertIn("World.getChunk", _deobfuscate_mc_symbol("net.minecraft.class_1937.method_8402"))

    def test_probe_fallback_when_presentmon_empty(self):
        from scripts.autonomous_investigator import AutonomousPerformanceInvestigator, InvestigationOverallStatus

        with tempfile.TemporaryDirectory() as tmpd:
            with open(os.path.join(tmpd, "metadata.json"), "w", encoding="utf-8") as mf:
                json.dump({"session_id": "probe_fallback_test", "target_pid": 9999, "capture_integrity": "NO_FRAMES"}, mf)
            with open(os.path.join(tmpd, "frame_events.jsonl"), "w", encoding="utf-8"):
                pass
            with open(os.path.join(tmpd, "telemetry_stream.jsonl"), "w", encoding="utf-8") as tf:
                tf.write(json.dumps({"seq": 1, "t_mono": 1000.5, "sys_cpu_overall": 40.0, "mc_cpu_pct": 120.0}) + "\n")
            with open(os.path.join(tmpd, "valinor_probe.jsonl"), "w", encoding="utf-8") as pf:
                t = 1000.0
                for idx in range(1, 220):
                    dt_s = 0.140 if idx == 120 else 0.025
                    t += dt_s
                    pf.write(json.dumps({
                        "ts_mono_s": round(t, 6),
                        "frame": idx,
                        "render_ms": round(dt_s * 1000.0, 2),
                        "swap_ms": 110.0 if idx == 120 else 1.5,
                        "gl_gpu_ms": 20.0,
                    }) + "\n")

            report = AutonomousPerformanceInvestigator.investigate_session(tmpd)
            self.assertNotEqual(report.overall_status, InvestigationOverallStatus.NO_FRAME_DATA.value)
            self.assertNotIn("No Presentation Frames Recorded", report.overall_summary)
            self.assertGreater(report.total_frames_observed, 200)
            self.assertGreater(report.p50_ms, 20.0)
            synthesized = AutonomousPerformanceInvestigator.synthesize_frames_from_probe(tmpd, [])
            self.assertGreater(len(synthesized), 200)
            self.assertTrue(all(f["source"] == "VALINOR_PROBE_FALLBACK" for f in synthesized))

        with tempfile.TemporaryDirectory() as empty_dir:
            with open(os.path.join(empty_dir, "metadata.json"), "w", encoding="utf-8") as mf:
                json.dump({"session_id": "empty_test"}, mf)
            empty_report = AutonomousPerformanceInvestigator.investigate_session(empty_dir)
            self.assertEqual(empty_report.overall_status, InvestigationOverallStatus.NO_FRAME_DATA.value)

    def test_stop_capture_probe_fallback_vs_true_no_frames(self):
        class _DummyFrameWorker:
            def __init__(self):
                self.stats = {"status": "IDLE_MONITORING"}

            def stop_capture_stream(self):
                return {"capture_integrity": "NO_FRAMES", "persisted_frame_events": 0}

            def stop(self):
                return {"errors": []}

        def _make_collector(pid, sdir):
            col = TelemetryCollector.__new__(TelemetryCollector)
            col.pid = pid
            col.session_dir = sdir
            col.is_capturing = True
            col.sample_count = 5
            col.start_capture_time = 100.0
            col.session_meta = {"mode": "Standard"}
            col.jfr_controller = None
            col.jfr_status = {}
            col.etw_session = None
            col.gpu_sampler = None
            col._disk_queue = None
            col._disk_stop_event = None
            col._disk_thread = None
            col._disk_queue_drops = 0
            col._disk_writer_stats = {"persisted_samples": 5, "write_failures": 0, "status": "COMPLETED"}
            col.frame_worker = _DummyFrameWorker()
            return col

        # Case 1: PresentMon NO_FRAMES + valinor-probe recorded frames -> PROBE_FALLBACK, no zero_frame_reason
        fake_pid = 888777
        jsonl_p = _probe_jsonl_path(fake_pid)
        spark_p = _probe_spark_path(fake_pid)
        try:
            with tempfile.TemporaryDirectory() as sdir:
                with open(jsonl_p, "w", encoding="utf-8") as f:
                    f.write(json.dumps({"type": "meta", "pid": fake_pid, "ts_mono_s": 1.0}) + "\n")
                    for i in range(1, 6):
                        f.write(json.dumps({
                            "ts_mono_s": 1.0 + i * 0.02,
                            "frame": i,
                            "render_ms": 16.0,
                            "swap_ms": 1.0,
                            "gl_gpu_ms": 10.0,
                        }) + "\n")
                col = _make_collector(fake_pid, sdir)
                col.stop_capture()
                self.assertEqual(col.session_meta.get("capture_integrity"), "PROBE_FALLBACK")
                self.assertEqual(col.session_meta.get("frame_source_fallback"), "VALINOR_PROBE_FALLBACK")
                self.assertEqual(col.session_meta.get("probe_frame_count"), 5)
                self.assertNotIn("zero_frame_reason", col.session_meta)

            # Case 2: PresentMon NO_FRAMES + valinor-probe recorded 0 frames -> stays NO_FRAMES with zero_frame_reason
            with tempfile.TemporaryDirectory() as empty_sdir:
                col_empty = _make_collector(888778, empty_sdir)
                col_empty.stop_capture()
                self.assertEqual(col_empty.session_meta.get("capture_integrity"), "NO_FRAMES")
                self.assertIn("zero_frame_reason", col_empty.session_meta)
        finally:
            for p in (jsonl_p, spark_p):
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass

    def test_granular_gui_breakdown_vs_legacy(self):
        fake_pid_gran = 888779
        fake_pid_leg = 888780
        try:
            # Granular GUI rows populate hud, screen, render_setup, frame_other and omit coarse 'gui'
            with tempfile.TemporaryDirectory() as sdir:
                jp = _probe_jsonl_path(fake_pid_gran)
                with open(jp, "w", encoding="utf-8") as f:
                    f.write(json.dumps({"type": "meta", "pid": fake_pid_gran, "ts_mono_s": 10.0}) + "\n")
                    for i in range(1, 25):
                        f.write(json.dumps({
                            "ts_mono_s": 10.0 + i * 0.02,
                            "frame": i,
                            "render_ms": 20.0,
                            "tick_ms": 3.0,
                            "world_ms": 10.0,
                            "hud_ms": 1.2,
                            "screen_ms": 0.4,
                            "render_setup_ms": 1.8,
                            "frame_other_ms": 2.6,
                            "gui_ms": 6.0,
                            "swap_ms": 1.0,
                        }) + "\n")
                summary = _harvest_valinor_probe(fake_pid_gran, sdir)
                self.assertIsNotNone(summary)
                bd = summary["phase_breakdown"]
                for k in ("hud", "screen", "render_setup", "frame_other"):
                    self.assertIn(k, bd)
                self.assertNotIn("gui", bd)
                self.assertAlmostEqual(bd["hud"]["p50"], 1.2, places=2)
                self.assertAlmostEqual(bd["screen"]["p50"], 0.4, places=2)
                self.assertAlmostEqual(bd["render_setup"]["p50"], 1.8, places=2)
                self.assertAlmostEqual(bd["frame_other"]["p50"], 2.6, places=2)

            # Legacy rows without granular GUI fields keep coarse 'gui'
            with tempfile.TemporaryDirectory() as sdir_leg:
                jp_leg = _probe_jsonl_path(fake_pid_leg)
                with open(jp_leg, "w", encoding="utf-8") as f:
                    f.write(json.dumps({"type": "meta", "pid": fake_pid_leg, "ts_mono_s": 10.0}) + "\n")
                    for i in range(1, 25):
                        f.write(json.dumps({
                            "ts_mono_s": 10.0 + i * 0.02,
                            "frame": i,
                            "render_ms": 20.0,
                            "tick_ms": 3.0,
                            "world_ms": 10.0,
                            "gui_ms": 6.0,
                            "swap_ms": 1.0,
                        }) + "\n")
                summary_leg = _harvest_valinor_probe(fake_pid_leg, sdir_leg)
                self.assertIsNotNone(summary_leg)
                bd_leg = summary_leg["phase_breakdown"]
                self.assertIn("gui", bd_leg)
                self.assertNotIn("hud", bd_leg)
                self.assertAlmostEqual(bd_leg["gui"]["p50"], 6.0, places=2)
        finally:
            for p in (_probe_jsonl_path(fake_pid_gran), _probe_spark_path(fake_pid_gran),
                      _probe_jsonl_path(fake_pid_leg), _probe_spark_path(fake_pid_leg)):
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass

    def test_hud_layer_and_spark_hud_breakdown_reported(self):
        from autonomous_investigator import AutonomousPerformanceInvestigator
        fake_pid = 888781
        jp = _probe_jsonl_path(fake_pid)
        sp = _probe_spark_path(fake_pid)
        hp = _probe_hud_path(fake_pid)
        try:
            with tempfile.TemporaryDirectory() as sdir:
                with open(jp, "w", encoding="utf-8") as f:
                    f.write(json.dumps({"type": "meta", "pid": fake_pid, "ts_mono_s": 50.0}) + "\n")
                    for i in range(1, 30):
                        f.write(json.dumps({
                            "ts_mono_s": 50.0 + i * 0.025,
                            "frame": i,
                            "render_ms": 25.0,
                            "tick_ms": 4.0,
                            "world_ms": 14.0,
                            "hud_ms": 4.5,
                            "screen_ms": 0.0,
                            "render_setup_ms": 0.5,
                            "frame_other_ms": 1.0,
                            "gui_ms": 6.0,
                            "swap_ms": 1.0,
                        }) + "\n")
                with open(sp, "w", encoding="utf-8") as f:
                    json.dump({
                        "total_samples": 100,
                        "baseline_samples": 90,
                        "hitch_samples": 10,
                        "mod_hotspots": [],
                        "hud_hotspots": {
                            "total_samples": 30,
                            "mods": [{"mod": "journeymap", "samples": 20, "pct": 66.7}],
                            "methods": [{"method": "MiniMap.drawOnHUD", "mod": "journeymap", "total": 20, "pct": 66.7, "hitch": 5}],
                        },
                    }, f)
                with open(hp, "w", encoding="utf-8") as f:
                    json.dump({
                        "layers": [
                            {"name": "HudOverlay", "mod": "mod:com.tiviacz.travelersbackpack", "calls": 29, "total_ms": 80.0, "mean_ms": 2.76, "max_ms": 9.1, "spikes_3ms": 4, "pct_of_hud": 61.5},
                            {"name": "vanilla_hud_layer_0", "mod": "minecraft_vanilla", "calls": 29, "total_ms": 50.0, "mean_ms": 1.72, "max_ms": 3.0, "spikes_3ms": 1, "pct_of_hud": 38.5},
                        ]
                    }, f)
                summary = _harvest_valinor_probe(fake_pid, sdir)
                self.assertIsNotNone(summary)
                self.assertIn("hud_breakdown", summary)
                self.assertEqual(summary["hud_breakdown"]["layers"][0]["name"], "HudOverlay")
                self.assertEqual(summary["hud_breakdown"]["spark_hud_hotspots"]["mods"][0]["mod"], "journeymap")

                # Persist minimal frame + metadata so AutonomousPerformanceInvestigator formats report
                with open(os.path.join(sdir, "metadata.json"), "w", encoding="utf-8") as mf:
                    json.dump({"session_id": "hud_test", "probe_frame_count": 29, "frame_source_fallback": "VALINOR_PROBE_FALLBACK"}, mf)
                report = AutonomousPerformanceInvestigator.investigate_session(sdir)
                txt = report.format_human_report()
                self.assertIn("In-Game HUD Breakdown", txt)
                self.assertIn("HudOverlay", txt)
                self.assertIn("journeymap", txt)
        finally:
            for p in (jp, sp, hp):
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass


if __name__ == "__main__":
    unittest.main()
