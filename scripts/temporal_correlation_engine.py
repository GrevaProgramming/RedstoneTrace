"""
Valinor Diagnostics - Temporal Correlation & Evidence Engine

Correlates PresentMon frame intervals, 1 Hz-ish subsystem telemetry and (when present) Java Flight
Recorder (JFR) evidence for severe frame-time hitches, and states - for every claim - what the
evidence is, how it is aligned in time, how much it can support, and what would discriminate between
the remaining explanations.

Design rules (each is covered by tests in tests/test_enhanced_hitch_investigation.py):

1. A frame's wall-time span is not assumed. The convention relating PresentMon's CPUStart timestamp to
   the interval MsBetweenPresents is *detected from the data* (consecutive CPUStart deltas), and the
   hitch window is [CPUStart, CPUStart + interval] when the data supports it.
2. Telemetry samples are matched by the *window they measured* ([t_mono - interval_s, t_mono]), never by
   "nearest timestamp"; the ratio between sample window and hitch length is carried with every value.
3. Missing data is never converted to a number. Absent telemetry stays None, absent JFR stays
   UNINSTRUMENTED_UNOBSERVED, and an absence claim ("CONFIRMED_ABSENT_EVENT") requires verified
   configuration, verified recording coverage and an aligned clock.
4. JFR event interval semantics are explicit: a safepoint Begin..End record is a *bounding window*, not a
   proven stop-the-world interval; a GC *cycle* is not a pause; samples are point snapshots of a subset
   of threads and their absence proves nothing about a thread.
5. PresentMon metrics are used only as far as their documented semantics (and invariants observed in the
   capture) allow; metrics that carry no information in a capture are barred from causal claims.
6. Correlation is never reported as dependency: worker-thread CPU alongside a hitch is at most a weak
   hypothesis unless a recorded synchronization edge exists.
"""

