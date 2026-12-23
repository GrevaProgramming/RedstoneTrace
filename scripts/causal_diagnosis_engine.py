"""
Valinor Diagnostics - Causal Diagnosis Engine (Phase 11)

Implements conservative, structured performance diagnosis:
Observation -> Evidence -> Hypotheses -> Confidence -> Limitations -> Recommended Controlled Test

Strictly adheres to evidence tiers:
- Tier 1: Direct Measurement (PresentMon presentation interval, measured thread CPU %, PDH GPU engine activity %)
- Tier 2: Temporal Correlation (Subsystem metrics in proximity to hitch cluster)
- Tier 3: Controlled A/B Evidence (Reserved for future comparative testing)
- Tier 4: Heuristic / Resource Pressure (Hypothesis generation only; NEVER claimed as confirmed cause)

Maintains explicit limitations:
- 1.0 Hz telemetry cannot observe millisecond-level internal execution during a single presentation interval.
- PresentMon provides external WDDM presentation timing, not internal Minecraft render duration.
- Distant Horizons CPU covers client-side HotSpot worker threads only, excluding unisolated render-thread draw calls and GPU work.
- Remote multiplayer server performance cannot be measured locally; absence of Server thread is expected.
"""

from dataclasses import dataclass
from enum import Enum
from typing import Dict, List, Optional, Any


class EvidenceTier(Enum):
    TIER_1_DIRECT_MEASUREMENT = 1
    TIER_2_TEMPORAL_CORRELATION = 2
    TIER_3_CONTROLLED_AB_EVIDENCE = 3
    TIER_4_HEURISTIC_PRESSURE = 4


class DiagnosisConfidence(Enum):
    UNKNOWN = "UNKNOWN"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class PrimaryHypothesis(Enum):
    CPU_RENDER_PRESSURE = "CPU_RENDER_PRESSURE"
    GPU_RENDER_PRESSURE = "GPU_RENDER_PRESSURE"
    DH_CORRELATED_STALL = "DH_CORRELATED_STALL"
    MULTI_SUBSYSTEM_CONFOUNDED = "MULTI_SUBSYSTEM_CONFOUNDED"
    UNKNOWN = "UNKNOWN"


@dataclass
class SubsystemTemporalEvidence:
    subsystem: str
    nearest_sample_offset_ms: Optional[float]
    coverage_status: str  # NONE, PARTIAL, ADEQUATE
    quality: str  # VALID, VALID_ZERO, STALE, UNAVAILABLE, UNKNOWN
    metrics: Dict[str, Any]
    temporal_window: str  # PRE_EVENT, AT_EVENT, POST_EVENT

    def to_dict(self) -> Dict[str, Any]:
        return {
            'subsystem': self.subsystem,
            'nearest_sample_offset_ms': self.nearest_sample_offset_ms,
            'coverage_status': self.coverage_status,
            'quality': self.quality,
            'metrics': self.metrics,
            'temporal_window': self.temporal_window
        }


@dataclass
class HitchDiagnosis:
    event_type: str  # FRAME_HITCH or HITCH_CLUSTER
    timestamp: float
    duration_ms: float
    max_frame_interval_ms: float
    frame_count: int
    evidence: Dict[str, Any]
    hypotheses: List[Dict[str, Any]]
    primary_hypothesis: str
    confidence: str
    evidence_tier: int
    rationale: str
    limitations: List[str]
    recommended_test: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            'event_type': self.event_type,
            'timestamp': self.timestamp,
            'duration_ms': self.duration_ms,
            'max_frame_interval_ms': self.max_frame_interval_ms,
            'frame_count': self.frame_count,
            'evidence': self.evidence,
            'hypotheses': self.hypotheses,
            'primary_hypothesis': self.primary_hypothesis,
            'confidence': self.confidence,
            'evidence_tier': self.evidence_tier,
            'rationale': self.rationale,
            'limitations': self.limitations,
            'recommended_test': self.recommended_test
        }

    def format_summary(self) -> str:
        lines = [
            "==================================================",
            f"PERFORMANCE DIAGNOSIS ({self.event_type})",
            "==================================================",
            f"Observed Interval / Hitch: {self.max_frame_interval_ms:.1f} ms ({self.frame_count} frames, duration {self.duration_ms:.1f} ms)",
            f"Timestamp: {self.timestamp:.4f} s",
            "",
            "Most Likely Contributor:",
            f"  {self.primary_hypothesis}",
            "",
            f"Confidence: {self.confidence} (Evidence Tier {self.evidence_tier})",
            "",
            "Rationale:",
            f"  {self.rationale}",
            "",
            "Observed Telemetry Evidence:"
        ]
        for k, v in self.evidence.items():
            lines.append(f"  • {k}: {v}")
        lines.append("")
        lines.append("Limitations & Invariants:")
        for lim in self.limitations:
            lines.append(f"  • {lim}")
        if self.recommended_test:
            lines.append("")
            lines.append("Recommended Controlled Test (Do Not Run Automatically):")
            lines.append(f"  {self.recommended_test}")
        lines.append("==================================================")
        return "\n".join(lines)


