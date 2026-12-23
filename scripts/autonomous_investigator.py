"""
Valinor Diagnostics - Autonomous Performance Investigation Engine (Phase 13)

Philosophy:
MEASURE -> SEGMENT -> FIND BAD FRAMES -> COMPARE BAD VS GOOD -> CORRELATE SUBSYSTEMS -> RANK HYPOTHESES -> EXPLAIN EVIDENCE -> STATE LIMITATIONS -> RECOMMEND TEST

Strict Invariants:
1. READ-ONLY: Never injects into Minecraft, hooks OpenGL/DXGI, or alters game binaries/settings.
2. CONTEXT AWARE: Automatically isolates ACTIVE_GAMEPLAY + FOCUSED frames from UNCONVENTIONAL/UNFOCUSED/MINIMIZED intervals.
3. EVIDENCE TIER VS CONFIDENCE: Keeps methodological tier (Tier 1-4) strictly distinct from subjective confidence (HIGH/MEDIUM/LOW).
4. UNBIASED CANDIDATES: Generates deterministic candidate hypotheses from empirical evidence (CPU_RENDER_PRESSURE, GPU_RENDER_PRESSURE, DH_RENDER_PRESSURE, DH_UPDATE_PRESSURE, JVM_MEMORY_PRESSURE, MULTI_SUBSYSTEM_PRESSURE, POSSIBLE_SYNCHRONIZATION_OR_WAIT, UNKNOWN).
5. HONEST LIMITATIONS: States explicitly what cannot be determined without in-process hooks (shader passes, internal OpenGL loops, remote server tick execution).
"""

import bisect
import os
import sys
import json
import tempfile
from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Dict, List, Optional, Any, Tuple

# Ensure both repository root and scripts/ directory are on sys.path
_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
from app_paths import get_app_dir
_REPO_ROOT = get_app_dir()
for _p in (_REPO_ROOT, _SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# ==============================================================================
# INVESTIGATION THRESHOLDS & TUNABLE CONSTANTS
# ==============================================================================
HITCH_CLUSTER_THRESHOLD_MS = 100.0          # Frame interval (ms) classified as a severe hitch
HITCH_CLUSTER_MAX_GAP_S = 1.0               # Max seconds between severe frames to group into a single cluster
SUBSYSTEM_CORRELATION_WINDOW_S = 2.0        # Temporal window around frames for matching 1 Hz / 2.5 Hz telemetry
MIN_GAMEPLAY_FRAMES_FOR_INVESTIGATION = 100 # Minimum active gameplay frames required for full statistical verdicts
SIGNAL_DIRECTION_DELTA_PCT = 5.0            # Minimum percentage-point delta to classify subsystem change as POSITIVE/NEGATIVE
SIGNAL_DIRECTION_DELTA_HEAP_MB = 500.0      # Minimum MB delta to classify JVM heap change as POSITIVE/NEGATIVE
RENDER_CPU_MIN_ELEVATION_PTS = 10.0         # Minimum percentage-point surge over normal median to blame Render CPU for hitches



class InvestigationOverallStatus(Enum):
    SMOOTH_PERFORMANCE = "SMOOTH_PERFORMANCE"
    MINOR_ANOMALIES = "MINOR_ANOMALIES"
    DEGRADATION_DETECTED = "DEGRADATION_DETECTED"
    SEVERE_HITCHING = "SEVERE_HITCHING"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"
    NO_FRAME_DATA = "NO_FRAME_DATA"


class InvestigatorHypothesis(Enum):
    CPU_RENDER_PRESSURE = "CPU_RENDER_PRESSURE"
    GPU_RENDER_PRESSURE = "GPU_RENDER_PRESSURE"
    DH_RENDER_PRESSURE = "DH_RENDER_PRESSURE"
    DH_UPDATE_PRESSURE = "DH_UPDATE_PRESSURE"
    JVM_MEMORY_PRESSURE = "JVM_MEMORY_PRESSURE"
    MULTI_SUBSYSTEM_PRESSURE = "MULTI_SUBSYSTEM_PRESSURE"
    POSSIBLE_SYNCHRONIZATION_OR_WAIT = "POSSIBLE_SYNCHRONIZATION_OR_WAIT"
    NO_CLEAR_PRIMARY_CONTRIBUTOR = "NO_CLEAR_PRIMARY_CONTRIBUTOR"
    UNKNOWN = "UNKNOWN"


@dataclass
class ContextSegment:
    segment_id: str
    game_state: str        # ACTIVE_GAMEPLAY, UNFOCUSED_IDLE, UNKNOWN
    window_state: str      # FOREGROUND, BACKGROUND, MINIMIZED
    start_timestamp: float
    end_timestamp: float
    duration_s: float
    frame_count: int

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class HitchCluster:
    cluster_id: str
    start_timestamp: float
    end_timestamp: float
    duration_ms: float
    frame_count: int
    max_frame_interval_ms: float
    mean_frame_interval_ms: float
    severity: str          # MODERATE, SEVERE, CRITICAL
    context_state: str     # ACTIVE_GAMEPLAY, UNFOCUSED, UNKNOWN
    frames: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        res = asdict(self)
        res.pop('frames', None)  # Exclude raw frames from high-level summary
        return res


class SignalDirection(Enum):
    POSITIVE = "POSITIVE"  # Subsystem activity is elevated during hitches
    NEGATIVE = "NEGATIVE"  # Subsystem activity is depressed during hitches
    NEUTRAL = "NEUTRAL"    # No meaningful difference


@dataclass
class SubsystemSignalComparison:
    signal_name: str
    subsystem: str
    normal_median: Optional[float]
    bad_median: Optional[float]
    normal_p95: Optional[float]
    bad_p95: Optional[float]
    absolute_change: Optional[float]
    relative_change_pct: Optional[float]
    coverage_pct: float
    temporal_proximity_ms: Optional[float]
    direction: str = SignalDirection.NEUTRAL.value
    temporal_weight: float = 0.0
    evidence_note: str = "Neutral"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class CandidateHypothesis:
    category: str
    confidence: str        # HIGH, MEDIUM, LOW, UNKNOWN
    evidence_tier: int     # 1, 2, 3, 4
    evidence_points: List[str]
    limitations: List[str]
    recommended_confirmation_test: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)