import os
import re
import sys
import json
import math
import statistics
import collections
from enum import Enum
from dataclasses import dataclass, field, asdict
from typing import Dict, List, Optional, Any, Tuple

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(_SCRIPTS_DIR)
ANALYSIS_OUTPUT_ROOT = os.path.join(REPO_ROOT, "analysis_output")
for _p in (REPO_ROOT, _SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from scripts.asynchronous_jfr_engine import JfrEventParser
except ImportError:  # pragma: no cover - alternate import root
    try:
        from asynchronous_jfr_engine import JfrEventParser
    except ImportError:
        JfrEventParser = None

ENGINE_VERSION = "2.0"
PRESENTMON_DOC_URL = "https://github.com/GameTechDev/PresentMon/blob/main/README-ConsoleApplication.md"

HITCH_THRESHOLD_MS = 100.0
RENDER_THREAD_NAME = "Render thread"
NEARBY_MARGIN_S = 1.0               # "nearby but not overlapping" horizon for JFR events
COVERAGE_EDGE_MARGIN_S = 1.0        # `jfr summary` reports whole-second Start/Duration
MIN_PAIRS_FOR_CONVENTION = 20
CONVENTION_TOLERANCE_MS = 0.25
GPU_BACKLOG_RPL_FRACTION = 0.25     # heuristic label threshold, not a measured physical limit
GPU_SPAN_COVERS_FRACTION = 0.80     # heuristic label threshold, not a measured physical limit
SAMPLE_STACK_SUMMARY_TOP_N = 5
DH_CONTRAST_POINTS = 5.0            # hitch-vs-non-hitch DH CPU difference treated as a visible elevation

KNOWN_MOD_PACKAGE_PREFIXES: List[Tuple[str, str, str]] = [
    ("com.seibel.distanthorizons", "distanthorizons", "Distant Horizons"),
    ("net.irisshaders.iris", "iris", "Iris Shaders"),
    ("net.coderbot.iris", "iris", "Iris Shaders"),
    ("me.jellysquid.mods.sodium", "sodium", "Sodium"),
    ("net.caffeinemc.mods.sodium", "sodium", "Sodium"),
    ("org.embeddedt.embeddium", "embeddium", "Embeddium"),
    ("me.jellysquid.mods.lithium", "lithium", "Lithium"),
    ("net.caffeinemc.mods.lithium", "lithium", "Lithium"),
    ("com.ishland.c2me", "c2me", "C2ME"),
    ("com.simibubi.create", "create", "Create"),
    ("dev.alienstoearth.paramax", "paramax", "ParaMax"),
    ("net.raphimc.immediatelyfast", "immediatelyfast", "ImmediatelyFast"),
    ("io.github.douira.glsl_transformer", "glsl_transformer", "GLSL Transformer (Iris)"),
    ("net.optifine", "optifine", "OptiFine"),
    ("com.mojang.blaze3d", "blaze3d", "Minecraft Blaze3D"),
    ("org.lwjgl", "lwjgl", "LWJGL Native"),
]


def _extract_installed_mods(metadata: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not isinstance(metadata, dict):
        return []
    inner = metadata.get('metadata') if isinstance(metadata.get('metadata'), dict) else {}
    mods = inner.get('installed_mods') or metadata.get('installed_mods') or []
    return [m for m in mods if isinstance(m, dict)]


INTERMEDIARY_CLASS_MAP: Dict[str, str] = {
    "net.minecraft.class_310": "MinecraftClient",
    "net.minecraft.class_1041": "Window",
    "net.minecraft.class_761": "WorldRenderer",
    "net.minecraft.class_757": "GameRenderer",
    "net.minecraft.class_638": "ClientWorld",
    "net.minecraft.class_1937": "World",
    "net.minecraft.class_3218": "ServerWorld",
    "net.minecraft.class_4538": "WorldView",
    "net.minecraft.class_1922": "BlockView",
    "net.minecraft.class_1920": "BlockRenderView",
    "net.minecraft.class_4543": "BiomeAccess",
    "net.minecraft.class_1959": "Biome",
    "net.minecraft.class_2841": "PalettedContainer",
    "net.minecraft.class_2826": "ChunkSection",
    "net.minecraft.class_2791": "Chunk",
    "net.minecraft.class_2818": "WorldChunk",
    "net.minecraft.class_631": "ClientChunkManager",
    "net.minecraft.class_2338": "BlockPos",
    "net.minecraft.class_5329": "BlockPos$Iterate",
    "net.minecraft.class_2680": "BlockState",
    "net.minecraft.class_3610": "FluidState",
    "net.minecraft.class_3568": "LightingProvider",
    "net.minecraft.class_702": "ParticleManager",
    "net.minecraft.class_703": "Particle",
    "net.minecraft.class_898": "EntityRenderDispatcher",
    "net.minecraft.class_824": "BlockEntityRenderDispatcher",
    "net.minecraft.class_1297": "Entity",
    "net.minecraft.class_1309": "LivingEntity",
    "net.minecraft.class_746": "ClientPlayerEntity",
    "net.minecraft.class_2586": "BlockEntity",
    "net.minecraft.class_4604": "Frustum",
    "net.minecraft.class_4587": "MatrixStack",
    "net.minecraft.class_4588": "VertexConsumer",
    "net.minecraft.class_287": "BufferBuilder",
    "net.minecraft.class_276": "Framebuffer",
    "net.minecraft.class_1060": "TextureManager",
    "net.minecraft.class_329": "InGameHud",
    "net.minecraft.class_437": "Screen",
    "net.minecraft.class_1140": "SoundSystem",
    "net.minecraft.class_1144": "SoundManager",
}

INTERMEDIARY_METHOD_MAP: Dict[str, str] = {
    "method_1523": "render",
    "method_1514": "run",
    "method_1574": "tick",
    "method_15998": "swapBuffers",
    "method_12331": "get",
    "method_12321": "get",
    "method_22393": "getBiome",
    "method_23753": "getBiome",
    "method_2941": "tickEntities",
    "method_2943": "doRandomBlockDisplayTicks",
    "method_22710": "render",
    "method_3188": "renderWorld",
    "method_3192": "render",
    "method_16359": "getBlockState",
    "method_38293": "getBlockState",
    "method_8320": "getBlockState",
    "method_8316": "getFluidState",
    "method_8402": "getChunk",
    "method_8500": "getWorldChunk",
    "method_12218": "getBlockState",
    "method_3057": "tick",
    "method_3049": "renderParticles",
    "method_3954": "render",
    "method_3555": "render",
    "method_1753": "render",
    "method_25394": "render",
    "method_4767": "tick",
    "method_4854": "tick",
}

_GENERIC_WRAPPER_PREFIXES = (
    "java.", "javax.", "jdk.", "sun.", "com.sun.", "org.apache.", "io.netty.", "com.google.",
    "it.unimi.dsi.fastutil.", "org.lwjgl.system.jni",
)


def _deobfuscate_mc_symbol(symbol: str) -> str:
    """Translate common Fabric Intermediary MC class/method names to readable labels."""
    if not symbol or not isinstance(symbol, str) or "net.minecraft.class_" not in symbol:
        return symbol
    parts = symbol.rsplit(".", 1)
    cls_part = parts[0]
    meth_part = parts[1] if len(parts) > 1 else ""
    cls_readable = INTERMEDIARY_CLASS_MAP.get(cls_part)
    meth_readable = INTERMEDIARY_METHOD_MAP.get(meth_part)
    if cls_readable and meth_readable:
        return f"{cls_readable}.{meth_readable} ({cls_part.rsplit('.', 1)[-1]}.{meth_part})"
    if cls_readable:
        return f"{cls_readable}.{meth_part}" if meth_part else cls_readable
    return symbol


def _summarize_render_call_stacks(render_samples: List[Dict[str, Any]],
                                  installed_mods: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Walk full call stacks on Render-thread JFR samples to uncover GL waits and mod callers."""
    gl_waits = {
        "gl_client_wait_sync": 0,
        "glfw_swap_buffers": 0,
        "glfw_poll_events": 0,
        "gl_finish_flush": 0,
        "gl_draw_iris": 0,
        "gl_draw_dh": 0,
        "gl_draw_other": 0,
    }
    caller_chains: collections.Counter = collections.Counter()
    wait_callers: collections.Counter = collections.Counter()
    mc_subsystems: collections.Counter = collections.Counter()

    for s in render_samples:
        frames = s.get("frames") or []
        if not isinstance(frames, list) or not frames:
            continue
        joined = " | ".join(str(f) for f in frames[:12])
        if "nglClientWaitSync" in joined or "glClientWaitSync" in joined:
            gl_waits["gl_client_wait_sync"] += 1
            caller = next((f for f in frames[1:8] if "GL32" not in f and "JNI" not in f), frames[0])
            wait_callers[f"glClientWaitSync <- {_deobfuscate_mc_symbol(caller)}"] += 1
        elif "glfwSwapBuffers" in joined:
            gl_waits["glfw_swap_buffers"] += 1
            caller = next((f for f in frames[1:8] if "GLFW" not in f and "JNI" not in f), frames[0])
            wait_callers[f"glfwSwapBuffers <- {_deobfuscate_mc_symbol(caller)}"] += 1
        elif "glfwPollEvents" in joined:
            gl_waits["glfw_poll_events"] += 1
            caller = next((f for f in frames[1:8] if "GLFW" not in f and "JNI" not in f), frames[0])
            wait_callers[f"glfwPollEvents <- {_deobfuscate_mc_symbol(caller)}"] += 1
        elif "nglFinish" in joined or "glFinish" in joined:
            gl_waits["gl_finish_flush"] += 1
        elif "nglDrawElements" in joined or "glMultiDraw" in joined or "nglMultiDraw" in joined:
            jlow = joined.lower()
            if "distanthorizons" in jlow:
                gl_waits["gl_draw_dh"] += 1
            elif "iris" in jlow or "coderbot" in jlow:
                gl_waits["gl_draw_iris"] += 1
            else:
                gl_waits["gl_draw_other"] += 1

        top0 = str(frames[0])
        top0_low = top0.lower()
        meaningful = top0
        if top0_low.startswith(_GENERIC_WRAPPER_PREFIXES) or ".ngl" in top0_low:
            for fr in frames[1:12]:
                fr_low = str(fr).lower()
                if not fr_low.startswith(_GENERIC_WRAPPER_PREFIXES) and ".ngl" not in fr_low:
                    meaningful = str(fr)
                    break
        chain_lbl = (
            f"{_deobfuscate_mc_symbol(top0)} <- {_deobfuscate_mc_symbol(meaningful)}"
            if meaningful != top0 else _deobfuscate_mc_symbol(top0)
        )
        caller_chains[chain_lbl] += 1

        for fr in frames[:10]:
            deobf = _deobfuscate_mc_symbol(str(fr))
            if deobf != str(fr):
                mc_subsystems[deobf] += 1
                break

    return {
        "sample_count": len(render_samples),
        "gl_waits": gl_waits,
        "top_wait_callers": wait_callers.most_common(5),
        "top_caller_chains": caller_chains.most_common(8),
        "top_mc_subsystems": mc_subsystems.most_common(6),
    }


def _attribute_symbol_to_mod(symbol: str, installed_mods: List[Dict[str, Any]],
                             include_engine_libs: bool = False,
                             _cache: Optional[Dict[str, Optional[Dict[str, str]]]] = None) -> Optional[Dict[str, str]]:
    """Map a Java class/method string to a known mod or installed_mods entry."""
    if not symbol or not isinstance(symbol, str):
        return None
    if _cache is not None and symbol in _cache:
        return _cache[symbol]
    sym_low = symbol.lower()
    # Skip JDK / standard library frames
    if sym_low.startswith(("java.", "javax.", "jdk.", "sun.", "com.sun.", "org.apache.", "io.netty.", "com.google.")):
        if _cache is not None:
            _cache[symbol] = None
        return None

    # 1. Check installed_mods package_hints first if provided by collector
    for m in installed_mods:
        hints = m.get('package_hints') or m.get('packages') or []
        if isinstance(hints, list):
            for h in hints:
                if isinstance(h, str) and len(h) >= 4 and sym_low.startswith(h.lower()):
                    res = {
                        "mod_id": str(m.get('mod_id') or ''),
                        "mod_name": str(m.get('name') or m.get('mod_id') or 'Unknown Mod'),
                        "version": str(m.get('version') or ''),
                    }
                    if _cache is not None:
                        _cache[symbol] = res
                    return res

    # 2. Check curated known mod package prefixes (longest match first)
    best_match = None
    for prefix, mod_id, display_name in KNOWN_MOD_PACKAGE_PREFIXES:
        if sym_low.startswith(prefix):
            if not include_engine_libs and mod_id in ("blaze3d", "lwjgl"):
                if _cache is not None:
                    _cache[symbol] = None
                return None
            if best_match is None or len(prefix) > len(best_match[0]):
                best_match = (prefix, mod_id, display_name)
    if best_match:
        _, mod_id, display_name = best_match
        exact = None
        fallback = None
        for m in installed_mods:
            mid = str(m.get('mod_id') or '').lower()
            mname = str(m.get('name') or '').lower()
            if mid == mod_id:
                exact = m
                break
            if fallback is None and (mod_id in mid or mod_id in mname):
                fallback = m
        chosen = exact or fallback
        if chosen:
            res = {
                "mod_id": str(chosen.get('mod_id') or mod_id),
                "mod_name": str(chosen.get('name') or display_name),
                "version": str(chosen.get('version') or ''),
            }
        else:
            res = {"mod_id": mod_id, "mod_name": display_name, "version": ""}
        if _cache is not None:
            _cache[symbol] = res
        return res

    # 3. Dynamic token match against installed_mods mod_id (for non-generic mod IDs >= 5 chars)
    if sym_low.startswith("net.minecraft."):
        if _cache is not None:
            _cache[symbol] = None
        return None
    pkg_tokens = set(sym_low.split(".")[:5])
    for m in installed_mods:
        mid = str(m.get('mod_id') or '').lower().strip()
        if len(mid) >= 5 and mid not in ("fabric", "forge", "neoforge", "quilt", "minecraft", "common", "client", "server"):
            if mid in pkg_tokens:
                res = {
                    "mod_id": str(m.get('mod_id') or mid),
                    "mod_name": str(m.get('name') or mid),
                    "version": str(m.get('version') or ''),
                }
                if _cache is not None:
                    _cache[symbol] = res
                return res
    if _cache is not None:
        _cache[symbol] = None
    return None


# ======================================================================================
# Enums & data structures
# ======================================================================================

class MetricDomain(Enum):
    CPU_SUBMISSION = "CPU_SUBMISSION"
    CPU_APPLICATION = "CPU_APPLICATION"
    GPU_EXECUTION = "GPU_EXECUTION"
    DISPLAY_PRESENTATION = "DISPLAY_PRESENTATION"


class HitchPattern(Enum):
    ISOLATED_SPIKE = "ISOLATED_SPIKE"
    CONSECUTIVE_SLOW_FRAMES = "CONSECUTIVE_SLOW_FRAMES"
    SUSTAINED_DEGRADATION = "SUSTAINED_DEGRADATION"
    DEGRADATION_ENTRY = "DEGRADATION_ENTRY"
    DEGRADATION_RECOVERY = "DEGRADATION_RECOVERY"


class EventObservationState(Enum):
    CONFIRMED_OVERLAPPING_EVENT = "CONFIRMED_OVERLAPPING_EVENT"
    POSSIBLE_OVERLAP_WITHIN_ALIGNMENT_UNCERTAINTY = "POSSIBLE_OVERLAP_WITHIN_ALIGNMENT_UNCERTAINTY"
    NEARBY_NOT_OVERLAPPING = "NEARBY_NOT_OVERLAPPING"
    SAMPLED_EVIDENCE_IN_WINDOW = "SAMPLED_EVIDENCE_IN_WINDOW"
    NO_SAMPLES_IN_WINDOW = "NO_SAMPLES_IN_WINDOW"
    CONFIRMED_ABSENT_EVENT = "CONFIRMED_ABSENT_EVENT"
    INSUFFICIENT_COVERAGE = "INSUFFICIENT_COVERAGE"
    EVENT_TYPE_NOT_ENABLED = "EVENT_TYPE_NOT_ENABLED"
    CONFIG_UNVERIFIED = "CONFIG_UNVERIFIED"
    CLOCK_UNALIGNED = "CLOCK_UNALIGNED"
    UNINSTRUMENTED_UNOBSERVED = "UNINSTRUMENTED_UNOBSERVED"


class FindingConfidence(Enum):
    CONFIRMED_OBSERVATION = "CONFIRMED_OBSERVATION"
    STRONGLY_SUPPORTED_INFERENCE = "STRONGLY_SUPPORTED_INFERENCE"
    WEAK_HYPOTHESIS = "WEAK_HYPOTHESIS"
    UNRESOLVED = "UNRESOLVED"


_S = EventObservationState
# States from which an absence claim can legitimately be made.
ADEQUATE_ABSENCE_STATES = (_S.CONFIRMED_ABSENT_EVENT, _S.NEARBY_NOT_OVERLAPPING)
# Precedence used when summarising several groups that could not support an absence claim.
_NEGATIVE_PRECEDENCE = (_S.CLOCK_UNALIGNED, _S.INSUFFICIENT_COVERAGE, _S.EVENT_TYPE_NOT_ENABLED,
                        _S.CONFIG_UNVERIFIED, _S.NO_SAMPLES_IN_WINDOW)


@dataclass
class FrameContextTimeline:
    # --- traceability -------------------------------------------------------------
    sequence_id: int
    source_file: str
    source_line: Optional[int]
    timestamp_mono: float                 # PresentMon CPUStartQPCTimeInMs / 1000 (monotonic seconds)
    frame_interval_ms: float
    window_start_mono: float
    window_end_mono: float
    window_convention: str                # FORWARD | BACKWARD | UNRESOLVED_UNION
    clock_domain: str
    hitch_pattern: HitchPattern
    preceding_intervals_ms: List[float]
    following_intervals_ms: List[float]
    interval_to_median_ratio: Optional[float]
    # --- PresentMon (raw, unmodified numbers) --------------------------------------
    present_mode: str
    ms_between_presents: Optional[float] = None
    ms_between_display_change: Optional[float] = None
    ms_cpu_busy: Optional[float] = None
    ms_cpu_wait: Optional[float] = None
    ms_gpu_latency: Optional[float] = None
    ms_gpu_time: Optional[float] = None
    ms_gpu_busy: Optional[float] = None
    ms_gpu_wait: Optional[float] = None
    ms_render_present_latency: Optional[float] = None
    # --- derived GPU-span geometry (offsets from CPUStart, ms) ------------------------
    gpu_span_start_offset_ms: Optional[float] = None
    gpu_span_end_offset_ms: Optional[float] = None
    gpu_span_beyond_interval_ms: Optional[float] = None
    gpu_busy_fraction_of_interval: Optional[float] = None
    gpu_pattern: str = "UNKNOWN"
    # --- metric validation flags --------------------------------------------------
    gpu_time_identity_residual_ms: Optional[float] = None
    gpu_span_identity_residual_ms: Optional[float] = None
    gpu_wait_exceeds_cpu_interval: bool = False
    cpu_busy_equals_present_interval: bool = False
    cpu_wait_uninstrumented_default: bool = False
    alignment_uncertainty_ms: Optional[float] = None
    display_delta_ms: Optional[float] = None
    mode_switch_detected: bool = False
    # --- subsystem telemetry (window averages, never instantaneous) -------------------
    telemetry_state: str = "NO_TELEMETRY"
    telemetry_samples: List[Dict[str, Any]] = field(default_factory=list)
    telemetry_dilution_ratio: Optional[float] = None
    aligned_sample_idx: Optional[int] = None
    render_thread_cpu_pct: Optional[float] = None
    dh_loader_cpu_pct: Optional[float] = None
    dh_lod_builder_cpu_pct: Optional[float] = None
    process_cpu_pct: Optional[float] = None
    e_cores_avg_pct: Optional[float] = None
    p_cores_avg_pct: Optional[float] = None
    heap_used_mb: Optional[float] = None
    # --- JFR evidence ----------------------------------------------------------------
    jfr_groups: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    jfr_observation_state: EventObservationState = EventObservationState.UNINSTRUMENTED_UNOBSERVED
    # --- In-game valinor-probe + ETW hitch alignment ---------------------------------
    probe_frame: Optional[int] = None
    probe_render_ms: Optional[float] = None
    probe_gl_gpu_ms: Optional[float] = None
    probe_dominant_cpu_phase: Optional[str] = None
    probe_dominant_gpu_pass: Optional[str] = None
    probe_phase_ms: Dict[str, float] = field(default_factory=dict)
    probe_gpu_pass_ms: Dict[str, float] = field(default_factory=dict)
    probe_spark_snapshot: Optional[Dict[str, Any]] = None
    etw_off_cpu_wait_ms: Optional[float] = None
    etw_preempt_ms: Optional[float] = None
    raw_record: Dict[str, Any] = field(default_factory=dict)

    # Convenience accessors used by reports/tests
    def group_state(self, group: str) -> Optional[EventObservationState]:
        g = self.jfr_groups.get(group)
        return g.get('state') if g else None

    @property
    def overlapping_safepoint_ms(self) -> Optional[float]:
        g = self.jfr_groups.get('safepoint_window')
        return g.get('overlap_ms') if g else None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d['hitch_pattern'] = self.hitch_pattern.value
        d['jfr_observation_state'] = self.jfr_observation_state.value
        d['jfr_groups'] = {k: {**v, 'state': v['state'].value if isinstance(v.get('state'), EventObservationState) else v.get('state')}
                           for k, v in self.jfr_groups.items()}
        return d


@dataclass
class DiagnosticFinding:
    finding_id: str
    title: str
    statement: str
    confidence: FindingConfidence
    evidence_points: List[str]
    competing_explanations: List[str]
    limitations: List[str]
    next_discriminating_observation: str
    source_records: List[int] = field(default_factory=list)
    calculation: str = ""
    clock_domain: str = ""
    coverage_notes: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d['confidence'] = self.confidence.value
        return d


# ======================================================================================
# PresentMon metric semantics
# ======================================================================================

# Definitions are quoted from README-ConsoleApplication.md (PresentMon 2.x), fetched 2026-10-30.
METRIC_SEMANTICS: Dict[str, Dict[str, Any]] = {
    "MsBetweenPresents": {
        "domain": MetricDomain.CPU_SUBMISSION.value,
        "documented": "The time between this Present() call and the previous one, in milliseconds.",
        "status": "DOCUMENTED", "causal_use": "allowed",
        "note": "Length of the interval; says nothing about what happened inside it."},
    "MsGPUBusy": {
        "domain": MetricDomain.GPU_EXECUTION.value,
        "documented": "How long the GPU was actively working on this frame (i.e., the time during which at "
                      "least one GPU engine is executing work from the target process).",
        "status": "DOCUMENTED", "causal_use": "allowed",
        "note": "Counts only the target process's GPU engine work. GPU time used by other processes "
                "(DWM, other applications) is NOT busy time here."},
    "MsGPUTime": {
        "domain": MetricDomain.GPU_EXECUTION.value,
        "documented": "The total amount of time that GPU was working on this frame.",
        "status": "DOCUMENTED_AMBIGUOUS", "causal_use": "restricted",
        "note": "The README wording does not say whether this is a span or a sum. Cross-field identities in the "
                "capture (GPULatency + GPUTime == MsBetweenPresents + MsRenderPresentLatency) are consistent "
                "with a SPAN from first GPU activity to GPU completion, positioned relative to CPUStart. "
                "That is consistency with the documented definitions of other columns, not independent proof."},
    "MsGPUWait": {
        "domain": MetricDomain.GPU_EXECUTION.value,
        "documented": "How long the GPU was idle while working on this frame.",
        "status": "DOCUMENTED", "causal_use": "restricted",
        "note": "Idle time inside the frame's GPU span, relative to the target process's work. The cause of the "
                "idleness (CPU not submitting, fence/compositor/present waits, other processes using the GPU) is "
                "not identified by this column."},
    "MsGPULatency": {
        "domain": MetricDomain.GPU_EXECUTION.value,
        "documented": "How long it took from the start of this frame until the GPU started working on it.",
        "status": "DOCUMENTED", "causal_use": "allowed", "note": "Offset of the GPU span start from CPUStart."},
    "MsRenderPresentLatency": {
        "domain": MetricDomain.GPU_EXECUTION.value,
        "documented": "The time between the Present() call and when GPU work for this frame completed, in milliseconds.",
        "status": "DOCUMENTED", "causal_use": "allowed",
        "note": "GPU completion relative to the Present call; large values mean the GPU finished well after Present."},
    "MsCPUBusy": {
        "domain": MetricDomain.CPU_APPLICATION.value,
        "documented": "How long the CPU spent working on this frame before presenting it.",
        "status": "DOCUMENTED", "causal_use": "allowed",
        "note": "Becomes uninformative if it equals MsBetweenPresents in every frame (see capture checks)."},
    "MsCPUWait": {
        "domain": MetricDomain.CPU_APPLICATION.value,
        "documented": "How long the CPU spent waiting before starting the next frame.",
        "status": "DOCUMENTED", "causal_use": "allowed",
        "note": "Becomes uninformative if it is constant zero in every frame (see capture checks)."},
    "MsInPresentAPI": {
        "domain": MetricDomain.CPU_SUBMISSION.value,
        "documented": "The time spent inside the Present() call, in milliseconds.",
        "status": "DOCUMENTED", "causal_use": "allowed",
        "note": "Becomes uninformative if constant zero; cannot then rule out blocking inside Present."},
    "MsBetweenDisplayChange": {
        "domain": MetricDomain.DISPLAY_PRESENTATION.value,
        "documented": "How long the previous frame was displayed before this Present() was displayed, in milliseconds.",
        "status": "DOCUMENTED", "causal_use": "restricted",
        "note": "A delta between DISPLAY times of consecutive frames, not between Present calls; per-frame it can "
                "differ from MsBetweenPresents by tens of ms, so it is a pacing cross-check, not the same interval."},
}


def _f(value: Any) -> Optional[float]:
    if value is None or value == "NA" or value == "":
        return None
    try:
        v = float(value)
    except (ValueError, TypeError):
        return None
    return v if math.isfinite(v) else None


def _median(xs: List[float]) -> Optional[float]:
    return statistics.median(xs) if xs else None


def _percentile(sorted_xs: List[float], p: float) -> Optional[float]:
    n = len(sorted_xs)
    if n == 0:
        return None
    k = (n - 1) * (p / 100.0)
    lo = int(k)
    hi = min(lo + 1, n - 1)
    return sorted_xs[lo] + (k - lo) * (sorted_xs[hi] - sorted_xs[lo])


def _round(v: Optional[float], nd: int = 2) -> Optional[float]:
    return round(v, nd) if v is not None else None


class MetricDomainValidator:
    """Per-frame derivations/validation and capture-level semantic checks for PresentMon 2.x rows."""

    @staticmethod
    def validate_frame_record(raw: Dict[str, Any]) -> Dict[str, Any]:
        mbp = _f(raw.get("MsBetweenPresents"))
        mbdc = _f(raw.get("MsBetweenDisplayChange"))
        cpub = _f(raw.get("MsCPUBusy"))
        cpuw = _f(raw.get("MsCPUWait"))
        gpul = _f(raw.get("MsGPULatency"))
        gput = _f(raw.get("MsGPUTime"))
        gpub = _f(raw.get("MsGPUBusy"))
        gpuw = _f(raw.get("MsGPUWait"))
        rpl = _f(raw.get("MsRenderPresentLatency"))
        pmode = raw.get("PresentMode", "UNKNOWN") or "UNKNOWN"

        gpu_time_resid = (gput - (gpub + gpuw)) if None not in (gput, gpub, gpuw) else None
        gpu_span_resid = ((gpul + gput) - (mbp + rpl)) if None not in (gpul, gput, mbp, rpl) else None
        gpu_domain_valid = gpu_time_resid is None or abs(gpu_time_resid) <= 1.5

        span_start = gpul
        span_end = (gpul + gput) if (gpul is not None and gput is not None) else None
        span_beyond = (span_end - mbp) if (span_end is not None and mbp is not None) else None

        if None in (gpub, gput, rpl, mbp) or mbp <= 0:
            gpu_pattern = "UNKNOWN"
        elif rpl > GPU_BACKLOG_RPL_FRACTION * mbp:
            gpu_pattern = "GPU_COMPLETES_AFTER_PRESENT"
        elif gput >= GPU_SPAN_COVERS_FRACTION * mbp:
            gpu_pattern = "GPU_SPAN_COVERS_INTERVAL"
        else:
            gpu_pattern = "GPU_SPAN_SHORT"

        return {
            'ms_between_presents': mbp,
            'ms_between_display_change': mbdc,
            'ms_cpu_busy': cpub,
            'ms_cpu_wait': cpuw,
            'ms_gpu_latency': gpul,
            'ms_gpu_time': gput,
            'ms_gpu_busy': gpub,
            'ms_gpu_wait': gpuw,
            'ms_render_present_latency': rpl,
            'present_mode': pmode,
            'gpu_domain_valid': gpu_domain_valid,
            'gpu_time_identity_residual_ms': gpu_time_resid,
            'gpu_span_identity_residual_ms': gpu_span_resid,
            'gpu_span_start_offset_ms': span_start,
            'gpu_span_end_offset_ms': span_end,
            'gpu_span_beyond_interval_ms': span_beyond,
            'gpu_busy_fraction_of_interval': (gpub / mbp) if (gpub is not None and mbp and mbp > 0) else None,
            'gpu_pattern': gpu_pattern,
            # GPUWait can legitimately exceed MsBetweenPresents: they measure different intervals.
            'gpu_wait_exceeds_cpu_interval': bool(gpuw is not None and mbp is not None and gpuw > mbp),
            'cpu_busy_equals_present_interval': bool(cpub is not None and mbp is not None and abs(cpub - mbp) < 0.001),
            'cpu_wait_uninstrumented_default': bool(cpuw == 0.0 and cpub is not None and mbp is not None and abs(cpub - mbp) < 0.001),
            'display_delta_ms': (mbdc - mbp) if (mbdc is not None and mbp is not None) else None,
            'is_composed': ("Composed" in pmode) or ("Copy" in pmode),
        }

    @classmethod
    def capture_level_checks(cls, frames: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Evaluates invariants over a whole capture; these gate which metrics may support causal claims."""
        n = 0
        gt_resid: List[float] = []
        span_resid: List[float] = []
        cpub_eq = cpuw_nonzero = cpuw_seen = inapi_nonzero = inapi_seen = 0
        gw_gt = gt_gt = span_beyond_n = 0
        modes: Dict[str, int] = collections.Counter()
        flip_dc: List[float] = []
        comp_dc: List[float] = []
        for fr in frames:
            raw = fr.get('raw') or {}
            v = cls.validate_frame_record(raw)
            n += 1
            modes[v['present_mode']] += 1
            if v['gpu_time_identity_residual_ms'] is not None:
                gt_resid.append(abs(v['gpu_time_identity_residual_ms']))
            if v['gpu_span_identity_residual_ms'] is not None:
                span_resid.append(abs(v['gpu_span_identity_residual_ms']))
            cpub_eq += 1 if v['cpu_busy_equals_present_interval'] else 0
            if v['ms_cpu_wait'] is not None:
                cpuw_seen += 1
                cpuw_nonzero += 1 if v['ms_cpu_wait'] != 0.0 else 0
            inapi = _f(raw.get("MsInPresentAPI"))
            if inapi is not None:
                inapi_seen += 1
                inapi_nonzero += 1 if inapi != 0.0 else 0
            gw_gt += 1 if v['gpu_wait_exceeds_cpu_interval'] else 0
            if v['ms_gpu_time'] is not None and v['ms_between_presents'] is not None and v['ms_gpu_time'] > v['ms_between_presents']:
                gt_gt += 1
            if v['gpu_span_beyond_interval_ms'] is not None and v['gpu_span_beyond_interval_ms'] > 0.5:
                span_beyond_n += 1
            if v['display_delta_ms'] is not None:
                (comp_dc if v['is_composed'] else flip_dc).append(abs(v['display_delta_ms']))

        def _stats(xs: List[float]) -> Optional[Dict[str, float]]:
            if not xs:
                return None
            s = sorted(xs)
            return {'n': len(s), 'median_abs_ms': round(statistics.median(s), 2),
                    'p95_abs_ms': round(_percentile(s, 95), 2), 'max_abs_ms': round(s[-1], 2)}

        return {
            'frames': n,
            'present_modes': dict(modes),
            'gpu_time_identity_max_residual_ms': round(max(gt_resid), 6) if gt_resid else None,
            'gpu_time_identity_frames_checked': len(gt_resid),
            'gpu_span_identity_max_residual_ms': round(max(span_resid), 6) if span_resid else None,
            'gpu_span_identity_frames_checked': len(span_resid),
            'cpu_busy_equals_present_interval_frames': cpub_eq,
            'cpu_wait_frames_seen': cpuw_seen,
            'cpu_wait_nonzero_frames': cpuw_nonzero,
            'in_present_api_frames_seen': inapi_seen,
            'in_present_api_nonzero_frames': inapi_nonzero,
            'gpu_wait_exceeds_interval_frames': gw_gt,
            'gpu_time_exceeds_interval_frames': gt_gt,
            'gpu_span_ends_after_present_frames': span_beyond_n,
            'display_change_minus_present_flip_frames': _stats(flip_dc),
            'display_change_minus_present_composed_frames': _stats(comp_dc),
        }

    @classmethod
    def evaluate_semantics(cls, checks: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        """Applies capture-level invariants to the semantics registry (data may downgrade a metric)."""
        out = {k: dict(v) for k, v in METRIC_SEMANTICS.items()}
        n = checks.get('frames', 0)
        if n and checks.get('cpu_busy_equals_present_interval_frames') == n:
            out['MsCPUBusy'].update(status="OBSERVED_INVARIANT_NO_INFORMATION", causal_use="forbidden",
                                    evidence=f"equals MsBetweenPresents in {n}/{n} frames")
        if checks.get('cpu_wait_frames_seen') and checks.get('cpu_wait_nonzero_frames') == 0:
            out['MsCPUWait'].update(status="OBSERVED_INVARIANT_NO_INFORMATION", causal_use="forbidden",
                                    evidence=f"0.0 in {checks['cpu_wait_frames_seen']}/{checks['cpu_wait_frames_seen']} frames")
        if checks.get('in_present_api_frames_seen') and checks.get('in_present_api_nonzero_frames') == 0:
            out['MsInPresentAPI'].update(status="OBSERVED_INVARIANT_NO_INFORMATION", causal_use="forbidden",
                                         evidence=f"0.0 in {checks['in_present_api_frames_seen']} frames")
        resid = checks.get('gpu_time_identity_max_residual_ms')
        if resid is not None and resid < 1e-3:
            out['MsGPUWait'].update(status="DERIVED_GPUTIME_MINUS_GPUBUSY", causal_use="restricted",
                                    evidence=f"MsGPUTime-(MsGPUBusy+MsGPUWait) max residual {resid} ms over "
                                             f"{checks['gpu_time_identity_frames_checked']} frames; no independent information")
        return out


def metric_usable_for_causal_claim(semantics: Dict[str, Dict[str, Any]], metric: str) -> bool:
    """Only metrics whose causal_use is 'allowed' may be cited as support for a causal statement."""
    return semantics.get(metric, {}).get('causal_use') == 'allowed'


# ======================================================================================
# Frame window convention, telemetry windows, clock alignment
# ======================================================================================

def detect_window_convention(frames: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Determines which time span a frame record describes, from the data itself.

    FORWARD  : timestamp(N+1) - timestamp(N) == interval(N)  -> frame N spans [ts(N), ts(N)+interval(N)]
    BACKWARD : timestamp(N+1) - timestamp(N) == interval(N+1)-> frame N spans [ts(N)-interval(N), ts(N)]
    Only the matching convention tiles consecutive frames without gaps/overlaps. If both match about
    equally (near-constant intervals) or neither does, the result is UNRESOLVED and callers must use a
    conservative union window.
    """
    fwd = bwd = pairs = 0
    for a, b in zip(frames, frames[1:]):
        sa, sb = a.get('sequence_id'), b.get('sequence_id')
        if sa is not None and sb is not None and sb != sa + 1:
            continue
        ta, tb = a.get('timestamp'), b.get('timestamp')
        fa, fb = a.get('frame_time_ms'), b.get('frame_time_ms')
        if None in (ta, tb, fa, fb):
            continue
        dt_ms = (tb - ta) * 1000.0
        pairs += 1
        fwd += 1 if abs(dt_ms - fa) <= CONVENTION_TOLERANCE_MS else 0
        bwd += 1 if abs(dt_ms - fb) <= CONVENTION_TOLERANCE_MS else 0
    convention = "UNRESOLVED_UNION"
    if pairs >= MIN_PAIRS_FOR_CONVENTION:
        ff, bf = fwd / pairs, bwd / pairs
        if ff >= 0.95 and ff >= bf + 0.05:
            convention = "FORWARD"
        elif bf >= 0.95 and bf >= ff + 0.05:
            convention = "BACKWARD"
    return {'convention': convention, 'pairs': pairs, 'forward_matches': fwd, 'backward_matches': bwd}


def frame_window(ts: float, interval_ms: float, convention: str) -> Tuple[float, float]:
    iv = interval_ms / 1000.0
    if convention == "FORWARD":
        return ts, ts + iv
    if convention == "BACKWARD":
        return ts - iv, ts
    return ts - iv, ts + iv  # conservative union when the convention cannot be established


def build_telemetry_windows(samples: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    A subsystem sample's CPU/thread percentages are deltas over the interval since the previous sample, so
    it measured [t_mono - interval_s, t_mono]. Samples without an explicit interval default to delta with
    the adjacent sample or nominal 1.0 s.
    """
    out = []
    for idx, s in enumerate(samples):
        t = s.get('t_mono')
        if not isinstance(t, (int, float)) or not math.isfinite(t) or t <= 0:
            continue
        iv = s.get('interval_s')
        if not (isinstance(iv, (int, float)) and math.isfinite(iv) and iv > 0):
            if idx > 0 and isinstance(samples[idx - 1].get('t_mono'), (int, float)):
                dt = t - samples[idx - 1]['t_mono']
                iv = dt if dt > 0 else 1.0
            elif idx + 1 < len(samples) and isinstance(samples[idx + 1].get('t_mono'), (int, float)):
                dt = samples[idx + 1]['t_mono'] - t
                iv = dt if dt > 0 else 1.0
            else:
                iv = 1.0
        known = isinstance(iv, (int, float)) and math.isfinite(iv) and iv > 0
        out.append({'idx': idx, 'seq': s.get('seq'), 'start': (t - iv) if known else t, 'end': t,
                    'len_ms': (iv * 1000.0) if known else 0.0, 'window_known': bool(known)})
    return out


@dataclass
class ClockAlignment:
    offset_used: Optional[float] = None       # wall_epoch - monotonic, seconds
    source: str = "NONE"
    telemetry_offset_median: Optional[float] = None
    telemetry_offset_spread_ms: Optional[float] = None
    summary_offset: Optional[float] = None
    summary_vs_telemetry_discrepancy_ms: Optional[float] = None
    uncertainty_ms: Optional[float] = None    # measured LOWER bound on alignment error
    quantified: bool = False
    notes: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def compute_clock_alignment(telemetry: List[Dict[str, Any]],
                            summary_offset: Optional[float],
                            override_ms: Optional[float] = None) -> ClockAlignment:
    """
    wall<->monotonic offset measured from the telemetry stream (timestamp - t_mono per sample). Its spread
    and its disagreement with the JFR runner's own anchor are MEASURED, so they bound (from below) the
    alignment error of Python's clocks. The JVM's own wall-clock mapping for JFR timestamps cannot be
    measured from captured data; the note below says so, and `quantified` only reflects measured parts.
    """
    ca = ClockAlignment(summary_offset=summary_offset)
    offs = [s['timestamp'] - s['t_mono'] for s in telemetry
            if isinstance(s.get('timestamp'), (int, float)) and isinstance(s.get('t_mono'), (int, float)) and s['t_mono'] > 0]
    comps: List[float] = []
    if offs:
        ca.telemetry_offset_median = statistics.median(offs)
        ca.telemetry_offset_spread_ms = (max(offs) - min(offs)) * 1000.0
        comps.append(ca.telemetry_offset_spread_ms)
    if ca.telemetry_offset_median is not None:
        ca.offset_used, ca.source = ca.telemetry_offset_median, "TELEMETRY_MEDIAN"
    elif summary_offset is not None:
        ca.offset_used, ca.source = summary_offset, "JFR_SUMMARY_ANCHOR"
    if ca.telemetry_offset_median is not None and summary_offset is not None:
        ca.summary_vs_telemetry_discrepancy_ms = abs(summary_offset - ca.telemetry_offset_median) * 1000.0
        comps.append(ca.summary_vs_telemetry_discrepancy_ms)
    if override_ms is not None:
        comps.append(float(override_ms))
    if comps:
        ca.uncertainty_ms = max(comps)
        ca.quantified = True
    ca.notes.append("Uncertainty is a measured lower bound for Python wall/monotonic consistency only; the JVM's own "
                    "wall-clock mapping of JFR timestamps cannot be measured from the captured data.")
    if ca.offset_used is None:
        ca.notes.append("No wall<->monotonic offset available: JFR events cannot be placed on the frame timeline.")
    return ca


# ======================================================================================
# JFR evidence correlation
# ======================================================================================

_SETTING_RE = re.compile(r"^(jdk\.[A-Za-z0-9_]+)#([A-Za-z]+)=(.+)$")
_TIME_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ns|us|ms|s)?\s*$")
_TIME_UNIT_MS = {'ns': 1e-6, 'us': 1e-3, 'ms': 1.0, 's': 1000.0, None: 1.0}


def parse_requested_settings(lines: List[str]) -> Dict[str, Dict[str, Any]]:
    cfg: Dict[str, Dict[str, Any]] = {}
    for line in lines or []:
        m = _SETTING_RE.match(str(line).strip())
        if not m:
            continue
        typ, key, val = m.groups()
        d = cfg.setdefault(typ, {})
        if key == 'enabled':
            d['enabled'] = val.strip().lower() == 'true'
        elif key in ('threshold', 'period'):
            tm = _TIME_RE.match(val)
            if tm:
                d[key + '_ms'] = float(tm.group(1)) * _TIME_UNIT_MS[tm.group(2)]
    return cfg


def _as_dict(summary: Any) -> Optional[Dict[str, Any]]:
    if summary is None:
        return None
    if isinstance(summary, dict):
        return summary
    if hasattr(summary, 'to_dict'):
        return summary.to_dict()
    return asdict(summary)


# group -> (JFR event types that must be enabled, evidence class, strict stop-the-world?)
JFR_GROUPS: Dict[str, Dict[str, Any]] = {
    'safepoint_window': {'types': ['jdk.SafepointBegin', 'jdk.SafepointEnd'], 'evidence': 'BOUNDING_WINDOW',
                         'label': 'Safepoint Begin..End window (strict stop-the-world portion NOT established)',
                         'stall': True},
    'vm_operation_at_safepoint': {'types': ['jdk.ExecuteVMOperation'], 'evidence': 'EXECUTING_UNDER_SAFEPOINT',
                                  'label': 'VM operation executing under a safepoint', 'stall': True},
    'gc_pause': {'types': ['jdk.GCPhasePause'], 'evidence': 'GC_PAUSE_INTERVAL',
                 'label': 'GC phase pause interval', 'stall': True},
    'gc_cycle': {'types': ['jdk.GarbageCollection'], 'evidence': 'ACTIVITY_WINDOW',
                 'label': 'GC cycle window (concurrent work; mutator threads may be running)', 'stall': False},
    'render_thread_park': {'types': ['jdk.ThreadPark'], 'evidence': 'THREAD_EVENT',
                           'label': "Render thread park (>= threshold)", 'stall': True},
    'render_thread_monitor': {'types': ['jdk.JavaMonitorEnter'], 'evidence': 'THREAD_EVENT',
                              'label': "Render thread monitor-enter blocking (>= threshold)", 'stall': True},
    'render_thread_samples': {'types': ['jdk.ExecutionSample', 'jdk.NativeMethodSample'], 'evidence': 'POINT_SAMPLES',
                              'label': 'Render thread stack samples (point snapshots of a subset of threads)',
                              'stall': False},
}
STALL_GROUPS = [g for g, spec in JFR_GROUPS.items() if spec['stall']]


class JfrCorrelator:
    """Places JFR evidence on the frame timeline and classifies it per hitch window, per event group."""

    def __init__(self, summary: Any, status: Optional[Dict[str, Any]], clock: ClockAlignment,
                 nearby_margin_s: float = NEARBY_MARGIN_S, edge_margin_s: float = COVERAGE_EDGE_MARGIN_S):
        self.d = _as_dict(summary)
        self.status = status or {}
        self.clock = clock
        self.nearby_margin_s = nearby_margin_s
        self.u_s = (clock.uncertainty_ms or 0.0) / 1000.0
        reqs = []
        if self.d:
            reqs = self.d.get('requested_settings') or []
        if not reqs:
            reqs = self.status.get('requested_settings') or []
        self.cfg = parse_requested_settings(reqs)
        self._iv_cache: Dict[str, List[Dict[str, Any]]] = {}
        self._cov: Tuple[Optional[float], Optional[float]] = (None, None)
        if self.d is not None:
            off = clock.offset_used if clock.offset_used is not None else self.d.get('clock_offset_wall_mono')
            se, ee = self.d.get('recording_start_epoch'), self.d.get('recording_end_epoch')
            if off is not None and se is not None and ee is not None:
                res = float(self.d.get('coverage_resolution_s') or edge_margin_s)
                self._cov = (se - off + max(res, edge_margin_s), ee - off - max(res, edge_margin_s))

    # -- helpers -----------------------------------------------------------------
    @property
    def present(self) -> bool:
        return self.d is not None

    def _start(self, ev: Dict[str, Any]) -> Optional[float]:
        cached = ev.get('_aligned_mono')
        if cached is not None:
            return cached
        off = self.clock.offset_used
        summary_off = self.d.get('clock_offset_wall_mono') if self.d else None
        t_mono = ev.get('timestamp_mono')
        # Fast path: timestamp_mono was already computed from st_epoch - summary_off at JFR parse time
        if t_mono is not None and summary_off is not None and off is not None:
            val = float(t_mono) + (float(summary_off) - float(off))
            ev['_aligned_mono'] = val
            return val
        wall = ev.get('timestamp_wall')
        if wall and off is not None and JfrEventParser is not None:
            ep = JfrEventParser._parse_iso_to_epoch(wall)
            if ep is not None:
                val = ep - off
                ev['_aligned_mono'] = val
                return val
        if summary_off is not None and t_mono is not None:
            val = float(t_mono)
            ev['_aligned_mono'] = val
            return val
        return None

    def group_config(self, group: str) -> Dict[str, Any]:
        types = JFR_GROUPS[group]['types']
        enabled_vals = [self.cfg.get(t, {}).get('enabled') for t in types]
        if any(v is False for v in enabled_vals):
            enabled: Optional[bool] = False
        elif all(v is True for v in enabled_vals):
            enabled = True
        else:
            enabled = None
        thresholds = [self.cfg.get(t, {}).get('threshold_ms') for t in types]
        periods = [self.cfg.get(t, {}).get('period_ms') for t in types]
        return {'enabled': enabled,
                'threshold_ms': max([t for t in thresholds if t is not None], default=None),
                'period_ms': min([p for p in periods if p is not None], default=None)}

    def coverage_ok(self, a: float, b: float) -> bool:
        s, e = self._cov
        return s is not None and e is not None and (a - self.u_s) >= s and (b + self.u_s) <= e

    def coverage_description(self) -> Dict[str, Any]:
        return {'start_mono': self._cov[0], 'end_mono': self._cov[1],
                'known': self._cov[0] is not None, 'edge_margin_s': COVERAGE_EDGE_MARGIN_S}

    def _intervals(self, group: str) -> List[Dict[str, Any]]:
        if group in self._iv_cache:
            return self._iv_cache[group]
        d = self.d or {}
        out: List[Dict[str, Any]] = []

        def add(ev: Dict[str, Any], dur_ms: Optional[float], ref: Dict[str, Any]):
            s = self._start(ev)
            if s is None or dur_ms is None:
                return
            out.append({'start': s, 'end': s + dur_ms / 1000.0, 'dur_ms': dur_ms, 'ref': ref})

        if group == 'safepoint_window':
            for e in d.get('safepoint_events', []):
                dur = (e.get('duration_ms') or 0.0) + (e.get('end_duration_ms') or 0.0)
                add(e, dur, {'event': 'SafepointBegin..SafepointEnd', 'safepoint_id': e.get('safepoint_id'),
                             'reason': e.get('safepoint_reason'), 'begin_duration_ms': e.get('begin_duration_ms'),
                             'end_duration_ms': e.get('end_duration_ms'), 'wall': e.get('timestamp_wall')})
        elif group == 'vm_operation_at_safepoint':
            for e in d.get('vm_operations', []):
                if e.get('safepoint'):
                    add(e, e.get('duration_ms'), {'event': 'ExecuteVMOperation', 'operation': e.get('operation'),
                                                  'safepoint_id': e.get('safepoint_id'), 'wall': e.get('timestamp_wall')})
        elif group == 'gc_pause':
            for e in d.get('gc_phase_pauses', []):
                add(e, e.get('duration_ms'), {'event': 'GCPhasePause', 'phase': e.get('phase_name'),
                                              'gc_id': e.get('gc_id'), 'wall': e.get('timestamp_wall')})
        elif group == 'gc_cycle':
            for e in d.get('gc_events', []):
                add(e, e.get('cycle_duration_ms'), {'event': 'GarbageCollection(cycle)', 'gc': e.get('gc_name'),
                                                    'cause': e.get('cause'), 'longest_pause_ms': e.get('longest_pause_ms'),
                                                    'wall': e.get('timestamp_wall')})
        elif group == 'render_thread_park':
            render_name = self._render_thread_name()
            for e in d.get('thread_park_events', []):
                if e.get('thread_name') == render_name:
                    add(e, e.get('duration_ms'), {'event': 'ThreadPark', 'parked_class': e.get('parked_class'),
                                                  'wall': e.get('timestamp_wall')})
        elif group == 'render_thread_monitor':
            render_name = self._render_thread_name()
            for e in d.get('monitor_events', []):
                if e.get('thread_name') == render_name:
                    add(e, e.get('duration_ms'), {'event': 'JavaMonitorEnter', 'monitor_class': e.get('monitor_class'),
                                                  'previous_owner': e.get('previous_owner'), 'wall': e.get('timestamp_wall')})
        self._iv_cache[group] = out
        return out

    def _render_thread_name(self) -> str:
        """Resolves primary render thread name ('Render thread', or legacy 'Client thread')."""
        d = self.d or {}
        has_client = False
        for key in ('execution_samples', 'thread_park_events', 'monitor_events'):
            for e in (d.get(key) or []):
                if not isinstance(e, dict):
                    continue
                tname = e.get('thread_name')
                if tname == RENDER_THREAD_NAME:
                    return RENDER_THREAD_NAME
                if tname == "Client thread":
                    has_client = True
        return "Client thread" if has_client else RENDER_THREAD_NAME

    def _legacy_gc_cycle(self) -> bool:
        evs = (self.d or {}).get('gc_events', [])
        return bool(evs) and all(e.get('cycle_duration_ms') is None for e in evs)

    def _base_state(self, group: str) -> Optional[Dict[str, Any]]:
        spec = JFR_GROUPS[group]
        res = {'group': group, 'label': spec['label'], 'evidence_class': spec['evidence'],
               'strict_stop_the_world': group in ('vm_operation_at_safepoint', 'gc_pause'),
               'state': None, 'overlap_ms': None, 'nearest_gap_ms': None, 'events': [], 'notes': [],
               'alignment_uncertainty_ms': self.clock.uncertainty_ms,
               'alignment_quantified': self.clock.quantified}
        if not self.present:
            res['state'] = _S.UNINSTRUMENTED_UNOBSERVED
            res['notes'].append("No JFR recording/summary exists for this session; nothing was observed, so this "
                                "is NOT evidence that the event type did not occur.")
            return res
        if self.clock.offset_used is None:
            res['state'] = _S.CLOCK_UNALIGNED
            res['notes'].append("JFR timestamps cannot be placed on the frame timeline (no wall/monotonic offset).")
            return res
        return res

    def _negative_state(self, res: Dict[str, Any], group: str, a: float, b: float) -> None:
        cfg = self.group_config(group)
        res['config'] = cfg
        if cfg['enabled'] is False:
            res['state'] = _S.EVENT_TYPE_NOT_ENABLED
            res['notes'].append("Event type was explicitly disabled in the requested JFR configuration.")
        elif cfg['enabled'] is None:
            res['state'] = _S.CONFIG_UNVERIFIED
            res['notes'].append("The requested JFR configuration for this event type was not recorded, so an "
                                "empty result cannot be distinguished from a disabled event.")
        elif group == 'gc_cycle' and self._legacy_gc_cycle():
            res['state'] = _S.INSUFFICIENT_COVERAGE
            res['notes'].append("GC events in this summary have no cycle duration (older parser); cycle windows unknown.")
        elif not self.coverage_ok(a, b):
            res['state'] = _S.INSUFFICIENT_COVERAGE
            res['notes'].append(f"Hitch window is not inside the verified recording coverage {self._cov} "
                                "(unknown, or window within edge margin/alignment uncertainty of its ends).")
        else:
            gap = res['nearest_gap_ms']
            if gap is not None and gap <= self.nearby_margin_s * 1000.0:
                res['state'] = _S.NEARBY_NOT_OVERLAPPING
                res['notes'].append(f"Nearest event is {gap:.1f} ms from the window and does not overlap it.")
            else:
                res['state'] = _S.CONFIRMED_ABSENT_EVENT
            thr = cfg.get('threshold_ms')
            res['notes'].append("Absence applies only to events with duration >= "
                                + (f"{thr:g} ms (configured threshold)." if thr is not None else "an unverified threshold."))

    # -- interval groups ---------------------------------------------------------------
    def evaluate_interval_group(self, group: str, a: float, b: float) -> Dict[str, Any]:
        res = self._base_state(group)
        if res['state'] is not None:
            return res
        u = self.u_s
        matched: List[Tuple[Dict[str, Any], float]] = []
        nearest_gap: Optional[float] = None
        for iv in self._intervals(group):
            overlap = min(b, iv['end']) - max(a, iv['start'])
            gap = max(a - iv['end'], iv['start'] - b, 0.0)
            nearest_gap = gap if nearest_gap is None else min(nearest_gap, gap)
            if overlap > 0:
                matched.append((iv, overlap))
        res['nearest_gap_ms'] = nearest_gap * 1000.0 if nearest_gap is not None else None
        confirmed = [(iv, o) for iv, o in matched if o > u]
        if confirmed:
            confirmed.sort(key=lambda x: -x[1])
            res['state'] = _S.CONFIRMED_OVERLAPPING_EVENT
            res['overlap_ms'] = round(confirmed[0][1] * 1000.0, 3)
            res['events'] = [{**iv['ref'], 'start_mono': round(iv['start'], 4), 'dur_ms': round(iv['dur_ms'], 3),
                              'overlap_ms': round(o * 1000.0, 3)} for iv, o in confirmed[:5]]
            if group == 'safepoint_window':
                res['notes'].append("Overlap with a Begin..End window shows a safepoint was in progress, not that "
                                    "threads were stopped for the whole overlap.")
            if group == 'gc_cycle':
                res['notes'].append("A GC cycle overlapping a hitch is not a GC pause; see the gc_pause group.")
        elif matched or (nearest_gap is not None and nearest_gap <= u):
            res['state'] = _S.POSSIBLE_OVERLAP_WITHIN_ALIGNMENT_UNCERTAINTY
            if matched:
                res['overlap_ms'] = round(max(o for _, o in matched) * 1000.0, 3)
            res['events'] = [{**iv['ref'], 'start_mono': round(iv['start'], 4), 'dur_ms': round(iv['dur_ms'], 3)}
                             for iv, _ in matched[:5]]
            res['notes'].append("Overlap is not larger than the measured alignment uncertainty "
                                f"({self.clock.uncertainty_ms if self.clock.uncertainty_ms is not None else 'unquantified'} ms); "
                                "it could be a false overlap caused by clock misalignment.")
        else:
            self._negative_state(res, group, a, b)
        return res

    def _render_samples_indexed(self, thread: str) -> Tuple[List[float], List[Dict[str, Any]]]:
        rcache = getattr(self, '_render_sample_index_cache', None)
        if rcache is None:
            rcache = {}
            self._render_sample_index_cache = rcache
        if thread in rcache:
            return rcache[thread]
        pairs = []
        for s in (self.d or {}).get('execution_samples', []):
            if s.get('thread_name') != thread:
                continue
            t = self._start(s)
            if t is not None:
                pairs.append((t, s))
        pairs.sort(key=lambda p: p[0])
        ts_list = [p[0] for p in pairs]
        s_list = [p[1] for p in pairs]
        rcache[thread] = (ts_list, s_list)
        return ts_list, s_list

    # -- sample group --------------------------------------------------------------------
    def evaluate_sample_group(self, a: float, b: float, thread: Optional[str] = None) -> Dict[str, Any]:
        if thread is None:
            thread = self._render_thread_name()
        group = 'render_thread_samples'
        res = self._base_state(group)
        if res['state'] is not None:
            return res
        u = self.u_s
        inner, boundary = [], []
        import bisect
        ts_list, s_list = self._render_samples_indexed(thread)
        lo_idx = bisect.bisect_left(ts_list, a - u)
        hi_idx = bisect.bisect_right(ts_list, b + u)
        for idx in range(lo_idx, hi_idx):
            t = ts_list[idx]
            s = s_list[idx]
            if (a + u) <= t <= (b - u):
                inner.append(s)
            elif (a - u) <= t <= (b + u):
                boundary.append(s)
        cfg = self.group_config(group)
        res['config'] = cfg
        res['sampled_thread'] = thread
        if inner or boundary:
            pool = inner or boundary
            native = [s for s in pool if s.get('event_type') == 'jdk.NativeMethodSample']
            tops = collections.Counter(s.get('top_method') or '?' for s in pool)
            states = collections.Counter(s.get('state') for s in pool)
            window_ms = (b - a) * 1000.0
            res.update({
                'samples_inside_window': len(inner), 'samples_at_boundary_within_uncertainty': len(boundary),
                'java_samples': len(pool) - len(native), 'native_samples': len(native),
                'thread_states': dict(states), 'top_frames': tops.most_common(SAMPLE_STACK_SUMMARY_TOP_N),
                'configured_period_ms': cfg.get('period_ms'),
                'expected_samples_at_period': (round(window_ms / cfg['period_ms'], 1) if cfg.get('period_ms') else None),
            })
            res['state'] = _S.SAMPLED_EVIDENCE_IN_WINDOW if inner else _S.POSSIBLE_OVERLAP_WITHIN_ALIGNMENT_UNCERTAINTY
            res['notes'].append("Sampled stacks are point-in-time snapshots of a subset of threads; they show what was "
                                "observed at sample instants, not a complete trace, and say nothing about unsampled time.")
            res['notes'].append("A NativeMethodSample shows the Java call into a native method (e.g. a JNI/GL wrapper), "
                                "not time spent inside the graphics driver or its internal call stack.")
        else:
            self._negative_state(res, group, a, b)
            if res['state'] in (_S.CONFIRMED_ABSENT_EVENT, _S.NEARBY_NOT_OVERLAPPING):
                res['state'] = _S.NO_SAMPLES_IN_WINDOW
            res['notes'].append("No render-thread samples in this window. This is NOT evidence that the thread was idle, "
                                "blocked, or free of native work: threads outside Java/native-running states, and threads "
                                "not selected for a given sampling period, produce no sample.")
        return res

    # -- aggregate -----------------------------------------------------------------------
    def evaluate_window(self, a: float, b: float) -> Tuple[Dict[str, Dict[str, Any]], EventObservationState]:
        groups = {g: self.evaluate_interval_group(g, a, b) for g in JFR_GROUPS if g != 'render_thread_samples'}
        groups['render_thread_samples'] = self.evaluate_sample_group(a, b)
        return groups, self.overall_state(groups)

    @staticmethod
    def overall_state(groups: Dict[str, Dict[str, Any]]) -> EventObservationState:
        stall_states = [groups[g]['state'] for g in STALL_GROUPS if g in groups]
        if not stall_states:
            return _S.UNINSTRUMENTED_UNOBSERVED
        if all(s == _S.UNINSTRUMENTED_UNOBSERVED for s in stall_states):
            return _S.UNINSTRUMENTED_UNOBSERVED
        for pos in (_S.CONFIRMED_OVERLAPPING_EVENT, _S.POSSIBLE_OVERLAP_WITHIN_ALIGNMENT_UNCERTAINTY):
            if any(s == pos for s in stall_states):
                return pos
        if all(s in ADEQUATE_ABSENCE_STATES for s in stall_states):
            return _S.NEARBY_NOT_OVERLAPPING if any(s == _S.NEARBY_NOT_OVERLAPPING for s in stall_states) \
                else _S.CONFIRMED_ABSENT_EVENT
        for neg in _NEGATIVE_PRECEDENCE:
            if any(s == neg for s in stall_states):
                return neg
        return _S.INSUFFICIENT_COVERAGE


# ======================================================================================
# Engine
# ======================================================================================

class TemporalCorrelationEngine:

    def __init__(self,
                 session_dir: str,
                 metadata: Optional[Dict[str, Any]] = None,
                 frames: Optional[List[Dict[str, Any]]] = None,
                 telemetry: Optional[List[Dict[str, Any]]] = None,
                 jfr_summary: Optional[Any] = None,
                 jfr_status: Optional[Dict[str, Any]] = None,
                 jfr_alignment_uncertainty_ms: Optional[float] = None):
        self.session_dir = session_dir
        self.metadata = metadata or {}
        self.raw_frames = frames or []
        self.raw_telemetry = telemetry or []
        self.jfr_summary = jfr_summary
        self.jfr_status = jfr_status
        self.jfr_source: Optional[str] = "caller-supplied" if jfr_summary is not None else None
        self.jfr_notes: List[str] = []
        self._override_uncertainty = jfr_alignment_uncertainty_ms
        self.probe_summary: Optional[Dict[str, Any]] = None
        self.probe_frames: List[Dict[str, Any]] = []
        self.probe_scene_rows: List[Dict[str, Any]] = []
        self.spark_profile: Optional[Dict[str, Any]] = None
        self.etw_summary: Optional[Dict[str, Any]] = None

        self._load_from_disk()
        try:
            from scripts.context_detector import split_gameplay_and_unfocused_frames, split_capture_warmup
        except ImportError:
            from context_detector import split_gameplay_and_unfocused_frames, split_capture_warmup
        active_frames, unfocused_frames, _trans_frames = split_gameplay_and_unfocused_frames(self.raw_frames)
        cap_mode = self.metadata.get('mode') or (self.metadata.get('metadata') or {}).get('mode')
        steady_frames, self.warmup_frames, self.warmup_s = split_capture_warmup(
            active_frames, self.raw_frames, cap_mode)
        self.valid_frames = steady_frames
        if not self.valid_frames and not unfocused_frames and not _trans_frames:
            self.valid_frames = sorted(
                [f for f in self.raw_frames if f.get('quality') == 'VALID' and (f.get('frame_time_ms') or 0) > 0],
                key=lambda f: f.get('timestamp', 0.0))
        self.window_info = detect_window_convention(self.valid_frames)
        self._timeline_cache: Dict[Tuple[float, Optional[int]], List[FrameContextTimeline]] = {}
        self.tele_windows = build_telemetry_windows(self.raw_telemetry)

        summary_offset = self._find_summary_offset()
        self.clock = compute_clock_alignment(self.raw_telemetry, summary_offset, self._override_uncertainty)
        if self.jfr_summary is None:
            self._discover_jfr()
        self.correlator = JfrCorrelator(self.jfr_summary, self.jfr_status, self.clock)

        self.capture_checks = MetricDomainValidator.capture_level_checks(self.valid_frames)
        self.metric_semantics = MetricDomainValidator.evaluate_semantics(self.capture_checks)

    # -- loading ------------------------------------------------------------------------
    def _load_from_disk(self) -> None:
        sd = self.session_dir
        mp = os.path.join(sd, "metadata.json")
        if not self.metadata and os.path.isfile(mp):
            with open(mp, 'r', encoding='utf-8') as f:
                self.metadata = json.load(f)
        fp = os.path.join(sd, "frame_events.jsonl")
        if not self.raw_frames and os.path.isfile(fp):
            with open(fp, 'r', encoding='utf-8') as f:
                for lineno, line in enumerate(f, start=1):
                    if line.strip():
                        rec = json.loads(line)
                        rec['_source_line'] = lineno
                        self.raw_frames.append(rec)
        tp = os.path.join(sd, "telemetry_stream.jsonl")
        if not self.raw_telemetry and os.path.isfile(tp):
            with open(tp, 'r', encoding='utf-8') as f:
                for line in f:
                    if line.strip():
                        self.raw_telemetry.append(json.loads(line))
        sp = os.path.join(sd, "jfr_status.json")
        if self.jfr_status is None and os.path.isfile(sp):
            try:
                with open(sp, 'r', encoding='utf-8') as f:
                    self.jfr_status = json.load(f)
            except Exception:
                self.jfr_status = None
        # Load in-game valinor-probe summary, aligned per-frame JSONL, Spark profile, and ETW summary
        ps_p = os.path.join(sd, "valinor_probe_summary.json")
        if self.probe_summary is None and os.path.isfile(ps_p):
            try:
                with open(ps_p, 'r', encoding='utf-8') as f:
                    self.probe_summary = json.load(f)
            except Exception:
                self.probe_summary = None
        pj_p = os.path.join(sd, "valinor_probe.jsonl")
        if not self.probe_frames and os.path.isfile(pj_p):
            try:
                with open(pj_p, 'r', encoding='utf-8', errors='replace') as f:
                    for ln in f:
                        ln = ln.strip()
                        if not ln:
                            continue
                        try:
                            rec = json.loads(ln)
                        except Exception:
                            continue
                        rt = rec.get("type")
                        if rt == "scene":
                            self.probe_scene_rows.append(rec)
                        elif rt != "meta" and rec.get("ts_mono_s") is not None:
                            self.probe_frames.append(rec)
            except Exception:
                pass
        if not self.probe_frames and isinstance(self.probe_summary, dict):
            wf = self.probe_summary.get("worst_frames")
            if isinstance(wf, list):
                self.probe_frames = [r for r in wf if isinstance(r, dict) and r.get("ts_mono_s") is not None]
        self.probe_frames.sort(key=lambda r: float(r.get("ts_mono_s") or 0.0))

        if not any(f.get("quality") == "VALID" for f in self.raw_frames) and len(self.probe_frames) >= 2:
            try:
                try:
                    from scripts.autonomous_investigator import AutonomousPerformanceInvestigator
                except ImportError:
                    from autonomous_investigator import AutonomousPerformanceInvestigator
                synthesized = AutonomousPerformanceInvestigator.synthesize_frames_from_probe(
                    self.session_dir, self.raw_telemetry, self.metadata
                )
                if synthesized:
                    for idx, rec in enumerate(synthesized, start=1):
                        rec['_source_line'] = idx
                    self.raw_frames = synthesized
            except Exception:
                pass

        spk_p = os.path.join(sd, "valinor_probe_spark.json")
        if self.spark_profile is None and os.path.isfile(spk_p):
            try:
                with open(spk_p, 'r', encoding='utf-8') as f:
                    self.spark_profile = json.load(f)
            except Exception:
                self.spark_profile = None
        if self.spark_profile is None and isinstance(self.probe_summary, dict):
            sp_emb = self.probe_summary.get("spark_profile")
            if isinstance(sp_emb, dict):
                self.spark_profile = sp_emb

        etw_p = os.path.join(sd, "etw_analysis_summary.json")
        if self.etw_summary is None and os.path.isfile(etw_p):
            try:
                with open(etw_p, 'r', encoding='utf-8') as f:
                    self.etw_summary = json.load(f)
            except Exception:
                self.etw_summary = None

    def _find_summary_offset(self) -> Optional[float]:
        if isinstance(self.jfr_summary, dict):
            return self.jfr_summary.get('clock_offset_wall_mono')
        if self.jfr_summary is not None:
            return getattr(self.jfr_summary, 'clock_offset_wall_mono', None)

        def walk(o: Any) -> Optional[float]:
            if isinstance(o, dict):
                for k in ('clock_offset_wall_mono', 'offset_wall_mono'):
                    if isinstance(o.get(k), (int, float)):
                        return float(o[k])
                for v in o.values():
                    r = walk(v)
                    if r is not None:
                        return r
            return None
        return walk(self.metadata)

    def _discover_jfr(self) -> None:
        sd = self.session_dir
        if not os.path.isdir(sd):
            return
        sp = os.path.join(sd, "jfr_analysis_summary.json")
        if os.path.isfile(sp):
            try:
                with open(sp, 'r', encoding='utf-8') as f:
                    self.jfr_summary = json.load(f)
                self.jfr_source = "jfr_analysis_summary.json"
                so = self.jfr_summary.get('clock_offset_wall_mono')
                self.clock = compute_clock_alignment(self.raw_telemetry, so, self._override_uncertainty)
                return
            except Exception as e:
                self.jfr_notes.append(f"jfr_analysis_summary.json unreadable: {e}")
        for cand in sorted(os.listdir(sd)):
            if cand.endswith(".jfr") and JfrEventParser is not None:
                try:
                    parsed = JfrEventParser.parse_jfr_file(os.path.join(sd, cand),
                                                           clock_offset_wall_mono=self.clock.offset_used)
                except Exception as e:
                    parsed = None
                    self.jfr_notes.append(f"{cand}: parse error {e}")
                if parsed:
                    self.jfr_summary = parsed
                    self.jfr_source = f"parsed {cand}"
                    if self.clock.offset_used is None:
                        self.jfr_notes.append(f"{cand}: no wall/monotonic offset available; events are unaligned.")
                    return
                self.jfr_notes.append(f"{cand} present but could not be parsed.")

    # -- instrumentation status ----------------------------------------------------------
    def jfr_instrumentation_status(self) -> Dict[str, Any]:
        st = self.jfr_status or {}
        if self.jfr_summary is not None:
            return {'state': 'PRESENT', 'source': self.jfr_source, 'profile': st.get('profile'),
                    'notes': self.jfr_notes}
        if st:
            if st.get('requested') is False:
                state, detail = 'ABSENT_NOT_REQUESTED', "JFR was not requested for this capture."
            elif not st.get('started'):
                state, detail = 'ABSENT_START_FAILED', f"JFR was requested but did not start: {st.get('start_error')}"
            elif st.get('file_present') is False:
                state, detail = 'ABSENT_NO_FILE', "JFR started but no recording file was produced."
            else:
                state, detail = 'ABSENT_UNPARSED', "A JFR recording exists but could not be parsed."
        else:
            state = 'ABSENT_NO_RECORD'
            detail = ("No .jfr recording, JFR summary or jfr_status.json exists in this session (Standard-mode captures "
                      "do not record JFR). JVM events that were never recorded cannot be recovered retrospectively.")
        return {'state': state, 'detail': detail, 'notes': self.jfr_notes}

    # -- distribution ----------------------------------------------------------------------
    def calculate_frame_distribution(self, frames: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        target = frames if frames is not None else self.valid_frames
        valid = [f for f in target if f.get('quality') == 'VALID' and (f.get('frame_time_ms') or 0) > 0]
        if not valid:
            return {'total_frames': len(target), 'valid_frames': 0, 'median_ms': 0.0, 'p50_ms': 0.0, 'p90_ms': 0.0,
                    'p95_ms': 0.0, 'p99_ms': 0.0, 'p99_9_ms': None, 'max_ms': 0.0, 'hitches_50ms': 0,
                    'hitches_100ms': 0, 'hitches_200ms': 0, 'hitches_300ms': 0, 'frames_ge_3x_median': 0}
        xs = sorted(f['frame_time_ms'] for f in valid)
        n = len(xs)

        def pct(p: float, min_n: int = 10) -> Optional[float]:
            return _percentile(xs, p) if n >= min_n else None

        med = statistics.median(xs)
        return {
            'total_frames': len(target), 'valid_frames': n,
            'median_ms': round(med, 2),
            'p50_ms': round(pct(50.0) or 0.0, 2), 'p90_ms': round(pct(90.0) or 0.0, 2),
            'p95_ms': round(pct(95.0, 20) or 0.0, 2), 'p99_ms': round(pct(99.0, 50) or 0.0, 2),
            'p99_9_ms': round(pct(99.9, 1000), 2) if n >= 1000 else None,
            'max_ms': round(xs[-1], 2),
            'hitches_50ms': sum(1 for x in xs if x >= 50.0), 'hitches_100ms': sum(1 for x in xs if x >= 100.0),
            'hitches_200ms': sum(1 for x in xs if x >= 200.0), 'hitches_300ms': sum(1 for x in xs if x >= 300.0),
            'frames_ge_3x_median': sum(1 for x in xs if x >= 3.0 * med),
        }

    # -- timelines --------------------------------------------------------------------------
    def _match_telemetry(self, a: float, b: float) -> Dict[str, Any]:
        matches = []
        for w in self.tele_windows:
            ov = min(b, w['end']) - max(a, w['start'])
            if ov > 0 or (w['len_ms'] == 0 and a <= w['end'] <= b):
                matches.append({**{k: w[k] for k in ('idx', 'seq', 'start', 'end', 'len_ms', 'window_known')},
                                'overlap_ms': round(max(ov, 0.0) * 1000.0, 1)})
        if not self.tele_windows:
            return {'state': 'NO_TELEMETRY', 'samples': [], 'primary': None, 'dilution': None}
        if not matches:
            return {'state': 'GAP_NO_SAMPLE_WINDOW', 'samples': [], 'primary': None, 'dilution': None}
        primary = max(matches, key=lambda m: m['overlap_ms'])
        wlen = (b - a) * 1000.0
        dilution = (primary['len_ms'] / wlen) if (primary['window_known'] and wlen > 0) else None
        if not primary['window_known']:
            state = 'WINDOW_UNKNOWN'
        elif len(matches) == 1 and primary['start'] <= a and primary['end'] >= b:
            state = 'COVERED_BY_SINGLE_SAMPLE_WINDOW'
        else:
            state = 'COVERED_BY_MULTIPLE_SAMPLE_WINDOWS'
        return {'state': state, 'samples': matches, 'primary': primary, 'dilution': dilution}

    def _telemetry_values(self, idx: Optional[int]) -> Dict[str, Optional[float]]:
        if idx is None or idx >= len(self.raw_telemetry):
            return {}
        s = self.raw_telemetry[idx]
        th = s.get('threads') or {}
        verified = th.get('verified_threads') or {}
        render = verified.get(RENDER_THREAD_NAME)
        if not isinstance(render, (int, float)):
            render = verified.get('Client thread')
        if not isinstance(render, (int, float)):
            render = th.get('render_thread_pct')
        dh = th.get('dh_classification') or {}
        heap = s.get('heap') or {}
        heap_mb = heap.get('heap_used_mb') if heap.get('status') in (None, 'VALID') else None

        def num(v: Any) -> Optional[float]:
            return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None
        return {'render_thread_cpu_pct': num(render), 'dh_loader_cpu_pct': num(dh.get('render_loader_pct')),
                'dh_lod_builder_cpu_pct': num(dh.get('lod_builder_pct')), 'process_cpu_pct': num(s.get('mc_cpu_pct')),
                'e_cores_avg_pct': num(s.get('e_cores_avg')), 'p_cores_avg_pct': num(s.get('p_cores_avg')),
                'heap_used_mb': num(heap_mb)}

    def extract_hitch_timelines(self, threshold_ms: float = HITCH_THRESHOLD_MS,
                                limit: Optional[int] = 25) -> List[FrameContextTimeline]:
        key = (threshold_ms, limit)
        if key not in self._timeline_cache:
            self._timeline_cache[key] = self._build_timelines(threshold_ms, limit)
        return self._timeline_cache[key]

    def _match_probe_for_window(self, a: float, b: float) -> Dict[str, Any]:
        """Match in-game valinor-probe frame (CPU phases + aligned GL_TIMESTAMP GPU passes + Spark snapshot) to [a, b]."""
        res: Dict[str, Any] = {
            'probe_frame': None,
            'probe_render_ms': None,
            'probe_gl_gpu_ms': None,
            'probe_dominant_cpu_phase': None,
            'probe_dominant_gpu_pass': None,
            'probe_phase_ms': {},
            'probe_gpu_pass_ms': {},
            'probe_spark_snapshot': None,
        }
        if self.probe_frames:
            margin = 0.08
            best_row = None
            best_score = (-1.0, -1.0)
            for r in self.probe_frames:
                ts_end = _f(r.get('ts_mono_s'))
                if ts_end is None:
                    continue
                if ts_end < a - 0.5:
                    continue
                if ts_end > b + 0.5:
                    break
                rm = _f(r.get('render_ms')) or 0.0
                ts_start = ts_end - (rm / 1000.0)
                ov = min(b + margin, ts_end) - max(a - margin, ts_start)
                if ov > 0:
                    score = (ov, rm)
                    if score > best_score:
                        best_score = score
                        best_row = r
            if best_row is not None:
                res['probe_frame'] = best_row.get('frame')
                res['probe_render_ms'] = _round(_f(best_row.get('render_ms')), 2)
                g_tot = _f(best_row.get('gl_gpu_ms'))
                res['probe_gl_gpu_ms'] = _round(g_tot, 2) if (g_tot is not None and g_tot >= 0) else None
                has_granular_gui = (best_row.get('hud_ms') is not None or best_row.get('frame_other_ms') is not None)
                gui_keys = (
                    (('hud', 'hud_ms'), ('screen', 'screen_ms'), ('render_setup', 'render_setup_ms'), ('frame_other', 'frame_other_ms'))
                    if has_granular_gui else (('gui', 'gui_ms'),)
                )
                cpu_keys = (
                    ('tick', 'tick_ms'), ('shadow', 'shadow_ms'), ('terrain', 'terrain_ms'),
                    ('entities', 'entities_ms'), ('particles', 'particles_ms'), ('dh', 'dh_ms'),
                    ('composite', 'composite_ms'), ('sr_upscale', 'sr_upscale_ms'),
                ) + gui_keys + (('swap', 'swap_ms'),)
                cpu_map: Dict[str, float] = {}
                for k, col in cpu_keys:
                    v = _f(best_row.get(col))
                    if v is not None and v >= 0:
                        cpu_map[k] = round(v, 2)
                res['probe_phase_ms'] = cpu_map
                if cpu_map:
                    dom_k, dom_v = max(cpu_map.items(), key=lambda kv: kv[1])
                    if dom_v > 0:
                        res['probe_dominant_cpu_phase'] = f"{dom_k}={dom_v:.1f}ms"
                gpu_keys = (
                    ('shadow', 'gpu_shadow_ms'), ('terrain', 'gpu_terrain_ms'),
                    ('entities', 'gpu_entities_ms'), ('particles', 'gpu_particles_ms'),
                    ('dh', 'gpu_dh_ms'), ('composite', 'gpu_composite_ms'), ('sr_upscale', 'gpu_sr_ms'),
                )
                gpu_map: Dict[str, float] = {}
                for k, col in gpu_keys:
                    v = _f(best_row.get(col))
                    if v is not None and v >= 0:
                        gpu_map[k] = round(v, 2)
                res['probe_gpu_pass_ms'] = gpu_map
                if gpu_map:
                    dom_gk, dom_gv = max(gpu_map.items(), key=lambda kv: kv[1])
                    if dom_gv > 0:
                        res['probe_dominant_gpu_pass'] = f"{dom_gk}={dom_gv:.1f}ms"

        # Match ValinorSparkSampler hitch snapshot by frame number or timestamp inside [a-0.08, b+0.08]
        snaps = (self.spark_profile or {}).get('hitch_snapshots') if isinstance(self.spark_profile, dict) else None
        if isinstance(snaps, list) and snaps:
            p_frame = res['probe_frame']
            matched_snap = None
            for sn in snaps:
                if not isinstance(sn, dict):
                    continue
                if p_frame is not None and sn.get('frame') == p_frame:
                    matched_snap = sn
                    break
                st = _f(sn.get('ts_mono_s'))
                if st is not None and (a - 0.08) <= st <= (b + 0.08):
                    if matched_snap is None or (_f(sn.get('elapsed_ms')) or 0.0) > (_f(matched_snap.get('elapsed_ms')) or 0.0):
                        matched_snap = sn
            if matched_snap is not None:
                res['probe_spark_snapshot'] = matched_snap
        return res

    def _match_etw_for_window(self, a: float, b: float) -> Tuple[Optional[float], Optional[float]]:
        """Match timestamped ETW off-CPU waits / OS preemptions to hitch window [a, b]."""
        if not isinstance(self.etw_summary, dict):
            return None, None
        sched = self.etw_summary.get('scheduler_stats')
        if not isinstance(sched, dict):
            return None, None
        margin = 0.15
        max_wait: Optional[float] = None
        for ev in sched.get('significant_waits') or []:
            ts = _f(ev.get('ts_mono_s'))
            dur = _f(ev.get('duration_ms'))
            if ts is not None and dur is not None and (a - margin) <= ts <= (b + margin):
                max_wait = dur if max_wait is None else max(max_wait, dur)
        max_preempt: Optional[float] = None
        for ev in sched.get('significant_preemptions') or []:
            ts = _f(ev.get('ts_mono_s'))
            dur = _f(ev.get('duration_ms'))
            if ts is not None and dur is not None and (a - margin) <= ts <= (b + margin):
                max_preempt = dur if max_preempt is None else max(max_preempt, dur)
        return (_round(max_wait, 2) if max_wait is not None else None), (_round(max_preempt, 2) if max_preempt is not None else None)

    def _build_timelines(self, threshold_ms: float, limit: Optional[int]) -> List[FrameContextTimeline]:
        frames = self.valid_frames
        if not frames:
            return []
        idx_of = {id(f): i for i, f in enumerate(frames)}
        med = statistics.median(f['frame_time_ms'] for f in frames)
        severe = [f for f in frames if f['frame_time_ms'] >= threshold_ms]
        if limit is not None:
            severe = sorted(severe, key=lambda f: -f['frame_time_ms'])[:limit]
        severe.sort(key=lambda f: f.get('timestamp', 0.0))
        conv = self.window_info['convention']
        out: List[FrameContextTimeline] = []
        for f in severe:
            i = idx_of[id(f)]
            ft = float(f['frame_time_ms'])
            ts = float(f['timestamp'])
            a, b = frame_window(ts, ft, conv)
            prec = [frames[j]['frame_time_ms'] for j in range(max(0, i - 2), i)]
            foll = [frames[j]['frame_time_ms'] for j in range(i + 1, min(len(frames), i + 3))]
            prev_slow = any(x >= threshold_ms for x in prec)
            next_slow = any(x >= threshold_ms for x in foll)
            if prev_slow and next_slow:
                pattern = HitchPattern.SUSTAINED_DEGRADATION
            elif next_slow:
                pattern = HitchPattern.DEGRADATION_ENTRY
            elif prev_slow:
                pattern = HitchPattern.DEGRADATION_RECOVERY
            elif any(x >= 50.0 for x in prec + foll):
                pattern = HitchPattern.CONSECUTIVE_SLOW_FRAMES
            else:
                pattern = HitchPattern.ISOLATED_SPIKE
            v = MetricDomainValidator.validate_frame_record(f.get('raw') or {})
            prev_mode = (frames[i - 1].get('raw') or {}).get('PresentMode') if i > 0 else None
            tele = self._match_telemetry(a, b)
            pidx = tele['primary']['idx'] if tele['primary'] else None
            tv = self._telemetry_values(pidx)
            groups, overall = self.correlator.evaluate_window(a, b)
            pm = self._match_probe_for_window(a, b)
            etw_wait_ms, etw_preempt_ms = self._match_etw_for_window(a, b)

            tele_uncert_ms = None
            if tele['primary'] and tele['primary'].get('window_known'):
                w_mid = (tele['primary']['start'] + tele['primary']['end']) / 2.0
                f_mid = (a + b) / 2.0
                tele_uncert_ms = (tele['primary']['len_ms'] / 2.0) + abs(w_mid - f_mid) * 1000.0

            overall_uncert_ms = self.clock.uncertainty_ms
            if overall_uncert_ms is None:
                overall_uncert_ms = tele_uncert_ms
            elif tele_uncert_ms is not None:
                overall_uncert_ms = max(overall_uncert_ms, tele_uncert_ms)

            out.append(FrameContextTimeline(
                sequence_id=f.get('sequence_id', i), source_file="frame_events.jsonl",
                source_line=f.get('_source_line'), timestamp_mono=ts, frame_interval_ms=round(ft, 3),
                window_start_mono=round(a, 4), window_end_mono=round(b, 4), window_convention=conv,
                clock_domain="PresentMon CPUStartQPCTimeInMs/1000 (QPC monotonic seconds; telemetry t_mono magnitudes coincide, "
                             "same-domain assumed, not independently verified)",
                hitch_pattern=pattern,
                preceding_intervals_ms=[round(x, 2) for x in prec], following_intervals_ms=[round(x, 2) for x in foll],
                interval_to_median_ratio=round(ft / med, 2) if med else None,
                present_mode=v['present_mode'],
                ms_between_presents=_round(v['ms_between_presents'], 3),
                ms_between_display_change=_round(v['ms_between_display_change'], 3),
                ms_cpu_busy=_round(v['ms_cpu_busy'], 3), ms_cpu_wait=_round(v['ms_cpu_wait'], 3),
                ms_gpu_latency=_round(v['ms_gpu_latency'], 3), ms_gpu_time=_round(v['ms_gpu_time'], 3),
                ms_gpu_busy=_round(v['ms_gpu_busy'], 3), ms_gpu_wait=_round(v['ms_gpu_wait'], 3),
                ms_render_present_latency=_round(v['ms_render_present_latency'], 3),
                gpu_span_start_offset_ms=_round(v['gpu_span_start_offset_ms'], 3),
                gpu_span_end_offset_ms=_round(v['gpu_span_end_offset_ms'], 3),
                gpu_span_beyond_interval_ms=_round(v['gpu_span_beyond_interval_ms'], 3),
                gpu_busy_fraction_of_interval=_round(v['gpu_busy_fraction_of_interval'], 4),
                gpu_pattern=v['gpu_pattern'],
                gpu_time_identity_residual_ms=_round(v['gpu_time_identity_residual_ms'], 6),
                gpu_span_identity_residual_ms=_round(v['gpu_span_identity_residual_ms'], 6),
                gpu_wait_exceeds_cpu_interval=v['gpu_wait_exceeds_cpu_interval'],
                cpu_busy_equals_present_interval=v['cpu_busy_equals_present_interval'],
                cpu_wait_uninstrumented_default=v.get('cpu_wait_uninstrumented_default', False),
                alignment_uncertainty_ms=_round(overall_uncert_ms, 2),
                display_delta_ms=_round(v['display_delta_ms'], 3),
                mode_switch_detected=bool(prev_mode is not None and prev_mode != v['present_mode']),
                telemetry_state=tele['state'], telemetry_samples=tele['samples'],
                telemetry_dilution_ratio=_round(tele['dilution'], 2), aligned_sample_idx=pidx,
                render_thread_cpu_pct=_round(tv.get('render_thread_cpu_pct'), 1),
                dh_loader_cpu_pct=_round(tv.get('dh_loader_cpu_pct'), 1),
                dh_lod_builder_cpu_pct=_round(tv.get('dh_lod_builder_cpu_pct'), 1),
                process_cpu_pct=_round(tv.get('process_cpu_pct'), 1),
                e_cores_avg_pct=_round(tv.get('e_cores_avg_pct'), 1),
                p_cores_avg_pct=_round(tv.get('p_cores_avg_pct'), 1),
                heap_used_mb=_round(tv.get('heap_used_mb'), 1),
                jfr_groups=groups, jfr_observation_state=overall,
                probe_frame=pm['probe_frame'],
                probe_render_ms=pm['probe_render_ms'],
                probe_gl_gpu_ms=pm['probe_gl_gpu_ms'],
                probe_dominant_cpu_phase=pm['probe_dominant_cpu_phase'],
                probe_dominant_gpu_pass=pm['probe_dominant_gpu_pass'],
                probe_phase_ms=pm['probe_phase_ms'],
                probe_gpu_pass_ms=pm['probe_gpu_pass_ms'],
                probe_spark_snapshot=pm['probe_spark_snapshot'],
                etw_off_cpu_wait_ms=etw_wait_ms,
                etw_preempt_ms=etw_preempt_ms,
                raw_record=f.get('raw') or {}))
        return out

    # -- findings ---------------------------------------------------------------------------
    def _refs(self, tls: List[FrameContextTimeline], limit: int = 12) -> List[int]:
        return [t.sequence_id for t in tls[:limit]]

    def synthesize_diagnostic_findings(self) -> List[DiagnosticFinding]:
        dist = self.calculate_frame_distribution()
        tls = self.extract_hitch_timelines(HITCH_THRESHOLD_MS, limit=None)
        sem = self.metric_semantics
        findings: List[DiagnosticFinding] = []
        clk = ("PresentMon CPUStart (QPC monotonic s); hitch window = "
               f"{ {'FORWARD': '[CPUStart, CPUStart+interval]', 'BACKWARD': '[CPUStart-interval, CPUStart]'}.get(self.window_info['convention'], 'UNRESOLVED: conservative union window') }")

        if dist['valid_frames'] == 0:
            return [DiagnosticFinding("F00_NO_FRAME_DATA", "No valid frame events in this capture",
                                      "No VALID frame_events were recorded, so no frame-time analysis is possible.",
                                      FindingConfidence.CONFIRMED_OBSERVATION, ["0 valid frame events loaded."], [],
                                      ["Absence of frames is a collection result; the application's performance is unmeasured."],
                                      "Re-run a capture with a working PresentMon session and verify the session logs.")]

        if not tls:
            return [DiagnosticFinding(
                "F01_NO_SEVERE_HITCHES", "No intervals >= 100 ms",
                f"{dist['valid_frames']} valid intervals; p95 {dist['p95_ms']} ms, max {dist['max_ms']} ms.",
                FindingConfidence.CONFIRMED_OBSERVATION,
                [f"median {dist['median_ms']} ms; p95 {dist['p95_ms']} ms; max {dist['max_ms']} ms"], [],
                ["Limited to the captured route and duration."], "None required.",
                calculation="sorted frame_time_ms percentiles (linear interpolation)", clock_domain=clk)]

        # F00 regime ----------------------------------------------------------------------------
        findings.append(DiagnosticFinding(
            "F00_CAPTURE_REGIME", "Capture-wide interval regime: how unusual are the 'hitches'?",
            f"Median interval {dist['median_ms']} ms. {dist['hitches_50ms']} of {dist['valid_frames']} intervals are >= 50 ms, "
            f"{dist['hitches_100ms']} are >= 100 ms (the hitch threshold) and {dist['frames_ge_3x_median']} are >= 3x the median.",
            FindingConfidence.CONFIRMED_OBSERVATION,
            [f"p50={dist['p50_ms']} ms, p95={dist['p95_ms']} ms, p99={dist['p99_ms']} ms, max={dist['max_ms']} ms",
             f"intervals >=200 ms: {dist['hitches_200ms']}; >=300 ms: {dist['hitches_300ms']}"],
            ["A uniformly slow regime (low baseline frame rate) and rare isolated stalls are different phenomena and "
             "may have different causes; a fixed 100 ms threshold cannot tell them apart."],
            ["Hitch threshold (100 ms) is a fixed analysis parameter, not derived from the data.",
             "Interval statistics describe presentation spacing, not what the application was doing."],
            "Compare against a capture with a different shader/DH configuration to see whether the baseline regime or the tail changes.",
            source_records=self._refs(tls), calculation="percentiles/counts over VALID frame_time_ms (=MsBetweenPresents)",
            clock_domain=clk))

        # F01 GPU busy vs interval ----------------------------------------------------------------
        fr = [t.gpu_busy_fraction_of_interval for t in tls if t.gpu_busy_fraction_of_interval is not None]
        usable = metric_usable_for_causal_claim(sem, 'MsGPUBusy')
        if fr and usable:
            med_fr = statistics.median(fr)
            buckets = [("<25%", sum(1 for x in fr if x < 0.25)),
                       ("25-50%", sum(1 for x in fr if 0.25 <= x < 0.5)),
                       ("50-75%", sum(1 for x in fr if 0.5 <= x < 0.75)),
                       (">=75%", sum(1 for x in fr if x >= 0.75))]
            below_half = buckets[0][1] + buckets[1][1]
            above_half = len(fr) - below_half
            if above_half == 0:
                f01_stmt = (
                    f"In all {len(fr)} hitch intervals MsGPUBusy was < 50% of MsBetweenPresents "
                    f"(median {med_fr*100:.0f}%, max {max(fr)*100:.0f}%), so target-process GPU execution "
                    f"alone did not fill those intervals."
                )
            elif below_half == 0:
                f01_stmt = (
                    f"In all {len(fr)} hitch intervals MsGPUBusy was >= 50% of MsBetweenPresents "
                    f"(median {med_fr*100:.0f}%, max {max(fr)*100:.0f}%), so GPU execution was a major "
                    f"portion of those intervals."
                )
            else:
                f01_stmt = (
                    f"In {below_half} of {len(fr)} hitch intervals MsGPUBusy was < 50% of MsBetweenPresents "
                    f"(median {med_fr*100:.0f}%, max {max(fr)*100:.0f}%). In the remaining {above_half} it was "
                    f"50-{max(fr)*100:.0f}%, so GPU execution may be a substantial contributor to those."
                )
            findings.append(DiagnosticFinding(
                "F01_GPU_BUSY_VS_INTERVAL", "Target-process GPU busy time relative to hitch intervals",
                f01_stmt,
                FindingConfidence.CONFIRMED_OBSERVATION,
                [f"busy/interval distribution over {len(fr)} hitches: " + ", ".join(f"{k}: {v}" for k, v in buckets),
                 f"min {min(fr)*100:.0f}%, median {med_fr*100:.0f}%, max {max(fr)*100:.0f}%",
                 "MsGPUBusy = time at least one GPU engine executed work from the target process (README definition)."],
                ["The part of an interval not covered by busy time is not attributable to target-process GPU execution; whether it "
                 "was spent on the CPU side, in waits, or on GPU time used by other processes is NOT determined by this metric."],
                ["MsGPUBusy excludes other processes' GPU work (e.g. DWM), which would appear as idle here.",
                 "The ratio compares a GPU-span quantity with a Present-to-Present interval; they cover different spans."],
                "See F02 for what can and cannot be inferred.",
                source_records=self._refs(tls),
                calculation="MsGPUBusy / MsBetweenPresents per hitch frame", clock_domain=clk))

        # F02 limiter ----------------------------------------------------------------------------
        pat = collections.Counter(t.gpu_pattern for t in tls)
        n_after = pat.get('GPU_COMPLETES_AFTER_PRESENT', 0)
        n_cover = pat.get('GPU_SPAN_COVERS_INTERVAL', 0)
        findings.append(DiagnosticFinding(
            "F02_HITCH_LIMITER_NOT_IDENTIFIED", "The limiting dependency of the hitch intervals is not identified",
            f"For most hitch intervals, target-process GPU execution does not fill the interval, but these metrics do not say what "
            f"did. Of {len(tls)} hitch intervals, {n_cover} have a GPU span covering >= {int(GPU_SPAN_COVERS_FRACTION*100)}% of the "
            f"interval and ending near the Present call, and {n_after} have GPU work completing well AFTER the Present call "
            f"(GPU-side lag - not 'GPU starved by the CPU').",
            FindingConfidence.STRONGLY_SUPPORTED_INFERENCE if usable else FindingConfidence.UNRESOLVED,
            [f"gpu_pattern counts: {dict(pat)}",
             "GPU span = [CPUStart + MsGPULatency, CPUStart + MsGPULatency + MsGPUTime]; its end equals Present + MsRenderPresentLatency "
             f"(max residual {self.capture_checks.get('gpu_span_identity_max_residual_ms')} ms over "
             f"{self.capture_checks.get('gpu_span_identity_frames_checked')} frames).",
             f"MsGPUTime exceeded MsBetweenPresents in {self.capture_checks.get('gpu_time_exceeds_interval_frames')} of "
             f"{self.capture_checks.get('frames')} frames and MsGPUWait exceeded it in "
             f"{self.capture_checks.get('gpu_wait_exceeds_interval_frames')}: GPU spans are not contained in the CPU interval, "
             "so GPUWait must not be read as idle time 'inside' the frame interval."],
            ["Render thread CPU work (Java or driver code on the CPU).",
             "Render thread blocked on a lock, future, queue or driver synchronization.",
             "OS scheduling delay / core placement of the render thread.",
             "GPU idle because of fence, compositor (DWM) or present waits rather than missing CPU submissions "
             "(most relevant for 'Composed' present modes).",
             "GPU time consumed by other processes, which counts as idle for MsGPUBusy/MsGPUWait."],
            ["MsGPUWait is documented as idle time within the GPU span and is, in this capture, exactly MsGPUTime - MsGPUBusy "
             "(derived); it carries no independent information about WHY the GPU was idle and is barred from causal use.",
             "MsCPUBusy equals MsBetweenPresents and MsCPUWait is 0 in every frame: PresentMon provides no independent CPU-side "
             "attribution for this application, and MsCPUWait == 0 does NOT rule out synchronization or presentation waits.",
             "No JFR or ETW scheduler evidence is used here, so CPU-side activity is not observed at all."],
            "Render-thread stack samples (JFR ExecutionSample/NativeMethodSample), render-thread park/monitor events with low "
            "thresholds, and an OS context-switch/off-CPU trace (ETW CSwitch/ReadyThread) in the same session; a GPU queue "
            "trace (GPUView/ETW DxgKrnl) to see fence/compositor waits.",
            source_records=self._refs(tls),
            calculation="gpu_pattern from MsRenderPresentLatency/MsBetweenPresents and MsGPUTime/MsBetweenPresents thresholds "
                        f"({GPU_BACKLOG_RPL_FRACTION}, {GPU_SPAN_COVERS_FRACTION}; labelling heuristics, not physical limits)",
            clock_domain=clk,
            coverage_notes=["Metric semantics status: " + ", ".join(f"{k}={v['status']}" for k, v in sem.items()
                                                                       if k in ('MsGPUWait', 'MsGPUTime', 'MsCPUBusy', 'MsCPUWait'))]))

        # F03 render thread at window scale -----------------------------------------------------------
        win_vals: Dict[int, float] = {}
        for t in tls:
            if t.aligned_sample_idx is not None and t.render_thread_cpu_pct is not None:
                win_vals[t.aligned_sample_idx] = t.render_thread_cpu_pct
        rvals = list(win_vals.values())
        if rvals:
            dil = [t.telemetry_dilution_ratio for t in tls if t.telemetry_dilution_ratio is not None]
            findings.append(DiagnosticFinding(
                "F03_RENDER_THREAD_NOT_SATURATED_AT_WINDOW_SCALE",
                "Render thread was not at 100% of a core over the sample windows overlapping hitches",
                f"Over {len(rvals)} distinct ~1 s sample windows overlapping hitches, the render thread's CPU use had median "
                f"{statistics.median(rvals):.1f}% of one core (min {min(rvals):.1f}%, max {max(rvals):.1f}%).",
                FindingConfidence.CONFIRMED_OBSERVATION,
                [f"{len(tls)} hitches map to {len(rvals)} distinct sample windows (hitches sharing a window share its value; they are not independent samples)",
                 (f"sample windows were a median {statistics.median(dil):.1f}x longer than the hitch they contain" if dil else
                  "sample window / hitch length ratio unavailable"),
                 "A thread that is CPU-bound for a whole window would read near 100%; lower values mean it was off-CPU for part of "
                 "the window, or that the window mostly contained non-hitch time."],
                ["Render thread blocked/parked/waiting for part of the window.",
                 "Frame limiter or other intentional sleeping outside the hitch.",
                 "Preemption or core migration under heavy E-core load.",
                 "Hitch occupying only part of the window: the average mixes hitch and non-hitch time."],
                ["Values are window averages of cpu_times deltas; they are NOT the thread's CPU use during the hitch itself.",
                 "CPU time includes user and kernel (driver) time on the render thread; it does not say what code ran."],
                "Render-thread stack samples and off-CPU (context-switch) events aligned to hitch windows.",
                source_records=self._refs(tls),
                calculation="threads.verified_threads['Render thread'] of the sample whose [t_mono-interval_s, t_mono] window overlaps the hitch most",
                clock_domain=clk))
        else:
            findings.append(DiagnosticFinding(
                "F03_RENDER_THREAD_NOT_SATURATED_AT_WINDOW_SCALE", "Render-thread CPU for hitch windows is unavailable",
                "No render-thread CPU value could be matched to any hitch window.", FindingConfidence.UNRESOLVED,
                [f"telemetry samples loaded: {len(self.raw_telemetry)}"], [],
                ["Missing telemetry is reported as missing, not as zero activity."],
                "Capture subsystem telemetry with thread mapping available.", source_records=self._refs(tls),
                calculation="none", clock_domain=clk))

        # F04 DH ------------------------------------------------------------------------------------
        findings.append(self._dh_finding(tls, clk))
        # F05 JVM pauses -----------------------------------------------------------------------------
        findings.append(self._jvm_pause_finding(tls, clk))
        # F06 stacks ----------------------------------------------------------------------------------
        findings.append(self._stack_finding(tls, clk))
        # F07 In-game valinor-probe per-frame CPU/GPU pass attribution --------------------------------
        f07 = self._probe_finding(tls, clk)
        if f07 is not None:
            findings.append(f07)
        return findings

    def _probe_finding(self, tls: List[FrameContextTimeline], clk: str) -> Optional[DiagnosticFinding]:
        ps = self.probe_summary
        if not isinstance(ps, dict) or ps.get('probe_status') != 'RECORDED':
            return None
        matched = [t for t in tls if t.probe_render_ms is not None]
        dom_cpu_counts: collections.Counter = collections.Counter()
        dom_gpu_counts: collections.Counter = collections.Counter()
        for t in matched:
            if t.probe_dominant_cpu_phase:
                dom_cpu_counts[t.probe_dominant_cpu_phase.split('=')[0]] += 1
            if t.probe_dominant_gpu_pass:
                dom_gpu_counts[t.probe_dominant_gpu_pass.split('=')[0]] += 1

        ev: List[str] = []
        r_st = ps.get('render_ms') or {}
        g_st = ps.get('gl_gpu_ms') or {}
        ev.append(
            f"Probe recorded {ps.get('analyzed_frame_count', ps.get('frame_count', 0))} frames: "
            f"Render p50={r_st.get('p50', 0)} ms (p99={r_st.get('p99', 0)} ms, max={r_st.get('max', 0)} ms); "
            f"GL GPU p50={g_st.get('p50', 0)} ms (p99={g_st.get('p99', 0)} ms, max={g_st.get('max', 0)} ms)."
        )
        ev.append(f"Direct per-hitch probe match: {len(matched)}/{len(tls)} severe hitches matched on the shared QPC monotonic clock.")
        if dom_cpu_counts:
            ev.append("Dominant CPU phase on matched hitches: " + ", ".join(f"{k}={v}" for k, v in dom_cpu_counts.most_common(5)))
        if dom_gpu_counts:
            ev.append("Dominant GPU pass on matched hitches: " + ", ".join(f"{k}={v}" for k, v in dom_gpu_counts.most_common(5)))

        gpu_bd = ps.get('gpu_phase_breakdown') or {}
        if gpu_bd:
            top_gpu = sorted(gpu_bd.items(), key=lambda kv: -float((kv[1] or {}).get('p50') or 0.0))[:5]
            ev.append("Per-pass GPU p50/p95 (GL_TIMESTAMP): " + "; ".join(
                f"{(v or {}).get('label', k)}={v.get('p50', 0)}/{v.get('p95', 0)}ms" for k, v in top_gpu
            ))
        spk = self.spark_profile or {}
        chains = spk.get('caller_chains') or []
        if chains:
            ev.append("Top Spark Render-thread caller chains: " + "; ".join(
                f"{c.get('chain')} ({c.get('total_pct', 0)}%)" for c in chains[:4] if isinstance(c, dict)
            ))

        if dom_cpu_counts:
            top_phase, top_cnt = dom_cpu_counts.most_common(1)[0]
            stmt = (
                f"In-game valinor-probe directly attributed {len(matched)}/{len(tls)} severe hitches: "
                f"the most frequent dominant phase during hitches was `{top_phase}` ({top_cnt}/{len(matched)} matched hitches)."
            )
            conf = FindingConfidence.CONFIRMED_OBSERVATION if len(matched) >= max(3, len(tls) // 3) else FindingConfidence.STRONGLY_SUPPORTED_INFERENCE
        else:
            stmt = (
                f"In-game valinor-probe recorded frame-level phase timings across {ps.get('analyzed_frame_count', 0)} frames "
                f"(Render p50={r_st.get('p50', 0)} ms, GL GPU p50={g_st.get('p50', 0)} ms)."
            )
            conf = FindingConfidence.CONFIRMED_OBSERVATION

        return DiagnosticFinding(
            "F07_INGAME_PROBE_PHASE_AND_GPU_ATTRIBUTION",
            "In-game per-frame CPU phase and GL_TIMESTAMP GPU pass attribution",
            stmt, conf, ev,
            ["GPU pass timings reflect OpenGL command-stream timestamps harvested 3 frames later (non-blocking) and re-aligned offline to their source frame."],
            ["SwapBuffers (`swap_ms`) includes both driver GPU-queue backpressure and DWM/VSync presentation wait."],
            "Compare per-pass GPU p50/p95 across A/B captures with matching scene context (biome, entity/chunk counts).",
            source_records=self._refs(matched or tls),
            calculation="QPC-clock overlap of valinor_probe.jsonl frames [ts_mono_s - render_ms/1000, ts_mono_s] against PresentMon hitch windows",
            clock_domain="Shared Windows QPC monotonic seconds (System.nanoTime == PresentMon CPUStartQPCTimeInMs/1000)",
        )

    def _dh_finding(self, tls: List[FrameContextTimeline], clk: str) -> DiagnosticFinding:
        # One value per distinct sample window (hitches sharing a window must not be counted as independent).
        hitch_win: Dict[int, float] = {}
        any_overlap_idx = set()
        for t in tls:
            for m in t.telemetry_samples:
                any_overlap_idx.add(m['idx'])
            if t.aligned_sample_idx is not None and t.dh_loader_cpu_pct is not None:
                hitch_win[t.aligned_sample_idx] = t.dh_loader_cpu_pct
        hitch_dh = list(hitch_win.values())
        base_dh = []
        for w in self.tele_windows:
            if w['idx'] in any_overlap_idx:
                continue
            s = self.raw_telemetry[w['idx']].get('threads') or {}
            v = (s.get('dh_classification') or {}).get('render_loader_pct')
            if isinstance(v, (int, float)):
                base_dh.append(float(v))
        ev = []
        if hitch_dh:
            ev.append(f"DH render-loader CPU in {len(hitch_dh)} distinct sample windows overlapping hitches: median "
                      f"{statistics.median(hitch_dh):.1f}%.")
        ev.append("DH render-loader CPU in windows overlapping no hitch: " +
                  (f"median {statistics.median(base_dh):.1f}% (n={len(base_dh)})." if base_dh else
                   "no such windows exist, so no contrast between hitch and non-hitch windows can be drawn."))
        contrast = None
        if hitch_dh and len(base_dh) >= 3:
            contrast = statistics.median(hitch_dh) - statistics.median(base_dh)
            ev.append(f"Median difference (hitch windows - non-hitch windows): {contrast:+.1f} percentage points.")
        edge = None
        edge_note = "No JFR recording: lock/park/future dependencies of the render thread were not observed."
        if self.correlator.present:
            n_edge = 0
            n_mon = 0
            for t in tls:
                g = t.jfr_groups.get('render_thread_monitor', {})
                if g.get('state') == EventObservationState.CONFIRMED_OVERLAPPING_EVENT:
                    n_mon += 1
                    if any((e.get('previous_owner') or '').startswith('DH-') for e in g.get('events', [])):
                        n_edge += 1
            edge = (n_mon, n_edge)
            edge_note = (f"JFR: render-thread monitor blocking overlapped {n_mon} hitches; JFR's previous-owner field named a "
                         f"DH-* thread in {n_edge}. ThreadPark events carry no waker identity.")
        ev.append(edge_note)
        if edge and edge[1] > 0:
            conf = FindingConfidence.STRONGLY_SUPPORTED_INFERENCE
            stmt = ("The render thread was recorded blocked on monitors whose JFR-reported previous owner was a Distant "
                    "Horizons thread during some hitches; this is a candidate dependency edge for those hitches only.")
        elif contrast is not None and contrast > DH_CONTRAST_POINTS:
            conf = FindingConfidence.WEAK_HYPOTHESIS
            stmt = (f"Distant Horizons render-loader CPU is higher in sample windows overlapping hitches ({contrast:+.1f} points) than in "
                    "windows without, but no recorded lock, park, future or task dependency links DH work to the render thread. "
                    "Co-occurrence is not dependency.")
        elif contrast is not None:
            conf = FindingConfidence.UNRESOLVED
            stmt = (f"Distant Horizons render-loader CPU is not hitch-specific in this capture (difference {contrast:+.1f} points "
                    "between hitch and non-hitch windows); the data neither shows nor rules out a dependency.")
        elif hitch_dh:
            conf = FindingConfidence.UNRESOLVED
            stmt = ("Distant Horizons render-loader CPU was measured in hitch-overlapping windows, but no non-hitch windows exist to "
                    "contrast against, and no dependency record exists. Nothing hitch-specific can be concluded.")
        else:
            conf = FindingConfidence.UNRESOLVED
            stmt = "No Distant Horizons render-loader thread telemetry could be matched to the hitch windows."
        return DiagnosticFinding(
            "F04_DISTANT_HORIZONS_NOT_ESTABLISHED_AS_CAUSE", "Distant Horizons render-loader vs render-thread stalls: correlation, not dependency",
            stmt, conf, ev,
            ["DH workers and the render thread both react to fast player movement/chunk loading without depending on each other.",
             "Shared-resource contention (cores, L3 cache, memory bandwidth, driver locks) rather than a direct wait.",
             "A direct lock/future wait of the render thread on DH work (needs JFR monitor/park evidence to confirm).",
             "DH activity as a symptom of the same slow regime rather than its cause."],
            ["Thread CPU is a ~1 s window average; DH threads can be busy in the same window without overlapping the hitch itself.",
             "Hitch-overlapping windows are most windows in this capture, so contrast with non-hitch windows is weak or impossible."],
            "JFR with ThreadPark/JavaMonitorEnter at low thresholds and execution samples for render and DH threads, aligned to hitch windows; "
            "optionally an A/B with DH disabled under identical conditions.",
            source_records=self._refs(tls),
            calculation="dh_classification.render_loader_pct of the best-overlapping sample window; JFR previous_owner of render-thread monitor events",
            clock_domain=clk)

    def _jvm_pause_finding(self, tls: List[FrameContextTimeline], clk: str) -> DiagnosticFinding:
        zthreads = set()
        for s in self.raw_telemetry[:50]:
            for name in ((s.get('threads') or {}).get('verified_threads') or {}):
                if name.startswith('Z'):
                    zthreads.add(name)
        collector_note = (f"Thread names indicate ZGC ({len(zthreads)} Z* threads observed)." if zthreads else
                          "Collector identity not established from thread names.")
        if not self.correlator.present:
            st = self.jfr_instrumentation_status()
            return DiagnosticFinding(
                "F05_JVM_PAUSES_NOT_EVALUATED", "JVM stop-the-world pauses and safepoints cannot be evaluated for this capture",
                "No JFR data exists, so GC pauses, safepoints and VM operations were not observed. Neither involvement nor "
                "exoneration of the JVM can be concluded from this capture.",
                FindingConfidence.UNRESOLVED,
                [st.get('detail') or st.get('state', ''), collector_note,
                 "Collector worker threads showing ~0% CPU over ~1 s windows says little about millisecond-scale pauses and "
                 "nothing about non-GC safepoints."],
                ["Stop-the-world GC pause or other safepoint (e.g. deoptimization, thread dump, class redefinition).",
                 "No JVM pause at all (cause entirely in render-thread work or elsewhere)."],
                ["JFR events that were never recorded cannot be reconstructed retrospectively.",
                 "A concurrent collector's short pauses are by design not visible in 1 s CPU averages."],
                "A capture that records JFR (SafepointBegin/End with ExecuteVMOperation, GCPhasePause, GarbageCollection) "
                "in the same session, with its configuration persisted.",
                source_records=self._refs(tls), calculation="none (no JFR)", clock_domain=clk)
        counts = collections.Counter()
        for t in tls:
            for g in ('safepoint_window', 'vm_operation_at_safepoint', 'gc_pause', 'gc_cycle'):
                counts[(g, t.group_state(g).value if t.group_state(g) else None)] += 1
        pos_g = {g: counts[(g, 'CONFIRMED_OVERLAPPING_EVENT')] for g in ('safepoint_window', 'vm_operation_at_safepoint', 'gc_pause')}
        stall_overall = collections.Counter(t.jfr_observation_state.value for t in tls)
        all_absent = stall_overall.get('CONFIRMED_ABSENT_EVENT', 0) + stall_overall.get('NEARBY_NOT_OVERLAPPING', 0)
        ev = [collector_note,
              f"Hitch windows overlapped by: safepoint windows {pos_g['safepoint_window']}, VM ops at safepoint "
              f"{pos_g['vm_operation_at_safepoint']}, GC pause intervals {pos_g['gc_pause']}; GC cycle windows "
              f"{counts[('gc_cycle', 'CONFIRMED_OVERLAPPING_EVENT')]} (cycles are not pauses).",
              f"Overall per-hitch JFR state counts: {dict(stall_overall)}"]
        if pos_g['gc_pause'] or pos_g['vm_operation_at_safepoint']:
            conf = FindingConfidence.CONFIRMED_OBSERVATION
            stmt = ("JFR recorded stop-the-world-class intervals overlapping some hitches. Overlap shows coincidence; the share "
                    "of each hitch they explain is given by overlap_ms vs interval in the per-hitch records.")
        elif pos_g['safepoint_window']:
            conf = FindingConfidence.WEAK_HYPOTHESIS
            stmt = ("Safepoint Begin..End windows overlap some hitches, but no VM operation or GC pause interval does; the "
                    "strict stopped portion of those windows is not established.")
        elif all_absent == len(tls) and len(tls) > 0:
            conf = FindingConfidence.STRONGLY_SUPPORTED_INFERENCE
            stmt = ("No recorded safepoint, VM-operation or GC-pause interval overlapped any hitch, with verified configuration "
                    "and coverage; JVM pauses at or above the configured thresholds are unlikely to explain these hitches.")
        else:
            conf = FindingConfidence.UNRESOLVED
            stmt = ("JFR was present but could not support an absence claim for all hitches (coverage, configuration or clock "
                    "alignment); see per-hitch states.")
        return DiagnosticFinding(
            "F05_JVM_PAUSES_EVALUATED_VIA_JFR", "JVM stop-the-world pauses vs hitches (JFR)", stmt, conf, ev,
            ["Native/driver stalls and thread blocking are invisible to GC/safepoint events.",
             "Pauses below the configured JFR thresholds."],
            [f"Clock alignment uncertainty (measured lower bound): {self.clock.uncertainty_ms} ms; JVM clock mapping unmeasured.",
             "Recording coverage derived from `jfr summary` (whole seconds)."],
            "If JVM pauses are excluded, the render-thread stack samples (F06) are the next discriminator.",
            source_records=self._refs(tls),
            calculation="interval overlap of JFR event intervals with hitch windows, shrunk by measured alignment uncertainty",
            clock_domain=clk)

    def _stack_finding(self, tls: List[FrameContextTimeline], clk: str) -> DiagnosticFinding:
        if not self.correlator.present:
            return DiagnosticFinding(
                "F06_RENDER_THREAD_STACKS_NOT_RECORDED", "Java vs native execution of the render thread cannot be determined",
                "No stack samples exist for this capture. What the render thread was executing (Java code, a JNI/GL native call, "
                "or waiting) was not observed, and this cannot be reconstructed retrospectively.",
                FindingConfidence.UNRESOLVED,
                ["No JFR recording/summary in session.", "Subsystem telemetry gives only window-average CPU %, not code locations."],
                ["Java-side frame preparation", "Native GL/driver call via JNI", "Blocking synchronization",
                 "Off-CPU preemption"],
                ["Without samples, no claim about native-driver involvement is supportable."],
                "JFR THREAD_EXECUTION profile (10 ms ExecutionSample + NativeMethodSample) for the render thread; for time inside the "
                "driver, ETW CPU sampling with symbols is required (JFR shows only the Java->native entry).",
                source_records=self._refs(tls), calculation="none (no JFR)", clock_domain=clk)
        agg_top = collections.Counter()
        java_n = native_n = inside = 0
        no_sample = 0
        for t in tls:
            g = t.jfr_groups.get('render_thread_samples', {})
            if g.get('state') == EventObservationState.SAMPLED_EVIDENCE_IN_WINDOW:
                inside += 1
                java_n += g.get('java_samples', 0)
                native_n += g.get('native_samples', 0)
                for m, c in g.get('top_frames', []):
                    agg_top[m] += c
            elif g.get('state') == EventObservationState.NO_SAMPLES_IN_WINDOW:
                no_sample += 1
        total = java_n + native_n
        ev = [f"{inside} of {len(tls)} hitch windows contain >=1 render-thread sample; {no_sample} contain none "
              "(no samples is not evidence of idleness)",
              f"samples in hitch windows: {java_n} Java-state, {native_n} native-state",
              f"most frequent top-of-stack methods: {agg_top.most_common(SAMPLE_STACK_SUMMARY_TOP_N)}"]
        installed_mods = _extract_installed_mods(self.metadata)
        mod_hits: collections.Counter = collections.Counter()
        for m, c in agg_top.items():
            attr = _attribute_symbol_to_mod(m, installed_mods)
            if attr:
                mod_hits[f"{attr['mod_name']} ({attr['mod_id']})"] += c
        if mod_hits:
            ev.append("Mod packages in hitch-window top frames (sampled, not exact CPU time): "
                      + ", ".join(f"{k}: {v}" for k, v in mod_hits.most_common(5)))
        hl = self.jfr_highlights(tls) or {}
        rsa = (hl.get('render_stack_analysis') or {}).get('hitch_window') or (hl.get('render_stack_analysis') or {}).get('recording_wide') or {}
        if rsa:
            gw = rsa.get('gl_waits') or {}
            wait_parts = [f"{k}={v}" for k, v in gw.items() if v]
            if wait_parts:
                ev.append("Render-thread GL/wait stack classification: " + ", ".join(wait_parts))
            top_chains = rsa.get('top_caller_chains') or []
            if top_chains:
                ev.append("Top deobfuscated caller chains: " + "; ".join(f"{c} ({n})" for c, n in top_chains[:5]))
        conf = FindingConfidence.STRONGLY_SUPPORTED_INFERENCE if total >= 30 else (
            FindingConfidence.WEAK_HYPOTHESIS if total > 0 else FindingConfidence.UNRESOLVED)
        stmt = (f"{total} render-thread stack samples fall inside hitch windows; they are a sparse, biased snapshot of what the "
                "thread was doing at sample instants." if total else
                "JFR is present but no render-thread samples fall inside hitch windows; nothing can be said about what the "
                "render thread was executing.")
        return DiagnosticFinding(
            "F06_RENDER_THREAD_SAMPLED_STACKS", "Render-thread sampled stacks inside hitch windows", stmt, conf, ev,
            ["Java computation vs JNI/GL native call vs waiting; samples cannot see waiting or unsampled threads."],
            ["Sampling selects a subset of threads per period; per-thread sample rates are below the nominal rate.",
             "NativeMethodSample shows the native method entered from Java, not time inside the driver or its internals.",
             "Sample timestamps are aligned with the measured clock-offset uncertainty only."],
            "ETW CPU sampling with symbols (or a driver-side profiler) to attribute time inside the native driver; render-thread "
            "ThreadPark/MonitorEnter at lower thresholds to see waiting.",
            source_records=self._refs(tls),
            calculation="render-thread samples with timestamps inside [window_start+u, window_end-u]",
            clock_domain=clk)

    # -- reporting ----------------------------------------------------------------------------
    def _meta_get(self, *path: str) -> Any:
        cur: Any = self.metadata
        for p in path:
            if not isinstance(cur, dict):
                return None
            cur = cur.get(p)
        return cur

    def _presentmon_version(self) -> str:
        v = self._meta_get('frame_provider_stats', 'provider_version')
        if isinstance(v, str) and v and v != 'Custom Path':
            return v
        cmd = self._meta_get('frame_provider_stats', 'command_line')
        if isinstance(cmd, list) and cmd:
            m = re.search(r"PresentMon-([\d.]+)", str(cmd[0]))
            if m:
                return f"PresentMon {m.group(1)} (from executable name)"
        return 'unknown'

    def generate_enhanced_report(self) -> str:
        dist = self.calculate_frame_distribution()
        all_tls = self.extract_hitch_timelines(HITCH_THRESHOLD_MS, limit=None)
        top = sorted(all_tls, key=lambda t: -t.frame_interval_ms)[:20]
        findings = self.synthesize_diagnostic_findings()
        jst = self.jfr_instrumentation_status()
        ck = self.capture_checks
        L: List[str] = []
        A = L.append
        A("# Valinor Enhanced Hitch Diagnostic Report")
        A(f"**Engine**: v{ENGINE_VERSION}  ")
        A(f"**Session**: `{self.session_dir}`  ")
        A(f"**Target PID**: `{self.metadata.get('target_pid', 'unknown')}` | **Mode**: `{self.metadata.get('mode', self.metadata.get('capture_mode', 'unknown'))}` | "
          f"**PresentMon**: `{self._presentmon_version()}`  ")
        A(f"**Frames**: {dist['total_frames']} total, {dist['valid_frames']} valid")
        A("")
        A("## 1. Instrumentation coverage and blind spots")
        A("")
        A(f"* **JFR status**: `{jst['state']}` - {jst.get('detail') or ('source: ' + str(jst.get('source')))}")
        for n in jst.get('notes', []):
            A(f"  * {n}")
        A(f"* **Frame window convention**: `{self.window_info['convention']}` "
          f"(forward matches {self.window_info['forward_matches']}/{self.window_info['pairs']}, backward matches "
          f"{self.window_info['backward_matches']}/{self.window_info['pairs']} consecutive pairs). "
          "A frame record spans [CPUStart, CPUStart + interval] when FORWARD.")
        A(f"* **Telemetry**: {len(self.raw_telemetry)} samples, {len(self.tele_windows)} with a usable measurement window; each "
          "sample measures [t_mono - interval_s, t_mono], so per-thread values are window averages (not values during a hitch).")
        c = self.clock
        A(f"* **Clock alignment (wall<->monotonic)**: source `{c.source}`; measured uncertainty lower bound "
          f"{'%.3f ms' % c.uncertainty_ms if c.uncertainty_ms is not None else 'unquantified'}. " + " ".join(c.notes))
        A("* **Blind spots of this capture type**: " + (
            "JVM pauses/safepoints, render-thread stacks (Java vs native), lock/park/future dependencies, OS scheduling (off-CPU) "
            "and GPU queue waits were NOT observed; a deeper capture (JFR thread-execution profile plus OS scheduler/GPU-queue "
            "traces) is what would resolve them." if not self.correlator.present else
            "Time inside the native graphics driver internals is not symbol-attributed without ETW SampledProfile; JFR shows "
            "sampled Java/JNI stacks and events above thresholds." + (
                " In-game per-frame CPU/GPU phases are recorded via valinor-probe." if isinstance(self.probe_summary, dict) and self.probe_summary.get('probe_status') == 'RECORDED' else ""
            )))
        if isinstance(self.probe_summary, dict) and self.probe_summary.get('probe_status') == 'RECORDED':
            ps = self.probe_summary
            gpu_meth = (ps.get('clock_anchor') or {}).get('gpu_method') or ('GL_TIMESTAMP' if ps.get('gpu_phase_breakdown') else 'GL_TIME_ELAPSED')
            has_jsonl = os.path.isfile(os.path.join(self.session_dir, "valinor_probe.jsonl"))
            A(f"* **In-game probe (`valinor-probe`)**: `RECORDED` ({ps.get('analyzed_frame_count', ps.get('frame_count', 0))} frames | "
              f"GPU method: `{gpu_meth}` | per-frame join source: `{'valinor_probe.jsonl' if has_jsonl else 'worst_frames fallback'}`)")
            sc = ps.get('scene_summary')
            if isinstance(sc, dict) and sc.get('samples'):
                biomes_s = ", ".join(b.get('biome', '?') for b in (sc.get('top_biomes') or [])[:2]) or "unknown"
                ent_s = f"{sc['entities_rendered']['p50']:.0f} (max {sc['entities_rendered']['max']:.0f})" if sc.get('entities_rendered') else "n/a"
                chk_s = f"{sc['chunks_rendered']['p50']:.0f}" if sc.get('chunks_rendered') else "n/a"
                part_s = f"{sc['particles_active']['p50']:.0f}" if sc.get('particles_active') else "n/a"
                A(f"  * **Scene context (1 Hz, n={sc['samples']})**: biomes=`{biomes_s}` | rain={sc.get('rain_pct', 0)}% | "
                  f"rendered entities p50={ent_s} | chunks p50={chk_s} | particles p50={part_s}")
        if isinstance(self.etw_summary, dict) and self.etw_summary.get('etw_status') == 'RECORDED':
            sched = self.etw_summary.get('scheduler_stats') or {}
            A(f"* **ETW scheduler trace**: `RECORDED` (CSwitch={sched.get('cswitch_events', 0)}, "
              f"max off-CPU wait={sched.get('max_off_cpu_wait_ms', 0)} ms, "
              f"preemptions>=15ms={sched.get('preemptions_over_15ms', 0)})")
        jh = self.jfr_highlights(timelines=all_tls)
        if jh:
            A("* **JFR recording-wide highlights** *(full recording scope; see Section 5 / F05-F06 for hitch-window overlap)*:")
            A(f"  * Execution samples: {jh['total_execution_samples']} total | "
              f"Render thread: {jh['render_execution_samples']} ({jh['render_native_samples']} native)")
            A(f"  * Safepoints: {jh['total_safepoints']} (max {jh['max_safepoint_ms']} ms) | "
              f"GC pauses: {jh['total_gc_pauses']} (max {jh['max_gc_pause_ms']} ms) | "
              f"Monitor waits: {jh['monitor_wait_count']} (max {jh['max_monitor_wait_ms']} ms) | "
              f"Render-thread parks: {jh['render_park_count']} (max {jh['render_park_max_ms']} ms)")
            if jh.get('top_render_frames'):
                top_str = "; ".join(f"`{_deobfuscate_mc_symbol(m)}` ({c})" for m, c in jh['top_render_frames'][:5])
                A(f"  * Top Render-thread frames (recording-wide): {top_str}")
            if jh.get('top_render_park_classes'):
                pk_str = ", ".join(f"`{cls}` ({cnt}, max {mx} ms)" for cls, cnt, mx in jh['top_render_park_classes'][:4])
                A(f"  * Top Render-thread parked blockers: {pk_str}")
        A("")
        A("## 2. Frame interval statistics")
        A("")
        A("| Metric | Value |")
        A("| :--- | :--- |")
        A(f"| median | {dist['median_ms']} ms |")
        A(f"| p90 / p95 / p99 | {dist['p90_ms']} / {dist['p95_ms']} / {dist['p99_ms']} ms |")
        A(f"| p99.9 | {dist['p99_9_ms'] if dist['p99_9_ms'] is not None else 'n/a (<1000 samples)'} |")
        A(f"| max | {dist['max_ms']} ms |")
        A(f"| intervals >= 50 / 100 / 200 / 300 ms | {dist['hitches_50ms']} / {dist['hitches_100ms']} / {dist['hitches_200ms']} / {dist['hitches_300ms']} |")
        A(f"| intervals >= 3x median | {dist['frames_ge_3x_median']} |")
        A("")
        if isinstance(self.probe_summary, dict) and self.probe_summary.get('probe_status') == 'RECORDED':
            gpu_bd = self.probe_summary.get('gpu_phase_breakdown') or {}
            if gpu_bd:
                A("### In-Game Per-Pass GPU Breakdown (`GL_TIMESTAMP`, non-blocking)")
                A("")
                A("| GPU Pass | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) | Share of GPU p50 |")
                A("| :--- | :--- | :--- | :--- | :--- | :--- |")
                for _gk, gv in sorted(gpu_bd.items(), key=lambda kv: -float((kv[1] or {}).get('p50') or 0.0)):
                    if isinstance(gv, dict):
                        A(f"| {gv.get('label', _gk)} | {gv.get('p50', 0):.2f} | {gv.get('p95', 0):.2f} | "
                          f"{gv.get('p99', 0):.2f} | {gv.get('max', 0):.2f} | {gv.get('pct_of_gpu_p50', 0):.1f}% |")
                A("")
        A("## 3. PresentMon metric semantics used by this analysis")
        A("")
        A(f"Definitions are quoted from the PresentMon README ({PRESENTMON_DOC_URL}). Status reflects invariants observed in THIS capture.")
        A("")
        A("| Metric | Documented definition | Status | Causal use | Note |")
        A("| :--- | :--- | :--- | :--- | :--- |")
        for k, v in self.metric_semantics.items():
            A(f"| `{k}` | {v['documented']} | {v['status']} | **{v['causal_use']}** | {v['note']}{' Evidence: ' + v['evidence'] + '.' if v.get('evidence') else ''} |")
        A("")
        A("**Checks computed over all frames of this capture**")
        A("")
        A(f"* `MsGPUTime - (MsGPUBusy + MsGPUWait)`: max |residual| {ck['gpu_time_identity_max_residual_ms']} ms over {ck['gpu_time_identity_frames_checked']} frames. "
          "This shows MsGPUWait is consistent with being computed from the other two; it is **not** independent evidence about why the GPU was idle.")
        A(f"* `(MsGPULatency + MsGPUTime) - (MsBetweenPresents + MsRenderPresentLatency)`: max |residual| {ck['gpu_span_identity_max_residual_ms']} ms over {ck['gpu_span_identity_frames_checked']} frames. "
          "Given the documented definitions of those columns this means MsGPUTime is a span [CPUStart + MsGPULatency, Present + MsRenderPresentLatency]; it is consistency, not proof of GPU behavior.")
        A(f"* MsGPUTime > MsBetweenPresents in {ck['gpu_time_exceeds_interval_frames']}/{ck['frames']} frames; MsGPUWait > MsBetweenPresents in {ck['gpu_wait_exceeds_interval_frames']} frames. "
          "GPU quantities describe a GPU span that need not lie inside the Present-to-Present interval, so they cannot be subtracted from or compared as fractions of it without positioning the span.")
        A(f"* `MsCPUBusy == MsBetweenPresents` in {ck['cpu_busy_equals_present_interval_frames']}/{ck['frames']} frames; `MsCPUWait != 0` in {ck['cpu_wait_nonzero_frames']}/{ck['cpu_wait_frames_seen']}; `MsInPresentAPI != 0` in {ck['in_present_api_nonzero_frames']}/{ck['in_present_api_frames_seen']}. "
          "These columns carry no information beyond MsBetweenPresents in this capture (mechanism not documented in the README; consistent with CPU start being derived from Present timestamps).")
        fl, cp = ck['display_change_minus_present_flip_frames'], ck['display_change_minus_present_composed_frames']
        if fl:
            A(f"* `MsBetweenDisplayChange - MsBetweenPresents` (flip frames): median |d| {fl['median_abs_ms']} ms, p95 {fl['p95_abs_ms']} ms, max {fl['max_abs_ms']} ms (n={fl['n']}).")
        if cp:
            A(f"* Same for composed frames: median |d| {cp['median_abs_ms']} ms, max {cp['max_abs_ms']} ms (n={cp['n']}). The display-change interval is a different clock event; agreement in magnitude with another column is not evidence of a relationship.")
        A(f"* Present modes: {ck['present_modes']}")
        ex = next((t for t in top if t.gpu_wait_exceeds_cpu_interval), None)
        if ex:
            A("")
            A(f"**Worked example - Seq {ex.sequence_id} (line {ex.source_line})**: interval {ex.ms_between_presents} ms; GPU span starts "
              f"{ex.ms_gpu_latency} ms after CPUStart and ends {ex.gpu_span_end_offset_ms} ms after CPUStart, i.e. {ex.gpu_span_beyond_interval_ms} ms AFTER the Present call "
              f"(= MsRenderPresentLatency {ex.ms_render_present_latency}). MsGPUBusy {ex.ms_gpu_busy} ms + MsGPUWait {ex.ms_gpu_wait} ms = MsGPUTime {ex.ms_gpu_time} ms are quantities of that "
              f"{ex.ms_gpu_time} ms GPU span, not of the {ex.ms_between_presents} ms CPU interval. Mode: {ex.present_mode}. "
              "Why the GPU was idle for most of that span is not determined by these metrics.")
        A("")
        A("## 4. Worst hitch intervals (traceable records)")
        A("")
        A(f"Window = {self.window_info['convention']}; telemetry values are window averages over `window len` ms; JFR state is the per-hitch overall state "
          "(see JSON for per-group detail).")
        A("")
        has_probe_col = any(t.probe_render_ms is not None or t.probe_spark_snapshot is not None for t in top)
        if has_probe_col:
            A("| Seq | src line | window start..end (mono s) | interval ms | x median | pattern | MsGPUBusy | GPU span end vs Present | gpu_pattern | Render CPU% (win avg) | DH loader% (win avg) | window len / hitch | JFR | In-Game Probe (CPU / GPU / Stack) |")
            A("| :-- | :-- | :-- | :-- | :-- | :-- | :-- | :-- | :-- | :-- | :-- | :-- | :-- | :-- |")
        else:
            A("| Seq | src line | window start..end (mono s) | interval ms | x median | pattern | MsGPUBusy | GPU span end vs Present | gpu_pattern | Render CPU% (win avg) | DH loader% (win avg) | window len / hitch | JFR |")
            A("| :-- | :-- | :-- | :-- | :-- | :-- | :-- | :-- | :-- | :-- | :-- | :-- | :-- |")

        def fmt(v: Any, suffix: str = "") -> str:
            return f"{v}{suffix}" if v is not None else "n/a"

        def fmt_probe(t: FrameContextTimeline) -> str:
            bits: List[str] = []
            if t.probe_dominant_cpu_phase:
                bits.append(f"CPU:{t.probe_dominant_cpu_phase}")
            if t.probe_dominant_gpu_pass:
                bits.append(f"GPU:{t.probe_dominant_gpu_pass}")
            elif t.probe_gl_gpu_ms is not None:
                bits.append(f"GPU:{t.probe_gl_gpu_ms:.1f}ms")
            if t.probe_spark_snapshot:
                sn = t.probe_spark_snapshot
                top_f = _deobfuscate_mc_symbol((sn.get('frames') or ['?'])[0])
                bits.append(f"Stack:{sn.get('mod','?')}({top_f})")
            if t.etw_off_cpu_wait_ms is not None:
                bits.append(f"ETWWait:{t.etw_off_cpu_wait_ms:.1f}ms")
            return "; ".join(bits) if bits else "n/a"

        for t in top:
            wl = t.telemetry_samples and max(t.telemetry_samples, key=lambda m: m['overlap_ms'])['len_ms']
            beyond = fmt(t.gpu_span_beyond_interval_ms, ' ms')
            row_str = (
                f"| {t.sequence_id} | {fmt(t.source_line)} | {t.window_start_mono}..{t.window_end_mono} | {t.frame_interval_ms} | "
                f"{fmt(t.interval_to_median_ratio)} | {t.hitch_pattern.value} | {fmt(t.ms_gpu_busy)} | {beyond} | {t.gpu_pattern} | "
                f"{fmt(t.render_thread_cpu_pct)} | {fmt(t.dh_loader_cpu_pct)} | {fmt(t.telemetry_dilution_ratio, 'x') if wl else 'n/a'} | {t.jfr_observation_state.value} |"
            )
            if has_probe_col:
                row_str += f" {fmt_probe(t)} |"
            A(row_str)
        A("")
        A("## 5. Findings")
        A("")
        for f in findings:
            A(f"### {f.finding_id}: {f.title}")
            A(f"**Confidence**: `{f.confidence.value}`  ")
            A(f"**Finding**: {f.statement}  ")
            A("")
            A("**Evidence**:")
            for p in f.evidence_points:
                A(f"- {p}")
            A("")
            A(f"**Calculation**: {f.calculation or 'n/a'}  ")
            A(f"**Clock domain**: {f.clock_domain or 'n/a'}  ")
            if f.source_records:
                A(f"**Source records (Seq ids, first {len(f.source_records)})**: {f.source_records}  ")
            A("")
            A("**Alternative explanations**:")
            for p in f.competing_explanations or ["none identified"]:
                A(f"- {p}")
            A("")
            A("**Limitations**:")
            for p in f.limitations:
                A(f"- {p}")
            for p in f.coverage_notes:
                A(f"- {p}")
            A("")
            A(f"**Next discriminating observation**: {f.next_discriminating_observation}")
            A("")
            A("---")
            A("")
        return "\n".join(L)

    def _attribute_samples_to_mods(self, samples: List[Dict[str, Any]], render_name: str,
                                   installed_mods: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Aggregate sampled stack frames by attributed mod package (Render + worker threads)."""
        by_mod: Dict[str, Dict[str, Any]] = {}
        sym_cache: Optional[Dict[str, Optional[Dict[str, str]]]] = getattr(self, '_symbol_mod_cache', None)
        if sym_cache is None:
            sym_cache = {}
            self._symbol_mod_cache = sym_cache
        for s in samples:
            if '_mod_attr_done' in s:
                matched = s.get('_mod_attr_info')
                matched_sym = s.get('_mod_attr_sym', '')
            else:
                matched = None
                matched_sym = ""
                af = s.get('app_frame')
                if isinstance(af, str) and af:
                    m_info = _attribute_symbol_to_mod(af, installed_mods, _cache=sym_cache)
                    if m_info:
                        matched = m_info
                        matched_sym = af
                if not matched:
                    tm = s.get('top_method')
                    if isinstance(tm, str) and tm and tm != af:
                        m_info = _attribute_symbol_to_mod(tm, installed_mods, _cache=sym_cache)
                        if m_info:
                            matched = m_info
                            matched_sym = tm
                if not matched:
                    frames = s.get('frames')
                    if isinstance(frames, list):
                        for fr in frames[:16]:
                            if isinstance(fr, str) and fr and fr != tm and fr != af:
                                m_info = _attribute_symbol_to_mod(fr, installed_mods, _cache=sym_cache)
                                if m_info:
                                    matched = m_info
                                    matched_sym = fr
                                    break
                s['_mod_attr_done'] = True
                s['_mod_attr_info'] = matched
                s['_mod_attr_sym'] = matched_sym
            if not matched:
                continue
            key = matched['mod_id'] or matched['mod_name']
            entry = by_mod.setdefault(key, {
                'mod_id': matched['mod_id'],
                'mod_name': matched['mod_name'],
                'version': matched['version'],
                'render_samples': 0,
                'total_samples': 0,
                '_methods': collections.Counter(),
                '_threads': collections.Counter(),
            })
            entry['total_samples'] += 1
            tname = str(s.get('thread_name') or '')
            if tname == render_name:
                entry['render_samples'] += 1
            if matched_sym:
                entry['_methods'][matched_sym] += 1
            if tname:
                entry['_threads'][tname] += 1

        results = []
        for entry in by_mod.values():
            results.append({
                'mod_id': entry['mod_id'],
                'mod_name': entry['mod_name'],
                'version': entry['version'],
                'render_samples': entry['render_samples'],
                'total_samples': entry['total_samples'],
                'top_methods': entry['_methods'].most_common(3),
                'top_threads': entry['_threads'].most_common(3),
            })
        results.sort(key=lambda r: (-r['render_samples'], -r['total_samples']))
        return results[:8]

    def jfr_highlights(self, timelines: Optional[List[FrameContextTimeline]] = None) -> Optional[Dict[str, Any]]:
        """Session-wide summary of recorded JFR facts, kept distinct from per-hitch window overlap."""
        if not self.correlator.present or not self.correlator.d:
            return None
        cache_key = len(timelines) if timelines is not None else -1
        hl_cache = getattr(self, '_jfr_highlights_cache', None)
        if hl_cache is None:
            hl_cache = {}
            self._jfr_highlights_cache = hl_cache
        if cache_key in hl_cache:
            return hl_cache[cache_key]
        d = self.correlator.d
        exec_samples = d.get('execution_samples') or []
        render_name = self.correlator._render_thread_name() if hasattr(self.correlator, '_render_thread_name') else RENDER_THREAD_NAME
        render_exec = [e for e in exec_samples if e.get('thread_name') == render_name]
        render_native = [e for e in render_exec if e.get('event_type') == 'jdk.NativeMethodSample']
        render_top = collections.Counter(e.get('top_method') for e in render_exec if e.get('top_method')).most_common(8)

        parks = [e for e in (d.get('thread_park_events') or []) if e.get('thread_name') == render_name]
        park_stats: Dict[str, List[float]] = {}
        for p in parks:
            cls = p.get('parked_class') or '(unknown)'
            dur = _f(p.get('duration_ms')) or 0.0
            park_stats.setdefault(cls, []).append(dur)
        top_parks = sorted(
            [(cls, len(durs), round(max(durs), 2)) for cls, durs in park_stats.items()],
            key=lambda x: (-x[2], -x[1]),
        )[:5]

        mons = d.get('monitor_events') or []
        render_monitors = [m for m in mons if m.get('thread_name') == render_name]
        mon_stats: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for m in mons:
            mcls = str(m.get('monitor_class') or '(unknown)')
            prev = str(m.get('previous_owner') or '(unknown)')
            waiter = str(m.get('thread_name') or '(unknown)')
            dur = _f(m.get('duration_ms')) or 0.0
            entry = mon_stats.setdefault((mcls, prev), {'durs': [], 'waiters': collections.Counter()})
            entry['durs'].append(dur)
            entry['waiters'][waiter] += 1
        top_lock_rows = sorted(
            [
                (mcls, prev, len(info['durs']), round(max(info['durs']), 2), [w for w, _ in info['waiters'].most_common(3)])
                for (mcls, prev), info in mon_stats.items()
            ],
            key=lambda x: (-x[3], -x[2]),
        )[:5]
        top_locks = [(mcls, prev, cnt, mx) for mcls, prev, cnt, mx, _ in top_lock_rows]
        top_lock_details = [
            {
                'monitor_class': mcls,
                'previous_owner': prev,
                'count': cnt,
                'max_ms': mx,
                'waiter_threads': waiters,
            }
            for mcls, prev, cnt, mx, waiters in top_lock_rows
        ]

        file_ios = d.get('file_io_events') or []
        max_file_io_ms = max(
            [(_f(f.get('duration_ms')) or 0.0) for f in file_ios]
            + [(_f(d.get('max_file_io_stall_ms')) or 0.0)],
            default=0.0,
        )

        installed_mods = _extract_installed_mods(self.metadata)
        mod_attr = self._attribute_samples_to_mods(exec_samples, render_name, installed_mods) if exec_samples else []
        total_rec_render = len(render_exec)
        for m in mod_attr:
            m['recording_render_pct'] = round((m['render_samples'] / total_rec_render) * 100.0, 1) if total_rec_render > 0 else None

        hitch_mod_attr: List[Dict[str, Any]] = []
        hitch_render_samples_count = 0
        non_hitch_render_samples_count = 0
        hitch_render_samples: List[Dict[str, Any]] = []
        if timelines and exec_samples and self.clock.offset_used is not None:
            u_s = (self.clock.uncertainty_ms or 0.0) / 1000.0
            windows = [(t.window_start_mono - u_s, t.window_end_mono + u_s) for t in timelines]
            offset = self.clock.offset_used
            hitch_samples = []
            non_hitch_samples = []
            for s in exec_samples:
                t_m = _f(s.get('timestamp_mono'))
                if t_m is None and offset is not None:
                    # Fallback if only wall timestamp present
                    t_m = _f(s.get('timestamp_wall'))
                    if t_m is not None:
                        t_m = t_m - offset
                if t_m is None:
                    continue
                if any(wa <= t_m <= wb for wa, wb in windows):
                    hitch_samples.append(s)
                    if s.get('thread_name') == render_name:
                        hitch_render_samples_count += 1
                        hitch_render_samples.append(s)
                else:
                    non_hitch_samples.append(s)
                    if s.get('thread_name') == render_name:
                        non_hitch_render_samples_count += 1
            if hitch_samples:
                hitch_mod_attr = self._attribute_samples_to_mods(hitch_samples, render_name, installed_mods)
                base_mod_attr = self._attribute_samples_to_mods(non_hitch_samples, render_name, installed_mods) if non_hitch_samples else []
                base_by_key = {(b.get('mod_id') or b.get('mod_name')): b for b in base_mod_attr}
                for entry in hitch_mod_attr:
                    k = entry.get('mod_id') or entry.get('mod_name')
                    h_pct = round((entry['render_samples'] / hitch_render_samples_count) * 100.0, 1) if hitch_render_samples_count > 0 else 0.0
                    b_entry = base_by_key.get(k)
                    b_render = int(b_entry.get('render_samples') or 0) if b_entry else 0
                    b_pct = round((b_render / non_hitch_render_samples_count) * 100.0, 1) if non_hitch_render_samples_count > 0 else None
                    entry['hitch_render_pct'] = h_pct
                    entry['baseline_render_pct'] = b_pct
                    entry['hitch_enrichment_ratio'] = round(h_pct / b_pct, 2) if (b_pct is not None and b_pct > 0) else None

        gc_evs = d.get('gc_events') or []
        sp_evs = d.get('safepoint_events') or []
        gc_pauses = d.get('gc_phase_pauses') or []
        max_gc_ms = max(
            [(_f(g.get('longest_pause_ms')) or _f(g.get('duration_ms')) or 0.0) for g in gc_evs]
            + [(_f(p.get('duration_ms')) or 0.0) for p in gc_pauses],
            default=0.0,
        )
        max_sp_ms = max(
            [((_f(s.get('duration_ms')) or 0.0) + (_f(s.get('end_duration_ms')) or 0.0)) for s in sp_evs]
            + [(_f(d.get('max_safepoint_duration_ms')) or 0.0)],
            default=0.0,
        )
        max_mon_ms = max(
            [(_f(m.get('duration_ms')) or 0.0) for m in mons]
            + [(_f(d.get('max_monitor_wait_ms')) or 0.0)],
            default=0.0,
        )
        render_stack_analysis = {
            'recording_wide': _summarize_render_call_stacks(render_exec, installed_mods) if render_exec else {},
            'hitch_window': _summarize_render_call_stacks(hitch_render_samples, installed_mods) if hitch_render_samples else {},
        }
        res_dict = {
            'total_execution_samples': int(d.get('total_execution_samples') or len(exec_samples)),
            'render_execution_samples': len(render_exec),
            'render_native_samples': len(render_native),
            'total_safepoints': int(d.get('total_safepoints') or len(sp_evs)),
            'max_safepoint_ms': round(max_sp_ms, 2),
            'total_gc_pauses': int(d.get('total_gc_pauses') or len(gc_evs)),
            'max_gc_pause_ms': round(max_gc_ms, 2),
            'monitor_wait_count': int(d.get('monitor_wait_events_count') or len(mons)),
            'max_monitor_wait_ms': round(max_mon_ms, 2),
            'render_monitor_count': len(render_monitors),
            'render_monitor_max_ms': round(max(((_f(m.get('duration_ms')) or 0.0) for m in render_monitors), default=0.0), 2),
            'file_io_count': int(d.get('file_io_stalls_count') or len(file_ios)),
            'max_file_io_ms': round(max_file_io_ms, 2),
            'render_park_count': len(parks),
            'render_park_max_ms': round(max(((_f(p.get('duration_ms')) or 0.0) for p in parks), default=0.0), 2),
            'top_render_frames': render_top,
            'top_render_park_classes': top_parks,
            'monitor_top_locks': top_locks,
            'monitor_top_lock_details': top_lock_details,
            'mod_sample_attribution': mod_attr,
            'hitch_window_render_samples': hitch_render_samples_count,
            'non_hitch_render_samples': non_hitch_render_samples_count,
            'hitch_window_mod_attribution': hitch_mod_attr,
            'hotspot_packages': d.get('hotspot_packages') or [],
            'total_compilation_events': int(d.get('total_compilation_events') or len(d.get('compilation_events') or [])),
            'max_compilation_duration_ms': round(float(d.get('max_compilation_duration_ms') or 0.0), 2),
            'allocation_samples_count': int(d.get('allocation_samples_count') or 0),
            'top_allocation_classes': d.get('top_allocation_classes') or [],
            'render_stack_analysis': render_stack_analysis,
        }
        hl_cache[cache_key] = res_dict
        return res_dict

    def export_data_dict(self) -> Dict[str, Any]:
        if getattr(self, '_exported_data_cache', None) is not None:
            return self._exported_data_cache
        dist = self.calculate_frame_distribution()
        all_tls = self.extract_hitch_timelines(HITCH_THRESHOLD_MS, limit=None)
        top = sorted(all_tls, key=lambda t: -t.frame_interval_ms)[:25]
        findings = self.synthesize_diagnostic_findings()
        res = {
            'engine_version': ENGINE_VERSION,
            'session_dir': self.session_dir,
            'metadata_summary': {k: self.metadata.get(k) for k in ('session_id', 'mode', 'target_pid', 'start_time', 'end_time',
                                                                   'capture_integrity') if k in self.metadata},
            'distribution': dist,
            'window_convention': self.window_info,
            'clock_alignment': self.clock.to_dict(),
            'jfr_instrumentation': self.jfr_instrumentation_status(),
            'jfr_coverage': self.correlator.coverage_description(),
            'jfr_highlights': self.jfr_highlights(timelines=all_tls),
            'telemetry': {'samples': len(self.raw_telemetry), 'usable_windows': len(self.tele_windows)},
            'metric_semantics': self.metric_semantics,
            'capture_checks': self.capture_checks,
            'domain_metrics_summary': self.capture_checks,
            'severe_hitch_count': len(all_tls),
            'top_hitches': [t.to_dict() for t in top],
            'diagnostic_findings': [f.to_dict() for f in findings],
        }
        if self.probe_summary is not None:
            res['probe_summary'] = self.probe_summary
        if self.etw_summary is not None:
            res['etw_summary'] = self.etw_summary
        self._exported_data_cache = res
        return res

    def run_and_save(self, output_dir: Optional[str] = None) -> Tuple[str, str]:
        """Writes the report and structured data. Defaults to analysis_output/<session> - never into the capture."""
        out_dir = output_dir or os.path.join(ANALYSIS_OUTPUT_ROOT, os.path.basename(os.path.normpath(self.session_dir)))
        os.makedirs(out_dir, exist_ok=True)
        md_path = os.path.join(out_dir, "enhanced_investigation_report.md")
        with open(md_path, 'w', encoding='utf-8') as f:
            f.write(self.generate_enhanced_report())
        json_path = os.path.join(out_dir, "enhanced_investigation_data.json")
        with open(json_path, 'w', encoding='utf-8') as f:
            json.dump(self.export_data_dict(), f, indent=2, default=str)
        return md_path, json_path


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Valinor Diagnostics Enhanced Temporal Correlation Engine")
    parser.add_argument("--session-dir", required=True, help="Path to a raw telemetry capture session directory (read-only)")
    parser.add_argument("--output-dir", default=None, help="Output directory (default: analysis_output/<session name>)")
    args = parser.parse_args()
    engine = TemporalCorrelationEngine(session_dir=args.session_dir)
    md_path, json_path = engine.run_and_save(output_dir=args.output_dir)
    print(f"Enhanced report written to: {md_path}")
    print(f"Enhanced structured data written to: {json_path}")


if __name__ == "__main__":
    main()
