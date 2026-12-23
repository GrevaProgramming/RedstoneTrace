"""
Valinor Diagnostics - Advanced Telemetry & Diagnostic Attribution Engine
Operates 100% externally without modifying or injecting code into Minecraft.
Maintains strict categorization:
- MEASURED: directly sampled hardware/OS/JVM counters
- ESTIMATED: statistically aggregated or scaled values
- INFERRED: deduced from cross-metric correlation with confidence score
- UNAVAILABLE: explicitly flagged when instrumentation is lacking
"""

import os
import re
import sys
import glob
import math
import time
import json
import atexit
import weakref
import datetime
import subprocess
import threading
import ctypes
from ctypes import wintypes
from typing import Dict, List, Optional, Any, Tuple
import queue
from collections import deque
import psutil
import zipfile
import shutil
import tomllib
from dataclasses import dataclass, field, asdict
from enum import Enum

# Ensure both the repository root and scripts/ directory are importable regardless
# of working directory (e.g., C:\Windows\System32 when launched elevated via RunAs).
_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
from app_paths import get_app_dir
_REPO_ROOT = get_app_dir()
for _p in (_REPO_ROOT, _SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from asynchronous_jfr_engine import AsynchronousJfrController, JfrEventParser, JfrProfileMode, find_jdk_tool
except ImportError:
    try:
        from scripts.asynchronous_jfr_engine import AsynchronousJfrController, JfrEventParser, JfrProfileMode, find_jdk_tool
    except ImportError:
        AsynchronousJfrController = None
        JfrEventParser = None
        JfrProfileMode = None
        find_jdk_tool = None

try:
    from etw_engine import EtwTraceSession
except ImportError:
    try:
        from scripts.etw_engine import EtwTraceSession
    except ImportError:
        EtwTraceSession = None


def _probe_flag_path(pid: int) -> str:
    import tempfile
    return os.path.join(tempfile.gettempdir(), f"valinor_probe_active_{pid}.flag")


def _probe_jsonl_path(pid: int) -> str:
    import tempfile
    return os.path.join(tempfile.gettempdir(), f"valinor_probe_{pid}.jsonl")


def _probe_spark_path(pid: int) -> str:
    import tempfile
    return os.path.join(tempfile.gettempdir(), f"valinor_probe_spark_{pid}.json")


def _probe_hud_path(pid: int) -> str:
    import tempfile
    return os.path.join(tempfile.gettempdir(), f"valinor_probe_hud_{pid}.json")


def _harvest_valinor_probe(pid: int, session_dir: str) -> Optional[Dict[str, Any]]:
    """
    Summarize in-game valinor-probe sidecar timings (tick, world, shadow, terrain, entities,
    particles, dh, composite, sr_upscale, gui, swap, GL_TIME_ELAPSED, heap) and Spark-style
    Render-thread stack profile into session_dir.
    """
    flag_p = _probe_flag_path(pid)
    try:
        if os.path.isfile(flag_p):
            os.remove(flag_p)
    except Exception:
        pass

    src_p = _probe_jsonl_path(pid)
    spark_p = _probe_spark_path(pid)
    hud_p = _probe_hud_path(pid)
    has_probe = os.path.isfile(src_p)
    has_spark = os.path.isfile(spark_p)
    has_hud = os.path.isfile(hud_p)
    if not has_probe and not has_spark and not has_hud:
        return None
    time.sleep(0.28)  # allow the game's Render thread up to 250ms flag check to flush & close

    # Harvest Spark-style stack profile if produced by ValinorSparkSampler
    spark_profile: Optional[Dict[str, Any]] = None
    if os.path.isfile(spark_p):
        try:
            with open(spark_p, "r", encoding="utf-8", errors="replace") as sf:
                spark_profile = json.load(sf)
            try:
                with open(os.path.join(session_dir, "valinor_probe_spark.json"), "w", encoding="utf-8") as out_sf:
                    json.dump(spark_profile, out_sf, indent=2)
            except Exception:
                pass
        except Exception:
            spark_profile = None
        finally:
            try:
                os.remove(spark_p)
            except Exception:
                pass

    # Harvest per-layer HUD timing breakdown if produced by LayeredDrawerMixin
    hud_layers_data: Optional[Dict[str, Any]] = None
    if os.path.isfile(hud_p):
        try:
            with open(hud_p, "r", encoding="utf-8", errors="replace") as hf:
                hud_layers_data = json.load(hf)
            try:
                with open(os.path.join(session_dir, "valinor_probe_hud.json"), "w", encoding="utf-8") as out_hf:
                    json.dump(hud_layers_data, out_hf, indent=2)
            except Exception:
                pass
        except Exception:
            hud_layers_data = None
        finally:
            try:
                os.remove(hud_p)
            except Exception:
                pass

    rows: List[Dict[str, Any]] = []
    scene_rows: List[Dict[str, Any]] = []
    clock_anchor: Optional[Dict[str, Any]] = None
    if os.path.isfile(src_p):
        try:
            with open(src_p, "r", encoding="utf-8", errors="replace") as f:
                for ln in f:
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        rec = json.loads(ln)
                    except Exception:
                        continue
                    rtype = rec.get("type")
                    if rtype == "meta":
                        clock_anchor = rec
                    elif rtype == "scene":
                        scene_rows.append(rec)
                    else:
                        rows.append(rec)
        except Exception:
            rows = []
        finally:
            try:
                os.remove(src_p)
            except Exception:
                pass

    if not rows and not spark_profile:
        return None

    # De-lag ring-buffered GPU pass timings: map `gpu_for_frame` back onto its exact frame row
    # so frame N's CPU sub-phases and frame N's GPU sub-phases align 1:1 with zero GL pipeline stall.
    _GPU_PASS_KEYS = (
        "gl_gpu_ms",
        "gpu_shadow_ms",
        "gpu_terrain_ms",
        "gpu_entities_ms",
        "gpu_particles_ms",
        "gpu_dh_ms",
        "gpu_composite_ms",
        "gpu_sr_ms",
    )
    if rows and any(r.get("gpu_for_frame") is not None for r in rows):
        by_frame: Dict[int, Dict[str, Any]] = {}
        for r in rows:
            fn = r.get("frame")
            if isinstance(fn, int):
                by_frame[fn] = r
        aligned_gpu: Dict[int, Dict[str, float]] = {}
        for r in rows:
            tgt = r.get("gpu_for_frame")
            if isinstance(tgt, int) and tgt > 0 and tgt in by_frame:
                vals = {k: float(r[k]) for k in _GPU_PASS_KEYS if r.get(k) is not None and float(r.get(k, -1)) >= 0}
                if vals:
                    aligned_gpu[tgt] = vals
        for r in rows:
            fn = r.get("frame")
            if isinstance(fn, int) and fn in aligned_gpu:
                r.update(aligned_gpu[fn])
                r["gpu_aligned"] = True
            else:
                for k in _GPU_PASS_KEYS:
                    if k in r:
                        r[k] = -1.0
                r["gpu_aligned"] = False

    # Persist the aligned per-frame + meta + scene JSONL inside session_dir for offline hitch joining
    try:
        persisted_jsonl = os.path.join(session_dir, "valinor_probe.jsonl")
        with open(persisted_jsonl, "w", encoding="utf-8") as out_jf:
            if clock_anchor:
                out_jf.write(json.dumps(clock_anchor) + "\n")
            for r in rows:
                out_jf.write(json.dumps(r) + "\n")
            for sr in scene_rows:
                out_jf.write(json.dumps(sr) + "\n")
    except Exception:
        pass

    # Exclude the first 12s capture warm-up (alt-tab back into MC) when session spans >= 15s
    if rows:
        t_first = float(rows[0].get("ts_mono_s") or 0.0)
        t_last = float(rows[-1].get("ts_mono_s") or 0.0)
        active_rows = (
            [r for r in rows if float(r.get("ts_mono_s") or 0.0) >= (t_first + 12.0)]
            if (t_last - t_first) >= 15.0 else rows
        ) or rows
    else:
        active_rows = []

    def _stats(vals: List[float]) -> Dict[str, float]:
        if not vals:
            return {"p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0, "mean": 0.0}
        s = sorted(vals)
        n = len(s)
        return {
            "p50": round(s[int(0.50 * (n - 1))], 2),
            "p95": round(s[int(0.95 * (n - 1))], 2),
            "p99": round(s[int(0.99 * (n - 1))], 2),
            "max": round(s[-1], 2),
            "mean": round(sum(s) / n, 2),
        }

    def _col(key: str) -> List[float]:
        return [float(r[key]) for r in active_rows if r.get(key) is not None and float(r.get(key, -1)) >= 0]

    render_st = _stats(_col("render_ms"))
    tick_st = _stats(_col("tick_ms"))
    world_st = _stats(_col("world_ms"))
    swap_st = _stats(_col("swap_ms"))
    gpu_st = _stats(_col("gl_gpu_ms"))
    heap_vals = _col("heap_used_mb")

    has_granular_gui = any(
        r.get("hud_ms") is not None or r.get("frame_other_ms") is not None
        for r in active_rows
    )
    phase_defs = [
        ("tick", "tick_ms", "Client Tick"),
        ("shadow", "shadow_ms", "Iris Shadows"),
        ("terrain", "terrain_ms", "Sodium Terrain"),
        ("entities", "entities_ms", "Entities"),
        ("particles", "particles_ms", "Particles"),
        ("dh", "dh_ms", "Distant Horizons"),
        ("composite", "composite_ms", "Iris Composite/Shaders"),
        ("sr_upscale", "sr_upscale_ms", "SuperResolution Upscale"),
    ]
    if has_granular_gui:
        phase_defs.extend([
            ("hud", "hud_ms", "In-Game HUD"),
            ("screen", "screen_ms", "GUI Screen / Overlay"),
            ("render_setup", "render_setup_ms", "GameRenderer Setup / Blit"),
            ("frame_other", "frame_other_ms", "Frame Tasks / Pacing Wait"),
        ])
    else:
        phase_defs.append(("gui", "gui_ms", "GUI / HUD / Misc"))
    phase_defs.append(("swap", "swap_ms", "SwapBuffers / Flip"))
    phase_breakdown: Dict[str, Dict[str, Any]] = {}
    ref_p50 = max(render_st["p50"], 0.01)
    for key, col_name, label in phase_defs:
        vals = _col(col_name)
        if not vals:
            continue
        st = _stats(vals)
        phase_breakdown[key] = {
            "label": label,
            **st,
            "pct_of_frame_p50": round((st["p50"] / ref_p50) * 100.0, 1) if render_st["p50"] > 0 else 0.0,
        }

    gpu_phase_defs = [
        ("shadow", "gpu_shadow_ms", "Iris Shadows GPU"),
        ("terrain", "gpu_terrain_ms", "Sodium Terrain GPU"),
        ("entities", "gpu_entities_ms", "Entities GPU"),
        ("particles", "gpu_particles_ms", "Particles GPU"),
        ("dh", "gpu_dh_ms", "Distant Horizons GPU"),
        ("composite", "gpu_composite_ms", "Iris Composite/Shaders GPU"),
        ("sr_upscale", "gpu_sr_ms", "SuperResolution Upscale GPU"),
    ]
    gpu_phase_breakdown: Dict[str, Dict[str, Any]] = {}
    gpu_ref_p50 = max(gpu_st["p50"], 0.01)
    for key, col_name, label in gpu_phase_defs:
        vals = _col(col_name)
        if not vals:
            continue
        st = _stats(vals)
        gpu_phase_breakdown[key] = {
            "label": label,
            **st,
            "pct_of_gpu_p50": round((st["p50"] / gpu_ref_p50) * 100.0, 1) if gpu_st["p50"] > 0 else 0.0,
        }

    # Summarize 1 Hz scene context snapshots if recorded
    scene_summary: Optional[Dict[str, Any]] = None
    if scene_rows:
        from collections import Counter
        biomes = Counter(str(s.get("biome") or "").strip() for s in scene_rows if s.get("biome"))
        dims = Counter(str(s.get("dim") or "").strip() for s in scene_rows if s.get("dim"))
        rain_cnt = sum(1 for s in scene_rows if s.get("rain"))
        ent_rend: List[float] = []
        chunk_rend: List[float] = []
        part_cnt: List[float] = []
        for s in scene_rows:
            ed = str(s.get("entities_dbg") or "")
            m_e = re.search(r"E:\s*(\d+)/(\d+)", ed)
            if m_e:
                ent_rend.append(float(m_e.group(1)))
            cd = str(s.get("chunks_dbg") or "")
            m_c = re.search(r"C:\s*(\d+)/(\d+)", cd)
            if m_c:
                chunk_rend.append(float(m_c.group(1)))
            pd = str(s.get("particles_dbg") or "")
            m_p = re.search(r"(\d+)", pd)
            if m_p:
                part_cnt.append(float(m_p.group(1)))
        scene_summary = {
            "samples": len(scene_rows),
            "dimensions": [d for d, _ in dims.most_common(3)],
            "top_biomes": [{"biome": b, "samples": c} for b, c in biomes.most_common(4)],
            "rain_pct": round(100.0 * rain_cnt / len(scene_rows), 1),
            "entities_rendered": _stats(ent_rend) if ent_rend else None,
            "chunks_rendered": _stats(chunk_rend) if chunk_rend else None,
            "particles_active": _stats(part_cnt) if part_cnt else None,
        }

    worst = sorted(active_rows, key=lambda r: -float(r.get("render_ms") or 0.0))[:15]
    summary: Dict[str, Any] = {
        "probe_status": "RECORDED",
        "frame_count": len(rows),
        "analyzed_frame_count": len(active_rows),
        "render_ms": render_st,
        "tick_ms": tick_st,
        "world_ms": world_st,
        "swap_ms": swap_st,
        "gl_gpu_ms": gpu_st,
        "phase_breakdown": phase_breakdown,
        "gpu_phase_breakdown": gpu_phase_breakdown,
        "worst_frames": worst,
    }
    if clock_anchor:
        summary["clock_anchor"] = clock_anchor
    try:
        if active_rows:
            tick_vals = [
                float(r["tick_ms"]) for r in active_rows
                if r.get("tick_ms") is not None and float(r.get("tick_ms", -1)) > 0.05
            ]
            summary["tick_detail"] = {
                "pct_of_frames": round(100.0 * len(tick_vals) / len(active_rows), 1),
                "when_ticking": _stats(tick_vals) if tick_vals else None,
                "mean_ms_per_frame": round(
                    sum(float(r.get("tick_ms") or 0.0) for r in active_rows) / len(active_rows), 2),
            }
        ts_vals = [float(r["ts_mono_s"]) for r in rows if r.get("ts_mono_s") is not None]
        if ts_vals:
            summary["first_ts_mono_s"] = min(ts_vals)
            summary["last_ts_mono_s"] = max(ts_vals)
            summary["duration_s"] = round(max(ts_vals) - min(ts_vals), 1)
    except Exception:
        pass
    if scene_summary:
        summary["scene_summary"] = scene_summary
    if heap_vals:
        summary["heap_used_mb"] = _stats(heap_vals)
    if spark_profile:
        summary["spark_profile"] = spark_profile
    hud_layers = (hud_layers_data or {}).get("layers") if isinstance(hud_layers_data, dict) else None
    spark_hud = (spark_profile or {}).get("hud_hotspots") if isinstance(spark_profile, dict) else None
    if hud_layers or (isinstance(spark_hud, dict) and int(spark_hud.get("total_samples") or 0) > 0):
        hud_bd: Dict[str, Any] = {}
        if hud_layers:
            hud_bd["layers"] = hud_layers
        if isinstance(spark_hud, dict) and int(spark_hud.get("total_samples") or 0) > 0:
            hud_bd["spark_hud_hotspots"] = spark_hud
        summary["hud_breakdown"] = hud_bd

    try:
        with open(os.path.join(session_dir, "valinor_probe_summary.json"), "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2)
    except Exception:
        pass
    return summary

# ==============================================================================
# PROFILER CONFIGURATION & TUNABLE CONSTANTS
# ==============================================================================
# Centralizing operational constants here allows safe tuning of polling rates,
# freshness windows, buffer capacities, and heuristic thresholds without hunting
# through worker loops.

PROFILER_VERSION = "2.3.1-hardened"

# Suppress visible console windows when spawning PowerShell/jcmd/logman subprocesses
_CREATE_NO_WINDOW = 0x08000000

# Target Minecraft instance directory names and external tool locations
VALINOR_DIR_NAME = os.environ.get("REDSTONETRACE_INSTANCE_HINT", "")
VALINOR_OLD_DIR_NAME = os.environ.get("REDSTONETRACE_OLD_INSTANCE_HINT", "")
ADOPTIUM_JCMD = None
PRISM_PORTABLE_INSTANCES_DIR = os.environ.get("REDSTONETRACE_INSTANCES_DIR", "")

# Fast CPU Sampler & Disk Writer configuration
FAST_CPU_POLL_INTERVAL_S = 1.0          # Strict 1.0 Hz deadline interval for CPU/thread delta sampling
DISK_WRITER_QUEUE_MAXSIZE = 2000        # Bounded non-blocking queue capacity (~33 minutes of 1 Hz samples)
DISK_WRITER_DRAIN_TIMEOUT_S = 2.0       # Max wait time to flush pending telemetry records on stop_capture()

# GPU Sampler polling & freshness thresholds (Windows PDH Counters)
GPU_POLL_INTERVAL_S = 4.0               # Background interval between persistent PowerShell Get-Counter polls
GPU_POLL_INTERVAL_CAPTURING_S = 20.0    # Reduced poll cadence during active capture to minimize PDH/PowerShell CPU theft
GPU_QUERY_TIMEOUT_S = 6.0               # Subprocess timeout for a single PDH counter query
GPU_FRESH_MAX_AGE_S = 6.5               # Samples <= 6.5s old are reported as VALID / VALID_ZERO
GPU_STALE_MAX_AGE_S = 15.0              # Samples in (6.5s, 15.0s] are STALE; > 15.0s become UNAVAILABLE

# JVM Diagnostic Worker polling & freshness thresholds (HotSpot jcmd)
JVM_HEAP_POLL_INTERVAL_S = 10.0         # Interval between jcmd GC.heap_info queries
JVM_HEAP_QUERY_TIMEOUT_S = 2.5          # Subprocess timeout for GC.heap_info
JVM_HEAP_FRESH_MAX_AGE_S = 12.0         # Heap snapshot <= 12.0s old is VALID; (12.0s, 25.0s] is STALE
JVM_HEAP_STALE_MAX_AGE_S = 25.0         # Heap snapshot > 25.0s old is marked UNAVAILABLE
JVM_THREAD_DUMP_TIMEOUT_S = 3.5         # Subprocess timeout for one-shot startup jcmd Thread.print
JVM_THREAD_DUMP_STALE_MAX_AGE_S = 90.0  # Thread mapping age threshold before marking UNAVAILABLE

# Frame-Time & PresentMon Sidecar configuration
SYNTHETIC_FRAME_BUFFER_MAXLEN = 10000   # Rolling window size for synthetic FrameTimeWorker
PRESENTMON_FRAME_BUFFER_MAXLEN = 20000  # Rolling window size for live PresentMonFrameWorker
PRESENTMON_LIVE_PREVIEW_MAXLEN = 1500   # Tail window size for live UI percentile calculation
RECENT_STUTTERS_SNAPSHOT_LIMIT = 20     # Number of recent StutterEvents included in live UI snapshots
PRESENTMON_NO_FRAME_WARNING_S = 3.0     # Seconds without frames before surfacing NO_FRAME_DATA_WARNING
PRESENTMON_STALE_FRAME_MS = 2000.0      # Milliseconds since last frame before marking stream STALE
PRESENTMON_CONTEXT_POLL_INTERVAL_S = 0.5   # Minimum interval (2 Hz max) for Win32 foreground/cursor checks
PRESENTMON_MAX_WARNINGS = 10            # Max warning messages retained from PresentMon stdout/stderr

# Stutter detection & temporal correlation defaults
STUTTER_ABSOLUTE_THRESHOLD_MS = 50.0    # Frame interval >= 50ms (< 20 FPS) triggers ABSOLUTE_THRESHOLD stutter
STUTTER_RELATIVE_MULTIPLIER = 2.5       # Frame interval >= 2.5x rolling median triggers RELATIVE_SPIKE stutter
STUTTER_ROLLING_WINDOW_FRAMES = 60      # Number of prior frames used for local rolling median baseline
TEMPORAL_CORRELATOR_HISTORY_S = 15.0    # Seconds of 1 Hz CPU/GPU snapshots retained for stutter correlation


def is_process_elevated() -> bool:
    """
    Returns True if the current Python process is running with Windows Administrator
    privileges (required by Intel PresentMon to start real-time ETW trace sessions).
    """
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def get_primary_display_info() -> Dict[str, Any]:
    """
    Queries the primary monitor's active resolution and refresh rate via Win32 EnumDisplaySettingsW.
    Falls back to 1920x1080 @ 60 Hz cleanly if unavailable.
    """
    fallback = {
        'width': 1920,
        'height': 1080,
        'refresh_hz': 60,
        'frame_budget_ms': 16.7,
        'resolution': '1920x1080',
        'detected': False,
    }
    try:
        class _DEVMODEW(ctypes.Structure):
            _fields_ = [
                ("dmDeviceName", wintypes.WCHAR * 32),
                ("dmSpecVersion", wintypes.WORD),
                ("dmDriverVersion", wintypes.WORD),
                ("dmSize", wintypes.WORD),
                ("dmDriverExtra", wintypes.WORD),
                ("dmFields", wintypes.DWORD),
                ("dmPositionX", wintypes.LONG),
                ("dmPositionY", wintypes.LONG),
                ("dmDisplayOrientation", wintypes.DWORD),
                ("dmDisplayFixedOutput", wintypes.DWORD),
                ("dmColor", ctypes.c_short),
                ("dmDuplex", ctypes.c_short),
                ("dmYResolution", ctypes.c_short),
                ("dmTTOption", ctypes.c_short),
                ("dmCollate", ctypes.c_short),
                ("dmFormName", wintypes.WCHAR * 32),
                ("dmLogPixels", wintypes.WORD),
                ("dmBitsPerPel", wintypes.DWORD),
                ("dmPelsWidth", wintypes.DWORD),
                ("dmPelsHeight", wintypes.DWORD),
                ("dmDisplayFlags", wintypes.DWORD),
                ("dmDisplayFrequency", wintypes.DWORD),
            ]

        dm = _DEVMODEW()
        dm.dmSize = ctypes.sizeof(_DEVMODEW)
        if ctypes.windll.user32.EnumDisplaySettingsW(None, -1, ctypes.byref(dm)):
            w = int(dm.dmPelsWidth)
            h = int(dm.dmPelsHeight)
            hz = int(dm.dmDisplayFrequency) if int(dm.dmDisplayFrequency) > 1 else 60
            if w > 0 and h > 0:
                return {
                    'width': w,
                    'height': h,
                    'refresh_hz': hz,
                    'frame_budget_ms': round(1000.0 / hz, 1),
                    'resolution': f"{w}x{h}",
                    'detected': True,
                }
    except Exception:
        pass
    return fallback


class CpuTopology:
    """Discovers physical core topology (Hybrid P/E vs Unified SMP) via Win32 API."""
    @staticmethod
    def get_topology() -> Dict[str, Any]:
        GetLogicalProcessorInformationEx = ctypes.windll.kernel32.GetLogicalProcessorInformationEx
        try:
            GetLogicalProcessorInformationEx.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
            GetLogicalProcessorInformationEx.restype = wintypes.BOOL
        except Exception:
            pass
        buf_size = wintypes.DWORD(0)
        GetLogicalProcessorInformationEx(0, None, ctypes.byref(buf_size))

        raw_cores = []

        if buf_size.value > 0:
            buf = (ctypes.c_uint8 * buf_size.value)()
            if GetLogicalProcessorInformationEx(0, buf, ctypes.byref(buf_size)):
                offset = 0
                b = bytes(buf)
                while offset + 8 <= buf_size.value:
                    sz = int.from_bytes(b[offset+4:offset+8], 'little')
                    if sz <= 0 or offset + sz > buf_size.value:
                        break
                    eff_class = b[offset+9] if offset + 10 <= buf_size.value else 0
                    group_mask = int.from_bytes(b[offset+32:offset+40], 'little') if offset + 40 <= buf_size.value else 0
                    logical_cpus = [i for i in range(64) if (group_mask & (1 << i))]
                    raw_cores.append({
                        'eff_class': eff_class,
                        'logical_cpus': logical_cpus,
                        'mask': f"0x{group_mask:04x}"
                    })
                    offset += sz

        distinct_classes = {c['eff_class'] for c in raw_cores}
        is_hybrid = len(distinct_classes) > 1
        max_eff_class = max(distinct_classes) if distinct_classes else 0

        p_logical = []
        e_logical = []
        cores = []
        for core_idx, raw in enumerate(raw_cores):
            eff_class = raw['eff_class']
            logical_cpus = raw['logical_cpus']
            if not is_hybrid or eff_class == max_eff_class:
                core_type = "P-Core" if is_hybrid else "Unified Core"
                p_logical.extend(logical_cpus)
            else:
                core_type = "E-Core"
                e_logical.extend(logical_cpus)

            cores.append({
                'core_index': core_idx,
                'type': core_type,
                'efficiency_class': eff_class,
                'logical_cpus': logical_cpus,
                'mask': raw['mask']
            })

        return {
            'total_cores': len(cores),
            'total_logical': len(p_logical) + len(e_logical),
            'is_hybrid': is_hybrid,
            'p_logical_cpus': sorted(p_logical),
            'e_logical_cpus': sorted(e_logical),
            'details': cores
        }


class ProcessDetector:
    @staticmethod
    def _discover_prism_instances_roots() -> List[str]:
        """Discovers candidate PrismLauncher / MultiMC instances root directories dynamically."""
        roots: List[str] = []
        for env_key in ("VALINOR_PRISM_INSTANCES_DIR", "PRISM_INSTANCES_DIR"):
            ev = os.environ.get(env_key)
            if ev:
                roots.append(ev)
        if PRISM_PORTABLE_INSTANCES_DIR:
            roots.append(PRISM_PORTABLE_INSTANCES_DIR)
        parent_dir = os.path.dirname(_REPO_ROOT)
        for p in sorted(glob.glob(os.path.join(parent_dir, "PrismLauncher*", "instances"))):
            roots.append(p)
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            roots.append(os.path.join(appdata, "PrismLauncher", "instances"))
            roots.append(os.path.join(appdata, "MultiMC", "instances"))
        # Deduplicate preserving order
        seen = set()
        unique: List[str] = []
        for r in roots:
            norm = os.path.normcase(os.path.abspath(r)) if r else ""
            if r and norm not in seen:
                seen.add(norm)
                unique.append(r)
        return unique

    @staticmethod
    def _looks_like_mc_dir(path: Optional[str]) -> bool:
        if not path or not os.path.isdir(path):
            return False
        return any(
            os.path.exists(os.path.join(path, marker))
            for marker in ("options.txt", "mods", "shaderpacks", "config")
        )

    @staticmethod
    def _read_instance_cfg_and_mmc_pack(inst_root: str) -> Tuple[Optional[str], Optional[str]]:
        """Reads Prism/MultiMC instance.cfg name and mmc-pack.json Minecraft version (read-only)."""
        inst_name: Optional[str] = None
        mc_version: Optional[str] = None
        cfg_path = os.path.join(inst_root, "instance.cfg")
        if os.path.isfile(cfg_path):
            try:
                with open(cfg_path, 'r', encoding='utf-8', errors='ignore') as f:
                    for line in f:
                        if line.startswith("name="):
                            v = line.split("=", 1)[1].strip()
                            if v:
                                inst_name = v
                            break
            except Exception:
                pass
        pack_path = os.path.join(inst_root, "mmc-pack.json")
        if os.path.isfile(pack_path):
            try:
                with open(pack_path, 'r', encoding='utf-8', errors='ignore') as f:
                    pdata = json.load(f)
                for comp in pdata.get("components", []) or []:
                    if isinstance(comp, dict) and comp.get("uid") == "net.minecraft" and comp.get("version"):
                        mc_version = str(comp["version"])
                        break
            except Exception:
                pass
        return inst_name, mc_version

    @classmethod
    def extract_instance_metadata_from_proc(
        cls,
        cmdline_list: List[str],
        proc_cwd: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Extracts Minecraft directory, instance name, MC version, and launch resolution from process
        command-line arguments and CWD without hardcoding specific machine paths.
        """
        cmdline_str = " ".join(cmdline_list or [])
        game_dir: Optional[str] = None
        mc_version: Optional[str] = None
        width: Optional[str] = None
        height: Optional[str] = None

        args = cmdline_list or []
        for idx, tok in enumerate(args):
            if tok == "--gameDir" and idx + 1 < len(args):
                game_dir = args[idx + 1]
            elif tok.startswith("--gameDir="):
                game_dir = tok.split("=", 1)[1]
            elif tok == "--version" and idx + 1 < len(args):
                mc_version = args[idx + 1]
            elif tok.startswith("--version="):
                mc_version = tok.split("=", 1)[1]
            elif tok == "--assetIndex" and idx + 1 < len(args) and not mc_version:
                mc_version = args[idx + 1]
            elif tok == "--width" and idx + 1 < len(args):
                width = args[idx + 1]
            elif tok == "--height" and idx + 1 < len(args):
                height = args[idx + 1]

        # Infer game_dir from cmdline patterns (Prism/MultiMC/Modrinth/CurseForge) or CWD
        if not game_dir or not os.path.isdir(game_dir):
            m_inst = re.search(
                r'([A-Za-z]:\\[^"\']*?(?:\\instances|\\profiles|\\Instances)\\([^\\"\']+))',
                cmdline_str,
                re.IGNORECASE,
            )
            if m_inst:
                cand_base = m_inst.group(1)
                for sub in (".minecraft", "minecraft", ""):
                    cand = os.path.join(cand_base, sub) if sub else cand_base
                    if cls._looks_like_mc_dir(cand):
                        game_dir = cand
                        break
        if (not game_dir or not os.path.isdir(game_dir)) and cls._looks_like_mc_dir(proc_cwd):
            game_dir = proc_cwd

        detected_instance_dir = "UNKNOWN"
        inst_root: Optional[str] = None
        if game_dir:
            norm_gd = os.path.normpath(game_dir)
            base_gd = os.path.basename(norm_gd).lower()
            if base_gd in (".minecraft", "minecraft"):
                inst_root = os.path.dirname(norm_gd)
                detected_instance_dir = os.path.basename(inst_root)
            else:
                inst_root = norm_gd
                detected_instance_dir = os.path.basename(norm_gd)

        cfg_name = None
        pack_mc_ver = None
        detected_loader = "unknown"
        if inst_root and os.path.isdir(inst_root):
            cfg_name, pack_mc_ver = cls._read_instance_cfg_and_mmc_pack(inst_root)
            if pack_mc_ver:
                mc_version = pack_mc_ver
            pack_path = os.path.join(inst_root, "mmc-pack.json")
            if os.path.isfile(pack_path):
                try:
                    with open(pack_path, 'r', encoding='utf-8', errors='ignore') as pf:
                        pdata = json.load(pf)
                    comp_uids = {str(c.get("uid", "")).lower() for c in (pdata.get("components") or []) if isinstance(c, dict)}
                    if "net.neoforged" in comp_uids:
                        detected_loader = "neoforge"
                    elif "net.minecraftforge" in comp_uids:
                        detected_loader = "forge"
                    elif "net.fabricmc.fabric-loader" in comp_uids:
                        detected_loader = "fabric"
                    elif "org.quiltmc.quilt-loader" in comp_uids:
                        detected_loader = "quilt"
                    elif "net.minecraft" in comp_uids:
                        detected_loader = "vanilla"
                except Exception:
                    pass
        if detected_loader == "unknown":
            low_cmd = cmdline_str.lower()
            if "neoforge" in low_cmd:
                detected_loader = "neoforge"
            elif "minecraftforge" in low_cmd or "fmlclient" in low_cmd:
                detected_loader = "forge"
            elif "fabricmc" in low_cmd or "knotclient" in low_cmd:
                detected_loader = "fabric"
            elif "quilt" in low_cmd:
                detected_loader = "quilt"

        is_valinor = bool(VALINOR_DIR_NAME) and ((VALINOR_DIR_NAME in cmdline_str) or (detected_instance_dir == VALINOR_DIR_NAME))
        is_valior_old = bool(VALINOR_OLD_DIR_NAME) and ((VALINOR_OLD_DIR_NAME in cmdline_str) or (detected_instance_dir == VALINOR_OLD_DIR_NAME))

        if is_valinor:
            classification = "Valinor"
            detected_instance_dir = VALINOR_DIR_NAME
        elif is_valior_old:
            classification = "Valior Old (FORBIDDEN)"
            detected_instance_dir = VALINOR_OLD_DIR_NAME
        elif cfg_name:
            classification = cfg_name
        elif detected_instance_dir != "UNKNOWN":
            classification = detected_instance_dir
        elif mc_version:
            classification = f"Minecraft {mc_version}"
        else:
            classification = "Minecraft Client"

        launch_res = f"{width}x{height}" if (width and height and str(width).isdigit() and str(height).isdigit()) else None

        return {
            'minecraft_dir': game_dir if (game_dir and os.path.isdir(game_dir)) else None,
            'instance_dir': detected_instance_dir,
            'classification': classification,
            'minecraft_version': mc_version,
            'loader': detected_loader,
            'launch_resolution': launch_res,
            'is_valinor': is_valinor,
            'is_valior_old': is_valior_old,
            'can_attach': not is_valior_old,
        }

    @classmethod
    def get_process_instance_info(cls, pid: Optional[int]) -> Dict[str, Any]:
        """Inspects a running PID read-only to discover its Minecraft instance directory and metadata."""
        if not pid:
            return {}
        try:
            proc = psutil.Process(int(pid))
            cmdline = proc.cmdline() or []
            try:
                cwd = proc.cwd()
            except Exception:
                cwd = None
            return cls.extract_instance_metadata_from_proc(cmdline, proc_cwd=cwd)
        except Exception:
            return {}

    @classmethod
    def get_minecraft_dir_for_pid(cls, pid: Optional[int]) -> Optional[str]:
        """Returns the verified .minecraft/minecraft directory for the given running PID if discoverable."""
        info = cls.get_process_instance_info(pid)
        mc_dir = info.get('minecraft_dir')
        if mc_dir and os.path.isdir(mc_dir):
            return mc_dir
        return None

    @classmethod
    def get_minecraft_processes(cls) -> List[Dict[str, Any]]:
        results = []
        for proc in psutil.process_iter(['pid', 'name', 'exe', 'cmdline', 'create_time', 'memory_info']):
            try:
                name = (proc.info['name'] or '').lower()
                if 'java' not in name:
                    continue

                cmdline_list = proc.info.get('cmdline') or []
                cmdline_str = " ".join(cmdline_list)

                is_mc = any(
                    k in cmdline_str
                    for k in ['minecraft', 'fabricloader', 'net.minecraft', 'neoforge', 'forge', 'quilt', 'cpw.mods', '--gameDir', 'PrismLauncher', 'Modrinth']
                )
                if not is_mc and not ('java' in name and len(cmdline_list) > 3):
                    continue

                try:
                    proc_cwd = proc.cwd()
                except Exception:
                    proc_cwd = None
                inst_info = cls.extract_instance_metadata_from_proc(cmdline_list, proc_cwd=proc_cwd)

                mem_mb = 0.0
                if proc.info.get('memory_info'):
                    mem_mb = proc.info['memory_info'].rss / (1024 * 1024)

                start_time_str = ""
                if proc.info.get('create_time'):
                    start_time_str = datetime.datetime.fromtimestamp(proc.info['create_time']).strftime('%H:%M:%S')

                results.append({
                    'pid': proc.info['pid'],
                    'name': proc.info['name'],
                    'exe': proc.info.get('exe') or '',
                    'classification': inst_info['classification'],
                    'instance_dir': inst_info['instance_dir'],
                    'minecraft_dir': inst_info.get('minecraft_dir'),
                    'minecraft_version': inst_info.get('minecraft_version'),
                    'launch_resolution': inst_info.get('launch_resolution'),
                    'is_valinor': inst_info['is_valinor'],
                    'is_valior_old': inst_info['is_valior_old'],
                    'can_attach': inst_info['can_attach'],
                    'mem_mb': round(mem_mb, 1),
                    'start_time': start_time_str,
                    'cmdline': cmdline_str
                })
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return results

    @classmethod
    def get_valinor_minecraft_dir(cls) -> Optional[str]:
        """
        Locates the read-only .minecraft/minecraft directory of the Valinor instance
        across env override, portable PrismLauncher siblings, and standard launcher paths.
        """
        env_dir = os.environ.get("VALINOR_MINECRAFT_DIR")
        if env_dir and os.path.isdir(env_dir):
            return env_dir

        if not VALINOR_DIR_NAME:
            return None
        for root in cls._discover_prism_instances_roots():
            valinor_inst = os.path.join(root, VALINOR_DIR_NAME)
            if os.path.isdir(valinor_inst):
                for sub in [".minecraft", "minecraft"]:
                    mc_dir = os.path.join(valinor_inst, sub)
                    if os.path.isdir(mc_dir):
                        return mc_dir
        return None



_LOW_IMPACT_SAVED = {}


def enter_low_impact_mode(topology=None):
    """
    Observer-effect reduction: run the profiler (and every child it spawns - PowerShell, jcmd, PresentMon)
    at BELOW_NORMAL priority pinned to the E-cores on hybrid CPUs, so profiling work never competes with
    Minecraft's render thread for P-core time. No-op (priority only) on non-hybrid CPUs. Reversible.
    """
    try:
        me = psutil.Process()
        if 'nice' not in _LOW_IMPACT_SAVED:
            _LOW_IMPACT_SAVED['nice'] = me.nice()
            try:
                _LOW_IMPACT_SAVED['affinity'] = me.cpu_affinity()
            except Exception:
                _LOW_IMPACT_SAVED['affinity'] = None
        me.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
        topo = topology or CpuTopology.get_topology()
        e_cpus = topo.get('e_logical_cpus') or []
        p_cpus = topo.get('p_logical_cpus') or []
        if topo.get('is_hybrid') and len(e_cpus) >= 2 and p_cpus:
            me.cpu_affinity(list(e_cpus))
    except Exception:
        pass


def exit_low_impact_mode():
    try:
        me = psutil.Process()
        if 'affinity' in _LOW_IMPACT_SAVED and _LOW_IMPACT_SAVED['affinity']:
            me.cpu_affinity(_LOW_IMPACT_SAVED['affinity'])
        if 'nice' in _LOW_IMPACT_SAVED:
            me.nice(_LOW_IMPACT_SAVED['nice'])
    except Exception:
        pass
    _LOW_IMPACT_SAVED.clear()



def _pin_pid_low_impact(pid: Optional[int], topology=None):
    """Best-effort pin an external helper PID (e.g. PresentMon) to E-cores at BELOW_NORMAL priority."""
    if not pid:
        return
    try:
        p = psutil.Process(int(pid))
        p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
        topo = topology or CpuTopology.get_topology()
        e_cpus = topo.get('e_logical_cpus') or []
        p_cpus = topo.get('p_logical_cpus') or []
        if topo.get('is_hybrid') and len(e_cpus) >= 2 and p_cpus:
            p.cpu_affinity(list(e_cpus))
    except Exception:
        pass


class GpuSampler:
    """
    Decoupled GPU Sampler Worker for Windows (Intel Iris Xe / Generic D3D12/Vulkan).
    Runs entirely on an independent thread, polling PDH GPU Engine and GPU Process Memory counters.
    Maintains atomic snapshot with explicit freshness/quality states:
    - VALID: Fresh query succeeded within last 5.0 seconds.
    - VALID_ZERO: Counter sampled successfully and measured exactly 0.0% load.
    - STALE: Measurement is between 5.0s and 15.0s old (e.g. slow PDH query).
    - FAILED: PowerShell/PDH query failed or threw error.
    - UNAVAILABLE: Hardware or OS counters not present, or process died.
    - UNKNOWN: Initial state before first counter sampling completes.
    Never blocks the Fast CPU Sampler or JVM Diagnostic worker.
    """
    def __init__(self, target_pid: Optional[int] = None):
        self.target_pid = target_pid
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._low_impact_capture: bool = False

        self._latest_snapshot: Dict[str, Any] = {
            'gpu_3d_raw_pct': None,
            'gpu_compute_raw_pct': None,
            'gpu_copy_raw_pct': None,
            'gpu_engine_activity_sum_pct': None,
            'shared_mem_mb': None,
            'dedicated_mem_mb': None,
            'status': 'UNKNOWN',
            't_mono': 0.0,
            'age_s': 0.0,
            'duration_ms': 0.0
        }

    def set_capturing(self, capturing: bool):
        """Throttle PDH GPU counter polling during active capture to avoid stealing CPU from Minecraft."""
        self._low_impact_capture = bool(capturing)

    def start(self, pid: int):
        self.target_pid = pid
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._sample_loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._shutdown_ps_worker()

    # Persistent PowerShell worker: replaces spawning a fresh powershell.exe every poll
    # (~0.3-1 s of multi-core CPU per spawn, stealing P-core time from the render thread).
    _PS_WORKER_SCRIPT = (
        "$ErrorActionPreference='SilentlyContinue'; "
        "while (($ln = [Console]::In.ReadLine()) -ne $null) { "
        "  try { $r = Invoke-Expression $ln } catch { $r = 'ERR' }; "
        "  [Console]::Out.WriteLine((($r | Out-String).Trim())); [Console]::Out.Flush() "
        "}"
    )

    def _shutdown_ps_worker(self):
        proc = getattr(self, '_ps_proc', None)
        self._ps_proc = None
        if proc is not None:
            for stream in (getattr(proc, 'stdin', None), getattr(proc, 'stdout', None)):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=0.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=0.5)
                except Exception:
                    pass

    def __del__(self):
        try:
            self._shutdown_ps_worker()
        except Exception:
            pass

    def _ensure_ps_worker(self) -> bool:
        proc = getattr(self, '_ps_proc', None)
        if proc is not None and proc.poll() is None:
            return True
        import queue
        try:
            # BELOW_NORMAL_PRIORITY_CLASS (0x4000) | CREATE_NO_WINDOW
            self._ps_proc = subprocess.Popen(
                ['powershell', '-NoProfile', '-NoLogo', '-NonInteractive', '-Command', self._PS_WORKER_SCRIPT],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, bufsize=1, creationflags=_CREATE_NO_WINDOW | 0x00004000)
        except Exception:
            self._ps_proc = None
            return False
        self._ps_queue = queue.Queue()
        q = self._ps_queue
        out = self._ps_proc.stdout

        def _reader():
            try:
                for line in out:
                    q.put(line)
            except Exception:
                pass
            q.put(None)

        threading.Thread(target=_reader, daemon=True).start()
        return True

    def _ps_roundtrip(self, command_line):
        import queue
        if not self._ensure_ps_worker():
            return None
        q = self._ps_queue
        try:
            while True:
                q.get_nowait()
        except queue.Empty:
            pass
        try:
            self._ps_proc.stdin.write(command_line.replace('\n', ' ') + '\n')
            self._ps_proc.stdin.flush()
            line = q.get(timeout=GPU_QUERY_TIMEOUT_S)
        except Exception:
            self._shutdown_ps_worker()
            return None
        if line is None:
            self._shutdown_ps_worker()
            return None
        return line.strip()

    def _sample_loop(self):
        """
        Background polling loop for GPU Engine and Process Memory counters.
        Polls every GPU_POLL_INTERVAL_S seconds. Decoupled from the 1.0 Hz Fast CPU Sampler.
        """
        while not self._stop_event.is_set() and self.target_pid:
            # Check target process existence
            try:
                if not psutil.pid_exists(self.target_pid):
                    with self._lock:
                        self._latest_snapshot['status'] = 'UNAVAILABLE'
                    break
            except Exception:
                pass

            t_start = time.monotonic()
            snap = self._query_gpu_counters(self.target_pid)
            dur_ms = round((time.monotonic() - t_start) * 1000, 1)
            snap['duration_ms'] = dur_ms

            with self._lock:
                if snap.get('status') in ('VALID', 'VALID_ZERO'):
                    snap['t_mono'] = time.monotonic()
                    self._latest_snapshot = snap
                elif snap.get('status') == 'UNAVAILABLE':
                    # If target has no GPU engine instances currently assigned
                    if self._latest_snapshot.get('t_mono', 0.0) == 0.0:
                        snap['t_mono'] = time.monotonic()
                        self._latest_snapshot = snap
                    else:
                        # Process was previously known; preserve last good t_mono so age_s can transition to STALE/UNAVAILABLE
                        pass
                else:
                    # Query FAILED: preserve previous valid snapshot timestamp to allow normal
                    # transition to STALE/UNAVAILABLE via get_metrics, but record FAILED on latest snapshot
                    # if no valid data was ever received.
                    if self._latest_snapshot.get('t_mono', 0.0) == 0.0:
                        self._latest_snapshot['status'] = 'FAILED'
                        self._latest_snapshot['duration_ms'] = dur_ms

            # Sleep between polls, responsive to stop_event (throttled during active capture)
            poll_interval = GPU_POLL_INTERVAL_CAPTURING_S if self._low_impact_capture else GPU_POLL_INTERVAL_S
            self._stop_event.wait(timeout=poll_interval)

    def _query_gpu_counters(self, pid: int) -> Dict[str, Any]:
        """
        Queries Windows PDH Performance Counters via PowerShell in a single combined pass.
        Schema:
        - gpu_3d_raw_pct: Sum of all 3D engine instances for target PID.
        - gpu_compute_raw_pct: Sum of all Compute engine instances for target PID.
        - gpu_copy_raw_pct: Sum of all Copy engine instances for target PID.
        - gpu_engine_activity_sum_pct: Explicit unclamped aggregate sum of all active GPU engine instances (3D + Compute + Copy).
          Can exceed 100% if multiple hardware engines/queues operate concurrently. NOT clamped to 100%.
        - shared_mem_mb: Shared GPU memory usage in MB for target PID (None if counter unavailable).
        - dedicated_mem_mb: Dedicated GPU memory usage in MB for target PID (None if counter unavailable).
        """
        result = {
            'gpu_3d_raw_pct': None,
            'gpu_compute_raw_pct': None,
            'gpu_copy_raw_pct': None,
            'gpu_engine_activity_sum_pct': None,
            'shared_mem_mb': None,
            'dedicated_mem_mb': None,
            'status': 'UNKNOWN'
        }

        try:
            # Single-pass counter query combining both \GPU Engine and \GPU Process Memory
            ps_cmd = (
                f"$all = (Get-Counter @('\\GPU Engine(pid_{pid}*)\\Utilization Percentage', '\\GPU Process Memory(pid_{pid}*)\\*') -ErrorAction SilentlyContinue).CounterSamples; "
                "$d3d = 'NA'; $comp = 'NA'; $copy = 'NA'; $tot = 'NA'; $smem = 'NA'; $dmem = 'NA'; $has_eng = 0; $has_mem = 0; "
                "if ($all) { "
                "  $d3d_sum = 0.0; $comp_sum = 0.0; $copy_sum = 0.0; $tot_sum = 0.0; "
                "  $smem_sum = $null; $dmem_sum = $null; "
                "  foreach ($s in $all) { "
                "    $p = $s.Path; $v = $s.CookedValue; "
                "    if ($p -like '*\\GPU Engine(*') { "
                "      $has_eng = 1; $tot_sum += $v; "
                "      if ($p -like '*engtype_3D*') { $d3d_sum += $v } "
                "      elseif ($p -like '*engtype_Compute*') { $comp_sum += $v } "
                "      elseif ($p -like '*engtype_Copy*') { $copy_sum += $v } "
                "    } elseif ($p -like '*\\GPU Process Memory(*') { "
                "      $has_mem = 1; "
                "      if ($p -like '*shared usage*') { if ($smem_sum -eq $null) { $smem_sum = 0.0 }; $smem_sum += $v } "
                "      elseif ($p -like '*dedicated usage*') { if ($dmem_sum -eq $null) { $dmem_sum = 0.0 }; $dmem_sum += $v } "
                "    } "
                "  }; "
                "  if ($has_eng -eq 1) { "
                "    $d3d = [math]::Round($d3d_sum, 1); $comp = [math]::Round($comp_sum, 1); $copy = [math]::Round($copy_sum, 1); $tot = [math]::Round($tot_sum, 1) "
                "  }; "
                "  if ($has_mem -eq 1) { "
                "    if ($smem_sum -ne $null) { $smem = [math]::Round($smem_sum / 1MB, 1) }; "
                "    if ($dmem_sum -ne $null) { $dmem = [math]::Round($dmem_sum / 1MB, 1) } "
                "  } "
                "}; "
                "Write-Output \"$has_eng|$has_mem|$d3d|$comp|$copy|$tot|$smem|$dmem\""
            )
            out = self._ps_roundtrip(ps_cmd.replace('\\"', '"'))
            if out is None:
                # Persistent worker unavailable: fall back to a one-shot PowerShell process.
                cmd = ['powershell', '-NoProfile', '-Command', ps_cmd]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=GPU_QUERY_TIMEOUT_S,
                                     creationflags=_CREATE_NO_WINDOW | 0x00004000)
                out = res.stdout.strip()
            if out and '|' in out:
                parts = out.split('|')
                has_eng = int(parts[0]) if parts[0] else 0
                has_mem = int(parts[1]) if parts[1] else 0

                if has_eng:
                    d3d_val = float(parts[2]) if parts[2] != 'NA' else 0.0
                    comp_val = float(parts[3]) if parts[3] != 'NA' else 0.0
                    copy_val = float(parts[4]) if parts[4] != 'NA' else 0.0
                    tot_val = float(parts[5]) if parts[5] != 'NA' else (d3d_val + comp_val + copy_val)

                    result['gpu_3d_raw_pct'] = d3d_val
                    result['gpu_compute_raw_pct'] = comp_val
                    result['gpu_copy_raw_pct'] = copy_val
                    # Explicit UNCLAMPED sum across all engines
                    result['gpu_engine_activity_sum_pct'] = tot_val

                    if tot_val == 0.0:
                        result['status'] = 'VALID_ZERO'
                    else:
                        result['status'] = 'VALID'
                else:
                    result['status'] = 'UNAVAILABLE'

                if has_mem:
                    result['shared_mem_mb'] = float(parts[6]) if parts[6] != 'NA' else None
                    result['dedicated_mem_mb'] = float(parts[7]) if parts[7] != 'NA' else None
                else:
                    result['shared_mem_mb'] = None
                    result['dedicated_mem_mb'] = None
            else:
                result['status'] = 'FAILED'
        except subprocess.TimeoutExpired:
            result['status'] = 'FAILED'
        except Exception:
            result['status'] = 'FAILED'

        return result

    def get_metrics(self) -> Dict[str, Any]:
        """
        Non-blocking snapshot acquisition with explicit freshness states:
        - Fresh (age <= GPU_FRESH_MAX_AGE_S): returns VALID or VALID_ZERO.
        - Stale (GPU_FRESH_MAX_AGE_S < age <= GPU_STALE_MAX_AGE_S): returns STALE with last known metrics preserved.
        - Unavailable (age > GPU_STALE_MAX_AGE_S or never succeeded): returns UNAVAILABLE or UNKNOWN with None metrics.
        """
        now_mono = time.monotonic()
        with self._lock:
            snap = dict(self._latest_snapshot)

        t_snap = snap.get('t_mono', 0.0)
        age = round(now_mono - t_snap, 2) if t_snap > 0 else 0.0
        snap['age_s'] = age

        fresh_max = max(GPU_FRESH_MAX_AGE_S, GPU_POLL_INTERVAL_CAPTURING_S + 2.5) if self._low_impact_capture else GPU_FRESH_MAX_AGE_S
        stale_max = max(GPU_STALE_MAX_AGE_S, GPU_POLL_INTERVAL_CAPTURING_S * 2.5) if self._low_impact_capture else GPU_STALE_MAX_AGE_S
        if t_snap == 0.0:
            # No successful query yet
            if snap.get('status') != 'FAILED':
                snap['status'] = 'UNKNOWN'
            snap['gpu_3d_raw_pct'] = None
            snap['gpu_compute_raw_pct'] = None
            snap['gpu_copy_raw_pct'] = None
            snap['gpu_engine_activity_sum_pct'] = None
            snap['shared_mem_mb'] = None
            snap['dedicated_mem_mb'] = None
        elif age > stale_max:
            snap['status'] = 'UNAVAILABLE'
            snap['gpu_3d_raw_pct'] = None
            snap['gpu_compute_raw_pct'] = None
            snap['gpu_copy_raw_pct'] = None
            snap['gpu_engine_activity_sum_pct'] = None
            snap['shared_mem_mb'] = None
            snap['dedicated_mem_mb'] = None
        elif age > fresh_max:
            if snap.get('status') in ('VALID', 'VALID_ZERO'):
                snap['status'] = 'STALE'
            elif snap.get('status') == 'UNAVAILABLE':
                snap['status'] = 'STALE'

        return snap



class JvmMemoryParser:
    """
    Parses jcmd GC.heap_info and VM.flags with anchored regexes.
    Strictly distinguishes Java heap from Compressed Class Space and Metaspace.
    Supports G1GC, ZGC / Generational ZGC, Shenandoah, ParallelGC, and SerialGC.
    """
    @staticmethod
    def _unit_to_mb(value: Any, unit: str) -> float:
        num = float(value)
        u = (unit or "K").upper()
        if u == "B":
            return num / (1024.0 * 1024.0)
        if u == "K":
            return num / 1024.0
        if u == "M":
            return num
        if u == "G":
            return num * 1024.0
        return num / 1024.0

    @staticmethod
    def parse_max_heap(pid: int, jcmd_path: str = ADOPTIUM_JCMD) -> Optional[float]:
        """Queries jcmd <pid> VM.flags to extract -XX:MaxHeapSize without guessing."""
        resolved = find_jdk_tool("jcmd.exe", target_pid=pid, preferred_path=jcmd_path) if find_jdk_tool else jcmd_path
        if not os.path.exists(resolved):
            return None
        try:
            res = subprocess.run([resolved, str(pid), "VM.flags"], capture_output=True, text=True, timeout=2.0,
                                 creationflags=_CREATE_NO_WINDOW)
            if res.returncode == 0:
                m = re.search(r'-XX:MaxHeapSize=(\d+)', res.stdout)
                if m:
                    return round(int(m.group(1)) / (1024 * 1024), 1)
        except Exception:
            pass
        return None

    @staticmethod
    def _parse_jvm_mem_token(token: str) -> Optional[float]:
        m = re.match(r'^-Xm[sx](\d+(?:\.\d+)?)([kKmMgG]?)$', token.strip())
        if not m:
            return None
        val = float(m.group(1))
        unit = (m.group(2) or '').upper()
        if unit == 'G':
            return round(val * 1024.0, 1)
        if unit == 'M' or unit == '':
            return round(val, 1) if unit == 'M' else round(val / (1024.0 * 1024.0), 1)
        if unit == 'K':
            return round(val / 1024.0, 1)
        return None

    @classmethod
    def inspect_jvm_runtime(cls, pid: Optional[int], jcmd_path: str = ADOPTIUM_JCMD) -> Dict[str, Any]:
        """
        Read-only inspection of JVM command-line arguments, heap sizing (-Xms/-Xmx), and GC type
        via psutil (with optional jcmd VM.flags fallback only when target is a java process).
        """
        out: Dict[str, Any] = {}
        if not pid:
            return out
        proc_name = ""
        cmdline: List[str] = []
        try:
            proc = psutil.Process(int(pid))
            proc_name = (proc.name() or "").lower()
            cmdline = proc.cmdline() or []
        except Exception:
            return out

        jvm_args: List[str] = []
        xmx_mb: Optional[float] = None
        xms_mb: Optional[float] = None
        for tok in cmdline[1:]:
            if not isinstance(tok, str):
                continue
            if tok.startswith(('-X', '-XX:', '--add-', '--enable-')):
                jvm_args.append(tok)
                if tok.startswith('-Xmx'):
                    v = cls._parse_jvm_mem_token(tok)
                    if v is not None:
                        xmx_mb = v
                elif tok.startswith('-Xms'):
                    v = cls._parse_jvm_mem_token(tok)
                    if v is not None:
                        xms_mb = v
            elif tok.startswith('-D') and len(tok) <= 140 and 'token' not in tok.lower() and 'password' not in tok.lower():
                jvm_args.append(tok)

        gc_type: Optional[str] = None
        flags_joined = " ".join(jvm_args)
        if '-XX:+UseZGC' in flags_joined:
            gc_type = 'Generational ZGC' if '-XX:+ZGenerational' in flags_joined else 'ZGC'
        elif '-XX:+UseG1GC' in flags_joined:
            gc_type = 'G1GC'
        elif '-XX:+UseShenandoahGC' in flags_joined:
            gc_type = 'ShenandoahGC'
        elif '-XX:+UseParallelGC' in flags_joined:
            gc_type = 'ParallelGC'
        elif '-XX:+UseSerialGC' in flags_joined:
            gc_type = 'SerialGC'

        if 'java' in proc_name and (gc_type is None or xmx_mb is None):
            resolved = find_jdk_tool("jcmd.exe", target_pid=int(pid), preferred_path=jcmd_path) if find_jdk_tool else jcmd_path
            if resolved and os.path.exists(resolved):
                try:
                    res = subprocess.run(
                        [resolved, str(pid), "VM.flags"],
                        capture_output=True,
                        text=True,
                        timeout=2.0,
                        creationflags=_CREATE_NO_WINDOW
                    )
                    if res.returncode == 0 and res.stdout:
                        vm_flags = res.stdout
                        if gc_type is None:
                            if '+UseZGC' in vm_flags:
                                gc_type = 'Generational ZGC' if '+ZGenerational' in vm_flags else 'ZGC'
                            elif '+UseG1GC' in vm_flags:
                                gc_type = 'G1GC'
                            elif '+UseShenandoahGC' in vm_flags:
                                gc_type = 'ShenandoahGC'
                            elif '+UseParallelGC' in vm_flags:
                                gc_type = 'ParallelGC'
                            elif '+UseSerialGC' in vm_flags:
                                gc_type = 'SerialGC'
                        if xmx_mb is None:
                            m_max = re.search(r'-XX:MaxHeapSize=(\d+)', vm_flags)
                            if m_max:
                                xmx_mb = round(int(m_max.group(1)) / (1024 * 1024), 1)
                        if xms_mb is None:
                            m_init = re.search(r'-XX:InitialHeapSize=(\d+)', vm_flags)
                            if m_init:
                                xms_mb = round(int(m_init.group(1)) / (1024 * 1024), 1)
                except Exception:
                    pass

        if jvm_args:
            out['jvm_args'] = jvm_args[:80]
        if gc_type:
            out['gc_type'] = gc_type
        if xmx_mb is not None:
            out['xmx_mb'] = xmx_mb
        if xms_mb is not None:
            out['xms_mb'] = xms_mb
        return out

    @classmethod
    def parse_heap_info(cls, stdout_text: str, max_heap_mb: Optional[float] = None) -> Dict[str, Any]:
        """
        Anchored line parser for GC.heap_info across HotSpot G1, ZGC, Shenandoah, Parallel, and Serial collectors.
        Guarantees that Metaspace and Compressed Class Space lines NEVER overwrite Java heap.
        """
        result = {
            'heap_used_mb': None,
            'heap_committed_mb': None,
            'heap_max_mb': max_heap_mb,
            'metaspace_used_mb': None,
            'metaspace_committed_mb': None,
            'class_space_used_mb': None,
            'class_space_committed_mb': None,
            'status': 'UNAVAILABLE'
        }

        if not stdout_text:
            return result

        lines = stdout_text.splitlines()
        found_heap = False
        in_shenandoah = False
        gen_committed_mb = 0.0
        gen_used_mb = 0.0
        gen_count = 0

        for line in lines:
            line_str = line.strip()

            if not found_heap:
                # 1a. G1 / generic "heap total X, used Y"
                m_g1 = re.search(
                    r'(?:garbage-first heap|heap)\s+total\s+(\d+(?:\.\d+)?)([BKMG]),\s+used\s+(\d+(?:\.\d+)?)([BKMG])',
                    line_str, re.IGNORECASE,
                )
                if m_g1:
                    result['heap_committed_mb'] = round(cls._unit_to_mb(m_g1.group(1), m_g1.group(2)), 1)
                    result['heap_used_mb'] = round(cls._unit_to_mb(m_g1.group(3), m_g1.group(4)), 1)
                    found_heap = True
                    result['status'] = 'VALID'
                    continue

                # 1b. ZGC / Generational ZGC: "ZHeap           used 10M, capacity 1020M, max capacity 16296M"
                m_zgc = re.match(
                    r'^ZHeap\s+used\s+(\d+(?:\.\d+)?)([BKMG]),\s+capacity\s+(\d+(?:\.\d+)?)([BKMG])'
                    r'(?:,\s+max capacity\s+(\d+(?:\.\d+)?)([BKMG]))?',
                    line_str, re.IGNORECASE,
                )
                if m_zgc:
                    result['heap_used_mb'] = round(cls._unit_to_mb(m_zgc.group(1), m_zgc.group(2)), 1)
                    result['heap_committed_mb'] = round(cls._unit_to_mb(m_zgc.group(3), m_zgc.group(4)), 1)
                    if result['heap_max_mb'] is None and m_zgc.group(5):
                        result['heap_max_mb'] = round(cls._unit_to_mb(m_zgc.group(5), m_zgc.group(6)), 1)
                    found_heap = True
                    result['status'] = 'VALID'
                    continue

                # 1c. Shenandoah: "Shenandoah Heap" header followed by "<max> max, ..., <comm> committed, <used> used"
                if re.match(r'^Shenandoah Heap$', line_str, re.IGNORECASE):
                    in_shenandoah = True
                    continue
                if in_shenandoah:
                    m_shen = re.search(
                        r'(\d+(?:\.\d+)?)([BKMG])\s+max,\s+.*?(\d+(?:\.\d+)?)([BKMG])\s+committed,\s+(\d+(?:\.\d+)?)([BKMG])\s+used',
                        line_str, re.IGNORECASE,
                    )
                    if m_shen:
                        if result['heap_max_mb'] is None:
                            result['heap_max_mb'] = round(cls._unit_to_mb(m_shen.group(1), m_shen.group(2)), 1)
                        result['heap_committed_mb'] = round(cls._unit_to_mb(m_shen.group(3), m_shen.group(4)), 1)
                        result['heap_used_mb'] = round(cls._unit_to_mb(m_shen.group(5), m_shen.group(6)), 1)
                        found_heap = True
                        in_shenandoah = False
                        result['status'] = 'VALID'
                        continue

                # 1d. Parallel / Serial top-level generation lines (summed across young + old generations)
                m_gen = re.match(
                    r'^(?:PSYoungGen|ParOldGen|ParNew|CMS|def new generation|tenured generation)\s+total\s+(\d+(?:\.\d+)?)([BKMG]),\s+used\s+(\d+(?:\.\d+)?)([BKMG])',
                    line_str, re.IGNORECASE,
                )
                if m_gen:
                    gen_committed_mb += cls._unit_to_mb(m_gen.group(1), m_gen.group(2))
                    gen_used_mb += cls._unit_to_mb(m_gen.group(3), m_gen.group(4))
                    gen_count += 1
                    continue

            # 2. Metaspace line
            m_meta = re.match(r'^Metaspace\s+used\s+(\d+(?:\.\d+)?)([BKMG]),\s+committed\s+(\d+(?:\.\d+)?)([BKMG])', line_str, re.IGNORECASE)
            if m_meta:
                result['metaspace_used_mb'] = round(cls._unit_to_mb(m_meta.group(1), m_meta.group(2)), 1)
                result['metaspace_committed_mb'] = round(cls._unit_to_mb(m_meta.group(3), m_meta.group(4)), 1)
                continue

            # 3. Compressed Class Space line (Explicitly isolated; NEVER stored into heap_used_mb)
            m_class = re.match(r'^class space\s+used\s+(\d+(?:\.\d+)?)([BKMG]),\s+committed\s+(\d+(?:\.\d+)?)([BKMG])', line_str, re.IGNORECASE)
            if m_class:
                result['class_space_used_mb'] = round(cls._unit_to_mb(m_class.group(1), m_class.group(2)), 1)
                result['class_space_committed_mb'] = round(cls._unit_to_mb(m_class.group(3), m_class.group(4)), 1)
                continue

        if not found_heap and gen_count > 0:
            result['heap_committed_mb'] = round(gen_committed_mb, 1)
            result['heap_used_mb'] = round(gen_used_mb, 1)
            result['status'] = 'VALID'

        return result


class DistantHorizonsClassifier:
    """
    Robust classification and CPU rollup for client-side Distant Horizons JVM threads.
    Strictly measures client-side JVM thread CPU activity only; does NOT represent total DH
    performance cost (excludes unisolated OpenGL draw call dispatch on Render thread and GPU execution).
    """
    CATEGORY_PATTERNS = {
        'render_loader': re.compile(r'^(?:DH-)?Render Loader Thread(?:\[\d+\])?', re.IGNORECASE),
        'lod_builder': re.compile(r'^(?:DH-)?LOD Builder Thread(?:\[\d+\])?', re.IGNORECASE),
        'chunk_update': re.compile(
            r'^(?:DH-)?(?:Chunk Update Queue|Update Propagate Queue|Regen Queue|Update Propagator Thread)(?:\[\d+\])?',
            re.IGNORECASE
        ),
        'network': re.compile(r'^(?:DH-)?Network (?:Client Handler|Compression) Thread(?:\[\d+\])?', re.IGNORECASE),
        'maintenance': re.compile(
            r'^(?:DH-)?(?:ClientTickTimer|ClientLevelTickCleanup|IO Thread|Log Ticker|delayed save cache cleaner|'
            r'GLBuffer Cleanup|Beacon Culling|Full Data Migration|Phantom Array Recycler)(?:\[\d+\])?',
            re.IGNORECASE
        ),
        'legacy_worker': re.compile(r'^DistantHorizons-Worker', re.IGNORECASE),
    }

    @classmethod
    def classify_thread(cls, thread_name: str) -> Optional[str]:
        """
        Returns category ('render_loader', 'lod_builder', 'chunk_update', 'network',
        'maintenance', 'legacy_worker', or 'unrecognized_dh') if thread is a DH thread, else None.
        """
        for cat, pattern in cls.CATEGORY_PATTERNS.items():
            if pattern.search(thread_name):
                return cat
        if thread_name.startswith("DH-") or "DistantHorizons" in thread_name:
            return 'unrecognized_dh'
        return None

    @classmethod
    def is_dh_thread(cls, thread_name: str) -> bool:
        return cls.classify_thread(thread_name) is not None


class ThreadIdentifier:
    """
    Safely inspects JVM thread table via jcmd Thread.print without injecting code.
    Correctly parses decimal nid on modern HotSpot JDKs (Adoptium JDK 21+).
    Supports disaggregated critical thread verification and robust DH thread classification.
    """
    THREAD_LINE_REGEX = re.compile(
        r'^"(?P<name>.*)"\s+(?:#(?P<jid>\d+)\s+)?(?:\[(?P<tid>\d+)\]\s+)?.*?\bnid=(?P<nid>0x[0-9a-fA-F]+|\d+)\b'
    )

    @staticmethod
    def parse_thread_dump(dump_text: str) -> Dict[str, Any]:
        """
        Parses Thread.print output.
        Correctly detects decimal vs hex nid (JDK 21 prints decimal).
        Cross-checks against bracketed [tid] if present.
        """
        jvm_threads: Dict[int, str] = {}
        total_parsed = 0
        parse_errors = 0

        if not dump_text:
            return {
                'jvm_threads': {},
                'total_parsed': 0,
                'parse_errors': 0
            }

        for line in dump_text.splitlines():
            line_str = line.strip()
            if not line_str.startswith('"') or 'nid=' not in line_str:
                continue

            m = ThreadIdentifier.THREAD_LINE_REGEX.search(line_str)
            if m:
                t_name = m.group('name')
                nid_raw = m.group('nid')
                bracket_tid = m.group('tid')

                try:
                    if nid_raw.startswith('0x') or nid_raw.startswith('0X'):
                        os_tid = int(nid_raw, 16)
                    else:
                        os_tid = int(nid_raw, 10)

                    # Redundant sanity check against bracketed [tid] in JDK 21+
                    if bracket_tid and int(bracket_tid) != os_tid:
                        parse_errors += 1
                        continue

                    jvm_threads[os_tid] = t_name
                    total_parsed += 1
                except Exception:
                    parse_errors += 1
            else:
                # Fallback simple extractor if custom VM flags altered header format
                end_quote = line_str.find('"', 1)
                nid_idx = line_str.find('nid=')
                if end_quote != -1 and nid_idx != -1:
                    t_name = line_str[1:end_quote]
                    nid_part = line_str[nid_idx+4:].split()[0].rstrip(';,')
                    try:
                        if nid_part.startswith('0x') or nid_part.startswith('0X'):
                            os_tid = int(nid_part, 16)
                        else:
                            os_tid = int(nid_part, 10)
                        jvm_threads[os_tid] = t_name
                        total_parsed += 1
                    except Exception:
                        parse_errors += 1

        return {
            'jvm_threads': jvm_threads,
            'total_parsed': total_parsed,
            'parse_errors': parse_errors
        }

    @staticmethod
    def verify_threads_against_os(jvm_threads: Dict[int, str], live_os_tids: List[int]) -> Dict[str, Any]:
        """
        Disaggregated thread mapping verification.
        Joins parsed JVM threads against live OS thread IDs.
        Separately verifies critical diagnostic threads: Render thread, Server thread, Distant Horizons workers.
        """
        live_set = set(live_os_tids)
        mapped_threads: Dict[int, str] = {}
        unmapped_jvm_tids: List[int] = []

        for tid, name in jvm_threads.items():
            if tid in live_set:
                mapped_threads[tid] = name
            else:
                unmapped_jvm_tids.append(tid)

        # Critical diagnostic thread identification (prefer 'Render thread', fall back to legacy 'Client thread')
        has_render_name = any(n == 'Render thread' for n in mapped_threads.values())
        primary_render_name = 'Render thread' if has_render_name else 'Client thread'
        render_tid = None
        server_tid = None
        dh_worker_tids = []
        vanilla_chunk_tids = []

        for tid, name in mapped_threads.items():
            if name == primary_render_name:
                render_tid = tid
            elif name == 'Server thread':
                server_tid = tid
            elif DistantHorizonsClassifier.is_dh_thread(name):
                dh_worker_tids.append((tid, name))
            elif 'Worker-Main-' in name:
                vanilla_chunk_tids.append((tid, name))

        # Overall mapping status evaluation
        if render_tid is not None:
            if dh_worker_tids:
                mapping_status = 'VERIFIED'
            else:
                mapping_status = 'PARTIAL'
        else:
            mapping_status = 'UNKNOWN'

        return {
            'mapping_status': mapping_status,
            'mapped_threads': mapped_threads,
            'unmapped_jvm_tids': unmapped_jvm_tids,
            'stats': {
                'parsed_jvm_threads': len(jvm_threads),
                'live_os_threads': len(live_os_tids),
                'mapped_threads_count': len(mapped_threads),
                'unmapped_threads_count': len(unmapped_jvm_tids),
                'mapping_ratio': round(len(mapped_threads) / max(1, len(jvm_threads)), 3)
            },
            'critical_threads': {
                'render_thread': {'verified': render_tid is not None, 'tid': render_tid},
                'server_thread': {'verified': server_tid is not None, 'tid': server_tid},
                'dh_workers': {'verified_count': len(dh_worker_tids), 'workers': dh_worker_tids},
                'vanilla_chunk_workers': {'verified_count': len(vanilla_chunk_tids), 'workers': vanilla_chunk_tids}
            }
        }


class DiagnosticAnalyzer:
    """
    Conservative, evidence-based Bottleneck Classifier.
    Strictly distinguishes between 'RESOURCE BUSY' and 'RESOURCE LIMITING PERFORMANCE'.
    Requires correlated evidence across multiple subsystems before elevating confidence.
    """
    @staticmethod
    def analyze_bottleneck(sample: Dict[str, Any], history: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        gpu_info = sample.get('gpu') or {}
        gpu_status = gpu_info.get('status', 'UNKNOWN')
        # Use approved Phase 3 raw fields
        gpu_3d = gpu_info.get('gpu_3d_raw_pct') if gpu_info.get('gpu_3d_raw_pct') is not None else 0.0
        gpu_eng_sum = gpu_info.get('gpu_engine_activity_sum_pct') if gpu_info.get('gpu_engine_activity_sum_pct') is not None else 0.0
        gpu_valid = gpu_status in ('VALID', 'VALID_ZERO')

        p_avg_raw = sample.get('p_cores_avg')
        p_avg = p_avg_raw if isinstance(p_avg_raw, (int, float)) else None
        threads = sample.get('threads') or {}
        render_th = threads.get('render_thread_pct')
        server_th = threads.get('server_thread_pct')

        render_th_val = render_th if isinstance(render_th, (int, float)) else None
        server_th_val = server_th if isinstance(server_th, (int, float)) else None

        evidence = []
        busy_indicators = []
        sources = ["External OS Telemetry", "PDH Performance Counters"]
        if threads.get('mapping_status') == 'VERIFIED' or threads.get('verified_threads'):
            sources.append("Adoptium Hotspot JVM Thread Table")

        # 1. Catalog Busy Resources (Utilization != Bottleneck)
        if gpu_valid and gpu_3d >= 85.0:
            busy_indicators.append(f"GPU Direct3D engine is active ({gpu_3d}%)")
        elif gpu_valid and gpu_status == 'VALID_ZERO':
            evidence.append("GPU engines are idle (0.0% load)")
        elif not gpu_valid:
            evidence.append(f"GPU telemetry is {gpu_status}")

        if render_th_val is not None and render_th_val >= 75.0:
            busy_indicators.append(f"Render thread active ({render_th_val}%)")
        if server_th_val is not None and server_th_val >= 70.0:
            busy_indicators.append(f"Server thread active ({server_th_val}%)")
        topo = sample.get('topology') or {}
        if 'is_hybrid' in topo:
            is_hybrid = bool(topo.get('is_hybrid'))
        else:
            is_hybrid = sample.get('e_cores_avg') is not None
        cpu_cores_label = "P-Cores" if is_hybrid else "CPU cores"

        if p_avg is not None and p_avg >= 75.0:
            if is_hybrid:
                busy_indicators.append(f"CPU Performance cores active (P-Cores avg: {p_avg}%)")
            else:
                busy_indicators.append(f"CPU cores active (avg: {p_avg}%)")

        factor = "UNKNOWN / INSUFFICIENT CORRELATION"
        confidence = "UNKNOWN"
        bar_pct = 20

        # Check multi-sample history if provided to establish persistence/correlation
        recent = history[-10:] if history else [sample]
        sustained_gpu = all(
            ((s.get('gpu') or {}).get('status') in ('VALID', 'VALID_ZERO') and ((s.get('gpu') or {}).get('gpu_3d_raw_pct') or 0) >= 88.0)
            for s in recent
        ) if len(recent) >= 5 else False
        sustained_render = all(
            (isinstance((s.get('threads') or {}).get('render_thread_pct'), (int, float)) and (s.get('threads') or {})['render_thread_pct'] >= 75.0)
            for s in recent
        ) if len(recent) >= 5 else False
        sustained_server = all(
            (isinstance((s.get('threads') or {}).get('server_thread_pct'), (int, float)) and (s.get('threads') or {})['server_thread_pct'] >= 70.0)
            for s in recent
        ) if len(recent) >= 5 else False

        # 2. Correlated Evaluation
        if sustained_gpu and (render_th_val is not None and render_th_val < 65.0):
            # GPU saturated while CPU render thread has headroom -> strongly correlated
            factor = "GPU / SHADER PIPELINE LIMITING PERFORMANCE"
            confidence = "HIGH"
            bar_pct = 90
            evidence.append(f"Sustained high GPU 3D load (avg {gpu_3d}%) observed across consecutive samples.")
            evidence.append(f"Render thread has substantial headroom ({render_th_val}%), proving CPU is waiting on GPU completion.")
            evidence.append(f"{cpu_cores_label} are not saturated, ruling out primary CPU starvation.")
        elif gpu_valid and gpu_3d >= 85.0 and render_th_val is not None and render_th_val < 70.0:
            factor = "GPU WORKLOAD SUSPECTED"
            confidence = "MEDIUM"
            bar_pct = 75
            evidence.append(f"GPU 3D utilization is high ({gpu_3d}%) while Render thread shows headroom ({render_th_val}%).")
            evidence.append("Suggestive of GPU limit, but requires multi-sample persistence or A/B shader toggle to verify.")
        elif gpu_valid and (gpu_3d >= 85.0 or gpu_eng_sum >= 90.0):
            # Case A: GPU valid + high activity without clear CPU correlation -> Resource BUSY, not definitive bottleneck
            factor = "RESOURCE BUSY: GPU IS HEAVILY LOADED"
            confidence = "LOW"
            bar_pct = 50
            evidence.append(f"GPU 3D engine is active ({gpu_3d}%, engine sum: {gpu_eng_sum}%).")
            evidence.append("GPU is actively utilized, but evidence does not prove it is limiting overall frame rate.")
        elif sustained_render:
            # Case C: CPU high -> identify CPU pressure; confidence is MEDIUM if GPU is unavailable
            factor = "CPU / RENDER DISPATCH THREAD LIMITING PERFORMANCE"
            confidence = "HIGH" if gpu_valid else "MEDIUM"
            bar_pct = 85
            evidence.append(f"Render thread sustained above 75% ({render_th_val}%) across consecutive samples.")
            if gpu_valid:
                evidence.append(f"GPU 3D utilization remains depressed ({gpu_3d}%), indicating GPU starvation caused by CPU draw/meshing bottleneck.")
            else:
                evidence.append(f"GPU telemetry is {gpu_status}. Primary CPU render thread saturation observed, but confidence is bounded due to missing GPU context.")
        elif render_th_val is not None and render_th_val >= 80.0:
            factor = "CPU / RENDER THREAD SUSPECTED"
            confidence = "MEDIUM" if gpu_valid else "LOW"
            bar_pct = 70
            evidence.append(f"Render thread load is high ({render_th_val}%).")
            if not gpu_valid:
                evidence.append(f"GPU telemetry is {gpu_status}; cannot cross-verify against GPU idle states.")
        elif sustained_server:
            factor = "CPU / SERVER TICK THREAD LIMITING PERFORMANCE"
            confidence = "HIGH"
            bar_pct = 80
            evidence.append(f"Server tick thread sustained above 70% ({server_th_val}%).")
            evidence.append("Game logic/entity ticks are holding back internal tick pacing.")
        elif server_th_val is not None and server_th_val >= 75.0:
            factor = "CPU / SERVER TICK SUSPECTED"
            confidence = "MEDIUM"
            bar_pct = 65
            evidence.append(f"Server thread shows high activity ({server_th_val}%).")
        elif not gpu_valid:
            # Case B: GPU failed/unavailable/unknown + otherwise insufficient evidence
            factor = "UNKNOWN / INSUFFICIENT EVIDENCE"
            confidence = "UNKNOWN"
            bar_pct = 15
            evidence.append(f"GPU telemetry is {gpu_status}.")
            evidence.append("Insufficient cross-metric correlation to confirm workload state.")
        elif busy_indicators:
            factor = "RESOURCE BUSY: NO SINGLE BOTTLENECK ESTABLISHED"
            confidence = "LOW"
            bar_pct = 35
            for b in busy_indicators:
                evidence.append(f"Observed: {b} (busy state, but does not prove limitation).")
            evidence.append("Hardware resources are actively utilized without clear single-subsystem starvation.")
        else:
            # Case E: genuine valid zero or balanced idle with VALID GPU
            factor = "SYSTEM WORKLOAD BALANCED / IDLE"
            confidence = "MEDIUM"
            bar_pct = 20
            evidence.append("All measured subsystems are operating well within capacity thresholds.")

        return {
            'factor': factor,
            'confidence': confidence,
            'bar_pct': bar_pct,
            'evidence': evidence,
            'sources': ", ".join(sources),
            'busy_summary': "; ".join(busy_indicators) if busy_indicators else "None"
        }



class TelemetryCollector:
    """
    Phase 1 Fast CPU Telemetry Collector with Atomic Snapshot Exchange.
    Runs a dedicated 1.0 Hz Fast CPU Sampler worker thread.
    Collector owns all CPU counter baselines and calculates explicit deltas.
    Uses strict VALID / VALID_ZERO quality semantics and non-blocking disk queue.
    """
    def __init__(self, pid: int, output_base_dir: str):
        self.pid = pid
        self.output_base_dir = output_base_dir
        self.proc = psutil.Process(pid)
        self.is_running = True
        self.is_capturing = False
        self.session_dir = None
        self.session_meta = {}
        self.sample_count = 0
        self.start_capture_time = None

        self.topology = CpuTopology.get_topology()
        self.gpu_sampler = GpuSampler()
        self.gpu_sampler.start(pid)

        # Baseline snapshots owned by collector
        self.last_sys_times = None
        self.last_percpu_times = None
        self.last_proc_times = None
        self.last_thread_times: Dict[int, Tuple[float, float]] = {}
        self.last_sample_mono = None
        self.seq = 0

        # Shared atomic snapshots (thread-safe exchange)
        self._latest_sample_lock = threading.Lock()
        self._latest_sample: Optional[Dict[str, Any]] = None

        # Non-blocking disk writer thread and queue
        self._disk_queue = queue.Queue(maxsize=DISK_WRITER_QUEUE_MAXSIZE)
        self._disk_thread: Optional[threading.Thread] = None
        self._disk_stop_event: Optional[threading.Event] = None
        self._disk_writer_stats: Dict[str, Any] = {
            'persisted_samples': 0,
            'write_failures': 0,
            'first_write_error': None,
            'status': 'IDLE'
        }
        self._disk_queue_drops = 0
        self._disk_state_lock = threading.Lock()
        self._stop_lock = threading.Lock()
        self.jfr_controller: Optional[Any] = None
        self.jfr_status: Dict[str, Any] = {}

        # Phase 2: Decoupled JVM Diagnostic Worker
        self._stop_event = threading.Event()
        self._jvm_lock = threading.Lock()
        self._latest_heap_snapshot: Dict[str, Any] = {
            'heap_used_mb': None,
            'heap_committed_mb': None,
            'heap_max_mb': None,
            'metaspace_used_mb': None,
            'metaspace_committed_mb': None,
            'class_space_used_mb': None,
            'class_space_committed_mb': None,
            'status': 'UNKNOWN',
            't_mono': 0.0,
            'duration_ms': 0.0
        }
        self._latest_thread_snapshot: Dict[str, Any] = {
            'mapping_status': 'UNKNOWN',
            'mapped_threads': {},
            'stats': {'parsed_jvm_threads': 0, 'live_os_threads': 0, 'mapped_threads_count': 0, 'unmapped_threads_count': 0, 'mapping_ratio': 0.0},
            'critical_threads': {
                'render_thread': {'verified': False, 'tid': None},
                'server_thread': {'verified': False, 'tid': None},
                'dh_workers': {'verified_count': 0, 'workers': []},
                'vanilla_chunk_workers': {'verified_count': 0, 'workers': []}
            },
            't_mono': 0.0,
            'duration_ms': 0.0
        }

        # Phase 5 & 9: Frame-Time Worker (PresentMon Sidecar if found, else FrameTimeWorker)
        pm_disc = PresentMonDiscovery.find_executable()
        if pm_disc.get('status') == 'PRESENTMON_FOUND':
            self.frame_worker = PresentMonFrameWorker(pid, presentmon_path=pm_disc.get('path'))
            self.frame_worker.start()
        else:
            self.frame_worker = FrameTimeWorker(pid)
            self.frame_worker.start()
        self.temporal_correlator = TemporalCorrelator(history_seconds=TEMPORAL_CORRELATOR_HISTORY_S)

        # Start JVM Diagnostic Worker thread (5s Heap, one-shot startup ThreadDump)
        self._jvm_worker_thread = threading.Thread(target=self._jvm_diagnostic_worker_loop, daemon=True)
        self._jvm_worker_thread.start()

        # Start Fast CPU Sampler worker thread (1.0 Hz deadline loop)
        self._worker_thread = threading.Thread(target=self._fast_cpu_worker_loop, daemon=True)
        self._worker_thread.start()

    def check_alive(self) -> bool:
        try:
            return bool(self.proc.is_running() and self.proc.status() != psutil.STATUS_ZOMBIE)
        except (psutil.NoSuchProcess, psutil.AccessDenied, AttributeError, TypeError):
            return False

    def _jvm_diagnostic_worker_loop(self):
        """
        Decoupled JVM Diagnostic Worker.
        Runs entirely outside the 1.0 Hz CPU sampling path.
        - Heap metrics (jcmd GC.heap_info): Polled every JVM_HEAP_POLL_INTERVAL_S seconds.
        - Thread dump (jcmd Thread.print): Executed once at startup before capture begins.
        Updates shared snapshots under tiny mutex; NEVER blocks the Fast CPU Sampler.
        """
        # Only run jcmd polling if target process is Java
        try:
            p_name = (self.proc.name() or '').lower()
            if 'java' not in p_name:
                with self._jvm_lock:
                    self._latest_heap_snapshot['status'] = 'UNAVAILABLE'
                    self._latest_thread_snapshot['mapping_status'] = 'UNAVAILABLE'
                return
        except Exception:
            return

        jcmd_exe = find_jdk_tool("jcmd.exe", target_pid=self.pid, preferred_path=ADOPTIUM_JCMD) if find_jdk_tool else ADOPTIUM_JCMD
        max_heap_mb = JvmMemoryParser.parse_max_heap(self.pid, jcmd_path=jcmd_exe)
        last_heap_mono = 0.0

        while not self._stop_event.is_set() and self.check_alive():
            now_mono = time.monotonic()

            # 1. Heap polling (every JVM_HEAP_POLL_INTERVAL_S seconds)
            # CRITICAL LOW-IMPACT GUARD: Skip spawning external jcmd.exe subprocesses during active
            # gameplay capture (spawning a JVM every 10s steals CPU/I/O and causes micro-hitches;
            # in-game valinor-probe records heap_used_mb directly with zero overhead).
            has_initial_heap = (self._latest_heap_snapshot.get('t_mono', 0.0) > 0.0)
            if (not getattr(self, 'is_capturing', False) or not has_initial_heap) and (now_mono - last_heap_mono >= JVM_HEAP_POLL_INTERVAL_S):
                heap_start = time.monotonic()
                try:
                    res = subprocess.run([jcmd_exe, str(self.pid), "GC.heap_info"],
                                         capture_output=True, text=True, timeout=JVM_HEAP_QUERY_TIMEOUT_S,
                                         creationflags=_CREATE_NO_WINDOW)
                    heap_dur_ms = round((time.monotonic() - heap_start) * 1000, 1)
                    if res.returncode == 0:
                        parsed_heap = JvmMemoryParser.parse_heap_info(res.stdout, max_heap_mb)
                        parsed_heap['t_mono'] = time.monotonic()
                        parsed_heap['duration_ms'] = heap_dur_ms
                        with self._jvm_lock:
                            self._latest_heap_snapshot = parsed_heap
                    else:
                        with self._jvm_lock:
                            self._latest_heap_snapshot['status'] = 'FAILED'
                            self._latest_heap_snapshot['duration_ms'] = heap_dur_ms
                except Exception:
                    with self._jvm_lock:
                        self._latest_heap_snapshot['status'] = 'FAILED'
                        self._latest_heap_snapshot['duration_ms'] = round((time.monotonic() - heap_start) * 1000, 1)

                last_heap_mono = time.monotonic()

            # 2. Thread mapping polling
            # CRITICAL SAFEHOLD: Thread.print triggers a JVM VM Thread safepoint in OpenJDK 21,
            # which can freeze the Render Thread. We run Thread.print AT MOST ONCE at startup to discover
            # Render Thread and DH worker TIDs, and NEVER run it while an active presentation capture is in progress.
            try:
                current_live_tids = [th.id for th in self.proc.threads()]
            except Exception:
                current_live_tids = []

            # Only run if not yet mapped (or explicitly permitted when NOT actively capturing presentation)
            is_mapped = (self._latest_thread_snapshot.get('mapping_status') in ('VERIFIED', 'PARTIAL'))
            should_run_thread_dump = (not is_mapped) and (not self.is_capturing)

            if should_run_thread_dump and current_live_tids:
                dump_start = time.monotonic()
                try:
                    res = subprocess.run([jcmd_exe, str(self.pid), "Thread.print"],
                                         capture_output=True, text=True, timeout=JVM_THREAD_DUMP_TIMEOUT_S,
                                         creationflags=_CREATE_NO_WINDOW)
                    dump_dur_ms = round((time.monotonic() - dump_start) * 1000, 1)
                    if res.returncode == 0:
                        parsed = ThreadIdentifier.parse_thread_dump(res.stdout)
                        verified = ThreadIdentifier.verify_threads_against_os(parsed['jvm_threads'], current_live_tids)
                        verified['t_mono'] = time.monotonic()
                        verified['duration_ms'] = dump_dur_ms
                        with self._jvm_lock:
                            self._latest_thread_snapshot = verified
                    else:
                        with self._jvm_lock:
                            self._latest_thread_snapshot['mapping_status'] = 'FAILED'
                            self._latest_thread_snapshot['duration_ms'] = dump_dur_ms
                except Exception:
                    with self._jvm_lock:
                        self._latest_thread_snapshot['mapping_status'] = 'FAILED'
                        self._latest_thread_snapshot['duration_ms'] = round((time.monotonic() - dump_start) * 1000, 1)

            # Sleep in short slices to remain responsive to stop_event
            self._stop_event.wait(timeout=0.5)

    def _get_jvm_snapshots(self, now_mono: float) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Non-blocking snapshot acquisition by the Fast CPU Sampler."""
        with self._jvm_lock:
            heap_snap = dict(self._latest_heap_snapshot)
            thread_snap = dict(self._latest_thread_snapshot)

        # Freshness evaluation for Heap (preserve STALE during active capture when jcmd is paused)
        heap_age = round(now_mono - heap_snap.get('t_mono', 0.0), 2)
        if heap_snap.get('t_mono', 0.0) == 0.0:
            heap_snap['status'] = 'UNKNOWN'
        elif heap_age > JVM_HEAP_STALE_MAX_AGE_S:
            heap_snap['status'] = 'STALE' if (getattr(self, 'is_capturing', False) and heap_snap.get('heap_used_mb') is not None) else 'UNAVAILABLE'
        elif heap_age > JVM_HEAP_FRESH_MAX_AGE_S and heap_snap.get('status') == 'VALID':
            heap_snap['status'] = 'STALE'
        heap_snap['age_s'] = heap_age

        # Freshness evaluation for Threads (preserve STALE if mapped threads still exist so >90s captures keep thread CPU attribution)
        thread_age = round(now_mono - thread_snap.get('t_mono', 0.0), 2)
        if thread_snap.get('t_mono', 0.0) == 0.0:
            thread_snap['mapping_status'] = 'UNKNOWN'
        elif thread_age > JVM_THREAD_DUMP_STALE_MAX_AGE_S:
            thread_snap['mapping_status'] = 'STALE' if thread_snap.get('mapped_threads') else 'UNAVAILABLE'
        thread_snap['age_s'] = thread_age

        return heap_snap, thread_snap

    def _disk_writer_loop(
        self,
        file_path: str,
        q: Optional[queue.Queue] = None,
        stop_event: Optional[threading.Event] = None,
        stats: Optional[Dict[str, Any]] = None
    ):
        """Dedicated background thread that drains the session sample queue to disk without blocking sampling."""
        if q is None:
            q = self._disk_queue
        if stop_event is None:
            stop_event = getattr(self, '_disk_stop_event', None) or threading.Event()
        if stats is None:
            stats = getattr(self, '_disk_writer_stats', None) or {}

        try:
            with open(file_path, 'a', encoding='utf-8') as f:
                stats['status'] = 'WRITING'
                while not stop_event.is_set() or not q.empty():
                    try:
                        item = q.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    if item is None:
                        q.task_done()
                        break
                    try:
                        f.write(json.dumps(item) + "\n")
                        f.flush()
                        stats['persisted_samples'] = stats.get('persisted_samples', 0) + 1
                    except Exception as e:
                        stats['write_failures'] = stats.get('write_failures', 0) + 1
                        if stats.get('first_write_error') is None:
                            stats['first_write_error'] = str(e)
                    finally:
                        q.task_done()
                stats['status'] = 'COMPLETED'
        except Exception as e:
            stats['status'] = f"FAILED: {e}"
            if stats.get('first_write_error') is None:
                stats['first_write_error'] = str(e)

    def start_capture(self, mode: str, metadata: Dict[str, Any]) -> str:
        enter_low_impact_mode(getattr(self, 'topology', None))
        timestamp_str = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
        self.session_dir = os.path.join(self.output_base_dir, f"{timestamp_str}_{mode}")
        os.makedirs(self.session_dir, exist_ok=True)

        enriched_meta = dict(metadata) if isinstance(metadata, dict) else ({} if metadata is None else metadata)
        disp_info: Dict[str, Any] = {}
        if isinstance(enriched_meta, dict):
            try:
                proc_info = ProcessDetector.get_process_instance_info(self.pid)
                mc_dir = proc_info.get('minecraft_dir')
                if not mc_dir and enriched_meta.get('instance_name') == 'Valinor':
                    mc_dir = ProcessDetector.get_valinor_minecraft_dir()
                if proc_info.get('classification') and (
                    not enriched_meta.get('instance_name')
                    or enriched_meta.get('instance_name') in ('UNKNOWN_INSTANCE', 'Minecraft Client')
                ):
                    enriched_meta['instance_name'] = proc_info['classification']
                if proc_info.get('minecraft_version') and (
                    not enriched_meta.get('minecraft_version')
                    or enriched_meta.get('minecraft_version') == 'UNKNOWN'
                ):
                    enriched_meta['minecraft_version'] = proc_info['minecraft_version']
                if proc_info.get('loader') and (
                    not enriched_meta.get('loader')
                    or enriched_meta.get('loader') == 'unknown'
                ):
                    enriched_meta['loader'] = proc_info['loader']

                if not enriched_meta.get('display_info'):
                    disp_info = get_primary_display_info()
                    enriched_meta['display_info'] = disp_info
                else:
                    disp_info = enriched_meta['display_info']

                if 'jvm_args' not in enriched_meta or 'gc_type' not in enriched_meta:
                    jvm_rt = JvmMemoryParser.inspect_jvm_runtime(self.pid)
                    for k_jvm in ('jvm_args', 'gc_type', 'xmx_mb', 'xms_mb'):
                        if k_jvm in jvm_rt and not enriched_meta.get(k_jvm):
                            enriched_meta[k_jvm] = jvm_rt[k_jvm]

                if mc_dir:
                    need_shaders = (
                        not enriched_meta.get('shaders')
                        or enriched_meta.get('shaders') == 'None'
                        or not enriched_meta.get('shader_loader')
                        or not enriched_meta.get('active_shader_config')
                    )
                    if need_shaders:
                        sh = ShaderDiscoveryEngine.discover_shaders(mc_dir)
                        if not enriched_meta.get('shaders') or enriched_meta.get('shaders') == 'None':
                            enriched_meta['shaders'] = sh.get('active_shaderpack')
                        if not enriched_meta.get('shader_count'):
                            enriched_meta['shader_count'] = sh.get('shaderpacks_count', 0)
                        if not enriched_meta.get('shader_loader') and sh.get('shader_loader'):
                            enriched_meta['shader_loader'] = sh.get('shader_loader')
                        if 'shaders_enabled' not in enriched_meta and 'shaders_enabled' in sh:
                            enriched_meta['shaders_enabled'] = sh.get('shaders_enabled')
                        if not enriched_meta.get('active_shader_config') and sh.get('active_shader_config'):
                            enriched_meta['active_shader_config'] = sh['active_shader_config']

                    need_cfg = (
                        not enriched_meta.get('game_options')
                        or not enriched_meta.get('mod_configs')
                        or not enriched_meta.get('resolution')
                    )
                    if need_cfg:
                        inst_cfg = InstanceConfigInspector.inspect(mc_dir)
                        if not enriched_meta.get('game_options') and inst_cfg.get('game_options'):
                            enriched_meta['game_options'] = inst_cfg['game_options']
                        if not enriched_meta.get('mod_configs') and inst_cfg.get('mod_configs'):
                            enriched_meta['mod_configs'] = inst_cfg['mod_configs']
                        if not enriched_meta.get('resolution') and inst_cfg.get('resolution'):
                            enriched_meta['resolution'] = inst_cfg['resolution']

                    if not enriched_meta.get('installed_mods'):
                        mods_dir = os.path.join(mc_dir, 'mods')
                        if os.path.isdir(mods_dir):
                            mods_cache = getattr(self, '_cached_mods_by_dir', None)
                            if mods_cache is None:
                                mods_cache = {}
                                self._cached_mods_by_dir = mods_cache
                            mods = mods_cache.get(mods_dir)
                            if mods is None:
                                mods = ModDiscoveryEngine.discover_installed_mods(mods_dir)
                                mods_cache[mods_dir] = mods
                            enriched_meta['installed_mods'] = [
                                {
                                    'mod_id': m.mod_id,
                                    'name': m.name,
                                    'version': m.version,
                                    'role': m.role.value if hasattr(m.role, 'value') else str(m.role),
                                    'loader': (m.raw_metadata or {}).get('loader') or enriched_meta.get('loader') or 'unknown',
                                }
                                for m in mods
                            ]
                            if not enriched_meta.get('discovered_mods_count'):
                                enriched_meta['discovered_mods_count'] = len(mods)

                if not enriched_meta.get('resolution') and proc_info.get('launch_resolution'):
                    enriched_meta['resolution'] = proc_info['launch_resolution']
                if not enriched_meta.get('resolution') and isinstance(disp_info, dict) and disp_info.get('resolution'):
                    enriched_meta['resolution'] = disp_info['resolution']
            except Exception:
                pass

        self.session_meta = {
            'session_id': f"valinor_{timestamp_str}_{mode}",
            'mode': mode,
            'start_time': datetime.datetime.now().isoformat(),
            'target_pid': self.pid,
            'profiler_version': PROFILER_VERSION,
            'process_elevated': is_process_elevated(),
            'cpu_topology': self.topology,
            'display_info': disp_info if disp_info else (enriched_meta.get('display_info') if isinstance(enriched_meta, dict) else {}),
            'metadata': enriched_meta
        }

        # Deep Capture JFR Integration:
        # Standard mode intentionally leaves JFR unrequested (zero overhead/files).
        # Deep mode initializes and starts AsynchronousJfrController targeting the verified PID.
        is_deep = (str(mode).lower() == "deep")
        self.jfr_controller = None
        self.jfr_status = {
            'requested': bool(is_deep),
            'profile': None,
            'available': None,
            'started': False,
            'start_error': None,
            'stopped': None,
            'stop_error': None,
            'file_present': None,
            'parsed': None,
            'requested_settings': []
        }

        if is_deep:
            try:
                if AsynchronousJfrController is None or JfrProfileMode is None:
                    raise ImportError("asynchronous_jfr_engine module unavailable")

                req_profile_str = (metadata or {}).get('jfr_profile', 'thread-execution')
                prof_mode = JfrProfileMode.THREAD_EXECUTION if req_profile_str in ("thread-execution", "THREAD_EXECUTION") else JfrProfileMode.LIGHTWEIGHT
                self.jfr_status['profile'] = prof_mode.value

                self.jfr_controller = AsynchronousJfrController(
                    target_pid=self.pid,
                    output_dir=self.session_dir,
                    recording_name="valinor_flight_recording"
                )
                self.jfr_status['available'] = self.jfr_controller.is_available()
                if self.jfr_controller.is_available():
                    started = self.jfr_controller.start_recording(mode=prof_mode)
                    self.jfr_status['started'] = bool(started)
                    self.jfr_status['requested_settings'] = list(self.jfr_controller.requested_settings)
                    if not started:
                        self.jfr_status['start_error'] = self.jfr_controller.last_error or "JFR failed to start"
                        self.session_meta.setdefault('post_capture_warnings', []).append(f"jfr_start_failed: {self.jfr_status['start_error']}")
                else:
                    self.jfr_status['start_error'] = "Adoptium jcmd/jfr binaries not found"
                    self.session_meta.setdefault('post_capture_warnings', []).append("jfr_binaries_not_found")
            except Exception as e:
                self.jfr_status['start_error'] = str(e)
                self.session_meta.setdefault('post_capture_warnings', []).append(f"jfr_init_exception: {e}")

            try:
                with open(os.path.join(self.session_dir, "jfr_status.json"), 'w', encoding='utf-8') as f:
                    json.dump(self.jfr_status, f, indent=2)
            except Exception:
                pass

        self.session_meta['jfr_status'] = self.jfr_status

        # Signal in-game valinor-probe sidecar mod (if installed) to begin recording
        try:
            if self.pid:
                with open(_probe_flag_path(self.pid), 'w', encoding='utf-8') as f:
                    f.write(str(self.session_dir))
                self.session_meta['probe_flag_written'] = True
        except Exception:
            pass

        # Optional Lightweight ETW GPU & Scheduler Trace (requires Admin + WPT)
        self.etw_session = None
        etw_req = bool((metadata or {}).get('etw_enabled', False))
        self.etw_status = {'requested': etw_req, 'started': False, 'error': None}
        if etw_req and is_deep:
            try:
                if EtwTraceSession is not None:
                    self.etw_session = EtwTraceSession()
                    etw_ok = self.etw_session.start(self.session_dir, self.pid)
                    self.etw_status['started'] = bool(etw_ok)
                    if not etw_ok:
                        self.etw_status['error'] = self.etw_session.last_error
                        self.etw_session = None
                else:
                    self.etw_status['error'] = "etw_engine unavailable"
            except Exception as e:
                self.etw_status['error'] = str(e)
                self.etw_session = None
        self.session_meta['etw_status'] = self.etw_status

        raw_telemetry_path = os.path.join(self.session_dir, "telemetry_stream.jsonl")
        frames_path = os.path.join(self.session_dir, "frame_events.jsonl")

        # Cleanly join any prior disk writer before starting a new capture session
        if getattr(self, '_disk_thread', None) and self._disk_thread.is_alive():
            if getattr(self, '_disk_stop_event', None):
                self._disk_stop_event.set()
            try:
                self._disk_queue.put_nowait(None)
            except Exception:
                pass
            self._disk_thread.join(timeout=DISK_WRITER_DRAIN_TIMEOUT_S)
            self._disk_thread = None

        # Re-initialize clean queue and tracking state per capture session
        with self._ensure_disk_state_lock():
            self._disk_queue = queue.Queue(maxsize=DISK_WRITER_QUEUE_MAXSIZE)
            self._disk_stop_event = threading.Event()
            self._disk_writer_stats = {
                'persisted_samples': 0,
                'write_failures': 0,
                'first_write_error': None,
                'status': 'INITIALIZING'
            }
            self._disk_queue_drops = 0
            self.sample_count = 0
            self.start_capture_time = time.time()
            self.is_capturing = True
        if hasattr(self, 'gpu_sampler') and self.gpu_sampler and hasattr(self.gpu_sampler, 'set_capturing'):
            self.gpu_sampler.set_capturing(True)

        # Start streaming raw frame events directly to frame_events.jsonl
        # Ensure frame worker is active; restart fresh worker if stopped, exited, or stalled
        if hasattr(self, 'frame_worker') and self.frame_worker:
            th = getattr(self.frame_worker, '_thread', None)
            is_stopped_ftw = (
                isinstance(self.frame_worker, FrameTimeWorker)
                and (getattr(self.frame_worker, 'stats', {}) or {}).get('status') == 'STOPPED'
            )
            fw_alive = getattr(self.frame_worker, 'is_alive', lambda: False)()
            fw_stalled = False
            if fw_alive and isinstance(self.frame_worker, PresentMonFrameWorker):
                try:
                    fw_snap = self.frame_worker.get_snapshot() or {}
                    fw_stats = getattr(self.frame_worker, 'stats', {}) or {}
                    if (
                        fw_snap.get('quality') in (FrameQuality.STALE.value, FrameQuality.FAILED.value)
                        or fw_stats.get('exit_code') is not None
                        or bool(fw_stats.get('last_provider_error'))
                    ):
                        fw_stalled = True
                except Exception:
                    pass
            if ((th is not None or is_stopped_ftw) and not fw_alive) or fw_stalled:
                try:
                    self.frame_worker.stop()
                except Exception:
                    pass
                pm_disc = PresentMonDiscovery.find_executable()
                if pm_disc.get('status') == 'PRESENTMON_FOUND':
                    self.frame_worker = PresentMonFrameWorker(self.pid, presentmon_path=pm_disc.get('path'))
                    self.frame_worker.start()
                else:
                    self.frame_worker = FrameTimeWorker(self.pid)
                    self.frame_worker.start()

        # Allow a newly started real PresentMon worker thread up to 2.5s to clear orphan ETW
        # sessions and spawn PresentMon.exe before recording child_alive_at_start.
        if (
            hasattr(self, 'frame_worker')
            and isinstance(self.frame_worker, PresentMonFrameWorker)
            and self.frame_worker.presentmon_path
            and os.path.isfile(str(self.frame_worker.presentmon_path))
        ):
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline:
                if getattr(self.frame_worker, '_proc', None) is not None:
                    break
                if getattr(self.frame_worker, '_stop_event', None) and self.frame_worker._stop_event.is_set():
                    break
                th = getattr(self.frame_worker, '_thread', None)
                if th is None or not th.is_alive():
                    break
                st_str = str((getattr(self.frame_worker, 'stats', {}) or {}).get('status') or '')
                if st_str.startswith('LAUNCH_FAILED'):
                    break
                time.sleep(0.04)

        child_alive_start = False
        if hasattr(self, 'frame_worker') and hasattr(self.frame_worker, '_proc') and self.frame_worker._proc:
            child_alive_start = (self.frame_worker._proc.poll() is None)
        self.session_meta['child_alive_at_start'] = child_alive_start

        if hasattr(self, 'frame_worker') and hasattr(self.frame_worker, 'start_capture_stream'):
            try:
                self.frame_worker.start_capture_stream(frames_path)
            except Exception as e:
                self.session_meta.setdefault('post_capture_warnings', []).append(f"frame_stream_start_error: {e}")

        meta_path = os.path.join(self.session_dir, "metadata.json")
        with open(meta_path, 'w', encoding='utf-8') as f:
            json.dump(self.session_meta, f, indent=2)

        # Start non-blocking disk writer thread bound to session queue and stop event
        self._disk_thread = threading.Thread(
            target=self._disk_writer_loop,
            args=(raw_telemetry_path, self._disk_queue, self._disk_stop_event, self._disk_writer_stats),
            daemon=True
        )
        self._disk_thread.start()

        return self.session_dir

    def _ensure_disk_state_lock(self) -> threading.Lock:
        lock = getattr(self, '_disk_state_lock', None)
        if lock is None:
            lock = threading.Lock()
            self._disk_state_lock = lock
        return lock

    def stop_capture(self) -> Optional[str]:
        exit_low_impact_mode()
        with self._ensure_disk_state_lock():
            if not self.is_capturing:
                return None
            self.is_capturing = False
        if hasattr(self, 'gpu_sampler') and self.gpu_sampler and hasattr(self.gpu_sampler, 'set_capturing'):
            self.gpu_sampler.set_capturing(False)

        jfr_summary = None
        jfr_clock_offset = None
        jfr_file_to_parse = None
        jfr_clock_to_parse = None
        jfr_req_settings: List[str] = []
        jfr_prof_mode = None

        # 1. Stop active JFR recording first (fast JFR.stop flush) before slow JSON parsing
        if getattr(self, 'jfr_controller', None) is not None:
            try:
                if getattr(self.jfr_controller, 'is_recording', False):
                    stopped = self.jfr_controller.stop_recording()
                    self.jfr_status['stopped'] = bool(stopped)
                    if not stopped:
                        self.jfr_status['stop_error'] = getattr(self.jfr_controller, 'last_error', None) or "JFR failed to stop"
                        self.session_meta.setdefault('post_capture_warnings', []).append(f"jfr_stop_failed: {self.jfr_status['stop_error']}")
                else:
                    self.jfr_status['stopped'] = False

                jfr_file = getattr(self.jfr_controller, 'jfr_filename', '')
                file_present = os.path.isfile(jfr_file) if jfr_file else False
                file_size = os.path.getsize(jfr_file) if file_present else 0
                file_nonempty = bool(file_present and file_size > 0)
                self.jfr_status['file_present'] = bool(file_present)
                self.jfr_status['file_size_bytes'] = file_size
                self.jfr_status['file_nonempty'] = bool(file_nonempty)
                if file_nonempty:
                    wall_start = getattr(self.jfr_controller, 'start_wall', 0.0)
                    mono_start = getattr(self.jfr_controller, 'start_mono', 0.0)
                    jfr_clock_to_parse = (wall_start - mono_start) if (wall_start and mono_start) else (time.time() - time.monotonic())
                    jfr_file_to_parse = jfr_file
                    jfr_req_settings = list(getattr(self.jfr_controller, 'requested_settings', []))
                    jfr_prof_mode = getattr(self.jfr_controller, 'profile_mode', None)
                else:
                    self.jfr_status['parsed'] = False
            except Exception as e:
                self.jfr_status['stop_error'] = str(e)
                self.session_meta.setdefault('post_capture_warnings', []).append(f"jfr_stop_exception: {e}")
            finally:
                self.jfr_controller = None

        # 2. Immediately stop and flush frame capture stream + PresentMon/ETW + disk writer
        probe_frame_count = 0
        if self.pid and self.session_dir:
            try:
                probe_res = _harvest_valinor_probe(self.pid, self.session_dir)
                if probe_res:
                    self.session_meta['probe_summary_present'] = True
                    probe_frame_count = int(probe_res.get('frame_count') or 0)
                    self.session_meta['probe_frame_count'] = probe_frame_count
            except Exception as e:
                self.session_meta.setdefault('post_capture_warnings', []).append(f"probe_harvest_error: {e}")

        if getattr(self, 'etw_session', None) is not None:
            try:
                etw_res = self.etw_session.stop_and_analyze(keep_etl=False)
                self.etw_status['stop_status'] = etw_res.get('etw_status')
                self.session_meta['etw_status'] = self.etw_status
            except Exception as e:
                self.session_meta.setdefault('post_capture_warnings', []).append(f"etw_stop_error: {e}")
            finally:
                self.etw_session = None

        frame_stream_stats = None
        if hasattr(self, 'frame_worker') and hasattr(self.frame_worker, 'stop_capture_stream'):
            try:
                frame_stream_stats = self.frame_worker.stop_capture_stream()
            except Exception as e:
                self.session_meta.setdefault('post_capture_warnings', []).append(f"frame_stream_stop_error: {e}")

        # Check child process state before stopping worker
        child_alive_stop = False
        if hasattr(self, 'frame_worker') and hasattr(self.frame_worker, '_proc') and self.frame_worker._proc:
            child_alive_stop = (self.frame_worker._proc.poll() is None)
        self.session_meta['child_alive_at_stop'] = child_alive_stop

        # Cleanly stop PresentMon child process and ETW session to prevent helper leaks and stale sessions
        worker_cleanup_res = None
        if hasattr(self, 'frame_worker') and hasattr(self.frame_worker, 'stop'):
            try:
                worker_cleanup_res = self.frame_worker.stop()
                if worker_cleanup_res and worker_cleanup_res.get('errors'):
                    self.session_meta.setdefault('post_capture_warnings', []).extend(worker_cleanup_res['errors'])
            except Exception as e:
                self.session_meta.setdefault('post_capture_warnings', []).append(f"frame_worker_cleanup_error: {e}")

        # Signal disk writer stop event and enqueue sentinel
        with self._ensure_disk_state_lock():
            if getattr(self, '_disk_stop_event', None):
                self._disk_stop_event.set()
            try:
                if self._disk_queue is not None:
                    self._disk_queue.put_nowait(None)
            except Exception:
                pass

        writer_status = 'STOPPED'
        if self._disk_thread and self._disk_thread.is_alive():
            self._disk_thread.join(timeout=DISK_WRITER_DRAIN_TIMEOUT_S)
            if self._disk_thread.is_alive():
                writer_status = 'TIMED_OUT'
            else:
                writer_status = self._disk_writer_stats.get('status', 'COMPLETED')
            self._disk_thread = None
        else:
            writer_status = self._disk_writer_stats.get('status', 'COMPLETED')

        # 3. Parse JFR recording (after PresentMon/ETW & disk buffers are already safely closed)
        if jfr_file_to_parse is not None and self.session_dir:
            try:
                jfr_clock_offset = jfr_clock_to_parse
                summary = None
                if JfrEventParser is not None:
                    summary = JfrEventParser.parse_jfr_file(jfr_file_to_parse, clock_offset_wall_mono=jfr_clock_to_parse)
                self.jfr_status['parsed'] = (summary is not None)
                if summary:
                    jfr_summary = summary
                    summary.requested_settings = jfr_req_settings
                    summary.profile_mode = jfr_prof_mode
                    summary_path = os.path.join(self.session_dir, "jfr_analysis_summary.json")
                    with open(summary_path, 'w', encoding='utf-8') as f:
                        json.dump(summary.to_dict(), f, indent=2)
            except Exception as e:
                self.jfr_status['parsed'] = False
                self.jfr_status['stop_error'] = self.jfr_status.get('stop_error') or str(e)
                self.session_meta.setdefault('post_capture_warnings', []).append(f"jfr_parse_exception: {e}")

        if self.jfr_status.get('requested') and self.session_dir:
            try:
                with open(os.path.join(self.session_dir, "jfr_status.json"), 'w', encoding='utf-8') as f:
                    json.dump(self.jfr_status, f, indent=2)
            except Exception:
                pass

        if self.session_dir:
            self.session_meta['end_time'] = datetime.datetime.now().isoformat()
            self.session_meta['total_samples'] = self.sample_count
            self.session_meta['duration_seconds'] = round(time.time() - (self.start_capture_time or time.time()), 2)

            # Reconcile subsystem telemetry stream accounting
            enqueued = self.sample_count
            persisted = self._disk_writer_stats.get('persisted_samples', 0)
            drops = getattr(self, '_disk_queue_drops', 0)
            failures = self._disk_writer_stats.get('write_failures', 0)
            first_err = self._disk_writer_stats.get('first_write_error')
            pending = self._disk_queue.qsize() if self._disk_queue else 0

            if enqueued == 0:
                telemetry_integrity = 'NO_SAMPLES'
            elif persisted == enqueued and failures == 0 and drops == 0:
                telemetry_integrity = 'COMPLETE'
            else:
                telemetry_integrity = 'INCOMPLETE'

            telemetry_reconciled = (persisted == enqueued and failures == 0 and drops == 0)

            telemetry_accounting = {
                'total_enqueued_samples': enqueued,
                'persisted_samples': persisted,
                'pending_queue_samples': pending,
                'queue_drops': drops,
                'write_failures': failures,
                'first_write_error': first_err,
                'writer_status': writer_status,
                'telemetry_integrity': telemetry_integrity,
                'reconciled': telemetry_reconciled
            }
            self.session_meta['telemetry_stream_accounting'] = telemetry_accounting
            self.session_meta['telemetry_integrity'] = telemetry_integrity

            if hasattr(self, 'frame_worker') and hasattr(self.frame_worker, 'stats'):
                self.session_meta['frame_provider_stats'] = dict(self.frame_worker.stats)
            if worker_cleanup_res:
                self.session_meta['frame_worker_cleanup'] = worker_cleanup_res
            if frame_stream_stats:
                if hasattr(self, 'frame_worker') and hasattr(self.frame_worker, 'stats'):
                    frame_stream_stats['exit_code'] = self.frame_worker.stats.get('exit_code')
                    frame_stream_stats['child_pid'] = self.frame_worker.stats.get('child_pid')
                self.session_meta['frame_stream_accounting'] = frame_stream_stats
                self.session_meta['capture_integrity'] = frame_stream_stats.get('capture_integrity', 'UNKNOWN')
                if self.session_meta['capture_integrity'] == 'NO_FRAMES' and probe_frame_count > 0:
                    self.session_meta['capture_integrity'] = 'PROBE_FALLBACK'
                    self.session_meta['frame_source_fallback'] = 'VALINOR_PROBE_FALLBACK'
                elif self.session_meta['capture_integrity'] == 'NO_FRAMES':
                    fp_stats = self.session_meta.get('frame_provider_stats') or {}
                    prov_err = fp_stats.get('last_provider_error')
                    prov_status = str(fp_stats.get('status') or '')
                    if prov_err or prov_status.startswith('LAUNCH_FAILED'):
                        err_detail = prov_err or prov_status
                        self.session_meta['zero_frame_reason'] = (
                            f"PRESENTMON_PROVIDER_FAILURE: PresentMon failed before capturing presentation events "
                            f"({err_detail}). Check Administrator privileges and active ValinorDiag_* ETW sessions "
                            f"via 'logman query -ets'."
                        )
                    else:
                        conflicting_etw = None
                        try:
                            pm_path = getattr(getattr(self, 'frame_worker', None), 'presentmon_path', None)
                            if pm_path and os.path.isfile(str(pm_path)):
                                conflicting_etw = PresentMonFrameWorker.detect_conflicting_graphics_etw()
                        except Exception:
                            conflicting_etw = None

                        if conflicting_etw and conflicting_etw.get('running'):
                            bw = conflicting_etw.get('buffers_written')
                            bw_txt = f" (Buffers Written: {bw})" if bw is not None else ""
                            self.session_meta['zero_frame_reason'] = (
                                f"BLOCKING_WINDOWS_ETW_SESSION: Windows 'GraphicsPerfMonitorSession' (Xbox Game Bar) is running"
                                f"{bw_txt} and prevented PresentMon from receiving DxgKrnl/DXGI presentation events for PID {self.pid}. "
                                f"Stop it as Administrator ('logman stop GraphicsPerfMonitorSession -ets') or approve stopping it in the GUI "
                                f"and retry capture."
                            )
                        else:
                            meta_blk = self.session_meta.get('metadata') or {}
                            g_opts = meta_blk.get('game_options') or {}
                            inst_mods = meta_blk.get('installed_mods') or []
                            border_mods = [
                                m.get('name') or m.get('mod_id')
                                for m in inst_mods
                                if isinstance(m, dict)
                                and any(k in str(m.get('mod_id', '')).lower() for k in ('border', 'cubes-with-borders', 'cubes-without-borders'))
                            ]
                            cues = []
                            if border_mods:
                                cues.append(f"Borderless/window mod detected ({', '.join(border_mods)}), which can keep OpenGL in DWM composition.")
                            fs_val = str(g_opts.get('fullscreen', '')).lower()
                            if fs_val == 'false':
                                cues.append("options.txt currently sets fullscreen=false.")
                            elif fs_val == 'true':
                                cues.append(
                                    "options.txt sets fullscreen=true, so Windows DWM/OS ETW routing or an external ETW trace session "
                                    "(such as GraphicsPerfMonitorSession) may be blocking OpenGL swapchain attribution despite active ETW buffers."
                                )
                            cue_txt = (" " + " ".join(cues)) if cues else ""
                            self.session_meta['zero_frame_reason'] = (
                                f"OPENGL_DWM_COMPOSITION_BYPASS: PresentMon observed 0 presentation events for PID {self.pid} "
                                f"(PresentMon ran without provider errors, meaning Windows DWM routed OpenGL frames without "
                                f"promoting to Hardware: Legacy Flip).{cue_txt} Ensure Minecraft is focused in true Fullscreen, "
                                f"toggle F11 twice (F11 -> F11) or toggle V-Sync while in-game, and confirm the GUI Frames "
                                f"counter turns green before stopping capture."
                            )
            else:
                self.session_meta['capture_integrity'] = 'NO_FRAME_STREAM'

            if str(self.session_meta.get('mode', '')).lower() == 'deep':
                rec_ok = bool(
                    self.jfr_status.get('started') and
                    self.jfr_status.get('stopped') and
                    self.jfr_status.get('file_present') and
                    self.jfr_status.get('file_nonempty') and
                    self.jfr_status.get('parsed')
                )
                self.session_meta['jfr_integrity'] = 'COMPLETE' if rec_ok else 'FAILED'
                self.session_meta['deep_coverage'] = 'COMPLETE' if rec_ok else 'INCOMPLETE_JFR_FAILED'
                self.session_meta['jfr_status'] = self.jfr_status
                if not rec_ok:
                    jfr_err = (
                        self.jfr_status.get('start_error') or
                        self.jfr_status.get('stop_error') or
                        ("empty .jfr file (0 bytes)" if self.jfr_status.get('file_present') and not self.jfr_status.get('file_nonempty') else None) or
                        ("unparseable or corrupt .jfr file" if self.jfr_status.get('file_nonempty') and not self.jfr_status.get('parsed') else None) or
                        'no .jfr file generated'
                    )
                    self.session_meta.setdefault('post_capture_warnings', []).append(f"deep_capture_jfr_failed: {jfr_err}")

                # Granular diagnostic coverage accounting: separates recording/file integrity from hitch coverage
                n_samples = getattr(jfr_summary, 'total_execution_samples', 0) if jfr_summary else 0
                n_samples = int(n_samples) if isinstance(n_samples, (int, float)) else 0
                n_sp = getattr(jfr_summary, 'total_safepoints', 0) if jfr_summary else 0
                n_sp = int(n_sp) if isinstance(n_sp, (int, float)) else 0
                n_gc = getattr(jfr_summary, 'total_gc_pauses', 0) if jfr_summary else 0
                n_gc = int(n_gc) if isinstance(n_gc, (int, float)) else 0

                cov_bounds = None
                if jfr_summary and isinstance(jfr_clock_offset, (int, float)):
                    se = getattr(jfr_summary, 'recording_start_epoch', None)
                    ee = getattr(jfr_summary, 'recording_end_epoch', None)
                    if isinstance(se, (int, float)) and isinstance(ee, (int, float)):
                        cov_bounds = [round(se - jfr_clock_offset, 3), round(ee - jfr_clock_offset, 3)]

                self.session_meta['jfr_diagnostic_coverage'] = {
                    'recording_integrity': 'COMPLETE' if rec_ok else 'FAILED',
                    'file_nonempty': bool(self.jfr_status.get('file_nonempty')),
                    'file_size_bytes': int(self.jfr_status.get('file_size_bytes', 0)),
                    'parsed_readable': bool(self.jfr_status.get('parsed')),
                    'execution_samples_usable': bool(n_samples > 0),
                    'total_execution_samples': n_samples,
                    'total_safepoints': n_sp,
                    'total_gc_pauses': n_gc,
                    'configured_settings_count': len(self.jfr_status.get('requested_settings', [])),
                    'coverage_bounds_mono': cov_bounds,
                    'hitch_correlation_note': "Per-hitch diagnostic coverage is evaluated temporally against hitch intervals in investigation.json (F05/F06)."
                }

            meta_path = os.path.join(self.session_dir, "metadata.json")
            with open(meta_path, 'w', encoding='utf-8') as f:
                json.dump(self.session_meta, f, indent=2)

            # Phase 13: Automatically generate and persist investigation report
            # Uses dual-import fallback so it succeeds whether launched from repo root or scripts/
            try:
                try:
                    from scripts.autonomous_investigator import AutonomousPerformanceInvestigator
                except ImportError:
                    from autonomous_investigator import AutonomousPerformanceInvestigator
                inv_report = AutonomousPerformanceInvestigator.investigate_session(self.session_dir)
                inv_json_path = os.path.join(self.session_dir, "investigation.json")
                with open(inv_json_path, 'w', encoding='utf-8') as f:
                    json.dump(inv_report.to_dict(), f, indent=2)
                inv_txt_path = os.path.join(self.session_dir, "investigation.txt")
                with open(inv_txt_path, 'w', encoding='utf-8') as f:
                    f.write(inv_report.format_human_report())
            except Exception as e:
                self.session_meta.setdefault('post_capture_warnings', []).append(f"auto_investigation_error: {e}")
                try:
                    with open(meta_path, 'w', encoding='utf-8') as f:
                        json.dump(self.session_meta, f, indent=2)
                except Exception:
                    pass

        return self.session_dir

    def stop(self) -> Dict[str, Any]:
        """
        Stops all background workers and cleans up.
        Idempotent and retryable; aggregates resource statuses and cleanup errors.
        """
        errors = []
        with getattr(self, '_stop_lock', threading.Lock()):
            self._stop_event.set()
            if self.is_capturing:
                try:
                    self.stop_capture()
                except Exception as e:
                    errors.append(f"collector_stop_capture_error: {e}")

            # Defensive cleanup: ensure in-flight JFR is cleanly stopped on collector teardown
            if getattr(self, 'jfr_controller', None) and getattr(self.jfr_controller, 'is_recording', False):
                try:
                    self.jfr_controller.stop_recording()
                except Exception as e:
                    errors.append(f"jfr_stop_on_collector_teardown_error: {e}")
                self.jfr_controller = None

            try:
                self.gpu_sampler.stop()
            except Exception as e:
                errors.append(f"gpu_sampler_stop_error: {e}")

            frame_stop_res = None
            if hasattr(self, 'frame_worker') and self.frame_worker:
                try:
                    frame_stop_res = self.frame_worker.stop()
                    if frame_stop_res and frame_stop_res.get('errors'):
                        errors.extend(frame_stop_res['errors'])
                except Exception as e:
                    errors.append(f"frame_worker_stop_error: {e}")

            # Join JVM and CPU worker threads boundedly
            for attr in ['_jvm_worker_thread', '_worker_thread']:
                th = getattr(self, attr, None)
                if th and th.is_alive() and th != threading.current_thread():
                    try:
                        th.join(timeout=1.5)
                        if th.is_alive():
                            errors.append(f"{attr}_join_timeout")
                    except Exception as e:
                        errors.append(f"{attr}_join_error: {e}")

            status = "STOPPED" if not errors else "CLEANUP_WARNINGS"
            return {'status': status, 'errors': errors, 'frame_worker_result': frame_stop_res}

    def query_jvm_heap(self) -> Dict[str, Any]:
        """Returns the latest decoupled heap snapshot without blocking or running subprocesses."""
        heap_snap, _ = self._get_jvm_snapshots(time.monotonic())
        used = heap_snap.get('heap_used_mb')
        committed = heap_snap.get('heap_committed_mb')
        max_mb = heap_snap.get('heap_max_mb')
        return {
            'heap_used_mb': used,
            'heap_committed_mb': committed,
            'heap_max_mb': max_mb,
            'used_mb': used,
            'total_mb': committed,
            'status': heap_snap.get('status', 'UNAVAILABLE')
        }

    def _fast_cpu_worker_loop(self):
        """
        Fast CPU Sampler Worker Thread.
        Runs on strict FAST_CPU_POLL_INTERVAL_S (1.0 Hz) deadline scheduling.
        Must NEVER block on slow subsystems (PowerShell, jcmd, disk I/O).
        """
        target_interval = FAST_CPU_POLL_INTERVAL_S
        next_deadline = time.monotonic()

        while not self._stop_event.is_set() and self.check_alive():
            t_now_mono = time.monotonic()
            t_now_wall = time.time()
            wall_str = datetime.datetime.fromtimestamp(t_now_wall).strftime("%H:%M:%S.%f")[:-3]

            sample_dict = self._compute_cpu_sample(t_now_mono, t_now_wall, wall_str)

            if sample_dict is not None:
                # Atomically update latest sample for consumers
                with self._latest_sample_lock:
                    self._latest_sample = sample_dict

                # Enqueue for non-blocking disk logging if capturing
                with self._ensure_disk_state_lock():
                    if self.is_capturing and self._disk_queue is not None:
                        try:
                            self._disk_queue.put_nowait(sample_dict)
                            self.sample_count += 1
                        except queue.Full:
                            # Queue full indicates disk starvation; drop record rather than stalling sampler
                            self._disk_queue_drops = getattr(self, '_disk_queue_drops', 0) + 1

            # Deadline scheduling: target exactly 1.0s between iterations
            next_deadline += target_interval
            sleep_time = next_deadline - time.monotonic()
            if sleep_time > 0:
                self._stop_event.wait(timeout=sleep_time)
            else:
                # Overrun: advance deadline to avoid backlog cascade
                next_deadline = time.monotonic()

        self.is_running = False

    def _compute_cpu_sample(self, t_mono: float, t_wall: float, wall_str: str) -> Optional[Dict[str, Any]]:
        """
        Computes synchronized system, per-core, process, and thread CPU metrics
        using collector-owned baseline snapshots.
        """
        try:
            curr_sys_times = psutil.cpu_times()
            curr_percpu_times = psutil.cpu_times(percpu=True)
            curr_proc_times = self.proc.cpu_times()
            curr_threads = self.proc.threads()
            proc_mem = self.proc.memory_info()
            vmem = psutil.virtual_memory()
            proc_mem_mb = round(proc_mem.rss / (1024 * 1024), 1)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return {'alive': False, 'timestamp': t_wall, 'time_str': wall_str}
        except (AttributeError, TypeError):
            # Defensive guard if self.proc is an unconfigured mock or partially torn down
            return None

        # Baseline establishment on first iteration
        if self.last_sample_mono is None:
            self.last_sys_times = curr_sys_times
            self.last_percpu_times = curr_percpu_times
            self.last_proc_times = curr_proc_times
            self.last_sample_mono = t_mono
            self.last_thread_times = {th.id: (th.user_time, th.system_time) for th in curr_threads}

            heap_snap, thread_snap = self._get_jvm_snapshots(t_mono)
            first_gpu = self.gpu_sampler.get_metrics()
            first_sample = {
                'seq': 0,
                'pid': self.pid,
                'interval_s': 0.0,
                't_mono': t_mono,
                'timestamp': t_wall,
                'time_str': wall_str,
                'alive': True,
                'quality': {
                    'cpu': 'UNINITIALIZED_BASELINE',
                    'process': 'UNINITIALIZED_BASELINE',
                    'threads': 'UNINITIALIZED_BASELINE',
                    'jvm_heap': heap_snap.get('status', 'UNKNOWN'),
                    'jvm_threads': thread_snap.get('mapping_status', 'UNKNOWN'),
                    'gpu': first_gpu.get('status', 'UNKNOWN')
                },
                'sys_cpu_overall': None,
                'per_core': [None] * len(curr_percpu_times),
                'p_cores_avg': None,
                'e_cores_avg': None,
                'mc_cpu_pct': None,
                'mc_rss_mb': proc_mem_mb,
                'sys_mem_pct': vmem.percent,
                'sys_mem_used_gb': round((vmem.total - vmem.available) / (1024**3), 2),
                'sys_mem_total_gb': round(vmem.total / (1024**3), 2),
                'gpu': first_gpu,
                'heap': heap_snap,
                'threads': {
                    'total_threads': len(curr_threads),
                    'mapping_status': thread_snap.get('mapping_status', 'UNKNOWN'),
                    'verified_threads': {},
                    'render_thread_pct': 'UNKNOWN',
                    'server_thread_pct': 'UNKNOWN',
                    'dh_workers_pct': 'UNKNOWN',
                    'dh_workers_max_pct': 'UNKNOWN',
                    'dh_classification': {
                        'render_loader_pct': 'UNKNOWN',
                        'lod_builder_pct': 'UNKNOWN',
                        'chunk_update_pct': 'UNKNOWN',
                        'network_pct': 'UNKNOWN',
                        'maintenance_pct': 'UNKNOWN',
                        'legacy_worker_pct': 'UNKNOWN',
                        'unrecognized_dh_pct': 'UNKNOWN',
                    },
                    'dh_coverage': {
                        'known_families': list(DistantHorizonsClassifier.CATEGORY_PATTERNS.keys()),
                        'recognized_threads_count': 0,
                        'unrecognized_threads': [],
                        'status': 'UNKNOWN',
                        'disclaimer': (
                            "Client-side DH JVM thread CPU only. Excludes unisolated render-thread "
                            "OpenGL draw call dispatch and GPU execution cost."
                        ),
                    },
                    'workers_pct': 'UNKNOWN',
                    'critical_threads': thread_snap.get('critical_threads', {})
                },
                'frames': self.frame_worker.get_snapshot(),
                'is_spike': False
            }
            return first_sample

        dt = max(0.0001, t_mono - self.last_sample_mono)
        self.seq += 1

        # 1. System Overall CPU calculation
        sys_busy_delta = (
            (curr_sys_times.user - self.last_sys_times.user) +
            (curr_sys_times.system - self.last_sys_times.system) +
            getattr(curr_sys_times, 'interrupt', 0.0) - getattr(self.last_sys_times, 'interrupt', 0.0) +
            getattr(curr_sys_times, 'dpc', 0.0) - getattr(self.last_sys_times, 'dpc', 0.0)
        )
        sys_idle_delta = curr_sys_times.idle - self.last_sys_times.idle
        sys_total_delta = sys_busy_delta + sys_idle_delta

        if sys_total_delta > 0:
            if sys_busy_delta <= 0:
                sys_cpu_overall = 0.0
                sys_quality = 'VALID_ZERO'
            else:
                sys_cpu_overall = round(min(100.0, max(0.0, (sys_busy_delta / sys_total_delta) * 100.0)), 1)
                sys_quality = 'VALID'
        else:
            sys_cpu_overall = None
            sys_quality = 'FAILED'

        # 2. Per-core CPU calculation
        per_core = []
        per_core_quality = []
        for c_prev, c_curr in zip(self.last_percpu_times, curr_percpu_times):
            c_busy = (
                (c_curr.user - c_prev.user) +
                (c_curr.system - c_prev.system) +
                getattr(c_curr, 'interrupt', 0.0) - getattr(c_prev, 'interrupt', 0.0) +
                getattr(c_curr, 'dpc', 0.0) - getattr(c_prev, 'dpc', 0.0)
            )
            c_idle = c_curr.idle - c_prev.idle
            c_tot = c_busy + c_idle

            if c_tot > 0:
                if c_busy <= 0:
                    per_core.append(0.0)
                    per_core_quality.append('VALID_ZERO')
                else:
                    per_core.append(round(min(100.0, max(0.0, (c_busy / c_tot) * 100.0)), 1))
                    per_core_quality.append('VALID')
            else:
                per_core.append(None)
                per_core_quality.append('FAILED')

        p_cpus = self.topology.get('p_logical_cpus') or []
        e_cpus = self.topology.get('e_logical_cpus') or []
        if not p_cpus and not e_cpus:
            p_cpus = list(range(len(per_core)))

        p_vals = [per_core[i] for i in p_cpus if i < len(per_core) and per_core[i] is not None]
        e_vals = [per_core[i] for i in e_cpus if i < len(per_core) and per_core[i] is not None]

        p_avg = round(sum(p_vals) / len(p_vals), 1) if p_vals else 0.0
        e_avg = round(sum(e_vals) / len(e_vals), 1) if e_vals else None

        # 3. Process CPU calculation
        # Definition: ((delta user + delta system) / dt) * 100.0 (where 100% = 1 full logical core)
        try:
            proc_user_delta = curr_proc_times.user - self.last_proc_times.user
            proc_sys_delta = curr_proc_times.system - self.last_proc_times.system
            proc_busy_delta = proc_user_delta + proc_sys_delta

            if proc_busy_delta <= 0:
                proc_cpu = 0.0
                proc_quality = 'VALID_ZERO'
            else:
                proc_cpu = round((proc_busy_delta / dt) * 100.0, 1)
                proc_quality = 'VALID'
        except (TypeError, AttributeError):
            proc_cpu = 0.0
            proc_quality = 'FAILED'

        # 4. Decoupled JVM & Thread Telemetry integration
        heap_snap, thread_snap = self._get_jvm_snapshots(t_mono)
        mapped_jvm_threads = thread_snap.get('mapped_threads', {})

        threads_summary = {
            'mapping_status': thread_snap.get('mapping_status', 'UNKNOWN'),
            'total_threads': len(curr_threads),
            'verified_threads': {},
            'render_thread_pct': 'UNKNOWN',
            'server_thread_pct': 'UNKNOWN',
            'dh_workers_pct': 'UNKNOWN',
            'dh_workers_max_pct': 'UNKNOWN',
            'dh_classification': {
                'render_loader_pct': 0.0,
                'lod_builder_pct': 0.0,
                'chunk_update_pct': 0.0,
                'network_pct': 0.0,
                'maintenance_pct': 0.0,
                'legacy_worker_pct': 0.0,
                'unrecognized_dh_pct': 0.0,
            },
            'dh_coverage': {
                'known_families': list(DistantHorizonsClassifier.CATEGORY_PATTERNS.keys()),
                'recognized_threads_count': 0,
                'unrecognized_threads': [],
                'status': 'UNKNOWN',
                'disclaimer': (
                    "Client-side DH JVM thread CPU only. Excludes unisolated render-thread "
                    "OpenGL draw call dispatch and GPU execution cost."
                ),
            },
            'workers_pct': 'UNKNOWN',
            'critical_threads': thread_snap.get('critical_threads', {})
        }
        dh_worker_pcts = []
        dh_cat_pcts = {cat: [] for cat in DistantHorizonsClassifier.CATEGORY_PATTERNS.keys()}
        dh_cat_pcts['unrecognized_dh'] = []
        recognized_dh_count = 0
        unrecognized_dh_names = []
        all_worker_pcts = []

        # Rebuild thread time map from currently active threads only so terminated
        # worker threads do not accumulate or cause stale deltas upon OS TID reuse.
        has_render_thread = any(n == 'Render thread' for n in mapped_jvm_threads.values())
        primary_render_name = 'Render thread' if has_render_thread else 'Client thread'
        next_thread_times: Dict[int, Tuple[float, float]] = {}
        for th in curr_threads:
            prev = self.last_thread_times.get(th.id, (th.user_time, th.system_time))
            th_delta = (th.user_time - prev[0]) + (th.system_time - prev[1])
            th_pct = round(max(0.0, (th_delta / dt) * 100.0), 1)
            next_thread_times[th.id] = (th.user_time, th.system_time)

            th_name = mapped_jvm_threads.get(th.id)
            if th_name:
                threads_summary['verified_threads'][th_name] = th_pct
                if th_name == primary_render_name:
                    threads_summary['render_thread_pct'] = th_pct
                elif th_name == 'Server thread':
                    threads_summary['server_thread_pct'] = th_pct
                else:
                    dh_category = DistantHorizonsClassifier.classify_thread(th_name)
                    if dh_category is not None:
                        dh_worker_pcts.append(th_pct)
                        all_worker_pcts.append(th_pct)
                        dh_cat_pcts[dh_category].append(th_pct)
                        if dh_category == 'unrecognized_dh':
                            unrecognized_dh_names.append(th_name)
                        else:
                            recognized_dh_count += 1
                    elif 'Worker-' in th_name:
                        all_worker_pcts.append(th_pct)

        self.last_thread_times = next_thread_times

        # Distant Horizons Rollup & Coverage Qualification
        if dh_worker_pcts:
            threads_summary['dh_workers_pct'] = round(sum(dh_worker_pcts), 1)
            threads_summary['dh_workers_max_pct'] = round(max(dh_worker_pcts), 1)
            for cat, pcts in dh_cat_pcts.items():
                threads_summary['dh_classification'][f"{cat}_pct"] = round(sum(pcts), 1) if pcts else 0.0
            
            threads_summary['dh_coverage']['recognized_threads_count'] = recognized_dh_count
            threads_summary['dh_coverage']['unrecognized_threads'] = sorted(list(set(unrecognized_dh_names)))
            if unrecognized_dh_names:
                threads_summary['dh_coverage']['status'] = 'PARTIAL_UNRECOGNIZED_THREADS'
            else:
                threads_summary['dh_coverage']['status'] = 'COMPLETE_KNOWN_FAMILIES'
        elif thread_snap.get('mapping_status') in ('VERIFIED', 'PARTIAL', 'STALE'):
            # If thread mapping is active but no DH threads were observed, report 0.0%
            threads_summary['dh_workers_pct'] = 0.0
            threads_summary['dh_workers_max_pct'] = 0.0
            threads_summary['dh_coverage']['status'] = 'NO_DH_THREADS_PRESENT'
        else:
            threads_summary['dh_coverage']['status'] = 'UNMAPPED'

        if all_worker_pcts:
            threads_summary['workers_pct'] = round(sum(all_worker_pcts) / len(all_worker_pcts), 1)

        # Update persistent baseline references
        self.last_sys_times = curr_sys_times
        self.last_percpu_times = curr_percpu_times
        self.last_proc_times = curr_proc_times
        self.last_sample_mono = t_mono

        # GPU and JVM state from background workers / cache
        gpu_metrics = self.gpu_sampler.get_metrics()

        sample_data = {
            'seq': self.seq,
            'pid': self.pid,
            'interval_s': round(dt, 4),
            't_mono': round(t_mono, 4),
            'timestamp': t_wall,
            'time_str': wall_str,
            'alive': True,
            'quality': {
                'cpu': sys_quality,
                'process': proc_quality,
                'per_core': per_core_quality,
                'jvm_heap': heap_snap.get('status', 'UNKNOWN'),
                'jvm_threads': thread_snap.get('mapping_status', 'UNKNOWN'),
                'gpu': gpu_metrics.get('status', 'UNKNOWN')
            },
            'sys_cpu_overall': sys_cpu_overall,
            'per_core': per_core,
            'p_cores_avg': p_avg,
            'e_cores_avg': e_avg,
            'sys_mem_pct': vmem.percent,
            'sys_mem_used_gb': round((vmem.total - vmem.available) / (1024**3), 2),
            'sys_mem_total_gb': round(vmem.total / (1024**3), 2),
            'mc_cpu_pct': proc_cpu,
            'mc_rss_mb': proc_mem_mb,
            'gpu': gpu_metrics,
            'heap': heap_snap,
            'threads': threads_summary
        }

        # Record in temporal correlator for frame-time anomaly correlation
        self.temporal_correlator.record_telemetry_snapshot(sample_data)
        sample_data['frames'] = self.frame_worker.get_snapshot()

        # Analyze limiting factor
        analysis = DiagnosticAnalyzer.analyze_bottleneck(sample_data)
        sample_data['diagnostic'] = analysis
        sample_data['is_spike'] = False

        return sample_data

    def sample(self) -> Dict[str, Any]:
        """
        Thread-safe snapshot retrieval for GUI and external consumers.
        Does NOT execute heavy work; returns the latest sample emitted by the worker.
        """
        if not self.check_alive():
            self.is_running = False
            return {'alive': False}

        with self._latest_sample_lock:
            if self._latest_sample is not None:
                return self._latest_sample

        # Fallback if called before worker's first tick completes
        core_count = max(1, (getattr(self, 'topology', None) or {}).get('total_logical') or os.cpu_count() or 1)
        return {
            'alive': True,
            'timestamp': time.time(),
            'time_str': datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3],
            'sys_cpu_overall': 0.0,
            'per_core': [0.0] * core_count,
            'p_cores_avg': 0.0,
            'e_cores_avg': 0.0,
            'sys_mem_pct': 0.0,
            'sys_mem_used_gb': 0.0,
            'sys_mem_total_gb': 0.0,
            'mc_cpu_pct': 0.0,
            'mc_rss_mb': 0.0,
            'gpu': self.gpu_sampler.get_metrics(),
            'heap': {
                'heap_used_mb': None,
                'heap_committed_mb': None,
                'heap_max_mb': None,
                'used_mb': None,
                'total_mb': None,
                'status': 'UNAVAILABLE'
            },
            'threads': {'render_thread_pct': 'UNKNOWN', 'server_thread_pct': 'UNKNOWN', 'workers_pct': 'UNKNOWN', 'total_threads': 0, 'verified_threads': {}},
            'frames': self.frame_worker.get_snapshot(),
            'diagnostic': {'factor': 'CALIBRATING...', 'confidence': 'UNKNOWN', 'bar_pct': 10, 'evidence': [], 'sources': 'Collector Baseline'},
            'is_spike': False
        }


# ==============================================================================
# PHASE 4: MOD & SHADER INVENTORY / ATTRIBUTION FOUNDATION
# ==============================================================================

class ModInstallStatus(Enum):
    INSTALLED = "INSTALLED"
    NOT_FOUND = "NOT_FOUND"
    CORRUPT_METADATA = "CORRUPT_METADATA"


class ModRuntimeStatus(Enum):
    CONFIRMED_LOADED = "CONFIRMED_LOADED"
    UNVERIFIED_LOADED = "UNVERIFIED_LOADED"


class ModAttributionStatus(Enum):
    IDENTIFIED_WORKERS = "IDENTIFIED_WORKERS"  # e.g., Distant Horizons named worker threads
    EMBEDDED_UNAVAILABLE = "EMBEDDED_UNAVAILABLE"  # e.g., Sodium, Iris, ImmediatelyFast
    STATIC_METADATA_ONLY = "STATIC_METADATA_ONLY"  # e.g., Library/Utility mods with no isolated threads
    UNAVAILABLE = "UNAVAILABLE"


class ModRole(Enum):
    RENDERING_SHADERS = "Rendering / Shaders"
    LOD_ENGINE = "LOD / Distant Meshing"
    OPTIMIZATION = "Core Optimization"
    WORLDGEN_TERRAIN = "World Generation / Terrain"
    UI_HUD = "UI / HUD / Minimap"
    AUDIO_IMMERSION = "Audio / Immersion"
    LIBRARY_API = "Library / Framework / API"
    GENERAL_UTILITY = "General Utility / Gameplay"


@dataclass
class ModMetadata:
    mod_id: str
    name: str
    version: str
    filename: str
    file_path: str
    install_status: ModInstallStatus
    runtime_status: ModRuntimeStatus
    role: ModRole
    attribution_status: ModAttributionStatus
    attribution_rationale: str
    dependencies: List[str] = field(default_factory=list)
    raw_metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d['install_status'] = self.install_status.value
        d['runtime_status'] = self.runtime_status.value
        d['role'] = self.role.value
        d['attribution_status'] = self.attribution_status.value
        return d


class ModDiscoveryEngine:
    """
    Discovers installed mods via read-only inspection of mods/*.jar archives.
    Extracts fabric.mod.json metadata without modifying disk or launching Minecraft.
    Maintains strict attribution boundaries: distinguishes between static discovery,
    identified worker thread telemetry (e.g. Distant Horizons), and embedded mods
    whose isolated performance is UNAVAILABLE externally.
    """

    KNOWN_ROLES = {
        # Rendering & Shaders
        "iris": (ModRole.RENDERING_SHADERS, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Executes within render thread and OpenGL pipeline; requires GL_TIME_ELAPSED queries"),
        "oculus": (ModRole.RENDERING_SHADERS, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Forge/NeoForge Iris shader port; executes within render thread and OpenGL pipeline"),
        "sodium": (ModRole.OPTIMIZATION, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Executes within render thread and chunk meshing; requires bytecode sampling"),
        "embeddium": (ModRole.OPTIMIZATION, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Forge/NeoForge Sodium port; executes within render thread and chunk meshing"),
        "rubidium": (ModRole.OPTIMIZATION, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Forge Sodium port; executes within render thread and chunk meshing"),
        "radium": (ModRole.OPTIMIZATION, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Forge/NeoForge Lithium port; server/tick logic optimization"),
        "canary": (ModRole.OPTIMIZATION, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Forge/NeoForge Lithium port; server/tick logic optimization"),
        "starlight": (ModRole.OPTIMIZATION, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Lighting engine optimization; bytecode level"),
        "immediatelyfast": (ModRole.OPTIMIZATION, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "In-process immediate mode batch rendering; requires bytecode sampling"),
        "indium": (ModRole.RENDERING_SHADERS, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Sodium FRAPI implementation; integrated in render thread"),
        "sodium-extra": (ModRole.OPTIMIZATION, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Sodium visual configuration toggles"),
        "reeses-sodium-options": (ModRole.UI_HUD, ModAttributionStatus.STATIC_METADATA_ONLY, "GUI replacement for Sodium settings"),
        "cull-less-leaves": (ModRole.OPTIMIZATION, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Leaf culling optimization; bytecode level"),
        "entityculling": (ModRole.OPTIMIZATION, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Async raytraced entity culling; integrated in client logic"),
        "ferritecore": (ModRole.OPTIMIZATION, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "JVM memory footprint reduction; bytecode level"),
        "modernfix": (ModRole.OPTIMIZATION, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Memory & launch optimization; bytecode level"),
        "krypton": (ModRole.OPTIMIZATION, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Netty packet pipeline optimization"),
        "lithium": (ModRole.OPTIMIZATION, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Server physics/chunk logic optimization"),
        "memoryleakfix": (ModRole.OPTIMIZATION, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Bytecode leak mitigation"),
        "noisium": (ModRole.OPTIMIZATION, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Worldgen math optimizations"),

        # LOD Engine
        "distanthorizons": (ModRole.LOD_ENGINE, ModAttributionStatus.IDENTIFIED_WORKERS, "Client-side DH JVM worker thread CPU only; total DH cost includes unisolated render thread draw dispatch and GPU execution"),

        # UI & HUD
        "journeymap": (ModRole.UI_HUD, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Minimap tile processing & overlay rendering; requires bytecode sampling"),
        "appleskin": (ModRole.UI_HUD, ModAttributionStatus.STATIC_METADATA_ONLY, "HUD food/saturation overlay"),
        "modmenu": (ModRole.UI_HUD, ModAttributionStatus.STATIC_METADATA_ONLY, "Mod list GUI"),
        "raised": (ModRole.UI_HUD, ModAttributionStatus.STATIC_METADATA_ONLY, "HUD positioning tweaks"),
        "chat_heads": (ModRole.UI_HUD, ModAttributionStatus.STATIC_METADATA_ONLY, "Chat player head icons"),

        # WorldGen
        "terralith": (ModRole.WORLDGEN_TERRAIN, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Overworld generation datapack/mod; active during chunk generation"),
        "amplified_nether": (ModRole.WORLDGEN_TERRAIN, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Nether worldgen datapack/mod"),
        "nullscape": (ModRole.WORLDGEN_TERRAIN, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "End worldgen datapack/mod"),

        # Audio
        "ambientsounds": (ModRole.AUDIO_IMMERSION, ModAttributionStatus.STATIC_METADATA_ONLY, "Client audio triggers"),
        "sound_physics_remastered": (ModRole.AUDIO_IMMERSION, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Audio reverberation/occlusion calculation"),
        "presencefootsteps": (ModRole.AUDIO_IMMERSION, ModAttributionStatus.STATIC_METADATA_ONLY, "Footstep acoustics engine"),

        # Profiling
        "spark": (ModRole.LIBRARY_API, ModAttributionStatus.STATIC_METADATA_ONLY, "Internal bytecode sampler. Spark is installed and can be triggered via '/spark' in-game")
    }

    @classmethod
    def discover_installed_mods(cls, mods_dir: str) -> List[ModMetadata]:
        """
        Scans mods_dir for .jar files, reads fabric.mod.json safely via zipfile.
        Never modifies any file on disk.
        """
        results: List[ModMetadata] = []
        if not os.path.isdir(mods_dir):
            return results

        try:
            entries = sorted(os.listdir(mods_dir))
        except Exception:
            return results

        for fname in entries:
            if not fname.lower().endswith(".jar"):
                continue

            fpath = os.path.join(mods_dir, fname)
            metadata = cls._parse_jar_metadata(fpath)
            results.append(metadata)

        return results

    @classmethod
    def _parse_jar_metadata(cls, jar_path: str) -> ModMetadata:
        fname = os.path.basename(jar_path)
        base_name_clean = fname[:-4]

        if not os.path.isfile(jar_path):
            return ModMetadata(
                mod_id=base_name_clean,
                name=base_name_clean,
                version="UNKNOWN",
                filename=fname,
                file_path=jar_path,
                install_status=ModInstallStatus.NOT_FOUND,
                runtime_status=ModRuntimeStatus.UNVERIFIED_LOADED,
                role=ModRole.GENERAL_UTILITY,
                attribution_status=ModAttributionStatus.UNAVAILABLE,
                attribution_rationale="File does not exist on disk"
            )

        try:
            with zipfile.ZipFile(jar_path, 'r') as zf:
                namelist = zf.namelist()
                parsed_manifest: Optional[Tuple[str, str, str, List[str], Dict[str, Any]]] = None
                if 'fabric.mod.json' in namelist:
                    data = json.loads(zf.read('fabric.mod.json').decode('utf-8', errors='ignore'))
                    mod_id = data.get('id', base_name_clean)
                    parsed_manifest = (
                        mod_id,
                        data.get('name', mod_id),
                        str(data.get('version', 'UNKNOWN')),
                        list(data.get('depends', {}).keys()) if isinstance(data.get('depends'), dict) else [],
                        {
                            'loader': 'fabric',
                            'description': data.get('description', ''),
                            'environment': data.get('environment', '*'),
                            'entrypoints': list(data.get('entrypoints', {}).keys()) if isinstance(data.get('entrypoints'), dict) else [],
                        },
                    )
                elif 'quilt.mod.json' in namelist:
                    data = json.loads(zf.read('quilt.mod.json').decode('utf-8', errors='ignore'))
                    ql = data.get('quilt_loader', {}) if isinstance(data, dict) else {}
                    qmeta = ql.get('metadata', {}) if isinstance(ql, dict) else {}
                    mod_id = ql.get('id', base_name_clean)
                    raw_deps = ql.get('depends', [])
                    deps = [d.get('id') if isinstance(d, dict) else str(d) for d in raw_deps] if isinstance(raw_deps, list) else []
                    parsed_manifest = (
                        mod_id,
                        qmeta.get('name', mod_id),
                        str(ql.get('version', 'UNKNOWN')),
                        deps,
                        {'loader': 'quilt', 'description': qmeta.get('description', '')},
                    )
                elif 'META-INF/neoforge.mods.toml' in namelist or 'META-INF/mods.toml' in namelist:
                    toml_entry = 'META-INF/neoforge.mods.toml' if 'META-INF/neoforge.mods.toml' in namelist else 'META-INF/mods.toml'
                    loader_kind = 'neoforge' if 'neoforge' in toml_entry else 'forge'
                    raw_text = zf.read(toml_entry).decode('utf-8', errors='ignore')
                    tdata = tomllib.loads(raw_text)
                    mods_list = tdata.get('mods') or []
                    first_mod = mods_list[0] if mods_list and isinstance(mods_list[0], dict) else {}
                    mod_id = str(first_mod.get('modId') or base_name_clean)
                    name = str(first_mod.get('displayName') or mod_id)
                    version = str(first_mod.get('version') or 'UNSPECIFIED')
                    if version == '${file.jarVersion}':
                        version = base_name_clean
                    dep_map = tdata.get('dependencies') or {}
                    dep_items = dep_map.get(mod_id, []) if isinstance(dep_map, dict) else []
                    depends = [str(d.get('modId')) for d in dep_items if isinstance(d, dict) and d.get('modId')]
                    parsed_manifest = (
                        mod_id,
                        name,
                        version,
                        depends,
                        {
                            'loader': loader_kind,
                            'description': str(first_mod.get('description', '')),
                        },
                    )
                if parsed_manifest is not None:
                    mod_id, name, version, depends, raw_meta = parsed_manifest
                    role, attr_status, rationale = cls._classify_mod(mod_id, name, depends)
                    return ModMetadata(
                        mod_id=mod_id,
                        name=name,
                        version=version,
                        filename=fname,
                        file_path=jar_path,
                        install_status=ModInstallStatus.INSTALLED,
                        runtime_status=ModRuntimeStatus.UNVERIFIED_LOADED,
                        role=role,
                        attribution_status=attr_status,
                        attribution_rationale=rationale,
                        dependencies=depends,
                        raw_metadata=raw_meta,
                    )
                # Unknown mod loader or metadata-missing JAR
                role, attr_status, rationale = cls._classify_mod(base_name_clean.lower(), base_name_clean, [])
                return ModMetadata(
                    mod_id=base_name_clean,
                    name=base_name_clean,
                    version="UNSPECIFIED",
                    filename=fname,
                    file_path=jar_path,
                    install_status=ModInstallStatus.CORRUPT_METADATA,
                    runtime_status=ModRuntimeStatus.UNVERIFIED_LOADED,
                    role=role,
                    attribution_status=ModAttributionStatus.UNAVAILABLE,
                    attribution_rationale="No fabric.mod.json, quilt.mod.json, or mods.toml manifest found in JAR",
                )
        except Exception as e:
            return ModMetadata(
                mod_id=base_name_clean,
                name=base_name_clean,
                version="ERROR",
                filename=fname,
                file_path=jar_path,
                install_status=ModInstallStatus.CORRUPT_METADATA,
                runtime_status=ModRuntimeStatus.UNVERIFIED_LOADED,
                role=ModRole.GENERAL_UTILITY,
                attribution_status=ModAttributionStatus.UNAVAILABLE,
                attribution_rationale=f"Failed to read ZIP manifest: {type(e).__name__}: {e}"
            )

    @classmethod
    def _classify_mod(cls, mod_id: str, name: str, depends: List[str]) -> Tuple[ModRole, ModAttributionStatus, str]:
        mod_key = mod_id.lower().replace("-", "").replace("_", "")
        for known_key, (role, attr, rat) in cls.KNOWN_ROLES.items():
            if known_key.replace("-", "").replace("_", "") == mod_key:
                return role, attr, rat

        # Heuristics based on ID keywords
        if any(k in mod_key for k in ["fabricapi", "library", "lib", "clothconfig", "architectury", "cardinal", "yacl"]):
            return ModRole.LIBRARY_API, ModAttributionStatus.STATIC_METADATA_ONLY, "Shared library / API dependency"
        if any(k in mod_key for k in ["sodium", "iris", "cull", "fast"]):
            return ModRole.OPTIMIZATION, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "Embedded rendering optimization; requires bytecode profiler"
        if any(k in mod_key for k in ["sound", "audio", "voice"]):
            return ModRole.AUDIO_IMMERSION, ModAttributionStatus.STATIC_METADATA_ONLY, "Audio subsystem mod"
        if any(k in mod_key for k in ["hud", "gui", "menu", "map"]):
            return ModRole.UI_HUD, ModAttributionStatus.EMBEDDED_UNAVAILABLE, "UI / HUD component"

        return ModRole.GENERAL_UTILITY, ModAttributionStatus.STATIC_METADATA_ONLY, "General gameplay/utility mod with no standalone threads"


class ShaderpackStatus(Enum):
    ACTIVE_CONFIRMED = "ACTIVE_CONFIRMED"
    ACTIVE_UNKNOWN = "ACTIVE_UNKNOWN"
    INACTIVE = "INACTIVE"
    UNCONFIGURED = "UNCONFIGURED"


@dataclass
class ShaderpackMetadata:
    name: str
    filename: str
    file_path: str
    status: ShaderpackStatus
    is_zip: bool
    config_options: Dict[str, str] = field(default_factory=dict)
    attribution_status: str = "UNAVAILABLE"
    attribution_rationale: str = "Per-pass GPU timing and shader impact require OpenGL GL_TIME_ELAPSED queries; unavailable externally"

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d['status'] = self.status.value
        return d


class ShaderDiscoveryEngine:
    """
    Discovers shaderpacks via read-only inspection of shaderpacks/ directory
    and read-only inspection of config/iris.properties (or similar Iris config).
    Exposes discovered shader configuration separately from performance.
    Explicitly reports per-pass timing as UNAVAILABLE.
    """

    @classmethod
    def discover_shaders(cls, instance_minecraft_dir: str) -> Dict[str, Any]:
        """
        Discovers active shaderpack and available shaderpacks in instance_minecraft_dir.
        Returns a dict containing active shader info, pack inventory, and measurement boundaries.
        """
        shaderpacks_dir = os.path.join(instance_minecraft_dir, "shaderpacks")
        iris_props_path = os.path.join(instance_minecraft_dir, "config", "iris.properties")
        oculus_props_path = os.path.join(instance_minecraft_dir, "config", "oculus.properties")
        optifine_props_path = os.path.join(instance_minecraft_dir, "optionsshaders.txt")

        # 1. Read Iris / Oculus / OptiFine shader properties (Read-Only)
        active_pack_name: Optional[str] = None
        shaders_enabled: bool = False
        config_status = "NO_CONFIG"
        shader_loader: Optional[str] = None

        prop_candidates = [
            ("iris", iris_props_path),
            ("oculus", oculus_props_path),
            ("optifine", optifine_props_path),
        ]
        for loader_name, cfg_path in prop_candidates:
            if os.path.isfile(cfg_path):
                shader_loader = loader_name
                try:
                    with open(cfg_path, 'r', encoding='utf-8', errors='ignore') as f:
                        for line in f:
                            line = line.strip()
                            if line.startswith("#") or "=" not in line:
                                continue
                            k, v = line.split("=", 1)
                            k_low = k.strip().lower()
                            v = v.strip()
                            if k_low == "shaderpack":
                                active_pack_name = v
                            elif k_low == "enableshaders":
                                shaders_enabled = (v.lower() == "true")
                    if loader_name == "optifine":
                        shaders_enabled = bool(
                            active_pack_name
                            and active_pack_name.lower() not in ("off", "(internal)", "none")
                        )
                    config_status = "CONFIG_READ"
                except Exception as e:
                    config_status = f"CONFIG_ERROR: {e}"
                break

        # 2. Inspect shaderpacks/ directory
        packs: List[ShaderpackMetadata] = []
        if os.path.isdir(shaderpacks_dir):
            try:
                entries = sorted(os.listdir(shaderpacks_dir))
                for entry in entries:
                    if entry.endswith(".txt"):
                        continue  # Skip helper/readme text files
                    epath = os.path.join(shaderpacks_dir, entry)
                    is_zip = entry.lower().endswith(".zip")
                    is_dir = os.path.isdir(epath)
                    if not (is_zip or is_dir):
                        continue

                    # Determine status
                    if shaders_enabled and active_pack_name == entry:
                        st = ShaderpackStatus.ACTIVE_CONFIRMED
                    elif not shaders_enabled and active_pack_name == entry:
                        st = ShaderpackStatus.INACTIVE
                    elif active_pack_name is None:
                        st = ShaderpackStatus.ACTIVE_UNKNOWN
                    else:
                        st = ShaderpackStatus.INACTIVE

                    # Inspect configuration properties inside pack if zip
                    options = {}
                    if is_zip and os.path.isfile(epath):
                        try:
                            with zipfile.ZipFile(epath, 'r') as zf:
                                for member in zf.namelist():
                                    if member.endswith("shaders.properties") or member.endswith("block.properties"):
                                        options['manifest_found'] = member
                                        break
                        except Exception:
                            pass

                    packs.append(ShaderpackMetadata(
                        name=entry,
                        filename=entry,
                        file_path=epath,
                        status=st,
                        is_zip=is_zip,
                        config_options=options
                    ))
            except Exception:
                pass

        active_shader_config: Dict[str, Any] = {}
        if shaders_enabled and active_pack_name:
            pack_cfg_path = os.path.join(shaderpacks_dir, f"{active_pack_name}.txt")
            if os.path.isfile(pack_cfg_path):
                try:
                    with open(pack_cfg_path, 'r', encoding='utf-8', errors='ignore') as f:
                        for line in f:
                            line = line.strip()
                            if not line or line.startswith("#") or "=" not in line:
                                continue
                            k, v = line.split("=", 1)
                            k, v = k.strip(), v.strip()
                            if v.lower() == 'true':
                                active_shader_config[k] = True
                            elif v.lower() == 'false':
                                active_shader_config[k] = False
                            else:
                                active_shader_config[k] = v
                except Exception:
                    pass

        return {
            'active_shaderpack': active_pack_name if shaders_enabled else "(Disabled / Internal)",
            'shaders_enabled': shaders_enabled,
            'config_status': config_status,
            'shader_loader': shader_loader,
            'active_shader_config': active_shader_config,
            'shaderpacks_count': len(packs),
            'shaderpacks': [p.to_dict() for p in packs],
            'performance_attribution': {
                'per_pass_timing': 'UNAVAILABLE',
                'shader_total_gpu_pct': 'UNAVAILABLE',
                'rationale': (
                    "Shader pass attribution requires OpenGL timer queries (GL_TIME_ELAPSED) "
                    "inserted into the Iris render pipeline. An external profiler cannot divide "
                    "monolithic GPU engine utilization among individual shader passes without "
                    "modifying game binaries."
                )
            }
        }


class InstanceConfigInspector:
    """
    Read-only extractor for relevant client configuration files (`options.txt`,
    `config/paramax.json`, `config/DistantHorizons.toml`, Sodium/Embeddium,
    Iris/Oculus, ImmediatelyFast, EntityCulling, Lithium/Radium) so session
    metadata and Autonomous/IssueCandidate analysis see real user settings.
    """
    TRACKED_OPTIONS = {
        'fullscreen', 'enableVsync', 'vsync', 'syncChunkWrites', 'renderDistance',
        'simulationDistance', 'maxFps', 'enableFpsLimit', 'overrideWidth',
        'overrideHeight', 'graphicsMode', 'biomeBlendRadius', 'entityDistanceScaling',
        'guiScale', 'mipmapLevels', 'particles', 'ao', 'renderClouds', 'chunkBuilderMode',
    }
    _DH_WANTED_KEYS = {
        'cpuLoad', 'lodChunkRenderDistanceRadius', 'enableLodGeneration',
        'distantGeneratorMode', 'enableDistantGeneration', 'verticalQuality',
        'horizontalQuality', 'transparency', 'lodDropoff',
        'maxGenerationRequestDistance', 'cpuThreadCount', 'numberOfThreads',
        'numberOfChunkBuilderThreads', 'numberOfWorldGenerationThreads', 'enableLodRender',
        'threadRunTimeRatio', 'maxHorizontalResolution', 'vanillaFadeMode',
        'lodBiomeBlending', 'enableSsao', 'enableAntiAliasing',
    }

    @staticmethod
    def _read_json_if_small(path: str, max_bytes: int = 65536) -> Optional[Dict[str, Any]]:
        if not os.path.isfile(path):
            return None
        try:
            if os.path.getsize(path) > max_bytes:
                return None
            with open(path, 'r', encoding='utf-8', errors='ignore') as f:
                data = json.load(f)
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    @staticmethod
    def _read_properties_file(path: str, max_bytes: int = 32768) -> Dict[str, Any]:
        props: Dict[str, Any] = {}
        if not os.path.isfile(path):
            return props
        try:
            if os.path.getsize(path) > max_bytes:
                return props
            with open(path, 'r', encoding='utf-8', errors='ignore') as f:
                for line in f:
                    s = line.strip()
                    if not s or s.startswith("#") or s.startswith("!") or "=" not in s:
                        continue
                    k, v = s.split("=", 1)
                    k, v = k.strip(), v.strip()
                    if v.lower() == 'true':
                        props[k] = True
                    elif v.lower() == 'false':
                        props[k] = False
                    else:
                        props[k] = v
        except Exception:
            pass
        return props

    @classmethod
    def _extract_wanted_toml_keys(cls, obj: Any, out: Dict[str, Any]) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k in cls._DH_WANTED_KEYS and not isinstance(v, (dict, list)):
                    out[k] = v
                elif isinstance(v, dict):
                    cls._extract_wanted_toml_keys(v, out)

    @classmethod
    def inspect(cls, instance_minecraft_dir: Optional[str]) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            'game_options': {},
            'mod_configs': {},
            'resolution': None,
        }
        if not instance_minecraft_dir or not os.path.isdir(instance_minecraft_dir):
            return result

        # 1. Read options.txt (read-only)
        options_path = os.path.join(instance_minecraft_dir, "options.txt")
        if os.path.isfile(options_path):
            try:
                opts: Dict[str, str] = {}
                with open(options_path, 'r', encoding='utf-8', errors='ignore') as f:
                    for line in f:
                        line = line.strip()
                        if ":" not in line or line.startswith("#"):
                            continue
                        k, v = line.split(":", 1)
                        k = k.strip()
                        if k in cls.TRACKED_OPTIONS:
                            opts[k] = v.strip()
                result['game_options'] = opts
                ow = opts.get('overrideWidth', '0')
                oh = opts.get('overrideHeight', '0')
                if ow.isdigit() and oh.isdigit() and int(ow) > 0 and int(oh) > 0:
                    result['resolution'] = f"{int(ow)}x{int(oh)}"
            except Exception:
                pass

        cfg_dir = os.path.join(instance_minecraft_dir, "config")

        # 2. Read config/paramax.json if present (read-only)
        p_cfg = cls._read_json_if_small(os.path.join(cfg_dir, "paramax.json"))
        if p_cfg:
            result['mod_configs']['paramax'] = p_cfg

        # 3. Read key DistantHorizons.toml fields if present (read-only)
        for dh_rel in (
            "DistantHorizons.toml",
            os.path.join("Distant_Horizons_server_data", "DistantHorizons.toml"),
            "distanthorizons-client.toml",
        ):
            dh_path = os.path.join(cfg_dir, dh_rel)
            if os.path.isfile(dh_path):
                dh_cfg: Dict[str, Any] = {}
                try:
                    with open(dh_path, 'rb') as f:
                        tdata = tomllib.load(f)
                    cls._extract_wanted_toml_keys(tdata, dh_cfg)
                except Exception:
                    try:
                        with open(dh_path, 'r', encoding='utf-8', errors='ignore') as f:
                            for line in f:
                                s = line.strip()
                                if not s or s.startswith("#") or "=" not in s:
                                    continue
                                k, v = s.split("=", 1)
                                k = k.strip()
                                if k in cls._DH_WANTED_KEYS:
                                    dh_cfg[k] = v.strip().strip('"').strip("'")
                    except Exception:
                        pass
                if dh_cfg:
                    result['mod_configs']['distant_horizons'] = dh_cfg
                    break

        # 4. Read Sodium / Embeddium / Sodium-Extra / ImmediatelyFast / EntityCulling JSON configs
        for key_name, fname in (
            ('sodium', 'sodium-options.json'),
            ('embeddium', 'embeddium-options.json'),
            ('sodium_extra', 'sodium-extra-options.json'),
            ('immediatelyfast', 'immediatelyfast.json'),
            ('entityculling', 'entityculling.json'),
            ('super_resolution', 'super_resolution.json'),
        ):
            jdata = cls._read_json_if_small(os.path.join(cfg_dir, fname))
            if jdata:
                result['mod_configs'][key_name] = jdata
        sr_toml = os.path.join(cfg_dir, 'super_resolution', 'config.toml')
        if 'super_resolution' not in result['mod_configs'] and os.path.isfile(sr_toml):
            try:
                with open(sr_toml, 'rb') as stf:
                    result['mod_configs']['super_resolution'] = tomllib.load(stf)
            except Exception:
                pass

        # 5. Read Iris / Oculus / Lithium / Radium properties
        for key_name, fname in (
            ('iris', 'iris.properties'),
            ('oculus', 'oculus.properties'),
            ('lithium', 'lithium.properties'),
            ('radium', 'radium.properties'),
        ):
            pdata = cls._read_properties_file(os.path.join(cfg_dir, fname))
            if pdata:
                result['mod_configs'][key_name] = pdata

        # 6. Stamp active shader override settings & PBR resource-pack state (0 ns in-game, read once at capture start)
        try:
            iris_cfg = result['mod_configs'].get('iris') or {}
            active_sp = iris_cfg.get('shaderPack')
            if active_sp:
                sp_txt = os.path.join(instance_minecraft_dir, "shaderpacks", f"{active_sp}.txt")
                if os.path.isfile(sp_txt):
                    sp_overrides = cls._read_properties_file(sp_txt)
                    if sp_overrides:
                        result['mod_configs']['shader_overrides'] = sp_overrides
        except Exception:
            pass
        try:
            opts_path = os.path.join(instance_minecraft_dir, "options.txt")
            if os.path.isfile(opts_path):
                with open(opts_path, 'r', encoding='utf-8', errors='replace') as of:
                    for ln in of:
                        if ln.startswith("resourcePacks:"):
                            rp_val = ln.split(":", 1)[1].strip()
                            has_pbr = any(tok in rp_val.lower() for tok in ("spbr", "vanilla mashup", "pbr", "patrix", "avpbr"))
                            result['mod_configs']['resource_packs_summary'] = {
                                'pbr_pack_detected': has_pbr,
                                'selected_count': rp_val.count(",") + (1 if rp_val not in ("", "[]") else 0),
                            }
                            break
        except Exception:
            pass

        return result


# ==============================================================================
# SHADER A/B EXPERIMENT DATA MODEL (SCHEMA ONLY)
# ==============================================================================

@dataclass
class ShaderABTrial:
    trial_id: str
    condition_name: str  # e.g., "Bliss_Baseline", "Bliss_ShadowDistance_4", "No_Shaders"
    shaderpack_name: str
    shaders_enabled: bool
    configuration_overrides: Dict[str, Any]
    duration_seconds: float
    start_timestamp: float
    end_timestamp: float
    # Telemetry snapshot summaries
    mean_fps: Optional[float] = None  # UNAVAILABLE unless in-process frame timer integrated
    mean_gpu_3d_pct: Optional[float] = None
    mean_gpu_engine_sum_pct: Optional[float] = None
    mean_dedicated_mem_mb: Optional[float] = None
    mean_cpu_pct: Optional[float] = None
    mean_render_thread_pct: Optional[float] = None
    mean_dh_worker_pct: Optional[float] = None
    provenance_status: str = "EXTERNAL_TELEMETRY"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ShaderABExperimentMatrix:
    experiment_id: str
    created_at: str
    description: str
    target_instance: str
    baseline_condition: str
    trials: List[ShaderABTrial] = field(default_factory=list)
    schema_version: str = "1.0.0"

    def to_dict(self) -> Dict[str, Any]:
        return {
            'experiment_id': self.experiment_id,
            'created_at': self.created_at,
            'description': self.description,
            'target_instance': self.target_instance,
            'baseline_condition': self.baseline_condition,
            'schema_version': self.schema_version,
            'trials': [t.to_dict() for t in self.trials]
        }


# ==============================================================================
# PHASE 5: FRAME-TIME TELEMETRY & PERFORMANCE CORRELATION FOUNDATION
# ==============================================================================

class FrameQuality(Enum):
    VALID = "VALID"
    VALID_ZERO = "VALID_ZERO"
    STALE = "STALE"
    FAILED = "FAILED"
    UNAVAILABLE = "UNAVAILABLE"
    UNKNOWN = "UNKNOWN"
    DUPLICATE = "DUPLICATE"
    OUT_OF_ORDER = "OUT_OF_ORDER"


class StutterType(Enum):
    ABSOLUTE_THRESHOLD = "ABSOLUTE_THRESHOLD"
    RELATIVE_SPIKE = "RELATIVE_SPIKE"
    TAIL_DEGRADATION = "TAIL_DEGRADATION"


class StutterCorrelationCategory(Enum):
    CPU_CORRELATED = "CPU_CORRELATED"
    GPU_CORRELATED = "GPU_CORRELATED"
    JVM_CORRELATED = "JVM_CORRELATED"
    MULTI_SUBSYSTEM_CONFOUNDED = "MULTI_SUBSYSTEM_CONFOUNDED"
    UNKNOWN = "UNKNOWN"


class TelemetryCoverageStatus(Enum):
    NONE = "NONE"
    PARTIAL = "PARTIAL"
    ADEQUATE = "ADEQUATE"


@dataclass
class SubsystemCoverage:
    status: TelemetryCoverageStatus
    sample_count: int
    nearest_offset_ms: Optional[float] = None
    telemetry_status: str = "UNKNOWN"

    def to_dict(self) -> Dict[str, Any]:
        return {
            'status': self.status.value,
            'sample_count': self.sample_count,
            'nearest_offset_ms': self.nearest_offset_ms,
            'telemetry_status': self.telemetry_status
        }


@dataclass
class FrameTimeSample:
    """
    Represents an individual presented/displayed frame interval.
    Canonical schema preserving essential presentation fields.
    """
    timestamp: float
    frame_time_ms: Optional[float]
    source: str
    quality: FrameQuality
    sequence_id: int = 0
    target_process_pid: Optional[int] = None
    present_mode: Optional[str] = None
    cpu_start_time_ms: Optional[float] = None
    time_in_ms: Optional[float] = None
    ms_in_present_api: Optional[float] = None
    raw: Dict[str, Any] = field(default_factory=dict)
    context: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        d = {
            'timestamp': self.timestamp,
            'frame_time_ms': self.frame_time_ms,
            'source': self.source,
            'quality': self.quality.value,
            'sequence_id': self.sequence_id,
            'target_process_pid': self.target_process_pid,
            'present_mode': self.present_mode,
            'cpu_start_time_ms': self.cpu_start_time_ms,
            'time_in_ms': self.time_in_ms,
            'ms_in_present_api': self.ms_in_present_api,
            'raw': self.raw
        }
        if self.context is not None:
            d['context'] = self.context
        return d


class FrameDistributionCalculator:
    """
    Calculates statistical tail distributions for frame-time observations.
    Enforces strict minimum sample-count gating to avoid fake precision.
    """
    # Sample count thresholds for meaningful percentiles
    MIN_SAMPLES_MEDIAN = 10
    MIN_SAMPLES_P95 = 50
    MIN_SAMPLES_P99 = 100
    MIN_SAMPLES_P99_9 = 1000
    MIN_SAMPLES_P99_99 = 10000

    @classmethod
    def calculate_distribution(cls, samples: List[float]) -> Dict[str, Any]:
        """
        Computes mean, median, p95, p99, p99.9, and p99.99 for a list of frame times in milliseconds.
        Enforces sample count rules; returns None where sample count is statistically inadequate.
        """
        valid_samples = sorted([s for s in samples if s is not None and s > 0])
        n = len(valid_samples)

        if n == 0:
            return {
                'sample_count': 0,
                'mean_ms': None,
                'mean_fps': None,
                'median_ms': None,
                'p95_ms': None,
                'p99_ms': None,
                'p99_9_ms': None,
                'p99_99_ms': None,
                'status': 'NO_VALID_SAMPLES'
            }

        mean_val = sum(valid_samples) / n
        mean_fps = (1000.0 / mean_val) if mean_val > 0 else None

        def get_percentile(p: float, min_count: int) -> Optional[float]:
            if n < min_count:
                return None
            k = (n - 1) * (p / 100.0)
            f = int(k)
            c = f + 1
            if c < n:
                d = k - f
                return valid_samples[f] + d * (valid_samples[c] - valid_samples[f])
            return valid_samples[f]

        median_val = get_percentile(50.0, cls.MIN_SAMPLES_MEDIAN)
        p95_val = get_percentile(95.0, cls.MIN_SAMPLES_P95)
        p99_val = get_percentile(99.0, cls.MIN_SAMPLES_P99)
        p99_9_val = get_percentile(99.9, cls.MIN_SAMPLES_P99_9)
        p99_99_val = get_percentile(99.99, cls.MIN_SAMPLES_P99_99)

        return {
            'sample_count': n,
            'mean_ms': round(mean_val, 2),
            'mean_fps': round(mean_fps, 1) if mean_fps else None,
            'median_ms': round(median_val, 2) if median_val is not None else None,
            'p95_ms': round(p95_val, 2) if p95_val is not None else None,
            'p99_ms': round(p99_val, 2) if p99_val is not None else None,
            'p99_9_ms': round(p99_9_val, 2) if p99_9_val is not None else None,
            'p99_99_ms': round(p99_99_val, 2) if p99_99_val is not None else None,
            'status': 'VALID'
        }


@dataclass
class StutterEvent:
    event_id: str
    timestamp: float
    frame_time_ms: float
    stutter_type: StutterType
    threshold_applied: float
    baseline_median_ms: Optional[float]
    # Telemetry correlation details
    correlation_category: StutterCorrelationCategory = StutterCorrelationCategory.UNKNOWN
    correlation_window_ms: float = 500.0
    correlated_telemetry: Dict[str, Any] = field(default_factory=dict)
    correlation_rationale: str = "Awaiting correlation analysis"

    def to_dict(self) -> Dict[str, Any]:
        return {
            'event_id': self.event_id,
            'timestamp': self.timestamp,
            'frame_time_ms': self.frame_time_ms,
            'stutter_type': self.stutter_type.value,
            'threshold_applied': self.threshold_applied,
            'baseline_median_ms': self.baseline_median_ms,
            'correlation_category': self.correlation_category.value,
            'correlation_window_ms': self.correlation_window_ms,
            'correlated_telemetry': self.correlated_telemetry,
            'correlation_rationale': self.correlation_rationale
        }


class StutterDetector:
    """
    Detects frame-time anomalies based strictly on frame intervals.
    Does not infer stutters from CPU or GPU utilization.
    Supports absolute threshold and relative baseline spike detection.
    """
    def __init__(self,
                 absolute_threshold_ms: float = STUTTER_ABSOLUTE_THRESHOLD_MS,
                 relative_multiplier: float = STUTTER_RELATIVE_MULTIPLIER,
                 window_size: int = STUTTER_ROLLING_WINDOW_FRAMES):
        self.absolute_threshold_ms = absolute_threshold_ms
        self.relative_multiplier = relative_multiplier
        self.recent_frames = deque(maxlen=window_size)
        self.event_counter = 0

    def inspect_frame(self, frame_sample: FrameTimeSample) -> Optional[StutterEvent]:
        if frame_sample.quality != FrameQuality.VALID or frame_sample.frame_time_ms is None:
            return None

        ft = frame_sample.frame_time_ms
        current_median = None
        if len(self.recent_frames) >= 10:
            s_frames = sorted(list(self.recent_frames))
            current_median = s_frames[len(s_frames) // 2]

        self.recent_frames.append(ft)

        is_stutter = False
        st_type = None
        applied_thresh = 0.0

        # 1. Absolute threshold check (e.g. > 50ms / < 20 FPS)
        if ft >= self.absolute_threshold_ms:
            is_stutter = True
            st_type = StutterType.ABSOLUTE_THRESHOLD
            applied_thresh = self.absolute_threshold_ms

        # 2. Relative spike check (e.g. > 2.5x local rolling median)
        elif current_median is not None and ft >= (current_median * self.relative_multiplier):
            is_stutter = True
            st_type = StutterType.RELATIVE_SPIKE
            applied_thresh = round(current_median * self.relative_multiplier, 2)

        if is_stutter:
            self.event_counter += 1
            return StutterEvent(
                event_id=f"stutter_{int(frame_sample.timestamp)}_{self.event_counter}",
                timestamp=frame_sample.timestamp,
                frame_time_ms=ft,
                stutter_type=st_type,
                threshold_applied=applied_thresh,
                baseline_median_ms=current_median
            )
        return None


class TemporalCorrelator:
    """
    Correlates frame-time stutter events with rolling multi-subsystem telemetry.
    Strictly documents that a bad frame does NOT prove CPU or GPU causation.
    Averages or slices surrounding telemetry across a defined temporal window
    (default: [-500ms, +500ms]).
    """
    def __init__(self, history_seconds: float = 10.0):
        self.history_seconds = history_seconds
        self._telemetry_history: List[Dict[str, Any]] = []
        self._lock = threading.Lock()

    def record_telemetry_snapshot(self, snapshot: Dict[str, Any]):
        """Records a 1.0 Hz Fast CPU/GPU/Thread snapshot."""
        with self._lock:
            self._telemetry_history.append(snapshot)
            cutoff = time.time() - self.history_seconds
            self._telemetry_history = [s for s in self._telemetry_history if s.get('timestamp', 0) >= cutoff]

    def correlate(self, stutter: StutterEvent, window_ms: float = 500.0) -> StutterEvent:
        """
        Finds telemetry samples within [stutter.timestamp - window_ms, stutter.timestamp + window_ms].
        Evaluates subsystem temporal coverage explicitly (NONE, PARTIAL, ADEQUATE).
        Applies heuristic pressure rules while maintaining strict boundary:
        Missing telemetry is NEVER negative evidence.
        """
        t_event = stutter.timestamp
        w_sec = window_ms / 1000.0

        with self._lock:
            nearby = []
            for s in self._telemetry_history:
                t_snap = s.get('timestamp', 0)
                dt = t_snap - t_event
                # Match samples strictly within window (with small tolerance for discrete ticks)
                if abs(dt) <= w_sec:
                    nearby.append((abs(dt), dt, s))

        # Evaluate coverage
        total_samples = len(nearby)
        if total_samples == 0:
            stutter.correlation_category = StutterCorrelationCategory.UNKNOWN
            stutter.correlation_rationale = "UNKNOWN: INSUFFICIENT_TEMPORAL_COVERAGE"
            stutter.correlated_telemetry = {
                'cpu_coverage': SubsystemCoverage(status=TelemetryCoverageStatus.NONE, sample_count=0, telemetry_status="NO_SAMPLES_IN_WINDOW").to_dict(),
                'gpu_coverage': SubsystemCoverage(status=TelemetryCoverageStatus.NONE, sample_count=0, telemetry_status="NO_SAMPLES_IN_WINDOW").to_dict(),
                'coarse_temporal_limitation_note': (
                    "Zero telemetry samples occurred within temporal correlation window. "
                    "Cannot evaluate subsystem correlation without temporal overlap."
                )
            }
            return stutter

        # Select nearest snapshot in time
        nearby.sort(key=lambda x: x[0])
        _, best_dt, best_snap = nearby[0]

        # Extract CPU subsystem indicators
        mc_cpu = best_snap.get('mc_cpu_pct')
        threads = best_snap.get('threads', {})
        v_threads = threads.get('verified_threads', {})
        render_th = v_threads.get('Render thread')
        server_th = v_threads.get('Server thread')
        dh_workers = threads.get('dh_workers_pct', threads.get('workers_pct', 'UNKNOWN'))

        # Check CPU coverage
        cpu_samples_count = sum(1 for _, _, s in nearby if s.get('mc_cpu_pct') is not None)
        cpu_status = TelemetryCoverageStatus.ADEQUATE if cpu_samples_count >= 1 else TelemetryCoverageStatus.NONE
        cpu_coverage = SubsystemCoverage(
            status=cpu_status,
            sample_count=cpu_samples_count,
            nearest_offset_ms=round(best_dt * 1000.0, 1),
            telemetry_status="VALID" if cpu_status != TelemetryCoverageStatus.NONE else "NO_SAMPLES"
        )

        # Extract GPU subsystem indicators
        gpu = best_snap.get('gpu', {})
        gpu_3d = gpu.get('gpu_3d_raw_pct')
        gpu_compute = gpu.get('gpu_compute_raw_pct')
        gpu_sum = gpu.get('gpu_engine_activity_sum_pct')
        gpu_status_code = gpu.get('status', 'UNKNOWN')

        # Check GPU coverage (requires valid non-None raw metrics)
        gpu_samples_count = sum(1 for _, _, s in nearby if s.get('gpu', {}).get('gpu_3d_raw_pct') is not None)
        if gpu_samples_count >= 2:
            gpu_cov_status = TelemetryCoverageStatus.ADEQUATE
        elif gpu_samples_count == 1:
            gpu_cov_status = TelemetryCoverageStatus.PARTIAL
        else:
            gpu_cov_status = TelemetryCoverageStatus.NONE

        gpu_coverage = SubsystemCoverage(
            status=gpu_cov_status,
            sample_count=gpu_samples_count,
            nearest_offset_ms=round(best_dt * 1000.0, 1) if gpu_samples_count > 0 else None,
            telemetry_status=gpu_status_code
        )

        heap = best_snap.get('heap', {})
        heap_used = heap.get('heap_used_mb') if heap.get('heap_used_mb') is not None else heap.get('used_mb')

        corr_telemetry = {
            'nearest_sample_offset_ms': round(best_dt * 1000.0, 1),
            'cpu_coverage': cpu_coverage.to_dict(),
            'gpu_coverage': gpu_coverage.to_dict(),
            'mc_cpu_pct': mc_cpu,
            'render_thread_pct': render_th,
            'server_thread_pct': server_th,
            'dh_workers_pct': dh_workers,
            'gpu_3d_raw_pct': gpu_3d,
            'gpu_compute_raw_pct': gpu_compute,
            'gpu_engine_activity_sum_pct': gpu_sum,
            'heap_used_mb': heap_used,
            'coarse_temporal_limitation_note': (
                "Telemetry is sampled at ~1.0 Hz CPU / ~2.5 Hz GPU; correlation reflects coarse "
                "surrounding system pressure, not millisecond-level causal attribution."
            )
        }
        stutter.correlated_telemetry = corr_telemetry

        # Rigorous Heuristic Pressure Conditions (explicitly not universal saturation)
        # 1. Render-thread CPU pressure: >= 85% of one logical core
        cpu_render_pressure = (render_th is not None and render_th >= 85.0)
        # 2. Minecraft multi-core process load: >= 350% across logical cores
        mc_proc_pressure = (mc_cpu is not None and mc_cpu >= 350.0)
        has_cpu_pressure = cpu_render_pressure or mc_proc_pressure

        # 3. GPU 3D engine activity pressure: >= 85% raw engine activity
        has_gpu_pressure = (gpu_3d is not None and gpu_3d >= 85.0 and gpu_coverage.status != TelemetryCoverageStatus.NONE)

        if has_cpu_pressure and has_gpu_pressure:
            stutter.correlation_category = StutterCorrelationCategory.MULTI_SUBSYSTEM_CONFOUNDED
            stutter.correlation_rationale = (
                f"Both high Render-thread CPU pressure ({render_th}%) and high measured 3D-engine activity "
                f"({gpu_3d}%) occurred during surrounding interval (offset {corr_telemetry['nearest_sample_offset_ms']}ms). "
                "Confounded multi-subsystem attribution."
            )
        elif has_cpu_pressure:
            stutter.correlation_category = StutterCorrelationCategory.CPU_CORRELATED
            gpu_note = f" (GPU evidence: {gpu_coverage.status.value})" if gpu_coverage.status != TelemetryCoverageStatus.ADEQUATE else ""
            stutter.correlation_rationale = (
                f"High Render-thread CPU pressure observed ({render_th}% of 1 core) during surrounding interval{gpu_note}. "
                "Temporally correlated with CPU render dispatch workload."
            )
        elif has_gpu_pressure:
            stutter.correlation_category = StutterCorrelationCategory.GPU_CORRELATED
            stutter.correlation_rationale = (
                f"High measured 3D-engine activity observed ({gpu_3d}%) during surrounding interval. "
                "Temporally correlated with GPU engine workload (raw engine activity, not whole-frame utilization)."
            )
        else:
            # Neither showed high pressure, but distinguish whether telemetry was present or missing
            if cpu_coverage.status == TelemetryCoverageStatus.NONE and gpu_coverage.status == TelemetryCoverageStatus.NONE:
                stutter.correlation_category = StutterCorrelationCategory.UNKNOWN
                stutter.correlation_rationale = "UNKNOWN: INSUFFICIENT_TEMPORAL_COVERAGE"
            else:
                stutter.correlation_category = StutterCorrelationCategory.UNKNOWN
                stutter.correlation_rationale = (
                    "Neither high Render-thread CPU pressure nor high measured 3D-engine activity was observed. "
                    "Stutter may stem from micro-pauses (e.g. disk I/O, JVM unmeasured pause, or sync wait)."
                )

        return stutter


class FrameTimeWorker:
    """
    Decoupled Frame-Time Collection Worker.
    Runs on an independent thread without blocking Fast CPU Sampler (1 Hz),
    GPU worker, or HotSpot JVM diagnostic collection.
    Exposes explicit FrameQuality states.
    In the live environment, if no external presentation provider is connected,
    reports FrameQuality.UNAVAILABLE honestly.
    Supports synthetic frame stream injection for testing and validation.
    """
    def __init__(self, target_pid: Optional[int] = None):
        self.target_pid = target_pid
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._low_impact_capture: bool = False
        self._frame_buffer = deque(maxlen=SYNTHETIC_FRAME_BUFFER_MAXLEN)
        self._sequence_counter = 0
        self._snapshot_dirty = False
        self._capture_file = None
        self._capture_lock = threading.Lock()
        self._capture_persisted_count = 0
        self._capture_valid_count = 0
        self._capture_raw_count = 0
        self._capture_invalid_count = 0
        self._capture_duplicate_count = 0
        self._capture_out_of_order_count = 0
        self._capture_active = False
        self._detector = StutterDetector()
        self._detected_stutters: List[StutterEvent] = []
        self.stats: Dict[str, Any] = {
            'status': 'RUNNING',
            'exit_code': 0,
            'child_pid': None,
            'total_raw_rows': 0,
            'valid_frame_events': 0,
            'invalid_rows': 0
        }
        self._latest_snapshot: Dict[str, Any] = {
            'quality': FrameQuality.UNAVAILABLE.value,
            'source': 'NO_EXTERNAL_PROVIDER_ATTACHED',
            'distribution': FrameDistributionCalculator.calculate_distribution([]),
            'recent_stutters': [],
            'total_stutters_detected': 0
        }

    def is_alive(self) -> bool:
        """Returns True if the fallback worker thread is running."""
        return bool(self._thread and self._thread.is_alive() and not self._stop_event.is_set())

    def start_capture_stream(self, file_path: str):
        with self._capture_lock:
            if self._capture_file is not None:
                try:
                    self._capture_file.flush()
                    self._capture_file.close()
                except Exception:
                    pass
            self._capture_file = open(file_path, 'w', encoding='utf-8', buffering=65536)
            self._capture_persisted_count = 0
            self._capture_valid_count = 0
            self._capture_raw_count = 0
            self._capture_invalid_count = 0
            self._capture_duplicate_count = 0
            self._capture_out_of_order_count = 0
            self._capture_active = True

    def stop_capture_stream(self) -> Dict[str, Any]:
        with self._capture_lock:
            self._capture_active = False
            f = self._capture_file
            self._capture_file = None
            if f:
                try:
                    f.flush()
                    f.close()
                except Exception:
                    pass
            reconciled = (self._capture_valid_count == self._capture_persisted_count)
            integrity = "COMPLETE" if (reconciled and self._capture_persisted_count > 0) else (
                "NO_FRAMES" if self._capture_persisted_count == 0 else "INCOMPLETE"
            )
            return {
                'total_raw_rows': self._capture_raw_count,
                'valid_frame_events': self._capture_valid_count,
                'persisted_frame_events': self._capture_persisted_count,
                'invalid_rows': self._capture_invalid_count,
                'duplicate_events': self._capture_duplicate_count,
                'out_of_order_events': self._capture_out_of_order_count,
                'capture_integrity': integrity,
                'reconciled': reconciled
            }

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="FrameTimeWorker", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._thread = None
        self.stats['status'] = 'STOPPED'

    def inject_synthetic_frame(self, frame_ms: float, timestamp: Optional[float] = None) -> Optional[StutterEvent]:
        """Injects a synthetic frame sample for validation and mathematical testing."""
        ts = timestamp if timestamp is not None else time.time()
        with self._lock:
            self._sequence_counter += 1
            sample = FrameTimeSample(
                timestamp=ts,
                frame_time_ms=frame_ms,
                source="SYNTHETIC_TEST_PROVIDER",
                quality=FrameQuality.VALID,
                sequence_id=self._sequence_counter,
                target_process_pid=self.target_pid
            )
            self._frame_buffer.append(sample)
            stutter = self._detector.inspect_frame(sample)
            if stutter:
                self._detected_stutters.append(stutter)
            # Defer full O(N log N) distribution sort until get_snapshot() is called
            self._latest_snapshot['quality'] = FrameQuality.VALID.value
            self._latest_snapshot['source'] = "SYNTHETIC_TEST_PROVIDER"
            self._latest_snapshot['total_stutters_detected'] = len(self._detected_stutters)
            self._snapshot_dirty = True

        with self._capture_lock:
            if self._capture_active:
                self._capture_raw_count += 1
                self._capture_valid_count += 1
                if self._capture_file:
                    try:
                        self._capture_file.write(json.dumps(sample.to_dict()) + "\n")
                        self._capture_persisted_count += 1
                    except Exception:
                        pass

        return stutter

    def get_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            if self._snapshot_dirty:
                q_str = self._latest_snapshot.get('quality', FrameQuality.VALID.value)
                src = self._latest_snapshot.get('source', 'SYNTHETIC_TEST_PROVIDER')
                self._update_snapshot(FrameQuality(q_str), src)
            return dict(self._latest_snapshot)

    def _update_snapshot(self, quality: FrameQuality, source: str):
        times = [s.frame_time_ms for s in self._frame_buffer if s.frame_time_ms is not None]
        dist = FrameDistributionCalculator.calculate_distribution(times)
        self._latest_snapshot = {
            'quality': quality.value,
            'source': source,
            'distribution': dist,
            'recent_stutters': [s.to_dict() for s in self._detected_stutters[-RECENT_STUTTERS_SNAPSHOT_LIMIT:]],
            'total_stutters_detected': len(self._detected_stutters)
        }
        self._snapshot_dirty = False

    def _run_loop(self):
        """
        Background collection loop.
        In external-only mode without PresentMon/ETW session, maintains UNAVAILABLE status.
        Never blocks other subsystems.
        """
        while not self._stop_event.is_set():
            with self._lock:
                if len(self._frame_buffer) == 0:
                    self._latest_snapshot['quality'] = FrameQuality.UNAVAILABLE.value
                    self._latest_snapshot['source'] = "UNAVAILABLE: No external presentation hook configured"
            time.sleep(0.5)


class PresentMonDiscovery:
    """
    Discovers and validates external Intel PresentMon binary without hardcoding.
    Searches system PATH and standard RTSS / CapFrameX installation directories.
    """
    CANDIDATE_PATHS = [
        r"C:\Program Files (x86)\RivaTuner Statistics Server\Plugins\Client\PresentMonDataProvider\PresentMon-2.3.1-x64.exe",
        r"C:\Program Files (x86)\CapFrameX\PresentMon\PresentMon-2.2.0-x64.exe",
        r"C:\Program Files\Intel\PresentMon\PresentMon-x64.exe",
    ]

    @classmethod
    def find_executable(cls) -> Dict[str, Any]:
        # 0. Explicit environment override or repo-local tools/bin bundled executable
        env_pm = os.environ.get("VALINOR_PRESENTMON_PATH")
        if env_pm and os.path.isfile(env_pm):
            ver = cls._probe_version(env_pm)
            return {'status': 'PRESENTMON_FOUND', 'path': env_pm, 'version': ver}

        local_globs = [
            os.path.join(_REPO_ROOT, "tools", "PresentMon*.exe"),
            os.path.join(_REPO_ROOT, "bin", "PresentMon*.exe"),
            os.path.join(_REPO_ROOT, "PresentMon*.exe"),
        ]
        for pat in local_globs:
            for cand in sorted(glob.glob(pat), reverse=True):
                if os.path.isfile(cand):
                    ver = cls._probe_version(cand)
                    return {'status': 'PRESENTMON_FOUND', 'path': cand, 'version': ver}

        # 1. Check system PATH
        path_bin = shutil.which("PresentMon-x64.exe") or shutil.which("PresentMon.exe")
        if path_bin and os.path.isfile(path_bin):
            ver = cls._probe_version(path_bin)
            return {'status': 'PRESENTMON_FOUND', 'path': path_bin, 'version': ver}

        # 2. Check candidate standard directories + versioned wildcards
        wildcard_globs = [
            r"C:\Program Files (x86)\RivaTuner Statistics Server\Plugins\Client\PresentMonDataProvider\PresentMon-*.exe",
            r"C:\Program Files (x86)\CapFrameX\PresentMon\PresentMon-*.exe",
            r"C:\Program Files\Intel\PresentMon\PresentMon*.exe",
        ]
        seen = set()
        candidates: List[str] = []
        for cand in cls.CANDIDATE_PATHS:
            if cand not in seen:
                seen.add(cand)
                candidates.append(cand)
        for pat in wildcard_globs:
            for cand in sorted(glob.glob(pat), reverse=True):
                if cand not in seen:
                    seen.add(cand)
                    candidates.append(cand)

        for cand in candidates:
            if os.path.isfile(cand):
                ver = cls._probe_version(cand)
                return {'status': 'PRESENTMON_FOUND', 'path': cand, 'version': ver}

        return {'status': 'PRESENTMON_MISSING', 'path': None, 'version': None}

    @staticmethod
    def _probe_version(exe_path: str) -> str:
        try:
            res = subprocess.run([exe_path, "--help"], capture_output=True, text=True, timeout=3.0,
                                 creationflags=_CREATE_NO_WINDOW)
            first_line = (res.stdout or res.stderr or "").strip().splitlines()[0]
            if "PresentMon" in first_line:
                return first_line.strip()
        except Exception:
            pass
        return "Unknown Version"


class PresentMonFrameWorker:
    """
    Phase 9 Decoupled External PresentMon Sidecar Worker.
    Launches PresentMon as a completely external child process targeting the specific PID.
    Parses live CSV stdout stream on a background daemon thread.
    Normalizes timestamps to the profiler's monotonic clock.
    Tracks frame event quality (VALID, DUPLICATE, OUT_OF_ORDER, etc.).
    NEVER blocks the 1.0 Hz Fast CPU Sampler or JVM workers.
    """
    _VALINOR_SESSION_RE = re.compile(r"^ValinorDiag_(\d+)_(\d+)_(\d+)$")
    _active_sessions_lock = threading.Lock()
    _active_session_names: set = set()
    _live_workers: "weakref.WeakSet[PresentMonFrameWorker]" = weakref.WeakSet()

    @classmethod
    def _atexit_cleanup(cls):
        for w in list(cls._live_workers):
            try:
                th = getattr(w, '_thread', None)
                thread_running = bool(th is not None and th.is_alive())
                if (getattr(w, '_launch_succeeded', False) or thread_running) and not (
                    getattr(w, '_proc_confirmed_exited', False)
                    and getattr(w, '_etw_confirmed_stopped', False)
                ):
                    w.stop()
            except Exception:
                pass

    @classmethod
    def cleanup_orphaned_valinor_etw_sessions(cls) -> Dict[str, Any]:
        """
        Safely enumerates active ETW sessions via `logman query -ets` and stops ONLY
        orphaned `ValinorDiag_<target_pid>_<ts>_<owner_pid>` sessions whose owner process
        has exited or had its PID recycled.
        NEVER stops `pm2_igs`, `PresentMon`, or any non-ValinorDiag session.
        """
        stopped: List[str] = []
        skipped_active: List[str] = []
        errors: List[str] = []
        try:
            res = subprocess.run(
                ['logman', 'query', '-ets'],
                capture_output=True,
                text=True,
                timeout=5.0,
                creationflags=_CREATE_NO_WINDOW
            )
            if isinstance(res.returncode, int) and res.returncode != 0:
                err_txt = (res.stderr if isinstance(res.stderr, str) else "") or (res.stdout if isinstance(res.stdout, str) else "")
                errors.append(f"logman query failed (code {res.returncode}): {err_txt.strip()}")
                return {'stopped': stopped, 'skipped_active': skipped_active, 'errors': errors}
            out_text = res.stdout if isinstance(res.stdout, str) else ""
        except Exception as e:
            return {'stopped': stopped, 'skipped_active': skipped_active, 'errors': [str(e)]}

        current_pid = os.getpid()
        with cls._active_sessions_lock:
            active_names = set(cls._active_session_names)

        for line in out_text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            token = stripped.split()[0]
            m = cls._VALINOR_SESSION_RE.match(token)
            if not m:
                continue

            if token in active_names:
                skipped_active.append(token)
                continue

            ts_epoch = int(m.group(2))
            owner_pid = int(m.group(3))

            is_orphaned = False
            if owner_pid == current_pid:
                # Belongs to current process, but not in _active_session_names -> orphaned by a previous worker
                is_orphaned = True
            else:
                try:
                    proc = psutil.Process(owner_pid)
                    # If process already exited (e.g. handle still held open) or PID was recycled, original owner is dead
                    if not proc.is_running() or proc.create_time() > (ts_epoch + 5):
                        is_orphaned = True
                except psutil.NoSuchProcess:
                    is_orphaned = True
                except psutil.AccessDenied:
                    # Cannot prove owner is dead -> leave untouched
                    is_orphaned = False
                except Exception:
                    is_orphaned = False

            if not is_orphaned:
                skipped_active.append(token)
                continue

            try:
                stop_res = subprocess.run(
                    ['logman', 'stop', token, '-ets'],
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    creationflags=_CREATE_NO_WINDOW
                )
                stop_out = f"{stop_res.stdout if isinstance(stop_res.stdout, str) else ''}\n{stop_res.stderr if isinstance(stop_res.stderr, str) else ''}".strip()
                rc_u32 = (stop_res.returncode & 0xFFFFFFFF) if isinstance(stop_res.returncode, int) else None
                if stop_res.returncode == 0 or rc_u32 == 0x80300002 or "not found" in stop_out.lower() or "cannot find" in stop_out.lower():
                    stopped.append(token)
                else:
                    errors.append(f"{token}: code {stop_res.returncode} {stop_out}")
            except Exception as e:
                errors.append(f"{token}: {e}")

        return {'stopped': stopped, 'skipped_active': skipped_active, 'errors': errors}

    @staticmethod
    def detect_conflicting_graphics_etw() -> Optional[Dict[str, Any]]:
        """
        Read-only check for Windows' `GraphicsPerfMonitorSession` ETW trace (Xbox Game Bar /
        GameBarPresenceWriter), which subscribes to DxgKrnl/DXGI/D3D9/D3D12 and can starve
        PresentMon of presentation events system-wide.
        """
        try:
            res = subprocess.run(
                ['logman', 'query', 'GraphicsPerfMonitorSession', '-ets'],
                capture_output=True,
                text=True,
                timeout=3.0,
                creationflags=_CREATE_NO_WINDOW
            )
            if res.returncode != 0:
                return None
            out = res.stdout if isinstance(res.stdout, str) else ""
            if "Status:" in out and "Running" in out:
                bw_m = re.search(r"Buffers Written:\s*(\d+)", out)
                bw = int(bw_m.group(1)) if bw_m else None
                return {
                    'session': 'GraphicsPerfMonitorSession',
                    'running': True,
                    'buffers_written': bw,
                }
        except Exception:
            pass
        return None

    @staticmethod
    def stop_conflicting_graphics_etw() -> Tuple[bool, str]:
        """
        Explicitly stops Windows' `GraphicsPerfMonitorSession` ETW session when requested
        by the user/preflight so PresentMon can receive DxgKrnl/DXGI presentation events.
        Never touches Intel `pm2_igs` or any other ETW session.
        """
        try:
            res = subprocess.run(
                ['logman', 'stop', 'GraphicsPerfMonitorSession', '-ets'],
                capture_output=True,
                text=True,
                timeout=5.0,
                creationflags=_CREATE_NO_WINDOW
            )
            out = f"{res.stdout if isinstance(res.stdout, str) else ''}\n{res.stderr if isinstance(res.stderr, str) else ''}".strip()
            rc_u32 = (res.returncode & 0xFFFFFFFF) if isinstance(res.returncode, int) else None
            if res.returncode == 0 or rc_u32 == 0x80300002 or "not found" in out.lower() or "cannot find" in out.lower():
                return True, out or "Stopped GraphicsPerfMonitorSession"
            return False, out or f"logman exit code {res.returncode}"
        except Exception as e:
            return False, str(e)

    def __init__(self, target_pid: Optional[int] = None, presentmon_path: Optional[str] = None):
        self.target_pid = target_pid
        self.discovery = PresentMonDiscovery.find_executable() if not presentmon_path else {
            'status': 'PRESENTMON_FOUND' if os.path.isfile(presentmon_path) else 'PRESENTMON_MISSING',
            'path': presentmon_path,
            'version': 'Custom Path'
        }
        self.presentmon_path = self.discovery.get('path')

        self._lock = threading.Lock()
        self._proc_launch_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._proc: Optional[subprocess.Popen] = None

        # Lock and state flags for resource cleanup (retryable, idempotent, verified outcomes)
        self._cleanup_lock = threading.Lock()
        self._requested_session_name: Optional[str] = None
        self._launch_succeeded: bool = False
        self._proc_confirmed_exited: bool = False
        self._thread_confirmed_joined: bool = False
        self._etw_confirmed_stopped: bool = False
        self._cleanup_diagnostic_history: List[str] = []
        PresentMonFrameWorker._live_workers.add(self)

        self._frame_buffer = deque(maxlen=PRESENTMON_FRAME_BUFFER_MAXLEN)
        self._sequence_counter: int = 0
        self._snapshot_dirty: bool = False
        self._detector = StutterDetector()
        self._detected_stutters: List[StutterEvent] = []

        # Lock for active capture streaming and per-capture metrics
        self._capture_lock = threading.Lock()
        self._capture_file = None
        self._capture_active: bool = False
        self._capture_start_mono: Optional[float] = None
        self._capture_first_frame_mono: Optional[float] = None
        self._capture_persisted_count: int = 0
        self._capture_valid_count: int = 0
        self._capture_raw_count: int = 0
        self._capture_invalid_count: int = 0
        self._capture_duplicate_count: int = 0
        self._capture_out_of_order_count: int = 0
        self._capture_write_failures: int = 0
        self._capture_first_write_error: Optional[str] = None
        self._last_capture_summary: Optional[Dict[str, Any]] = None

        # Attachment-lifetime cumulative metadata
        self.stats = {
            'total_raw_rows': 0,
            'valid_frame_events': 0,
            'invalid_rows': 0,
            'duplicate_events': 0,
            'out_of_order_events': 0,
            'filtered_non_target_events': 0,
            'status': 'STOPPED',
            'provider_version': self.discovery.get('version'),
            'session_name': None,
            'last_provider_error': None,
            'provider_warnings': [],
            'exit_code': None,
            'child_pid': None,
            'command_line': [],
            'target_proc_name': None,
            'header_detected': False,
            'header_columns': [],
            'raw_lines_read': 0,
            'diagnostic_lines_read': 0,
            'unmatched_pids': {},
            'cleanup_status': 'NOT_STARTED'
        }
        self._in_diagnostic: bool = False

        self._last_cpu_start_ms: Optional[float] = None
        self._time_offset_s: Optional[float] = None
        try:
            try:
                from scripts.context_detector import ContextDetector
            except ImportError:
                from context_detector import ContextDetector
            self._context_detector = ContextDetector(target_pid=self.target_pid)
        except Exception:
            self._context_detector = None
        self._last_context_time: float = 0.0
        self._cached_context: Optional[Dict[str, Any]] = None

        self._latest_snapshot: Dict[str, Any] = {
            'quality': FrameQuality.UNAVAILABLE.value,
            'source': 'NO_PRESENTMON_ATTACHED',
            'distribution': FrameDistributionCalculator.calculate_distribution([]),
            'recent_stutters': [],
            'total_stutters_detected': 0,
            'capture_health': 'WORKER_NOT_RUNNING',
            'stats': dict(self.stats)
        }

    def is_alive(self) -> bool:
        """Returns True if the worker thread is running and child process has not exited."""
        with self._lock:
            thread_alive = bool(self._thread is not None and self._thread.is_alive())
            if not thread_alive or self._stop_event.is_set():
                return False
            if self._proc is not None:
                return bool(self._proc.poll() is None)
            return True

    def start_capture_stream(self, file_path: str):
        """Starts streaming every captured frame event directly to disk during active session."""
        with self._capture_lock:
            if self._capture_file is not None:
                try:
                    self._capture_file.flush()
                    self._capture_file.close()
                except Exception:
                    pass
            self._capture_file = open(file_path, 'w', encoding='utf-8', buffering=65536)
            self._capture_persisted_count = 0
            self._capture_valid_count = 0
            self._capture_raw_count = 0
            self._capture_invalid_count = 0
            self._capture_duplicate_count = 0
            self._capture_out_of_order_count = 0
            self._capture_write_failures = 0
            self._capture_first_write_error = None
            self._capture_start_mono = time.monotonic()
            self._capture_first_frame_mono = None
            self._capture_active = True

    def stop_capture_stream(self) -> Dict[str, Any]:
        """Flushes and closes the capture stream file, returning accurate accounting."""
        with self._capture_lock:
            if not self._capture_active and self._last_capture_summary is not None:
                return dict(self._last_capture_summary)

            # Signal capture inactive first so reader loop stops attempting writes
            self._capture_active = False
            f = self._capture_file
            self._capture_file = None
            if f:
                try:
                    f.flush()
                    f.close()
                except Exception as e:
                    if self._capture_first_write_error is None:
                        self._capture_first_write_error = f"file_close_error: {e}"

            dur_s = round(time.monotonic() - (self._capture_start_mono or time.monotonic()), 3) if self._capture_start_mono else 0.0
            reconciled = (self._capture_valid_count == self._capture_persisted_count)
            # NO_FRAMES requires strictly zero valid events observed and zero persisted
            if self._capture_valid_count == 0 and self._capture_persisted_count == 0:
                integrity = "NO_FRAMES"
            elif reconciled and self._capture_persisted_count > 0:
                integrity = "COMPLETE"
            else:
                integrity = "INCOMPLETE"

            summary = {
                'total_raw_rows': self._capture_raw_count,
                'valid_frame_events': self._capture_valid_count,
                'persisted_frame_events': self._capture_persisted_count,
                'invalid_rows': self._capture_invalid_count,
                'duplicate_events': self._capture_duplicate_count,
                'out_of_order_events': self._capture_out_of_order_count,
                'filtered_non_target_events': self.stats.get('filtered_non_target_events', 0),
                'write_failures': self._capture_write_failures,
                'first_write_error': self._capture_first_write_error,
                'capture_integrity': integrity,
                'reconciled': reconciled,
                'duration_seconds': dur_s,
                'header_detected': self.stats.get('header_detected', False),
                'raw_lines_read': self.stats.get('raw_lines_read', 0),
                'diagnostic_lines_read': self.stats.get('diagnostic_lines_read', 0),
                'child_pid': self.stats.get('child_pid'),
                'exit_code': self.stats.get('exit_code')
            }
            self._last_capture_summary = summary
            return summary

    def start(self, pid: Optional[int] = None):
        if pid:
            self.target_pid = pid
        if not self.target_pid or not self.presentmon_path:
            with self._lock:
                self._latest_snapshot['quality'] = FrameQuality.UNAVAILABLE.value
                self._latest_snapshot['source'] = "PRESENTMON_MISSING" if not self.presentmon_path else "NO_TARGET_PID"
            return

        if self._thread is not None and self._thread.is_alive():
            return

        self._stop_event.clear()
        self._thread = threading.Thread(target=self._worker_loop, name="PresentMonFrameWorker", daemon=True)
        self._thread.start()

    def stop(self) -> Dict[str, Any]:
        """
        Bounded, safe, idempotent, and retryable shutdown of PresentMon child process,
        reader thread, and owned ETW session.
        Never holds mutexes while waiting or joining.
        Separates currently unresolved failures from historical diagnostics.
        """
        # Step 1: Check if already verified stopped
        with self._cleanup_lock:
            if self._proc_confirmed_exited and self._thread_confirmed_joined and self._etw_confirmed_stopped:
                return {
                    'status': 'STOPPED',
                    'errors': [],
                    'diagnostic_history': list(self._cleanup_diagnostic_history)
                }

        # Step 2: Signal reader thread and wait briefly for any in-flight Popen launch to settle
        self._stop_event.set()
        launch_lock = getattr(self, '_proc_launch_lock', None)
        if launch_lock is not None:
            with launch_lock:
                pass

        attempt_errors: List[str] = []

        # Helper for idempotent ETW session termination (stopping ETW first lets PresentMon
        # break out of ProcessTrace(), flush any <4KB buffered stdout lines, and exit cleanly).
        def _stop_etw_session():
            if self._etw_confirmed_stopped:
                return
            if self._launch_succeeded and self._requested_session_name:
                try:
                    res = subprocess.run(
                        ['logman', 'stop', self._requested_session_name, '-ets'],
                        capture_output=True,
                        text=True,
                        timeout=5.0,
                        creationflags=_CREATE_NO_WINDOW
                    )
                    out_s = res.stdout if isinstance(res.stdout, str) else ""
                    err_s = res.stderr if isinstance(res.stderr, str) else ""
                    combined_out = f"{out_s}\n{err_s}".strip()
                    combined_lower = combined_out.lower()
                    rc_u32 = (res.returncode & 0xFFFFFFFF) if isinstance(res.returncode, int) else None
                    if (
                        res.returncode == 0
                        or rc_u32 == 0x80300002
                        or "not found" in combined_lower
                        or "cannot find" in combined_lower
                    ):
                        self._etw_confirmed_stopped = True
                        with self._active_sessions_lock:
                            self._active_session_names.discard(self._requested_session_name)
                    else:
                        err = f"etw_cleanup_code_{res.returncode}: {combined_out}"
                        attempt_errors.append(err)
                        self._cleanup_diagnostic_history.append(err)
                except Exception as e:
                    err = f"etw_cleanup_exception: {e}"
                    attempt_errors.append(err)
                    self._cleanup_diagnostic_history.append(err)
            else:
                self._etw_confirmed_stopped = True
                if self._requested_session_name:
                    with self._active_sessions_lock:
                        self._active_session_names.discard(self._requested_session_name)

        # Step 3: Stop ETW first so a streaming PresentMon flushes stdout, then terminate if needed
        proc = self._proc
        if proc and not self._proc_confirmed_exited:
            try:
                still_running = (proc.poll() is None)
                if still_running and self._launch_succeeded and self._requested_session_name and not self._etw_confirmed_stopped:
                    _stop_etw_session()
                    try:
                        proc.wait(timeout=0.6)
                    except subprocess.TimeoutExpired:
                        pass
                    still_running = (proc.poll() is None)
                if still_running:
                    proc.terminate()
                    try:
                        proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        try:
                            proc.wait(timeout=1.0)
                        except subprocess.TimeoutExpired:
                            pass
            except Exception as e:
                err = f"proc_termination_error: {e}"
                attempt_errors.append(err)
                self._cleanup_diagnostic_history.append(err)

            if proc.poll() is not None:
                self._proc_confirmed_exited = True
            else:
                err = f"proc_pid_{getattr(proc, 'pid', 'unknown')}_failed_to_exit"
                attempt_errors.append(err)
                self._cleanup_diagnostic_history.append(err)
        elif proc is None or (proc and proc.poll() is not None):
            self._proc_confirmed_exited = True

        # Step 4: Join reader thread before closing stdout pipes so flushed lines finish draining
        t = self._thread
        if t and not self._thread_confirmed_joined:
            if not t.is_alive():
                self._thread_confirmed_joined = True
            elif t == threading.current_thread():
                err = "cannot_self_join_worker_thread"
                attempt_errors.append(err)
                self._cleanup_diagnostic_history.append(err)
            else:
                t.join(timeout=2.0)
                if not t.is_alive():
                    self._thread_confirmed_joined = True
                else:
                    err = "worker_thread_join_timeout"
                    attempt_errors.append(err)
                    self._cleanup_diagnostic_history.append(err)
        else:
            self._thread_confirmed_joined = True

        # Step 5: Close process pipes after process has exited and reader drained
        if proc:
            try:
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
            except Exception:
                pass

        # Step 6: Ensure ETW session cleanup completed if not already stopped in Step 3
        _stop_etw_session()

        # Close Win32 desktop handle held by ContextDetector if present
        cd = getattr(self, '_context_detector', None)
        if cd is not None:
            try:
                cd.close()
            except Exception:
                pass

        # Step 7: Record final status under cleanup lock
        with self._cleanup_lock:
            all_clean = (self._proc_confirmed_exited and self._thread_confirmed_joined and self._etw_confirmed_stopped)
            unresolved_errors = [] if all_clean else list(attempt_errors)
            with self._lock:
                self.stats['status'] = 'STOPPED' if all_clean else 'CLEANUP_FAILED'
                self.stats['cleanup_status'] = 'CLEANUP_SUCCEEDED' if all_clean else 'CLEANUP_FAILED'
                if self._proc:
                    ex = self._proc.poll()
                    if ex is not None and not isinstance(ex, int):
                        try:
                            ex = int(ex)
                        except Exception:
                            ex = None
                    self.stats['exit_code'] = ex
            return {
                'status': self.stats['status'],
                'errors': unresolved_errors,
                'diagnostic_history': list(self._cleanup_diagnostic_history)
            }

    def get_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            if self._snapshot_dirty:
                self._update_snapshot()
            snap = dict(self._latest_snapshot)
            snap['stats'] = dict(self.stats)
            proc_alive = (self._proc is not None and self._proc.poll() is None)
            thread_alive = (self._thread is not None and self._thread.is_alive())

            # Read capture state under self._capture_lock
            with self._capture_lock:
                cap_active = self._capture_active
                cap_valid = self._capture_valid_count
                cap_start = self._capture_start_mono
                last_sum = self._last_capture_summary

            # Determine capture health with explicit precedence
            if cap_active:
                if not thread_alive or not proc_alive:
                    cap_health = 'WORKER_DEAD_DURING_CAPTURE'
                elif cap_valid > 0:
                    cap_health = 'STREAMING_FRAMES'
                elif cap_start is not None and (time.monotonic() - cap_start) >= PRESENTMON_NO_FRAME_WARNING_S:
                    cap_health = 'NO_FRAME_DATA_WARNING'
                else:
                    cap_health = 'WAITING_FOR_FIRST_FRAME'
            else:
                if not thread_alive:
                    cap_health = 'WORKER_NOT_RUNNING'
                elif last_sum and last_sum.get('persisted_frame_events', 0) == 0:
                    cap_health = 'CAPTURED_NO_FRAMES'
                else:
                    cap_health = 'IDLE_MONITORING'

            snap['capture_health'] = cap_health

            # Freshness / Staleness check:
            if self.stats.get('status') == 'STREAMING':
                if self._last_cpu_start_ms is not None:
                    now_qpc_ms = time.monotonic() * 1000.0
                    if (now_qpc_ms - self._last_cpu_start_ms) > PRESENTMON_STALE_FRAME_MS:
                        snap['quality'] = FrameQuality.STALE.value
                        snap['source'] = f"PresentMon 2.3.1 (STALLED > 2.0s for PID: {self.target_pid})"
                elif (time.monotonic() - getattr(self, '_launch_mono', time.monotonic())) > PRESENTMON_NO_FRAME_WARNING_S:
                    snap['quality'] = FrameQuality.UNAVAILABLE.value
                    snap['source'] = f"PresentMon 2.3.1 (AWAITING_FIRST_FRAME for PID: {self.target_pid})"
            return snap

    def _record_provider_diagnostic_line(self, line_raw: str, line_str: Optional[str] = None) -> bool:
        """
        Inspects a non-empty line from PresentMon stdout/stderr.
        Detects 'error:', 'warning:' prefixes and indented multi-line continuations.
        Records messages in self.stats under self._lock and returns True so the caller
        knows to skip CSV parsing for this line.
        """
        if line_str is None:
            line_str = line_raw.strip()
        low = line_str.lower()
        if low.startswith("error:"):
            with self._lock:
                self.stats['last_provider_error'] = line_str
                self.stats['diagnostic_lines_read'] = self.stats.get('diagnostic_lines_read', 0) + 1
                self._in_diagnostic = True
            return True
        if low.startswith("warning:"):
            with self._lock:
                warnings = self.stats.setdefault('provider_warnings', [])
                if len(warnings) < PRESENTMON_MAX_WARNINGS:
                    warnings.append(line_str)
                self.stats['diagnostic_lines_read'] = self.stats.get('diagnostic_lines_read', 0) + 1
                self._in_diagnostic = True
            return True
        if getattr(self, '_in_diagnostic', False) and (line_raw.startswith(" ") or line_raw.startswith("\t")):
            with self._lock:
                self.stats['diagnostic_lines_read'] = self.stats.get('diagnostic_lines_read', 0) + 1
                if self.stats.get('last_provider_error'):
                    self.stats['last_provider_error'] += " " + line_str
                warnings = self.stats.get('provider_warnings', [])
                if warnings:
                    warnings[-1] += " " + line_str
            return True
        self._in_diagnostic = False
        return False

    def _worker_loop(self):
        """
        Launches PresentMon sidecar with target process filter, streaming CSV to stdout.
        Cleans up any orphaned ValinorDiag_* ETW sessions from dead Valinor processes before
        launch (and retries once on Windows ETW error code 1450 after orphan cleanup).
        Merges stderr into stdout so PresentMon error/warning diagnostics (e.g.
        insufficient elevation / ETW session failure) are captured without risking
        stderr pipe buffer deadlocks.
        Normalizes timestamps to time.monotonic() clock domain.
        """
        # Determine target process name (defaults to javaw.exe if not queryable)
        proc_name = None
        try:
            p_val = psutil.Process(self.target_pid).name()
            if isinstance(p_val, str) and not hasattr(p_val, '_mock_return_value'):
                proc_name = p_val
        except Exception:
            pass
        if not proc_name:
            proc_name = "javaw.exe"

        pm_bin = str(self.presentmon_path) if self.presentmon_path else "PresentMon.exe"
        is_real_pm_bin = bool(self.presentmon_path and os.path.isfile(pm_bin))

        if is_real_pm_bin and not self._stop_event.is_set():
            self.cleanup_orphaned_valinor_etw_sessions()

        base_ts = int(time.time())
        for attempt in range(2):
            if self._stop_event.is_set():
                return
            with self._active_sessions_lock:
                ts_candidate = base_ts + attempt
                session_id = f"ValinorDiag_{self.target_pid}_{ts_candidate}_{os.getpid()}"
                while session_id in self._active_session_names:
                    ts_candidate += 1
                    session_id = f"ValinorDiag_{self.target_pid}_{ts_candidate}_{os.getpid()}"
                self._active_session_names.add(session_id)
            self._run_presentmon_once(session_id, pm_bin, proc_name)

            last_err = (self.stats.get('last_provider_error') or "").lower()
            ex_code = self.stats.get('exit_code')
            can_retry = (
                attempt == 0
                and not self._stop_event.is_set()
                and self.stats.get('valid_frame_events', 0) == 0
                and (
                    "error code 1450" in last_err
                    or (is_real_pm_bin and (bool(last_err) or (ex_code is not None and ex_code != 0)))
                )
                and (is_real_pm_bin or getattr(self, '_allow_1450_retry_for_test', False))
            )
            if not can_retry:
                break
            time.sleep(0.25)

            # Recover from ETW resource exhaustion (1450) by clearing orphaned Valinor sessions and retrying once
            with self._active_sessions_lock:
                self._active_session_names.discard(session_id)
            self.cleanup_orphaned_valinor_etw_sessions()
            if self._stop_event.is_set():
                break
            with self._lock:
                if self._stop_event.is_set():
                    break
                self._launch_succeeded = False
                self._proc = None
                self.stats['last_provider_error'] = None
                self.stats['exit_code'] = None

    def _run_presentmon_once(self, session_id: str, pm_bin: str, proc_name: str):
        self._requested_session_name = session_id

        cmd = [
            pm_bin,
            "--session_name", str(session_id),
            "--process_id", str(self.target_pid),
            "--output_stdout",
            "--no_console_stats",
            "--qpc_time_ms",
            "--terminate_on_proc_exit",
            "--stop_existing_session"
        ]

        with self._lock:
            self._in_diagnostic = False
            self.stats['session_name'] = session_id
            self.stats['command_line'] = [str(x) for x in cmd]
            self.stats['target_proc_name'] = str(proc_name)

        self._launch_mono = time.monotonic()
        launch_lock = getattr(self, '_proc_launch_lock', None)
        try:
            if launch_lock is not None:
                launch_lock.acquire()
            try:
                if self._stop_event.is_set():
                    with self._active_sessions_lock:
                        self._active_session_names.discard(session_id)
                    return
                with self._active_sessions_lock:
                    self._active_session_names.add(session_id)
                self._proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    errors="replace",
                    bufsize=65536,
                    creationflags=_CREATE_NO_WINDOW | 0x00004000
                )
                self._launch_succeeded = True
                _pin_pid_low_impact(getattr(self._proc, 'pid', None))
            finally:
                if launch_lock is not None:
                    launch_lock.release()
            with self._lock:
                c_pid = getattr(self._proc, 'pid', None)
                if c_pid is not None and not isinstance(c_pid, int):
                    try:
                        c_pid = int(c_pid)
                    except Exception:
                        c_pid = None
                self.stats['child_pid'] = c_pid
                self.stats['status'] = 'STREAMING'
                self._latest_snapshot['quality'] = FrameQuality.UNAVAILABLE.value
                self._latest_snapshot['source'] = f"PresentMon 2.3.1 (AWAITING_FIRST_FRAME for PID: {self.target_pid})"
        except Exception as e:
            with self._active_sessions_lock:
                self._active_session_names.discard(session_id)
            with self._lock:
                self.stats['status'] = f"LAUNCH_FAILED: {e}"
                self.stats['last_provider_error'] = str(e)
                self._latest_snapshot['quality'] = FrameQuality.FAILED.value
                self._latest_snapshot['source'] = f"PresentMon Launch Error: {e}"
            return

        reader = self._proc.stdout
        header_keys = None

        while not self._stop_event.is_set():
            try:
                line = reader.readline()
            except (ValueError, OSError):
                break
            if not line:
                if self._proc.poll() is not None:
                    break
                time.sleep(0.01)
                continue

            header_keys = self._process_stdout_line(line, header_keys)

        # If PresentMon already exited (e.g. after stop() stopped ETW and flushed stdout),
        # drain any buffered CSV/diagnostic lines until pipe EOF without blocking.
        if self._proc and self._proc.poll() is not None:
            for _ in range(5000):
                try:
                    tail_line = reader.readline()
                except (ValueError, OSError, StopIteration):
                    break
                if not tail_line:
                    break
                header_keys = self._process_stdout_line(tail_line, header_keys)

        # If a test mock supplied a separate stderr stream, inspect any trailing lines
        if self._proc and getattr(self._proc, 'stderr', None) and self._proc.stderr is not self._proc.stdout:
            try:
                err_out = self._proc.stderr.read()
                if isinstance(err_out, str):
                    for err_line in err_out.splitlines():
                        self._record_provider_diagnostic_line(err_line, err_line.strip())
            except Exception:
                pass

        # Reader loop terminated
        exit_code = self._proc.poll() if self._proc else None
        if exit_code is not None and not isinstance(exit_code, int):
            try:
                exit_code = int(exit_code)
            except Exception:
                exit_code = None
        if self._proc:
            try:
                if getattr(self._proc, 'stdout', None):
                    self._proc.stdout.close()
                if getattr(self._proc, 'stderr', None) and self._proc.stderr is not self._proc.stdout:
                    self._proc.stderr.close()
            except Exception:
                pass
        with self._lock:
            self.stats['exit_code'] = exit_code
            last_err = self.stats.get('last_provider_error')
            if self.stats['status'] == 'STREAMING':
                self.stats['status'] = f"TERMINATED ({last_err})" if last_err else 'TERMINATED'
            self._latest_snapshot['quality'] = FrameQuality.UNAVAILABLE.value
            if last_err:
                self._latest_snapshot['source'] = f"PresentMon Terminated ({last_err})"
            else:
                self._latest_snapshot['source'] = f"PresentMon Terminated (PID: {self.target_pid})"
            self._latest_snapshot['stats'] = dict(self.stats)

    def _process_stdout_line(self, line: str, header_keys: Optional[List[str]]) -> Optional[List[str]]:
        """Parses one PresentMon stdout/stderr line into diagnostic metadata or validated frame samples."""
        line_str = line.strip()
        if not line_str:
            return header_keys

        with self._lock:
            self.stats['raw_lines_read'] = self.stats.get('raw_lines_read', 0) + 1

        if self._record_provider_diagnostic_line(line, line_str):
            return header_keys

        parts = [p.strip() for p in line_str.split(",")]

        if "Application" in parts or "ProcessID" in parts or "\ufeffApplication" in parts:
            header_keys = [p.lstrip("\ufeff") for p in parts]
            with self._lock:
                self.stats['header_detected'] = True
                self.stats['header_columns'] = list(header_keys)
            return header_keys

        if not header_keys:
            with self._lock:
                self.stats['diagnostic_lines_read'] = self.stats.get('diagnostic_lines_read', 0) + 1
                warnings = self.stats.setdefault('provider_warnings', [])
                if len(warnings) < PRESENTMON_MAX_WARNINGS:
                    warnings.append(line_str)
            return header_keys

        if len(parts) < len(header_keys):
            with self._lock:
                self.stats['invalid_rows'] += 1
            with self._capture_lock:
                if self._capture_active:
                    self._capture_invalid_count += 1
            return header_keys

        row = dict(zip(header_keys, parts))
        with self._lock:
            self.stats['total_raw_rows'] += 1

        row_pid_str = row.get("ProcessID")
        try:
            row_pid = int(row_pid_str)
        except (ValueError, TypeError):
            row_pid = None

        if row_pid != self.target_pid:
            with self._lock:
                self.stats['filtered_non_target_events'] += 1
                pids_map = self.stats.setdefault('unmatched_pids', {})
                pid_key = str(row_pid)
                pids_map[pid_key] = pids_map.get(pid_key, 0) + 1
            return header_keys

        try:
            t_cpu_ms = float(row.get("CPUStartQPCTimeInMs") or row.get("CPUStartTimeInMs") or 0.0)
            time_in_ms = float(row.get("TimeInSeconds") or row.get("TimeInMs") or 0.0)
            bp_str = row.get("MsBetweenPresents", "NA")
            interval_ms = float(bp_str) if bp_str != "NA" else None
            in_api_str = row.get("MsInPresentAPI", "NA")
            ms_in_api = float(in_api_str) if in_api_str != "NA" else None
            if not math.isfinite(t_cpu_ms) or not math.isfinite(time_in_ms):
                raise ValueError("Non-finite PresentMon timestamp")
            if interval_ms is not None and not math.isfinite(interval_ms):
                raise ValueError("Non-finite MsBetweenPresents")
            if ms_in_api is not None and not math.isfinite(ms_in_api):
                raise ValueError("Non-finite MsInPresentAPI")
            present_mode = row.get("PresentMode")
        except (ValueError, TypeError):
            with self._lock:
                self.stats['invalid_rows'] += 1
            with self._capture_lock:
                if self._capture_active:
                    self._capture_raw_count += 1
                    self._capture_invalid_count += 1
            return header_keys

        normalized_mono_ts = t_cpu_ms / 1000.0

        quality = FrameQuality.VALID
        if self._last_cpu_start_ms is not None:
            delta_t = t_cpu_ms - self._last_cpu_start_ms
            if delta_t < -0.001:
                quality = FrameQuality.OUT_OF_ORDER
                with self._lock:
                    self.stats['out_of_order_events'] += 1
            elif delta_t == 0.0:
                quality = FrameQuality.DUPLICATE
                with self._lock:
                    self.stats['duplicate_events'] += 1

        self._last_cpu_start_ms = t_cpu_ms

        if quality == FrameQuality.VALID:
            with self._lock:
                self.stats['valid_frame_events'] += 1

        now_mono = time.monotonic()
        if self._context_detector is not None and (now_mono - self._last_context_time) >= PRESENTMON_CONTEXT_POLL_INTERVAL_S:
            try:
                c_snap = self._context_detector.query_context(self.target_pid)
                self._cached_context = c_snap.to_dict()
                self._last_context_time = now_mono
            except Exception:
                pass

        with self._lock:
            self._sequence_counter += 1
            seq_id = self._sequence_counter

        frame_sample = FrameTimeSample(
            timestamp=normalized_mono_ts,
            frame_time_ms=interval_ms,
            source="PRESENTMON_WDDM_PRESENT",
            quality=quality,
            sequence_id=seq_id,
            target_process_pid=self.target_pid,
            present_mode=present_mode,
            cpu_start_time_ms=t_cpu_ms,
            time_in_ms=time_in_ms,
            ms_in_present_api=ms_in_api,
            raw=row,
            context=self._cached_context
        )

        with self._lock:
            self._frame_buffer.append(frame_sample)
            stutter = self._detector.inspect_frame(frame_sample)
            if stutter:
                self._detected_stutters.append(stutter)
            self._snapshot_dirty = True

        # Fast path: only serialize frame JSON to disk while an active capture is recording.
        is_cap_valid = False
        if quality == FrameQuality.VALID:
            with self._capture_lock:
                is_cap_valid = bool(self._capture_active and self._capture_file)
        serialized_line = (json.dumps(frame_sample.to_dict()) + "\n") if is_cap_valid else None
        # Update capture counters and persist the valid frame atomically under a single
        # _capture_lock acquisition so stop_capture_stream() can never close _capture_file
        # between _capture_valid_count += 1 and writing the JSONL row.
        with self._capture_lock:
            if self._capture_active:
                self._capture_raw_count += 1
                if quality == FrameQuality.OUT_OF_ORDER:
                    self._capture_out_of_order_count += 1
                elif quality == FrameQuality.DUPLICATE:
                    self._capture_duplicate_count += 1
                elif quality == FrameQuality.VALID:
                    self._capture_valid_count += 1
                    if self._capture_first_frame_mono is None:
                        self._capture_first_frame_mono = time.monotonic()
                    if self._capture_file:
                        if serialized_line is None:
                            serialized_line = json.dumps(frame_sample.to_dict()) + "\n"
                        try:
                            self._capture_file.write(serialized_line)
                            self._capture_persisted_count += 1
                        except Exception as e:
                            self._capture_write_failures += 1
                            if self._capture_first_write_error is None:
                                self._capture_first_write_error = f"write_error: {e}"
        return header_keys

    def _update_snapshot(self):
        buf = self._frame_buffer
        if len(buf) > PRESENTMON_LIVE_PREVIEW_MAXLEN:
            tail = list(buf)[-PRESENTMON_LIVE_PREVIEW_MAXLEN:]
        else:
            tail = list(buf)
        times = [s.frame_time_ms for s in tail if s.quality == FrameQuality.VALID and s.frame_time_ms is not None]
        dist = FrameDistributionCalculator.calculate_distribution(times)
        quality = FrameQuality.VALID if self.stats['valid_frame_events'] > 0 else FrameQuality.UNAVAILABLE
        self._latest_snapshot = {
            'quality': quality.value,
            'source': f"PresentMon 2.3.1 (PID: {self.target_pid})",
            'distribution': dist,
            'recent_stutters': [s.to_dict() for s in self._detected_stutters[-RECENT_STUTTERS_SNAPSHOT_LIMIT:]],
            'total_stutters_detected': len(self._detected_stutters),
            'stats': dict(self.stats)
        }
        self._snapshot_dirty = False


atexit.register(PresentMonFrameWorker._atexit_cleanup)