@dataclass
class AutonomousInvestigationReport:
    session_id: str
    timestamp_generated: str
    overall_status: str
    overall_summary: str
    # Context coverage
    context_breakdown_pct: Dict[str, float]
    context_segments: List[ContextSegment]
    # Frame timing
    total_frames_observed: int
    gameplay_frames_analyzed: int
    excluded_unfocused_frames: int
    p50_ms: float
    p95_ms: float
    p99_ms: float
    p99_9_ms: Optional[float]
    p99_99_ms: Optional[float]
    max_hitch_ms: float
    # Hitch events
    severe_hitch_count: int
    hitch_clusters: List[HitchCluster]
    worst_event: Optional[Dict[str, Any]]
    # Comparative analysis
    signal_comparisons: List[SubsystemSignalComparison]
    # Hypotheses
    primary_hypothesis: CandidateHypothesis
    other_candidates: List[CandidateHypothesis]
    # Disclaimers & unmeasured
    what_we_dont_know: List[str]
    remote_multiplayer_limitations: List[str]
    recommended_next_step: Optional[str]
    # Phase 16 Issue Discovery & Suspect Elimination
    discovery: Optional[Dict[str, Any]] = None
    # Enhanced Temporal Correlation & Semantics Engine
    enhanced_analysis: Optional[Dict[str, Any]] = None
    # Scannable summary of Mods / Config / Runtime suspects & fixes
    top_suspects_and_fixes: List[Dict[str, Any]] = field(default_factory=list)
    environment_summary: Optional[Dict[str, Any]] = None
    # Start-of-capture warm-up window (excluded from the verdict, reported separately)
    capture_warmup_s: float = 0.0
    warmup_frames_excluded: int = 0
    warmup_hitch_count: int = 0
    warmup_max_hitch_ms: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        res = asdict(self)
        res['context_segments'] = [s.to_dict() for s in self.context_segments]
        res['hitch_clusters'] = [c.to_dict() for c in self.hitch_clusters]
        res['signal_comparisons'] = [sc.to_dict() for sc in self.signal_comparisons]
        res['primary_hypothesis'] = self.primary_hypothesis.to_dict()
        res['other_candidates'] = [h.to_dict() for h in self.other_candidates]
        if self.discovery:
            res['discovery'] = self.discovery
        if self.enhanced_analysis:
            res['enhanced_analysis'] = self.enhanced_analysis
        return res

    def format_human_report(self) -> str:
        """Concise decision-oriented summary first, then the full evidence for reference."""
        try:
            try:
                from scripts.report_summary import build_summary_lines
            except ImportError:
                from report_summary import build_summary_lines
            head = "\n".join(build_summary_lines(self))
        except Exception as exc:  # the summary must never be able to break the full report
            head = (
                f"# RedstoneTrace Performance Report - {self.session_id}\n"
                f"## Overall Result\n> **{self.overall_status}**\n{self.overall_summary}\n"
                f"(summary renderer error: {exc})"
            )
        return head + "\n\n" + self.format_full_evidence()

    def format_full_evidence(self) -> str:
        lines = [
            "##################################################",
            "# FULL EVIDENCE (reference)",
            "# Raw tables, findings and stacks behind the summary above.",
            "##################################################",
            "",
        ]

        if self.environment_summary:
            env = self.environment_summary
            env_parts = []
            if env.get('instance_name'):
                env_parts.append(f"Instance: {env['instance_name']}")
            if env.get('minecraft_version') or env.get('loader'):
                env_parts.append(f"MC/Loader: {env.get('minecraft_version') or '?'} ({env.get('loader') or '?'})")
            if env.get('resolution'):
                env_parts.append(f"Resolution: {env['resolution']}")
            if env.get('shaders'):
                env_parts.append(f"Shader: {env['shaders']}")
            if env.get('installed_mods_count') is not None:
                env_parts.append(f"Mods: {env['installed_mods_count']}")
            if env.get('jvm_xmx_mb') or env.get('gc_type'):
                env_parts.append(f"JVM: -Xmx{env.get('jvm_xmx_mb') or '?'}M ({env.get('gc_type') or 'GC unknown'})")
            if env.get('cpu_logical_cores'):
                env_parts.append(f"CPU Threads: {env['cpu_logical_cores']}")
            if env_parts:
                lines.append("## Session Environment")
                lines.append("- " + " | ".join(env_parts))
                lines.append("")

        lines.extend([
            "## Capture Overview",
            f"- Valid Presentation Events: {self.total_frames_observed}",
            f"- Analyzed Gameplay Frames:  {self.gameplay_frames_analyzed}",
            f"- Excluded Unfocused Frames: {self.excluded_unfocused_frames}",
            *([
                f"- Capture Warm-up (first {self.capture_warmup_s:.0f}s, excluded from verdict): "
                f"{self.warmup_frames_excluded} frames, {self.warmup_hitch_count} hitch(es) >100ms"
                + (f" (max {self.warmup_max_hitch_ms:.1f} ms)" if self.warmup_max_hitch_ms is not None else "")
            ] if self.capture_warmup_s > 0 else []),
            f"- Severe Hitch Count (>100ms): {self.severe_hitch_count}",
            f"- Hitch Clusters (>100ms):     {len(self.hitch_clusters)}",
            "",
            "## Frame Timing Distribution (Active Gameplay Only)",
            f"- p50:   {self.p50_ms:.2f} ms",
            f"- p95:   {self.p95_ms:.2f} ms",
            f"- p99:   {self.p99_ms:.2f} ms",
            f"- p99.9: {self.p99_9_ms:.2f} ms" if self.p99_9_ms is not None else "- p99.9: N/A (Insufficient samples <1000)",
            f"- p99.99:{self.p99_99_ms:.2f} ms" if self.p99_99_ms is not None else "- p99.99: N/A (Insufficient samples <10000)",
            f"- Max:   {self.max_hitch_ms:.2f} ms",
            "",
            "## Context Breakdown",
        ])
        for ctx_name, pct in self.context_breakdown_pct.items():
            lines.append(f"- {ctx_name:25}: {pct:.1f}%")

        if self.worst_event:
            lines.extend([
                "",
                "## Worst Presentation Event",
                f"> **{self.worst_event['max_interval_ms']:.1f} ms** presentation interval",
                f"- Timestamp: {self.worst_event['timestamp']:.2f}s",
                f"- Context:   {self.worst_event.get('context_state', 'UNKNOWN')}",
                f"- Duration:  {self.worst_event.get('duration_ms', 0.0):.1f} ms ({self.worst_event.get('frame_count', 1)} frames)"
            ])

        lines.extend([
            "",
            "## Most Likely Contributor",
            f"> **{self.primary_hypothesis.category} - {self.primary_hypothesis.confidence} confidence (Evidence Tier {self.primary_hypothesis.evidence_tier})**",
            "",
            "Evidence Points:"
        ])
        for ep in self.primary_hypothesis.evidence_points:
            lines.append(f"- {ep}")

        lines.append("")
        lines.append("Limitations:")
        for lim in self.primary_hypothesis.limitations:
            lines.append(f"- {lim}")

        if self.other_candidates:
            lines.extend([
                "",
                "## Other Candidate Contributors"
            ])
            for cand in self.other_candidates:
                lines.append(f"### {cand.category} ({cand.confidence} confidence, Tier {cand.evidence_tier})")
                for ep in cand.evidence_points:
                    lines.append(f"- {ep}")
                for lim in cand.limitations:
                    lines.append(f"- Limitation: {lim}")
                lines.append("")

        if self.signal_comparisons:
            lines.extend([
                "## Good vs Bad Population Subsystem Discrimination",
                "| Signal Name | Normal Median | Bad Median | Absolute Delta | Rel Change | Direction | Proximity | Temp Wt |",
                "|---|---|---|---|---|---|---|---|"
            ])
            for sc in self.signal_comparisons:
                b_med = f"{sc.bad_median:.1f}" if sc.bad_median is not None else "N/A"
                n_med = f"{sc.normal_median:.1f}" if sc.normal_median is not None else "N/A"
                diff = f"{sc.absolute_change:+.1f}" if sc.absolute_change is not None else "N/A"
                rel = f"{sc.relative_change_pct:+.1f}%" if sc.relative_change_pct is not None else "N/A"
                prox = f"{sc.temporal_proximity_ms:.0f}ms" if sc.temporal_proximity_ms is not None else "N/A"
                direc = sc.direction
                t_wt = f"{sc.temporal_weight:.2f}"
                lines.append(f"| {sc.signal_name:24} | {n_med:13} | {b_med:10} | {diff:14} | {rel:10} | {direc:9} | {prox:9} | {t_wt:7} |")

        if self.enhanced_analysis and isinstance(self.enhanced_analysis, dict) and self.enhanced_analysis.get('status') != 'ERROR':
            ea = self.enhanced_analysis
            lines.extend([
                "",
                "## Enhanced Temporal Correlation & PresentMon/JFR Findings",
            ])
            jfr_st = ea.get('jfr_instrumentation') or {}
            lines.append(f"- JFR Status: {jfr_st.get('state', 'UNKNOWN')} ({jfr_st.get('detail') or jfr_st.get('source', '')})")
            jfr_hl = ea.get('jfr_highlights')
            if jfr_hl:
                lines.append(
                    f"- JFR Recording Totals: {jfr_hl.get('total_execution_samples', 0)} stack samples "
                    f"(Render thread: {jfr_hl.get('render_execution_samples', 0)}, native: {jfr_hl.get('render_native_samples', 0)}), "
                    f"{jfr_hl.get('total_safepoints', 0)} safepoints (max {jfr_hl.get('max_safepoint_ms', 0)} ms), "
                    f"{jfr_hl.get('total_gc_pauses', 0)} GC pauses (max {jfr_hl.get('max_gc_pause_ms', 0)} ms), "
                    f"{jfr_hl.get('monitor_wait_count', 0)} monitor waits (max {jfr_hl.get('max_monitor_wait_ms', 0)} ms), "
                    f"{jfr_hl.get('render_park_count', 0)} Render parks (max {jfr_hl.get('render_park_max_ms', 0)} ms)"
                )
                top_rf = jfr_hl.get('top_render_frames') or []
                if top_rf:
                    lines.append("- Top Render-Thread Samples (recording-wide): " + ", ".join(f"{m} ({c})" for m, c in top_rf[:5]))
            for fnd in ea.get('diagnostic_findings') or []:
                lines.append(f"- [{fnd.get('finding_id')}] ({fnd.get('confidence')}) {fnd.get('title')}: {fnd.get('statement')}")
            top_hitches = ea.get('top_hitches') or []
            if top_hitches:
                lines.append(f"- Worst Recorded Hitches (top {min(5, len(top_hitches))} of {ea.get('severe_hitch_count', len(top_hitches))} >= 100 ms):")
                for th in top_hitches[:5]:
                    probe_bits = []
                    if th.get('probe_dominant_cpu_phase'):
                        probe_bits.append(f"ProbeCPU={th['probe_dominant_cpu_phase']}")
                    if th.get('probe_dominant_gpu_pass'):
                        probe_bits.append(f"ProbeGPU={th['probe_dominant_gpu_pass']}")
                    elif th.get('probe_gl_gpu_ms') is not None:
                        probe_bits.append(f"ProbeGPU={th['probe_gl_gpu_ms']}ms")
                    if th.get('etw_off_cpu_wait_ms') is not None:
                        probe_bits.append(f"ETWWait={th['etw_off_cpu_wait_ms']}ms")
                    p_str = (" | " + ", ".join(probe_bits)) if probe_bits else ""
                    lines.append(
                        f"    Seq {th.get('sequence_id')}: {th.get('frame_interval_ms')} ms | "
                        f"GPUBusy={th.get('ms_gpu_busy')} ms, GPUWait={th.get('ms_gpu_wait')} ms ({th.get('gpu_pattern')}) | "
                        f"RenderWinAvg={th.get('render_thread_cpu_pct')}% | "
                        f"JFR={(th.get('jfr_observation_state') or 'N/A')}{p_str}"
                    )

            probe_sum = ea.get('probe_summary')
            if isinstance(probe_sum, dict) and probe_sum.get('probe_status') == 'RECORDED':
                lines.extend([
                    "",
                    "## In-Game Frame Phase Breakdown & Spark-Style Profiler",
                ])
                r_st = probe_sum.get('render_ms') or {}
                g_st = probe_sum.get('gl_gpu_ms') or {}
                h_st = probe_sum.get('heap_used_mb') or {}
                hdr_bits = [
                    f"Frames: {probe_sum.get('analyzed_frame_count', probe_sum.get('frame_count', 0))}",
                    f"Render p50={r_st.get('p50', 0):.2f} ms (p95={r_st.get('p95', 0):.2f} ms, p99={r_st.get('p99', 0):.2f} ms)",
                    f"GL GPU p50={g_st.get('p50', 0):.2f} ms (p95={g_st.get('p95', 0):.2f} ms)",
                ]
                if h_st and float(h_st.get('p50') or 0.0) > 0:
                    hdr_bits.append(f"In-JVM Heap p50={h_st.get('p50', 0):.0f} MB (max={h_st.get('max', 0):.0f} MB)")
                lines.append("- " + " | ".join(hdr_bits))

                phase_bd = probe_sum.get('phase_breakdown') or {}
                if phase_bd:
                    lines.extend([
                        "| Render / Frame Phase | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) | Share of p50 |",
                        "|---|---|---|---|---|---|",
                    ])
                    ordered_phases = sorted(
                        phase_bd.items(),
                        key=lambda kv: -float((kv[1] or {}).get('p95') or 0.0)
                    )
                    for _pk, pinfo in ordered_phases:
                        if not isinstance(pinfo, dict):
                            continue
                        lbl = str(pinfo.get('label') or _pk)
                        lines.append(
                            f"| {lbl:23} | {float(pinfo.get('p50') or 0.0):8.2f} | "
                            f"{float(pinfo.get('p95') or 0.0):8.2f} | {float(pinfo.get('p99') or 0.0):8.2f} | "
                            f"{float(pinfo.get('max') or 0.0):8.2f} | {float(pinfo.get('pct_of_frame_p50') or 0.0):10.1f}% |"
                        )

                hud_bd = probe_sum.get('hud_breakdown') or {}
                hud_layers = hud_bd.get('layers') or []
                spark_hud = hud_bd.get('spark_hud_hotspots') or {}
                if hud_layers or (isinstance(spark_hud, dict) and int(spark_hud.get('total_samples') or 0) > 0):
                    lines.append("- **In-Game HUD Breakdown:**")
                    if hud_layers:
                        lines.extend([
                            "  | HUD Layer | Mod | Mean (ms) | Max (ms) | Spikes >=3ms | Share of HUD |",
                            "  |---|---|---|---|---|---|",
                        ])
                        for hl in hud_layers[:10]:
                            lines.append(
                                f"  | {str(hl.get('name', '?'))[:28]:28} | {str(hl.get('mod', '?'))[:20]:20} | "
                                f"{float(hl.get('mean_ms') or 0.0):9.3f} | {float(hl.get('max_ms') or 0.0):8.2f} | "
                                f"{int(hl.get('spikes_3ms') or 0):12d} | {float(hl.get('pct_of_hud') or 0.0):11.1f}% |"
                            )
                    if isinstance(spark_hud, dict) and int(spark_hud.get('total_samples') or 0) > 0:
                        h_mods = ", ".join(
                            f"{hm.get('mod')} ({hm.get('pct', 0):.1f}%)"
                            for hm in (spark_hud.get('mods') or [])[:5]
                        )
                        h_meths = ", ".join(
                            f"`{hm.get('method')}` [{hm.get('mod')}] ({hm.get('pct', 0):.1f}%)"
                            for hm in (spark_hud.get('methods') or [])[:4]
                        )
                        lines.append(
                            f"  - HUD Spark Attribution ({int(spark_hud.get('total_samples') or 0)} HUD samples): "
                            f"Mods: {h_mods or 'n/a'}"
                        )
                        if h_meths:
                            lines.append(f"  - Top HUD Methods: {h_meths}")

                gpu_bd = probe_sum.get('gpu_phase_breakdown') or {}
                if gpu_bd:
                    lines.extend([
                        "| GPU Pass (GL_TIMESTAMP) | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) | Share of GPU p50 |",
                        "|---|---|---|---|---|---|",
                    ])
                    for _gk, ginfo in sorted(gpu_bd.items(), key=lambda kv: -float((kv[1] or {}).get('p50') or 0.0)):
                        if not isinstance(ginfo, dict):
                            continue
                        glbl = str(ginfo.get('label') or _gk)
                        lines.append(
                            f"| {glbl:27} | {float(ginfo.get('p50') or 0.0):8.2f} | "
                            f"{float(ginfo.get('p95') or 0.0):8.2f} | {float(ginfo.get('p99') or 0.0):8.2f} | "
                            f"{float(ginfo.get('max') or 0.0):8.2f} | {float(ginfo.get('pct_of_gpu_p50') or 0.0):14.1f}% |"
                        )

                sc = probe_sum.get('scene_summary')
                if isinstance(sc, dict) and sc.get('samples'):
                    biomes_s = ", ".join(b.get('biome', '?') for b in (sc.get('top_biomes') or [])[:3]) or "unknown"
                    ent_s = f"{sc['entities_rendered']['p50']:.0f} (max {sc['entities_rendered']['max']:.0f})" if sc.get('entities_rendered') else "n/a"
                    chk_s = f"{sc['chunks_rendered']['p50']:.0f}" if sc.get('chunks_rendered') else "n/a"
                    part_s = f"{sc['particles_active']['p50']:.0f}" if sc.get('particles_active') else "n/a"
                    lines.append(
                        f"- Scene Context (1 Hz, n={sc['samples']}): Biomes={biomes_s} | Rain={sc.get('rain_pct', 0)}% | "
                        f"Rendered Entities p50={ent_s} | Chunks p50={chk_s} | Particles p50={part_s}"
                    )

                spark = probe_sum.get('spark_profile') or {}
                tot_s = int(spark.get('total_samples') or 0)
                if tot_s > 0:
                    st_bd = spark.get('state_breakdown') or {}
                    cpu_pct = round(100.0 * int(st_bd.get('java_cpu') or 0) / tot_s, 1)
                    gl_pct = round(100.0 * int(st_bd.get('native_gl_wait') or 0) / tot_s, 1)
                    pk_pct = round(100.0 * int(st_bd.get('java_park_wait') or 0) / tot_s, 1)
                    lines.append(
                        f"- Spark Render-Thread Samples: {tot_s} (Baseline: {spark.get('baseline_samples', 0)}, "
                        f"Hitch >= {spark.get('hitch_threshold_ms', 40)} ms: {spark.get('hitch_samples', 0)}) | "
                        f"State: Java CPU {cpu_pct}%, Native GL/GLFW {gl_pct}%, Park/Wait {pk_pct}%"
                    )
                    mod_hs = spark.get('mod_hotspots') or []
                    if mod_hs:
                        lines.extend([
                            "| Mod / Subsystem | Total % | Baseline % | Hitch % | Enrich | Phase | Top Hot Method |",
                            "|---|---|---|---|---|---|---|",
                        ])
                        for mh in mod_hs[:8]:
                            if not isinstance(mh, dict):
                                continue
                            top_m = (mh.get('top_methods') or [{}])[0]
                            tm_str = f"{top_m.get('method', 'N/A')} ({top_m.get('count', 0)})" if top_m else "N/A"
                            lines.append(
                                f"| {str(mh.get('mod', 'unknown')):20} | {float(mh.get('total_pct') or 0.0):6.1f}% | "
                                f"{float(mh.get('baseline_pct') or 0.0):9.1f}% | {float(mh.get('hitch_pct') or 0.0):6.1f}% | "
                                f"{float(mh.get('hitch_enrichment') or 0.0):5.2f}x | {str(mh.get('dominant_phase', 'unknown')):12} | {tm_str} |"
                            )
                    chains = spark.get('caller_chains') or []
                    if chains:
                        lines.append("- Top Render-Thread Caller Chains:")
                        for ch in chains[:6]:
                            if isinstance(ch, dict):
                                lines.append(
                                    f"    {ch.get('total_pct', 0):5.1f}% (hitch={ch.get('hitch', 0)}) [{ch.get('mod', '?')}] {ch.get('chain', '')}"
                                )
                    snaps = spark.get('hitch_snapshots') or []
                    if snaps:
                        lines.append("- Worst In-Game Hitch Stack Snapshots:")
                        for sn in snaps[:5]:
                            if not isinstance(sn, dict):
                                continue
                            chain = " <- ".join((sn.get('frames') or [])[:4])
                            lines.append(
                                f"    [{sn.get('elapsed_ms', 0)} ms | phase={sn.get('phase', 'unknown')} | "
                                f"mod={sn.get('mod', 'unknown')} | {sn.get('state', 'unknown')}] {chain}"
                            )

        if self.discovery and isinstance(self.discovery, dict):
            lines.extend([
                "",
                "## Issue Discovery & Suspect Elimination",
            ])
            pi = self.discovery.get('primary_issue')
            if pi:
                lines.extend([
                    f"- Primary Issue [{pi.get('issue_id')}]: {pi.get('title')} "
                    f"({pi.get('severity')} | Confidence: {pi.get('confidence')} | {pi.get('evidence_level')})",
                    f"  Observed: {pi.get('observed_anomaly')}",
                    f"  Mechanism: {pi.get('suspected_mechanism')}",
                    f"  Recommended Fix: {pi.get('recommended_fix')}",
                ])
            for sa in self.discovery.get('suspect_assessments') or []:
                lines.append(f"- Suspect [{sa.get('verdict')}] {sa.get('subsystem')}: {sa.get('rationale')}")
            recs = self.discovery.get('actionable_recommendations') or []
            if recs:
                lines.append("- Actionable Next Steps:")
                for idx, rec in enumerate(recs[:5], 1):
                    lines.append(f"    {idx}. {rec}")

            ruled_out = self.discovery.get('ruled_out_issues') or []
            if ruled_out:
                lines.extend([
                    "",
                    "## Permanently Ruled-Out Hypotheses (User-Dismissed)",
                ])
                for ro in ruled_out:
                    ro_title = ro.get('title') or ro.get('issue_id') or 'Hypothesis'
                    ro_id = ro.get('issue_id') or 'UNKNOWN'
                    ro_note = ro.get('user_note') or "Tested & ruled out by user"
                    det_tag = " (also present in this session's config)" if ro.get('detected_in_session') else ""
                    lines.append(f"- ~~**{ro_title}**~~ (`{ro_id}`) — {ro_note}{det_tag}")

        lines.extend([
            "",
            "## What We Cannot Determine (External Profiler Boundaries)",
        ])
        for unk in self.what_we_dont_know:
            lines.append(f"- {unk}")

        lines.extend([
            "",
            "## Remote Multiplayer Scope",
        ])
        for r_lim in self.remote_multiplayer_limitations:
            lines.append(f"- {r_lim}")

        lines.append("==================================================")
        return "\n".join(lines)


