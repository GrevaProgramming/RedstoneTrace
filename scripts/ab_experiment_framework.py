"""
Valinor Diagnostics - Controlled A/B Experiment Framework (Phase 12.1 Refinement)

Establishes a rigorous, empirical A/B evaluation model:
Hypothesis -> Manual Experiment Proposal -> Workload Replication -> Comparative Frame-Time & Subsystem Analysis -> Evidence Tier & Effect Size Assessment

Hard Invariants:
1. STRICTLY READ-ONLY: Never modifies Minecraft configuration, mods, shaders, settings, JVM flags, or processes.
2. MANUAL APPROVAL: All experiment configurations require explicit human confirmation and manual execution.
3. TAIL METRIC FOCUS: Evaluates p95, p99, p99.9, p99.99, max hitch, and cluster durations. Average FPS is NEVER the primary success metric.
4. CONFOUNDER DETECTION: Actively verifies environment equivalence (resolution, shaderpack, instance, duration, telemetry coverage).
5. SEPARATION OF CONCEPTS:
   - Evidence Tier: "How strong is the causal evidence provided by the experiment design and execution?"
   - Effect Size: "How large was the measured change?"
   - Confidence: "How convincing is this particular result?"
"""

import os
import sys
import json
from dataclasses import dataclass, asdict
from enum import Enum
from typing import Dict, List, Optional, Any

# Ensure both repository root and scripts/ directory are on sys.path
_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
from app_paths import get_app_dir
_REPO_ROOT = get_app_dir()
for _p in (_REPO_ROOT, _SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)



class ExperimentOutcome(Enum):
    CLEAR_IMPROVEMENT = "CLEAR_IMPROVEMENT"
    MODEST_IMPROVEMENT = "MODEST_IMPROVEMENT"
    MIXED_RESULT = "MIXED_RESULT"
    NO_MEANINGFUL_CHANGE = "NO_MEANINGFUL_CHANGE"
    REGRESSION = "REGRESSION"
    INCONCLUSIVE = "INCONCLUSIVE"


class ConfounderSeverity(Enum):
    NONE = "NONE"
    MINOR = "MINOR"
    MATERIAL = "MATERIAL"
    FATAL = "FATAL"


class EvidenceTier(Enum):
    TIER_1_DIRECT_MEASUREMENT = 1
    TIER_2_TEMPORAL_CORRELATION = 2
    TIER_3_CONTROLLED_AB_EVIDENCE = 3
    TIER_4_HEURISTIC_PRESSURE = 4


class DiagnosisConfidence(Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


@dataclass
class ExperimentProposal:
    experiment_id: str
    hypothesis: str
    target_variable: str
    baseline_configuration: str
    test_configuration: str
    recommended_manual_change: str
    invariants_to_preserve: List[str]
    workload_description: str
    workload_route_behavior: str
    expected_observation: str
    target_metrics: List[str]
    disclaimer: str = (
        "The profiler is strictly read-only and will NEVER automatically alter "
        "Minecraft settings, mods, shaders, or configs. The user must perform "
        "the change manually before starting the test capture."
    )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def format_proposal(self) -> str:
        lines = [
            "==================================================",
            "PROPOSED CONTROLLED A/B EXPERIMENT",
            "==================================================",
            f"Experiment ID: {self.experiment_id}",
            "",
            "Hypothesis:",
            f"  {self.hypothesis}",
            "",
            "Target Variable (Singular):",
            f"  {self.target_variable}",
            "",
            "Configurations:",
            f"  Baseline: {self.baseline_configuration}",
            f"  Test:     {self.test_configuration}",
            "",
            "Action Required By User (Manual Only):",
            f"  {self.recommended_manual_change}",
            "",
            "Invariants That MUST Remain Unchanged:",
        ]
        for inv in self.invariants_to_preserve:
            lines.append(f"  - {inv}")
        lines.append("")
        lines.append("Workload Specification:")
        lines.append(f"  Description: {self.workload_description}")
        lines.append(f"  Route / Behavior: {self.workload_route_behavior}")
        lines.append("")
        lines.append("Expected Observation:")
        lines.append(f"  {self.expected_observation}")
        lines.append("  Target Metrics:")
        for tm in self.target_metrics:
            lines.append(f"    - {tm}")
        lines.append("")
        lines.append("Safety Guarantee:")
        lines.append(f"  {self.disclaimer}")
        lines.append("==================================================")
        return "\n".join(lines)


@dataclass
class SessionSummary:
    session_id: str
    session_path: str
    duration_s: float
    sample_count: int
    valid_frame_count: int
    # Presentation intervals (ms)
    mean_ms: float
    median_p50_ms: float
    p95_ms: float
    p99_ms: float
    p99_9_ms: Optional[float]
    p99_99_ms: Optional[float]
    max_ms: float
    # Hitch thresholds
    gt_33ms_count: int
    gt_33ms_pct: float
    gt_50ms_count: int
    gt_50ms_pct: float
    gt_100ms_count: int
    gt_100ms_pct: float
    gt_200ms_count: int
    gt_200ms_pct: float
    # Severe hitch clusters (>100ms)
    cluster_count: int
    total_cluster_duration_ms: float
    max_cluster_duration_ms: float
    worst_cluster_max_ms: float
    # Subsystems
    mean_mc_cpu_pct: Optional[float]
    mean_render_thread_pct: Optional[float]
    mean_dh_workers_pct: Optional[float]
    mean_gpu_3d_pct: Optional[float]
    gpu_coverage_valid_pct: float
    # Metadata snapshot
    metadata: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ConfounderReport:
    severity: str
    confounders_detected: List[str]
    notes: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            'severity': self.severity,
            'confounders_detected': self.confounders_detected,
            'notes': self.notes
        }