class CausalDiagnosisEngine:
    """
    Evaluates raw frame events and surrounding 1.0 Hz subsystem telemetry to generate
    conservative, structured HitchDiagnosis objects for severe presentation anomalies.
    """

    @staticmethod
    def cluster_bad_frames(frame_events: List[Dict[str, Any]],
                           threshold_ms: float = 100.0,
                           max_gap_s: float = 1.0) -> List[Dict[str, Any]]:
        """
        Groups consecutive or near-consecutive bad presentation intervals (> threshold_ms)
        into cohesive HITCH_CLUSTER episodes.
        """
        bad_frames = [
            f for f in frame_events
            if f.get('quality') == 'VALID'
            and isinstance(f.get('frame_time_ms'), (int, float))
            and f['frame_time_ms'] >= threshold_ms
        ]
        bad_frames.sort(key=lambda x: x['timestamp'])

        clusters = []
        current_cluster = []

        for f in bad_frames:
            if not current_cluster:
                current_cluster.append(f)
            else:
                prev_f = current_cluster[-1]
                gap = f['timestamp'] - prev_f['timestamp']
                if gap <= max_gap_s:
                    current_cluster.append(f)
                else:
                    clusters.append(current_cluster)
                    current_cluster = [f]

        if current_cluster:
            clusters.append(current_cluster)

        summaries = []
        for c in clusters:
            intervals = [f['frame_time_ms'] for f in c]
            t_start = c[0]['timestamp']
            t_end = c[-1]['timestamp']
            dur = (t_end - t_start) * 1000.0 if len(c) > 1 else intervals[0]
            summaries.append({
                'start_timestamp': t_start,
                'end_timestamp': t_end,
                'duration_ms': round(dur, 1),
                'frame_count': len(c),
                'max_interval_ms': max(intervals),
                'mean_interval_ms': round(sum(intervals) / len(intervals), 1),
                'frames': c
            })

        return summaries

    @classmethod
    def diagnose_cluster(cls,
                         cluster: Dict[str, Any],
                         telemetry_stream: List[Dict[str, Any]],
                         search_window_s: float = 2.5) -> HitchDiagnosis:
        """
        Diagnoses a bad-frame cluster episode using asymmetric confidence scoring and evidence tiers.
        """
        t_center = (cluster['start_timestamp'] + cluster['end_timestamp']) / 2.0
        max_ft = cluster['max_interval_ms']
        count = cluster['frame_count']
        dur = cluster['duration_ms']

        # Find surrounding telemetry samples
        nearby = []
        for s in telemetry_stream:
            t_s = s.get('t_mono') if s.get('t_mono') is not None else s.get('timestamp_mono')
            if t_s is not None:
                dt = t_s - t_center
                if abs(dt) <= search_window_s:
                    nearby.append((dt, s))

        nearby.sort(key=lambda x: abs(x[0]))

        # Limitations list initialized with strict environment boundaries
        check_stream = [s for _, s in nearby] if nearby else telemetry_stream
        has_local_server = any(
            isinstance((s.get('threads') or {}).get('server_thread_pct'), (int, float))
            for s in check_stream
        )
        server_limitation = (
            "Local Minecraft Server thread was active in session telemetry (singleplayer / integrated server)."
            if has_local_server
            else "Client is configured/observed without a local Server thread (remote multiplayer server tick performance cannot be observed locally)."
        )
        limitations = [
            "Subsystem telemetry is sampled at ~1.0 Hz CPU / ~2.7s GPU; it cannot observe millisecond-level execution inside the presentation interval.",
            "PresentMon measures WDDM display presentation intervals (MsBetweenPresents), not internal Minecraft CPU render duration.",
            "Distant Horizons CPU represents identified client-side HotSpot worker threads only, excluding unisolated render-thread draw calls and GPU work.",
            server_limitation,
        ]

        if not nearby:
            return HitchDiagnosis(
                event_type="HITCH_CLUSTER" if count > 1 else "FRAME_HITCH",
                timestamp=t_center,
                duration_ms=dur,
                max_frame_interval_ms=max_ft,
                frame_count=count,
                evidence={"coverage": "NO_TELEMETRY_SAMPLES_IN_WINDOW"},
                hypotheses=[],
                primary_hypothesis=PrimaryHypothesis.UNKNOWN.value,
                confidence=DiagnosisConfidence.UNKNOWN.value,
                evidence_tier=EvidenceTier.TIER_1_DIRECT_MEASUREMENT.value,
                rationale="Zero telemetry samples occurred within the temporal correlation window (+/- 2.5s). Cannot evaluate correlation without temporal evidence.",
                limitations=limitations,
                recommended_test="Inspect telemetry polling health to ensure sampler threads are running."
            )

        # Evaluate nearest sample and temporal progression
        best_dt, best_snap = nearby[0]
        nearest_ms = round(best_dt * 1000.0, 1)

        # Inspect pre-event samples if available
        pre_samples = [s for dt, s in nearby if dt < -0.1]

        # Extract CPU metrics
        mc_cpu = best_snap.get('mc_cpu_pct')
        threads = best_snap.get('threads') or {}
        v_threads = threads.get('verified_threads') or {}
        render_th = v_threads.get('Render thread')
        if render_th is None:
            render_th = v_threads.get('Client thread')
        dh_rollup = threads.get('dh_workers_pct')
        dh_classes = threads.get('dh_classification') or {}

        # Check peak pre-event render thread if available
        peak_pre_render = None
        if pre_samples:
            pre_renders = []
            for s in pre_samples:
                pv = (s.get('threads') or {}).get('verified_threads') or {}
                rv = pv.get('Render thread')
                if rv is None:
                    rv = pv.get('Client thread')
                pre_renders.append(rv)
            valid_pre = [r for r in pre_renders if r is not None and isinstance(r, (int, float))]
            if valid_pre:
                peak_pre_render = max(valid_pre)

        # Extract GPU metrics
        gpu = best_snap.get('gpu') or {}
        gpu_3d = gpu.get('gpu_3d_raw_pct')
        gpu_status = gpu.get('status', 'UNKNOWN')
        gpu_age = gpu.get('age_s', 0.0)

        # Structured evidence dictionary
        evidence = {
            'nearest_sample_offset_ms': nearest_ms,
            'minecraft_process_cpu_pct': mc_cpu,
            'render_thread_pct': render_th,
            'peak_pre_event_render_thread_pct': peak_pre_render,
            'gpu_3d_raw_pct': gpu_3d,
            'gpu_telemetry_status': gpu_status,
            'gpu_sample_age_s': gpu_age,
            'dh_workers_rollup_pct': dh_rollup,
            'dh_render_loader_pct': dh_classes.get('render_loader_pct'),
            'dh_lod_builder_pct': dh_classes.get('lod_builder_pct'),
            'dh_chunk_update_pct': dh_classes.get('chunk_update_pct')
        }

        hypotheses = []

        # --- ASYMMETRIC CONFIDENCE SCORING & HYPOTHESIS FORMATION ---

        # 1. Staleness / Sparse data check
        if gpu_status in ('STALE', 'UNAVAILABLE', 'FAILED') or (gpu_age is not None and gpu_age > 10.0):
            limitations.append(f"GPU telemetry status is {gpu_status} (age {gpu_age}s); GPU contribution cannot be evaluated contemporaneously.")

        # Heuristic 1: GPU Render Pressure
        # GPU 3D engine activity elevated (>= 80%) with valid contemporaneous GPU evidence
        gpu_sat = (gpu_3d is not None and gpu_3d >= 80.0 and gpu_status == 'VALID')
        if gpu_sat:
            hypotheses.append({
                'hypothesis': PrimaryHypothesis.GPU_RENDER_PRESSURE.value,
                'weight': 3 if (render_th is not None and render_th < 35.0) else 2,
                'reason': f"GPU 3D engine activity was elevated ({gpu_3d}%) with valid contemporaneous GPU evidence."
            })

        # Heuristic 2: CPU Render Pressure
        # Render thread saturated (>= 85% or peak pre-event >= 85%), or high process load >= 350%
        cpu_sat = (render_th is not None and render_th >= 80.0) or (peak_pre_render is not None and peak_pre_render >= 85.0)
        proc_sat = (mc_cpu is not None and mc_cpu >= 350.0)
        if cpu_sat or proc_sat:
            reason_parts = []
            if render_th is not None and render_th >= 80.0:
                reason_parts.append(f"Render thread elevated at {render_th}%")
            if peak_pre_render is not None and peak_pre_render >= 85.0:
                reason_parts.append(f"pre-event Render thread peaked at {peak_pre_render}%")
            if proc_sat:
                reason_parts.append(f"multi-core client load at {mc_cpu}%")
            hypotheses.append({
                'hypothesis': PrimaryHypothesis.CPU_RENDER_PRESSURE.value,
                'weight': 3 if cpu_sat else 2,
                'reason': " and ".join(reason_parts)
            })

        # Heuristic 3: Distant Horizons Correlated Stall
        # Check if DH worker activity was elevated at cluster onset or contemporaneously (Rollup >= 60% or Render Loader >= 35%)
        # and render thread later collapsed or remained low (< 50%)
        peak_pre_dh = None
        if pre_samples:
            pre_dhs = [(s.get('threads') or {}).get('dh_workers_pct') for s in pre_samples]
            valid_dhs = [d for d in pre_dhs if d is not None and isinstance(d, (int, float))]
            if valid_dhs:
                peak_pre_dh = max(valid_dhs)

        dh_render_loader = dh_classes.get('render_loader_pct', 0.0) or 0.0
        dh_surge = (isinstance(dh_rollup, (int, float)) and dh_rollup >= 60.0) or \
                   (peak_pre_dh is not None and peak_pre_dh >= 70.0) or \
                   (dh_render_loader >= 35.0)

        if dh_surge:
            if render_th is not None and render_th < 50.0 and (gpu_3d is None or gpu_3d < 65.0):
                eff_dh = peak_pre_dh if (peak_pre_dh and peak_pre_dh > (dh_rollup or 0.0)) else dh_rollup
                hypotheses.append({
                    'hypothesis': PrimaryHypothesis.DH_CORRELATED_STALL.value,
                    'weight': 2,
                    'reason': f"Distant Horizons worker activity was elevated (Surge {eff_dh}%, Render Loader {dh_render_loader}%) while Render thread was low ({render_th}%), suggesting thread waiting, synchronization, or LOD memory loading."
                })

        # Heuristic 4: Multi-Subsystem Confounded
        has_cpu_hyp = any(h['hypothesis'] == PrimaryHypothesis.CPU_RENDER_PRESSURE.value for h in hypotheses)
        has_gpu_hyp = any(h['hypothesis'] == PrimaryHypothesis.GPU_RENDER_PRESSURE.value for h in hypotheses)
        if has_cpu_hyp and has_gpu_hyp:
            return HitchDiagnosis(
                event_type="HITCH_CLUSTER" if count > 1 else "FRAME_HITCH",
                timestamp=t_center,
                duration_ms=dur,
                max_frame_interval_ms=max_ft,
                frame_count=count,
                evidence=evidence,
                hypotheses=hypotheses,
                primary_hypothesis=PrimaryHypothesis.MULTI_SUBSYSTEM_CONFOUNDED.value,
                confidence=DiagnosisConfidence.MEDIUM.value,
                evidence_tier=EvidenceTier.TIER_2_TEMPORAL_CORRELATION.value,
                rationale=f"Both high CPU/Render-thread pressure and high GPU engine activity ({gpu_3d}%) coincided with this presentation degradation. Current external telemetry cannot separate the primary bottleneck.",
                limitations=limitations,
                recommended_test="Perform controlled A/B test comparing shader disable vs shader enable under identical scene."
            )

        def _fmt_pct(val: Any) -> str:
            return f"{val}%" if isinstance(val, (int, float)) else "N/A"

        if has_gpu_hyp:
            return HitchDiagnosis(
                event_type="HITCH_CLUSTER" if count > 1 else "FRAME_HITCH",
                timestamp=t_center,
                duration_ms=dur,
                max_frame_interval_ms=max_ft,
                frame_count=count,
                evidence=evidence,
                hypotheses=hypotheses,
                primary_hypothesis=PrimaryHypothesis.GPU_RENDER_PRESSURE.value,
                confidence=DiagnosisConfidence.HIGH.value if abs(nearest_ms) <= 1500.0 else DiagnosisConfidence.MEDIUM.value,
                evidence_tier=EvidenceTier.TIER_2_TEMPORAL_CORRELATION.value,
                rationale=f"Strong evidence that GPU-side workload coincided with presentation degradation: GPU 3D activity was pinned at {_fmt_pct(gpu_3d)} while Render thread was {_fmt_pct(render_th)}.",
                limitations=limitations,
                recommended_test="Compare p99/p99.9 frame times with shader profile set to Low or Shaders Disabled."
            )

        if has_cpu_hyp:
            conf = DiagnosisConfidence.HIGH.value if (peak_pre_render and peak_pre_render >= 90.0 and abs(nearest_ms) <= 1000.0) else DiagnosisConfidence.MEDIUM.value
            return HitchDiagnosis(
                event_type="HITCH_CLUSTER" if count > 1 else "FRAME_HITCH",
                timestamp=t_center,
                duration_ms=dur,
                max_frame_interval_ms=max_ft,
                frame_count=count,
                evidence=evidence,
                hypotheses=hypotheses,
                primary_hypothesis=PrimaryHypothesis.CPU_RENDER_PRESSURE.value,
                confidence=conf,
                evidence_tier=EvidenceTier.TIER_2_TEMPORAL_CORRELATION.value,
                rationale=f"Strong temporal evidence for CPU/render-thread pressure contributing to this presentation hitch: Render thread elevated near the event ({_fmt_pct(render_th)}, pre-event peak {_fmt_pct(peak_pre_render)}) with multi-core client load at {_fmt_pct(mc_cpu)}.",
                limitations=limitations,
                recommended_test="Compare p99/p99.9 frame intervals while reducing client render distance or entity processing."
            )

        # Check DH Correlated Stall
        has_dh_hyp = any(h['hypothesis'] == PrimaryHypothesis.DH_CORRELATED_STALL.value for h in hypotheses)
        if has_dh_hyp:
            return HitchDiagnosis(
                event_type="HITCH_CLUSTER" if count > 1 else "FRAME_HITCH",
                timestamp=t_center,
                duration_ms=dur,
                max_frame_interval_ms=max_ft,
                frame_count=count,
                evidence=evidence,
                hypotheses=hypotheses,
                primary_hypothesis=PrimaryHypothesis.DH_CORRELATED_STALL.value,
                confidence=DiagnosisConfidence.MEDIUM.value,
                evidence_tier=EvidenceTier.TIER_2_TEMPORAL_CORRELATION.value,
                rationale=f"Distant Horizons worker activity was strongly correlated with the hitch cluster (Rollup {_fmt_pct(dh_rollup)}, Render Loader {_fmt_pct(dh_render_loader)}), followed by low Render-thread CPU ({_fmt_pct(render_th)}). Current telemetry cannot distinguish synchronization/waiting, memory upload, disk I/O, or another dependency from DH itself.",
                limitations=limitations,
                recommended_test="Compare p99 frame intervals with Distant Horizons LOD render distance reduced or thread limits clamped."
            )

        # Fallback: UNKNOWN
        return HitchDiagnosis(
            event_type="HITCH_CLUSTER" if count > 1 else "FRAME_HITCH",
            timestamp=t_center,
            duration_ms=dur,
            max_frame_interval_ms=max_ft,
            frame_count=count,
            evidence=evidence,
            hypotheses=hypotheses,
            primary_hypothesis=PrimaryHypothesis.UNKNOWN.value,
            confidence=DiagnosisConfidence.LOW.value,
            evidence_tier=EvidenceTier.TIER_1_DIRECT_MEASUREMENT.value,
            rationale="Neither CPU render-thread nor GPU engine activity exhibited clear saturation. The presentation delay may stem from disk I/O, GC micro-pause, synchronization waits, or unmeasured remote multiplayer events.",
            limitations=limitations,
            recommended_test="Inspect JVM GC pause frequency and storage I/O latency during similar workloads."
        )
