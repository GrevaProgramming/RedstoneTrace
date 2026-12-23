"""
Tests for Phase 16: Autonomous Issue Discovery & Suspect Elimination Engine
Verifies deterministic rules, suspect verdicts, ranking formulas, observer-effect isolation,
and multi-mode hitch population discovery.
"""

import unittest
from scripts.issue_candidate_engine import (
    IssueCandidateEngine,
    SuspectVerdict,
    EvidenceLevel,
    IssueSeverity,
    IssueConfidence,
    IssueActionability,
    IssueCandidate,
    SuspectAssessment
)


class TestIssueCandidateEngine(unittest.TestCase):

    def test_01_true_cpu_saturation_diagnosis(self):
        """When Render Thread CPU is elevated to 92% (+25%), diagnose CPU_RENDER_PRESSURE."""
        inv_rep = {
            'session_id': 'test_cpu',
            'overall_status': 'SEVERE_HITCHING',
            'total_frames_observed': 1000,
            'gameplay_frames_analyzed': 1000,
            'p50_ms': 25.0,
            'p95_ms': 60.0,
            'p99_ms': 120.0,
            'max_hitch_ms': 250.0,
            'hitch_clusters': [{'max_frame_interval_ms': 150.0}],
            'signal_comparisons': [
                {
                    'signal_name': 'Render Thread CPU %',
                    'normal_median': 65.0,
                    'bad_median': 92.0,
                    'absolute_change': 27.0,
                    'direction': 'POSITIVE'
                }
            ]
        }
        report = IssueCandidateEngine.evaluate_investigation(inv_rep)
        sa = next(s for s in report.suspect_assessments if s.subsystem == "Render Thread CPU")
        self.assertEqual(sa.verdict, SuspectVerdict.LIKELY_CONTRIBUTOR.value)
        self.assertEqual(sa.evidence_level, EvidenceLevel.DIRECTLY_MEASURED.value)

    def test_02_true_gpu_saturation_diagnosis(self):
        """When GPU 3D engine is elevated to 95% (+30%), diagnose GPU saturation."""
        inv_rep = {
            'session_id': 'test_gpu',
            'overall_status': 'SEVERE_HITCHING',
            'total_frames_observed': 1000,
            'gameplay_frames_analyzed': 1000,
            'p50_ms': 30.0,
            'p95_ms': 70.0,
            'p99_ms': 140.0,
            'max_hitch_ms': 300.0,
            'hitch_clusters': [{'max_frame_interval_ms': 180.0}],
            'signal_comparisons': [
                {
                    'signal_name': 'GPU 3D Engine Activity %',
                    'normal_median': 60.0,
                    'bad_median': 95.0,
                    'absolute_change': 35.0,
                    'direction': 'POSITIVE'
                }
            ]
        }
        report = IssueCandidateEngine.evaluate_investigation(inv_rep)
        sa = next(s for s in report.suspect_assessments if s.subsystem == "GPU 3D Engine Saturation")
        self.assertEqual(sa.verdict, SuspectVerdict.LIKELY_CONTRIBUTOR.value)

    def test_03_busy_but_not_causal_dh_workers(self):
        """When DH workers are busy (55% CPU) but drop or stay flat during hitches, classify NOT_PRIMARY."""
        inv_rep = {
            'session_id': 'test_dh_busy',
            'overall_status': 'SEVERE_HITCHING',
            'total_frames_observed': 1000,
            'gameplay_frames_analyzed': 1000,
            'p50_ms': 35.0,
            'p95_ms': 60.0,
            'p99_ms': 100.0,
            'max_hitch_ms': 200.0,
            'hitch_clusters': [{'max_frame_interval_ms': 150.0}],
            'signal_comparisons': [
                {
                    'signal_name': 'DH Workers Rollup %',
                    'normal_median': 55.0,
                    'bad_median': 52.0,
                    'absolute_change': -3.0,
                    'direction': 'NEUTRAL'
                }
            ]
        }
        report = IssueCandidateEngine.evaluate_investigation(inv_rep)
        sa = next(s for s in report.suspect_assessments if s.subsystem == "Distant Horizons Background Workers")
        self.assertEqual(sa.verdict, SuspectVerdict.NOT_PRIMARY.value)
        self.assertIn("Distant Horizons Background Workers", report.eliminated_suspects)

    def test_04_java_monitor_contention_elimination(self):
        """When thread snapshots show 0 BLOCKED states, eliminate Java Monitor Contention."""
        inv_rep = {
            'session_id': 'test_contention',
            'overall_status': 'SEVERE_HITCHING',
            'total_frames_observed': 1000,
            'gameplay_frames_analyzed': 1000,
            'p50_ms': 30.0,
            'p95_ms': 60.0,
            'p99_ms': 110.0,
            'max_hitch_ms': 220.0,
            'hitch_clusters': [{'max_frame_interval_ms': 150.0}],
            'signal_comparisons': []
        }
        snaps = [
            {'render_thread': {'java_state': 'RUNNABLE', 'wait_mechanism': 'NONE'}},
            {'render_thread': {'java_state': 'RUNNABLE', 'wait_mechanism': 'NONE'}}
        ]
        report = IssueCandidateEngine.evaluate_investigation(inv_rep, thread_snapshots=snaps)
        sa = next(s for s in report.suspect_assessments if s.subsystem == "Java Monitor Contention")
        self.assertEqual(sa.verdict, SuspectVerdict.REJECTED.value)

    def test_05_shader_ab_evidence_attribution(self):
        """Controlled A/B test with CLEAR_IMPROVEMENT elevates shader workload to LIKELY_CONTRIBUTOR."""
        inv_rep = {
            'session_id': 'test_shader_ab',
            'overall_status': 'SEVERE_HITCHING',
            'total_frames_observed': 4000,
            'gameplay_frames_analyzed': 4000,
            'p50_ms': 39.22,
            'p95_ms': 72.26,
            'p99_ms': 130.04,
            'max_hitch_ms': 1024.16,
            'hitch_clusters': [{'max_frame_interval_ms': 150.0}],
            'signal_comparisons': []
        }
        ab_rep = {
            'outcome': 'CLEAR_IMPROVEMENT',
            'delta_metrics': {
                'p99_ms': {'pct_change': -26.7},
                'hitch_cluster_count': {'pct_change': -43.9},
                'gt_100ms_rate_pct': {'pct_change': -55.9}
            }
        }
        cfg = {
            'shadowDistance': '128.0',
            'shadowMapResolution': '1024',
            'VOXEL_VOLUME_SIZE': '128'
        }
        report = IssueCandidateEngine.evaluate_investigation(inv_rep, ab_report=ab_rep, shader_config=cfg)
        sa = next(s for s in report.suspect_assessments if "Shader" in s.subsystem)
        self.assertEqual(sa.verdict, SuspectVerdict.LIKELY_CONTRIBUTOR.value)
        self.assertEqual(sa.evidence_level, EvidenceLevel.CONTROLLED_AB.value)
        
        # Verify candidate created with configuration tuning recommendation
        shader_issue = next(i for i in report.all_issues if i.issue_id == "ISSUE_SHADER_SHADOW_WORKLOAD")
        self.assertEqual(shader_issue.confidence, IssueConfidence.HIGH.value)
        self.assertIn("shadowDistance", shader_issue.recommended_fix)

    def test_06_observer_effect_isolation(self):
        """Detects diagnostic jcmd safepoint execution as the root cause of extreme 1-second stalls."""
        inv_rep = {
            'session_id': 'test_observer',
            'overall_status': 'SEVERE_HITCHING',
            'total_frames_observed': 4000,
            'gameplay_frames_analyzed': 4000,
            'p50_ms': 39.0,
            'p95_ms': 70.0,
            'p99_ms': 130.0,
            'max_hitch_ms': 1024.0,
            'hitch_clusters': [
                {'start_timestamp': 100.0, 'end_timestamp': 101.0, 'max_frame_interval_ms': 1024.0}
            ],
            'signal_comparisons': []
        }
        budget = {
            'avg_latency_ms': 1500.0,
            'history': [
                {'timestamp_mono': 100.0, 'duration_ms': 1500.0}
            ]
        }
        report = IssueCandidateEngine.evaluate_investigation(inv_rep, budget_summary=budget)
        self.assertTrue(len(report.observer_effects_noted) > 0)
        observer_issue = next((i for i in report.all_issues if i.issue_id == "ISSUE_OBSERVER_SAFEPOINT"), None)
        self.assertIsNotNone(observer_issue)
        self.assertEqual(observer_issue.severity, IssueSeverity.CRITICAL.value)

    def test_07_paramax_frame_pacing_detection(self):
        """Detects ParaMax frame pacing when thread dumps show TIMED_WAITING at paramax$preciseWait."""
        inv_rep = {
            'session_id': 'test_paramax',
            'overall_status': 'SEVERE_HITCHING',
            'total_frames_observed': 1000,
            'gameplay_frames_analyzed': 1000,
            'p50_ms': 35.0,
            'p95_ms': 60.0,
            'p99_ms': 110.0,
            'max_hitch_ms': 180.0,
            'hitch_clusters': [],
            'signal_comparisons': []
        }
        mod_cfgs = {'paramax': {'framePacing': True, 'targetFps': 60}}
        snaps = [{
            'render_thread': {
                'java_state': 'TIMED_WAITING',
                'stack_frames': [
                    'java.lang.Thread.sleep0(Native Method)',
                    'net.minecraft.class_310.paramax$preciseWait(class_310.java:23279)'
                ]
            }
        }]
        report = IssueCandidateEngine.evaluate_investigation(inv_rep, thread_snapshots=snaps, mod_configs=mod_cfgs)
        pacing_issue = next((i for i in report.all_issues if i.issue_id == "ISSUE_MOD_PARAMAX_FRAME_PACING"), None)
        self.assertIsNotNone(pacing_issue)
        self.assertEqual(pacing_issue.confidence, IssueConfidence.HIGH.value)

    def test_08_candidate_ranking_formula(self):
        """Verifies deterministic ranking score formula (impact * freq_w * conf_w * act_w)."""
        candidate = IssueCandidate(
            issue_id="TEST_RANK",
            category="TEST",
            subsystem="TEST",
            title="Test Issue",
            severity=IssueSeverity.HIGH.value,
            frequency_pct=2.0,       # freq_w = 1.2
            impact_score=80.0,
            confidence=IssueConfidence.HIGH.value,     # conf_w = 1.0
            actionability=IssueActionability.CONFIG_TUNABLE.name,  # act_w = 1.0
            evidence_level=EvidenceLevel.DIRECTLY_MEASURED.value,
            affected_population="Test",
            observed_anomaly="Test",
            suspected_mechanism="Test",
            supporting_evidence=[],
            contradicting_evidence=[],
            configuration_evidence={},
            recommended_fix="Test",
            verification_status="Test",
            measurement_limitations=[]
        )
        rank = IssueCandidateEngine._calculate_rank(candidate)
        # Expected: 80.0 * 1.2 * 1.0 * 1.0 = 96.0
        self.assertEqual(rank, 96.0)


if __name__ == '__main__':
    unittest.main()