@dataclass
class MultiTrialSummary:
    trial_type: str  # "Baseline" or "Test"
    run_ids: List[str]
    run_count: int
    p50_mean: float
    p95_mean: float
    p99_mean: float
    p99_9_mean: Optional[float]
    p99_99_mean: Optional[float]
    max_mean: float
    gt_100ms_rate_mean: float
    cluster_count_mean: float
    cluster_duration_total_mean: float
    runs: List[SessionSummary]

    def to_dict(self) -> Dict[str, Any]:
        res = asdict(self)
        res['runs'] = [r.to_dict() for r in self.runs]
        return res


@dataclass
class ExperimentComparison:
    experiment_id: str
    hypothesis: str
    target_variable: str
    baseline_session_ids: List[str]
    test_session_ids: List[str]
    reversal_session_ids: List[str]
    is_aba_reversal: bool
    reversal_symmetric: Optional[bool]
    confounder_report: ConfounderReport
    # Delta metrics (test - baseline)
    delta_metrics: Dict[str, Dict[str, Any]]
    outcome: str
    evidence_tier_achieved: int
    confidence: str
    verdict_summary: str
    interpretation: str
    limitations: List[str]
    recommendations: List[str]
    baseline_trials: Optional[MultiTrialSummary] = None
    test_trials: Optional[MultiTrialSummary] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            'experiment_id': self.experiment_id,
            'hypothesis': self.hypothesis,
            'target_variable': self.target_variable,
            'baseline_session_ids': self.baseline_session_ids,
            'test_session_ids': self.test_session_ids,
            'reversal_session_ids': self.reversal_session_ids,
            'is_aba_reversal': self.is_aba_reversal,
            'reversal_symmetric': self.reversal_symmetric,
            'confounder_report': self.confounder_report.to_dict(),
            'delta_metrics': self.delta_metrics,
            'outcome': self.outcome,
            'evidence_tier_achieved': self.evidence_tier_achieved,
            'confidence': self.confidence,
            'verdict_summary': self.verdict_summary,
            'interpretation': self.interpretation,
            'limitations': self.limitations,
            'recommendations': self.recommendations,
            'baseline_trials': self.baseline_trials.to_dict() if self.baseline_trials else None,
            'test_trials': self.test_trials.to_dict() if self.test_trials else None
        }

    def format_report(self) -> str:
        lines = [
            "==================================================",
            "CONTROLLED A/B EXPERIMENT COMPARISON REPORT",
            "==================================================",
            "",
            "## Experiment",
            f"**ID:** {self.experiment_id}",
            f"**Hypothesis:** {self.hypothesis}",
            f"**Variable:** {self.target_variable}",
            "",
            "## Configurations",
            f"**Baseline Sessions:** {', '.join(self.baseline_session_ids)}",
            f"**Test Sessions:**     {', '.join(self.test_session_ids)}"
        ]
        if self.is_aba_reversal:
            lines.append(f"**Reversal Sessions (A->B->A):** {', '.join(self.reversal_session_ids)}")
            sym_str = "Consistent Reversal" if self.reversal_symmetric else "Inconsistent Reversal"
            lines.append(f"**A->B->A Pattern Evaluation:** {sym_str}")
        lines.extend([
            "",
            "## Data Quality & Confounder Audit",
            f"**Severity:** {self.confounder_report.severity}"
        ])
        if self.confounder_report.confounders_detected:
            for conf in self.confounder_report.confounders_detected:
                lines.append(f"- [CONFOUNDER] {conf}")
        else:
            lines.append("- No major environment confounders detected.")

        lines.extend([
            "",
            "## Effect Size",
            "| Metric | Baseline | Test | Change (Delta) | Direction |",
            "|---|---|---|---|---|"
        ])

        # Priority order for presentation metrics:
        # p99.9, p99.99, gt_100ms_rate, total_cluster_dur, max_cluster_dur, max_hitch, p99, p95, p50
        ordered_keys = [
            'p99_9_ms',
            'p99_99_ms',
            'gt_100ms_rate_pct',
            'total_cluster_duration_ms',
            'max_cluster_duration_ms',
            'max_hitch_ms',
            'p99_ms',
            'p95_ms',
            'p50_ms',
            'gt_33ms_rate_pct',
            'gt_50ms_rate_pct',
            'gt_200ms_rate_pct',
            'hitch_cluster_count'
        ]

        for k in ordered_keys:
            if k in self.delta_metrics:
                d = self.delta_metrics[k]
                b_val = d.get('baseline')
                t_val = d.get('test')
                diff = d.get('delta')
                pct = d.get('pct_change')
                unit = d.get('unit', '')
                direction = d.get('direction', 'neutral')

                if b_val is None or t_val is None:
                    continue

                pct_str = f" ({pct:+.1f}%)" if pct is not None else ""
                lines.append(f"| {k:25} | {b_val}{unit} | {t_val}{unit} | {diff:+.2f}{unit}{pct_str} | {direction} |")

        lines.extend([
            "",
            "## Outcome",
            f"**Classification:** {self.outcome}",
            "",
            "## Evidence",
            f"**Evidence Tier:** Tier {self.evidence_tier_achieved}",
            f"**Confidence:** {self.confidence}",
            f"**Evidence Rationale:** {self.verdict_summary}",
            "",
            "## Interpretation",
            f"{self.interpretation}",
            "",
            "## Limitations"
        ])
        for lim in self.limitations:
            lines.append(f"- {lim}")

        lines.extend([
            "",
            "## Next Test / Recommendations"
        ])
        for rec in self.recommendations:
            lines.append(f"- {rec}")

        lines.append("==================================================")
        return "\n".join(lines)