class AutonomousPerformanceInvestigator:
    """
    Autonomous investigation engine. Orchestrates:
    Segmentation -> Bad Frame Isolation -> Hitch Clustering ->
    Good vs Bad Signal Discrimination -> Deterministic Hypothesis Formulation.
    """

    @classmethod
    def synthesize_frames_from_probe(
            cls,
            session_dir: str,
            raw_telemetry: List[Dict[str, Any]],
            metadata: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        """Synthesizes PresentMon-compatible frame dicts from in-game valinor_probe.jsonl
        when Windows DWM compositing causes PresentMon to emit 0 OpenGL flip events."""
        probe_path = os.path.join(session_dir, "valinor_probe.jsonl")
        if not os.path.isfile(probe_path):
            return []

        probe_frames: List[Dict[str, Any]] = []
        try:
            with open(probe_path, 'r', encoding='utf-8', errors='replace') as pf:
                for line in pf:
                    ln = line.strip()
                    if not ln:
                        continue
                    try:
                        rec = json.loads(ln)
                    except Exception:
                        continue
                    if rec.get("type") not in ("meta", "scene") and rec.get("ts_mono_s") is not None and rec.get("render_ms") is not None:
                        probe_frames.append(rec)
        except Exception:
            return []

        if len(probe_frames) < 2:
            return []
        probe_frames.sort(key=lambda r: float(r["ts_mono_s"]))

        default_ctx: Dict[str, Any] = {
            "window_state": "FOREGROUND",
            "game_state": "ACTIVE_GAMEPLAY",
            "minecraft_focused": True,
            "source": "valinor_probe_fallback",
        }
        telem_samples: List[Tuple[float, Dict[str, Any]]] = []
        for row in (raw_telemetry or []):
            t_mono = row.get("t_mono")
            if t_mono is None:
                continue
            row_ctx = row.get("context")
            if isinstance(row_ctx, dict):
                ctx = row_ctx
            else:
                ctx = default_ctx
            telem_samples.append((float(t_mono), ctx))
        telem_samples.sort(key=lambda pair: pair[0])
        telem_ts = [pair[0] for pair in telem_samples]

        target_pid = (metadata or {}).get("target_pid") or (metadata or {}).get("pid") or 0
        synthesized: List[Dict[str, Any]] = []
        seq_id = 1
        for i in range(1, len(probe_frames)):
            prev = probe_frames[i - 1]
            curr = probe_frames[i]
            ts_s = float(curr["ts_mono_s"])
            prev_ts_s = float(prev["ts_mono_s"])
            dt_ms = (ts_s - prev_ts_s) * 1000.0
            if dt_ms <= 0.0:
                continue

            render_ms = float(curr.get("render_ms", dt_ms))
            gl_gpu_raw = curr.get("gl_gpu_ms")
            has_gpu = gl_gpu_raw is not None and float(gl_gpu_raw) >= 0.0
            gl_gpu_val = float(gl_gpu_raw) if has_gpu else 0.0
            gpu_busy_str = f"{gl_gpu_val:.4f}" if has_gpu else "NA"

            matched_context = default_ctx
            if telem_ts:
                idx = bisect.bisect_left(telem_ts, ts_s)
                best_idx = 0
                if idx == 0:
                    best_idx = 0
                elif idx >= len(telem_ts):
                    best_idx = len(telem_ts) - 1
                else:
                    best_idx = idx if abs(telem_ts[idx] - ts_s) < abs(telem_ts[idx - 1] - ts_s) else (idx - 1)
                matched_context = telem_samples[best_idx][1]

            synthesized.append({
                "timestamp": ts_s,
                "frame_time_ms": round(dt_ms, 4),
                "source": "VALINOR_PROBE_FALLBACK",
                "quality": "VALID",
                "sequence_id": seq_id,
                "target_process_pid": target_pid,
                "present_mode": "In-Game Probe (SwapBuffers)",
                "cpu_start_time_ms": (ts_s - max(0.0, render_ms) / 1000.0) * 1000.0,
                "ms_in_present_api": float(curr.get("swap_ms") or 0.0),
                "raw": {
                    "PresentMode": "In-Game Probe (SwapBuffers)",
                    "MsBetweenPresents": f"{dt_ms:.4f}",
                    "MsCPUBusy": f"{max(0.0, render_ms):.4f}",
                    "MsGPUBusy": gpu_busy_str,
                    "MsGPUWait": f"{max(0.0, dt_ms - gl_gpu_val):.4f}" if has_gpu else "NA",
                    "MsGPUTime": f"{dt_ms:.4f}" if has_gpu else "NA",
                },
                "context": matched_context,
            })
            seq_id += 1
        return synthesized

    @classmethod
    def investigate_session(cls,
                            session_dir: str,
                            ruled_out_map: Optional[Dict[str, Dict[str, Any]]] = None) -> AutonomousInvestigationReport:
        meta_path = os.path.join(session_dir, "metadata.json")
        frames_path = os.path.join(session_dir, "frame_events.jsonl")
        telemetry_path = os.path.join(session_dir, "telemetry_stream.jsonl")

        meta = {}
        if os.path.isfile(meta_path):
            with open(meta_path, 'r', encoding='utf-8') as f:
                meta = json.load(f)

        raw_frames = []
        if os.path.isfile(frames_path):
            with open(frames_path, 'r', encoding='utf-8') as f:
                for line in f:
                    if line.strip():
                        raw_frames.append(json.loads(line))

        raw_telemetry = []
        if os.path.isfile(telemetry_path):
            with open(telemetry_path, 'r', encoding='utf-8') as f:
                for line in f:
                    if line.strip():
                        raw_telemetry.append(json.loads(line))

        if not any(f.get("quality") == "VALID" for f in raw_frames):
            synthesized = cls.synthesize_frames_from_probe(session_dir, raw_telemetry, meta)
            if synthesized:
                raw_frames = synthesized
                meta = dict(meta)
                meta["frame_source_fallback"] = "VALINOR_PROBE_FALLBACK"
                if meta.get("capture_integrity") == "NO_FRAMES":
                    meta["capture_integrity"] = "PROBE_FALLBACK"

        # Phase 16 & 17: Check for thread snapshots, budget summary, and JFR summary
        budget_path = os.path.join(session_dir, "diagnostic_budget_summary.json")
        snaps_path = os.path.join(session_dir, "diagnostic_thread_snapshots.json")
        jfr_path = os.path.join(session_dir, "jfr_analysis_summary.json")
        budget_data = None
        if os.path.isfile(budget_path):
            with open(budget_path, 'r', encoding='utf-8') as f:
                budget_data = json.load(f)
        snaps_data = None
        if os.path.isfile(snaps_path):
            with open(snaps_path, 'r', encoding='utf-8') as f:
                snaps_data = json.load(f)
        jfr_data = None
        if os.path.isfile(jfr_path):
            with open(jfr_path, 'r', encoding='utf-8') as f:
                jfr_data = json.load(f)

        base_report = cls.analyze_data(
            session_id=meta.get('session_id', os.path.basename(session_dir)),
            raw_frames=raw_frames,
            raw_telemetry=raw_telemetry,
            metadata=meta,
            jfr_summary=jfr_data,
        )

        # Enhanced Temporal Correlation & Semantics Engine
        parsed_jfr_fallback = None
        try:
            try:
                from scripts.temporal_correlation_engine import TemporalCorrelationEngine
            except ImportError:
                from temporal_correlation_engine import TemporalCorrelationEngine
            corr_engine = TemporalCorrelationEngine(
                session_dir=session_dir,
                metadata=meta,
                frames=raw_frames,
                telemetry=raw_telemetry,
                jfr_summary=jfr_data,
            )
            in_temp = os.path.abspath(session_dir).lower().startswith(os.path.abspath(tempfile.gettempdir()).lower())
            if not in_temp:
                corr_engine.run_and_save()  # writes to analysis_output/<session>, never into the capture directory
            base_report.enhanced_analysis = corr_engine.export_data_dict()
            if getattr(corr_engine.correlator, 'present', False) and isinstance(corr_engine.correlator.d, dict):
                parsed_jfr_fallback = corr_engine.correlator.d
        except Exception as e:
            # Do not fail the capture, but do not hide the failure either.
            base_report.enhanced_analysis = {'status': 'ERROR', 'error': f"{type(e).__name__}: {e}"}

        # Attach Lightweight ETW & In-Game Probe summaries if captured in session_dir
        if isinstance(base_report.enhanced_analysis, dict):
            etw_path = os.path.join(session_dir, "etw_analysis_summary.json")
            if os.path.isfile(etw_path):
                try:
                    with open(etw_path, 'r', encoding='utf-8') as f:
                        base_report.enhanced_analysis['etw_summary'] = json.load(f)
                except Exception:
                    pass
            probe_path = os.path.join(session_dir, "valinor_probe_summary.json")
            if os.path.isfile(probe_path):
                try:
                    with open(probe_path, 'r', encoding='utf-8') as f:
                        probe_loaded = json.load(f)
                        base_report.enhanced_analysis['probe_summary'] = probe_loaded
                        # Update blind-spot disclaimers when in-game phase timers / Spark sampler ran
                        if isinstance(probe_loaded, dict) and probe_loaded.get('probe_status') == 'RECORDED':
                            has_phases = bool(probe_loaded.get('phase_breakdown'))
                            has_gpu_passes = bool(probe_loaded.get('gpu_phase_breakdown')) or float((probe_loaded.get('gl_gpu_ms') or {}).get('p50') or 0.0) > 0.0
                            has_spark = int((probe_loaded.get('spark_profile') or {}).get('total_samples') or 0) > 0
                            if has_phases or has_gpu_passes or has_spark:
                                base_report.what_we_dont_know = [
                                    u for u in base_report.what_we_dont_know
                                    if not (
                                        (has_phases and ("internal minecraft" in u.lower() or "render-stage" in u.lower() or "shader pass" in u.lower()))
                                        or (has_gpu_passes and ("opengl render pass dispatch timing" in u.lower() or "gl_time_elapsed" in u.lower()))
                                        or (has_spark and ("method-level" in u.lower() or "mod-specific" in u.lower() or "call stack" in u.lower()))
                                    )
                                ]
                except Exception:
                    pass

        # Update JVM boundaries honestly when JFR actually instrumented this session
        effective_jfr = jfr_data or parsed_jfr_fallback
        if effective_jfr is not None or (
            isinstance(base_report.enhanced_analysis, dict)
            and (base_report.enhanced_analysis.get('jfr_instrumentation') or {}).get('state') == 'PRESENT'
        ):
            base_report.what_we_dont_know = [
                u for u in base_report.what_we_dont_know
                if "JVM garbage collection stop-the-world pauses" not in u
            ]
            base_report.what_we_dont_know.append(
                "OS kernel scheduler preemption (off-CPU context switches) and internal native GPU driver queues (not visible to JFR alone)."
            )

        try:
            try:
                from scripts.issue_candidate_engine import IssueCandidateEngine, RuledOutHypothesesStore
            except ImportError:
                from issue_candidate_engine import IssueCandidateEngine, RuledOutHypothesesStore
            effective_ruled_out = ruled_out_map
            if effective_ruled_out is None:
                in_temp = os.path.abspath(session_dir).lower().startswith(os.path.abspath(tempfile.gettempdir()).lower())
                if not in_temp or os.environ.get("VALINOR_RULED_OUT_PATH"):
                    effective_ruled_out = RuledOutHypothesesStore.load()
            disc_report = IssueCandidateEngine.evaluate_investigation(
                investigation_report=base_report.to_dict(),
                metadata=meta,
                thread_snapshots=snaps_data,
                budget_summary=budget_data,
                jfr_summary=effective_jfr,
                enhanced_analysis=base_report.enhanced_analysis,
                ruled_out_map=effective_ruled_out,
            )
            base_report.discovery = disc_report.to_dict()
            base_report.top_suspects_and_fixes = cls._build_top_suspects_and_fixes(
                base_report.discovery, base_report.primary_hypothesis, base_report.other_candidates
            )
            pi = base_report.discovery.get('primary_issue') if isinstance(base_report.discovery, dict) else None
            if pi and pi.get('recommended_fix'):
                base_report.recommended_next_step = pi.get('recommended_fix')
            elif isinstance(base_report.discovery, dict) and base_report.discovery.get('ruled_out_issues'):
                base_report.recommended_next_step = (
                    "All detected config/mod hypotheses in this session have been ruled out by the user. "
                    "Run a Deep Capture if new hitches appear."
                )

            # Replace vague external-only fallback summary whenever in-game Probe / JFR / Discovery
            # directly isolated concrete GPU pass, swap backpressure, or mod hotspots.
            if (
                base_report.primary_hypothesis
                and base_report.primary_hypothesis.category == InvestigatorHypothesis.POSSIBLE_SYNCHRONIZATION_OR_WAIT.value
                and isinstance(base_report.enhanced_analysis, dict)
            ):
                ps_rec = base_report.enhanced_analysis.get('probe_summary')
                if isinstance(ps_rec, dict) and ps_rec.get('probe_status') == 'RECORDED':
                    gl_st = ps_rec.get('gl_gpu_ms') or {}
                    sw_st = ps_rec.get('swap_ms') or {}
                    gpu_bd = ps_rec.get('gpu_phase_breakdown') or {}
                    spark_rec = ps_rec.get('spark_profile') or {}
                    concrete_pts: List[str] = []
                    gpu_p50 = float(gl_st.get('p50') or 0.0)
                    gpu_p95 = float(gl_st.get('p95') or 0.0)
                    sw_p99 = float(sw_st.get('p99') or 0.0)
                    sw_max = float(sw_st.get('max') or 0.0)
                    if gpu_bd:
                        top_gpu = sorted(
                            ((v.get('label') or k, float(v.get('p50') or 0.0), float(v.get('pct_of_gpu_p50') or 0.0))
                             for k, v in gpu_bd.items() if isinstance(v, dict) and float(v.get('p50') or 0.0) >= 0.5),
                            key=lambda x: x[1], reverse=True
                        )[:3]
                        if top_gpu:
                            gpu_str = ", ".join(f"{lbl} {ms:.1f} ms ({pct:.0f}%)" for lbl, ms, pct in top_gpu)
                            concrete_pts.append(f"GL_TIMESTAMP GPU p50={gpu_p50:.1f} ms / p95={gpu_p95:.1f} ms; heaviest passes: {gpu_str}.")
                    if sw_p99 >= 20.0 or sw_max >= 80.0:
                        concrete_pts.append(f"In-game RenderSystem.flipFrame swap backpressure reached p99={sw_p99:.1f} ms (max={sw_max:.1f} ms).")
                    mh_list = [
                        m for m in (spark_rec.get('mod_hotspots') or [])
                        if isinstance(m, dict) and float(m.get('total_pct') or 0.0) >= 3.0
                        and str(m.get('mod') or '').lower() not in ('minecraft_vanilla', 'opengl_lwjgl', 'jdk_runtime', 'fabric_api', 'paramax')
                    ][:3]
                    if mh_list:
                        mod_str = ", ".join(f"{m['mod']} {float(m['total_pct']):.1f}%" for m in mh_list)
                        concrete_pts.append(f"Spark Render-thread top mod buckets: {mod_str}.")

                    if concrete_pts:
                        lead_title = (pi.get('title') if isinstance(pi, dict) and pi.get('title') else None) or concrete_pts[0]
                        base_report.primary_hypothesis.category = "INGAME_GPU_SWAP_OR_MOD_BOTTLENECK"
                        base_report.primary_hypothesis.confidence = "HIGH"
                        base_report.primary_hypothesis.evidence_tier = 1
                        base_report.primary_hypothesis.evidence_points = concrete_pts
                        base_report.primary_hypothesis.limitations = [
                            "1.0 Hz OS host counters dipped during wait states, but in-game GL_TIMESTAMP, phase timers, and Spark stacks directly identified the frame-time drivers above."
                        ]
                        base_report.overall_summary = (
                            f"{len(base_report.hitch_clusters)} severe presentation hitch cluster(s) occurred (worst: {base_report.max_hitch_ms:.1f} ms). "
                            f"Primary finding: {lead_title}. " + " ".join(concrete_pts[:2])
                        )
        except Exception as e:
            base_report.what_we_dont_know.append(f"Issue candidate discovery failed: {e}")

        return base_report

    @staticmethod
    def _build_environment_summary(meta: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(meta, dict) or not meta:
            return None
        inner = meta.get('metadata') if isinstance(meta.get('metadata'), dict) else {}
        def pick(k: str) -> Any:
            v = inner.get(k)
            return v if v is not None else meta.get(k)

        mods = pick('installed_mods')
        mods_count = len(mods) if isinstance(mods, list) else None
        cpu_topo = meta.get('cpu_topology') or inner.get('cpu_topology') or {}
        jvm_args = pick('jvm_args')
        xmx_mb = pick('xmx_mb')
        gc_type = pick('gc_type')
        try:
            from scripts.issue_candidate_engine import IssueCandidateEngine
            if xmx_mb is None:
                xmx_mb = IssueCandidateEngine._parse_jvm_xmx_mb(jvm_args)
            gc_type = IssueCandidateEngine._detect_gc_type(jvm_args, gc_type)
        except Exception:
            pass

        env = {
            'instance_name': pick('instance_name'),
            'minecraft_version': pick('minecraft_version'),
            'loader': pick('loader'),
            'resolution': pick('resolution'),
            'shaders': pick('shaders'),
            'installed_mods_count': mods_count,
            'jvm_xmx_mb': xmx_mb,
            'gc_type': gc_type,
            'cpu_logical_cores': cpu_topo.get('total_logical_processors') if isinstance(cpu_topo, dict) else None,
        }
        if not any(v is not None for v in env.values()):
            return None
        return env

    @staticmethod
    def _classify_issue_group(issue: Dict[str, Any]) -> str:
        cat = str(issue.get('category') or '').upper()
        iid = str(issue.get('issue_id') or '').upper()
        if cat in ('MOD_CPU_HOTSPOT', 'MOD_CONFLICT', 'CLIENT_THREAD_MOD', 'BACKGROUND_WORLD_LOD') or 'MOD_' in iid or iid == 'ISSUE_DH_WORKER_PRESSURE':
            return 'Mod'
        if cat.startswith('CONFIG_') or cat in ('JVM_CONFIG', 'STORAGE_IO', 'GRAPHICS_PIPELINE') and 'CONFIG_' in iid:
            return 'Config'
        if cat == 'CAPTURE_INTEGRITY':
            return 'Capture'
        return 'Runtime'

    @classmethod
    def _build_top_suspects_and_fixes(cls,
                                      discovery: Optional[Dict[str, Any]],
                                      primary_hyp: CandidateHypothesis,
                                      other_hyps: List[CandidateHypothesis]) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        if isinstance(discovery, dict):
            if discovery.get('all_issues'):
                for iss in discovery['all_issues']:
                    items.append({
                        'group': cls._classify_issue_group(iss),
                        'issue_id': iss.get('issue_id'),
                        'suspect': iss.get('title'),
                        'subsystem': iss.get('subsystem'),
                        'severity': iss.get('severity'),
                        'confidence': iss.get('confidence'),
                        'evidence_level': iss.get('evidence_level'),
                        'evidence': iss.get('observed_anomaly'),
                        'actionable_fix': iss.get('recommended_fix'),
                    })
                return items
            if discovery.get('ruled_out_issues'):
                return []

        # Fallback for analyze_data() calls without full disk discovery
        for hyp in [primary_hyp] + list(other_hyps or []):
            if hyp.category in ("NO_SIGNIFICANT_PERFORMANCE_DEGRADATION", "UNKNOWN", "NO_SAVED_PRESENTATION_EVENTS"):
                continue
            items.append({
                'group': 'Runtime',
                'issue_id': hyp.category,
                'suspect': hyp.category.replace('_', ' ').title(),
                'subsystem': hyp.category,
                'severity': 'HIGH' if hyp.confidence == 'HIGH' else 'MODERATE',
                'confidence': hyp.confidence,
                'evidence_level': f"TIER_{hyp.evidence_tier}",
                'evidence': hyp.evidence_points[0] if hyp.evidence_points else '',
                'actionable_fix': hyp.recommended_confirmation_test or 'Run Deep Capture for further isolation.',
            })
        return items

    @classmethod
    def analyze_data(cls,
                     session_id: str,
                     raw_frames: List[Dict[str, Any]],
                     raw_telemetry: List[Dict[str, Any]],
                     metadata: Optional[Dict[str, Any]] = None,
                     jfr_summary: Optional[Dict[str, Any]] = None) -> AutonomousInvestigationReport:
        """
        Pure data analysis pipeline. Callable on disk sessions or in-memory telemetry streams.
        """
        meta = metadata or {}

        # 1. Context Segmentation & Population Split
        # Attach context default if missing
        processed_frames = []
        for f in raw_frames:
            f_copy = dict(f)
            if 'context' not in f_copy:
                # Default assume ACTIVE_GAMEPLAY if not present, but mark provenance
                f_copy['context'] = {
                    'minecraft_focused': True,
                    'window_state': 'FOREGROUND',
                    'game_state': 'ACTIVE_GAMEPLAY',
                    'confidence': 'DEFAULT_ASSUMED',
                    'source': 'telemetry_default'
                }
            processed_frames.append(f_copy)

        segments = cls._build_context_segments(processed_frames)
        ctx_breakdown = cls._calculate_context_breakdown(processed_frames)

        # Filter: Primary gameplay population is ACTIVE_GAMEPLAY + FOCUSED, excluding post-Alt+Tab focus warmup
        try:
            from scripts.context_detector import split_gameplay_and_unfocused_frames, split_capture_warmup
        except ImportError:
            from context_detector import split_gameplay_and_unfocused_frames, split_capture_warmup

        gameplay_frames, unfocused_frames, focus_transition_frames = split_gameplay_and_unfocused_frames(processed_frames)
        excluded_non_gameplay_count = len(unfocused_frames) + len(focus_transition_frames)

        # Separate the start-of-capture warm-up burst from steady state; the verdict uses steady state.
        capture_mode = meta.get('mode') or (meta.get('metadata') or {}).get('mode')
        gameplay_frames, warmup_frames, warmup_applied_s = split_capture_warmup(
            gameplay_frames, processed_frames, capture_mode)
        warmup_hitch_vals = [f['frame_time_ms'] for f in warmup_frames if f['frame_time_ms'] >= HITCH_CLUSTER_THRESHOLD_MS]
        warmup_hitch_count = len(warmup_hitch_vals)
        warmup_max_hitch_ms = round(max(warmup_hitch_vals), 1) if warmup_hitch_vals else None

        # 2. Frame-Time Distribution for Gameplay Population
        valid_intervals = sorted([f['frame_time_ms'] for f in gameplay_frames])
        n = len(valid_intervals)

        def calc_pct(p: float, min_n: int) -> Optional[float]:
            if n < min_n:
                return None
            k = (n - 1) * (p / 100.0)
            f_idx = int(k)
            c_idx = f_idx + 1
            if c_idx < n:
                return valid_intervals[f_idx] + (k - f_idx) * (valid_intervals[c_idx] - valid_intervals[f_idx])
            return valid_intervals[f_idx]

        p50 = round(calc_pct(50.0, 10) or 0.0, 2)
        p95 = round(calc_pct(95.0, 50) or 0.0, 2)
        p99 = round(calc_pct(99.0, 100) or 0.0, 2)
        v99_9 = calc_pct(99.9, 1000)
        v99_99 = calc_pct(99.99, 10000)
        p99_9 = round(v99_9, 2) if v99_9 is not None else None
        p99_99 = round(v99_99, 2) if v99_99 is not None else None
        max_ms = round(max(valid_intervals), 2) if n > 0 else 0.0

        # 3. Bad-Frame Clustering (> HITCH_CLUSTER_THRESHOLD_MS within gameplay)
        clusters = cls._cluster_bad_frames(gameplay_frames, threshold_ms=HITCH_CLUSTER_THRESHOLD_MS)
        severe_count = sum(1 for x in valid_intervals if x >= HITCH_CLUSTER_THRESHOLD_MS)

        # Worst event
        worst_event = None
        if clusters:
            wc = max(clusters, key=lambda c: c.max_frame_interval_ms)
            worst_event = {
                'timestamp': wc.start_timestamp,
                'max_interval_ms': wc.max_frame_interval_ms,
                'duration_ms': wc.duration_ms,
                'frame_count': wc.frame_count,
                'context_state': wc.context_state
            }
        elif n > 0 and max_ms >= 50.0:
            wf = max(gameplay_frames, key=lambda f: f['frame_time_ms'])
            worst_event = {
                'timestamp': wf['timestamp'],
                'max_interval_ms': wf['frame_time_ms'],
                'duration_ms': wf['frame_time_ms'],
                'frame_count': 1,
                'context_state': (wf.get('context') or {}).get('game_state', 'ACTIVE_GAMEPLAY')
            }

        # 4. Good vs Bad Population Discriminative Analysis
        # Good frames: <= p95 (or <= 33.3ms)
        # Bad frames: >= 100.0ms (severe hitches)
        signal_comps = cls._discriminate_subsystem_signals(
            gameplay_frames=gameplay_frames,
            telemetry_stream=raw_telemetry,
            p95_ms=p95
        )

        # 5. Deterministic Hypothesis Formulation & Ranking
        primary_hyp, other_hyps, overall_status, overall_summary, next_step = cls._formulate_hypotheses(
            clusters=clusters,
            signal_comps=signal_comps,
            gameplay_frames=gameplay_frames,
            telemetry_stream=raw_telemetry,
            p99_ms=p99,
            max_ms=max_ms,
            severe_count=severe_count,
            total_observed_frames=len(processed_frames),
            jfr_summary=jfr_summary,
        )

        what_dont_know = [
            "Internal OpenGL render pass dispatch timing (requires in-engine GL_TIME_ELAPSED queries).",
            "Individual shader pass GPU resource consumption (Iris pipeline is black-box externally).",
            "Exact microsecond-scale thread preemption or OS kernel synchronization wait states.",
            "JVM garbage collection stop-the-world pauses (unless GC event logs are explicitly attached)."
        ]

        if warmup_hitch_count > 0:
            overall_summary = (
                f"{overall_summary} (An additional {warmup_hitch_count} hitch(es) >100 ms occurred in the first "
                f"{warmup_applied_s:.0f}s capture warm-up and were excluded from this verdict.)"
            )

        has_local_server = any(
            isinstance((s.get('threads') or {}).get('server_thread_pct'), (int, float))
            for s in raw_telemetry
        )
        if has_local_server:
            remote_limitations = [
                "Local Minecraft Server thread was active in telemetry (singleplayer / synthetic session)."
            ]
        else:
            inst_label = meta.get('instance_name') or (meta.get('metadata') or {}).get('instance_name') or 'Client'
            remote_limitations = [
                f"{inst_label} is a remote multiplayer client: Minecraft Server thread is absent locally by design.",
                "Remote server tick rates and multiplayer world simulation performance cannot be observed locally."
            ]

        ts_gen = meta.get('created_at') or meta.get('end_time') or meta.get('start_time') or "N/A"

        return AutonomousInvestigationReport(
            session_id=session_id,
            timestamp_generated=ts_gen,
            overall_status=overall_status.value,
            overall_summary=overall_summary,
            context_breakdown_pct=ctx_breakdown,
            context_segments=segments,
            total_frames_observed=len(processed_frames),
            gameplay_frames_analyzed=len(gameplay_frames),
            excluded_unfocused_frames=excluded_non_gameplay_count,
            p50_ms=p50,
            p95_ms=p95,
            p99_ms=p99,
            p99_9_ms=p99_9,
            p99_99_ms=p99_99,
            max_hitch_ms=max_ms,
            severe_hitch_count=severe_count,
            hitch_clusters=clusters,
            worst_event=worst_event,
            signal_comparisons=signal_comps,
            primary_hypothesis=primary_hyp,
            other_candidates=other_hyps,
            what_we_dont_know=what_dont_know,
            remote_multiplayer_limitations=remote_limitations,
            recommended_next_step=next_step,
            top_suspects_and_fixes=cls._build_top_suspects_and_fixes(None, primary_hyp, other_hyps),
            environment_summary=cls._build_environment_summary(meta),
            capture_warmup_s=warmup_applied_s,
            warmup_frames_excluded=len(warmup_frames),
            warmup_hitch_count=warmup_hitch_count,
            warmup_max_hitch_ms=warmup_max_hitch_ms,
        )

    @classmethod
    def _build_context_segments(cls, frames: List[Dict[str, Any]]) -> List[ContextSegment]:
        if not frames:
            return []
        segments = []
        curr_state = (frames[0].get('context') or {}).get('game_state', 'UNKNOWN')
        curr_win = (frames[0].get('context') or {}).get('window_state', 'UNKNOWN')
        curr_start = frames[0]['timestamp']
        curr_count = 1
        seg_idx = 1

        for f in frames[1:]:
            ctx = f.get('context') or {}
            g_state = ctx.get('game_state', 'UNKNOWN')
            w_state = ctx.get('window_state', 'UNKNOWN')
            if g_state == curr_state and w_state == curr_win:
                curr_count += 1
            else:
                end_t = f['timestamp']
                segments.append(ContextSegment(
                    segment_id=f"SEG_{seg_idx:03d}",
                    game_state=curr_state,
                    window_state=curr_win,
                    start_timestamp=curr_start,
                    end_timestamp=end_t,
                    duration_s=round(end_t - curr_start, 2),
                    frame_count=curr_count
                ))
                seg_idx += 1
                curr_state = g_state
                curr_win = w_state
                curr_start = f['timestamp']
                curr_count = 1

        end_t = frames[-1]['timestamp']
        segments.append(ContextSegment(
            segment_id=f"SEG_{seg_idx:03d}",
            game_state=curr_state,
            window_state=curr_win,
            start_timestamp=curr_start,
            end_timestamp=end_t,
            duration_s=round(end_t - curr_start, 2),
            frame_count=curr_count
        ))
        return segments

    @classmethod
    def _calculate_context_breakdown(cls, frames: List[Dict[str, Any]]) -> Dict[str, float]:
        if not frames:
            return {}
        counts: Dict[str, int] = {}
        for f in frames:
            ctx = f.get('context') or {}
            g = ctx.get('game_state', 'UNKNOWN')
            w = ctx.get('window_state', 'UNKNOWN')
            lbl = f"{g} ({w})"
            counts[lbl] = counts.get(lbl, 0) + 1

        total = len(frames)
        return {k: round(v / total * 100.0, 1) for k, v in counts.items()}

    @classmethod
    def _cluster_bad_frames(cls,
                            frames: List[Dict[str, Any]],
                            threshold_ms: float = HITCH_CLUSTER_THRESHOLD_MS,
                            max_gap_s: float = HITCH_CLUSTER_MAX_GAP_S) -> List[HitchCluster]:
        bad_frames = [
            f for f in frames
            if f.get('quality') == 'VALID'
            and isinstance(f.get('frame_time_ms'), (int, float))
            and f['frame_time_ms'] >= threshold_ms
        ]
        bad_frames.sort(key=lambda x: x['timestamp'])

        raw_clusters = []
        current = []
        for f in bad_frames:
            if not current:
                current.append(f)
            else:
                gap = f['timestamp'] - current[-1]['timestamp']
                if gap <= max_gap_s:
                    current.append(f)
                else:
                    raw_clusters.append(current)
                    current = [f]
        if current:
            raw_clusters.append(current)

        results = []
        for idx, c in enumerate(raw_clusters, start=1):
            intervals = [f['frame_time_ms'] for f in c]
            t_start = c[0]['timestamp']
            t_end = c[-1]['timestamp']
            dur = (t_end - t_start) * 1000.0 if len(c) > 1 else intervals[0]
            max_i = max(intervals)

            if max_i >= 250.0 or dur >= 3000.0:
                sev = "CRITICAL"
            elif max_i >= 150.0 or dur >= 1000.0:
                sev = "SEVERE"
            else:
                sev = "MODERATE"

            ctx = (c[0].get('context') or {}).get('game_state', 'ACTIVE_GAMEPLAY')

            results.append(HitchCluster(
                cluster_id=f"HC_{idx:03d}",
                start_timestamp=t_start,
                end_timestamp=t_end,
                duration_ms=round(dur, 1),
                frame_count=len(c),
                max_frame_interval_ms=round(max_i, 1),
                mean_frame_interval_ms=round(sum(intervals) / len(intervals), 1),
                severity=sev,
                context_state=ctx,
                frames=c
            ))
        return results

    @classmethod
    def _compute_temporal_weight(cls, proximity_ms: Optional[float]) -> float:
        """
        Calculates monotonic temporal weight based on proximity to hitch event:
        <= 100 ms:  1.0 (Very Strong)
        <= 250 ms:  0.8 (Strong)
        <= 500 ms:  0.5 (Moderate)
        <= 1000 ms: 0.2 (Weak)
        > 1000 ms:  0.0 (No temporal evidence)
        """
        if proximity_ms is None:
            return 0.0
        prox = abs(proximity_ms)
        if prox <= 100.0:
            return 1.0
        elif prox <= 250.0:
            return 0.8
        elif prox <= 500.0:
            return 0.5
        elif prox <= 1000.0:
            return 0.2
        else:
            return 0.0

    @classmethod
    def _discriminate_subsystem_signals(cls,
                                        gameplay_frames: List[Dict[str, Any]],
                                        telemetry_stream: List[Dict[str, Any]],
                                        p95_ms: float) -> List[SubsystemSignalComparison]:
        if not gameplay_frames or not telemetry_stream:
            return []

        # Tag frames: Good (<= max(33.3, p95_ms)), Bad (>= HITCH_CLUSTER_THRESHOLD_MS)
        good_frames = [f for f in gameplay_frames if f['frame_time_ms'] <= max(33.33, p95_ms)]
        bad_frames = [f for f in gameplay_frames if f['frame_time_ms'] >= HITCH_CLUSTER_THRESHOLD_MS]

        if not bad_frames:
            # If no severe hitches, compare normal against worst 5% tail
            bad_frames = [f for f in gameplay_frames if f['frame_time_ms'] > p95_ms]

        # Extract unique telemetry samples associated with frames (deduplicating by telemetry timestamp)
        # For each telemetry sample in the window, associate it with the minimum distance to a matching frame.
        def get_subsystem_samples_for_frames(frame_list: List[Dict[str, Any]], window_s: float = SUBSYSTEM_CORRELATION_WINDOW_S):
            if not frame_list:
                return []
            import bisect
            f_ts = sorted(float(f['timestamp']) for f in frame_list if f.get('timestamp') is not None)
            if not f_ts:
                return []
            n_f = len(f_ts)
            matched_map: Dict[int, Tuple[float, Dict[str, Any]]] = {}
            for s_idx, s in enumerate(telemetry_stream):
                t_s = s.get('t_mono')
                if t_s is None:
                    continue
                pos = bisect.bisect_left(f_ts, t_s)
                min_dt = None
                if pos < n_f:
                    dt = abs(f_ts[pos] - t_s)
                    if dt <= window_s:
                        min_dt = dt
                if pos > 0:
                    dt = abs(t_s - f_ts[pos - 1])
                    if dt <= window_s and (min_dt is None or dt < min_dt):
                        min_dt = dt
                if min_dt is not None:
                    matched_map[s_idx] = (min_dt, s)
            return list(matched_map.values())

        good_matches = get_subsystem_samples_for_frames(good_frames)
        bad_matches = get_subsystem_samples_for_frames(bad_frames)

        def extract_signal(matches, extractor):
            vals = []
            proximities = []
            for dt, s in matches:
                v = extractor(s)
                if v is not None and isinstance(v, (int, float)):
                    vals.append(v)
                    proximities.append(dt * 1000.0)
            return vals, proximities

        def _extract_render_thread(s: Dict[str, Any]) -> Optional[float]:
            threads = s.get('threads') or {}
            v_threads = threads.get('verified_threads') or {}
            v = v_threads.get('Render thread')
            if not isinstance(v, (int, float)):
                v = v_threads.get('Client thread')
            if isinstance(v, (int, float)):
                return v
            r_pct = threads.get('render_thread_pct')
            return r_pct if isinstance(r_pct, (int, float)) else None

        def _extract_heap_used(s: Dict[str, Any]) -> Optional[float]:
            top_val = s.get('heap_used_mb')
            if isinstance(top_val, (int, float)):
                return top_val
            heap = s.get('heap') or {}
            if isinstance(heap, dict):
                v = heap.get('heap_used_mb')
                if isinstance(v, (int, float)):
                    return v
                u = heap.get('used_mb')
                if isinstance(u, (int, float)):
                    return u
            return None

        signals = [
            ("Render Thread CPU %", "CPU", _extract_render_thread),
            ("Process CPU %", "CPU", lambda s: s.get('mc_cpu_pct')),
            ("GPU 3D Engine Activity %", "GPU", lambda s: (s.get('gpu') or {}).get('gpu_3d_raw_pct') if (s.get('gpu') or {}).get('status') == 'VALID' else None),
            ("DH Render Loader %", "DistantHorizons", lambda s: ((s.get('threads') or {}).get('dh_classification') or {}).get('render_loader_pct')),
            ("DH LOD Builder %", "DistantHorizons", lambda s: ((s.get('threads') or {}).get('dh_classification') or {}).get('lod_builder_pct')),
            ("DH Workers Rollup %", "DistantHorizons", lambda s: (s.get('threads') or {}).get('dh_workers_pct') if isinstance((s.get('threads') or {}).get('dh_workers_pct'), (int, float)) else None),
            ("JVM Heap Used MB", "JVM", _extract_heap_used)
        ]

        comparisons = []
        for name, sub, ext in signals:
            g_vals, _ = extract_signal(good_matches, ext)
            b_vals, b_prox = extract_signal(bad_matches, ext)

            def med(arr):
                if not arr:
                    return None
                s = sorted(arr)
                return s[len(s) // 2]

            def p95_calc(arr):
                if not arr:
                    return None
                s = sorted(arr)
                idx = int((len(s) - 1) * 0.95)
                return s[idx]

            n_med = med(g_vals)
            b_med = med(b_vals)
            n_p95 = p95_calc(g_vals)
            b_p95 = p95_calc(b_vals)

            diff = round(b_med - n_med, 1) if (b_med is not None and n_med is not None) else None
            rel_pct = round((diff / n_med * 100.0), 1) if (diff is not None and n_med is not None and n_med > 0) else None
            # Use closest sample proximity (minimum distance to a bad frame)
            best_prox = round(min(b_prox), 1) if b_prox else None
            cov = round(len(b_vals) / max(1, len(bad_frames)) * 100.0, 1)

            t_weight = cls._compute_temporal_weight(best_prox)

            # Determine direction & evidence note
            direction = SignalDirection.NEUTRAL.value
            note = "Neutral"

            # Threshold for direction: absolute delta of >= SIGNAL_DIRECTION_DELTA_PCT (or >= SIGNAL_DIRECTION_DELTA_HEAP_MB for heap)
            threshold_delta = SIGNAL_DIRECTION_DELTA_HEAP_MB if "Heap" in name else SIGNAL_DIRECTION_DELTA_PCT
            if diff is not None:
                if diff >= threshold_delta:
                    direction = SignalDirection.POSITIVE.value
                    if diff >= 20.0:
                        note = f"Strong positive elevation (+{diff:.1f})"
                    else:
                        note = f"Moderate positive elevation (+{diff:.1f})"
                elif diff <= -threshold_delta:
                    direction = SignalDirection.NEGATIVE.value
                    note = f"Depressed/negative during hitches ({diff:.1f})"
                else:
                    direction = SignalDirection.NEUTRAL.value
                    note = f"Flat/neutral change ({diff:+.1f})"

            comparisons.append(SubsystemSignalComparison(
                signal_name=name,
                subsystem=sub,
                normal_median=round(n_med, 1) if n_med is not None else None,
                bad_median=round(b_med, 1) if b_med is not None else None,
                normal_p95=round(n_p95, 1) if n_p95 is not None else None,
                bad_p95=round(b_p95, 1) if b_p95 is not None else None,
                absolute_change=diff,
                relative_change_pct=rel_pct,
                coverage_pct=cov,
                temporal_proximity_ms=best_prox,
                direction=direction,
                temporal_weight=t_weight,
                evidence_note=note
            ))

        return comparisons

    @classmethod
    def _formulate_hypotheses(cls,
                              clusters: List[HitchCluster],
                              signal_comps: List[SubsystemSignalComparison],
                              gameplay_frames: List[Dict[str, Any]],
                              telemetry_stream: List[Dict[str, Any]],
                              p99_ms: float,
                              max_ms: float,
                              severe_count: int,
                              total_observed_frames: int = 0,
                              jfr_summary: Optional[Dict[str, Any]] = None) -> Tuple[CandidateHypothesis, List[CandidateHypothesis], InvestigationOverallStatus, str, Optional[str]]:
        """
        Synthesizes comparative signal evidence and hitch clustering into ranked hypotheses.
        Enforces conservative consistency:
        - A candidate is only proposed as primary if population discrimination direction is POSITIVE.
        - If population delta is NEGATIVE or flat, or temporal weight is 0.0, it cannot be crowned as primary cause.
        - If multiple subsystems are quiescent or depressed during hitches, diagnoses POSSIBLE_SYNCHRONIZATION_OR_WAIT.
        """
        # Overall status:
        # If no presentation frame events were observed at all in the session: NO_FRAME_DATA
        # If frames were captured but insufficient active gameplay frames (<100) exist: INSUFFICIENT_DATA
        if total_observed_frames == 0 or (not gameplay_frames and len(telemetry_stream) > 0 and total_observed_frames == 0):
            status = InvestigationOverallStatus.NO_FRAME_DATA
        elif not gameplay_frames or len(gameplay_frames) < 100:
            status = InvestigationOverallStatus.INSUFFICIENT_DATA
        elif severe_count == 0 and max_ms < 50.0 and p99_ms < 35.0:
            status = InvestigationOverallStatus.SMOOTH_PERFORMANCE
        elif severe_count == 0 and max_ms < 100.0:
            status = InvestigationOverallStatus.MINOR_ANOMALIES
        elif len(clusters) >= 5 or (max_ms >= 250.0 and (len(clusters) >= 4 or p99_ms >= 75.0 or len(gameplay_frames) < 1500)):
            status = InvestigationOverallStatus.SEVERE_HITCHING
        else:
            status = InvestigationOverallStatus.DEGRADATION_DETECTED

        # If smooth performance, return immediately
        if status == InvestigationOverallStatus.SMOOTH_PERFORMANCE:
            smooth_hyp = CandidateHypothesis(
                category="NO_SIGNIFICANT_PERFORMANCE_DEGRADATION",
                confidence="HIGH",
                evidence_tier=1,
                evidence_points=[
                    f"Presentation intervals remained stable across {len(gameplay_frames)} active gameplay frames.",
                    f"p99 interval was {p99_ms:.1f} ms; max interval was {max_ms:.1f} ms with zero severe hitch clusters (>100ms)."
                ],
                limitations=["Applies strictly to the captured workload and route."],
                recommended_confirmation_test=None
            )
            return (
                smooth_hyp,
                [],
                status,
                "Gameplay presentation was smooth. No significant tail hitches or clusters were observed.",
                None
            )

        # Map signal comparisons by name
        comp_map = {sc.signal_name: sc for sc in signal_comps}

        r_th = comp_map.get("Render Thread CPU %")
        p_cpu = comp_map.get("Process CPU %")
        gpu_3d = comp_map.get("GPU 3D Engine Activity %")
        dh_loader = comp_map.get("DH Render Loader %")
        dh_builder = comp_map.get("DH LOD Builder %")
        jvm_heap = comp_map.get("JVM Heap Used MB")

        # Check GPU stale status in telemetry
        gpu_stale_count = sum(1 for s in telemetry_stream if (s.get('gpu') or {}).get('status') in ('STALE', 'UNAVAILABLE'))
        gpu_is_stale = (gpu_stale_count / max(1, len(telemetry_stream))) > 0.5

        candidates: List[CandidateHypothesis] = []

        # Candidate 1: GPU Render Pressure
        # Requires POSITIVE direction (bad_median > normal_median + 5.0) and bad_median >= 75.0%
        if gpu_3d and gpu_3d.bad_median is not None and gpu_3d.bad_median >= 75.0 and gpu_3d.direction == SignalDirection.POSITIVE.value and not gpu_is_stale:
            pts = [
                f"GPU 3D engine activity median was elevated at {gpu_3d.bad_median:.1f}% during severe frames (Normal: {gpu_3d.normal_median or 0.0:.1f}%).",
                f"Absolute GPU delta during hitches: {gpu_3d.absolute_change:+.1f} percentage points."
            ]
            if r_th and r_th.bad_median is not None and r_th.bad_median < 60.0:
                pts.append(f"Render Thread CPU remained comparatively low ({r_th.bad_median:.1f}%), pointing away from CPU render thread bottlenecks.")

            lims = [
                "GPU telemetry updates every ~2.5–3 seconds; measurement is coarse temporal correlation, not per-frame completion.",
                "Cannot isolate individual Iris shader pass overhead without in-engine OpenGL instrumentation."
            ]
            # Confidence weighted by temporal proximity and delta
            if gpu_3d.temporal_weight >= 0.5 and (gpu_3d.absolute_change or 0) >= 20.0:
                conf = "MEDIUM"
            else:
                conf = "LOW"

            candidates.append(CandidateHypothesis(
                category=InvestigatorHypothesis.GPU_RENDER_PRESSURE.value,
                confidence=conf,
                evidence_tier=2,
                evidence_points=pts,
                limitations=lims,
                recommended_confirmation_test="Test with shaderpack disabled or profile set to Low under identical workload route."
            ))

        # Candidate 2: CPU Render Pressure
        # Requires POSITIVE direction, bad_median >= 75.0% AND a real hitch-specific elevation
        # (>= RENDER_CPU_MIN_ELEVATION_PTS points over normal frames). A render thread that is simply
        # busy in normal frames too (e.g. 80% -> 85%) is the steady-state frame-rate limiter, not a hitch cause.
        if (r_th and r_th.bad_median is not None and r_th.bad_median >= 75.0
                and r_th.direction == SignalDirection.POSITIVE.value
                and (r_th.absolute_change or 0.0) >= RENDER_CPU_MIN_ELEVATION_PTS):
            pts = [
                f"Render Thread CPU median was elevated at {r_th.bad_median:.1f}% during severe frames (Normal: {r_th.normal_median or 0.0:.1f}%).",
                f"Render Thread absolute delta during hitches: {r_th.absolute_change:+.1f} percentage points."
            ]
            if p_cpu and p_cpu.bad_median is not None:
                pts.append(f"Minecraft multi-core process CPU was at {p_cpu.bad_median:.1f}% load.")

            lims = [
                "1.0 Hz thread CPU sampling reflects surrounding 1-second interval, not microsecond-level draw call dispatch.",
                "Does not identify whether CPU work was Java game logic, chunk mesh upload, or driver dispatch."
            ]
            if r_th.bad_median >= 85.0 and r_th.temporal_weight >= 0.8:
                conf = "HIGH"
            elif r_th.temporal_weight >= 0.5:
                conf = "MEDIUM"
            else:
                conf = "LOW"

            candidates.append(CandidateHypothesis(
                category=InvestigatorHypothesis.CPU_RENDER_PRESSURE.value,
                confidence=conf,
                evidence_tier=2,
                evidence_points=pts,
                limitations=lims,
                recommended_confirmation_test="Test reducing Minecraft client render distance from current setting by 4 chunks."
            ))

        # Candidate 3: DH Render Loader Pressure
        # Requires POSITIVE direction (bad_median > normal_median + 5.0) and bad_median >= 25.0%
        if dh_loader and dh_loader.bad_median is not None and dh_loader.bad_median >= 25.0 and dh_loader.direction == SignalDirection.POSITIVE.value:
            pts = [
                f"Distant Horizons Render Loader activity reached {dh_loader.bad_median:.1f}% during hitch periods (Normal: {dh_loader.normal_median or 0.0:.1f}%).",
                f"Absolute delta during hitches: {dh_loader.absolute_change:+.1f} percentage points with temporal weight {dh_loader.temporal_weight:.2f}."
            ]
            lims = [
                "Telemetry covers client-side HotSpot JVM worker thread CPU only; cannot distinguish DH memory loading from lock waiting.",
                "DH work could be a symptom of rapid player movement rather than direct root cause of presentation stall."
            ]
            # Confidence: Only MEDIUM if temporal weight is positive and Render Thread is not saturated
            if dh_loader.temporal_weight >= 0.5 and (r_th and r_th.bad_median and r_th.bad_median < 60.0):
                conf = "MEDIUM"
            else:
                conf = "LOW"

            candidates.append(CandidateHypothesis(
                category=InvestigatorHypothesis.DH_RENDER_PRESSURE.value,
                confidence=conf,
                evidence_tier=2,
                evidence_points=pts,
                limitations=lims,
                recommended_confirmation_test="Test clamping DH CPU Thread Allocation in DH config from current setting to 2 threads."
            ))

        # Candidate 4: DH Update Pressure
        # Requires POSITIVE direction (bad_median > normal_median + 5.0) and bad_median >= 35.0%
        if dh_builder and dh_builder.bad_median is not None and dh_builder.bad_median >= 35.0 and dh_builder.direction == SignalDirection.POSITIVE.value:
            pts = [
                f"Distant Horizons LOD Builder thread activity was elevated at {dh_builder.bad_median:.1f}% during hitches (Normal: {dh_builder.normal_median or 0.0:.1f}%)."
            ]
            lims = [
                "Client-side worker CPU only; does not isolate disk caching or geometry compression stalls."
            ]
            candidates.append(CandidateHypothesis(
                category=InvestigatorHypothesis.DH_UPDATE_PRESSURE.value,
                confidence="LOW",
                evidence_tier=2,
                evidence_points=pts,
                limitations=lims,
                recommended_confirmation_test="Test disabling DH LOD world building during flight or high-speed movement."
            ))

        # Candidate 5: JVM Memory Pressure
        # Suppress heuristic heap-sawtooth correlation when JFR directly proves GC and safepoint pauses were negligible (< 10 ms),
        # which is normal under Generational ZGC where young-gen heap oscillates by 1.5-2.5 GB with sub-millisecond pauses.
        jfr_proves_no_gc_stall = (
            isinstance(jfr_summary, dict)
            and jfr_summary.get("total_execution_samples", 0) > 0
            and float(jfr_summary.get("max_gc_pause_ms") or 0.0) < 10.0
            and float(jfr_summary.get("max_safepoint_duration_ms") or 0.0) < 10.0
        )
        if jvm_heap and jvm_heap.bad_median is not None and jvm_heap.normal_median is not None and not jfr_proves_no_gc_stall:
            if (jvm_heap.bad_median - jvm_heap.normal_median) >= 1500.0 and jvm_heap.direction == SignalDirection.POSITIVE.value:
                pts = [
                    f"JVM Heap usage surged by +{jvm_heap.bad_median - jvm_heap.normal_median:.0f} MB near hitch clusters."
                ]
                lims = [
                    "JVM GC pause times are not directly instrumented externally; memory elevation is heuristic correlation."
                ]
                candidates.append(CandidateHypothesis(
                    category=InvestigatorHypothesis.JVM_MEMORY_PRESSURE.value,
                    confidence="LOW",
                    evidence_tier=4,
                    evidence_points=pts,
                    limitations=lims,
                    recommended_confirmation_test="Attach HotSpot GC logging (-Xlog:gc*) to measure pause duration."
                ))

        # Check for multi-subsystem pressure
        has_gpu = any(c.category == InvestigatorHypothesis.GPU_RENDER_PRESSURE.value for c in candidates)
        has_cpu = any(c.category == InvestigatorHypothesis.CPU_RENDER_PRESSURE.value for c in candidates)
        if has_gpu and has_cpu:
            pts = [
                "Both GPU 3D engine activity and Render Thread CPU pressure were elevated contemporaneously during hitches.",
                "External telemetry cannot isolate which subsystem was the primary bottleneck."
            ]
            multi_hyp = CandidateHypothesis(
                category=InvestigatorHypothesis.MULTI_SUBSYSTEM_PRESSURE.value,
                confidence="MEDIUM",
                evidence_tier=2,
                evidence_points=pts,
                limitations=["Both CPU and GPU saturated contemporaneously."],
                recommended_confirmation_test="Perform controlled A/B test with shaders disabled to isolate CPU dispatch vs GPU rasterization."
            )
            return (
                multi_hyp,
                candidates,
                status,
                f"Multiple subsystems showed elevated pressure during presentation stalls. Both CPU and GPU workloads were active.",
                multi_hyp.recommended_confirmation_test
            )

        # Stale GPU warning handling
        if gpu_is_stale and candidates:
            for c in candidates:
                if c.category == InvestigatorHypothesis.GPU_RENDER_PRESSURE.value:
                    c.confidence = "LOW"
                    c.limitations.append("GPU telemetry was predominantly STALE during capture.")

        # Fallback if no specific candidate subsystem showed POSITIVE elevation
        if not candidates:
            # Check if major subsystems (Render Thread, Process CPU, GPU, DH) were depressed
            depressed_reasons = []
            for sc in signal_comps:
                if sc.signal_name in ["Render Thread CPU %", "Process CPU %", "GPU 3D Engine Activity %", "DH Render Loader %"]:
                    if sc.direction == SignalDirection.NEGATIVE.value and sc.absolute_change is not None:
                        rel_str = f" ({sc.relative_change_pct:+.1f}%)" if sc.relative_change_pct is not None else ""
                        depressed_reasons.append(f"{sc.signal_name}: {sc.absolute_change:+.1f}%{rel_str}")

            if clusters:
                pts = [
                    f"{len(clusters)} severe presentation clusters occurred (worst: {max_ms:.1f} ms), but no measured subsystem was elevated.",
                    "Subsystem utilization dropped or remained flat during hitches, indicating the client was stalled or waiting rather than saturating compute resources."
                ]
                if depressed_reasons:
                    pts.append("Subsystem activity drops during hitches: " + ", ".join(depressed_reasons))

                sync_hyp = CandidateHypothesis(
                    category=InvestigatorHypothesis.POSSIBLE_SYNCHRONIZATION_OR_WAIT.value,
                    confidence="LOW",
                    evidence_tier=2,
                    evidence_points=pts,
                    limitations=[
                        "Measured host compute resources (Render CPU, Host CPU, GPU 3D, DH workers) do not explain these presentation hitches.",
                        "The remaining cause is currently unmeasured (e.g. JVM safepoint/lock wait, graphics driver pipeline dispatch stall, or synchronous I/O).",
                        "Coarse 1.0 Hz thread sampling averages activity across 1000 ms, masking sub-second wait states."
                    ],
                    recommended_confirmation_test="Perform a deeper diagnostic capture (asynchronous JFR or trace capture) capable of observing thread wait states without observer-effect safepoints."
                )
                return (
                    sync_hyp,
                    [],
                    status,
                    f"Severe presentation hitches occurred ({len(clusters)} clusters), but all measured compute resources remained flat or depressed. A thread wait, driver stall, or other unmeasured wait state remains the leading hypothesis.",
                    sync_hyp.recommended_confirmation_test
                )
            else:
                if status == InvestigationOverallStatus.NO_FRAME_DATA:
                    no_frame_hyp = CandidateHypothesis(
                        category="NO_SAVED_PRESENTATION_EVENTS",
                        confidence="HIGH",
                        evidence_tier=1,
                        evidence_points=[
                            f"Session contains {len(telemetry_stream)} subsystem telemetry samples, but 0 saved PresentMon frame events.",
                            "Presentation timeline and tail percentiles cannot be computed without saved PresentMon events."
                        ],
                        limitations=[
                            "PresentMon frame sidecar was either not streaming or failed to attach to the target PID during this capture."
                        ],
                        recommended_confirmation_test="Verify that PresentMon has elevated permissions and can target the Minecraft process before starting capture."
                    )
                    return (
                        no_frame_hyp,
                        [],
                        status,
                        "This capture contains subsystem telemetry, but no saved PresentMon presentation events. Frame-time investigation cannot be performed on this session.",
                        no_frame_hyp.recommended_confirmation_test
                    )

                unk_hyp = CandidateHypothesis(
                    category=InvestigatorHypothesis.UNKNOWN.value,
                    confidence="UNKNOWN",
                    evidence_tier=2,
                    evidence_points=["No strong statistical correlation between measured subsystems and tail frames."],
                    limitations=["Telemetry coverage or sample density insufficient to separate candidate causes."],
                    recommended_confirmation_test="Run a longer capture across a reproducible workload route."
                )
                return (
                    unk_hyp,
                    [],
                    status,
                    "No conclusive contributor could be isolated from available telemetry.",
                    unk_hyp.recommended_confirmation_test
                )

        # Rank candidates by confidence and weight
        candidates.sort(key=lambda c: 3 if c.confidence == "HIGH" else (2 if c.confidence == "MEDIUM" else 1), reverse=True)
        primary = candidates[0]
        others = candidates[1:]
        summary = (
            f"Gameplay experienced {len(clusters)} severe hitch cluster(s) (worst: {max_ms:.1f} ms). "
            f"The strongest measured association was {primary.category} with {primary.confidence} confidence."
        )

        return (primary, others, status, summary, primary.recommended_confirmation_test)


def main():
    import argparse
    parser = argparse.ArgumentParser(
        description="Valinor Diagnostics - Autonomous Performance Investigation Engine (Phase 13)"
    )
    parser.add_argument("--session", required=True, help="Path to capture session directory")
    parser.add_argument("--out-json", default=None, help="Optional output JSON path for the report")
    parser.add_argument("--out-txt", default=None, help="Optional output text path for the report")

    args = parser.parse_args()

    print(f"[Investigator] Loading session: {args.session} ...")
    report = AutonomousPerformanceInvestigator.investigate_session(args.session)
    formatted = report.format_human_report()

    print("\n" + formatted)

    if args.out_json:
        with open(args.out_json, "w", encoding="utf-8") as f:
            json.dump(report.to_dict(), f, indent=2)
        print(f"\n[Investigator] Saved JSON report to: {args.out_json}")

    if args.out_txt:
        with open(args.out_txt, "w", encoding="utf-8") as f:
            f.write(formatted)
        print(f"\n[Investigator] Saved text report to: {args.out_txt}")


if __name__ == "__main__":
    main()