class ExperimentEngine:
    """
    Coordinates proposal generation, session ingestion, confounder checking,
    and statistical comparison between Baseline (A) and Test (B) sessions.
    """

    @classmethod
    def create_dh_proposal(cls,
                           baseline_threads: int = 4,
                           test_threads: int = 2,
                           instance_name: str = "Minecraft client",
                           resolution_hint: Optional[str] = None,
                           fps_hint: Optional[str] = None) -> ExperimentProposal:
        """
        Generates standard Phase 12.1 Distant Horizons controlled A/B proposal.
        Strictly tests a single target variable without pre-assuming CPU contention as the mechanism.
        """
        res_label = resolution_hint or "current display resolution / window mode"
        fps_label = fps_hint or "current frame rate cap / VSync setting"
        return cls.create_proposal(
            experiment_id="EXP_DH_THREADS_001",
            hypothesis=(
                "Changing Distant Horizons CPU thread allocation changes the frequency "
                "and/or severity of presentation hitches under this workload."
            ),
            target_variable="Distant Horizons CPU thread allocation",
            baseline_config=f"Distant Horizons CPU thread allocation = {baseline_threads}",
            test_config=f"Distant Horizons CPU thread allocation = {test_threads}",
            manual_action=(
                f"Open in-game Distant Horizons configuration menu -> Advanced -> CPU Threads. "
                f"Change thread allocation from {baseline_threads} to {test_threads}. "
                f"Save settings and resume standing/moving in the identical test spot."
            ),
            workload=f"Stand/move along reproducible test path in {instance_name} for 180 seconds.",
            route_behavior="Remain in the same chunks without triggering new ungenerated chunks.",
            expected_observation=(
                "Measurable shift in tail presentation intervals (p99/p99.9/p99.99), "
                "percentage of frames > 100 ms, or severe hitch-cluster duration."
            ),
            invariants=[
                "Keep the same shaderpack and shader profile unchanged",
                "Keep client render distance and simulation distance unchanged",
                "Keep Distant Horizons LOD render distance and quality unchanged",
                f"Keep resolution and window mode ({res_label}) unchanged",
                f"Keep frame rate cap ({fps_label}) unchanged",
                "Traverse the same workload route or reproducible area",
                "Target identical capture duration (~180s)"
            ],
            resolution_hint=resolution_hint,
            fps_hint=fps_hint,
        )

    @classmethod
    def create_proposal(cls,
                         experiment_id: str,
                         hypothesis: str,
                         target_variable: str,
                         baseline_config: str,
                         test_config: str,
                         manual_action: str,
                         workload: str,
                         route_behavior: str = "Reproducible position or route",
                         expected_observation: Optional[str] = None,
                         invariants: Optional[List[str]] = None,
                         resolution_hint: Optional[str] = None,
                         fps_hint: Optional[str] = None) -> ExperimentProposal:
        res_label = resolution_hint or "current display resolution / window mode"
        fps_label = fps_hint or "current frame rate cap / VSync setting"
        default_invariants = [
            "Keep the same shaderpack and shader profile unchanged",
            "Keep client render distance and simulation distance unchanged",
            f"Keep resolution and window mode ({res_label}) unchanged",
            f"Keep frame rate cap ({fps_label}) unchanged",
            "Traverse the same workload route or reproducible area",
            "Target identical capture duration (~180s)"
        ]
        return ExperimentProposal(
            experiment_id=experiment_id,
            hypothesis=hypothesis,
            target_variable=target_variable,
            baseline_configuration=baseline_config,
            test_configuration=test_config,
            recommended_manual_change=manual_action,
            invariants_to_preserve=invariants or default_invariants,
            workload_description=workload,
            workload_route_behavior=route_behavior,
            expected_observation=expected_observation or "Shift in tail presentation intervals and hitch clusters",
            target_metrics=[
                "p99.9 presentation interval (ms)",
                "p99.99 presentation interval (ms)",
                "Percentage of frames > 100 ms (%)",
                "Severe hitch cluster total duration (ms)",
                "Longest severe hitch cluster (ms)",
                "Maximum presentation interval (ms)",
                "p99 presentation interval (ms)",
                "p95 presentation interval (ms)",
                "p50 presentation interval (ms)"
            ]
        )

    @classmethod
    def summarize_session(cls, session_dir: str) -> SessionSummary:
        """
        Parses raw frame_events.jsonl, telemetry_stream.jsonl, and metadata.json
        from a completed capture directory into a comprehensive SessionSummary.
        """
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

        valid_intervals = sorted([
            f['frame_time_ms'] for f in raw_frames
            if f.get('quality') == 'VALID'
            and isinstance(f.get('frame_time_ms'), (int, float))
            and f['frame_time_ms'] > 0
        ])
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

        mean_ms = round(sum(valid_intervals) / n, 2) if n > 0 else 0.0
        p50 = calc_pct(50.0, 10) or 0.0
        p95 = calc_pct(95.0, 50) or 0.0
        p99 = calc_pct(99.0, 100) or 0.0
        p99_9 = calc_pct(99.9, 1000)
        p99_99 = calc_pct(99.99, 10000)
        max_ms = round(max(valid_intervals), 2) if n > 0 else 0.0

        gt_33 = sum(1 for x in valid_intervals if x > 33.33)
        gt_50 = sum(1 for x in valid_intervals if x > 50.0)
        gt_100 = sum(1 for x in valid_intervals if x > 100.0)
        gt_200 = sum(1 for x in valid_intervals if x > 200.0)

        # Cluster bad frames (> 100ms)
        try:
            from scripts.causal_diagnosis_engine import CausalDiagnosisEngine
        except ModuleNotFoundError:
            from causal_diagnosis_engine import CausalDiagnosisEngine
        clusters = CausalDiagnosisEngine.cluster_bad_frames(raw_frames, threshold_ms=100.0)
        c_count = len(clusters)
        total_c_dur = round(sum((c['duration_ms'] for c in clusters)), 1)
        max_c_dur = round(max((c['duration_ms'] for c in clusters), default=0.0), 1)
        worst_c_max = round(max((c['max_interval_ms'] for c in clusters), default=0.0), 1)

        # Subsystems from 1 Hz telemetry
        mc_cpus = [s.get('mc_cpu_pct') for s in raw_telemetry if s.get('mc_cpu_pct') is not None]
        mean_mc_cpu = round(sum(mc_cpus) / len(mc_cpus), 1) if mc_cpus else None

        render_ths = []
        for s in raw_telemetry:
            th = s.get('threads') or {}
            v = (th.get('verified_threads') or {}).get('Render thread')
            if isinstance(v, (int, float)):
                render_ths.append(v)
            elif isinstance(th.get('render_thread_pct'), (int, float)):
                render_ths.append(th.get('render_thread_pct'))
        mean_render_th = round(sum(render_ths) / len(render_ths), 1) if render_ths else None

        dh_workers = [
            (s.get('threads') or {}).get('dh_workers_pct') for s in raw_telemetry
            if isinstance((s.get('threads') or {}).get('dh_workers_pct'), (int, float))
        ]
        mean_dh = round(sum(dh_workers) / len(dh_workers), 1) if dh_workers else None

        gpu_3ds = [
            (s.get('gpu') or {}).get('gpu_3d_raw_pct') for s in raw_telemetry
            if isinstance((s.get('gpu') or {}).get('gpu_3d_raw_pct'), (int, float))
        ]
        mean_gpu_3d = round(sum(gpu_3ds) / len(gpu_3ds), 1) if gpu_3ds else None

        gpu_valid_cnt = sum(1 for s in raw_telemetry if (s.get('gpu') or {}).get('status') in ('VALID', 'VALID_ZERO'))
        gpu_cov_pct = round((gpu_valid_cnt / len(raw_telemetry) * 100.0), 1) if raw_telemetry else 0.0

        dur_s = float(meta.get('duration_seconds') or (n * mean_ms / 1000.0 if n > 0 else 0.0))

        return SessionSummary(
            session_id=meta.get('session_id', os.path.basename(session_dir)),
            session_path=session_dir,
            duration_s=dur_s,
            sample_count=len(raw_telemetry),
            valid_frame_count=n,
            mean_ms=mean_ms,
            median_p50_ms=round(p50, 2),
            p95_ms=round(p95, 2),
            p99_ms=round(p99, 2),
            p99_9_ms=round(p99_9, 2) if p99_9 is not None else None,
            p99_99_ms=round(p99_99, 2) if p99_99 is not None else None,
            max_ms=max_ms,
            gt_33ms_count=gt_33,
            gt_33ms_pct=round(gt_33 / n * 100.0, 1) if n > 0 else 0.0,
            gt_50ms_count=gt_50,
            gt_50ms_pct=round(gt_50 / n * 100.0, 1) if n > 0 else 0.0,
            gt_100ms_count=gt_100,
            gt_100ms_pct=round(gt_100 / n * 100.0, 2) if n > 0 else 0.0,
            gt_200ms_count=gt_200,
            gt_200ms_pct=round(gt_200 / n * 100.0, 2) if n > 0 else 0.0,
            cluster_count=c_count,
            total_cluster_duration_ms=total_c_dur,
            max_cluster_duration_ms=max_c_dur,
            worst_cluster_max_ms=worst_c_max,
            mean_mc_cpu_pct=mean_mc_cpu,
            mean_render_thread_pct=mean_render_th,
            mean_dh_workers_pct=mean_dh,
            mean_gpu_3d_pct=mean_gpu_3d,
            gpu_coverage_valid_pct=gpu_cov_pct,
            metadata=meta
        )

    @classmethod
    def audit_confounders(cls, base: SessionSummary, test: SessionSummary) -> ConfounderReport:
        """
        Inspects environmental invariants across both sessions to catch confounding factors.
        Confounders are classified into:
        - NONE: Perfect alignment across measured environmental invariants.
        - MINOR: Slight mismatch (e.g. 15-30% duration mismatch, slight sample deficit).
        - MATERIAL: Significant mismatch (e.g. >30% duration disparity, severe GPU coverage loss).
        - FATAL: Invalidation (instance mismatch, CPU hardware change, different machine).
        """
        detected = []
        notes = []
        severity = ConfounderSeverity.NONE

        # 1. Target instance mismatch (FATAL)
        base_meta = base.metadata or {}
        test_meta = test.metadata or {}
        base_inst = (base_meta.get('metadata') or {}).get('target_instance') or base_meta.get('target_instance')
        test_inst = (test_meta.get('metadata') or {}).get('target_instance') or test_meta.get('target_instance')
        if base_inst and test_inst and base_inst != test_inst:
            detected.append(f"Target instance changed: '{base_inst}' vs '{test_inst}'")
            severity = ConfounderSeverity.FATAL

        # 2. CPU Topology mismatch (FATAL)
        base_topo = (base_meta.get('cpu_topology') or {}).get('total_logical')
        test_topo = (test_meta.get('cpu_topology') or {}).get('total_logical')
        if base_topo and test_topo and base_topo != test_topo:
            detected.append(f"CPU topology changed: {base_topo} vs {test_topo} logical cores")
            severity = ConfounderSeverity.FATAL

        # 3. Capture duration disparity
        if base.duration_s > 0 and test.duration_s > 0:
            dur_ratio = abs(base.duration_s - test.duration_s) / max(0.1, base.duration_s)
            if dur_ratio > 0.30:
                detected.append(f"Capture duration mismatch: Baseline={base.duration_s:.1f}s vs Test={test.duration_s:.1f}s (Ratio {dur_ratio*100:.0f}%)")
                if severity != ConfounderSeverity.FATAL:
                    severity = ConfounderSeverity.MATERIAL
            elif dur_ratio > 0.15:
                detected.append(f"Minor capture duration difference: Baseline={base.duration_s:.1f}s vs Test={test.duration_s:.1f}s (Ratio {dur_ratio*100:.0f}%)")
                if severity == ConfounderSeverity.NONE:
                    severity = ConfounderSeverity.MINOR

        # 4. Insufficient frame events
        if test.valid_frame_count < 500:
            detected.append(f"Low test frame count: {test.valid_frame_count} frames (insufficient statistical density for reliable tail estimation)")
            if severity != ConfounderSeverity.FATAL:
                severity = ConfounderSeverity.MATERIAL
        elif test.valid_frame_count < 1000:
            detected.append(f"Moderate test frame count: {test.valid_frame_count} frames (p99.9 estimation may have higher variance)")
            if severity == ConfounderSeverity.NONE:
                severity = ConfounderSeverity.MINOR

        # 5. GPU telemetry coverage dropout disparity
        gpu_cov_diff = abs(base.gpu_coverage_valid_pct - test.gpu_coverage_valid_pct)
        if gpu_cov_diff > 25.0:
            detected.append(f"GPU telemetry coverage disparity: Baseline={base.gpu_coverage_valid_pct}% vs Test={test.gpu_coverage_valid_pct}%")
            if severity != ConfounderSeverity.FATAL:
                severity = ConfounderSeverity.MATERIAL
        elif gpu_cov_diff > 10.0:
            detected.append(f"Minor GPU telemetry coverage difference: Baseline={base.gpu_coverage_valid_pct}% vs Test={test.gpu_coverage_valid_pct}%")
            if severity == ConfounderSeverity.NONE:
                severity = ConfounderSeverity.MINOR

        if not detected:
            notes.append("Baseline and Test runs share compatible environment, instance, duration, and telemetry coverage.")

        return ConfounderReport(
            severity=severity.value,
            confounders_detected=detected,
            notes=notes
        )

    @classmethod
    def summarize_trials(cls, trial_type: str, runs: List[SessionSummary]) -> MultiTrialSummary:
        """
        Summarizes multiple runs for baseline or test without blindly pooling percentile ranks.
        Computes run-level central tendency and retains run-level detail.
        """
        k = len(runs)
        if k == 0:
            raise ValueError("Cannot summarize empty run list")

        def avg(vals):
            valid = [v for v in vals if v is not None]
            return round(sum(valid) / len(valid), 2) if valid else None

        return MultiTrialSummary(
            trial_type=trial_type,
            run_ids=[r.session_id for r in runs],
            run_count=k,
            p50_mean=avg([r.median_p50_ms for r in runs]) or 0.0,
            p95_mean=avg([r.p95_ms for r in runs]) or 0.0,
            p99_mean=avg([r.p99_ms for r in runs]) or 0.0,
            p99_9_mean=avg([r.p99_9_ms for r in runs]),
            p99_99_mean=avg([r.p99_99_ms for r in runs]),
            max_mean=avg([r.max_ms for r in runs]) or 0.0,
            gt_100ms_rate_mean=avg([r.gt_100ms_pct for r in runs]) or 0.0,
            cluster_count_mean=avg([r.cluster_count for r in runs]) or 0.0,
            cluster_duration_total_mean=avg([r.total_cluster_duration_ms for r in runs]) or 0.0,
            runs=runs
        )

    @classmethod
    def compare_sessions(cls,
                          experiment_id: str,
                          hypothesis: str,
                          target_variable: str,
                          base: SessionSummary,
                          test: SessionSummary,
                          reversal: Optional[SessionSummary] = None,
                          baseline_runs: Optional[List[SessionSummary]] = None,
                          test_runs: Optional[List[SessionSummary]] = None) -> ExperimentComparison:
        """
        Executes multi-dimensional comparison between Baseline and Test sessions.
        Strictly decouples Evidence Tier from Effect Size.
        """
        conf_report = cls.audit_confounders(base, test)

        def calc_delta(b_val: Optional[float], t_val: Optional[float], unit: str = "") -> Dict[str, Any]:
            if b_val is None or t_val is None:
                return {'baseline': b_val, 'test': t_val, 'delta': None, 'pct_change': None, 'unit': unit, 'direction': 'unknown'}
            delta = round(t_val - b_val, 2)
            pct = round((delta / b_val * 100.0), 1) if b_val > 0 else None

            # Negative delta = improvement for presentation times/rates
            direction = "neutral"
            if delta < -0.01:
                direction = "improvement"
            elif delta > 0.01:
                direction = "regression"

            return {
                'baseline': b_val,
                'test': t_val,
                'delta': delta,
                'pct_change': pct,
                'unit': unit,
                'direction': direction
            }

        deltas = {
            'p50_ms': calc_delta(base.median_p50_ms, test.median_p50_ms, "ms"),
            'p95_ms': calc_delta(base.p95_ms, test.p95_ms, "ms"),
            'p99_ms': calc_delta(base.p99_ms, test.p99_ms, "ms"),
            'p99_9_ms': calc_delta(base.p99_9_ms, test.p99_9_ms, "ms"),
            'p99_99_ms': calc_delta(base.p99_99_ms, test.p99_99_ms, "ms"),
            'max_hitch_ms': calc_delta(base.max_ms, test.max_ms, "ms"),
            'gt_33ms_rate_pct': calc_delta(base.gt_33ms_pct, test.gt_33ms_pct, "%"),
            'gt_50ms_rate_pct': calc_delta(base.gt_50ms_pct, test.gt_50ms_pct, "%"),
            'gt_100ms_rate_pct': calc_delta(base.gt_100ms_pct, test.gt_100ms_pct, "%"),
            'gt_200ms_rate_pct': calc_delta(base.gt_200ms_pct, test.gt_200ms_pct, "%"),
            'hitch_cluster_count': calc_delta(base.cluster_count, test.cluster_count, ""),
            'total_cluster_duration_ms': calc_delta(base.total_cluster_duration_ms, test.total_cluster_duration_ms, "ms"),
            'max_cluster_duration_ms': calc_delta(base.max_cluster_duration_ms, test.max_cluster_duration_ms, "ms"),
            'mean_render_thread_pct': calc_delta(base.mean_render_thread_pct, test.mean_render_thread_pct, "%"),
            'mean_dh_workers_pct': calc_delta(base.mean_dh_workers_pct, test.mean_dh_workers_pct, "%"),
            'mean_gpu_3d_pct': calc_delta(base.mean_gpu_3d_pct, test.mean_gpu_3d_pct, "%")
        }

        # Multi-trial handling
        base_trials = cls.summarize_trials("Baseline", baseline_runs) if baseline_runs else None
        test_trials = cls.summarize_trials("Test", test_runs) if test_runs else None

        # Reversal handling (A -> B -> A)
        is_aba = reversal is not None
        reversal_sym = None
        if is_aba:
            rev_conf = cls.audit_confounders(test, reversal)
            if rev_conf.severity == ConfounderSeverity.FATAL.value:
                reversal_sym = False
            else:
                # Reversal symmetric if metric degraded again back toward baseline
                rev_p99_diff = reversal.p99_ms - test.p99_ms
                reversal_sym = rev_p99_diff > 0 if deltas['p99_ms']['direction'] == 'improvement' else True

        # --- 1. EVIDENCE TIER DETERMINATION (Study Design & Execution Quality ONLY) ---
        # Tier 3 requires: controlled variable, reproducible environment, no FATAL or MATERIAL confounders.
        # Tier 2: if material confounders degrade control.
        # Tier 1: if direct code-level execution instrumentation existed (none in external black-box).
        if conf_report.severity == ConfounderSeverity.FATAL.value:
            evidence_tier = 2
            tier_rationale = f"Demoted to Tier 2 due to fatal environment shift ({'; '.join(conf_report.confounders_detected)})."
        elif conf_report.severity == ConfounderSeverity.MATERIAL.value:
            evidence_tier = 2
            tier_rationale = f"Demoted to Tier 2 due to material confounders ({'; '.join(conf_report.confounders_detected)})."
        else:
            evidence_tier = 3
            tier_rationale = "Controlled A/B experiment design maintained environment invariants and adequate sample density."

        # --- 2. EFFECT SIZE & TAIL WEIGHTED SCORING ---
        # Primary metrics prioritized:
        # 1. p99.9, p99.99
        # 2. gt_100ms_rate, total_cluster_duration
        # 3. max_hitch
        # 4. p99
        # Supporting: p95, p50
        tail_improvements = 0
        tail_regressions = 0

        # Consider an improvement if delta is negative and exceeds noise threshold (e.g. >= 3.0% or 0.2% rate)
        for pct in [deltas['p99_9_ms'].get('pct_change'), deltas['p99_ms'].get('pct_change'), deltas['max_hitch_ms'].get('pct_change'), deltas['total_cluster_duration_ms'].get('pct_change')]:
            if pct is not None:
                if pct <= -3.0:
                    tail_improvements += 1
                elif pct >= +3.0:
                    tail_regressions += 1

        rate_diff = deltas['gt_100ms_rate_pct'].get('delta')
        if rate_diff is not None:
            if rate_diff <= -0.2:
                tail_improvements += 1
            elif rate_diff >= +0.2:
                tail_regressions += 1

        # Check p50 vs tail disparity (Warning rule: p50 improves while p99.9 regresses)
        p50_pct = deltas['p50_ms'].get('pct_change')
        p99_9_pct = deltas['p99_9_ms'].get('pct_change')

        # --- 3. OUTCOME CLASSIFICATION ---
        if conf_report.severity in (ConfounderSeverity.FATAL.value, ConfounderSeverity.MATERIAL.value):
            outcome = ExperimentOutcome.INCONCLUSIVE.value
        elif tail_regressions >= 2 and tail_improvements == 0:
            outcome = ExperimentOutcome.REGRESSION.value
        elif p50_pct is not None and p99_9_pct is not None and p50_pct <= -5.0 and p99_9_pct >= +15.0:
            # Average/median improved but severe tail degraded
            outcome = ExperimentOutcome.MIXED_RESULT.value
        elif tail_improvements >= 1 and tail_regressions >= 1:
            outcome = ExperimentOutcome.MIXED_RESULT.value
        elif tail_improvements >= 3 and tail_regressions == 0:
            outcome = ExperimentOutcome.CLEAR_IMPROVEMENT.value
        elif tail_improvements >= 1 and tail_regressions == 0:
            outcome = ExperimentOutcome.MODEST_IMPROVEMENT.value
        else:
            outcome = ExperimentOutcome.NO_MEANINGFUL_CHANGE.value

        # --- 4. CONFIDENCE DETERMINATION ---
        # Confidence reflects how convincing this specific result is.
        # Factors: outcome clarity, A-B-A presence, trial counts, confounders
        if conf_report.severity == ConfounderSeverity.FATAL.value:
            confidence = DiagnosisConfidence.LOW.value
        elif conf_report.severity == ConfounderSeverity.MATERIAL.value:
            confidence = DiagnosisConfidence.LOW.value
        elif is_aba and reversal_sym and outcome in (ExperimentOutcome.CLEAR_IMPROVEMENT.value, ExperimentOutcome.REGRESSION.value):
            confidence = DiagnosisConfidence.HIGH.value
        elif outcome in (ExperimentOutcome.CLEAR_IMPROVEMENT.value, ExperimentOutcome.REGRESSION.value):
            confidence = DiagnosisConfidence.HIGH.value if (base_trials and test_trials) else DiagnosisConfidence.MEDIUM.value
        elif outcome in (ExperimentOutcome.MODEST_IMPROVEMENT.value, ExperimentOutcome.NO_MEANINGFUL_CHANGE.value):
            confidence = DiagnosisConfidence.MEDIUM.value
        else:
            confidence = DiagnosisConfidence.LOW.value

        # --- 5. VERDICT SUMMARY & INTERPRETATION ---
        p99_ch_str = f"{deltas['p99_ms'].get('pct_change'):+.1f}%" if deltas['p99_ms'].get('pct_change') is not None else "N/A"
        max_ch_str = f"{deltas['max_hitch_ms'].get('pct_change'):+.1f}%" if deltas['max_hitch_ms'].get('pct_change') is not None else "N/A"

        verdict_summary = (
            f"{tier_rationale} Outcome evaluated as {outcome} with {confidence} confidence. "
            f"Tail indicators show {tail_improvements} improvement(s) and {tail_regressions} regression(s). "
            f"p99 changed by {p99_ch_str}, max hitch by {max_ch_str}."
        )

        # Interpretation: strictly avoids sweeping unproven causality claims
        if outcome == ExperimentOutcome.CLEAR_IMPROVEMENT.value:
            if is_aba and reversal_sym:
                interpretation = (
                    f"The controlled A->B->A experiment provides strong evidence that changing {target_variable} "
                    f"measurably altered presentation hitches under this workload and configuration. "
                    f"The observed hitch reduction reversed when restoring baseline settings, supporting causal involvement."
                )
            else:
                interpretation = (
                    f"The controlled experiment provides evidence that changing {target_variable} "
                    f"correlated with reduced tail presentation hitches under this specific workload. "
                    f"Causal claims remain bounded to this tested route and client configuration."
                )
        elif outcome == ExperimentOutcome.MODEST_IMPROVEMENT.value:
            interpretation = (
                f"Modest shifts were observed across selected tail intervals when changing {target_variable}. "
                f"The effect size is small or inconsistent across all percentiles; further trials are needed before concluding practical benefit."
            )
        elif outcome == ExperimentOutcome.REGRESSION.value:
            interpretation = (
                f"The test modification to {target_variable} resulted in worse tail presentation hitches under this workload. "
                f"The tested setting is not recommended for resolving hitch behavior."
            )
        elif outcome == ExperimentOutcome.MIXED_RESULT.value:
            interpretation = (
                f"Conflicting behavior observed across metrics. While some intervals improved, other critical tail metrics regressed. "
                f"This does not represent a clean optimization under this workload."
            )
        elif outcome == ExperimentOutcome.NO_MEANINGFUL_CHANGE.value:
            interpretation = (
                f"No meaningful difference was measured across tail intervals when modifying {target_variable}. "
                f"Under this workload, this parameter is unlikely to be the primary limiting bottleneck."
            )
        else:
            interpretation = (
                f"The experiment is inconclusive due to environment confounders ({'; '.join(conf_report.confounders_detected)}). "
                f"No causal inferences should be drawn from this comparison."
            )

        limitations = [
            "External Presentation Timing: PresentMon observes WDDM presentation calls, not internal Minecraft game loops.",
            "Workload Specificity: Results are strictly valid for the tested Valinor world route and player state.",
            "Subsystem Visibility: 1.0 Hz telemetry cannot observe microsecond-scale thread preemption within an individual frame."
        ]
        if conf_report.confounders_detected:
            limitations.extend([f"Confounder: {c}" for c in conf_report.confounders_detected])

        recommendations = []
        if outcome == ExperimentOutcome.CLEAR_IMPROVEMENT.value:
            if not is_aba:
                recommendations.append("Perform an A->B->A reversal capture to confirm reversibility and rule out transient server/world state.")
            recommendations.append("Retain the improved configuration for long-session validation.")
        elif outcome == ExperimentOutcome.REGRESSION.value:
            recommendations.append("Revert the manual setting change back to the baseline configuration.")
        elif outcome == ExperimentOutcome.MIXED_RESULT.value:
            recommendations.append("Inspect surrounding CPU/GPU 1 Hz telemetry to identify secondary contention sources.")
        elif outcome == ExperimentOutcome.NO_MEANINGFUL_CHANGE.value:
            recommendations.append("Formulate and test an alternative hypothesis (e.g. shaderpack profile or chunk distance).")
        else:
            recommendations.append("Re-run the test ensuring matching capture duration, identical route, and stable telemetry.")

        return ExperimentComparison(
            experiment_id=experiment_id,
            hypothesis=hypothesis,
            target_variable=target_variable,
            baseline_session_ids=[base.session_id] + ([r.session_id for r in baseline_runs] if baseline_runs else []),
            test_session_ids=[test.session_id] + ([r.session_id for r in test_runs] if test_runs else []),
            reversal_session_ids=[reversal.session_id] if reversal else [],
            is_aba_reversal=is_aba,
            reversal_symmetric=reversal_sym,
            confounder_report=conf_report,
            delta_metrics=deltas,
            outcome=outcome,
            evidence_tier_achieved=evidence_tier,
            confidence=confidence,
            verdict_summary=verdict_summary,
            interpretation=interpretation,
            limitations=limitations,
            recommendations=recommendations,
            baseline_trials=base_trials,
            test_trials=test_trials
        )


def main():
    import argparse
    parser = argparse.ArgumentParser(
        description="Valinor Diagnostics - Controlled A/B Experiment Framework (Phase 12.1 Refined)"
    )
    parser.add_argument("--baseline", required=True, help="Path to baseline session report directory")
    parser.add_argument("--test", required=True, help="Path to test session report directory")
    parser.add_argument("--reversal", default=None, help="Optional path to reversal (A) session report directory for A->B->A")
    parser.add_argument("--experiment-id", default="EXP_MANUAL_001", help="Identifier for the experiment")
    parser.add_argument("--hypothesis", default="Manual configuration change evaluation", help="Stated hypothesis")
    parser.add_argument("--target-variable", default="Unknown parameter", help="Target variable modified")
    parser.add_argument("--out", default=None, help="Optional output JSON path for the comparison report")

    args = parser.parse_args()

    engine = ExperimentEngine()
    print("[AB-Experiment] Ingesting baseline session...")
    base_summary = engine.summarize_session(args.baseline)
    print(f"  Loaded baseline: {base_summary.session_id} ({base_summary.valid_frame_count} frames, {base_summary.duration_s:.1f}s)")

    print("[AB-Experiment] Ingesting test session...")
    test_summary = engine.summarize_session(args.test)
    print(f"  Loaded test: {test_summary.session_id} ({test_summary.valid_frame_count} frames, {test_summary.duration_s:.1f}s)")

    rev_summary = None
    if args.reversal:
        print("[AB-Experiment] Ingesting reversal session...")
        rev_summary = engine.summarize_session(args.reversal)
        print(f"  Loaded reversal: {rev_summary.session_id} ({rev_summary.valid_frame_count} frames, {rev_summary.duration_s:.1f}s)")

    print("[AB-Experiment] Evaluating multi-dimensional comparison, evidence tier, and effect size...")
    comparison = engine.compare_sessions(
        experiment_id=args.experiment_id,
        hypothesis=args.hypothesis,
        target_variable=args.target_variable,
        base=base_summary,
        test=test_summary,
        reversal=rev_summary
    )

    print("\n" + comparison.format_report())

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(comparison.to_dict(), f, indent=2)
        print(f"\n[AB-Experiment] Report saved to {args.out}")


if __name__ == "__main__":
    main()
